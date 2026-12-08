"""Add send_to_curation boolean column to batches.

Revision ID: a9c4e7f2b1d0
Revises: b7e3a91c4d2e
"""

from alembic import op
import sqlalchemy as sa


revision = "a9c4e7f2b1d0"
down_revision = "b7e3a91c4d2e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "batches",
        sa.Column(
            "send_to_curation",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
            comment="Whether completed documents should also run curation handoff into Review & Curate",
        ),
    )


def downgrade() -> None:
    raise RuntimeError(
        "The batch send_to_curation migration is forward-only. "
        "Dropping batches.send_to_curation would discard persisted batch opt-in preferences."
    )
