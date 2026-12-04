from src.models.sql.batch import Batch, BatchDocument, BatchDocumentStatus


def test_batch_document_has_review_session_ids_column():
    assert "review_session_ids" in BatchDocument.__table__.columns
    column = BatchDocument.__table__.columns["review_session_ids"]
    assert column.nullable is True


def test_batch_reading_files_and_skipped_columns_exist():
    assert BatchDocumentStatus.SKIPPED.value == "skipped"
    assert "skipped_documents" in Batch.__table__.columns
    assert Batch.__table__.columns["skipped_documents"].nullable is False

    for col_name in ("selected_file_ids", "selected_file_names", "files_read", "skip_reason"):
        assert col_name in BatchDocument.__table__.columns
        assert BatchDocument.__table__.columns[col_name].nullable is True
