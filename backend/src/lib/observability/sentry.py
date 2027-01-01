"""Sentry application error reporting setup and event redaction."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import importlib
from functools import lru_cache
import json
import logging
import math
import os
import re
import threading
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from src.lib.openai_agents.config import (
    get_sentry_content_redaction_enabled,
    get_sentry_log_event_level,
    get_sentry_structured_error_max_chars,
    get_sentry_structured_error_max_entries,
)
from src.lib.security.redaction import (
    REDACTED as _REDACTED,
    SECRET_PATTERNS as _SECRET_PATTERNS,
    SENSITIVE_KEY_MARKERS as _SENSITIVE_KEY_MARKERS,
    redact_secrets as _redact_secrets,
)

logger = logging.getLogger(__name__)

@dataclass(frozen=True)
class _CorrelationScopeBinding:
    scope: Any
    thread_id: int


_INITIALIZED = False
_MAX_REDACTION_DEPTH = 8
_CORRELATION_SCOPE: ContextVar[_CorrelationScopeBinding | None] = ContextVar(
    "sentry_correlation_scope",
    default=None,
)

_CONTENT_KEY_MARKERS = (
    "abstract",
    "body",
    "chunk",
    "content",
    "document_text",
    "messages",
    "pdf",
    "prompt",
    "raw_text",
    "response",
    "transcript",
    "verified_quote",
)

_TRACE_CONTEXT_KEYS = {
    "client_sample_rate",
    "data",
    "exclusive_time",
    "op",
    "origin",
    "parent_span_id",
    "sampled",
    "span_id",
    "status",
    "trace_id",
    "type",
}
_TRACE_ID_PATTERN = re.compile(r"^[0-9a-fA-F]{32}$")
_SPAN_ID_PATTERN = re.compile(r"^[0-9a-fA-F]{16}$")
SENTRY_IDENTIFIER_HASH_PATTERN = re.compile(r"^sha256:[0-9a-f]{16}$")
_SAFE_TRACE_TEXT_PATTERN = re.compile(r"^[A-Za-z0-9_.:/-]{1,100}$")
_SAFE_GEN_AI_TEXT_PATTERN = re.compile(r"^[A-Za-z0-9_.:/() -]{1,160}$")
_TRACE_TEXT_KEYS = {"op", "origin", "status", "type"}
_TRACE_NUMERIC_KEYS = {"client_sample_rate", "exclusive_time"}
_TRACE_BOOLEAN_KEYS = {"sampled"}
_SPAN_NUMERIC_KEYS = {"client_sample_rate", "exclusive_time"}
_SPAN_TIMESTAMP_KEYS = {"start_timestamp", "timestamp"}
_SENTRY_TIMESTAMP_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}T[0-9:.+-]+Z?$")
_SENTRY_SKIP_LOG_EVENT_ATTRIBUTE = "sentry_skip_event"


@dataclass
class _TerminalFailureOwner:
    sdk_exceptions: bool
    active: bool = True


_TERMINAL_FAILURE_CAPTURE_OWNED: ContextVar[_TerminalFailureOwner | None] = ContextVar(
    "terminal_failure_capture_owned",
    default=None,
)
_SENTRY_CORRELATION_TAG_KEYS = {
    "document_id": "ai_curation.document.id_hash",
    "flow_id": "ai_curation.flow.id_hash",
    "flow_run_id": "ai_curation.flow.run_id_hash",
    "run_id": "ai_curation.run.id_hash",
    "session_id": "ai_curation.chat.session_id_hash",
    "trace_id": "ai_curation.trace.id_hash",
}
_ROUTINE_TRANSACTION_NAMES = {
    "/api/batches/{batch_id}",
    "/health",
    "/health/live",
    "/health/ready",
    "/weaviate/health",
    "/weaviate/readiness",
    "/weaviate/documents/pdf-extraction-health",
    "/weaviate/documents/{document_id}/status",
}
_SUCCESSFUL_TRANSACTION_STATUSES = {"ok"}
def _httpx_closed_loop_frame_signature(httpx_module: str, httpcore_module: str) -> tuple:
    return (
        (f"{httpx_module}._client", "aclose"),
        (f"{httpx_module}._transports.default", "aclose"),
        (f"{httpcore_module}._async.connection_pool", "aclose"),
        (f"{httpcore_module}._async.connection_pool", "_close_connections"),
        (f"{httpcore_module}._async.connection", "aclose"),
        (f"{httpcore_module}._async.http11", "aclose"),
        (f"{httpcore_module}._backends.anyio", "aclose"),
        ("anyio.streams.tls", "aclose"),
        ("anyio._backends._asyncio", "aclose"),
        ("asyncio.selector_events", "close"),
        ("asyncio.base_events", "call_soon"),
        ("asyncio.base_events", "_check_closed"),
    )


# Our own HTTP clients use httpx; the OpenAI client (openai 3) uses httpx2, whose
# close path has the same shape under its own module names.
_KNOWN_HTTPX_CLOSED_LOOP_FRAME_SIGNATURES = (
    _httpx_closed_loop_frame_signature("httpx", "httpcore"),
    _httpx_closed_loop_frame_signature("httpx2", "httpcore2"),
)
_RUNTIME_IDENTIFIER_CONTEXT_KEYS = {
    "artifact_id",
    "episode_id",
    "failure_id",
    "batch_id",
    "document_id",
    "flow_id",
    "flow_run_id",
    "job_id",
    "run_id",
    "session_id",
    "trace_id",
    "turn_id",
}
_RUNTIME_TEXT_CONTEXT_KEYS = {
    "component",
    "db_error_type",
    "error_code",
    "exception_module",
    "exception_type",
    "extraction_strategy",
    "level_name",
    "logger_name",
    "operation",
    "origin_file",
    "origin_function",
    "provider_operation",
    "sqlstate",
    "step",
    "type",
}


class _OpenAIAgentsPropagationFilter(logging.Filter):
    """Mark SDK ERROR records when an application layer owns final capture."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.ERROR and terminal_failure_capture_owned():
            setattr(record, _SENTRY_SKIP_LOG_EVENT_ATTRIBUTE, True)
        return True


@contextmanager
def application_owned_terminal_failure_capture(*, sdk_exceptions: bool = False):
    """Leave SDK propagation logs and, when delegated, exceptions to the caller."""

    owner = _TerminalFailureOwner(sdk_exceptions=sdk_exceptions)
    token = _TERMINAL_FAILURE_CAPTURE_OWNED.set(owner)
    try:
        yield
    finally:
        # A child task can keep a copy of this context after the owner exits.
        owner.active = False
        _TERMINAL_FAILURE_CAPTURE_OWNED.reset(token)


def terminal_failure_capture_owned(*, sdk_exceptions: bool = False) -> bool:
    """Return whether the active run has an application-owned Sentry capture."""

    owner = _TERMINAL_FAILURE_CAPTURE_OWNED.get()
    return owner is not None and owner.active and (not sdk_exceptions or owner.sdk_exceptions)


_OPENAI_AGENTS_PROPAGATION_FILTER = _OpenAIAgentsPropagationFilter()
logging.getLogger("openai.agents").addFilter(_OPENAI_AGENTS_PROPAGATION_FILTER)


_RUNTIME_TEXT_LIST_CONTEXT_KEYS = {
    "cause_types",
    "stages_completed",
    "traceback_frames",
}

@dataclass(frozen=True)
class SentrySettings:
    """Environment-derived Sentry SDK settings."""

    environment: str
    release: str | None
    log_event_level: int | None
    traces_sample_rate: float | None
    profiles_sample_rate: float | None
    allow_insecure_dsn: bool
    send_default_pii: bool
    ai_agents_monitoring_enabled: bool
    openai_agents_integration_enabled: bool
    openai_integration_enabled: bool
    gen_ai_stream_spans_enabled: bool
    openai_include_prompts: bool
    ai_content_capture_tier: int
    ai_content_preview_max_chars: int
    ai_content_tier1_preview_max_chars: int
    transaction_retained_spans_max: int


def _get_env_bool(key: str, default: bool) -> bool:
    raw = os.getenv(key)
    if raw is None:
        return default

    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False

    logger.warning("Invalid boolean value for %s, using default %s", key, default)
    return default


def _get_env_optional_sample_rate(key: str) -> float | None:
    raw = os.getenv(key)
    if raw is None or raw.strip() == "":
        return None

    try:
        value = float(raw)
    except ValueError:
        logger.warning("Invalid sample rate for %s; leaving disabled", key)
        return None

    if not math.isfinite(value) or value < 0.0 or value > 1.0:
        logger.warning("Invalid sample rate for %s; leaving disabled", key)
        return None

    return value


