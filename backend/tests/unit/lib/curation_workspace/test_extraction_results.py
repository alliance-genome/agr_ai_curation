"""Unit tests for extraction-result persistence helpers."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from src.lib.curation_workspace import extraction_results as module
from src.lib.curation_workspace.extraction_results import (
    ExtractionResultPayloadMismatchError,
    build_flow_extraction_idempotency_key,
    build_extraction_envelope_candidate,
    build_extraction_envelope_candidate_with_evidence,
    canonical_extraction_payload_hash,
    persist_inline_validated_extraction_result,
    persist_extraction_result,
    persist_extraction_results,
    persist_idempotent_extraction_results,
)
from src.schemas.curation_workspace import (
    CurationExtractionPersistenceRequest,
    CurationExtractionSourceKind,
)


def _sample_envelope_payload() -> dict:
    return {
        "adapter_key": "reference_adapter",
        "actor": "gene_expression_specialist",
        "destination": "gene_expression",
        "confidence": 0.92,
        "reasoning": "Structured extraction completed.",
        "items": [{"label": "notch"}],
        "raw_mentions": [{"mention": "Notch", "evidence": []}],
        "exclusions": [],
        "ambiguities": [],
        "run_summary": {
            "candidate_count": 2,
            "kept_count": 1,
            "excluded_count": 0,
            "ambiguous_count": 0,
            "warnings": [],
        },
    }


def _sample_legacy_envelope_payload() -> dict:
    payload = _sample_envelope_payload()
    payload.pop("adapter_key")
    return payload


def _sample_domain_envelope_payload() -> dict:
    return {
        "summary": "Domain-envelope extraction completed.",
        "curatable_objects": [
            {
                "object_type": "gene",
                "pending_ref_id": "gene-notch",
                "payload": {"mention": "notch", "normalized_symbol": "N"},
                "evidence_record_ids": ["evidence-notch"],
            }
        ],
        "metadata": {
            "evidence_records": [
                {
                    "evidence_record_id": "evidence-notch",
                    "entity": "notch",
                    "verified_quote": "notch was experimentally analyzed.",
                    "page": 4,
                    "section": "Results",
                    "chunk_id": "chunk-1",
                }
            ],
            "raw_mentions": [{"mention": "notch", "entity_type": "gene"}],
        },
        "run_summary": {
            "candidate_count": 1,
            "kept_count": 1,
            "excluded_count": 0,
            "ambiguous_count": 0,
            "warnings": [],
        },
    }


def _sample_persisted_domain_envelope_payload() -> dict:
    return {
        "envelope_id": "envelope-gene-notch",
        "domain_pack_id": "gene",
        "domain_pack_version": "0.1.0",
        "status": "extracted",
        "extracted_objects": [
            {
                "object_type": "gene_mention_evidence",
                "pending_ref_id": "gene-notch",
                "payload": {
                    "mention": "notch",
                    "gene_symbol": "N",
                    "primary_external_id": "FB:FBgn0004647",
                    "taxon": "NCBITaxon:7227",
                    "resolution_state": "resolved",
                    "lookup_outcome": "matched",
                    "validator_explanation": None,
                },
                "evidence_record_ids": ["evidence-notch"],
            }
        ],
        "validation_findings": [],
        "history": [],
        "metadata": {"validation_history": {"artifact_id": "unit-artifact", "session_id": "unit-run"}},
    }


class _NestedTransaction:
    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc, _traceback):
        return False


@pytest.fixture(autouse=True)
def _no_recorded_reads(monkeypatch):
    # The files-read and pending-supplement lookups run on PostgreSQL (persistence suite); these fakes record none.
    monkeypatch.setattr(module, "files_read_for_result", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(module, "read_pending_keys_for_result", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(module, "pending_supplements_for_document", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(module, "write_extraction_trace_event", lambda **_kwargs: None)


class _FakeSession:
    def __init__(
        self,
        *,
        fail_commit: bool = False,
        fail_flush: bool = False,
        existing_rows=None,
    ):
        self.fail_commit = fail_commit
        self.fail_flush = fail_flush
        self.existing_rows = list(existing_rows or [])
        self.added = None
        self.added_records = []
        self.commit_calls = 0
        self.flush_calls = 0
        self.refresh_calls = 0
        self.rollback_calls = 0
        self.closed = False
        self.execute_calls = 0
        self.begin_nested_calls = 0

    def add(self, record):
        self.added = record
        self.added_records.append(record)

    def execute(self, _statement):
        self.execute_calls += 1
        return _FakeExecuteRowsResult(self.existing_rows)

    def flush(self):
        self.flush_calls += 1
        if self.fail_flush:
            raise RuntimeError("db write failed")

    def begin_nested(self):
        self.begin_nested_calls += 1
        return _NestedTransaction()

    def commit(self):
        self.commit_calls += 1
        if self.fail_commit:
            raise RuntimeError("db write failed")

    def refresh(self, record):
        self.refresh_calls += 1
        record.id = uuid4()
        record.created_at = datetime.now(timezone.utc)

    def rollback(self):
        self.rollback_calls += 1

    def close(self):
        self.closed = True


class _RaceConflictSession:
    """Fake session that loses the unique-index race on insert.

    The pre-check idempotency lookup sees no row, the insert flush raises
    ``IntegrityError`` (the race winner committed first), and the post-rollback
    reload returns the existing row.
    """

    def __init__(self, *, race_winner_row):
        self._race_winner_row = race_winner_row
        self.added = None
        self.added_records = []
        self.flush_calls = 0
        self.commit_calls = 0
        self.refresh_calls = 0
        self.rollback_calls = 0
        self.execute_calls = 0
        self.closed = False
        self._insert_conflict_raised = False
        self.begin_nested_calls = 0

    def add(self, record):
        self.added = record
        self.added_records.append(record)

    def execute(self, _statement):
        self.execute_calls += 1
        # Before the conflict, the pre-check sees no existing row. After the
        # rollback, the reload sees the row the race winner committed.
        rows = [self._race_winner_row] if self._insert_conflict_raised else []
        return _FakeExecuteRowsResult(rows)

    def flush(self):
        self.flush_calls += 1
        if not self._insert_conflict_raised:
            self._insert_conflict_raised = True
            raise IntegrityError(
                "INSERT INTO curation_extraction_results",
                {},
                Exception("duplicate key value violates unique constraint"),
            )

    def begin_nested(self):
        self.begin_nested_calls += 1
        return _NestedTransaction()

    def commit(self):
        self.commit_calls += 1

    def refresh(self, record):
        self.refresh_calls += 1
        record.id = uuid4()
        record.created_at = datetime.now(timezone.utc)

    def rollback(self):
        self.rollback_calls += 1

    def close(self):
        self.closed = True


class _Field:
    def __init__(self, name=None):
        self.name = name

    def __eq__(self, _other):
        if self.name is None:
            return True
        return _FilterCondition(field_name=self.name, operator="eq", value=_other)

    def in_(self, values):
        if self.name is None:
            return True
        return _FilterCondition(field_name=self.name, operator="in", value=tuple(values))

    def notin_(self, values):
        if self.name is None:
            return True
        return _FilterCondition(field_name=self.name, operator="not_in", value=tuple(values))

    def asc(self):
        if self.name is None:
            return self
        return _SortField(self.name)


class _FilterCondition:
    def __init__(self, *, field_name, operator, value):
        self.field_name = field_name
        self.operator = operator
        self.value = value


class _SortField:
    def __init__(self, field_name):
        self.field_name = field_name


class _FakeSelectStatement:
    def __init__(self):
        self.conditions = []
        self.order_fields = []

    def order_by(self, *fields):
        self.order_fields.extend(fields)
        return self

    def where(self, *conditions):
        self.conditions.extend(conditions)
        return self


class _FakeScalarResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class _FakeExecuteRowsResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return _FakeScalarResult(self._rows)


class _FakeExecuteResult:
    def __init__(self, rows, statement):
        self._rows = rows
        self._statement = statement

    def scalars(self):
        rows = list(self._rows)
        for condition in self._statement.conditions:
            if condition.operator == "eq":
                rows = [
                    row
                    for row in rows
                    if getattr(row, condition.field_name) == condition.value
                ]
            elif condition.operator == "in":
                rows = [
                    row
                    for row in rows
                    if getattr(row, condition.field_name) in condition.value
                ]
            elif condition.operator == "not_in":
                rows = [
                    row
                    for row in rows
                    if getattr(row, condition.field_name) not in condition.value
                ]
            else:
                raise AssertionError(f"Unsupported operator in fake select evaluator: {condition.operator}")

        for sort_field in reversed(self._statement.order_fields):
            rows.sort(key=lambda row: getattr(row, sort_field.field_name))

        return _FakeScalarResult(rows)


class _FakeSelectSession:
    def __init__(self, rows):
        self._rows = rows
        self.closed = False
        self.execute_calls = 0
        self.last_statement = None

    def execute(self, statement):
        self.execute_calls += 1
        self.last_statement = statement
        return _FakeExecuteResult(self._rows, statement)

    def close(self):
        self.closed = True


def _fake_select_model():
    return SimpleNamespace(
        origin_session_id=_Field("origin_session_id"),
        user_id=_Field("user_id"),
        source_kind=_Field("source_kind"),
        document_id=_Field("document_id"),
        agent_key=_Field("agent_key"),
        created_at=_Field("created_at"),
        id=_Field("id"),
    )


def _record_row(**overrides):
    payload = {
        "id": 1,
        "document_id": uuid4(),
        "adapter_key": "reference_adapter",
        "agent_key": "disease_extractor",
        "source_kind": CurationExtractionSourceKind.CHAT,
        "origin_session_id": "session-1",
        "trace_id": "trace-1",
        "flow_run_id": None,
        "user_id": "user-1",
        "candidate_count": 1,
        "conversation_summary": "summary",
        "payload_json": _sample_envelope_payload(),
        "created_at": datetime(2026, 3, 21, 0, 0, tzinfo=timezone.utc),
        "extraction_metadata": {},
        "files_read": None,
    }
    payload.update(overrides)
    return SimpleNamespace(**payload)


def test_build_extraction_envelope_candidate_parses_json_tool_output(monkeypatch):
    monkeypatch.setattr(
        module,
        "_get_agent_curation_metadata",
        lambda _agent_key: {
            "adapter_key": "gene",
            "launchable": True,
        },
    )
    candidate = build_extraction_envelope_candidate(
        json.dumps(_sample_envelope_payload()),
        agent_key="gene-expression",
        conversation_summary="Extract gene expression findings",
        metadata={"tool_name": "ask_gene_expression_specialist"},
    )

    assert candidate is not None
    assert candidate.agent_key == "gene-expression"
    assert candidate.adapter_key == "gene"
    assert candidate.candidate_count == 2
    assert candidate.payload_json["items"] == [{"label": "notch"}]
    assert candidate.metadata["tool_name"] == "ask_gene_expression_specialist"
    assert candidate.metadata["envelope_actor"] == "gene_expression_specialist"
    assert candidate.metadata["envelope_destination"] == "gene_expression"


def test_build_extraction_envelope_candidate_prefers_explicit_adapter_key_over_agent_metadata(
    monkeypatch,
):
    monkeypatch.setattr(
        module,
        "_get_agent_curation_metadata",
        lambda _agent_key: {
            "adapter_key": "gene",
            "launchable": True,
        },
    )
    candidate = build_extraction_envelope_candidate(
        json.dumps(_sample_envelope_payload()),
        agent_key="gene-expression",
        adapter_key="caller_adapter",
    )

    assert candidate is not None
    assert candidate.adapter_key == "caller_adapter"


def test_build_extraction_envelope_candidate_with_evidence_prefers_candidate_payload_for_evidence(
    monkeypatch,
):
    observed_payloads = []

    monkeypatch.setattr(
        module,
        "_get_agent_curation_metadata",
        lambda _agent_key: {
            "adapter_key": "gene",
            "launchable": True,
        },
    )
    monkeypatch.setattr(
        module,
        "extract_evidence_records_from_structured_result",
        lambda payload, **_kwargs: observed_payloads.append(payload) or [{"entity": "notch"}],
    )

    raw_output = json.dumps(_sample_envelope_payload())
    candidate, evidence_metadata = build_extraction_envelope_candidate_with_evidence(
        raw_output,
        agent_key="gene-expression",
        conversation_summary="Extract gene expression findings",
    )

    assert candidate is not None
    assert observed_payloads == [candidate.payload_json]
    assert evidence_metadata["evidence_count"] == 1
    assert evidence_metadata["evidence_records"] == [{"entity": "notch"}]


def test_build_extraction_envelope_candidate_accepts_domain_envelope_curatable_objects():
    candidate, evidence_metadata = build_extraction_envelope_candidate_with_evidence(
        json.dumps(_sample_domain_envelope_payload()),
        agent_key="gene_extractor",
        adapter_key="gene",
        conversation_summary="Extract domain-envelope gene findings",
    )

    assert candidate is not None
    assert candidate.agent_key == "gene_extractor"
    assert candidate.adapter_key == "gene"
    assert candidate.candidate_count == 1
    assert candidate.payload_json["curatable_objects"][0]["pending_ref_id"] == "gene-notch"
    assert evidence_metadata["evidence_count"] == 1
    assert evidence_metadata["evidence_records"][0]["evidence_record_id"] == "evidence-notch"


def test_build_extraction_envelope_candidate_leaves_non_alliance_payload_assumptions_alone():
    payload = _sample_domain_envelope_payload()
    payload["curatable_objects"] = [
        {
            "object_type": "gene_mention_evidence",
            "pending_ref_id": "gene-mention-evidence-SB225002",
            "payload": {
                "mention": "SB225002",
                "species": "Danio rerio",
                "taxon_hint": "NCBITaxon:7955",
                "data_provider_hint": "ZFIN",
                "evidence_record_id": "evidence-sb225002",
            },
            "evidence_record_ids": ["evidence-sb225002"],
        },
        {
            "object_type": "PhenotypeAnnotation",
            "pending_ref_id": "phenotype-annotation-1",
            "payload": {
                "phenotype_terms": [
                    {
                        "label": "boundary disruptions",
                        "ontology_lookup_hint": {
                            "taxon_id": "NCBITaxon:7955",
                            "evidence_record_id": "evidence-phenotype",
                        },
                    }
                ],
            },
            "evidence_record_ids": ["evidence-phenotype"],
        },
    ]
    payload["metadata"]["evidence_records"] = [
        {
            "evidence_record_id": "evidence-sb225002",
            "entity": "SB225002",
            "verified_quote": "SB225002 caused boundary disruptions.",
            "page": 1,
            "section": "Results",
            "chunk_id": "chunk-sb225002",
        },
        {
            "evidence_record_id": "evidence-phenotype",
            "entity": "phenotype",
            "verified_quote": "Boundary disruptions were observed.",
            "page": 1,
            "section": "Results",
            "chunk_id": "chunk-phenotype",
        },
    ]

    candidate = build_extraction_envelope_candidate(
        json.dumps(payload),
        agent_key="demo_extractor",
        adapter_key="demo",
        conversation_summary="Extract neutral demo evidence.",
    )

    assert candidate is not None
    objects = candidate.payload_json["curatable_objects"]
    assert [obj["pending_ref_id"] for obj in objects] == [
        "gene-mention-evidence-SB225002",
        "phenotype-annotation-1",
    ]
    assert "exclusions" not in candidate.payload_json["metadata"]
    assert [obj["object_type"] for obj in objects] == [
        "gene_mention_evidence",
        "PhenotypeAnnotation",
    ]
    assert candidate.payload_json["run_summary"]["warnings"] == []


def test_build_extraction_envelope_candidate_accepts_persisted_domain_envelope_shape():
    candidate = build_extraction_envelope_candidate(
        json.dumps(_sample_persisted_domain_envelope_payload()),
        agent_key="gene_extractor",
        adapter_key="gene",
        conversation_summary="Validated chat-time gene envelope",
    )

    assert candidate is not None
    assert candidate.agent_key == "gene_extractor"
    assert candidate.adapter_key == "gene"
    assert candidate.candidate_count == 1
    assert candidate.payload_json["envelope_id"] == "envelope-gene-notch"
    assert candidate.payload_json["extracted_objects"][0]["payload"]["primary_external_id"] == (
        "FB:FBgn0004647"
    )


def test_build_extraction_envelope_candidate_preserves_caller_adapter_when_envelope_omits_one(
    monkeypatch,
):
    monkeypatch.setattr(
        module,
        "_get_agent_curation_metadata",
        lambda _agent_key: {
            "adapter_key": None,
            "launchable": False,
        },
    )
    candidate = build_extraction_envelope_candidate(
        json.dumps(_sample_legacy_envelope_payload()),
        agent_key="gene-expression",
        adapter_key="caller_adapter",
    )

    assert candidate is not None
    assert candidate.adapter_key == "caller_adapter"


def test_build_extraction_envelope_candidate_returns_none_for_non_launchable_agents(
    monkeypatch,
):
    monkeypatch.setattr(
        module,
        "_get_agent_curation_metadata",
        lambda _agent_key: {
            "adapter_key": None,
            "launchable": False,
        },
    )
    candidate = build_extraction_envelope_candidate(
        json.dumps(
            {
                "genes": [{"mention": "tinman"}],
                "items": [{"label": "tinman"}],
                "raw_mentions": [{"mention": "tinman", "evidence": []}],
                "exclusions": [],
                "ambiguities": [],
                "run_summary": {
                    "candidate_count": 1,
                    "kept_count": 1,
                    "excluded_count": 0,
                    "ambiguous_count": 0,
                    "warnings": [],
                },
            }
        ),
        agent_key="gene_extractor",
    )

    assert candidate is None


def test_build_extraction_envelope_candidate_raises_when_agent_metadata_lookup_fails(monkeypatch):
    monkeypatch.setattr(
        "src.lib.agent_studio.catalog_service.get_agent_metadata",
        lambda _agent_key: (_ for _ in ()).throw(RuntimeError("catalog unavailable")),
    )

    with pytest.raises(RuntimeError, match="catalog unavailable"):
        build_extraction_envelope_candidate(
            json.dumps(_sample_envelope_payload()),
            agent_key="gene-expression",
        )


def test_build_extraction_envelope_candidate_ignores_non_extraction_payload():
    candidate = build_extraction_envelope_candidate(
        json.dumps({"file_id": "file-1", "filename": "export.csv"}),
        agent_key="gene-expression",
    )

    assert candidate is None


def test_persist_extraction_result_writes_record_and_returns_schema():
    session = _FakeSession()
    request = CurationExtractionPersistenceRequest(
        document_id=str(uuid4()),
        adapter_key="gene_expression",
        agent_key="gene-expression",
        source_kind=CurationExtractionSourceKind.CHAT,
        origin_session_id="session-1",
        trace_id="trace-1",
        user_id="user-1",
        candidate_count=2,
        conversation_summary="Extract gene expression findings",
        payload_json=_sample_envelope_payload(),
        metadata={"tool_name": "ask_gene_expression_specialist"},
    )

    response = persist_extraction_result(request, db=session)

    assert session.added is not None
    assert session.commit_calls == 0
    assert session.flush_calls == 1
    assert session.refresh_calls == 1
    assert session.rollback_calls == 0
    assert str(session.added.document_id) == request.document_id
    assert session.added.agent_key == "gene-expression"
    assert session.added.source_kind is CurationExtractionSourceKind.CHAT
    assert session.added.extraction_metadata == {"tool_name": "ask_gene_expression_specialist"}
    assert response.extraction_result.document_id == request.document_id
    assert response.extraction_result.agent_key == "gene-expression"
    assert response.extraction_result.metadata == {"tool_name": "ask_gene_expression_specialist"}


def test_persist_extraction_result_sanitizes_nul_characters_before_persisting():
    session = _FakeSession()
    request = CurationExtractionPersistenceRequest(
        document_id=str(uuid4()),
        adapter_key="reference_adapter",
        agent_key="gene_extractor",
        source_kind=CurationExtractionSourceKind.CHAT,
        candidate_count=1,
        conversation_summary="Focus gene\x00 summary",
        payload_json={
            "items": [
                {
                    "gene": "wg\x00",
                    "evidence": {
                        "snippet": "266 \x00b1 51 fmoles",
                        "nested": ["ok", "bad\x00value"],
                    },
                }
            ],
            "raw_mentions": [],
            "exclusions": [],
            "ambiguities": [],
            "run_summary": {"candidate_count": 1},
            "bad\x00key": "value\x00",
        },
        metadata={
            "tool_name": "ask_gene_extractor_specialist",
            "evidence_preview": "A\x00B",
        },
    )

    response = persist_extraction_result(request, db=session)

    assert session.added is not None
    assert session.added.conversation_summary == "Focus gene summary"
    assert session.added.payload_json["items"][0]["gene"] == "wg"
    assert session.added.payload_json["items"][0]["evidence"]["snippet"] == "266 b1 51 fmoles"
    assert session.added.payload_json["items"][0]["evidence"]["nested"] == ["ok", "badvalue"]
    assert session.added.payload_json["badkey"] == "value"
    assert session.added.extraction_metadata == {
        "tool_name": "ask_gene_extractor_specialist",
        "evidence_preview": "AB",
    }
    assert response.extraction_result.metadata["evidence_preview"] == "AB"


def test_persist_extraction_result_leaves_flush_error_for_caller_rollback():
    session = _FakeSession(fail_flush=True)
    request = CurationExtractionPersistenceRequest(
        document_id=str(uuid4()),
        adapter_key="gene",
        agent_key="gene-expression",
        source_kind=CurationExtractionSourceKind.FLOW,
        payload_json=_sample_envelope_payload(),
    )

    with pytest.raises(RuntimeError, match="db write failed"):
        persist_extraction_result(request, db=session)

    assert session.commit_calls == 0
    assert session.flush_calls == 1
    assert session.rollback_calls == 0
    assert session.refresh_calls == 0


def test_a_new_extraction_row_may_not_carry_values_without_resolution_state():
    """Core review S2: only a record stored before the contract reads as legacy, so a new
    row whose declared value records no state is refused before anything is written."""

    session = _FakeSession()
    payload = _sample_persisted_domain_envelope_payload()
    for key in ("resolution_state", "lookup_outcome", "validator_explanation"):
        payload["extracted_objects"][0]["payload"].pop(key)
    request = CurationExtractionPersistenceRequest(
        document_id=str(uuid4()),
        adapter_key="gene",
        agent_key="gene",
        source_kind=CurationExtractionSourceKind.CHAT,
        payload_json=payload,
    )

    with pytest.raises(
        ValueError,
        match="gene_mention_evidence.<object root> records no resolution state",
    ):
        persist_extraction_result(request, db=session)

    assert session.added is None
    assert session.flush_calls == 0


@pytest.mark.parametrize("canonical_objects", [None, []])
def test_empty_canonical_list_cannot_hide_stateless_extractor_objects(canonical_objects):
    session = _FakeSession()
    payload = _sample_persisted_domain_envelope_payload()
    objects = payload["extracted_objects"]
    for key in ("resolution_state", "lookup_outcome", "validator_explanation"):
        objects[0]["payload"].pop(key)
    payload["curatable_objects"] = objects
    payload["extracted_objects"] = canonical_objects
    request = CurationExtractionPersistenceRequest(
        document_id=str(uuid4()), adapter_key="gene", agent_key="gene",
        source_kind=CurationExtractionSourceKind.CHAT, payload_json=payload,
    )
    with pytest.raises(ValueError, match="records no resolution state"):
        persist_extraction_result(request, db=session)
    assert session.added is None
    assert session.flush_calls == 0


def test_persist_inline_validated_extraction_result_creates_idempotent_row():
    session = _FakeSession()
    builder_finalization = SimpleNamespace(
        summary=lambda: {
            "builder_run_id": "trace-1",
            "builder_invocation_id": "builder-invocation-1",
            "candidate_ids": ["candidate-1"],
            "source_candidate_ids": ["source-candidate-1"],
        }
    )

    response = persist_inline_validated_extraction_result(
        payload_json=_sample_persisted_domain_envelope_payload(),
        document_id=str(uuid4()),
        agent_key="gene",
        adapter_key="gene",
        tool_name="ask_gene_specialist",
        source_kind=CurationExtractionSourceKind.CHAT,
        origin_session_id="session-1",
        trace_id="trace-1",
        user_id="user-1",
        builder_finalization=builder_finalization,
        db=session,
    )

    assert len(session.added_records) == 1
    assert session.flush_calls == 1
    assert session.begin_nested_calls == 1
    assert session.commit_calls == 0
    assert session.rollback_calls == 0
    assert session.added.idempotency_key == response.idempotency_key
    assert session.added.payload_hash == response.payload_hash
    assert session.added.extraction_metadata["persistence_phase"] == (
        "inline_validated_extraction"
    )
    assert session.added.extraction_metadata["builder_finalization"][
        "builder_invocation_id"
    ] == "builder-invocation-1"
    assert response.created_new is True
    assert response.result_ref == f"extraction-result:{response.extraction_result_id}"


def test_persist_inline_validated_extraction_result_reloads_existing_idempotent_row():
    existing_id = uuid4()
    document_id = uuid4()
    existing = SimpleNamespace(
        id=existing_id,
        files_read=None,
        document_id=document_id,
        adapter_key="gene",
        agent_key="gene",
        source_kind=CurationExtractionSourceKind.CHAT,
        origin_session_id="session-1",
        trace_id="trace-1",
        flow_run_id=None,
        user_id="user-1",
        candidate_count=1,
        conversation_summary=None,
        payload_json=_sample_persisted_domain_envelope_payload(),
        idempotency_key="inline-extraction:existing",
        payload_hash=canonical_extraction_payload_hash(module._validated_inline_domain_envelope_payload(_sample_persisted_domain_envelope_payload())),
        extraction_metadata={"persistence_phase": "inline_validated_extraction"},
        created_at=datetime.now(timezone.utc),
    )
    session = _FakeSession(existing_rows=[existing])

    response = persist_inline_validated_extraction_result(
        payload_json=_sample_persisted_domain_envelope_payload(),
        document_id=str(document_id),
        agent_key="gene",
        adapter_key="gene",
        tool_name="ask_gene_specialist",
        source_kind=CurationExtractionSourceKind.CHAT,
        origin_session_id="session-1",
        trace_id="trace-1",
        user_id="user-1",
        builder_finalization={
            "builder_run_id": "trace-1",
            "builder_invocation_id": "builder-invocation-1",
        },
        db=session,
    )

    assert response.created_new is False
    assert response.extraction_result_id == str(existing_id)
    assert response.result_ref == f"extraction-result:{existing_id}"
    assert session.added_records == []
    assert session.flush_calls == 0


def test_persist_inline_validated_extraction_result_rejects_legacy_row_sources():
    with pytest.raises(ValueError, match="strict canonical domain envelope"):
        persist_inline_validated_extraction_result(
            payload_json=_sample_envelope_payload(),
            document_id=str(uuid4()),
            agent_key="gene",
            adapter_key="gene",
            tool_name="ask_gene_specialist",
            source_kind=CurationExtractionSourceKind.CHAT,
            origin_session_id="session-1",
            trace_id="trace-1",
            user_id="user-1",
            builder_finalization={
                "builder_run_id": "trace-1",
                "builder_invocation_id": "builder-invocation-1",
            },
            db=_FakeSession(),
        )


def test_persist_inline_validated_extraction_result_rejects_invalid_domain_envelope():
    session = _FakeSession()
    payload = _sample_persisted_domain_envelope_payload()
    payload["validation_findings"] = [
        {
            "severity": "error",
            "status": "open",
            "code": "domain_pack.unknown_ref",
            "message": "Finding points at an object that is not in extracted_objects.",
            "object_ref": {
                "pending_ref_id": "missing-object",
                "object_type": "gene_mention_evidence",
            },
        }
    ]

    with pytest.raises(
        ValueError,
        match="DomainEnvelope schema validation failed",
    ) as exc_info:
        persist_inline_validated_extraction_result(
            payload_json=payload,
            document_id=str(uuid4()),
            agent_key="gene",
            adapter_key="gene",
            tool_name="ask_gene_specialist",
            source_kind=CurationExtractionSourceKind.CHAT,
            origin_session_id="session-1",
            trace_id="trace-1",
            user_id="user-1",
            builder_finalization={
                "builder_run_id": "trace-1",
                "builder_invocation_id": "builder-invocation-1",
            },
            db=session,
        )

    assert "missing-object" in str(exc_info.value)
    assert session.added_records == []
    assert session.flush_calls == 0


def test_persist_inline_validated_extraction_result_reloads_after_insert_conflict():
    """The unique-index race loser rolls back and returns the race winner's row."""

    document_id = uuid4()
    existing_id = uuid4()
    builder_finalization = {
        "builder_run_id": "trace-1",
        "builder_invocation_id": "builder-invocation-1",
    }
    race_winner_row = SimpleNamespace(
        id=existing_id,
        files_read=None,
        document_id=document_id,
        adapter_key="gene",
        agent_key="gene",
        source_kind=CurationExtractionSourceKind.CHAT,
        origin_session_id="session-1",
        trace_id="trace-1",
        flow_run_id=None,
        user_id="user-1",
        candidate_count=1,
        conversation_summary=None,
        payload_json=_sample_persisted_domain_envelope_payload(),
        idempotency_key="inline-extraction:race-winner",
        payload_hash=canonical_extraction_payload_hash(module._validated_inline_domain_envelope_payload(_sample_persisted_domain_envelope_payload())),
        extraction_metadata={"persistence_phase": "inline_validated_extraction"},
        created_at=datetime.now(timezone.utc),
    )
    session = _RaceConflictSession(race_winner_row=race_winner_row)

    response = persist_inline_validated_extraction_result(
        payload_json=_sample_persisted_domain_envelope_payload(),
        document_id=str(document_id),
        agent_key="gene",
        adapter_key="gene",
        tool_name="ask_gene_specialist",
        source_kind=CurationExtractionSourceKind.CHAT,
        origin_session_id="session-1",
        trace_id="trace-1",
        user_id="user-1",
        builder_finalization=builder_finalization,
        db=session,
    )

    # The race loser attempted exactly one insert in a savepoint and did not
    # roll back unrelated work in the caller's transaction.
    assert len(session.added_records) == 1
    assert session.flush_calls == 1
    assert session.rollback_calls == 0
    assert session.begin_nested_calls == 1
    assert session.refresh_calls == 0
    # Pre-check lookup (empty) + post-rollback reload (race winner) = 2 lookups.
    assert session.execute_calls == 2
    # The returned row is the existing race winner, flagged as not newly created.
    assert response.created_new is False
    assert response.extraction_result_id == str(existing_id)
    assert response.result_ref == f"extraction-result:{existing_id}"


