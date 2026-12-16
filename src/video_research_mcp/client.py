"""Shared Gemini client singleton with thinking-level support."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, TypeAdapter

if TYPE_CHECKING:
    from google import genai
    from google.genai import types

from .config import VALID_THINKING_LEVELS, get_config, supports_sampling, validate_model_thinking
from .retry import with_retry

logger = logging.getLogger(__name__)


def _resolve_thinking_level(value: str) -> str:
    """Normalize and validate a thinking level string.

    Raises:
        ValueError: If the level is not in VALID_THINKING_LEVELS.
    """
    level = value.strip().lower()
    if level not in VALID_THINKING_LEVELS:
        allowed = ", ".join(sorted(VALID_THINKING_LEVELS))
        raise ValueError(f"Invalid thinking level '{value}'. Allowed: {allowed}")
    return level


_STREAM_TIMEOUT_MS = 600_000


def _record_usage(response: types.GenerateContentResponse, video_receipt: dict | None) -> None:
    """Retain the latest reported counters, even when the stream later fails."""
    from google.genai import types

    if video_receipt is not None:
        version = getattr(response, "model_version", None)
        usage = getattr(response, "usage_metadata", None)
        counts = (
            {
                name: value
                for name, value in usage.model_dump(exclude_none=True).items()
                if name.endswith("_token_count") and type(value) is int and value >= 0
            }
            if isinstance(usage, types.GenerateContentResponseUsageMetadata)
            else {}
        )
        video_receipt.update(
            model_version=version if isinstance(version, str) and version else None,
            usage=counts or None,
        )


async def _streamed(
    client: genai.Client, video_receipt: dict | None, **request: Any
) -> types.GenerateContentResponse:
    """Collect visible text and provider metadata across the full stream."""
    from google.genai import types

    response = types.GenerateContentResponse()
    text = []
    finish_reason = None
    deadline = asyncio.timeout(_STREAM_TIMEOUT_MS / 1000)
    try:
        async with deadline:
            async for chunk in await client.aio.models.generate_content_stream(**request):
                response.model_version = chunk.model_version or response.model_version
                response.usage_metadata = chunk.usage_metadata or response.usage_metadata
                response.prompt_feedback = chunk.prompt_feedback or response.prompt_feedback
                if not chunk.candidates:
                    continue
                candidate = chunk.candidates[0]
                finish_reason = candidate.finish_reason or finish_reason
                if candidate.content:
                    text.extend(
                        part.text
                        for part in candidate.content.parts or ()
                        if part.text and not part.thought
                    )
    except TimeoutError as exc:
        if deadline.expired():
            raise TimeoutError("Gemini stream deadline exceeded; provider outcome unknown") from exc
        raise
    finally:
        _record_usage(response, video_receipt)
    response.candidates = [
        types.Candidate(
            finish_reason=finish_reason,
            content=types.Content(role="model", parts=[types.Part(text="".join(text))]),
        )
    ]
    return response


class GeminiClient:
    """Process-wide Gemini client pool (one client per API key)."""

    _clients: dict[str, genai.Client] = {}

    @classmethod
    def get(cls, api_key: str | None = None) -> genai.Client:
        """Return (or create) the shared client for *api_key*."""
        from google import genai  # lazy — saves ~280ms at startup

        key = api_key or get_config().gemini_api_key or os.getenv("GEMINI_API_KEY", "")
        if not key:
            raise ValueError("No Gemini API key — set GEMINI_API_KEY or pass api_key explicitly")
        if key not in cls._clients:
            from google.genai import types

            client = genai.Client(
                api_key=key,
                http_options=types.HttpOptions(
                    # SDK 3 defaults to v1; agentic video processing exists only on v1beta.
                    api_version="v1beta",
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            )
            # Interactions launches have no idempotency key: keep them to one attempt.
            client.aio.interactions.sdk_configuration.retry_config = None
            client.interactions.sdk_configuration.retry_config = None
            cls._clients[key] = client
            logger.info("Created Gemini client")
        return cls._clients[key]

    @classmethod
    async def generate(
        cls,
        contents: Any,
        *,
        model: str | None = None,
        thinking_level: str | None = None,
        response_schema: dict | None = None,
        temperature: float | None = None,
        api_key: str | None = None,
        system_instruction: str | None = None,
        tools: list[types.Tool] | None = None,
        stream: bool = False,
        video_receipt: dict | None = None,
        **kwargs: Any,
    ) -> str:
        """Generate text via Gemini with thinking support and optional structured output.

        Builds a GenerateContentConfig from resolved model/thinking/temperature
        defaults, delegates to the async API with retry, and strips thinking
        parts from the response.

        Args:
            contents: Prompt contents (text, multimodal parts, or conversation history).
            model: Override model ID (defaults to config's default_model).
            thinking_level: Override thinking level (defaults to config's default).
            response_schema: JSON schema dict to constrain output format.
            temperature: Sampling override for compatible models; rejected by 3.6+ Flash.
            api_key: Explicit account credential for a frozen, bounded workflow.
            system_instruction: System-level instruction prepended to the prompt.
            tools: Gemini tool wiring (e.g. GoogleSearch, UrlContext).
            stream: Stream the response with a 10-minute deadline, for long video
                requests that would otherwise hit read timeouts. Streams use one
                submission. Execution budgets meter non-streamed calls.
            video_receipt: Optional destination for SDK-reported model version and
                token counts. Absent provider telemetry remains unknown.
            **kwargs: Forwarded to the underlying generate_content call.

        Returns:
            The model's text response with thinking parts stripped.
        """
        from google.genai import types  # lazy — saves ~160ms at startup

        cfg = get_config()
        resolved_model = model or cfg.default_model
        resolved_thinking = _resolve_thinking_level(thinking_level or cfg.default_thinking_level)
        validate_model_thinking(resolved_model, resolved_thinking)

        config = types.GenerateContentConfig(
            thinking_config=types.ThinkingConfig(thinking_level=resolved_thinking),
        )
        if supports_sampling(resolved_model):
            config.temperature = temperature if temperature is not None else cfg.default_temperature
        elif temperature is not None:
            raise ValueError(f"{resolved_model} does not support temperature")
        if system_instruction:
            config.system_instruction = system_instruction
        if response_schema:
            config.response_mime_type = "application/json"
            config.response_json_schema = response_schema
        if tools:
            config.tools = tools

        from .execution_budget import current_budget

        budget = current_budget()
        if budget or stream:
            config.automatic_continuation = False
        client = cls.get(api_key=api_key) if api_key is not None else cls.get()
        if budget:
            if system_instruction or tools or kwargs:
                raise ValueError(
                    "Bounded execution cannot count external tools, system context or SDK overrides"
                )
            response = await budget.generate(client, resolved_model, contents, config)
        elif stream:
            config.http_options = types.HttpOptions(
                timeout=_STREAM_TIMEOUT_MS,
                retry_options=types.HttpRetryOptions(attempts=1),
            )
            response = await _streamed(
                client,
                video_receipt,
                model=resolved_model,
                contents=contents,
                config=config,
                **kwargs,
            )
        else:
            from .job_execution import single_submission

            def request():
                return client.aio.models.generate_content(
                    model=resolved_model,
                    contents=contents,
                    config=config,
                    **kwargs,
                )

            response = await (request() if single_submission.get() else with_retry(request))

        if budget or not stream:
            _record_usage(response, video_receipt)
        candidate = response.candidates[0] if response.candidates else None
        if budget and candidate and candidate.finish_reason == types.FinishReason.CONTINUATION:
            raise ValueError("Bounded generation incomplete: CONTINUATION")
        if stream:
            feedback = response.prompt_feedback
            blocked = feedback.block_reason if feedback else None
            if blocked and blocked != types.BlockedReason.BLOCKED_REASON_UNSPECIFIED:
                raise ValueError(f"Gemini blocked the stream: {blocked.value}")
            if not candidate or candidate.finish_reason != types.FinishReason.STOP:
                reason = (candidate and candidate.finish_reason) or "no finish reason"
                raise ValueError(f"Gemini stream incomplete: {reason}")

        # Strip thinking parts — only return user-visible text
        content = candidate.content if candidate else None
        parts = (content.parts or []) if content else []
        text_parts = [p.text for p in parts if p.text and not getattr(p, "thought", False)]
        if stream and not text_parts:
            raise ValueError("Gemini stream stopped without visible output")
        return "\n".join(text_parts) if text_parts else (response.text or "")

    @classmethod
    async def generate_structured(
        cls,
        contents: Any,
        *,
        schema: type[BaseModel],
        model: str | None = None,
        thinking_level: str | None = None,
        system_instruction: str | None = None,
        tools: list[types.Tool] | None = None,
        **kwargs: Any,
    ) -> BaseModel:
        """Generate and validate into a Pydantic model via response_json_schema.

        Delegates to ``generate()`` with the model's JSON schema, then
        deserialises the response text into a validated Pydantic instance.

        Args:
            contents: Prompt contents (text, multimodal, or history).
            schema: Pydantic model class defining the expected output shape.
            model: Override model ID.
            thinking_level: Override thinking level.
            system_instruction: System-level instruction for the model.
            tools: Gemini tool wiring (e.g. GoogleSearch, UrlContext).
            **kwargs: Forwarded to ``generate()``.

        Returns:
            Validated Pydantic model instance.
        """
        raw = await cls.generate(
            contents,
            model=model,
            thinking_level=thinking_level,
            system_instruction=system_instruction,
            tools=tools,
            response_schema=schema.model_json_schema(),
            **kwargs,
        )
        return schema.model_validate_json(raw)

    @classmethod
    async def generate_json_validated(
        cls,
        contents: Any,
        *,
        schema: type[BaseModel] | dict,
        model: str | None = None,
        thinking_level: str | None = None,
        system_instruction: str | None = None,
        strict: bool = False,
        **kwargs: Any,
    ) -> dict:
        """Generate JSON and validate against a Pydantic model or JSON Schema dict.

        Dual-path validation:
        - Pydantic model: uses TypeAdapter for zero-dependency validation.
        - dict (JSON Schema): lazy-imports jsonschema; skips on ImportError.

        Args:
            contents: Prompt contents.
            schema: Pydantic model class or JSON Schema dict.
            model: Override model ID.
            thinking_level: Override thinking level.
            system_instruction: System instruction.
            strict: True = raise on failure; False = log warning, return unvalidated.
            **kwargs: Forwarded to generate().

        Returns:
            Parsed and optionally validated dict.

        Raises:
            ValueError: If strict=True and validation fails.
        """
        if isinstance(schema, type) and issubclass(schema, BaseModel):
            response_schema = schema.model_json_schema()
        else:
            response_schema = schema

        raw = await cls.generate(
            contents,
            model=model,
            thinking_level=thinking_level,
            system_instruction=system_instruction,
            response_schema=response_schema,
            **kwargs,
        )

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            if strict:
                raise ValueError(f"Gemini returned non-JSON: {raw[:200]!r}") from exc
            logger.warning("generate_json_validated: non-JSON response, returning raw")
            return {"raw": raw}

        # Pydantic path: validate and return coerced output
        if isinstance(schema, type) and issubclass(schema, BaseModel):
            try:
                validated = TypeAdapter(schema).validate_python(parsed)
                return validated.model_dump() if hasattr(validated, "model_dump") else parsed
            except Exception as exc:
                if strict:
                    raise ValueError(f"Schema validation failed: {exc}") from exc
                logger.warning("generate_json_validated: validation failed: %s", exc)
                return parsed

        # Dict (JSON Schema) path: validate in-place, return parsed
        try:
            import jsonschema

            jsonschema.validate(parsed, schema)
        except ImportError:
            if strict:
                raise ValueError("jsonschema package required for strict dict schema validation")
            logger.debug("jsonschema not installed, skipping dict schema validation")
        except Exception as exc:
            if strict:
                raise ValueError(f"Schema validation failed: {exc}") from exc
            logger.warning("generate_json_validated: validation failed: %s", exc)

        return parsed

    @classmethod
    async def close_all(cls) -> int:
        """Shut down all shared clients. Returns count closed."""
        count = 0
        for key, client in list(cls._clients.items()):
            try:
                await client.aio.close()
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass
            count += 1
        cls._clients.clear()
        logger.info("Closed %d Gemini client(s)", count)
        return count
