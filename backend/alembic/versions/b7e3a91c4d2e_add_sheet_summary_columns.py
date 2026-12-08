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
    bind = op.get_bind()
    partial_files_count = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM pdf_document_files "
            "WHERE sheet_summary IS NOT NULL "
            "AND jsonb_array_length(COALESCE(sheet_summary->'omitted_sheets', '[]'::jsonb)) > 0"
        )
    ).scalar_one()
    if partial_files_count > 0:
        raise RuntimeError(
            "Cannot downgrade sheet_summary while partly-imported spreadsheet files exist; "
            "dropping pdf_document_files.sheet_summary would hide omitted-worksheet notices."
        )
    # Invalidate v4 / sheet-summary cached assessments so a later re-upgrade cannot reuse
    # a previously partial 'ok' cache row without its omitted_sheets list.
    bind.execute(
        sa.text(
            "DELETE FROM document_file_assessments "
            "WHERE sheet_summary IS NOT NULL OR check_version LIKE '4-%'"
        )
    )
    op.drop_column("pdf_document_files", "sheet_summary")
    op.drop_column("document_file_assessments", "sheet_summary")
