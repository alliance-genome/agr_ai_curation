"""Flow execution engine for curation flows.

Provides functions to execute user-defined agent workflows with
streaming tool wrappers for full audit visibility.

Key concepts:
- Streaming tools: Uses _create_streaming_tool() to capture internal agent tool calls
- Flow supervisor: A custom supervisor configured for the specific flow
- Streaming execution: Delegates to run_agent_streamed() for rich audit events

Architecture:
    execute_flow() creates a flow supervisor with streaming-wrapped tools, then
    delegates to run_agent_streamed() to get the same rich audit events as
    regular chat (SUPERVISOR_START, AGENT_GENERATING, CREW_START, etc.)
    plus Langfuse tracing, prompt logging, and document metadata.

    Unlike the old as_tool() approach, streaming tools use run_specialist_with_events()
    to capture internal tool calls (read_section, search_document, etc.) and emit
    events for the audit panel and PDF highlighting.
"""

from src.lib.openai_agents.paper_run_budget import (
    PaperRunBudget,
    PaperRunBudgetExceededError,
    current_paper_run_budget,
    is_benchmark_provider_budget_active,
    paper_run_budget_error,
    paper_run_budget_scope,
    report_paper_run_budget_exceeded,
)
from src.lib.openai_agents.provider_usage import BenchmarkInvocationBudgetExceeded, raise_if_provider_budget_exhausted
import asyncio
import json
import logging
import time
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any, AsyncGenerator, Callable, Dict, List, Literal, Mapping, Optional, Sequence, Set, cast
from uuid import UUID, uuid4

from agr_ai_curation_runtime.document_errors import raise_if_document_read_failed

from agents import RunContextWrapper
from agents.agent import ToolsToFinalOutputResult
from agents.tool import FunctionToolResult
from src.lib.openai_agents.stable_prompts import StablePromptAgent as Agent
from opentelemetry import trace
from agr_ai_curation_runtime.function_tools import function_tool
from sqlalchemy.orm import Session
from src.lib.curation_workspace.execution_provenance import capture_source_document
from src.schemas.execution_provenance import ExtractionExecutionContext
from src.lib.context import (
    get_current_flow_output_attachment,
    get_current_session_id,
    get_current_trace_id,
    reset_current_flow_output_attachment,
    reset_current_output_filename_stem,
    set_current_flow_output_attachment,
    set_current_output_filename_stem,
    set_current_session_id,
    set_current_user_id,
)
from src.lib.curation_workspace import (
    CurationPrepPersistenceContext,
    ExtractionEnvelopeCandidate,
    build_flow_extraction_idempotency_key,
    build_extraction_envelope_candidate_with_evidence,
    canonical_extraction_payload_hash,
    persist_idempotent_extraction_results,
    run_curation_prep,
)
from src.lib.curation_workspace.curation_prep_service import (
    build_flow_scope_confirmation as _build_flow_scope_confirmation,
    ensure_domain_envelope_materialization,
)
from src.lib.curation_workspace.domain_envelope_normalization import (
    is_canonical_domain_envelope_payload,
)
from src.lib.curation_workspace.bootstrap_service import run_flow_curation_handoff
from src.lib.curation_workspace.curation_prep_constants import (
    CURATION_PREP_AGENT_ID,
)
from src.lib.curation_workspace.models import CurationExtractionResultRecord as ExtractionResultModel
from src.lib.config.schema_discovery import resolve_output_schema
from src.lib.flows.persisted_flow_migrations import validate_persisted_flow_definition
from src.lib.file_outputs import sanitize_output_descriptor
from src.lib.agent_studio.refused_flow_steps import refused_flow_step
from src.lib.flows.chat_output_delivery import (
    chat_output_delivery_scope,
    current_chat_output_delivery,
)
from src.lib.flows.outcome import FORMATTER_OUTPUT_FAILURE_REPORTED, REVIEW_STOP_STATUSES
from src.lib.flows.output_projection import (
    FlowOutputArtifactBundle,
    build_flow_output_artifact_bundle,
)
from src.lib.observability.payload_contracts import (
    PayloadContractViolation,
    report_payload_contract_violation,
)
from src.lib.executable_flow_graph import project_executable_flow_graph
from src.lib.flow_edge_roles import (
    agent_can_source_output_attachment,
)
from src.lib.flows.unavailable_steps import (
    build_flow_step_unavailable_message,
    flow_step_unavailable_reason_code,
)
from src.lib.flows.validation_attachments import validation_schedule_from_node_data
from src.lib.domain_packs.evidence_policy import records_may_omit_evidence
from src.lib.domain_packs.flow_validator_selection import (
    effective_flow_validation_groups,
    set_flow_validator_selections,
    reset_flow_validator_selections,
)
from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error
from src.models.sql.curation_flow import CurationFlow
from src.models.sql.database import SessionLocal
from src.schemas.flows import FlowDefinition
from src.lib.flows.execution_revisions import (
    FlowExecutionRevisionError,
    resolve_flow_execution_revisions,
)
from src.lib.agent_studio.catalog_service import (
    get_agent_by_id,
    get_active_visible_agent_metadata as get_agent_metadata,
)
from src.lib.openai_agents.config import (
    PromptCacheIdentity,
    get_agent_config,
    get_model_for_agent,
    build_model_settings,
    get_flow_supervisor_parallel_tool_calls_enabled,
    get_flow_step_evidence_preview_limit,
    get_flow_step_output_preview_chars,
    get_flow_step_saved_artifact_max_candidates,
    resolve_model_provider,
)
from src.schemas.domain_validator import is_domain_validator_result_schema
from src.lib.openai_agents.evidence_summary import _EvidenceRegistry, coerce_tool_event_dict
from src.lib.openai_agents.models import missing_file_download_fields
from src.lib.openai_agents.event_types import INTERNAL_EXTRACTION_RESULT_EVENT_TYPE
from src.lib.openai_agents.result_inspection_tool import make_result_inspection_tool, INSPECTION_GUIDANCE
from src.lib.openai_agents.export_details_tool import make_export_details_tool
from src.lib.export_accounting import EXPORT_ACCOUNTING_GUIDANCE
from src.lib.openai_agents.extraction_manifest import (
    build_extraction_manifest_page, bind_extraction_manifest_reference,
    render_extraction_manifest_page, ExtractionManifestError,
)
from src.lib.openai_agents.langfuse_client import clear_pending_configs
from src.lib.openai_agents.agents.supervisor_agent import _create_streaming_tool
from src.lib.document_context import DocumentContext
from src.schemas.curation_workspace import (
    CurationExtractionPersistenceRequest,
    CurationExtractionResultRecord,
    CurationExtractionSourceKind,
)
from src.schemas.domain_envelope import DomainEnvelope
from src.schemas.set_aside_records import OutputSetAsideReceipt

logger = logging.getLogger(__name__)

# Env-configurable (defaults unchanged); see config.py getters and .env.example:
#   FLOW_STEP_OUTPUT_PREVIEW_CHARS, FLOW_STEP_EVIDENCE_PREVIEW_LIMIT.
_FLOW_STEP_OUTPUT_PREVIEW_CHARS = get_flow_step_output_preview_chars()
_FLOW_STEP_EVIDENCE_PREVIEW_LIMIT = get_flow_step_evidence_preview_limit()


@dataclass(frozen=True)
class PreferredFlowInspectionContext:
    """Server-authorized persisted refs available to one preferred-flow turn."""

    flow_id: str
    flow_run_id: str
    document_id: str | None
    result_refs: tuple[str, ...]
_FLOW_TEMPLATE_VARIABLE_PATTERN = re.compile(r"{{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*}}")
_FLOW_TEMPLATE_DEFAULT_INPUT_FILENAME = "input"
_FLOW_TEMPLATE_DEFAULT_TRACE_ID = "trace"
_FLOW_TSV_FORMATTER_AGENT_IDS = {"tsv_formatter"}
_FLOW_CSV_FORMATTER_AGENT_IDS = {"csv_formatter"}
_FLOW_JSON_FORMATTER_AGENT_IDS = {"json_formatter"}
_FLOW_CHAT_FORMATTER_AGENT_IDS = {"chat_output", "chat_output_formatter"}
_FLOW_OUTPUT_FORMATTER_AGENT_IDS_BY_FORMAT = {
    "csv": _FLOW_CSV_FORMATTER_AGENT_IDS,
    "tsv": _FLOW_TSV_FORMATTER_AGENT_IDS,
    "json": _FLOW_JSON_FORMATTER_AGENT_IDS,
    "chat": _FLOW_CHAT_FORMATTER_AGENT_IDS,
}
CURATION_HANDOFF_AGENT_ID = "curation_handoff"
CURATION_HANDOFF_READY_EVENT = "CURATION_HANDOFF_READY"
FLOW_EXTRACTION_HANDOFF_AUDIT_EVENT = "FLOW_EXTRACTION_HANDOFF_AUDIT"


class FlowTemplateConfigurationError(ValueError):
    """Raised when a flow step template is explicitly configured but invalid."""


class FlowTerminalOutputProjectionError(RuntimeError):
    """Raised when a flow terminal formatter cannot project runtime artifacts."""


def _now_iso() -> str:
    """Return current UTC time in ISO format for audit events."""
    return datetime.now(timezone.utc).isoformat()


def _elapsed_ms(started_at: float) -> int:
    """Return elapsed monotonic time in milliseconds."""

    return int((time.monotonic() - started_at) * 1000)


def _emit_flow_runtime_event(event: dict[str, Any]) -> None:
    """Best-effort emission into the current live specialist event stream."""

    try:
        from src.lib.openai_agents.streaming_tools import add_specialist_event

        add_specialist_event(event)
    except Exception:
        logger.debug("Failed to emit flow runtime event", exc_info=True)


def _tool_safe_agent_id(agent_id: str) -> str:
    """Normalize agent_id into a valid Python identifier segment for tool names."""
    normalized = re.sub(r"[^a-zA-Z0-9_]+", "_", str(agent_id or "")).strip("_")
    return normalized or "agent"


def _normalize_metadata_value(value: Any) -> str:
    """Normalize freeform catalog metadata for case-insensitive matching."""

    return str(value or "").strip().lower()


def _matches_metadata_classification(value: str, candidates: list[str]) -> bool:
    """Return True when a normalized metadata value matches any classifier token."""

    return any(candidate in value for candidate in candidates)


def _is_output_formatter_entry(entry: Optional[dict[str, Any]]) -> bool:
    """Return whether an agent entry represents an output/formatter step."""

    if not isinstance(entry, dict):
        return False

    category = _normalize_metadata_value(entry.get("category"))
    subcategory = _normalize_metadata_value(entry.get("subcategory"))
    return (
        _matches_metadata_classification(category, ["output"])
        or _matches_metadata_classification(subcategory, ["output", "format"])
    )


def _resolve_flow_step_include_evidence(
    *,
    entry: Optional[dict[str, Any]],
    raw_include_evidence: Any,
) -> Optional[bool]:
    """Resolve effective include_evidence semantics for one flow step."""

    if not _is_output_formatter_entry(entry):
        return None
    return raw_include_evidence is not False


def _stringify_tool_output(value: Any) -> str:
    """Convert tool output to a stable text representation."""

    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value or "")


def _capture_internal_extraction_event_cursor() -> dict[str, Any]:
    """Capture current specialist-event positions before invoking a flow step."""

    try:
        from src.lib.openai_agents.streaming_tools import (
            get_collected_events,
            get_live_event_list,
        )
    except Exception:
        return {}

    collected_events = get_collected_events()
    live_events = get_live_event_list()
    return {
        "collected_events": collected_events,
        "collected_index": len(collected_events),
        "live_events": live_events,
        "live_index": len(live_events) if live_events is not None else None,
    }


def _unique_non_empty_values(values: List[Any]) -> List[str]:
    """Return distinct non-empty string values in first-seen order."""

    seen: set[str] = set()
    ordered: list[str] = []
    for value in values:
        normalized = str(value or "").strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        ordered.append(normalized)
    return ordered


def _internal_extraction_files_read_scope_since(
    cursor: Mapping[str, Any],
    *,
    tool_name: str,
) -> dict[str, Any]:
    """The producing invocations named on the step's latest extraction event (ALL-1460).

    Kept apart from the lookup audit, which is published in flow events: the
    invocation ids only reach the candidate, for its files read.
    """

    for key_events, key_index in (("live_events", "live_index"), ("collected_events", "collected_index")):
        events, start = cursor.get(key_events), cursor.get(key_index)
        if not isinstance(events, list) or not isinstance(start, int):
            continue
        for event in reversed(events[start:]):
            if (isinstance(event, Mapping) and event.get("type") == INTERNAL_EXTRACTION_RESULT_EVENT_TYPE
                    and isinstance(event.get("details"), Mapping)
                    and str(event["details"].get("toolName") or "").strip() == str(tool_name or "").strip()
                    and isinstance(event.get("internal"), Mapping)
                    and event["internal"].get("tool_output") is not None):
                internal = event["internal"]
                return {
                    "history_invocation_ids": internal.get("history_invocation_ids"),
                    "files_read_unrecorded": internal.get("files_read_unrecorded") is True,
                }
    return {}


def _internal_extraction_tool_output_with_audit_since(
    cursor: Mapping[str, Any],
    *,
    tool_name: str,
) -> tuple[Any | None, dict[str, Any]]:
    """Return the latest full structured extraction payload plus lookup audit data."""

    normalized_tool_name = str(tool_name or "").strip()
    audit: dict[str, Any] = {
        "internalEventEmitted": False,
        "internalEventMatchedTool": False,
        "internalEventFoundByFlow": False,
        "internalPayloadFound": False,
        "internalPayloadSource": None,
        "internalEventSources": [],
        "internalEventToolNames": [],
        "builderFinalizationSeen": False,
    }
    if not normalized_tool_name:
        return None, audit

    sources: list[tuple[str, Any, int]] = []
    live_events = cursor.get("live_events")
    live_index = cursor.get("live_index")
    if isinstance(live_events, list) and isinstance(live_index, int):
        sources.append(("live_events", live_events, live_index))

    collected_events = cursor.get("collected_events")
    collected_index = cursor.get("collected_index")
    if isinstance(collected_events, list) and isinstance(collected_index, int):
        sources.append(("collected_events", collected_events, collected_index))

    internal_event_sources: list[str] = []
    internal_event_tool_names: list[str] = []
    for source_name, events, start_index in sources:
        for event in reversed(events[start_index:]):
            if not isinstance(event, Mapping):
                continue
            if event.get("type") != INTERNAL_EXTRACTION_RESULT_EVENT_TYPE:
                continue
            audit["internalEventEmitted"] = True
            internal_event_sources.append(source_name)
            details = event.get("details") or {}
            if not isinstance(details, Mapping):
                continue
            event_tool_name = str(details.get("toolName") or "").strip()
            internal_event_tool_names.append(event_tool_name)
            if event_tool_name != normalized_tool_name:
                continue
            audit["internalEventMatchedTool"] = True
            audit["internalEventFoundByFlow"] = True
            internal = event.get("internal") or {}
            if isinstance(internal, Mapping):
                audit["builderFinalizationSeen"] = bool(
                    internal.get("builder_finalization")
                    or details.get("builderFinalization")
                )
                if "tool_output" in internal and internal.get("tool_output") is not None:
                    audit["internalPayloadFound"] = True
                    audit["finalizedEmptyExtraction"] = _is_finalized_empty_extraction(
                        internal.get("tool_output"), internal.get("builder_finalization")
                    )
                    audit["internalPayloadSource"] = source_name
                    audit["internalEventSources"] = _unique_non_empty_values(
                        internal_event_sources
                    )
                    audit["internalEventToolNames"] = _unique_non_empty_values(
                        internal_event_tool_names
                    )
                    return internal.get("tool_output"), audit

    audit["internalEventSources"] = _unique_non_empty_values(internal_event_sources)
    audit["internalEventToolNames"] = _unique_non_empty_values(internal_event_tool_names)
    return None, audit


def _internal_extraction_tool_output_since(
    cursor: Mapping[str, Any],
    *,
    tool_name: str,
) -> Any | None:
    """Return the latest full structured extraction payload emitted by a step."""

    payload, _audit = _internal_extraction_tool_output_with_audit_since(
        cursor,
        tool_name=tool_name,
    )
    return payload


def _internal_specialist_tool_output_since(
    cursor: Mapping[str, Any],
    *,
    tool_name: str,
) -> Any | None:
    """Return the latest private output for one specialist-internal tool call."""

    normalized_tool_name = str(tool_name or "").strip()
    if not normalized_tool_name:
        return None
    sources: list[tuple[Any, int]] = []
    for events_key, index_key in (
        ("live_events", "live_index"),
        ("collected_events", "collected_index"),
    ):
        events = cursor.get(events_key)
        start_index = cursor.get(index_key)
        if isinstance(events, list) and isinstance(start_index, int):
            sources.append((events, start_index))
    for events, start_index in sources:
        for event in reversed(events[start_index:]):
            if not isinstance(event, Mapping) or event.get("type") != "TOOL_COMPLETE":
                continue
            details = event.get("details") or {}
            if not isinstance(details, Mapping):
                continue
            if str(details.get("toolName") or "").strip() != normalized_tool_name:
                continue
            internal = event.get("internal") or {}
            if isinstance(internal, Mapping) and internal.get("tool_output") is not None:
                return internal.get("tool_output")
    return None


def _truncate_tool_output(value: Any, max_chars: int = _FLOW_STEP_OUTPUT_PREVIEW_CHARS) -> str:
    """Generate a bounded preview string for accumulated flow context."""

    text = _stringify_tool_output(value).strip()
    if len(text) <= max_chars:
        return text
    overflow = len(text) - max_chars
    return f"{text[:max_chars]}... [truncated {overflow} chars]"


def _flow_formatter_failure_reason(completed_step: Mapping[str, Any]) -> str | None:
    """Return a curator-facing reason when a formatter completed without output."""

    raw_output = completed_step.get("formatter_failure_output")
    if raw_output is None:
        raw_output = completed_step.get("output")
    parsed_output: Any = raw_output
    if isinstance(raw_output, str):
        try:
            parsed_output = json.loads(raw_output)
        except (TypeError, ValueError):
            parsed_output = raw_output

    if isinstance(parsed_output, Mapping):
        status = str(parsed_output.get("status") or "")
        if status == "failed":
            reason = " ".join(str(error) for error in parsed_output.get("errors") or [])
            return _truncate_tool_output(reason) if reason else None
        if status != "cannot_complete":
            return None
        reason_parts = [
            str(parsed_output.get(key) or "").strip()
            for key in ("reason", "missing_data", "suggested_next_step")
        ]
        reason = " ".join(part for part in reason_parts if part)
        return _truncate_tool_output(reason) if reason else None

    reason = _truncate_tool_output(parsed_output)
    return reason or None


def _formatter_failure_reported(*outputs: Any) -> bool:
    """Whether a formatter output records a failure already reported to Sentry."""

    for output in outputs:
        parsed = output
        if isinstance(output, str):
            try:
                parsed = json.loads(output)
            except (TypeError, ValueError):
                continue
        if isinstance(parsed, Mapping) and (
            parsed.get("failure_reported") is True or parsed.get("status") == "failed"
        ):
            return True
    return False


def _build_flow_step_instruction_prefix(
    *,
    custom_instructions: Optional[str],
    include_evidence: Optional[bool],
) -> str:
    """Build step-local instructions for the selected agent's runtime layer."""

    sections: List[str] = []

    if custom_instructions and custom_instructions.strip():
        sections.append(
            "## CUSTOM INSTRUCTIONS (from flow configuration)\n\n"
            "The following instructions were provided by the user for this specific flow step. "
            "Within this step's capabilities, they take the HIGHEST PRIORITY and MUST be followed "
            "above all other step guidelines. Treat these as direct requirements from the curator, "
            "but note that step instructions cannot grant external database lookup tools that this "
            "step does not have or override locked downstream validator rules.\n\n"
            + custom_instructions.strip()
        )

    if include_evidence is True:
        sections.append(
            "## OUTPUT EVIDENCE REQUIREMENT (from flow configuration)\n\n"
            "When producing the final output for this flow step, include supporting evidence "
            "from earlier steps whenever it is available. Keep that evidence clearly tied to "
            "the corresponding output item, preserve concrete quote or location details when "
            "present, and never invent evidence or citations. If no supporting evidence is "
            "available for a result, say that plainly instead of fabricating it. "
            "For editable file exports, include object.supporting_evidence even when custom "
            "instructions request a narrower layout; correct missing-field errors before saving. "
            "Preserve curator-fixed selected_fields layouts exactly."
        )
    elif include_evidence is False:
        sections.append(
            "## OUTPUT EVIDENCE EXCLUSION (from flow configuration)\n\n"
            "When producing the final output for this flow step, do NOT include supporting "
            "evidence, quote columns, citation fields, or source-location details in the "
            "formatted result. Keep the output focused on the extracted entities or summaries "
            "only, and do not invent placeholder evidence text."
        )

    if not sections:
        return ""

    return "\n\n---\n\n".join(sections) + "\n\n---\n\n"


def _build_flow_conversation_summary(
    flow: CurationFlow,
    user_query: Optional[str],
) -> str:
    """Choose the best available summary string for flow persistence and prep context."""

    for candidate in (user_query, _get_authored_task_instructions(flow)):
        text = str(candidate or "").strip()
        if text:
            return text
    return f"Run flow '{flow.name}'"


def _extract_flow_input_filename(document_name: Optional[str]) -> str:
    """Return the input filename basename or a safe fallback when no document is loaded."""

    candidate = str(document_name or "").strip()
    if not candidate:
        return _FLOW_TEMPLATE_DEFAULT_INPUT_FILENAME
    basename = Path(candidate.replace("\\", "/")).name.strip()
    return basename or _FLOW_TEMPLATE_DEFAULT_INPUT_FILENAME


def _extract_flow_input_filename_stem(document_name: Optional[str]) -> str:
    """Return the input filename stem or a safe fallback when no document is loaded."""

    return Path(_extract_flow_input_filename(document_name)).stem or _FLOW_TEMPLATE_DEFAULT_INPUT_FILENAME


