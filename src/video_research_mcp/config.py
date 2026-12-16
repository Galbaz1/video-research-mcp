"""Server configuration via environment variables."""

from __future__ import annotations

import logging
import json
import os
from ipaddress import ip_address
from urllib.parse import urlparse
from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from .models.vision import VisionBackend
from .models.text_provider import TextBackend
from .models.segmentation import SegmentationService
from .models.transcript import ASRService
from .models.ingestion_service import DoclingService

logger = logging.getLogger(__name__)

VALID_THINKING_LEVELS = {"minimal", "low", "medium", "high", "xhigh"}
# Models that ignore temperature/top_p/top_k and reject minimal thinking.
_FIXED_SAMPLING_MODELS = {
    "gemini-3.6-flash", "gemini-3.7-flash", "gemini-3.8-flash", "gemini-flash-latest",
}


def supports_sampling(model: str) -> bool:
    """Return whether the configured model accepts sampling parameters."""
    model = model.removeprefix("models/")
    return not model.startswith("gemini-4-") and model not in _FIXED_SAMPLING_MODELS


def supports_explicit_cache(model: str) -> bool:
    """Return whether the model accepts explicit context caches (caches.create)."""
    return not model.removeprefix("models/").startswith("gemini-4-")


def validate_model_thinking(model: str, level: str) -> None:
    """Reject unsupported thinking levels before making a billable request."""
    model = model.removeprefix("models/")
    if level == "xhigh" and not model.startswith(("gemini-4-neon", "gemini-4-hydrogen")):
        raise ValueError(f"{model} does not support xhigh thinking")
    if level == "minimal" and (
        not supports_sampling(model) or model.startswith("gemini-3.1-pro-")
    ):
        raise ValueError(f"{model} does not support minimal thinking; use low, medium, or high")


MODEL_PRESETS: dict[str, dict[str, str]] = {
    "best": {
        "default_model": "gemini-4-carbon",
        "flash_model": "gemini-3.8-flash",
        "label": "Reasoning — Gemini 4 Carbon + 3.8 Flash",
    },
    "stable": {
        "default_model": "gemini-3.8-flash",
        "flash_model": "gemini-3.8-flash",
        "label": "Stable — 3.8 Flash for all tasks",
    },
    "budget": {
        "default_model": "gemini-3.5-flash-lite",
        "flash_model": "gemini-3.5-flash-lite",
        "label": "Budget — 3.5 Flash-Lite for all tasks",
    },
}


def _is_env_placeholder(value: str) -> bool:
    """Return True when *value* looks like an unresolved shell placeholder."""
    if value.startswith("${") and value.endswith("}"):
        inner = value[2:-1].strip()
        if ":-" in inner:
            inner = inner.split(":-", 1)[0].strip()
        return bool(inner) and all(ch.isalnum() or ch == "_" for ch in inner)
    if value.startswith("$"):
        inner = value[1:].strip()
        return bool(inner) and all(ch.isalnum() or ch == "_" for ch in inner)
    return False


def _normalize_weaviate_url(raw: str) -> str:
    """Normalize WEAVIATE_URL from env.

    Accepts bare hostnames by adding a default scheme:
    - local/private hosts -> ``http://``
    - everything else -> ``https://``

    Unresolved placeholder values (``${WEAVIATE_URL}``) are treated as unset.
    """
    value = raw.strip()
    if not value or _is_env_placeholder(value):
        return ""

    if "://" in value:
        return value

    host = (urlparse(f"//{value}").hostname or "").lower()
    if not host:
        return ""

    is_local_or_private = host == "localhost"
    if not is_local_or_private:
        try:
            ip = ip_address(host)
            is_local_or_private = ip.is_loopback or ip.is_private
        except ValueError:
            is_local_or_private = False

    scheme = "http" if is_local_or_private else "https"
    normalized = f"{scheme}://{value}"

    # Defensive: if parsing still yields no host, disable instead of crashing later.
    return normalized if urlparse(normalized).hostname else ""


def _resolve_tracing_enabled(flag_value: str, tracking_uri: str) -> bool:
    """Derive tracing_enabled from env vars.

    - ``GEMINI_TRACING_ENABLED=false`` → always disabled (explicit opt-out).
    - ``GEMINI_TRACING_ENABLED=true`` → enabled only if ``MLFLOW_TRACKING_URI`` is set.
    - Empty flag → enabled when ``MLFLOW_TRACKING_URI`` is non-empty.
    """
    if flag_value.lower() == "false":
        return False
    return bool(tracking_uri)


