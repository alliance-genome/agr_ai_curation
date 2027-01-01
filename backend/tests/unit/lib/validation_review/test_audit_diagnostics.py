"""Unit tests for sanitized operational diagnostics and delegated record-scope ownership."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from agents import UserError
from sentry_sdk.utils import event_from_exception

from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
from src.lib.domain_packs.validation_registry import (
    DomainPackValidationRegistry,
    ValidationBindingState,
)
from src.lib.observability.sentry import before_send
from src.lib.validation_review import audit, record_scope
from src.schemas.domain_envelope import (
    CuratableObjectEnvelope,
    DomainEnvelope,
    ObjectRef,
)
from src.schemas.domain_pack_metadata import (
    DomainPackFieldDefinition,
    DomainPackFieldType,
    DomainPackObjectDefinition,
)


class _FakeClientError(Exception):
    """Minimal botocore.exceptions.ClientError shape without requiring boto3 calls."""

    def __init__(self, message: str, *, code: str, http_status: int, operation_name: str):
        super().__init__(message)
        self.response = {
            "Error": {"Code": code, "Message": message},
            "ResponseMetadata": {"HTTPStatusCode": http_status},
        }
        self.operation_name = operation_name


class _FakeDbOrig(Exception):
    def __init__(self, message: str, *, pgcode: str):
        super().__init__(message)
        self.pgcode = pgcode


class _FakeSqlAlchemyError(Exception):
    def __init__(self, message: str, *, orig: BaseException):
        super().__init__(message)
        self.orig = orig


def _raise_cognito_access_denied() -> _FakeClientError:
    try:
        raise _FakeClientError(
            "User arn:aws:sts::123456789012:assumed-role/secret-role is not authorized "
            "with Bearer sk-SECRET-TOKEN to perform cognito-idp:ListUsers",
            code="AccessDeniedException",
            http_status=400,
            operation_name="ListUsers",
        )
    except _FakeClientError as exc:
        return exc


def test_audit_preserves_sanitized_aws_diagnostics_and_strips_secrets(caplog):
    error = _raise_cognito_access_denied()
    reports = []

    def capture(safe_exc, **kwargs):
        reports.append((safe_exc, kwargs))
        return True

    caplog.set_level("ERROR", logger="src.lib.validation_review.audit")
    with patch("src.lib.observability.runtime.report_runtime_exception", side_effect=capture):
        diagnostics = audit.report_operational_failure(
            error, operation="workspace_review_operation"
        )

    assert len(reports) == 1
    safe_exc, kwargs = reports[0]
    assert str(safe_exc) == (
        "Validation review operational failure (_FakeClientError: AccessDeniedException on ListUsers)"
    )
    assert safe_exc.__cause__ is None
    assert safe_exc.__context__ is None
    assert safe_exc.__traceback__ is error.__traceback__

    assert diagnostics["exception_type"] == "_FakeClientError"
    assert diagnostics["error_code"] == "AccessDeniedException"
    assert diagnostics["provider_operation"] == "ListUsers"
    assert diagnostics["http_status"] == 400
    assert diagnostics["origin_function"] == "_raise_cognito_access_denied"
    assert diagnostics["origin_file"].endswith("test_audit_diagnostics.py")
    assert isinstance(diagnostics["origin_line"], int)
    assert diagnostics["traceback_frames"]

    assert kwargs["component"] == "validation_review"
    assert kwargs["operation"] == "workspace_review_operation"
    assert kwargs["context"] == diagnostics
    assert "SECRET-TOKEN" not in repr(reports)
    assert "123456789012" not in repr(reports)
    assert "SECRET-TOKEN" not in caplog.text
    assert "AccessDeniedException" in caplog.text


def test_audit_unwraps_user_error_traceback_and_extracts_db_and_os_codes():
    try:
        try:
            raise _FakeSqlAlchemyError(
                "INSERT INTO secret VALUES ('Bearer SECRET')",
                orig=_FakeDbOrig("duplicate key value SECRET", pgcode="23505"),
            )
        except _FakeSqlAlchemyError as db_err:
            raise UserError("wrapper SECRET") from db_err
    except UserError as wrapped:
        diag = audit.sanitized_failure_diagnostics(wrapped)

    assert diag["exception_type"] == "UserError"
    assert diag["cause_types"] == [f"{__name__}._FakeSqlAlchemyError"]
    assert diag["db_error_type"] == "_FakeDbOrig"
    assert diag["sqlstate"] == "23505"
    assert diag["origin_function"] == "test_audit_unwraps_user_error_traceback_and_extracts_db_and_os_codes"
    assert "SECRET" not in repr(diag)

    os_err = OSError(13, "Permission denied: /private/secret/file")
    os_diag = audit.sanitized_failure_diagnostics(os_err)
    assert os_diag["exception_type"] == "PermissionError"
    assert os_diag["errno"] == 13
    assert "/private/secret/file" not in repr(os_diag)


def test_audit_rejects_free_text_or_secret_error_codes():
    class _WeirdCodeError(Exception):
        code = "Bearer sk-secret-token with spaces"
        operation_name = "SELECT * FROM users; -- secret"

    diag = audit.sanitized_failure_diagnostics(_WeirdCodeError("raw secret"))
    assert "error_code" not in diag
    assert "provider_operation" not in diag
    assert "secret" not in repr(diag).lower()


@pytest.mark.parametrize(
    ("prefix", "suffix"),
    [
        ("sk", "-" + "a" * 24),
        ("AKIA", "1" * 16),
        ("ghp", "_" + "a" * 36),
        ("xoxb", "-" + "1" * 10 + "-" + "2" * 10 + "-" + "a" * 16),
    ],
)
def test_audit_scrubs_standalone_space_free_credentials_from_all_diagnostic_fields(prefix, suffix):
    token = prefix + suffix

    class _TokenError(Exception):
        def __init__(self):
            super().__init__(token)
            self.code = token
            self.operation_name = token
            self.pgcode = token
            self.response = {"Error": {"Code": token}}

    diag = audit.sanitized_failure_diagnostics(_TokenError())
    assert "error_code" not in diag
    assert "provider_operation" not in diag
    assert "sqlstate" not in diag
    assert token not in repr(diag)


def test_audit_validates_sqlstate_format_strictly():
    class _BadSqlError(Exception):
        pgcode = "NOT_A_SQLSTATE"

    assert "sqlstate" not in audit.sanitized_failure_diagnostics(_BadSqlError())

    class _GoodSqlError(Exception):
        pgcode = "23505"

    assert audit.sanitized_failure_diagnostics(_GoodSqlError())["sqlstate"] == "23505"


def test_runtime_safe_context_bounds_string_lists_by_entries_and_aggregate_chars(monkeypatch):
    from src.lib.observability.runtime import _safe_context

    monkeypatch.setenv("SENTRY_STRUCTURED_ERROR_MAX_ENTRIES", "3")
    monkeypatch.setenv("SENTRY_STRUCTURED_ERROR_MAX_CHARS", "256")
    monkeypatch.setenv("RUNTIME_OBSERVABILITY_CONTEXT_VALUE_MAX_CHARS", "100")

    entry_capped = _safe_context(
        {"traceback_frames": ["f1", "f2", "f3", "f4", "f5"]},
        component="validation_review",
        operation="execute_review_work",
    )
    assert entry_capped["traceback_frames"] == ["f1", "f2", "f3"]

    monkeypatch.setenv("SENTRY_STRUCTURED_ERROR_MAX_ENTRIES", "10")
    char_capped = _safe_context(
        {"traceback_frames": ["a" * 100, "b" * 100, "c" * 100, "d" * 100]},
        component="validation_review",
        operation="execute_review_work",
    )
    assert char_capped["traceback_frames"] == ["a" * 100, "b" * 100]
    assert sum(len(item) for item in char_capped["traceback_frames"]) <= 256


def test_sentry_before_send_retains_sanitized_diagnostics_under_content_redaction(monkeypatch):
    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", "true")
    error = _raise_cognito_access_denied()
    diagnostics = audit.sanitized_failure_diagnostics(error)

    event, hint = event_from_exception(
        RuntimeError("Validation review operational failure (_FakeClientError: AccessDeniedException on ListUsers)"),
        mechanism={"type": "generic", "handled": True},
    )
    event["contexts"] = {
        "runtime_exception": {
            "component": "validation_review",
            "operation": "workspace_review_operation",
            **diagnostics,
        }
    }
    redacted = before_send(event, hint)
    assert redacted is not None
    ctx = redacted["contexts"]["runtime_exception"]
    assert ctx["exception_type"] == "_FakeClientError"
    assert ctx["error_code"] == "AccessDeniedException"
    assert ctx["provider_operation"] == "ListUsers"
    assert ctx["http_status"] == 400
    assert ctx["origin_function"] == "_raise_cognito_access_denied"
    assert ctx["origin_file"].endswith("test_audit_diagnostics.py")
    assert isinstance(ctx["origin_line"], int)
    assert isinstance(ctx["traceback_frames"], list) and ctx["traceback_frames"]
    assert "SECRET-TOKEN" not in repr(redacted)


@dataclass(frozen=True)
class _SyntheticBinding:
    binding_id: str
    runs_after: tuple[str, ...] = ()


@dataclass(frozen=True)
class _SyntheticMatch:
    binding: _SyntheticBinding
    envelope: DomainEnvelope
    object_envelope: CuratableObjectEnvelope


def test_compile_matches_project_agnostic_delegated_ownership_and_direct_preservation():
    """Any pack using validation_result_binding_id + object_refs resolves owned child bindings only."""
    parent_def = DomainPackObjectDefinition(
        object_type="ParentUnit",
        display_name="Parent unit",
        fields=[
            DomainPackFieldDefinition(
                field_path="resolved_id",
                field_type=DomainPackFieldType.STRING,
                display_name="Resolved ID",
                metadata={
                    "validation_result_binding_id": "owned_child_binding",
                    "validation_result_field": "curie",
                },
            )
        ],
    )
    child_def = DomainPackObjectDefinition(
        object_type="ChildTarget",
        display_name="Child target",
        fields=[
            DomainPackFieldDefinition(
                field_path="mention",
                field_type=DomainPackFieldType.STRING,
                display_name="Mention",
            )
        ],
    )
    shared_def = DomainPackObjectDefinition(
        object_type="SharedRef",
        display_name="Shared ref",
        fields=[],
    )
    object_definitions = {
        "ParentUnit": parent_def,
        "ChildTarget": child_def,
        "SharedRef": shared_def,
    }

    child_1 = CuratableObjectEnvelope(
        object_type="ChildTarget",
        pending_ref_id="child-1",
        payload={"mention": "alpha"},
        metadata={"validation_history": {"target_id": "t-child-1"}},
    )
    child_2 = CuratableObjectEnvelope(
        object_type="ChildTarget",
        pending_ref_id="child-2",
        payload={"mention": "beta"},
        metadata={"validation_history": {"target_id": "t-child-2"}},
    )
    shared_ref = CuratableObjectEnvelope(
        object_type="SharedRef",
        pending_ref_id="shared-ref-1",
        payload={},
        metadata={"validation_history": {"target_id": "t-shared-1"}},
    )
    parent_1 = CuratableObjectEnvelope(
        object_type="ParentUnit",
        pending_ref_id="parent-1",
        payload={"resolved_id": None},
        object_refs=[
            ObjectRef(pending_ref_id="child-1", object_type="ChildTarget"),
            ObjectRef(pending_ref_id="shared-ref-1", object_type="SharedRef"),
        ],
        metadata={"validation_history": {"target_id": "t-parent-1"}},
    )
    parent_2 = CuratableObjectEnvelope(
        object_type="ParentUnit",
        pending_ref_id="parent-2",
        payload={"resolved_id": None},
        object_refs=[
            ObjectRef(pending_ref_id="child-2", object_type="ChildTarget"),
            ObjectRef(pending_ref_id="shared-ref-1", object_type="SharedRef"),
        ],
        metadata={"validation_history": {"target_id": "t-parent-2"}},
    )
    envelope = DomainEnvelope(
        envelope_id="env-synthetic",
        domain_pack_id="synthetic.pack",
        extracted_objects=[shared_ref, child_1, child_2, parent_1, parent_2],
    )

    m_child_1_owned = _SyntheticMatch(
        _SyntheticBinding("owned_child_binding", runs_after=("prereq_child_binding",)),
        envelope,
        child_1,
    )
    m_child_1_prereq = _SyntheticMatch(
        _SyntheticBinding("prereq_child_binding"), envelope, child_1
    )
    m_child_1_unowned = _SyntheticMatch(
        _SyntheticBinding("unrelated_child_binding"), envelope, child_1
    )
    m_child_2_owned = _SyntheticMatch(
        _SyntheticBinding("owned_child_binding"), envelope, child_2
    )
    m_shared_ref = _SyntheticMatch(
        _SyntheticBinding("shared_ref_binding"), envelope, shared_ref
    )
    matches = [
        m_child_1_owned,
        m_child_1_prereq,
        m_child_1_unowned,
        m_child_2_owned,
        m_shared_ref,
    ]

    with patch(
        "src.lib.validation_history.runtime.binding_target",
        side_effect=lambda _b, m: f"{m.object_envelope.pending_ref_id}:{m.binding.binding_id}",
    ):
        # Single-row delegated parent request: includes owned binding + its runs_after
        # dependency on child-1, excludes unowned binding on child-1, child-2, and shared-ref.
        requested, allowed = record_scope.compile_matches(
            SimpleNamespace(),
            matches,
            {"parent-1"},
            envelope=envelope,
            object_definitions=object_definitions,
        )
        assert requested == {"child-1:owned_child_binding"}
        assert allowed == {"child-1:owned_child_binding", "child-1:prereq_child_binding"}

        # Session-level delegated parents: includes both child-1 and child-2 owned bindings,
        # never shared-ref or unrelated bindings.
        req_all, allow_all = record_scope.compile_matches(
            SimpleNamespace(),
            matches,
            {"parent-1", "parent-2"},
            envelope=envelope,
            object_definitions=object_definitions,
        )
        assert req_all == {"child-1:owned_child_binding", "child-2:owned_child_binding"}
        assert allow_all == {
            "child-1:owned_child_binding",
            "child-1:prereq_child_binding",
            "child-2:owned_child_binding",
        }

        # Direct non-delegated single-object targeting continues to work unchanged.
        req_direct, allow_direct = record_scope.compile_matches(
            SimpleNamespace(),
            matches,
            {"child-2"},
            envelope=envelope,
            object_definitions=object_definitions,
        )
        assert req_direct == {"child-2:owned_child_binding"}
        assert allow_direct == {"child-2:owned_child_binding"}


def test_allele_domain_pack_declares_ownership_for_allele_mention_only():
    pack = resolve_curation_domain_pack_by_id("agr.alliance.allele")
    assert pack is not None
    registry = DomainPackValidationRegistry.from_domain_pack(pack)

    ref = CuratableObjectEnvelope(
        object_type="Reference",
        pending_ref_id="paper-reference-1",
        payload={"title": "Test paper"},
        metadata={"validation_history": {"target_id": "t-ref"}},
    )
    mention_1 = CuratableObjectEnvelope(
        object_type="AlleleMention",
        pending_ref_id="allele-mention-1",
        payload={"mention": {"text": "Il22tm1.1(icre)Stck/J"}},
        metadata={"validation_history": {"target_id": "t-mention-1"}},
    )
    mention_2 = CuratableObjectEnvelope(
        object_type="AlleleMention",
        pending_ref_id="allele-mention-2",
        payload={"mention": {"text": "KrasLSL-G12D"}},
        metadata={"validation_history": {"target_id": "t-mention-2"}},
    )
    assoc_1 = CuratableObjectEnvelope(
        object_type="AllelePaperEvidenceAssociation",
        pending_ref_id="assoc-1",
        payload={"association_kind": "allele_paper_evidence", "mention": "Il22tm1.1(icre)Stck/J"},
        object_refs=[
            ObjectRef(pending_ref_id="paper-reference-1", object_type="Reference"),
            ObjectRef(pending_ref_id="allele-mention-1", object_type="AlleleMention"),
        ],
        metadata={"validation_history": {"target_id": "t-assoc-1"}},
    )
    assoc_2 = CuratableObjectEnvelope(
        object_type="AllelePaperEvidenceAssociation",
        pending_ref_id="assoc-2",
        payload={"association_kind": "allele_paper_evidence", "mention": "KrasLSL-G12D"},
        object_refs=[
            ObjectRef(pending_ref_id="paper-reference-1", object_type="Reference"),
            ObjectRef(pending_ref_id="allele-mention-2", object_type="AlleleMention"),
        ],
        metadata={"validation_history": {"target_id": "t-assoc-2"}},
    )
    envelope = DomainEnvelope(
        envelope_id="env-allele-scope",
        domain_pack_id="agr.alliance.allele",
        extracted_objects=[ref, mention_1, mention_2, assoc_1, assoc_2],
    )
    matches = registry.match_bindings(envelope, states=[ValidationBindingState.ACTIVE])
    assert len(matches) == 2

    delegated = record_scope.delegated_matches_for_object(
        envelope,
        matches,
        "assoc-1",
        object_definitions=registry.object_definitions_by_type,
    )
    assert len(delegated) == 1
    match, parent_field_defs = delegated[0]
    assert match.binding.binding_id == "allele_mention_reference_validation"
    assert match.object_envelope.pending_ref_id == "allele-mention-1"
    assert {field.field_path for field in parent_field_defs} >= {
        "allele",
        "allele_identifier",
        "allele_label",
        "allele_taxon",
    }


def test_delegated_matches_preserve_list_element_matches_and_canonical_parent_ids():
    """Distinct list-element matches on a child are preserved, and parent alias collisions stay isolated."""
    parent_def = DomainPackObjectDefinition(
        object_type="ParentUnit",
        display_name="Parent unit",
        fields=[
            DomainPackFieldDefinition(
                field_path="resolved_terms",
                field_type=DomainPackFieldType.ARRAY,
                display_name="Resolved terms",
                metadata={"validation_result_binding_id": "term_element_binding"},
            )
        ],
    )
    object_definitions = {"ParentUnit": parent_def}

    child_a = CuratableObjectEnvelope(
        object_type="ChildTarget",
        object_id="child-a",
        payload={"terms": [{"curie": None}, {"curie": None}]},
        metadata={"validation_history": {"target_id": "t-child-a"}},
    )
    child_b = CuratableObjectEnvelope(
        object_type="ChildTarget",
        object_id="child-b",
        payload={"terms": [{"curie": None}]},
        metadata={"validation_history": {"target_id": "t-child-b"}},
    )
    # Parent A has object_id="alpha", pending_ref_id="shared"; Parent B has object_id="shared".
    parent_a = CuratableObjectEnvelope(
        object_type="ParentUnit",
        object_id="alpha",
        pending_ref_id="shared",
        payload={},
        object_refs=[ObjectRef(object_id="child-a", object_type="ChildTarget")],
        metadata={"validation_history": {"target_id": "t-parent-a"}},
    )
    parent_b = CuratableObjectEnvelope(
        object_type="ParentUnit",
        object_id="shared",
        payload={},
        object_refs=[ObjectRef(object_id="child-b", object_type="ChildTarget")],
        metadata={"validation_history": {"target_id": "t-parent-b"}},
    )

    @dataclass(frozen=True)
    class _ElemMatch:
        binding: _SyntheticBinding
        envelope: DomainEnvelope
        object_envelope: CuratableObjectEnvelope
        element_index: int

    for order in ([parent_a, parent_b], [parent_b, parent_a]):
        envelope = DomainEnvelope(
            envelope_id="env-elem",
            domain_pack_id="synthetic.elem",
            extracted_objects=[child_a, child_b, *order],
        )
        m_a0 = _ElemMatch(_SyntheticBinding("term_element_binding"), envelope, child_a, 0)
        m_a1 = _ElemMatch(_SyntheticBinding("term_element_binding"), envelope, child_a, 1)
        m_b0 = _ElemMatch(_SyntheticBinding("term_element_binding"), envelope, child_b, 0)
        matches = [m_a0, m_a1, m_b0]

        delegated_a = record_scope.delegated_matches_for_object(
            envelope, matches, "alpha", object_definitions=object_definitions
        )
        assert [m.element_index for m, _ in delegated_a] == [0, 1]

        delegated_b = record_scope.delegated_matches_for_object(
            envelope, matches, "shared", object_definitions=object_definitions
        )
        assert [(m.object_envelope.object_id, m.element_index) for m, _ in delegated_b] == [
            ("child-b", 0)
        ]

        with patch(
            "src.lib.validation_history.runtime.binding_target",
            side_effect=lambda _b, m: f"{m.object_envelope.object_id}:{m.element_index}",
        ):
            req_b, allow_b = record_scope.compile_matches(
                SimpleNamespace(),
                matches,
                {"shared"},
                envelope=envelope,
                object_definitions=object_definitions,
            )
            assert req_b == {"child-b:0"}
            assert allow_b == {"child-b:0"}
