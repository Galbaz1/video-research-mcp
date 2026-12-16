"""Public local-window requests and exact normalized cache contracts."""

import hashlib
import json
from unittest.mock import AsyncMock, MagicMock, patch

from google.genai import types
import pytest

from video_research_mcp.client import GeminiClient
from video_research_mcp.config import update_config
from video_research_mcp.tools.video import video_analyze
from video_research_mcp.video_window_metadata import normalize_window

SCHEMA = {"type": "object", "properties": {"summary": {"type": "string"}}}


@pytest.fixture
def transport(tmp_path, clean_config, mock_weaviate_disabled):
    """Replace only external SDK inference and retain real preparation/cache paths."""
    update_config(cache_dir=str(tmp_path / "cache"))
    client = MagicMock()

    async def stream(**kwargs):
        async def chunks():
            yield types.GenerateContentResponse(
                model_version=kwargs["model"] + "-test",
                usage_metadata=types.GenerateContentResponseUsageMetadata(total_token_count=15),
                candidates=[types.Candidate(finish_reason="STOP", content=types.Content(parts=[types.Part(
                    text=json.dumps({"summary": "provider fixture"})
                )]))]
            )
        return chunks()

    client.aio.models.generate_content_stream = AsyncMock(side_effect=stream)
    with (
        patch.object(GeminiClient, "get", return_value=client),
        patch("video_research_mcp.tools.video.prewarm_cache") as prewarm,
    ):
        yield client, prewarm


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [("27m", "28m", "1620.000s"), ("1h2m3.125s", "2h", "3723.125s"),
     (None, "0.001s", "0.000s")],
)
def test_ordered_durations_normalize_to_milliseconds(start, end, expected):
    metadata = normalize_window(0.5, start, end)
    assert metadata.start_offset == expected and metadata.fps == 0.5
    assert normalize_window(None, None, None) is None


@pytest.mark.parametrize("values", [
    (True, None, None), (float("nan"), None, None), (float("inf"), None, None),
    (0, None, None), (31, None, None), (1, "-1s", "2s"), (1, "1s", "1s"),
    (1, "2s", "1s"), (1, "NaNs", None), (1, "1s2m", None),
    (1, "", None), (1, "0.0001s", None), (1, "1" * 65 + "s", None),
])
def test_invalid_window_values_are_rejected(values):
    with pytest.raises(ValueError):
        normalize_window(*values)


