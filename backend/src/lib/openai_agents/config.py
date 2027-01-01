"""
Agent Configuration Module.

Centralizes all agent settings from environment variables.
Each agent can be configured individually via .env file.

Environment variable naming convention:
  AGENT_{AGENT_NAME}_{SETTING}

Example:
  AGENT_SUPERVISOR_MODEL=gpt-6.1-sol
  AGENT_PDF_MODEL=gpt-6.1-sol
  AGENT_PDF_TEMPERATURE=0.3
  AGENT_GENE_REASONING=medium

Provider Configuration:
  Providers are loaded from config/providers.yaml.
  Models are loaded from config/models.yaml and map to provider IDs.
  Unknown providers/models fail fast (no implicit fallback behavior).
"""

import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
from typing import Literal, Optional, TYPE_CHECKING, Union
from dataclasses import dataclass

from src.lib.flow_contract_limits import (
    FLOW_CUSTOM_INSTRUCTIONS_MAX_CHARS,
    FLOW_DEFINITION_MAX_NODES_DEFAULT,
    FLOW_DESCRIPTION_MAX_CHARS,
    FLOW_NAME_MAX_CHARS,
    FLOW_OUTPUT_FILENAME_TEMPLATE_MAX_CHARS,
    FLOW_STEP_GOAL_MAX_CHARS,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from agents import Model
    from agents.models.openai_responses import ResponsesWebSocketError
    from agents.retry import ModelRetryBackoffSettings

# =============================================================================
# LLM Provider Configuration
# =============================================================================

def get_llm_provider() -> str:
    """Get the catalog-selected default runner provider."""
    from src.lib.config.providers_loader import get_default_runner_provider

    return get_default_runner_provider().provider_id


def _normalize_provider_id(provider: Optional[str]) -> str:
    """Normalize provider key formatting."""
    return str(provider or "").strip().lower()


def get_disabled_llm_providers() -> frozenset[str]:
    """Explicit operator policy, independent of catalog visibility or credentials."""
    return frozenset(
        value.strip().lower()
        for value in os.getenv("LLM_DISABLED_PROVIDERS", "openrouter").split(",")
        if value.strip()
    )


class ProviderDisabledError(ValueError):
    """Safe, distinct error for a provider disabled by deployment policy."""

    def __init__(self, provider_id: str):
        self.provider_id = provider_id
        super().__init__(
            f"Provider '{provider_id}' is disabled by policy. Explicitly select an "
            "approved model and save a new agent revision; credential setup will not "
            "enable this provider."
        )


def is_provider_enabled(provider_id: str) -> bool:
    return _normalize_provider_id(provider_id) not in get_disabled_llm_providers()


def require_provider_enabled(provider_id: str) -> None:
    if not is_provider_enabled(provider_id):
        raise ProviderDisabledError(_normalize_provider_id(provider_id))


def get_allele_display_limit() -> int:
    return max(1, _get_env_int_with_fallback("AGR_ALLELE_DISPLAY_LIMIT", 20))


def get_allele_discovery_limit() -> int:
    return max(1, _get_env_int_with_fallback("AGR_ALLELE_DISCOVERY_LIMIT", 200))


def get_allele_discovery_max() -> int:
    return max(1, _get_env_int_with_fallback("AGR_ALLELE_DISCOVERY_MAX", 1000))


def get_allele_annotation_limit() -> int:
    return max(1, _get_env_int_with_fallback("AGR_ALLELE_ANNOTATION_LIMIT", 20))


def get_allele_query_timeout_ms() -> int:
    return max(1, _get_env_int_with_fallback("AGR_ALLELE_QUERY_TIMEOUT_MS", 15000))


def get_allele_fuzzy_min_token_length() -> int:
    return max(1, _get_env_int_with_fallback("AGR_ALLELE_FUZZY_MIN_TOKEN_LENGTH", 3))


def get_allele_reference_default_limit() -> int:
    """Default maximum alleles returned per cited-reference lookup (AGR_ALLELE_REFERENCE_DEFAULT_LIMIT, default 50)."""
    return max(1, _get_env_int_with_fallback("AGR_ALLELE_REFERENCE_DEFAULT_LIMIT", 50))


def get_allele_reference_max_limit() -> int:
    """Hard maximum alleles returned per cited-reference lookup (AGR_ALLELE_REFERENCE_MAX_LIMIT, default 200)."""
    return max(1, _get_env_int_with_fallback("AGR_ALLELE_REFERENCE_MAX_LIMIT", 200))


def get_allele_mutation_description_max_notes() -> int:
    """Maximum public mutation_description notes joined per allele record (AGR_ALLELE_MUTATION_DESCRIPTION_MAX_NOTES, default 3)."""
    return max(1, _get_env_int_with_fallback("AGR_ALLELE_MUTATION_DESCRIPTION_MAX_NOTES", 3))


def get_allele_mutation_description_max_chars() -> int:
    """Maximum characters retained in an allele's mutation_description text (AGR_ALLELE_MUTATION_DESCRIPTION_MAX_CHARS, default 1000)."""
    return max(1, _get_env_int_with_fallback("AGR_ALLELE_MUTATION_DESCRIPTION_MAX_CHARS", 1000))


def get_allele_max_cited_references() -> int:
    """Maximum structured cited_references allowed per staged allele mention (ALLELE_MAX_CITED_REFERENCES, default 10)."""
    return max(1, _get_env_int_with_fallback("ALLELE_MAX_CITED_REFERENCES", 10))


def _get_env_bool(key: str, default: bool) -> bool:
    """Parse boolean environment variable with resilient fallback."""
    raw = os.getenv(key)
    if raw is None:
        return default

    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False

    logger.warning("Invalid boolean value for %s: %s, using default %s", key, raw, default)
    return default


def _get_env_float_with_fallback(key: str, default: float) -> float:
    """Parse float environment variable with resilient fallback."""
    raw = os.getenv(key)
    if raw is None:
        return default

    try:
        return float(raw)
    except ValueError:
        logger.warning("Invalid float value for %s: %s, using default %s", key, raw, default)
        return default


def _get_env_int_with_fallback(key: str, default: int) -> int:
    """Parse int environment variable with resilient fallback."""
    raw = os.getenv(key)
    if raw is None:
        return default

    try:
        return int(raw)
    except ValueError:
        logger.warning("Invalid int value for %s: %s, using default %s", key, raw, default)
        return default


def _get_bounded_positive_env_int(
    key: str,
    default: int,
    maximum: int,
) -> int:
    """Read a positive integer and report when canonical capacity clamps it."""

    configured = _get_env_int_with_fallback(key, default)
    if configured < 1:
        logger.warning("%s=%s is below minimum 1; using 1", key, configured)
        configured = 1
    if configured > maximum:
        logger.warning(
            "%s=%s exceeds canonical maximum %s; using %s",
            key,
            configured,
            maximum,
            maximum,
        )
    return min(configured, maximum)


def get_batch_page_max() -> int:
    """Maximum summaries or observed IDs per request."""
    return max(1, _get_env_int_with_fallback("BATCH_PAGE_MAX", 100))


def get_batch_page_default() -> int:
    """Default number of batch summaries per page."""
    return max(1, _get_env_int_with_fallback("BATCH_PAGE_DEFAULT", 20))


def get_batch_terminal_window_seconds() -> int:
    """Recent terminal discovery coverage in seconds."""
    return max(1, _get_env_int_with_fallback("BATCH_TERMINAL_WINDOW_SECONDS", 86400))


def get_batch_zip_metadata_chunk_size() -> int:
    """Maximum distinct output IDs per owner-filtered batch ZIP metadata query."""
    return max(1, _get_env_int_with_fallback("BATCH_ZIP_METADATA_CHUNK_SIZE", 500))


def get_batch_metadata_chunk_size() -> int:
    """Maximum identities per detail metadata SQL query."""
    return max(1, _get_env_int_with_fallback("BATCH_METADATA_CHUNK_SIZE", 100))


def get_batch_worker_lease_seconds() -> int:
    """Duration of an exclusive batch worker lease before crash recovery."""
    return max(1, _get_env_int_with_fallback("BATCH_WORKER_LEASE_SECONDS", 120))


def get_batch_cancel_poll_interval_seconds() -> float:
    """Time between durable cancellation checks during an active batch document."""
    name = "BATCH_CANCEL_POLL_INTERVAL_SECONDS"
    seconds = float(_get_env(name, "1"))
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return seconds


def get_batch_worker_heartbeat_seconds() -> int:
    """Interval between durable batch worker lease heartbeats."""
    return max(1, _get_env_int_with_fallback("BATCH_WORKER_HEARTBEAT_SECONDS", 30))


def get_batch_recovery_max_concurrency() -> int:
    """Maximum persisted batches processed concurrently during startup recovery."""
    return max(1, _get_env_int_with_fallback("BATCH_RECOVERY_MAX_CONCURRENCY", 4))


def get_batch_max_parallel_papers() -> int:
    """Process-wide cap on batch papers executing concurrently across all batches.

    Controlled by BATCH_MAX_PARALLEL_PAPERS (minimum 1, default 1 for dark-launch).
    """
    return max(1, _get_env_int_with_fallback("BATCH_MAX_PARALLEL_PAPERS", 1))


def get_main_loop_lag_check_interval_seconds() -> float:
    """Seconds between main asyncio event-loop lag monitor checks."""
    value = _get_env_float_with_fallback("MAIN_LOOP_LAG_CHECK_INTERVAL_SECONDS", 1.0)
    if not math.isfinite(value) or value <= 0:
        logger.warning(
            "Invalid MAIN_LOOP_LAG_CHECK_INTERVAL_SECONDS=%s; using default 1.0",
            value,
        )
        return 1.0
    return value


def get_main_loop_lag_warn_ms() -> float:
    """Main asyncio event-loop lag warning threshold in milliseconds."""
    value = _get_env_float_with_fallback("MAIN_LOOP_LAG_WARN_MS", 100.0)
    if not math.isfinite(value) or value <= 0:
        logger.warning(
            "Invalid MAIN_LOOP_LAG_WARN_MS=%s; using default 100.0",
            value,
        )
        return 100.0
    return value


def get_submission_attempt_retention_days() -> int:
    """Days to retain terminal direct-submission attempts for audit and deduplication."""
    return max(1, _get_env_int_with_fallback("SUBMISSION_ATTEMPT_RETENTION_DAYS", 90))


def get_submission_attempt_cleanup_interval_seconds() -> int:
    """Seconds between periodic submission-attempt retention cleanup passes."""
    return max(
        1,
        _get_env_int_with_fallback("SUBMISSION_ATTEMPT_CLEANUP_INTERVAL_SECONDS", 3600),
    )


def get_abc_topic_tag_submission_enabled() -> bool:
    """Feature kill switch for topic-entity-tag direct submission."""
    return _get_env_bool("ABC_TOPIC_TAG_SUBMISSION_ENABLED", False)


def get_abc_topic_tag_submission_base_url() -> str:
    """Base URL for topic-entity-tag direct submission, falling back to the configured literature API base URL."""
    explicit = os.getenv("ABC_TOPIC_TAG_SUBMISSION_BASE_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    return os.getenv("ABC_LITERATURE_API_BASE_URL", "").strip().rstrip("/")


def get_abc_topic_tag_submission_timeout_seconds() -> float:
    """HTTP timeout in seconds for topic-entity-tag readiness and direct-submission calls."""
    value = _get_env_float_with_fallback("ABC_TOPIC_TAG_SUBMISSION_TIMEOUT_SECONDS", 20.0)
    if not math.isfinite(value) or value <= 0:
        logger.warning(
            "Invalid ABC_TOPIC_TAG_SUBMISSION_TIMEOUT_SECONDS=%s; using default 20.0",
            value,
        )
        return 20.0
    return value


def is_retryable_groq_tool_call_error(exc: Exception) -> bool:
    """Return True when an exception matches known transient Groq tool-call parse failures."""
    text = str(exc or "").lower()
    if not text:
        return False

    markers = (
        "failed to parse tool call arguments as json",
        "tool call arguments are not valid json",
        "invalid json in tool arguments",
        "tool_use_failed",
        "midstreamfallbackerror",
        "groqexception",
    )
    return any(marker in text for marker in markers)


def get_groq_tool_call_max_retries() -> int:
    """Max retries for transient Groq tool-call parse failures."""
    retries = _get_env_int_with_fallback("GROQ_TOOL_CALL_MAX_RETRIES", 2)
    return max(0, retries)


def get_groq_tool_call_retry_delay_seconds() -> float:
    """Base delay in seconds between Groq tool-call retry attempts."""
    delay = _get_env_float_with_fallback("GROQ_TOOL_CALL_RETRY_DELAY_SECONDS", 1.0)
    return max(0.0, delay)


def get_responses_input_item_id_retries() -> int:
    """Highest runner retry attempt at which a refused-item-ID request is resent.

    OPENAI_RESPONSES_INPUT_ITEM_ID_RETRIES. Since 2026-11-07 OpenAI sometimes
    refuses the SDK's exact replay of a function call it returned itself
    (``invalid_request_error``, ``unsupported_parameter``, param ``input``); a
    fresh connection accepted the same request. The refused request is resent
    unchanged while the model call's retry attempt, which counts every failed
    try of that call, is at most this value: with the default 1 it is resent
    only when the refusal is the call's first failure. 0 turns the resend off.
    The same window applies to the refusal of one replayed input position
    (param ``input[N]``, ALL-1558) and to the refusal of a tool namespace on a
    reused connection (param ``tools[N]``, ALL-1599), which a resend over a
    fresh connection also clears.
    ``OPENAI_MODEL_MAX_RETRIES`` still bounds every runner-managed retry.
    """

    return max(0, _get_env_int_with_fallback("OPENAI_RESPONSES_INPUT_ITEM_ID_RETRIES", 1))


def get_openai_compatible_http_max_retries() -> int:
    """Maximum SDK HTTP retries for ordinary OpenAI-compatible providers.

    Controlled OpenRouter routes always override this value to zero so one
    application model call cannot trigger a fresh router decision.
    """

    retries = _get_env_int_with_fallback("OPENAI_COMPATIBLE_HTTP_MAX_RETRIES", 2)
    return max(0, retries)


def _apply_provider_tool_call_overrides(
    *,
    provider: str,
    temperature: Optional[float],
    parallel_tool_calls: bool,
) -> tuple[Optional[float], bool]:
    """Apply provider-specific safeguards without affecting other providers."""
    if provider != "groq":
        return temperature, parallel_tool_calls

    # Groq local tool-calling guidance favors low temperatures and retries.
    # Keep this provider-specific so OpenAI/Gemini behavior is unchanged.
    temperature_cap = _get_env_float_with_fallback("GROQ_TOOL_TEMPERATURE_MAX", 0.0)
    effective_temperature = temperature
    if effective_temperature is not None and effective_temperature > temperature_cap:
        logger.info(
            "Capping Groq temperature from %s to %s for tool-calling stability",
            effective_temperature,
            temperature_cap,
        )
        effective_temperature = temperature_cap

    parallel_enabled = _get_env_bool("GROQ_PARALLEL_TOOL_CALLS_ENABLED", False)
    effective_parallel = parallel_tool_calls and parallel_enabled

    return effective_temperature, effective_parallel


def _get_provider_definition(provider_id: str):
    """Return provider definition or raise a strict validation error."""
    from src.lib.config.providers_loader import get_provider

    provider = get_provider(provider_id)
    if provider is None:
        raise ValueError(f"Unknown provider_id: {provider_id}")
    return provider


def _resolve_provider_from_override(provider_override: Optional[str]) -> str:
    """Resolve and validate provider override or return default runner provider."""
    if provider_override:
        provider_id = _normalize_provider_id(provider_override)
        if not provider_id:
            raise ValueError("provider_override must be non-empty when provided")
        _get_provider_definition(provider_id)
        return provider_id
    return get_llm_provider()


def _get_model_definition(model_name: str):
    """Return model definition from catalog or fail fast."""
    from src.lib.config.models_loader import get_model

    model_id = str(model_name or "").strip()
    if not model_id:
        raise ValueError("model_name is required")
    model_def = get_model(model_id)
    if model_def is None:
        raise ValueError(f"Unknown model_id: {model_id}")
    return model_def


def is_gemini_provider(provider: Optional[str] = None) -> bool:
    """Check if the provider resolves to Gemini."""
    return _resolve_provider_from_override(provider) == "gemini"


def is_groq_provider(provider: Optional[str] = None) -> bool:
    """Check if the provider resolves to Groq."""
    return _resolve_provider_from_override(provider) == "groq"


def resolve_model_provider(model_name: str, provider_override: Optional[str] = None) -> str:
    """Resolve provider for model with strict catalog validation."""
    if provider_override:
        return _resolve_provider_from_override(provider_override)

    model_def = _get_model_definition(model_name)
    provider_id = _normalize_provider_id(model_def.provider)
    if not provider_id:
        raise ValueError(f"Model '{model_name}' has empty provider in models.yaml")
    _get_provider_definition(provider_id)
    return provider_id


def runtime_model_uses_provider(model: object, provider_id: str) -> bool:
    """Return whether a runtime model carries or resolves to ``provider_id``.

    Direct compatible models carry provider metadata because their stable upstream
    model IDs intentionally do not encode the provider. String models continue to
    resolve through the canonical model catalog.
    """
    expected_provider_id = _normalize_provider_id(provider_id)
    if not expected_provider_id:
        raise ValueError("provider_id is required")

    explicit_provider_id = _normalize_provider_id(
        getattr(model, "_agr_provider_id", None)
    )
    if explicit_provider_id:
        return explicit_provider_id == expected_provider_id

    model_id = model if isinstance(model, str) else getattr(model, "model", None)
    if not str(model_id or "").strip():
        return False
    try:
        return resolve_model_provider(str(model_id).strip()) == expected_provider_id
    except ValueError:
        return False


def get_api_key(provider_override: Optional[str] = None) -> Optional[str]:
    """Get API key for a specific provider (or default runner provider)."""
    provider_id = _resolve_provider_from_override(provider_override)
    require_provider_enabled(provider_id)
    provider = _get_provider_definition(provider_id)
    return os.getenv(provider.api_key_env)


def get_base_url(provider_override: Optional[str] = None) -> Optional[str]:
    """Get base URL for a specific provider (or default runner provider)."""
    provider_id = _resolve_provider_from_override(provider_override)
    provider = _get_provider_definition(provider_id)
    if provider.base_url_env:
        env_value = os.getenv(provider.base_url_env)
        if env_value:
            return env_value
    return provider.default_base_url or None


def get_model_for_agent(
    model_name: str,
    provider_override: Optional[str] = None,
) -> Union[str, "Model"]:
    """Get the appropriate model object for an agent.

    Native OpenAI uses the runner's request-scoped provider by returning the model
    name. Other OpenAI-compatible providers receive a concrete Agents SDK model
    backed by their own direct ``OpenAIProvider`` client.

    Args:
        model_name: The model name (e.g., "gpt-6.1-sol", "gemini-3-pro-preview")

    Returns:
        Model name string for native OpenAI, or a direct SDK model otherwise.
    """
    from src.lib.config.models_loader import resolve_model_id

    # A replaced model id is requested as the catalog entry replacing it (ALL-1708).
    model_name = resolve_model_id(str(model_name or "").strip())
    provider_id = resolve_model_provider(model_name, provider_override)
    require_provider_enabled(provider_id)
    provider = _get_provider_definition(provider_id)
    api_key = get_api_key(provider.provider_id)
    if not str(api_key or "").strip():
        raise ValueError(f"{provider.api_key_env} environment variable not set")

    if provider.driver == "openai_native":
        return model_name

    if provider.driver == "openai_compatible":
        from agents import OpenAIProvider
        from agents.models.openai_provider import shared_http_client
        from openai import AsyncOpenAI

        base_url = get_base_url(provider.provider_id)
        if not str(base_url or "").strip():
            raise ValueError(
                f"Provider '{provider.provider_id}' requires a configured OpenAI-compatible "
                "base URL"
            )
        logger.info(
            "Creating direct OpenAI-compatible model for %s: %s (api_mode=%s)",
            provider.provider_id,
            model_name,
            provider.api_mode,
        )
        openai_client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            http_client=shared_http_client(),
            max_retries=(
                0
                if getattr(provider, "telemetry_adapter", None) == "openrouter"
                else get_openai_compatible_http_max_retries()
            ),
        )
        model_provider = OpenAIProvider(
            openai_client=openai_client,
            use_responses=provider.api_mode == "responses",
            use_responses_websocket=False,
            strict_feature_validation=True,
        )
        has_configured_adapter = bool(
            getattr(provider, "request_extra_body", {})
            or getattr(provider, "request_headers", {})
            or getattr(provider, "forbidden_request_fields", ())
            or getattr(provider, "omit_usage_request", False)
            or getattr(provider, "omit_parallel_tool_calls_when_enabled", False)
            or getattr(provider, "telemetry_adapter", None)
        )
        if has_configured_adapter:
            from src.lib.openai_agents.provider_model import (
                ProviderConfiguredChatCompletionsModel,
            )

            model = ProviderConfiguredChatCompletionsModel(
                model=model_name,
                openai_client=openai_client,
                strict_feature_validation=True,
                provider_id=provider.provider_id,
                request_extra_body=getattr(provider, "request_extra_body", {}),
                request_headers=getattr(provider, "request_headers", {}),
                forbidden_request_fields=getattr(
                    provider, "forbidden_request_fields", ()
                ),
                omit_usage_request=getattr(provider, "omit_usage_request", False),
                omit_parallel_tool_calls_when_enabled=getattr(
                    provider, "omit_parallel_tool_calls_when_enabled", False
                ),
                telemetry_adapter=getattr(provider, "telemetry_adapter", None),
                disable_model_retries=(
                    getattr(provider, "telemetry_adapter", None) == "openrouter"
                ),
            )
        else:
            model = model_provider.get_model(model_name)
        setattr(model, "_agr_provider_id", provider.provider_id)
        return model

    raise ValueError(
        f"Provider '{provider.provider_id}' has unsupported driver '{provider.driver}'"
    )


def is_gemini_model(model: str) -> bool:
    """Check if a model name is a Gemini model."""
    return model.startswith("gemini-")


def supports_reasoning(model: str) -> bool:
    """Check if a model supports reasoning/thinking mode.

    All supported models use reasoning:
    - GPT-6.1 Sol/Astra - OpenAI reasoning
    - Gemini 3 Pro Preview (gemini-3-pro-preview) - "low"/"high" thinking levels

    For Gemini 3 models, the OpenAI SDK's reasoning_effort parameter maps to:
    - minimal/low -> "low" thinking level
    - medium/high/xhigh -> "high" thinking level

    Additional catalog-backed providers may be added here.
    """
    model_def = _get_model_definition(model)
    return bool(model_def.supports_reasoning)


def supports_temperature(model: str) -> bool:
    """Check if a model supports temperature parameter.

    The model catalog (models.yaml) declares it; reasoning models such as
    gpt-6.1-sol do not accept a temperature.
    """
    model_def = _get_model_definition(model)
    return bool(model_def.supports_temperature)


# Type alias for reasoning effort levels
ReasoningEffort = Literal["minimal", "low", "medium", "high", "xhigh"]

# Reasoning-effort values the model layer accepts. Agent and flow-builder configs
# can carry values the model's Reasoning schema rejects (notably "disabled"/"none"
# emitted by the AI flow builder). Treat anything else as "no reasoning" and
# normalize to None rather than letting it crash Reasoning(effort=...) downstream
# (e.g. in flow terminal formatter agents). KANBAN-1346 / 0.7.2.
_VALID_REASONING_EFFORTS: frozenset = frozenset(
    {"minimal", "low", "medium", "high", "xhigh"}
)


def normalize_reasoning_effort(value: object) -> Optional[ReasoningEffort]:
    """Return a valid ReasoningEffort, or None when unset/invalid.

    Any value not in the accepted set (including "disabled", "none", "off", or an
    unknown string) means "no reasoning" and yields None, so a misconfigured
    agent/flow can never crash model-settings construction.
    """
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if normalized in _VALID_REASONING_EFFORTS:
        return normalized  # type: ignore[return-value]
    logger.debug("Dropping invalid reasoning effort %r (treated as no reasoning)", value)
    return None


def require_model_reasoning_effort(
    model: str,
    value: object,
) -> ReasoningEffort:
    """Validate a required reasoning effort against one catalog model."""

    model_def = _get_model_definition(model)
    normalized = str(value or "").strip().lower()
    allowed = tuple(model_def.reasoning_options)
    if (
        not model_def.supports_reasoning
        or normalized not in _VALID_REASONING_EFFORTS
        or normalized not in allowed
    ):
        allowed_text = ", ".join(allowed) if allowed else "none"
        raise ValueError(
            f"Reasoning effort '{normalized or value}' is not supported by model "
            f"'{model_def.model_id}'; allowed values: {allowed_text}"
        )
    return normalized  # type: ignore[return-value]


def unsupported_reasoning_effort(model_def: object, value: object) -> Optional[ReasoningEffort]:
    """Return the effort that would be sent but the catalog model does not accept.

    Values that normalize to "no reasoning" are never sent, so they are not
    reported here; only a real effort outside the model's options, with no
    reviewed ``reasoning_map`` entry, is.
    """
    effort = normalize_reasoning_effort(value)
    if effort is None:
        return None
    if getattr(model_def, "supports_reasoning", False) and (
        effort in tuple(getattr(model_def, "reasoning_options", ()) or ())
        or effort in (getattr(model_def, "reasoning_map", None) or {})
    ):
        return None
    return effort


class UnsupportedReasoningEffortError(ValueError):
    """A saved reasoning level the model does not offer and the catalog does not map."""


def requested_reasoning_effort(model_def: object, value: object) -> Optional[ReasoningEffort]:
    """The effort actually requested: the saved level when the model offers it, else
    the catalog entry's reviewed ``reasoning_map`` level; with neither, refused."""
    effort = normalize_reasoning_effort(value)
    offered = tuple(getattr(model_def, "reasoning_options", ()) or ())
    # An entry that declares no levels does not constrain the effort here.
    if effort is None or not getattr(model_def, "supports_reasoning", False) or not offered:
        return effort
    if effort in offered:
        return effort
    mapped = (getattr(model_def, "reasoning_map", None) or {}).get(effort)
    if mapped is None:
        raise UnsupportedReasoningEffortError(
            f"Reasoning effort '{effort}' is not offered by model "
            f"'{getattr(model_def, 'model_id', '')}' and the model catalog has no reviewed "
            "mapping for it"
        )
    return mapped  # type: ignore[return-value]


ReasoningSummaryStatus = Literal["present", "not_requested", "not_supported", "unavailable"]


def reasoning_summary_request_settings(
    *,
    model: str,
    reasoning_effort: Optional[ReasoningEffort],
    provider_override: Optional[str] = None,
) -> dict[str, Optional[str]]:
    """Return the reasoning-summary request contract for a model run."""

    provider = resolve_model_provider(model, provider_override)
    provider_def = _get_provider_definition(provider)
    model_supports_reasoning = supports_reasoning(model)

    if not model_supports_reasoning or provider_def.driver != "openai_native":
        return {
            "availability": "not_supported",
            "reasoning_effort": reasoning_effort,
            "requested_summary": None,
            "provider": provider,
            "model": model,
        }

    if not reasoning_effort:
        return {
            "availability": "not_requested",
            "reasoning_effort": None,
            "requested_summary": None,
            "provider": provider,
            "model": model,
        }

    return {
        "availability": "present",
        "reasoning_effort": reasoning_effort,
        "requested_summary": "auto",
        "provider": provider,
        "model": model,
    }


_DEFAULT_RETRY_HTTP_STATUSES = (408, 409, 429, 500, 502, 503, 504)

# Stable log marker and retry reason for a resent request OpenAI refused for its
# replayed input item IDs (ALL-1523).
RESPONSES_INPUT_ITEM_IDS_REFUSED = "responses_input_item_ids_refused"
# Stable log marker and retry reason for a resent request OpenAI refused for a
# replayed reasoning item at one input position (ALL-1558).
RESPONSES_REASONING_INPUT_REFUSED = "responses_reasoning_input_refused"
# The provider's structured ``param`` for one input position, e.g. ``input[2]``.
_INDEXED_INPUT_PARAM = re.compile(r"input\[(0|[1-9][0-9]*)\]")
# Stable log marker and retry reason for a resent request OpenAI refused for a
# tool namespace (hosted tool search) on a reused websocket connection (ALL-1599).
RESPONSES_TOOL_NAMESPACE_REFUSED = "responses_tool_namespace_refused"
# The provider's structured ``param`` for one tool position, e.g. ``tools[15]``.
_INDEXED_TOOLS_PARAM = re.compile(r"tools\[(0|[1-9][0-9]*)\]")


def unsupported_parameter_frame_param(error: object) -> Optional[str]:
    """The ``param`` of a typed Responses websocket ``unsupported_parameter`` refusal.

    Reads the error frame's structured fields only (event type ``error``,
    ``invalid_request_error``, code ``unsupported_parameter``); never the message.
    Returns None for any other error or a frame without a string ``param``.
    """

    from agents.models.openai_responses import ResponsesWebSocketError

    if not isinstance(error, ResponsesWebSocketError):
        return None
    details = error.payload.get("error")
    if not (
        error.event_type == "error"
        and error.error_type == "invalid_request_error"
        and error.code == "unsupported_parameter"
        and isinstance(details, dict)
    ):
        return None
    param = details.get("param")
    return param if isinstance(param, str) else None


def is_reasoning_input_refusal(error: object) -> bool:
    """Whether OpenAI refused one replayed input position (param ``input[N]``) (ALL-1558)."""

    param = unsupported_parameter_frame_param(error)
    return param is not None and _INDEXED_INPUT_PARAM.fullmatch(param) is not None


def is_tool_namespace_refusal(error: object) -> bool:
    """Whether OpenAI refused one tool position (param ``tools[N]``) (ALL-1599)."""

    param = unsupported_parameter_frame_param(error)
    return param is not None and _INDEXED_TOOLS_PARAM.fullmatch(param) is not None


# Set by the websocket observation below on an exception raised while reading a
# Responses websocket request: True when any event other than the SDK's own
# retry-safe set (``response.created``, ``response.in_progress``) had arrived.
RESPONSES_WS_OUTPUT_STARTED_ATTR = "_agr_ws_output_started"


def install_responses_websocket_output_observation() -> None:
    """Record, on a failed websocket request, whether output had started (ALL-1704, idempotent).

    The pinned SDK (0.25.0) marks every failure after the first received event
    replay-unsafe, without telling ``response.created``/``response.in_progress``
    apart from output. Both transport modes read events through
    ``OpenAIResponsesWSModel._iter_websocket_response_events``; this wraps it to
    note whether any yielded event type is outside the SDK's own
    ``_RETRY_SAFE_STREAM_EVENT_TYPES`` and sets ``RESPONSES_WS_OUTPUT_STARTED_ATTR``
    on the raised exception. Both private names are pinned by tests.
    """

    from contextlib import aclosing
    from functools import wraps

    from agents.models.openai_responses import OpenAIResponsesWSModel
    from agents.run_internal.model_retry import _RETRY_SAFE_STREAM_EVENT_TYPES

    iterate = OpenAIResponsesWSModel._iter_websocket_response_events
    if getattr(iterate, "_agr_output_observation", False):
        return

    @wraps(iterate)
    async def observed(self, create_kwargs):
        output_started = False
        # Closing the SDK generator releases its request lock and aborts an
        # unfinished socket, exactly as when the SDK closes it itself.
        async with aclosing(iterate(self, create_kwargs)) as events:
            while True:
                try:
                    event = await anext(events)
                except StopAsyncIteration:
                    return
                except Exception as exc:
                    setattr(exc, RESPONSES_WS_OUTPUT_STARTED_ATTR, output_started)
                    raise
                if getattr(event, "type", None) not in _RETRY_SAFE_STREAM_EVENT_TYPES:
                    output_started = True
                yield event

    observed._agr_output_observation = True
    OpenAIResponsesWSModel._iter_websocket_response_events = observed


def is_responses_websocket_overload(error: object) -> bool:
    """Whether ``error`` is OpenAI's typed websocket overload frame (structured fields only)."""

    from agents.models.openai_responses import ResponsesWebSocketError

    return (
        isinstance(error, ResponsesWebSocketError)
        and error.event_type == "error"
        and error.error_type == "service_unavailable_error"
        and error.code == "server_is_overloaded"
    )


def responses_websocket_retry_after(
    error: "ResponsesWebSocketError", *, max_delay: Optional[float]
) -> Optional[float]:
    """Seconds from the frame's ``error.headers`` (``retry-after-ms``, then ``retry-after``).

    The pinned SDK reads retry-after only from HTTP response headers, so a
    websocket frame's own headers are otherwise ignored. The value is bounded by
    ``max_delay`` (``OPENAI_MODEL_RETRY_MAX_DELAY``). None when the header is
    missing or not a non-negative number; the configured backoff then applies.
    """

    details = error.payload.get("error")
    headers = details.get("headers") if isinstance(details, dict) else None
    if not isinstance(headers, dict):
        return None
    for key, scale in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
        value = headers.get(key)
        if not isinstance(value, str):
            continue
        try:
            seconds = float(value) / scale
        except ValueError:
            continue
        if math.isfinite(seconds) and seconds >= 0:
            return seconds if max_delay is None else min(seconds, max_delay)
    return None


RESPONSES_WS_OVERLOAD_AFTER_START = "responses_websocket_server_overloaded_after_start"


def _overload_log_extra() -> dict[str, bool]:
    # The Sentry module itself loads configuration from this module.
    from src.lib.observability.sentry import terminal_failure_capture_owned

    return {"sentry_skip_event": terminal_failure_capture_owned(sdk_exceptions=True)}


def _log_overload_not_resent(reason: str, attempt: int, max_retries: int) -> None:
    logger.warning(
        "Not resending Responses WebSocket overload frame (reason=%s; attempt %s/%s)",
        reason,
        attempt,
        max_retries,
        extra=_overload_log_extra(),
    )


def _overload_after_start_refusal(error: object, *, stateful_request: bool) -> Optional[str]:
    """Why an overload frame after response start may not be resent, or None when it may."""

    output_started = getattr(error, RESPONSES_WS_OUTPUT_STARTED_ATTR, None)
    if stateful_request:
        return "stateful_request"
    if output_started is None:
        return "output_not_observed"
    if output_started:
        return "output_started"
    return None


def responses_websocket_overload_advice(request, advice, *, retry_settings):
    """Provider retry advice for OpenAI's typed overload frame (ALL-1704).

    Called by the measured model's ``get_retry_advice`` for every failure that
    is this exact frame, before the SDK evaluates the retry.

    - When the retry budget is spent the SDK raises without consulting the
      policy; this logs that refusal and returns the advice unchanged.
    - A streamed request whose frame came after ``response.created`` /
      ``response.in_progress`` is marked replay-unsafe by the SDK, which then
      refuses before any policy runs. When no output event arrived (the
      websocket observation) and the request is stateless, the advice is
      returned as a provider-suggested retry with unknown replay safety, so the
      policy decides as for a non-streamed request. The SDK's own veto after
      any streamed event outside its retry-safe set still applies first.
      Otherwise the refusal is logged and the advice is returned unchanged.
    - Everything else is returned unchanged (the policy handles it).
    """

    from agents.retry import ModelRetryAdvice

    max_retries = max(retry_settings.max_retries or 0, 0) if retry_settings is not None else 0
    if request.attempt > max_retries:
        _log_overload_not_resent("retry_budget_exhausted", request.attempt, max_retries)
        return advice
    if not (
        request.stream
        and advice is not None
        and advice.replay_safety == "unsafe"
        and advice.response_started
    ):
        return advice
    refusal = _overload_after_start_refusal(
        request.error,
        stateful_request=bool(request.previous_response_id or request.conversation_id),
    )
    if refusal is not None:
        _log_overload_not_resent(refusal, request.attempt, max_retries)
        return advice
    return ModelRetryAdvice(
        suggested=True,
        reason=RESPONSES_WS_OVERLOAD_AFTER_START,
        response_started=True,
    )


def _get_nonnegative_env_float(key: str, default: float) -> float:
    message = f"{key} must be a finite, non-negative number"
    try:
        value = float(_get_env(key, str(default)))
    except ValueError:
        raise RuntimeError(message) from None
    if not math.isfinite(value) or value < 0:
        raise RuntimeError(message)
    return value


def get_model_retry_backoff() -> "ModelRetryBackoffSettings":
    """Read and validate the same backoff settings at startup and at model construction."""
    from agents.retry import ModelRetryBackoffSettings

    return ModelRetryBackoffSettings(
        initial_delay=_get_nonnegative_env_float("OPENAI_MODEL_RETRY_INITIAL_DELAY", 0.5),
        max_delay=_get_nonnegative_env_float("OPENAI_MODEL_RETRY_MAX_DELAY", 8.0),
        multiplier=_get_nonnegative_env_float("OPENAI_MODEL_RETRY_MULTIPLIER", 2.0),
        jitter=True,
    )


def build_default_model_retry():
    """Opt-in runner-managed retry for transient model-call failures.

    The Agents SDK retries model calls when ``ModelSettings.retry`` is set,
    classifying HTTP 5xx (e.g. a Responses WebSocket handshake ``503``),
    never-sent WebSocket errors, and typed overload frames that arrive before
    any output as safe to retry, with exponential backoff and ``Retry-After``
    support. Disable by setting ``OPENAI_MODEL_MAX_RETRIES=0``.
    """
    # Import here to avoid circular dependency at module load.
    from agents import retry_policies
    from agents.retry import ModelRetrySettings

    install_responses_websocket_output_observation()
    backoff = get_model_retry_backoff()
    retry_max_delay = backoff.max_delay

    def retry_responses_websocket_overload(context):
        """Retry OpenAI's typed overload frame without logging frame content."""
        from agents.retry import RetryDecision

        error = context.error
        if not is_responses_websocket_overload(error):
            return False

        retry_budget_exhausted = context.attempt == context.max_retries
        log = logger.warning if retry_budget_exhausted else logger.info
        delay = responses_websocket_retry_after(error, max_delay=retry_max_delay)

        if context.response_started:
            # The frame arrived after response.created/in_progress (ALL-1704). The
            # SDK marks that replay-unsafe without knowing whether output began.
            # Resending is safe when OpenAI declared the request failed for
            # overload (with a retry-after) before any output item, text delta,
            # reasoning item or tool call: nothing of it was returned, so no
            # output or tool call can be duplicated. The websocket observation
            # records whether such an event arrived; an unobserved request is not
            # resent. A stateful request (previous_response_id or conversation)
            # is not resent. A streamed request reaches this point only through
            # responses_websocket_overload_advice, after the SDK's own veto.
            refusal = _overload_after_start_refusal(
                error, stateful_request=context.stateful_request
            )
            if refusal is not None:
                _log_overload_not_resent(refusal, context.attempt, context.max_retries)
                return False
            logger.info(
                "Resending Responses WebSocket overload frame after the response started "
                "and before any output (retry %s/%s; delay=%s)",
                context.attempt,
                context.max_retries,
                delay,
            )
            return RetryDecision(
                retry=True,
                delay=delay,
                reason=RESPONSES_WS_OVERLOAD_AFTER_START,
                approve_unsafe_replay=True,
            )

        log(
            "Retrying transient Responses WebSocket overload frame "
            "(retry %s/%s; retry_budget_exhausted=%s)",
            context.attempt,
            context.max_retries,
            retry_budget_exhausted,
            extra=_overload_log_extra(),
        )

        decision = RetryDecision(
            retry=True,
            delay=delay,
            reason="responses_websocket_server_overloaded",
        )
        # Here the typed `error` frame arrived before any model event (the
        # provider did not report a started response). Marking this decision
        # replay-safe permits stateful model
        # calls to use the shared runner loop; the runner still vetoes retries
        # after any response/tool-bearing stream event.
        setattr(decision, "_approves_replay", True)  # noqa: B010
        return decision

    input_item_id_retries = get_responses_input_item_id_retries()

    def retry_responses_input_item_ids_refused(context):
        """Resend, unchanged, a request refused for its item IDs while the attempt is at most N.

        ``context.attempt`` is the runner's attempt counter for the whole model
        call, not a count of these refusals, so an earlier failure of the same
        call (a network error, an overload) uses up the window too.

        Matches the typed error frame's structured fields only: event type
        ``error``, ``invalid_request_error``, code ``unsupported_parameter`` and
        param ``input``. The pinned SDK raises this frame before any response
        event, so the refused request produced no output and ran no tool; the
        runner still vetoes a retry after any response- or tool-bearing event.
        The SDK drops the failed websocket connection, so the resend opens a new
        one. Item IDs are never stripped or rewritten, and no other transport is
        used. A stateful request (previous_response_id or conversation) is not
        approved for replay here; the runner keeps refusing to replay it.
        """
        from agents.retry import RetryDecision

        if unsupported_parameter_frame_param(context.error) != "input":
            return False
        if context.attempt > input_item_id_retries:
            return False
        # The stable marker counts hits in production logs; no frame content is logged.
        logger.warning(
            "%s: resending a Responses request refused for its replayed input item IDs "
            "(retry attempt %s, resend window %s)",
            RESPONSES_INPUT_ITEM_IDS_REFUSED,
            context.attempt,
            input_item_id_retries,
            extra={"retry_marker": RESPONSES_INPUT_ITEM_IDS_REFUSED},
        )
        return RetryDecision(retry=True, reason=RESPONSES_INPUT_ITEM_IDS_REFUSED)

    def retry_responses_reasoning_input_refused(context):
        """Resend, unchanged, a request refused for one replayed input position (ALL-1558).

        Since 2026-11-10 OpenAI sometimes refuses a fan-out writer's second request
        with ``invalid_request_error``, ``unsupported_parameter`` and param
        ``input[N]`` (there the turn-1 reasoning item at ``input[2]``), while sibling
        writers sending the same kind of request succeed. Any non-negative ``N``
        matches, because the replayed item's position depends on each agent's
        input. Same typed-field match, resend window (the shared
        ``OPENAI_RESPONSES_INPUT_ITEM_ID_RETRIES``), fresh connection and runner
        safeguards as ``retry_responses_input_item_ids_refused``; only the marker
        differs, so each form's frequency can be counted. No frame content is logged.
        """
        from agents.retry import RetryDecision

        if not is_reasoning_input_refusal(context.error):
            return False
        if context.attempt > input_item_id_retries:
            return False
        logger.warning(
            "%s: resending a Responses request refused for a replayed reasoning input item "
            "(retry attempt %s, resend window %s)",
            RESPONSES_REASONING_INPUT_REFUSED,
            context.attempt,
            input_item_id_retries,
            extra={"retry_marker": RESPONSES_REASONING_INPUT_REFUSED},
        )
        return RetryDecision(retry=True, reason=RESPONSES_REASONING_INPUT_REFUSED)

    def retry_responses_tool_namespace_refused(context):
        """Resend, unchanged, a request refused for one tool namespace (ALL-1599).

        Since about 2026-11-20 01:00 UTC OpenAI sometimes refuses a request whose
        tools carry a namespace (hosted tool search) with ``invalid_request_error``,
        ``unsupported_parameter`` and param ``tools[N]``, the first namespace's
        position, when the request is not the first on its websocket connection;
        the same request on a fresh connection was accepted. Any non-negative ``N``
        matches. Same typed-field match, resend window (the shared
        ``OPENAI_RESPONSES_INPUT_ITEM_ID_RETRIES``), runner safeguards and fresh
        connection (the SDK drops the refused one) as the other two refusals. The
        log names the structured param, never the frame message.
        """
        from agents.retry import RetryDecision

        if not is_tool_namespace_refusal(context.error):
            return False
        if context.attempt > input_item_id_retries:
            return False
        param = unsupported_parameter_frame_param(context.error)
        logger.warning(
            "%s: resending a Responses request refused for tool namespace param %s "
            "(retry attempt %s, resend window %s)",
            RESPONSES_TOOL_NAMESPACE_REFUSED,
            param,
            context.attempt,
            input_item_id_retries,
            extra={"retry_marker": RESPONSES_TOOL_NAMESPACE_REFUSED, "refused_param": param},
        )
        return RetryDecision(retry=True, reason=RESPONSES_TOOL_NAMESPACE_REFUSED)

    try:
        max_retries = int(os.getenv("OPENAI_MODEL_MAX_RETRIES", "3"))
    except ValueError:
        max_retries = 3
    if max_retries <= 0:
        return None
    from .model_settings_contract import installed_openai_agents_version, register_retry_policy

    # Bump this declaration's revision for policy behavior changes not already
    # represented below. Keep the original SDK callable and replay capabilities.
    policy = register_retry_policy(
        retry_policies.any(
            retry_policies.provider_suggested(),
            retry_responses_websocket_overload,
            retry_responses_input_item_ids_refused,
            retry_responses_reasoning_input_refused,
            retry_responses_tool_namespace_refused,
            retry_policies.retry_after(),
            retry_policies.network_error(),
            retry_policies.http_status(list(_DEFAULT_RETRY_HTTP_STATUSES)),
        ),
        {
            "id": "agr.default_model_retry", "revision": 4,
            "sdk_version": installed_openai_agents_version(),
            "any": [
                "provider_suggested",
                {"id": "responses_websocket_overload", "revision": 2,
                 "event_type": "error", "error_type": "service_unavailable_error",
                 "code": "server_is_overloaded", "approves_replay": True,
                 "delay": "frame retry-after-ms, then retry-after, at most backoff.max_delay",
                 "after_response_start": {
                     "approve_unsafe_replay": True,
                     "requires": "no event outside response.created/response.in_progress",
                     "stateful_request": "refused",
                     "streamed": "measured model advice: suggested, replay safety unknown"}},
                {"id": "responses_input_item_ids_refused", "revision": 1,
                 "event_type": "error", "error_type": "invalid_request_error",
                 "code": "unsupported_parameter", "param": "input",
                 "max_resends": input_item_id_retries, "approves_replay": False},
                {"id": "responses_reasoning_input_refused", "revision": 1,
                 "event_type": "error", "error_type": "invalid_request_error",
                 "code": "unsupported_parameter", "param": "input[N]",
                 "max_resends": input_item_id_retries, "approves_replay": False},
                {"id": "responses_tool_namespace_refused", "revision": 1,
                 "event_type": "error", "error_type": "invalid_request_error",
                 "code": "unsupported_parameter", "param": "tools[N]",
                 "max_resends": input_item_id_retries, "approves_replay": False},
                "retry_after", "network_error",
                {"http_status": list(_DEFAULT_RETRY_HTTP_STATUSES)},
            ],
        },
    )
    return ModelRetrySettings(
        max_retries=max_retries,
        backoff=backoff,
        policy=policy,
    )


# =============================================================================
# ALL-1284: stable prompt cache key
# =============================================================================

PROMPT_CACHE_KEY_FIELD = "prompt_cache_key"
# The Agents SDK prefixes the keys it generates itself with this marker.
SDK_GENERATED_PROMPT_CACHE_KEY_PREFIX = "agents-sdk:"
PROMPT_CACHE_KEY_MAX_CHARS = 64
_PROMPT_DIGEST_CHARS = 12
_TOOL_SURFACE_DIGEST_CHARS = 8
# ``<label>:p<prompt digest>`` as built from the agent's static prompt, then
# ``<label>:p<prompt digest>t<tool surface digest>`` once bound to the tools a
# request actually sends.
_APPLICATION_PROMPT_CACHE_KEY = re.compile(
    rf"(?P<prompt_key>.+:p[0-9a-f]{{{_PROMPT_DIGEST_CHARS}}})"
    rf"(?:t[0-9a-f]{{{_TOOL_SURFACE_DIGEST_CHARS}}})?"
)
_PROMPT_CACHE_KEY_LABEL_MAX_CHARS = (
    PROMPT_CACHE_KEY_MAX_CHARS - 2 - _PROMPT_DIGEST_CHARS - 1 - _TOOL_SURFACE_DIGEST_CHARS
)


@dataclass(frozen=True)
class PromptCacheIdentity:
    """What makes two model requests share a cacheable prompt prefix.

    ``agent_key`` names the agent (or runtime surface). ``static_prompt`` is the
    part of the instructions that is identical on every run of that agent (the
    core, base, group and curator layers), or the saved definition those
    instructions are rendered from; never per-run runtime context. The tool
    surface is bound per request (``bind_prompt_cache_key_to_tool_surface``),
    because tools are filtered and rebuilt after the settings are built.
    """

    agent_key: str
    static_prompt: str

    def __post_init__(self) -> None:
        if not str(self.agent_key or "").strip():
            raise ValueError("PromptCacheIdentity requires a non-empty agent_key")
        if not str(self.static_prompt or "").strip():
            raise ValueError(
                f"PromptCacheIdentity for '{self.agent_key}' requires a non-empty static prompt"
            )


def build_prompt_cache_key(identity: PromptCacheIdentity, *, model: str) -> str:
    """Return ``<agent key>:p<digest of agent key, model and static prompt>``.

    The same agent, model and static prompt always yield the same key, across
    runs, sessions and documents; any change to one of them yields a new key.
    The readable agent-key label is bounded so the key, once bound to its tool
    surface, stays within ``PROMPT_CACHE_KEY_MAX_CHARS``; the digest always
    covers the full agent key.
    """
    agent_key = identity.agent_key.strip()
    digest = hashlib.sha256(
        "\x1f".join((agent_key, str(model).strip(), identity.static_prompt.strip())).encode(
            "utf-8"
        )
    ).hexdigest()[:_PROMPT_DIGEST_CHARS]
    return f"{agent_key[:_PROMPT_CACHE_KEY_LABEL_MAX_CHARS]}:p{digest}"


def is_application_prompt_cache_key(prompt_cache_key: str) -> bool:
    """Return whether ``prompt_cache_key`` was built by ``build_prompt_cache_key``."""
    return _APPLICATION_PROMPT_CACHE_KEY.fullmatch(prompt_cache_key) is not None


def tool_surface_digest(tool_definitions: list[dict]) -> str:
    """Return a short digest of the tool definitions one request sends.

    Order-independent: definitions are compared by their canonical JSON, so the
    same tools rebuilt for another run (new closures, identical names,
    descriptions and schemas) digest identically.
    """
    canonical = sorted(
        json.dumps(definition, sort_keys=True, separators=(",", ":"), default=str)
        for definition in tool_definitions
    )
    return hashlib.sha256("\n".join(canonical).encode("utf-8")).hexdigest()[
        :_TOOL_SURFACE_DIGEST_CHARS
    ]


def bind_prompt_cache_key_to_tool_surface(prompt_cache_key: str, tool_surface: str) -> str:
    """Return the application key for this prompt identity and tool surface.

    Idempotent: a key already bound to a tool surface is re-bound to
    ``tool_surface``, so the same request re-sent on retry keeps its key.
    """
    match = _APPLICATION_PROMPT_CACHE_KEY.fullmatch(prompt_cache_key)
    if match is None:
        raise ValueError(
            f"'{prompt_cache_key}' is not an application prompt cache key"
        )
    return f"{match['prompt_key']}t{tool_surface}"


def prompt_cache_extra_args(
    identity: PromptCacheIdentity,
    *,
    model: str,
    provider_override: Optional[str] = None,
) -> Optional[dict[str, str]]:
    """Return the ``ModelSettings.extra_args`` carrying the stable prompt cache key.

    Only native OpenAI accepts ``prompt_cache_key``; OpenAI-compatible providers
    get no extra request field (None).
    """
    provider = resolve_model_provider(model, provider_override)
    if _get_provider_definition(provider).driver != "openai_native":
        return None
    return {PROMPT_CACHE_KEY_FIELD: build_prompt_cache_key(identity, model=model)}


def build_model_settings(
    model: str,
    temperature: Optional[float] = None,
    reasoning_effort: Optional[ReasoningEffort] = None,
    tool_choice: Optional[str] = None,
    parallel_tool_calls: bool = True,
    verbosity: Optional[str] = None,
    include_usage: Optional[bool] = None,
    provider_override: Optional[str] = None,
    *,
    prompt_cache: PromptCacheIdentity,
):
    """
    Build ModelSettings with appropriate reasoning and temperature for the model.

    This is a shared helper function for all agents to ensure consistent
    behavior across OpenAI and Gemini models.

    Reasoning is supported on:
    - GPT-6.1 Sol/Astra models
    - Gemini 3 Pro Preview (gemini-3-pro-preview) - uses "low"/"high" thinking levels

    For Gemini 3, the OpenAI SDK's reasoning_effort parameter maps to:
    - minimal/low -> "low" thinking level
    - medium/high/xhigh -> "high" thinking level

    Args:
        model: The model name (e.g., "gpt-6.1-sol", "gemini-3-pro-preview")
        temperature: Optional temperature override (0.0-1.0)
        reasoning_effort: Optional reasoning effort for models that support it
        tool_choice: Optional tool choice mode ("auto", "required", etc.)
        parallel_tool_calls: Whether to allow parallel tool calls (ignored for Gemini)
        verbosity: Optional verbosity level ("low", etc.) - fixes structured output + reasoning
        include_usage: Whether to request usage accounting from the provider when supported
        prompt_cache: The agent's static prompt identity. Native OpenAI requests
            carry the stable ``prompt_cache_key`` derived from it, so the Agents SDK
            does not generate a per-session or per-run key.

    Returns:
        ModelSettings instance
    """
    # Import here to avoid circular dependency
    from agents import ModelSettings
    from openai.types.shared import Reasoning
    from src.lib.config.models_loader import resolve_model_id

    # Settings (prompt-cache key included) describe the model actually requested.
    model = resolve_model_id(str(model or "").strip())

    # Build reasoning config for models that support it. Normalize first so an
    # invalid value (e.g. "disabled" from the flow builder) becomes "no reasoning"
    # instead of crashing Reasoning(effort=...) construction.
    reasoning = None
    reasoning_effort = normalize_reasoning_effort(reasoning_effort)
    if reasoning_effort and supports_reasoning(model):
        from src.lib.config.models_loader import get_model

        # Catalog models apply their offered levels and reviewed reasoning_map; a
        # provider-override model outside the catalog has no catalog policy to apply.
        catalog_model = get_model(model)
        if catalog_model is not None:
            reasoning_effort = requested_reasoning_effort(catalog_model, reasoning_effort)
        summary_settings = reasoning_summary_request_settings(
            model=model,
            reasoning_effort=reasoning_effort,
            provider_override=provider_override,
        )
        summary = summary_settings.get("requested_summary")
        reasoning_kwargs = {"effort": reasoning_effort}
        if summary:
            reasoning_kwargs["summary"] = summary
        reasoning = Reasoning(**reasoning_kwargs)

    # Only models whose catalog entry accepts a temperature are sent one
    effective_temperature = temperature if supports_temperature(model) else None

    # Verbosity is sent only with reasoning, where it fixes structured output issues
    # See: https://github.com/langchain-ai/langchain/issues/32492
    effective_verbosity = verbosity if reasoning else None

    # Provider-level capability gates (configured in providers.yaml)
    provider = resolve_model_provider(model, provider_override)
    provider_def = _get_provider_definition(provider)
    effective_parallel_tool_calls = (
        parallel_tool_calls if provider_def.supports_parallel_tool_calls else False
    )

    effective_temperature, effective_parallel_tool_calls = _apply_provider_tool_call_overrides(
        provider=provider,
        temperature=effective_temperature,
        parallel_tool_calls=effective_parallel_tool_calls,
    )

    return ModelSettings(
        temperature=effective_temperature,
        reasoning=reasoning,
        tool_choice=tool_choice,
        parallel_tool_calls=effective_parallel_tool_calls,
        verbosity=effective_verbosity,
        include_usage=include_usage,
        retry=(
            None
            if getattr(provider_def, "telemetry_adapter", None) == "openrouter"
            else build_default_model_retry()
        ),
        extra_args=prompt_cache_extra_args(
            prompt_cache, model=model, provider_override=provider
        ),
    )


def provider_allows_parallel_tool_calls(model: str, provider_override: Optional[str] = None) -> bool:
    """Whether the provider capability gates allow parallel tool calls for ``model``.

    The same gates ``build_model_settings`` applies: the provider catalog flag, then
    provider-specific overrides (for example Groq's opt-in setting).
    """
    provider = resolve_model_provider(model, provider_override)
    allowed = bool(_get_provider_definition(provider).supports_parallel_tool_calls)
    _, allowed = _apply_provider_tool_call_overrides(
        provider=provider, temperature=None, parallel_tool_calls=allowed,
    )
    return allowed


def provider_is_openai_native(model: str, provider_override: Optional[str] = None) -> bool:
    """Whether ``model`` resolves to a native OpenAI provider (driver ``openai_native``)."""

    provider = resolve_model_provider(model, provider_override)
    return _get_provider_definition(provider).driver == "openai_native"


@dataclass
class AgentConfig:
    """Configuration for a single agent."""
    model: str
    temperature: Optional[float]
    reasoning: Optional[ReasoningEffort]
    tool_choice: Optional[str]


def _get_env(key: str, default: str) -> str:
    """Get environment variable with default."""
    return os.getenv(key, default)


def _get_nonnegative_env_int(key: str, default: int) -> int:
    try:
        value = int(_get_env(key, str(default)))
    except ValueError:
        raise ValueError(f"{key} must be a nonnegative integer") from None
    if value < 0:
        raise ValueError(f"{key} must be a nonnegative integer")
    return value


def _get_positive_env_int(key: str, default: int) -> int:
    try:
        value = int(_get_env(key, str(default)))
    except ValueError:
        raise ValueError(f"{key} must be a positive integer") from None
    if value < 1:
        raise ValueError(f"{key} must be a positive integer")
    return value


def _get_env_reasoning(key: str, default: Optional[ReasoningEffort]) -> Optional[ReasoningEffort]:
    """Get environment variable as reasoning effort."""
    val = os.getenv(key)
    if val is None:
        return default
    if val in ("minimal", "low", "medium", "high", "xhigh"):
        return val  # type: ignore
    logger.warning('Invalid reasoning value for %s: %s, using default %s', key, val, default)
    return default


# =============================================================================
# Default values (read from .env, with minimal hardcoded fallbacks)
# =============================================================================

def get_default_model() -> str:
    """Get the default agent model from DEFAULT_AGENT_MODEL (.env).

    Fail-fast: .env is the single source of truth. There is no catalog or code
    fallback -- a missing/unset value raises so the misconfiguration is fixed
    rather than silently running on the wrong model.
    """
    from src.lib.config.env import require_env

    model_id = require_env(
        "DEFAULT_AGENT_MODEL",
        hint="gpt-4o is retired; use a registered model such as gpt-6.1-sol or gpt-6-astra.",
    )
    _get_model_definition(model_id)  # validate the model is registered in models.yaml
    return model_id


def get_default_temperature() -> Optional[float]:
    """Get the optional default temperature from DEFAULT_AGENT_TEMPERATURE (.env).

    Temperature is optional and has no code default: reasoning models such as
    gpt-6.1-sol do not accept it, and agents that need it (e.g. Gemini) declare it
    in their package agent.yaml. Returns None when unset.
    """
    from src.lib.config.env import optional_env_float

    return optional_env_float("DEFAULT_AGENT_TEMPERATURE")


def get_default_reasoning() -> ReasoningEffort:
    """Get the default reasoning effort from DEFAULT_AGENT_REASONING (.env).

    Fail-fast: .env is the source of truth; there is no code default.
    """
    from src.lib.config.env import require_env_choice

    return require_env_choice(  # type: ignore[return-value]
        "DEFAULT_AGENT_REASONING", ("minimal", "low", "medium", "high", "xhigh")
    )


# NOTE: get_supervisor_reasoning() was removed as part of the registry simplification.
# Supervisor reasoning is now configured via:
#   1. AGENT_SUPERVISOR_REASONING env var (takes priority)
#   2. AGENT_REGISTRY["supervisor"]["config_defaults"]["reasoning"] (default: "medium")
# The old DEFAULT_SUPERVISOR_REASONING env var is deprecated.


# =============================================================================
# Generic Agent Configuration Function
# =============================================================================

def get_agent_config(agent_id: str) -> AgentConfig:
    """
    Get configuration for any agent with env var override support.

    Priority (highest to lowest):
    1. Environment variable: AGENT_{AGENT_ID}_SETTING
    2. Registry config_defaults
    3. Global fallback defaults

    Args:
        agent_id: The agent ID (e.g., "gene_validation", "pdf_extraction")

    Returns:
        AgentConfig instance with resolved settings
    """
    # Import registry here to avoid circular imports
    try:
        from src.lib.agent_studio.catalog_service import AGENT_REGISTRY
        registry_entry = AGENT_REGISTRY.get(agent_id, {})
        defaults = registry_entry.get("config_defaults", {})
    except ImportError:
        defaults = {}

    # Environment variable prefix (uppercase agent_id)
    prefix = f"AGENT_{agent_id.upper()}_"

    # Resolve each setting with priority: env > registry > fallback. Keep the
    # global defaults lazy so stale unused defaults do not break explicit agent
    # overrides or registry-owned defaults.
    model_default = defaults["model"] if "model" in defaults else get_default_model()
    from src.lib.config.models_loader import resolve_model_id

    # The configuration of what runs: a replaced id is its current entry (ALL-1708).
    model = resolve_model_id(_get_env(f"{prefix}MODEL", model_default))

    # Temperature can be None for models that don't support it
    temperature_str = os.getenv(f"{prefix}TEMPERATURE")
    if temperature_str is not None:
        try:
            temperature = float(temperature_str)
        except ValueError:
            temperature = (
                defaults["temperature"]
                if "temperature" in defaults
                else get_default_temperature()
            )
    else:
        temperature = (
            defaults["temperature"]
            if "temperature" in defaults
            else get_default_temperature()
        )

    reasoning_default = (
        defaults["reasoning"] if "reasoning" in defaults else get_default_reasoning()
    )
    reasoning = _get_env_reasoning(
        f"{prefix}REASONING",
        reasoning_default,
    )

    tool_choice = _get_env(
        f"{prefix}TOOL_CHOICE",
        defaults.get("tool_choice", "auto")
    )

    return AgentConfig(
        model=model,
        temperature=temperature,
        reasoning=reasoning,
        tool_choice=tool_choice,
    )


# =============================================================================
# Runner Configuration
# =============================================================================

def get_max_turns() -> int:
    """SDK turn backstop; 256 allows the observed 224-call workload headroom."""
    return max(1, _get_env_int_with_fallback("AGENT_MAX_TURNS", 256))


def get_supervisor_max_specialist_calls_per_turn() -> int:
    """Total distinct specialist invocations the chat supervisor may run per turn.

    Backstop for runaway/no-progress loops in standard chat (the per-call dedup
    is the primary brake). Set high so legitimate multi-lookup chats are never
    truncated. Tunable via SUPERVISOR_MAX_SPECIALIST_CALLS_PER_TURN.
    """
    limit = _get_env_int_with_fallback("SUPERVISOR_MAX_SPECIALIST_CALLS_PER_TURN", 256)
    return max(1, limit)


def get_supervisor_max_calls_per_specialist() -> int:
    """Distinct invocations of any single specialist the chat supervisor may run per turn.

    Backstop that catches a storm against one specialist (e.g. repeated allele
    lookups) without serializing legitimate different-query work. Tunable via
    SUPERVISOR_MAX_CALLS_PER_SPECIALIST.
    """
    limit = _get_env_int_with_fallback("SUPERVISOR_MAX_CALLS_PER_SPECIALIST", 64)
    return max(1, limit)


def _get_optional_positive_float_or_disable(
    key: str,
    default: str,
) -> Optional[float]:
    """Read a positive float limit, returning None when explicitly empty or 0."""
    raw = os.getenv(key)
    if raw is None:
        raw = default
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        value = float(cleaned)
    except ValueError as exc:
        raise ValueError(f"{key} must be empty, 0 (disabled), or a positive number") from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{key} must be empty, 0 (disabled), or a positive number")
    if value == 0:
        return None
    return value


def get_paper_run_max_wall_seconds() -> Optional[float]:
    """Per-paper wall-clock safety limit in seconds across Chat, Flows, and Batch.

    Controlled by PAPER_RUN_MAX_WALL_SECONDS (default 3600 = 60 minutes).
    Set empty or 0 to disable explicitly.
    """
    return _get_optional_positive_float_or_disable("PAPER_RUN_MAX_WALL_SECONDS", "3600")


def get_paper_run_max_cost_usd() -> Optional[float]:
    """Per-paper estimated USD safety limit across Chat, Flows, and Batch.

    Controlled by PAPER_RUN_MAX_COST_USD (default 15.0 USD).
    Set empty or 0 to disable explicitly.
    """
    return _get_optional_positive_float_or_disable("PAPER_RUN_MAX_COST_USD", "15.0")


def get_builder_patch_max_updates() -> int:
    """Maximum field updates accepted in a single builder patch_* tool call.

    Controlled by BUILDER_PATCH_MAX_UPDATES (positive integer, default 50).
    Isolated package builder tools read the same environment variable directly.
    """
    name = "BUILDER_PATCH_MAX_UPDATES"
    raw = _get_env(name, "50").strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def get_flow_supervisor_parallel_tool_calls_enabled() -> bool:
    """Whether flow supervisors may request parallel tool calls from the provider."""
    return _get_env_bool("FLOW_SUPERVISOR_PARALLEL_TOOL_CALLS_ENABLED", False)


# =============================================================================
# Operational limits (turns, batches, caps, timeouts)
#
# These getters surface previously-hardcoded operational constants so they are
# discoverable and tunable from .env. Each keeps the historical default as its
# fallback, so behavior is unchanged unless the env var is set. See .env.example
# for the documented rationale and consequences of each.
# =============================================================================

# --- Shared application/feedback database pool ---


def get_app_db_pool_size() -> int:
    """Retained connection capacity per process; zero would disable the bound."""
    value = int(_get_env("APP_DB_POOL_SIZE", "5"))
    if value < 1:
        raise ValueError("APP_DB_POOL_SIZE must be a positive integer")
    return value


def get_app_db_max_overflow() -> int:
    """Additional concurrent connections per process; unlimited overflow is forbidden."""
    value = int(_get_env("APP_DB_MAX_OVERFLOW", "10"))
    if value < 0:
        raise ValueError("APP_DB_MAX_OVERFLOW must be a nonnegative integer")
    return value


# --- Observability ---


def get_langfuse_timeout() -> int:
    """Use the Langfuse SDK's request timeout for its OTLP exporter as well."""
    return int(_get_env("LANGFUSE_TIMEOUT", "5"))


def get_langfuse_otel_max_batch_size_bytes() -> int:
    """Maximum serialized OTLP trace batch size in bytes (0 disables the cap)."""
    return _get_nonnegative_env_int("LANGFUSE_OTEL_MAX_BATCH_SIZE_BYTES", 67108864)


def get_sentry_content_redaction_enabled() -> bool:
    """Filter curator/document content in Sentry events; credentials are always scrubbed."""
    return _get_env_bool("SENTRY_CONTENT_REDACTION_ENABLED", False)


def get_sentry_structured_error_max_entries() -> int:
    """Maximum entries per structured diagnostic list in Sentry error detail."""
    return max(1, _get_env_int_with_fallback("SENTRY_STRUCTURED_ERROR_MAX_ENTRIES", 200))


def get_sentry_structured_error_max_chars() -> int:
    """Structured error context budget, with room for the compact classification summary."""
    return max(256, _get_env_int_with_fallback("SENTRY_STRUCTURED_ERROR_MAX_CHARS", 60000))


def get_sentry_log_event_level() -> int | None:
    """Minimum Python log level promoted to a Sentry event.

    A blank value keeps promotion disabled. Restricting the accepted values
    prevents accidental high-volume INFO or DEBUG event ingestion.
    """

    raw = os.getenv("SENTRY_LOG_EVENT_LEVEL", "").strip()
    if not raw:
        return None

    levels = {
        "WARNING": logging.WARNING,
        "ERROR": logging.ERROR,
        "CRITICAL": logging.CRITICAL,
    }
    level = levels.get(raw.upper())
    if level is None:
        logger.warning(
            "Invalid log event level for SENTRY_LOG_EVENT_LEVEL; expected "
            "blank or one of WARNING, ERROR, CRITICAL. Log-event promotion "
            "remains disabled."
        )
    return level


# --- Document sources ---


# --- Developer benchmark harness ---

_BENCHMARK_CAPABILITY_ENV_SUFFIXES = {
    "benchmark:assist": "ASSIST",
    "benchmark:read": "READ",
    "benchmark:run": "RUN",
    "benchmark:cancel": "CANCEL",
    "benchmark:delete": "DELETE",
    "benchmark:source:read": "SOURCE_READ",
}


def get_benchmark_enabled() -> bool:
    """Whether authenticated admin benchmark routes may be used."""
    return _get_env_bool("BENCHMARK_ENABLED", False)


def get_benchmark_snapshot_handoff_enabled() -> bool:
    """Whether curator-owned snapshots may be sent to configured destinations."""
    return _get_env_bool("BENCHMARK_SNAPSHOT_HANDOFF_ENABLED", False)


def get_benchmark_snapshot_handoff_destinations_json() -> str:
    """Server-only JSON registry of exact benchmark snapshot destinations."""
    return os.getenv("BENCHMARK_SNAPSHOT_HANDOFF_DESTINATIONS_JSON", "{}").strip()


def get_benchmark_handoff_timeout_seconds() -> float:
    """Total timeout for each outbound token or snapshot handoff request."""
    return max(
        0.1,
        _get_env_float_with_fallback("BENCHMARK_HANDOFF_TIMEOUT_SECONDS", 30.0),
    )


def get_benchmark_handoff_max_identity_bytes() -> int:
    """Maximum combined bytes of verified issuer and subject transport metadata."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_HANDOFF_MAX_IDENTITY_BYTES", 4096))


def get_benchmark_max_snapshot_bytes() -> int:
    """Maximum canonical bytes stored and delivered for one curation snapshot."""
    return max(
        1,
        _get_env_int_with_fallback("BENCHMARK_MAX_SNAPSHOT_BYTES", 10_485_760),
    )


def get_benchmark_worker_enabled() -> bool:
    """Whether the durable benchmark worker may poll its local database."""
    return _get_env_bool("BENCHMARK_WORKER_ENABLED", False)


def get_benchmark_api_enabled() -> bool:
    """Whether the stable deployment-local benchmark HTTP API is available."""
    return _get_env_bool("BENCHMARK_API_ENABLED", False)


def get_benchmark_environment_id() -> str:
    """Non-secret operator-assigned execution target label, never a hostname."""
    return os.getenv("BENCHMARK_ENVIRONMENT_ID", "").strip() or "unconfigured"


def get_benchmark_catalog_max_response_bytes() -> int:
    """Maximum encoded catalog, suite or normalized preview response size."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_CATALOG_MAX_RESPONSE_BYTES", 1_048_576))


