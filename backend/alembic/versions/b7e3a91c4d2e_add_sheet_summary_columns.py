"""Add nullable JSONB ``sheet_summary`` columns for per-worksheet spreadsheet checks (KANBAN-2294).

Adds ``sheet_summary`` to ``document_file_assessments`` (cached pre-import
assessment results) and ``pdf_document_files`` (persisted post-import file
metadata for the file list and document viewer).

Revision ID: b7e3a91c4d2e
Revises: f1296a1b2c3d
Create Date: 2026-12-08
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "b7e3a91c4d2e"
down_revision: Union[str, Sequence[str], None] = "f1296a1b2c3d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "document_file_assessments",
        sa.Column("sheet_summary", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "pdf_document_files",
        sa.Column("sheet_summary", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    raise RuntimeError(
        "The sheet_summary migration (b7e3a91c4d2e) is forward-only. "
        "Dropping sheet_summary columns would discard persisted omitted-worksheet "
        "records for imported supplements and cached v4 assessments."
    )
