"""Guarded ABC direct-submission transport adapter for topic entity tags (KANBAN-2253)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cache
import logging
import math
import os
import re
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from src.lib.curation_workspace.submission_adapters.base import (
    SubmissionAuthContext,
    SubmissionReadinessResult,
    SubmissionTransportAdapter,
    SubmissionTransportResult,
    normalize_submission_readiness_result,
    normalize_submission_transport_result,
)
from src.schemas.curation_workspace import (
    CurationSubmissionStatus,
    SubmissionPayloadContract,
)
from src.schemas.domain_envelope import DefinitionState

from ..loader import get_alliance_domain_pack
from .constants import (
    TOPIC_ENTITY_TAG_ABC_BUNDLE_TYPE,
    TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
    TOPIC_ENTITY_TAG_ABC_TRANSPORT_KEY,
    TOPIC_ENTITY_TAG_ADAPTER_KEY,
    TOPIC_ENTITY_TAG_DOMAIN_PACK_ID,
)

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT_SECONDS = 20.0
_AGRKB_CURIE_RE = re.compile(r"^AGRKB:[A-Za-z0-9._-]+$")
_RECONCILE_UNCERTAIN_PREFLIGHT_KINDS = frozenset(
    {
        "disabled",
        "missing_base_url",
        "missing_token",
        "auth_rejected",
        "upstream_unavailable",
    }
)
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


@cache
def _valid_topic_tag_mods() -> frozenset[str]:
    pack = get_alliance_domain_pack(TOPIC_ENTITY_TAG_DOMAIN_PACK_ID)
    enum = next(
        item for item in pack.metadata.enum_definitions if item.enum_id == "TopicEntityTagMod"
    )
    return frozenset(item.value.strip().upper() for item in enum.values)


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


@dataclass(frozen=True)
class _CanonicalTopicTagSubmission:
    reference_curie: str
    topic: str
    mod_abbreviation: str
    negated: bool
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
        return body


@dataclass(frozen=True)
class _PreflightEvaluation:
    readiness: SubmissionReadinessResult
    base_url: str | None = None
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS
    auth_context: SubmissionAuthContext | None = None
    submission: _CanonicalTopicTagSubmission | None = None
    failure_kind: str | None = None


class TopicTagAbcSubmissionAdapter(SubmissionTransportAdapter):
    """Guarded direct-submission adapter for ABC ``POST /topic_entity_tag/validate``."""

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
    ) -> SubmissionTransportResult:
        return self._deliver(
            payload=payload,
            idempotency_key=idempotency_key,
            auth_context=auth_context,
            is_reconcile=False,
        )

    def _reconcile(
        self,
        *,
        payload: SubmissionPayloadContract,
        idempotency_key: str,
        auth_context: SubmissionAuthContext | None = None,
    ) -> SubmissionTransportResult:
        """Re-submit the exact canonical payload for idempotent ABC reconciliation.

        ABC ``POST /topic_entity_tag/validate`` acquires a per-paper lock and
        performs an atomic in-place upsert, returning ``outcome: "unchanged"``
        with the same ``topic_entity_tag_id`` if the prior attempt already landed.
        Transient or auth failures during reconciliation keep the attempt in
        ``PENDING`` / ``UNKNOWN`` so it is not permanently downgraded to ``FAILED``.
        """

        return self._deliver(
            payload=payload,
            idempotency_key=idempotency_key,
            auth_context=auth_context,
            is_reconcile=True,
        )

    def _deliver(
        self,
        *,
        payload: SubmissionPayloadContract,
        idempotency_key: str,
        auth_context: SubmissionAuthContext | None,
        is_reconcile: bool,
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
            if (
                is_reconcile
                and evaluation.failure_kind in _RECONCILE_UNCERTAIN_PREFLIGHT_KINDS
            ):
                return _pending_uncertain_result(
                    payload=payload,
                    transport_key=self.transport_key,
                    idempotency_key=idempotency_key,
                    canonical=evaluation.submission,
                    message=response_message,
                    reason=f"reconcile_{evaluation.failure_kind}",
                    extra_state=evaluation.readiness.submission_state,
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
                message=(
                    "Timed out waiting for ABC to confirm the topic entity tag "
                    "submission; retry to reconcile safely."
                ),
                reason="timeout",
            )
        except httpx.RequestError:
            return _pending_uncertain_result(
                payload=payload,
                transport_key=self.transport_key,
                idempotency_key=idempotency_key,
                canonical=canonical,
                message=(
                    "Could not reach ABC to confirm the topic entity tag "
                    "submission; retry to reconcile safely."
                ),
                reason="transport_error",
            )

        return self._map_validate_response(
            response=response,
            payload=payload,
            idempotency_key=idempotency_key,
            canonical=canonical,
            secret_token=bearer_token,
            is_reconcile=is_reconcile,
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
                failure_kind="disabled",
            )

        local_errors: list[str] = []
        base_url = _validated_base_url(abc_topic_tag_submission_base_url())
        if base_url is None:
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

        canonical, payload_errors = _extract_canonical_submission(payload)
        local_errors.extend(payload_errors)

        authorized_groups = (
            frozenset(auth_context.authorized_group_ids)
            if auth_context is not None
            else frozenset()
        )
        unauthorized_mod = False
        if canonical is not None and canonical.mod_abbreviation not in authorized_groups:
            unauthorized_mod = True
            local_errors.append(
                f"You are not authorized to submit {canonical.mod_abbreviation} topic "
                "entity tags with your current Alliance group membership."
            )

        if local_errors or base_url is None or bearer_token is None or canonical is None:
            if payload_errors:
                failure_kind = "local_validation"
            elif unauthorized_mod:
                failure_kind = "unauthorized_mod"
            elif base_url is None:
                failure_kind = "missing_base_url"
            elif bearer_token is None:
                failure_kind = "missing_token"
            else:
                failure_kind = "local_validation"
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
                submission=canonical,
                failure_kind=failure_kind,
            )

        timeout_seconds = abc_topic_tag_submission_timeout_seconds()
        corpus_error, corpus_state, failure_kind = self._check_abc_corpus_membership(
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            bearer_token=bearer_token,
            reference_curie=canonical.reference_curie,
            mod_abbreviation=canonical.mod_abbreviation,
        )
        if corpus_error is not None:
            return _PreflightEvaluation(
                readiness=normalize_submission_readiness_result(
                    ready=False,
                    validation_errors=(corpus_error,),
                    response_message=corpus_error,
                    submission_state={
                        "preflight_ready": False,
                        "submission_enabled": True,
                        "reference_curie": canonical.reference_curie,
                        "topic": canonical.topic,
                        "mod_abbreviation": canonical.mod_abbreviation,
                        **corpus_state,
                    },
                ),
                submission=canonical,
                failure_kind=failure_kind,
            )

        return _PreflightEvaluation(
            readiness=normalize_submission_readiness_result(
                ready=True,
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
                    "in_corpus": True,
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
    ) -> tuple[str | None, dict[str, Any], str | None]:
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
            return (
                (
                    f"Timed out checking ABC corpus membership for {reference_curie}. "
                    "Please try again."
                ),
                {"in_corpus": None, "corpus_check_status": "timeout"},
                "upstream_unavailable",
            )
        except httpx.RequestError:
            return (
                (
                    f"Could not reach ABC to verify corpus membership for "
                    f"{reference_curie}. Please try again."
                ),
                {"in_corpus": None, "corpus_check_status": "transport_error"},
                "upstream_unavailable",
            )

        if response.status_code == 404:
            return (
                f"Reference {reference_curie} was not found in ABC.",
                {"in_corpus": False, "corpus_check_status": "not_found"},
                "not_found",
            )
        if response.status_code in {401, 403}:
            return (
                "ABC rejected your Alliance login session; please sign in again.",
                {"in_corpus": None, "corpus_check_status": "auth_rejected"},
                "auth_rejected",
            )
        if response.status_code != 200:
            return (
                (
                    f"Could not verify ABC corpus membership for {reference_curie} "
                    f"(HTTP {response.status_code}). Please try again."
                ),
                {
                    "in_corpus": None,
                    "corpus_check_status": "http_error",
                    "http_status": response.status_code,
                },
                "upstream_unavailable",
            )

        try:
            body = response.json()
        except ValueError:
            return (
                (
                    f"ABC returned an unreadable response while checking corpus "
                    f"membership for {reference_curie}."
                ),
                {"in_corpus": None, "corpus_check_status": "invalid_json"},
                "upstream_unavailable",
            )

        if not isinstance(body, Mapping):
            return (
                (
                    f"ABC returned an unexpected response while checking corpus "
                    f"membership for {reference_curie}."
                ),
                {"in_corpus": None, "corpus_check_status": "invalid_body"},
                "upstream_unavailable",
            )

        associations = body.get("mod_corpus_associations")
        target_mod = mod_abbreviation.strip().upper()
        matched_corpus: Any = None
        found_entry = False
        if isinstance(associations, list):
            for entry in associations:
                if not isinstance(entry, Mapping):
                    continue
                raw_entry_mod = entry.get("mod_abbreviation")
                if not isinstance(raw_entry_mod, str):
                    continue
                entry_mod = raw_entry_mod.strip().upper()
                if entry_mod == target_mod:
                    found_entry = True
                    matched_corpus = entry.get("corpus")
                    if matched_corpus is True:
                        return None, {"in_corpus": True}, None

        if found_entry and matched_corpus is False:
            return (
                (
                    f"This paper is marked outside the {mod_abbreviation} corpus in ABC. "
                    f"Move it into the {mod_abbreviation} corpus in ABC before "
                    "submitting a topic tag."
                ),
                {"in_corpus": False, "corpus_check_status": "outside_corpus"},
                "outside_corpus",
            )

        return (
            (
                f"This paper is not yet in the {mod_abbreviation} corpus in ABC. "
                f"Add it to the {mod_abbreviation} corpus in ABC before "
                "submitting a topic tag."
            ),
            {"in_corpus": False, "corpus_check_status": "not_in_corpus"},
            "not_in_corpus",
        )

    def _map_validate_response(
        self,
        *,
        response: httpx.Response,
        payload: SubmissionPayloadContract,
        idempotency_key: str,
        canonical: _CanonicalTopicTagSubmission,
        secret_token: str,
        is_reconcile: bool = False,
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
                    message=(
                        "ABC returned an unreadable success response; retry to "
                        "reconcile this submission safely."
                    ),
                    reason="invalid_json",
                    http_status=status_code,
                )

            if not isinstance(body, Mapping):
                return _pending_uncertain_result(
                    payload=payload,
                    transport_key=self.transport_key,
                    idempotency_key=idempotency_key,
                    canonical=canonical,
                    message=(
                        "ABC returned an unexpected success payload; retry to "
                        "reconcile this submission safely."
                    ),
                    reason="invalid_body",
                    http_status=status_code,
                )

            raw_tag = body.get("tag")
            tag_data = raw_tag if isinstance(raw_tag, Mapping) else {}
            tag_id = body.get("topic_entity_tag_id")
            if tag_id is None:
                tag_id = tag_data.get("topic_entity_tag_id")
            if tag_id is None or isinstance(tag_id, bool) or not str(tag_id).strip():
                return _pending_uncertain_result(
                    payload=payload,
                    transport_key=self.transport_key,
                    idempotency_key=idempotency_key,
                    canonical=canonical,
                    message=(
                        "ABC response did not include topic_entity_tag_id; retry to "
                        "reconcile this submission safely."
                    ),
                    reason="missing_tag_id",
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

        if status_code == 401:
            if is_reconcile:
                return _pending_uncertain_result(
                    payload=payload,
                    transport_key=self.transport_key,
                    idempotency_key=idempotency_key,
                    canonical=canonical,
                    message=(
                        "ABC rejected your Alliance login session while reconciling this "
                        "submission. Please sign in again and retry to reconcile safely."
                    ),
                    reason="reconcile_auth_rejected",
                    http_status=status_code,
                )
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

        if status_code >= 500 or status_code in {408, 429} or 300 <= status_code < 400 or is_reconcile:
            return _pending_uncertain_result(
                payload=payload,
                transport_key=self.transport_key,
                idempotency_key=idempotency_key,
                canonical=canonical,
                message=(
                    f"ABC returned HTTP {status_code} while submitting the topic entity "
                    "tag; retry to reconcile safely."
                ),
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
    parsed = urlparse(raw_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.params or parsed.query or parsed.fragment:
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

    assert isinstance(raw_negated, bool)
    return (
        _CanonicalTopicTagSubmission(
            reference_curie=reference_curie,
            topic=topic,
            mod_abbreviation=mod_abbreviation,
            negated=raw_negated,
            note=note,
        ),
        [],
    )


def _pending_uncertain_result(
    *,
    payload: SubmissionPayloadContract,
    transport_key: str,
    idempotency_key: str,
    canonical: _CanonicalTopicTagSubmission | None,
    message: str,
    reason: str,
    http_status: int | None = None,
    extra_state: Mapping[str, Any] | None = None,
) -> SubmissionTransportResult:
    state: dict[str, Any] = {
        **dict(extra_state or {}),
        "idempotency_key": idempotency_key,
        "target_key": payload.target_key,
        "target_transport": transport_key,
        "target_status": CurationSubmissionStatus.PENDING.value,
        "reconcile_reason": reason,
    }
    if canonical is not None:
        state["reference_curie"] = canonical.reference_curie
        state["topic"] = canonical.topic
        state["mod_abbreviation"] = canonical.mod_abbreviation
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
        response_message=message,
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
