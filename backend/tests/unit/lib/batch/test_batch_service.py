"""Unit tests for batch service."""
import pytest
from unittest.mock import Mock, patch
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

from src.lib.batch.service import (
    BatchService,
    BatchValidationError,
    DEFAULT_SKIP_REASON,
)
from src.lib.batch.status import (
    require_batch_document_status_transition,
    require_batch_status_transition,
)
from src.models.sql.batch import Batch, BatchDocument, BatchStatus, BatchDocumentStatus
from src.schemas.batch import BatchDocumentInput


class TestBatchService:
    """Tests for BatchService."""

    def test_list_batches_returns_empty_for_new_user(self):
        """List batches returns empty list for user with no batches."""
        mock_db = Mock()
        mock_db.execute.return_value.mappings.return_value.all.return_value = []
        mock_db.scalar.return_value = 0
        service = BatchService(mock_db)
        user_id = 99999  # Non-existent user

        result = service.list_batches(user_id)

        assert result.batches == []
        assert result.total == 0

    def test_get_batch_returns_none_for_nonexistent(self):
        """Get batch returns None for non-existent batch."""
        mock_db = Mock()
        mock_db.scalars.return_value.first.return_value = None
        service = BatchService(mock_db)

        result = service.get_batch(uuid4(), user_id=1)

        assert result is None


    def test_is_batch_cancelled_returns_false_for_nonexistent(self):
        """Is batch cancelled returns False for non-existent batch."""
        mock_db = Mock()
        mock_db.scalar.return_value = None
        service = BatchService(mock_db)

        result = service.is_batch_cancelled(uuid4())

        assert result is False

    def test_cancel_batch_returns_none_for_nonexistent(self):
        """Cancel batch returns None for non-existent batch."""
        mock_db = Mock()
        service = BatchService(mock_db)

        mock_db.execute.return_value.scalar_one_or_none.return_value = None
        with patch.object(service, 'get_batch', return_value=None):
            result = service.cancel_batch(uuid4(), user_id=1)

        assert result is None

    def test_get_flow_name_returns_none_for_nonexistent(self):
        """Get flow name returns None for non-existent flow."""
        mock_db = Mock()
        mock_db.scalar.return_value = None
        service = BatchService(mock_db)

        result = service.get_flow_name(uuid4())

        assert result is None

    def test_get_document_titles_returns_empty_for_empty_list(self):
        """Get document titles returns empty dict for empty list."""
        service = BatchService(Mock())

        result = service.get_document_titles([])

        assert result == {}


class TestBatchStatusValues:
    """Tests for batch status enum values."""

    def test_batch_status_values_are_lowercase(self):
        """BatchStatus enum values should be lowercase strings."""
        assert BatchStatus.PENDING.value == "pending"
        assert BatchStatus.RUNNING.value == "running"
        assert BatchStatus.COMPLETED.value == "completed"
        assert BatchStatus.CANCELLED.value == "cancelled"

    def test_batch_document_status_values_are_lowercase(self):
        """BatchDocumentStatus enum values should be lowercase strings."""
        assert BatchDocumentStatus.PENDING.value == "pending"
        assert BatchDocumentStatus.PROCESSING.value == "processing"
        assert BatchDocumentStatus.COMPLETED.value == "completed"
        assert BatchDocumentStatus.FAILED.value == "failed"
        assert BatchDocumentStatus.SKIPPED.value == "skipped"


class TestBatchStatusTransitions:
    """Canonical transition rules reject terminal-state resurrection."""

    def test_cancelled_batch_cannot_return_to_running(self):
        with pytest.raises(ValueError, match="cancelled -> running"):
            require_batch_status_transition(BatchStatus.CANCELLED, BatchStatus.RUNNING)

    def test_completed_document_cannot_return_to_processing(self):
        with pytest.raises(ValueError, match="completed -> processing"):
            require_batch_document_status_transition(
                BatchDocumentStatus.COMPLETED,
                BatchDocumentStatus.PROCESSING,
            )

    def test_skipped_document_is_terminal(self):
        with pytest.raises(ValueError, match="skipped -> processing"):
            require_batch_document_status_transition(
                BatchDocumentStatus.SKIPPED,
                BatchDocumentStatus.PROCESSING,
            )


