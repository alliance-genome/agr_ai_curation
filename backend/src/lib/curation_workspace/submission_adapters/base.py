"""Transport adapter contracts for external curation submission targets."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from src.schemas.curation_workspace import (
    CurationSubmissionStatus,
    SubmissionPayloadContract,
    SubmissionTargetKey,
)
from src.schemas.domain_envelope import DefinitionState


DIRECT_SUBMISSION_RESULT_STATUSES = frozenset(
    {
        CurationSubmissionStatus.QUEUED,
        CurationSubmissionStatus.ACCEPTED,
        CurationSubmissionStatus.VALIDATION_ERRORS,
        CurationSubmissionStatus.CONFLICT,
        CurationSubmissionStatus.MANUAL_REVIEW_REQUIRED,
        CurationSubmissionStatus.FAILED,
    }
)


@dataclass(frozen=True, slots=True)
class SubmissionAuthContext:
    """Ephemeral, request-scoped credentials for downstream submission transports.

    The raw bearer token exists only in memory for the current request and must
    never be persisted, serialized, logged, or returned in HTTP responses.
    """

    bearer_token: str | None = field(default=None, repr=False)
    authorized_group_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        normalized_token = (self.bearer_token or "").strip() or None
        normalized_groups = tuple(
            dict.fromkeys(
                str(group).strip().upper()
                for group in self.authorized_group_ids
                if str(group).strip()
            )
        )
        object.__setattr__(self, "bearer_token", normalized_token)
        object.__setattr__(self, "authorized_group_ids", normalized_groups)

    @property
    def has_bearer_token(self) -> bool:
        """Return whether a non-empty bearer token is attached to this context."""

        return self.bearer_token is not None

    def __repr__(self) -> str:
        token_repr = "'[REDACTED]'" if self.has_bearer_token else "None"
        return (
            f"SubmissionAuthContext(bearer_token={token_repr}, "
            f"authorized_group_ids={self.authorized_group_ids!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True)
class SubmissionReadinessResult:
    """Normalized pre-flight readiness check returned by a submission transport."""

    ready: bool = True
    validation_errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    response_message: str | None = None
    submission_state: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SubmissionTransportResult:
    """Normalized result returned by an external submission transport adapter."""

    status: CurationSubmissionStatus
    external_reference: str | None = None
    response_message: str | None = None
    validation_errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    completed_at: datetime | None = None
    submission_state: Mapping[str, Any] | None = None
    target_result_history: tuple[Mapping[str, Any], ...] = ()


class SubmissionTransportError(Exception):
    """Adapter-raised error that still maps to a curator-visible submission response."""

    def __init__(
        self,
        message: str,
        *,
        status: CurationSubmissionStatus = CurationSubmissionStatus.FAILED,
        external_reference: str | None = None,
        validation_errors: Sequence[str] = (),
        warnings: Sequence[str] = (),
        completed_at: datetime | None = None,
        submission_state: Mapping[str, Any] | None = None,
        target_result_history: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.external_reference = external_reference
        self.validation_errors = tuple(validation_errors)
        self.warnings = tuple(warnings)
        self.completed_at = completed_at
        self.submission_state = submission_state
        self.target_result_history = tuple(target_result_history)

    def to_result(self) -> SubmissionTransportResult:
        """Return this exception as a normalized submission result payload."""

        return normalize_submission_transport_result(
            status=self.status,
            external_reference=self.external_reference,
            response_message=self.message,
            validation_errors=self.validation_errors,
            warnings=self.warnings,
            completed_at=self.completed_at,
            submission_state=self.submission_state,
            target_result_history=self.target_result_history,
        )


class SubmissionPreviewConflictError(SubmissionTransportError):
    """Raised before external mutation when unconfirmed warnings require a fresh preview."""

    def __init__(
        self,
        message: str = (
            "Refresh the submission preview and confirm the current details before sending."
        ),
        *,
        warnings: Sequence[str] = (),
        unconfirmed_warnings: Sequence[str] = (),
        completed_at: datetime | None = None,
        submission_state: Mapping[str, Any] | None = None,
        target_result_history: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        super().__init__(
            message,
            status=CurationSubmissionStatus.CONFLICT,
            warnings=warnings,
            completed_at=completed_at,
            submission_state=submission_state,
            target_result_history=target_result_history,
        )
        self.unconfirmed_warnings = tuple(_dedupe_preserve_order(unconfirmed_warnings))


class SubmissionTransportAdapter(ABC):
    """Base class for adapter-owned submission transport implementations."""

    transport_key: str
    supported_target_keys: Sequence[SubmissionTargetKey]
    supported_object_states: Sequence[DefinitionState] = (DefinitionState.STABLE,)

    def __init__(
        self,
        *,
        transport_key: str,
        supported_target_keys: Sequence[SubmissionTargetKey],
    ) -> None:
        self.transport_key = transport_key
        self.supported_target_keys = tuple(supported_target_keys)

    def check_readiness(
        self,
        *,
        payload: SubmissionPayloadContract,
        auth_context: SubmissionAuthContext | None = None,
    ) -> SubmissionReadinessResult:
        """Run adapter-specific pre-flight checks without mutating downstream state."""

        self._validate_target_key(payload.target_key)
        result = self._check_readiness(payload=payload, auth_context=auth_context)
        return normalize_submission_readiness_result(
            ready=result.ready,
            validation_errors=result.validation_errors,
            warnings=result.warnings,
            response_message=result.response_message,
            submission_state=result.submission_state,
        )

    def submit(
        self,
        *,
        payload: SubmissionPayloadContract,
        idempotency_key: str,
        auth_context: SubmissionAuthContext | None = None,
        confirmed_warnings: Collection[str] | None = None,
    ) -> SubmissionTransportResult:
        """Deliver one mutation using the caller's stable request identity.

        ``confirmed_warnings`` carries the warnings explicitly confirmed by the
        curator in preview (``frozenset()`` for a warning-free preview; ``None``
        when the caller supplied no confirmed warning set). Transports that gate
        writes on warning confirmation must fail closed when ``None`` is passed
        and warnings are present.
        """

        self._validate_target_key(payload.target_key)
        return coerce_submission_transport_result(
            self._submit(
                payload=payload,
                idempotency_key=idempotency_key,
                auth_context=auth_context,
                confirmed_warnings=normalize_confirmed_warnings(confirmed_warnings),
            )
        )

    def reconcile(
        self,
        *,
        payload: SubmissionPayloadContract,
        idempotency_key: str,
        auth_context: SubmissionAuthContext | None = None,
    ) -> SubmissionTransportResult | None:
        """Read a prior mutation outcome without issuing another mutation.

        Adapters whose downstream target cannot query by idempotency key return
        ``None``. The core will retain an unknown outcome instead of resending.
        """

        self._validate_target_key(payload.target_key)
        result = self._reconcile(
            payload=payload,
            idempotency_key=idempotency_key,
            auth_context=auth_context,
        )
        return None if result is None else coerce_submission_transport_result(result)

    def _validate_target_key(self, target_key: SubmissionTargetKey) -> None:
        if self.supported_target_keys and target_key not in self.supported_target_keys:
            supported_targets = ", ".join(self.supported_target_keys)
            raise ValueError(
                f"Submission adapter '{self.transport_key}' does not support target "
                f"'{target_key}'. Supported targets: {supported_targets}"
            )

    def _check_readiness(
        self,
        *,
        payload: SubmissionPayloadContract,
        auth_context: SubmissionAuthContext | None = None,
    ) -> SubmissionReadinessResult:
        """Return pre-flight readiness errors/warnings for this transport target."""

        _ = payload, auth_context
        return SubmissionReadinessResult(ready=True)

    @abstractmethod
    def _submit(
        self,
        *,
        payload: SubmissionPayloadContract,
        idempotency_key: str,
        auth_context: SubmissionAuthContext | None = None,
        confirmed_warnings: frozenset[str] | None = None,
    ) -> SubmissionTransportResult | Mapping[str, Any]:
        """Deliver one submission payload to an external system.

        ``confirmed_warnings`` is normalized to ``frozenset[str] | None`` by
        :meth:`submit`. Adapters that require curator confirmation of pre-write
        warnings must treat ``None`` as no confirmed warnings (fail closed).
        """

    def _reconcile(
        self,
        *,
        payload: SubmissionPayloadContract,
        idempotency_key: str,
        auth_context: SubmissionAuthContext | None = None,
    ) -> SubmissionTransportResult | Mapping[str, Any] | None:
        """Read a prior result by stable key when the target supports it."""

        _ = payload, idempotency_key, auth_context
        return None


def normalize_submission_readiness_result(
    *,
    ready: bool | None = None,
    validation_errors: Sequence[str] = (),
    warnings: Sequence[str] = (),
    response_message: str | None = None,
    submission_state: Mapping[str, Any] | None = None,
) -> SubmissionReadinessResult:
    """Normalize one adapter readiness outcome into the shared contract."""

    normalized_errors = tuple(_dedupe_preserve_order(validation_errors))
    normalized_warnings = tuple(_dedupe_preserve_order(warnings))
    effective_ready = (
        not normalized_errors
        if ready is None
        else bool(ready) and not normalized_errors
    )
    return SubmissionReadinessResult(
        ready=effective_ready,
        validation_errors=normalized_errors,
        warnings=normalized_warnings,
        response_message=_normalize_optional_string(response_message),
        submission_state=_normalize_mapping(submission_state, field_name="submission_state"),
    )


def coerce_submission_transport_result(
    result: SubmissionTransportResult | Mapping[str, Any],
) -> SubmissionTransportResult:
    """Convert an adapter-owned result payload into the normalized transport contract."""

    if isinstance(result, SubmissionTransportResult):
        return normalize_submission_transport_result(
            status=result.status,
            external_reference=result.external_reference,
            response_message=result.response_message,
            validation_errors=result.validation_errors,
            warnings=result.warnings,
            completed_at=result.completed_at,
            submission_state=result.submission_state,
            target_result_history=result.target_result_history,
        )

    if not isinstance(result, Mapping):
        raise TypeError("Submission transport adapters must return a mapping or result object")

    return normalize_submission_transport_result(
        status=result.get("status", CurationSubmissionStatus.FAILED),
        external_reference=result.get("external_reference"),
        response_message=result.get("response_message"),
        validation_errors=result.get("validation_errors") or (),
        warnings=result.get("warnings") or (),
        completed_at=result.get("completed_at"),
        submission_state=result.get("submission_state"),
        target_result_history=result.get("target_result_history", ()),
    )


def normalize_submission_transport_result(
    *,
    status: CurationSubmissionStatus | str,
    external_reference: str | None = None,
    response_message: str | None = None,
    validation_errors: Sequence[str] = (),
    warnings: Sequence[str] = (),
    completed_at: datetime | None = None,
    submission_state: Mapping[str, Any] | None = None,
    target_result_history: Sequence[Mapping[str, Any]] | None = (),
) -> SubmissionTransportResult:
    """Normalize one adapter response into the shared transport result contract."""

    history_items = () if target_result_history is None else target_result_history
    return SubmissionTransportResult(
        status=CurationSubmissionStatus(status),
        external_reference=_normalize_optional_string(external_reference),
        response_message=_normalize_optional_string(response_message),
        validation_errors=tuple(_dedupe_preserve_order(validation_errors)),
        warnings=tuple(_dedupe_preserve_order(warnings)),
        completed_at=completed_at or datetime.now(timezone.utc),
        submission_state=_normalize_mapping(submission_state, field_name="submission_state"),
        target_result_history=tuple(
            _normalize_mapping(item, field_name="target_result_history item")
            for item in history_items
        ),
    )


def normalize_confirmed_warnings(
    warnings: Iterable[str] | None,
) -> frozenset[str] | None:
    """Normalize confirmed preview warnings while preserving None vs empty set."""

    if warnings is None:
        return None
    if isinstance(warnings, (str, bytes, bytearray)):
        raise TypeError("confirmed_warnings must be an iterable of warning strings")
    return frozenset(
        normalized for item in warnings if (normalized := _normalize_string(item))
    )


def find_unconfirmed_submission_warnings(
    current_warnings: Sequence[str],
    confirmed_warnings: Iterable[str] | None,
) -> tuple[str, ...]:
    """Return current warnings absent from the curator-confirmed warning set."""

    if confirmed_warnings is None:
        return ()
    normalized_confirmed = normalize_confirmed_warnings(confirmed_warnings)
    assert normalized_confirmed is not None
    return tuple(
        warning
        for warning in _dedupe_preserve_order(current_warnings)
        if warning not in normalized_confirmed
    )


def _dedupe_preserve_order(values: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(_normalize_string(value) for value in values if _normalize_string(value)))


def _normalize_optional_string(value: str | None) -> str | None:
    normalized = _normalize_string(value)
    return normalized or None


def _normalize_string(value: object) -> str:
    return str(value or "").strip()


def _normalize_mapping(value: Mapping[str, Any] | None, *, field_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise TypeError(f"{field_name} must be a mapping")
    return dict(value)
