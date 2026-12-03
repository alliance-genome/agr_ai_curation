"""Deactivate custom agents that use the retired Alliance Disease Ontology schema.

Revision ID: f1649a1b2c3d
Revises: e1343a1b2c3d
"""

from alembic import op


revision = "f1649a1b2c3d"
down_revision = "e1343a1b2c3d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        UPDATE agents
        SET is_active = false, updated_at = now()
        WHERE is_active
          AND visibility <> 'system'
          AND output_schema_key = 'DiseaseValidationResult'
    """)


def downgrade() -> None:
    # Previously inactive copies cannot be distinguished from those retired here.
    raise RuntimeError("Retirement of custom Disease Ontology agents is forward-only")