def test_persist_inline_validated_extraction_result_retains_non_fatal_validator_finding():
    """A non-fatal ``validator_error`` finding survives into the persisted payload."""

    session = _FakeSession()
    payload = _sample_persisted_domain_envelope_payload()
    payload["validation_findings"] = [
        {
            "severity": "warning",
            "status": "open",
            "code": "domain_pack.validator_error",
            "message": "Allele validator could not be run for the target.",
            "object_ref": {
                "pending_ref_id": "gene-notch",
                "object_type": "gene_mention_evidence",
            },
            "details": {"fatal": False},
        }
    ]

    response = persist_inline_validated_extraction_result(
        payload_json=payload,
        document_id=str(uuid4()),
        agent_key="gene",
        adapter_key="gene",
        tool_name="ask_gene_specialist",
        source_kind=CurationExtractionSourceKind.CHAT,
        origin_session_id="session-1",
        trace_id="trace-1",
        user_id="user-1",
        builder_finalization={
            "builder_run_id": "trace-1",
            "builder_invocation_id": "builder-invocation-1",
        },
        db=session,
    )

    assert response.created_new is True
    persisted_findings = session.added.payload_json["validation_findings"]
    assert len(persisted_findings) == 1
    finding = persisted_findings[0]
    assert finding["code"] == "domain_pack.validator_error"
    assert finding["severity"] == "warning"
    assert finding["details"]["fatal"] is False
    # The persistence-layer response payload also carries the surviving finding.
    response_findings = response.extraction_result.payload_json["validation_findings"]
    assert response_findings == persisted_findings


