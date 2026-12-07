"""Align lagging curation_candidates.envelope_revision rows after historical envelope import (KANBAN-2230).

Earlier runs of ``import_historical_envelope()`` attached ``metadata.validation_history``
(backed by a ``validation_artifacts`` row with ``subject_kind = 'historical'`` and
``provenance->>'source_revision'`` equal to the pre-import revision), incremented
``domain_envelopes.revision`` by +1, and regenerated ``domain_envelope_objects`` at the
new revision without updating linked ``curation_candidates.envelope_revision`` rows.

This forward-only, idempotent data migration realigns only candidate rows that:
- belong to a ``domain_envelopes`` row referencing a ``validation_artifacts`` row with
  ``subject_kind = 'historical'`` and ``producer_id = 'historical:' || envelope_id``,
- have ``curation_candidates.envelope_revision`` equal to both the artifact's recorded
  ``provenance->'source_revision'`` and ``domain_envelopes.revision - 1`` (proving the
  candidate matched the envelope immediately prior to the +1 historical import bump and
  no subsequent envelope revision change occurred), and
- still have an intact matching ``domain_envelope_objects`` row for
  ``(envelope_id, object_id, envelope_revision = domain_envelopes.revision)``.

Revision ID: f2230a1b2c3d
Revises: f2247a1b2c3d
Create Date: 2026-12-07
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f2230a1b2c3d"
down_revision: Union[str, Sequence[str], None] = "f2247a1b2c3d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Realign intact lagging curation_candidates rows bumped by historical import."""
    op.execute(
        sa.text(
            """
            UPDATE curation_candidates AS cc
            SET envelope_revision = de.revision
            FROM domain_envelopes AS de
            JOIN validation_artifacts AS va
              ON va.id = (de.envelope_json -> 'metadata' -> 'validation_history' ->> 'artifact_id')
            WHERE cc.envelope_id = de.envelope_id
              AND cc.object_id IS NOT NULL
              AND cc.envelope_revision IS NOT NULL
              AND jsonb_typeof(de.envelope_json) = 'object'
              AND jsonb_typeof(de.envelope_json -> 'metadata') = 'object'
              AND jsonb_typeof(de.envelope_json -> 'metadata' -> 'validation_history') = 'object'
              AND jsonb_typeof(de.envelope_json -> 'metadata' -> 'validation_history' -> 'artifact_id') = 'string'
              AND va.subject_kind = 'historical'
              AND va.producer_id = 'historical:' || de.envelope_id
              AND jsonb_typeof(va.provenance) = 'object'
              AND va.provenance -> 'source_revision' = to_jsonb(cc.envelope_revision)
              AND cc.envelope_revision = de.revision - 1
              AND EXISTS (
                  SELECT 1
                  FROM domain_envelope_objects AS deo
                  WHERE deo.envelope_id = de.envelope_id
                    AND deo.object_id = cc.object_id
                    AND deo.envelope_revision = de.revision
              )
            """
        )
    )


def downgrade() -> None:
    raise RuntimeError(
        "f2230a1b2c3d is forward-only and cannot be downgraded; "
        "aligned candidate envelope revisions cannot be safely reverted."
    )