def _extended_env(local_file_access_root: str, vectorizer: str) -> dict:
    """Read existing document/media, optional service and operator settings."""
    return dict(
        doc_max_download_bytes=int(os.getenv("DOC_MAX_DOWNLOAD_BYTES", str(50 * 1024 * 1024))),
        media_max_input_bytes=int(os.getenv("MEDIA_MAX_INPUT_BYTES", str(512 * 1024 * 1024))),
        media_acquire_timeout_seconds=float(os.getenv("MEDIA_ACQUIRE_TIMEOUT_SECONDS", "120")),
        media_cookies_file=os.getenv("MEDIA_COOKIES_FILE", ""),
        vision_backends=json.loads(os.getenv("VISION_BACKENDS_JSON", "{}")),
        segmentation_services=json.loads(os.getenv("SEGMENTATION_SERVICES_JSON", "{}")),
        asr_service=json.loads(os.getenv("ASR_SERVICE_JSON", "null")),
        docling_service=json.loads(os.getenv("DOCLING_SERVICE_JSON", "null")),
        text_backends=json.loads(os.getenv("TEXT_BACKENDS_JSON", "{}")),
        search_backends=json.loads(os.getenv("SEARCH_BACKENDS_JSON", "[]")),
        twelvelabs_enabled=os.getenv("TWELVELABS_ENABLED", "").lower() in ("1", "true", "yes"),
        mhs_mode=os.getenv("MHS_MODE", "disabled"),
        mhs_authority_file=os.getenv("MHS_AUTHORITY_FILE", ""),
        research_document_max_sources=int(os.getenv("RESEARCH_DOCUMENT_MAX_SOURCES", "12")),
        research_document_phase_concurrency=int(os.getenv("RESEARCH_DOCUMENT_PHASE_CONCURRENCY", "4")),
        local_file_access_root=local_file_access_root,
        deep_research_agent=os.getenv("DEEP_RESEARCH_AGENT", "deep-research-preview-04-2026"),
        weaviate_vectorizer=vectorizer,
        weaviate_auto_migrate=os.getenv("WEAVIATE_AUTO_MIGRATE", "").lower() in ("1", "true", "yes"),
        infra_mutations_enabled=os.getenv("INFRA_MUTATIONS_ENABLED", "").lower() in ("1", "true", "yes"),
        infra_admin_token=os.getenv("INFRA_ADMIN_TOKEN", ""),
        s2_api_key=os.environ.get("S2_API_KEY", os.environ.get("SEMANTIC_SCHOLAR_API_KEY", "")),
    )