def test_persist_extraction_results_flushes_all_records_on_shared_session():
    session = _FakeSession()
    requests = [
        CurationExtractionPersistenceRequest(
            document_id=str(uuid4()),
            adapter_key="gene",
            agent_key="gene-expression",
            source_kind=CurationExtractionSourceKind.CHAT,
            payload_json=_sample_envelope_payload(),
        ),
        CurationExtractionPersistenceRequest(
            document_id=str(uuid4()),
            adapter_key="pdf",
            agent_key="pdf-extraction",
            source_kind=CurationExtractionSourceKind.FLOW,
            payload_json=_sample_envelope_payload(),
        ),
    ]

    responses = persist_extraction_results(requests, db=session)

    assert len(session.added_records) == 2
    assert session.commit_calls == 0
    assert session.flush_calls == 1
    assert session.refresh_calls == 2
    assert session.rollback_calls == 0
    assert len(responses) == 2
    assert responses[0].extraction_result.agent_key == "gene-expression"
    assert responses[1].extraction_result.agent_key == "pdf-extraction"


def test_persist_extraction_results_commits_when_helper_owns_session(monkeypatch):
    session = _FakeSession()
    monkeypatch.setattr(module, "SessionLocal", lambda: session)
    requests = [
        CurationExtractionPersistenceRequest(
            document_id=str(uuid4()),
            adapter_key="gene",
            agent_key="gene-expression",
            source_kind=CurationExtractionSourceKind.CHAT,
            payload_json=_sample_envelope_payload(),
        ),
        CurationExtractionPersistenceRequest(
            document_id=str(uuid4()),
            adapter_key="pdf",
            agent_key="pdf-extraction",
            source_kind=CurationExtractionSourceKind.FLOW,
            payload_json=_sample_envelope_payload(),
        ),
    ]

    responses = persist_extraction_results(requests)

    assert len(session.added_records) == 2
    assert session.commit_calls == 1
    assert session.flush_calls == 0
    assert session.refresh_calls == 2
    assert session.rollback_calls == 0
    assert session.closed is True
    assert len(responses) == 2


