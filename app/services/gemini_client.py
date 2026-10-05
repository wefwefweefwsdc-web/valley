"""
Gemini REST API client with connection pooling and fallback chain.

Calls Google's generativelanguage API directly via httpx.
Supports multi-image input, structured JSON output, model fallback,
configurable thinking levels, media resolution, and token cost tracking.
"""

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

# Per-1M-token pricing (USD)
GEMINI_COSTS = {
    "gemini-3-flash-preview": {"input": 0.50, "output": 3.00},
    "gemini-3.1-flash-lite-preview": {"input": 0.25, "output": 1.50},
    "gemini-3.1-pro-preview": {"input": 2.00, "output": 12.00},
    "gemini-2.5-pro": {"input": 1.25, "output": 10.00},
    "gemini-2.5-flash": {"input": 0.30, "output": 2.50},
}


@dataclass
class UsageTracker:
    """Tracks token usage and cost across multiple API calls."""
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cost_usd: float = 0.0
    call_count: int = 0
    calls: list[dict] = field(default_factory=list)

    def record(self, model: str, input_tokens: int, output_tokens: int):
        costs = GEMINI_COSTS.get(model, {"input": 0.50, "output": 3.00})
        cost = (input_tokens * costs["input"] + output_tokens * costs["output"]) / 1_000_000
        self.total_input_tokens += input_tokens
        self.total_output_tokens += output_tokens
        self.total_cost_usd += cost
        self.call_count += 1
        self.calls.append({
            "model": model,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": round(cost, 6),
        })

    def summary(self) -> dict:
        return {
            "total_input_tokens": self.total_input_tokens,
            "total_output_tokens": self.total_output_tokens,
            "total_tokens": self.total_input_tokens + self.total_output_tokens,
            "total_cost_usd": round(self.total_cost_usd, 4),
            "total_cost_cents": round(self.total_cost_usd * 100, 2),
            "call_count": self.call_count,
        }

VALID_THINKING_LEVELS = {"MINIMAL", "LOW", "MEDIUM", "HIGH"}