def get_benchmark_execution_enabled() -> bool:
    """Whether this deployment may dispatch benchmark provider calls."""
    return _get_env_bool("BENCHMARK_EXECUTION_ENABLED", False)


def get_benchmark_event_retention_count() -> int:
    """Maximum ordinary replay events retained per job."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_EVENT_RETENTION_COUNT", 10_000))


def get_benchmark_event_heartbeat_seconds() -> float:
    """Seconds between server-sent-event heartbeat comments."""
    return max(
        0.1,
        _get_env_float_with_fallback("BENCHMARK_EVENT_HEARTBEAT_SECONDS", 15.0),
    )


def get_benchmark_event_replay_batch_size() -> int:
    """Maximum durable events loaded in one stream replay query."""
    return max(
        1,
        _get_env_int_with_fallback("BENCHMARK_EVENT_REPLAY_BATCH_SIZE", 250),
    )


def get_benchmark_max_event_connections_per_principal() -> int:
    """Maximum simultaneous lifecycle event streams for one API principal."""
    return max(
        1,
        _get_env_int_with_fallback(
            "BENCHMARK_MAX_EVENT_CONNECTIONS_PER_PRINCIPAL", 5
        ),
    )


def get_benchmark_worker_concurrency() -> int:
    return max(1, _get_env_int_with_fallback("BENCHMARK_WORKER_CONCURRENCY", 1))


def get_benchmark_worker_lease_seconds() -> int:
    return max(1, _get_env_int_with_fallback("BENCHMARK_WORKER_LEASE_SECONDS", 300))


def get_benchmark_worker_heartbeat_seconds() -> int:
    return max(1, _get_env_int_with_fallback("BENCHMARK_WORKER_HEARTBEAT_SECONDS", 30))


def get_benchmark_cell_timeout_seconds() -> float:
    return max(0.1, _get_env_float_with_fallback("BENCHMARK_CELL_TIMEOUT_SECONDS", 3600.0))


def get_benchmark_curator_auth_timeout_seconds() -> float:
    """Connect/read timeout for current curator authorization lookups."""
    return max(0.1, _get_env_float_with_fallback("BENCHMARK_CURATOR_AUTH_TIMEOUT_SECONDS", 10.0))


def get_benchmark_curator_auth_max_attempts() -> int:
    """Total SDK attempts per read-only authorization request, including the first."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_CURATOR_AUTH_MAX_ATTEMPTS", 1))


