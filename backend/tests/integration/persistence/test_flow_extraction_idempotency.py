"""Real-Postgres coverage for FLOW extraction persistence idempotency."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier, Lock
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import delete, func, select

from src.lib.curation_workspace import extraction_results as extraction_results_module
from src.lib.curation_workspace.extraction_results import (
    ExtractionResultPayloadMismatchError,
    build_flow_extraction_idempotency_key,
    canonical_extraction_payload_hash,
    persist_idempotent_extraction_results,
)
from src.lib.curation_workspace.models import (
    CurationExtractionResultRecord as ExtractionResultModel,
)
from src.models.sql.database import SessionLocal
from src.models.sql.pdf_document import PDFDocument
from src.schemas.curation_workspace import (
    CurationExtractionPersistenceRequest,
    CurationExtractionSourceKind,
)
from tests.pdf_document_test_support import ensure_test_pdf_owner
from tests.pdf_document_test_support import new_paper


BACKEND_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module", autouse=True)
def migrated_database():
    alembic_config = Config(str(BACKEND_ROOT / "alembic.ini"))
    command.upgrade(alembic_config, "head")


def _document(*, title: str, user_id: int) -> PDFDocument:
    document_id = uuid4()
    hex_value = document_id.hex
    return new_paper(
        id=document_id,
        user_id=user_id,
        filename=f"flow_idempotency_{hex_value}.pdf",
        title=title,
        file_path=f"{document_id}/flow.pdf",
        file_hash=f"{hex_value}{hex_value}",
        file_size=2048,
        page_count=3,
        upload_timestamp=datetime.now(timezone.utc),
        last_accessed=datetime.now(timezone.utc),
        status="processed",
    )


def _request(*, document_id: str, payload: dict) -> CurationExtractionPersistenceRequest:
    candidate_identity = "flow-1:1:ask_gene_extractor_specialist:gene-extractor"
    payload_hash = canonical_extraction_payload_hash(payload)
    idempotency_key = build_flow_extraction_idempotency_key(
        document_id=document_id,
        user_id="curator-1",
        origin_session_id="flow-session-1",
        flow_run_id="flow-run-1",
        adapter_key="gene",
        agent_key="gene-extractor",
        source_kind=CurationExtractionSourceKind.FLOW,
        candidate_identity=candidate_identity,
    )
    return CurationExtractionPersistenceRequest(
        document_id=document_id,
        adapter_key="gene",
        agent_key="gene-extractor",
        source_kind=CurationExtractionSourceKind.FLOW,
        origin_session_id="flow-session-1",
        trace_id="trace-1",
        flow_run_id="flow-run-1",
        user_id="curator-1",
        candidate_count=1,
        payload_json=payload,
        idempotency_key=idempotency_key,
        payload_hash=payload_hash,
        metadata={"flow_step_key": candidate_identity},
    )


def test_flow_persistence_concurrent_writers_converge_without_losing_outer_work(
    monkeypatch,
):
    with SessionLocal() as setup_session:
        owner_id = ensure_test_pdf_owner(
            setup_session,
            auth_sub="test_pdf_owner_flow_idempotency",
        )
        source_document = _document(title="FLOW source", user_id=owner_id)
        setup_session.add(source_document)
        setup_session.commit()

    payload = {
        "envelope_id": "flow:flow-run-1:gene-step-1",
        "domain_pack_id": "gene",
        "domain_pack_version": "0.1.0",
        "status": "extracted",
        "extracted_objects": [
            {
                "object_type": "gene_mention_evidence",
                "pending_ref_id": "gene-notch",
                "payload": {
                    "mention": "notch",
                    "gene_symbol": None,
                    "primary_external_id": None,
                    "taxon": None,
                    "resolution_state": "unresolved",
                    "lookup_outcome": "not_validated",
                    "validator_explanation": "Not validated yet.",
                },
                "evidence_record_ids": [],
            }
        ],
        "validation_findings": [],
        "history": [],
        "metadata": {},
    }
    request = _request(document_id=str(source_document.id), payload=payload)

    initial_lookup_barrier = Barrier(2)
    lookup_lock = Lock()
    absent_lookup_count = 0
    original_lookup = extraction_results_module._load_extraction_result_by_idempotency_key

    def _synchronize_initial_absent_lookups(session, idempotency_key):
        nonlocal absent_lookup_count
        row = original_lookup(session, idempotency_key)
        if row is not None:
            return row
        with lookup_lock:
            absent_lookup_count += 1
            should_wait = absent_lookup_count <= 2
        if should_wait:
            initial_lookup_barrier.wait(timeout=10)
        return None

    monkeypatch.setattr(
        extraction_results_module,
        "_load_extraction_result_by_idempotency_key",
        _synchronize_initial_absent_lookups,
    )

    outer_document_ids = [uuid4(), uuid4()]

    def _write(writer_index: int) -> str:
        with SessionLocal() as session:
            outer_document = _document(
                title=f"Unrelated writer {writer_index}",
                user_id=owner_id,
            )
            outer_document.id = outer_document_ids[writer_index]
            session.add(outer_document)
            response = persist_idempotent_extraction_results([request], db=session)[0]
            session.commit()
            return response.extraction_result.extraction_result_id

    with ThreadPoolExecutor(max_workers=2) as executor:
        result_ids = list(executor.map(_write, range(2)))

    with SessionLocal() as verification_session:
        rows = verification_session.scalars(
            select(ExtractionResultModel).where(
                ExtractionResultModel.idempotency_key == request.idempotency_key
            )
        ).all()
        preserved_outer_work = verification_session.scalar(
            select(func.count())
            .select_from(PDFDocument)
            .where(PDFDocument.id.in_(outer_document_ids))
        )

        assert len(rows) == 1
        assert result_ids == [str(rows[0].id), str(rows[0].id)]
        assert preserved_outer_work == 2

        retry = persist_idempotent_extraction_results([request], db=verification_session)
        assert retry[0].extraction_result.extraction_result_id == str(rows[0].id)

        incompatible_payload = {
            **payload,
            "extracted_objects": [
                {
                    **payload["extracted_objects"][0],
                    "payload": {"mention": "wingless"},
                }
            ],
        }
        incompatible = request.model_copy(
            update={
                "payload_json": incompatible_payload,
                "payload_hash": canonical_extraction_payload_hash(
                    incompatible_payload
                ),
            }
        )
        with pytest.raises(
            ExtractionResultPayloadMismatchError,
            match="idempotency payload mismatch",
        ):
            persist_idempotent_extraction_results(
                [incompatible],
                db=verification_session,
            )

        verification_session.rollback()
        verification_session.execute(
            delete(ExtractionResultModel).where(
                ExtractionResultModel.idempotency_key == request.idempotency_key
            )
        )
        verification_session.execute(
            delete(PDFDocument).where(
                PDFDocument.id.in_([source_document.id, *outer_document_ids])
            )
        )
        verification_session.commit()


def test_flow_persistence_defers_files_read_events_until_outer_commit_and_skips_retries(
    monkeypatch,
):
    files_read = [
        {
            "file_id": "file-1",
            "file_name": "paper.pdf",
            "role": "main",
            "converted_artifact_id": None,
            "converted_artifact_sha256": None,
            "removed": False,
        }
    ]
    traced = []
    monkeypatch.setattr(
        extraction_results_module,
        "files_read_for_result",
        lambda *_args, **_kwargs: files_read,
    )
    monkeypatch.setattr(
        extraction_results_module,
        "read_pending_keys_for_result",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(
        extraction_results_module,
        "read_supplement_pending_keys_for_files",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(
        extraction_results_module,
        "write_extraction_trace_event",
        lambda **kwargs: traced.append(kwargs),
    )

    with SessionLocal() as setup_session:
        owner_id = ensure_test_pdf_owner(
            setup_session,
            auth_sub="test_pdf_owner_flow_idempotency_files_read",
        )
        source_document = _document(title="FLOW files_read source", user_id=owner_id)
        setup_session.add(source_document)
        setup_session.commit()

    def _payload(mention: str, step_suffix: str) -> dict:
        return {
            "envelope_id": f"flow:flow-run-1:{step_suffix}",
            "domain_pack_id": "gene",
            "domain_pack_version": "0.1.0",
            "status": "extracted",
            "extracted_objects": [
                {
                    "object_type": "gene_mention_evidence",
                    "pending_ref_id": f"gene-{mention}",
                    "payload": {
                        "mention": mention,
                        "gene_symbol": None,
                        "primary_external_id": None,
                        "taxon": None,
                        "resolution_state": "unresolved",
                        "lookup_outcome": "not_validated",
                        "validator_explanation": "Not validated yet.",
                    },
                    "evidence_record_ids": [],
                }
            ],
            "validation_findings": [],
            "history": [],
            "metadata": {},
        }

    req_a = _request(
        document_id=str(source_document.id),
        payload=_payload("notch", "step-a"),
    ).model_copy(
        update={
            "idempotency_key": f"flow-extraction:files-read-a:{uuid4()}",
            "trace_id": "trace-flow-files-read",
        }
    )
    existing_b_payload = _payload("wingless", "step-b")
    req_b_existing = _request(
        document_id=str(source_document.id),
        payload=existing_b_payload,
    ).model_copy(
        update={
            "idempotency_key": f"flow-extraction:files-read-b:{uuid4()}",
            "trace_id": "trace-flow-files-read",
        }
    )
    conflict_b_payload = _payload("hedgehog", "step-b")
    req_b_conflict = req_b_existing.model_copy(
        update={
            "payload_json": conflict_b_payload,
            "payload_hash": canonical_extraction_payload_hash(conflict_b_payload),
        }
    )

    try:
        # Seed existing row B and verify its commit emits once.
        seeded_b = persist_idempotent_extraction_results([req_b_existing])[0].extraction_result
        assert traced == [
            {
                "event_type": "extraction.files_read",
                "trace_id": "trace-flow-files-read",
                "output_summary": {
                    "extraction_result_id": seeded_b.extraction_result_id,
                    "files_read": files_read,
                },
            }
        ]
        traced.clear()

        # 1) Self-managed batch: A inserts in a savepoint, B conflicts -> outer rollback, zero events.
        with pytest.raises(ExtractionResultPayloadMismatchError):
            persist_idempotent_extraction_results([req_a, req_b_conflict])
        assert traced == []

        # 2) Caller-owned batch: A inserts in a savepoint, B conflicts -> caller rollback, zero events.
        with SessionLocal() as session:
            with pytest.raises(ExtractionResultPayloadMismatchError):
                persist_idempotent_extraction_results([req_a, req_b_conflict], db=session)
            assert traced == []
            session.rollback()
            assert traced == []

            # 3) Caller-owned valid batch rolled back before commit -> zero events.
            persist_idempotent_extraction_results([req_a, req_b_existing], db=session)
            assert traced == []
            session.rollback()
            assert traced == []

            # 4) Successful retry on the same reused session: emits only after commit and only for newly created A.
            retried = persist_idempotent_extraction_results([req_a, req_b_existing], db=session)
            assert traced == []
            session.commit()

            saved_a_id = retried[0].extraction_result.extraction_result_id
            assert retried[1].extraction_result.extraction_result_id == seeded_b.extraction_result_id
            assert traced == [
                {
                    "event_type": "extraction.files_read",
                    "trace_id": "trace-flow-files-read",
                    "output_summary": {
                        "extraction_result_id": saved_a_id,
                        "files_read": files_read,
                    },
                }
            ]

            # 5) Re-running an already-committed idempotent batch emits no duplicate events.
            traced.clear()
            persist_idempotent_extraction_results([req_a, req_b_existing], db=session)
            session.commit()
            assert traced == []

        persist_idempotent_extraction_results([req_a, req_b_existing])
        assert traced == []

        # 6) Failed post-commit refresh on a self-managed idempotent save still emits once across call + retry.
        req_c = _request(
            document_id=str(source_document.id),
            payload=_payload("decapentaplegic", "step-c"),
        ).model_copy(
            update={
                "idempotency_key": f"flow-extraction:files-read-c:{uuid4()}",
                "trace_id": "trace-flow-files-read",
            }
        )
        try:
            original_session_local = extraction_results_module.SessionLocal

            def _session_with_failing_refresh():
                real_session = original_session_local()
                real_session.refresh = lambda _record: (_ for _ in ()).throw(
                    RuntimeError("post-commit refresh failed")
                )
                return real_session

            monkeypatch.setattr(
                extraction_results_module,
                "SessionLocal",
                _session_with_failing_refresh,
            )
            with pytest.raises(RuntimeError, match="post-commit refresh failed"):
                persist_idempotent_extraction_results([req_c])

            monkeypatch.setattr(
                extraction_results_module,
                "SessionLocal",
                original_session_local,
            )
            retried_c = persist_idempotent_extraction_results([req_c])[0].extraction_result
            assert traced == [
                {
                    "event_type": "extraction.files_read",
                    "trace_id": "trace-flow-files-read",
                    "output_summary": {
                        "extraction_result_id": retried_c.extraction_result_id,
                        "files_read": files_read,
                    },
                }
            ]
        finally:
            with SessionLocal() as cleanup_c:
                cleanup_c.execute(
                    delete(ExtractionResultModel).where(
                        ExtractionResultModel.idempotency_key == req_c.idempotency_key
                    )
                )
                cleanup_c.commit()
    finally:
        with SessionLocal() as cleanup_session:
            cleanup_session.execute(
                delete(ExtractionResultModel).where(
                    ExtractionResultModel.idempotency_key.in_(
                        [req_a.idempotency_key, req_b_existing.idempotency_key]
                    )
                )
            )
            cleanup_session.execute(
                delete(PDFDocument).where(PDFDocument.id == source_document.id)
            )
            cleanup_session.commit()
