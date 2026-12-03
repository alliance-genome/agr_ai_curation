"""Add workspace_layout and hidden_candidates to curation_review_sessions (KANBAN-2008).

Stores the resolved Curation window column layout applied at flow handoff and
the count of candidates hidden by row-filter rules so progress counts cover
visible records only while hidden records remain read-only.

Revision ID: f2008a1b2c3d
Revises: f1649a1b2c3d
Create Date: 2026-12-03
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f2008a1b2c3d"
down_revision: Union[str, Sequence[str], None] = "f1649a1b2c3d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "curation_review_sessions",
        sa.Column(
            "workspace_layout",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.add_column(
        "curation_review_sessions",
        sa.Column(
            "hidden_candidates",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.create_check_constraint(
        "ck_curation_review_sessions_hidden_nonnegative",
        "curation_review_sessions",
        "hidden_candidates >= 0",
    )


def downgrade() -> None:
    bind = op.get_bind()
    populated_sessions = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM curation_review_sessions "
            "WHERE workspace_layout IS NOT NULL OR hidden_candidates > 0"
        )
    ).scalar_one()
    if populated_sessions:
        raise RuntimeError(
            "Cannot downgrade curation_review_sessions layout columns while "
            f"{populated_sessions} session(s) have saved workspace_layout or hidden_candidates."
        )
    has_candidates_table = (
        bind.execute(sa.text("SELECT to_regclass('curation_candidates')")).scalar_one()
        is not None
    )
    if has_candidates_table:
        hidden_candidates = bind.execute(
            sa.text(
                "SELECT COUNT(*) FROM curation_candidates "
                "WHERE metadata ? 'layout_hidden'"
            )
        ).scalar_one()
        if hidden_candidates:
            raise RuntimeError(
                "Cannot downgrade curation_review_sessions layout columns while "
                f"{hidden_candidates} candidate(s) carry layout_hidden metadata."
            )
    op.drop_constraint(
        "ck_curation_review_sessions_hidden_nonnegative",
        "curation_review_sessions",
        type_="check",
    )
    op.drop_column("curation_review_sessions", "hidden_candidates")
    op.drop_column("curation_review_sessions", "workspace_layout")
