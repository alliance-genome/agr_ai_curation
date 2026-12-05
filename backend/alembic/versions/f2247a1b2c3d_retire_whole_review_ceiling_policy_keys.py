"""Retire whole-review ceiling policy keys from persisted validation review rows (KANBAN-2247).

Strips the four retired whole-review ceiling keys (``extra_per_run``,
``extra_per_batch``, ``decision_entries``, ``evidence_refs``) from persisted
``validation_review_scopes.contract->'policy'`` and
``validation_review_episodes.policy`` JSONB documents so pre-existing rows
deserialize cleanly into ``ReviewLimits`` after upgrade, and sets persisted
``extra_attempts`` allowances to JSON ``null`` (uncapped).

Revision ID: f2247a1b2c3d
Revises: f2133a1b2c3d
Create Date: 2026-12-04
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f2247a1b2c3d"
down_revision: Union[str, Sequence[str], None] = "f2133a1b2c3d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Strip retired whole-review ceiling keys and uncap extra_attempts on persisted rows."""
    op.execute(
        sa.text(
            "ALTER TABLE validation_review_scopes "
            "DISABLE TRIGGER protect_validation_review_scopes"
        )
    )
    try:
        op.execute(
            sa.text(
                """
                UPDATE validation_review_scopes
                SET contract = jsonb_set(
                    contract,
                    '{policy}',
                    (contract->'policy')
                        - ARRAY['extra_per_run', 'extra_per_batch', 'decision_entries', 'evidence_refs'],
                    false
                )
                WHERE jsonb_typeof(contract) = 'object'
                  AND jsonb_typeof(contract->'policy') = 'object'
                  AND (contract->'policy') ?| ARRAY[
                      'extra_per_run',
                      'extra_per_batch',
                      'decision_entries',
                      'evidence_refs'
                  ]
                """
            )
        )
        op.execute(
            sa.text(
                """
                UPDATE validation_review_scopes
                SET contract = jsonb_set(
                    contract,
                    '{allowances,extra_attempts}',
                    'null'::jsonb,
                    false
                )
                WHERE jsonb_typeof(contract) = 'object'
                  AND jsonb_typeof(contract->'allowances') = 'object'
                  AND (contract->'allowances') ? 'extra_attempts'
                  AND (contract->'allowances'->'extra_attempts') <> 'null'::jsonb
                """
            )
        )
    finally:
        op.execute(
            sa.text(
                "ALTER TABLE validation_review_scopes "
                "ENABLE TRIGGER protect_validation_review_scopes"
            )
        )

    op.execute(
        sa.text(
            "ALTER TABLE validation_review_episodes "
            "DISABLE TRIGGER protect_validation_review_episodes"
        )
    )
    try:
        op.execute(
            sa.text(
                """
                UPDATE validation_review_episodes
                SET
                    policy = CASE
                        WHEN jsonb_typeof(policy) = 'object'
                        THEN policy
                            - ARRAY['extra_per_run', 'extra_per_batch', 'decision_entries', 'evidence_refs']
                        ELSE policy
                    END,
                    allowances = CASE
                        WHEN jsonb_typeof(allowances) = 'object'
                         AND allowances ? 'extra_attempts'
                         AND (allowances->'extra_attempts') <> 'null'::jsonb
                        THEN jsonb_set(allowances, '{extra_attempts}', 'null'::jsonb, false)
                        ELSE allowances
                    END
                WHERE (
                    jsonb_typeof(policy) = 'object'
                    AND policy ?| ARRAY[
                        'extra_per_run',
                        'extra_per_batch',
                        'decision_entries',
                        'evidence_refs'
                    ]
                )
                   OR (
                    jsonb_typeof(allowances) = 'object'
                    AND allowances ? 'extra_attempts'
                    AND (allowances->'extra_attempts') <> 'null'::jsonb
                )
                """
            )
        )
    finally:
        op.execute(
            sa.text(
                "ALTER TABLE validation_review_episodes "
                "ENABLE TRIGGER protect_validation_review_episodes"
            )
        )


def downgrade() -> None:
    raise NotImplementedError(
        "f2247a1b2c3d is forward-only and cannot be downgraded."
    )