def test_persist_extraction_results_leaves_shared_session_rollback_to_caller():
    session = _FakeSession(fail_flush=True)
    requests = [
        CurationExtractionPersistenceRequest(
            document_id=str(uuid4()),
            adapter_key="gene",
            agent_key="gene-expression",
            source_kind=CurationExtractionSourceKind.CHAT,
            payload_json=_sample_envelope_payload(),
        ),
        CurationExtractionPersistenceRequest(
            document_id=str(uuid4()),
            adapter_key="pdf",
            agent_key="pdf-extraction",
            source_kind=CurationExtractionSourceKind.FLOW,
            payload_json=_sample_envelope_payload(),
        ),
    ]

    with pytest.raises(RuntimeError, match="db write failed"):
        persist_extraction_results(requests, db=session)

    assert len(session.added_records) == 2
    assert session.commit_calls == 0
    assert session.flush_calls == 1
    assert session.rollback_calls == 0
    assert session.refresh_calls == 0


def _flow_persistence_request(
    *,
    idempotency_key: str = "flow-extraction:key-1",
    payload_json: dict | None = None,
    payload_hash: str | None = None,
) -> CurationExtractionPersistenceRequest:
    payload = payload_json or _sample_envelope_payload()
    return CurationExtractionPersistenceRequest(
        document_id=str(uuid4()),
        adapter_key="gene",
        agent_key="gene-expression",
        source_kind=CurationExtractionSourceKind.FLOW,
        origin_session_id="session-1",
        flow_run_id="flow-run-1",
        user_id="user-1",
        payload_json=payload,
        idempotency_key=idempotency_key,
        payload_hash=payload_hash or canonical_extraction_payload_hash(payload),
    )