class TestBatchServiceMocked:
    """Tests for BatchService using mocks to avoid DB constraints."""

    def test_claim_recoverable_batch_returns_none_when_conditional_update_loses(self):
        mock_db = Mock()
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        result = BatchService(mock_db).claim_recoverable_batch(uuid4(), uuid4(), 120)

        assert result is None
        mock_db.rollback.assert_called_once()
        mock_db.scalars.assert_not_called()

    def test_complete_running_batch_returns_false_after_cancellation(self):
        mock_db = Mock()
        mock_db.scalars.return_value.first.return_value = None

        result = BatchService(mock_db).complete_running_batch(uuid4(), uuid4())

        assert result is False
        mock_db.rollback.assert_called_once()

    def test_cancel_running_batch_for_lease_returns_false_after_lease_loss(self):
        mock_db = Mock()
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        result = BatchService(mock_db).cancel_running_batch_for_lease(uuid4(), uuid4())

        assert result is False
        mock_db.commit.assert_called_once()

    def test_cancel_batch_validates_cancellable_status(self):
        """Cancel batch should only work for pending/running batches."""
        # Test that ValueError is raised for completed status
        mock_db = Mock()
        service = BatchService(mock_db)

        # Create a mock batch that's already completed
        mock_batch = Mock()
        mock_batch.status = BatchStatus.COMPLETED
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        # Mock get_batch to return our mock batch
        with patch.object(service, 'get_batch', return_value=mock_batch):
            with pytest.raises(ValueError, match="Cannot cancel batch"):
                service.cancel_batch(uuid4(), user_id=1)

    def test_cancel_batch_sets_cancelled_status(self):
        """Cancel batch should set status to CANCELLED and completed_at."""
        mock_db = Mock()
        service = BatchService(mock_db)

        # Create a mock batch that's running
        mock_batch = Mock()
        mock_batch.status = BatchStatus.RUNNING
        batch_id = uuid4()
        mock_db.execute.return_value.scalar_one_or_none.return_value = batch_id
        mock_db.execute.return_value.all.return_value = []
        mock_db.scalars.return_value.first.return_value = mock_batch

        result = service.cancel_batch(batch_id, user_id=1)

        assert result is mock_batch
        mock_db.commit.assert_called_once()

    def test_recompute_batch_counters(self):
        """Counters are derived from terminal document rows."""
        mock_db = Mock()
        service = BatchService(mock_db)
        mock_batch = Mock()
        mock_db.execute.return_value.all.return_value = [
            (BatchDocumentStatus.COMPLETED, 3), (BatchDocumentStatus.FAILED, 2),
            (BatchDocumentStatus.SKIPPED, 2),
            (BatchDocumentStatus.REVIEW_PENDING, 1), (BatchDocumentStatus.REVIEW_EXHAUSTED, 1),
            (BatchDocumentStatus.INTERRUPTED, 1)]

        service.recompute_batch_counters(mock_batch)

        assert mock_batch.total_documents == 10
        assert mock_batch.skipped_documents == 2
        assert mock_batch.review_pending_documents == 1
        assert mock_batch.review_exhausted_documents == 1
        assert mock_batch.interrupted_documents == 1
        assert mock_batch.completed_documents == 3
        assert mock_batch.failed_documents == 2
        mock_db.flush.assert_called_once()

    def test_update_batch_status(self):
        """Update batch status should change status and timestamps."""
        mock_db = Mock()
        service = BatchService(mock_db)

        mock_batch = Mock()
        mock_batch.status = BatchStatus.PENDING
        mock_db.query.return_value.filter.return_value.first.return_value = mock_batch

        started_at = datetime.now(timezone.utc)
        service.update_batch_status(
            uuid4(),
            status=BatchStatus.RUNNING,
            started_at=started_at,
        )

        assert mock_batch.status == BatchStatus.RUNNING
        assert mock_batch.started_at == started_at
        mock_db.commit.assert_called_once()

    @pytest.mark.parametrize("counts", [(0, 0), (3, 17)])
    def test_active_totals(self, counts):
        db = Mock()
        db.execute.return_value.one.return_value = counts
        assert BatchService(db).active_totals(123) == {"running_count": counts[0], "pending_documents": counts[1]}

    # CR-11: Test that PENDING batches can be cancelled
    def test_cancel_batch_works_for_pending_status(self):
        """Cancel batch should work for PENDING status batches."""
        mock_db = Mock()
        service = BatchService(mock_db)

        # Create a mock batch that's pending
        mock_batch = Mock()
        mock_batch.status = BatchStatus.PENDING
        batch_id = uuid4()
        mock_db.execute.return_value.scalar_one_or_none.return_value = batch_id
        mock_db.execute.return_value.all.return_value = []
        mock_db.scalars.return_value.first.return_value = mock_batch

        result = service.cancel_batch(batch_id, user_id=1)

        assert result is mock_batch
        mock_db.commit.assert_called_once()

