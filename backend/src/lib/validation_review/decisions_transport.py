"""Provider transport for validation-review Decisions quick checks.

Isolates OpenAI (``gpt-6-luna``) and direct Google Gemini
(``gemini-decision-2``) request encoding, HTTP execution, retries, and response
normalization from the calibrated quick-check scoring and persistence engine.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import math
import random
import re
from typing import Any

import httpx

OPENAI_PROVIDER = "openai"
GEMINI_PROVIDER = "gemini"
SUPPORTED_PROVIDERS = frozenset({OPENAI_PROVIDER, GEMINI_PROVIDER})
PROVIDER_MODELS: Mapping[str, str] = {
    OPENAI_PROVIDER: "gpt-6-luna",
    GEMINI_PROVIDER: "gemini-decision-2",
}
OPENAI_DECISIONS_PATH = "/decisions"
GEMINI_DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"

# Transient HTTP statuses safe to retry for Gemini Decisions (408, 429, 5xx).
_RETRYABLE_STATUS_CODES = frozenset({408, 429})

# Strict allowlist of canonical upstream status/error codes safe for logs/traces.
_SAFE_PROVIDER_ERROR_CODES = frozenset({
    "INVALID_ARGUMENT",
    "INVALID_REQUEST",
    "UNAUTHENTICATED",
    "PERMISSION_DENIED",
    "NOT_FOUND",
    "RESOURCE_EXHAUSTED",
    "FAILED_PRECONDITION",
    "ABORTED",
    "OUT_OF_RANGE",
    "UNIMPLEMENTED",
    "INTERNAL",
    "UNAVAILABLE",
    "DATA_LOSS",
    "DEADLINE_EXCEEDED",
    "PAYMENT_REQUIRED",
    "CANCELLED",
    "UNKNOWN",
})


class QuickCheckUnavailable(RuntimeError):
    """The deployment has no usable credentials for the selected Decisions provider."""


class QuickCheckResponseError(RuntimeError):
    """The provider returned a body without the expected Decisions answer structure."""


class QuickCheckProviderError(RuntimeError):
    """Sanitized provider HTTP failure carrying only status, safe error code, and request sizing."""

    def __init__(
        self,
        provider: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        input_chars: int | None = None,
        question_count: int | None = None,
    ) -> None:
        super().__init__(f"{provider} Decisions API request failed")
        self.provider = provider
        self.status_code = status_code
        self.code = code
        self.input_chars = input_chars
        self.question_count = question_count


@dataclass(frozen=True)
class DecisionsCallResult:
    """Normalized Decisions provider response for one request chunk."""

    answers: list[dict[str, Any]]
    usage: dict[str, int] | None
    request_id: str | None


def resolve_quick_check_provider_model(provider: str | None = None) -> tuple[str, str]:
    """Resolve the configured quick-check provider and its fixed Decisions model."""
    if provider is None:
        from src.lib.openai_agents.config import get_validation_review_quick_check_provider

        resolved = get_validation_review_quick_check_provider()
    else:
        resolved = str(provider).strip().lower()
    model = PROVIDER_MODELS.get(resolved)
    if model is None:
        raise ValueError("VALIDATION_REVIEW_QUICK_CHECK_PROVIDER must be openai or gemini")
    return resolved, model


def actor_id_for_model(model: str) -> str:
    """Canonical persisted actor identifier for quick-check auto-accept decisions."""
    return f"validation_review.quick_check:{model}"


def _non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _optional_non_negative_int(value: Any) -> int | None:
    if value is None:
        return 0
    return _non_negative_int(value)


def _valid_probability(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        return None
    return number


class _DuplicateJsonKeyError(QuickCheckResponseError):
    """Internal marker raised when a JSON object contains duplicate keys."""


def _strict_json_object_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _DuplicateJsonKeyError("Decisions response has duplicate JSON key")
        obj[key] = value
    return obj


def _extract_unambiguous_usage_on_dup_error(raw_text: str) -> dict[str, int] | None:
    """Best-effort strict extraction of the top-level ``usage`` object when another key duplicated."""
    usage_entries: list[Any] = []
    usage_has_dup = False

    def _collect_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal usage_has_dup
        seen: set[str] = set()
        obj: dict[str, Any] = {}
        for key, value in pairs:
            if key in seen:
                if key == "usage" or key in {
                    "total_input_tokens",
                    "total_output_tokens",
                    "total_cached_tokens",
                }:
                    usage_has_dup = True
            seen.add(key)
            obj[key] = value
        return obj

    try:
        parsed = json.loads(raw_text, object_pairs_hook=_collect_hook)
    except Exception:
        return None
    if usage_has_dup or not isinstance(parsed, dict):
        return None
    usage = parsed.get("usage")
    if isinstance(usage, Mapping):
        usage_entries.append(usage)
    if len(usage_entries) != 1:
        return None
    return normalize_gemini_usage({"usage": usage_entries[0]})


def _parse_json_strict(raw_bytes: bytes) -> Any:
    try:
        raw_text = raw_bytes.decode("utf-8")
    except Exception:
        raise QuickCheckResponseError("Decisions response is not valid UTF-8") from None
    try:
        return json.loads(raw_text, object_pairs_hook=_strict_json_object_pairs_hook)
    except _DuplicateJsonKeyError:
        error = QuickCheckResponseError("Decisions response has duplicate JSON key")
        error.usage = _extract_unambiguous_usage_on_dup_error(raw_text)  # type: ignore[attr-defined]
        raise error from None
    except Exception:
        raise QuickCheckResponseError("Decisions response is not valid JSON") from None


def _extract_safe_error_code(response: httpx.Response) -> str | None:
    """Return an allowlisted canonical error code, never arbitrary upstream text."""
    try:
        body = response.json()
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    candidates: list[Any] = []
    error = body.get("error")
    if isinstance(error, dict):
        candidates.extend([error.get("status"), error.get("code")])
    candidates.append(body.get("code"))
    for value in candidates:
        if isinstance(value, str):
            normalized = value.strip().upper()
            if normalized in _SAFE_PROVIDER_ERROR_CODES:
                return normalized
    return None


def _parse_retry_after_seconds(headers: httpx.Headers) -> float | None:
    raw = headers.get("retry-after")
    if not raw:
        return None
    raw = raw.strip()
    try:
        seconds = float(raw)
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
    except ValueError:
        pass
    try:
        parsed = parsedate_to_datetime(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        delta = (parsed - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except Exception:
        return None


def _is_retryable_status(status_code: int) -> bool:
    return status_code in _RETRYABLE_STATUS_CODES or 500 <= status_code <= 599


def _retry_delay_seconds(
    attempt: int,
    *,
    initial_delay: float,
    max_delay: float,
    multiplier: float,
    jitter: bool,
    retry_after: float | None = None,
) -> float | None:
    """Return sleep duration, or None when server Retry-After exceeds allowed retry delay."""
    if retry_after is not None and retry_after > max_delay:
        return None
    base = initial_delay * (multiplier ** attempt)
    delay = min(max_delay, max(0.0, base))
    if jitter and delay > 0:
        delay *= random.uniform(0.75, 1.0)
    if retry_after is not None:
        delay = max(delay, retry_after)
    return delay


def normalize_openai_usage(payload: Mapping[str, Any]) -> dict[str, int] | None:
    """Normalize OpenAI Decisions usage, or None when omitted/malformed."""
    usage = payload.get("usage")
    if not isinstance(usage, Mapping):
        return None
    input_tokens = _non_negative_int(usage.get("input_tokens"))
    if input_tokens is None:
        return None
    output_tokens = _optional_non_negative_int(usage.get("output_tokens"))
    if output_tokens is None:
        return None
    details = usage.get("input_tokens_details")
    if not isinstance(details, Mapping):
        details = {}
    cached_tokens = _optional_non_negative_int(details.get("cached_tokens"))
    cache_write_tokens = _optional_non_negative_int(details.get("cache_write_tokens"))
    if cached_tokens is None or cache_write_tokens is None:
        return None
    return {
        "input": input_tokens,
        "cached_input": cached_tokens,
        "cache_write_input": cache_write_tokens,
        "output": output_tokens,
    }


def normalize_gemini_usage(payload: Mapping[str, Any]) -> dict[str, int] | None:
    """Normalize direct Google Gemini Decisions usage, or None when omitted/malformed.

    Requires nonnegative integer ``total_input_tokens`` and ``total_output_tokens``;
    only ``total_cached_tokens`` is optional and defaults to 0 when omitted or null.
    """
    usage = payload.get("usage")
    if not isinstance(usage, Mapping):
        return None
    input_tokens = _non_negative_int(usage.get("total_input_tokens"))
    output_tokens = _non_negative_int(usage.get("total_output_tokens"))
    if input_tokens is None or output_tokens is None:
        return None
    cached_tokens = _optional_non_negative_int(usage.get("total_cached_tokens"))
    if cached_tokens is None:
        return None
    return {
        "input": input_tokens,
        "cached_input": cached_tokens,
        "cache_write_input": 0,
        "output": output_tokens,
    }


# Google Decisions API enforces 1-64 characters matching [A-Za-z0-9_-]+ for question IDs.
_GEMINI_QUESTION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def encode_gemini_questions(questions: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Convert internal Decisions question specs to Google's keyed Decisions request map."""
    encoded: dict[str, dict[str, Any]] = {}
    for question in questions:
        name = question["name"]
        if not isinstance(name, str) or not _GEMINI_QUESTION_ID_RE.fullmatch(name):
            raise ValueError(
                f"Invalid Gemini Decisions question ID {name!r}: "
                "must be 1-64 characters matching [A-Za-z0-9_-]+"
            )
        if name in encoded:
            raise ValueError(f"Duplicate Decisions question name: {name}")
        q_type = question["type"]
        instructions = question["instructions"]
        if q_type == "predicate":
            item: dict[str, Any] = {"type": "noul", "instructions": instructions}
            criteria = question.get("criteria")
            if isinstance(criteria, Mapping):
                item["criteria"] = dict(criteria)
            encoded[name] = item
        elif q_type == "choice":
            criteria_map: dict[str, str] = {}
            for choice in question.get("choices") or ():
                choice_value = choice["value"]
                if choice_value in criteria_map:
                    raise ValueError(f"Duplicate Decisions choice value: {choice_value}")
                criteria_map[choice_value] = choice.get("description", "")
            encoded[name] = {
                "type": "choice",
                "instructions": instructions,
                "criteria": criteria_map,
            }
        else:
            raise ValueError(f"Unsupported Decisions question type for Gemini: {q_type}")
    return encoded