def _execution_receipt():
    from src.schemas.agent_execution_revision import AgentExecutionReceipt
    return AgentExecutionReceipt(
        agent_id=uuid4(), agent_key="ca_fixture", agent_revision_id=uuid4(), revision=1,
        fingerprint="sha256:" + "a" * 64,
        output_contract={"output_state": "structured_extraction", "output_mode": "unprofiled_generic"},
    )


def test_extraction_receipt_is_persisted_with_normalized_fk_and_roundtrips():
    receipt = _execution_receipt()
    request = _flow_persistence_request().model_copy(update={"agent_key": receipt.agent_key, "execution_receipt": receipt})
    session = _FakeSession()
    response = persist_idempotent_extraction_results([request], db=session)[0]
    assert session.added.agent_revision_id == receipt.agent_revision_id
    assert session.added.execution_receipt == receipt.model_dump(mode="json")
    assert response.extraction_result.execution_receipt == receipt


@pytest.mark.parametrize("existing_row", [False, True])
def test_same_payload_different_receipt_cannot_reuse_idempotency_identity(existing_row):
    receipt = _execution_receipt()
    first = _flow_persistence_request().model_copy(update={"agent_key": receipt.agent_key, "execution_receipt": receipt})
    second = first.model_copy(update={"execution_receipt": receipt.model_copy(update={"agent_revision_id": uuid4(), "revision": 2})})
    record = module._build_extraction_result_record(first, session=_FakeSession())
    session = _FakeSession(existing_rows=[record] if existing_row else [])
    with pytest.raises(ExtractionResultPayloadMismatchError, match="different execution receipt"):
        persist_idempotent_extraction_results([second] if existing_row else [first, second], db=session)
    assert session.added_records == []