async def test_actual_sdk_metadata_normalized_cache_and_original_timebase(tmp_path, transport):
    """GIVEN equivalent and changed windows THEN exact SDK semantics control cache reuse."""
    client, prewarm = transport
    source = tmp_path / "owned.mp4"
    source.write_bytes(b"owned SDK fixture; no factual inference")
    args = {"file_path": str(source), "output_schema": SCHEMA, "fps": 0.5}
    first = await video_analyze(**args, start_offset="1m", end_offset="61s",
                                output_fields=["summary"])
    alias = await video_analyze(**args, start_offset="60s", end_offset="1m1s")
    changed = await video_analyze(**args, start_offset="61s", end_offset="62s")
    dense = await video_analyze(**(args | {"fps": 1.0}), start_offset="1m", end_offset="61s")
    assert all("error" not in result for result in (first, alias, changed, dense))
    assert alias["cached"] is True
    assert client.aio.models.generate_content_stream.await_count == 3
    content = client.aio.models.generate_content_stream.call_args_list[0].kwargs["contents"]
    media = content.parts[0]
    assert media.inline_data.data == source.read_bytes()
    assert media.media_processing == types.MediaProcessing.STATIC
    assert media.video_metadata.model_dump(exclude_none=True) == {
        "fps": 0.5, "start_offset": "60.000s", "end_offset": "61.000s"
    }
    assert "do not reset the window start to zero" in content.parts[1].text
    assert first["source_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert first["analysis_window"]["observed_coverage"] == "unknown"
    assert first["analysis_window"]["watched_intervals"] == []
    prewarm.assert_not_called()


async def test_plain_window_dry_plan_exposes_full_payload_and_no_provider(tmp_path, transport):
    client, prewarm = transport
    source = tmp_path / "owned.mp4"
    source.write_bytes(b"owned planning fixture")
    result = await video_analyze(file_path=str(source), dry_run=True, fps=0.5,
                                 start_offset="1m", end_offset="2m")
    assert result["provider_calls"] == result["network_calls"] == 0
    payload = result["remote_payloads"][0]
    assert payload["source"]["bytes"] == source.stat().st_size
    assert payload["video_metadata"]["start_offset"] == "60.000s"
    assert result["analysis_window"]["observed_coverage"] == "unknown"
    client.aio.models.generate_content_stream.assert_not_awaited()
    prewarm.assert_not_called()


@pytest.mark.parametrize("options", [
    {"url": "https://youtu.be/abcdefghijk", "agentic": True, "start_offset": "1s"},
    {"url": "https://youtu.be/abcdefghijk", "agentic": True, "fps": 1},
    {"url": "https://youtu.be/abcdefghijk", "agentic": True, "execution_budget": {}},
    {"file_path": "/not-read.mp4", "agentic": True},
    {"file_path": "/not-read.mp4", "fps": 1, "execution_budget": {}},
    {"file_path": "/not-read.mp4", "start_offset": "2s", "end_offset": "1s"},
])
async def test_public_invalid_options_stop_before_source_or_sdk(transport, options):
    client, _ = transport
    result = await video_analyze(**options)
    assert "error" in result
    if options.get("agentic"):
        assert result["category"] == "API_INVALID_ARGUMENT"
    client.aio.models.generate_content_stream.assert_not_awaited()
    client.aio.files.upload.assert_not_called()


@pytest.fixture
def no_youtube_metadata():
    """Keep the optional YouTube Data API enrichment out of provider-request assertions."""
    with patch(
        "video_research_mcp.tools.video._youtube_metadata_pipeline",
        AsyncMock(return_value=(None, None)),
    ) as metadata:
        yield metadata


async def test_youtube_window_sends_static_offsets_with_medium_thinking(
    transport, no_youtube_metadata
):
    """GIVEN a YouTube URL with offsets THEN the URL part carries the clipped window."""
    client, prewarm = transport
    result = await video_analyze(
        url="https://youtu.be/pjdyNeccdpU", output_schema=SCHEMA,
        start_offset="18m", end_offset="22m30s",
    )
    assert "error" not in result
    request = client.aio.models.generate_content_stream.call_args.kwargs
    media = request["contents"].parts[0]
    assert media.file_data.mime_type == "video/mp4"
    assert media.media_processing == types.MediaProcessing.STATIC
    assert result["video_receipt"]["requested_processing"] == media.media_processing
    assert media.video_metadata.model_dump(exclude_none=True) == {
        "start_offset": "1080.000s", "end_offset": "1350.000s"
    }
    assert request["config"].thinking_config.thinking_level == types.ThinkingLevel.MEDIUM
    assert result["analysis_window"]["start_offset"] == "1080.000s"
    prewarm.assert_not_called()


async def test_agentic_youtube_request_sets_processing_and_mime(transport, no_youtube_metadata):
    """GIVEN agentic=True THEN the URL part requests AGENTIC with a MIME type, no clip."""
    client, _ = transport
    result = await video_analyze(
        url="https://youtu.be/pjdyNeccdpU", output_schema=SCHEMA, agentic=True
    )
    assert "error" not in result
    media = client.aio.models.generate_content_stream.call_args.kwargs["contents"].parts[0]
    assert media.media_processing == types.MediaProcessing.AGENTIC
    assert media.file_data.mime_type == "video/mp4"
    assert media.video_metadata is None


async def test_minimal_thinking_on_carbon_fails_before_any_call(transport, no_youtube_metadata):
    client, _ = transport
    update_config(default_model="gemini-4-carbon")
    result = await video_analyze(url="https://youtu.be/pjdyNeccdpU", thinking_level="minimal")
    assert "does not support minimal" in result["error"]
    no_youtube_metadata.assert_not_awaited()
    client.aio.models.generate_content_stream.assert_not_awaited()


async def test_isolated_model_and_real_receipt(tmp_path, transport, no_youtube_metadata):
    """Explicit requests cannot enrich with Flash, alter defaults or share cached answers."""
    import asyncio
    from video_research_mcp.config import get_config

    client, prewarm = transport
    source = tmp_path / "test.mp4"
    source.write_bytes(b"fixture")
    before = get_config().default_model
    models = ["gemini-4-neon", "gemini-4-hydrogen"]
    args = {"output_schema": SCHEMA, "file_path": str(source)}
    results = await asyncio.gather(*(video_analyze(**args, model=m) for m in models))
    for model, result in zip(models, results):
        receipt = result["video_receipt"]
        assert receipt["requested_processing"] == "STATIC"
        assert receipt["requested_model"] == model
        assert receipt["model_version"] == model + "-test"
        assert receipt["observed_coverage"] == "unknown"
        assert receipt["usage"]["total_token_count"] == 15
    again = await video_analyze(**args, model=models[0], output_fields=["summary"])
    assert again["cached"] and again["video_receipt"]["model_version"] == models[0] + "-test"
    assert client.aio.models.generate_content_stream.await_count == 2
    await video_analyze(url="https://youtu.be/pjdyNeccdpU", model=models[1],
                        output_schema=SCHEMA, agentic=True)
    no_youtube_metadata.assert_not_awaited()
    prewarm.assert_not_called()
    assert get_config().default_model == before


@pytest.mark.parametrize("model,level", [
    ("gemini-4-carbon", "xhigh"), ("gemini-4-neon", "minimal"),
    ("gemini-4-argon", "medium"), ("other", "high"),
])
async def test_unsupported_override_before_media(model, level, transport, no_youtube_metadata):
    result = await video_analyze(url="https://youtu.be/pjdyNeccdpU", model=model,
                                 thinking_level=level)
    assert "error" in result
    no_youtube_metadata.assert_not_awaited()
    transport[0].aio.models.generate_content_stream.assert_not_awaited()


async def test_agentic_plan_and_strict_boundary(transport, no_youtube_metadata):
    args = dict(url="https://youtu.be/pjdyNeccdpU", model="gemini-4-neon",
                thinking_level="xhigh", agentic=True)
    plan = await video_analyze(**args, dry_run=True)
    assert plan["models"] == ["gemini-4-neon"]
    assert plan["remote_payloads"][0]["media_processing"] == "AGENTIC"
    assert plan["provider_calls"] == plan["network_calls"] == 0
    assert "error" in await video_analyze(**args, strict_contract=True)
    no_youtube_metadata.assert_not_awaited()
    transport[0].aio.models.generate_content_stream.assert_not_awaited()


async def test_uncertain_stream_never_signals_retry(transport, no_youtube_metadata):
    client, _ = transport
    client.aio.models.generate_content_stream.side_effect = TimeoutError("deadline")
    result = await video_analyze(url="https://youtu.be/pjdyNeccdpU", agentic=True,
                                 model="gemini-4-carbon", thinking_level="high")
    assert "error" in result and result["retryable"] is False
    client.aio.models.generate_content_stream.assert_awaited_once()


@pytest.mark.parametrize("reason", ["MAX_TOKENS", "STOP", "timeout"])
async def test_stream_error_keeps_usage_and_version(transport, reason):
    client, _ = transport

    async def chunks():
        yield types.GenerateContentResponse(
            model_version="actual",
            usage_metadata=types.GenerateContentResponseUsageMetadata(total_token_count=12),
        )
        if reason == "timeout":
            raise TimeoutError("transport interrupted")
        yield types.GenerateContentResponse(candidates=[types.Candidate(
            finish_reason=reason, content=types.Content(parts=[types.Part(text="invalid JSON")])
        )])

    generate = AsyncMock(return_value=chunks())
    client.aio.models.generate_content_stream = generate
    result = await video_analyze(
        url="https://youtu.be/pjdyNeccdpU", output_schema=SCHEMA, model="gemini-4-neon"
    )
    assert "error" in result and not result["retryable"]
    receipt = result["video_receipt"]
    assert receipt["elapsed_seconds"] >= 0
    assert receipt["usage"] == {"total_token_count": 12}
    assert receipt["model_version"] == "actual"
    generate.assert_awaited_once()


async def test_legacy_custom_schema_cannot_supply_a_provider_receipt(tmp_path, transport):
    from video_research_mcp import cache

    client, _ = transport
    source = tmp_path / "owned.mp4"
    source.write_bytes(b"fixture")
    schema = {"type": "object", "properties": {"video_receipt": {"type": "object"}}}
    args = dict(file_path=str(source), fps=1, output_schema=schema, model="gemini-4-neon")
    with patch("video_research_mcp.tools.video_core.cache_save") as save:
        await video_analyze(**args)
    old = save.call_args.kwargs.copy()
    assert old["contract"].pop("video_receipt_version") == 1
    old["analysis"] = {"video_receipt": {"model_version": "model-written"}}
    cache.save(**old)
    assert cache.load(**{k: v for k, v in old.items() if k != "analysis"}) == old["analysis"]
    current = await video_analyze(**args)
    assert not current.get("cached")
    assert current["video_receipt"]["model_version"] == "gemini-4-neon-test"
    assert (await video_analyze(**args))["cached"]
    assert client.aio.models.generate_content_stream.await_count == 2
