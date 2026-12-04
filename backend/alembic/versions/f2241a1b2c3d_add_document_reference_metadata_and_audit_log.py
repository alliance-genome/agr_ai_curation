"""Add curator reference link metadata columns and document_reference_audit_log (KANBAN-2241).

Stores curator-resolved reference_title, external_ids (PMID/DOI), and
linked_by_user_id on pdf_document_reference_links without altering upload
origin provenance columns on pdf_documents, and adds a document-level audit
log table for reference link/unlink events.

Revision ID: f2241a1b2c3d
Revises: f2008a1b2c3d
Create Date: 2026-12-04
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f2241a1b2c3d"
down_revision: Union[str, Sequence[str], None] = "f2008a1b2c3d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "pdf_document_reference_links",
        sa.Column("reference_title", sa.Text(), nullable=True),
    )
    op.add_column(
        "pdf_document_reference_links",
        sa.Column(
            "external_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.add_column(
        "pdf_document_reference_links",
        sa.Column(
            "linked_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.user_id", ondelete="SET NULL"),
            nullable=True,
        ),
    )

    op.create_table(
        "document_reference_audit_log",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "document_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("pdf_documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("reference_curie", sa.String(length=128), nullable=False),
        sa.Column(
            "external_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column(
            "actor_user_id",
            sa.Integer(),
            sa.ForeignKey("users.user_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "action IN ('linked', 'unlinked')",
            name="ck_document_reference_audit_log_action",
        ),
    )
    op.create_index(
        "ix_document_reference_audit_log_document_created",
        "document_reference_audit_log",
        ["document_id", "created_at"],
    )


def downgrade() -> None:
    raise RuntimeError(
        "f2241a1b2c3d is forward-only and cannot be downgraded."
    )