def test_candidate_retains_full_receipt_and_rejects_other_agent_identity():
    receipt = _execution_receipt()
    candidate = build_extraction_envelope_candidate(_sample_envelope_payload(), agent_key=receipt.agent_key,
        adapter_key="gene", execution_receipt=receipt.model_dump(mode="json"))
    assert candidate.execution_receipt == receipt
    with pytest.raises(ValueError, match="producing custom agent"):
        build_extraction_envelope_candidate(_sample_envelope_payload(), agent_key="ca_other",
            adapter_key="gene", execution_receipt=receipt)


def test_flow_idempotency_key_is_stable_and_source_scoped():
    key_material = {
        "document_id": "11111111-1111-1111-1111-111111111111",
        "user_id": "user-1",
        "origin_session_id": "session-1",
        "flow_run_id": "flow-run-1",
        "adapter_key": "gene",
        "agent_key": "gene-extractor",
        "source_kind": CurationExtractionSourceKind.FLOW,
        "candidate_identity": "flow-1:1:ask_gene_extractor_specialist:gene-extractor",
    }

    first = build_flow_extraction_idempotency_key(**key_material)
    retry = build_flow_extraction_idempotency_key(**dict(reversed(key_material.items())))
    different_user = build_flow_extraction_idempotency_key(
        **{**key_material, "user_id": "user-2"}
    )

    assert first == retry
    assert first.startswith("flow-extraction:")
    assert different_user != first


