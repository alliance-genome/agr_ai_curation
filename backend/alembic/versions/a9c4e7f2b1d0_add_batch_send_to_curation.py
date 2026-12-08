"""Add send_to_curation boolean column to batches.

Revision ID: a9c4e7f2b1d0
Revises: f1296a1b2c3d
"""

from alembic import op
import sqlalchemy as sa


revision = "a9c4e7f2b1d0"
down_revision = "f1296a1b2c3d"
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
    op.drop_column("batches", "send_to_curation")
