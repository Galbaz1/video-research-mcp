"""Current model request contracts using concrete Google GenAI SDK responses."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.genai import types
from pydantic import BaseModel

from video_research_mcp.client import GeminiClient
from video_research_mcp.config import ServerConfig
from video_research_mcp.execution_budget import ExecutionBudget
from video_research_mcp.models.execution import ExecutionLimits


@pytest.fixture()
def sdk_client(clean_config, monkeypatch):
    """Mock only the external SDK transport, keeping request construction real."""
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_THINKING_LEVEL", raising=False)
    response = types.GenerateContentResponse(candidates=[types.Candidate(
        content=types.Content(role="model", parts=[
            types.Part(text="Thinking summary", thought=True),
            types.Part(text="Answer", thought_signature=b"signature"),
        ]),
    )])
    client = MagicMock()
    client.aio.models.generate_content = AsyncMock(return_value=response)
    with patch.object(GeminiClient, "get", return_value=client):
        yield client


class TestCurrentModelContract:
    async def test_current_flash_omits_sampling_and_strips_thoughts(self, sdk_client):
        """GIVEN latest Flash WHEN generating THEN request is valid and only answer is returned."""
        text = await GeminiClient.generate("Prompt")
        request = sdk_client.aio.models.generate_content.call_args.kwargs
        config = request["config"].model_dump(exclude_none=True)

        assert request["model"] == "gemini-3.8-flash"
        assert config == {"thinking_config": {"thinking_level": types.ThinkingLevel.MEDIUM}}
        assert text == "Answer"

    async def test_minimal_fails_before_request_for_current_flash(self, sdk_client):
        with pytest.raises(ValueError, match="does not support minimal"):
            await GeminiClient.generate("Prompt", thinking_level="minimal")
        sdk_client.aio.models.generate_content.assert_not_called()

    async def test_explicit_sampling_fails_before_request(self, sdk_client):
        with pytest.raises(ValueError, match="does not support temperature"):
            await GeminiClient.generate("Prompt", temperature=0.7)
        sdk_client.aio.models.generate_content.assert_not_called()

    async def test_compatible_explicit_model_retains_sampling(self, sdk_client):
        await GeminiClient.generate(
            "Prompt", model="gemini-3.5-flash-lite", thinking_level="minimal", temperature=0.7,
        )
        config = sdk_client.aio.models.generate_content.call_args.kwargs["config"]
        assert config.temperature == 0.7
        assert config.thinking_config.thinking_level == types.ThinkingLevel.MINIMAL

    async def test_blocked_candidate_with_no_content_returns_empty_text(self, sdk_client):
        sdk_client.aio.models.generate_content.return_value = types.GenerateContentResponse(
            candidates=[types.Candidate(finish_reason="SAFETY")],
        )
        assert await GeminiClient.generate("Prompt") == ""

    async def test_structured_output_passes_schema_and_validates(self, sdk_client):
        class Output(BaseModel):
            answer: str

        sdk_client.aio.models.generate_content.return_value = types.GenerateContentResponse(
            candidates=[types.Candidate(content=types.Content(role="model", parts=[
                types.Part(text='{"answer": "valid"}'),
            ]))],
        )
        result = await GeminiClient.generate_structured("Prompt", schema=Output)
        config = sdk_client.aio.models.generate_content.call_args.kwargs["config"]
        assert result.answer == "valid"
        assert config.response_json_schema == Output.model_json_schema()
        assert config.response_mime_type == "application/json"

    def test_config_rejects_invalid_model_thinking_combination(self):
        with pytest.raises(ValueError, match="does not support minimal"):
            ServerConfig(default_thinking_level="minimal")


GEMINI_4 = ["gemini-4-carbon", "gemini-4-argon", "gemini-4-hydrogen"]


class TestGemini4Contract:
    @pytest.mark.parametrize("model", GEMINI_4)
    async def test_gemini_4_omits_sampling_and_rejects_minimal(self, sdk_client, model):
        """GIVEN a Gemini 4 model THEN no temperature is sent and minimal fails before SDK."""
        await GeminiClient.generate("Prompt", model=model)
        config = sdk_client.aio.models.generate_content.call_args.kwargs["config"]
        assert config.temperature is None
        with pytest.raises(ValueError, match="does not support temperature"):
            await GeminiClient.generate("Prompt", model=model, temperature=0.7)
        with pytest.raises(ValueError, match="does not support minimal"):
            await GeminiClient.generate("Prompt", model=model, thinking_level="minimal")
        assert sdk_client.aio.models.generate_content.await_count == 1

    @pytest.mark.parametrize("model", GEMINI_4)
    def test_gemini_4_config_rejects_minimal(self, model):
        with pytest.raises(ValueError, match="does not support minimal"):
            ServerConfig(default_model=model, default_thinking_level="minimal")

    def test_best_preset_uses_carbon(self):
        from video_research_mcp.config import MODEL_PRESETS, supports_explicit_cache

        assert MODEL_PRESETS["best"]["default_model"] == "gemini-4-carbon"
        assert "Carbon" in MODEL_PRESETS["best"]["label"]
        assert not any(supports_explicit_cache(model) for model in GEMINI_4)
        assert supports_explicit_cache("gemini-3.8-flash")


class TestStreaming:
    async def test_stream_joins_visible_chunks_with_a_long_deadline(self, sdk_client):
        """A usage-only last chunk preserves earlier output and the reported model."""

        def chunk(*parts):
            return types.GenerateContentResponse(
                candidates=[types.Candidate(content=types.Content(role="model", parts=list(parts)))]
            )

        async def stream(**kwargs):
            async def chunks():
                first = chunk(types.Part(text="plan", thought=True))
                first.model_version = "gemini-4-neon-actual"
                yield first
                yield chunk(types.Part(text='{"answer": "va'))
                final = chunk(types.Part(text='lid"}'))
                final.candidates[0].finish_reason = types.FinishReason.STOP
                yield final
                yield types.GenerateContentResponse(
                    usage_metadata=types.GenerateContentResponseUsageMetadata(
                        prompt_token_count=100,
                        candidates_token_count=5,
                        thoughts_token_count=9,
                        cached_content_token_count=0,
                        tool_use_prompt_token_count=10,
                        total_token_count=124,
                    ),
                )

            return chunks()

        sdk_client.aio.models.generate_content_stream = AsyncMock(side_effect=stream)
        receipt = {}
        result = await GeminiClient.generate_json_validated(
            "Prompt",
            schema={"type": "object", "properties": {"answer": {"type": "string"}}},
            stream=True,
            video_receipt=receipt,
        )
        config = sdk_client.aio.models.generate_content_stream.call_args.kwargs["config"]
        assert result == {"answer": "valid"}
        assert receipt == {
            "model_version": "gemini-4-neon-actual",
            "usage": {
                "prompt_token_count": 100,
                "candidates_token_count": 5,
                "thoughts_token_count": 9,
                "cached_content_token_count": 0,
                "tool_use_prompt_token_count": 10,
                "total_token_count": 124,
            },
        }
        assert config.http_options.timeout == 600_000
        assert config.http_options.retry_options.attempts == 1
        assert config.automatic_continuation is False
        sdk_client.aio.models.generate_content.assert_not_called()

    @pytest.mark.parametrize("reason", [None, "MAX_TOKENS", "CONTINUATION", "SAFETY"])
    async def test_stream_rejects_output_without_successful_finish(self, sdk_client, reason):
        async def chunks():
            yield types.GenerateContentResponse(
                candidates=[
                    types.Candidate(
                        finish_reason=reason,
                        content=types.Content(parts=[types.Part(text='{"looks_complete": true}')]),
                    )
                ]
            )

        sdk_client.aio.models.generate_content_stream = AsyncMock(return_value=chunks())
        with pytest.raises(ValueError, match=reason or "no finish reason"):
            await GeminiClient.generate("Prompt", stream=True)
        sdk_client.aio.models.generate_content_stream.assert_awaited_once()

    async def test_stream_transport_timeout_is_not_retried(self, sdk_client):
        async def chunks():
            yield types.GenerateContentResponse()
            raise TimeoutError("Gemini read timeout")

        sdk_client.aio.models.generate_content_stream = AsyncMock(return_value=chunks())
        with pytest.raises(TimeoutError, match="read timeout"):
            await GeminiClient.generate("Prompt", stream=True)
        sdk_client.aio.models.generate_content_stream.assert_awaited_once()

    async def test_stream_deadline_covers_iteration(self, sdk_client, monkeypatch):
        monkeypatch.setattr("video_research_mcp.client._STREAM_TIMEOUT_MS", 10)

        async def chunks():
            yield types.GenerateContentResponse()
            await asyncio.Event().wait()

        sdk_client.aio.models.generate_content_stream = AsyncMock(return_value=chunks())
        with pytest.raises(TimeoutError, match="deadline"):
            await asyncio.wait_for(GeminiClient.generate("Prompt", stream=True), timeout=1)
        sdk_client.aio.models.generate_content_stream.assert_awaited_once()

    async def test_bounded_structured_generation_receipt_keeps_missing_fields_unknown(
        self,
        sdk_client,
    ):
        class Output(BaseModel):
            answer: str

        sdk_client.aio.models.count_tokens = AsyncMock(
            return_value=types.CountTokensResponse(total_tokens=50),
        )
        sdk_client.aio.models.generate_content.return_value = types.GenerateContentResponse(
            candidates=[
                types.Candidate(
                    content=types.Content(
                        parts=[
                            types.Part(text='{"answer": "valid"}'),
                        ]
                    ),
                    finish_reason="STOP",
                )
            ],
            usage_metadata=types.GenerateContentResponseUsageMetadata(total_token_count=60),
        )
        limits = ExecutionLimits(
            max_calls=2,
            max_tokens=1024,
            max_output_tokens=64,
            max_frames=2,
            max_windows=2,
            start_ms=0,
            end_ms=1000,
            fps=1,
        )
        receipt = {}
        with ExecutionBudget(limits).activate():
            result = await GeminiClient.generate_structured(
                "Prompt",
                schema=Output,
                stream=True,
                video_receipt=receipt,
            )
        assert result.answer == "valid"
        assert receipt == {"model_version": None, "usage": {"total_token_count": 60}}
        config = sdk_client.aio.models.generate_content.call_args.kwargs["config"]
        assert config.automatic_continuation is False

    def test_shared_client_uses_v1beta(self, monkeypatch):
        """GIVEN SDK 3 (default v1) THEN the shared client keeps v1beta for agentic video."""
        from google import genai

        captured = {}
        monkeypatch.setattr(GeminiClient, "_clients", {})
        monkeypatch.setattr(
            genai, "Client", lambda **kwargs: captured.update(kwargs) or MagicMock()
        )
        GeminiClient.get("fixture-key")
        assert captured["http_options"].api_version == "v1beta"


async def test_budgeted_induction_never_accepts_continuation_as_final(sdk_client):
    from video_research_mcp.video_memory.av_build import InduceOptions, ProviderFailure, induce

    sdk_client.aio.models.count_tokens = AsyncMock(
        return_value=types.CountTokensResponse(total_tokens=5)
    )
    generate = sdk_client.aio.models.generate_content
    generate.return_value = types.GenerateContentResponse(
        candidates=[types.Candidate(
            finish_reason="CONTINUATION", continuation_token=b"unfinished",
            content=types.Content(parts=[types.Part(text='{"facts":[]}')]),
        )],
        usage_metadata=types.GenerateContentResponseUsageMetadata(total_token_count=12),
    )
    with pytest.raises(ProviderFailure) as failure:
        await induce(InduceOptions(authorize_provider_calls=True), [("facts", {"r1"})])
    assert "CONTINUATION" in str(failure.value.__cause__)
    assert failure.value.report["costs"]["induction"]["measured_total_tokens"] == 12
    assert generate.call_args.kwargs["config"].automatic_continuation is False
    generate.assert_awaited_once()
