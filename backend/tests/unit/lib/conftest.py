"""Shared paper-file fixtures for the resolver and its runtime consumers."""

from unittest.mock import MagicMock
from uuid import uuid4

import pytest


@pytest.fixture
def paper_file_rows(monkeypatch):
    """An owned paper with two ready uploads and a pending supplement in tab order."""
    from src.models.sql.pdf_document import PDFDocumentFile

    paper_id = uuid4()
    rows = [
        PDFDocumentFile(
            id=uuid4(), document_id=paper_id, display_name=name, role=role, status=status,
            display_mode="local_pdf", chunk_index_start=start, chunk_index_end=start + 1,
            chunk_count=2, tab_order=position,
        )
        for position, (name, role, status, start) in enumerate([
            ("figures.pdf", "main", "ready", 0),
            ("figures.pdf", "supplement", "ready", 2),
            ("pending.pdf", "supplement", "pending", 4),
        ])
    ]
    session = MagicMock()
    session.scalar.return_value = paper_id
    session.execute.return_value.scalars.return_value.all.return_value = rows
    factory = MagicMock()
    factory.return_value.__enter__.return_value = session
    factory.begin.return_value.__enter__.return_value = session
    monkeypatch.setattr("src.models.sql.database.SessionLocal", factory)
    return rows