def get_benchmark_oidc_issuer_url() -> str:
    """Trusted issuer for benchmark bearer access tokens."""
    return os.getenv("BENCHMARK_OIDC_ISSUER_URL", "").strip()


def get_benchmark_oidc_audience() -> str:
    """Required audience for benchmark bearer access tokens."""
    return os.getenv("BENCHMARK_OIDC_AUDIENCE", "").strip()


def get_benchmark_oidc_allowed_client_ids() -> tuple[str, ...]:
    """Client identities permitted to present benchmark bearer tokens."""
    raw = os.getenv("BENCHMARK_OIDC_ALLOWED_CLIENT_IDS", "")
    return tuple(value.strip() for value in raw.split(",") if value.strip())


def get_benchmark_oidc_cognito_m2m_enabled() -> bool:
    """Whether benchmark bearer auth accepts the specialized Cognito M2M profile."""
    return _get_env_bool("BENCHMARK_OIDC_COGNITO_M2M_ENABLED", False)


def get_benchmark_oidc_cognito_m2m_client_ids() -> tuple[str, ...]:
    """Explicit Cognito client-credentials identities permitted by the M2M profile."""
    raw = os.getenv("BENCHMARK_OIDC_COGNITO_M2M_CLIENT_IDS", "")
    return tuple(value.strip() for value in raw.split(",") if value.strip())


def _benchmark_capability_suffix(capability: str) -> str:
    try:
        return _BENCHMARK_CAPABILITY_ENV_SUFFIXES[capability]
    except KeyError as exc:
        raise ValueError(f"Unknown benchmark capability: {capability}") from exc


def get_benchmark_oidc_capability_scopes(capability: str) -> tuple[str, ...]:
    """Deployment OAuth scopes granting one stable benchmark capability."""
    suffix = _benchmark_capability_suffix(capability)
    raw = os.getenv(f"BENCHMARK_OIDC_{suffix}_SCOPES", "")
    return tuple(value.strip() for value in raw.split(",") if value.strip())


def get_benchmark_assistant_tool_timeout_seconds() -> float:
    """Seconds allowed for a portal assistant-tool reply (default 60)."""
    return max(0.1, _get_env_float_with_fallback("BENCHMARK_ASSISTANT_TOOL_TIMEOUT_SECONDS", 60.0))


def get_benchmark_assistant_max_tool_calls() -> int:
    """Maximum portal tool requests per assistance turn (default 24)."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_ASSISTANT_MAX_TOOL_CALLS", 24))


def get_benchmark_assistant_tool_result_max_bytes() -> int:
    """Maximum JSON bytes in a portal tool reply (default 1 MiB)."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_ASSISTANT_TOOL_RESULT_MAX_BYTES", 1_048_576))


def get_benchmark_operator_capability_groups(capability: str) -> tuple[str, ...]:
    """Browser identity groups granting one stable benchmark capability."""
    suffix = _benchmark_capability_suffix(capability)
    raw = os.getenv(f"BENCHMARK_OPERATOR_{suffix}_GROUPS", "")
    return tuple(value.strip() for value in raw.split(",") if value.strip())


def get_benchmark_oidc_jwks_timeout_seconds() -> float:
    """HTTP timeout for benchmark OIDC discovery and JWKS requests."""
    return max(
        0.1,
        _get_env_float_with_fallback("BENCHMARK_OIDC_JWKS_TIMEOUT_SECONDS", 5.0),
    )


def get_benchmark_oidc_jwks_cache_ttl_seconds() -> int:
    """Lifetime of the benchmark verifier's cached OIDC key set."""
    return max(
        1,
        _get_env_int_with_fallback("BENCHMARK_OIDC_JWKS_CACHE_TTL_SECONDS", 300),
    )


def get_benchmark_oidc_clock_skew_seconds() -> float:
    """Permitted clock skew while validating benchmark token time claims."""
    return max(
        0.0,
        _get_env_float_with_fallback("BENCHMARK_OIDC_CLOCK_SKEW_SECONDS", 60.0),
    )


def get_benchmark_root() -> str:
    """Filesystem root holding this deployment's benchmark suites and cases."""
    return os.getenv("BENCHMARK_ROOT", "").strip()


def get_benchmark_cli_request_timeout_seconds() -> float:
    """Socket timeout for the API-only developer CLI."""
    return _get_env_float_with_fallback("BENCHMARK_CLI_REQUEST_TIMEOUT_SECONDS", 30.0)


def get_benchmark_cli_max_response_bytes() -> int:
    """Bound each decoded JSON response and SSE frame in the developer CLI."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_CLI_MAX_RESPONSE_BYTES", 10_485_760))


def get_benchmark_cli_event_reconnect_attempts() -> int:
    """Additional observation connections after the first stream; never POST retries."""
    return max(0, _get_env_int_with_fallback("BENCHMARK_CLI_EVENT_RECONNECT_ATTEMPTS", 3))


def get_benchmark_cli_poll_interval_seconds() -> float:
    """Delay between observation reconnects or explicitly enabled status polls."""
    return max(0.1, _get_env_float_with_fallback("BENCHMARK_CLI_POLL_INTERVAL_SECONDS", 5.0))


def get_benchmark_cli_poll_timeout_seconds() -> float:
    """Maximum duration of explicitly enabled polling fallback."""
    return max(0.1, _get_env_float_with_fallback("BENCHMARK_CLI_POLL_TIMEOUT_SECONDS", 3600.0))


def get_benchmark_source_timeout_seconds() -> float:
    """Maximum time for source materialization or receiving a raw snapshot upload."""
    return max(
        0.1,
        _get_env_float_with_fallback("BENCHMARK_SOURCE_TIMEOUT_SECONDS", 30.0),
    )


def get_benchmark_source_discovery_max_choices() -> int:
    """Maximum paper or artifact choices returned by one discovery request."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_SOURCE_DISCOVERY_MAX_CHOICES", 50))


def get_benchmark_source_selection_max_bytes() -> int:
    """Maximum UTF-8 bytes per source query, locator, cursor, reference or label."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_SOURCE_SELECTION_MAX_BYTES", 4096))


def get_benchmark_max_input_bytes() -> int:
    """Maximum canonical UTF-8 bytes per resolver input or snapshot transfer."""
    return max(
        1,
        _get_env_int_with_fallback("BENCHMARK_MAX_INPUT_BYTES", 52_428_800),
    )


def get_benchmark_document_conversion_stale_seconds() -> int:
    """Age after which an unfinished benchmark document conversion is failed as interrupted."""
    return max(
        1,
        _get_env_int_with_fallback("BENCHMARK_DOCUMENT_CONVERSION_STALE_SECONDS", 7200),
    )


def get_benchmark_admission_max_bytes() -> int:
    """Maximum JSON request bytes for benchmark admission and plan preview."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_ADMISSION_MAX_BYTES", 1_048_576))


def get_benchmark_curator_auth_max_bytes() -> int:
    """Maximum UTF-8 bytes in the benchmark's ephemeral human credential."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_CURATOR_AUTH_MAX_BYTES", 8_192))


def get_flow_transfer_bundle_max_bytes() -> int:
    """Maximum canonical bytes of one exported flow bundle (export and import)."""
    return max(1, _get_env_int_with_fallback("FLOW_TRANSFER_BUNDLE_MAX_BYTES", 8_388_608))


def get_flow_transfer_max_agents() -> int:
    """Maximum distinct custom agents one exported flow bundle may carry."""
    return max(1, _get_env_int_with_fallback("FLOW_TRANSFER_MAX_AGENTS", 64))


def get_flow_transfer_max_revisions_per_agent() -> int:
    """Maximum pinned revisions of one agent in an exported flow bundle."""
    return max(1, _get_env_int_with_fallback("FLOW_TRANSFER_MAX_REVISIONS_PER_AGENT", 64))


def get_flow_transfer_max_output_structure_revisions() -> int:
    """Maximum output structure revisions, summed over a bundle's output structures."""
    return max(
        1,
        _get_env_int_with_fallback("FLOW_TRANSFER_MAX_OUTPUT_STRUCTURE_REVISIONS", 64),
    )


def get_flow_transfer_signature_lifetime_seconds() -> int:
    """Seconds an exported flow bundle's signature stays valid for import."""
    return max(1, _get_env_int_with_fallback("FLOW_TRANSFER_SIGNATURE_LIFETIME_SECONDS", 600))


def get_flow_transfer_signature_leeway_seconds() -> int:
    """Clock-skew leeway, in seconds, when the importer checks a bundle signature."""
    return max(0, _get_env_int_with_fallback("FLOW_TRANSFER_SIGNATURE_LEEWAY_SECONDS", 30))


def get_flow_transfer_export_page_size() -> int:
    """Default and maximum page size of the flow export list."""
    return max(1, _get_env_int_with_fallback("FLOW_TRANSFER_EXPORT_PAGE_SIZE", 50))


def get_flow_transfer_import_list_max_flows() -> int:
    """Maximum source flow ids in one flow import status request."""
    return max(1, _get_env_int_with_fallback("FLOW_TRANSFER_IMPORT_LIST_MAX_FLOWS", 50))


