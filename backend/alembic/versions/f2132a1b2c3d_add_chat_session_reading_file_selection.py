"""Add persisted Reading file selection columns on chat_sessions (KANBAN-2132).

Stores per-session explicit PDFDocumentFile ID selection bound to the active
document so default all-ready behavior is unambiguously distinct from an
explicit subset (including an empty [] "Nothing selected" state).

Revision ID: f2132a1b2c3d
Revises: f2241a1b2c3d
Create Date: 2026-12-04
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f2132a1b2c3d"
down_revision: Union[str, Sequence[str], None] = "f2241a1b2c3d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "chat_sessions",
        sa.Column(
            "reading_customized",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "chat_sessions",
        sa.Column(
            "reading_document_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("pdf_documents.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "chat_sessions",
        sa.Column(
            "reading_file_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        "ck_chat_sessions_reading_file_ids_array",
        "chat_sessions",
        "reading_file_ids IS NULL OR jsonb_typeof(reading_file_ids) = 'array'",
    )
    op.create_check_constraint(
        "ck_chat_sessions_reading_customized_state",
        "chat_sessions",
        "(reading_customized = false AND reading_document_id IS NULL AND reading_file_ids IS NULL) "
        "OR (reading_customized = true AND reading_file_ids IS NOT NULL)",
    )
    op.create_index(
        "ix_chat_sessions_reading_document_id",
        "chat_sessions",
        ["reading_document_id"],
        postgresql_where=sa.text("reading_document_id IS NOT NULL"),
    )


def downgrade() -> None:
    raise RuntimeError(
        "f2132a1b2c3d is forward-only and cannot be downgraded."
    )
