"""Add batch per-paper file selection, SKIPPED status, and persisted files_read (KANBAN-2133).

Adds:
- ``skipped`` value on the ``batchdocumentstatus`` PostgreSQL enum.
- ``batches.skipped_documents`` (Integer NOT NULL DEFAULT 0).
- ``batch_documents.selected_file_ids`` (JSONB, nullable array check).
- ``batch_documents.files_read`` (JSONB, nullable array check).
- ``batch_documents.skip_reason`` (Text, nullable).

Revision ID: f2133a1b2c3d
Revises: f2132a1b2c3d
Create Date: 2026-12-04
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f2133a1b2c3d"
down_revision: Union[str, Sequence[str], None] = "f2132a1b2c3d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE batchdocumentstatus ADD VALUE IF NOT EXISTS 'skipped'")
    op.add_column(
        "batches",
        sa.Column(
            "skipped_documents",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "batch_documents",
        sa.Column(
            "selected_file_ids",
            postgresql.JSONB(none_as_null=True),
            nullable=True,
        ),
    )
    op.add_column(
        "batch_documents",
        sa.Column(
            "files_read",
            postgresql.JSONB(none_as_null=True),
            nullable=True,
        ),
    )
    op.add_column(
        "batch_documents",
        sa.Column(
            "skip_reason",
            sa.Text(),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        "ck_batch_documents_selected_file_ids_array",
        "batch_documents",
        "selected_file_ids IS NULL OR jsonb_typeof(selected_file_ids) = 'array'",
    )
    op.create_check_constraint(
        "ck_batch_documents_files_read_array",
        "batch_documents",
        "files_read IS NULL OR jsonb_typeof(files_read) = 'array'",
    )


def downgrade() -> None:
    raise RuntimeError(
        "f2133a1b2c3d is forward-only and cannot be downgraded."
    )
