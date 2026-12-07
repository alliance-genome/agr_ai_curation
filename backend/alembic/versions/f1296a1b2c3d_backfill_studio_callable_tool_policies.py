"""Seed policies for existing Studio callables. Preserve explicit operator decisions.

Revision ID: f1296a1b2c3d
Revises: f1861a1b2c3d
"""

from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path

from alembic import op
import sqlalchemy as sa

revision = "f1296a1b2c3d"
down_revision = "f1861a1b2c3d"
branch_labels = None
depends_on = None

# Freeze the backfill scope so upgrades never reinstate unrelated revoked policies.
STUDIO_CALLABLES = (
    "get_available_agents",
    "get_chat_conversation",
    "get_chat_turn",
    "get_current_flow",
    "get_current_flow_instructions",
    "get_current_flow_node",
    "get_current_flow_projection_plan",
    "get_current_flow_topology",
    "get_current_flow_validation_schedule",
    "get_current_flow_validation_warnings",
    "get_domain_envelope_review_history",
    "get_domain_envelope_review_rows",
    "get_domain_envelope_state",
    "get_domain_pack_validation_plan",
    "get_evidence_revisions",
    "get_export_submission_readiness",
    "get_extraction_diagnostic_report",
    "get_extraction_timeline",
    "get_flow_templates",
    "get_prompt",
    "get_service_logs",
    "get_studio_capability_detail",
    "get_tool_call_detail",
    "get_tool_calls_page",
    "get_tool_calls_summary",
    "get_tool_details",
    "get_tool_inventory",
    "get_trace_conversation",
    "get_trace_costs",
    "get_trace_duplicates",
    "get_trace_model_live_context",
    "get_trace_payload",
    "get_trace_payloads",
    "get_trace_reconstruction",
    "get_trace_summary",
    "get_trace_tree",
    "get_trace_view",
    "inspect_saved_studio_resource",
    "inspect_workshop_profile",
    "list_domain_envelopes",
    "list_recent_chats",
    "propose_flow_draft_update",
    "propose_workshop_draft_update",
    "read_source_file",
    "read_studio_guide",
    "refresh_workshop_prompt",
    "report_tool_failure",
    "request_workshop_action",
    "search_chat_history",
    "search_codebase",
    "search_studio_capabilities",
    "search_traces",
    "submit_prompt_suggestion",
    "validate_flow",
)


def upgrade():
    path = Path(__file__).with_name("z8a9b0c1d2e3_add_tool_policies_table.py")
    spec = spec_from_file_location("tool_policy_seeds", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Cannot load tool policy seed source")
    seeds = module_from_spec(spec)
    spec.loader.exec_module(seeds)
    defaults = seeds._load_default_tool_policies()
    connection = op.get_bind()
    for key in STUDIO_CALLABLES:
        policy = defaults[key]
        connection.execute(sa.text("""
            INSERT INTO tool_policies
                (tool_key, display_name, description, category,
                 curator_visible, allow_attach, allow_execute, config)
            VALUES
                (:tool_key, :display_name, :description, :category,
                 :curator_visible, :allow_attach, :allow_execute, CAST(:config AS jsonb))
            ON CONFLICT (tool_key) DO NOTHING
        """), {**policy, "tool_key": key, "config": json.dumps(policy["config"])})


def downgrade():
    raise RuntimeError(
        "The Studio tool policy backfill is forward-only. "
        "Removing these policies could discard operator decisions."
    )
