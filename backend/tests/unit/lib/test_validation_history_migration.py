"""Explicit archival exclusions never conceal invalid current extraction output."""
import pytest

from src.lib.validation_history.migration import retained_source_reason


def test_known_legacy_wire_shapes_are_reportable_without_changing_payloads():
    from copy import deepcopy
    examples = [
        ("old_extractor", {"envelope_id": "old", "domain_pack_id": "fixture", "objects": []}, "legacy_objects_envelope"),
        ("old_extractor", {"run_summary": {}, "items": [], "genes": []}, "legacy_specialized_output"),
        ("curation_prep", {"envelope_refs": [], "review_row_count": 0, "candidates": [],
                           "run_metadata": {"model_name": "fixture"}}, "curation_preparation_output"),
    ]
    for agent, payload, reason in examples:
        original = deepcopy(payload)
        assert retained_source_reason(agent, payload) == reason
        assert payload == original


@pytest.mark.parametrize("payload", [
    [], {}, {"items": []}, {"run_summary": {}, "items": []},
    {"objects": [], "envelope_id": "missing-pack"},
    {"objects": [], "envelope_id": "old", "domain_pack_id": "fixture", "extracted_objects": None},
    {"run_summary": {}, "items": [], "genes": [], "curatable_objects": "broken"},
])
def test_unknown_or_current_shaped_payloads_cannot_be_excluded(payload):
    assert retained_source_reason("extractor", payload) is None


def test_malformed_preparation_output_still_stops_import():
    with pytest.raises(ValueError):
        retained_source_reason("curation_prep", {"run_metadata": None})


def test_cli_reports_every_authorized_exclusion_and_still_imports_current(monkeypatch, capsys):
    import json
    from src.lib.validation_history import migration
    calls = []
    monkeypatch.setattr("sys.argv", ["migration", "--workers-drained", "--retain-legacy-results",
                                    "--extraction", "legacy", "--extraction", "current"])
    monkeypatch.setattr(migration, "retained_extraction_reason",
                        lambda identity: "legacy_objects_envelope" if identity == "legacy" else None)
    monkeypatch.setattr(migration, "import_historical_extraction", lambda identity: calls.append(identity) or True)
    migration.main()
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert calls == ["current"]
    assert records == [
        {"kind": "extraction", "id": "legacy", "imported": False,
         "disposition": "retained_unchanged", "reason": "legacy_objects_envelope"},
        {"kind": "extraction", "id": "current", "imported": True},
    ]


def test_cli_default_does_not_silently_exclude_unsupported_sources(monkeypatch):
    from src.lib.validation_history import migration
    monkeypatch.setattr("sys.argv", ["migration", "--workers-drained", "--extraction", "legacy"])
    monkeypatch.setattr(migration, "retained_extraction_reason", lambda _: pytest.fail("Retention not requested"))
    def reject(identity):
        raise ValueError("Unsupported historical source")
    monkeypatch.setattr(migration, "import_historical_extraction", reject)
    with pytest.raises(ValueError, match="Unsupported historical source"):
        migration.main()


