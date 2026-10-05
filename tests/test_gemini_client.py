"""Tests for Gemini API client."""
import json
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.gemini_client import GeminiClient


@pytest.fixture
def client():
    return GeminiClient(api_key="test-key")


class TestGeminiClientInit:

    def test_shared_httpx_client_created_in_init(self, client):
        """Connection pooling: a single AsyncClient is created at init time."""
        import httpx
        assert isinstance(client._client, httpx.AsyncClient)

    def test_model_and_fallback_models(self, client):
        """Uses self.model (primary) and self.fallback_models (list)."""
        assert isinstance(client.model, str)
        assert isinstance(client.fallback_models, list)

    @pytest.mark.asyncio
    async def test_close_calls_aclose(self, client):
        """close() disposes the shared httpx client."""
        client._client = AsyncMock()
        await client.close()
        client._client.aclose.assert_called_once()


class TestBuildPayload:

    def test_system_instruction_is_top_level(self, client):
        """systemInstruction must be a top-level field, NOT inside contents/parts."""
        payload = client._build_payload(
            prompt="Extract text",
            system_prompt="You are an OCR system",
        )
        # Top-level systemInstruction field
        assert "systemInstruction" in payload
        assert payload["systemInstruction"] == {
            "parts": [{"text": "You are an OCR system"}]
        }
        # System prompt must NOT appear inside user content parts
        user_parts = payload["contents"][0]["parts"]
        text_values = [p.get("text", "") for p in user_parts if "text" in p]
        assert "You are an OCR system" not in text_values

    def test_no_system_instruction_when_omitted(self, client):
        """systemInstruction key should be absent when system_prompt is not given."""
        payload = client._build_payload(prompt="Hello")
        assert "systemInstruction" not in payload

    def test_user_prompt_in_contents(self, client):
        """The user prompt ends up in contents[0].parts as a text part."""
        payload = client._build_payload(prompt="Extract text")
        parts = payload["contents"][0]["parts"]
        assert any(p.get("text") == "Extract text" for p in parts)
        assert payload["contents"][0]["role"] == "user"

    def test_images_added_as_inline_data_parts(self, client):
        """Images are added as inlineData parts before the text prompt."""
        payload = client._build_payload(
            prompt="Classify these pages",
            images=["base64data1", "base64data2"],
        )
        parts = payload["contents"][0]["parts"]
        image_parts = [p for p in parts if "inlineData" in p]
        assert len(image_parts) == 2
        assert image_parts[0]["inlineData"]["mimeType"] == "image/jpeg"
        assert image_parts[0]["inlineData"]["data"] == "base64data1"
        assert image_parts[1]["inlineData"]["data"] == "base64data2"
        # Text prompt comes after images
        text_parts = [p for p in parts if "text" in p]
        assert text_parts[-1]["text"] == "Classify these pages"

    def test_thinking_level_used_not_thinking_budget(self, client):
        """thinkingLevel (Gemini 3.x) must be used, NOT thinkingBudget."""
        payload = client._build_payload(prompt="Test", thinking_level="MEDIUM")
        thinking_config = payload["generationConfig"]["thinkingConfig"]
        assert "thinkingLevel" in thinking_config
        assert thinking_config["thinkingLevel"] == "MEDIUM"
        assert "thinkingBudget" not in thinking_config

    def test_thinking_level_default_is_minimal(self, client):
        """Default thinking_level is MINIMAL."""
        payload = client._build_payload(prompt="Test")
        assert payload["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "MINIMAL"

    def test_all_valid_thinking_levels(self, client):
        for level in ("MINIMAL", "LOW", "MEDIUM", "HIGH"):
            payload = client._build_payload(prompt="Test", thinking_level=level)
            assert payload["generationConfig"]["thinkingConfig"]["thinkingLevel"] == level

    def test_invalid_thinking_level_raises(self, client):
        with pytest.raises(ValueError, match="Invalid thinking_level"):
            client._build_payload(prompt="Test", thinking_level="NONE")

    def test_media_resolution_configurable(self, client):
        """media_resolution is passed through to generationConfig."""
        payload = client._build_payload(
            prompt="Test",
            media_resolution="MEDIA_RESOLUTION_LOW",
        )
        assert payload["generationConfig"]["mediaResolution"] == "MEDIA_RESOLUTION_LOW"

    def test_media_resolution_default_is_high(self, client):
        """Default media_resolution is MEDIA_RESOLUTION_HIGH."""
        payload = client._build_payload(prompt="Test")
        assert payload["generationConfig"]["mediaResolution"] == "MEDIA_RESOLUTION_HIGH"

    def test_response_schema_sets_mime_type(self, client):
        schema = {"type": "object", "properties": {"name": {"type": "string"}}}
        payload = client._build_payload(
            prompt="Extract",
            response_schema=schema,
        )
        gen_config = payload["generationConfig"]
        assert gen_config["responseMimeType"] == "application/json"
        assert gen_config["responseSchema"] == schema

    def test_no_response_schema_omits_mime_type(self, client):
        payload = client._build_payload(prompt="Test")
        assert "responseMimeType" not in payload["generationConfig"]
        assert "responseSchema" not in payload["generationConfig"]


class TestParseJsonResponse:

    def test_plain_json(self, client):
        raw = '{"questions": [{"text": "What is 2+2?"}]}'
        parsed = client._parse_json_response(raw)
        assert parsed["questions"][0]["text"] == "What is 2+2?"

    def test_json_with_markdown_fence(self, client):
        raw = '```json\n{"questions": []}\n```'
        parsed = client._parse_json_response(raw)
        assert parsed == {"questions": []}

    def test_json_with_plain_fence(self, client):
        raw = '```\n{"ok": true}\n```'
        parsed = client._parse_json_response(raw)
        assert parsed == {"ok": True}


class TestGenerate:

    def _make_success_response(self, text: str, thought_text: str | None = None) -> MagicMock:
        parts = []
        if thought_text is not None:
            parts.append({"text": thought_text, "thought": True})
        parts.append({"text": text})
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status.return_value = None
        resp.json.return_value = {
            "candidates": [{"content": {"parts": parts}, "finishReason": "STOP"}]
        }
        return resp

    def _make_error_response(self, status_code: int = 503) -> MagicMock:
        resp = MagicMock()
        resp.status_code = status_code
        resp.raise_for_status.side_effect = Exception("Service unavailable")
        return resp

    @pytest.mark.asyncio
    async def test_uses_shared_client_not_new_per_call(self, client):
        """generate() must use self._client (not create a new httpx.AsyncClient)."""
        success_resp = self._make_success_response("hello")
        client._client = AsyncMock()
        client._client.post = AsyncMock(return_value=success_resp)

        result = await client.generate("test prompt")
        assert result == "hello"
        # The shared client's post was called
        client._client.post.assert_called_once()

    @pytest.mark.asyncio
    async def test_returns_non_thought_text_part(self, client):
        """When thinking is on, skip thought parts and return last non-thought text."""
        resp = self._make_success_response("final answer", thought_text="my reasoning")
        client._client = AsyncMock()
        client._client.post = AsyncMock(return_value=resp)

        result = await client.generate("test")
        assert result == "final answer"

    @pytest.mark.asyncio
    async def test_fallback_chain_on_error(self, client):
        """Falls back through all models until one succeeds."""
        call_count = 0
        models_tried = []

        async def mock_post(url, **kwargs):
            nonlocal call_count
            call_count += 1
            model = url.split("/models/")[1].split(":")[0]
            models_tried.append(model)
            if call_count < 3:
                raise Exception("Service unavailable")
            return self._make_success_response("result")

        client._client = AsyncMock()
        client._client.post = mock_post

        result = await client.generate("test prompt")
        assert result == "result"
        assert len(models_tried) == 3

    @pytest.mark.asyncio
    async def test_all_models_fail_raises_runtime_error(self, client):
        """RuntimeError is raised when every model in the chain fails."""
        client._client = AsyncMock()
        client._client.post = AsyncMock(side_effect=Exception("boom"))

        with pytest.raises(RuntimeError, match="All Gemini models failed"):
            await client.generate("test")

    @pytest.mark.asyncio
    async def test_thinking_level_passed_to_payload(self, client):
        """generate() forwards thinking_level to _build_payload."""
        captured = {}

        async def mock_post(url, json=None, **kwargs):
            captured["payload"] = json
            return self._make_success_response("ok")

        client._client = AsyncMock()
        client._client.post = mock_post

        await client.generate("test", thinking_level="HIGH")
        assert captured["payload"]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "HIGH"

    @pytest.mark.asyncio
    async def test_media_resolution_passed_to_payload(self, client):
        """generate() forwards media_resolution to _build_payload."""
        captured = {}

        async def mock_post(url, json=None, **kwargs):
            captured["payload"] = json
            return self._make_success_response("ok")

        client._client = AsyncMock()
        client._client.post = mock_post

        await client.generate("test", media_resolution="MEDIA_RESOLUTION_LOW")
        assert captured["payload"]["generationConfig"]["mediaResolution"] == "MEDIA_RESOLUTION_LOW"

    @pytest.mark.asyncio
    async def test_system_prompt_in_system_instruction(self, client):
        """generate() puts system_prompt in systemInstruction, not in user parts."""
        captured = {}

        async def mock_post(url, json=None, **kwargs):
            captured["payload"] = json
            return self._make_success_response("ok")

        client._client = AsyncMock()
        client._client.post = mock_post

        await client.generate("test", system_prompt="Be concise")
        payload = captured["payload"]
        assert payload["systemInstruction"]["parts"][0]["text"] == "Be concise"
        # Not in user content
        user_texts = [
            p.get("text") for p in payload["contents"][0]["parts"] if "text" in p
        ]
        assert "Be concise" not in user_texts


class TestGenerateJson:

    @pytest.mark.asyncio
    async def test_returns_parsed_dict(self, client):
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status.return_value = None
        resp.json.return_value = {
            "candidates": [
                {"content": {"parts": [{"text": '{"key": "value"}'}]}, "finishReason": "STOP"}
            ]
        }
        client._client = AsyncMock()
        client._client.post = AsyncMock(return_value=resp)

        result = await client.generate_json("test")
        assert result == {"key": "value"}

    @pytest.mark.asyncio
    async def test_thinking_level_and_media_resolution_forwarded(self, client):
        captured = {}

        async def mock_post(url, json=None, **kwargs):
            captured["payload"] = json
            resp = MagicMock()
            resp.status_code = 200
            resp.raise_for_status.return_value = None
            resp.json.return_value = {
                "candidates": [
                    {"content": {"parts": [{"text": "{}"}]}, "finishReason": "STOP"}
                ]
            }
            return resp

        client._client = AsyncMock()
        client._client.post = mock_post

        await client.generate_json("test", thinking_level="MEDIUM", media_resolution="MEDIA_RESOLUTION_LOW")
        cfg = captured["payload"]["generationConfig"]
        assert cfg["thinkingConfig"]["thinkingLevel"] == "MEDIUM"
        assert cfg["mediaResolution"] == "MEDIA_RESOLUTION_LOW"


class TestGeminiCosts:

    def test_costs_are_per_million_tokens(self):
        from app.services.gemini_client import GEMINI_COSTS
        # Spot-check: gemini-3-flash-preview input should be 0.50 per 1M tokens
        assert GEMINI_COSTS["gemini-3-flash-preview"]["input"] == 0.50
        assert GEMINI_COSTS["gemini-3-flash-preview"]["output"] == 3.00
        assert GEMINI_COSTS["gemini-3.1-flash-lite-preview"]["input"] == 0.25
        assert GEMINI_COSTS["gemini-3.1-flash-lite-preview"]["output"] == 1.50
        assert GEMINI_COSTS["gemini-3.1-pro-preview"]["input"] == 2.00
        assert GEMINI_COSTS["gemini-3.1-pro-preview"]["output"] == 12.00
        assert GEMINI_COSTS["gemini-2.5-pro"]["input"] == 1.25
        assert GEMINI_COSTS["gemini-2.5-pro"]["output"] == 10.00
        assert GEMINI_COSTS["gemini-2.5-flash"]["input"] == 0.30
        assert GEMINI_COSTS["gemini-2.5-flash"]["output"] == 2.50