def normalize_gemini_answers(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Convert direct Google Decisions keyed answers to canonical answer dicts.

    Critical invariant: for ``noul`` (yes/no) answers, always read ``answer["noul"]``
    (P(yes)), never ``answer["confidence"]`` (max(p, 1 - p)).
    """
    raw_answers = payload.get("answers")
    if not isinstance(raw_answers, Mapping):
        raise QuickCheckResponseError("Gemini Decisions response has no answers map")
    normalized: list[dict[str, Any]] = []
    for name, answer in raw_answers.items():
        if not isinstance(name, str) or not isinstance(answer, Mapping):
            raise QuickCheckResponseError("Gemini Decisions answer entry is malformed")
        ans_type = answer.get("type")
        if ans_type == "refusal" or answer.get("refusal") is True:
            normalized.append({"name": name, "type": "refusal"})
            continue
        if ans_type == "noul":
            if "noul" not in answer:
                raise QuickCheckResponseError("Gemini Decisions noul answer is missing noul probability")
            normalized.append({
                "name": name,
                "type": "predicate",
                "probability": answer["noul"],
            })
            continue
        if ans_type == "choice":
            raw_probs = answer.get("probabilities")
            if not isinstance(raw_probs, Mapping):
                raise QuickCheckResponseError("Gemini Decisions choice answer has invalid probabilities map")
            normalized.append({
                "name": name,
                "type": "choice",
                "probabilities": [
                    {"value": choice_value, "probability": prob}
                    for choice_value, prob in raw_probs.items()
                ],
            })
            continue
        raise QuickCheckResponseError("Gemini Decisions answer has unsupported type")
    return normalized


def validate_chunk_answers(
    questions: Sequence[Mapping[str, Any]],
    answers: Sequence[Any],
) -> list[dict[str, Any]]:
    """Validate one chunk's answers strictly against the questions sent in that chunk.

    Prevents cross-chunk answer smuggling, duplicate names, mismatched types,
    undeclared choice values, and invalid probabilities before chunks merge.
    Missing answers for requested questions remain allowed and are reported as missing.
    """
    expected = {str(question["name"]): question for question in questions}
    seen_names: set[str] = set()
    validated: list[dict[str, Any]] = []
    for answer in answers:
        if not isinstance(answer, dict) or not isinstance(answer.get("name"), str):
            raise QuickCheckResponseError("Decisions answer has no name")
        name = answer["name"]
        if name in seen_names:
            raise QuickCheckResponseError("Decisions response has duplicate answer name")
        seen_names.add(name)
        question = expected.get(name)
        if question is None:
            raise QuickCheckResponseError("Decisions response contains unsolicited answer name")
        ans_type = answer.get("type")
        if ans_type == "refusal":
            validated.append({"name": name, "type": "refusal"})
            continue
        if question["type"] == "choice":
            if ans_type not in (None, "choice"):
                raise QuickCheckResponseError("Decisions choice answer has mismatched type")
            raw_probs = answer.get("probabilities")
            if not isinstance(raw_probs, list):
                raise QuickCheckResponseError("Decisions choice answer has invalid probabilities list")
            declared = {choice["value"] for choice in question.get("choices") or ()}
            seen_choices: set[str] = set()
            clean_probs: list[dict[str, Any]] = []
            for item in raw_probs:
                if not isinstance(item, dict) or not isinstance(item.get("value"), str):
                    raise QuickCheckResponseError("Decisions choice entry has no value")
                choice_value = item["value"]
                if choice_value in seen_choices:
                    raise QuickCheckResponseError("Decisions choice answer has duplicate choice value")
                if choice_value not in declared:
                    raise QuickCheckResponseError("Decisions choice answer has undeclared choice value")
                prob = _valid_probability(item.get("probability"))
                if prob is None:
                    raise QuickCheckResponseError("Decisions choice answer has invalid or missing probability")
                seen_choices.add(choice_value)
                clean_probs.append({"value": choice_value, "probability": prob})
            if seen_choices != declared:
                raise QuickCheckResponseError("Decisions choice answer has invalid or missing probability")
            validated.append({"name": name, "type": "choice", "probabilities": clean_probs})
        else:
            if ans_type not in (None, "predicate"):
                raise QuickCheckResponseError("Decisions predicate answer has mismatched type")
            prob = _valid_probability(answer.get("probability"))
            if prob is None:
                raise QuickCheckResponseError("Decisions predicate answer has invalid or missing probability")
            validated.append({"name": name, "type": "predicate", "probability": prob})
    return validated


class OpenAIDecisionsTransport:
    """AsyncOpenAI transport for OpenAI Decisions (``gpt-6-luna``)."""

    provider = OPENAI_PROVIDER

    def __init__(self, client: Any, *, model: str = PROVIDER_MODELS[OPENAI_PROVIDER]) -> None:
        self._client = client
        self.model = model

    async def __aenter__(self) -> OpenAIDecisionsTransport:
        await self._client.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self._client.__aexit__(exc_type, exc, tb)

    async def ask(
        self,
        *,
        input_text: str,
        questions: Sequence[Mapping[str, Any]],
        cache_key: str | None = None,
    ) -> DecisionsCallResult:
        request_body: dict[str, Any] = {
            "model": self.model,
            "input": input_text,
            "questions": list(questions),
        }
        if cache_key is not None:
            request_body["prompt_cache_key"] = cache_key
        payload = await self._client.post(
            OPENAI_DECISIONS_PATH, cast_to=object, body=request_body
        )
        if not isinstance(payload, dict):
            raise QuickCheckResponseError("Decisions response has no answers list")
        usage = normalize_openai_usage(payload)
        raw_id = payload.get("id")
        request_id = raw_id.strip() or None if isinstance(raw_id, str) else None
        raw_answers = payload.get("answers")
        if not isinstance(raw_answers, list):
            error = QuickCheckResponseError("Decisions response has no answers list")
            error.usage = usage  # type: ignore[attr-defined]
            error.request_id = request_id  # type: ignore[attr-defined]
            raise error
        try:
            answers = validate_chunk_answers(questions, raw_answers)
        except QuickCheckResponseError as error:
            error.usage = usage  # type: ignore[attr-defined]
            error.request_id = request_id  # type: ignore[attr-defined]
            raise
        return DecisionsCallResult(
            answers=answers,
            usage=usage,
            request_id=request_id,
        )


class GeminiDecisionsTransport:
    """Direct Google REST transport for Gemini Decisions (``gemini-decision-2``)."""

    provider = GEMINI_PROVIDER

    def __init__(
        self,
        http_client: httpx.AsyncClient,
        *,
        api_key: str,
        model: str = PROVIDER_MODELS[GEMINI_PROVIDER],
        max_retries: int = 2,
        initial_delay: float = 0.5,
        max_delay: float = 8.0,
        multiplier: float = 2.0,
        jitter: bool = True,
        endpoint_url: str = GEMINI_DECISIONS_URL,
    ) -> None:
        self._client = http_client
        self._api_key = api_key
        self.model = model
        self._max_retries = max_retries
        self._initial_delay = initial_delay
        self._max_delay = max_delay
        self._multiplier = multiplier
        self._jitter = jitter
        self._endpoint_url = endpoint_url

    async def __aenter__(self) -> GeminiDecisionsTransport:
        await self._client.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self._client.__aexit__(exc_type, exc, tb)

    async def ask(
        self,
        *,
        input_text: str,
        questions: Sequence[Mapping[str, Any]],
        cache_key: str | None = None,
    ) -> DecisionsCallResult:
        del cache_key  # Direct Google Decisions API does not accept OpenAI prompt_cache_key.
        input_chars = len(input_text)
        question_count = len(questions)
        request_body = {
            "model": self.model,
            "input": input_text,
            "questions": encode_gemini_questions(questions),
        }
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self._api_key,
        }
        total_attempts = self._max_retries + 1
        for attempt in range(total_attempts):
            try:
                response = await self._client.post(
                    self._endpoint_url,
                    headers=headers,
                    json=request_body,
                )
            except (httpx.TimeoutException, httpx.TransportError) as error:
                if attempt + 1 >= total_attempts:
                    raise QuickCheckProviderError(
                        self.provider,
                        code=type(error).__name__,
                        input_chars=input_chars,
                        question_count=question_count,
                    ) from None
                delay = _retry_delay_seconds(
                    attempt,
                    initial_delay=self._initial_delay,
                    max_delay=self._max_delay,
                    multiplier=self._multiplier,
                    jitter=self._jitter,
                )
                if delay is None:
                    raise QuickCheckProviderError(
                        self.provider,
                        code=type(error).__name__,
                        input_chars=input_chars,
                        question_count=question_count,
                    ) from None
                if delay > 0:
                    await asyncio.sleep(delay)
                continue

            if response.status_code == 200:
                raw_req_id = response.headers.get("x-goog-request-id")
                request_id = raw_req_id.strip() or None if isinstance(raw_req_id, str) else None
                try:
                    payload = _parse_json_strict(response.content)
                except QuickCheckResponseError as error:
                    error.request_id = request_id  # type: ignore[attr-defined]
                    raise
                if not isinstance(payload, dict):
                    raise QuickCheckResponseError("Gemini Decisions response must be a JSON object")
                usage = normalize_gemini_usage(payload)
                try:
                    normalized = normalize_gemini_answers(payload)
                    answers = validate_chunk_answers(questions, normalized)
                except QuickCheckResponseError as error:
                    error.usage = usage  # type: ignore[attr-defined]
                    error.request_id = request_id  # type: ignore[attr-defined]
                    raise
                return DecisionsCallResult(
                    answers=answers,
                    usage=usage,
                    request_id=request_id,
                )

            code = _extract_safe_error_code(response)
            if _is_retryable_status(response.status_code) and attempt + 1 < total_attempts:
                retry_after = _parse_retry_after_seconds(response.headers)
                delay = _retry_delay_seconds(
                    attempt,
                    initial_delay=self._initial_delay,
                    max_delay=self._max_delay,
                    multiplier=self._multiplier,
                    jitter=self._jitter,
                    retry_after=retry_after,
                )
                if delay is not None:
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue

            raise QuickCheckProviderError(
                self.provider,
                status_code=response.status_code,
                code=code,
                input_chars=input_chars,
                question_count=question_count,
            )

        raise QuickCheckProviderError(
            self.provider,
            code="retries_exhausted",
            input_chars=input_chars,
            question_count=question_count,
        )


def _build_openai_transport(model: str) -> OpenAIDecisionsTransport:
    from openai import AsyncOpenAI
    from src.lib.openai_agents.config import (
        get_api_key,
        get_base_url,
        get_validation_review_quick_check_max_retries,
        get_validation_review_quick_check_timeout_seconds,
    )

    api_key = get_api_key(OPENAI_PROVIDER)
    if not str(api_key or "").strip():
        raise QuickCheckUnavailable("OPENAI_API_KEY is not configured")
    kwargs: dict[str, Any] = {
        "api_key": api_key,
        "timeout": get_validation_review_quick_check_timeout_seconds(),
        "max_retries": get_validation_review_quick_check_max_retries(),
    }
    base_url = get_base_url(OPENAI_PROVIDER)
    if base_url:
        kwargs["base_url"] = base_url
    return OpenAIDecisionsTransport(AsyncOpenAI(**kwargs), model=model)


def _build_gemini_transport(model: str) -> GeminiDecisionsTransport:
    from src.lib.openai_agents.config import (
        get_api_key,
        get_model_retry_backoff,
        get_validation_review_quick_check_max_retries,
        get_validation_review_quick_check_timeout_seconds,
    )

    api_key = get_api_key(GEMINI_PROVIDER)
    if not str(api_key or "").strip():
        raise QuickCheckUnavailable("GEMINI_API_KEY is not configured")
    timeout = get_validation_review_quick_check_timeout_seconds()
    max_retries = get_validation_review_quick_check_max_retries()
    backoff = get_model_retry_backoff()
    http_client = httpx.AsyncClient(timeout=timeout)
    return GeminiDecisionsTransport(
        http_client,
        api_key=str(api_key).strip(),
        model=model,
        max_retries=max_retries,
        initial_delay=backoff.initial_delay,
        max_delay=backoff.max_delay,
        multiplier=backoff.multiplier,
        jitter=backoff.jitter,
    )


def build_decisions_transport(
    provider: str | None = None,
) -> OpenAIDecisionsTransport | GeminiDecisionsTransport:
    """Create the configured Decisions transport for one quick-check run."""
    resolved_provider, model = resolve_quick_check_provider_model(provider)
    if resolved_provider == OPENAI_PROVIDER:
        return _build_openai_transport(model)
    return _build_gemini_transport(model)