def test_import_historical_envelope_updates_only_matching_previous_revision_candidates(
    monkeypatch,
):
    from datetime import datetime, timezone
    from uuid import uuid4

    from sqlalchemy import create_engine
    from sqlalchemy.dialects.postgresql import JSONB
    from sqlalchemy.dialects.postgresql import UUID as PostgresUUID
    from sqlalchemy.ext.compiler import compiles
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from src.lib.curation_workspace.models import (
        CurationCandidate,
        CurationReviewSession,
        CurationSessionAgentRevision,
        DomainEnvelopeModel,
        DomainEnvelopeObject,
    )
    from src.lib.domain_envelopes.persistence import DomainEnvelopeCheckpointResult
    from src.lib.validation_history import migration
    from src.models.sql.database import Base
    from src.models.sql.pdf_document import (
        DocumentReferenceLink,
        PDFDocument,
        PDFDocumentFile,
    )
    from src.models.sql.user import User
    from src.models.sql.validation_history import ValidationBody, ValidationCheckpoint
    from src.schemas.curation_workspace import (
        CurationCandidateSource,
        CurationCandidateStatus,
        CurationSessionStatus,
    )
    from src.schemas.domain_envelope import (
        CuratableObjectEnvelope,
        DomainEnvelope,
        DomainEnvelopeStatus,
    )
    from tests.pdf_document_test_support import new_paper

    @compiles(PostgresUUID, "sqlite")
    def _compile_pg_uuid_for_sqlite(_type, _compiler, **_kwargs):
        return "CHAR(36)"

    @compiles(JSONB, "sqlite")
    def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
        return "JSON"

    tables = [
        User.__table__,
        PDFDocument.__table__,
        PDFDocumentFile.__table__,
        DocumentReferenceLink.__table__,
        CurationReviewSession.__table__,
        CurationSessionAgentRevision.__table__,
        DomainEnvelopeModel.__table__,
        DomainEnvelopeObject.__table__,
        CurationCandidate.__table__,
        ValidationBody.__table__,
        ValidationCheckpoint.__table__,
    ]

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    restored_defaults = []
    restored_indexes = []
    for table in tables:
        restored_indexes.append((table, set(table.indexes)))
        table.indexes.clear()
        for column in table.columns:
            restored_defaults.append((column, column.server_default))
            if table.name == "validation_checkpoints" and column.name == "created_at":
                continue
            column.server_default = None

    Base.metadata.create_all(bind=engine, tables=tables)
    SessionMaker = sessionmaker(bind=engine, autocommit=False, autoflush=False, future=True)

    now = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
    doc_id = uuid4()
    session_id = uuid4()
    other_session_id = uuid4()
    target_envelope_id = "env-target-" + uuid4().hex
    other_envelope_id = "env-other-" + uuid4().hex

    target_envelope = DomainEnvelope(
        envelope_id=target_envelope_id,
        domain_pack_id="fixture",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_id="obj-matching",
                object_type="gene",
                payload={"symbol": "abc-1"},
            ),
            CuratableObjectEnvelope(
                object_id="obj-stale-prior",
                object_type="gene",
                payload={"symbol": "def-2"},
            ),
        ],
    )
    other_envelope = DomainEnvelope(
        envelope_id=other_envelope_id,
        domain_pack_id="fixture",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_id="obj-other",
                object_type="gene",
                payload={"symbol": "xyz-9"},
            )
        ],
    )

    try:
        with SessionMaker.begin() as db:
            owner = User(
                auth_sub="unit-curator",
                email="curator@example.org",
                display_name="Curator",
                is_active=True,
                created_at=now,
            )
            db.add(owner)
            db.flush()

            db.add(
                new_paper(
                    id=doc_id,
                    user_id=owner.id,
                    filename="paper.pdf",
                    title="Paper",
                    file_path="/tmp/paper.pdf",
                    file_hash="a" * 64,
                    file_size=1024,
                    page_count=1,
                    upload_timestamp=now,
                    last_accessed=now,
                    status="processed",
                )
            )
            db.add_all(
                [
                    CurationReviewSession(
                        id=session_id,
                        status=CurationSessionStatus.NEW,
                        adapter_key="fixture",
                        document_id=doc_id,
                        prepared_at=now,
                        created_at=now,
                        updated_at=now,
                    ),
                    CurationReviewSession(
                        id=other_session_id,
                        status=CurationSessionStatus.NEW,
                        adapter_key="fixture",
                        document_id=doc_id,
                        prepared_at=now,
                        created_at=now,
                        updated_at=now,
                    ),
                ]
            )
            db.flush()

            db.add_all(
                [
                    DomainEnvelopeModel(
                        envelope_id=target_envelope_id,
                        revision=2,
                        project_key="fixture",
                        domain_pack_key="fixture",
                        adapter_key="fixture",
                        source_extraction_result_id="src-1",
                        source_payload_hash="b" * 64,
                        status=DomainEnvelopeStatus.EXTRACTED,
                        document_id=doc_id,
                        session_id=session_id,
                        envelope_json=target_envelope.model_dump(mode="json"),
                        created_at=now,
                        updated_at=now,
                        checkpointed_at=now,
                    ),
                    DomainEnvelopeModel(
                        envelope_id=other_envelope_id,
                        revision=2,
                        project_key="fixture",
                        domain_pack_key="fixture",
                        adapter_key="fixture",
                        source_extraction_result_id="src-2",
                        source_payload_hash="c" * 64,
                        status=DomainEnvelopeStatus.EXTRACTED,
                        document_id=doc_id,
                        session_id=other_session_id,
                        envelope_json=other_envelope.model_dump(mode="json"),
                        created_at=now,
                        updated_at=now,
                        checkpointed_at=now,
                    ),
                ]
            )
            db.flush()

            cand_matching = CurationCandidate(
                id=uuid4(),
                session_id=session_id,
                source=CurationCandidateSource.EXTRACTED,
                status=CurationCandidateStatus.PENDING,
                order=0,
                adapter_key="fixture",
                envelope_id=target_envelope_id,
                object_id="obj-matching",
                envelope_revision=2,
                created_at=now,
                updated_at=now,
            )
            cand_stale_prior = CurationCandidate(
                id=uuid4(),
                session_id=session_id,
                source=CurationCandidateSource.EXTRACTED,
                status=CurationCandidateStatus.PENDING,
                order=1,
                adapter_key="fixture",
                envelope_id=target_envelope_id,
                object_id="obj-stale-prior",
                envelope_revision=1,
                created_at=now,
                updated_at=now,
            )
            cand_missing_obj = CurationCandidate(
                id=uuid4(),
                session_id=session_id,
                source=CurationCandidateSource.EXTRACTED,
                status=CurationCandidateStatus.PENDING,
                order=2,
                adapter_key="fixture",
                envelope_id=target_envelope_id,
                object_id="obj-not-in-index",
                envelope_revision=2,
                created_at=now,
                updated_at=now,
            )
            cand_other_env = CurationCandidate(
                id=uuid4(),
                session_id=other_session_id,
                source=CurationCandidateSource.EXTRACTED,
                status=CurationCandidateStatus.PENDING,
                order=0,
                adapter_key="fixture",
                envelope_id=other_envelope_id,
                object_id="obj-other",
                envelope_revision=2,
                created_at=now,
                updated_at=now,
            )
            cand_manual = CurationCandidate(
                id=uuid4(),
                session_id=session_id,
                source=CurationCandidateSource.MANUAL,
                status=CurationCandidateStatus.PENDING,
                order=3,
                adapter_key="fixture",
                created_at=now,
                updated_at=now,
            )
            db.add_all(
                [
                    cand_matching,
                    cand_stale_prior,
                    cand_missing_obj,
                    cand_other_env,
                    cand_manual,
                ]
            )
            ids = (
                cand_matching.id,
                cand_stale_prior.id,
                cand_missing_obj.id,
                cand_other_env.id,
                cand_manual.id,
            )

        def fake_capture_extraction(*, envelope, **_kwargs):
            updated = envelope.model_copy(deep=True)
            updated.metadata["validation_history"] = {
                "artifact_id": "artifact-1",
                "session_id": str(session_id),
                "target_id": "target-root",
            }
            return updated

        def fake_write_checkpoint(db, request):
            env_row = db.get(DomainEnvelopeModel, request.envelope.envelope_id)
            assert env_row is not None
            next_revision = request.expected_revision + 1
            env_row.revision = next_revision
            env_row.envelope_json = request.envelope.model_dump(mode="json")
            for idx, obj in enumerate(request.envelope.extracted_objects):
                db.add(
                    DomainEnvelopeObject(
                        id=uuid4(),
                        envelope_id=env_row.envelope_id,
                        object_id=obj.object_id,
                        envelope_revision=next_revision,
                        object_index=idx,
                        object_type=obj.object_type,
                        status=obj.status,
                        validation_state="clear",
                        payload_json=dict(obj.payload),
                        object_json=obj.model_dump(mode="json"),
                        created_at=now,
                        updated_at=now,
                    )
                )
            db.flush()
            return DomainEnvelopeCheckpointResult(
                envelope_id=env_row.envelope_id,
                revision=next_revision,
                object_count=len(request.envelope.extracted_objects),
                finding_count=0,
                projection_count=0,
                inserted_history_event_count=0,
            )

        monkeypatch.setattr(migration, "SessionLocal", SessionMaker)
        monkeypatch.setattr(migration, "capture_extraction", fake_capture_extraction)
        monkeypatch.setattr(
            migration, "write_domain_envelope_checkpoint", fake_write_checkpoint
        )

        assert migration.import_historical_envelope(target_envelope_id) is True

        with SessionMaker() as db:
            env_row = db.get(DomainEnvelopeModel, target_envelope_id)
            assert env_row is not None and env_row.revision == 3
            assert db.get(CurationCandidate, ids[0]).envelope_revision == 3
            assert db.get(CurationCandidate, ids[1]).envelope_revision == 1
            assert db.get(CurationCandidate, ids[2]).envelope_revision == 2
            assert db.get(CurationCandidate, ids[3]).envelope_revision == 2
            assert db.get(CurationCandidate, ids[4]).envelope_revision is None
    finally:
        Base.metadata.drop_all(bind=engine, tables=tables)
        engine.dispose()
        for table, indexes in restored_indexes:
            table.indexes.update(indexes)
        for column, server_default in restored_defaults:
            column.server_default = server_default


def test_migration_f2230a1b2c3d_metadata_and_forward_only_downgrade():
    import importlib.util
    from pathlib import Path

    migration_path = (
        Path(__file__).resolve().parents[3]
        / "alembic"
        / "versions"
        / "f2230a1b2c3d_align_curation_candidate_envelope_revisions.py"
    )
    spec = importlib.util.spec_from_file_location("mig_f2230a1b2c3d", migration_path)
    assert spec is not None and spec.loader is not None
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)

    assert mig.revision == "f2230a1b2c3d"
    assert mig.down_revision == "f2247a1b2c3d"
    with pytest.raises(RuntimeError, match="forward-only"):
        mig.downgrade()