class ServerConfig(BaseModel):
    """Runtime configuration resolved from environment."""

    gemini_api_key: str = Field(default="")
    default_model: str = Field(default="gemini-3.8-flash")
    flash_model: str = Field(default="gemini-3.8-flash")
    default_thinking_level: str = Field(default="medium")
    default_temperature: float = Field(default=1.0)
    cache_dir: str = Field(default="")
    cache_ttl_days: int = Field(default=30)
    max_sessions: int = Field(default=50)
    session_timeout_hours: int = Field(default=2)
    session_max_turns: int = Field(default=24)
    session_context_token_budget: int = Field(default=32768, ge=1024, le=1048576)
    session_recent_turns: int = Field(default=2, ge=1, le=24)
    retry_max_attempts: int = Field(default=3)
    retry_base_delay: float = Field(default=1.0)
    retry_max_delay: float = Field(default=60.0)
    youtube_api_key: str = Field(default="")
    session_db_path: str = Field(default="")
    weaviate_url: str = Field(default="")
    weaviate_api_key: str = Field(default="")
    weaviate_enabled: bool = Field(default=False)
    reranker_enabled: bool = Field(default=False)
    reranker_provider: str = Field(default="cohere")
    flash_summarize: bool = Field(default=True)
    context_cache_ttl_seconds: int = Field(default=3600)
    clear_cache_on_shutdown: bool = Field(default=False)
    tracing_enabled: bool = Field(default=False)
    mlflow_tracking_uri: str = Field(default="")
    mlflow_experiment_name: str = Field(default="video-research-mcp")
    doc_max_download_bytes: int = Field(default=50 * 1024 * 1024)
    media_max_input_bytes: int = Field(default=512 * 1024 * 1024, ge=1)
    media_acquire_timeout_seconds: float = Field(default=120, ge=1, le=3600)
    media_cookies_file: str = Field(default="")
    vision_backends: dict[str, VisionBackend] = Field(default_factory=dict)
    segmentation_services: dict[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")], SegmentationService] = Field(default_factory=dict, max_length=8)
    asr_service: ASRService | None = None
    docling_service: DoclingService | None = None
    text_backends: dict[Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")], TextBackend] = Field(default_factory=dict, max_length=32)
    search_backends: list[Literal["serper", "tavily", "exa", "serply"]] = Field(default_factory=list, max_length=4)
    twelvelabs_enabled: bool = Field(default=False)
    mhs_mode: Literal["disabled", "simulator"] = Field(default="disabled")
    mhs_authority_file: str = Field(default="")
    research_document_max_sources: int = Field(default=12)
    research_document_phase_concurrency: int = Field(default=4)
    local_file_access_root: str = Field(default="")
    deep_research_agent: str = Field(default="deep-research-preview-04-2026")
    weaviate_vectorizer: str = Field(default="openai")
    weaviate_auto_migrate: bool = Field(default=False)
    infra_mutations_enabled: bool = Field(default=False)
    infra_admin_token: str = Field(default="")
    s2_api_key: str = Field(default="")

    @field_validator("default_thinking_level")
    @classmethod
    def validate_thinking_level(cls, value: str) -> str:
        level = value.strip().lower()
        if level not in VALID_THINKING_LEVELS:
            allowed = ", ".join(sorted(VALID_THINKING_LEVELS))
            raise ValueError(f"Invalid thinking level '{value}'. Allowed: {allowed}")
        return level

    @model_validator(mode="after")
    def validate_model_configuration(self) -> ServerConfig:
        """Check thinking support for the selected default model."""
        validate_model_thinking(self.default_model, self.default_thinking_level)
        return self

    @field_validator(
        "cache_ttl_days",
        "max_sessions",
        "session_timeout_hours",
        "session_max_turns",
        "context_cache_ttl_seconds",
        "research_document_max_sources",
        "research_document_phase_concurrency",
    )
    @classmethod
    def validate_positive_ints(cls, value: int) -> int:
        if value < 1:
            raise ValueError("Configuration values must be >= 1")
        return value

    @field_validator("retry_max_attempts")
    @classmethod
    def validate_retry_max_attempts(cls, value: int) -> int:
        if value < 1:
            raise ValueError("retry_max_attempts must be >= 1")
        return value

    @field_validator("retry_base_delay", "retry_max_delay")
    @classmethod
    def validate_retry_delays(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("Retry delay must be > 0")
        return value

    @field_validator("weaviate_vectorizer")
    @classmethod
    def validate_weaviate_vectorizer(cls, value: str) -> str:
        v = value.strip().lower()
        if v not in ("openai", "weaviate", "ollama"):
            raise ValueError(f"WEAVIATE_VECTORIZER must be 'openai', 'weaviate', or 'ollama', got '{value}'")
        return v

    @field_validator("search_backends")
    @classmethod
    def unique_search_backends(cls, value):
        """Reject ambiguous repeated providers in the operator allowlist."""
        if len(value) != len(set(value)):
            raise ValueError("Configured search backends must be unique")
        return value

    @field_validator("reranker_provider")
    @classmethod
    def selected_reranker(cls, value):
        """The existing configured reranker implements Cohere only."""
        if value != "cohere":
            raise ValueError("RERANKER_PROVIDER supports cohere only")
        return value

    @field_validator("deep_research_agent")
    @classmethod
    def validate_deep_research_agent(cls, value: str) -> str:
        v = value.strip()
        if not v:
            raise ValueError("DEEP_RESEARCH_AGENT must not be empty")
        return v

    @classmethod
    def from_env(cls) -> ServerConfig:
        """Build config from environment variables."""
        from pathlib import Path

        cache_default = str(Path.home() / ".cache" / "video-research-mcp")
        local_file_access_root = os.getenv("LOCAL_FILE_ACCESS_ROOT", "").strip()
        if local_file_access_root:
            local_file_access_root = str(Path(local_file_access_root).expanduser().resolve())
        weaviate_url = _normalize_weaviate_url(os.getenv("WEAVIATE_URL", ""))
        _cohere_key = os.environ.get("COHERE_API_KEY", "")
        _reranker_flag = os.getenv("RERANKER_ENABLED", "").lower()
        _vectorizer_flag = os.getenv("WEAVIATE_VECTORIZER", "").strip().lower()
        _has_openai = bool(os.environ.get("OPENAI_API_KEY", ""))
        return cls(
            gemini_api_key=os.getenv("GEMINI_API_KEY", ""),
            default_model=os.getenv("GEMINI_MODEL", "gemini-3.8-flash"),
            flash_model=os.getenv("GEMINI_FLASH_MODEL", "gemini-3.8-flash"),
            default_thinking_level=os.getenv("GEMINI_THINKING_LEVEL", "medium"),
            default_temperature=float(os.getenv("GEMINI_TEMPERATURE", "1.0")),
            cache_dir=os.getenv("GEMINI_CACHE_DIR", cache_default),
            cache_ttl_days=int(os.getenv("GEMINI_CACHE_TTL_DAYS", "30")),
            max_sessions=int(os.getenv("GEMINI_MAX_SESSIONS", "50")),
            session_timeout_hours=int(os.getenv("GEMINI_SESSION_TIMEOUT_HOURS", "2")),
            session_max_turns=int(os.getenv("GEMINI_SESSION_MAX_TURNS", "24")),
            session_context_token_budget=int(os.getenv("GEMINI_SESSION_CONTEXT_TOKEN_BUDGET", "32768")),
            session_recent_turns=int(os.getenv("GEMINI_SESSION_RECENT_TURNS", "2")),
            retry_max_attempts=int(os.getenv("GEMINI_RETRY_MAX_ATTEMPTS", "3")),
            retry_base_delay=float(os.getenv("GEMINI_RETRY_BASE_DELAY", "1.0")),
            retry_max_delay=float(os.getenv("GEMINI_RETRY_MAX_DELAY", "60.0")),
            youtube_api_key=os.getenv("YOUTUBE_API_KEY", ""),
            session_db_path=os.getenv("GEMINI_SESSION_DB", ""),
            weaviate_url=weaviate_url,
            weaviate_api_key=os.getenv("WEAVIATE_API_KEY", ""),
            weaviate_enabled=bool(weaviate_url),
            reranker_enabled=(
                _reranker_flag == "true"
                or (bool(_cohere_key) and _reranker_flag != "false")
            ),
            reranker_provider=os.getenv("RERANKER_PROVIDER", "cohere"),
            flash_summarize=os.getenv("FLASH_SUMMARIZE", "true").lower() != "false",
            context_cache_ttl_seconds=int(os.getenv("GEMINI_CONTEXT_CACHE_TTL", "3600")),
            clear_cache_on_shutdown=os.getenv("CLEAR_CACHE_ON_SHUTDOWN", "").lower() in ("1", "true", "yes"),
            tracing_enabled=_resolve_tracing_enabled(
                os.getenv("GEMINI_TRACING_ENABLED", ""),
                os.getenv("MLFLOW_TRACKING_URI", ""),
            ),
            mlflow_tracking_uri=os.getenv("MLFLOW_TRACKING_URI", ""),
            mlflow_experiment_name=os.getenv("MLFLOW_EXPERIMENT_NAME", "video-research-mcp"),
            **_extended_env(local_file_access_root, _vectorizer_flag or ("openai" if _has_openai else "weaviate")),
        )


# Singleton — initialised once at import time.
_config: ServerConfig | None = None


def get_config() -> ServerConfig:
    """Return the global config singleton, creating it on first access.

    Loads the selected installer credential file before reading env vars.
    Process environment always takes precedence over the config file.
    """
    global _config
    if _config is None:
        from .dotenv import load_dotenv

        injected = load_dotenv()
        if injected:
            logger.info(
                "Loaded %d var(s) from config: %s",
                len(injected),
                ", ".join(injected.keys()),
            )
        _config = ServerConfig.from_env()
        if _config.weaviate_enabled and _config.weaviate_vectorizer == "openai":
            if not os.environ.get("OPENAI_API_KEY", ""):
                logger.warning(
                    "WEAVIATE_VECTORIZER=openai but OPENAI_API_KEY not set — "
                    "text2vec-openai will fail. Set OPENAI_API_KEY or use "
                    "WEAVIATE_VECTORIZER=weaviate for built-in embeddings."
                )
    return _config


def update_config(**overrides: object) -> ServerConfig:
    """Patch the live config (used by ``infra_configure`` tool)."""
    global _config
    cfg = get_config()
    data = cfg.model_dump()
    data.update({k: v for k, v in overrides.items() if v is not None})
    _config = ServerConfig(**data)
    return _config