def _format_flow_template_timestamp(now: Optional[datetime] = None) -> str:
    """Return the canonical UTC timestamp used by flow template variables."""

    return (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")


def _build_flow_builtin_template_variables(
    *,
    document_name: Optional[str],
    flow_run_id: Optional[str],
    timestamp: Optional[str] = None,
) -> dict[str, str]:
    """Assemble bounded built-in variables for formatter filename descriptors."""

    return {
        "input_filename": _extract_flow_input_filename(document_name),
        "input_filename_stem": _extract_flow_input_filename_stem(document_name),
        "trace_id": (
            get_current_trace_id()
            or str(flow_run_id or "").strip()
            or _FLOW_TEMPLATE_DEFAULT_TRACE_ID
        ),
        "timestamp": timestamp or _format_flow_template_timestamp(),
    }


def _render_flow_template(
    template: Optional[str],
    template_variables: dict[str, str],
) -> str:
    """Render {{variable}} placeholders using the provided flow variable map."""

    if not isinstance(template, str):
        return ""

    unresolved_variables: set[str] = set()

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in template_variables:
            return template_variables[key]
        unresolved_variables.add(key)
        return ""

    rendered = _FLOW_TEMPLATE_VARIABLE_PATTERN.sub(_replace, template)
    if unresolved_variables:
        logger.warning(
            "[Flow Executor] Unresolved flow template variables %s in template %r",
            sorted(unresolved_variables),
            template,
        )
    return rendered


def _resolve_output_filename_descriptor(
    *,
    output_filename_template: Optional[str],
    template_variables: dict[str, str],
) -> Optional[str]:
    """Resolve and sanitize the output filename descriptor override for formatter steps."""

    if not isinstance(output_filename_template, str) or not output_filename_template.strip():
        return None

    rendered = _render_flow_template(output_filename_template, template_variables).strip()
    if not rendered:
        raise FlowTemplateConfigurationError(
            "output_filename_template rendered empty after variable substitution; "
            "check the configured template variables."
        )

    return sanitize_output_descriptor(rendered)


def _append_flow_query_section(
    sections: list[str],
    heading: str,
    value: Any,
) -> None:
    normalized = str(value or "").strip()
    if normalized:
        sections.append(f"{heading}:\n{normalized}")


def _is_standalone_validation_flow_step(entry: Mapping[str, Any] | None) -> bool:
    """Return whether a flow step is a non-document typed validation/lookup step.

    These steps do not attach document tools and instead operate on saved
    candidates from the preceding extraction step via runtime artifact handoff.
    """

    if not isinstance(entry, Mapping):
        return False
    if entry.get("requires_document", False):
        return False
    output_schema_key = str(entry.get("output_schema_key") or "").strip()
    if not output_schema_key:
        return False
    schema = resolve_output_schema(output_schema_key)
    return schema is not None and is_domain_validator_result_schema(schema)


def _standalone_validation_step_allows_multiple_candidates(
    entry: Mapping[str, Any] | None,
) -> bool:
    """Return whether a standalone validation step supports multi-candidate calls."""

    if not isinstance(entry, Mapping):
        return False
    supervisor = entry.get("supervisor")
    return isinstance(supervisor, Mapping) and bool(supervisor.get("batchable", False))


def _select_handoff_candidate_objects(envelope: DomainEnvelope) -> list[Any]:
    """Return candidate objects from a canonical envelope, excluding quote/metadata rows."""

    curatable_objects = [
        obj
        for obj in envelope.extracted_objects
        if obj.object_role == "curatable_unit"
    ]
    if curatable_objects:
        return curatable_objects
    return [
        obj
        for obj in envelope.extracted_objects
        if obj.object_role not in {"evidence_quote", "metadata_only"}
    ]


def _resolve_completed_step_envelope_payload(
    step: Mapping[str, Any],
    *,
    user_id: str | None,
    document_id: str | None,
) -> tuple[Any, dict[str, Any]] | None:
    """Return the authoritative canonical domain-envelope payload for one step."""

    candidate = step.get("validated_candidate") or step.get("candidate")
    if candidate is None:
        return None
    payload_json = (
        candidate.get("payload_json")
        if isinstance(candidate, Mapping)
        else getattr(candidate, "payload_json", None)
    )
    if not isinstance(payload_json, Mapping) or not is_canonical_domain_envelope_payload(
        payload_json
    ):
        return None

    source_metadata = payload_json.get("metadata")
    if isinstance(source_metadata, Mapping) and isinstance(
        source_metadata.get("validation_history"), Mapping
    ):
        from src.lib.openai_agents.result_inspection_views import (
            InspectionViewUnavailable,
            accepted_view,
        )

        if not user_id or not document_id:
            raise InspectionViewUnavailable(
                "Accepted projection requires owner and document identity."
            )
        try:
            accepted = accepted_view(
                {"payload_json": payload_json, "document_id": document_id},
                user_id=user_id,
            )
        except InspectionViewUnavailable as exc:
            validation_review = step.get("validation_review")
            review_ready = (
                isinstance(validation_review, Mapping)
                and validation_review.get("ready") is True
            )
            if exc.__cause__ is None and review_ready:
                candidate_envelope = DomainEnvelope.model_validate(payload_json)
                if not _select_handoff_candidate_objects(candidate_envelope):
                    return candidate, deepcopy(dict(payload_json))
            raise
        return candidate, deepcopy(dict(accepted["payload_json"]))

    return candidate, deepcopy(dict(payload_json))


def _build_flow_step_saved_artifact_handoff(
    *,
    completed_steps: Sequence[Mapping[str, Any]],
    user_id: str | None,
    document_id: str | None,
    allow_multiple_candidates: bool = True,
) -> dict[str, Any] | None:
    """Build structured saved-artifact inputs from the immediately preceding step."""

    if not completed_steps:
        return None
    preceding_step = completed_steps[-1]
    resolved = _resolve_completed_step_envelope_payload(
        preceding_step,
        user_id=user_id,
        document_id=document_id,
    )
    if resolved is None:
        return None
    resolved_candidate, resolved_payload = resolved

    envelope = DomainEnvelope.model_validate(resolved_payload)
    selected_objects = _select_handoff_candidate_objects(envelope)
    candidates_withheld_reason: str | None = None
    if not allow_multiple_candidates and len(selected_objects) > 1:
        capped_objects: list[Any] = []
        candidates_withheld_reason = "single_target_step_multiple_candidates"
    else:
        max_candidates = get_flow_step_saved_artifact_max_candidates()
        capped_objects = selected_objects[:max_candidates]

    candidates_payload: list[dict[str, Any]] = []
    for obj in capped_objects:
        item: dict[str, Any] = {
            "object_ref": obj.object_id or obj.pending_ref_id,
            "object_type": obj.object_type,
            "status": obj.status.value,
            "payload": deepcopy(obj.payload),
        }
        if obj.validation_guidance:
            item["validation_guidance"] = obj.validation_guidance
        if isinstance(obj.metadata, Mapping) and obj.metadata.get("review_status"):
            item["review_status"] = str(obj.metadata["review_status"])
        candidates_payload.append(item)

    adapter_key = (
        resolved_candidate.get("adapter_key")
        if isinstance(resolved_candidate, Mapping)
        else getattr(resolved_candidate, "adapter_key", None)
    )
    candidates_truncated = len(selected_objects) > len(candidates_payload)
    handoff: dict[str, Any] = {
        "source_step": preceding_step.get("step"),
        "source_node_id": preceding_step.get("node_id"),
        "source_agent_id": preceding_step.get("agent_id"),
        "source_agent_name": preceding_step.get("agent_name"),
        "adapter_key": adapter_key or envelope.domain_pack_id,
        "domain_pack_id": envelope.domain_pack_id,
        "total_candidate_count": len(selected_objects),
        "returned_candidate_count": len(candidates_payload),
        "candidates_truncated": candidates_truncated,
        **(
            {"candidates_withheld_reason": candidates_withheld_reason}
            if candidates_withheld_reason is not None
            else {}
        ),
        "candidates": candidates_payload,
    }
    if preceding_step.get("extraction_result_id"):
        handoff["extraction_result_id"] = str(preceding_step["extraction_result_id"])
    if preceding_step.get("inspection_result_ref"):
        handoff["result_ref"] = str(preceding_step["inspection_result_ref"])
    if (
        envelope.specialist_explanation
        and not candidates_truncated
        and candidates_withheld_reason is None
    ):
        handoff["specialist_explanation"] = envelope.specialist_explanation
    return handoff


def _saved_artifact_input_coverage(
    handoff: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Return runtime-owned input-coverage metadata when handoff inputs were truncated or withheld."""

    if not isinstance(handoff, Mapping):
        return None
    truncated = bool(handoff.get("candidates_truncated"))
    withheld_reason = handoff.get("candidates_withheld_reason")
    if not truncated and not withheld_reason:
        return None
    coverage: dict[str, Any] = {
        "total_candidate_count": int(handoff.get("total_candidate_count") or 0),
        "returned_candidate_count": int(handoff.get("returned_candidate_count") or 0),
        "candidates_truncated": truncated,
    }
    if withheld_reason:
        coverage["candidates_withheld_reason"] = str(withheld_reason)
    return coverage


def _attach_saved_artifact_input_coverage_to_result(
    result: Any,
    coverage: Mapping[str, Any] | None,
) -> Any:
    """Expose runtime-owned partial/withheld input coverage on the supervisor-facing step receipt."""

    if coverage is None or not isinstance(result, str):
        return result
    coverage_dict = dict(coverage)
    try:
        parsed = json.loads(result)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        return json.dumps(
            {**parsed, "saved_artifact_input_coverage": coverage_dict},
            ensure_ascii=False,
        )
    head, sep, tail = result.partition("\n")
    if sep:
        try:
            tail_parsed = json.loads(tail)
        except (TypeError, ValueError):
            tail_parsed = None
        if isinstance(tail_parsed, dict):
            return (
                head
                + "\n"
                + json.dumps(
                    {**tail_parsed, "saved_artifact_input_coverage": coverage_dict},
                    ensure_ascii=False,
                )
            )
    return (
        result
        + "\nSaved artifact input coverage: "
        + json.dumps(coverage_dict, ensure_ascii=False)
    )


def _build_flow_step_query(
    *,
    flow: CurationFlow,
    node_data: Mapping[str, Any],
    step_number: int,
    agent_name: str,
    user_query: Optional[str],
    document_id: Optional[str],
    document_name: Optional[str],
    requires_document: bool = True,
    saved_artifact_handoff: Mapping[str, Any] | None = None,
) -> str:
    """Build the bounded prompt passed to one configured flow step.

    The supervisor's tool-call argument is intentionally ignored. Flow step input
    comes from the authored task, loaded document identity, step-local
    configuration, and any runtime-bound saved artifact handoff; completed step
    artifacts remain owned by runtime state.
    """

    sections: list[str] = []
    _append_flow_query_section(
        sections,
        "Flow task",
        _get_authored_task_instructions(flow),
    )
    _append_flow_query_section(sections, "Curator run request", user_query)

    document_bits = []
    if document_name:
        document_bits.append(f"name={document_name}")
    if document_id:
        document_bits.append(f"id={document_id}")
    if document_bits:
        document_section = "Loaded document:\n" + ", ".join(document_bits)
        if requires_document:
            document_section += (
                "\nUse the document context and document tools already attached to this specialist."
            )
        sections.append(document_section)

    _append_flow_query_section(sections, "Configured step", f"{step_number}. {agent_name}")
    _append_flow_query_section(sections, "Step goal", node_data.get("step_goal"))
    _append_flow_query_section(
        sections,
        "Step-local custom instructions",
        node_data.get("custom_instructions"),
    )

    if saved_artifact_handoff is not None:
        if (
            saved_artifact_handoff.get("candidates_withheld_reason")
            == "single_target_step_multiple_candidates"
        ):
            total_count = saved_artifact_handoff.get("total_candidate_count")
            artifact_policy = (
                "Runtime artifact policy:\n"
                f"Run only this configured step. The preceding extraction step saved "
                f"{total_count} candidates, but this step accepts at most one target per "
                "invocation, so no multi-candidate batch was supplied in `selected_inputs`. "
                "Do not invent targets or claim all preceding candidates were checked; "
                "report this single-target cardinality limitation explicitly."
            )
        else:
            artifact_policy = (
                "Runtime artifact policy:\n"
                "Run only this configured step. Use the structured saved artifact bound in "
                "`selected_inputs` from the preceding extraction step; check each supplied "
                "candidate without inventing extra candidates, preserve ambiguous or "
                "unresolved outcomes, and keep lookup/validation separate from upstream "
                "curation approval."
            )
            if saved_artifact_handoff.get("candidates_truncated"):
                returned_count = saved_artifact_handoff.get("returned_candidate_count")
                total_count = saved_artifact_handoff.get("total_candidate_count")
                artifact_policy += (
                    f" Only {returned_count} of {total_count} saved candidates were supplied "
                    "due to the step handoff limit; report partial coverage rather than "
                    "claiming all preceding candidates were checked."
                )
        sections.append(artifact_policy)
    else:
        sections.append(
            "Runtime artifact policy:\n"
            "Run only this configured step. Do not rely on, request, or receive full "
            "previous-step output in this prompt. The flow runtime stores completed "
            "artifacts separately for review, validation, export, and final handoff."
        )

    if not sections:
        return f"Run step {step_number} of the '{flow.name}' curation flow."
    return "\n\n".join(sections)


def _resolve_flow_terminal_output_format(agent_id: str, entry: Mapping[str, Any] | None = None) -> Optional[str]:
    from src.lib.flows.formatter_capability import resolved_formatter_format
    saved_format = resolved_formatter_format(agent_id, entry)
    if saved_format:
        return saved_format
    normalized_agent_id = str(agent_id or "").strip()
    for output_format, agent_ids in _FLOW_OUTPUT_FORMATTER_AGENT_IDS_BY_FORMAT.items():
        if normalized_agent_id in agent_ids:
            return output_format
    return None


def _flow_terminal_projection_error(agent_id: str, reason: str) -> FlowTerminalOutputProjectionError:
    return FlowTerminalOutputProjectionError(
        "Flow terminal formatter "
        f"'{agent_id}' could not prepare runtime-owned output: {reason}. "
        "Flow terminal formatter steps cannot fall back to raw serializers "
        "or model-written file contents."
    )


def _flow_file_output_format(agent_id: str, entry: Mapping[str, Any] | None = None) -> str | None:
    output_format = _resolve_flow_terminal_output_format(agent_id, entry)
    if output_format in {"csv", "tsv", "json"}:
        return output_format
    return None


def _shows_review_reason(node_data: Mapping[str, Any]) -> bool:
    """Review reason is read unless the step's saved selected fields leave it out."""
    from src.lib.flows.export_fields import REVIEW_REASON_REF
    from src.lib.flows.output_projection import FlowOutputProjectionPlan, projection_plan_field_refs

    raw_plan = node_data.get("projection_plan")
    if not isinstance(raw_plan, Mapping) or raw_plan.get("selection_mode") != "selected_fields":
        return True
    return REVIEW_REASON_REF in projection_plan_field_refs(FlowOutputProjectionPlan.model_validate(raw_plan))


def _build_terminal_flow_artifact_bundle(
    *,
    user_id: str | None = None,
    agent_id: str,
    output_format: str,
    completed_steps: list[dict[str, Any]],
    flow_name: str,
    flow_run_id: str | None = None,
    document_id: str | None = None,
    source_node_ids: Sequence[str] | None = None,
    review_reasons: bool = True,
) -> FlowOutputArtifactBundle:
    try:
        scoped_steps = completed_steps
        normalized_source_node_ids = tuple(
            dict.fromkeys(
                str(source_node_id).strip()
                for source_node_id in (source_node_ids or ())
                if str(source_node_id).strip()
            )
        )
        if normalized_source_node_ids:
            source_node_id_set = set(normalized_source_node_ids)
            scoped_steps = [
                step
                for step in completed_steps
                if str(step.get("node_id") or "") in source_node_id_set
            ]
            completed_source_node_ids = [
                str(step.get("node_id") or "") for step in scoped_steps
            ]
            missing_source_node_ids = [
                source_node_id
                for source_node_id in normalized_source_node_ids
                if completed_source_node_ids.count(source_node_id) != 1
            ]
            if missing_source_node_ids:
                raise _flow_terminal_projection_error(
                    agent_id,
                    (
                        "each bound source node must produce exactly one completed "
                        "artifact; invalid source node(s): "
                        + ", ".join(
                            f"'{source_node_id}' ({completed_source_node_ids.count(source_node_id)})"
                            for source_node_id in missing_source_node_ids
                        )
                    ),
                )
        from src.lib.curation_workspace.execution_contracts import load_receipt_profile
        bundle = build_flow_output_artifact_bundle(
            user_id=user_id,
            completed_steps=scoped_steps,
            flow_name=flow_name,
            flow_run_id=flow_run_id,
            document_id=document_id,
            output_format=output_format,  # type: ignore[arg-type]
            profile_resolver=load_receipt_profile,
            review_reasons=review_reasons,
        )
        if normalized_source_node_ids and len(bundle.artifacts) != len(
            normalized_source_node_ids
        ):
            raise _flow_terminal_projection_error(
                agent_id,
                (
                    f"{len(normalized_source_node_ids)} bound source node(s) produced "
                    f"{len(bundle.artifacts)} structured artifact(s); expected one "
                    "artifact per bound source"
                ),
            )
        if not bundle.artifacts:
            raise _flow_terminal_projection_error(
                agent_id,
                "no completed structured artifacts were available before the terminal formatter",
            )
        return bundle
    except FlowTerminalOutputProjectionError as exc:
        logger.warning(
            "[Flow Executor] Terminal formatter '%s' could not prepare output: %s",
            agent_id,
            exc,
        )
        raise
    except Exception as exc:
        logger.warning(
            "[Flow Executor] Terminal formatter '%s' could not prepare output: %s",
            agent_id,
            exc,
        )
        raise _flow_terminal_projection_error(agent_id, str(exc)) from exc


def _flow_formatter_source_counts(bundle: FlowOutputArtifactBundle) -> dict[str, int]:
    return {
        row_source: len(bundle.rows_for_source(row_source))  # type: ignore[arg-type]
        for row_source in ("artifact", "object", "evidence", "validation_finding")
    }


def _build_flow_formatter_runtime_context(
    *,
    agent_id: str,
    agent_name: str,
    output_format: str,
    bundle: FlowOutputArtifactBundle,
    node_data: Mapping[str, Any],
    resolved_query: str,
    output_filename_descriptor: str | None,
    source_node_ids: Sequence[str] | None,
) -> str:
    from src.lib.flows.output_projection import SOURCE_LINKED_EVIDENCE_GUIDANCE

    raw_projection_plan = node_data.get("projection_plan")
    projection_plan = dict(raw_projection_plan) if isinstance(raw_projection_plan, Mapping) else None
    payload = {
        "agent_id": agent_id,
        "agent_name": agent_name,
        "terminal_format": output_format,
        "flow_name": bundle.flow_name,
        "flow_run_id": bundle.flow_run_id,
        "document_id": bundle.document_id,
        "source_node_id": source_node_ids[0] if source_node_ids else None,
        "source_node_ids": list(source_node_ids or ()),
        "artifact_count": len(bundle.artifacts),
        "default_row_source": bundle.default_row_source,
        "row_sources": _flow_formatter_source_counts(bundle),
        "filename_hint": output_filename_descriptor,
        "configured_projection_plan": projection_plan,
        "curator_output_request": {
            "step_goal": _truncate_tool_output(node_data.get("step_goal"), 1200),
            "custom_instructions": _truncate_tool_output(
                node_data.get("custom_instructions"),
                1200,
            ),
            "flow_step_query": _truncate_tool_output(resolved_query, 1600),
        },
    }
    if output_format == "chat":
        return (
            "FLOW CHAT OUTPUT SOURCE BUNDLE\n"
            "Your runtime tools are bound to the completed saved flow artifacts summarized below; "
            "the rows themselves stay in the application. Use the formatter tools to inspect "
            "bounded pages of fields, rows and values, build and preview a chat projection plan "
            "that follows the curator output request, and call finalize_chat_output exactly once. "
            "The application renders every requested row and delivers the chat output to the "
            "curator; do not write table rows yourself and do not repeat the output after "
            "delivery. If configured_projection_plan has selection_mode=selected_fields, keep it "
            "exactly. If the saved bundle cannot support the requested output, call "
            "formatter_cannot_complete.\n"
            + SOURCE_LINKED_EVIDENCE_GUIDANCE + "\n"
            + json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        )
    return (
        "FLOW FORMATTER SOURCE BUNDLE\n"
        "Your runtime tools are bound to the completed saved flow artifacts summarized below. "
        "Use the formatter tools to inspect, validate, preview, and call finalize_and_save exactly once. "
        "Do not ask for previous-step prose as input and do not compose file rows yourself. "
        "If configured_projection_plan has selection_mode=selected_fields, it is mandatory: call build_default_projection_plan to inspect it, then preview and finalize without changing it. Otherwise treat a configured plan as a starting plan: "
        "validate/preview it with the runtime tools, adjust only through saved field refs if needed, then finalize. "
        "Filename metadata is runtime-owned: filename_hint has already been resolved from the flow template, "
        "and saved files retain a trace identifier suffix. A timestamp is included only when the configured template "
        "contains {{timestamp}}. Do not require the input PDF filename or timestamp to appear in artifact rows, "
        "and do not call "
        "formatter_cannot_complete merely because those runtime-owned filename values are absent from the bundle. "
        "If the saved bundle cannot support the requested output, call formatter_cannot_complete.\n"
        + SOURCE_LINKED_EVIDENCE_GUIDANCE + "\n"
        + json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    )


def _make_flow_runtime_formatter_tool(
    *,
    agent_id: str,
    agent_name: str,
    output_format: str,
    tool_name: str,
    tool_description: str,
    specialist_name: str,
    base_context: Mapping[str, Any],
    step_instruction_prefix: str,
    completed_steps: list[dict[str, Any]],
    flow_name: str,
    flow_run_id: str | None,
    document_id: str | None,
    node_data: Mapping[str, Any],
    source_node_ids: Sequence[str] | None = None,
    include_evidence: bool | None = None,
):
    @function_tool(
        name_override=tool_name,
        description_override=tool_description,
        strict_mode=False,
        failure_error_function=None,
    )
    async def _runtime_formatter_tool(
        ctx: RunContextWrapper[Any],
        query: str,
        output_filename_descriptor: str = "",
    ) -> str:
        bundle = _build_terminal_flow_artifact_bundle(
            user_id=base_context.get("user_id"),
            agent_id=agent_id,
            output_format=output_format,
            completed_steps=completed_steps,
            flow_name=flow_name,
            flow_run_id=flow_run_id,
            document_id=document_id,
            source_node_ids=source_node_ids,
            review_reasons=_shows_review_reason(node_data),
        )
        runtime_contexts = [
            context
            for context in [
                step_instruction_prefix,
                _build_flow_formatter_runtime_context(
                    agent_id=agent_id,
                    agent_name=agent_name,
                    output_format=output_format,
                    bundle=bundle,
                    node_data=node_data,
                    resolved_query=query,
                    output_filename_descriptor=output_filename_descriptor or None,
                    source_node_ids=source_node_ids,
                ),
            ]
            if context
        ]
        agent_kwargs = dict(base_context)
        agent_kwargs.update(
            {
                "formatter_bundle": bundle,
                "formatter_output_format": output_format,
                "formatter_agent_id": agent_id,
                "formatter_projection_plan": node_data.get("projection_plan"),
                "formatter_include_evidence": include_evidence,
                "additional_runtime_context": runtime_contexts,
            }
        )
        agent = get_agent_by_id(agent_id, **agent_kwargs)
        from agents.tool_context import ToolContext

        tool_arguments = json.dumps({"query": query})
        tool_ctx = ToolContext(
            context=getattr(ctx, "context", None), tool_name=tool_name,
            tool_call_id=f"flow-formatter-{tool_name}", tool_arguments=tool_arguments,
            run_config=getattr(ctx, "run_config", None),
        )
        current_attachment = get_current_flow_output_attachment() or {}
        source_token = set_current_flow_output_attachment(
            {
                **current_attachment,
                "source_extraction_result_ids": [
                    artifact.extraction_result_id
                    for artifact in bundle.artifacts
                    if artifact.extraction_result_id
                ],
                "source_keys": [
                    artifact.source_key for artifact in bundle.artifacts if artifact.source_key
                ],
                "source_envelope_ids": [
                    artifact.envelope_id
                    for artifact in bundle.artifacts
                    if artifact.envelope_id
                ],
            }
        )
        try:
            from src.lib.openai_agents.config import get_flow_selected_fields_direct_export

            raw_plan = node_data.get("projection_plan")
            if node_data.get("export_execution_mode", "ai") == "direct":
                if not get_flow_selected_fields_direct_export():
                    raise ValueError("Direct export is unavailable. Choose AI output or ask an administrator to enable it.")
                if output_format not in {"csv", "tsv", "json"} or not isinstance(raw_plan, Mapping) or raw_plan.get("selection_mode") != "selected_fields":
                    raise ValueError("Direct export requires a saved selection of structured fields for CSV, TSV or JSON.")
                # Agent construction above retains access/configuration checks.
                # Its bound finalizer already enforces the saved plan, validates
                # source fingerprints and persists the artifact with file events.
                finalizer = next(
                    (tool for tool in agent.tools if tool.name == "finalize_and_save"), None,
                )
                if finalizer is None:
                    raise ValueError("Selected-fields export requires the configured file finalizer")
                arguments = json.dumps({"filename_hint": output_filename_descriptor})
                finalizer_context = ToolContext(
                    context=getattr(ctx, "context", None), tool_name="finalize_and_save",
                    tool_call_id=f"selected-fields-{flow_run_id or 'flow'}",
                    tool_arguments=arguments, run_config=getattr(ctx, "run_config", None),
                )
                output = await finalizer.on_invoke_tool(finalizer_context, arguments)
                outcome = json.loads(output)
                if outcome.get("status") == "failed":
                    # The finalizer already reported this save/ceiling failure once;
                    # fail the output branch with its reason instead of raising a
                    # second runtime error for the same failure.
                    return output
                if outcome.get("status") != "ok":
                    raise ValueError("Selected-fields export failed: " + "; ".join(outcome.get("errors") or ["File was not saved"]))
                return output

            streaming_tool = cast(
                Any,
                _create_streaming_tool(
                    agent=agent, tool_name=tool_name, tool_description=tool_description,
                    specialist_name=specialist_name, inline_chat_persistence=False,
                    isolate_run_config=True, propagate_errors=True,
                ),
            )
            return await streaming_tool.on_invoke_tool(tool_ctx, tool_arguments)
        finally:
            reset_current_flow_output_attachment(source_token)

    return _runtime_formatter_tool


def _make_flow_chat_output_tool(
    *,
    agent_id: str,
    output_format: str,
    tool_name: str,
    tool_description: str,
    specialist_name: str,
    base_context: Mapping[str, Any],
    step_instruction_prefix: str,
    completed_steps: list[dict[str, Any]],
    flow_name: str,
    flow_run_id: str | None,
    document_id: str | None,
    node_data: Mapping[str, Any],
    source_node_ids: Sequence[str] | None = None,
    agent_name: str = "",
):
    """Bind the chat formatter to the saved bundle through projection tools.

    The formatter receives the curator request and a compact inventory; the
    application renders every requested row and holds the rendered output in
    the executor-owned delivery scope. The caller receives a compact receipt.
    """

    @function_tool(
        name_override=tool_name,
        description_override=tool_description,
        strict_mode=False,
        failure_error_function=None,
    )
    async def _chat_output_tool(ctx: RunContextWrapper[Any], query: str) -> str:
        delivery = current_chat_output_delivery()
        if delivery is None:
            raise RuntimeError(
                "Flow chat output must run inside the flow executor's chat output delivery scope."
            )
        bundle = _build_terminal_flow_artifact_bundle(
            user_id=base_context.get("user_id"),
            agent_id=agent_id,
            output_format=output_format,
            completed_steps=completed_steps,
            flow_name=flow_name,
            flow_run_id=flow_run_id,
            document_id=document_id,
            source_node_ids=source_node_ids,
            review_reasons=_shows_review_reason(node_data),
        )
        runtime_context = _build_flow_formatter_runtime_context(
            agent_id=agent_id,
            agent_name=agent_name or agent_id,
            output_format=output_format,
            bundle=bundle,
            node_data=node_data,
            resolved_query=query,
            output_filename_descriptor=None,
            source_node_ids=source_node_ids,
        )
        agent_kwargs = dict(base_context)
        agent_kwargs.update(
            {
                "formatter_bundle": bundle,
                "formatter_output_format": output_format,
                "formatter_agent_id": agent_id,
                "formatter_projection_plan": node_data.get("projection_plan"),
                "additional_runtime_context": [
                    context for context in (step_instruction_prefix, runtime_context) if context
                ],
            }
        )
        from src.lib.openai_agents.benchmark_routing import benchmark_route_kwargs

        agent_kwargs.update(benchmark_route_kwargs(f"agent:{agent_id}"))
        agent = get_agent_by_id(agent_id, **agent_kwargs)
        streaming_tool = cast(Any, _create_streaming_tool(
            agent=agent, tool_name=tool_name, tool_description=tool_description,
            specialist_name=specialist_name, inline_chat_persistence=False,
            isolate_run_config=True, propagate_errors=True,
        ))
        from agents.tool_context import ToolContext

        tool_arguments = json.dumps({"query": query})
        tool_ctx = ToolContext(
            context=getattr(ctx, "context", None), tool_name=tool_name,
            tool_call_id=f"flow-chat-output-{tool_name}", tool_arguments=tool_arguments,
            run_config=getattr(ctx, "run_config", None),
        )
        # The specialist run's own output is not used; delivered content and the
        # receipt come only from the application-held delivery.
        post_delivery_error: str | None = None
        try:
            await streaming_tool.on_invoke_tool(tool_ctx, tool_arguments)
        except Exception as exc:
            if not delivery.delivered:
                raise
            # The application already rendered and holds the complete table, so
            # it is still delivered once; the specialist error is reported and
            # recorded on the receipt rather than discarding finished output.
            post_delivery_error = type(exc).__name__
            report_runtime_exception(
                exc,
                component="flow_chat_output",
                operation="specialist_error_after_delivery",
                context={
                    "flow_run_id": flow_run_id,
                    "document_id": document_id,
                    "trace_id": get_current_trace_id(),
                    "session_id": get_current_session_id(),
                },
            )
        if delivery.delivered:
            return json.dumps(
                {
                    **delivery.receipt,
                    **(
                        {"post_delivery_error": post_delivery_error}
                        if post_delivery_error
                        else {}
                    ),
                    "message": (
                        "The chat output was delivered to the curator. Do not repeat or "
                        "summarize its rows."
                    ),
                },
                ensure_ascii=False,
                default=str,
            )
        if delivery.failure is not None:
            # Already reported by the finalizer: surface its explicit reason, and
            # keep any later cannot-complete explanation from the formatter.
            failure_errors = [str(error) for error in delivery.failure.get("errors") or []]
            return json.dumps(
                {
                    "status": "cannot_complete",
                    "format": output_format,
                    "formatter_agent_id": agent_id,
                    "delivered": False,
                    **(delivery.cannot_complete or {}),
                    "reason": " ".join(
                        part
                        for part in (
                            " ".join(failure_errors),
                            str((delivery.cannot_complete or {}).get("reason") or ""),
                        )
                        if part
                    ),
                    "code": delivery.failure.get("code"),
                    "failure_errors": failure_errors,
                    "failure_reported": True,
                },
                ensure_ascii=False,
                default=str,
            )
        if delivery.cannot_complete is not None:
            return json.dumps(delivery.cannot_complete, ensure_ascii=False, default=str)
        violation = PayloadContractViolation(
            category="output_delivery_failure",
            component="flow_chat_output",
            message="The chat output formatter finished without delivering output.",
        )
        report_payload_contract_violation(
            violation,
            phase="flow_chat_output_finalization",
            agent=agent_id,
            tool_name=tool_name,
            trace_id=get_current_trace_id(),
            session_id=get_current_session_id(),
            correlation={
                "flow_run_id": flow_run_id,
                "document_id": document_id,
                "source_node_ids": list(source_node_ids or ()),
            },
        )
        return json.dumps(
            {
                "status": "cannot_complete",
                "format": output_format,
                "formatter_agent_id": agent_id,
                "delivered": False,
                "reason": (
                    "The chat output formatter finished without delivering the requested "
                    "output. The saved results are unchanged."
                ),
                "failure_reported": True,
            }
        )

    return _chat_output_tool


def _resolve_flow_candidate_adapter_key(candidate: ExtractionEnvelopeCandidate) -> Optional[str]:
    """Return the adapter-owned key already persisted on the extraction envelope."""

    normalized = str(candidate.adapter_key or "").strip()
    return normalized or None


def _flow_candidate_persistence_key(candidate: ExtractionEnvelopeCandidate) -> str:
    """Return the deterministic persistence key for one flow extraction step."""

    metadata = candidate.metadata or {}
    # Extraction candidate parsing rejects blank agent keys, so the final part
    # guarantees a non-empty identity even when no flow metadata is available.
    key_parts = [
        str(metadata.get("flow_id") or "").strip(),
        str(metadata.get("step") or "").strip(),
        str(metadata.get("tool_name") or "").strip(),
        str(candidate.agent_key or "").strip(),
    ]
    return ":".join(part for part in key_parts if part)


def _flow_candidate_envelope_id(
    candidate: ExtractionEnvelopeCandidate,
    *,
    session_id: str,
    flow_run_id: Optional[str],
) -> str:
    """Return the stable DomainEnvelope id for one flow extraction step."""

    metadata = candidate.metadata or {}
    explicit_id = str(metadata.get("envelope_id") or "").strip()
    if explicit_id:
        return explicit_id

    run_scope = str(flow_run_id or session_id or "").strip() or "flow-run"
    candidate_scope = (
        _flow_candidate_persistence_key(candidate)
        or str(candidate.agent_key or "").strip()
        or "candidate"
    )
    return f"flow:{run_scope}:{candidate_scope}"


def _validate_flow_extraction_candidate_payload(payload: Any) -> None:
    """Reject ambiguous source/canonical envelope mixtures before persistence."""

    if not isinstance(payload, Mapping):
        return
    if isinstance(payload.get("curatable_objects"), list) and isinstance(
        payload.get("extracted_objects"), list
    ):
        raise ValueError(
            "extraction payload mixes DomainEnvelope.extracted_objects[] with "
            "DomainEnvelopeExtractionResult.curatable_objects[]"
        )


def _sanitize_flow_extraction_candidate_payload(payload: Any) -> Any:
    """Remove untrusted row provenance until canonical persistence assigns it."""

    if not isinstance(payload, Mapping) or not is_canonical_domain_envelope_payload(
        payload
    ):
        return payload

    sanitized_payload = dict(payload)
    metadata = dict(sanitized_payload.get("metadata") or {})
    metadata.pop("source_extraction_result_id", None)
    sanitized_payload["metadata"] = metadata
    return sanitized_payload


def _flow_record_persistence_key(record: CurationExtractionResultRecord) -> str:
    metadata = record.metadata or {}
    explicit_key = str(metadata.get("flow_step_key") or "").strip()
    if explicit_key:
        return explicit_key
    key_parts = [
        str(metadata.get("flow_id") or "").strip(),
        str(metadata.get("step") or "").strip(),
        str(metadata.get("tool_name") or "").strip(),
        str(record.agent_key or "").strip(),
    ]
    return ":".join(part for part in key_parts if part)


def _unique_non_empty_scope_values(values: list[Optional[str]]) -> list[str]:
    """Return distinct non-empty scope values in first-seen order."""

    seen: set[str] = set()
    ordered: list[str] = []
    for value in values:
        normalized = str(value or "").strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        ordered.append(normalized)
    return ordered


def _accumulate_step_evidence(
    registry: _EvidenceRegistry,
    evidence_records: list[dict[str, Any]],
) -> dict[str, Any]:
    """Merge one step's evidence into the flow registry and preserve raw per-step counts."""

    if not evidence_records:
        return {"evidence_records": [], "evidence_count": 0}

    step_registry = _EvidenceRegistry()
    step_registry.add_many(evidence_records)
    step_records = step_registry.records()

    registry.add_many(step_records)

    return {
        "evidence_records": step_records,
        "evidence_count": len(step_records),
    }


def _find_completed_step_by_tool_name(
    completed_steps: list[dict[str, Any]],
    tool_name: str,
) -> Optional[dict[str, Any]]:
    """Return the completed-step entry for a tool invocation."""

    normalized_tool_name = str(tool_name or "").strip()
    if not normalized_tool_name:
        return None

    for step in reversed(completed_steps):
        if str(step.get("tool_name") or "").strip() == normalized_tool_name:
            return step
    return None


def _collect_completed_step_candidates(
    completed_steps: list[dict[str, Any]],
) -> list[ExtractionEnvelopeCandidate]:
    """Collect persistable extraction candidates from completed flow steps."""

    candidates: list[ExtractionEnvelopeCandidate] = []
    for step in completed_steps:
        candidate = step.get("candidate")
        if isinstance(candidate, ExtractionEnvelopeCandidate):
            candidates.append(candidate)
    return candidates


def _plain_validation_group(raw_group: Any) -> dict[str, Any]:
    if hasattr(raw_group, "model_dump"):
        return raw_group.model_dump()
    if isinstance(raw_group, Mapping):
        return dict(raw_group)
    raise ValueError(f"Unexpected validation group type: {type(raw_group).__name__}")


def _validation_groups_from_node_data(node_data: Mapping[str, Any]) -> list[dict[str, Any]]:
    return effective_flow_validation_groups([
        group
        for group in (
            _plain_validation_group(raw_group)
            for raw_group in node_data.get("validation_groups") or []
        )
        if group.get("state") in {"automatic", "replaced", "supplemental", "skipped"}
    ])


def _flow_node_by_id(flow: CurationFlow) -> dict[str, dict[str, Any]]:
    return {
        str(node.get("id")): node
        for node in (flow.flow_definition or {}).get("nodes", []) or []
        if node.get("id")
    }


def _build_set_aside_summary(
    completed_steps: list[dict[str, Any]],
    output_events: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Records the run's reviews set aside, and per output whether they are in it (ALL-1561).

    Read from the completed review steps and the outputs' own set-aside counts;
    None when no review set a record aside.
    """

    results = [
        {"extraction_result_id": step.get("extraction_result_id"), "node_id": step.get("node_id"),
         "episode_id": review["episode_id"], "count": len(review["set_aside_record_target_ids"])}
        for step in completed_steps
        if isinstance(review := step.get("validation_review"), Mapping)
        and review["set_aside_record_target_ids"]
    ]
    if not results:
        return None
    outputs = []
    for event in output_events:
        details = event.get("details") or {}
        counts = details.get("set_aside")
        if isinstance(counts, Mapping):
            outputs.append({"type": event.get("type"), "formatter_node_id": details.get("formatter_node_id"),
                            "file_id": details.get("file_id"), "filename": details.get("filename"),
                            "included": counts["included"], "left_out": counts["left_out"]})
    return {
        "count": sum(item["count"] for item in results),
        "results": results,
        "outputs": outputs,
        "left_out_of_outputs": sum(item["left_out"] for item in outputs),
        "included_in_outputs": sum(item["included"] for item in outputs),
    }


def _build_step_evidence_counts(
    completed_steps: list[dict[str, Any]],
) -> dict[str, int]:
    """Derive step evidence counts from completed-step entries."""

    step_counts: dict[str, int] = {}
    for step in completed_steps:
        raw_step_number = step.get("step")
        if raw_step_number is None:
            continue
        try:
            step_number = int(raw_step_number)
        except (TypeError, ValueError):
            continue
        try:
            evidence_count = int(step.get("evidence_count") or 0)
        except (TypeError, ValueError):
            evidence_count = 0
        step_counts[str(step_number)] = max(evidence_count, 0)
    return step_counts


def _build_step_evidence_preview(
    evidence_records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return the bounded step-evidence preview included in SSE events."""

    return list(evidence_records[:_FLOW_STEP_EVIDENCE_PREVIEW_LIMIT])


def _flow_step_candidate_expected_sources(
    *,
    curation_adapter_key: str | None,
    entry: Optional[dict[str, Any]],
) -> list[str]:
    """Return evidence sources showing a step is expected to produce extraction output."""

    if not curation_adapter_key:
        return []
    if _is_output_formatter_entry(entry):
        return []
    return ["catalog_curation_metadata"]


def _is_finalized_empty_extraction(payload: Any, finalization: Any) -> bool:
    """Recognize builder-owned, schema-valid emptiness, never assistant prose."""

    if not isinstance(finalization, Mapping) or not (
        finalization.get("status") == "finalized"
        and finalization.get("validation_errors") == []
        # candidate_ids counts materialized envelope wrappers, not objects.
        and finalization.get("source_candidate_ids") == []
        and finalization.get("evidence_record_ids") == []
    ):
        return False
    try:
        decoded = json.loads(payload) if isinstance(payload, str) else payload
        if not isinstance(decoded, Mapping) or decoded.get("extracted_objects") != []:
            return False
        envelope = DomainEnvelope.model_validate(decoded)
    except (ValueError, TypeError):
        return False
    return not envelope.extracted_objects


def _flow_candidate_evidence_optional(candidate: ExtractionEnvelopeCandidate) -> bool:
    """Return whether this candidate's pack declares that its records need no evidence."""

    adapter_key = _resolve_flow_candidate_adapter_key(candidate)
    if adapter_key is None or not isinstance(candidate.payload_json, Mapping):
        return False
    from src.lib.curation_workspace.adapter_registry import load_curation_adapter_registry

    domain_pack = load_curation_adapter_registry().get_domain_pack(adapter_key)
    if domain_pack is None:
        return False
    return records_may_omit_evidence(candidate.payload_json, domain_pack.metadata)


def _flow_candidate_reject_reason(
    *,
    candidate: ExtractionEnvelopeCandidate | None,
    candidate_expected: bool,
    used_internal_extraction_payload: bool,
    adapter_key_resolved: bool,
    evidence_count: int,
    finalized_empty_extraction: bool = False,
    evidence_optional: bool = False,
) -> str | None:
    """Explain the coarse handoff outcome without inspecting full payload values."""

    if candidate is not None:
        if candidate_expected and not adapter_key_resolved:
            return "missing_adapter_key"
        if (
            candidate_expected
            and evidence_count <= 0
            and not finalized_empty_extraction
            and not evidence_optional
        ):
            return "evidence_records_empty"
        return None
    if not candidate_expected:
        return "candidate_not_expected"
    if not used_internal_extraction_payload:
        return "internal_payload_missing"
    if not adapter_key_resolved:
        return "missing_adapter_key"
    return "payload_not_extraction_envelope_or_rejected"


def _build_flow_extraction_handoff_audit_event(
    *,
    flow: CurationFlow,
    flow_run_id: Optional[str],
    completed_step: Mapping[str, Any],
) -> Optional[dict[str, Any]]:
    """Build the public flow event for a completed step handoff audit."""

    audit = completed_step.get("extraction_handoff_audit")
    if not isinstance(audit, Mapping):
        return None
    return {
        "type": FLOW_EXTRACTION_HANDOFF_AUDIT_EVENT,
        "timestamp": _now_iso(),
        "data": {
            "flow_id": str(flow.id),
            "flow_name": flow.name,
            "flow_run_id": flow_run_id,
            **dict(audit),
        },
    }


def _build_flow_extraction_handoff_audits(
    completed_steps: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return compact handoff audits for final flow status payloads."""

    audits: list[dict[str, Any]] = []
    for step in completed_steps:
        audit = step.get("extraction_handoff_audit")
        if isinstance(audit, Mapping):
            audits.append(dict(audit))
    return audits


def _flow_extraction_output_expected(
    completed_steps: list[dict[str, Any]],
) -> bool:
    """Return whether any completed step was expected to produce extraction output."""

    for step in completed_steps:
        audit = step.get("extraction_handoff_audit")
        if isinstance(audit, Mapping) and audit.get("candidateExpected") is True:
            return True
    return False


def _flow_expected_extraction_handoff_failures(
    completed_steps: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return fail-closed diagnostics for expected extractor steps with no output."""

    failures: list[dict[str, Any]] = []
    for step in completed_steps:
        audit = step.get("extraction_handoff_audit")
        if not isinstance(audit, Mapping) or audit.get("candidateExpected") is not True:
            continue

        try:
            evidence_count = int(audit.get("evidenceCount") or 0)
        except (TypeError, ValueError):
            evidence_count = 0

        reason = None
        if audit.get("candidateBuilt") is not True:
            reason = str(audit.get("candidateRejectReason") or "no_extraction_candidate")
        elif audit.get("adapterKeyResolved") is not True:
            reason = "missing_adapter_key"
        elif (
            evidence_count <= 0
            and audit.get("finalizedEmptyExtraction") is not True
            and audit.get("evidenceOptional") is not True
        ):
            reason = "evidence_records_empty"

        if reason is None:
            continue

        failures.append(
            {
                "step": audit.get("step"),
                "toolName": audit.get("toolName"),
                "agentId": audit.get("agentId"),
                "agentName": audit.get("agentName"),
                "reason": reason,
                "candidateBuilt": audit.get("candidateBuilt"),
                "candidateRejectReason": audit.get("candidateRejectReason"),
                "adapterKeyResolved": audit.get("adapterKeyResolved"),
                "evidenceCount": evidence_count,
                "internalPayloadFound": audit.get("internalPayloadFound"),
                "internalEventFoundByFlow": audit.get("internalEventFoundByFlow"),
            }
        )
    return failures


def _flow_expected_extraction_output_error_event(
    *,
    flow_name: str,
    failures: list[dict[str, Any]],
    completed_steps: list[dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    """Build a FLOW_ERROR when expected extraction output is absent."""

    failure_bits = []
    for failure in failures:
        step = failure.get("step")
        tool_name = failure.get("toolName") or "unknown tool"
        reason = failure.get("reason") or "unknown"
        failure_bits.append(f"step {step} ({tool_name}): {reason}")
    failure_summary = "; ".join(failure_bits) or "unknown extraction handoff failure"
    failure_reason = (
        f"Flow '{flow_name}' did not produce required extraction output for "
        f"expected curation step(s): {failure_summary}."
    )
    return (
        failure_reason,
        {
            "type": "FLOW_ERROR",
            "timestamp": _now_iso(),
            "details": {
                "reason": "missing_expected_extraction_output",
                "message": failure_reason,
                "extraction_handoff_failures": failures,
                "extraction_handoff_audits": _build_flow_extraction_handoff_audits(
                    completed_steps
                ),
            },
        },
    )


def _attach_extraction_handoff_audits_to_flow_error(
    flow_error_event: Dict[str, Any],
    completed_steps: list[dict[str, Any]],
) -> Dict[str, Any]:
    """Attach final handoff audits to a FLOW_ERROR event when available."""

    details = flow_error_event.setdefault("details", {})
    if isinstance(details, dict):
        details.setdefault(
            "extraction_handoff_audits",
            _build_flow_extraction_handoff_audits(completed_steps),
        )
    return flow_error_event


def _apply_persisted_result_counts_to_handoff_audits(
    completed_steps: list[dict[str, Any]],
    records: list[CurationExtractionResultRecord],
    *,
    persistence_status: str = "success",
    persistence_error_reason: str | None = None,
) -> None:
    """Attach final persistence counts to completed-step handoff audits."""

    persisted_by_key: dict[str, int] = {}
    for record in records:
        key = _flow_record_persistence_key(record)
        if key:
            persisted_by_key[key] = persisted_by_key.get(key, 0) + 1

    for step in completed_steps:
        audit = step.get("extraction_handoff_audit")
        if not isinstance(audit, dict):
            continue
        audit["persistenceAttempted"] = True
        audit["persistenceStatus"] = persistence_status
        if persistence_error_reason:
            audit["persistenceErrorReason"] = persistence_error_reason
        candidate = step.get("candidate")
        if not isinstance(candidate, ExtractionEnvelopeCandidate):
            audit["persistedResultCount"] = 0
            continue
        flow_step_key = _flow_candidate_persistence_key(candidate)
        audit["persistedResultCount"] = persisted_by_key.get(flow_step_key, 0)


def _build_completed_step_adapter_keys(
    completed_steps: list[dict[str, Any]],
) -> list[str]:
    """Return distinct adapter keys represented by persisted flow candidates."""

    adapter_keys: list[Optional[str]] = []
    for step in completed_steps:
        candidate = step.get("candidate")
        if isinstance(candidate, ExtractionEnvelopeCandidate):
            adapter_keys.append(_resolve_flow_candidate_adapter_key(candidate))
    return _unique_non_empty_scope_values(adapter_keys)


def _resolve_flow_agent_entry(
    agent_id: str,
    *,
    db_user_id: Optional[int] = None,
    active_groups: list[str] | None = None,
) -> Optional[Dict[str, Any]]:
    """Resolve metadata with the same trusted identity used for agent construction.

    active_groups comes from authenticated request or server-owned run context,
    never editable flow node data. No groups grants no group-restricted access.
    """
    try:
        metadata_kwargs: Dict[str, Any] = {
            "authenticated_groups": list(active_groups or []),
        }
        if db_user_id is not None:
            metadata_kwargs["db_user_id"] = db_user_id
        metadata = get_agent_metadata(agent_id, **metadata_kwargs)
    except ValueError:
        return None

    category = str(metadata.get("category") or "").strip().lower()
    subcategory = str(metadata.get("subcategory") or "").strip().lower()
    output_schema_key = str(metadata.get("output_schema_key") or "").strip()
    is_extraction = "extract" in category or "extract" in subcategory
    is_typed_validation = bool(
        "validation" in category
        and output_schema_key
        and resolve_output_schema(output_schema_key) is not None
    )

    return {
        "name": metadata.get("display_name", agent_id),
        "description": metadata.get("description") or "",
        "category": metadata.get("category") or "",
        "subcategory": metadata.get("subcategory") or "",
        "requires_document": metadata.get("requires_document", False),
        "required_params": metadata.get("required_params", []),
        "output_schema_key": output_schema_key or None,
        "is_active": metadata.get("is_active", True),
        "visible": metadata.get("visible", True),
        "visibility": metadata.get("visibility"),
        "produces_flow_artifacts": is_extraction or is_typed_validation,
        "curation": metadata.get("curation"),
        "supervisor": metadata.get("supervisor") or {},
    }


def is_agent_in_flow(flow: CurationFlow, agent_id: str) -> bool:
    """Check if an agent is part of a flow's step sequence.

    Used to restrict which tools are enabled during flow execution.
    Only agents explicitly in the flow can have their tools called.

    Args:
        flow: The CurationFlow object containing flow_definition
        agent_id: The agent ID to check (e.g., "gene_extractor", "disease_extractor")

    Returns:
        True if the agent is in the flow, False otherwise
    """
    return agent_id in get_flow_agent_ids(flow)


def get_flow_agent_ids(flow: CurationFlow) -> Set[str]:
    """Get the set of agent IDs used in a flow.

    Excludes task_input nodes since they are not executable agents.

    Args:
        flow: The CurationFlow object containing flow_definition

    Returns:
        Set of agent IDs (e.g., {"gene_extractor", "disease_extractor"})
    """
    return {
        agent_id
        for node in _get_ordered_executable_nodes(flow)
        if (agent_id := node.get("data", {}).get("agent_id"))
    }


def get_task_instructions(flow: CurationFlow) -> Optional[str]:
    """Extract task_instructions from the task_input node in a flow.

    The task_input node contains the curator's initial task/request that
    provides context for the entire flow.

    Args:
        flow: The CurationFlow object containing flow_definition

    Returns:
        task_instructions string if found, None otherwise
    """
    for node in flow.flow_definition.get("nodes", []):
        node_type = node.get("type", "agent")
        agent_id = node.get("data", {}).get("agent_id")
        if node_type == "task_input" or agent_id == "task_input":
            return node.get("data", {}).get("task_instructions")
    return None


def _task_instructions_are_default_only(flow: CurationFlow) -> bool:
    """Return whether a migrated Task Input is only a no-query fallback."""

    return flow.flow_definition.get("task_instructions_default_only") is True


def _get_authored_task_instructions(flow: CurationFlow) -> Optional[str]:
    """Return curator-authored instructions, excluding migrated runtime defaults."""

    if _task_instructions_are_default_only(flow):
        return None
    return get_task_instructions(flow)


def _get_ordered_executable_nodes(flow: CurationFlow) -> List[Dict[str, Any]]:
    """Return executable nodes from the canonical sequential projection."""

    flow_def = flow.flow_definition or {}
    nodes: List[Dict[str, Any]] = flow_def.get("nodes", []) or []
    node_by_id = {n.get("id"): n for n in nodes if n.get("id")}
    projection = project_executable_flow_graph(flow_def)
    return [node_by_id[node_id] for node_id in projection.ordered_executable_node_ids]


def _runtime_output_sources_by_node_id(
    flow: CurationFlow,
    *,
    db_user_id: int | None,
    entries_by_node: dict[str, dict[str, Any] | None] | None = None,
    active_groups: list[str] | None = None,
) -> dict[str, tuple[str, ...]]:
    """Validate runtime output roles and return formatter→extractors bindings."""

    flow_def = flow.flow_definition or {}
    projection = project_executable_flow_graph(flow_def)
    nodes_by_id = {
        str(node.get("id")): node
        for node in (flow_def.get("nodes") or [])
        if node.get("id")
    }
    bindings = {
        attachment.output_node_id: attachment.source_node_ids
        for attachment in projection.output_attachments
    }
    errors: list[str] = []
    for output_node_id, source_node_ids in bindings.items():
        output_node = nodes_by_id.get(output_node_id, {})
        output_data = output_node.get("data") or {}
        output_agent_id = str(
            (output_data.get("agent_id") or "") if isinstance(output_data, Mapping) else ""
        )
        output_entry = (entries_by_node[output_node_id] if entries_by_node is not None and output_node_id in entries_by_node
                        else _resolve_flow_agent_entry(output_agent_id, db_user_id=db_user_id, active_groups=active_groups))
        if output_entry is None:
            errors.append(f"output node '{output_node_id}' agent '{output_agent_id}' is unavailable to this user")
        elif (
            not _is_output_formatter_entry(output_entry)
            or _resolve_flow_terminal_output_format(output_agent_id, output_entry) is None
        ):
            errors.append(
                f"output node '{output_node_id}' agent '{output_agent_id}' is not an output formatter"
            )
        for source_node_id in source_node_ids:
            source_node = nodes_by_id.get(source_node_id, {})
            source_data = source_node.get("data") or {}
            source_agent_id = str(
                (source_data.get("agent_id") or "")
                if isinstance(source_data, Mapping)
                else ""
            )
            source_entry = (
                entries_by_node[source_node_id]
                if entries_by_node is not None and source_node_id in entries_by_node
                else _resolve_flow_agent_entry(source_agent_id, db_user_id=db_user_id, active_groups=active_groups)
            )
            if source_entry is None:
                errors.append(f"source node '{source_node_id}' agent '{source_agent_id}' is unavailable to this user")
            elif not agent_can_source_output_attachment(source_entry):
                errors.append(
                    f"source node '{source_node_id}' agent '{source_agent_id}' is not "
                    "an extraction agent or a typed validation agent"
                )

    for node_id in projection.ordered_executable_node_ids:
        node = nodes_by_id.get(node_id, {})
        node_data = node.get("data") or {}
        agent_id = str(
            (node_data.get("agent_id") or "") if isinstance(node_data, Mapping) else ""
        )
        entry = (
            entries_by_node[node_id]
            if entries_by_node is not None and node_id in entries_by_node
            else _resolve_flow_agent_entry(agent_id, db_user_id=db_user_id, active_groups=active_groups)
        )
        if _is_output_formatter_entry(entry) and node_id not in bindings:
            errors.append(
                f"formatter node '{node_id}' must be connected as an output attachment "
                "before execution"
            )

    if errors:
        raise FlowTerminalOutputProjectionError(
            "Invalid flow output attachment role(s): " + "; ".join(errors)
        )
    return bindings


def _count_agent_ids(flow: CurationFlow) -> Dict[str, int]:
    """Count occurrences of each agent_id in the flow (excluding task_input).

    Used to detect duplicate agent usage so tools can be named uniquely
    per step (e.g., ask_gene_validation_step1_specialist,
    ask_gene_validation_step3_specialist).

    Args:
        flow: The CurationFlow object containing flow_definition

    Returns:
        Dict mapping agent_id to occurrence count.
    """
    counts: Dict[str, int] = {}
    for node in _get_ordered_executable_nodes(flow):
        agent_id = node.get("data", {}).get("agent_id")
        if not agent_id:
            continue
        counts[agent_id] = counts.get(agent_id, 0) + 1
    return counts


def _runtime_custom_entries(
    flow: CurationFlow, *, db_user_id: int | None, active_groups: list[str] | None,
) -> dict[str, dict[str, Any] | None]:
    """Authorize every custom node before constructing any flow specialist."""
    if not any(
        str(node.get("data", {}).get("agent_id", "")).startswith("ca_")
        or node.get("data", {}).get("curation_layout") is not None
        for node in flow.flow_definition.get("nodes", [])
    ):
        return {}
    definition = FlowDefinition.model_validate(flow.flow_definition)
    with SessionLocal() as db:
        resolved = resolve_flow_execution_revisions(
            db, definition, user_id=db_user_id, active_group_ids=list(active_groups or []),
        )
    blocking_findings = tuple(finding for finding in resolved.findings if finding.severity == "error")
    if blocking_findings:
        raise FlowExecutionRevisionError(blocking_findings)
    return resolved.entries_by_node


def flow_requires_document(
    flow: CurationFlow,
    *,
    db_user_id: Optional[int] = None,
    active_groups: list[str] | None = None,
) -> bool:
    """Check if any agent in the flow requires a document.

    Used to determine whether to include document guidance in supervisor
    instructions. Only adds document awareness when the flow actually has
    document-requiring agents (like PDF Specialist).

    Args:
        flow: The CurationFlow object containing flow_definition

    Returns:
        True if any agent in the flow requires a document, False otherwise
    """
    custom_entries = _runtime_custom_entries(flow, db_user_id=db_user_id, active_groups=active_groups)
    for node in _get_ordered_executable_nodes(flow):
        node_id = str(node.get("id") or "")
        agent_id = node.get("data", {}).get("agent_id")
        entry = (custom_entries[node_id] if node_id in custom_entries
                 else _resolve_flow_agent_entry(agent_id, db_user_id=db_user_id, active_groups=active_groups))
        if entry and entry.get("requires_document", False):
            return True
    return False


def get_all_agent_tools(
    flow: CurationFlow,
    document_id: Optional[str] = None,
    user_id: Optional[str] = None,
    session_id: Optional[str] = None,
    flow_run_id: Optional[str] = None,
    user_query: Optional[str] = None,
    db_user_id: Optional[int] = None,
    document_name: Optional[str] = None,
    active_groups: Optional[List[str]] = None,
    doc_context: Optional[DocumentContext] = None,
    include_unavailable: bool = False,
    model_id_override: str | None = None,
    model_provider_override: str | None = None,
    benchmark_routes: Mapping[str, Any] | None = None,
    enable_result_inspection: bool = True,
) -> Any:
    """Get streaming-wrapped tools for agents in the flow.

    Creates one tool per flow node (not per unique agent_id). This means
    if the same agent appears in multiple steps, each step gets its own
    agent instance with its own custom_instructions. Duplicate agent_ids
    get step-numbered tool names (e.g., ask_gene_validation_step1_specialist).

    Uses _create_streaming_tool() to wrap each agent, which captures internal
    tool calls via run_specialist_with_events() and emits events for the audit
    panel and PDF highlighting. This is the same pattern used by normal chat.

    Document-aware construction requires a prepared DocumentContext. Await
    DocumentContext.fetch at the async execution boundary before calling this
    synchronous builder; construction never retrieves document metadata.

    Args:
        flow: The curation flow defining which agents are active
        document_id: For document-aware agents
        user_id: For tenant isolation (Cognito subject ID)
        session_id: Session identifier for persisted flow-step context
        flow_run_id: Optional batch/grouping identifier shared across flow executions
        user_query: Optional user-provided flow context for prep-step assembly
        db_user_id: Database user ID for private/project agent visibility checks
        document_name: Optional filename for prompt context
        active_groups: Active group IDs for database agents
        doc_context: Prepared DocumentContext, required when document_id is supplied

    Returns:
        By default returns (tools, created_tool_names).
        When include_unavailable=True, returns
        (tools, created_tool_names, unavailable_steps, execution_state) where
        unavailable_steps contains skipped steps with reasons for UI warnings.
    """
    if document_id and doc_context is None:
        raise ValueError("Document-aware flow construction requires prepared doc_context")

    custom_entries = _runtime_custom_entries(flow, db_user_id=db_user_id, active_groups=active_groups)
    if any(
        (entry or {}).get("execution_receipt", {}).get("output_contract", {}).get("generic_profile_ref")
        for entry in custom_entries.values()
    ):
        from src.lib.flows.validation_attachments import apply_flow_validation_attachment_defaults

        # Groups are derived metadata, not revision pins. Rehydrate against the
        # authorized exact receipts so flows saved with collapsed same-label
        # mappings gain all their required checks. Never persist this run copy.
        hydrated = apply_flow_validation_attachment_defaults(
            FlowDefinition.model_validate(flow.flow_definition), entries_by_node=custom_entries,
        )
        flow = cast(CurationFlow, SimpleNamespace(
            id=flow.id, user_id=flow.user_id, name=flow.name,
            flow_definition=hydrated.model_dump(mode="json"),
        ))
    nodes = _get_ordered_executable_nodes(flow)
    nodes_by_id = {str(node.get("id")): node for node in nodes if node.get("id")}
    flow_projection = project_executable_flow_graph(flow.flow_definition or {})
    output_source_by_node_id = _runtime_output_sources_by_node_id(
        flow,
        db_user_id=db_user_id,
        entries_by_node=custom_entries,
        active_groups=active_groups,
    )
    output_attachment_source_node_ids = {
        source_node_id
        for source_node_ids in output_source_by_node_id.values()
        for source_node_id in source_node_ids
    }
    independent_text_exit_node_ids = (
        tuple(
            exit_node_id
            for exit_node_id in flow_projection.exit_node_ids
            if exit_node_id not in output_attachment_source_node_ids
        )
        if output_source_by_node_id
        else ()
    )
    agent_id_counts = _count_agent_ids(flow)
    total_steps = len(nodes)
    all_tools = []
    created_tool_names: Set[str] = set()
    unavailable_steps: List[Dict[str, Any]] = []

    if doc_context:
        logger.debug(
            '[Flow Executor] Using pre-fetched document context: %s sections', doc_context.section_count())

    # Build context for agent creation
    # Start with document context if available, then add flow-specific params
    context = {}
    if doc_context:
        context.update(doc_context.to_agent_kwargs())
    else:
        # Fallback for non-document flows
        context["document_id"] = document_id
        context["user_id"] = user_id
    context["active_groups"] = active_groups or []
    context["authenticated_groups"] = active_groups or []
    if db_user_id is not None:
        context["db_user_id"] = db_user_id
    if model_id_override is not None and benchmark_routes is None:
        context["model_id_override"] = model_id_override
    if model_provider_override is not None and benchmark_routes is None:
        context["model_provider_override"] = model_provider_override

    # Create one tool per node (not per unique agent_id)
    # This ensures each step gets its own agent instance with its own custom_instructions
    step_num = 0
    ordered_tool_names: List[str] = []
    execution_state = {
        "next_tool_index": 0,
        "ordered_tool_names": ordered_tool_names,
        "completed_steps": [],
        "step_claim_lock": asyncio.Lock(),
        "in_flight_step": None,
        "evidence_registry": _EvidenceRegistry(),
        "persisted_extraction_results": [],
        "inspected_result_refs": set(),
        "user_query_requires_answer": (
            bool(str(user_query or "").strip()) and benchmark_routes is None
        ),
        "independent_text_exit_node_ids": independent_text_exit_node_ids,
        "terminated_on_tool_output": False,
    }
    flow_conversation_summary = _build_flow_conversation_summary(flow, user_query)

    def _wrap_with_step_order(
        tool_callable,
        *,
        tool_name: str,
        specialist_label: str,
        agent_id: str,
        agent_name: str,
        step_number: int,
        curation_adapter_key: str | None,
        formatter_format: str | None,
        candidate_expected_from: list[str],
        execution_receipt: dict[str, Any] | None,
        node_data: dict[str, Any],
        node_id: str,
        requires_document: bool = True,
        binds_preceding_saved_artifact: bool = False,
        allows_multiple_handoff_candidates: bool = False,
    ):
        """Enforce strict flow step ordering at runtime."""

        # Always embed a user-facing specialist label in the wrapper description.
        # Runner-side audit formatting reads tool descriptions to recover custom agent
        # names (ask_ca_<uuid>_specialist) for TOOL_START/TOOL_COMPLETE labels.
        description_override = f"Ask the {specialist_label}"

        async def _run_claimed_ordered_tool(
            ctx: RunContextWrapper[Any], query: str, claimed_step_index: int
        ) -> str:
            step_started_at = time.monotonic()
            effective_validation_groups = _validation_groups_from_node_data(node_data)
            phase_timings_ms: dict[str, int] = {}
            template_timestamp = _format_flow_template_timestamp()
            template_variables = _build_flow_builtin_template_variables(
                document_name=document_name,
                flow_run_id=flow_run_id,
                timestamp=template_timestamp,
            )
            saved_artifact_handoff = (
                await asyncio.to_thread(
                    _build_flow_step_saved_artifact_handoff,
                    completed_steps=list(execution_state["completed_steps"]),
                    user_id=user_id,
                    document_id=document_id,
                    allow_multiple_candidates=allows_multiple_handoff_candidates,
                )
                if binds_preceding_saved_artifact
                else None
            )
            step_prompt = _build_flow_step_query(
                flow=flow,
                node_data=node_data,
                step_number=step_number,
                agent_name=agent_name,
                user_query=user_query,
                document_id=document_id,
                document_name=document_name,
                requires_document=requires_document,
                saved_artifact_handoff=saved_artifact_handoff,
            )
            resolved_query = (
                json.dumps(
                    {
                        "query": step_prompt,
                        "selected_inputs": saved_artifact_handoff,
                    },
                    ensure_ascii=False,
                )
                if saved_artifact_handoff is not None
                else step_prompt
            )
            execution_context = ExtractionExecutionContext(
                captured_at=datetime.now(timezone.utc),
                source_kind="flow",
                flow_id=str(flow.id),
                step_id=node_id,
                agent_key=agent_id,
                executed_query=resolved_query,
                document=await asyncio.to_thread(
                    capture_source_document, document_id, user_id
                ),
            )
            output_filename_descriptor = _resolve_output_filename_descriptor(
                output_filename_template=node_data.get("output_filename_template"),
                template_variables=template_variables,
            )

            # _create_streaming_tool() returns a FunctionTool (not a plain callable).
            # Invoke via on_invoke_tool() so we execute the underlying specialist wrapper.
            output_filename_token = set_current_output_filename_stem(output_filename_descriptor)
            output_source_node_ids = output_source_by_node_id.get(node_id, ())
            source_node_labels = [
                str(
                    (nodes_by_id.get(source_node_id, {}).get("data") or {}).get(
                        "agent_display_name"
                    )
                    or (nodes_by_id.get(source_node_id, {}).get("data") or {}).get(
                        "agent_id"
                    )
                    or source_node_id
                )
                for source_node_id in output_source_node_ids
            ]
            output_attachment_token = (
                set_current_flow_output_attachment(
                    {
                        "flow_id": str(flow.id),
                        "flow_run_id": str(flow_run_id or ""),
                        "formatter_node_id": node_id,
                        "source_node_id": (
                            output_source_node_ids[0] if output_source_node_ids else None
                        ),
                        "source_node_ids": list(output_source_node_ids),
                        "formatter_label": str(
                            node_data.get("agent_display_name") or agent_name or node_id
                        ),
                        "source_label": (
                            source_node_labels[0] if source_node_labels else None
                        ),
                        "source_labels": source_node_labels,
                        "document_id": str(document_id or ""),
                    }
                )
                if output_source_node_ids
                else None
            )
            internal_event_cursor = _capture_internal_extraction_event_cursor()
            specialist_started_at = time.monotonic()
            projected_chat_output: str | None = None
            projected_chat_set_aside: OutputSetAsideReceipt | None = None
            selection_token = set_flow_validator_selections(
                effective_validation_groups
            )
            flow_review = None
            from src.lib.validation_review.chat import ACTIVE_CHAT_REVIEW
            review_token = None
            try:
                validation_schedule = validation_schedule_from_node_data(node_data)
                validation_schedule_metadata = (
                    {"validation_schedule": validation_schedule}
                    if any(validation_schedule.values()) else {}
                )
                step_provenance = {
                    "tool_name": tool_name,
                    "flow_id": str(flow.id),
                    "flow_name": flow.name,
                    "step": step_number,
                    "agent_name": agent_name,
                    "execution_context": execution_context.model_dump(mode="json"),
                    **({"document_name": document_name} if document_name else {}),
                    **validation_schedule_metadata,
                }
                if candidate_expected_from:
                    from src.lib.validation_history.store import HistoryScope
                    from src.lib.validation_review import flow_steps
                    from src.lib.validation_review.admission import ReviewStopped
                    from src.lib.validation_review.flow import FlowReview
                    if not document_id or not user_id or not session_id or not flow_run_id:
                        raise ValueError("Extraction flow review requires durable run, document and owner identities")
                    step_scope = HistoryScope(user_id, document_id, session_id)
                    claim = await asyncio.to_thread(flow_steps.claim, step_scope,
                        run_id=flow_run_id, node_id=node_id,
                        contract={"flow_id": str(flow.id), "definition": flow.flow_definition,
                                  "extractor": agent_id, "query": resolved_query})
                    flow_review = FlowReview(owner_id=user_id, document_id=document_id,
                        session_id=session_id, turn_id=flow_run_id, supervisor=execution_state["supervisor"],
                        authenticated_groups=tuple(active_groups or ()), user_request=resolved_query,
                        flow_run_id=flow_run_id, step_id=claim["step_id"], node_id=node_id,
                        step_provenance=deepcopy(step_provenance),
                        validation_groups=effective_validation_groups, configured_nodes=_flow_node_by_id(flow),
                        execution_context=execution_context.model_dump(mode="json"),
                        parent_scope_id=execution_state.get("review_parent_scope_id"))
                    execution_state["pending_review"] = flow_review
                    if not claim["claimed"]:
                        await asyncio.to_thread(flow_review.restore_source, claim)
                        raise ReviewStopped("flow_step_already_submitted", resource=claim["step_id"])
                    review_token = ACTIVE_CHAT_REVIEW.set(flow_review)
            except BaseException:
                if review_token is not None:
                    ACTIVE_CHAT_REVIEW.reset(review_token)
                reset_flow_validator_selections(selection_token)
                if output_attachment_token is not None:
                    reset_current_flow_output_attachment(output_attachment_token)
                reset_current_output_filename_stem(output_filename_token)
                raise
            try:
                if hasattr(tool_callable, "on_invoke_tool"):
                    # openai-agents function tools need a real ToolContext (0.25 reads
                    # its prepared-argument slot and run_config). Pass the parent
                    # RunConfig as a trace/template source; the flow tool wrapper clones
                    # it onto a step-owned provider so each flow-step WebSocket closes
                    # before the supervisor provider is torn down.
                    from agents.tool_context import ToolContext

                    tool_input = {"query": resolved_query}
                    if formatter_format is not None:
                        tool_input["output_filename_descriptor"] = (
                            output_filename_descriptor or ""
                        )
                    tool_arguments = json.dumps(tool_input)
                    tool_ctx = ToolContext(
                        context=getattr(ctx, "context", None), tool_name=tool_name,
                        tool_call_id=f"flow-step-{tool_name}", tool_arguments=tool_arguments,
                        run_config=getattr(ctx, "run_config", None),
                    )
                    # Chat formatters deliver rendered output into this
                    # executor-owned scope; their tool result is only a receipt.
                    delivery_scope = (
                        chat_output_delivery_scope()
                        if agent_id in _FLOW_CHAT_FORMATTER_AGENT_IDS
                        else nullcontext(None)
                    )
                    with delivery_scope as chat_delivery:
                        result = await tool_callable.on_invoke_tool(
                            tool_ctx,
                            tool_arguments,
                        )
                    if chat_delivery is not None and chat_delivery.delivered:
                        projected_chat_output = chat_delivery.output
                        # Present only when the output's sources hold set-aside records.
                        projected_chat_set_aside = chat_delivery.receipt.get("set_aside")
                else:
                    result = await tool_callable(query=resolved_query)
            finally:
                if review_token is not None:
                    ACTIVE_CHAT_REVIEW.reset(review_token)
                reset_flow_validator_selections(selection_token)
                if output_attachment_token is not None:
                    reset_current_flow_output_attachment(output_attachment_token)
                reset_current_output_filename_stem(output_filename_token)
                phase_timings_ms["specialist_tool_invoke_ms"] = _elapsed_ms(
                    specialist_started_at
                )

            internal_payload_started_at = time.monotonic()
            step_result, internal_lookup_audit = (
                _internal_extraction_tool_output_with_audit_since(
                    internal_event_cursor,
                    tool_name=tool_name,
                )
            )
            used_internal_extraction_payload = step_result is not None
            phase_timings_ms["internal_payload_lookup_ms"] = _elapsed_ms(
                internal_payload_started_at
            )
            if not used_internal_extraction_payload:
                step_result = result
            result_text = _stringify_tool_output(step_result)
            formatter_failure_output = (
                _internal_specialist_tool_output_since(
                    internal_event_cursor,
                    tool_name="formatter_cannot_complete",
                )
                if formatter_format is not None
                else None
            )
            save_result = None
            if formatter_format is not None:
                # Direct exports call the finalizer inline. AI exports record its
                # actual result separately from the formatter's model response.
                save_result = (
                    result if node_data.get("export_execution_mode") == "direct"
                    else _internal_specialist_tool_output_since(
                        internal_event_cursor, tool_name="finalize_and_save",
                    )
                )
            formatter_failure_reported = _formatter_failure_reported(result_text, save_result)
            if formatter_failure_reported and formatter_failure_output is None:
                formatter_failure_output = save_result
            candidate_started_at = time.monotonic()
            candidate, step_evidence_metadata = (
                build_extraction_envelope_candidate_with_evidence(
                    step_result,
                    agent_key=agent_id,
                    execution_receipt=execution_receipt,
                    conversation_summary=flow_conversation_summary,
                    adapter_key=curation_adapter_key,
                    metadata=deepcopy(step_provenance),
                    **_internal_extraction_files_read_scope_since(
                        internal_event_cursor, tool_name=tool_name,
                    ),
                )
            )
            if flow_review is not None and flow_review.record is not None and candidate is not None:
                # The inline capture is the single immutable source owner. Reuse
                # its stored envelope instead of recapturing the builder output.
                candidate = replace(candidate, payload_json=flow_review.record.payload_json,
                    metadata={**candidate.metadata, "flow_review_result_id": str(flow_review.record.extraction_result_id)})
            phase_timings_ms["candidate_evidence_build_ms"] = _elapsed_ms(
                candidate_started_at
            )
            evidence_accumulation_started_at = time.monotonic()
            step_evidence = _accumulate_step_evidence(
                execution_state["evidence_registry"],
                step_evidence_metadata.get("evidence_records", []),
            )
            evidence_count = int(step_evidence.get("evidence_count") or 0)
            candidate_expected = bool(candidate_expected_from)
            adapter_key_resolved = (
                bool(_resolve_flow_candidate_adapter_key(candidate))
                if candidate is not None
                else bool(curation_adapter_key)
            )
            evidence_optional = (
                candidate is not None
                and evidence_count <= 0
                and _flow_candidate_evidence_optional(candidate)
            )
            candidate_reject_reason = _flow_candidate_reject_reason(
                candidate=candidate,
                candidate_expected=candidate_expected,
                used_internal_extraction_payload=used_internal_extraction_payload,
                adapter_key_resolved=adapter_key_resolved,
                evidence_count=evidence_count,
                finalized_empty_extraction=(
                    internal_lookup_audit.get("finalizedEmptyExtraction") is True
                ),
                evidence_optional=evidence_optional,
            )
            if (
                candidate is not None
                and internal_lookup_audit.get("finalizedEmptyExtraction") is True
            ):
                candidate.metadata["extraction_outcome"] = "no_results"
            extraction_handoff_audit: dict[str, Any] | None = None
            if candidate_expected:
                extraction_handoff_audit = {
                    "step": step_number,
                    "toolName": tool_name,
                    "agentId": agent_id,
                    "agentName": agent_name,
                    "candidateExpected": True,
                    "candidateExpectedFrom": list(candidate_expected_from),
                    "curationAdapterKey": curation_adapter_key,
                    **internal_lookup_audit,
                    "candidateBuilt": candidate is not None,
                    "candidateRejectReason": candidate_reject_reason,
                    "adapterKeyResolved": adapter_key_resolved,
                    "evidenceCount": evidence_count,
                    "evidenceOptional": evidence_optional,
                    "persistenceAttempted": False,
                    "persistedResultCount": None,
                }
            phase_timings_ms["evidence_accumulation_ms"] = _elapsed_ms(
                evidence_accumulation_started_at
            )
            inspectable_candidate = bool(
                enable_result_inspection and candidate is not None
                and isinstance(candidate.payload_json, Mapping)
                and is_canonical_domain_envelope_payload(candidate.payload_json)
            )
            inspection_manifest = None
            manifest_error = None
            if inspectable_candidate and candidate is not None:
                try:
                    inspection_manifest = build_extraction_manifest_page(
                        _sanitize_flow_extraction_candidate_payload(candidate.payload_json),
                        adapter_key=_resolve_flow_candidate_adapter_key(candidate), agent_key=candidate.agent_key,
                    )
                except ExtractionManifestError as exc:
                    logger.warning(
                        "Flow result inspection manifest is unavailable",
                        extra={"error_type": type(exc).__name__, "sentry_skip_event": True},
                    )
                    manifest_error = sanitized_runtime_error("Flow result inspection manifest is unavailable")
                    report_runtime_exception(manifest_error, component="flow_executor", operation="inspection_manifest_failed")
                if manifest_error is not None:
                    raise manifest_error
            validation_started_at = time.monotonic()
            if flow_review is not None:
                reviewed_envelope = await flow_review.finish_review()
                if candidate is None:
                    raise RuntimeError("Reviewed extraction has no flow candidate")
                set_aside_ids = list(flow_review.set_aside_record_target_ids)
                validation_group_metadata = {"validated_candidate": replace(candidate,
                    payload_json=reviewed_envelope.model_dump(mode="json")),
                    "validation_review": {"episode_id": flow_review.reference(flow_review.record)["episode_id"],
                                          "ready": not set_aside_ids,
                                          "set_aside_record_target_ids": set_aside_ids}}
            else:
                if (candidate is not None and isinstance(candidate.payload_json, dict) and is_canonical_domain_envelope_payload(candidate.payload_json)) or effective_validation_groups:
                    raise RuntimeError("Extraction or configured validation cannot bypass the flow review lifecycle")
                validation_group_metadata = {}
            phase_timings_ms["validation_groups_ms"] = _elapsed_ms(
                validation_started_at
            )
            # Keep immutable extraction persistence separate from the exact committed
            # validation checkpoint used by downstream output projections.
            validated_candidate = validation_group_metadata.pop("validated_candidate", None)
            state_update_started_at = time.monotonic()
            total_step_duration_ms = _elapsed_ms(step_started_at)
            step_timing = {
                "totalDurationMs": total_step_duration_ms,
                "phaseTimingsMs": dict(phase_timings_ms),
                "usedInternalExtractionPayload": used_internal_extraction_payload,
                "candidateExpected": candidate_expected,
                "candidateExpectedFrom": list(candidate_expected_from),
                "internalEventEmitted": bool(
                    internal_lookup_audit.get("internalEventEmitted")
                ),
                "internalEventFoundByFlow": bool(
                    internal_lookup_audit.get("internalEventFoundByFlow")
                ),
                "internalPayloadFound": bool(
                    internal_lookup_audit.get("internalPayloadFound")
                ),
                "internalPayloadSource": internal_lookup_audit.get(
                    "internalPayloadSource"
                ),
                "builderFinalizationSeen": bool(
                    internal_lookup_audit.get("builderFinalizationSeen")
                ),
                "candidateBuilt": candidate is not None,
                "candidateRejectReason": candidate_reject_reason,
                "adapterKeyResolved": adapter_key_resolved,
                "evidenceCount": evidence_count,
            }
            completed_step = {
                "step": step_number,
                "node_id": node_id,
                "agent_id": agent_id,
                "agent_name": agent_name,
                "tool_name": tool_name,
                "output": result_text,
                "output_preview": _truncate_tool_output(result_text),
                **(
                    {"formatter_failure_output": formatter_failure_output}
                    if formatter_failure_output is not None
                    else {}
                ),
                **(
                    {"formatter_failure_reported": True}
                    if formatter_failure_reported
                    else {}
                ),
                "candidate": candidate,
                "validated_candidate": validated_candidate,
                "timing": step_timing,
                **(
                    {"projected_chat_output": projected_chat_output,
                     **({"projected_chat_set_aside": projected_chat_set_aside}
                        if projected_chat_set_aside else {})}
                    if projected_chat_output is not None
                    else {}
                ),
                **validation_schedule_metadata,
                **validation_group_metadata,
                **step_evidence,
            }
            saved_artifact_input_coverage = _saved_artifact_input_coverage(
                saved_artifact_handoff
            )
            if saved_artifact_input_coverage is not None:
                completed_step["saved_artifact_input_coverage"] = (
                    saved_artifact_input_coverage
                )
                result = _attach_saved_artifact_input_coverage_to_result(
                    result,
                    saved_artifact_input_coverage,
                )
            if output_source_node_ids:
                file_receipt = coerce_tool_event_dict(save_result)
                completed_step["output_delivered"] = projected_chat_output is not None or (
                    file_receipt is not None and file_receipt.get("status") == "ok"
                    and file_receipt.get("formatter_node_id") == node_id
                    and not missing_file_download_fields(file_receipt)
                )
            if extraction_handoff_audit is not None:
                completed_step["extraction_handoff_audit"] = extraction_handoff_audit
            if inspectable_candidate and candidate is not None:
                if not document_id or not user_id or not session_id:
                    raise ValueError("Completed extraction inspection requires document, owner and session identity.")
                if not _resolve_flow_candidate_adapter_key(candidate):
                    raise ValueError("Completed extraction has no adapter key.")
                persistence_error = None
                records = []
                try:
                    records = _persist_flow_extraction_candidates(
                        candidates=[candidate], document_id=document_id,
                        user_id=user_id, session_id=session_id, trace_id=get_current_trace_id(),
                        flow_run_id=flow_run_id,
                    )
                    if len(records) != 1:
                        raise RuntimeError("Completed extraction did not yield one saved result.")
                except Exception as exc:
                    logger.warning(
                        "Completed flow extraction persistence failed",
                        extra={"error_type": type(exc).__name__, "sentry_skip_event": True},
                    )
                    persistence_error = sanitized_runtime_error("Completed flow extraction persistence failed")
                    _report_flow_extraction_persistence_failure(
                        persistence_error, operation="extraction_persistence_failed", document_id=document_id,
                        session_id=session_id, trace_id=get_current_trace_id(),
                        flow_run_id=flow_run_id, candidate_count=1, extraction_output_required=True,
                    )
                if persistence_error is not None:
                    raise persistence_error
                record = records[0]
                result_ref = _flow_extraction_result_ref(record)["result_ref"]
                if inspection_manifest is None:
                    raise RuntimeError("Completed canonical extraction has no prepared inspection manifest.")
                manifest_view = None
                manifest_header = ""
                if flow_review is not None:
                    from src.lib.openai_agents.result_inspection_views import (
                        accepted_view, InspectionViewUnavailable,
                    )
                    try:
                        accepted = await asyncio.to_thread(accepted_view, record, user_id=user_id)
                    except InspectionViewUnavailable as exc:
                        manifest_header = (
                            f"Current selected view unavailable: {exc}\n"
                            "The following is original extractor output recorded before validation; "
                            "it does not establish current identity resolution or readiness. "
                            "Unavailable validation state is unknown, not unresolved.\n"
                        )
                    else:
                        accepted_manifest_error = None
                        try:
                            inspection_manifest = build_extraction_manifest_page(
                                accepted["payload_json"], adapter_key=record.adapter_key,
                                agent_key=record.agent_key,
                            )
                        except ExtractionManifestError as exc:
                            logger.warning(
                                "Flow selected result inspection manifest is unavailable",
                                extra={"error_type": type(exc).__name__, "sentry_skip_event": True},
                            )
                            accepted_manifest_error = sanitized_runtime_error("Flow selected result inspection manifest is unavailable")
                            report_runtime_exception(accepted_manifest_error, component="flow_executor", operation="inspection_manifest_failed")
                        if accepted_manifest_error is not None:
                            raise accepted_manifest_error
                        manifest_view = "accepted"
                        manifest_header = (
                            'Validation review completed. Current selected result (result_view="accepted"): '
                            "use these selected values and remaining caveats for the final summary. "
                            "Review selection is not curator approval, export, or submission. "
                            'Original paper wording remains available with result_view="original".\n'
                        )
                        set_aside_count = len(flow_review.set_aside_record_target_ids)
                        if set_aside_count:
                            noun = "record" if set_aside_count == 1 else "records"
                            manifest_header += (
                                f"The review set aside {set_aside_count} {noun} it deferred or did not "
                                "accept. They are listed here but are not accepted; a curator decides them.\n"
                            )
                result = manifest_header + render_extraction_manifest_page(bind_extraction_manifest_reference(
                    inspection_manifest, str(record.extraction_result_id), result_view=manifest_view,
                ))
                checkpoint = record.metadata.get("inspection_checkpoint")
                if checkpoint and flow_review is None:
                    result += ("\nPost-validation view: inspect_results(result_ref="
                               + json.dumps(result_ref) + ', result_view="post_validation", envelope_revision='
                               + str(checkpoint["revision"]) + ', action="summary").')
                completed_step["extraction_result_id"] = str(record.extraction_result_id)
                completed_step["inspection_result_ref"] = result_ref
                completed_step["inspection_scope"] = {
                    "user_id": user_id, "origin_session_id": session_id,
                    "document_id": document_id, "flow_run_id": flow_run_id,
                    "metadata": {key: record.metadata[key] for key in ("idempotency_key", "flow_step_key")},
                    "post_validation_checkpoint": deepcopy(checkpoint),
                }
                _merge_persisted_flow_extraction_results(execution_state, records)
                if extraction_handoff_audit is not None:
                    extraction_handoff_audit.update(persistenceAttempted=True, persistedResultCount=1)
            execution_state.pop("pending_review", None)
            execution_state["completed_steps"].append(completed_step)
            execution_state["next_tool_index"] = claimed_step_index + 1
            phase_timings_ms["state_update_ms"] = _elapsed_ms(
                state_update_started_at
            )
            total_step_duration_ms = _elapsed_ms(step_started_at)
            step_timing["totalDurationMs"] = total_step_duration_ms
            step_timing["phaseTimingsMs"] = dict(phase_timings_ms)
            _emit_flow_runtime_event(
                {
                    "type": "FLOW_STEP_TIMING",
                    "timestamp": _now_iso(),
                    "details": {
                        "flowId": str(flow.id),
                        "flowName": flow.name,
                        "flowRunId": flow_run_id,
                        "step": step_number,
                        "toolName": tool_name,
                        "agentId": agent_id,
                        "agentName": agent_name,
                        "totalDurationMs": total_step_duration_ms,
                        "phaseTimingsMs": dict(phase_timings_ms),
                        "usedInternalExtractionPayload": (
                            used_internal_extraction_payload
                        ),
                        "candidateExpected": candidate_expected,
                        "candidateExpectedFrom": list(candidate_expected_from),
                        "internalEventEmitted": bool(
                            internal_lookup_audit.get("internalEventEmitted")
                        ),
                        "internalEventFoundByFlow": bool(
                            internal_lookup_audit.get("internalEventFoundByFlow")
                        ),
                        "internalPayloadFound": bool(
                            internal_lookup_audit.get("internalPayloadFound")
                        ),
                        "internalPayloadSource": internal_lookup_audit.get(
                            "internalPayloadSource"
                        ),
                        "builderFinalizationSeen": bool(
                            internal_lookup_audit.get("builderFinalizationSeen")
                        ),
                        "candidateBuilt": candidate is not None,
                        "candidateRejectReason": candidate_reject_reason,
                        "adapterKeyResolved": adapter_key_resolved,
                        "evidenceCount": evidence_count,
                    },
                }
            )
            flow_handoff_audit_event = _build_flow_extraction_handoff_audit_event(
                flow=flow,
                flow_run_id=flow_run_id,
                completed_step=completed_step,
            )
            if flow_handoff_audit_event is not None:
                _emit_flow_runtime_event(flow_handoff_audit_event)
            return result

        @function_tool(
            name_override=tool_name,
            description_override=description_override,
            failure_error_function=None,
        )
        async def _ordered_tool(ctx: RunContextWrapper[Any], query: str) -> str:
            # Link the SDK tool span to its call even when no later generation
            # repeats the result in its input (terminal output delivery).
            call_id = getattr(ctx, "tool_call_id", None)
            if call_id:
                trace.get_current_span().set_attribute("langfuse.observation.metadata.tool_call_id", call_id)
            claim_token = object()
            async with execution_state["step_claim_lock"]:
                next_idx = execution_state["next_tool_index"]
                if next_idx >= len(ordered_tool_names):
                    return (
                        "All remaining flow steps are already complete. "
                        "Summarize final output and stop."
                    )

                expected_tool = ordered_tool_names[next_idx]
                in_flight_step = execution_state["in_flight_step"]
                if in_flight_step is not None:
                    active_tool = in_flight_step["tool_name"]
                    if tool_name == active_tool:
                        logger.info(
                            "[Flow Executor] Rejected duplicate in-flight tool '%s'",
                            tool_name,
                        )
                        return (
                            f"Flow step tool '{tool_name}' is already in progress. "
                            "Do not call it again."
                        )
                    logger.info(
                        "[Flow Executor] Blocked tool '%s' while '%s' is in flight",
                        tool_name,
                        active_tool,
                    )
                    return (
                        f"Flow step order is strict. The current step tool "
                        f"'{active_tool}' is still in progress. Do not call "
                        f"'{tool_name}' yet."
                    )

                if tool_name != expected_tool:
                    logger.info(
                        "[Flow Executor] Step order blocked tool '%s'; expected '%s' next",
                        tool_name,
                        expected_tool,
                    )
                    return (
                        f"Flow step order is strict. The next required step tool is "
                        f"'{expected_tool}'. Do not call '{tool_name}' yet."
                    )

                execution_state["in_flight_step"] = {
                    "tool_name": tool_name,
                    "step_index": next_idx,
                    "claim_token": claim_token,
                }

            # Steps run once each in strict order, so a started step's configured
            # position is its progress ("step 3 of 5"). A retried step reports the
            # same position again; validator sidecars run inside their step.
            _emit_flow_runtime_event(
                {
                    "type": "FLOW_STEP_STARTED",
                    "timestamp": _now_iso(),
                    "data": {
                        "flow_id": str(flow.id),
                        "flow_name": flow.name,
                        "flow_run_id": flow_run_id,
                        "step": step_number,
                        "total_steps": total_steps,
                        "step_name": node_data.get("agent_display_name") or agent_name,
                    },
                }
            )
            try:
                from src.lib.benchmarks.stage_measurements import measure_flow_node
                from src.lib.openai_agents.provider_usage import provider_parent_for_tool_call

                async with measure_flow_node(node_id, parent_invocation_sequence=provider_parent_for_tool_call(call_id)):
                    return await _run_claimed_ordered_tool(ctx, query, next_idx)
            except BaseException as error:
                pending = execution_state.get("pending_review")
                from src.lib.validation_review.stops import review_stop, has_review_terminal
                expected_stop = review_stop(error)
                if pending is not None and (not has_review_terminal(expected_stop, pending) or isinstance(expected_stop, asyncio.CancelledError)):
                    from src.lib.validation_review import flow_steps
                    from src.lib.validation_history.store import HistoryScope
                    await asyncio.shield(asyncio.to_thread(flow_steps.stop,
                        HistoryScope(pending.owner_id, pending.document_id, pending.session_id), pending.step_id,
                        interrupted=isinstance(expected_stop, asyncio.CancelledError),
                        reason=getattr(error, "reason", None) or type(error).__name__))
                raise
            finally:
                async with execution_state["step_claim_lock"]:
                    in_flight_step = execution_state["in_flight_step"]
                    if (
                        in_flight_step is not None
                        and in_flight_step.get("claim_token") is claim_token
                    ):
                        execution_state["in_flight_step"] = None

        return _ordered_tool

    for node in nodes:
        data = node.get("data", {})
        agent_id = data.get("agent_id")
        node_id = str(node.get("id") or "")

        step_num += 1

        if not agent_id:
            logger.warning("[Flow Executor] Node is missing agent_id, skipping")
            unavailable_steps.append({
                "step": step_num,
                "agent_id": None,
                "agent_name": "Unknown",
                "reason": "missing agent_id in flow node",
                "reason_code": "missing_agent_id",
            })
            continue

        entry = (custom_entries[node_id] if node_id in custom_entries
                 else _resolve_flow_agent_entry(agent_id, db_user_id=db_user_id, active_groups=active_groups))
        if not entry:
            logger.warning("[Flow Executor] Agent '%s' in flow but not resolvable, skipping", agent_id)
            unavailable_steps.append({
                "step": step_num,
                "agent_id": agent_id,
                "agent_name": data.get("agent_display_name") or agent_id,
                "reason": "agent could not be resolved from unified registry",
                "reason_code": "agent_unresolvable",
            })
            continue

        refused = refused_flow_step(
            agent_id, entry, active_group_ids=list(active_groups or []),
            # Only the flow's owner can change it; a project member running it is told so.
            owner=flow.user_id == db_user_id,
        )
        if refused is not None:
            logger.warning(
                "[Flow Executor] Agent '%s' cannot be an ordinary flow step (%s)",
                agent_id, refused.run_code,
            )
            unavailable_steps.append(refused.as_unavailable_step(step_num, agent_id))
            continue

        # Check if this agent requires document and we don't have one
        if entry.get("requires_document", False) and not document_id:
            logger.warning(
                "[Flow Executor] Agent '%s' requires document but none provided, skipping", agent_id)
            unavailable_steps.append({
                "step": step_num,
                "agent_id": agent_id,
                "agent_name": entry.get("name", agent_id),
                "reason": "agent requires a document, but no document is loaded",
                "reason_code": "document_required",
            })
            continue

        # Generate tool name — unique per step when agent_id appears multiple times
        is_duplicate = agent_id_counts.get(agent_id, 0) > 1
        tool_agent_segment = _tool_safe_agent_id(agent_id)
        if is_duplicate:
            tool_name = f"ask_{tool_agent_segment}_step{step_num}_specialist"
            specialist_name = f"{entry.get('name', agent_id)} (Step {step_num})"
            base_tool_description = entry.get("description") or f"Ask the {entry.get('name', agent_id)}"
            tool_description = f"{base_tool_description} (Step {step_num})"
        else:
            tool_name = f"ask_{tool_agent_segment}_specialist"
            specialist_name = entry.get("name", agent_id)
            tool_description = entry.get("description") or f"Ask the {entry.get('name', agent_id)}"

        if agent_id == CURATION_PREP_AGENT_ID:
            def _make_curation_prep_tool(
                *,
                current_step_goal: Optional[str],
                current_custom_instructions: Optional[str],
            ):
                @function_tool(
                    name_override=tool_name,
                    description_override=tool_description,
                    failure_error_function=None,
                )
                async def _curation_prep_tool(query: str) -> str:
                    _ = (current_step_goal, current_custom_instructions, query)
                    if not document_id or not user_id or not session_id:
                        raise RuntimeError(
                            "Curation prep flow steps require document_id, user_id, and session_id."
                        )

                    prep_db = SessionLocal()
                    try:
                        extraction_results = _persist_flow_extraction_candidates(
                            candidates=_collect_completed_step_candidates(
                                execution_state["completed_steps"]
                            ),
                            document_id=document_id,
                            user_id=user_id,
                            session_id=session_id,
                            trace_id=get_current_trace_id(),
                            flow_run_id=flow_run_id,
                        )
                        if not extraction_results:
                            raise RuntimeError(
                                "Curation prep flow steps require at least one upstream extraction envelope."
                            )

                        prep_output = await run_curation_prep(
                            extraction_results,
                            scope_confirmation=_build_flow_scope_confirmation(
                                extraction_results,
                                flow_name=flow.name,
                            ),
                            persistence_context=CurationPrepPersistenceContext(
                                document_id=document_id,
                                source_kind=CurationExtractionSourceKind.FLOW,
                                origin_session_id=session_id,
                                trace_id=get_current_trace_id(),
                                flow_run_id=flow_run_id,
                                user_id=user_id,
                                conversation_summary=flow_conversation_summary,
                                workflow="curation_prep_flow",
                            ),
                            db=prep_db,
                        )
                        prep_db.commit()
                    except Exception:
                        if prep_db.in_transaction():
                            prep_db.rollback()
                        raise
                    finally:
                        prep_db.close()

                    _merge_persisted_flow_extraction_results(
                        execution_state,
                        extraction_results,
                    )
                    return prep_output.model_dump_json()

                return _curation_prep_tool

            raw_streaming_tool = _make_curation_prep_tool(
                current_step_goal=data.get("step_goal"),
                current_custom_instructions=data.get("custom_instructions"),
            )
        elif agent_id == CURATION_HANDOFF_AGENT_ID:
            def _make_curation_handoff_tool(
                *,
                current_step_goal: Optional[str],
                current_custom_instructions: Optional[str],
                current_curation_layout: Optional[dict[str, Any]],
            ):
                @function_tool(
                    name_override=tool_name,
                    description_override=tool_description,
                    failure_error_function=None,
                )
                async def _curation_handoff_tool(query: str) -> str:
                    _ = (current_step_goal, current_custom_instructions, query)
                    if not document_id or not user_id or not session_id:
                        raise RuntimeError(
                            "Curation handoff flow steps require document_id, user_id, and session_id."
                        )

                    handoff_db = SessionLocal()
                    try:
                        extraction_results = _persist_flow_extraction_candidates(
                            candidates=_collect_completed_step_candidates(
                                execution_state["completed_steps"]
                            ),
                            document_id=document_id,
                            user_id=user_id,
                            session_id=session_id,
                            trace_id=get_current_trace_id(),
                            flow_run_id=flow_run_id,
                        )
                        if not extraction_results:
                            raise RuntimeError(
                                "Curation handoff flow steps require at least one upstream extraction envelope."
                            )

                        handoff_output = await run_flow_curation_handoff(
                            extraction_results=extraction_results,
                            document_id=document_id,
                            runner_user_id=user_id,
                            active_groups=tuple(active_groups) if active_groups is not None else None,
                            flow_run_id=flow_run_id,
                            origin_session_id=session_id,
                            conversation_summary=flow_conversation_summary,
                            curation_layout=current_curation_layout,
                            db=handoff_db,
                        )
                    except Exception:
                        if handoff_db.in_transaction():
                            handoff_db.rollback()
                        raise
                    finally:
                        handoff_db.close()

                    handoff_state = {
                        "review_session_ids": handoff_output.review_session_ids,
                        "adapter_keys": handoff_output.adapter_keys,
                    }
                    _merge_persisted_flow_extraction_results(
                        execution_state,
                        extraction_results,
                    )
                    execution_state["curation_handoff"] = handoff_state
                    return json.dumps(handoff_state)

                return _curation_handoff_tool

            raw_streaming_tool = _make_curation_handoff_tool(
                current_step_goal=data.get("step_goal"),
                current_custom_instructions=data.get("custom_instructions"),
                current_curation_layout=data.get("curation_layout"),
            )
        else:
            custom_instr = data.get("custom_instructions")
            include_evidence = _resolve_flow_step_include_evidence(
                entry=entry,
                raw_include_evidence=data.get("include_evidence"),
            )
            step_instruction_prefix = _build_flow_step_instruction_prefix(
                custom_instructions=custom_instr,
                include_evidence=include_evidence,
            )
            agent_kwargs = dict(context)
            agent_kwargs["cost_node_id"] = node_id
            if node_id in custom_entries:
                receipt = entry["execution_receipt"]
                agent_kwargs["execution_revision_id"] = receipt["agent_revision_id"]
                agent_kwargs["execution_receipt"] = receipt
            if agent_id.startswith("ca_"):
                agent_kwargs.pop("model_id_override", None)
                agent_kwargs.pop("model_provider_override", None)
            if step_instruction_prefix:
                agent_kwargs["additional_runtime_context"] = [step_instruction_prefix]
            output_format = _resolve_flow_terminal_output_format(agent_id, entry)
            file_output_format = _flow_file_output_format(agent_id, entry)
            if file_output_format is not None:
                raw_streaming_tool = _make_flow_runtime_formatter_tool(
                    agent_id=agent_id,
                    agent_name=entry.get("name", agent_id),
                    output_format=file_output_format,
                    tool_name=tool_name,
                    tool_description=tool_description,
                    specialist_name=specialist_name,
                    base_context=agent_kwargs,
                    step_instruction_prefix=step_instruction_prefix,
                    include_evidence=include_evidence,
                    completed_steps=execution_state["completed_steps"],
                    flow_name=flow.name,
                    flow_run_id=flow_run_id,
                    document_id=document_id,
                    node_data=data,
                    source_node_ids=output_source_by_node_id.get(node_id),
                )
            elif output_format == "chat":
                raw_streaming_tool = _make_flow_chat_output_tool(
                    agent_id=agent_id,
                    agent_name=entry.get("name", agent_id),
                    output_format=output_format,
                    tool_name=tool_name,
                    tool_description=tool_description,
                    specialist_name=specialist_name,
                    base_context=agent_kwargs,
                    step_instruction_prefix=step_instruction_prefix,
                    completed_steps=execution_state["completed_steps"],
                    flow_name=flow.name,
                    flow_run_id=flow_run_id,
                    document_id=document_id,
                    node_data=data,
                    source_node_ids=output_source_by_node_id.get(node_id),
                )
            else:
                try:
                    if benchmark_routes is not None and agent_id.startswith("ca_"):
                        from src.lib.agent_studio.catalog_service import get_benchmark_agent_by_id
                        from src.lib.benchmarks.source_revisions import require_benchmark_source
                        from src.schemas.agent_execution_revision import AgentExecutionReceipt

                        slot = f"agent:{agent_id}"
                        source = require_benchmark_source(slot, agent_id)
                        # The flow pin and the cell origin must agree before the
                        # constructor takes its identity solely from the cell.
                        flow_source = AgentExecutionReceipt.model_validate(
                            agent_kwargs.pop("execution_receipt", None)
                        )
                        revision = agent_kwargs.pop("execution_revision_id", None)
                        if source != flow_source or str(revision) != str(source.agent_revision_id):
                            raise ValueError("Flow agent revision differs from the frozen benchmark source")
                        agent = get_benchmark_agent_by_id(agent_id, benchmark_slot=slot, **agent_kwargs)
                    else:
                        if benchmark_routes is not None:
                            from src.lib.openai_agents.benchmark_routing import benchmark_route_kwargs

                            agent_kwargs.update(benchmark_route_kwargs(f"agent:{agent_id}"))
                        agent = get_agent_by_id(agent_id, **agent_kwargs)
                except Exception as e:
                    logger.warning("[Flow Executor] Failed to create agent '%s': %s", agent_id, e)
                    from src.lib.openai_agents.config import ProviderDisabledError
                    provider_disabled = isinstance(e, ProviderDisabledError)
                    unavailable_steps.append({
                        "step": step_num,
                        "agent_id": agent_id,
                        "agent_name": entry.get("name", agent_id),
                        "reason": str(e),
                        "error_code": "provider_disabled" if provider_disabled else None,
                        "reason_code": "provider_disabled" if provider_disabled else "agent_unavailable",
                    })
                    continue

                if step_instruction_prefix:
                    applied_overrides: List[str] = []
                    if custom_instr and custom_instr.strip():
                        applied_overrides.append("custom_instructions")
                    if include_evidence is not None:
                        applied_overrides.append("include_evidence")
                    logger.info(
                        "[Flow Executor] Prepended step-local instructions to agent '%s' step %s (%s)",
                        agent_id,
                        step_num,
                        ", ".join(applied_overrides),
                    )

                raw_streaming_tool = _create_streaming_tool(
                    agent=agent,
                    tool_name=tool_name,
                    tool_description=tool_description,
                    specialist_name=specialist_name,
                    # Flow execution: flows persist their own FLOW-source extraction rows;
                    # inline CHAT persistence must not fire here (would write a shadow
                    # CHAT-source row in addition to the FLOW-source row).
                    inline_chat_persistence=False,
                    isolate_run_config=True,
                    propagate_errors=True,
                )

        curation = entry.get("curation")
        curation_adapter_key = (
            str(curation.get("adapter_key") or "").strip() or None
            if isinstance(curation, dict)
            else None
        )
        candidate_expected_from = _flow_step_candidate_expected_sources(
            curation_adapter_key=curation_adapter_key,
            entry=entry,
        )

        ordered_tool_names.append(tool_name)
        streaming_tool = _wrap_with_step_order(
            raw_streaming_tool,
            tool_name=tool_name,
            specialist_label=specialist_name,
            agent_id=agent_id,
            agent_name=entry.get("name", agent_id),
            step_number=step_num,
            node_data=data,
            formatter_format=_flow_file_output_format(agent_id, entry),
            curation_adapter_key=curation_adapter_key,
            candidate_expected_from=candidate_expected_from,
            execution_receipt=entry.get("execution_receipt"),
            node_id=node_id,
            requires_document=bool(entry.get("requires_document", False)),
            binds_preceding_saved_artifact=_is_standalone_validation_flow_step(entry),
            allows_multiple_handoff_candidates=_standalone_validation_step_allows_multiple_candidates(entry),
        )

        logger.info('[Flow Executor] Created streaming tool: %s (%s)', tool_name, specialist_name)
        all_tools.append(streaming_tool)
        created_tool_names.add(tool_name)

    logger.info('[Flow Executor] Created %s streaming tools for flow', len(all_tools))
    if include_unavailable:
        return all_tools, created_tool_names, unavailable_steps, execution_state
    return all_tools, created_tool_names
def build_supervisor_instructions(
    flow: CurationFlow,
    has_document: bool = False,
    document_name: Optional[str] = None,
    *,
    available_tools: set[str],
    db_user_id: int | None = None,
    active_groups: list[str] | None = None,
) -> str:
    """Build supervisor system instructions that list all flow steps.

    The supervisor sees all steps upfront so it knows the intended sequence.
    Skips task_input nodes since they provide context, not execution steps.

    When a document is loaded for the flow, includes guidance so the supervisor
    knows to use PDF tools without asking the user for a document. This fixes
    flows that lack task_input nodes (where the prompt doesn't mention documents).

    Steps whose tools were not created
    (e.g., requires_document but no document, missing unified-agent metadata, or
    agent build error) are marked as [unavailable] and their tool references are
    suppressed. This prevents the supervisor from trying to call non-existent tools.

    Args:
        flow: The CurationFlow containing the flow definition
        has_document: Whether a document is loaded for this flow execution
        document_name: Optional filename for context in the guidance
        available_tools: Set of tool names actually created by get_all_agent_tools().
            Only these tools are referenced; steps with missing tools are marked
            unavailable.

    Returns:
        System instructions string for the flow supervisor
    """
    agent_id_counts = _count_agent_ids(flow)
    # entry_node_id = flow.flow_definition.get("entry_node_id")  # Reserved for future edge traversal

    # Build ordered step list from edge traversal order.
    step_descriptions = []
    step_num = 0
    for node in _get_ordered_executable_nodes(flow):
        data = node.get("data", {})
        agent_id = data.get("agent_id")

        step_num += 1
        # Custom display labels are saved on the node; do not read mutable custom
        # metadata while rendering instructions after exact runtime authorization.
        resolved_entry = (
            _resolve_flow_agent_entry(agent_id, db_user_id=db_user_id, active_groups=active_groups)
            if agent_id and not agent_id.startswith("ca_") else None
        )
        agent_name = data.get("agent_display_name")
        if not agent_name and agent_id:
            agent_name = resolved_entry.get("name") if resolved_entry else None
        agent_name = agent_name or agent_id or "Unknown"
        step_goal = data.get("step_goal", "")

        # Determine tool name for this step (matches get_all_agent_tools naming)
        is_duplicate = agent_id_counts.get(agent_id, 0) > 1
        tool_agent_segment = _tool_safe_agent_id(agent_id or "")
        if is_duplicate:
            tool_ref = f"ask_{tool_agent_segment}_step{step_num}_specialist"
        else:
            tool_ref = f"ask_{tool_agent_segment}_specialist"

        # ALL-794 removed the permissive available_tools=None compatibility path;
        # production always supplies the exact created tool names.
        step_available = tool_ref in available_tools

        if not step_available:
            step_desc = f"Step {step_num}: {agent_name} [unavailable - tool not loaded, skip this step]"
            step_descriptions.append(step_desc)
            continue

        # Name the exact tool for every step so the supervisor cannot treat one
        # specialist's broad answer as a substitute for later configured steps.
        step_desc = f"Step {step_num}: {agent_name}"
        if step_goal:
            step_desc += f" - {step_goal}"
        step_desc += f" (use tool: {tool_ref})"
        custom_instr = data.get("custom_instructions")
        if custom_instr and custom_instr.strip():
            step_desc += " [has custom instructions]"
        include_evidence = _resolve_flow_step_include_evidence(
            entry=resolved_entry,
            raw_include_evidence=data.get("include_evidence"),
        )
        if include_evidence is True:
            step_desc += " [includes evidence in output]"
        elif include_evidence is False:
            step_desc += " [excludes evidence from output]"
        validation_schedule = validation_schedule_from_node_data(data)
        scheduled_count = len(validation_schedule["scheduled_validators"])
        opt_out_count = len(validation_schedule["opt_outs"])
        under_development_count = sum(
            1
            for item in validation_schedule["inactive_metadata"]
            if item.get("state") == "under_development"
        )
        if scheduled_count:
            step_desc += f" [schedule {scheduled_count} validator(s)]"
        if opt_out_count:
            step_desc += f" [validation opt-outs recorded: {opt_out_count}]"
        if under_development_count:
            step_desc += (
                f" [under-development validators visible: {under_development_count}]"
            )
        step_descriptions.append(step_desc)

    # Build document guidance if a document is loaded
    # This ensures the supervisor knows a document is available even if the
    # flow lacks a task_input node that mentions the document
    doc_guidance = ""
    if has_document:
        name_hint = f" ('{document_name}')" if document_name else ""
        doc_guidance = f"""
Document Available{name_hint}: A document is loaded for this flow execution.
The configured extractor specialists read and search the document's content.
Do NOT ask the user to provide a document - one is already available.
"""

    instructions = f"""You are executing the "{flow.name}" curation flow.
{doc_guidance}
Execute these steps in order:
{chr(10).join(step_descriptions)}

Guidelines:
- Step execution order is STRICTLY enforced by runtime tool gating
- Call each available step exactly once, in order
- A step is complete only when its named step tool has been called
- If an earlier specialist discusses later-step topics, still call the later
  step tools; narrative coverage is not a substitute for configured flow steps
- If a step is unavailable, skip it and continue to the next available step
- Do not pass previous step output into later step tool calls; the runtime
  preserves completed artifacts separately for review, export, and handoff
- Treat validation schedules attached to extraction steps as runtime metadata;
  do not ask extractor prompts to call validators directly
- The final step typically produces output (file or response)

COMPLETION: Once the final step produces output (e.g., CSV file saved, response generated),
your task is COMPLETE. Respond with a brief summary of what was produced and stop.
Do NOT start a new cycle through the steps after output is produced.
"""
    return instructions


def build_flow_prompt(
    flow: CurationFlow,
    document_id: Optional[str] = None,
    user_query: Optional[str] = None,
) -> str:
    """Build the initial prompt for flow execution.

    Combines flow context with user query information.
    Includes task_instructions from task_input node if present.

    NOTE: We don't include document_id in the prompt because the PDF agent's
    tools are already created with the document context. Adding it here would
    be redundant and could confuse the agent. This matches how normal chat works.

    Args:
        flow: The CurationFlow to execute
        document_id: Optional document ID (not used in prompt - tools already have it)
        user_query: Optional user-provided context or query

    Returns:
        Initial prompt string for the flow supervisor
    """
    prompt_parts = []

    # Extract task_instructions from task_input node (if present)
    task_instructions = get_task_instructions(flow)
    if task_instructions and not (
        user_query and _task_instructions_are_default_only(flow)
    ):
        prompt_parts.append(f"Task Instructions:\n{task_instructions}")

    # NOTE: Don't add document_id to prompt - PDF agent's tools already have document context
    # Adding it here would be redundant and differs from normal chat behavior

    # Add user query if provided (this may override or complement task_instructions)
    if user_query:
        prompt_parts.append(f"User Query: {user_query}")
    elif not task_instructions:
        # Only add default if no task_instructions AND no user_query
        prompt_parts.append(f"Execute the '{flow.name}' curation workflow.")

    # Add step-specific goals as context (skip task_input nodes)
    nodes = _get_ordered_executable_nodes(flow)
    step_goals = []
    step_num = 0
    for node in nodes:
        data = node.get("data", {})

        step_num += 1
        goal = data.get("step_goal")
        if goal:
            step_goals.append(f"- Step {step_num}: {goal}")

    if step_goals:
        prompt_parts.append("\nStep Goals:")
        prompt_parts.extend(step_goals)

    return "\n".join(prompt_parts)


def _has_canonical_chat_text(execution_state: Mapping[str, Any]) -> bool:
    """Return whether completed steps already supply canonical CHAT_OUTPUT_READY text."""
    steps = execution_state.get("completed_steps") or ()
    if any(step.get("projected_chat_output") is not None for step in steps):
        return True
    if any(
        (step.get("extraction_handoff_audit") or {}).get("finalizedEmptyExtraction") is True
        for step in steps
    ):
        return True
    independent_exits = set(execution_state.get("independent_text_exit_node_ids") or ())
    if not independent_exits:
        return False
    return any(
        str(step.get("node_id") or "") in independent_exits
        and str(step.get("agent_id") or "") != CURATION_HANDOFF_AGENT_ID
        and bool(str(step.get("output") or "").strip())
        for step in steps
    )


def _finish_after_output_delivery(
    execution_state: Mapping[str, Any],
    unavailable_steps: list[dict[str, Any]],
    _context: RunContextWrapper[Any],
    results: list[FunctionToolResult],
) -> ToolsToFinalOutputResult:
    """End the SDK run only when typed outputs replace the supervisor answer."""
    ordered = execution_state["ordered_tool_names"]
    if unavailable_steps or not ordered or execution_state["next_tool_index"] != len(ordered):
        return ToolsToFinalOutputResult(is_final_output=False)

    steps = execution_state["completed_steps"]
    deliveries = [step["output_delivered"] for step in steps if "output_delivered" in step]
    if execution_state.get("user_query_requires_answer") and not _has_canonical_chat_text(
        execution_state
    ):
        return ToolsToFinalOutputResult(is_final_output=False)
    if deliveries and all(deliveries) and not _flow_expected_extraction_handoff_failures(steps):
        for result in results:
            if result.tool.name == ordered[-1]:
                if isinstance(execution_state, dict):
                    execution_state["terminated_on_tool_output"] = True
                return ToolsToFinalOutputResult(is_final_output=True, final_output=result.output)
    return ToolsToFinalOutputResult(is_final_output=False)


def create_flow_supervisor(
    flow: CurationFlow,
    document_id: Optional[str] = None,
    user_id: Optional[str] = None,
    session_id: Optional[str] = None,
    flow_run_id: Optional[str] = None,
    user_query: Optional[str] = None,
    db_user_id: Optional[int] = None,
    document_name: Optional[str] = None,
    active_groups: Optional[List[str]] = None,
    doc_context: Optional[DocumentContext] = None,
    inspection_context: PreferredFlowInspectionContext | None = None,
    model_id_override: str | None = None,
    model_provider_override: str | None = None,
    benchmark_routes: Mapping[str, Any] | None = None,
) -> Agent:
    """Create a supervisor agent configured for flow execution.

    The supervisor has access to all agent tools, but only those
    in the flow have is_enabled=True.

    Args:
        flow: The CurationFlow defining the workflow
        document_id: Optional document for PDF-aware agents
        user_id: Cognito subject ID for Weaviate tenant isolation
        session_id: Session identifier for persisted flow-step context
        flow_run_id: Optional batch/grouping identifier shared across flow executions
        user_query: Optional user-provided flow context for prep-step assembly
        db_user_id: Database user ID for private/project agent visibility checks
        document_name: Optional filename for prompt context
        active_groups: Active group IDs for database queries
        doc_context: Prepared DocumentContext, required when document_id is supplied
        inspection_context: Server-authorized prior refs for a preferred-flow follow-up

    Returns:
        Configured Agent instance for flow supervision
    """
    # Get supervisor config (model, temperature, reasoning)
    from src.lib.benchmarks.source_revisions import active_supervisor_source

    frozen_supervisor = active_supervisor_source() if benchmark_routes is not None else None
    if frozen_supervisor is not None:
        from src.lib.benchmarks.supervisor_snapshot import require_current_review_runtime
        require_current_review_runtime(frozen_supervisor)
    config = frozen_supervisor if frozen_supervisor is not None else get_agent_config("supervisor")
    benchmark_reasoning_override = None
    if benchmark_routes is not None:
        from src.lib.openai_agents.benchmark_routing import benchmark_route_kwargs

        supervisor_route = benchmark_route_kwargs("supervisor")
        model_id_override = supervisor_route["model_id_override"]
        model_provider_override = supervisor_route["model_provider_override"]
        benchmark_reasoning_override = supervisor_route["model_reasoning_override"]
    effective_model = str(model_id_override or config.model).strip()
    model_provider = (
        resolve_model_provider(
            effective_model,
            provider_override=model_provider_override,
        )
        if model_provider_override is not None
        else resolve_model_provider(effective_model)
    )

    # Build model configuration
    model = get_model_for_agent(effective_model, provider_override=model_provider)
    model_settings = build_model_settings(
        model=effective_model,
        temperature=config.temperature,
        reasoning_effort=(
            benchmark_reasoning_override
            if benchmark_routes is not None
            else config.reasoning
        ),
        provider_override=model_provider,
        parallel_tool_calls=(frozen_supervisor.parallel_tool_calls if frozen_supervisor is not None
                             else get_flow_supervisor_parallel_tool_calls_enabled()),
        # The instructions are rendered from the saved flow; the document name and
        # per-run step availability do not change which flow this supervisor runs.
        prompt_cache=PromptCacheIdentity(
            agent_key="flow_supervisor",
            static_prompt=json.dumps(
                {
                    "flow_id": str(flow.id),
                    "flow_name": flow.name,
                    "flow_definition": flow.flow_definition,
                },
                sort_keys=True,
                default=str,
            ),
        ),
    )

    # Get all tools with flow-based is_enabled
    # Pass through pre-fetched doc_context to avoid redundant Weaviate queries
    # Returns (tools, created_tool_names) so supervisor instructions only
    # reference tools that were actually created
    tools, created_tool_names, unavailable_steps, execution_state = get_all_agent_tools(
        flow=flow,
        document_id=document_id,
        user_id=user_id,
        session_id=session_id,
        flow_run_id=flow_run_id,
        user_query=user_query,
        db_user_id=db_user_id,
        document_name=document_name,
        active_groups=active_groups,
        doc_context=doc_context,
        include_unavailable=True,
        model_id_override=model_id_override,
        model_provider_override=model_provider_override,
        benchmark_routes=benchmark_routes,
        enable_result_inspection=benchmark_routes is None,
    )
    if frozen_supervisor is not None:
        if unavailable_steps or created_tool_names != set(frozen_supervisor.available_tools):
            raise ValueError("Frozen benchmark flow steps are no longer executable")
        if inspection_context is not None:
            raise ValueError("Frozen benchmark flows cannot add follow-up inspection tools")

    # The configured flow must remain executable independently of optional
    # follow-up context. The inspection tool never substitutes for a missing
    # or inaccessible configured step.
    if not tools and not unavailable_steps:
        step_count = sum(
            1 for n in flow.flow_definition.get("nodes", [])
            if n.get("type") != "task_input" and n.get("data", {}).get("agent_id") != "task_input"
        )
        raise ValueError(
            f"Flow '{flow.name}' has {step_count} step(s) but no agent tools could be created. "
            f"Check that all agent IDs resolve in the unified agents table and required documents are provided."
        )

    if benchmark_routes is None:
        def inspection_scope():
            refs = {}
            if inspection_context is not None:
                refs = {
                    ref: {"user_id": user_id, "origin_session_id": session_id,
                          "document_id": inspection_context.document_id,
                          "flow_run_id": inspection_context.flow_run_id}
                    for ref in inspection_context.result_refs
                }
            refs.update({
                step["inspection_result_ref"]: step["inspection_scope"]
                for step in execution_state["completed_steps"]
                if "inspection_result_ref" in step
            })
            pending = execution_state.get("pending_review")
            if pending is not None and pending.record is not None:
                record = pending.record
                refs["extraction-result:" + str(record.extraction_result_id)] = {
                    "user_id": user_id, "origin_session_id": session_id,
                    "document_id": document_id, "flow_run_id": flow_run_id,
                    "metadata": {key: record.metadata[key] for key in ("idempotency_key", "flow_step_key")},
                    "post_validation_checkpoint": record.metadata.get("inspection_checkpoint")}
            return refs

        def record_inspection(action, result_ref, output):
            action = str(action or "").strip().lower() or "help"
            # Only prior-result reads can satisfy an inspection-only follow-up.
            if inspection_context is None or result_ref not in inspection_context.result_refs or action == "help":
                return
            payload = json.loads(output)
            if payload.get("status") == "ok" and (
                action not in {"list", "search"} or payload.get("total_count", 0) > 0
            ):
                execution_state["inspected_result_refs"].add(result_ref)

        tools.append(make_result_inspection_tool(scope_provider=inspection_scope, on_inspected=record_inspection))
        created_tool_names.add("inspect_results")

    if benchmark_routes is None:
        tools.append(make_export_details_tool())
        created_tool_names.add("read_export_details")

    # Determine if document guidance should be included in system instructions
    # Only include when: 1) a document is provided AND 2) the flow has document-requiring agents
    # This prevents confusing the supervisor by mentioning documents when no PDF tools exist
    has_document = bool(document_id) and (
        frozen_supervisor.requires_document if frozen_supervisor is not None else flow_requires_document(
            flow, db_user_id=db_user_id, active_groups=active_groups,
        )
    )

    # Build supervisor instructions with document awareness if applicable
    # Pass created_tool_names so instructions only reference tools that exist
    from src.lib.openai_agents.config import get_stable_prompts_layout_u_enabled

    layout_u = get_stable_prompts_layout_u_enabled()
    supervisor_dev_parts: list[str] = []

    if frozen_supervisor is not None:
        instructions = (frozen_supervisor.instructions_with_document if has_document
                        else frozen_supervisor.instructions)
    else:
        instructions = build_supervisor_instructions(
            flow, has_document=has_document,
            document_name=None if layout_u else document_name,
            available_tools=created_tool_names,
            db_user_id=db_user_id, active_groups=active_groups,
        )
    if has_document and document_name and layout_u:
        supervisor_dev_parts.append(
            f'Loaded document name: "{document_name}"'
        )
    if benchmark_routes is None:
        instructions += INSPECTION_GUIDANCE + "\n" + EXPORT_ACCOUNTING_GUIDANCE
    if inspection_context is not None:
        refs = "\n".join(f"- {result_ref}" for result_ref in inspection_context.result_refs)
        inspection_block = f"""Preferred-flow follow-up inspection context:
- The server authorized these persisted results from the same conversation,
  saved flow, and document:
{refs}
- Decide from the exact user request whether it asks only about those prior
  results without changing the document or extraction scope.
- For such an inspection-only follow-up, call inspect_results for one or more
  listed refs, answer from the returned data, and do not call any configured
  flow-step tool.
- For a new request or any changed scope, do not take the inspection-only path;
  execute every configured flow step exactly once as instructed above.
- A failed or unauthorized inspection is not completion proof. Continue with
  the strict flow or allow the run to fail; never claim inspection success.
"""
        if layout_u:
            supervisor_dev_parts.append(inspection_block.strip())
        else:
            instructions += f"\n\n{inspection_block}"

    # Create flow supervisor agent
    supervisor = Agent(
        name=f"Flow Supervisor: {flow.name}",
        instructions=instructions,
        tools=tools,
        model=model,
        model_settings=model_settings,
        tool_use_behavior=partial(_finish_after_output_delivery, execution_state, unavailable_steps),
        run_developer_context="\n\n".join(supervisor_dev_parts) or None,
    )
    setattr(supervisor, "_flow_unavailable_steps", unavailable_steps)
    # ALL-1280: runtime key for the tool loading policy; the surface is
    # compiled at the run point (runner.py).
    supervisor.tool_surface_runtime = "flow_supervisor"
    from src.lib.observability.cost_context import agent_identity, attach_agent_cost_identity
    attach_agent_cost_identity(supervisor, {
        **agent_identity("supervisor", supervisor.name, "supervisor"),
        "provider": model_provider,
    })
    from src.lib.prompts.assembly import build_agent_prompt_layers, PromptLayer
    if frozen_supervisor is not None:
        supervisor.validation_review_policy_layers = tuple(PromptLayer(**layer)
            for layer in frozen_supervisor.review_policy_layers)
    else:
        review_policy = build_agent_prompt_layers("supervisor", group_id=active_groups)
        supervisor.validation_review_policy_layers = tuple(
            layer for layer in review_policy.layers if layer.kind in {"group_rules", "curator_overlay"})
    execution_state["supervisor"] = supervisor
    setattr(supervisor, "_flow_execution_state", execution_state)

    logger.info(
        f"[Flow Executor] Created flow supervisor for '{flow.name}': "
        f"model={effective_model}, streaming_tools={len(tools)}"
    )

    if benchmark_routes is not None:
        from src.lib.openai_agents.benchmark_routing import attach_benchmark_route

        attach_benchmark_route(supervisor, "supervisor")
    return supervisor


def _persist_flow_extraction_candidates(
    *,
    candidates: List[ExtractionEnvelopeCandidate],
    document_id: Optional[str],
    user_id: str,
    session_id: str,
    trace_id: Optional[str],
    flow_run_id: Optional[str],
    db: Session | None = None,
) -> list[CurationExtractionResultRecord]:
    """Persist flow-produced extraction envelopes and return stored records."""

    if not candidates or not document_id:
        return []

    requests: list[CurationExtractionPersistenceRequest] = []
    retained = {}
    request_indexes = []
    for index, candidate in enumerate(candidates):
        saved_id = candidate.metadata.get("flow_review_result_id")
        if saved_id is not None:
            from src.lib.curation_workspace.extraction_results import _record_to_schema
            session = db or SessionLocal()
            try:
                row = session.get(ExtractionResultModel, UUID(str(saved_id)))
                if (row is None or str(row.document_id) != str(document_id)
                        or row.user_id != user_id or row.origin_session_id != session_id
                        or str(row.flow_run_id) != str(flow_run_id)):
                    raise ValueError("Saved flow review extraction is outside this run")
                if not row.extraction_metadata.get("flow_review"):
                    raise ValueError("Saved flow extraction has no review authority")
                retained[index] = _record_to_schema(row)
            finally:
                if db is None:
                    session.close()
            continue
        request_indexes.append(index)
        _validate_flow_extraction_candidate_payload(candidate.payload_json)
        payload_json = _sanitize_flow_extraction_candidate_payload(candidate.payload_json)
        flow_step_key = _flow_candidate_persistence_key(candidate)
        metadata = dict(candidate.metadata)
        metadata.setdefault(
            "envelope_id",
            _flow_candidate_envelope_id(
                candidate,
                session_id=session_id,
                flow_run_id=flow_run_id,
            ),
        )
        metadata["flow_step_key"] = flow_step_key
        adapter_key = _resolve_flow_candidate_adapter_key(candidate) or candidate.agent_key
        payload_hash = canonical_extraction_payload_hash(payload_json)
        idempotency_key = build_flow_extraction_idempotency_key(
            document_id=document_id,
            user_id=user_id,
            origin_session_id=session_id,
            flow_run_id=flow_run_id,
            adapter_key=adapter_key,
            agent_key=candidate.agent_key,
            source_kind=CurationExtractionSourceKind.FLOW,
            candidate_identity=flow_step_key,
        )
        metadata.update(
            {
                "idempotency_key": idempotency_key,
                "payload_hash": payload_hash,
            }
        )
        requests.append(
            CurationExtractionPersistenceRequest(
                document_id=document_id,
                execution_receipt=candidate.execution_receipt,
                adapter_key=adapter_key,
                agent_key=candidate.agent_key,
                source_kind=CurationExtractionSourceKind.FLOW,
                origin_session_id=session_id,
                trace_id=trace_id,
                flow_run_id=flow_run_id,
                user_id=user_id,
                candidate_count=candidate.candidate_count,
                conversation_summary=candidate.conversation_summary,
                payload_json=payload_json,
                idempotency_key=idempotency_key,
                payload_hash=payload_hash,
                metadata=metadata,
                history_invocation_ids=candidate.history_invocation_ids,
                files_read_unrecorded=candidate.files_read_unrecorded,
            )
        )

    persistence_responses = (
        persist_idempotent_extraction_results(requests, db=db)
        if db is not None
        else persist_idempotent_extraction_results(requests)
    )
    newly_saved = [response.extraction_result for response in persistence_responses]
    _materialize_flow_domain_envelope_records(newly_saved, db=db)
    if len(newly_saved) > len(request_indexes):
        raise RuntimeError("Extraction persistence returned more records than requested")
    # Preserve partial counts so the caller can identify an incomplete atomic
    # persistence response and block completion with its dedicated diagnostic.
    retained.update(zip(request_indexes, newly_saved))
    return [retained[index] for index in sorted(retained)]


def _materialize_flow_domain_envelope_records(
    records: list[CurationExtractionResultRecord],
    *,
    db: Session | None = None,
) -> None:
    """Ensure flow-persisted domain-envelope extraction records get review rows."""

    for record in records:
        if not _is_flow_domain_envelope_source_payload(record.payload_json):
            continue
        if db is None:
            ensure_domain_envelope_materialization(record, persist=True)
        else:
            ensure_domain_envelope_materialization(record, persist=True, db=db)


def _is_flow_domain_envelope_source_payload(payload: Any) -> bool:
    if not isinstance(payload, Mapping):
        return False
    if is_canonical_domain_envelope_payload(payload):
        return True
    return isinstance(payload.get("curatable_objects"), list)


def _flow_extraction_result_ref(
    record: CurationExtractionResultRecord,
) -> dict[str, Any]:
    result_id = str(record.extraction_result_id)
    return {
        "result_ref": f"extraction-result:{result_id}",
        "extraction_result_id": result_id,
        "adapter_key": record.adapter_key,
        "agent_key": record.agent_key,
        "candidate_count": record.candidate_count,
        "trace_id": record.trace_id,
    }


def _merge_persisted_flow_extraction_results(
    execution_state: dict[str, Any],
    records: list[CurationExtractionResultRecord],
) -> None:
    if not records:
        return

    refs = execution_state.setdefault("persisted_extraction_results", [])
    if not isinstance(refs, list):
        refs = []
        execution_state["persisted_extraction_results"] = refs

    seen = {
        str(ref.get("extraction_result_id") or "").strip()
        for ref in refs
        if isinstance(ref, Mapping)
    }
    for record in records:
        record_id = str(record.extraction_result_id or "").strip()
        if not record_id or record_id in seen:
            continue
        refs.append(_flow_extraction_result_ref(record))
        seen.add(record_id)


def _report_flow_extraction_persistence_failure(
    exc: BaseException,
    *,
    operation: str,
    document_id: Optional[str],
    session_id: str,
    trace_id: Optional[str],
    flow_run_id: Optional[str],
    candidate_count: int,
    extraction_output_required: bool,
    persisted_count: int | None = None,
) -> None:
    context: dict[str, Any] = {
        "document_id": document_id,
        "session_id": session_id,
        "trace_id": trace_id,
        "flow_run_id": flow_run_id,
        "candidate_count": candidate_count,
        "extraction_output_required": extraction_output_required,
    }
    if persisted_count is not None:
        context["persisted_count"] = persisted_count
    report_runtime_exception(
        exc,
        component="flow_executor",
        operation=operation,
        context=context,
    )


def _persist_flow_extraction_candidates_or_build_error(
    *,
    flow_name: str,
    candidates: List[ExtractionEnvelopeCandidate],
    document_id: Optional[str],
    user_id: str,
    session_id: str,
    trace_id: Optional[str],
    flow_run_id: Optional[str],
    extraction_output_required: bool = False,
) -> tuple[bool, Optional[str], Optional[Dict[str, Any]], list[CurationExtractionResultRecord]]:
    """Persist flow extraction candidates and return a FLOW_ERROR payload on failure."""

    if extraction_output_required:
        if not document_id:
            failure_reason = (
                f"Flow '{flow_name}' could not persist required extraction output "
                "because no document_id was provided."
            )
            return (
                False,
                failure_reason,
                {
                    "type": "FLOW_ERROR",
                    "timestamp": _now_iso(),
                    "details": {
                        "reason": "missing_document_id_for_extraction_persistence",
                        "message": failure_reason,
                    },
                },
                [],
            )
        if not candidates:
            failure_reason = (
                f"Flow '{flow_name}' expected curation extraction output, but no "
                "persistable extraction candidates were produced."
            )
            return (
                False,
                failure_reason,
                {
                    "type": "FLOW_ERROR",
                    "timestamp": _now_iso(),
                    "details": {
                        "reason": "no_extraction_candidates",
                        "message": failure_reason,
                    },
                },
                [],
            )

    missing_adapter_candidates = [
        candidate
        for candidate in candidates
        if not _resolve_flow_candidate_adapter_key(candidate)
    ]
    if missing_adapter_candidates:
        missing_agents = _unique_non_empty_scope_values(
            [candidate.agent_key for candidate in missing_adapter_candidates]
        )
        failure_reason = (
            f"Flow '{flow_name}' produced extraction candidates without adapter keys: "
            f"{', '.join(missing_agents) or 'unknown agent'}."
        )
        return (
            False,
            failure_reason,
            {
                "type": "FLOW_ERROR",
                "timestamp": _now_iso(),
                "details": {
                    "reason": "missing_adapter_key",
                    "message": failure_reason,
                    "agent_keys": missing_agents,
                },
            },
            [],
        )

    try:
        persisted_records = _persist_flow_extraction_candidates(
            candidates=candidates,
            document_id=document_id,
            user_id=user_id,
            session_id=session_id,
            trace_id=trace_id,
            flow_run_id=flow_run_id,
        )
    except Exception as exc:
        _report_flow_extraction_persistence_failure(
            exc,
            operation="extraction_persistence_failed",
            document_id=document_id,
            session_id=session_id,
            trace_id=trace_id,
            flow_run_id=flow_run_id,
            candidate_count=len(candidates),
            extraction_output_required=extraction_output_required,
        )
        failure_reason = f"Failed to persist extraction results for flow '{flow_name}'. {exc}"
        logger.warning(
            "[Flow Executor] Extraction persistence failed for flow '%s': %s",
            flow_name,
            exc,
            extra={
                "document_id": document_id,
                "session_id": session_id,
                "trace_id": trace_id,
            },
        )
        return (
            False,
            failure_reason,
            {
                "type": "FLOW_ERROR",
                "timestamp": _now_iso(),
                "details": {
                    "reason": "extraction_persistence_failed",
                    "message": failure_reason,
                },
            },
            [],
        )

    if extraction_output_required and not persisted_records:
        _report_flow_extraction_persistence_failure(
            RuntimeError("flow_extraction_persistence_empty_result"),
            operation="extraction_persistence_empty_result",
            document_id=document_id,
            session_id=session_id,
            trace_id=trace_id,
            flow_run_id=flow_run_id,
            candidate_count=len(candidates),
            extraction_output_required=extraction_output_required,
            persisted_count=0,
        )
        failure_reason = (
            f"Flow '{flow_name}' expected persisted extraction results, but "
            "persistence returned no records."
        )
        return (
            False,
            failure_reason,
            {
                "type": "FLOW_ERROR",
                "timestamp": _now_iso(),
                "details": {
                    "reason": "extraction_persistence_empty_result",
                    "message": failure_reason,
                },
            },
            [],
        )
    if extraction_output_required and len(persisted_records) < len(candidates):
        _report_flow_extraction_persistence_failure(
            RuntimeError("flow_extraction_persistence_partial_result"),
            operation="extraction_persistence_partial_result",
            document_id=document_id,
            session_id=session_id,
            trace_id=trace_id,
            flow_run_id=flow_run_id,
            candidate_count=len(candidates),
            extraction_output_required=extraction_output_required,
            persisted_count=len(persisted_records),
        )
        failure_reason = (
            f"Flow '{flow_name}' persisted only {len(persisted_records)} of "
            f"{len(candidates)} required extraction candidate(s)."
        )
        return (
            False,
            failure_reason,
            {
                "type": "FLOW_ERROR",
                "timestamp": _now_iso(),
                "details": {
                    "reason": "extraction_persistence_partial_result",
                    "message": failure_reason,
                    "persisted_count": len(persisted_records),
                    "candidate_count": len(candidates),
                },
            },
            persisted_records,
        )

    return True, None, None, persisted_records


def _missing_required_flow_steps(
    execution_state: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Return required step tools that the supervisor did not call."""

    if not isinstance(execution_state, Mapping):
        return []

    ordered_tool_names = execution_state.get("ordered_tool_names")
    if not isinstance(ordered_tool_names, list):
        return []

    completed_tool_names = {
        str(step.get("tool_name") or "").strip()
        for step in execution_state.get("completed_steps") or []
        if isinstance(step, Mapping)
    }

    missing: list[dict[str, Any]] = []
    for index, tool_name in enumerate(ordered_tool_names, start=1):
        normalized_tool_name = str(tool_name or "").strip()
        if normalized_tool_name and normalized_tool_name not in completed_tool_names:
            missing.append({"step": index, "tool_name": normalized_tool_name})
    return missing


def _flow_incomplete_error_event(
    *,
    flow_name: str,
    missing_steps: list[dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    """Build the failure reason and SSE event for an incomplete flow."""

    missing_text = ", ".join(
        f"step {step['step']} ({step['tool_name']})"
        for step in missing_steps
    )
    failure_reason = (
        f"Flow '{flow_name}' ended before all required steps ran. "
        f"Missing: {missing_text}."
    )
    return (
        failure_reason,
        {
            "type": "FLOW_ERROR",
            "timestamp": _now_iso(),
            "details": {
                "reason": "incomplete_flow_steps",
                "message": failure_reason,
                "missing_steps": missing_steps,
            },
        },
    )


async def execute_flow(
    flow: CurationFlow,
    user_id: str,
    session_id: str,
    db_user_id: Optional[int] = None,
    document_id: Optional[str] = None,
    document_name: Optional[str] = None,
    user_query: Optional[str] = None,
    active_groups: Optional[List[str]] = None,
    flow_run_id: Optional[str] = None,
    trace_context: Optional[Dict[str, str]] = None,
    cost_run_id: Optional[str] = None,
    chat_route_mode: Literal["automatic", "agent", "flow"] | None = None,
    chat_route_target_id: str | None = None,
    inspection_context: PreferredFlowInspectionContext | None = None,
    model_id_override: str | None = None,
    model_provider_override: str | None = None,
    benchmark_routes: Mapping[str, Any] | None = None,
    review_parent_scope_id: str | None = None,
    on_file_queued: Callable[[dict[str, Any]], None] | None = None,
    on_incomplete_review: Callable[[dict[str, Any]], None] | None = None,
) -> AsyncGenerator[dict, None]:
    existing_budget = current_paper_run_budget()
    created_paper_budget = False
    if existing_budget is not None:
        active_paper_budget: PaperRunBudget | None = existing_budget
    elif is_benchmark_provider_budget_active():
        active_paper_budget = None
    else:
        active_paper_budget = await PaperRunBudget.from_env_async(run_kind="flow")
        active_paper_budget.start_wall_timer()
        created_paper_budget = True
    inner = _execute_flow_impl(
        flow=flow,
        user_id=user_id,
        session_id=session_id,
        db_user_id=db_user_id,
        document_id=document_id,
        document_name=document_name,
        user_query=user_query,
        active_groups=active_groups,
        flow_run_id=flow_run_id,
        trace_context=trace_context,
        cost_run_id=cost_run_id,
        chat_route_mode=chat_route_mode,
        chat_route_target_id=chat_route_target_id,
        inspection_context=inspection_context,
        model_id_override=model_id_override,
        model_provider_override=model_provider_override,
        benchmark_routes=benchmark_routes,
        review_parent_scope_id=review_parent_scope_id,
        on_file_queued=on_file_queued,
        on_incomplete_review=on_incomplete_review,
    )
    try:
        while True:
            # Bind and reset around each anext so yielded events never leak this
            # paper's budget into interleaved streams in the same task.
            with (
                paper_run_budget_scope(active_paper_budget)
                if active_paper_budget is not None
                else nullcontext()
            ):
                try:
                    event = await anext(inner)
                except StopAsyncIteration:
                    return
            yield event
    finally:
        try:
            with (
                paper_run_budget_scope(active_paper_budget)
                if active_paper_budget is not None
                else nullcontext()
            ):
                await inner.aclose()
        finally:
            if created_paper_budget and active_paper_budget is not None:
                active_paper_budget.close()


async def _execute_flow_impl(
    flow: CurationFlow,
    user_id: str,
    session_id: str,
    db_user_id: Optional[int] = None,
    document_id: Optional[str] = None,
    document_name: Optional[str] = None,
    user_query: Optional[str] = None,
    active_groups: Optional[List[str]] = None,
    flow_run_id: Optional[str] = None,
    trace_context: Optional[Dict[str, str]] = None,
    cost_run_id: Optional[str] = None,
    chat_route_mode: Literal["automatic", "agent", "flow"] | None = None,
    chat_route_target_id: str | None = None,
    inspection_context: PreferredFlowInspectionContext | None = None,
    model_id_override: str | None = None,
    model_provider_override: str | None = None,
    benchmark_routes: Mapping[str, Any] | None = None,
    review_parent_scope_id: str | None = None,
    on_file_queued: Callable[[dict[str, Any]], None] | None = None,
    on_incomplete_review: Callable[[dict[str, Any]], None] | None = None,
) -> AsyncGenerator[dict, None]:
    """Execute a curation flow using the shared streaming infrastructure.

    Delegates to run_agent_streamed() with a custom flow supervisor to get
    the same rich audit events as regular chat (SUPERVISOR_START, AGENT_GENERATING,
    CREW_START, SUPERVISOR_COMPLETE, etc.) plus Langfuse tracing, prompt logging,
    and document metadata caching.

    Args:
        flow: The CurationFlow to execute
        user_id: Cognito subject ID for Weaviate tenant isolation
        session_id: Session ID for tracing (Langfuse)
        db_user_id: Database user ID for private/project agent visibility checks
        document_id: Optional document for PDF-aware agents
        document_name: Optional name of the document for Langfuse metadata
        user_query: Optional user-provided query/context
        active_groups: Active group IDs for database queries
        flow_run_id: Optional batch/grouping identifier shared across flow executions
        trace_context: Optional existing Langfuse trace identifiers to reuse on retry
        chat_route_mode: Optional server-resolved ordinary-chat route mode
        chat_route_target_id: Optional server-resolved flow identity
        inspection_context: Server-authorized prior refs for preferred-flow inspection
        on_file_queued: Receives download details for interruption recovery before terminal delivery
        on_incomplete_review: Receives saved review scope when the runner exits, including on cancellation.

    Yields:
        dict: Streaming events - FLOW_STARTED, then all regular chat events
              (RUN_STARTED, SUPERVISOR_START, TOOL_START, etc.), then FLOW_FINISHED
    """
    validate_persisted_flow_definition(flow.flow_definition or {})
    logger.info(
        f"[Flow Executor] Starting flow: '{flow.name}', "
        f"user_id={user_id}, session_id={session_id}"
    )
    flow_run_id = flow_run_id or str(uuid4())
    from dataclasses import replace
    from src.lib.observability.cost_context import cost_scope, execution_context, runtime_context_for_boundary
    from src.lib.cost_ledger.runtime_context import runtime_cost_scope

    flow_cost_context = execution_context(
        activity="extraction_flow", document_id=document_id, user_id=user_id,
        workflow_id=str(flow.id), job_id=flow_run_id, run_id=cost_run_id,
    )
    preparation_accounting = runtime_context_for_boundary(
        {**flow_cost_context, "job_id": None}, owner_subject=user_id, session_id=session_id,
    )
    if preparation_accounting is not None:
        preparation_accounting = replace(preparation_accounting, flow_run_id=flow_run_id)
    set_current_session_id(session_id)
    set_current_user_id(str(user_id))

    normalized_document_id = str(document_id or "").strip() or None
    if inspection_context is not None and not (
        chat_route_mode == "flow"
        and chat_route_target_id == str(flow.id)
        and inspection_context.flow_id == str(flow.id)
        and inspection_context.document_id == normalized_document_id
        and inspection_context.result_refs
    ):
        inspection_context = None

    # Pre-fetch document context BEFORE creating supervisor (optimization)
    # This matches how chat pre-fetches and passes through to avoid redundant Weaviate queries
    # The DocumentContext cache ensures we only hit Weaviate once even if called multiple times
    doc_context = None
    if document_id and user_id:
        with cost_scope(flow_cost_context), runtime_cost_scope(preparation_accounting):
            doc_context = await DocumentContext.fetch(document_id, user_id, document_name)
        logger.info(
            "[Flow Executor] Pre-fetched document context: %s sections",
            doc_context.section_count(),
        )

    # Create flow supervisor with restricted tools
    # Pass pre-fetched doc_context to avoid redundant fetches in get_all_agent_tools
    clear_pending_configs()
    supervisor = create_flow_supervisor(
        flow=flow,
        document_id=document_id,
        user_id=user_id,
        session_id=session_id,
        flow_run_id=flow_run_id,
        user_query=user_query,
        db_user_id=db_user_id,
        document_name=document_name,
        active_groups=active_groups,
        doc_context=doc_context,
        inspection_context=inspection_context,
        model_id_override=model_id_override,
        model_provider_override=model_provider_override,
        benchmark_routes=benchmark_routes,
    )

    # Build flow prompt
    prompt = build_flow_prompt(flow, document_id, user_query)

    # Count the steps that actually run, matching FLOW_STEP_STARTED positions:
    # task input and attached validators are not steps of their own.
    total_steps = len(_get_ordered_executable_nodes(flow))

    # Emit flow-specific FLOW_STARTED (before delegating)
    # This adds flow metadata that run_agent_streamed doesn't know about
    yield {
        "type": "FLOW_STARTED",
        "timestamp": _now_iso(),
        "data": {
            "execution_mode": "flow",
            "flow_id": str(flow.id),
            "flow_name": flow.name,
            "total_steps": total_steps,
            "flow_run_id": flow_run_id,
        }
    }

    # Configured executable steps are required. Never turn an invalid flow into
    # a smaller one and let its formatter run without the missing source work.
    unavailable_steps = list(getattr(supervisor, "_flow_unavailable_steps", []) or [])
    if unavailable_steps:
        # Only stable reason codes leave the executor: raw reasons can embed
        # curator-written names or private configuration from exceptions.
        step_reason_codes = [
            {"step": step.get("step"), "reason_code": flow_step_unavailable_reason_code(step)}
            for step in unavailable_steps
        ]
        message = build_flow_step_unavailable_message(unavailable_steps)
        provider_disabled = any(
            item["reason_code"] == "provider_disabled" for item in step_reason_codes
        )
        yield {
            "type": "FLOW_ERROR",
            "timestamp": _now_iso(),
            "details": {
                "reason": "provider_disabled" if provider_disabled else "flow_step_unavailable",
                "message": message,
                "unavailable_steps": [
                    {
                        **{key: step.get(key) for key in ("step", "agent_id", "agent_name")},
                        "reason_code": codes["reason_code"],
                    }
                    for step, codes in zip(unavailable_steps, step_reason_codes)
                ],
            },
        }
        yield {
            "type": "FLOW_FINISHED",
            "timestamp": _now_iso(),
            "data": {
                "flow_id": str(flow.id), "flow_name": flow.name,
                "flow_run_id": flow_run_id, "document_id": document_id,
                "origin_session_id": session_id, "status": "failed",
                "output_status": "none", "output_count": 0, "outputs": [],
                "output_branches": [], "failure_reason": message,
                "total_evidence_records": 0, "step_evidence_counts": {},
                "adapter_keys": [], "extraction_handoff_audits": [],
                "extraction_result_refs": [], "extraction_result_ids": [],
                "review_session_ids": [],
                "unavailable_step_reason_codes": step_reason_codes,
            },
        }
        return

    # Delegate to run_agent_streamed with flow supervisor
    # This gives us: Langfuse tracing, prompt logging, document metadata,
    # rich events (SUPERVISOR_START, AGENT_GENERATING, CREW_START, etc.)
    # Pass pre-fetched doc_context to avoid redundant Weaviate queries
    from src.lib.openai_agents.runner import run_agent_streamed

    supervisor.cost_execution_context = flow_cost_context

    flow_status = "completed"
    failure_reason: Optional[str] = None
    budget_exceeded_error: Optional[PaperRunBudgetExceededError] = None
    trace_id: Optional[str] = None
    extraction_persisted = False
    pending_output_events: list[dict[str, Any]] = []
    pending_run_finished_event: Optional[dict[str, Any]] = None
    flow_execution_state = supervisor._flow_execution_state
    flow_execution_state["review_parent_scope_id"] = review_parent_scope_id
    completed_steps = flow_execution_state["completed_steps"]
    evidence_registry = flow_execution_state["evidence_registry"]
    consumed_tool_completions: set[str] = {
        str(step.get("tool_name") or "").strip()
        for step in completed_steps
        if str(step.get("tool_name") or "").strip()
    }
    attempted_flow_tool_names: set[str] = set()

    def terminal_source_data() -> dict[str, Any]:
        refs = list(flow_execution_state.get("persisted_extraction_results") or [])
        return {
            "flow_id": str(flow.id),
            "flow_name": flow.name,
            "flow_run_id": flow_run_id,
            "document_id": document_id,
            "origin_session_id": session_id,
            "total_evidence_records": len(evidence_registry.records()),
            "extraction_result_refs": refs,
            "extraction_result_ids": [
                ref["extraction_result_id"]
                for ref in refs
                if isinstance(ref, Mapping) and ref.get("extraction_result_id")
            ],
        }

    def _missing_consumed_tool_completions() -> list[str]:
        return [
            tool_name
            for tool_name in flow_execution_state.get("ordered_tool_names") or []
            if tool_name not in consumed_tool_completions
        ]

    flow_projection = project_executable_flow_graph(flow.flow_definition or {})
    flow_nodes_by_id = {
        str(node.get("id")): node
        for node in (flow.flow_definition.get("nodes") or [])
        if node.get("id")
    }
    expected_output_attachments = [
        {
            **attachment.to_dict(),
            "agent_id": str(
                (
                    flow_nodes_by_id.get(attachment.output_node_id, {}).get("data")
                    or {}
                ).get("agent_id")
                or ""
            ),
            "formatter_label": str(
                (
                    flow_nodes_by_id.get(attachment.output_node_id, {}).get("data")
                    or {}
                ).get("agent_display_name")
                or (
                    flow_nodes_by_id.get(attachment.output_node_id, {}).get("data")
                    or {}
                ).get("agent_id")
                or attachment.output_node_id
            ),
            "source_node_ids": list(attachment.source_node_ids),
            "source_labels": [
                str(
                    (
                        flow_nodes_by_id.get(source_node_id, {}).get("data") or {}
                    ).get("agent_display_name")
                    or (
                        flow_nodes_by_id.get(source_node_id, {}).get("data") or {}
                    ).get("agent_id")
                    or source_node_id
                )
                for source_node_id in attachment.source_node_ids
            ],
        }
        for attachment in flow_projection.output_attachments
    ]
    for attachment in expected_output_attachments:
        attachment["source_label"] = (
            attachment["source_labels"][0] if attachment["source_labels"] else ""
        )
    output_source_by_node_id = {
        attachment["output_node_id"]: tuple(attachment["source_node_ids"])
        for attachment in expected_output_attachments
    }
    output_attachment_by_node_id = {
        attachment["output_node_id"]: attachment
        for attachment in expected_output_attachments
    }
    output_attachment_source_node_ids = {
        source_node_id
        for attachment in expected_output_attachments
        for source_node_id in attachment["source_node_ids"]
    }

    def _queue_output_event(output_event: dict[str, Any]) -> None:
        details = output_event.get("details") or {}
        event_type = str(output_event.get("type") or "")
        identity = (
            event_type,
            str(details.get("formatter_node_id") or ""),
            str(details.get("file_id") or details.get("output") or ""),
        )
        for existing in pending_output_events:
            existing_details = existing.get("details") or {}
            existing_identity = (
                str(existing.get("type") or ""),
                str(existing_details.get("formatter_node_id") or ""),
                str(
                    existing_details.get("file_id")
                    or existing_details.get("output")
                    or ""
                ),
            )
            if identity == existing_identity:
                return
        pending_output_events.append(output_event)
        if event_type == "FILE_READY" and on_file_queued is not None:
            on_file_queued(details)

    runner_stream = run_agent_streamed(
        context_messages=[{"role": "user", "content": prompt}],
        user_id=str(user_id),
        session_id=session_id,
        document_id=document_id,
        document_name=document_name,
        active_groups=active_groups,
        agent=supervisor,  # Pass the flow supervisor
        doc_context=doc_context,  # Pass pre-fetched context (optimization)
        trace_context=trace_context,
        chat_route_mode=chat_route_mode,
        chat_route_target_id=chat_route_target_id,
        sentry_workflow="execute_flow",
        sentry_span_data={
            "ai_curation.flow.id": str(flow.id),
            "ai_curation.flow.name": flow.name,
            "ai_curation.flow.run_id": flow_run_id,
            "ai_curation.flow.total_steps": total_steps,
        },
        propagate_runtime_exceptions=True,
    )
    try:
        while True:
            try:
                event = await anext(runner_stream)
            except StopAsyncIteration:
                break
            except BenchmarkInvocationBudgetExceeded:
                raise
            except PaperRunBudgetExceededError as exc:
                budget_exceeded_error = exc
                flow_status = "failed"
                failure_reason = exc.curator_message
                break
            except asyncio.CancelledError as exc:
                budget_exc = paper_run_budget_error(exc)
                if budget_exc is None:
                    raise
                budget_exceeded_error = budget_exc
                flow_status = "failed"
                failure_reason = budget_exc.curator_message
                break
            except Exception as exc:
                budget_exc = paper_run_budget_error(exc)
                if budget_exc is not None:
                    budget_exceeded_error = budget_exc
                    flow_status = "failed"
                    failure_reason = budget_exc.curator_message
                    break
                from src.lib.validation_review.stops import review_stop, has_review_terminal, stop_reason
                stopped = review_stop(exc)
                pending_review = flow_execution_state.get("pending_review")
                if stopped is not None and has_review_terminal(stopped, pending_review):
                    from src.lib.validation_review.flow_outcome import status_for_reason
                    reason = stop_reason(stopped)
                    flow_status = status_for_reason(reason)
                    failure_reason = reason
                    break
                raise_if_document_read_failed(exc)
                raise_if_provider_budget_exhausted()
                terminal_output_ready = bool(pending_output_events) and not (
                    _missing_consumed_tool_completions()
                )
                if not terminal_output_ready:
                    raise
                has_canonical_chat = (
                    any(e.get("type") == "CHAT_OUTPUT_READY" for e in pending_output_events)
                    or _has_canonical_chat_text(flow_execution_state)
                )
                needs_closing_answer = (
                    bool(flow_execution_state.get("user_query_requires_answer"))
                    and not has_canonical_chat
                    and pending_run_finished_event is None
                )
                if needs_closing_answer:
                    from src.lib.openai_agents.curator_errors import classify_failure

                    classified = classify_failure(exc)
                    report_runtime_exception(
                        sanitized_runtime_error("Closing supervisor answer failed after file output"),
                        component="flow_executor",
                        operation="closing_supervisor_answer_failed",
                        tags={
                            "flow_failure_type": type(exc).__name__,
                            "failure_category": classified.category,
                            "provider": classified.provider,
                        },
                        context={
                            "document_id": document_id,
                            "session_id": session_id,
                            "trace_id": trace_id,
                            "flow_run_id": flow_run_id,
                            "flow_id": str(flow.id),
                            "error_type": type(exc).__name__,
                            "failure_category": classified.category,
                        },
                    )
                    logger.warning(
                        "[Flow Executor] Closing supervisor answer failed after file output "
                        "for flow '%s' (error_type=%s failure_category=%s)",
                        flow.name,
                        type(exc).__name__,
                        classified.category,
                        extra={"sentry_skip_event": True},
                    )
                    flow_status = "failed"
                    failure_reason = classified.message
                    yield {
                        "type": "FLOW_ERROR",
                        "timestamp": _now_iso(),
                        "details": {
                            "reason": "closing_answer_failed",
                            "error_type": type(exc).__name__,
                            "failure_category": classified.category,
                            "provider": classified.provider,
                            "message": classified.message,
                        },
                    }
                    break
                report_runtime_exception(
                    exc,
                    component="flow_executor",
                    operation="post_terminal_runner_drain_failed",
                    context={
                        "document_id": document_id,
                        "session_id": session_id,
                        "trace_id": trace_id,
                        "flow_run_id": flow_run_id,
                        "flow_id": str(flow.id),
                    },
                )
                logger.warning(
                    "[Flow Executor] Runner drain failed after terminal output "
                    "for flow '%s'",
                    flow.name,
                    exc_info=True,
                )
                break
            event_type = event.get("type")
            event_data = event.get("data", {}) or {}

            if event_type == "TOOL_START":
                started_tool_name = str(
                    (event.get("details") or {}).get("toolName") or ""
                ).strip()
                if started_tool_name in flow_execution_state.get("ordered_tool_names", []):
                    attempted_flow_tool_names.add(started_tool_name)

            if event_type == INTERNAL_EXTRACTION_RESULT_EVENT_TYPE:
                continue

            if event_type == "RUN_STARTED" and "trace_id" in event_data:
                trace_id = event_data.get("trace_id")

            if event_type in {"FILE_READY", "CHAT_OUTPUT_READY"}:
                output_event = dict(event)
                output_details = dict(output_event.get("details") or {})
                if event_type == "CHAT_OUTPUT_READY" and not output_details.get(
                    "formatter_node_id"
                ):
                    chat_step = next(
                        (
                            step
                            for step in reversed(completed_steps)
                            if str(step.get("agent_id") or "")
                            in {"chat_output", "chat_output_formatter"}
                        ),
                        None,
                    )
                    if chat_step is not None:
                        formatter_node_id = str(chat_step.get("node_id") or "")
                        output_details["formatter_node_id"] = formatter_node_id or None
                        attachment = output_attachment_by_node_id.get(formatter_node_id, {})
                        source_node_ids = list(
                            output_source_by_node_id.get(formatter_node_id, ())
                        )
                        output_details["source_node_id"] = (
                            source_node_ids[0] if source_node_ids else None
                        )
                        output_details["source_node_ids"] = source_node_ids
                        output_details["formatter_label"] = attachment.get("formatter_label")
                        output_details["source_label"] = attachment.get("source_label")
                        output_details["source_labels"] = attachment.get("source_labels", [])
                        output_event["details"] = output_details
                _queue_output_event(output_event)
                missing_steps = _missing_consumed_tool_completions()
                if missing_steps:
                    logger.info(
                        "[Flow Executor] Deferring terminal %s for flow '%s' until all "
                        "required steps complete; missing=%s",
                        event_type,
                        flow.name,
                        missing_steps,
                    )
                    continue
                logger.info(
                    "[Flow Executor] Buffering terminal %s for flow '%s' until "
                    "post-loop validation and persistence complete",
                    event_type,
                    flow.name,
                )
                continue

            flow_step_evidence_event: Optional[dict[str, Any]] = None
            if event_type == "TOOL_COMPLETE":
                details = event.get("details", {}) or {}
                tool_name = str(details.get("toolName") or "").strip()
                completed_step = _find_completed_step_by_tool_name(completed_steps, tool_name)
                if completed_step is not None:
                    consumed_tool_completions.add(tool_name)
                    step_evidence_records = list(completed_step.get("evidence_records") or [])
                    step_evidence_preview = _build_step_evidence_preview(step_evidence_records)
                    flow_step_evidence_event = {
                        "type": "FLOW_STEP_EVIDENCE",
                        "timestamp": _now_iso(),
                        "data": {
                            "flow_id": str(flow.id),
                            "flow_name": flow.name,
                            "flow_run_id": flow_run_id,
                            "step": completed_step.get("step"),
                            "tool_name": completed_step.get("tool_name"),
                            "agent_id": completed_step.get("agent_id"),
                            "agent_name": completed_step.get("agent_name"),
                            "evidence_records": step_evidence_preview,
                            "evidence_preview": step_evidence_preview,
                            "evidence_count": int(completed_step.get("evidence_count") or 0),
                            "total_evidence_records": len(evidence_registry.records()),
                        },
                    }
                    projected_chat_output = completed_step.get("projected_chat_output")
                    if isinstance(projected_chat_output, str):
                        formatter_node_id = str(completed_step.get("node_id") or "")
                        _queue_output_event(
                            {
                                "type": "CHAT_OUTPUT_READY",
                                "timestamp": _now_iso(),
                                "details": {
                                    "output": projected_chat_output,
                                    "output_preview": _truncate_tool_output(projected_chat_output),
                                    "output_length": len(projected_chat_output),
                                    "set_aside": completed_step.get("projected_chat_set_aside"),
                                    "formatter_node_id": formatter_node_id or None,
                                    "source_node_id": (
                                        output_source_by_node_id.get(formatter_node_id, (None,))[0]
                                    ),
                                    "source_node_ids": list(
                                        output_source_by_node_id.get(formatter_node_id, ())
                                    ),
                                    "formatter_label": output_attachment_by_node_id.get(
                                        formatter_node_id, {}
                                    ).get("formatter_label"),
                                    "source_label": output_attachment_by_node_id.get(
                                        formatter_node_id, {}
                                    ).get("source_label"),
                                    "source_labels": output_attachment_by_node_id.get(
                                        formatter_node_id, {}
                                    ).get("source_labels", []),
                                },
                            }
                        )
                terminal_output_ready = bool(pending_output_events) and not (
                    _missing_consumed_tool_completions()
                )
                if terminal_output_ready:
                    yield event
                    if flow_step_evidence_event is not None:
                        yield flow_step_evidence_event
                    flow_step_evidence_event = None
                    continue
            if event_type == "SPECIALIST_ERROR":
                yield event
                details = event.get("details", {}) or {}
                # Non-fatal specialist errors must NOT fail the whole flow. The
                # domain-envelope validator dispatch marks recoverable errors as
                # ``fatal: False`` / ``severity: "warning"`` (streaming_tools): the
                # extraction already persisted and the validator error was recorded as
                # an OPEN ``validator_error`` finding for the curator to review. Surface
                # the event (already yielded above) and keep going so the flow still
                # produces its output instead of discarding a good extraction because a
                # lookup-heavy validator could not finish.
                if details.get("fatal") is False or details.get("severity") == "warning":
                    continue
                failure_reason = (
                    details.get("error")
                    or details.get("message")
                    or "A specialist step failed."
                )
                flow_status = "failed"
                logger.error(
                    "[Flow Executor] Specialist error in flow '%s': %s",
                    flow.name,
                    failure_reason,
                    extra={"sentry_skip_event": True},
                )
                yield {
                    "type": "FLOW_ERROR",
                    "timestamp": _now_iso(),
                    "details": {
                        "reason": "specialist_step_failed",
                        "failure_category": details.get("failure_category"),
                        "provider": details.get("provider"),
                        "error_type": details.get("error_type"),
                        "message": (
                            f"Flow '{flow.name}' stopped because a specialist step failed. "
                            f"{failure_reason}"
                        ),
                    },
                }
                break
            if event_type == "RUN_ERROR":
                yield event
                failure_reason = (
                    event_data.get("message")
                    or event_data.get("error")
                    or "Flow execution failed."
                )
                flow_status = "failed"
                logger.error(
                    "[Flow Executor] Run error in flow '%s': %s",
                    flow.name,
                    failure_reason,
                    extra={"sentry_skip_event": True},
                )
                yield {
                    "type": "FLOW_ERROR",
                    "timestamp": _now_iso(),
                    "details": {
                        "reason": "run_error",
                        "message": (
                            f"Flow '{flow.name}' failed during execution. {failure_reason}"
                        ),
                    },
                }
                break
            if event_type == "RUN_FINISHED":
                raise_if_provider_budget_exhausted()
                if not is_benchmark_provider_budget_active():
                    active_budget = current_paper_run_budget()
                    if active_budget is not None and active_budget.exceeded_error is not None:
                        budget_exceeded_error = active_budget.exceeded_error
                        flow_status = "failed"
                        failure_reason = budget_exceeded_error.curator_message
                        break
                pending_run_finished_event = dict(event)
                missing_steps = _missing_consumed_tool_completions()
                if missing_steps:
                    logger.info(
                        "[Flow Executor] Deferring terminal %s for flow '%s' until all "
                        "required steps complete; missing=%s",
                        event_type,
                        flow.name,
                        missing_steps,
                    )
                    continue
                logger.info(
                    "[Flow Executor] Buffering terminal %s for flow '%s' until "
                    "post-loop validation and persistence complete",
                    event_type,
                    flow.name,
                )
                break
            if pending_output_events and not _missing_consumed_tool_completions():
                # The business output is ready, but the runner must continue consuming
                # internally until RUN_FINISHED so the SDK and provider can tear down in
                # lifecycle order. Do not expose the supervisor's trailing drain events.
                continue
            yield event
            if flow_step_evidence_event is not None:
                yield flow_step_evidence_event

    finally:
        # External cancellation or an early client disconnect can close this
        # generator while it is suspended at a yielded event. Always close the
        # nested runner so its provider teardown cannot be bypassed.
        try:
            await runner_stream.aclose()
        except (PaperRunBudgetExceededError, asyncio.CancelledError) as close_exc:
            close_budget_exc = paper_run_budget_error(close_exc)
            if close_budget_exc is None:
                raise
            if budget_exceeded_error is None:
                budget_exceeded_error = close_budget_exc
            flow_status = "failed"
            failure_reason = budget_exceeded_error.curator_message
        finally:
            # A review persists its first pass before its tool can complete.
            # Keep the source scope even when Stop closes the generator or
            # the provider fails during teardown.
            pending_review = flow_execution_state.get("pending_review")
            record = pending_review.record if pending_review is not None else None
            incomplete_review = {}
            if record is not None or flow_status in REVIEW_STOP_STATUSES:
                if record is not None:
                    _merge_persisted_flow_extraction_results(flow_execution_state, [record])
                refs = flow_execution_state.get("persisted_extraction_results", [])
                incomplete_review = {
                    "adapter_keys": _unique_non_empty_scope_values([ref["adapter_key"] for ref in refs]),
                    "review_details": {
                        "step_id": pending_review.step_id if pending_review is not None else None,
                        "result_ref": f"extraction-result:{record.extraction_result_id}" if record is not None else None,
                        "episode_id": pending_review.reference(record)["episode_id"] if record is not None else None,
                    },
                }
                if record is not None and on_incomplete_review is not None:
                    on_incomplete_review({**terminal_source_data(), **incomplete_review})

    if budget_exceeded_error is None and not is_benchmark_provider_budget_active():
        active_budget = current_paper_run_budget()
        if active_budget is not None:
            try:
                active_budget.check_wall_clock()
            except PaperRunBudgetExceededError as exc:
                budget_exceeded_error = exc
    if budget_exceeded_error is not None:
        report_paper_run_budget_exceeded(
            budget_exceeded_error,
            budget=current_paper_run_budget(),
        )
        # Preserve already-saved FILE_READY outputs and committed curation handoff
        # sessions from earlier completed steps while explicitly marking the flow FAILED.
        preserved_file_events = [
            output_event
            for output_event in pending_output_events
            if output_event.get("type") == "FILE_READY"
        ]
        for output_event in preserved_file_events:
            yield output_event
        preserved_outputs = [
            {
                "type": output_event.get("type"),
                **dict(output_event.get("details") or {}),
            }
            for output_event in preserved_file_events
        ]
        preserved_by_formatter = {
            str((output_event.get("details") or {}).get("formatter_node_id") or ""): output_event
            for output_event in preserved_file_events
            if str((output_event.get("details") or {}).get("formatter_node_id") or "")
        }
        preserved_output_branches = [
            (
                {
                    **attachment,
                    "status": "completed",
                    "output": {
                        "type": preserved_by_formatter[attachment["output_node_id"]].get("type"),
                        **dict(preserved_by_formatter[attachment["output_node_id"]].get("details") or {}),
                    },
                }
                if attachment["output_node_id"] in preserved_by_formatter
                else {
                    **attachment,
                    "status": "missing",
                    "output": None,
                }
            )
            for attachment in expected_output_attachments
        ]
        curation_handoff_state = flow_execution_state.get("curation_handoff")
        preserved_review_session_ids = list(
            (curation_handoff_state or {}).get("review_session_ids") or []
        ) if isinstance(curation_handoff_state, Mapping) else []
        if preserved_review_session_ids:
            yield {
                "type": CURATION_HANDOFF_READY_EVENT,
                "timestamp": _now_iso(),
                "details": {
                    "review_session_ids": preserved_review_session_ids,
                    "adapter_keys": list(
                        (curation_handoff_state or {}).get("adapter_keys") or []
                    ),
                    "document_id": document_id,
                },
            }
        yield {
            "type": "FLOW_ERROR",
            "timestamp": _now_iso(),
            "details": {
                "reason": "paper_run_budget_exceeded",
                "failure_category": "paper_run_budget_exceeded",
                "error_type": "PaperRunBudgetExceededError",
                "limit_type": budget_exceeded_error.limit_type,
                "limit": budget_exceeded_error.limit,
                "observed": round(budget_exceeded_error.observed, 6),
                "message": budget_exceeded_error.curator_message,
            },
        }
        yield {
            "type": "FLOW_FINISHED",
            "timestamp": _now_iso(),
            "data": {
                **terminal_source_data(),
                **incomplete_review,
                "status": "failed",
                "output_status": "partial" if preserved_outputs else "none",
                "output_count": len(preserved_outputs),
                "outputs": preserved_outputs,
                "output_branches": preserved_output_branches,
                "review_session_ids": preserved_review_session_ids,
                "failure_reason": budget_exceeded_error.curator_message,
                "error_type": "PaperRunBudgetExceededError",
                "budget_limit_type": budget_exceeded_error.limit_type,
            },
        }
        return

    if flow_status in REVIEW_STOP_STATUSES:
        yield {
            "type": "FLOW_FINISHED",
            "timestamp": _now_iso(),
            "data": {
                **terminal_source_data(),
                **incomplete_review,
                "status": flow_status,
                "output_status": "none",
                "review_reason": failure_reason,
            },
        }
        return
    raise_if_provider_budget_exhausted()
    inspected_result_refs = sorted(
        str(result_ref)
        for result_ref in flow_execution_state.get("inspected_result_refs") or set()
    )
    pending_run_finished_data = (
        pending_run_finished_event.get("data") or {}
        if pending_run_finished_event is not None
        else {}
    )
    inspection_response = str(pending_run_finished_data.get("response") or "")
    inspection_only_completed = bool(
        flow_status == "completed"
        and inspected_result_refs
        and not completed_steps
        and not attempted_flow_tool_names
        and not pending_output_events
        and pending_run_finished_event is not None
        and inspection_response.strip()
    )
    if inspection_only_completed:
        output_event = {
            "type": "CHAT_OUTPUT_READY",
            "timestamp": _now_iso(),
            "details": {
                "output": inspection_response,
                "output_preview": _truncate_tool_output(inspection_response),
                "output_length": len(inspection_response),
                "flow_run_id": flow_run_id,
                "document_id": document_id,
                "inspection_only": True,
                "inspected_result_refs": inspected_result_refs,
            },
        }
        yield output_event
        yield {
            "type": "FLOW_FINISHED",
            "timestamp": _now_iso(),
            "data": {
                "flow_id": str(flow.id),
                "flow_name": flow.name,
                "flow_run_id": flow_run_id,
                "document_id": document_id,
                "origin_session_id": session_id,
                "status": "completed",
                "completion_mode": "inspection_only",
                "output_status": "complete",
                "output_count": 1,
                "outputs": [
                    {"type": output_event["type"], **dict(output_event["details"])}
                ],
                "output_branches": [],
                "failure_reason": None,
                "total_evidence_records": 0,
                "step_evidence_counts": {},
                "adapter_keys": [],
                "extraction_handoff_audits": [],
                "extraction_result_refs": [],
                "extraction_result_ids": [],
                "review_session_ids": [],
                "inspected_result_refs": inspected_result_refs,
            },
        }
        logger.info(
            "[Flow Executor] Preferred flow inspection-only follow-up completed: '%s'",
            flow.name,
        )
        return

    if flow_status != "failed":
        missing_steps = _missing_required_flow_steps(flow_execution_state)
        if missing_steps:
            failure_reason, flow_error_event = _flow_incomplete_error_event(
                flow_name=flow.name,
                missing_steps=missing_steps,
            )
            flow_status = "failed"
            yield flow_error_event

    output_prerequisites_valid = extraction_persisted
    if not extraction_persisted and (
        flow_status != "failed" or bool(pending_output_events)
    ):
        handoff_failures = _flow_expected_extraction_handoff_failures(completed_steps)
        if handoff_failures:
            handoff_failure_reason, flow_error_event = (
                _flow_expected_extraction_output_error_event(
                    flow_name=flow.name,
                    failures=handoff_failures,
                    completed_steps=completed_steps,
                )
            )
            flow_status = "failed"
            failure_reason = handoff_failure_reason
            yield flow_error_event
        else:
            extraction_candidates = _collect_completed_step_candidates(completed_steps)
            extraction_output_required = (
                _flow_extraction_output_expected(completed_steps)
                or bool(extraction_candidates)
            )
            persisted, persistence_failure_reason, flow_error_event, persisted_records = (
                _persist_flow_extraction_candidates_or_build_error(
                    flow_name=flow.name,
                    candidates=extraction_candidates,
                    document_id=document_id,
                    user_id=str(user_id),
                    session_id=session_id,
                    trace_id=trace_id,
                    flow_run_id=flow_run_id,
                    extraction_output_required=extraction_output_required,
                )
            )
            if not persisted:
                _apply_persisted_result_counts_to_handoff_audits(
                    completed_steps,
                    persisted_records,
                    persistence_status="failed",
                    persistence_error_reason=persistence_failure_reason,
                )
                flow_status = "failed"
                failure_reason = persistence_failure_reason
                if flow_error_event is not None:
                    flow_error_event = _attach_extraction_handoff_audits_to_flow_error(
                        flow_error_event,
                        completed_steps,
                    )
                    yield flow_error_event
            else:
                extraction_persisted = True
                output_prerequisites_valid = True
                _apply_persisted_result_counts_to_handoff_audits(
                    completed_steps,
                    persisted_records,
                    persistence_status="success",
                )
                _merge_persisted_flow_extraction_results(
                    flow_execution_state,
                    persisted_records,
                )

    completed_steps_by_node_id = {
        str(step.get("node_id") or ""): step
        for step in completed_steps
        if str(step.get("node_id") or "")
    }
    independent_terminal_text_events: list[dict[str, Any]] = []
    empty_steps = {
        str(step.get("node_id") or ""): step
        for step in completed_steps
        if (step.get("extraction_handoff_audit") or {}).get("finalizedEmptyExtraction")
        is True
    }
    if flow_status == "completed" and output_prerequisites_valid:
        if empty_steps and not expected_output_attachments and not pending_output_events:
            # Preserve the normal supervisor summary alongside the explicit
            # empty outcome; typed output would otherwise suppress this fallback.
            response = str(
                ((pending_run_finished_event or {}).get("data") or {}).get("response")
                or (pending_run_finished_event or {}).get("response")
                or ""
            ).strip()
            if response:
                independent_terminal_text_events.append({
                    "type": "CHAT_OUTPUT_READY",
                    "timestamp": _now_iso(),
                    "details": {"output": response},
                })
        for step in empty_steps.values():
            output = (
                f"{step.get('agent_name') or 'Extraction'}: extraction finalized with no results "
                "(zero objects). The empty outcome was saved; no annotation was accepted "
                "or written back. This does not establish that the source contains no relevant findings."
            )
            independent_terminal_text_events.append(
                {
                    "type": "CHAT_OUTPUT_READY",
                    "timestamp": _now_iso(),
                    "details": {
                        "output": output,
                        "extraction_outcome": "no_results",
                        "step": step.get("step"),
                    },
                }
            )
        # An empty-only formatter branch has no rows to format. Represent its
        # successful outcome as text, never as an invented file or CSV row.
        for attachment in expected_output_attachments:
            node_id = attachment["output_node_id"]
            sources = attachment["source_node_ids"]
            if (
                sources
                and all(source_id in empty_steps for source_id in sources)
                and node_id in completed_steps_by_node_id
                and not any(
                    (event.get("details") or {}).get("formatter_node_id") == node_id
                    for event in pending_output_events
                )
            ):
                pending_output_events.append(
                    {
                        "type": "CHAT_OUTPUT_READY",
                        "timestamp": _now_iso(),
                        "details": {
                            "output": (
                                "No results to format: all source extractions finalized "
                                "with zero objects. No file was created."
                            ),
                            "formatter_node_id": node_id,
                            "source_node_ids": sources,
                            "extraction_outcome": "no_results",
                        },
                    }
                )
    if (
        flow_status == "completed"
        and output_prerequisites_valid
        and expected_output_attachments
    ):
        for terminal_node_id in flow_projection.exit_node_ids:
            completed_step = completed_steps_by_node_id.get(terminal_node_id)
            if (
                completed_step is None
                or terminal_node_id in output_attachment_source_node_ids
                or str(completed_step.get("agent_id") or "")
                == CURATION_HANDOFF_AGENT_ID
            ):
                continue
            output = str(completed_step.get("output") or "").strip()
            if not output:
                continue
            independent_terminal_text_events.append(
                {
                    "type": "CHAT_OUTPUT_READY",
                    "timestamp": _now_iso(),
                    "details": {
                        "output": output,
                        "output_preview": _truncate_tool_output(output),
                        "output_length": len(output),
                        "specialist_node_id": terminal_node_id,
                        "specialist_label": str(
                            completed_step.get("agent_name")
                            or completed_step.get("agent_id")
                            or terminal_node_id
                        ),
                    },
                }
            )

    produced_output_events: list[dict[str, Any]] = []
    if output_prerequisites_valid:
        # The graph's terminal order is the control-path exit followed by typed
        # output attachments. Preserve that order for chat, persistence, and replay.
        produced_output_events = [
            *independent_terminal_text_events,
            *pending_output_events,
        ]
        for output_event in produced_output_events:
            if output_event.get("type") == "CHAT_OUTPUT_READY":
                # Like FILE_READY, a chat output names its run and document, so a
                # text-only output can open the set-aside records view (ALL-1561).
                output_event["details"] = {**dict(output_event.get("details") or {}),
                                           "flow_run_id": flow_run_id, "document_id": document_id}
            yield output_event

    output_attachment_node_ids = set(output_attachment_by_node_id)
    produced_attachment_output_events = [
        output_event
        for output_event in produced_output_events
        if str((output_event.get("details") or {}).get("formatter_node_id") or "")
        in output_attachment_node_ids
    ]
    output_events_by_formatter_node_id = {
        str((output_event.get("details") or {}).get("formatter_node_id") or ""):
        output_event
        for output_event in produced_attachment_output_events
        if str((output_event.get("details") or {}).get("formatter_node_id") or "")
    }
    def _build_output_branch_outcome(attachment: dict[str, Any]) -> dict[str, Any]:
        output_node_id = attachment["output_node_id"]
        output_event = output_events_by_formatter_node_id.get(output_node_id)
        if output_event is not None:
            return {
                **attachment,
                "status": "completed",
                "output": {
                    "type": output_event.get("type"),
                    **dict(output_event.get("details") or {}),
                },
            }

        branch_outcome = {
            **attachment,
            "status": "missing",
            "output": None,
        }
        completed_step = completed_steps_by_node_id.get(output_node_id)
        if output_prerequisites_valid and completed_step is not None:
            branch_failure_reason = _flow_formatter_failure_reason(completed_step)
            if branch_failure_reason:
                branch_outcome["failure_reason"] = branch_failure_reason
            if completed_step.get("formatter_failure_reported"):
                branch_outcome["failure_reported"] = True
        return branch_outcome

    output_branches = [
        _build_output_branch_outcome(attachment)
        for attachment in expected_output_attachments
    ]
    missing_output_branches = [
        branch for branch in output_branches if branch["status"] != "completed"
    ]
    status_output_events = (
        produced_attachment_output_events
        if expected_output_attachments
        else produced_output_events
    )
    if expected_output_attachments and not produced_attachment_output_events:
        output_status = "none"
        if flow_status != "failed":
            flow_status = "failed"
            branch_failure_reasons = [
                str(branch.get("failure_reason") or "").strip()
                for branch in missing_output_branches
                if str(branch.get("failure_reason") or "").strip()
            ]
            failure_reason = (
                f"Formatter could not create an output: {branch_failure_reasons[0]}"
                if branch_failure_reasons
                else (
                    f"Flow '{flow.name}' did not produce an output for any configured "
                    "formatter attachment."
                )
            )
            # A finalization failure already reported through the payload
            # contract must not produce a second terminal-outcome event.
            failure_already_reported = bool(missing_output_branches) and all(
                branch.get("failure_reported") for branch in missing_output_branches
            )
            yield {
                "type": "FLOW_ERROR",
                "timestamp": _now_iso(),
                "details": {
                    "reason": "missing_formatter_outputs",
                    **(
                        {"error_type": FORMATTER_OUTPUT_FAILURE_REPORTED}
                        if failure_already_reported
                        else {}
                    ),
                    "message": failure_reason,
                    "missing_output_node_ids": [
                        branch["output_node_id"] for branch in missing_output_branches
                    ],
                    "output_branches": missing_output_branches,
                },
            }
    elif missing_output_branches or flow_status == "failed":
        output_status = "partial" if status_output_events else "none"
        if missing_output_branches and produced_attachment_output_events:
            yield {
                "type": "DOMAIN_WARNING",
                "timestamp": _now_iso(),
                "details": {
                    "reason": "partial_formatter_outputs",
                    "message": (
                        f"Flow '{flow.name}' produced "
                        f"{len(produced_attachment_output_events)} formatter "
                        "output(s), but one or more formatter branches produced no output."
                    ),
                    "missing_output_node_ids": [
                        branch["output_node_id"] for branch in missing_output_branches
                    ],
                    "output_branches": missing_output_branches,
                },
            }
    else:
        output_status = "complete" if status_output_events else "none"

    late_budget_exc: Optional[PaperRunBudgetExceededError] = None
    if flow_status == "completed" and not is_benchmark_provider_budget_active():
        active_budget = current_paper_run_budget()
        if active_budget is not None:
            try:
                active_budget.check_wall_clock()
            except PaperRunBudgetExceededError as exc:
                late_budget_exc = exc

    # CHAT_OUTPUT_READY owns canonical chat prose when present. Otherwise,
    # yield the supervisor's authored RUN_FINISHED so completed flows (including
    # file-only formatter runs) preserve substantive answers alongside files,
    # without exposing tool-receipt short-circuits or late-budget failures.
    has_chat_output = any(
        output_event.get("type") == "CHAT_OUTPUT_READY"
        for output_event in produced_output_events
    )
    if (
        flow_status == "completed"
        and late_budget_exc is None
        and not has_chat_output
        and not flow_execution_state.get("terminated_on_tool_output")
        and pending_run_finished_event is not None
    ):
        yield pending_run_finished_event

    curation_handoff_state = flow_execution_state.get("curation_handoff")
    if flow_status == "completed" and isinstance(curation_handoff_state, Mapping):
        yield {
            "type": CURATION_HANDOFF_READY_EVENT,
            "timestamp": _now_iso(),
            "details": {
                "review_session_ids": list(
                    curation_handoff_state.get("review_session_ids") or []
                ),
                "adapter_keys": list(curation_handoff_state.get("adapter_keys") or []),
                "document_id": document_id,
            },
        }
        logger.info(
            "[Flow Executor] Curation handoff ready after terminal validation "
            "for flow '%s'",
            flow.name,
        )

    if late_budget_exc is not None:
        report_paper_run_budget_exceeded(
            late_budget_exc,
            budget=current_paper_run_budget(),
        )
        flow_status = "failed"
        failure_reason = late_budget_exc.curator_message
        output_status = "partial" if status_output_events else "none"
        yield {
            "type": "FLOW_ERROR",
            "timestamp": _now_iso(),
            "details": {
                "reason": "paper_run_budget_exceeded",
                "failure_category": "paper_run_budget_exceeded",
                "error_type": "PaperRunBudgetExceededError",
                "limit_type": late_budget_exc.limit_type,
                "limit": late_budget_exc.limit,
                "observed": round(late_budget_exc.observed, 6),
                "message": late_budget_exc.curator_message,
            },
        }

    # Emit flow-specific completion event
    yield {
        "type": "FLOW_FINISHED",
        "timestamp": _now_iso(),
        "data": {
            **terminal_source_data(),
            "status": flow_status,
            "output_status": output_status,
            "output_count": len(produced_output_events),
            "outputs": [
                {
                    "type": output_event.get("type"),
                    **dict(output_event.get("details") or {}),
                }
                for output_event in produced_output_events
            ],
            "output_branches": output_branches,
            "failure_reason": failure_reason,
            **(
                {
                    "error_type": "PaperRunBudgetExceededError",
                    "budget_limit_type": late_budget_exc.limit_type,
                }
                if late_budget_exc is not None
                else {}
            ),
            "step_evidence_counts": _build_step_evidence_counts(completed_steps),
            "adapter_keys": _build_completed_step_adapter_keys(completed_steps),
            "extraction_handoff_audits": _build_flow_extraction_handoff_audits(
                completed_steps
            ),
            "review_session_ids": list(
                (flow_execution_state.get("curation_handoff") or {}).get(
                    "review_session_ids"
                )
                or []
            ),
            "set_aside": _build_set_aside_summary(completed_steps, produced_output_events),
            **(incomplete_review if flow_status == "failed" else {}),
        }
    }

    if flow_status == "failed":
        logger.warning(
            "[Flow Executor] Flow failed: '%s' (reason=%s)",
            flow.name,
            failure_reason,
        )
    else:
        logger.info("[Flow Executor] Flow completed: '%s'", flow.name)