def get_benchmark_delegated_source_auth_max_bytes() -> int:
    """Maximum UTF-8 bytes accepted in the delegated source auth header."""
    return max(
        1,
        _get_env_int_with_fallback(
            "BENCHMARK_DELEGATED_SOURCE_AUTH_MAX_BYTES", 8_192
        ),
    )


def get_benchmark_max_materialized_submission_bytes() -> int:
    """Maximum aggregate canonical bytes materialized for one submission."""
    return max(
        1,
        _get_env_int_with_fallback(
            "BENCHMARK_MAX_MATERIALIZED_SUBMISSION_BYTES", 262_144_000
        ),
    )


def get_benchmark_snapshot_store_backend() -> str:
    """Configured private frozen-input blob backend."""
    return os.getenv("BENCHMARK_SNAPSHOT_STORE_BACKEND", "filesystem").strip().lower()


def get_benchmark_snapshot_store_path() -> str:
    """Durable filesystem root for local frozen-input blobs."""
    return os.getenv(
        "BENCHMARK_SNAPSHOT_STORE_PATH", "/var/lib/agr-ai-curation/benchmark-snapshots"
    ).strip()


def get_benchmark_snapshot_s3_bucket() -> str:
    """Private bucket used by the S3 frozen-input backend."""
    return os.getenv("BENCHMARK_SNAPSHOT_S3_BUCKET", "").strip()


def get_benchmark_snapshot_s3_prefix() -> str:
    """Key prefix used by the S3 frozen-input backend."""
    return os.getenv("BENCHMARK_SNAPSHOT_S3_PREFIX", "benchmark-snapshots").strip("/")


def get_benchmark_max_cases() -> int:
    """Maximum cases accepted by an execution-only benchmark suite."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_MAX_CASES", 50))


def get_benchmark_max_configurations() -> int:
    """Maximum named configuration arms accepted by one benchmark suite."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_MAX_CONFIGURATIONS", 10))


def get_benchmark_max_repetitions() -> int:
    """Maximum repetitions accepted for each case/configuration cell."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_MAX_REPETITIONS", 5))


def get_benchmark_max_cells() -> int:
    """Maximum fully expanded cells in one frozen benchmark plan."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_MAX_CELLS", 250))


def get_benchmark_max_invocations_per_cell() -> int:
    """Maximum model-provider invocations retained for one benchmark cell."""

    return max(
        1,
        _get_env_int_with_fallback("BENCHMARK_MAX_INVOCATIONS_PER_CELL", 100),
    )


def get_benchmark_max_stages_per_cell() -> int:
    """Maximum durable stage occurrences, including non-model stages, per cell."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_MAX_STAGES_PER_CELL", 1000))


def get_benchmark_max_tool_call_links_per_cell() -> int:
    """Bound content-free provider-to-tool attribution retained for one cell."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_MAX_TOOL_CALL_LINKS_PER_CELL", 10000))


def get_benchmark_max_failure_detail_chars() -> int:
    """Maximum sanitized failure-detail characters retained per invocation."""

    return max(
        1,
        _get_env_int_with_fallback("BENCHMARK_MAX_FAILURE_DETAIL_CHARS", 8192),
    )


def get_benchmark_max_envelope_bytes() -> int:
    """Maximum serialized JSON bytes stored for one successful cell envelope."""
    return max(
        1,
        _get_env_int_with_fallback("BENCHMARK_MAX_ENVELOPE_BYTES", 10_485_760),
    )


def get_benchmark_max_result_artifact_bytes() -> int:
    """Maximum canonical result bytes stored and returned for one cell."""
    return max(
        1,
        _get_env_int_with_fallback("BENCHMARK_MAX_RESULT_ARTIFACT_BYTES", 16_777_216),
    )


def get_benchmark_default_page_size() -> int:
    """Default number of benchmark persistence records returned per page."""
    return max(
        1,
        min(
            get_benchmark_max_page_size(),
            _get_env_int_with_fallback("BENCHMARK_DEFAULT_PAGE_SIZE", 50),
        ),
    )


def get_benchmark_max_page_size() -> int:
    """Maximum number of benchmark persistence records returned per page."""
    return max(1, _get_env_int_with_fallback("BENCHMARK_MAX_PAGE_SIZE", 200))


def get_cost_migration_audit_page_size() -> int:
    """Rows per cost migration audit/backfill query; does not cap coverage."""
    return max(1, _get_env_int_with_fallback("COST_MIGRATION_AUDIT_PAGE_SIZE", 200))


def get_cost_migration_lock_timeout_ms() -> int:
    """Maximum wait for offline accounting migration locks."""
    return max(1, _get_env_int_with_fallback("COST_MIGRATION_LOCK_TIMEOUT_MS", 30000))


def get_cost_ledger_deployment_id() -> str:
    """Verified immutable accounting deployment scope; empty means unconfigured."""
    return os.getenv("COST_LEDGER_DEPLOYMENT_ID", "").strip()


def get_cost_ledger_runtime_enabled() -> bool:
    """Opt in only after the runtime ledger schema and deployment scope exist."""
    return _get_env_bool("COST_LEDGER_RUNTIME_ENABLED", False)


def get_cost_ledger_runtime_source_namespace() -> str:
    return os.getenv("COST_LEDGER_RUNTIME_SOURCE_NAMESPACE", "").strip()


def get_cost_ledger_read_page_size() -> int:
    """Rows fetched per shared ledger report cursor; not a total coverage cap."""
    return max(1, _get_env_int_with_fallback("COST_LEDGER_READ_PAGE_SIZE", 200))


def get_cost_price_import_max_bytes() -> int:
    return max(1, _get_env_int_with_fallback("COST_PRICE_IMPORT_MAX_BYTES", 10485760))


def get_cost_report_max_attempts() -> int:
    return max(1, _get_env_int_with_fallback("COST_REPORT_MAX_ATTEMPTS", 10000))


def get_cost_report_timeout_ms() -> int:
    return max(1, _get_env_int_with_fallback("COST_REPORT_TIMEOUT_MS", 10000))


def get_cost_report_max_window_days() -> int:
    return max(1, _get_env_int_with_fallback("COST_REPORT_MAX_WINDOW_DAYS", 31))


def get_cost_report_page_size() -> int:
    return max(1, _get_env_int_with_fallback("COST_REPORT_PAGE_SIZE", 50))


def get_cost_pricing_snapshot_id() -> str:
    return os.getenv("COST_PRICING_SNAPSHOT_ID", "").strip()


def get_cost_ledger_benchmark_source_namespace() -> str:
    """Verified benchmark execution source namespace within the deployment."""
    return os.getenv("COST_LEDGER_BENCHMARK_SOURCE_NAMESPACE", "").strip()


def get_go_annotations_request_timeout_seconds() -> float:
    """HTTP timeout for typed existing-GO annotation lookups."""
    return max(
        0.1,
        _get_env_float_with_fallback("GO_ANNOTATIONS_REQUEST_TIMEOUT_SECONDS", 30.0),
    )


def get_rna_gene_product_request_timeout_seconds() -> float:
    """HTTP timeout for RNAcentral and miRBase identity lookups."""
    return max(
        0.1,
        _get_env_float_with_fallback("RNA_GENE_PRODUCT_REQUEST_TIMEOUT_SECONDS", 10.0),
    )


def get_rna_gene_product_cache_ttl_seconds() -> float:
    """Lifetime of process-local RNA gene-product resolution cache entries."""
    return max(
        0.0,
        _get_env_float_with_fallback("RNA_GENE_PRODUCT_CACHE_TTL_SECONDS", 300.0),
    )


def get_chat_curation_confirmation_ttl_seconds() -> int:
    """Expiration of an unconsumed, scope-bound chat preparation preview."""
    return max(1, _get_env_int_with_fallback("CHAT_CURATION_CONFIRMATION_TTL_SECONDS", 1800))


def get_rna_gene_product_cache_max_entries() -> int:
    """Maximum process-local RNA gene-product resolution cache entries."""
    return max(
        1,
        _get_env_int_with_fallback("RNA_GENE_PRODUCT_CACHE_MAX_ENTRIES", 256),
    )


def get_rna_gene_product_max_candidates() -> int:
    """Maximum candidates fetched and returned by one gene-product resolution."""
    return max(
        1,
        _get_env_int_with_fallback("RNA_GENE_PRODUCT_MAX_CANDIDATES", 25),
    )


def get_document_source_import_enabled() -> bool:
    """Feature flag for external document-source import."""
    return _get_env_bool("DOCUMENT_SOURCE_IMPORT_ENABLED", False)


def get_document_source_request_supplement_conversion() -> bool:
    """Allow curator conversion requests for supplements of a converted main paper."""
    return _get_env_bool("DOCUMENT_SOURCE_REQUEST_SUPPLEMENT_CONVERSION", False)


def get_document_source_provider() -> str:
    """Primary document-source provider identifier (DOCUMENT_SOURCE_PROVIDER)."""
    return os.getenv("DOCUMENT_SOURCE_PROVIDER", "local_pdf").strip() or "local_pdf"


def get_document_source_request_timeout_seconds() -> float:
    """HTTP timeout for document-source provider calls."""
    return max(
        0.1,
        _get_env_float_with_fallback("DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS", 10.0),
    )


def get_document_source_dev_reader_refresh_skew_seconds() -> int:
    """Seconds before expiry when a cached development reader bearer is renewed."""
    return max(
        0,
        _get_env_int_with_fallback(
            "DOCUMENT_SOURCE_DEV_READER_REFRESH_SKEW_SECONDS",
            600,
        ),
    )


def get_document_source_import_batch_limit() -> int:
    """Maximum documents accepted by one source import request."""
    return max(1, _get_env_int_with_fallback("DOCUMENT_SOURCE_IMPORT_BATCH_LIMIT", 10))


def get_document_source_import_concurrency() -> int:
    """Maximum simultaneous PDF downloads or background jobs per identifier request."""
    return _get_positive_env_int("DOCUMENT_SOURCE_IMPORT_CONCURRENCY", 3)


# How long an import waits on the provider, and how often it reads its listing.
# Each interval reads status and listing.
DOCUMENT_SOURCE_MIN_POLL_INTERVAL_SECONDS = 5.0
# At 1 a living iteration (a poll plus two provider requests) can pass the threshold.
DOCUMENT_SOURCE_MIN_DEAD_WAIT_POLLS = 2


class DocumentSourceWaitSettingsError(RuntimeError):
    """The provider wait settings would poll the provider unsafely; the deploy stops."""


def get_document_source_poll_interval_seconds() -> float:
    """Status-poll interval for provider-backed document imports."""
    name = "DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS"
    value = _get_env_float_with_fallback(name, 30.0)
    if not math.isfinite(value):
        raise ValueError(f"{name} is {value}; it must be a finite number of seconds")
    if value < DOCUMENT_SOURCE_MIN_POLL_INTERVAL_SECONDS:
        raise ValueError(
            f"{name} is {value:g}; it must be at least "
            f"{DOCUMENT_SOURCE_MIN_POLL_INTERVAL_SECONDS:g} seconds"
        )
    return value


def get_document_source_dead_wait_polls() -> int:
    """Missed polls after which a cancel finalizes a provider wait no task is polling.

    A living wait records activity at least once per poll interval plus the
    status and listing requests; this many of those without activity means it is dead.
    """
    name = "DOCUMENT_SOURCE_DEAD_WAIT_POLLS"
    value = _get_env_int_with_fallback(name, 3)
    if value < DOCUMENT_SOURCE_MIN_DEAD_WAIT_POLLS:
        raise ValueError(
            f"{name} is {value}; it must be at least {DOCUMENT_SOURCE_MIN_DEAD_WAIT_POLLS}"
        )
    return value


def get_document_source_import_timeout_seconds() -> float:
    """Main-paper import deadline, covering the provider's conversion and the ingestion.

    In-flight storage drains before terminal failure.

    The wait is timed from the paper's own on-demand request. Polling is read-only.
    """
    name = "DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS"
    value = _get_env_float_with_fallback(name, 3600.0)
    if not math.isfinite(value):
        raise ValueError(f"{name} is {value}; it must be a finite number of seconds")
    return max(1.0, value)


def _finite_seconds(name: str, default: float) -> float:
    # Defaulting on a parse error would hide a misconfigured supplement wait at startup.
    try:
        value = float(_get_env(name, str(default)))
    except ValueError:
        raise ValueError(f"{name} must be a finite number of seconds") from None
    if not math.isfinite(value):
        raise ValueError(f"{name} is {value}; it must be a finite number of seconds")
    return value


def get_document_supplement_wait_timeout_seconds() -> float:
    """How long an import waits for the provider to convert its chosen supplements.

    Counted from when the main paper became ready.
    """
    name = "DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS"
    value = _finite_seconds(name, 10800.0)
    if value <= 0:
        raise ValueError(f"{name} is {value:g}; it must be positive")
    return value


def get_document_supplement_wait_max_lifetime_seconds() -> int:
    """Maximum elapsed time across all attempts, including time paused."""
    return _get_positive_env_int("DOCUMENT_SUPPLEMENT_WAIT_MAX_LIFETIME_SECONDS", 86400)


def get_document_supplement_add_reserve_seconds() -> float:
    """Login time kept back, before the curator's login expires, to add the converted files."""
    name = "DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS"
    value = _finite_seconds(name, 900.0)
    if value < 0:
        raise ValueError(f"{name} is {value:g}; it must not be negative")
    return value


def get_document_supplement_listing_poll_seconds() -> float:
    """Interval between the supplement wait's reads of the provider's file listing.

    Each poll reads conversion status and then checks the current listing.
    """
    name = "DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS"
    value = _finite_seconds(name, 60.0)
    if value < DOCUMENT_SOURCE_MIN_POLL_INTERVAL_SECONDS:
        raise ValueError(
            f"{name} is {value:g}; it must be at least "
            f"{DOCUMENT_SOURCE_MIN_POLL_INTERVAL_SECONDS:g} seconds"
        )
    return value


def get_document_source_listing_max_failed_reads() -> int:
    """Failed reads of the provider's file listing, in a row, after which a wait ends.

    Both waits read status and listing together, so
    one failed read is tried again at the next interval; a good read resets the
    count, and a refused login still ends the wait at once. 1 ends a wait at the
    first failed read.
    """
    return _get_positive_env_int("DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS", 3)


def get_document_supplement_max_concurrent_waits() -> int:
    """Most supplement waits running at once in one backend process; the rest queue."""
    return _get_positive_env_int("DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS", 10)


def get_document_source_max_polls_per_wait() -> int:
    """Most polls one of our waits may send to the document-source provider (ALL-1678).

    Our own polling cap, counted per wait: the status and listing reads while
    waiting, plus the main paper's initial conversion submission. Start-up
    refuses wait settings whose worst case exceeds it. It is NOT a protection
    for ABC's API workers and does not count downloads or full listings: ABC
    recycles each API worker after about 1,000 requests from all of its clients,
    and an on-demand conversion runs inside the worker that accepted it, so what
    can end a conversion is the total traffic that worker receives, which no
    per-wait number can bound. Owner's ruling, 24 Nov 2026 (option b).
    """
    name = "DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT"
    value = _get_nonnegative_env_int(name, 400)
    if value < 1:
        raise ValueError(f"{name} is {value}; it must be at least 1")
    return value


def main_wait_max_polls(*, deadline_seconds: float, poll_seconds: float) -> int:
    """Submission, initial and deadline listings, and two reads per intervening poll."""
    return 3 + 2 * (math.ceil(deadline_seconds / poll_seconds) - 1)


def supplement_wait_max_polls(*, wait_seconds: float, listing_poll_seconds: float) -> int:
    """A status read and a listing after each sleep ending before the deadline."""
    return 2 * (math.ceil(wait_seconds / listing_poll_seconds) - 1)


def _smallest_interval(wait_seconds: float, most_intervals: int) -> float:
    """The smallest interval with ``ceil(wait / interval) <= most_intervals``, to 0.01 s."""
    return math.ceil(wait_seconds / most_intervals * 100) / 100


def _format_interval_seconds(value: float) -> str:
    """Format a hundredths-rounded interval without precision loss or scientific notation."""
    formatted = f"{value:.2f}".rstrip("0").rstrip(".")
    return formatted or "0"