class TestCreateBatchMocked:
    """CR-4: Tests for create_batch method using mocks."""

    def _mock_db_for_documents(self, docs_and_files):
        mock_db = Mock()
        mock_db.flush.side_effect = lambda: None
        mock_db.commit.side_effect = lambda: None
        mock_db.refresh.side_effect = lambda x: None
        mock_db.scalars.return_value.all.return_value = [doc_id for doc_id, _ in docs_and_files]
        mock_db.execute.return_value.all.return_value = [
            SimpleNamespace(
                document_id=doc_id,
                id=file_id,
                display_name=f"file-{idx}.pdf",
            )
            for doc_id, file_ids in docs_and_files
            for idx, file_id in enumerate(file_ids)
        ]
        return mock_db

    def test_create_batch_creates_batch_record_with_skipped_count(self):
        """Create batch should create a batch record with correct counters and skipped docs."""
        user_id = 123
        flow_id = uuid4()
        doc1, doc2, doc3 = uuid4(), uuid4(), uuid4()
        f1a, f1b, f3a = uuid4(), uuid4(), uuid4()
        mock_db = self._mock_db_for_documents([(doc1, [f1a, f1b]), (doc2, []), (doc3, [f3a])])
        service = BatchService(mock_db)

        added_objects = []
        mock_db.add.side_effect = lambda obj: added_objects.append(obj)

        service.create_batch(
            user_id=user_id,
            flow_id=flow_id,
            documents=[
                BatchDocumentInput(document_id=doc1, selected_file_ids=[f1b, f1a, f1b]),
                BatchDocumentInput(document_id=doc2, selected_file_ids=[]),
                BatchDocumentInput(document_id=doc3, selected_file_ids=[f3a]),
            ],
            active_group_ids=["group-a"],
        )

        assert len(added_objects) == 4
        batch = added_objects[0]
        assert batch.user_id == user_id
        assert batch.flow_id == flow_id
        assert batch.total_documents == 3
        assert batch.completed_documents == 0
        assert batch.failed_documents == 0
        assert batch.skipped_documents == 1
        assert batch.active_group_ids == ["group-a"]
        assert batch.status == BatchStatus.PENDING

        batch_docs = [obj for obj in added_objects if isinstance(obj, BatchDocument)]
        assert [doc.position for doc in batch_docs] == [0, 1, 2]
        assert batch_docs[0].status == BatchDocumentStatus.PENDING
        assert batch_docs[0].selected_file_ids == [str(f1a), str(f1b)]
        assert batch_docs[0].selected_file_names == {
            str(f1a): "file-0.pdf",
            str(f1b): "file-1.pdf",
        }
        assert batch_docs[0].skip_reason is None
        assert batch_docs[1].status == BatchDocumentStatus.SKIPPED
        assert batch_docs[1].selected_file_ids == []
        assert batch_docs[1].selected_file_names == {}
        assert batch_docs[1].skip_reason == DEFAULT_SKIP_REASON
        assert batch_docs[2].status == BatchDocumentStatus.PENDING
        assert batch_docs[2].selected_file_ids == [str(f3a)]
        assert batch_docs[2].selected_file_names == {str(f3a): "file-0.pdf"}

    def test_create_batch_rejects_all_skipped_documents(self):
        doc1, doc2 = uuid4(), uuid4()
        mock_db = self._mock_db_for_documents([(doc1, []), (doc2, [])])
        service = BatchService(mock_db)

        with pytest.raises(BatchValidationError, match="all documents have no files selected"):
            service.create_batch(
                user_id=1,
                flow_id=uuid4(),
                documents=[
                    BatchDocumentInput(document_id=doc1, selected_file_ids=[]),
                    BatchDocumentInput(document_id=doc2, selected_file_ids=[]),
                ],
                active_group_ids=[],
            )
        mock_db.add.assert_not_called()

    def test_create_batch_rejects_missing_documents(self):
        mock_db = Mock()
        mock_db.scalars.return_value.all.return_value = []
        service = BatchService(mock_db)
        docs = [BatchDocumentInput(document_id=uuid4(), selected_file_ids=[uuid4()]) for _ in range(7)]

        with pytest.raises(BatchValidationError) as exc_info:
            service.create_batch(user_id=1, flow_id=uuid4(), documents=docs, active_group_ids=[])
        message = str(exc_info.value)
        for doc in docs:
            assert str(doc.document_id) in message
        assert "more" not in message

    def test_create_batch_rejects_duplicate_document_ids(self):
        doc_id = uuid4()
        service = BatchService(Mock())

        with pytest.raises(BatchValidationError, match="Duplicate document IDs"):
            service.create_batch(
                user_id=1,
                flow_id=uuid4(),
                documents=[
                    BatchDocumentInput(document_id=doc_id, selected_file_ids=[uuid4()]),
                    BatchDocumentInput(document_id=doc_id, selected_file_ids=[uuid4()]),
                ],
                active_group_ids=[],
            )

    def test_create_batch_rejects_unready_or_wrong_document_file_ids(self):
        doc1, doc2 = uuid4(), uuid4()
        ready_file = uuid4()
        bad_file = uuid4()
        mock_db = self._mock_db_for_documents([(doc1, [ready_file]), (doc2, [])])
        service = BatchService(mock_db)

        with pytest.raises(BatchValidationError, match=str(bad_file)):
            service.create_batch(
                user_id=1,
                flow_id=uuid4(),
                documents=[
                    BatchDocumentInput(document_id=doc1, selected_file_ids=[ready_file]),
                    BatchDocumentInput(document_id=doc2, selected_file_ids=[bad_file]),
                ],
                active_group_ids=[],
            )


