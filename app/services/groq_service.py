"""Thin async client for Groq's OpenAI-compatible chat completions API."""

import httpx

from app.core.config import settings

GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"


class GroqServiceError(Exception):
    pass


async def chat_completion(
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.4,
    max_tokens: int = 1024,
    response_format: dict | None = None,
) -> str:
    if not settings.groq_api_key:
        raise GroqServiceError("AI assistant is not configured")

    headers = {
        "Authorization": f"Bearer {settings.groq_api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": settings.groq_model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if response_format:
        payload["response_format"] = response_format

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(GROQ_API_URL, headers=headers, json=payload)
            response.raise_for_status()
            data = response.json()
    except httpx.TimeoutException:
        raise GroqServiceError("AI assistant request timed out")
    except httpx.HTTPStatusError as e:
        raise GroqServiceError(f"AI assistant error ({e.response.status_code})")

    return data["choices"][0]["message"]["content"]