def test_idempotent_batch_deduplicates_same_call_keys_in_first_seen_order():
    session = _FakeSession()
    first = _flow_persistence_request(idempotency_key="flow-extraction:first")
    duplicate = first.model_copy(deep=True)
    second = _flow_persistence_request(idempotency_key="flow-extraction:second")

    responses = persist_idempotent_extraction_results(
        [first, duplicate, second],
        db=session,
    )

    assert len(responses) == 2
    assert len(session.added_records) == 2
    assert session.begin_nested_calls == 2
    assert [response.extraction_result.idempotency_key for response in responses] == [
        "flow-extraction:first",
        "flow-extraction:second",
    ]


def test_idempotent_batch_rejects_same_call_payload_mismatch_before_writing():
    session = _FakeSession()
    first = _flow_persistence_request(idempotency_key="flow-extraction:conflict")
    assert isinstance(first.payload_json, dict)
    incompatible_payload = {**first.payload_json, "items": [{"label": "wingless"}]}
    incompatible = first.model_copy(
        update={
            "payload_json": incompatible_payload,
            "payload_hash": canonical_extraction_payload_hash(incompatible_payload),
        },
    )

    with pytest.raises(
        ExtractionResultPayloadMismatchError,
        match="idempotency payload mismatch.*flow-extraction:conflict",
    ):
        persist_idempotent_extraction_results([first, incompatible], db=session)

    assert session.added_records == []
    assert session.flush_calls == 0


def test_idempotent_batch_reuses_authoritative_row_and_detects_mismatch():
    request = _flow_persistence_request(idempotency_key="flow-extraction:existing")
    existing = _record_row(
        id=uuid4(),
        document_id=request.document_id,
        agent_key=request.agent_key,
        source_kind=request.source_kind,
        origin_session_id=request.origin_session_id,
        flow_run_id=request.flow_run_id,
        user_id=request.user_id,
        payload_json=request.payload_json,
        idempotency_key=request.idempotency_key,
        payload_hash=request.payload_hash,
    )
    session = _FakeSession(existing_rows=[existing])

    responses = persist_idempotent_extraction_results([request], db=session)

    assert responses[0].extraction_result.extraction_result_id == str(existing.id)
    assert session.added_records == []

    assert isinstance(request.payload_json, dict)
    incompatible_payload = {**request.payload_json, "items": [{"label": "wingless"}]}
    mismatch = request.model_copy(
        update={
            "payload_json": incompatible_payload,
            "payload_hash": canonical_extraction_payload_hash(incompatible_payload),
        }
    )
    with pytest.raises(ExtractionResultPayloadMismatchError):
        persist_idempotent_extraction_results([mismatch], db=session)


def test_list_extraction_results_returns_empty_for_invalid_document_id(monkeypatch, caplog):
    session = _FakeSelectSession(rows=[])

    monkeypatch.setattr(module, "CurationExtractionResultRecordModel", _fake_select_model())
    monkeypatch.setattr(module, "select", lambda _model: _FakeSelectStatement())

    with caplog.at_level("WARNING"):
        results = module.list_extraction_results(
            origin_session_id="session-1",
            user_id="user-1",
            source_kind=CurationExtractionSourceKind.CHAT,
            document_id="not-a-uuid",
            db=session,
        )

    assert results == []
    assert session.execute_calls == 0
    assert "Ignoring invalid document_id filter" in caplog.text


def test_list_extraction_results_applies_filters_and_ordering(monkeypatch):
    document_id = uuid4()
    kept_first = _record_row(
        id=1,
        document_id=document_id,
        created_at=datetime(2026, 3, 21, 0, 1, tzinfo=timezone.utc),
    )
    kept_second = _record_row(
        id=3,
        document_id=document_id,
        created_at=datetime(2026, 3, 21, 0, 2, tzinfo=timezone.utc),
        extraction_metadata={"tool_name": "ask_disease_specialist"},
    )
    rows = [
        _record_row(
            id=7,
            document_id=document_id,
            origin_session_id="other-session",
            created_at=datetime(2026, 3, 21, 0, 7, tzinfo=timezone.utc),
        ),
        _record_row(
            id=6,
            document_id=document_id,
            user_id="user-2",
            created_at=datetime(2026, 3, 21, 0, 6, tzinfo=timezone.utc),
        ),
        _record_row(
            id=5,
            document_id=document_id,
            source_kind=CurationExtractionSourceKind.FLOW,
            created_at=datetime(2026, 3, 21, 0, 5, tzinfo=timezone.utc),
        ),
        _record_row(
            id=4,
            document_id=document_id,
            agent_key="curation_prep",
            created_at=datetime(2026, 3, 21, 0, 4, tzinfo=timezone.utc),
        ),
        _record_row(
            id=2,
            document_id=uuid4(),
            created_at=datetime(2026, 3, 21, 0, 3, tzinfo=timezone.utc),
        ),
        kept_second,
        kept_first,
    ]
    session = _FakeSelectSession(rows=rows)

    monkeypatch.setattr(module, "CurationExtractionResultRecordModel", _fake_select_model())
    monkeypatch.setattr(module, "select", lambda _model: _FakeSelectStatement())

    results = module.list_extraction_results(
        origin_session_id="session-1",
        user_id="user-1",
        source_kind=CurationExtractionSourceKind.CHAT,
        document_id=str(document_id),
        exclude_agent_keys=["curation_prep", "   "],
        db=session,
    )

    assert [record.extraction_result_id for record in results] == ["1", "3"]
    assert [record.agent_key for record in results] == ["disease_extractor", "disease_extractor"]
    assert results[1].metadata == {"tool_name": "ask_disease_specialist"}
    assert session.execute_calls == 1
    assert [field.field_name for field in session.last_statement.order_fields] == ["created_at", "id"]


