"""Keep paused jobs in the one-active-job constraint.

Revision ID: f1861a1b2c3d
Revises: f2230a1b2c3d
"""

from alembic import op
import sqlalchemy as sa

revision = "f1861a1b2c3d"
down_revision = "f2230a1b2c3d"
branch_labels = None
depends_on = None


def upgrade():
    table = "pdf_processing_jobs"
    op.drop_constraint("ck_pdf_processing_jobs_status", table, type_="check")
    op.create_check_constraint(
        "ck_pdf_processing_jobs_status",
        table,
        "status IN ('pending', 'running', 'paused', 'completed', 'failed', 'cancel_requested', 'cancelled')",
    )
    index = "uq_pdf_processing_jobs_one_active_per_document"
    op.drop_index(index, table_name=table)
    op.create_index(
        index,
        table,
        ["document_id"],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('pending', 'running', 'paused', 'cancel_requested')"
        ),
    )


def downgrade():
    raise NotImplementedError(
        "f1861a1b2c3d is forward-only. Paused waits require an explicit disposition before downgrading."
    )