def _get_env_int(
    key: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    raw = os.getenv(key)
    if raw is None or raw.strip() == "":
        return default

    try:
        value = int(raw)
    except ValueError:
        logger.warning("Invalid integer value for %s, using default %s", key, default)
        return default

    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def get_sentry_settings() -> SentrySettings:
    """Read Sentry SDK settings from the environment."""

    environment = (
        os.getenv("SENTRY_ENVIRONMENT")
        or os.getenv("APP_ENV")
        or os.getenv("ENVIRONMENT")
        or "local"
    ).strip()
    release = (os.getenv("SENTRY_RELEASE") or os.getenv("GIT_SHA") or "").strip() or None

    return SentrySettings(
        environment=environment or "local",
        release=release,
        log_event_level=get_sentry_log_event_level(),
        traces_sample_rate=_get_env_optional_sample_rate("SENTRY_TRACES_SAMPLE_RATE"),
        profiles_sample_rate=_get_env_optional_sample_rate("SENTRY_PROFILES_SAMPLE_RATE"),
        allow_insecure_dsn=_get_env_bool("SENTRY_ALLOW_INSECURE_DSN", False),
        send_default_pii=_get_env_bool("SENTRY_SEND_DEFAULT_PII", False),
        ai_agents_monitoring_enabled=_get_env_bool(
            "SENTRY_AI_AGENTS_MONITORING_ENABLED",
            False,
        ),
        openai_agents_integration_enabled=_get_env_bool(
            "SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED",
            False,
        ),
        openai_integration_enabled=_get_env_bool(
            "SENTRY_OPENAI_INTEGRATION_ENABLED",
            False,
        ),
        gen_ai_stream_spans_enabled=_get_env_bool(
            "SENTRY_GEN_AI_STREAM_SPANS_ENABLED",
            False,
        ),
        openai_include_prompts=_get_env_bool("SENTRY_OPENAI_INCLUDE_PROMPTS", False),
        ai_content_capture_tier=_get_env_int(
            "SENTRY_AI_CONTENT_CAPTURE_TIER",
            2,
            minimum=0,
            maximum=2,
        ),
        ai_content_preview_max_chars=_get_env_int(
            "SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS",
            2000,
            minimum=256,
            maximum=200000,
        ),
        ai_content_tier1_preview_max_chars=_get_env_int(
            "SENTRY_AI_CONTENT_TIER1_PREVIEW_MAX_CHARS",
            2000,
            minimum=256,
            maximum=20000,
        ),
        transaction_retained_spans_max=_get_env_int(
            "SENTRY_TRANSACTION_RETAINED_SPANS_MAX",
            50,
            minimum=50,
            maximum=1000,
        ),
    )


def _key_matches(markers: tuple[str, ...], key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    return any(marker in normalized for marker in markers)


def _scrub_string(value: str) -> str:
    scrubbed = _redact_secrets(value)
    for pattern in _SECRET_PATTERNS:
        scrubbed = pattern.sub(_REDACTED, scrubbed)
    return scrubbed



def _content_redaction_enabled() -> bool:
    """Whether to scrub curator/document CONTENT from Sentry events.

    KANBAN-1771. Off by default since v0.9.18. Chris's decision, 2026-09-18:
    this Sentry is self-hosted on a private VPC address, patched and behind
    login, and the redaction was costing more than it protected. The alert for
    a curator's failed flow showed "[Filtered]" where the field-level reason
    should have been, so the fault had to be traced by hand.

    Credential scrubbing is NOT governed by this switch. Sensitive keys,
    request bodies, cookies and the secret value patterns are always applied.

    Set SENTRY_CONTENT_REDACTION_ENABLED=true to restore the old behavior
    without a code change.
    """
    return get_sentry_content_redaction_enabled()


def _scrub_value(
    value: Any,
    *,
    key: str = "",
    depth: int = 0,
    allow_content: bool = False,
) -> Any:
    if depth > _MAX_REDACTION_DEPTH:
        return _REDACTED

    if key and _key_matches(_SENSITIVE_KEY_MARKERS, key):
        return _REDACTED
    if (
        key
        and not allow_content
        and _content_redaction_enabled()
        and _key_matches(_CONTENT_KEY_MARKERS, key)
    ):
        return _REDACTED

    if isinstance(value, Mapping):
        return {
            str(child_key): _scrub_value(
                child_value,
                key=str(child_key),
                depth=depth + 1,
                allow_content=allow_content,
            )
            for child_key, child_value in value.items()
        }

    if isinstance(value, list):
        return [_scrub_value(item, depth=depth + 1, allow_content=allow_content) for item in value]

    if isinstance(value, tuple):
        return tuple(
            _scrub_value(item, depth=depth + 1, allow_content=allow_content)
            for item in value
        )

    if isinstance(value, str):
        return _scrub_string(value)

    return value


def _redact_request_url(url: str) -> str:
    if not url:
        return url
    parsed = urlsplit(url)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _redact_untrusted_strings(value: Any, *, depth: int = 0) -> Any:
    """Redact string values from untrusted event containers.

    KANBAN-1771. This replaced EVERY string in ``extra`` with "[Filtered]",
    which is the single biggest reason an alert arrived unreadable. With
    content redaction off (the default since v0.9.18) it keeps the strings and
    applies credential scrubbing only: sensitive keys are still replaced and
    the secret value patterns still run.
    """

    if depth > _MAX_REDACTION_DEPTH:
        return _REDACTED
    if isinstance(value, Mapping):
        return {
            str(child_key): (
                _REDACTED
                if _key_matches(_SENSITIVE_KEY_MARKERS, str(child_key))
                else _redact_untrusted_strings(child_value, depth=depth + 1)
            )
            for child_key, child_value in value.items()
        }
    if isinstance(value, list):
        return [_redact_untrusted_strings(item, depth=depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_untrusted_strings(item, depth=depth + 1) for item in value)
    if isinstance(value, str):
        return _REDACTED if _content_redaction_enabled() else _scrub_string(value)
    return value


_GEN_AI_CONTENT_DATA_KEYS = {
    "gen_ai.embeddings.input",
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.request.available_tools",
    "gen_ai.request.messages",
    "gen_ai.response.text",
    "gen_ai.response.tool_calls",
    "gen_ai.system_instructions",
    "gen_ai.tool.call.arguments",
    "gen_ai.tool.call.result",
    "gen_ai.tool.definitions",
    "gen_ai.tool.description",
    "gen_ai.tool.input",
    "gen_ai.tool.output",
    "gen_ai.user.message",
}

_GEN_AI_SAFE_TEXT_DATA_KEYS = {
    "gen_ai.agent.name",
    "gen_ai.operation.name",
    "gen_ai.pipeline.name",
    "gen_ai.provider.name",
    "gen_ai.request.model",
    "gen_ai.response.finish_reasons",
    "gen_ai.response.id",
    "gen_ai.response.model",
    "gen_ai.system",
    "gen_ai.tool.name",
}

_GEN_AI_IDENTIFIER_DATA_KEYS = {
    "gen_ai.conversation.id",
    "gen_ai.function_id",
}

_GEN_AI_NUMERIC_DATA_PREFIXES = (
    "gen_ai.request.",
    "gen_ai.response.time_to_first_token",
    "gen_ai.usage.",
)

_AI_CURATION_IDENTIFIER_DATA_KEYS = {
    "ai_curation.agent.id",
    "ai_curation.chat.session_id",
    "ai_curation.document.id",
    "ai_curation.flow.id",
    "ai_curation.flow.run_id",
    "ai_curation.trace.id",
    "ai_curation.validator.request_id",
}

_AI_CURATION_SAFE_TEXT_DATA_KEYS = {
    "ai_curation.adapter.key",
    "ai_curation.agent.key",
    "ai_curation.agent.output_type",
    "ai_curation.agent.source",
    "ai_curation.chat.session_id_hash",
    "ai_curation.domain_pack.id",
    "ai_curation.document.id_hash",
    "ai_curation.finalization.status",
    "ai_curation.finalization.tool",
    "ai_curation.flow.id_hash",
    "ai_curation.flow.name",
    "ai_curation.flow.run_id_hash",
    "ai_curation.pdf.download_variant",
    "ai_curation.pdf.chunking_method",
    "ai_curation.pdf.extraction_methods",
    "ai_curation.pdf.stage",
    "ai_curation.pdf.stage_outcome",
    "ai_curation.specialist.name",
    "ai_curation.tool.kind",
    "ai_curation.tool.name",
    "ai_curation.trace.id_hash",
    "ai_curation.validation.status",
    "ai_curation.validator.agent_id",
    "ai_curation.validator.binding_id",
    "ai_curation.validator.package_id",
    "ai_curation.curation_prep.source_kind",
    "ai_curation.curation_prep.status",
    "ai_curation.curation_handoff.status",
    "ai_curation.workflow",
}

_AI_CURATION_CONTENT_DATA_KEYS = {
    "ai_curation.agent.input",
    "ai_curation.agent.output",
    "ai_curation.error.detail",
    "ai_curation.finalization.detail",
    "ai_curation.tool.input",
    "ai_curation.tool.output",
    "ai_curation.validation.detail",
}

_AI_CURATION_NUMERIC_DATA_KEYS = {
    "ai_curation.agent.events_collected",
    "ai_curation.candidate.count",
    "ai_curation.content.capture_tier",
    "ai_curation.curation_prep.envelope_ref_count",
    "ai_curation.curation_prep.extraction_result_count",
    "ai_curation.curation_prep.review_row_count",
    "ai_curation.curation_prep.warning_count",
    "ai_curation.curation_handoff.adapter_count",
    "ai_curation.curation_handoff.review_session_count",
    "ai_curation.error.event_count",
    "ai_curation.finalization.attempt",
    "ai_curation.finalization.max_attempts",
    "ai_curation.flow.total_steps",
    "ai_curation.pdf.stage_duration_ms",
    "ai_curation.validator.batch_size",
    "ai_curation.tool_call.count",
    "ai_curation.validation.error_count",
    "ai_curation.validation.retry_count",
    "ai_curation.sentry.spans.dropped_by_redactor",
    "ai_curation.sentry.spans.retained_by_redactor",
    "ai_curation.sentry.spans.total_before_redactor",
}

_AI_CURATION_BOOLEAN_DATA_KEYS = {
    "ai_curation.document.present",
    "ai_curation.finalization.required",
    "ai_curation.pdf.cache_hit",
    "ai_curation.pdf.merge_enabled",
}


def _ai_content_capture_tier() -> int:
    return get_sentry_settings().ai_content_capture_tier


def _ai_content_preview_max_chars() -> int:
    return get_sentry_settings().ai_content_preview_max_chars


def _gen_ai_content_capture_enabled() -> bool:
    return _get_env_bool("SENTRY_OPENAI_INCLUDE_PROMPTS", False)


def _truncate_ai_content(value: Any, *, max_chars: int, depth: int = 0) -> Any:
    if depth > _MAX_REDACTION_DEPTH:
        return _REDACTED
    if isinstance(value, Mapping):
        return {
            str(child_key): _truncate_ai_content(
                child_value,
                max_chars=max_chars,
                depth=depth + 1,
            )
            for child_key, child_value in value.items()
        }
    if isinstance(value, list):
        return [
            _truncate_ai_content(item, max_chars=max_chars, depth=depth + 1)
            for item in value
        ]
    if isinstance(value, tuple):
        return tuple(
            _truncate_ai_content(item, max_chars=max_chars, depth=depth + 1)
            for item in value
        )
    if isinstance(value, str):
        scrubbed = _scrub_string(value)
        if len(scrubbed) <= max_chars:
            return scrubbed
        return scrubbed[:max_chars] + f"...[truncated {len(scrubbed) - max_chars} chars]"
    return value


def _scrub_ai_content(value: Any, *, max_chars: int | None = None) -> Any:
    limit = max_chars if max_chars is not None else _ai_content_preview_max_chars()
    scrubbed = _scrub_value(value, allow_content=True)
    truncated = _truncate_ai_content(scrubbed, max_chars=limit)
    if isinstance(truncated, (Mapping, list, tuple)):
        try:
            serialized = json.dumps(truncated, default=str, sort_keys=True)
        except Exception:
            serialized = str(truncated)
        if len(serialized) > limit:
            return serialized[:limit] + f"...[truncated {len(serialized) - limit} chars]"
    return truncated


def _redact_ai_curation_span_data(key: str, value: Any, *, content_tier: int) -> Any:
    if key in _AI_CURATION_IDENTIFIER_DATA_KEYS:
        hashed = _hash_identifier(value)
        return hashed if hashed is not None else None

    if key in _AI_CURATION_SAFE_TEXT_DATA_KEYS:
        if isinstance(value, list):
            return [
                safe_text
                for item in value
                if (safe_text := _safe_gen_ai_text(item)) is not None
            ]
        return _safe_gen_ai_text(value)

    if key in _AI_CURATION_NUMERIC_DATA_KEYS and _is_real_number(value):
        return value

    if key in _AI_CURATION_BOOLEAN_DATA_KEYS and isinstance(value, bool):
        return value

    if key in _AI_CURATION_CONTENT_DATA_KEYS:
        if content_tier >= 2:
            return _scrub_ai_content(value)
        if content_tier == 1:
            return _scrub_ai_content(
                value,
                max_chars=get_sentry_settings().ai_content_tier1_preview_max_chars,
            )
        return _redact_untrusted_strings(value)

    if key.startswith("ai_curation."):
        return None

    return None


def _redact_single_span_data(key: str, value: Any) -> Any:
    redacted = _redact_span_data({key: value})
    if isinstance(redacted, Mapping):
        return redacted.get(key)
    return None


def _set_redacted_span_data(set_data: Any, key: str, value: Any) -> None:
    redacted_value = _redact_single_span_data(key, value)
    if redacted_value is not None:
        set_data(key, redacted_value)


def set_redacted_ai_span_data(span: Any, key: str, value: Any) -> None:
    """Set AI span data through the same redaction path used at span creation."""

    set_data = getattr(span, "set_data", None)
    if callable(set_data):
        _set_redacted_span_data(set_data, key, value)


def hash_sentry_identifier(value: Any) -> str | None:
    """Return the stable Sentry-safe hash used for runtime identifiers."""

    hashed = _hash_identifier(value)
    if hashed in {None, _REDACTED}:
        return None
    return hashed


def _set_sentry_identifier_tags(target: Any, identifiers: Mapping[str, Any]) -> None:
    safe_tags = {
        tag_key: hashed
        for identifier_key, value in identifiers.items()
        if (tag_key := _SENTRY_CORRELATION_TAG_KEYS.get(identifier_key)) is not None
        and (hashed := hash_sentry_identifier(value)) is not None
    }
    if not safe_tags:
        return

    set_tag = getattr(target, "set_tag", None)
    if not callable(set_tag):
        return
    for key, value in safe_tags.items():
        set_tag(key, value)


@contextmanager
def bind_current_sentry_correlation_scope():
    """Bind the current request's Sentry isolation scope for correlation tag writes.

    Use at an ASGI/HTTP boundary where SentryAsgiMiddleware already owns a
    per-request isolation scope. ThreadingIntegration does not copy this
    ContextVar to child threads, so background threads spawned during a request
    never write unscoped tags onto their thread-local isolation scope.
    """

    token = None
    try:
        sentry_sdk = importlib.import_module("sentry_sdk")
        is_initialized = getattr(sentry_sdk, "is_initialized", None)
        get_isolation_scope = getattr(sentry_sdk, "get_isolation_scope", None)
        if callable(is_initialized) and is_initialized() and callable(get_isolation_scope):
            scope = get_isolation_scope()
            if scope is not None:
                token = _CORRELATION_SCOPE.set(
                    _CorrelationScopeBinding(scope=scope, thread_id=threading.get_ident())
                )
    except Exception as exc:
        logger.debug("Sentry request correlation scope unavailable: %s", exc)

    try:
        yield
    finally:
        if token is not None:
            _CORRELATION_SCOPE.reset(token)


class SentryCorrelationScopeMiddleware:
    """Pure ASGI middleware exposing the per-request Sentry isolation scope."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        with bind_current_sentry_correlation_scope():
            await self.app(scope, receive, send)


@contextmanager
def sentry_correlation_scope(**identifiers: Any):
    """Fork an owned isolated Sentry scope for producer or worker correlation tags."""

    scope_cm: Any | None = None
    token = None
    try:
        sentry_sdk = importlib.import_module("sentry_sdk")
        is_initialized = getattr(sentry_sdk, "is_initialized", None)
        isolation_scope_factory = getattr(sentry_sdk, "isolation_scope", None)
        if callable(is_initialized) and is_initialized() and callable(isolation_scope_factory):
            scope_cm = isolation_scope_factory()
            scope = scope_cm.__enter__()
            token = _CORRELATION_SCOPE.set(
                _CorrelationScopeBinding(scope=scope, thread_id=threading.get_ident())
            )
    except Exception as exc:
        logger.debug("Sentry correlation scope unavailable: %s", exc)
        scope_cm = None
        token = None

    if identifiers:
        set_sentry_transaction_identifiers(**identifiers)

    try:
        yield
    finally:
        if token is not None:
            _CORRELATION_SCOPE.reset(token)
        if scope_cm is not None:
            try:
                scope_cm.__exit__(None, None, None)
            except Exception as exc:
                logger.debug("Sentry correlation scope cleanup failed: %s", exc)


def set_sentry_transaction_identifiers(**identifiers: Any) -> None:
    """Attach searchable stable hashes to the active Sentry transaction and owned scope."""

    binding = _CORRELATION_SCOPE.get()
    if binding is None or binding.thread_id != threading.get_ident():
        return

    try:
        _set_sentry_identifier_tags(binding.scope, identifiers)
        sentry_sdk = importlib.import_module("sentry_sdk")
        get_current_scope = getattr(sentry_sdk, "get_current_scope", None)
        if callable(get_current_scope):
            transaction = getattr(get_current_scope(), "span", None)
            _set_sentry_identifier_tags(transaction, identifiers)
    except Exception as exc:
        logger.debug("Sentry correlation tags unavailable: %s", exc)


def set_sentry_span_status(span: Any, status: str) -> None:
    """Best-effort status setter for Sentry spans/transactions."""

    safe_status = _safe_trace_text(status)
    if safe_status is None:
        return

    set_status = getattr(span, "set_status", None)
    if callable(set_status):
        try:
            set_status(safe_status)
        except Exception as exc:
            logger.debug("Sentry span status update failed: %s", exc)


@contextmanager
def pdf_processing_stage_span(
    *,
    stage: str,
    document_id: str,
    selection: Mapping[str, Any] | None = None,
):
    """Create a content-redacted span for one application-observable PDF stage."""
    safe_stage = _safe_gen_ai_text(stage)
    if safe_stage is None:
        yield None
        return

    span_context: Any | None = None
    span = None
    try:
        sentry_sdk = importlib.import_module("sentry_sdk")
        start_span = getattr(sentry_sdk, "start_span", None)
        if not callable(start_span):
            yield None
            return
        span_context = start_span(
            op="pdf_processing.stage",
            name=f"pdf_processing {safe_stage}",
        )
        span = span_context.__enter__()
        _set_sentry_identifier_tags(span, {"document_id": document_id})
        set_tag = getattr(span, "set_tag", None)
        if callable(set_tag):
            set_tag("ai_curation.pdf.stage", safe_stage)
        set_redacted_ai_span_data(span, "ai_curation.pdf.stage", safe_stage)
        selected = selection or {}
        methods = selected.get("extraction_methods")
        if isinstance(methods, list):
            set_redacted_ai_span_data(
                span,
                "ai_curation.pdf.extraction_methods",
                " ".join(str(method) for method in methods),
            )
        for key in (
            "chunking_method",
            "download_variant",
            "merge_enabled",
            "cache_hit",
        ):
            value = selected.get(key)
            if value is not None:
                set_redacted_ai_span_data(span, f"ai_curation.pdf.{key}", value)
    except Exception as exc:
        logger.debug("PDF processing Sentry span unavailable: %s", exc)
        yield None
        return

    try:
        yield span
    finally:
        if span_context is not None:
            try:
                span_context.__exit__(None, None, None)
            except Exception as exc:
                logger.debug("PDF processing Sentry span close failed: %s", exc)


def set_pdf_processing_span_outcome(
    span: Any,
    *,
    outcome: str,
    duration_ms: float,
) -> None:
    """Attach the bounded terminal fields shared with the durable receipt."""
    if span is None:
        return
    set_redacted_ai_span_data(span, "ai_curation.pdf.stage_outcome", outcome)
    set_tag = getattr(span, "set_tag", None)
    if callable(set_tag):
        safe_outcome = _safe_gen_ai_text(outcome)
        if safe_outcome is not None:
            set_tag("ai_curation.pdf.stage_outcome", safe_outcome)
    set_redacted_ai_span_data(
        span,
        "ai_curation.pdf.stage_duration_ms",
        round(max(0.0, duration_ms), 1),
    )
    sentry_status = {
        "completed": "ok",
        "cancelled": "cancelled",
    }.get(outcome, "internal_error")
    set_sentry_span_status(span, sentry_status)


class _SentryParentOnlySpan:
    """Delegate status to an active parent while keeping transaction data compact."""

    def __init__(self, span: Any) -> None:
        self._span = span

    def set_data(self, key: str, value: Any) -> None:
        return None

    def set_status(self, status: str) -> None:
        set_sentry_span_status(self._span, status)


def _redact_span_data(data: Any) -> Any:
    """Preserve AI monitoring metadata while keeping content capture opt-in."""

    if not isinstance(data, Mapping):
        return _redact_untrusted_strings(data)

    redacted: dict[str, Any] = {}
    include_content = _gen_ai_content_capture_enabled()
    content_tier = _ai_content_capture_tier()
    for raw_key, value in data.items():
        key = str(raw_key)

        if key in _GEN_AI_CONTENT_DATA_KEYS:
            redacted[key] = (
                _scrub_ai_content(value) if include_content else _REDACTED
            )
            continue

        if key.startswith("ai_curation."):
            redacted_value = _redact_ai_curation_span_data(
                key,
                value,
                content_tier=content_tier,
            )
            if redacted_value is not None:
                redacted[key] = redacted_value
            continue

        if key in _GEN_AI_SAFE_TEXT_DATA_KEYS:
            if isinstance(value, list):
                safe_items = [
                    safe_text
                    for item in value
                    if (safe_text := _safe_gen_ai_text(item)) is not None
                ]
                redacted[key] = safe_items
                continue

            safe_text = _safe_gen_ai_text(value)
            if safe_text is not None:
                redacted[key] = safe_text
            continue

        if key in _GEN_AI_IDENTIFIER_DATA_KEYS:
            hashed = _hash_identifier(value)
            if hashed is not None:
                redacted[key] = hashed
            continue

        if key == "gen_ai.response.streaming" and isinstance(value, bool):
            redacted[key] = value
            continue

        if key.startswith(_GEN_AI_NUMERIC_DATA_PREFIXES) and _is_real_number(value):
            redacted[key] = value
            continue

        redacted[key] = _redact_untrusted_strings(value)

    return redacted


def _is_real_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _safe_sentry_timestamp(value: Any) -> int | float | str | None:
    if _is_real_number(value):
        return value
    if isinstance(value, str):
        text = value.strip()
        if _SENTRY_TIMESTAMP_PATTERN.fullmatch(text):
            return text
    return None


def _safe_trace_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None

    scrubbed = _scrub_string(value.strip())
    if scrubbed != value.strip():
        return None
    if not _SAFE_TRACE_TEXT_PATTERN.fullmatch(scrubbed):
        return None
    return scrubbed


def _safe_gen_ai_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None

    scrubbed = _scrub_string(value.strip())
    if scrubbed != value.strip():
        return None
    if not _SAFE_GEN_AI_TEXT_PATTERN.fullmatch(scrubbed):
        return None
    return scrubbed


def _redact_trace_fields(trace_context: Mapping[str, Any]) -> dict[str, Any]:
    """Preserve only schema-valid Sentry trace fields."""

    redacted: dict[str, Any] = {}
    for child_key, child_value in trace_context.items():
        key = str(child_key)
        if key not in _TRACE_CONTEXT_KEYS:
            continue

        if key == "trace_id":
            value = str(child_value)
            if _TRACE_ID_PATTERN.fullmatch(value):
                redacted[key] = value
            continue

        if key in {"span_id", "parent_span_id"}:
            value = str(child_value)
            if _SPAN_ID_PATTERN.fullmatch(value):
                redacted[key] = value
            continue

        if key in _TRACE_TEXT_KEYS:
            safe_text = _safe_trace_text(child_value)
            if safe_text is not None:
                redacted[key] = safe_text
            continue

        if key in _TRACE_BOOLEAN_KEYS:
            if isinstance(child_value, bool):
                redacted[key] = child_value
            continue

        if key in _TRACE_NUMERIC_KEYS and _is_real_number(child_value):
            redacted[key] = child_value
            continue

        if key == "data" and isinstance(child_value, Mapping):
            redacted[key] = _redact_span_data(child_value)

    return redacted


def _hash_identifier(value: Any) -> str | None:
    if isinstance(value, UUID):
        value = str(value)
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None
    if SENTRY_IDENTIFIER_HASH_PATTERN.fullmatch(text):
        return text
    if _scrub_string(text) != text:
        return _REDACTED

    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return f"sha256:{digest}"


@contextmanager
def gen_ai_conversation_scope(conversation_id: str | None):
    """Attach a stable Sentry AI conversation ID for spans emitted in this scope."""

    hashed_conversation_id = _hash_identifier(conversation_id)
    if hashed_conversation_id in {None, _REDACTED}:
        yield
        return

    settings = get_sentry_settings()
    if not settings.ai_agents_monitoring_enabled:
        yield
        return

    scope = None
    sentry_ai = None
    previous_conversation_id = None
    conversation_bound = False
    try:
        sentry_sdk = importlib.import_module("sentry_sdk")
        sentry_ai = importlib.import_module("sentry_sdk.ai")
        get_current_scope = getattr(sentry_sdk, "get_current_scope", None)
        if callable(get_current_scope):
            scope = get_current_scope()
            get_conversation_id = getattr(scope, "get_conversation_id", None)
            if callable(get_conversation_id):
                previous_conversation_id = get_conversation_id()
        sentry_ai.set_conversation_id(hashed_conversation_id)
        conversation_bound = True
    except Exception as exc:
        logger.debug("Sentry AI conversation scope unavailable: %s", exc)

    try:
        yield
    finally:
        if not conversation_bound or sentry_ai is None:
            return
        try:
            if previous_conversation_id:
                setter = getattr(scope, "set_conversation_id", None) if scope is not None else None
                if callable(setter):
                    setter(previous_conversation_id)
                else:
                    sentry_ai.set_conversation_id(previous_conversation_id)
                return

            remover = getattr(scope, "remove_conversation_id", None) if scope is not None else None
            if callable(remover):
                remover()
            else:
                sentry_ai.set_conversation_id(None)
        except Exception as exc:
            logger.debug("Sentry AI conversation scope cleanup failed: %s", exc)


@contextmanager
def gen_ai_invoke_agent_span(
    *,
    agent_name: str | None,
    model: str | None,
    conversation_id: str | None,
    provider_name: str = "openai",
    response_streaming: bool = True,
    workflow: str | None = None,
    tool_name: str | None = None,
    agent_key: str | None = None,
    agent_source: str | None = None,
    specialist_name: str | None = None,
    trace_id: str | None = None,
    flow_run_id: str | None = None,
    document_id: str | None = None,
    document_present: bool | None = None,
    finalization_required: bool | None = None,
    finalization_tool: str | None = None,
    finalization_attempt: int | None = None,
    finalization_status: str | None = None,
    validation_status: str | None = None,
    validation_error_count: int | None = None,
    tool_call_count: int | None = None,
    candidate_count: int | None = None,
    input_preview: Any | None = None,
    output_preview: Any | None = None,
    span_data: Mapping[str, Any] | None = None,
):
    """Create a minimal manual Sentry AI span for an agent invocation."""

    settings = get_sentry_settings()
    if not settings.ai_agents_monitoring_enabled:
        yield None
        return

    safe_agent_name = _safe_gen_ai_text(agent_name) or "agent"
    safe_model = _safe_gen_ai_text(model) if model else None
    safe_provider_name = _safe_gen_ai_text(provider_name) or "openai"
    hashed_conversation_id = _hash_identifier(conversation_id)
    if hashed_conversation_id == _REDACTED:
        hashed_conversation_id = None

    span_context: Any | None = None
    span = None
    try:
        sentry_sdk = importlib.import_module("sentry_sdk")
        start_span = getattr(sentry_sdk, "start_span", None)
        if not callable(start_span):
            yield None
            return

        span_context = start_span(
            op="gen_ai.invoke_agent",
            name=f"invoke_agent {safe_agent_name}",
        )
        span = span_context.__enter__()
        set_data = getattr(span, "set_data", None)
        if callable(set_data):
            def safe_set(key: str, value: Any) -> None:
                _set_redacted_span_data(set_data, key, value)

            safe_set("gen_ai.operation.name", "invoke_agent")
            safe_set("gen_ai.agent.name", safe_agent_name)
            safe_set("gen_ai.provider.name", safe_provider_name)
            safe_set("gen_ai.response.streaming", response_streaming)
            safe_set("ai_curation.content.capture_tier", settings.ai_content_capture_tier)
            if safe_model:
                safe_set("gen_ai.request.model", safe_model)
            if hashed_conversation_id:
                safe_set("gen_ai.conversation.id", hashed_conversation_id)
                safe_set("ai_curation.chat.session_id_hash", hashed_conversation_id)
            if workflow:
                safe_set("ai_curation.workflow", workflow)
            if tool_name:
                safe_set("ai_curation.tool.name", tool_name)
            if agent_key:
                safe_set("ai_curation.agent.key", agent_key)
            if agent_source:
                safe_set("ai_curation.agent.source", agent_source)
            if specialist_name:
                safe_set("ai_curation.specialist.name", specialist_name)
            if trace_id:
                hashed_trace_id = _hash_identifier(trace_id)
                if hashed_trace_id not in {None, _REDACTED}:
                    safe_set("ai_curation.trace.id_hash", hashed_trace_id)
            if flow_run_id:
                hashed_flow_run_id = _hash_identifier(flow_run_id)
                if hashed_flow_run_id not in {None, _REDACTED}:
                    safe_set("ai_curation.flow.run_id_hash", hashed_flow_run_id)
            if document_id:
                hashed_document_id = _hash_identifier(document_id)
                if hashed_document_id not in {None, _REDACTED}:
                    safe_set("ai_curation.document.id_hash", hashed_document_id)
            if document_present is not None:
                safe_set("ai_curation.document.present", document_present)
            if finalization_required is not None:
                safe_set("ai_curation.finalization.required", finalization_required)
            if finalization_tool:
                safe_set("ai_curation.finalization.tool", finalization_tool)
            if finalization_attempt is not None:
                safe_set("ai_curation.finalization.attempt", finalization_attempt)
            if finalization_status:
                safe_set("ai_curation.finalization.status", finalization_status)
            if validation_status:
                safe_set("ai_curation.validation.status", validation_status)
            if validation_error_count is not None:
                safe_set("ai_curation.validation.error_count", validation_error_count)
            if tool_call_count is not None:
                safe_set("ai_curation.tool_call.count", tool_call_count)
            if candidate_count is not None:
                safe_set("ai_curation.candidate.count", candidate_count)
            if input_preview is not None:
                safe_set("ai_curation.agent.input", input_preview)
            if output_preview is not None:
                safe_set("ai_curation.agent.output", output_preview)
            if span_data:
                for key, value in span_data.items():
                    if str(key).startswith(("ai_curation.", "gen_ai.")):
                        safe_set(str(key), value)
    except Exception as exc:
        logger.debug("Sentry AI invoke-agent span unavailable: %s", exc)
        span_context = None

    try:
        yield span
    finally:
        if span_context is not None:
            try:
                span_context.__exit__(None, None, None)
            except Exception as exc:
                logger.debug("Sentry AI invoke-agent span cleanup failed: %s", exc)


@contextmanager
def gen_ai_workflow_transaction(
    *,
    name: str,
    workflow: str,
    conversation_id: str | None,
    operation: str = "http.server",
    document_id: str | None = None,
    document_present: bool | None = None,
    trace_id: str | None = None,
    input_preview: Any | None = None,
    span_data: Mapping[str, Any] | None = None,
):
    """Create a transaction that can parent GenAI spans beyond framework request scope."""

    settings = get_sentry_settings()
    if not settings.ai_agents_monitoring_enabled:
        yield None
        return

    safe_name = _safe_trace_text(name) or "ai_curation.chat"
    safe_operation = _safe_trace_text(operation) or "http.server"
    safe_workflow = _safe_gen_ai_text(workflow)
    hashed_conversation_id = _hash_identifier(conversation_id)
    if hashed_conversation_id == _REDACTED:
        hashed_conversation_id = None

    transaction_context: Any | None = None
    transaction = None
    transaction_handle = None
    capture_transaction_data = True
    try:
        sentry_sdk = importlib.import_module("sentry_sdk")
        get_current_scope = getattr(sentry_sdk, "get_current_scope", None)
        if callable(get_current_scope):
            scope = get_current_scope()
            transaction = getattr(scope, "span", None)
            if transaction is not None:
                capture_transaction_data = False

        if transaction is None:
            start_transaction = getattr(sentry_sdk, "start_transaction", None)
            if not callable(start_transaction):
                yield None
                return

            transaction_context = start_transaction(op=safe_operation, name=safe_name)
            transaction = transaction_context.__enter__()

        transaction_handle = (
            transaction if capture_transaction_data else _SentryParentOnlySpan(transaction)
        )
        _set_sentry_identifier_tags(
            transaction,
            {
                "session_id": conversation_id,
                "document_id": document_id,
                "trace_id": trace_id,
            },
        )
        set_data = getattr(transaction_handle, "set_data", None)
        if callable(set_data):
            def safe_set(key: str, value: Any) -> None:
                _set_redacted_span_data(set_data, key, value)

            safe_set("gen_ai.operation.name", "chat")
            safe_set("gen_ai.provider.name", "openai")
            safe_set("gen_ai.response.streaming", True)
            safe_set("ai_curation.content.capture_tier", settings.ai_content_capture_tier)
            if safe_workflow:
                safe_set("ai_curation.workflow", safe_workflow)
            if hashed_conversation_id:
                safe_set("gen_ai.conversation.id", hashed_conversation_id)
                safe_set("ai_curation.chat.session_id_hash", hashed_conversation_id)
            if trace_id:
                hashed_trace_id = hash_sentry_identifier(trace_id)
                if hashed_trace_id:
                    safe_set("ai_curation.trace.id_hash", hashed_trace_id)
            if document_id:
                hashed_document_id = hash_sentry_identifier(document_id)
                if hashed_document_id:
                    safe_set("ai_curation.document.id_hash", hashed_document_id)
            if document_present is not None:
                safe_set("ai_curation.document.present", document_present)
            if input_preview is not None:
                safe_set("ai_curation.agent.input", input_preview)
            if span_data:
                for key, value in span_data.items():
                    if str(key).startswith(("ai_curation.", "gen_ai.")):
                        safe_set(str(key), value)
    except Exception as exc:
        logger.debug("Sentry AI workflow transaction unavailable: %s", exc)
        transaction_context = None

    try:
        yield transaction_handle
    except BaseException as exc:
        if transaction_handle is not None:
            set_sentry_span_status(
                transaction_handle,
                "cancelled" if type(exc).__name__ == "CancelledError" else "internal_error",
            )
            set_redacted_ai_span_data(
                transaction_handle,
                "ai_curation.error.detail",
                {
                    "message": str(exc),
                    "error_type": type(exc).__name__,
                    "phase": "workflow_transaction",
                },
            )
        raise
    finally:
        if transaction_context is not None:
            try:
                transaction_context.__exit__(None, None, None)
            except Exception as exc:
                logger.debug("Sentry AI workflow transaction cleanup failed: %s", exc)


def _redact_runtime_exception_context(context: Mapping[str, Any]) -> dict[str, Any]:
    """Preserve bounded runtime diagnostics without exposing raw identifiers."""

    from src.lib.observability.runtime import document_pool_exhaustion_context, supplement_refusal_context

    refusals = supplement_refusal_context(context.get("component"), context.get("operation"), context)
    if refusals is not None:
        return refusals

    pool_exhaustion = document_pool_exhaustion_context(context.get("component"), context.get("operation"), context)
    if pool_exhaustion is not None:
        return pool_exhaustion

    redacted: dict[str, Any] = {}
    for child_key, child_value in context.items():
        key = str(child_key)

        if key in _RUNTIME_IDENTIFIER_CONTEXT_KEYS:
            hashed = _hash_identifier(child_value)
            if hashed is not None:
                redacted[key] = hashed
            continue

        if key in _RUNTIME_TEXT_CONTEXT_KEYS:
            safe_text = _safe_trace_text(child_value)
            if safe_text is not None:
                redacted[key] = safe_text
            continue

        if key in _RUNTIME_TEXT_LIST_CONTEXT_KEYS and isinstance(child_value, list):
            safe_items = [
                safe_text
                for item in child_value
                if (safe_text := _safe_trace_text(item)) is not None
            ]
            redacted[key] = safe_items
            continue

        if child_value is None or isinstance(child_value, (bool, int, float)):
            redacted[key] = child_value
            continue

        redacted[key] = _redact_untrusted_strings(child_value)

    return redacted


def _redact_log_event_context(context: Mapping[str, Any]) -> dict[str, Any]:
    """Preserve code-location metadata without retaining the log message."""

    redacted: dict[str, Any] = {}
    for child_key, child_value in context.items():
        key = str(child_key)
        if key in {"logger_name", "level_name", "module", "function", "source_file"}:
            safe_text = _safe_trace_text(child_value)
            if safe_text is not None:
                redacted[key] = safe_text
            continue
        if key == "line_number" and isinstance(child_value, int):
            redacted[key] = child_value
    return redacted


def _redact_contexts(contexts: dict[str, Any]) -> dict[str, Any]:
    """Redact custom contexts while preserving Sentry trace bookkeeping."""

    redacted: dict[str, Any] = {}
    for context_key, context_value in contexts.items():
        normalized_key = str(context_key)
        if normalized_key == "trace" and isinstance(context_value, Mapping):
            redacted[normalized_key] = _redact_trace_fields(context_value)
            continue

        if normalized_key == "runtime_exception" and isinstance(context_value, Mapping):
            redacted[normalized_key] = _redact_runtime_exception_context(context_value)
            continue

        if normalized_key == "log_event" and isinstance(context_value, Mapping):
            redacted[normalized_key] = _redact_log_event_context(context_value)
            continue

        redacted[normalized_key] = _redact_untrusted_strings(context_value)

    return redacted


def _redact_spans(spans: list[Any]) -> list[Any]:
    """Redact transaction span payloads while preserving low-risk trace fields."""

    redacted: list[Any] = []
    for span in spans:
        if not isinstance(span, Mapping):
            continue

        safe_span = _redact_trace_fields(span)
        for key, value in span.items():
            normalized_key = str(key)
            if normalized_key in safe_span:
                continue
            if normalized_key in _SPAN_NUMERIC_KEYS and _is_real_number(value):
                safe_span[normalized_key] = value
            elif normalized_key in _SPAN_TIMESTAMP_KEYS:
                safe_timestamp = _safe_sentry_timestamp(value)
                if safe_timestamp is not None:
                    safe_span[normalized_key] = safe_timestamp
            elif normalized_key == "same_process_as_parent" and isinstance(value, bool):
                safe_span[normalized_key] = value
            elif normalized_key == "data":
                safe_span[normalized_key] = _redact_span_data(value)
            elif (
                normalized_key == "description"
                and str(span.get("op", "")).startswith("gen_ai.")
                and (safe_text := _safe_gen_ai_text(value)) is not None
            ):
                safe_span[normalized_key] = safe_text
            elif normalized_key in {"description", "tags"}:
                safe_span[normalized_key] = _redact_untrusted_strings(value)

        redacted.append(safe_span)

    return redacted


def _span_priority(span: Mapping[str, Any]) -> int:
    op = str(span.get("op") or "")
    status = str(span.get("status") or "")
    if op.startswith("gen_ai."):
        return 0
    if status and status not in {"ok", "unknown", "unset"}:
        return 1
    return 2


def _limit_transaction_spans(
    spans: list[Any],
    *,
    max_spans: int | None = None,
) -> tuple[list[Any], int]:
    """Keep transaction events under Sentry ingest limits while preserving GenAI spans."""

    if max_spans is None:
        max_spans = get_sentry_settings().transaction_retained_spans_max
    if len(spans) <= max_spans:
        return spans, 0

    indexed_spans = [
        (index, span)
        for index, span in enumerate(spans)
        if isinstance(span, Mapping)
    ]
    selected_indexes: set[int] = set()
    for priority in (0, 1, 2):
        for index, span in indexed_spans:
            if len(selected_indexes) >= max_spans:
                break
            if index in selected_indexes:
                continue
            if _span_priority(span) == priority:
                selected_indexes.add(index)
        if len(selected_indexes) >= max_spans:
            break

    retained = [
        span
        for index, span in enumerate(spans)
        if index in selected_indexes
    ]
    return retained, len(spans) - len(retained)


def _record_span_redaction_counts(
    event: dict[str, Any],
    *,
    total_before: int,
    retained: int,
    dropped: int,
) -> None:
    if dropped <= 0:
        return

    contexts = event.setdefault("contexts", {})
    if not isinstance(contexts, dict):
        return
    trace_context = contexts.setdefault("trace", {})
    if not isinstance(trace_context, dict):
        return
    trace_data = trace_context.setdefault("data", {})
    if not isinstance(trace_data, dict):
        return

    trace_data["ai_curation.sentry.spans.total_before_redactor"] = total_before
    trace_data["ai_curation.sentry.spans.retained_by_redactor"] = retained
    trace_data["ai_curation.sentry.spans.dropped_by_redactor"] = dropped


def _remove_stack_frame_vars(container: dict[str, Any]) -> None:
    """Drop stack-frame locals if an event already contains them."""

    values = container.get("values")
    if not isinstance(values, list):
        return

    for value in values:
        if not isinstance(value, dict):
            continue
        stacktrace = value.get("stacktrace")
        if not isinstance(stacktrace, dict):
            continue
        frames = stacktrace.get("frames")
        if not isinstance(frames, list):
            continue
        for frame in frames:
            if isinstance(frame, dict):
                frame.pop("vars", None)


def _redact_event(event: dict[str, Any]) -> dict[str, Any]:
    """Redact sensitive or curator/document-derived data before Sentry upload."""

    raw_contexts = event.get("contexts")
    raw_spans = event.get("spans")
    raw_tags = event.get("tags")
    scrubbed = _scrub_value(event)
    if not isinstance(scrubbed, dict):
        return {}

    request = scrubbed.get("request")
    if isinstance(request, dict):
        request.pop("query_string", None)
        request.pop("data", None)
        request.pop("cookies", None)
        if isinstance(request.get("url"), str):
            request["url"] = _redact_request_url(request["url"])

    if _content_redaction_enabled():
        for key in ("message", "logentry"):
            if key in scrubbed:
                scrubbed[key] = _REDACTED

    if isinstance(scrubbed.get("extra"), dict):
        # The SDK's argv integration includes CLI credentials and raw identifiers.
        scrubbed["extra"].pop("sys.argv", None)
        scrubbed["extra"] = _redact_untrusted_strings(scrubbed["extra"])
    if isinstance(raw_contexts, dict):
        scrubbed["contexts"] = _redact_contexts(raw_contexts)
    if isinstance(raw_spans, list):
        redacted_spans = _redact_spans(raw_spans)
        limited_spans, dropped_spans = _limit_transaction_spans(redacted_spans)
        scrubbed["spans"] = limited_spans
        _record_span_redaction_counts(
            scrubbed,
            total_before=len(redacted_spans),
            retained=len(limited_spans),
            dropped=dropped_spans,
        )
    if isinstance(raw_tags, Mapping):
        scrubbed_tags = scrubbed.setdefault("tags", {})
        if isinstance(scrubbed_tags, dict):
            # Application identifiers are distinct from native Sentry trace IDs.
            for identifier_key, canonical_key in _SENTRY_CORRELATION_TAG_KEYS.items():
                scrubbed_tags.pop(identifier_key, None)
                value = raw_tags.get(identifier_key)
                if (
                    canonical_key not in raw_tags
                    and isinstance(value, str)
                    and SENTRY_IDENTIFIER_HASH_PATTERN.fullmatch(value)
                ):
                    scrubbed_tags[canonical_key] = value
            for tag_key in _SENTRY_CORRELATION_TAG_KEYS.values():
                tag_value = raw_tags.get(tag_key)
                if tag_value is None:
                    continue
                scrubbed_tags[tag_key] = (
                    tag_value
                    if isinstance(tag_value, str)
                    and SENTRY_IDENTIFIER_HASH_PATTERN.fullmatch(tag_value)
                    else _REDACTED
                )

    breadcrumbs = scrubbed.get("breadcrumbs")
    if isinstance(breadcrumbs, dict) and isinstance(breadcrumbs.get("values"), list):
        for breadcrumb in breadcrumbs["values"]:
            if isinstance(breadcrumb, dict):
                breadcrumb.pop("message", None)
                breadcrumb.pop("data", None)

    exception = scrubbed.get("exception")
    if isinstance(exception, dict) and isinstance(exception.get("values"), list):
        # The exception value is the single most useful line in an alert. It is
        # replaced only when content redaction is explicitly switched back on.
        if _content_redaction_enabled():
            for value in exception["values"]:
                if isinstance(value, dict) and "value" in value:
                    value["value"] = _REDACTED
        else:
            for value in exception["values"]:
                if isinstance(value, dict) and isinstance(value.get("value"), str):
                    value["value"] = _scrub_string(value["value"])
        _remove_stack_frame_vars(exception)

    threads = scrubbed.get("threads")
    if isinstance(threads, dict):
        _remove_stack_frame_vars(threads)

    return scrubbed


def _safe_log_record_text(value: Any, *, fallback: str) -> str:
    safe_text = _safe_trace_text(value)
    return safe_text if safe_text is not None else fallback


def _with_safe_log_record_metadata(
    event: dict[str, Any],
    hint: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Attach grouping metadata for promoted log events without using message text."""

    log_record = (hint or {}).get("log_record")
    if not isinstance(log_record, logging.LogRecord):
        return event
    if getattr(log_record, _SENTRY_SKIP_LOG_EVENT_ATTRIBUTE, False):
        return None

    logger_name = _safe_log_record_text(log_record.name, fallback="unknown")
    level_name = _safe_log_record_text(log_record.levelname, fallback="UNKNOWN")
    module = _safe_log_record_text(log_record.module, fallback="unknown")
    function = _safe_log_record_text(log_record.funcName, fallback="unknown")
    source_file = _safe_log_record_text(log_record.filename, fallback="unknown")
    line_number = log_record.lineno if isinstance(log_record.lineno, int) else 0

    enriched = dict(event)
    tags: dict[str, Any] = {}
    raw_tags = event.get("tags")
    if isinstance(raw_tags, Mapping):
        tags.update((str(key), value) for key, value in raw_tags.items())
    tags.update(
        {
            "log.logger_name": logger_name,
            "log.level": level_name,
        }
    )
    enriched["tags"] = tags

    contexts: dict[str, Any] = {}
    raw_contexts = event.get("contexts")
    if isinstance(raw_contexts, Mapping):
        contexts.update((str(key), value) for key, value in raw_contexts.items())
    contexts["log_event"] = {
        "logger_name": logger_name,
        "level_name": level_name,
        "module": module,
        "function": function,
        "source_file": source_file,
        "line_number": line_number,
    }
    enriched["contexts"] = contexts
    enriched["fingerprint"] = [
        "ai-curation-log-v1",
        logger_name,
        module,
        function,
        source_file,
        str(line_number),
    ]
    return enriched


def _add_safe_log_event_title(event: dict[str, Any]) -> None:
    contexts = event.get("contexts")
    if not isinstance(contexts, Mapping):
        return
    log_context = contexts.get("log_event")
    if not isinstance(log_context, Mapping):
        return

    level_name = _safe_trace_text(log_context.get("level_name")) or "ERROR"
    logger_name = _safe_trace_text(log_context.get("logger_name")) or "unknown"
    source_file = _safe_trace_text(log_context.get("source_file")) or "unknown"
    line_number = log_context.get("line_number")
    safe_line_number = line_number if isinstance(line_number, int) else 0
    event["logentry"] = {
        "message": (
            f"{level_name} log from {logger_name} at "
            f"{source_file}:{safe_line_number}"
        )
    }


@lru_cache(maxsize=1)
def _owned_diagnostic_error_types() -> tuple[type, ...]:
    """Our own error types, whose structured detail is worth publishing.

    The allowlist is not a privacy boundary. It keeps third-party exceptions
    that happen to expose ``.code`` or ``.details`` from tagging most events
    with a context that means nothing.
    """
    # streaming_tools imports this module at module scope, so this is a real
    # cycle, deferred only by importing late. An ImportError here used to
    # propagate out of before_send and make Sentry drop the event, which would
    # lose exactly the error class this ticket exists to preserve. Resolved
    # once, and never allowed to raise.
    resolved: list[type] = []
    for module_path, name in (
        ("src.lib.agent_studio.profile_conformance", "EnvelopeIntegrityError"),
        ("src.lib.agent_studio.profile_conformance", "ProfileConformanceError"),
        ("src.schemas.evidence_workspace", "EvidenceIntegrityError"),
        ("src.lib.openai_agents.streaming_tools", "SpecialistOutputError"),
    ):
        try:
            resolved.append(getattr(importlib.import_module(module_path), name))
        except Exception:  # pragma: no cover - import cycle or partial init
            continue
    return tuple(resolved)


def _scrub_credential_values(value: Any, *, depth: int = 0) -> Any:
    """Redact credential-shaped VALUES, leaving everything else intact.

    KANBAN-1771 keeps credential redaction and drops the rest. Key-based
    redaction is not enough here: a SQLAlchemy connection error stringifies
    with its DSN, and a request dump can carry an Authorization header, both
    under ordinary keys like ``error``.
    """
    # Every other scrubber in this module guards depth (_MAX_REDACTION_DEPTH).
    # Without it, a deeply nested or self-referential details payload raises
    # RecursionError inside before_send and the event is dropped.
    if depth > _MAX_REDACTION_DEPTH:
        return _REDACTED
    if isinstance(value, str):
        return _scrub_string(value)
    if isinstance(value, Mapping):
        return {
            key: _scrub_credential_values(item, depth=depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_scrub_credential_values(item, depth=depth + 1) for item in value]
    return value


def _structured_error_detail(hint: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Publish the diagnostic payload our own errors already carry.

    KANBAN-1771. These errors know the exact field path, reason, expected shape
    and actual kind, and the persistence failures carry the underlying database
    error. None of it reached Sentry, because the message is replaced wholesale
    during scrubbing, so an alert said only "Record does not conform to its
    saved output structure" while the offending field stayed unknown.

    Chris's decision (2026-09-18): this Sentry is self-hosted in the same
    compose stack, the payloads are published literature and extraction output
    rather than personal data, and over-scrubbing them cost more than it
    protected. So curator and document content goes in by default. When
    SENTRY_CONTENT_REDACTION_ENABLED is enabled, untrusted diagnostic strings
    are filtered while exception classifications remain available.

    Two limits remain, and neither is about privacy:

    * Credential-shaped values are redacted, because the ticket keeps
      credential redaction and a DSN or bearer token can sit inside an
      ordinary-looking string.
    * The context is size-bounded, because Sentry drops an over-large event
      outright. An unbounded context would lose the whole alert, which is the
      opposite of what this ticket is for.
    """
    exc_info = (hint or {}).get("exc_info")
    if not isinstance(exc_info, tuple) or len(exc_info) < 2:
        return None
    error = exc_info[1]
    if error is None:
        return None

    # Walk the cause chain. A caller can re-raise a conformance or integrity
    # failure as a SpecialistOutputError with no details (main's direct-chat
    # persistence in runner.py does), and reading only the top-level exception
    # would then lose the field-level diagnosis. The first owned error to supply
    # each field wins, so the outermost context is kept and the root cause adds
    # what the wrapper lacks. Bounded and cycle-safe.
    owned_types = _owned_diagnostic_error_types()
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(chain) < 8:
        seen.add(id(current))
        if isinstance(current, owned_types):
            chain.append(current)
        current = current.__cause__ or current.__context__
    if not chain:
        return None

    max_entries = get_sentry_structured_error_max_entries()
    max_chars = get_sentry_structured_error_max_chars()
    detail: dict[str, Any] = {}
    for link in chain:
        for attribute in ("issues", "details"):
            if attribute in detail:
                continue
            value = getattr(link, attribute, None)
            if isinstance(value, list) and value:
                detail[attribute] = value[:max_entries]
                if len(value) > max_entries:
                    detail[f"{attribute}_omitted"] = len(value) - max_entries
        code = getattr(link, "code", None)
        if "code" not in detail and isinstance(code, str) and code:
            detail["code"] = code
        unknown_fields = getattr(link, "unknown_fields", None)
        if "unknown_fields" not in detail and isinstance(unknown_fields, tuple) and unknown_fields:
            detail["unknown_fields"] = [
                str(name) for name in unknown_fields[:max_entries]
            ]

    if not detail:
        return None
    detail["exception_type"] = type(error).__name__
    if len(chain) > 1 or chain[0] is not error:
        detail["cause_types"] = [type(link).__name__ for link in chain]
    detail = _scrub_credential_values(detail)
    if _content_redaction_enabled():
        # These fields can contain extraction text, SQL parameters, and
        # user-defined field names. Keep only the trusted classifications
        # (code, exception_type, cause_types) and numeric omission counts intact.
        for attribute in ("issues", "details", "unknown_fields"):
            if attribute in detail:
                detail[attribute] = _redact_untrusted_strings(detail[attribute])

    # Trim entries rather than drop the context, so a very noisy failure still
    # arrives with usable diagnosis instead of being discarded by Sentry.
    for attribute in ("details", "issues"):
        while len(json.dumps(detail, default=str)) > max_chars:
            current = detail.get(attribute)
            if not isinstance(current, list) or not current:
                break
            if len(current) == 1:
                detail[attribute] = [
                    json.dumps(current[0], default=str)[:max_chars // 2]
                ]
                break
            kept = len(current) // 2
            detail[attribute] = current[:kept]
            detail[f"{attribute}_omitted"] = (
                detail.get(f"{attribute}_omitted", 0) + (len(current) - kept)
            )

    # The loop only trims list-shaped keys, so a detail whose bulk is elsewhere
    # (a long unknown_fields, a single huge entry) could still exceed the cap
    # and be dropped by Sentry as too_large. Guarantee the bound.
    if len(json.dumps(detail, default=str)) > max_chars:
        detail = {
            "exception_type": detail.get("exception_type"),
            "code": detail.get("code"),
            "truncated": True,
            "reason": "structured detail exceeded the Sentry context budget",
        }
    return detail


def _is_owned_sdk_capture(event: Mapping[str, Any], hint: Mapping[str, Any] | None) -> bool:
    """Defer the Agents integration's live exception to its terminal reporter."""
    exception = event.get("exception")
    values = exception.get("values") if isinstance(exception, Mapping) else None
    if not isinstance(values, list) or not values or not isinstance(values[-1], Mapping):
        return False
    mechanism = values[-1].get("mechanism")
    if not isinstance(mechanism, Mapping) or mechanism.get("type") != "openai_agents":
        return False
    exc_info = (hint or {}).get("exc_info")
    if not isinstance(exc_info, tuple) or len(exc_info) < 2 or not isinstance(exc_info[1], Exception):
        return False
    if terminal_failure_capture_owned(sdk_exceptions=True):
        return True
    # Import only on this SDK path. An early-startup/import failure must retain
    # the original event, never make before_send raise and lose that failure.
    try:
        from src.lib.validation_review.provider import ACTIVE_BUDGET
        from src.lib.validation_review.stops import review_stop

        budget = ACTIVE_BUDGET.get()
        stop = review_stop(exc_info[1])
        # Existing owner classification treats all timeouts as expiry. Only our
        # own deadline is quiet; retain SDK reporting of provider timeouts.
        if isinstance(stop, TimeoutError) and not getattr(stop, "_review_deadline_expired", False):
            return False
        return budget is not None and budget.execution.capture_owner_active
    except Exception:
        return False


def before_send(
    event: dict[str, Any],
    hint: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Redact error events before Sentry upload."""

    if _is_owned_sdk_capture(event, hint):
        return None
    if _is_known_httpcore_closed_loop_cleanup(event):
        return None
    if _reports_already_captured_exception(hint):
        return None
    enriched = _with_safe_log_record_metadata(event, hint)
    if enriched is None:
        return None
    scrubbed = _redact_event(enriched)
    if isinstance((hint or {}).get("log_record"), logging.LogRecord):
        _add_safe_log_event_title(scrubbed)
    # Structured detail applies its own content policy so safe exception
    # classifications survive even when content redaction is enabled.
    structured_detail = _structured_error_detail(hint)
    if structured_detail:
        contexts = scrubbed.setdefault("contexts", {})
        if isinstance(contexts, dict):
            contexts["error_detail"] = structured_detail
    return scrubbed


def exception_chain_already_captured(exc: Any) -> bool:
    seen: set[int] = set()
    while isinstance(exc, BaseException) and id(exc) not in seen:
        seen.add(id(exc))
        if getattr(exc, "_ai_curation_sentry_captured", False):
            return True
        exc = exc.__cause__
    return False


def _reports_already_captured_exception(hint: Mapping[str, Any] | None) -> bool:
    """Whether this event re-reports a failure an application capture already owns.

    Application reporters mark an exception once it is captured (for example
    ``report_payload_contract_violation``). A wrapper that later re-raises it
    with ``raise ... from``, logs it with ``exc_info``, or logs it as a message
    argument would otherwise create a second event for one underlying failure.
    """

    hint = hint or {}
    candidates: list[Any] = []
    exc_info = hint.get("exc_info")
    if isinstance(exc_info, tuple) and len(exc_info) >= 2:
        candidates.append(exc_info[1])
    log_record = hint.get("log_record")
    if isinstance(log_record, logging.LogRecord):
        record_exc_info = log_record.exc_info
        if (
            isinstance(record_exc_info, tuple)
            and len(record_exc_info) >= 2
            and record_exc_info[1] is not None
        ):
            # The record's own exception is the failure being reported; a
            # captured exception merely mentioned in its arguments must not
            # suppress a distinct error.
            candidates.append(record_exc_info[1])
        elif isinstance(log_record.args, tuple):
            candidates.extend(
                arg for arg in log_record.args if isinstance(arg, BaseException)
            )
    return any(exception_chain_already_captured(candidate) for candidate in candidates)


def _is_known_httpcore_closed_loop_cleanup(event: Mapping[str, Any]) -> bool:
    """Match the exact harmless HTTPX/httpcore close-after-loop logging event."""

    # ``culprit`` is derived by Sentry during server-side event processing and
    # is therefore absent when this client-side hook runs.  The exception
    # mechanism and complete third-party frame signature are the stable inputs
    # available here.
    if event.get("logger") != "asyncio":
        return False
    values = ((event.get("exception") or {}).get("values") or [])
    if len(values) != 1 or not isinstance(values[0], Mapping):
        return False
    exception = values[0]
    mechanism = exception.get("mechanism") or {}
    if (
        exception.get("type") != "RuntimeError"
        or not isinstance(mechanism, Mapping)
        or mechanism.get("type") != "logging"
        or mechanism.get("handled") is not True
    ):
        return False
    frames = ((exception.get("stacktrace") or {}).get("frames") or [])
    frame_signatures = tuple(
        (frame.get("module"), frame.get("function"))
        for frame in frames
        if isinstance(frame, Mapping)
    )
    return (
        frame_signatures in _KNOWN_HTTPX_CLOSED_LOOP_FRAME_SIGNATURES
        and not any(
            frame.get("in_app") is True
            for frame in frames
            if isinstance(frame, Mapping)
        )
    )


def _is_successful_routine_transaction(event: Mapping[str, Any]) -> bool:
    if event.get("transaction") not in _ROUTINE_TRANSACTION_NAMES:
        return False
    trace_context = ((event.get("contexts") or {}).get("trace") or {})
    if not isinstance(trace_context, Mapping):
        return False
    status = str(trace_context.get("status") or "").strip().lower()
    return status in _SUCCESSFUL_TRANSACTION_STATUSES


def before_send_transaction(
    event: dict[str, Any],
    hint: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Redact transaction events before Sentry upload."""

    if _is_successful_routine_transaction(event):
        return None
    return _redact_event(event)


def _optional_ai_integrations(settings: SentrySettings) -> tuple[list[Any], list[type]]:
    enabled: list[Any] = []
    disabled: list[type] = []
    for module_name, class_name, opted_in, options in (
        (
            "sentry_sdk.integrations.openai_agents",
            "OpenAIAgentsIntegration",
            settings.openai_agents_integration_enabled,
            {},
        ),
        (
            "sentry_sdk.integrations.openai",
            "OpenAIIntegration",
            settings.openai_integration_enabled,
            {"include_prompts": settings.openai_include_prompts},
        ),
    ):
        try:
            integration_class = getattr(importlib.import_module(module_name), class_name)
        except Exception:
            logger.warning(
                "Optional Sentry integration %s.%s is unavailable", module_name, class_name,
            )
            continue

        if settings.ai_agents_monitoring_enabled and opted_in:
            try:
                enabled.append(integration_class(**options))
                continue
            except Exception:
                logger.warning(
                    "Optional Sentry integration %s.%s could not be configured", module_name, class_name,
                )

        # Without an explicit exclusion the SDK can install its own default instance.
        disabled.append(integration_class)

    return enabled, disabled


def initialize_sentry_if_configured() -> bool:
    """Initialize the Sentry SDK once when a safe DSN is configured."""

    global _INITIALIZED
    if _INITIALIZED:
        return True

    dsn = os.getenv("SENTRY_DSN", "").strip()
    if not dsn:
        return False
    if any(char.isspace() for char in dsn):
        raise RuntimeError("Sentry DSN contains whitespace.")

    settings = get_sentry_settings()
    allowed_schemes = ("https://", "http://") if settings.allow_insecure_dsn else ("https://",)
    if not dsn.lower().startswith(allowed_schemes):
        raise RuntimeError(
            "Sentry requires an HTTPS DSN unless HTTP is explicitly enabled with SENTRY_ALLOW_INSECURE_DSN"
        )

    try:
        sentry_sdk = importlib.import_module("sentry_sdk")
        fastapi_integration = importlib.import_module("sentry_sdk.integrations.fastapi")
        logging_integration = importlib.import_module("sentry_sdk.integrations.logging")
        starlette_integration = importlib.import_module("sentry_sdk.integrations.starlette")

        ai_integrations, disabled_integrations = _optional_ai_integrations(settings)
        init_kwargs: dict[str, Any] = {
            "dsn": dsn,
            "environment": settings.environment,
            "release": settings.release,
            "before_send": before_send,
            "before_send_transaction": before_send_transaction,
            "include_local_variables": False,
            # Never read or buffer HTTP request bodies (e.g. multipart uploads)
            # inside Starlette/FastAPI wrappers before endpoint checks run.
            "max_request_body_size": "never",
            "send_default_pii": settings.send_default_pii,
            "integrations": [
                # Explicit runtime helpers report sanitized 5xx HTTP failures; avoid
                # a second handled-HTTPException event from the framework integration.
                starlette_integration.StarletteIntegration(
                    failed_request_status_codes=set(),
                ),
                fastapi_integration.FastApiIntegration(
                    failed_request_status_codes=set(),
                ),
                logging_integration.LoggingIntegration(
                    level=logging.INFO,
                    event_level=settings.log_event_level,
                ),
                *ai_integrations,
            ],
            "disabled_integrations": disabled_integrations,
            "default_integrations": True,
            "stream_gen_ai_spans": bool(
                settings.ai_agents_monitoring_enabled and settings.gen_ai_stream_spans_enabled
            ),
        }
        if settings.traces_sample_rate is not None:
            init_kwargs["traces_sample_rate"] = settings.traces_sample_rate
        if settings.profiles_sample_rate is not None:
            init_kwargs["profiles_sample_rate"] = settings.profiles_sample_rate

        sentry_sdk.init(**init_kwargs)
        sentry_sdk.set_tag("app", "ai-curation")
        sentry_sdk.set_tag("component", "backend")
    except Exception:
        # Raise outside the handler so SDK exceptions cannot expose credentials.
        pass
    else:
        _INITIALIZED = True
        logger.info("Sentry application error reporting initialized")
        return True

    raise RuntimeError("Sentry SDK initialization failed. Check the DSN, SDK installation, and options.")


def _reset_sentry_for_tests() -> None:
    """Reset module state for unit tests."""

    global _INITIALIZED
    _INITIALIZED = False
