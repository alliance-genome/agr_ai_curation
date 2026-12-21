"""Unit tests for curation-workspace submission transport adapters."""

from __future__ import annotations

import pytest

from src.lib.curation_workspace.submission_adapters import (
    DEFAULT_NOOP_SUBMISSION_TARGET_KEY,
    NoOpSubmissionAdapter,
    READ_ONLY_HANDOFF_WARNING,
    ReadOnlyHandoffSubmissionAdapter,
    SubmissionAdapterRegistry,
    SubmissionAuthContext,
    SubmissionPreviewConflictError,
    SubmissionReadinessResult,
    SubmissionTransportError,
    SubmissionTransportResult,
    build_default_submission_adapter_registry,
    coerce_submission_transport_result,
    find_unconfirmed_submission_warnings,
    normalize_confirmed_warnings,
    normalize_submission_readiness_result,
    normalize_submission_transport_result,
)
from src.lib.curation_workspace.adapter_registry import load_curation_adapter_registry
from src.schemas.curation_workspace import (
    CurationSubmissionStatus,
    SubmissionMode,
    SubmissionPayloadContract,
)


def _payload(*, target_key: str = DEFAULT_NOOP_SUBMISSION_TARGET_KEY) -> SubmissionPayloadContract:
    return SubmissionPayloadContract(
        mode=SubmissionMode.DIRECT_SUBMIT,
        target_key=target_key,
        adapter_key="reference",
        candidate_ids=["candidate-1"],
        payload_json={"candidate_count": 1},
    )


class _ExampleReadOnlyHandoffAdapter(ReadOnlyHandoffSubmissionAdapter):
    def __init__(self) -> None:
        super().__init__(
            transport_key="example_read_only_handoff",
            supported_target_keys=("submit.example",),
        )

    def _submit(
        self,
        *,
        payload: SubmissionPayloadContract,
        idempotency_key: str,
        auth_context: SubmissionAuthContext | None = None,
        confirmed_warnings: frozenset[str] | None = None,
    ) -> SubmissionTransportResult:
        _ = auth_context, confirmed_warnings
        return self.build_read_only_handoff_result(
            payload=payload,
            idempotency_key=idempotency_key,
            external_reference="example:submit.example:1",
            response_message="Export prepared for manual handoff.",
            submission_state={"record_count": 1},
            target_result_state={"record_count": 1},
        )


def test_submission_adapter_registry_registers_and_looks_up_adapters():
    registry = SubmissionAdapterRegistry()
    adapter = NoOpSubmissionAdapter(target_key="submit.target")

    registry.register(adapter)

    assert registry.get("submit.target") is adapter
    assert registry.require("submit.target") is adapter
    assert registry.target_keys() == ("submit.target",)


def test_build_default_submission_adapter_registry_exposes_reference_adapter():
    load_curation_adapter_registry.cache_clear()
    try:
        registry = build_default_submission_adapter_registry()
    finally:
        load_curation_adapter_registry.cache_clear()

    adapter = registry.require(DEFAULT_NOOP_SUBMISSION_TARGET_KEY)

    assert isinstance(adapter, NoOpSubmissionAdapter)
    assert DEFAULT_NOOP_SUBMISSION_TARGET_KEY in registry.target_keys()


def test_noop_submission_adapter_invokes_transport_with_mock_payload():
    adapter = NoOpSubmissionAdapter(
        response_status=CurationSubmissionStatus.QUEUED,
        response_message="Queued for downstream processing.",
        warnings=["Awaiting downstream worker."],
    )

    result = adapter.submit(payload=_payload(), idempotency_key="test-submit")

    assert result.status == CurationSubmissionStatus.QUEUED
    assert result.external_reference == f"noop:{DEFAULT_NOOP_SUBMISSION_TARGET_KEY}:1"
    assert result.response_message == "Queued for downstream processing."
    assert result.validation_errors == ()
    assert result.warnings == ("Awaiting downstream worker.",)
    assert result.completed_at is not None


def test_read_only_handoff_adapter_returns_real_non_mutating_result():
    result = _ExampleReadOnlyHandoffAdapter().submit(
        payload=_payload(target_key="submit.example"),
        idempotency_key="test-handoff",
    )

    assert result.status is CurationSubmissionStatus.MANUAL_REVIEW_REQUIRED
    assert result.external_reference == "example:submit.example:1"
    assert result.warnings == (READ_ONLY_HANDOFF_WARNING,)
    assert result.submission_state == {
        "record_count": 1,
        "idempotency_key": "test-handoff",
        "target_status": "manual_review_required",
        "target_key": "submit.example",
        "target_transport": "example_read_only_handoff",
        "external_reference": "example:submit.example:1",
        "write_mode": "read_only_handoff",
    }
    assert result.target_result_history == (
        {
            "record_count": 1,
            "status": "manual_review_required",
            "target_key": "submit.example",
            "write_mode": "read_only_handoff",
        },
    )


@pytest.mark.parametrize("status_value", list(CurationSubmissionStatus))
def test_normalize_submission_transport_result_supports_each_submission_status(status_value):
    result = normalize_submission_transport_result(
        status=status_value,
        response_message="  Normalized result.  ",
        validation_errors=["first", "first", "second"],
        warnings=["warning", "warning"],
    )

    assert result.status == status_value
    assert result.response_message == "Normalized result."
    assert result.validation_errors == ("first", "second")
    assert result.warnings == ("warning",)
    assert result.completed_at is not None


def test_normalize_submission_transport_result_rejects_malformed_history_entries():
    with pytest.raises(TypeError, match="target_result_history item must be a mapping"):
        normalize_submission_transport_result(
            status=CurationSubmissionStatus.ACCEPTED,
            target_result_history=["not a mapping"],
        )


