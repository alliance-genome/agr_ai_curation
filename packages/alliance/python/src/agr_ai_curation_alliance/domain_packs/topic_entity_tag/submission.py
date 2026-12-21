"""Guarded ABC direct-submission transport adapter for topic entity tags (KANBAN-2253)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
import logging
import math
import os
import re
from typing import Any, Literal
from urllib.parse import quote, urlparse

import httpx

from agr_ai_curation_alliance.literature.corpus import (
    canonical_alliance_mods,
    in_corpus_mods_from_associations,
    parse_mod_corpus_associations,
)
from agr_ai_curation_runtime.observability import report_runtime_exception, sanitized_runtime_error
from src.lib.curation_workspace.submission_adapters.base import (
    SubmissionAuthContext,
    SubmissionPreviewConflictError,
    SubmissionReadinessResult,
    SubmissionTransportAdapter,
    SubmissionTransportResult,
    find_unconfirmed_submission_warnings,
    normalize_submission_readiness_result,
    normalize_submission_transport_result,
)
from src.schemas.curation_workspace import (
    CurationSubmissionStatus,
    SubmissionPayloadContract,
)
from src.schemas.domain_envelope import DefinitionState

from .constants import (
    TOPIC_ENTITY_TAG_ABC_BUNDLE_TYPE,
    TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
    TOPIC_ENTITY_TAG_ABC_TRANSPORT_KEY,
    TOPIC_ENTITY_TAG_ADAPTER_KEY,
)

logger = logging.getLogger(__name__)

_OutageReason = Literal[
    "timeout", "transport_error", "upstream_http_error", "invalid_json", "invalid_body",
    "missing_tag_id", "invalid_tag_id", "unexpected_success_status",
]
_ConfigurationReason = Literal["missing_base_url", "invalid_base_url", "invalid_source_ids"]

_DEFAULT_TIMEOUT_SECONDS = 20.0
_AGRKB_CURIE_RE = re.compile(r"^AGRKB:[A-Za-z0-9._-]+$")
_TAG_METADATA_SCALAR_KEYS = (
    "reference_curie",
    "topic",
    "negated",
    "note",
    "data_novelty",
    "data_context",
    "created_by",
    "updated_by",
    "date_created",
    "date_updated",
)


def _report_abc_failure(
    phase: Literal["preflight", "write"], reason: _OutageReason | _ConfigurationReason
) -> None:
    try:
        report_runtime_exception(
            sanitized_runtime_error("ABC topic entity tag submission operation failed."),
            component="topic_entity_tag",
            operation="abc_direct_submission",
            tags={"phase": phase, "failure_type": reason},
            fingerprint=("abc_direct_submission", phase, reason),
            include_request=False,
        )
    except Exception:
        logger.warning("Could not report ABC submission failure", extra={"sentry_skip_event": True})


def _valid_topic_tag_mods() -> frozenset[str]:
    return canonical_alliance_mods()


def abc_topic_tag_submission_enabled() -> bool:
    """Read ABC_TOPIC_TAG_SUBMISSION_ENABLED directly for the isolated package."""

    raw = os.getenv("ABC_TOPIC_TAG_SUBMISSION_ENABLED")
    if raw is None:
        return False
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off", ""}:
        return False
    return False


def abc_topic_tag_submission_base_url() -> str:
    """Read ABC_TOPIC_TAG_SUBMISSION_BASE_URL, falling back to ABC_LITERATURE_API_BASE_URL."""

    explicit = os.getenv("ABC_TOPIC_TAG_SUBMISSION_BASE_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    return os.getenv("ABC_LITERATURE_API_BASE_URL", "").strip().rstrip("/")


def abc_topic_tag_submission_timeout_seconds() -> float:
    """Read ABC_TOPIC_TAG_SUBMISSION_TIMEOUT_SECONDS directly for the isolated package."""

    raw = os.getenv("ABC_TOPIC_TAG_SUBMISSION_TIMEOUT_SECONDS")
    if raw is None or not raw.strip():
        return _DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(raw.strip())
    except ValueError:
        logger.warning(
            "Invalid ABC_TOPIC_TAG_SUBMISSION_TIMEOUT_SECONDS=%r; using default %s",
            raw,
            _DEFAULT_TIMEOUT_SECONDS,
        )
        return _DEFAULT_TIMEOUT_SECONDS
    if not math.isfinite(value) or value <= 0:
        logger.warning(
            "Invalid ABC_TOPIC_TAG_SUBMISSION_TIMEOUT_SECONDS=%s; using default %s",
            value,
            _DEFAULT_TIMEOUT_SECONDS,
        )
        return _DEFAULT_TIMEOUT_SECONDS
    return value


class _SourceIdConfigError(ValueError):
    """Invalid deployment configuration encountered while preparing a valid tag."""


def _topic_tag_source_ids() -> dict[str, int]:
    raw = os.getenv("ABC_TOPIC_TAG_SOURCE_IDS_JSON", "").strip()
    if not raw:
        return {}

    try:
        # Keep object pairs distinct from JSON arrays and preserve duplicate keys.
        pairs = json.loads(raw, object_pairs_hook=tuple)
    except (ValueError, RecursionError) as exc:
        raise _SourceIdConfigError("expected a valid JSON object mapping MODs to positive integers.") from exc
    if not isinstance(pairs, tuple):
        raise _SourceIdConfigError("expected a JSON object mapping MODs to positive integers.")

    source_ids: dict[str, int] = {}
    valid_mods = _valid_topic_tag_mods()
    for key, source_id in pairs:
        mod = key.strip().upper()
        if mod not in valid_mods:
            raise _SourceIdConfigError(f"MOD keys must be one of {', '.join(sorted(valid_mods))}.")
        if mod in source_ids:
            raise _SourceIdConfigError(f"duplicate MOD key for {mod}.")
        if isinstance(source_id, bool) or not isinstance(source_id, int) or source_id <= 0:
            raise _SourceIdConfigError(f"source ID for {mod} must be a positive integer.")
        source_ids[mod] = source_id
    return source_ids


@dataclass(frozen=True)
class _CanonicalTopicTagSubmission:
    reference_curie: str
    topic: str
    mod_abbreviation: str
    negated: bool
    tag_source_id: int | None
    note: str | None = None

    def to_abc_request_body(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "reference_curie": self.reference_curie,
            "topic": self.topic,
            "mod_abbreviation": self.mod_abbreviation,
            "negated": self.negated,
        }
        if self.note is not None:
            body["note"] = self.note
        if self.tag_source_id is not None:
            body["tag_source_id"] = self.tag_source_id
        return body


@dataclass(frozen=True)
class _CorpusCheckOutcome:
    state: dict[str, Any]
    error: str | None = None
    warning: str | None = None
    failure_kind: str | None = None


@dataclass(frozen=True)
class _PreflightEvaluation:
    readiness: SubmissionReadinessResult
    base_url: str | None = None
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS
    auth_context: SubmissionAuthContext | None = None
    submission: _CanonicalTopicTagSubmission | None = None
    failure_kind: str | None = None


class TopicTagAbcSubmissionAdapter(SubmissionTransportAdapter):
    """Submit topic tags to ABC.

    ABC has no read-only receipt lookup, so reconciliation inherits the base
    adapter's unknown-outcome behavior.
    """

    supported_object_states = (DefinitionState.STABLE, DefinitionState.IN_DEVELOPMENT)

    def __init__(
        self,
        *,
        http_client_factory: Callable[[float], httpx.Client] | None = None,
    ) -> None:
        super().__init__(
            transport_key=TOPIC_ENTITY_TAG_ABC_TRANSPORT_KEY,
            supported_target_keys=(TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,),
        )
        self._http_client_factory = http_client_factory

    def _create_http_client(self, timeout_seconds: float) -> httpx.Client:
        if self._http_client_factory is not None:
            return self._http_client_factory(timeout_seconds)
        return httpx.Client(
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
        )

    def _check_readiness(
        self,
        *,
        payload: SubmissionPayloadContract,
        auth_context: SubmissionAuthContext | None = None,
    ) -> SubmissionReadinessResult:
        return self._evaluate_preflight(
            payload=payload,
            auth_context=auth_context,
        ).readiness

    def _submit(
        self,
        *,
        payload: SubmissionPayloadContract,
        idempotency_key: str,
        auth_context: SubmissionAuthContext | None = None,
        confirmed_warnings: frozenset[str] | None = None,
    ) -> SubmissionTransportResult:
        evaluation = self._evaluate_preflight(
            payload=payload,
            auth_context=auth_context,
        )
        if not evaluation.readiness.ready or evaluation.submission is None:
            errors = evaluation.readiness.validation_errors
            response_message = (
                evaluation.readiness.response_message
                or (errors[0] if errors else "Topic entity tag pre-flight checks failed.")
            )
            status_value = (
                CurationSubmissionStatus.FAILED
                if evaluation.failure_kind in {"auth_rejected", "upstream_unavailable"}
                else CurationSubmissionStatus.VALIDATION_ERRORS
            )
            return normalize_submission_transport_result(
                status=status_value,
                response_message=response_message,
                validation_errors=errors,
                warnings=evaluation.readiness.warnings,
                submission_state={
                    **dict(evaluation.readiness.submission_state),
                    "idempotency_key": idempotency_key,
                    "target_key": payload.target_key,
                    "target_transport": self.transport_key,
                    "target_status": status_value.value,
                },
                target_result_history=(
                    {
                        "status": status_value.value,
                        "target_key": payload.target_key,
                        "preflight_blocked": True,
                        "validation_error_count": len(errors),
                    },
                ),
            )

        unconfirmed_warnings = find_unconfirmed_submission_warnings(
            evaluation.readiness.warnings,
            frozenset() if confirmed_warnings is None else confirmed_warnings,
        )
        if unconfirmed_warnings:
            raise SubmissionPreviewConflictError(
                warnings=evaluation.readiness.warnings,
                unconfirmed_warnings=unconfirmed_warnings,
                submission_state={
                    **dict(evaluation.readiness.submission_state),
                    "idempotency_key": idempotency_key,
                    "target_key": payload.target_key,
                    "target_transport": self.transport_key,
                    "target_status": CurationSubmissionStatus.CONFLICT.value,
                    "unconfirmed_warnings": list(unconfirmed_warnings),
                },
                target_result_history=(
                    {
                        "status": CurationSubmissionStatus.CONFLICT.value,
                        "target_key": payload.target_key,
                        "preflight_blocked": True,
                        "unconfirmed_warning_count": len(unconfirmed_warnings),
                    },
                ),
            )

        assert evaluation.base_url is not None
        assert evaluation.auth_context is not None
        assert evaluation.auth_context.bearer_token is not None
        bearer_token = evaluation.auth_context.bearer_token
        canonical = evaluation.submission
        request_body = canonical.to_abc_request_body()
        endpoint = f"{evaluation.base_url}/topic_entity_tag/validate"
        headers = {
            "Authorization": f"Bearer {bearer_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

        try:
            with self._create_http_client(evaluation.timeout_seconds) as client:
                response = client.post(
                    endpoint,
                    headers=headers,
                    json=request_body,
                    timeout=httpx.Timeout(evaluation.timeout_seconds),
                    follow_redirects=False,
                )
        except httpx.TimeoutException:
            # Never retain transport exceptions that hold request headers.
            return _pending_uncertain_result(
                payload=payload,
                transport_key=self.transport_key,
                idempotency_key=idempotency_key,
                canonical=canonical,
                message="Timed out waiting for ABC to confirm the topic entity tag submission.",
                reason="timeout",
            )
        except httpx.RequestError:
            return _pending_uncertain_result(
                payload=payload,
                transport_key=self.transport_key,
                idempotency_key=idempotency_key,
                canonical=canonical,
                message="Could not reach ABC to confirm the topic entity tag submission.",
                reason="transport_error",
            )

        return self._map_validate_response(
            response=response,
            payload=payload,
            idempotency_key=idempotency_key,
            canonical=canonical,
            secret_token=bearer_token,
            warnings=evaluation.readiness.warnings,
        )

    def _evaluate_preflight(
        self,
        *,
        payload: SubmissionPayloadContract,
        auth_context: SubmissionAuthContext | None,
    ) -> _PreflightEvaluation:
        if not abc_topic_tag_submission_enabled():
            message = (
                "Direct submission of topic entity tags to ABC is disabled in this "
                "environment."
            )
            return _PreflightEvaluation(
                readiness=normalize_submission_readiness_result(
                    ready=False,
                    validation_errors=(message,),
                    response_message=message,
                    submission_state={
                        "preflight_ready": False,
                        "submission_enabled": False,
                    },
                ),
            )

        local_errors: list[str] = []
        config_failure: _ConfigurationReason | None = None
        configured_url = abc_topic_tag_submission_base_url()
        base_url = _validated_base_url(configured_url)
        if base_url is None:
            config_failure = "invalid_base_url" if configured_url else "missing_base_url"
            local_errors.append(
                "ABC submission base URL is not configured "
                "(set ABC_TOPIC_TAG_SUBMISSION_BASE_URL or ABC_LITERATURE_API_BASE_URL)."
            )

        bearer_token = (
            auth_context.bearer_token
            if auth_context is not None and auth_context.has_bearer_token
            else None
        )
        if bearer_token is None:
            local_errors.append(
                "Your Alliance sign-in session is required to submit to ABC. "
                "Please sign in again and retry."
            )

        try:
            canonical, payload_errors = _extract_canonical_submission(payload)
        except _SourceIdConfigError as exc:
            canonical = None
            local_errors.append(f"Invalid ABC_TOPIC_TAG_SOURCE_IDS_JSON: {exc}")
            if config_failure is None:
                config_failure = "invalid_source_ids"
        else:
            local_errors.extend(payload_errors)

        if config_failure is not None:
            _report_abc_failure("preflight", config_failure)

        authorized_groups = (
            frozenset(auth_context.authorized_group_ids)
            if auth_context is not None
            else frozenset()
        )
        if canonical is not None and canonical.mod_abbreviation not in authorized_groups:
            local_errors.append(
                f"You are not authorized to submit {canonical.mod_abbreviation} topic "
                "entity tags with your current Alliance group membership."
            )

        if local_errors or base_url is None or bearer_token is None or canonical is None:
            return _PreflightEvaluation(
                readiness=normalize_submission_readiness_result(
                    ready=False,
                    validation_errors=local_errors,
                    response_message=local_errors[0] if local_errors else None,
                    submission_state={
                        "preflight_ready": False,
                        "submission_enabled": True,
                        "reference_curie": (
                            canonical.reference_curie
                            if canonical is not None
                            else _raw_reference_curie(payload)
                        ),
                    },
                ),
            )

        timeout_seconds = abc_topic_tag_submission_timeout_seconds()
        corpus_outcome = self._check_abc_corpus_membership(
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            bearer_token=bearer_token,
            reference_curie=canonical.reference_curie,
            mod_abbreviation=canonical.mod_abbreviation,
        )
        if corpus_outcome.error is not None:
            return _PreflightEvaluation(
                readiness=normalize_submission_readiness_result(
                    ready=False,
                    validation_errors=(corpus_outcome.error,),
                    response_message=corpus_outcome.error,
                    submission_state={
                        "preflight_ready": False,
                        "submission_enabled": True,
                        "reference_curie": canonical.reference_curie,
                        "topic": canonical.topic,
                        "mod_abbreviation": canonical.mod_abbreviation,
                        **corpus_outcome.state,
                    },
                ),
                failure_kind=corpus_outcome.failure_kind,
            )

        warnings = (corpus_outcome.warning,) if corpus_outcome.warning is not None else ()
        return _PreflightEvaluation(
            readiness=normalize_submission_readiness_result(
                ready=True,
                warnings=warnings,
                response_message=(
                    f"Ready to submit topic tag {canonical.topic} "
                    f"({canonical.mod_abbreviation}) for {canonical.reference_curie} to ABC."
                ),
                submission_state={
                    "preflight_ready": True,
                    "submission_enabled": True,
                    "reference_curie": canonical.reference_curie,
                    "topic": canonical.topic,
                    "mod_abbreviation": canonical.mod_abbreviation,
                    **corpus_outcome.state,
                },
            ),
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            auth_context=auth_context,
            submission=canonical,
        )

    def _check_abc_corpus_membership(
        self,
        *,
        base_url: str,
        timeout_seconds: float,
        bearer_token: str,
        reference_curie: str,
        mod_abbreviation: str,
    ) -> _CorpusCheckOutcome:
        encoded_curie = quote(reference_curie, safe=":")
        endpoint = f"{base_url}/reference/{encoded_curie}"
        headers = {
            "Authorization": f"Bearer {bearer_token}",
            "Accept": "application/json",
        }
        try:
            with self._create_http_client(timeout_seconds) as client:
                response = client.get(
                    endpoint,
                    headers=headers,
                    timeout=httpx.Timeout(timeout_seconds),
                    follow_redirects=False,
                )
        except httpx.TimeoutException:
            _report_abc_failure("preflight", "timeout")
            return _CorpusCheckOutcome(
                error=(
                    f"Timed out checking ABC corpus membership for {reference_curie}. "
                    "Please try again."
                ),
                state={"in_corpus": None, "corpus_check_status": "timeout"},
                failure_kind="upstream_unavailable",
            )
        except httpx.RequestError:
            _report_abc_failure("preflight", "transport_error")
            return _CorpusCheckOutcome(
                error=(
                    f"Could not reach ABC to verify corpus membership for "
                    f"{reference_curie}. Please try again."
                ),
                state={"in_corpus": None, "corpus_check_status": "transport_error"},
                failure_kind="upstream_unavailable",
            )

        if response.status_code == 404:
            return _CorpusCheckOutcome(
                error=f"Reference {reference_curie} was not found in ABC.",
                state={"in_corpus": False, "corpus_check_status": "not_found"},
                failure_kind="not_found",
            )
        if response.status_code in {401, 403}:
            return _CorpusCheckOutcome(
                error="ABC rejected your Alliance login session; please sign in again.",
                state={"in_corpus": None, "corpus_check_status": "auth_rejected"},
                failure_kind="auth_rejected",
            )
        if response.status_code != 200:
            if not response.is_client_error or response.status_code in {408, 429}:
                _report_abc_failure("preflight", "upstream_http_error")
            return _CorpusCheckOutcome(
                error=(
                    f"Could not verify ABC corpus membership for {reference_curie} "
                    f"(HTTP {response.status_code}). Please try again."
                ),
                state={
                    "in_corpus": None,
                    "corpus_check_status": "http_error",
                    "http_status": response.status_code,
                },
                failure_kind="upstream_unavailable",
            )

        try:
            body = response.json()
        except ValueError:
            _report_abc_failure("preflight", "invalid_json")
            return _CorpusCheckOutcome(
                error=(
                    f"ABC returned an unreadable response while checking corpus "
                    f"membership for {reference_curie}."
                ),
                state={"in_corpus": None, "corpus_check_status": "invalid_json"},
                failure_kind="upstream_unavailable",
            )

        if not isinstance(body, Mapping):
            _report_abc_failure("preflight", "invalid_body")
            return _CorpusCheckOutcome(
                error=(
                    f"ABC returned an unexpected response while checking corpus "
                    f"membership for {reference_curie}."
                ),
                state={"in_corpus": None, "corpus_check_status": "invalid_body"},
                failure_kind="upstream_unavailable",
            )

        associations = parse_mod_corpus_associations(body)
        if associations is None:
            _report_abc_failure("preflight", "invalid_body")
            return _CorpusCheckOutcome(
                error=(
                    f"ABC returned an unexpected corpus response for {reference_curie}. "
                    "Please try again."
                ),
                state={"in_corpus": None, "corpus_check_status": "invalid_body"},
                failure_kind="upstream_unavailable",
            )

        target_mod = mod_abbreviation.strip().upper()
        if associations.get(target_mod) is True:
            return _CorpusCheckOutcome(state={"in_corpus": True})

        in_corpus_mods = in_corpus_mods_from_associations(associations)
        currently_in_suffix = (
            f" (currently in: {', '.join(in_corpus_mods)})" if in_corpus_mods else ""
        )
        base_state: dict[str, Any] = {
            "in_corpus": False,
            "corpus_member_mods": list(in_corpus_mods),
        }

        if associations.get(target_mod) is False:
            return _CorpusCheckOutcome(
                warning=(
                    f"This paper is marked outside the {mod_abbreviation} corpus in ABC"
                    f"{currently_in_suffix}. Submitting this topic tag will move it "
                    f"into the {mod_abbreviation} corpus in ABC."
                ),
                state={**base_state, "corpus_check_status": "outside_corpus"},
            )
        if target_mod in associations:
            return _CorpusCheckOutcome(
                warning=(
                    f"This paper is not yet confirmed in the {mod_abbreviation} corpus "
                    f"in ABC{currently_in_suffix}. Submitting this topic tag will add "
                    f"it to the {mod_abbreviation} corpus in ABC."
                ),
                state={**base_state, "corpus_check_status": "unconfirmed_corpus"},
            )
        return _CorpusCheckOutcome(
            warning=(
                f"This paper is not yet in the {mod_abbreviation} corpus in ABC"
                f"{currently_in_suffix}. Submitting this topic tag will add it to "
                f"the {mod_abbreviation} corpus in ABC."
            ),
            state={**base_state, "corpus_check_status": "not_in_corpus"},
        )

    def _map_validate_response(
        self,
        *,
        response: httpx.Response,
        payload: SubmissionPayloadContract,
        idempotency_key: str,
        canonical: _CanonicalTopicTagSubmission,
        secret_token: str,
        warnings: tuple[str, ...] = (),
    ) -> SubmissionTransportResult:
        status_code = response.status_code

        if status_code in {200, 201}:
            try:
                body = response.json()
            except ValueError:
                return _pending_uncertain_result(
                    payload=payload,
                    transport_key=self.transport_key,
                    idempotency_key=idempotency_key,
                    canonical=canonical,
                    message="ABC returned an unreadable success response.",
                    reason="invalid_json",
                    http_status=status_code,
                )

            if not isinstance(body, Mapping):
                return _pending_uncertain_result(
                    payload=payload,
                    transport_key=self.transport_key,
                    idempotency_key=idempotency_key,
                    canonical=canonical,
                    message="ABC returned an unexpected success payload.",
                    reason="invalid_body",
                    http_status=status_code,
                )

            raw_tag = body.get("tag")
            tag_data = raw_tag if isinstance(raw_tag, Mapping) else {}
            tag_id = body.get("topic_entity_tag_id")
            if tag_id is None:
                tag_id = tag_data.get("topic_entity_tag_id")
            # Objects, arrays and floats stringify to nonblank text without proving a receipt.
            if not (
                (isinstance(tag_id, int) and not isinstance(tag_id, bool))
                or (isinstance(tag_id, str) and tag_id.strip())
            ):
                return _pending_uncertain_result(
                    payload=payload,
                    transport_key=self.transport_key,
                    idempotency_key=idempotency_key,
                    canonical=canonical,
                    message=(
                        "ABC response did not include topic_entity_tag_id."
                        if tag_id is None
                        else "ABC returned an invalid topic_entity_tag_id."
                    ),
                    reason="missing_tag_id" if tag_id is None else "invalid_tag_id",
                    http_status=status_code,
                )

            raw_outcome = str(body.get("outcome") or "").strip().lower()
            outcome = raw_outcome or "submitted"
            deleted_tag_ids = _sanitize_deleted_tag_ids(body.get("deleted_tag_ids"))
            submission_state = _build_accepted_submission_state(
                idempotency_key=idempotency_key,
                target_key=payload.target_key,
                transport_key=self.transport_key,
                canonical=canonical,
                tag_id=tag_id,
                outcome=outcome,
                replaced=bool(body.get("replaced", False)),
                deleted_tag_ids=deleted_tag_ids,
                tag_data=tag_data,
            )
            return normalize_submission_transport_result(
                status=CurationSubmissionStatus.ACCEPTED,
                external_reference=str(tag_id).strip(),
                response_message=_accepted_response_message(outcome=outcome, tag_id=tag_id),
                warnings=warnings,
                submission_state=submission_state,
                target_result_history=(
                    {
                        "status": CurationSubmissionStatus.ACCEPTED.value,
                        "target_key": payload.target_key,
                        "outcome": outcome,
                        "topic_entity_tag_id": tag_id,
                        "reference_curie": canonical.reference_curie,
                        "topic": canonical.topic,
                        "mod_abbreviation": canonical.mod_abbreviation,
                    },
                ),
            )

        if response.is_success:
            return _pending_uncertain_result(
                payload=payload,
                transport_key=self.transport_key,
                idempotency_key=idempotency_key,
                canonical=canonical,
                message=f"ABC acknowledged the write with an unexpected HTTP {status_code} response.",
                reason="unexpected_success_status",
                http_status=status_code,
            )

        if status_code == 401:
            message = "ABC rejected your Alliance login session. Please sign in again and retry."
            return normalize_submission_transport_result(
                status=CurationSubmissionStatus.FAILED,
                response_message=message,
                submission_state={
                    "idempotency_key": idempotency_key,
                    "target_key": payload.target_key,
                    "target_transport": self.transport_key,
                    "target_status": CurationSubmissionStatus.FAILED.value,
                    "http_status": status_code,
                    "reference_curie": canonical.reference_curie,
                    "topic": canonical.topic,
                    "mod_abbreviation": canonical.mod_abbreviation,
                },
                target_result_history=(
                    {
                        "status": CurationSubmissionStatus.FAILED.value,
                        "target_key": payload.target_key,
                        "http_status": status_code,
                    },
                ),
            )

        detail = _extract_abc_error_detail(
            response,
            secret_token=secret_token,
            fallback=f"ABC rejected the topic entity tag submission (HTTP {status_code}).",
        )

        if status_code in {400, 403, 404, 422}:
            return normalize_submission_transport_result(
                status=CurationSubmissionStatus.VALIDATION_ERRORS,
                response_message=detail,
                validation_errors=(detail,),
                submission_state={
                    "idempotency_key": idempotency_key,
                    "target_key": payload.target_key,
                    "target_transport": self.transport_key,
                    "target_status": CurationSubmissionStatus.VALIDATION_ERRORS.value,
                    "http_status": status_code,
                    "reference_curie": canonical.reference_curie,
                    "topic": canonical.topic,
                    "mod_abbreviation": canonical.mod_abbreviation,
                },
                target_result_history=(
                    {
                        "status": CurationSubmissionStatus.VALIDATION_ERRORS.value,
                        "target_key": payload.target_key,
                        "http_status": status_code,
                    },
                ),
            )

        if status_code == 409:
            return normalize_submission_transport_result(
                status=CurationSubmissionStatus.CONFLICT,
                response_message=detail,
                validation_errors=(detail,),
                submission_state={
                    "idempotency_key": idempotency_key,
                    "target_key": payload.target_key,
                    "target_transport": self.transport_key,
                    "target_status": CurationSubmissionStatus.CONFLICT.value,
                    "http_status": status_code,
                    "reference_curie": canonical.reference_curie,
                    "topic": canonical.topic,
                    "mod_abbreviation": canonical.mod_abbreviation,
                },
                target_result_history=(
                    {
                        "status": CurationSubmissionStatus.CONFLICT.value,
                        "target_key": payload.target_key,
                        "http_status": status_code,
                    },
                ),
            )

        if status_code >= 500 or status_code in {408, 429} or 300 <= status_code < 400:
            return _pending_uncertain_result(
                payload=payload,
                transport_key=self.transport_key,
                idempotency_key=idempotency_key,
                canonical=canonical,
                message=f"ABC returned HTTP {status_code} while submitting the topic entity tag.",
                reason="upstream_http_error",
                http_status=status_code,
            )

        return normalize_submission_transport_result(
            status=CurationSubmissionStatus.FAILED,
            response_message=detail,
            submission_state={
                "idempotency_key": idempotency_key,
                "target_key": payload.target_key,
                "target_transport": self.transport_key,
                "target_status": CurationSubmissionStatus.FAILED.value,
                "http_status": status_code,
                "reference_curie": canonical.reference_curie,
                "topic": canonical.topic,
                "mod_abbreviation": canonical.mod_abbreviation,
            },
            target_result_history=(
                {
                    "status": CurationSubmissionStatus.FAILED.value,
                    "target_key": payload.target_key,
                    "http_status": status_code,
                },
            ),
        )


def _validated_base_url(raw_url: str) -> str | None:
    if not raw_url:
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in raw_url):
        return None
    # Even an empty query or fragment would absorb the appended endpoint path.
    if "?" in raw_url or "#" in raw_url:
        return None
    try:
        parsed = urlparse(raw_url)
        # urllib validates port syntax and range only on access.
        _ = parsed.port
        # HTTPX also validates IPv4 addresses and internationalized hostnames.
        httpx.URL(raw_url)
    except (ValueError, httpx.InvalidURL):
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.params:
        return None
    return raw_url.rstrip("/")


def _raw_reference_curie(payload: SubmissionPayloadContract) -> str | None:
    payload_json = payload.payload_json if isinstance(payload.payload_json, Mapping) else {}
    raw = payload_json.get("reference_curie")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _extract_canonical_submission(
    payload: SubmissionPayloadContract,
) -> tuple[_CanonicalTopicTagSubmission | None, list[str]]:
    errors: list[str] = []
    if payload.adapter_key != TOPIC_ENTITY_TAG_ADAPTER_KEY:
        errors.append(
            f"Payload adapter_key must be {TOPIC_ENTITY_TAG_ADAPTER_KEY}; "
            f"found {payload.adapter_key}."
        )
    if payload.target_key != TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY:
        errors.append(
            f"Payload target_key must be {TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY}; "
            f"found {payload.target_key}."
        )

    payload_json = payload.payload_json if isinstance(payload.payload_json, Mapping) else {}
    if payload_json.get("bundle_type") != TOPIC_ENTITY_TAG_ABC_BUNDLE_TYPE:
        errors.append(
            f"Payload bundle_type must be {TOPIC_ENTITY_TAG_ABC_BUNDLE_TYPE}."
        )

    raw_reference = payload_json.get("reference_curie")
    reference_curie: str | None = None
    if not isinstance(raw_reference, str) or not raw_reference.strip():
        errors.append(
            "This paper must be linked to an ABC reference (AGRKB:...) before "
            "submitting a topic tag."
        )
    else:
        candidate_curie = raw_reference.strip()
        if not _AGRKB_CURIE_RE.match(candidate_curie):
            errors.append(
                "This paper's linked reference must be a valid ABC AGRKB: CURIE "
                "before submitting a topic tag."
            )
        else:
            reference_curie = candidate_curie

    raw_tags = payload_json.get("tags")
    if not isinstance(raw_tags, list) or not raw_tags:
        errors.append("No accepted topic entity tag is ready for submission.")
        return None, errors
    if len(raw_tags) > 1:
        errors.append("Only one topic entity tag can be submitted to ABC per request.")
        return None, errors

    raw_tag = raw_tags[0]
    if not isinstance(raw_tag, Mapping):
        errors.append("Topic entity tag payload must be an object.")
        return None, errors

    raw_topic = raw_tag.get("topic")
    topic = raw_topic.strip() if isinstance(raw_topic, str) and raw_topic.strip() else None
    if topic is None:
        errors.append("Topic entity tag is missing a valid topic CURIE.")

    raw_mod = raw_tag.get("mod_abbreviation")
    mod_abbreviation = (
        raw_mod.strip().upper()
        if isinstance(raw_mod, str) and raw_mod.strip()
        else None
    )
    if mod_abbreviation is None:
        errors.append("Topic entity tag is missing a valid MOD abbreviation.")
    elif mod_abbreviation not in _valid_topic_tag_mods():
        errors.append(
            f"Topic entity tag MOD abbreviation '{mod_abbreviation}' is not a "
            "supported Alliance data provider."
        )
        mod_abbreviation = None

    raw_negated = raw_tag.get("negated")
    if not isinstance(raw_negated, bool):
        errors.append("Topic entity tag requires a boolean negated value.")

    raw_note = raw_tag.get("note")
    note: str | None = None
    if raw_note is not None:
        if not isinstance(raw_note, str):
            errors.append("Topic entity tag note must be a string when provided.")
        else:
            stripped_note = raw_note.strip()
            if stripped_note:
                note = stripped_note

    if errors or reference_curie is None or topic is None or mod_abbreviation is None:
        return None, errors

    source_ids = _topic_tag_source_ids()
    assert isinstance(raw_negated, bool)
    return (
        _CanonicalTopicTagSubmission(
            reference_curie=reference_curie,
            topic=topic,
            mod_abbreviation=mod_abbreviation,
            negated=raw_negated,
            tag_source_id=source_ids.get(mod_abbreviation),
            note=note,
        ),
        [],
    )


def _pending_uncertain_result(
    *,
    payload: SubmissionPayloadContract,
    transport_key: str,
    idempotency_key: str,
    canonical: _CanonicalTopicTagSubmission,
    message: str,
    reason: _OutageReason,
    http_status: int | None = None,
) -> SubmissionTransportResult:
    _report_abc_failure("write", reason)
    state: dict[str, Any] = {
        "reference_curie": canonical.reference_curie,
        "topic": canonical.topic,
        "mod_abbreviation": canonical.mod_abbreviation,
        "idempotency_key": idempotency_key,
        "target_key": payload.target_key,
        "target_transport": transport_key,
        "target_status": CurationSubmissionStatus.PENDING.value,
        "reconcile_reason": reason,
    }
    history_entry: dict[str, Any] = {
        "status": CurationSubmissionStatus.PENDING.value,
        "target_key": payload.target_key,
        "reconcile_reason": reason,
    }
    if http_status is not None:
        state["http_status"] = http_status
        history_entry["http_status"] = http_status
    return normalize_submission_transport_result(
        status=CurationSubmissionStatus.PENDING,
        response_message=f"{message} Check the tag in ABC to verify the outcome.",
        submission_state=state,
        target_result_history=(history_entry,),
    )


def _accepted_response_message(*, outcome: str, tag_id: Any) -> str:
    if outcome == "created":
        return f"Created topic entity tag {tag_id} in ABC."
    if outcome == "updated":
        return f"Updated topic entity tag {tag_id} in ABC."
    if outcome == "unchanged":
        return f"Topic entity tag {tag_id} is already up to date in ABC (unchanged)."
    return f"Submitted topic entity tag {tag_id} to ABC (outcome: {outcome})."


def _sanitize_deleted_tag_ids(raw_value: Any) -> list[int | str]:
    if not isinstance(raw_value, list):
        return []
    sanitized: list[int | str] = []
    for item in raw_value:
        if isinstance(item, bool):
            continue
        if isinstance(item, (int, str)):
            sanitized.append(item)
    return sanitized


def _sanitize_tag_source(raw_value: Any) -> dict[str, Any] | None:
    if not isinstance(raw_value, Mapping):
        return None
    sanitized: dict[str, Any] = {}
    for key, value in raw_value.items():
        if not isinstance(key, str):
            continue
        if value is None or isinstance(value, (str, int, float, bool)):
            sanitized[key] = value
    return sanitized


def _build_accepted_submission_state(
    *,
    idempotency_key: str,
    target_key: str,
    transport_key: str,
    canonical: _CanonicalTopicTagSubmission,
    tag_id: Any,
    outcome: str,
    replaced: bool,
    deleted_tag_ids: list[int | str],
    tag_data: Mapping[str, Any],
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "idempotency_key": idempotency_key,
        "target_key": target_key,
        "target_transport": transport_key,
        "target_status": CurationSubmissionStatus.ACCEPTED.value,
        "outcome": outcome,
        "topic_entity_tag_id": tag_id,
        "replaced": replaced,
        "deleted_tag_ids": deleted_tag_ids,
        "reference_curie": canonical.reference_curie,
        "topic": canonical.topic,
        "mod_abbreviation": canonical.mod_abbreviation,
        "negated": canonical.negated,
        "note": canonical.note,
        "data_novelty": None,
        "data_context": None,
        "tag_source": _sanitize_tag_source(tag_data.get("tag_source")),
        "created_by": None,
        "updated_by": None,
        "date_created": None,
        "date_updated": None,
    }
    for key in _TAG_METADATA_SCALAR_KEYS:
        if key not in tag_data:
            continue
        value = tag_data[key]
        if value is None or isinstance(value, (str, int, float, bool)):
            state[key] = value
    return state


def _extract_abc_error_detail(
    response: httpx.Response,
    *,
    secret_token: str,
    fallback: str,
) -> str:
    detail_text: str | None = None
    try:
        body = response.json()
    except ValueError:
        body = None

    if isinstance(body, Mapping):
        raw_detail = body.get("detail")
        if isinstance(raw_detail, str) and raw_detail.strip():
            detail_text = raw_detail.strip()
        elif isinstance(raw_detail, list):
            parts: list[str] = []
            for item in raw_detail:
                if isinstance(item, Mapping):
                    msg = str(item.get("msg") or "").strip()
                    loc = item.get("loc")
                    if isinstance(loc, list) and loc:
                        loc_str = ".".join(str(part) for part in loc)
                        parts.append(f"{loc_str}: {msg}" if msg else loc_str)
                    elif msg:
                        parts.append(msg)
                elif isinstance(item, str) and item.strip():
                    parts.append(item.strip())
            if parts:
                detail_text = "; ".join(parts)

    if not detail_text:
        return fallback

    cleaned = " ".join(detail_text.split())
    if secret_token and secret_token in cleaned:
        cleaned = cleaned.replace(secret_token, "[REDACTED]")
    return cleaned or fallback


__all__ = [
    "TopicTagAbcSubmissionAdapter",
    "abc_topic_tag_submission_base_url",
    "abc_topic_tag_submission_enabled",
    "abc_topic_tag_submission_timeout_seconds",
]