class GeminiClient:
    """Gemini API client with connection pooling, fallback chain, and structured output."""

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or settings.google_api_key
        if not self.api_key:
            raise ValueError("GOOGLE_API_KEY not configured")

        self.model = settings.gemini_primary_model
        self.fallback_models: list[str] = [
            settings.gemini_fallback_1_model,
            settings.gemini_fallback_2_model,
        ]
        self.timeout = settings.ocr_api_timeout
        self.usage = UsageTracker()

        # Shared connection pool — created once, reused across all calls
        self._client = httpx.AsyncClient()

    async def close(self) -> None:
        """Close the shared HTTP client and release connections."""
        await self._client.aclose()

    def _build_payload(
        self,
        prompt: str,
        system_prompt: str | None = None,
        images: list[str] | None = None,
        response_schema: dict | None = None,
        temperature: float = 0.0,
        max_tokens: int = 8192,
        thinking_level: str = "MINIMAL",
        media_resolution: str = "MEDIA_RESOLUTION_HIGH",
    ) -> dict:
        """Build Gemini generateContent request payload."""
        if thinking_level not in VALID_THINKING_LEVELS:
            raise ValueError(
                f"Invalid thinking_level '{thinking_level}'. "
                f"Must be one of: {', '.join(sorted(VALID_THINKING_LEVELS))}"
            )

        parts: list[dict] = []

        for img_b64 in (images or []):
            parts.append({
                "inlineData": {
                    "mimeType": "image/jpeg",
                    "data": img_b64,
                }
            })

        parts.append({"text": prompt})

        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens,
                "thinkingConfig": {"thinkingLevel": thinking_level},
                "mediaResolution": media_resolution,
            },
        }

        # System prompt goes in the top-level systemInstruction field (saves tokens)
        if system_prompt:
            payload["systemInstruction"] = {
                "parts": [{"text": system_prompt}]
            }

        if response_schema:
            payload["generationConfig"]["responseMimeType"] = "application/json"
            payload["generationConfig"]["responseSchema"] = response_schema

        return payload

    async def generate(
        self,
        prompt: str,
        system_prompt: str | None = None,
        images: list[str] | None = None,
        response_schema: dict | None = None,
        temperature: float = 0.0,
        max_tokens: int = 8192,
        timeout: int | None = None,
        thinking_level: str = "MINIMAL",
        media_resolution: str = "MEDIA_RESOLUTION_HIGH",
    ) -> str:
        """Generate content with automatic model fallback."""
        payload = self._build_payload(
            prompt=prompt,
            system_prompt=system_prompt,
            images=images,
            response_schema=response_schema,
            temperature=temperature,
            max_tokens=max_tokens,
            thinking_level=thinking_level,
            media_resolution=media_resolution,
        )

        last_error = None
        timeout_val = timeout or self.timeout
        all_models = [self.model] + self.fallback_models

        for model in all_models:
            url = f"{GEMINI_BASE_URL}/{model}:generateContent?key={self.api_key}"

            try:
                response = await self._client.post(
                    url,
                    json=payload,
                    timeout=float(timeout_val),
                )
                response.raise_for_status()
                data = response.json()

                # Check for blocked/empty responses
                candidates = data.get("candidates", [])
                if not candidates:
                    block_reason = data.get("promptFeedback", {}).get("blockReason", "unknown")
                    raise ValueError(
                        f"No candidates returned. Block reason: {block_reason}. "
                        f"Response: {str(data)[:500]}"
                    )

                candidate = candidates[0]
                finish_reason = candidate.get("finishReason", "")

                # Check if response was truncated
                if finish_reason == "MAX_TOKENS":
                    logger.warning(f"Gemini {model} output truncated (MAX_TOKENS)")

                parts = candidate.get("content", {}).get("parts", [])
                if not parts:
                    raise ValueError(
                        f"No parts in response. Candidate: {str(candidate)[:500]}"
                    )

                # When thinking is enabled, Gemini returns thought parts followed by
                # the actual response parts. Skip thought parts and return the last
                # non-thought text part.
                text_parts = [
                    p["text"] for p in parts
                    if "text" in p and not p.get("thought")
                ]

                if not text_parts:
                    raise ValueError(
                        f"No text in response parts. Candidate: {str(candidate)[:500]}"
                    )

                # Track token usage and cost
                usage_meta = data.get("usageMetadata", {})
                input_tokens = usage_meta.get("promptTokenCount", 0)
                output_tokens = usage_meta.get("candidatesTokenCount", 0)
                self.usage.record(model, input_tokens, output_tokens)

                return text_parts[-1]

            except httpx.TimeoutException:
                last_error = f"Timeout after {timeout_val}s"
                logger.warning(f"Gemini {model} timed out after {timeout_val}s. Trying next model...")
                continue
            except httpx.HTTPStatusError as e:
                last_error = f"HTTP {e.response.status_code}: {e.response.text[:200]}"
                logger.warning(f"Gemini {model} HTTP error: {last_error}. Trying next model...")
                continue
            except (KeyError, ValueError) as e:
                last_error = str(e)
                logger.warning(f"Gemini {model} response error: {e}. Trying next model...")
                continue
            except Exception as e:
                last_error = str(e)
                logger.error(f"Gemini {model} unexpected error: {e}")
                continue

        raise RuntimeError(f"All Gemini models failed. Last error: {last_error}")

    async def generate_json(
        self,
        prompt: str,
        system_prompt: str | None = None,
        images: list[str] | None = None,
        response_schema: dict | None = None,
        temperature: float = 0.0,
        max_tokens: int = 8192,
        timeout: int | None = None,
        thinking_level: str = "MINIMAL",
        media_resolution: str = "MEDIA_RESOLUTION_HIGH",
    ) -> dict:
        """Generate and parse JSON response."""
        text = await self.generate(
            prompt=prompt,
            system_prompt=system_prompt,
            images=images,
            response_schema=response_schema,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            thinking_level=thinking_level,
            media_resolution=media_resolution,
        )
        return self._parse_json_response(text)

    def _parse_json_response(self, text: str) -> dict:
        """Parse JSON from response, handling markdown fences."""
        cleaned = text.strip()
        fence_match = re.match(r"^```(?:json)?\s*\n?(.*?)\n?```$", cleaned, re.DOTALL)
        if fence_match:
            cleaned = fence_match.group(1).strip()
        return json.loads(cleaned)