def test_coerce_submission_transport_result_rejects_malformed_history_entries():
    with pytest.raises(TypeError, match="target_result_history item must be a mapping"):
        coerce_submission_transport_result(
            {
                "status": CurationSubmissionStatus.ACCEPTED,
                "target_result_history": ["not a mapping"],
            }
        )


def test_submission_transport_error_produces_failed_result_payload():
    error = SubmissionTransportError(
        "Downstream timeout",
        warnings=["Retry later."],
        validation_errors=["network timeout"],
    )

    result = error.to_result()

    assert result.status == CurationSubmissionStatus.FAILED
    assert result.response_message == "Downstream timeout"
    assert result.validation_errors == ("network timeout",)
    assert result.warnings == ("Retry later.",)
    assert result.completed_at is not None


def test_submission_adapter_rejects_unsupported_target_key():
    adapter = NoOpSubmissionAdapter(target_key="submit.target")

    with pytest.raises(ValueError) as exc:
        adapter.submit(
            payload=_payload(target_key="other.target"),
            idempotency_key="test-submit",
        )

    assert "does not support target" in str(exc.value)


def test_submission_auth_context_never_exposes_bearer_token_in_repr_or_str():
    secret = "eyJhbGciOiJSUzI1NiJ9.super-secret-token-value.sig"
    ctx = SubmissionAuthContext(
        bearer_token=f"  {secret}  ",
        authorized_group_ids=(" group_a ", "GROUP_A", "", "group_b"),
    )

    assert ctx.has_bearer_token is True
    assert ctx.bearer_token == secret
    assert ctx.authorized_group_ids == ("GROUP_A", "GROUP_B")
    assert secret not in repr(ctx)
    assert secret not in str(ctx)
    assert (
        repr(ctx)
        == "SubmissionAuthContext(bearer_token='[REDACTED]', authorized_group_ids=('GROUP_A', 'GROUP_B'))"
    )

    empty = SubmissionAuthContext(bearer_token="   ")
    assert empty.has_bearer_token is False
    assert empty.bearer_token is None
    assert empty.authorized_group_ids == ()
    assert repr(empty) == "SubmissionAuthContext(bearer_token=None, authorized_group_ids=())"


def test_submission_adapter_default_check_readiness_and_normalization():
    adapter = NoOpSubmissionAdapter(target_key="submit.target")
    readiness = adapter.check_readiness(payload=_payload(target_key="submit.target"))

    assert readiness == SubmissionReadinessResult(ready=True)

    normalized = normalize_submission_readiness_result(
        validation_errors=[" first ", "first", "second"],
        warnings=[" warn ", "warn"],
        response_message="  Blocked.  ",
    )
    assert normalized.ready is False
    assert normalized.validation_errors == ("first", "second")
    assert normalized.warnings == ("warn",)
    assert normalized.response_message == "Blocked."


def test_confirmed_warning_helpers_and_preview_conflict_error_contract():
    assert normalize_confirmed_warnings(None) is None
    assert normalize_confirmed_warnings([]) == frozenset()
    assert normalize_confirmed_warnings(["  warn A  ", "", "warn A", "warn B"]) == frozenset(
        {"warn A", "warn B"}
    )
    with pytest.raises(TypeError, match="iterable of warning strings"):
        normalize_confirmed_warnings("warn A")

    assert find_unconfirmed_submission_warnings(["warn A"], None) == ()
    assert find_unconfirmed_submission_warnings([" warn A ", "warn A"], frozenset()) == ("warn A",)
    assert find_unconfirmed_submission_warnings(["warn A"], frozenset({"warn A"})) == ()
    assert find_unconfirmed_submission_warnings(
        ["warn A", "warn B"], frozenset({"warn A"})
    ) == ("warn B",)

    conflict = SubmissionPreviewConflictError(
        warnings=["warn A", "warn B"],
        unconfirmed_warnings=["warn B"],
        submission_state={"target_status": "conflict"},
    )
    result = conflict.to_result()
    assert conflict.unconfirmed_warnings == ("warn B",)
    assert result.status is CurationSubmissionStatus.CONFLICT
    assert result.external_reference is None
    assert result.warnings == ("warn A", "warn B")
    assert result.submission_state == {"target_status": "conflict"}


def test_submission_adapter_submit_normalizes_confirmed_warnings():
    seen: list[frozenset[str] | None] = []

    class _CapturingAdapter(ReadOnlyHandoffSubmissionAdapter):
        def __init__(self) -> None:
            super().__init__(
                transport_key="capturing",
                supported_target_keys=("submit.capture",),
            )

        def _submit(
            self,
            *,
            payload: SubmissionPayloadContract,
            idempotency_key: str,
            auth_context: SubmissionAuthContext | None = None,
            confirmed_warnings: frozenset[str] | None = None,
        ) -> SubmissionTransportResult:
            _ = auth_context
            seen.append(confirmed_warnings)
            return self.build_read_only_handoff_result(
                payload=payload,
                idempotency_key=idempotency_key,
                external_reference="capture:1",
                response_message="Captured.",
            )

    adapter = _CapturingAdapter()
    adapter.submit(payload=_payload(target_key="submit.capture"), idempotency_key="k1")
    adapter.submit(
        payload=_payload(target_key="submit.capture"),
        idempotency_key="k2",
        confirmed_warnings=[],
    )
    adapter.submit(
        payload=_payload(target_key="submit.capture"),
        idempotency_key="k3",
        confirmed_warnings=["  warn A  ", "warn A"],
    )

    assert seen == [None, frozenset(), frozenset({"warn A"})]