class TestBatchToResponseMocked:
    """CR-5: Tests for batch_to_response method using mocks."""

    def test_document_handoff_metadata_preserves_authoritative_ids_and_refs(self):
        review_session_id = uuid4()
        second_review_session_id = uuid4()
        extraction_result_id = uuid4()
        mock_db = Mock()
        mock_db.execute.side_effect = [
            SimpleNamespace(
                all=lambda: [
                    SimpleNamespace(id=second_review_session_id, adapter_key="allele"),
                    SimpleNamespace(id=review_session_id, adapter_key="gene"),
                ]
            ),
            SimpleNamespace(
                all=lambda: [
                    SimpleNamespace(
                        id=extraction_result_id,
                        document_id=document.document_id,
                        adapter_key="gene",
                        agent_key="gene_extractor",
                        candidate_count=2,
                        trace_id="trace-1",
                        origin_session_id="origin-1",
                    )
                ]
            ),
        ]
        service = BatchService(mock_db)
        batch = SimpleNamespace(id=uuid4())
        document = SimpleNamespace(
            id=uuid4(),
            document_id=uuid4(),
            status=BatchDocumentStatus.COMPLETED,
            review_session_ids=[str(review_session_id), str(second_review_session_id)],
        )

        result = service.get_documents_handoff_metadata(
            cast("Batch", batch),
            [cast(BatchDocument, document)],
        )[document.id]

        assert result["adapter_keys"] == ["gene", "allele"]
        assert result["extraction_result_ids"] == [str(extraction_result_id)]
        assert result["extraction_result_refs"] == [
            {
                "result_ref": f"extraction-result:{extraction_result_id}",
                "extraction_result_id": str(extraction_result_id),
                "adapter_key": "gene",
                "agent_key": "gene_extractor",
                "candidate_count": 2,
                "trace_id": "trace-1",
            }
        ]
        assert result["flow_run_id"] == str(batch.id)
        assert result["origin_session_id"] == "origin-1"

    def test_document_handoff_metadata_rejects_invalid_review_session_id(self):
        service = BatchService(Mock())
        batch = SimpleNamespace(id=uuid4())
        document = SimpleNamespace(
            id=uuid4(),
            document_id=uuid4(),
            status=BatchDocumentStatus.COMPLETED,
            review_session_ids=["not-a-uuid"],
        )

        with pytest.raises(ValueError, match="invalid authoritative review-session ID"):
            service.get_documents_handoff_metadata(
                cast("Batch", batch),
                [cast(BatchDocument, document)],
            )

    def test_document_handoff_metadata_rejects_missing_review_session(self):
        mock_db = Mock()
        mock_db.execute.return_value = SimpleNamespace(all=lambda: [])
        service = BatchService(mock_db)
        batch = SimpleNamespace(id=uuid4())
        document = SimpleNamespace(
            id=uuid4(),
            document_id=uuid4(),
            status=BatchDocumentStatus.COMPLETED,
            review_session_ids=[str(uuid4())],
        )

        with pytest.raises(ValueError, match="references missing authoritative review sessions"):
            service.get_documents_handoff_metadata(
                cast("Batch", batch),
                [cast(BatchDocument, document)],
            )

    def test_batch_to_response_converts_batch_model(self):
        """batch_to_response should convert Batch model to response schema."""
        mock_db = Mock()
        service = BatchService(mock_db)

        # Create a mock batch
        mock_batch = Mock()
        mock_batch.id = uuid4()
        mock_batch.flow_id = uuid4()
        mock_batch.status = BatchStatus.COMPLETED
        mock_batch.total_documents = 2
        mock_batch.completed_documents = 2
        mock_batch.failed_documents = 0
        mock_batch.skipped_documents = 1
        mock_batch.review_pending_documents = 0
        mock_batch.review_exhausted_documents = 0
        mock_batch.interrupted_documents = 0
        mock_batch.created_at = datetime.now(timezone.utc)
        mock_batch.started_at = datetime.now(timezone.utc)
        mock_batch.completed_at = datetime.now(timezone.utc)

        # Create mock documents
        mock_doc1 = Mock()
        mock_doc1.id = uuid4()
        mock_doc1.document_id = uuid4()
        mock_doc1.position = 0
        mock_doc1.status = BatchDocumentStatus.COMPLETED
        mock_doc1.selected_file_ids = ["file-1"]
        mock_doc1.files_read = [
            {
                "file_id": "file-1",
                "file_name": "paper.pdf",
                "role": "main",
                "converted_artifact_id": None,
                "converted_artifact_sha256": None,
                "removed": False,
            }
        ]
        mock_doc1.skip_reason = None
        mock_doc1.result_files = []
        mock_doc1.error_message = None
        mock_doc1.review_details = None
        mock_doc1.processing_time_ms = 1000
        mock_doc1.processed_at = datetime.now(timezone.utc)
        mock_doc1.review_session_ids = ["session-gene"]

        mock_batch.documents = [mock_doc1]

        # Mock flow lookup to return None
        mock_db.query.return_value.filter.return_value.first.return_value = None

        # Mock document titles lookup
        handoff_metadata = {
            "adapter_keys": ["gene"],
            "extraction_result_ids": ["extract-gene"],
            "extraction_result_refs": [{"extraction_result_id": "extract-gene"}],
            "flow_run_id": str(mock_batch.id),
            "origin_session_id": "origin-1",
        }
        with patch.object(service, 'get_document_titles', return_value={}), patch.object(
            service, 'get_documents_pending_supplements', return_value={},
        ), patch.object(
            service,
            'get_documents_handoff_metadata',
            return_value={mock_doc1.id: handoff_metadata},
        ):
            result = service.batch_to_response(mock_batch, flow_name="Test Flow")

        assert result.id == mock_batch.id
        assert result.flow_id == mock_batch.flow_id
        assert result.flow_name == "Test Flow"
        assert result.status == BatchStatus.COMPLETED
        assert result.total_documents == 2
        assert result.completed_documents == 2
        assert result.skipped_documents == 1
        assert len(result.documents) == 1
        assert result.documents[0].selected_file_ids == ["file-1"]
        assert result.documents[0].files_read is not None
        assert result.documents[0].files_read[0].file_id == "file-1"
        assert result.documents[0].skip_reason is None
        assert result.documents[0].review_session_ids == ["session-gene"]
        assert result.documents[0].adapter_keys == ["gene"]
        assert result.documents[0].extraction_result_ids == ["extract-gene"]
        assert result.documents[0].origin_session_id == "origin-1"

    def test_batch_to_response_looks_up_flow_name(self):
        """batch_to_response should look up flow name if not provided."""
        mock_db = Mock()
        service = BatchService(mock_db)

        # Create a mock batch
        mock_batch = Mock()
        mock_batch.id = uuid4()
        mock_batch.flow_id = uuid4()
        mock_batch.status = BatchStatus.PENDING
        mock_batch.total_documents = 1
        mock_batch.completed_documents = 0
        mock_batch.failed_documents = 0
        mock_batch.skipped_documents = 0
        mock_batch.review_pending_documents = 0
        mock_batch.review_exhausted_documents = 0
        mock_batch.interrupted_documents = 0
        mock_batch.created_at = datetime.now(timezone.utc)
        mock_batch.started_at = None
        mock_batch.completed_at = None
        mock_batch.documents = []

        # Mock flow lookup
        with patch.object(service, 'get_flow_name', return_value="Looked Up Flow") as mock_get_flow:
            with patch.object(service, 'get_document_titles', return_value={}):
                result = service.batch_to_response(mock_batch)

        mock_get_flow.assert_called_once_with(mock_batch.flow_id)
        assert result.flow_name == "Looked Up Flow"

    @pytest.mark.parametrize("result_files", [{"file_id": "not-a-list"}, ["not-a-dict"]])
    def test_batch_to_response_rejects_corrupt_result_manifest(self, result_files):
        service = BatchService(Mock())
        batch = Mock()
        batch.flow_id = uuid4()
        document = Mock()
        document.id = uuid4()
        document.document_id = uuid4()
        document.result_files = result_files
        batch.documents = [document]

        with patch.object(service, "get_document_titles", return_value={}), patch.object(
            service, "get_documents_pending_supplements", return_value={},
        ), patch.object(
            service,
            "get_documents_handoff_metadata",
            return_value={document.id: {}},
        ), pytest.raises(ValueError, match="invalid canonical result_files manifest"):
            service.batch_to_response(batch, flow_name="Flow")

    def test_batch_to_response_looks_up_document_titles(self):
        """batch_to_response should look up document titles."""
        mock_db = Mock()
        service = BatchService(mock_db)

        doc_id = uuid4()

        # Create a mock batch with one document
        mock_batch = Mock()
        mock_batch.id = uuid4()
        mock_batch.flow_id = uuid4()
        mock_batch.status = BatchStatus.COMPLETED
        mock_batch.total_documents = 1
        mock_batch.completed_documents = 1
        mock_batch.failed_documents = 0
        mock_batch.skipped_documents = 0
        mock_batch.review_pending_documents = 0
        mock_batch.review_exhausted_documents = 0
        mock_batch.interrupted_documents = 0
        mock_batch.created_at = datetime.now(timezone.utc)
        mock_batch.started_at = datetime.now(timezone.utc)
        mock_batch.completed_at = datetime.now(timezone.utc)

        mock_doc = Mock()
        mock_doc.id = uuid4()
        mock_doc.document_id = doc_id
        mock_doc.position = 0
        mock_doc.status = BatchDocumentStatus.COMPLETED
        mock_doc.selected_file_ids = None
        mock_doc.files_read = None
        mock_doc.skip_reason = None
        mock_doc.result_files = []
        mock_doc.error_message = None
        mock_doc.review_details = None
        mock_doc.processing_time_ms = 500
        mock_doc.processed_at = datetime.now(timezone.utc)
        mock_doc.review_session_ids = None

        mock_batch.documents = [mock_doc]

        # Mock document titles lookup
        with patch.object(service, 'get_document_titles', return_value={doc_id: "My Document"}) as mock_titles, patch.object(
            service, 'get_documents_pending_supplements', return_value={},
        ), patch.object(
            service,
            'get_documents_handoff_metadata',
            return_value={mock_doc.id: {
                "adapter_keys": [],
                "extraction_result_ids": [],
                "extraction_result_refs": [],
                "flow_run_id": str(mock_batch.id),
                "origin_session_id": None,
            }},
        ):
            result = service.batch_to_response(mock_batch, flow_name="Flow")

        mock_titles.assert_called_once()
        assert result.documents[0].document_title == "My Document"

    def test_get_documents_handoff_metadata_populates_adapter_keys_from_extraction_refs_when_no_sessions(self):
        mock_db = Mock()
        service = BatchService(mock_db)
        batch = SimpleNamespace(id=uuid4())
        doc = SimpleNamespace(
            id=uuid4(),
            document_id=uuid4(),
            status=BatchDocumentStatus.COMPLETED,
            review_session_ids=None,
        )
        extraction_row_1 = SimpleNamespace(
            id=uuid4(),
            document_id=doc.document_id,
            adapter_key="gene",
            agent_key="gene_extractor",
            candidate_count=3,
            trace_id="trace-1",
            origin_session_id="origin-1",
            extraction_metadata=None,
        )
        extraction_row_2 = SimpleNamespace(
            id=uuid4(),
            document_id=doc.document_id,
            adapter_key="allele",
            agent_key="allele_extractor",
            candidate_count=1,
            trace_id="trace-1",
            origin_session_id="origin-1",
            extraction_metadata=None,
        )
        mock_db.execute.return_value.all.return_value = [extraction_row_1, extraction_row_2]

        metadata = service.get_documents_handoff_metadata(batch, [doc])

        assert metadata[doc.id]["adapter_keys"] == ["gene", "allele"]
        assert len(metadata[doc.id]["extraction_result_refs"]) == 2
        assert metadata[doc.id]["extraction_result_refs"][0]["candidate_count"] == 3