def test_list_extraction_results_supports_multiple_source_kinds_and_excludes_others(monkeypatch):
    document_id = uuid4()
    rows = [
        _record_row(
            id=1,
            document_id=document_id,
            source_kind=CurationExtractionSourceKind.CHAT,
            origin_session_id="session-1",
            created_at=datetime(2026, 3, 21, 0, 1, tzinfo=timezone.utc),
        ),
        _record_row(
            id=2,
            document_id=document_id,
            source_kind=CurationExtractionSourceKind.FLOW,
            origin_session_id="session-1",
            flow_run_id="flow-run-1",
            created_at=datetime(2026, 3, 21, 0, 2, tzinfo=timezone.utc),
        ),
        _record_row(
            id=3,
            document_id=document_id,
            source_kind=CurationExtractionSourceKind.MANUAL_IMPORT,
            origin_session_id="session-1",
            created_at=datetime(2026, 3, 21, 0, 3, tzinfo=timezone.utc),
        ),
        _record_row(
            id=4,
            document_id=document_id,
            source_kind=CurationExtractionSourceKind.FLOW,
            origin_session_id="batch-1-doc-12345678",
            flow_run_id="batch-flow-run",
            created_at=datetime(2026, 3, 21, 0, 4, tzinfo=timezone.utc),
        ),
        _record_row(
            id=5,
            document_id=document_id,
            source_kind=CurationExtractionSourceKind.FLOW,
            origin_session_id="session-1",
            agent_key="curation_prep",
            created_at=datetime(2026, 3, 21, 0, 5, tzinfo=timezone.utc),
        ),
    ]
    session = _FakeSelectSession(rows=rows)

    monkeypatch.setattr(module, "CurationExtractionResultRecordModel", _fake_select_model())
    monkeypatch.setattr(module, "select", lambda _model: _FakeSelectStatement())

    results = module.list_extraction_results(
        origin_session_id="session-1",
        user_id="user-1",
        source_kinds=(CurationExtractionSourceKind.CHAT, CurationExtractionSourceKind.FLOW),
        exclude_agent_keys=["curation_prep"],
        db=session,
    )

    assert [record.extraction_result_id for record in results] == ["1", "2"]
    assert [record.source_kind for record in results] == [
        CurationExtractionSourceKind.CHAT,
        CurationExtractionSourceKind.FLOW,
    ]
    assert module.list_extraction_results(
        origin_session_id="session-1",
        user_id="user-1",
        source_kinds=(),
        db=session,
    ) == []
    with pytest.raises(ValueError, match="either source_kind or source_kinds"):
        module.list_extraction_results(
            source_kind=CurationExtractionSourceKind.CHAT,
            source_kinds=(CurationExtractionSourceKind.FLOW,),
            db=session,
        )


@pytest.fixture(autouse=True)
def isolated_history_reference_authorization(monkeypatch):
    # Ownership/reference integrity is exercised against PostgreSQL; this file
    # isolates extraction-result persistence and uses a fake database session.
    from src.lib.validation_history import runtime
    monkeypatch.setattr(runtime, "require_captured_envelope", lambda *args, **kwargs: None)


def test_files_read_never_enter_the_payload_hash_or_idempotency_identity(monkeypatch):
    # ALL-1460 Q3: files read live in their own column only. The same validated
    # payload saved with different files read keeps one hash and one identity.
    files = [{"file_id": "file-1", "file_name": "Table S1.xlsx", "role": "supplement",
              "converted_artifact_id": None, "converted_artifact_sha256": None}]
    builder_finalization = SimpleNamespace(summary=lambda: {
        "builder_run_id": "trace-1", "builder_invocation_id": "builder-invocation-1",
        "candidate_ids": ["candidate-1"], "source_candidate_ids": ["source-candidate-1"],
    })
    document_id = str(uuid4())
    saved = []
    for files_read in ([], files):
        monkeypatch.setattr(module, "files_read_for_result", lambda *_a, _f=files_read, **_k: _f)
        session = _FakeSession()
        response = persist_inline_validated_extraction_result(
            payload_json=_sample_persisted_domain_envelope_payload(), document_id=document_id,
            agent_key="gene", adapter_key="gene", tool_name="ask_gene_specialist",
            source_kind=CurationExtractionSourceKind.CHAT, origin_session_id="session-1",
            trace_id="trace-1", user_id="user-1", builder_finalization=builder_finalization,
            history_invocation_ids=["invocation-1"], db=session,
        )
        saved.append((session.added, response))

    (first, first_response), (second, second_response) = saved
    assert (first.files_read, second.files_read) == ([], files)
    assert first.payload_hash == second.payload_hash == first_response.payload_hash == second_response.payload_hash
    assert first.payload_hash == module._canonical_payload_hash(first.payload_json)
    assert first.idempotency_key == second.idempotency_key
    assert first.payload_json == second.payload_json
    assert "files_read" not in json.dumps(first.payload_json)

    flow_request = _flow_persistence_request().model_copy(update={"trace_id": "trace-1"})
    flow_hashes = []
    for files_read in ([], files):
        monkeypatch.setattr(module, "files_read_for_result", lambda *_a, _f=files_read, **_k: _f)
        session = _FakeSession()
        persist_idempotent_extraction_results([flow_request], db=session)
        flow_hashes.append((session.added.files_read, session.added.payload_hash, session.added.idempotency_key))
    assert flow_hashes[0][1:] == flow_hashes[1][1:]
    assert flow_hashes[1][1] == canonical_extraction_payload_hash(flow_request.payload_json)
    assert [entry[0] for entry in flow_hashes] == [[], files]