def validate_document_source_wait_settings() -> None:
    """Startup check: invalid or conflicting wait settings fail the deploy, each by name.

    An ``.env`` that still pins an old short poll interval, or a deadline raised
    without the interval, stops here. The polling cap bounds our own polls per
    wait; it does not protect the provider's workers.
    """
    try:
        poll_seconds = get_document_source_poll_interval_seconds()
        deadline_seconds = get_document_source_import_timeout_seconds()
        dead_wait_polls = get_document_source_dead_wait_polls()
        supplement_wait_seconds = get_document_supplement_wait_timeout_seconds()
        add_reserve_seconds = get_document_supplement_add_reserve_seconds()
        listing_poll_seconds = get_document_supplement_listing_poll_seconds()
        max_failed_reads = get_document_source_listing_max_failed_reads()
        max_polls = get_document_source_max_polls_per_wait()
        get_document_supplement_max_concurrent_waits()
        get_document_supplement_wait_max_lifetime_seconds()
    except ValueError as error:
        raise DocumentSourceWaitSettingsError(str(error)) from error
    main_polls = main_wait_max_polls(deadline_seconds=deadline_seconds, poll_seconds=poll_seconds)
    if main_polls > max_polls:
        if max_polls >= 3:
            proposed_poll = _smallest_interval(deadline_seconds, (max_polls - 1) // 2)
            remediation = (
                f"set DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS to at least {_format_interval_seconds(proposed_poll)}, "
                "lower DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS, or raise DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT"
            )
        else:
            remediation = "raise DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT to at least 3"
        raise DocumentSourceWaitSettingsError(
            f"DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS / DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS "
            f"({deadline_seconds:g} / {poll_seconds:g}) lets one main paper's wait make up to "
            f"{main_polls} requests (submission and read-only polls), more than "
            f"DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT ({max_polls}), our own polling cap; {remediation}"
        )
    supplement_polls = supplement_wait_max_polls(
        wait_seconds=supplement_wait_seconds, listing_poll_seconds=listing_poll_seconds,
    )
    # Uploaded supplements submit once and check the listing at the deadline like
    # main imports, but use the supplement interval and the shorter of the two waits.
    upload_wait = min(deadline_seconds, supplement_wait_seconds)
    upload_polls = main_wait_max_polls(deadline_seconds=upload_wait, poll_seconds=listing_poll_seconds)
    if max(supplement_polls, upload_polls) > max_polls:
        proposed_listing_poll = max(
            _smallest_interval(supplement_wait_seconds, max_polls // 2 + 1),
            _smallest_interval(upload_wait, (max_polls - 1) // 2),
        )
        raise DocumentSourceWaitSettingsError(
            f"At DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS={supplement_wait_seconds:g} and "
            f"DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS={listing_poll_seconds:g}, a supplement stage can make "
            f"{supplement_polls} polling requests and a manual supplement upload can make {upload_polls}. "
            f"To fit DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT ({max_polls}), our own polling cap, set "
            f"DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS to at least {_format_interval_seconds(proposed_listing_poll)}, "
            "shorten the wait or raise the cap"
        )
    # A deadline pinned below the default (an old override) is not unsafe and is
    # not refused; stating the effective values makes it visible.
    logger.info(
        "Document-source wait settings: DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS=%g, "
        "DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS=%g, DOCUMENT_SOURCE_DEAD_WAIT_POLLS=%d, "
        "DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS=%g, DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS=%g, "
        "DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS=%g, DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS=%d, "
        "DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT=%d",
        poll_seconds,
        deadline_seconds,
        dead_wait_polls,
        supplement_wait_seconds,
        add_reserve_seconds,
        listing_poll_seconds,
        max_failed_reads,
        max_polls,
    )


def get_document_main_max_converted_text_bytes() -> int:
    """Largest converted text, in downloaded bytes, read for a provider main paper.

    The download stops mid-stream as soon as it passes this size, before the
    file is parsed or held in memory beyond it. Must be a positive integer no
    larger than ``DOCUMENT_PAPER_MAX_TEXT_BYTES``.
    """
    name = "DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES"
    value = _get_positive_env_int(name, 1_000_000)
    paper_limit = get_document_paper_max_text_bytes()
    if value > paper_limit:
        raise ValueError(
            f"{name} ({value}) must not exceed DOCUMENT_PAPER_MAX_TEXT_BYTES ({paper_limit})"
        )
    return value


def validate_document_main_converted_text_limit() -> None:
    """Startup check: an invalid main-paper converted text limit fails the deploy."""
    try:
        get_document_main_max_converted_text_bytes()
    except ValueError as error:
        raise RuntimeError(f"Invalid main-paper converted text limit: {error}") from error


def get_document_file_max_converted_text_bytes() -> int:
    """Largest converted text, in bytes, read for one non-spreadsheet file or one spreadsheet worksheet.

    For non-spreadsheet files, a download stops as soon as it passes this size,
    before the file is parsed or held in memory beyond it. For spreadsheet
    workbooks checked per worksheet, this caps each individual worksheet while
    ``DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES`` caps the raw workbook download.
    """
    return max(
        1,
        _get_env_int_with_fallback("DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES", 1_000_000),
    )


def get_document_spreadsheet_max_download_bytes() -> int:
    """Largest converted spreadsheet workbook text, in downloaded bytes, read for per-worksheet checks.

    A download stops mid-stream as soon as it passes this size, before the
    workbook is parsed or held in memory beyond it. Individual worksheets
    within the workbook are still checked against
    ``DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES``.
    """
    return max(
        1,
        _get_env_int_with_fallback("DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES", 5_000_000),
    )


def get_document_file_download_concurrency() -> int:
    """Most provider files downloaded at once across the whole backend process."""
    return max(1, _get_env_int_with_fallback("DOCUMENT_FILE_DOWNLOAD_CONCURRENCY", 4))


def get_document_file_listing_check_limit() -> int:
    """Most files one listing downloads and checks; the rest are listed as not checked yet."""
    return max(1, _get_env_int_with_fallback("DOCUMENT_FILE_LISTING_CHECK_LIMIT", 20))


def get_document_file_listing_cursor_cache_max_entries() -> int:
    """Most per-reference listing refresh cursors held in memory per worker process."""
    return max(
        1,
        _get_env_int_with_fallback("DOCUMENT_FILE_LISTING_CURSOR_CACHE_MAX_ENTRIES", 512),
    )


def get_document_max_files_per_paper() -> int:
    """Most files one paper holds, its main file included; an add leaves out files past it."""
    return max(1, _get_env_int_with_fallback("DOCUMENT_MAX_FILES_PER_PAPER", 20))


def get_document_paper_max_text_bytes() -> int:
    """Most text one paper holds: the summed text size of its ready files, main file included."""
    return max(1, _get_env_int_with_fallback("DOCUMENT_PAPER_MAX_TEXT_BYTES", 2_000_000))


def get_document_file_max_pdf_bytes() -> int:
    """Largest original PDF of a PDF supplement an add stores; the download stops past it."""
    return max(1, _get_env_int_with_fallback("DOCUMENT_FILE_MAX_PDF_BYTES", 20_000_000))


def get_document_supplement_upload_max_bytes() -> int:
    """Largest raw upload size, in bytes, accepted for a non-PDF manual supplement."""
    return max(1, _get_env_int_with_fallback("DOCUMENT_SUPPLEMENT_UPLOAD_MAX_BYTES", 20_000_000))


def get_document_supplement_zip_max_uncompressed_bytes() -> int:
    """Maximum total uncompressed bytes allowed inside an uploaded .xlsx/.docx ZIP archive."""
    return max(
        1,
        _get_env_int_with_fallback("DOCUMENT_SUPPLEMENT_ZIP_MAX_UNCOMPRESSED_BYTES", 50_000_000),
    )


def get_document_supplement_zip_max_ratio() -> int:
    """Maximum uncompressed-to-compressed ratio allowed for uploaded .xlsx/.docx archives."""
    return max(1, _get_env_int_with_fallback("DOCUMENT_SUPPLEMENT_ZIP_MAX_RATIO", 100))


def get_document_supplement_zip_ratio_min_uncompressed_bytes() -> int:
    """Minimum uncompressed archive size before the ZIP compression ratio guard applies."""
    return max(
        0,
        _get_env_int_with_fallback(
            "DOCUMENT_SUPPLEMENT_ZIP_RATIO_MIN_UNCOMPRESSED_BYTES", 1_048_576
        ),
    )


def get_document_supplement_zip_max_entries() -> int:
    """Maximum number of ZIP entries allowed inside an uploaded .xlsx/.docx archive."""
    return max(1, _get_env_int_with_fallback("DOCUMENT_SUPPLEMENT_ZIP_MAX_ENTRIES", 2000))


def get_document_supplement_max_table_rows() -> int:
    """Maximum number of non-empty table rows converted from a single uploaded sheet/table."""
    return max(1, _get_env_int_with_fallback("DOCUMENT_SUPPLEMENT_MAX_TABLE_ROWS", 10_000))


def get_document_supplement_max_table_columns() -> int:
    """Maximum number of columns converted from a single uploaded sheet/table."""
    return max(1, _get_env_int_with_fallback("DOCUMENT_SUPPLEMENT_MAX_TABLE_COLUMNS", 200))


def get_document_source_upload_timeout_seconds() -> float:
    """HTTP timeout (seconds) when uploading a supplementary file to a document-source provider."""
    value = _get_env_float_with_fallback("DOCUMENT_SOURCE_UPLOAD_TIMEOUT_SECONDS", 60.0)
    if not math.isfinite(value):
        return 60.0
    return max(0.1, value)


def get_document_file_few_characters_note_below() -> int:
    """Readable characters below which a file gets the "almost no text" note (never a refusal)."""
    return max(0, _get_env_int_with_fallback("DOCUMENT_FILE_FEW_CHARACTERS_NOTE_BELOW", 200))


def get_document_file_piece_count_lock_wait_seconds() -> float:
    """Seconds a committed supplement add waits for the paper lock to refresh piece counts."""
    value = _get_env_float_with_fallback("DOCUMENT_FILE_PIECE_COUNT_LOCK_WAIT_SECONDS", 10.0)
    if not math.isfinite(value):
        return 10.0
    return max(0.1, value)


def get_document_table_header_max_rows() -> int:
    """Most rows the table header rule may take as a table's header (at least 1).

    An invalid value fails loudly: the header rule decides how every new table
    is cut, so a typo must not silently become another rule.
    """
    raw = os.getenv("DOCUMENT_TABLE_HEADER_MAX_ROWS")
    if raw is None:
        return 5
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise ValueError("DOCUMENT_TABLE_HEADER_MAX_ROWS must be a whole number of at least 1")
    return value


def get_document_table_header_min_filled_fraction() -> float:
    """Filled share of cells at which a row ends a table's header block.

    An invalid value fails loudly, the same way as DOCUMENT_TABLE_HEADER_MAX_ROWS.
    """
    raw = os.getenv("DOCUMENT_TABLE_HEADER_MIN_FILLED_FRACTION")
    if raw is None:
        return 0.5
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not 0.0 < value <= 1.0:
        raise ValueError(
            "DOCUMENT_TABLE_HEADER_MIN_FILLED_FRACTION must be a number greater than 0 and at most 1"
        )
    return value


# --- Document retrieval ---


def get_document_context_stage_timeout_seconds() -> float:
    """Await deadline for the optional document hierarchy fetch (default 10s)."""
    value = _get_env_float_with_fallback("DOCUMENT_CONTEXT_STAGE_TIMEOUT_SECONDS", 10.0)
    return value if math.isfinite(value) and value > 0 else 10.0


def get_document_context_cache_ttl_seconds() -> float:
    """Metadata TTL, including negative results (default 600s)."""
    value = _get_env_float_with_fallback("DOCUMENT_CONTEXT_CACHE_TTL_SECONDS", 600.0)
    return value if math.isfinite(value) and value > 0 else 600.0


def _positive_poll_seconds(name: str, default: float) -> float:
    from src.lib.config.env import optional_env_float

    value = optional_env_float(name)
    if value is None:
        return default
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite positive number of seconds")
    return value


def get_weaviate_import_verify_timeout_seconds() -> float:
    return _positive_poll_seconds("WEAVIATE_IMPORT_VERIFY_TIMEOUT_SECONDS", 2.0)


def get_weaviate_import_verify_interval_seconds() -> float:
    return _positive_poll_seconds("WEAVIATE_IMPORT_VERIFY_INTERVAL_SECONDS", 0.1)


def get_weaviate_query_timeout_seconds() -> float:
    """weaviate-client query timeout in seconds (default 30, the library default).

    weaviate-client applies ``Timeout.query`` to gRPC searches and also to batch
    deletes, tenant reads, aggregates and HTTP GET requests. Invalid,
    non-finite or non-positive values fall back to the default.
    """

    default = 30.0
    value = _get_env_float_with_fallback("WEAVIATE_QUERY_TIMEOUT_SECONDS", default)
    if not math.isfinite(value) or value <= 0:
        logger.warning(
            "WEAVIATE_QUERY_TIMEOUT_SECONDS=%s must be a positive number; using default %s",
            value,
            default,
        )
        return default
    return value


def get_weaviate_expected_version() -> str:
    """Search index engine version this deployment pins (required, no default).

    Each compose file sets it next to the Weaviate image tag, and a contract test
    keeps the two equal. Startup refuses to run against any other engine version.
    """

    value = os.getenv("WEAVIATE_EXPECTED_VERSION", "").strip()
    if not value:
        raise RuntimeError(
            "WEAVIATE_EXPECTED_VERSION is not set. Set it to the search index "
            "(Weaviate) engine version pinned in the compose file, for example 1.31.18."
        )
    return value


def get_weaviate_search_transient_retry_count() -> int:
    """Transient query retries shared across one logical search; zero disables retries."""
    return max(0, _get_env_int_with_fallback("WEAVIATE_SEARCH_TRANSIENT_RETRY_COUNT", 1))


def get_weaviate_chunk_fetch_page_size() -> int:
    """Objects requested per store round trip when a read pages every matching chunk.

    Transport granularity only: the read continues until the store has no more
    matches, so this never limits what a caller receives.
    """
    return max(1, _get_env_int_with_fallback("WEAVIATE_CHUNK_FETCH_PAGE_SIZE", 250))


def get_weaviate_search_initial_limit() -> int:
    """Candidate pool retrieved before reranking (default 50, provider max 100)."""

    return _get_bounded_positive_env_int(
        "WEAVIATE_SEARCH_INITIAL_LIMIT",
        50,
        100,
    )


def _get_unit_interval_env_float(key: str, default: float) -> float:
    """Read a finite float in [0, 1], falling back on invalid values."""

    value = _get_env_float_with_fallback(key, default)
    if value != value or not 0.0 <= value <= 1.0:
        logger.warning("%s=%s is outside [0, 1]; using default %s", key, value, default)
        return default
    return value


def get_weaviate_search_hybrid_alpha() -> float:
    """Default semantic weight for hybrid document retrieval."""

    return _get_unit_interval_env_float("WEAVIATE_SEARCH_HYBRID_ALPHA", 0.4)


def get_weaviate_search_mmr_enabled() -> bool:
    """Whether document retrieval applies MMR after reranking."""

    return _get_env_bool("WEAVIATE_SEARCH_MMR_ENABLED", False)


def get_weaviate_search_mmr_lambda() -> float:
    """MMR relevance/diversity weight used only when MMR is enabled."""

    return _get_unit_interval_env_float("WEAVIATE_SEARCH_MMR_LAMBDA", 0.5)


def get_weaviate_search_intent_max_chars() -> int:
    """Max character length accepted for search_document(..., intent=...)."""
    name = "WEAVIATE_SEARCH_INTENT_MAX_CHARS"
    try:
        value = int(_get_env(name, "500"))
    except ValueError:
        raise ValueError(f"{name} must be an integer >= 1") from None
    if value < 1:
        raise ValueError(f"{name} must be an integer >= 1")
    return value


def get_gemini_rerank_min_relevance() -> float:
    """Minimum Gemini Decisions match probability to retain a non-lexical search passage."""
    name = "GEMINI_RERANK_MIN_RELEVANCE"
    try:
        value = float(_get_env(name, "0.15"))
    except ValueError:
        raise ValueError(f"{name} must be a finite float in [0.0, 1.0]") from None
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise ValueError(f"{name} must be a finite float in [0.0, 1.0]")
    return value


def get_gemini_rerank_max_sources() -> int:
    """Maximum candidate passages sent to Gemini Decisions reranking in one call."""
    name = "GEMINI_RERANK_MAX_SOURCES"
    try:
        value = int(_get_env(name, "100"))
    except ValueError:
        raise ValueError(f"{name} must be an integer >= 1") from None
    if value < 1:
        raise ValueError(f"{name} must be an integer >= 1")
    return value


def get_gemini_rerank_timeout_seconds() -> float:
    """HTTP timeout in seconds for one Gemini Decisions rerank request."""
    name = "GEMINI_RERANK_TIMEOUT_SECONDS"
    try:
        value = float(_get_env(name, "10"))
    except ValueError:
        raise ValueError(f"{name} must be finite and positive") from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return value


def get_gemini_rerank_max_retries() -> int:
    """Retries for transient failures on one Gemini Decisions rerank request."""
    name = "GEMINI_RERANK_MAX_RETRIES"
    try:
        value = int(_get_env(name, "1"))
    except ValueError:
        raise ValueError(f"{name} must be an integer >= 0") from None
    if value < 0:
        raise ValueError(f"{name} must be an integer >= 0")
    return value


def get_gemini_rerank_empty_preview_count() -> int:
    """Maximum top screened candidates surfaced (metadata only) when all passages are filtered out."""
    name = "GEMINI_RERANK_EMPTY_PREVIEW_COUNT"
    try:
        value = int(_get_env(name, "3"))
    except ValueError:
        raise ValueError(f"{name} must be an integer >= 0") from None
    if value < 0:
        raise ValueError(f"{name} must be an integer >= 0")
    return value


def get_gemini_rerank_max_section_title_chars() -> int:
    """Maximum section-title characters included per passage in Gemini Decisions rerank input."""
    name = "GEMINI_RERANK_MAX_SECTION_TITLE_CHARS"
    try:
        value = int(_get_env(name, "120"))
    except ValueError:
        raise ValueError(f"{name} must be an integer >= 1") from None
    if value < 1:
        raise ValueError(f"{name} must be an integer >= 1")
    return value


# --- Agent / turn limits ---


def _get_single_shot_output_agent_max_turns(key: str) -> int:
    """Read a one-shot structured-output agent turn budget with the SDK-default bound."""
    return max(1, _get_env_int_with_fallback(key, 10))


def get_hierarchy_resolution_max_turns() -> int:
    """Turn budget for the one-shot document hierarchy classifier (HIERARCHY_RESOLUTION_MAX_TURNS).

    The hierarchy agent has no tools and returns structured section metadata.
    Default 10 matches the Agents SDK default it previously inherited while
    making the bound explicit at the Runner call site.
    """
    return _get_single_shot_output_agent_max_turns("HIERARCHY_RESOLUTION_MAX_TURNS")


def get_hierarchy_resolution_contract_retries() -> int:
    """Correction attempts for the hierarchy section-number contract (HIERARCHY_RESOLUTION_CONTRACT_RETRIES).

    The hierarchy classifier answers with input section numbers instead of
    echoed titles. A missing, duplicate, or out-of-range number, or a parent
    chain that does not reach a top-level section, triggers a correction retry;
    after the budget is spent the result is rejected. Provider failures are not
    retried. Default 2, matching FIGURE_LOCATOR_RESOLUTION_CONTRACT_RETRIES.
    """
    return max(0, _get_env_int_with_fallback("HIERARCHY_RESOLUTION_CONTRACT_RETRIES", 2))


def get_hierarchy_resolution_preview_max_chars() -> int:
    """Body-text preview length per section for the hierarchy classifier (HIERARCHY_RESOLUTION_PREVIEW_MAX_CHARS).

    Each section title is sent with the opening of the first body text under
    it, never the heading repeated. Longer text is cut and marked with "...";
    stored document text is unaffected. 0 sends titles only. Default 100,
    matching the preview length used before previews skipped headings.
    """
    return max(0, _get_env_int_with_fallback("HIERARCHY_RESOLUTION_PREVIEW_MAX_CHARS", 100))


def get_figure_locator_resolution_max_turns() -> int:
    """Turn budget for the one-shot figure locator classifier.

    FIGURE_LOCATOR_RESOLUTION_MAX_TURNS defaults to 10, matching the Agents
    SDK default previously inherited by other structured-output classifiers.
    """
    return _get_single_shot_output_agent_max_turns(
        "FIGURE_LOCATOR_RESOLUTION_MAX_TURNS"
    )


def get_figure_locator_resolution_contract_retries() -> int:
    """Correction attempts after invalid figure-locator candidate ID coverage."""
    return max(0, _get_env_int_with_fallback("FIGURE_LOCATOR_RESOLUTION_CONTRACT_RETRIES", 2))


def get_figure_locator_resolution_max_concurrency() -> int:
    """Maximum concurrent figure locator classifier calls per process."""
    return _get_positive_env_int("FIGURE_LOCATOR_RESOLUTION_MAX_CONCURRENCY", 4)


def get_figure_locator_resolution_batch_max_chars() -> int:
    """Maximum prompt chars in one figure-locator classifier batch.

    FIGURE_LOCATOR_RESOLUTION_BATCH_MAX_CHARS defaults to 60000. Lower it for
    models with smaller input windows or to reduce the failure scope of one
    provider call; raise it only after confirming the configured model limit.
    """
    return max(
        1,
        _get_env_int_with_fallback(
            "FIGURE_LOCATOR_RESOLUTION_BATCH_MAX_CHARS",
            60_000,
        ),
    )


# --- Validator dispatch ---

def get_max_parallel_validators() -> int:
    """Validator dispatch fan-out and process-wide validator worker pool capacity.

    MAX_PARALLEL_VALIDATORS bounds each dispatch as well as the shared
    process-wide extraction validator-dispatch pool and synchronous
    review-validator pool across chat, flows, batches, and workspace review.
    Pool capacity is read lazily/at startup; restart after changing it. Running
    calls retain their slots across event loops until they finish, including
    late answers after cancellation. Higher increases provider/DB load; lower
    reduces parallelism without limiting scientific records. Default 8.
    """
    return max(1, _get_env_int_with_fallback("MAX_PARALLEL_VALIDATORS", 8))


def get_validator_batch_max_size() -> int:
    """Default cap on deduped validator jobs carried in one batch run (VALIDATOR_BATCH_MAX_SIZE).

    Applies when a binding does not configure ``batch_max_size``. Kept small
    because the per-run ``max_turns`` budget scales with the number of jobs in
    the batch; a large cap risks "Max turns exceeded" and unbounded cost.
    Default 8.
    """
    return max(1, _get_env_int_with_fallback("VALIDATOR_BATCH_MAX_SIZE", 8))


def get_validator_max_tool_calls() -> int:
    """Per-job tool-call budget for a binding without ``max_tool_calls`` (VALIDATOR_MAX_TOOL_CALLS).

    The batch ``max_turns`` is derived as ``len(jobs) * this`` so a multi-lookup
    composite validator has room for lookup-heavy work. Default 64.
    """
    return max(1, _get_env_int_with_fallback("VALIDATOR_MAX_TOOL_CALLS", 64))


def get_validation_prefetch_enabled() -> bool:
    """Kill switch for deterministic background validation prefetch (VALIDATION_PREFETCH_ENABLED).

    When true, builder staging runs read-only first-pass DB/ontology/literature
    lookups in the background and pre-seeds them into CompactValidatorRuntime.
    Default true; set false as an immediate operational kill switch.
    """
    return _get_env_bool("VALIDATION_PREFETCH_ENABLED", True)


def get_validation_prefetch_max_concurrency() -> int:
    """Max concurrent background prefetch calls per extraction run (VALIDATION_PREFETCH_MAX_CONCURRENCY).

    Prefetch calls yield behind live validator calls on PackageWorkerPool.
    Default 2.
    """
    return max(1, _get_env_int_with_fallback("VALIDATION_PREFETCH_MAX_CONCURRENCY", 2))


def get_validation_prefetch_coalesce_ms() -> int:
    """Short debounce window in ms to coalesce staged prefetch lookups into bulk calls.

    Controlled by VALIDATION_PREFETCH_COALESCE_MS (minimum 0, default 200).
    """
    return max(0, _get_env_int_with_fallback("VALIDATION_PREFETCH_COALESCE_MS", 200))


def get_validation_prefetch_timeout_seconds() -> float:
    """Per-lookup timeout in seconds for background validation prefetch calls.

    Controlled by VALIDATION_PREFETCH_TIMEOUT_SECONDS (default 15.0).
    Non-finite or non-positive values fall back to default.
    """
    value = _get_env_float_with_fallback("VALIDATION_PREFETCH_TIMEOUT_SECONDS", 15.0)
    if not math.isfinite(value) or value <= 0.0:
        logger.warning(
            "Invalid VALIDATION_PREFETCH_TIMEOUT_SECONDS=%r; using default 15.0",
            value,
        )
        return 15.0
    return value


def get_validation_prefetch_drain_wait_seconds() -> float:
    """Max seconds to await already-in-flight prefetch lookups at validator dispatch.

    Controlled by VALIDATION_PREFETCH_DRAIN_WAIT_SECONDS (default 2.0).
    Non-finite or negative values fall back to default.
    """
    value = _get_env_float_with_fallback("VALIDATION_PREFETCH_DRAIN_WAIT_SECONDS", 2.0)
    if not math.isfinite(value) or value < 0.0:
        logger.warning(
            "Invalid VALIDATION_PREFETCH_DRAIN_WAIT_SECONDS=%r; using default 2.0",
            value,
        )
        return 2.0
    return value


def get_validation_prefetch_search_limit() -> int:
    """Result cap for gene and controlled-vocabulary prefetch queries (VALIDATION_PREFETCH_SEARCH_LIMIT).

    Allele and ontology searches omit limit so their own env-configured tool
    defaults apply. Minimum 1, default 20.
    """
    return max(1, _get_env_int_with_fallback("VALIDATION_PREFETCH_SEARCH_LIMIT", 20))


def get_agr_vocabulary_subset_scan_limit() -> int:
    """Pre-filter DB scan limit when controlled-vocabulary subset constraints apply.

    Controlled by AGR_VOCABULARY_SUBSET_SCAN_LIMIT (minimum 1, default 500).
    """
    return max(1, _get_env_int_with_fallback("AGR_VOCABULARY_SUBSET_SCAN_LIMIT", 500))


_VALIDATION_FAST_PATH_MODES = frozenset({"off", "shadow", "enforce"})


def _get_env_probability(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a probability in [0.0, 1.0], got {raw!r}") from exc
    if not math.isfinite(value) or not (0.0 <= value <= 1.0):
        raise ValueError(f"{name} must be a probability in [0.0, 1.0], got {raw!r}")
    return value


def get_validation_fast_path_mode() -> str:
    """Rollout mode for the Gemini Decision 2 validation fast-path (VALIDATION_FAST_PATH_MODE).

    Valid values: ``off``, ``shadow``, ``enforce``. Default ``enforce``.
    Raises ``ValueError`` on any invalid value so misconfiguration fails fast.
    """
    raw = os.getenv("VALIDATION_FAST_PATH_MODE")
    if raw is None or not raw.strip():
        return "enforce"
    mode = raw.strip().lower()
    if mode not in _VALIDATION_FAST_PATH_MODES:
        raise ValueError(
            "VALIDATION_FAST_PATH_MODE must be one of off, shadow, enforce; "
            f"got {raw!r}"
        )
    return mode


def get_validation_fast_path_on_demand_prefetch_enabled() -> bool:
    """Whether unseeded eligible requests run synchronous read-only prefetch before fast-path screening.

    Controlled by VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED. Default true.
    """
    return _get_env_bool("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", True)


def get_validation_fast_path_dual_order_enabled() -> bool:
    """Whether to evaluate forward and reversed candidate/question orders for order-invariance.

    Controlled by VALIDATION_FAST_PATH_DUAL_ORDER_ENABLED. Default true.
    """
    return _get_env_bool("VALIDATION_FAST_PATH_DUAL_ORDER_ENABLED", True)


def get_validation_fast_path_max_candidates() -> int:
    """Maximum candidate records eligible for validation fast-path screening.

    Controlled by VALIDATION_FAST_PATH_MAX_CANDIDATES (minimum 1, default 25).
    """
    return max(1, _get_env_int_with_fallback("VALIDATION_FAST_PATH_MAX_CANDIDATES", 25))


def get_validation_fast_path_min_winner_match() -> float:
    """Minimum worst-order match probability required for fast-path acceptance.

    Controlled by VALIDATION_FAST_PATH_MIN_WINNER_MATCH (default 0.90).
    """
    return _get_env_probability("VALIDATION_FAST_PATH_MIN_WINNER_MATCH", 0.90)


def get_validation_fast_path_min_runner_up_margin() -> float:
    """Minimum gap between winner match and best runner-up match for multi-candidate acceptance.

    Controlled by VALIDATION_FAST_PATH_MIN_RUNNER_UP_MARGIN (default 0.40).
    """
    return _get_env_probability("VALIDATION_FAST_PATH_MIN_RUNNER_UP_MARGIN", 0.40)


def get_validation_fast_path_max_runner_up_match() -> float:
    """Maximum allowed runner-up match probability for multi-candidate fast-path acceptance.

    Controlled by VALIDATION_FAST_PATH_MAX_RUNNER_UP_MATCH (default 0.30).
    """
    return _get_env_probability("VALIDATION_FAST_PATH_MAX_RUNNER_UP_MATCH", 0.30)


def get_validation_fast_path_min_winner_choice() -> float:
    """Minimum worst-order winner-choice probability required for fast-path acceptance.

    Controlled by VALIDATION_FAST_PATH_MIN_WINNER_CHOICE (default 0.85).
    """
    return _get_env_probability("VALIDATION_FAST_PATH_MIN_WINNER_CHOICE", 0.85)


def get_validation_fast_path_max_risk() -> float:
    """Maximum allowed conflict or risk predicate probability for fast-path acceptance.

    Controlled by VALIDATION_FAST_PATH_MAX_RISK (default 0.10).
    """
    return _get_env_probability("VALIDATION_FAST_PATH_MAX_RISK", 0.10)


def get_validation_fast_path_min_corroboration() -> float:
    """Minimum worst-order corroboration probability when required by the package rubric.

    Controlled by VALIDATION_FAST_PATH_MIN_CORROBORATION (default 0.85).
    """
    return _get_env_probability("VALIDATION_FAST_PATH_MIN_CORROBORATION", 0.85)


def get_validation_fast_path_min_reason_choice() -> float:
    """Minimum worst-order probability for the selected standard reason choice.

    Controlled by VALIDATION_FAST_PATH_MIN_REASON_CHOICE (default 0.60).
    """
    return _get_env_probability("VALIDATION_FAST_PATH_MIN_REASON_CHOICE", 0.60)


def get_validation_fast_path_timeout_seconds() -> float:
    """Per-request HTTP timeout in seconds for validation fast-path Decisions calls.

    Controlled by VALIDATION_FAST_PATH_TIMEOUT_SECONDS (default 10.0).
    Non-finite or non-positive values fall back to default.
    """
    value = _get_env_float_with_fallback("VALIDATION_FAST_PATH_TIMEOUT_SECONDS", 10.0)
    if not math.isfinite(value) or value <= 0.0:
        logger.warning(
            "Invalid VALIDATION_FAST_PATH_TIMEOUT_SECONDS=%r; using default 10.0",
            value,
        )
        return 10.0
    return value


def get_validation_fast_path_max_retries() -> int:
    """Maximum transient HTTP retries per validation fast-path Decisions request.

    Controlled by VALIDATION_FAST_PATH_MAX_RETRIES (minimum 0, default 1).
    """
    return max(0, _get_env_int_with_fallback("VALIDATION_FAST_PATH_MAX_RETRIES", 1))


def get_validation_fast_path_max_concurrency() -> int:
    """Maximum concurrent Gemini Decisions calls across a validation fast-path run group.

    Controlled by VALIDATION_FAST_PATH_MAX_CONCURRENCY (minimum 1, default 8).
    """
    return max(1, _get_env_int_with_fallback("VALIDATION_FAST_PATH_MAX_CONCURRENCY", 8))


def get_validation_fast_path_max_input_chars() -> int:
    """Maximum serialized input envelope size in characters for one fast-path item.

    Requests exceeding this limit escalate to the full validator instead of truncating.
    Controlled by VALIDATION_FAST_PATH_MAX_INPUT_CHARS (minimum 1, default 80000).
    """
    return max(1, _get_env_int_with_fallback("VALIDATION_FAST_PATH_MAX_INPUT_CHARS", 80000))


# --- Structured finalization ---

def get_structured_finalization_max_attempts() -> int:
    """Default attempts for the structured-finalization loop (STRUCTURED_FINALIZATION_MAX_ATTEMPTS).

    Applies when a finalization config does not set ``max_attempts``. More
    attempts = more chances for a specialist to emit valid structured output at
    the cost of extra model calls. Default 6.
    """
    return max(1, _get_env_int_with_fallback("STRUCTURED_FINALIZATION_MAX_ATTEMPTS", 6))


def get_structured_finalization_hard_max_attempts() -> int:
    """Absolute ceiling on structured-finalization attempts (STRUCTURED_FINALIZATION_HARD_MAX_ATTEMPTS).

    Configured ``max_attempts`` values are clamped to this hard cap so a
    misconfiguration cannot drive unbounded retries. Default 20.
    """
    return max(1, _get_env_int_with_fallback("STRUCTURED_FINALIZATION_HARD_MAX_ATTEMPTS", 20))


def get_structured_finalization_retry_max_turns() -> int:
    """Turn budget for the simplified output-synthesis retry agent (STRUCTURED_FINALIZATION_RETRY_MAX_TURNS).

    The retry agent runs without tools/guardrails and just needs to synthesize
    output; additional turns allow shared context ingestion. Default 64.
    """
    return max(1, _get_env_int_with_fallback("STRUCTURED_FINALIZATION_RETRY_MAX_TURNS", 64))


def get_batching_nudge_threshold() -> int:
    """Consecutive same-specialist calls before the batching nudge fires (BATCHING_NUDGE_THRESHOLD).

    Lower = nudge the supervisor toward batching sooner; higher = tolerate more
    repeated single calls before reminding it. Default 3.
    """
    return max(1, _get_env_int_with_fallback("BATCHING_NUDGE_THRESHOLD", 3))


# --- Fan-out extraction (plan, then parallel writers) ---
# Coercing invalid limits silently changed writer counts and retry budgets.

def get_extraction_fanout_min_items() -> int:
    """Planned records at which a builder extraction fans out (EXTRACTION_FANOUT_MIN_ITEMS).

    0 (default) turns fan-out off: every builder extraction runs as one writer.
    A positive value makes builder agents plan first; plans with at least this
    many records are written by parallel writers, and smaller plans are staged
    by the planner itself. Production sets 15.
    """
    return _get_nonnegative_env_int("EXTRACTION_FANOUT_MIN_ITEMS", 0)


def get_extraction_fanout_items_per_writer() -> int:
    """Planned records given to each parallel writer (EXTRACTION_FANOUT_ITEMS_PER_WRITER).

    Fewer records per writer means more writers and a shorter writing phase,
    at a higher cost. Default 5.
    """
    return _get_positive_env_int("EXTRACTION_FANOUT_ITEMS_PER_WRITER", 5)


def get_extraction_fanout_max_writers() -> int:
    """Most parallel writers one extraction may start (EXTRACTION_FANOUT_MAX_WRITERS).

    Each writer opens its own model connection. Larger plans give each writer
    more records instead of starting more writers. Default 8.
    """
    return _get_positive_env_int("EXTRACTION_FANOUT_MAX_WRITERS", 8)


def get_extraction_fanout_max_plan_reminders() -> int:
    """Maximum reminders after a fan-out planner returns without a plan."""

    return _get_nonnegative_env_int("EXTRACTION_FANOUT_MAX_PLAN_REMINDERS", 1)


def get_extraction_fanout_max_finalize_corrections() -> int:
    """Maximum planner correction rounds after fan-out finalization fails."""

    return _get_nonnegative_env_int("EXTRACTION_FANOUT_MAX_FINALIZE_CORRECTIONS", 1)


def get_extraction_fanout_writer_reruns() -> int:
    """Times a failed parallel writer runs again (EXTRACTION_FANOUT_WRITER_RERUNS).

    A writer whose run raises after its model-call retries are used up, with a
    failure the curator-failure classification marks retryable, has everything
    that attempt alone staged or recorded removed and runs again from its
    assignment while the other writers keep going. A failure that is not
    retryable, a cancellation, or a writer with no re-run left fails the
    extraction. 0 turns re-runs off. Default 1.
    """
    return _get_nonnegative_env_int("EXTRACTION_FANOUT_WRITER_RERUNS", 1)


def get_extraction_fanout_writer_store_responses() -> bool:
    """Whether parallel writers keep their responses at OpenAI (EXTRACTION_FANOUT_WRITER_STORE_RESPONSES).

    False (default): each writer on a native OpenAI provider sends ``store=false``,
    so OpenAI does not keep its responses (they are not in the OpenAI dashboard and
    cannot be looked up by ID; our own traces are unaffected). True leaves the
    writer's ``store`` as inherited from the planner. The planner, the check pass
    and every other agent are unaffected either way.
    """
    return _get_env_bool("EXTRACTION_FANOUT_WRITER_STORE_RESPONSES", False)


def get_layer2_force_tool_finalization_enabled() -> bool:
    """Kill-switch for Layer-2 tool-forced structured finalization (LAYER2_FORCE_TOOL_FINALIZATION_ENABLED).

    When True (default), structured finalization uses tool_choice=required +
    ToolsToFinalOutputFunction. Set to false to fall back to the prior Layer-1
    structured-finalization loop instantly without a redeploy. Default True.
    """
    return _get_env_bool("LAYER2_FORCE_TOOL_FINALIZATION_ENABLED", True)


# --- Tool list / page / section limits ---

def get_tool_page_default_limit() -> int:
    """Default page size for bounded-list tool pagination (TOOL_PAGE_DEFAULT_LIMIT).

    The page size used when a tool call omits an explicit limit. Default 20.
    """
    return max(1, _get_env_int_with_fallback("TOOL_PAGE_DEFAULT_LIMIT", 20))


def get_tool_page_max_limit() -> int:
    """Hard ceiling on bounded-list tool page size (TOOL_PAGE_MAX_LIMIT).

    Caps how large a single page a tool may return regardless of the requested
    limit, bounding payload size. Default 50.
    """
    return max(1, _get_env_int_with_fallback("TOOL_PAGE_MAX_LIMIT", 50))


def get_supervisor_manifest_page_size() -> int:
    """Default object page size for extraction-result supervisor manifests.

    Controls how many YAML-declared manifest rows are handed to the supervisor
    or returned by inspect_results objects views when no explicit limit is
    supplied. Default 100.
    """
    return max(1, _get_env_int_with_fallback("SUPERVISOR_MANIFEST_PAGE_SIZE", 100))


def get_inspect_results_evidence_page_size() -> int:
    """Default evidence page size for inspect_results evidence views.

    Bounds how many evidence records the supervisor can fetch in one
    inspect_results(action="evidence") call when no explicit limit is supplied.
    Default 20.
    """
    return max(1, _get_env_int_with_fallback("INSPECT_RESULTS_EVIDENCE_PAGE_SIZE", 20))


def get_inspect_results_list_page_size() -> int:
    """Default result-list page size for inspect_results list views.

    Bounds how many result summaries inspect_results(action="list") returns
    when no explicit limit is supplied. Default 5.
    """
    return max(1, _get_env_int_with_fallback("INSPECT_RESULTS_LIST_PAGE_SIZE", 5))


def get_inspect_results_validation_page_size() -> int:
    """Default validation finding page size for inspect_results validation views.

    Bounds how many validation findings inspect_results(action="validation")
    returns when no explicit limit is supplied. Default 5.
    """
    return max(1, _get_env_int_with_fallback("INSPECT_RESULTS_VALIDATION_PAGE_SIZE", 5))


def get_validation_history_page_size() -> int:
    """Maximum immutable history facts per page (default 5)."""
    return max(1, _get_env_int_with_fallback("VALIDATION_HISTORY_PAGE_SIZE", 5))


def get_list_recorded_evidence_limit() -> int:
    """Default cap on records returned by list_recorded_evidence (LIST_RECORDED_EVIDENCE_LIMIT).

    Bounds how many evidence records the workspace listing tool returns when no
    explicit limit is given. Default 100.
    """
    return max(1, _get_env_int_with_fallback("LIST_RECORDED_EVIDENCE_LIMIT", 100))


# --- Supervisor context and flow results ---

def get_supervisor_text_preview_limit() -> int:
    """Char limit for short text previews in supervisor context tools (SUPERVISOR_TEXT_PREVIEW_LIMIT).

    Truncation budget for inline text previews surfaced to the supervisor.
    Default 220.
    """
    return max(1, _get_env_int_with_fallback("SUPERVISOR_TEXT_PREVIEW_LIMIT", 220))


def get_supervisor_field_text_limit() -> int:
    """Char limit for bounded field text in supervisor context tools (SUPERVISOR_FIELD_TEXT_LIMIT).

    Per-field truncation budget when compacting JSON for the supervisor.
    Default 500.
    """
    return max(1, _get_env_int_with_fallback("SUPERVISOR_FIELD_TEXT_LIMIT", 500))


def get_inspect_results_evidence_text_limit() -> int:
    """Char length of one inspect_results search snippet (INSPECT_RESULTS_EVIDENCE_TEXT_LIMIT).

    Search matches show a snippet of the matching evidence or field text marked
    ``snippet_complete=false`` when shorter than the source; the complete text
    is read with the match's ``read`` call. Default 500.
    """
    return max(1, _get_env_int_with_fallback("INSPECT_RESULTS_EVIDENCE_TEXT_LIMIT", 500))


def get_supervisor_max_list_limit() -> int:
    """Max list page size for supervisor context list tools (SUPERVISOR_MAX_LIST_LIMIT).

    Upper bound applied to list-style supervisor context tools. Default 20.
    """
    return max(1, _get_env_int_with_fallback("SUPERVISOR_MAX_LIST_LIMIT", 20))


def get_supervisor_recall_chat_history_default_limit() -> int:
    """Default page size for recall_chat_history (SUPERVISOR_RECALL_CHAT_HISTORY_DEFAULT_LIMIT).

    Bounds how many exact transcript messages recall_chat_history returns when
    no explicit limit is supplied. Default 5.
    """
    return max(
        1,
        _get_env_int_with_fallback(
            "SUPERVISOR_RECALL_CHAT_HISTORY_DEFAULT_LIMIT",
            5,
        ),
    )


def get_supervisor_inspect_chat_traces_default_limit() -> int:
    """Default page size for inspect_chat_traces (SUPERVISOR_INSPECT_CHAT_TRACES_DEFAULT_LIMIT).

    Bounds how many trace inventory rows inspect_chat_traces returns when no
    explicit limit is supplied. Default 5.
    """
    return max(
        1,
        _get_env_int_with_fallback(
            "SUPERVISOR_INSPECT_CHAT_TRACES_DEFAULT_LIMIT",
            5,
        ),
    )


def get_validation_detail_string_limit() -> int:
    """Char limit per string when materializing validation detail (VALIDATION_DETAIL_STRING_LIMIT).

    Truncates long strings stored in materialized validation findings. Default
    8000.
    """
    return max(1, _get_env_int_with_fallback("VALIDATION_DETAIL_STRING_LIMIT", 8000))


def get_validation_detail_list_limit() -> int:
    """Max list items kept when materializing validation detail (VALIDATION_DETAIL_LIST_LIMIT).

    Caps list length stored in materialized validation findings. Default 25.
    """
    return max(1, _get_env_int_with_fallback("VALIDATION_DETAIL_LIST_LIMIT", 25))


def get_validation_detail_mapping_limit() -> int:
    """Max mapping keys kept when materializing validation detail (VALIDATION_DETAIL_MAPPING_LIMIT).

    Caps dict size stored in materialized validation findings. Default 50.
    """
    return max(1, _get_env_int_with_fallback("VALIDATION_DETAIL_MAPPING_LIMIT", 50))


def get_flow_step_output_preview_chars() -> int:
    """Char limit for tool-output previews in flow steps (FLOW_STEP_OUTPUT_PREVIEW_CHARS).

    Truncation budget for flow-step tool-output previews. Default 800.
    """
    return max(1, _get_env_int_with_fallback("FLOW_STEP_OUTPUT_PREVIEW_CHARS", 800))


def get_flow_step_evidence_preview_limit() -> int:
    """Max evidence records previewed per flow step (FLOW_STEP_EVIDENCE_PREVIEW_LIMIT).

    Bounds how many evidence records a flow step preview includes. Default 10.
    """
    return max(1, _get_env_int_with_fallback("FLOW_STEP_EVIDENCE_PREVIEW_LIMIT", 10))


def get_flow_step_saved_artifact_max_candidates() -> int:
    """Max saved candidates bound from a preceding extraction step into a
    standalone validation/lookup flow step (FLOW_STEP_SAVED_ARTIFACT_MAX_CANDIDATES).

    Bounds how many saved candidate objects are serialized into ``selected_inputs``
    for one standalone validation/lookup step. Default 100.
    """
    return max(
        1,
        _get_env_int_with_fallback("FLOW_STEP_SAVED_ARTIFACT_MAX_CANDIDATES", 100),
    )


def get_flow_output_projection_preview_limit() -> int:
    """Rows previewed by flow/formatter projection tools (FLOW_OUTPUT_PROJECTION_PREVIEW_LIMIT).

    Bounds the preview row count visible formatter tools inspect. Default 5.
    """
    return max(
        1,
        _get_env_int_with_fallback("FLOW_OUTPUT_PROJECTION_PREVIEW_LIMIT", 5),
    )


def get_flow_output_branch_descriptor_prefix_chars() -> int:
    """Readable descriptor characters retained before branch identity. Default 55."""

    return max(
        1,
        _get_env_int_with_fallback("FLOW_OUTPUT_BRANCH_DESCRIPTOR_PREFIX_CHARS", 55),
    )


def get_flow_output_branch_node_suffix_chars() -> int:
    """Formatter-node characters retained in branched output filenames. Default 25."""

    return max(
        1,
        _get_env_int_with_fallback("FLOW_OUTPUT_BRANCH_NODE_SUFFIX_CHARS", 25),
    )


def get_flow_output_branch_identity_hash_chars() -> int:
    """SHA-256 characters used to distinguish output branches. Default 12."""

    return min(
        64,
        max(
            1,
            _get_env_int_with_fallback("FLOW_OUTPUT_BRANCH_IDENTITY_HASH_CHARS", 12),
        ),
    )


def get_flow_output_branch_storage_descriptor_chars() -> int:
    """Maximum branched storage descriptor length. Default 100."""

    return max(
        1,
        _get_env_int_with_fallback("FLOW_OUTPUT_BRANCH_STORAGE_DESCRIPTOR_CHARS", 100),
    )


# --- Timeouts ---

def _get_env_optional_nonnegative_float(
    key: str,
    default: Optional[float],
) -> Optional[float]:
    """Parse optional nonnegative float environment values.

    Blank, "none", "null", or values <= 0 disable the setting.
    """
    raw = os.getenv(key)
    if raw is None:
        return default

    value = raw.strip().lower()
    if not value or value in {"0", "none", "null", "off", "disabled"}:
        return None

    try:
        parsed = float(value)
    except ValueError:
        logger.warning("Invalid float value for %s: %s, using default %s", key, raw, default)
        return default
    if parsed <= 0:
        return None
    return parsed


def get_openai_responses_websocket_ping_interval_seconds() -> Optional[float]:
    """WebSocket ping interval for OpenAI Responses transport.

    OPENAI_RESPONSES_WEBSOCKET_PING_INTERVAL_SECONDS controls how often the
    SDK sends keepalive pings. Blank/none/0 disables pinging. Default 20.
    """
    return _get_env_optional_nonnegative_float(
        "OPENAI_RESPONSES_WEBSOCKET_PING_INTERVAL_SECONDS",
        20.0,
    )


def get_openai_responses_websocket_ping_timeout_seconds() -> Optional[float]:
    """WebSocket ping timeout for OpenAI Responses transport.

    OPENAI_RESPONSES_WEBSOCKET_PING_TIMEOUT_SECONDS controls how long the SDK
    waits for a ping response before closing the websocket. Blank/none/0
    disables heartbeat timeouts. Default disabled for long reasoning turns.
    """
    return _get_env_optional_nonnegative_float(
        "OPENAI_RESPONSES_WEBSOCKET_PING_TIMEOUT_SECONDS",
        None,
    )


def get_flow_selected_fields_direct_export() -> bool:
    """Benchmark deterministic saved-field exports without formatter model turns."""
    return _get_env_bool("FLOW_SELECTED_FIELDS_DIRECT_EXPORT", False)


def get_package_runner_worker_count() -> int:
    """Maximum persistent processes per runner across all package environments."""
    return max(1, _get_env_int_with_fallback("PACKAGE_RUNNER_WORKER_COUNT", 2))


def get_package_runner_response_max_bytes() -> int:
    """Bound stdout plus stderr retained for a persistent-worker response."""
    return max(1, _get_env_int_with_fallback("PACKAGE_RUNNER_RESPONSE_MAX_BYTES", 8_388_608))


def get_package_runner_timeout_seconds() -> float:
    """Wall-clock budget for worker acquisition and execution of one package tool call."""
    return max(1.0, _get_env_float_with_fallback("PACKAGE_RUNNER_TIMEOUT_SECONDS", 120.0))


def get_package_env_bootstrap_mode() -> str:
    """Package environment preparation mode (AGR_PACKAGE_ENV_BOOTSTRAP_MODE).

    ``prebuilt`` verifies image-baked virtual environments under
    ``AGR_PREBUILT_PACKAGE_ENVS_DIR`` against the mounted package fingerprint
    and fails loudly without running pip or accessing the network on any
    mismatch. ``dynamic`` creates or reuses virtual environments under runtime
    state for local development and tests. Default ``dynamic``.
    """
    from src.lib.packages.env_manager import (
        get_package_env_bootstrap_mode as _get_package_env_bootstrap_mode,
    )

    return _get_package_env_bootstrap_mode()


def get_prebuilt_package_envs_dir() -> Path:
    """Directory holding image-baked package environments (AGR_PREBUILT_PACKAGE_ENVS_DIR).

    Used when ``AGR_PACKAGE_ENV_BOOTSTRAP_MODE=prebuilt``. Default ``/opt/package-envs``.
    """
    from src.lib.packages.paths import (
        get_prebuilt_package_envs_dir as _get_prebuilt_package_envs_dir,
    )

    return _get_prebuilt_package_envs_dir()


def get_agent_studio_trace_tool_timeout_seconds() -> float:
    """HTTP timeout for heavy Agent Studio trace tool calls (AGENT_STUDIO_TRACE_TOOL_TIMEOUT_SECONDS).

    Wall-clock budget for the langfuse reconstruction/payloads trace tools, which
    fetch large payloads and need longer than the default endpoint timeout.
    Default 45.
    """
    return max(1.0, _get_env_float_with_fallback("AGENT_STUDIO_TRACE_TOOL_TIMEOUT_SECONDS", 45.0))


def get_agent_studio_endpoint_timeout_seconds() -> float:
    """Default HTTP timeout for Agent Studio endpoint calls (AGENT_STUDIO_ENDPOINT_TIMEOUT_SECONDS).

    Applies to trace tools that do not override it. Default 30.
    """
    return max(1.0, _get_env_float_with_fallback("AGENT_STUDIO_ENDPOINT_TIMEOUT_SECONDS", 30.0))


def get_agent_studio_openai_model() -> str:
    """Dedicated Chat model; does not change extraction or routing defaults."""
    return os.getenv("AGENT_STUDIO_OPENAI_MODEL", "gpt-6-astra").strip()


def get_agent_studio_reasoning_effort() -> str:
    """Chat reasoning, validated against the selected model by its runtime."""
    return os.getenv("AGENT_STUDIO_REASONING_EFFORT", "medium").strip().lower()


def get_agent_studio_openai_max_turns() -> int:
    """Maximum Agents SDK turns for one Agent Studio authoring response."""

    return max(1, _get_env_int_with_fallback("AGENT_STUDIO_OPENAI_MAX_TURNS", 256))


def get_agent_studio_openai_max_output_tokens() -> int:
    """Maximum output tokens requested for each Agent Studio model turn."""

    return max(
        1,
        _get_env_int_with_fallback("AGENT_STUDIO_OPENAI_MAX_OUTPUT_TOKENS", 16_384),
    )


def get_agent_studio_suggestion_max_turns() -> int:
    """Maximum Agents SDK turns for forced AI-assisted suggestion submission."""

    return max(1, _get_env_int_with_fallback("AGENT_STUDIO_SUGGESTION_MAX_TURNS", 64))


def get_agent_studio_suggestion_max_output_tokens() -> int:
    """Maximum output tokens requested for suggestion-submission model turns."""

    return max(
        1,
        _get_env_int_with_fallback("AGENT_STUDIO_SUGGESTION_MAX_OUTPUT_TOKENS", 4_096),
    )


def get_agent_studio_tool_search_max_candidates() -> int:
    """Maximum authorized tools declared to hosted Agent Studio tool search."""

    return max(
        1,
        _get_env_int_with_fallback("AGENT_STUDIO_TOOL_SEARCH_MAX_CANDIDATES", 128),
    )


def get_agent_studio_capability_catalog_max_records() -> int:
    """Maximum authorized non-callable resources compiled for one Studio request."""

    return max(
        1,
        _get_env_int_with_fallback(
            "AGENT_STUDIO_CAPABILITY_CATALOG_MAX_RECORDS",
            1_000,
        ),
    )


def get_agent_studio_chat_history_page_size() -> int:
    """Maximum sessions requested by one Agent Studio list/search call.

    Controls selected rows and database work per explicit page. Default 25.
    """
    return max(
        1,
        _get_env_int_with_fallback(
            "AGENT_STUDIO_CHAT_HISTORY_PAGE_SIZE",
            25,
        ),
    )


def get_agent_studio_chat_recall_page_size() -> int:
    """Maximum durable chat rows returned by one Agent Studio recall page.

    Controls the number of selected transcript rows per explicit page.
    Default 10.
    """
    return max(
        1,
        _get_env_int_with_fallback(
            "AGENT_STUDIO_CHAT_RECALL_PAGE_SIZE",
            10,
        ),
    )


def get_agent_studio_workshop_prompt_max_chars() -> int:
    """Max characters accepted in an Agent Workshop prompt proposal.

    This bounds both complete replacement prompts and the result of targeted
    edits before the proposal is sent to the curator approval UI. Default 40000.
    """
    return max(
        1,
        _get_env_int_with_fallback(
            "AGENT_STUDIO_WORKSHOP_PROMPT_MAX_CHARS",
            40_000,
        ),
    )


def get_agent_studio_tool_inventory_default_items() -> int:
    """Default summaries returned by one Agent Studio tool inventory page."""
    return max(1, _get_env_int_with_fallback("AGENT_STUDIO_TOOL_INVENTORY_DEFAULT_ITEMS", 20))


def get_agent_studio_tool_inventory_max_items() -> int:
    """Maximum summaries accepted by one Agent Studio tool inventory call."""
    return max(1, _get_env_int_with_fallback("AGENT_STUDIO_TOOL_INVENTORY_MAX_ITEMS", 50))


def get_agent_studio_tool_inventory_summary_max_chars() -> int:
    """Maximum description characters retained in one inventory summary."""
    return max(1, _get_env_int_with_fallback("AGENT_STUDIO_TOOL_INVENTORY_SUMMARY_MAX_CHARS", 300))


def get_agent_studio_flow_template_default_items() -> int:
    """Default compatible templates returned by one independent page."""
    return max(1, _get_env_int_with_fallback("AGENT_STUDIO_FLOW_TEMPLATE_DEFAULT_ITEMS", 5))


def get_agent_studio_flow_template_max_items() -> int:
    """Maximum compatible templates accepted by one page request."""
    return max(1, _get_env_int_with_fallback("AGENT_STUDIO_FLOW_TEMPLATE_MAX_ITEMS", 20))


def get_agent_studio_trace_review_page_size() -> int:
    """Max/default page size for exact TraceReview call listings.

    The same bound is used for summary and detail-reference pages so neither
    tool can return an unbounded number of call records. Default 10.
    """
    return max(
        1,
        _get_env_int_with_fallback(
            "AGENT_STUDIO_TRACE_REVIEW_PAGE_SIZE",
            10,
        ),
    )


def get_agent_studio_trace_review_aggregate_page_size() -> int:
    """Default/max items returned by one aggregate TraceReview page."""
    return max(
        1,
        _get_env_int_with_fallback(
            "AGENT_STUDIO_TRACE_REVIEW_AGGREGATE_PAGE_SIZE",
            5,
        ),
    )


def get_agent_studio_trace_search_default_limit() -> int:
    """Default number of TraceReview search matches requested per page."""
    return max(
        1,
        _get_env_int_with_fallback("AGENT_STUDIO_TRACE_SEARCH_DEFAULT_LIMIT", 25),
    )


def get_agent_studio_trace_search_max_limit() -> int:
    """Maximum number of TraceReview search matches requested per page."""
    return max(
        get_agent_studio_trace_search_default_limit(),
        _get_env_int_with_fallback("AGENT_STUDIO_TRACE_SEARCH_MAX_LIMIT", 100),
    )


def get_agent_studio_trace_search_filter_max_chars() -> int:
    """Maximum exact characters accepted in one TraceReview search filter."""
    return max(
        1,
        _get_env_int_with_fallback(
            "AGENT_STUDIO_TRACE_SEARCH_FILTER_MAX_CHARS",
            256,
        ),
    )


def get_agent_studio_service_log_default_lines() -> int:
    """Default logical log lines requested by Agent Studio."""
    return max(
        1,
        _get_env_int_with_fallback("AGENT_STUDIO_SERVICE_LOG_DEFAULT_LINES", 20),
    )


def get_agent_studio_service_log_max_lines() -> int:
    """Maximum logical log lines requested by Agent Studio."""
    return max(
        get_agent_studio_service_log_default_lines(),
        _get_env_int_with_fallback("AGENT_STUDIO_SERVICE_LOG_MAX_LINES", 100),
    )


def get_agent_studio_service_log_source_query_max_lines() -> int:
    """Maximum Loki source entries fetched to resolve one log cursor page."""
    return max(
        get_agent_studio_service_log_max_lines(),
        _get_env_int_with_fallback(
            "AGENT_STUDIO_SERVICE_LOG_SOURCE_QUERY_MAX_LINES",
            2_000,
        ),
    )


def get_agent_studio_service_log_page_max_chars() -> int:
    """Maximum JSON-encoded log content characters returned in one page."""
    return max(
        1,
        _get_env_int_with_fallback("AGENT_STUDIO_SERVICE_LOG_PAGE_MAX_CHARS", 8_000),
    )


def get_agent_studio_service_log_timeout_seconds() -> float:
    """Timeout for the internal Agent Studio service-log HTTP request."""
    return max(
        0.1,
        _get_env_float_with_fallback("AGENT_STUDIO_SERVICE_LOG_TIMEOUT_SECONDS", 15.0),
    )


def get_agent_studio_service_log_default_lookback_minutes() -> int:
    """Default Loki lookback used when Agent Studio omits ``since``."""
    return max(
        1,
        _get_env_int_with_fallback(
            "AGENT_STUDIO_SERVICE_LOG_DEFAULT_LOOKBACK_MINUTES",
            1_440,
        ),
    )


def get_agent_studio_service_log_max_lookback_minutes() -> int:
    """Maximum Loki lookback accepted from Agent Studio."""
    return max(
        get_agent_studio_service_log_default_lookback_minutes(),
        _get_env_int_with_fallback(
            "AGENT_STUDIO_SERVICE_LOG_MAX_LOOKBACK_MINUTES",
            10_080,
        ),
    )


def get_agent_studio_package_diagnostic_page_default_items() -> int:
    """Default structured items returned by one package diagnostic page."""
    return max(
        1,
        _get_env_int_with_fallback(
            "AGENT_STUDIO_PACKAGE_DIAGNOSTIC_PAGE_DEFAULT_ITEMS",
            10,
        ),
    )


def get_agent_studio_trace_review_summary_max_chars() -> int:
    """Max characters in each TraceReview call input/result summary.

    Exact content remains available through field chunks. Default 200.
    """
    return max(
        1,
        _get_env_int_with_fallback(
            "AGENT_STUDIO_TRACE_REVIEW_SUMMARY_MAX_CHARS",
            200,
        ),
    )


def get_agent_studio_package_diagnostic_page_max_items() -> int:
    """Maximum structured items requested from one package diagnostic page."""
    return max(
        1,
        _get_env_int_with_fallback(
            "AGENT_STUDIO_PACKAGE_DIAGNOSTIC_PAGE_MAX_ITEMS",
            25,
        ),
    )


def get_agent_studio_package_diagnostic_scalar_preview_max_chars() -> int:
    """Maximum inline preview characters for an oversized diagnostic scalar."""
    return max(
        1,
        _get_env_int_with_fallback(
            "AGENT_STUDIO_PACKAGE_DIAGNOSTIC_SCALAR_PREVIEW_MAX_CHARS",
            256,
        ),
    )


def get_flow_definition_max_nodes() -> int:
    """Max canonical flow nodes, including the required task-input node."""
    configured = _get_env_int_with_fallback(
        "FLOW_DEFINITION_MAX_NODES",
        FLOW_DEFINITION_MAX_NODES_DEFAULT,
    )
    if configured < 2:
        logger.warning(
            "FLOW_DEFINITION_MAX_NODES=%s is below minimum 2; using 2",
            configured,
        )
    return max(2, configured)


def get_agent_studio_flow_max_steps() -> int:
    """Max authored steps admitted by Agent Studio within canonical capacity."""
    configured_max = _get_env_int_with_fallback(
        "AGENT_STUDIO_FLOW_MAX_STEPS",
        FLOW_DEFINITION_MAX_NODES_DEFAULT - 1,
    )
    if configured_max < 1:
        logger.warning(
            "AGENT_STUDIO_FLOW_MAX_STEPS=%s is below minimum 1; using 1",
            configured_max,
        )
        configured_max = 1
    canonical_capacity = get_flow_definition_max_nodes() - 1
    if configured_max > canonical_capacity:
        logger.warning(
            "AGENT_STUDIO_FLOW_MAX_STEPS=%s exceeds the canonical authored-step "
            "capacity %s; using %s",
            configured_max,
            canonical_capacity,
            canonical_capacity,
        )
    return min(configured_max, canonical_capacity)


def get_agent_studio_flow_name_max_chars() -> int:
    """Max Agent Studio flow-name length, bounded by persistence."""
    return _get_bounded_positive_env_int(
        "AGENT_STUDIO_FLOW_NAME_MAX_CHARS",
        FLOW_NAME_MAX_CHARS,
        FLOW_NAME_MAX_CHARS,
    )


def get_agent_studio_flow_description_max_chars() -> int:
    """Max Agent Studio flow-description length, bounded by the API model."""
    return _get_bounded_positive_env_int(
        "AGENT_STUDIO_FLOW_DESCRIPTION_MAX_CHARS",
        FLOW_DESCRIPTION_MAX_CHARS,
        FLOW_DESCRIPTION_MAX_CHARS,
    )


def get_agent_studio_flow_step_goal_max_chars() -> int:
    """Max simplified step-goal length, bounded by ``FlowNodeData``."""
    return _get_bounded_positive_env_int(
        "AGENT_STUDIO_FLOW_STEP_GOAL_MAX_CHARS",
        FLOW_STEP_GOAL_MAX_CHARS,
        FLOW_STEP_GOAL_MAX_CHARS,
    )


def get_agent_studio_flow_custom_instructions_max_chars() -> int:
    """Max simplified custom-instruction length, bounded by ``FlowNodeData``."""
    return _get_bounded_positive_env_int(
        "AGENT_STUDIO_FLOW_CUSTOM_INSTRUCTIONS_MAX_CHARS",
        FLOW_CUSTOM_INSTRUCTIONS_MAX_CHARS,
        FLOW_CUSTOM_INSTRUCTIONS_MAX_CHARS,
    )


def get_agent_studio_flow_output_filename_template_max_chars() -> int:
    """Max formatter filename-template length, bounded by ``FlowNodeData``."""
    return _get_bounded_positive_env_int(
        "AGENT_STUDIO_FLOW_OUTPUT_FILENAME_TEMPLATE_MAX_CHARS",
        FLOW_OUTPUT_FILENAME_TEMPLATE_MAX_CHARS,
        FLOW_OUTPUT_FILENAME_TEMPLATE_MAX_CHARS,
    )


def get_agent_studio_recent_flow_run_window_days() -> int:
    """Lookback window for authorized saved-flow run inspection."""
    return max(1, _get_env_int_with_fallback("AGENT_STUDIO_RECENT_FLOW_RUN_WINDOW_DAYS", 7))


def get_agent_studio_flow_run_lookup_max_records() -> int:
    """Maximum saved summary records returned for one flow-run trace lookup."""
    return max(1, _get_env_int_with_fallback("AGENT_STUDIO_FLOW_RUN_LOOKUP_MAX_RECORDS", 5))


def get_agent_studio_flow_run_failure_reason_max_chars() -> int:
    """Failure-reason preview characters retained in a saved-flow run record."""
    return max(1, _get_env_int_with_fallback("AGENT_STUDIO_FLOW_RUN_FAILURE_REASON_MAX_CHARS", 2000))


def get_agent_studio_flow_inspection_page_limit() -> int:
    """Maximum entries returned by one current-flow inspection page."""

    return max(
        1,
        _get_env_int_with_fallback(
            "AGENT_STUDIO_FLOW_INSPECTION_PAGE_LIMIT",
            20,
        ),
    )


def get_agent_studio_workshop_proposal_max_operations() -> int:
    """Maximum semantic operations per Workshop proposal call."""
    return max(1, _get_env_int_with_fallback("AGENT_STUDIO_WORKSHOP_PROPOSAL_MAX_OPERATIONS", 30))


def get_agent_studio_flow_proposal_max_operations() -> int:
    """Maximum semantic operations accepted by one flow proposal tool call."""

    return max(
        1,
        _get_env_int_with_fallback(
            "AGENT_STUDIO_FLOW_PROPOSAL_MAX_OPERATIONS",
            30,
        ),
    )


def get_trace_review_export_timeout_seconds() -> float:
    """HTTP timeout for the TraceReview export call (TRACE_REVIEW_EXPORT_TIMEOUT_SECONDS).

    Wall-clock budget for fetching trace context from the TraceReview service.
    Default 30.
    """
    return max(1.0, _get_env_float_with_fallback("TRACE_REVIEW_EXPORT_TIMEOUT_SECONDS", 30.0))


def get_codebase_search_timeout_seconds() -> int:
    """Timeout for the ripgrep subprocess in Agent Studio code search (CODEBASE_SEARCH_TIMEOUT_SECONDS).

    Wall-clock budget for one read-only codebase search; on expiry the search is
    aborted. Default 30.
    """
    return max(1, _get_env_int_with_fallback("CODEBASE_SEARCH_TIMEOUT_SECONDS", 30))


def get_codebase_search_max_results() -> int:
    """Max content-search hits returned by Agent Studio code search (CODEBASE_SEARCH_MAX_RESULTS).

    Bounds content-match results. Default 100.
    """
    return max(1, _get_env_int_with_fallback("CODEBASE_SEARCH_MAX_RESULTS", 100))


def get_codebase_file_list_max_results() -> int:
    """Max file-list entries returned by Agent Studio code search (CODEBASE_FILE_LIST_MAX_RESULTS).

    Bounds file-name listing results. Default 200.
    """
    return max(1, _get_env_int_with_fallback("CODEBASE_FILE_LIST_MAX_RESULTS", 200))


# --- Feedback / transcript ---

def get_transcript_page_size() -> int:
    """Page size for paginating a captured feedback transcript (TRANSCRIPT_PAGE_SIZE).

    How many chat messages are pulled per page when snapshotting a feedback
    transcript. Default 200.
    """
    return max(1, _get_env_int_with_fallback("TRANSCRIPT_PAGE_SIZE", 200))


def get_transcript_excerpt_edge_turns() -> int:
    """Turns kept at each edge of an inline transcript excerpt (TRANSCRIPT_EXCERPT_EDGE_TURNS).

    The inline excerpt keeps this many turns from the start and end (so the inline
    cap is 2x this). Default 3.
    """
    return max(1, _get_env_int_with_fallback("TRANSCRIPT_EXCERPT_EDGE_TURNS", 3))


def get_feedback_trace_snapshot_traces() -> int:
    """Max traces captured in a feedback trace snapshot (FEEDBACK_TRACE_SNAPSHOT_TRACES).

    Bounds how many distinct traces a feedback report snapshots. Default 5.
    """
    return max(1, _get_env_int_with_fallback("FEEDBACK_TRACE_SNAPSHOT_TRACES", 5))


def get_feedback_trace_snapshot_items() -> int:
    """Max items per trace in a feedback trace snapshot (FEEDBACK_TRACE_SNAPSHOT_ITEMS).

    Bounds how many items per trace a feedback report snapshots. Default 20.
    """
    return max(1, _get_env_int_with_fallback("FEEDBACK_TRACE_SNAPSHOT_ITEMS", 20))


def get_feedback_trace_preview_chars() -> int:
    """Maximum redacted query or response characters retained per feedback trace preview."""
    return max(1, _get_env_int_with_fallback("FEEDBACK_TRACE_PREVIEW_CHARS", 500))


# --- Agent Studio domain-envelope diagnostic tools ---

def get_domain_envelope_default_limit() -> int:
    """Default page size for domain-envelope diagnostic tool listings (DOMAIN_ENVELOPE_DEFAULT_LIMIT).

    Default 10.
    """
    return max(1, _get_env_int_with_fallback("DOMAIN_ENVELOPE_DEFAULT_LIMIT", 10))


def get_domain_envelope_max_limit() -> int:
    """Max page size for domain-envelope diagnostic tool listings (DOMAIN_ENVELOPE_MAX_LIMIT).

    Caps the requested page size. Default 50.
    """
    return max(1, _get_env_int_with_fallback("DOMAIN_ENVELOPE_MAX_LIMIT", 50))


def get_domain_pack_validation_plan_default_limit() -> int:
    """Default detail page size for domain-pack validation plans.

    ``DOMAIN_PACK_VALIDATION_PLAN_DEFAULT_LIMIT`` defaults to 3 selected
    records per explicit detail page.
    """
    return max(
        1,
        _get_env_int_with_fallback(
            "DOMAIN_PACK_VALIDATION_PLAN_DEFAULT_LIMIT",
            3,
        ),
    )


def get_domain_pack_validation_plan_max_limit() -> int:
    """Maximum detail page size for domain-pack validation plans.

    ``DOMAIN_PACK_VALIDATION_PLAN_MAX_LIMIT`` defaults to 4 to keep even the
    largest installed disease-pack section pages provider-visible.
    """
    return max(
        1,
        _get_env_int_with_fallback(
            "DOMAIN_PACK_VALIDATION_PLAN_MAX_LIMIT",
            4,
        ),
    )


def get_domain_runtime_inspection_default_limit() -> int:
    """Default detail page size for domain runtime inspection tools.

    ``DOMAIN_RUNTIME_INSPECTION_DEFAULT_LIMIT`` defaults to 3 so realistic
    envelope, review-row, and readiness pages remain provider-visible.
    """
    return max(
        1,
        _get_env_int_with_fallback(
            "DOMAIN_RUNTIME_INSPECTION_DEFAULT_LIMIT",
            3,
        ),
    )


def get_domain_runtime_inspection_max_limit() -> int:
    """Maximum detail page size for domain runtime inspection tools.

    ``DOMAIN_RUNTIME_INSPECTION_MAX_LIMIT`` defaults to 4 to bound aggregate
    provider results even when individual domain records are verbose.
    """
    return max(
        1,
        _get_env_int_with_fallback(
            "DOMAIN_RUNTIME_INSPECTION_MAX_LIMIT",
            4,
        ),
    )


def get_domain_envelope_max_summary_json_chars() -> int:
    """Char cap on bounded summary JSON in domain-envelope tools (DOMAIN_ENVELOPE_MAX_SUMMARY_JSON_CHARS).

    Bounds reference-manifest key inventories. Default 4000.
    """
    return max(1, _get_env_int_with_fallback("DOMAIN_ENVELOPE_MAX_SUMMARY_JSON_CHARS", 4_000))


def get_domain_envelope_max_lookup_attempts() -> int:
    """Max lookup attempts retained per object in domain-envelope tools (DOMAIN_ENVELOPE_MAX_LOOKUP_ATTEMPTS).

    Bounds how many resolver lookup attempts are surfaced before truncation.
    Default 25.
    """
    return max(1, _get_env_int_with_fallback("DOMAIN_ENVELOPE_MAX_LOOKUP_ATTEMPTS", 25))


def get_domain_envelope_max_validator_summaries() -> int:
    """Max validator summaries retained in domain-envelope tools (DOMAIN_ENVELOPE_MAX_VALIDATOR_SUMMARIES).

    Bounds validator summaries surfaced before truncation. Default 25.
    """
    return max(1, _get_env_int_with_fallback("DOMAIN_ENVELOPE_MAX_VALIDATOR_SUMMARIES", 25))


def get_domain_envelope_max_field_paths() -> int:
    """Max field paths retained in domain-envelope tools (DOMAIN_ENVELOPE_MAX_FIELD_PATHS).

    Bounds field-path enumeration surfaced to the model. Default 150.
    """
    return max(1, _get_env_int_with_fallback("DOMAIN_ENVELOPE_MAX_FIELD_PATHS", 150))


def get_domain_reference_max_values() -> int:
    """Max distinct values per domain reference key in Agent Studio (DOMAIN_REFERENCE_MAX_VALUES).

    Caps how many values are surfaced for each domain reference key. Default 50.
    """
    return max(1, _get_env_int_with_fallback("DOMAIN_REFERENCE_MAX_VALUES", 50))


# --- Chat / session ---

def get_flow_memory_max_visible_output_chars() -> int:
    """Char cap on flow-memory visible output replayed into chat (FLOW_MEMORY_MAX_VISIBLE_OUTPUT_CHARS).

    Truncates the visible flow output kept in conversational memory. Default 2500.
    """
    return max(1, _get_env_int_with_fallback("FLOW_MEMORY_MAX_VISIBLE_OUTPUT_CHARS", 2500))


def get_title_backfill_message_limit() -> int:
    """Messages scanned when backfilling a chat title (TITLE_BACKFILL_MESSAGE_LIMIT).

    Bounds how many recent messages are read to synthesize a session title.
    Default 20.
    """
    return max(1, _get_env_int_with_fallback("TITLE_BACKFILL_MESSAGE_LIMIT", 20))


def get_chat_title_max_length() -> int:
    """Maximum generated title length in stored sessions and chat history tool results."""
    return max(1, _get_env_int_with_fallback("CHAT_TITLE_MAX_LENGTH", 80))


def get_chat_session_page_size_max() -> int:
    """Max page size for chat session listings (CHAT_SESSION_PAGE_SIZE_MAX).

    Caps the requested session-list page size. Default 100.
    """
    return max(1, _get_env_int_with_fallback("CHAT_SESSION_PAGE_SIZE_MAX", 100))


def get_chat_message_page_size_max() -> int:
    """Max page size for chat message listings (CHAT_MESSAGE_PAGE_SIZE_MAX).

    Caps the requested message-list page size. Default 200.
    """
    return max(1, _get_env_int_with_fallback("CHAT_MESSAGE_PAGE_SIZE_MAX", 200))


def get_chat_recent_message_scan_size_max() -> int:
    """Max messages scanned for a recent-window query (CHAT_RECENT_MESSAGE_SCAN_SIZE_MAX).

    Bounds the recent-message scan window for chat history queries. Default 5000.
    """
    return max(1, _get_env_int_with_fallback("CHAT_RECENT_MESSAGE_SCAN_SIZE_MAX", 5000))


def get_executable_run_event_replay_limit() -> int:
    """Replay buffer size per active executable run (EXECUTABLE_RUN_EVENT_REPLAY_LIMIT).

    Bounds in-memory event replay for observers that detach and reattach to a
    running chat, flow, or Agent Studio turn. Default 1000.
    """
    return max(1, _get_env_int_with_fallback("EXECUTABLE_RUN_EVENT_REPLAY_LIMIT", 1000))


def get_executable_run_retention_seconds() -> int:
    """Seconds to retain terminal in-memory executable runs (EXECUTABLE_RUN_RETENTION_SECONDS).

    Retention lets a route remount replay terminal events shortly after a run
    finishes while durable chat history remains the long-lived source. Default 900.
    """
    return max(1, _get_env_int_with_fallback("EXECUTABLE_RUN_RETENTION_SECONDS", 900))


def get_chat_sse_keepalive_interval_seconds() -> float:
    """Seconds between transport-only chat/flow observer SSE comments.

    The cadence keeps otherwise silent public SSE connections active without
    adding replayable executable-run events. Default 20 seconds.
    """
    return max(
        0.1,
        _get_env_float_with_fallback("CHAT_SSE_KEEPALIVE_INTERVAL_SECONDS", 20.0),
    )


def get_runtime_observability_tag_value_max_chars() -> int:
    """Char cap for runtime observability tag values (RUNTIME_OBSERVABILITY_TAG_VALUE_MAX_CHARS).

    Bounds low-cardinality Sentry tag values emitted by caught runtime exception
    reporting. Default 200.
    """
    return max(1, _get_env_int_with_fallback("RUNTIME_OBSERVABILITY_TAG_VALUE_MAX_CHARS", 200))


def get_runtime_observability_context_value_max_chars() -> int:
    """Char cap for runtime observability context values (RUNTIME_OBSERVABILITY_CONTEXT_VALUE_MAX_CHARS).

    Bounds custom Sentry context values emitted by caught runtime exception
    reporting before the global redaction hook applies. Default 500.
    """
    return max(
        1,
        _get_env_int_with_fallback("RUNTIME_OBSERVABILITY_CONTEXT_VALUE_MAX_CHARS", 500),
    )


def get_background_task_observability_value_max_chars() -> int:
    """Char cap for background-task Sentry values (BACKGROUND_TASK_OBSERVABILITY_VALUE_MAX_CHARS).

    Bounds string tag and context values emitted by background-task failure
    reporting. Default 200.
    """
    return max(
        1,
        _get_env_int_with_fallback("BACKGROUND_TASK_OBSERVABILITY_VALUE_MAX_CHARS", 200),
    )


def get_flow_list_page_size_default() -> int:
    """Default page size for flow listings (FLOW_LIST_PAGE_SIZE_DEFAULT).

    Default 50.
    """
    return max(1, _get_env_int_with_fallback("FLOW_LIST_PAGE_SIZE_DEFAULT", 50))


# --- Closed generic extraction profiles ---

def get_generic_profile_max_depth() -> int:
    """Maximum nested profile value-schema depth; raise for deeper record structures."""
    return max(1, _get_env_int_with_fallback("GENERIC_PROFILE_MAX_DEPTH", 8))


def get_generic_profile_list_page_size() -> int:
    """Profile/revision/consumer page size; tune payload size for larger catalogs."""
    return max(1, _get_env_int_with_fallback("GENERIC_PROFILE_LIST_PAGE_SIZE", 50))


def get_generic_profile_max_fields() -> int:
    """Maximum total canonical fields across a profile's nested objects."""
    return max(1, _get_env_int_with_fallback("GENERIC_PROFILE_MAX_FIELDS", 200))


def get_generic_profile_max_contract_bytes() -> int:
    """Maximum UTF-8 serialized profile contract size, including descriptions/aliases."""
    return max(1, _get_env_int_with_fallback("GENERIC_PROFILE_MAX_CONTRACT_BYTES", 262144))


def get_generic_profile_max_record_bytes() -> int:
    """Maximum UTF-8 JSON attributes size for one profile-bound record."""
    return max(1, _get_env_int_with_fallback("GENERIC_PROFILE_MAX_RECORD_BYTES", 262144))


def get_generic_profile_max_record_values() -> int:
    """Maximum visited values in one profile-bound record, including array items."""
    return max(1, _get_env_int_with_fallback("GENERIC_PROFILE_MAX_RECORD_VALUES", 10000))


def get_generic_profile_max_issues() -> int:
    """Maximum field-addressed conformance issues returned for one candidate."""
    return max(1, _get_env_int_with_fallback("GENERIC_PROFILE_MAX_ISSUES", 50))


# --- Flow output projection tooling ---

def get_flow_projection_max_text_chars() -> int:
    """Char cap on text fields in flow output projection (FLOW_PROJECTION_MAX_TEXT_CHARS).

    Truncates per-field text visible formatter/projection tools inspect. Default 180.
    """
    return max(1, _get_env_int_with_fallback("FLOW_PROJECTION_MAX_TEXT_CHARS", 180))


def get_flow_projection_max_row_chars() -> int:
    """Char cap on row previews in flow output projection (FLOW_PROJECTION_MAX_ROW_CHARS).

    Truncates per-row preview text visible formatter/projection tools inspect. Default 2000.
    """
    return max(1, _get_env_int_with_fallback("FLOW_PROJECTION_MAX_ROW_CHARS", 2_000))


def get_flow_projection_max_rows() -> int:
    """Operational ceiling on rows a flow output projection emits (FLOW_PROJECTION_MAX_ROWS).

    Safety ceiling so a runaway projection cannot build an unbounded table.
    Finalized files and chat output above it fail explicitly rather than being
    cut short; curator-requested max_rows limits are separate. Default 10000.
    """
    return max(1, _get_env_int_with_fallback("FLOW_PROJECTION_MAX_ROWS", 10_000))


def get_flow_chat_max_rows() -> int:
    """Default rows per formatter row-inspection page (FLOW_CHAT_MAX_ROWS).

    Delivered chat output is not limited by this value; application code
    renders every requested row. Default 50.
    """
    return max(1, _get_env_int_with_fallback("FLOW_CHAT_MAX_ROWS", 50))


def get_flow_projection_max_field_examples() -> int:
    """Example values shown per field to projection tools (FLOW_PROJECTION_MAX_FIELD_EXAMPLES).

    Default 3.
    """
    return max(1, _get_env_int_with_fallback("FLOW_PROJECTION_MAX_FIELD_EXAMPLES", 3))


def get_flow_projection_max_list_items() -> int:
    """List items previewed per field by projection tools (FLOW_PROJECTION_MAX_LIST_ITEMS).

    Default 5.
    """
    return max(1, _get_env_int_with_fallback("FLOW_PROJECTION_MAX_LIST_ITEMS", 5))


def get_flow_projection_max_object_items() -> int:
    """Object keys previewed per field by projection tools (FLOW_PROJECTION_MAX_OBJECT_ITEMS).

    Default 12.
    """
    return max(1, _get_env_int_with_fallback("FLOW_PROJECTION_MAX_OBJECT_ITEMS", 12))


def get_flow_projection_max_candidate_matches() -> int:
    """Max plausible validator candidate matches formatted per exported row (FLOW_PROJECTION_MAX_CANDIDATE_MATCHES).

    Bounds how many candidate matches are formatted into the exported
    ``object.candidate_matches`` column before appending a ``+N more`` summary.
    Default 10.
    """
    return max(1, _get_env_int_with_fallback("FLOW_PROJECTION_MAX_CANDIDATE_MATCHES", 10))


def get_flow_output_projection_preview_max_depth() -> int:
    """Max nested depth shown in flow output projection previews (FLOW_OUTPUT_PROJECTION_PREVIEW_MAX_DEPTH).

    Bounds nested JSON/list previews returned by deterministic flow projection
    previews. Default 4.
    """
    return max(
        1,
        _get_env_int_with_fallback("FLOW_OUTPUT_PROJECTION_PREVIEW_MAX_DEPTH", 4),
    )


def get_formatter_preview_max_depth() -> int:
    """Max nested depth shown in formatter preview values (FORMATTER_PREVIEW_MAX_DEPTH).

    Bounds nested JSON/list previews returned to formatter agents. Default 4.
    """
    return max(1, _get_env_int_with_fallback("FORMATTER_PREVIEW_MAX_DEPTH", 4))


# --- Curation / pipeline ---

def get_async_candidate_threshold() -> int:
    """Candidate count above which curation persistence runs async (ASYNC_CANDIDATE_THRESHOLD).

    Below this, candidates are persisted synchronously; at or above, the pipeline
    switches to async processing. Default 25.
    """
    return max(1, _get_env_int_with_fallback("ASYNC_CANDIDATE_THRESHOLD", 25))


def get_record_evidence_preview_chars() -> int:
    """Char truncation budget for record_evidence text previews (RECORD_EVIDENCE_PREVIEW_CHARS).

    Caps preview length in the record_evidence tool. Default 300.
    """
    return max(1, _get_env_int_with_fallback("RECORD_EVIDENCE_PREVIEW_CHARS", 300))


# --- Infrastructure clients (logs, rerank) ---

def get_loki_query_timeout_seconds() -> float:
    """HTTP timeout for Loki log queries (LOKI_QUERY_TIMEOUT_SECONDS).

    Wall-clock budget for one Loki query request. Default 10.
    """
    return max(1.0, _get_env_float_with_fallback("LOKI_QUERY_TIMEOUT_SECONDS", 10.0))


def get_loki_query_limit() -> int:
    """Default max log lines returned per Loki query (LOKI_QUERY_LIMIT).

    Default 2000.
    """
    return max(1, _get_env_int_with_fallback("LOKI_QUERY_LIMIT", 2000))


# NOTE: bedrock_reranker reads BEDROCK_RERANK_MAX_SOURCES,
# BEDROCK_RERANK_CONNECT_TIMEOUT_SECONDS, BEDROCK_RERANK_READ_TIMEOUT_SECONDS,
# BEDROCK_RERANK_MAX_ATTEMPTS and LOCAL_TRANSFORMERS_RERANK_TIMEOUT_SECONDS
# directly via os.getenv for use in the isolated package subprocess.
# gemini_reranker consumes the get_gemini_rerank_* getters above directly.
# All of these settings are documented in .env.example.


# --- Batch / queues / file sizes ---

def get_batch_stream_poll_interval_seconds() -> float:
    """Durable batch SSE reconciliation cadence."""
    return max(0.1, _get_env_float_with_fallback("BATCH_STREAM_POLL_INTERVAL_SECONDS", 1.0))


def get_batch_event_queue_maxsize() -> int:
    """Bounded size of a per-batch event queue (BATCH_EVENT_QUEUE_MAXSIZE).

    Caps in-memory event buffering to prevent unbounded memory growth when a
    consumer is slow. Default 1000.
    """
    return max(1, _get_env_int_with_fallback("BATCH_EVENT_QUEUE_MAXSIZE", 1000))


def get_file_output_max_size_bytes() -> int:
    """Max byte size of a generated file output (FILE_OUTPUT_MAX_SIZE_BYTES).

    Rejects oversized generated content before storage. Default 104857600 (100 MB).
    """
    return max(
        1,
        _get_env_int_with_fallback("FILE_OUTPUT_MAX_SIZE_BYTES", 100 * 1024 * 1024),
    )


def get_pdf_max_file_size_bytes() -> int:
    """Max byte size of an uploaded/processed PDF (PDF_MAX_FILE_SIZE_BYTES).

    Rejects oversized PDF uploads. Default 524288000 bytes (500 MiB). The
    configured value must fit the PostgreSQL ``INTEGER`` storage column used
    for persisted file sizes.
    """
    key = "PDF_MAX_FILE_SIZE_BYTES"
    raw = os.getenv(key)
    if raw is None:
        return 500 * 1024 * 1024
    if not raw.isascii() or not raw.isdigit():
        raise ValueError(f"{key} must be a positive integer byte count")

    value = int(raw)
    if value < 1:
        raise ValueError(f"{key} must be greater than zero")

    postgres_integer_max = 2_147_483_647
    if value > postgres_integer_max:
        raise ValueError(
            f"{key} must not exceed the persisted file-size capacity of "
            f"{postgres_integer_max} bytes"
        )
    return value


def get_pdf_job_error_message_max_chars() -> int:
    """Max chars retained for persisted PDF job failure context. Default 2000."""
    return max(
        1,
        _get_env_int_with_fallback("PDF_JOB_ERROR_MESSAGE_MAX_CHARS", 2000),
    )


def get_pdf_document_error_message_max_chars() -> int:
    """Max chars retained for persisted PDF document failure context.

    Default 1000.
    """
    return max(
        1,
        _get_env_int_with_fallback("PDF_DOCUMENT_ERROR_MESSAGE_MAX_CHARS", 1000),
    )


def get_pdf_extraction_queue_timeout_seconds() -> int:
    """Maximum wait before first observed PDFX processing. Default 90 minutes."""
    return max(1, _get_env_int_with_fallback("PDF_EXTRACTION_QUEUE_TIMEOUT_SECONDS", 5400))


def get_pdf_extraction_status_request_timeout_seconds() -> int:
    """Bound each status request so cancellation can be checked. Default 30."""
    return max(1, _get_env_int_with_fallback("PDF_EXTRACTION_STATUS_REQUEST_TIMEOUT_SECONDS", 30))


def get_pdf_extraction_receipt_token_max_chars() -> int:
    """Max chars retained for one content-free PDFX receipt token. Default 128."""
    return max(
        1,
        _get_env_int_with_fallback("PDF_EXTRACTION_RECEIPT_TOKEN_MAX_CHARS", 128),
    )


def get_pdf_no_job_orphan_threshold_seconds() -> int:
    """Minimum pending-document age before no-job repair. Default 86400."""
    return max(
        300,
        _get_env_int_with_fallback(
            "PDF_NO_JOB_ORPHAN_THRESHOLD_SECONDS",
            86400,
        ),
    )


def get_pdf_no_job_orphan_batch_size() -> int:
    """Maximum no-job orphan documents inspected per run. Default 100."""
    return max(
        1,
        _get_env_int_with_fallback("PDF_NO_JOB_ORPHAN_BATCH_SIZE", 100),
    )


def get_pdf_no_job_orphan_repair_timeout_seconds() -> int:
    """Database statement timeout for one orphan repair attempt. Default 30."""
    return max(
        1,
        _get_env_int_with_fallback(
            "PDF_NO_JOB_ORPHAN_REPAIR_TIMEOUT_SECONDS",
            30,
        ),
    )


def get_pdf_no_job_orphan_repair_retry_count() -> int:
    """Transient database retries for manual orphan repair. Default 2."""
    return max(
        0,
        _get_env_int_with_fallback("PDF_NO_JOB_ORPHAN_REPAIR_RETRY_COUNT", 2),
    )


def get_pdf_no_job_orphan_repair_apply() -> bool:
    """Whether manual no-job orphan repair writes by default. Default false."""
    return _get_env_bool("PDF_NO_JOB_ORPHAN_REPAIR_APPLY", False)


def get_pdf_upload_max_page_count() -> int:
    """Max page count admitted for PDF uploads (PDF_UPLOAD_MAX_PAGE_COUNT).

    Rejects oversized PDFs before durable intake side effects. Default 300.
    """
    return max(1, _get_env_int_with_fallback("PDF_UPLOAD_MAX_PAGE_COUNT", 300))


def get_evidence_page_only_degraded_ratio_threshold() -> float:
    """Ratio at/above which page-only evidence is flagged degraded (EVIDENCE_PAGE_ONLY_DEGRADED_RATIO_THRESHOLD).

    Fraction of page-only (low-precision) anchors that marks an extraction's
    evidence quality as degraded. Default 0.5.
    """
    return _get_env_float_with_fallback(
        "EVIDENCE_PAGE_ONLY_DEGRADED_RATIO_THRESHOLD", 0.5
    )


def get_pdf_stitched_context_min_chars() -> int:
    """Min chars of stitched context kept by the PDF fuzzy matcher (PDF_STITCHED_CONTEXT_MIN_CHARS).

    Lower bound on the context window the PDF viewer matcher stitches. Default 240.
    """
    return max(1, _get_env_int_with_fallback("PDF_STITCHED_CONTEXT_MIN_CHARS", 240))


def get_pdf_stitched_context_max_chars() -> int:
    """Max chars of stitched context kept by the PDF fuzzy matcher (PDF_STITCHED_CONTEXT_MAX_CHARS).

    Upper bound on the context window the PDF viewer matcher stitches. Default 1600.
    """
    return max(1, _get_env_int_with_fallback("PDF_STITCHED_CONTEXT_MAX_CHARS", 1600))


# =============================================================================
# Logging helper
# =============================================================================

def log_agent_config(agent_name: str, config: AgentConfig) -> None:
    """Log agent configuration for debugging."""
    logger.info(
        "%s config: model=%s temp=%s reasoning=%s tool_choice=%s",
        agent_name,
        config.model,
        config.temperature,
        config.reasoning,
        config.tool_choice,
    )


# =============================================================================
# ALL-1278: Bounded tool results
# =============================================================================
# Isolated package tools read these same variables directly (without importing
# backend) through agr_ai_curation_runtime.tool_result_bounds and their own
# modules; keep names and defaults aligned.


def get_evidence_list_max_limit() -> int:
    """Largest page list_recorded_evidence serves (EVIDENCE_LIST_MAX_LIMIT).

    Larger requested limits are clamped to this value and the response reports
    the requested and effective limits plus the next offset. Default 100, matching the
    historical default page (LIST_RECORDED_EVIDENCE_LIMIT).
    """
    return max(1, _get_env_int_with_fallback("EVIDENCE_LIST_MAX_LIMIT", 100))


def get_builder_list_max_limit() -> int:
    """Largest page the builder list_staged_*/find_staged_* tools serve (BUILDER_LIST_MAX_LIMIT).

    Read directly by isolated package builder tools. Larger
    requested limits are clamped with requested/effective counts and next
    offset. Default 100 (twice the
    BUILDER_LIST_DEFAULT_LIMIT default page of 50).
    """
    return max(1, _get_env_int_with_fallback("BUILDER_LIST_MAX_LIMIT", 100))


# =============================================================================
# ALL-1279: Effective model request measurement and provider field limits
# =============================================================================

def get_openai_instructions_max_chars() -> int:
    """Max characters in one OpenAI Responses ``instructions`` field (OPENAI_INSTRUCTIONS_MAX_CHARS).

    OpenAI rejects a Responses request whose ``instructions`` string is longer
    than 1,048,576 characters (HTTP 400 observed in production on Sep 22 2026).
    Requests over this limit are blocked before sending with an actionable
    ``provider_request_blocked`` failure instead of a provider rejection. The
    limit applies only to the native OpenAI provider's Responses
    ``instructions`` field; other providers and fields are measured, not
    blocked. Raise it only if OpenAI documents a higher ceiling. Default 1048576.
    """
    return max(1, _get_env_int_with_fallback("OPENAI_INSTRUCTIONS_MAX_CHARS", 1_048_576))


def get_model_request_warning_estimated_tokens() -> int:
    """Estimated model-visible tokens that trigger a request-size warning (MODEL_REQUEST_WARNING_ESTIMATED_TOKENS).

    Warning only: the request is still sent. The estimate is characters / 4 over
    instructions, input, initially visible tool definitions and output schema,
    not provider-reported usage. The default sits well above the largest normal
    curation requests seen in production (about 109k provider-reported input
    tokens on Sep 22 2026) so ordinary scientific evidence reads stay quiet.
    Default 250000.
    """
    return max(1, _get_env_int_with_fallback("MODEL_REQUEST_WARNING_ESTIMATED_TOKENS", 250_000))


def get_model_request_tool_result_warning_chars() -> int:
    """Characters in one tool result that trigger a request-size warning (MODEL_REQUEST_TOOL_RESULT_WARNING_CHARS).

    Advisory only: complete selected datasets may legitimately exceed this.
    The shared context policy handles model capacity before dispatch; this
    warning imposes no result quota. Default 200000 characters
    (about 50k estimated tokens).
    """
    return max(1, _get_env_int_with_fallback("MODEL_REQUEST_TOOL_RESULT_WARNING_CHARS", 200_000))


# =============================================================================
# ALL-1275: Application-owned flow output rendering
# =============================================================================


def get_output_tool_catalog_page_size() -> int:
    """Field-catalog entries per output-formatter inventory page (OUTPUT_TOOL_CATALOG_PAGE_SIZE).

    Upper bound on catalog entries selected per page; later entries are
    reached through the returned cursor or a
    catalog search. Default 40.
    """
    return max(1, _get_env_int_with_fallback("OUTPUT_TOOL_CATALOG_PAGE_SIZE", 40))


def get_flow_output_chat_max_chars() -> int:
    """Operational ceiling on application-rendered chat output chars (FLOW_OUTPUT_CHAT_MAX_CHARS).

    Chat tables are rendered from every requested row by application code and
    delivered to the UI and transcript once. Output above this ceiling fails
    explicitly (reported to Sentry) instead of being cut short; the saved
    results are unaffected. Curator-requested row limits are separate and
    remain valid. Default 4000000.
    """
    return max(1_000, _get_env_int_with_fallback("FLOW_OUTPUT_CHAT_MAX_CHARS", 4_000_000))


def get_flow_output_chat_max_sections() -> int:
    """Maximum independently projected sections per chat report (default 12).

    Increase FLOW_OUTPUT_CHAT_MAX_SECTIONS for larger reports. Aggregate rows
    and characters remain bounded by the existing projection/chat ceilings.
    """
    return max(1, _get_env_int_with_fallback("FLOW_OUTPUT_CHAT_MAX_SECTIONS", 12))


def get_flow_output_chat_notes_max_chars() -> int:
    """Max chars of formatter-written notes appended to a chat table (FLOW_OUTPUT_CHAT_NOTES_MAX_CHARS).

    Notes carry brief curator-requested caveats; table rows always come from
    the saved results. Longer notes are rejected, not truncated. Default 1200.
    """
    return max(1, _get_env_int_with_fallback("FLOW_OUTPUT_CHAT_NOTES_MAX_CHARS", 1_200))


# =============================================================================
# ALL-1282: Standard display of structured curation values
# =============================================================================

def get_flow_output_split_list_max_columns() -> int:
    """Operational ceiling on columns one split list field may expand into (FLOW_OUTPUT_SPLIT_LIST_MAX_COLUMNS).

    A projection column with ``split_list`` expands a list field into one
    column per item (never extra rows). When the longest list needs more
    columns than this, finalization fails explicitly instead of dropping items.
    A curator ``max_columns`` on the column can only lower it. Default 20.
    """
    return max(1, _get_env_int_with_fallback("FLOW_OUTPUT_SPLIT_LIST_MAX_COLUMNS", 20))


# =============================================================================
# ALL-1287: Supervisor result exploration pages
# =============================================================================

def get_inspect_results_object_page_size() -> int:
    """Default page size for inspect_results object pages (INSPECT_RESULTS_OBJECT_PAGE_SIZE).

    Rows returned by ``objects``, the evidence inventory and ``validator_results``
    when no explicit limit is supplied, with ``next_call`` for later pages. The supervisor starts
    from the counts-only ``summary`` and filters, so a small default keeps
    browsing cheap. Default 20.
    """
    return max(1, _get_env_int_with_fallback("INSPECT_RESULTS_OBJECT_PAGE_SIZE", 20))


def get_inspect_results_object_max_page_size() -> int:
    """Largest requested inspect_results object page (INSPECT_RESULTS_OBJECT_MAX_PAGE_SIZE).

    Larger requested limits are clamped and reported in the page's ``limit``
    block. Selected records are complete. Default 100.
    """
    return max(1, _get_env_int_with_fallback("INSPECT_RESULTS_OBJECT_MAX_PAGE_SIZE", 100))


# =============================================================================
# ALL-1292: Agent Studio on-demand reference guide
# =============================================================================


# =============================================================================
# ALL-1280: Hosted tool search surface
# =============================================================================

def get_tool_surface_namespace_max_functions() -> int:
    """Max function tools one agent may place in one hosted-search namespace (TOOL_SURFACE_NAMESPACE_MAX_FUNCTIONS).

    OpenAI tool-search guidance keeps each namespace under ten functions so the
    namespace description stays specific. Startup validation and the tool
    surface compiler fail explicitly above this; tools are never dropped or
    moved to another namespace. Default 10.
    """
    return max(1, _get_env_int_with_fallback("TOOL_SURFACE_NAMESPACE_MAX_FUNCTIONS", 10))


def get_auth_provider_timeout_seconds() -> float:
    """Shared authentication limit (AUTH_PROVIDER_TIMEOUT_SECONDS); default 10 seconds."""
    return max(1, _get_env_float_with_fallback("AUTH_PROVIDER_TIMEOUT_SECONDS", 10))


def get_auth_jwks_timeout_seconds() -> float:
    """Shared authentication limit (AUTH_JWKS_TIMEOUT_SECONDS); default 30 seconds."""
    return max(1, _get_env_float_with_fallback("AUTH_JWKS_TIMEOUT_SECONDS", 30))


def get_auth_jwks_cache_ttl_seconds() -> int:
    """Shared authentication limit (AUTH_JWKS_CACHE_TTL_SECONDS); default 300 seconds."""
    return max(1, _get_env_int_with_fallback("AUTH_JWKS_CACHE_TTL_SECONDS", 300))


def get_auth_oauth_cookie_max_age_seconds() -> int:
    """Shared authentication limit (AUTH_OAUTH_COOKIE_MAX_AGE_SECONDS); default 600 seconds."""
    return max(1, _get_env_int_with_fallback("AUTH_OAUTH_COOKIE_MAX_AGE_SECONDS", 600))


def get_auth_return_path_cookie_max_chars() -> int:
    """Maximum characters in the OAuth return path at login and callback."""
    return _get_positive_env_int("AUTH_RETURN_PATH_COOKIE_MAX_CHARS", 2048)


def get_auth_session_cookie_max_age_seconds() -> int:
    """Shared authentication limit (AUTH_SESSION_COOKIE_MAX_AGE_SECONDS); default 86400 seconds."""
    return max(1, _get_env_int_with_fallback("AUTH_SESSION_COOKIE_MAX_AGE_SECONDS", 86400))


def get_trace_review_langfuse_score_page_limit() -> int:
    """Canonical operational-limit getter; TraceReview mirrors it in its process.

    Kept here per the repository operational-limit contract even though the
    standalone TraceReview service cannot import backend runtime configuration.
    """
    return _get_bounded_positive_env_int("TRACE_REVIEW_LANGFUSE_SCORE_PAGE_LIMIT", 100, maximum=100)


def get_trace_review_tool_rollup_failed_limit() -> int:
    """Maximum failed/rejected tool-call entries returned inline on get_trace_summary.

    Canonical operational-limit getter; TraceReview mirrors it in its process.
    Default 25.
    """
    return max(1, _get_env_int_with_fallback("TRACE_REVIEW_TOOL_ROLLUP_FAILED_LIMIT", 25))


def get_trace_review_tool_rollup_error_snippet_max_chars() -> int:
    """Maximum characters retained per error_snippet in tool_calls_rollup.

    Canonical operational-limit getter; TraceReview mirrors it in its process.
    Default 200.
    """
    return max(
        1,
        _get_env_int_with_fallback("TRACE_REVIEW_TOOL_ROLLUP_ERROR_SNIPPET_MAX_CHARS", 200),
    )


def get_trace_review_tool_rollup_group_limit() -> int:
    """Maximum counts_by_tool and counts_by_agent_and_tool groups returned inline in tool_calls_rollup.

    Canonical operational-limit getter; TraceReview mirrors it in its process.
    Default 50.
    """
    return max(1, _get_env_int_with_fallback("TRACE_REVIEW_TOOL_ROLLUP_GROUP_LIMIT", 50))


def get_trace_review_single_flight_wait_timeout_seconds() -> float:
    """Maximum seconds a concurrent TraceReview request waits for an in-flight trace fetch/analysis.

    Canonical operational-limit getter; TraceReview mirrors it in its process.
    Default 60.
    """
    return max(
        0.1,
        _get_env_float_with_fallback("TRACE_REVIEW_SINGLE_FLIGHT_WAIT_TIMEOUT_SECONDS", 60.0),
    )


# Durable history and the separate model input view (ALL-1395 / ALL-1396).
def get_agent_history_enabled() -> bool:
    return _get_env_bool("AGENT_HISTORY_ENABLED", True)


def get_agent_history_search_max_results() -> int:
    return max(1, _get_env_int_with_fallback("AGENT_HISTORY_SEARCH_MAX_RESULTS", 20))


def get_agent_context_compaction_enabled() -> bool:
    return _get_env_bool("AGENT_CONTEXT_COMPACTION_ENABLED", True)


def get_agent_context_compaction_token_threshold() -> int:
    """Provider-token trigger, not a request size limit or a local estimate."""
    return max(1, _get_env_int_with_fallback("AGENT_CONTEXT_COMPACTION_TOKEN_THRESHOLD", 250000))


def get_agent_context_capacity_headroom_tokens() -> int:
    """Tokens kept free below a model's input capacity (AGENT_CONTEXT_CAPACITY_HEADROOM_TOKENS).

    Every capacity fit check (request acceptance, standalone compaction input and
    pending-context pages) compares against capacity minus this headroom. On
    2026-11-20 the provider refused a request counted at exactly the 922,000-token
    limit. Default 20000 (about 2 % of 922,000); 0 restores the former behaviour of
    filling to the exact limit. Must be a non-negative integer below the model's
    input capacity, which the capacity request checks per model.
    """
    raw = os.getenv("AGENT_CONTEXT_CAPACITY_HEADROOM_TOKENS", "").strip()
    if not raw:
        return 20000
    try:
        value = int(raw)
    except ValueError:
        raise ValueError("AGENT_CONTEXT_CAPACITY_HEADROOM_TOKENS must be a non-negative integer") from None
    if value < 0:
        raise ValueError("AGENT_CONTEXT_CAPACITY_HEADROOM_TOKENS must be a non-negative integer")
    return value


def get_agent_model_capacity_overrides() -> dict:
    """Verified deployment capability overrides by model (AGENT_MODEL_CAPACITY_OVERRIDES_JSON).

    Defaults to the model catalog. This is actual provider capacity, never a
    tool quota or a replacement compaction trigger.
    """
    import json
    value = json.loads(os.getenv("AGENT_MODEL_CAPACITY_OVERRIDES_JSON", "").strip() or "{}")
    names = {"context_window_tokens", "max_input_tokens", "max_output_tokens"}
    if not isinstance(value, dict) or any(not isinstance(item, dict) or
            any(key not in names or type(limit) is not int or limit < 1 for key, limit in item.items())
            for item in value.values()):
        raise ValueError("AGENT_MODEL_CAPACITY_OVERRIDES_JSON must map model IDs to positive capacity values")
    from src.lib.config.models_loader import resolve_model_id

    # Looked up by the model actually requested: a key naming a replaced id applies to
    # the entry replacing it (ALL-1708).
    resolved: dict = {}
    for model_id, limits in value.items():
        current = resolve_model_id(model_id)
        if current in resolved:
            raise ValueError(
                f"AGENT_MODEL_CAPACITY_OVERRIDES_JSON names model '{current}' more than once "
                "(directly or through a model id it replaces)")
        resolved[current] = limits
    return resolved


# --- Authenticated user provisioning ---


def get_user_activity_write_interval_seconds() -> int:
    """Sample activity at most once per interval; zero writes every request."""
    return max(0, _get_env_int_with_fallback("USER_ACTIVITY_WRITE_INTERVAL_SECONDS", 300))


def get_user_tenant_cache_ttl_seconds() -> int:
    """Completed tenant success lifetime; zero disables retained successes."""
    return max(0, _get_env_int_with_fallback("USER_TENANT_CACHE_TTL_SECONDS", 300))


def get_user_tenant_cache_max_entries() -> int:
    """Bound success entries and separately bound concurrent provisioning owners."""
    return max(1, _get_env_int_with_fallback("USER_TENANT_CACHE_MAX_ENTRIES", 1024))


def get_pdf_job_recovery_interval_seconds() -> int:
    """Delay between bounded durable-job recovery passes."""
    return max(1, _get_env_int_with_fallback("PDF_JOB_RECOVERY_INTERVAL_SECONDS", 60))


def get_pdf_job_recovery_batch_size() -> int:
    """Maximum stale candidates per durable-job recovery transaction."""
    return max(1, _get_env_int_with_fallback("PDF_JOB_RECOVERY_BATCH_SIZE", 100))


def get_pdf_job_recovery_timeout_seconds() -> int:
    """Bound individual recovery SQL statements, including lock waits."""
    return max(1, _get_env_int_with_fallback("PDF_JOB_RECOVERY_TIMEOUT_SECONDS", 30))


def get_connections_health_snapshot_ttl_seconds() -> float:
    """Maximum observation age; the default outlasts the slowest service probe."""
    import math

    value = float(_get_env("CONNECTIONS_HEALTH_SNAPSHOT_TTL_SECONDS", "45"))
    if value is None or not math.isfinite(value) or value <= 0:
        raise ValueError("CONNECTIONS_HEALTH_SNAPSHOT_TTL_SECONDS must be finite and positive")
    return value


def get_validation_review_source_group_records() -> int:
    """Original records returned by one grouped source read; never a review coverage cap."""
    name = "VALIDATION_REVIEW_SOURCE_GROUP_RECORDS"
    value = _get_env_int_with_fallback(name, 12)
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def get_validation_review_model() -> str:
    """Model for supervisor review; empty keeps the supervisor's own model."""
    from src.lib.config.models_loader import resolve_model_id

    # Review records name the model actually requested (ALL-1708).
    return resolve_model_id(_get_env("VALIDATION_REVIEW_MODEL", "gpt-6.1-sol").strip())


def get_validation_review_reasoning() -> str:
    """Reasoning effort used with VALIDATION_REVIEW_MODEL."""
    return _get_env("VALIDATION_REVIEW_REASONING", "medium").strip()


def get_validation_review_quick_check_provider() -> str:
    """Decisions provider for validation-review quick checks: openai or gemini."""
    name = "VALIDATION_REVIEW_QUICK_CHECK_PROVIDER"
    value = _get_env(name, "openai").strip().lower()
    if value not in {"openai", "gemini"}:
        raise ValueError(f"{name} must be openai or gemini")
    return value


def get_validation_review_quick_check_mode() -> str:
    """Decisions quick check beside supervisor review: off, shadow, or strict_skip."""
    name = "VALIDATION_REVIEW_QUICK_CHECK_MODE"
    value = _get_env(name, "strict_skip").strip()
    if value not in {"off", "shadow", "strict_skip"}:
        raise ValueError(f"{name} must be off, shadow, or strict_skip")
    return value


def get_validation_review_quick_check_timeout_seconds() -> float:
    """Seconds one quick-check request may take before it is logged as failed."""
    import math

    name = "VALIDATION_REVIEW_QUICK_CHECK_TIMEOUT_SECONDS"
    value = float(_get_env(name, "30"))
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return value


def get_validation_review_quick_check_max_retries() -> int:
    """Provider retries for one quick-check request after a retryable failure."""
    name = "VALIDATION_REVIEW_QUICK_CHECK_MAX_RETRIES"
    value = int(_get_env(name, "2"))
    if value < 0:
        raise ValueError(f"{name} must be nonnegative")
    return value


def get_validation_review_quick_check_max_request_chars() -> int:
    """Maximum estimated serialized request size (input + questions chars) per quick-check batch."""
    name = "VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS"
    value = int(_get_env(name, "350000"))
    if value < 10000:
        raise ValueError(f"{name} must be at least 10000")
    return value


def validate_validation_review_quick_check_settings() -> None:
    """Startup check: an invalid quick-check provider, mode, timeout, retry count or request size cap fails the deploy."""
    try:
        get_validation_review_quick_check_provider()
        get_validation_review_quick_check_mode()
        get_validation_review_quick_check_timeout_seconds()
        get_validation_review_quick_check_max_retries()
        get_validation_review_quick_check_max_request_chars()
    except ValueError as error:
        raise RuntimeError(f"Invalid validation review quick-check setting: {error}") from error


def validate_validation_fast_path_settings() -> None:
    """Startup check: an invalid validation fast-path mode or probability threshold fails the deploy."""
    try:
        get_validation_fast_path_mode()
        get_validation_fast_path_min_winner_match()
        get_validation_fast_path_min_runner_up_margin()
        get_validation_fast_path_max_runner_up_match()
        get_validation_fast_path_min_winner_choice()
        get_validation_fast_path_max_risk()
        get_validation_fast_path_min_corroboration()
        get_validation_fast_path_min_reason_choice()
    except ValueError as error:
        raise RuntimeError(f"Invalid validation fast-path setting: {error}") from error


def get_validation_review_initial_corrective_continuations() -> int:
    """Consecutive no-progress nudges per invocation; never a scientific retry cap."""
    name = "VALIDATION_REVIEW_INITIAL_CORRECTIVE_CONTINUATIONS"
    value = int(_get_env(name, "1"))
    if value < 0:
        raise ValueError(f"{name} must be nonnegative")
    return value


def get_validation_review_followup_max_turns() -> int:
    """Maximum model turns per targeted follow-up extraction invocation."""
    name = "VALIDATION_REVIEW_FOLLOWUP_MAX_TURNS"
    value = int(_get_env(name, "16"))
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def get_validation_review_max_followup_rounds() -> int:
    """Maximum targeted follow-up invocations allowed per validation review round."""
    name = "VALIDATION_REVIEW_MAX_FOLLOWUP_ROUNDS"
    value = int(_get_env(name, "3"))
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def get_validation_review_max_repeated_tool_calls() -> int:
    """Maximum repeated no-progress reviewer tool calls allowed before stopping."""
    name = "VALIDATION_REVIEW_MAX_REPEATED_TOOL_CALLS"
    value = int(_get_env(name, "3"))
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def get_validation_review_limits() -> dict[str, int | None]:
    """Frozen scientific policy and optional, explicit operator review caps."""
    defaults = {
        "attempts_per_target": 2, "extraction_attempts_per_entry": 2,
        "warning_percent": 75, "critical_percent": 90,
        "instruction_chars": 8000,
        "packet_bytes": 65536, "lease_seconds": 60,
    }
    limits = {key: _get_env_int_with_fallback("VALIDATION_REVIEW_" + key.upper(), value)
              for key, value in defaults.items()}
    limits["followup_max_turns"] = get_validation_review_followup_max_turns()
    limits["max_followup_rounds"] = get_validation_review_max_followup_rounds()
    limits["max_repeated_tool_calls"] = get_validation_review_max_repeated_tool_calls()
    if any(value <= 0 for value in limits.values()):
        raise ValueError("Validation review limits must be positive")
    for key in ("reviewer_turns", "reviewer_tools", "deadline_seconds"):
        name = "VALIDATION_REVIEW_" + key.upper()
        raw = _get_env(name, "").strip()
        cap = int(raw) if raw else None
        if cap is not None and cap <= 0:
            raise ValueError(f"{name} must be empty (uncapped) or a positive integer")
        limits[key] = cap
    if not limits["warning_percent"] < limits["critical_percent"] <= 100:
        raise ValueError("Review warning percentages must be ordered and at most 100")
    return limits


def get_workspace_cv_cache_ttl_seconds() -> int:
    """Static picker list lifetime. Zero disables the cache."""
    return max(0, _get_env_int_with_fallback("WORKSPACE_CV_CACHE_TTL_SECONDS", 300))


def get_workspace_cv_query_timeout_seconds() -> int:
    """Bound connection and statement time for workspace vocabulary reads."""
    return max(1, _get_env_int_with_fallback("WORKSPACE_CV_QUERY_TIMEOUT_SECONDS", 10))


def is_workspace_typeahead_enabled() -> bool:
    """Feature kill-switch for live curator workspace typeahead search."""
    return _get_env_bool("WORKSPACE_TYPEAHEAD_ENABLED", True)


def get_workspace_typeahead_min_query_chars() -> int:
    """Minimum trimmed query length before dispatching live typeahead search."""
    return max(1, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_MIN_QUERY_CHARS", 3))


def get_workspace_typeahead_max_results() -> int:
    """Maximum candidate hits returned per live typeahead search."""
    return max(1, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_MAX_RESULTS", 15))


def get_workspace_typeahead_verify_max_results() -> int:
    """Maximum upstream records fetched during exact-ID reference verification (min 2 for ambiguity detection)."""
    return max(2, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_VERIFY_MAX_RESULTS", 2))


def get_workspace_typeahead_search_concurrency() -> int:
    """Maximum concurrent in-flight live typeahead searches per backend process."""
    return max(1, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_SEARCH_CONCURRENCY", 8))


def get_workspace_typeahead_verify_concurrency() -> int:
    """Maximum concurrent save-time exact-ID verifications per backend process."""
    return max(1, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_VERIFY_CONCURRENCY", 4))


def get_workspace_typeahead_acquire_timeout_ms() -> int:
    """Maximum wait for a typeahead concurrency slot before failing fast (milliseconds)."""
    return max(10, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_ACQUIRE_TIMEOUT_MS", 150))


def get_workspace_typeahead_connect_timeout_ms() -> int:
    """HTTP connect timeout for live typeahead search requests (milliseconds)."""
    return max(50, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_CONNECT_TIMEOUT_MS", 500))


def get_workspace_typeahead_read_timeout_ms() -> int:
    """HTTP read timeout for live typeahead search requests (milliseconds)."""
    return max(100, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_READ_TIMEOUT_MS", 1500))


def get_workspace_typeahead_token_timeout_ms() -> int:
    """HTTP read timeout for typeahead Cognito M2M token requests (milliseconds)."""
    return max(100, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_TOKEN_TIMEOUT_MS", 3000))


def get_workspace_typeahead_token_refresh_skew_seconds() -> int:
    """Seconds before expiry to proactively refresh cached typeahead Cognito M2M tokens."""
    return max(0, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_TOKEN_REFRESH_SKEW_SECONDS", 60))


def get_workspace_typeahead_db_pool_size() -> int:
    """Isolated read-only SQL pool size for save-time exact-ID verification."""
    return max(1, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_DB_POOL_SIZE", 4))


def get_workspace_typeahead_db_pool_timeout_ms() -> int:
    """Isolated read-only SQL pool checkout timeout (milliseconds)."""
    return max(50, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_DB_POOL_TIMEOUT_MS", 250))


def get_workspace_typeahead_db_statement_timeout_ms() -> int:
    """Server-side SQL statement_timeout for exact-ID verification (milliseconds)."""
    return max(100, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_DB_STATEMENT_TIMEOUT_MS", 750))


def get_workspace_typeahead_token_ttl_seconds() -> int:
    """Lifetime of stateless HMAC-signed typeahead selection tokens (seconds)."""
    return max(30, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_TOKEN_TTL_SECONDS", 600))


def get_workspace_typeahead_debounce_ms() -> int:
    """Client debounce interval for live typeahead search requests (milliseconds)."""
    return max(0, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_DEBOUNCE_MS", 300))


def get_workspace_typeahead_max_synonyms() -> int:
    """Maximum synonyms included per live typeahead option payload."""
    return max(0, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_MAX_SYNONYMS", 5))


def get_workspace_typeahead_max_query_chars() -> int:
    """Maximum characters accepted in a live typeahead search query."""
    return max(1, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_MAX_QUERY_CHARS", 256))


def get_workspace_typeahead_max_scope_choice_chars() -> int:
    """Maximum characters accepted in a live typeahead scope_choice parameter."""
    return max(1, _get_env_int_with_fallback("WORKSPACE_TYPEAHEAD_MAX_SCOPE_CHOICE_CHARS", 128))


def get_workspace_typeahead_signing_secret() -> str:
    """Optional shared HMAC secret for multi-worker stateless typeahead tokens."""
    return os.getenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", "").strip()


def get_workspace_review_worker_enabled() -> bool:
    """Whether the in-process workspace review background worker polls the database."""
    return _get_env_bool("WORKSPACE_REVIEW_WORKER_ENABLED", True)


def get_workspace_review_concurrency() -> int:
    """Concurrent durable curator operations per backend process."""
    value = _get_env_int_with_fallback("WORKSPACE_REVIEW_CONCURRENCY", 1)
    if value <= 0:
        raise ValueError("WORKSPACE_REVIEW_CONCURRENCY must be positive")
    return value


def get_stable_prompts_layout_u_enabled() -> bool:
    """Feature kill-switch for Layout U stable prompt caching (STABLE_PROMPTS_LAYOUT_U_ENABLED).

    When true (default), core agents keep ``instructions`` byte-identical across
    runs and deliver per-run context as a developer message after the leading
    user message(s) via ``MeasuredModel``. Set to false to append per-run
    context back into ``instructions`` without a redeploy.
    """
    return _get_env_bool("STABLE_PROMPTS_LAYOUT_U_ENABLED", True)
