"""
Prompt Catalog Service.

Retrieves agent prompts from the database for display in the Prompt Explorer.
Prompts are loaded at startup via the prompt cache and organized by category.

The catalog is organized by category (Routing, Extraction, Validation)
and includes both base prompts and group-specific rules.

**Database-backed**: All prompts now come from the prompt_templates table
via src.lib.prompts.cache. File parsing has been removed.

**Agent Registry**: Also provides metadata for flow execution and UI views.
Runtime instantiation resolves directly from unified DB-backed agent records.
"""

import asyncio
import errno
import importlib
import inspect
import json
import logging
import sys
from pathlib import Path
from functools import lru_cache
from threading import Lock
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence
from datetime import datetime
from dataclasses import dataclass, replace
from uuid import uuid4

from agents import Agent
from agents.tool_context import ToolContext
from agr_ai_curation_runtime.document_errors import DocumentReadError
from src.lib.config.agent_loader import (
    canonical_system_agent_key,
    get_agent_definition,
    get_agent_by_folder,
)
from src.lib.file_outputs import FileValidationError, sanitize_output_descriptor
from src.lib.group_tool_policy import resolve_group_tool_policy
from src.lib.database.curation_resolver import get_curation_resolver
from src.lib.observability.tool_results import (
    PARTIAL_LOOKUP_FAILURE,
    ToolFailureState,
    has_partial_lookup_failure,
    lookup_configuration_failure,
    result_mapping,
)
from src.lib.prompts.assembly import (
    PromptLayer,
    PromptLayerBundle,
    append_static_layers_to_bundle,
    build_agent_prompt_layers,
    make_static_runtime_layer,
    prompt_templates_for_bundle,
)
from src.lib.prompts.context import bind_prompt_run, set_pending_prompts
from src.lib.openai_agents.stable_prompts import StablePromptAgent
from src.lib.openai_agents.tool_result_bounds import RESULT_VIEW_ARGUMENTS, bounded_json_result, canonical_json, full_tool_results_are_requested, invalid_cursor, result_view_schema_properties

# Config-driven registry builder (loads metadata from YAML definitions)
from .registry_builder import build_agent_registry

from .models import (
    PromptInfo,
    AgentPrompts,
    PromptCatalog,
    GroupRuleInfo,
    AgentDocumentation,
    AgentCapability,
    DataSourceInfo,
)
from .tool_policy_service import guard_registered_tool, require_registered_tool_policies
from .flow_agent_policy import flow_palette_show_in_palette
from .agent_identity import (
    require_canonical_agent_identity,
)

if TYPE_CHECKING:
    from src.lib.packages.package_runner import PackageToolRunner

logger = logging.getLogger(__name__)
_HOST_RUNTIME_SRC_DIR = Path(__file__).resolve().parents[2]
_HOST_RUNTIME_ROOT_DIR = _HOST_RUNTIME_SRC_DIR.parent
_RECORD_EVIDENCE_RUNTIME_NOTE = (
    "EVIDENCE VERIFICATION RULES:\n"
    "- Read the passage before recording evidence: `read_section`, `read_subsection` and "
    "`read_chunk(chunk_index)` all show it as numbered sentences; select backend-generated "
    "sentence numbers (`span_index`) from what they showed, without reading a passage again.\n"
    "- Call `record_evidence` once for each distinct evidence unit you intend to keep.\n"
    "- Multiple `selections` in one `record_evidence` call produce one evidence record; use separate records for truly disjoint evidence units.\n"
    "- Use multiple evidence records when one evidence unit alone does not fully support the retained item or claim.\n"
    "- Pass the entity label and `selections`; do not write source evidence text yourself.\n"
    "- `record_evidence` resolves numeric chunk/span selections against exact source text and copies the backend-owned slices into `verified_quote`.\n"
    "- To correct the source quote/provenance for an existing active evidence record, call `record_evidence` again with that `evidence_record_id` and current `selections`; the backend updates the same record ID after span validation.\n"
    "- Required PDF source failures stop the operation; do not drop the evidence and continue.\n"
    "- Only persist evidence records that came back `verified`.\n"
    "- Before final output, use `list_recorded_evidence` and `get_recorded_evidence` to review the active-run evidence workspace.\n"
    "- Use `attach_evidence_to_object` with a concrete `field_path` plus object or pending-ref target; new attachments must not be object-level only.\n"
    "- Use `detach_evidence_from_object` and `update_recorded_evidence_metadata` only to correct target or agent-owned metadata.\n"
    "- Use `discard_recorded_evidence` for wrong or weak evidence; discarded evidence is retained for audit but omitted from final output by default.\n"
    "- Source quote, source span IDs, source fragments, chunk IDs, page, and section provenance are backend-owned; never type or edit quote text directly.\n"
)
_INLINE_PACKAGE_TOOL_IDS = frozenset({
    "attach_evidence_to_object",
    "detach_evidence_from_object",
    "discard_recorded_evidence",
    "get_recorded_evidence",
    "list_recorded_evidence",
    "get_agent_contract",
    "record_evidence",
    "read_chunk",
    "search_document",
    "read_section",
    "read_subsection",
    "update_recorded_evidence_metadata",
})
_OUTPUT_FORMATTER_REQUIRED_CONTEXT = (
    "formatter_bundle",
    "formatter_output_format",
    "formatter_agent_id",
)
_OUTPUT_FORMATTER_RUNTIME_TOOL_IDS = (
    "explain_formatter_capabilities",
    "inspect_output_artifacts",
    "inspect_output_rows",
    "inspect_field_values",
    "read_output_value",
    "build_default_projection_plan",
    "validate_output_projection",
    "preview_output_projection",
    "finalize_and_save",
    "finalize_chat_output",
    "formatter_cannot_complete",
)
_OUTPUT_FORMATTER_RUNTIME_TOOL_ID_SET = frozenset(_OUTPUT_FORMATTER_RUNTIME_TOOL_IDS)
_REMOVED_RAW_FILE_SAVE_TOOL_IDS = frozenset(
    {"save_csv_file", "save_tsv_file", "save_json_file"}
)
_OUTPUT_FORMATTER_TOOL_CATALOG: Dict[str, Dict[str, Any]] = {
    "explain_formatter_capabilities": {
        "name": "Explain Formatter Capabilities",
        "description": (
            "Explain the bound CSV/TSV/JSON or chat formatter workflow, available saved "
            "row sources, supported plan operations, and completion rules."
        ),
        "parameters": [],
    },
    "inspect_output_artifacts": {
        "name": "Inspect Output Artifacts",
        "description": (
            "Inspect saved row-source counts, default column refs, source ids/keys, "
            "warnings, and one searchable, bounded page of the field catalog."
        ),
        "parameters": [
            {
                "name": "catalog_query",
                "type": "string",
                "required": False,
                "description": "Optional text matched against field refs and labels.",
            },
            {
                "name": "row_source",
                "type": "string",
                "required": False,
                "description": "Optional row source whose catalog fields to list.",
            },
            {
                "name": "cursor",
                "type": "string",
                "required": False,
                "description": "Cursor returned by a prior catalog page.",
            },
            {
                "name": "limit",
                "type": "integer",
                "required": False,
                "description": "Maximum catalog entries in this page.",
            },
            {
                "name": "example_limit",
                "type": "integer",
                "required": False,
                "description": "Short example previews per catalog field (default 1).",
            },
        ],
    },
    "inspect_output_rows": {
        "name": "Inspect Output Rows",
        "description": (
            "Inspect bounded source-backed rows or selected field refs after "
            "optional projection filters and sorts."
        ),
        "parameters": [
            {
                "name": "row_source",
                "type": "string",
                "required": False,
                "description": "Saved row source to inspect, such as object or section.",
            },
            {
                "name": "field_refs_json",
                "type": "string",
                "required": False,
                "description": "Optional JSON array of source field refs to include.",
            },
            {
                "name": "filters_json",
                "type": "string",
                "required": False,
                "description": "Optional JSON array of projection filter specs.",
            },
            {
                "name": "sort_json",
                "type": "string",
                "required": False,
                "description": "Optional JSON array of projection sort specs.",
            },
            {
                "name": "limit",
                "type": "integer",
                "required": False,
                "description": "Maximum rows to return in this bounded inspection page.",
            },
            {
                "name": "cursor",
                "type": "string",
                "required": False,
                "description": "Cursor returned by a prior row inspection page.",
            },
        ],
    },
    "inspect_field_values": {
        "name": "Inspect Field Values",
        "description": (
            "Inspect distinct saved values and counts for one source field ref "
            "after optional projection filters."
        ),
        "parameters": [
            {
                "name": "row_source",
                "type": "string",
                "required": True,
                "description": "Saved row source that owns the field ref.",
            },
            {
                "name": "field_ref",
                "type": "string",
                "required": True,
                "description": "Source field ref to summarize.",
            },
            {
                "name": "filters_json",
                "type": "string",
                "required": False,
                "description": "Optional JSON array of projection filter specs.",
            },
            {
                "name": "limit",
                "type": "integer",
                "required": False,
                "description": "Maximum distinct values to return.",
            },
            {
                "name": "cursor",
                "type": "string",
                "required": False,
                "description": "Cursor returned by a prior distinct-value page.",
            },
        ],
    },
    "read_output_value": {
        "name": "Read Output Value",
        "description": (
            "Read an exact, bounded slice of one saved value by row reference and "
            "field ref, with the offset of the next slice."
        ),
        "parameters": [
            {
                "name": "row_ref",
                "type": "string",
                "required": True,
                "description": "Runtime row reference such as object#1.",
            },
            {
                "name": "field_ref",
                "type": "string",
                "required": True,
                "description": "Saved field ref to read.",
            },
            {
                "name": "offset",
                "type": "integer",
                "required": False,
                "description": "Character offset to start reading from.",
            },
            {
                "name": "max_chars",
                "type": "integer",
                "required": False,
                "description": "Maximum characters in this slice.",
            },
        ],
    },
    "build_default_projection_plan": {
        "name": "Build Default Projection Plan",
        "description": (
            "Build and validate the default source-backed projection plan for "
            "the bound formatter format."
        ),
        "parameters": [
            {
                "name": "row_source",
                "type": "string",
                "required": False,
                "description": "Optional saved row source to project.",
            },
            {
                "name": "row_strategy",
                "type": "string",
                "required": False,
                "description": "Optional object-row strategy for object exports.",
            },
            {
                "name": "source_ref",
                "type": "string",
                "required": False,
                "description": "Optional source id or source key to restrict rows.",
            },
            {
                "name": "cursor",
                "type": "string",
                "required": False,
                "description": "Column cursor returned for a wide plan.",
            },
        ],
    },
    "validate_output_projection": {
        "name": "Validate Output Projection",
        "description": (
            "Validate a projection plan over saved bundle fields. The output "
            "format is forced to the bound formatter type."
        ),
        "parameters": [
            {
                "name": "report_json",
                "type": "string",
                "required": False,
                "description": "Chat-only report JSON: {sections: [{heading, plan}]}. Exclusive of plan_json; preview section plans separately.",
            },
            {
                "name": "plan_json",
                "type": "string",
                "required": False,
                "description": (
                    "Projection plan JSON using field refs and plan metadata. Empty "
                    "input validates the default or curator-fixed plan."
                ),
            },
            {
                "name": "cursor",
                "type": "string",
                "required": False,
                "description": "Column cursor returned for a wide plan.",
            },
        ],
    },
    "preview_output_projection": {
        "name": "Preview Output Projection",
        "description": (
            "Validate and preview a page of a source-backed projection without "
            "saving or delivering output."
        ),
        "parameters": [
            {
                "name": "plan_json",
                "type": "string",
                "required": False,
                "description": (
                    "Projection plan JSON using field refs and plan metadata. Empty "
                    "input previews the default or curator-fixed plan."
                ),
            },
            {
                "name": "limit",
                "type": "integer",
                "required": False,
                "description": "Maximum preview rows to return.",
            },
            {
                "name": "cursor",
                "type": "string",
                "required": False,
                "description": "Cursor returned by a prior preview page.",
            },
        ],
    },
    "finalize_and_save": {
        "name": "Finalize And Save",
        "description": (
            "Finalize a source-backed projection and save exactly one CSV, TSV, "
            "or JSON file for the bound formatter."
        ),
        "parameters": [
            {
                "name": "plan_json",
                "type": "string",
                "required": False,
                "description": (
                    "Projection plan JSON. Empty input uses the validated default "
                    "projection."
                ),
            },
            {
                "name": "filename_hint",
                "type": "string",
                "required": False,
                "description": "Clean base filename hint without extension or timestamp.",
            },
            {
                "name": "requested_identifier_refs",
                "type": "array",
                "required": False,
                "description": (
                    "Catalog field refs for identifiers the curator explicitly asks to retain. "
                    "Required for guided files, with [] for none. Fixed layouts may omit this argument."
                ),
            },
        ],
    },
    "finalize_chat_output": {
        "name": "Finalize Chat Output",
        "description": (
            "Finalize a source-backed projection over every saved row and deliver the "
            "rendered chat table to the curator exactly once."
        ),
        "parameters": [
            {
                "name": "report_json",
                "type": "string",
                "required": False,
                "description": "Chat-only report JSON: {sections: [{heading, plan}]}. Exclusive of plan_json; preview section plans separately.",
            },
            {
                "name": "plan_json",
                "type": "string",
                "required": False,
                "description": (
                    "Projection plan JSON. Empty input uses the validated default "
                    "projection."
                ),
            },
            {
                "name": "notes",
                "type": "string",
                "required": False,
                "description": "Brief curator-requested caveat shown below the table.",
            },
        ],
    },
    "formatter_cannot_complete": {
        "name": "Formatter Cannot Complete",
        "description": (
            "Return a structured cannot-complete result when the saved bundle "
            "cannot support the requested file."
        ),
        "parameters": [
            {
                "name": "reason",
                "type": "string",
                "required": True,
                "description": "Why the formatter cannot create a reliable file.",
            },
            {
                "name": "missing_data",
                "type": "string",
                "required": False,
                "description": "Specific missing source data or field refs, if known.",
            },
            {
                "name": "suggested_next_step",
                "type": "string",
                "required": False,
                "description": "Concrete next step for the caller.",
            },
        ],
    },
}


def layer_projection(bundle: Optional[PromptLayerBundle]) -> tuple[List[Dict[str, Any]], Optional[str], Dict[str, Any]]:
    """Project an assembled bundle into Agent Studio catalog fields."""

    if bundle is None:
        return [], None, {}
    manifest = bundle.to_manifest()
    return list(manifest.get("layers", [])), bundle.hash, manifest


def _is_thread_exhaustion_error(exc: BaseException) -> bool:
    """Recognize thread-creation failures across Python/runtime variants."""

    if isinstance(exc, OSError) and exc.errno == errno.EAGAIN:
        return True

    message = str(exc).lower()
    return "can't start new thread" in message or "cannot start new thread" in message


def get_prompt_key_for_agent(registry_agent_id: str) -> str:
    """Resolve a registry agent ID to the canonical prompt cache key."""
    if registry_agent_id == "task_input":
        return "task_input"

    by_folder = get_agent_by_folder(registry_agent_id)
    if by_folder:
        canonical_key = canonical_system_agent_key(by_folder)
        if registry_agent_id == canonical_key:
            return canonical_key

    by_agent_id = get_agent_definition(registry_agent_id)
    if by_agent_id:
        return canonical_system_agent_key(by_agent_id)

    entry = AGENT_REGISTRY.get(registry_agent_id)
    if entry:
        supervisor = entry.get("supervisor", {})
        tool_name = supervisor.get("tool_name")
        if isinstance(tool_name, str) and tool_name.startswith("ask_") and tool_name.endswith("_specialist"):
            return tool_name[len("ask_"):-len("_specialist")]

    raise ValueError(f"Unknown agent_id: {registry_agent_id}")


def _convert_documentation(doc_dict: Optional[Dict[str, Any]]) -> Optional[AgentDocumentation]:
    """Convert a documentation dict from AGENT_REGISTRY to Pydantic models.

    Args:
        doc_dict: Documentation dict from AGENT_REGISTRY, or None

    Returns:
        AgentDocumentation model or None if no documentation
    """
    if not doc_dict:
        return None

    # Convert capabilities
    capabilities = []
    for cap in doc_dict.get("capabilities", []):
        capabilities.append(AgentCapability(
            name=cap["name"],
            description=cap["description"],
            example_query=cap.get("example_query"),
            example_result=cap.get("example_result"),
        ))

    # Convert data sources
    data_sources = []
    for ds in doc_dict.get("data_sources", []):
        data_sources.append(DataSourceInfo(
            name=ds["name"],
            description=ds["description"],
            species_supported=ds.get("species_supported"),
            data_types=ds.get("data_types"),
        ))

    return AgentDocumentation(
        summary=doc_dict.get("summary", ""),
        capabilities=capabilities,
        data_sources=data_sources,
        limitations=doc_dict.get("limitations", []),
        use_when=doc_dict.get("use_when", []),
        avoid_when=doc_dict.get("avoid_when", []),
        note=doc_dict.get("note", ""),
    )


# Agent metadata registry - built dynamically from layered YAML configurations.
# Source of truth: runtime packages plus explicit /runtime/config/agents overrides
# Factory functions: discovered via convention (create_{folder}_agent)
AGENT_REGISTRY = build_agent_registry()


_DEFAULT_CATALOG_CONTEXT = {
    "document_id": "tool-catalog-document-id",
    "user_id": "tool-catalog-user-id",
    "database_url": "postgresql://tool-catalog.example/db",
}


def _resolve_packages_dir() -> Path:
    """Use the runtime packages mount when present, otherwise the repo packages dir."""
    from src.lib.packages.tool_registry import resolve_default_packages_dir

    return resolve_default_packages_dir()


class _LazyDictProxy(dict):
    """Lazy dict wrapper for runtime registries that are expensive to build."""

    def __init__(self, loader: Callable[[], Dict[str, Dict[str, Any]]]) -> None:
        super().__init__()
        self._loader = loader
        self._loaded = False

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        super().clear()
        super().update(self._loader())
        self._loaded = True

    def reset(self) -> None:
        self._loaded = False
        super().clear()

    def __getitem__(self, key: str) -> Dict[str, Any]:
        self._ensure_loaded()
        return super().__getitem__(key)

    def __iter__(self) -> Iterator[str]:
        self._ensure_loaded()
        return super().__iter__()

    def __len__(self) -> int:
        self._ensure_loaded()
        return super().__len__()

    def __contains__(self, key: object) -> bool:
        self._ensure_loaded()
        return super().__contains__(key)

    def get(self, key: str, default: Optional[Any] = None) -> Optional[Dict[str, Any]]:
        self._ensure_loaded()
        return super().get(key, default)

    def items(self):
        self._ensure_loaded()
        return super().items()

    def keys(self):
        self._ensure_loaded()
        return super().keys()

    def values(self):
        self._ensure_loaded()
        return super().values()

    def copy(self) -> Dict[str, Dict[str, Any]]:
        self._ensure_loaded()
        return dict(super().items())

    def __repr__(self) -> str:
        self._ensure_loaded()
        return super().__repr__()


@lru_cache(maxsize=1)
def _load_package_tool_registry():
    """Load the merged package-backed tool registry for live runtime/catalog use.

    Tests should patch this boundary directly, or call
    clear_package_tool_runtime_caches() after patching deeper loader dependencies.
    """
    from src.lib.packages.paths import get_runtime_overrides_path
    from src.lib.packages.tool_registry import load_tool_registry

    overrides_path = get_runtime_overrides_path()
    load_kwargs: Dict[str, Any] = {}
    if overrides_path.exists():
        load_kwargs["overrides_path"] = overrides_path

    return load_tool_registry(_resolve_packages_dir(), **load_kwargs)


def _get_package_tool_binding(tool_id: str):
    """Resolve one merged package tool binding by runtime tool ID."""
    return _load_package_tool_registry().get(tool_id)


_package_tool_runner: "PackageToolRunner | None" = None
_package_tool_runner_lock = Lock()


def _get_package_tool_runner() -> "PackageToolRunner":
    """Share one bounded worker pool across package-backed tools."""
    global _package_tool_runner
    with _package_tool_runner_lock:
        if _package_tool_runner is None:
            from src.lib.packages.package_runner import PackageToolRunner

            _package_tool_runner = PackageToolRunner(tool_registry=_load_package_tool_registry())
        return _package_tool_runner


def get_package_tool_runner() -> "PackageToolRunner":
    """Public accessor for the shared bounded package tool worker pool."""
    return _get_package_tool_runner()


def close_package_tool_runner() -> None:
    """Close the initialized pool without creating one during shutdown."""
    global _package_tool_runner
    with _package_tool_runner_lock:
        if _package_tool_runner is not None:
            _package_tool_runner.close()
            _package_tool_runner = None


def _extend_sys_path_for_package(package: Any) -> None:
    """Make one loaded package and public runtime helpers importable."""
    python_package_root = (
        package.package_path / package.manifest.python_package_root
    ).expanduser().resolve(strict=False)
    for candidate in (
        _HOST_RUNTIME_SRC_DIR,
        python_package_root.parent,
        python_package_root,
        package.package_path,
    ):
        candidate_text = str(candidate)
        if candidate_text not in sys.path:
            sys.path.insert(0, candidate_text)

    host_runtime_root_text = str(_HOST_RUNTIME_ROOT_DIR)
    if host_runtime_root_text not in sys.path:
        # Keep the backend package root available for public runtime helpers that
        # lazily import ``src.lib.*`` modules, without outranking package-local paths.
        sys.path.append(host_runtime_root_text)


def _get_loaded_package_for_binding(binding: Any) -> Any:
    """Look up the loaded package that owns one merged tool binding."""
    package = _load_package_tool_registry().package_registry.get_package(
        binding.source.package_id
    )
    if package is None:
        raise ValueError(
            f"Package '{binding.source.package_id}' is not available for tool '{binding.tool_id}'"
        )
    return package


def _import_package_binding_target(binding: Any) -> Any:
    """Import the package-declared callable or factory for one binding."""
    package = _get_loaded_package_for_binding(binding)
    _extend_sys_path_for_package(package)

    module_name, attribute_name = binding.import_path.split(":", 1)
    module = importlib.import_module(module_name)
    return getattr(module, attribute_name)


def _binding_context_payload(
    binding: Any,
    execution_context: Optional["ToolExecutionContext"] = None,
) -> Dict[str, Any]:
    """Build the context payload used for factories and runner execution."""
    if execution_context is None:
        values = dict(_DEFAULT_CATALOG_CONTEXT)
    else:
        values = {
            "document_id": execution_context.document_id,
            "user_id": execution_context.user_id,
            "database_url": execution_context.database_url,
        }

    required_context = set(binding.required_context)
    return {
        key: value
        for key, value in values.items()
        if key in required_context and value not in (None, "")
    }


def _current_package_tool_request_context() -> Dict[str, Any]:
    """Capture request-scoped runtime metadata for package tool subprocesses.

    Package-backed tools run in a fresh subprocess, so backend contextvars do not
    cross the process boundary automatically. This payload is sent alongside the
    tool call and rehydrated inside the package runner entrypoint before the tool
    executes.
    """
    from src.lib.context import (
        get_current_output_filename_stem,
        get_current_session_id,
        get_current_trace_id,
        get_current_user_id,
    )

    values = {
        "trace_id": get_current_trace_id(),
        "session_id": get_current_session_id(),
        "user_id": get_current_user_id(),
        "output_filename_stem": get_current_output_filename_stem(),
    }
    return {
        key: value
        for key, value in values.items()
        if value not in (None, "")
    }


def _instantiate_package_tool(
    binding: Any,
    *,
    execution_context: Optional["ToolExecutionContext"] = None,
) -> Any:
    """Instantiate the package-exported SDK tool for metadata/runtime wrapping."""
    imported = _import_package_binding_target(binding)
    if binding.import_attribute_kind == "callable_factory":
        if not callable(imported):
            raise TypeError(f"Imported factory '{binding.import_path}' is not callable")
        return imported(_binding_context_payload(binding, execution_context))
    return imported


def _should_execute_package_tool_inline(binding: Any) -> bool:
    """Return whether one package-backed tool should execute in the host runtime."""
    return getattr(binding, "tool_id", None) in _INLINE_PACKAGE_TOOL_IDS


def _decode_tool_input(tool_id: str, input_str: str) -> Dict[str, Any]:
    """Decode the SDK tool input payload into kwargs for the package runner."""
    raw_payload = (input_str or "").strip()
    if not raw_payload:
        return {}

    try:
        parsed = json.loads(raw_payload)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Tool '{tool_id}' received invalid JSON input: {exc}"
        ) from exc

    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        raise ValueError(
            f"Tool '{tool_id}' input must decode to a JSON object"
        )
    return parsed


def _resolve_package_tool(tool_id: str, execution_context: "ToolExecutionContext") -> Any:
    """Wrap one package-backed tool in a runtime-compatible SDK tool object."""
    if tool_id in _REMOVED_RAW_FILE_SAVE_TOOL_IDS:
        raise ValueError(
            f"Tool '{tool_id}' has been removed. Use runtime formatter projection tools instead."
        )

    binding = _get_package_tool_binding(tool_id)
    if binding is None:
        raise ValueError(f"Unknown tool binding '{tool_id}'")

    base_tool = _instantiate_package_tool(binding, execution_context=execution_context)
    if not hasattr(base_tool, "on_invoke_tool"):
        raise ValueError(
            f"Package tool '{tool_id}' does not expose on_invoke_tool"
        )

    tracker = execution_context.tool_tracker
    base_on_invoke_tool = base_tool.on_invoke_tool
    execute_inline = _should_execute_package_tool_inline(binding)
    # Stateless re-query paging is only safe for read-only lookups. Builder
    # run-state tools mutate the workspace and bound their own results.
    metadata = getattr(binding, "metadata", None)
    requery_pages = not execute_inline and not (
        isinstance(metadata, dict) and metadata.get("builder_run_state")
    )
    # Lifetime is this tool instance, never a process-global response cache.
    # Scope is checked again on every read, even if a tool instance is reused.
    captured_writes: Dict[str, tuple[Any, str, Any]] = {}

    async def _runner_invoke(ctx, input_str):
        if tracker:
            tracker.record_call(tool_id)

        if execute_inline:
            inline_ctx = ctx or ToolContext(
                context=None, tool_name=tool_id, tool_call_id=f"inline-{tool_id}",
                tool_arguments=input_str,
            )
            try:
                result = base_on_invoke_tool(inline_ctx, input_str)
                if inspect.isawaitable(result):
                    result = await result
            except Exception as exc:
                from src.lib.openai_agents.document_result_view import DOCUMENT_READ_TOOLS
                if tool_id in DOCUMENT_READ_TOOLS:
                    raise DocumentReadError(tool_id) from exc
                raise
            from src.lib.openai_agents.run_history import record_runtime_payload
            await record_runtime_payload("canonical_tool_result", result, tool_name=tool_id,
                                         call_id=getattr(ctx, "tool_call_id", None))
            result = _document_model_result(tool_id, result)
            return result

        runner = _get_package_tool_runner()
        decoded_kwargs = _decode_tool_input(tool_id, input_str)
        result_ref = decoded_kwargs.pop("result_ref", None) if requery_pages else None
        view_arguments = (
            {
                key: decoded_kwargs.pop(key)
                for key in RESULT_VIEW_ARGUMENTS
                if key in decoded_kwargs
            }
            if requery_pages
            else {}
        )
        request_context = _current_package_tool_request_context()
        tool_context = {
            **_binding_context_payload(binding, execution_context),
            **request_context,
            "active_groups": list(execution_context.active_groups),
        }
        scope = (
            execution_context.user_id, execution_context.document_id,
            request_context.get("user_id"), request_context.get("session_id"),
            request_context.get("trace_id"),
        )
        request_identity = canonical_json(decoded_kwargs)
        if result_ref is not None:
            stored = captured_writes.get(result_ref) if isinstance(result_ref, str) else None
            if stored is None or stored[:2] != (scope, request_identity):
                return invalid_cursor("Unknown write result for this request scope.", tool_name=tool_id)
            return _bounded_package_result(
                tool_id, stored[2], view_arguments, result_ref=result_ref,
            )
        is_write = _is_non_idempotent_http_call(decoded_kwargs)
        if is_write and any(value is not None for value in view_arguments.values()):
            return invalid_cursor("Write continuation requires result_ref; the request was not executed.",
                                  tool_name=tool_id)

        try:
            result = await asyncio.to_thread(
                runner.execute_tool,
                tool_id,
                kwargs=decoded_kwargs,
                context=tool_context,
            )
        except (RuntimeError, OSError) as exc:
            if not _is_thread_exhaustion_error(exc):
                raise
            logger.warning(
                "Falling back to inline package tool execution for %s after thread exhaustion: %s",
                tool_id,
                exc,
            )
            result = runner.execute_tool(
                tool_id,
                kwargs=decoded_kwargs,
                context=tool_context,
            )
        if not result.ok:
            error_message = result.error.message if result.error else "Unknown package tool error"
            raise RuntimeError(
                f"Package tool '{tool_id}' execution failed: {error_message}"
            )
        from src.lib.openai_agents.run_history import record_runtime_payload
        await record_runtime_payload("canonical_tool_result", result.result, tool_name=tool_id,
                                     call_id=getattr(ctx, "tool_call_id", None))
        model_result = _document_model_result(tool_id, result.result)
        lookup = result_mapping(model_result)
        failure_code = None
        if lookup is not None:
            failure_code = (
                PARTIAL_LOOKUP_FAILURE if has_partial_lookup_failure(lookup)
                else lookup_configuration_failure(lookup)
            )
            if failure_code:
                model_result = lookup
        if failure_code:
            # Non-streaming validators have no tool-output callback.
            ToolFailureState().capture(
                code=failure_code, tool_name=tool_id,
                invocation_id=getattr(ctx, "tool_call_id", None) or uuid4().hex,
                trace_id=request_context.get("trace_id"), session_id=request_context.get("session_id"),
            )
        if requery_pages:
            if is_write and not full_tool_results_are_requested():
                result_ref = str(uuid4())
                captured_writes[result_ref] = (scope, request_identity, result.result)
            model_result = _bounded_package_result(
                tool_id, model_result, view_arguments, result_ref=result_ref,
            )
        if failure_code == PARTIAL_LOOKUP_FAILURE:
            # Keep the diagnostic in SDK/Langfuse output even on cursor errors.
            # Ownership is independent of delivery success and outside the digest.
            return {**model_result, "partial_source_failure": True, "partial_source_failure_handled": True}
        if failure_code:
            return {**model_result, "lookup_failure_code": failure_code, "lookup_failure_handled": True}
        return model_result

    if not requery_pages:
        return replace(base_tool, on_invoke_tool=_runner_invoke)
    return replace(
        base_tool,
        on_invoke_tool=_runner_invoke,
        params_json_schema=_with_result_view_arguments(base_tool),
    )


def _document_model_result(tool_id: str, result: Any) -> Any:
    from src.lib.openai_agents.document_result_view import (
        DOCUMENT_READ_TOOLS, document_result_view, require_document_read_result,
    )

    require_document_read_result(tool_id, result)
    if tool_id not in DOCUMENT_READ_TOOLS or full_tool_results_are_requested():
        return result

    view, events = document_result_view(tool_id, result)
    if events:
        from src.lib.openai_agents.streaming_tools import add_specialist_event

        for event in events:
            add_specialist_event(event)
    return view


def _with_result_view_arguments(tool: Any) -> Dict[str, Any]:
    """Add explicit result selection arguments to a subprocess package tool schema.

    Subprocess package tools return complete results to the backend; the
    backend exposes optional exact collection/field selections and source hashes.
    These adapter controls do not impose per-tool model-context quotas.
    """
    schema = json.loads(json.dumps(getattr(tool, "params_json_schema", None) or {}))
    schema.setdefault("type", "object")
    properties = schema.setdefault("properties", {})
    collisions = sorted(set(properties) & {*RESULT_VIEW_ARGUMENTS, "result_ref"})
    if collisions:
        raise ValueError(
            f"Package tool '{getattr(tool, 'name', '')}' declares reserved result view "
            f"arguments: {', '.join(collisions)}"
        )
    properties.update(result_view_schema_properties())
    properties["result_ref"] = {
        "type": ["string", "null"],
        "description": "Captured write response reference. Repeat the original inputs with this ref to read pages or details without executing the write again.",
    }
    if getattr(tool, "strict_json_schema", False):
        # Strict schemas require every property; the view arguments are nullable.
        schema["required"] = [*schema.get("required", []), *RESULT_VIEW_ARGUMENTS, "result_ref"]
    return schema


_NON_IDEMPOTENT_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _is_non_idempotent_http_call(arguments: Dict[str, Any]) -> bool:
    """Whether a REST-style package call would repeat a side effect if re-run."""
    method = arguments.get("method")
    return isinstance(method, str) and method.strip().upper() in _NON_IDEMPOTENT_HTTP_METHODS


def _bounded_package_result(
    tool_id: str,
    payload: Any,
    view_arguments: Dict[str, Any],
    *,
    result_ref: str | None = None,
) -> Any:
    """Present a complete subprocess result or an explicitly selected exact view.

    Shared model-context policy owns capacity. Query view arguments select rows
    or fields without a per-result quota. Write results are captured before
    presentation and wrapped with result_ref, including small results, so later
    reads use that exact capture without executing the write again.
    """
    view_arguments = {
        key: value for key, value in view_arguments.items() if value is not None
    }
    if full_tool_results_are_requested():
        if view_arguments:
            raise ValueError(
                f"Tool '{tool_id}' was asked for a complete result and a page at once"
            )
        return payload
    body = payload if isinstance(payload, dict) else {"data": payload}
    if result_ref is not None:
        # An outer envelope avoids reserving/overwriting provider response keys.
        body = {"data": payload, "result_ref": result_ref}
    try:
        bounded = bounded_json_result(
            body,

            offset=view_arguments.get("result_offset"),
            expected_sha256=view_arguments.get("result_sha256"),
            detail_path=view_arguments.get("detail_path"),
            detail_cursor=view_arguments.get("detail_cursor"),
            continuation_args={"result_ref": result_ref} if result_ref else None,
            **({"identity_keys": ("result_ref",)} if result_ref else {}),
        )
    except ValueError as exc:
        return invalid_cursor(str(exc), tool_name=tool_id)
    return (body if result_ref is not None else payload) if bounded is None else bounded


def _tool_category_for_binding(binding: Any) -> str:
    """Infer a coarse tool category when curated metadata does not provide one."""
    metadata = getattr(binding, "metadata", {}) or {}
    if isinstance(metadata, dict):
        category = str(metadata.get("category") or "").strip()
        if category:
            return category
    required_context = set(getattr(binding, "required_context", ()) or ())
    tool_id = str(getattr(binding, "tool_id", "") or "")
    if "database_url" in required_context or tool_id.endswith("_sql"):
        return "Database"
    if {"document_id", "user_id"} <= required_context:
        return "Document"
    if tool_id.startswith("save_"):
        return "Output"
    if tool_id.endswith("_api_call"):
        return "API"
    return "Tool"


def _merge_tool_metadata(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Merge curated UI metadata on top of package-backed tool metadata."""
    merged = dict(base)
    for key, value in override.items():
        if (
            key == "documentation"
            and isinstance(value, dict)
            and isinstance(merged.get("documentation"), dict)
        ):
            documentation = dict(merged["documentation"])
            documentation.update(value)
            merged["documentation"] = documentation
            continue
        merged[key] = value

    for preserved_key in (
        "source_file",
        "binding_kind",
        "required_context",
        "package_backed",
        "package_id",
        "package_version",
        "package_display_name",
        "package_export_name",
    ):
        if preserved_key in base:
            merged[preserved_key] = base[preserved_key]

    return merged


def _build_runtime_formatter_tool_registry_entries() -> Dict[str, Dict[str, Any]]:
    """Build catalog entries for runtime-bound structured formatter tools."""

    entries: Dict[str, Dict[str, Any]] = {}
    for tool_id, spec in _OUTPUT_FORMATTER_TOOL_CATALOG.items():
        description = str(spec["description"])
        entries[tool_id] = {
            "name": spec["name"],
            "description": description,
            "category": "Output",
            "source_file": "src.lib.openai_agents.tools.output_formatter_tools",
            "documentation": {
                "summary": description,
                "parameters": list(spec["parameters"]),
            },
            "methods": None,
            "agent_methods": None,
            "binding_kind": "runtime_context_factory",
            "required_context": list(_OUTPUT_FORMATTER_REQUIRED_CONTEXT),
            "package_backed": False,
            "runtime_bound": True,
        }
    return entries


def _build_tool_registry() -> Dict[str, Dict[str, Any]]:
    """
    Build the Agent Studio tool catalog from package bindings plus curated metadata.

    Returns:
        Dict mapping tool_id to metadata dict
    """
    from .tool_introspection import introspect_tool

    registry: Dict[str, Dict[str, Any]] = {}
    for binding in _load_package_tool_registry().bindings:
        tool = _instantiate_package_tool(binding)
        metadata = introspect_tool(tool)
        parameters = [
            {"name": name, **param_info}
            for name, param_info in metadata.parameters.items()
        ]
        registry[binding.tool_id] = {
            "name": metadata.name or binding.tool_id,
            "description": binding.description or metadata.description,
            "category": _tool_category_for_binding(binding),
            "source_file": binding.source.source_file or metadata.source_file,
            "documentation": {
                "summary": binding.description or metadata.description,
                "parameters": parameters,
            },
            "methods": None,
            "agent_methods": None,
            "binding_kind": binding.binding_kind.value,
            "required_context": list(binding.required_context),
            "package_backed": True,
            "package_id": binding.source.package_id,
            "package_version": binding.source.package_version,
            "package_display_name": binding.source.package_display_name,
            "package_export_name": binding.source.export_name,
        }
        if binding.metadata:
            # ``namespace`` is hosted tool-search loading metadata (ALL-1280),
            # not served tool documentation.
            registry[binding.tool_id] = _merge_tool_metadata(
                registry[binding.tool_id],
                {key: value for key, value in binding.metadata.items() if key != "namespace"},
            )

    registry.update(_build_runtime_formatter_tool_registry_entries())

    return registry


def _build_method_tool_entries() -> Dict[str, Dict[str, Any]]:
    """
    Generate first-class tool entries for methods of multi-method tools.

    This creates entries like 'search_genes', 'get_allele_by_id' that reference
    their parent package tool but present method-specific metadata.
    Uses rich parameter descriptions from the parent tool where available.
    """
    entries = {}

    for tool_id, tool_info in TOOL_REGISTRY.items():
        methods = tool_info.get("methods")
        if not methods:
            continue

        # Build a lookup dict for parameter descriptions from parent tool
        parent_params: Dict[str, Dict[str, Any]] = {}
        if tool_info.get("documentation") and tool_info["documentation"].get("parameters"):
            for param in tool_info["documentation"]["parameters"]:
                parent_params[param["name"]] = param

        for method_id, method_info in methods.items():
            # Build parameters with rich descriptions from parent where available
            params = []
            for p in method_info.get("required_params", []):
                if p in parent_params:
                    params.append({**parent_params[p], "required": True})
                else:
                    params.append({"name": p, "type": "string", "required": True, "description": f"Required parameter: {p}"})

            for p in method_info.get("optional_params", []):
                if p in parent_params:
                    params.append({**parent_params[p], "required": False})
                else:
                    params.append({"name": p, "type": "string", "required": False, "description": f"Optional parameter: {p}"})

            entries[method_id] = {
                "name": method_info["name"],
                "description": method_info["description"],
                "category": tool_info["category"],
                "source_file": tool_info["source_file"],
                "parent_tool": tool_id,  # Reference to the parent tool
                "documentation": {
                    "summary": method_info["description"],
                    "parameters": params,
                },
                "example": method_info.get("example", {}),
                "methods": None,  # Method-level tools don't have sub-methods
                "agent_methods": None,
            }

    return entries


def _build_tool_bindings() -> Dict[str, Dict[str, Any]]:
    """Build the live runtime binding table from the merged package registry."""
    bindings: Dict[str, Dict[str, Any]] = {}
    for binding in _load_package_tool_registry().bindings:
        bindings[binding.tool_id] = {
            "binding": binding.binding_kind.value,
            "required_context": list(binding.required_context),
            "resolver": (
                lambda context, resolved_tool_id=binding.tool_id: _resolve_package_tool(
                    resolved_tool_id, context
                )
            ),
            "package_id": binding.source.package_id,
            "package_version": binding.source.package_version,
            "package_export_name": binding.source.export_name,
        }
    for tool_id in _OUTPUT_FORMATTER_RUNTIME_TOOL_IDS:
        bindings[tool_id] = {
            "binding": "runtime_context_factory",
            "required_context": list(_OUTPUT_FORMATTER_REQUIRED_CONTEXT),
            "resolver": (
                lambda context, resolved_tool_id=tool_id: _resolve_runtime_formatter_tool(
                    resolved_tool_id,
                    context,
                )
            ),
            "runtime_bound": True,
        }
    return bindings


TOOL_REGISTRY = _LazyDictProxy(_build_tool_registry)
METHOD_TOOL_ENTRIES = _LazyDictProxy(_build_method_tool_entries)
TOOL_BINDINGS = _LazyDictProxy(_build_tool_bindings)


def clear_package_tool_runtime_caches() -> None:
    """Reset cached package-tool loaders and lazy registries for tests/runtime refresh."""
    cache_clear = getattr(_load_package_tool_registry, "cache_clear", None)
    if callable(cache_clear):
        cache_clear()
    close_package_tool_runner()

    for registry in (TOOL_REGISTRY, METHOD_TOOL_ENTRIES, TOOL_BINDINGS):
        reset = getattr(registry, "reset", None)
        if callable(reset):
            reset()

    # Caches derived from the same package registry: the tool-role maps and the
    # package-declared tool loading namespaces and policies.
    from src.lib.config.tool_loading_loader import reset_tool_loading_cache
    from src.lib.packages import tool_roles

    tool_roles.reset_cache()
    reset_tool_loading_cache()


def get_tool_registry() -> Dict[str, Dict[str, Any]]:
    """Return a copy of the lazily materialized tool registry."""
    return TOOL_REGISTRY.copy()


def has_tool_binding(tool_id: str) -> bool:
    """Return whether a tool ID resolves to an installed runtime binding."""
    return _canonicalize_tool_id(str(tool_id).strip()) in TOOL_BINDINGS


def is_runtime_formatter_tool(tool_id: str) -> bool:
    """Identify helpers inherited from a formatter's bound runtime tool set."""
    return tool_id in _OUTPUT_FORMATTER_RUNTIME_TOOL_ID_SET


# =============================================================================
# Method-Level Tool Entries
# =============================================================================
# These entries provide first-class access to individual methods of multi-method
# package multi-method tools. When displayed in the UI, users see these
# descriptive method names instead of the underlying tool mechanism.

@dataclass(frozen=True)
class ToolExecutionContext:
    """Context used to resolve runtime tool factories deterministically."""

    document_id: Optional[str] = None
    user_id: Optional[str] = None
    database_url: Optional[str] = None
    tool_tracker: Optional[Any] = None
    formatter_bundle: Optional[Any] = None
    formatter_output_format: Optional[str] = None
    formatter_agent_id: Optional[str] = None
    formatter_projection_plan: Optional[Any] = None
    formatter_include_evidence: Optional[bool] = None
    active_groups: tuple[str, ...] = ()


def _resolve_runtime_formatter_tool(
    tool_id: str,
    execution_context: ToolExecutionContext,
) -> Any:
    """Resolve one runtime-bound formatter tool from the current export bundle."""

    from src.lib.flows.chat_output_delivery import deliver_projected_chat_output
    from src.lib.openai_agents.tools.file_output_tools import save_projected_file_output
    from src.lib.openai_agents.tools.output_formatter_tools import build_output_formatter_tools

    bundle = execution_context.formatter_bundle
    output_format = str(execution_context.formatter_output_format or "").strip()
    formatter_agent_id = str(execution_context.formatter_agent_id or "").strip()
    if bundle is None or not output_format or not formatter_agent_id:
        raise ValueError(
            "Runtime formatter tools require formatter_bundle, "
            "formatter_output_format, and formatter_agent_id."
        )

    tools = build_output_formatter_tools(
        bundle=bundle,
        output_format=output_format,
        formatter_agent_id=formatter_agent_id,
        save_projected_output=save_projected_file_output,
        configured_plan=execution_context.formatter_projection_plan,
        require_evidence=execution_context.formatter_include_evidence,
        deliver_chat_output=deliver_projected_chat_output,
    )
    for tool in tools:
        if getattr(tool, "name", None) == tool_id:
            return tool
    raise ValueError(f"Runtime formatter tool '{tool_id}' was not produced")

def _canonicalize_tool_id(tool_id: str) -> str:
    """Map method-level tool aliases back to concrete runtime tool IDs."""
    method_entry = METHOD_TOOL_ENTRIES.get(tool_id)
    parent_tool = method_entry.get("parent_tool") if method_entry else None
    if isinstance(parent_tool, str) and parent_tool:
        return parent_tool
    return tool_id


def resolve_tools(tool_ids: List[str], execution_context: ToolExecutionContext) -> List[Any]:
    """Resolve DB tool IDs to runtime tool instances using explicit binding metadata."""
    resolved_tools: List[Any] = []
    seen_tool_ids: set[str] = set()

    for raw_tool_id in tool_ids:
        tool_id = _canonicalize_tool_id(raw_tool_id)
        if tool_id in seen_tool_ids:
            continue
        seen_tool_ids.add(tool_id)

        if tool_id in _REMOVED_RAW_FILE_SAVE_TOOL_IDS:
            raise ValueError(
                f"Tool '{tool_id}' has been removed. Use runtime formatter projection tools instead."
            )

        binding = TOOL_BINDINGS.get(tool_id)
        if binding is None:
            raise ValueError(f"Unknown tool binding '{tool_id}'")

        required_context = list(binding.get("required_context", []))
        missing_context = [
            key for key in required_context if getattr(execution_context, key, None) in (None, "")
        ]
        if missing_context:
            missing_text = ", ".join(missing_context)
            raise ValueError(
                f"Tool '{tool_id}' requires execution context: {missing_text}"
            )

        resolver = binding.get("resolver")
        if not callable(resolver):
            raise ValueError(f"Tool '{tool_id}' has invalid binding resolver")

        instance = resolver(execution_context)
        if instance is None:
            raise ValueError(f"Tool '{tool_id}' resolver returned no tool instance")

        resolved_tools.append(guard_registered_tool(instance, tool_id))

    require_registered_tool_policies(seen_tool_ids)
    return resolved_tools


# The single definition of the tools that only work against an uploaded
# document. Every "requires document" decision (custom-agent runtime info,
# startup validation, system-agent sync, the Workshop tool library badge)
# reads this set.
DOCUMENT_TOOL_IDS = frozenset({"search_document", "read_chunk", "read_section", "read_subsection"})


def _canonical_tool_ids(tool_ids: List[str]) -> List[str]:
    """Canonicalize and de-duplicate tool IDs while preserving order."""
    canonical: List[str] = []
    seen: set[str] = set()
    for raw_tool_id in tool_ids:
        tool_id = _canonicalize_tool_id(raw_tool_id)
        if tool_id in seen:
            continue
        seen.add(tool_id)
        canonical.append(tool_id)
    return canonical


def _required_context_for_tool_ids(tool_ids: List[str]) -> List[str]:
    """Collect required execution-context keys implied by tool bindings."""
    required: set[str] = set()
    for tool_id in _canonical_tool_ids(tool_ids):
        binding = TOOL_BINDINGS.get(tool_id)
        if binding:
            required.update(binding.get("required_context", []))
    return sorted(required)


def _uses_document_tools(tool_ids: List[str]) -> bool:
    """Whether a tool set requires document-scoped context."""
    return bool(set(_canonical_tool_ids(tool_ids)) & DOCUMENT_TOOL_IDS)


def tool_requires_document(tool_id: str) -> bool:
    """Whether a single tool only works with an uploaded document."""
    return _canonicalize_tool_id(str(tool_id).strip()) in DOCUMENT_TOOL_IDS


def _required_package_tool_call_specs(tool_ids: List[str]) -> List[Dict[str, Any]]:
    """Return package-declared required-call specs for canonical tool IDs."""
    specs: List[Dict[str, Any]] = []
    for tool_id in _canonical_tool_ids(tool_ids):
        tool = TOOL_REGISTRY.get(tool_id)
        if not tool:
            continue
        spec = tool.get("required_tool_call")
        if isinstance(spec, dict) and bool(spec.get("enforce")):
            specs.append({"tool_id": tool_id, **spec})
    return specs


def expand_tools_for_agent(agent_id: str, tools: List[str]) -> List[str]:
    """
    Expand multi-method tools into their individual method names for an agent.

    For agents that use package-declared multi-method tools, this replaces the
    tool name with the specific method names that agent uses. This makes the tool
    list more intuitive for users.

    Example:
        expand_tools_for_agent("gene_validation", ["package_lookup_tool"])
        -> ["search_genes", "get_gene_by_exact_symbol", "get_gene_by_id"]

    Args:
        agent_id: Agent identifier (e.g., 'gene_validation', 'allele_validation')
        tools: Original list of tool IDs

    Returns:
        Expanded list with multi-method tools replaced by their method names
    """
    expanded = []

    for tool_id in tools:
        tool = TOOL_REGISTRY.get(tool_id)
        if not tool:
            # Unknown tool, keep as-is
            expanded.append(tool_id)
            continue

        agent_methods = tool.get("agent_methods")
        if agent_methods and agent_id in agent_methods:
            # Replace with the individual method names for this agent
            method_names = agent_methods[agent_id].get("methods", [])
            expanded.extend(method_names)
        else:
            # Not a multi-method tool or agent not in mapping, keep original
            expanded.append(tool_id)

    return expanded


def get_tool_details(tool_id: str) -> Optional[Dict[str, Any]]:
    """
    Get detailed information about a specific tool or method.

    Args:
        tool_id: Tool identifier (e.g., 'package_lookup_tool', 'search_document')
                 or method identifier (e.g., 'search_genes', 'get_allele_by_id')

    Returns:
        Tool metadata dict or None if not found
    """
    # First check main registry
    if tool_id in TOOL_REGISTRY:
        return TOOL_REGISTRY[tool_id]

    # Then check method-level entries
    if tool_id in METHOD_TOOL_ENTRIES:
        return METHOD_TOOL_ENTRIES[tool_id]

    return None


def get_all_tools() -> Dict[str, Dict[str, Any]]:
    """
    Get all tools from the registry, including method-level entries.

    Returns:
        Combined dict of TOOL_REGISTRY and METHOD_TOOL_ENTRIES
    """
    # Combine both registries, with method entries available for lookup
    combined = dict(TOOL_REGISTRY)
    combined.update(METHOD_TOOL_ENTRIES)
    return combined


def get_tool_for_agent(tool_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
    """
    Get tool details with agent-specific method information highlighted.

    For package-declared multi-method tools, this returns the tool
    with agent-specific method usage highlighted.

    For method-level tools (like search_genes), returns the method details directly.

    Args:
        tool_id: Tool identifier or method identifier
        agent_id: Agent identifier (e.g., 'gene_validation', 'allele_validation')

    Returns:
        Tool metadata with agent-specific context, or None if not found
    """
    # First check if it's a method-level tool
    if tool_id in METHOD_TOOL_ENTRIES:
        return METHOD_TOOL_ENTRIES[tool_id]

    tool = TOOL_REGISTRY.get(tool_id)
    if not tool:
        return None

    # Make a copy to avoid modifying the original
    result = dict(tool)

    # Add agent-specific method context if available
    agent_methods = tool.get("agent_methods")
    if agent_methods and agent_id in agent_methods:
        result["agent_context"] = agent_methods[agent_id]
        # Filter methods to only show those used by this agent
        if tool.get("methods"):
            agent_method_list = agent_methods[agent_id].get("methods", [])
            result["relevant_methods"] = {
                method_id: method_info
                for method_id, method_info in tool["methods"].items()
                if method_id in agent_method_list
            }

    return result


def _build_catalog() -> PromptCatalog:
    """
    Build the complete prompt catalog from database prompts.

    Uses the prompt cache (loaded at startup) to get prompt content
    and version metadata. Static metadata (category, tools) comes
    from AGENT_REGISTRY.

    Returns:
        PromptCatalog with all agents organized by category
    """
    from src.lib.prompts.cache import get_all_active_prompts, is_initialized

    # Check if cache is initialized
    if not is_initialized():
        logger.warning("Prompt cache not initialized - returning empty catalog")
        return PromptCatalog(
            categories=[],
            total_agents=0,
            available_groups=[],
            last_updated=datetime.utcnow(),
        )

    # Get all active prompts from cache
    all_prompts = get_all_active_prompts()

    # Group prompts by agent_name for easy lookup
    # Key format: agent_name:prompt_type:group_id_or_base
    prompts_by_agent: Dict[str, Dict[str, Any]] = {}
    for cache_key, prompt in all_prompts.items():
        parts = cache_key.split(":")
        if len(parts) < 3:
            continue
        agent_name, prompt_type, group_key = parts[0], parts[1], parts[2]

        if agent_name not in prompts_by_agent:
            prompts_by_agent[agent_name] = {"system": None, "group_rules": {}}

        if prompt_type == "system" and group_key == "base":
            prompts_by_agent[agent_name]["system"] = prompt
        elif prompt_type == "group_rules" and group_key != "base":
            prompts_by_agent[agent_name]["group_rules"][group_key] = prompt

    # Build catalog by combining AGENT_REGISTRY metadata with database prompts
    categories_map: Dict[str, List[PromptInfo]] = {}
    available_groups = set()

    for agent_id, config in AGENT_REGISTRY.items():
        agent_prompts = prompts_by_agent.get(agent_id, {})
        system_prompt = agent_prompts.get("system")

        # Special case: non-agent entries (task_input) don't need database prompts
        if agent_id == "task_input":
            # Create PromptInfo with no base prompt for display-only entries
            prompt_info = PromptInfo(
                agent_id=agent_id,
                agent_name=config["name"],
                description=config["description"],
                base_prompt="",  # No prompt for non-agent entries
                source_file="built-in",
                has_group_rules=False,
                group_rules={},
                tools=expand_tools_for_agent(agent_id, config.get("tools", [])),
                subcategory=config.get("subcategory"),
                show_in_palette=flow_palette_show_in_palette(agent_id, config),
                template_eligible=False,
                documentation=_convert_documentation(config.get("documentation")),
                prompt_id=None,
                prompt_version=None,
                created_at=None,
                created_by=None,
            )
            category = config["category"]
            if category not in categories_map:
                categories_map[category] = []
            categories_map[category].append(prompt_info)
            continue

        if not system_prompt:
            logger.warning('Skipping %s: no system prompt found in database', agent_id)
            continue

        # Build group-rules dict from database prompts
        group_rules: Dict[str, GroupRuleInfo] = {}
        for group_id, prompt in agent_prompts.get("group_rules", {}).items():
            available_groups.add(group_id)
            group_rules[group_id] = GroupRuleInfo(
                group_id=group_id,
                content=prompt.content,
                source_file=prompt.source_file or "database",
                description=prompt.description,
                # Version metadata
                prompt_id=str(prompt.id) if prompt.id else None,
                prompt_version=prompt.version,
                created_at=prompt.created_at,
                created_by=prompt.created_by,
            )

        prompt_layer_error = None
        try:
            prompt_bundle = build_agent_prompt_layers(agent_id)
        except Exception as exc:
            logger.warning(
                "Could not build prompt layer projection for %s.",
                agent_id,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            prompt_bundle = None
            prompt_layer_error = "Prompt layer metadata could not be built."
        prompt_layers, effective_prompt_hash, layer_manifest = layer_projection(prompt_bundle)

        # Create PromptInfo with version metadata
        prompt_info = PromptInfo(
            agent_id=agent_id,
            agent_name=config["name"],
            description=config["description"],
            base_prompt=system_prompt.content,
            source_file=system_prompt.source_file or "database",
            has_group_rules=bool(group_rules),
            group_rules=group_rules,
            prompt_layers=prompt_layers,
            effective_prompt_hash=effective_prompt_hash,
            layer_manifest=layer_manifest,
            prompt_layer_error=prompt_layer_error,
            tools=expand_tools_for_agent(agent_id, config.get("tools", [])),
            subcategory=config.get("subcategory"),
            show_in_palette=flow_palette_show_in_palette(agent_id, config),
            template_eligible=(config.get("frontend") or {}).get("show_in_palette", True) is not False,
            documentation=_convert_documentation(config.get("documentation")),
            # Version metadata from database
            prompt_id=str(system_prompt.id) if system_prompt.id else None,
            prompt_version=system_prompt.version,
            created_at=system_prompt.created_at,
            created_by=system_prompt.created_by,
        )

        # Add to category
        category = config["category"]
        if category not in categories_map:
            categories_map[category] = []
        categories_map[category].append(prompt_info)

    # Convert to AgentPrompts list
    categories = [
        AgentPrompts(category=cat, agents=agents)
        for cat, agents in sorted(categories_map.items())
    ]

    return PromptCatalog(
        categories=categories,
        total_agents=sum(len(cat.agents) for cat in categories),
        available_groups=sorted(available_groups),
        last_updated=datetime.utcnow(),
    )


class PromptCatalogService:
    """
    Service for accessing the prompt catalog.

    The catalog is built from the prompt cache (database-backed) and
    combines static metadata from AGENT_REGISTRY with prompt content
    and version info from the prompt_templates table.

    Use refresh() to rebuild after prompt cache updates.
    """

    def __init__(self):
        self._catalog: Optional[PromptCatalog] = None

    @property
    def catalog(self) -> PromptCatalog:
        """Get the prompt catalog, building it if necessary."""
        if self._catalog is None:
            self._catalog = _build_catalog()
            logger.info(
                f"Built prompt catalog: {self._catalog.total_agents} agents, "
                f"{len(self._catalog.available_groups)} groups"
            )
        return self._catalog

    def refresh(self) -> PromptCatalog:
        """Force rebuild of the catalog."""
        from src.lib.agent_studio.diagnostic_tools import reset_registry

        self._catalog = _build_catalog()
        reset_registry()
        logger.info("Refreshed prompt catalog")
        return self._catalog

    def get_agent(self, agent_id: str) -> Optional[PromptInfo]:
        """Get a specific agent's prompt info by ID."""
        for category in self.catalog.categories:
            for agent in category.agents:
                if agent.agent_id == agent_id:
                    return agent
        try:
            prompt_key = get_prompt_key_for_agent(agent_id)
        except ValueError:
            return None
        if prompt_key == agent_id:
            return None
        for category in self.catalog.categories:
            for agent in category.agents:
                if agent.agent_id == prompt_key:
                    return agent
        return None

    def get_agents_by_category(self, category: str) -> List[PromptInfo]:
        """Get all agents in a specific category."""
        for cat in self.catalog.categories:
            if cat.category == category:
                return cat.agents
        return []

    def get_combined_prompt(self, agent_id: str, group_id: str) -> Optional[str]:
        """
        Get the combined prompt for an agent with group rules injected.

        Args:
            agent_id: Agent identifier
            group_id: Group identifier

        Returns:
            Combined prompt string, or None if agent/group not found
        """
        bundle = self.get_effective_prompt_bundle(agent_id, group_id=group_id)
        if bundle is None:
            return None
        return bundle.render()

    def get_effective_prompt_bundle(
        self,
        agent_id: str,
        *,
        group_id: str | List[str] | None = None,
        overlay: str | None = None,
        runtime_context: str | Dict[str, Any] | List[Any] | None = None,
    ) -> Optional[PromptLayerBundle]:
        """Build the shared effective prompt bundle for catalog/preview callers."""

        if not self.get_agent(agent_id):
            return None
        prompt_key = get_prompt_key_for_agent(agent_id)
        return build_agent_prompt_layers(
            prompt_key,
            group_id=group_id,
            overlay=overlay,
            runtime_context=runtime_context,
        )


# Singleton instance
_catalog_service: Optional[PromptCatalogService] = None


def get_prompt_catalog() -> PromptCatalogService:
    """Get the singleton PromptCatalogService instance."""
    global _catalog_service
    if _catalog_service is None:
        _catalog_service = PromptCatalogService()
    return _catalog_service


# =============================================================================
# Agent Factory Functions (for Flow Execution)
# =============================================================================


def _coerce_db_user_id(raw_user_id: Any) -> Optional[int]:
    """Best-effort conversion for runtime user IDs passed via kwargs."""
    if isinstance(raw_user_id, int):
        return raw_user_id
    if isinstance(raw_user_id, str):
        stripped = raw_user_id.strip()
        if stripped.isdigit():
            try:
                return int(stripped)
            except ValueError:
                return None
    return None


def _build_tool_execution_context(
    kwargs: Dict[str, Any],
    *,
    tool_tracker: Optional[Any] = None,
) -> ToolExecutionContext:
    """Build tool-resolution context from runtime kwargs + environment."""
    raw_user_id = kwargs.get("user_id")
    user_id = str(raw_user_id) if raw_user_id not in (None, "") else None

    raw_document_id = kwargs.get("document_id")
    document_id = str(raw_document_id) if raw_document_id not in (None, "") else None

    raw_database_url = kwargs.get("database_url")
    if isinstance(raw_database_url, str) and raw_database_url.strip():
        database_url = raw_database_url.strip()
    else:
        database_url = get_curation_resolver().get_connection_url()

    raw_formatter_output_format = kwargs.get("formatter_output_format")
    formatter_output_format = (
        str(raw_formatter_output_format).strip().lower()
        if raw_formatter_output_format not in (None, "")
        else None
    )
    raw_formatter_agent_id = kwargs.get("formatter_agent_id")
    formatter_agent_id = (
        str(raw_formatter_agent_id).strip()
        if raw_formatter_agent_id not in (None, "")
        else None
    )

    return ToolExecutionContext(
        document_id=document_id,
        user_id=user_id,
        database_url=database_url,
        tool_tracker=tool_tracker,
        active_groups=tuple(kwargs.get("authenticated_groups") or ()),
        formatter_bundle=kwargs.get("formatter_bundle"),
        formatter_output_format=formatter_output_format,
        formatter_agent_id=formatter_agent_id,
        formatter_projection_plan=kwargs.get("formatter_projection_plan"),
        formatter_include_evidence=kwargs.get("formatter_include_evidence"),
    )


def _build_runtime_instructions(
    db_agent: Any,
    runtime_kwargs: Dict[str, Any],
    *,
    canonical_tool_ids: List[str],
) -> PromptLayerBundle:
    """Build final instructions through the shared prompt assembler."""

    # Match pinned revisions: membership order can differ between chat and a
    # workspace round, but the same group rules must render the same prompt.
    group_ids = (
        sorted(runtime_kwargs.get("active_groups") or [])
        if bool(getattr(db_agent, "group_rules_enabled", False))
        else []
    )
    prompt_agent_id = str(getattr(db_agent, "agent_key", "") or "").strip()
    base_prompt_override = None
    group_prompt_overrides = None

    if str(getattr(db_agent, "visibility", "") or "").strip() != "system":
        prompt_agent_id = str(
            getattr(db_agent, "template_source", None)
            or getattr(db_agent, "group_rules_component", None)
            or ""
        ).strip()
        if not prompt_agent_id:
            raise ValueError(
                f"Custom agent '{db_agent.agent_key}' cannot be assembled without a template_source"
            )
        from src.lib.agent_studio.custom_agent_service import custom_main_prompt_for_parent

        base_prompt_override = custom_main_prompt_for_parent(
            prompt_agent_id,
            getattr(db_agent, "instructions", "") or "",
        )
        group_prompt_overrides = getattr(db_agent, "group_prompt_overrides", None) or {}

    return build_agent_prompt_layers(
        prompt_agent_id,
        group_id=group_ids,
        base_prompt_override=base_prompt_override,
        group_prompt_overrides=group_prompt_overrides,
        runtime_context=_build_runtime_context(
            runtime_kwargs=runtime_kwargs,
            canonical_tool_ids=canonical_tool_ids,
        ),
    )


def _build_curator_overlay(db_agent: Any, active_groups: List[str]) -> str:
    """Build custom-agent overlay content without replacing locked layers."""

    from src.lib.agent_studio.custom_agent_service import (
        normalize_custom_overlay_for_parent,
        normalize_editable_group_prompt_overrides,
    )

    parent_agent_key = str(getattr(db_agent, "template_source", None) or "").strip()
    overlay = normalize_custom_overlay_for_parent(
        parent_agent_key,
        getattr(db_agent, "instructions", "") or "",
        group_id=active_groups,
    )
    if overlay.status == "needs_review":
        raise ValueError(
            overlay.warning
            or f"Custom agent '{getattr(db_agent, 'agent_key', '')}' needs coordinator review"
        )

    parts = [overlay.content]
    group_overrides = normalize_editable_group_prompt_overrides(
        getattr(db_agent, "group_prompt_overrides", None) or {}
    )
    for raw_group in active_groups:
        group_id = str(raw_group or "").strip().upper()
        override = str(group_overrides.get(group_id) or "").strip()
        if override:
            parts.append(f"## Curator group overlay: {group_id}\n{override}")
    return "\n\n".join(part for part in parts if part)


def _build_runtime_context(
    *,
    runtime_kwargs: Dict[str, Any],
    canonical_tool_ids: List[str],
) -> str:
    """Build runtime-only prompt content for the final assembler call."""

    from src.lib.openai_agents.prompt_utils import format_document_context_for_prompt

    tool_id_set = set(canonical_tool_ids)
    parts: List[str] = []
    preamble_lines: List[str] = []

    document_name = runtime_kwargs.get("document_name")
    if document_name:
        if tool_id_set & DOCUMENT_TOOL_IDS:
            preamble_lines.append(
                f'You are helping the user with the document: "{document_name}"'
            )
        if "finalize_and_save" in tool_id_set:
            try:
                sanitized_stem = sanitize_output_descriptor(document_name)
            except FileValidationError:
                sanitized_stem = "output"
            preamble_lines.append(
                f'Use "{sanitized_stem}" as the filename_hint when calling finalize_and_save unless the user explicitly requests a different filename.'
            )

    if preamble_lines:
        parts.append("\n".join(preamble_lines))

    if bool(tool_id_set & DOCUMENT_TOOL_IDS):
        context_text, _structure_info = format_document_context_for_prompt(
            hierarchy=runtime_kwargs.get("hierarchy"),
        )
        if context_text:
            parts.append(context_text)

    parts.extend(_additional_runtime_contexts(runtime_kwargs))

    return "\n\n".join(part.strip() for part in parts if part and str(part).strip())


def _additional_runtime_contexts(runtime_kwargs: Dict[str, Any]) -> List[str]:
    raw_contexts = runtime_kwargs.get("additional_runtime_context")
    if raw_contexts is None:
        return []
    if isinstance(raw_contexts, str):
        return [raw_contexts.strip()] if raw_contexts.strip() else []
    if not isinstance(raw_contexts, list):
        raise ValueError("additional_runtime_context must be a string or list of strings")

    contexts: List[str] = []
    for raw_context in raw_contexts:
        if not isinstance(raw_context, str):
            raise TypeError("additional_runtime_context list items must be strings")
        text = raw_context.strip()
        if text:
            contexts.append(text)
    return contexts


def _resolve_output_schema(schema_key: str) -> Optional[Any]:
    """Resolve output schema class by canonical package registration first."""
    from src.lib.config.schema_discovery import resolve_output_schema

    return resolve_output_schema(schema_key)


def validate_active_agent_output_schemas(db: Any) -> None:
    """Fail fast when active agents reference unknown output schema keys."""
    from src.models.sql.agent import Agent as DBAgent

    rows = (
        db.query(DBAgent.agent_key, DBAgent.name, DBAgent.output_schema_key)
        .filter(DBAgent.is_active == True)  # noqa: E712
        .filter(DBAgent.output_schema_key.isnot(None))
        .filter(DBAgent.output_schema_key != "")
        .order_by(DBAgent.agent_key.asc())
        .all()
    )

    unresolved: List[str] = []
    for agent_key, name, output_schema_key in rows:
        if not _resolve_output_schema(str(output_schema_key)):
            unresolved.append(
                f"{agent_key} ({name}) -> {output_schema_key}"
            )

    if unresolved:
        details = "; ".join(unresolved)
        raise RuntimeError(
            "Found active agents with unknown output schemas in agents table: "
            f"{details}"
        )


@dataclass(eq=False)
class CatalogAgent(StablePromptAgent):
    """SDK agent built from an agents-table row.

    Tools read the running agent's identity through ``ToolContext.agent``,
    which is a clone whenever the run's starting agent is cloned (Sentry's
    runner wrappers clone it). ``Agent.clone()`` keeps only dataclass fields,
    so that identity (and ``run_developer_context`` via ``StablePromptAgent``)
    is declared here. ``eq=False`` keeps the SDK's equality.
    """

    agent_key: str | None = None
    execution_receipt: dict[str, Any] | None = None
    authenticated_groups: tuple[str, ...] = ()


def _create_db_agent(db_agent: Any, *, execution_snapshot=None, resolved_profile=None,
                     _benchmark_slot: str | None = None, **kwargs: Any) -> Optional[Agent]:
    """Create an agent from a row in the unified agents table."""
    system_snapshot = None
    if execution_snapshot is None and getattr(db_agent, "visibility", None) == "system":
        from src.lib.benchmarks.source_revisions import active_system_source
        from src.lib.benchmarks.system_snapshot import authorized_system_snapshot_row

        system_snapshot = active_system_source(db_agent.agent_key)
        if system_snapshot is not None:
            if any(key in kwargs for key in (
                "model_temperature_override", "tool_ids", "tool_ids_override",
                "output_schema_key", "output_schema_override", "output_contract",
            )):
                raise ValueError("Frozen system settings cannot be overridden outside model routes")
            db_agent = authorized_system_snapshot_row(
                db_agent, system_snapshot, active_groups=kwargs.get("authenticated_groups", []),
            )
    if execution_snapshot is not None:
        from src.schemas.agent_execution_revision import AgentExecutionSnapshot

        execution_snapshot = AgentExecutionSnapshot.model_validate(
            execution_snapshot.model_dump(mode="json")
        )
        from src.lib.agent_studio.domain_output_contract import require_no_output_without_builder_tools

        require_no_output_without_builder_tools(execution_snapshot.output_contract, execution_snapshot.tool_ids)
        if any(
            key in kwargs
            for key in (
                "model_id_override", "model_temperature_override",
                "model_reasoning_override", "model_provider_override",
                "tool_ids", "tool_ids_override", "output_schema_key", "output_schema_override",
                "output_contract", "class_key", "generic_profile_ref", "profile_id",
            )
        ):
            raise ValueError("Pinned execution settings cannot be overridden")
        # Read only presentation/identity from the live row. Every execution
        # setting below comes from the validated immutable snapshot.
        db_agent = SimpleNamespace(
            name=db_agent.name,
            agent_key=db_agent.agent_key,
            visibility=db_agent.visibility,
            category=getattr(db_agent, "category", None),
            **execution_snapshot.model_dump(),
            output_schema_key=execution_snapshot.output_contract.output_schema_key,
        )
    if _benchmark_slot is not None:
        from src.lib.benchmarks.source_revisions import require_benchmark_source
        from src.lib.openai_agents.benchmark_routing import active_benchmark_route

        source = require_benchmark_source(_benchmark_slot, db_agent.agent_key)
        experimental_route = active_benchmark_route(_benchmark_slot)
        if (execution_snapshot is None or experimental_route is None
                or source.fingerprint != execution_snapshot.fingerprint()):
            raise ValueError("Benchmark model routing requires its exact authorized source revision")
        # Only the experiment's three route dimensions vary. Never rewrite the
        # saved snapshot or describe the resulting model as its original model.
        kwargs.update(model_id_override=experimental_route.model,
                      model_provider_override=experimental_route.provider,
                      model_reasoning_override=experimental_route.reasoning_effort,
                      benchmark_route_slot=_benchmark_slot)
    visibility = str(getattr(db_agent, "visibility", "") or "").strip()
    if visibility == "system":
        require_canonical_agent_identity(
            getattr(db_agent, "agent_key", None),
            field_name="System agent key",
        )
    elif execution_snapshot is None:
        parent_key = (
            getattr(db_agent, "template_source", None)
            or getattr(db_agent, "group_rules_component", None)
        )
        require_canonical_agent_identity(
            parent_key,
            field_name=(
                f"Custom agent '{getattr(db_agent, 'agent_key', '')}' template parent"
            ),
        )

    from src.lib.openai_agents.guardrails import (
        ToolCallTracker,
        create_tool_required_output_guardrail,
    )
    from src.lib.openai_agents.config import (
        PromptCacheIdentity,
        get_model_for_agent,
        get_stable_prompts_layout_u_enabled,
        build_model_settings,
        normalize_reasoning_effort,
        resolve_model_provider,
    )

    runtime_kwargs = dict(kwargs)
    base_tool_ids = list(getattr(db_agent, "tool_ids", []) or [])
    raw_group_tool_policy = getattr(db_agent, "group_tool_policy", {}) or {}
    group_tool_resolution = resolve_group_tool_policy(
        base_tool_ids,
        raw_group_tool_policy,
        runtime_kwargs.get("authenticated_groups"),
    )
    requested_tool_ids = group_tool_resolution.tool_ids
    group_tool_audit = group_tool_resolution.audit_metadata()
    # An extraction agent never runs with identity-lookup tools (pinned and restored
    # revisions included); it is refused until re-saved without them.
    from src.lib.packages.tool_roles import require_no_identity_lookup_on_extraction, require_validator_tool_boundary

    require_no_identity_lookup_on_extraction(
        requested_tool_ids,
        output_state=(
            execution_snapshot.output_contract.output_state if execution_snapshot is not None else None
        ),
        output_schema_key=(
            execution_snapshot.output_contract.output_schema_key if execution_snapshot is not None else None
        ),
        agent_label=f"Agent '{db_agent.agent_key}'",
    )
    require_validator_tool_boundary(requested_tool_ids, output_schema_key=execution_snapshot.output_contract.output_schema_key if execution_snapshot is not None else getattr(db_agent, "output_schema_key", None), agent_label=f"Agent '{db_agent.agent_key}'")
    if raw_group_tool_policy.get("rules"):
        logger.info(
            "Resolved group-scoped tools for agent '%s': base=%s added=%s denied=%s",
            db_agent.agent_key,
            group_tool_audit["base_tool_ids"],
            group_tool_audit["added_tool_ids"],
            group_tool_audit["denied_tool_ids"],
            extra={
                "agent_key": str(db_agent.agent_key),
                "active_group_ids": group_tool_audit["active_group_ids"],
            },
        )
    canonical_tool_ids = _canonical_tool_ids(requested_tool_ids)
    canonical_tool_id_set = set(canonical_tool_ids)
    uses_runtime_formatter_tools = bool(
        canonical_tool_id_set & _OUTPUT_FORMATTER_RUNTIME_TOOL_ID_SET
    )

    # Resolve output schema override when present.
    output_schema_key = getattr(db_agent, "output_schema_key", None)
    output_schema: Optional[Any] = None
    if output_schema_key:
        output_schema = _resolve_output_schema(output_schema_key)
        if output_schema is None:
            raise ValueError(
                f"Unknown output schema '{output_schema_key}' for agent '{db_agent.agent_key}'"
            )
    if system_snapshot is not None:
        from src.lib.benchmarks.frozen_flow import thaw_json

        current_schema = output_schema.model_json_schema() if output_schema is not None else None
        if current_schema != thaw_json(system_snapshot.output_schema_definition):
            raise ValueError("System output schema changed after benchmark preparation")
    # Resolve tools from explicit binding metadata (no runtime fallbacks).
    output_guardrails: List[Any] = []
    if requested_tool_ids:
        tool_tracker: Optional[ToolCallTracker] = None
        has_document_tools = bool(set(canonical_tool_ids) & DOCUMENT_TOOL_IDS)
        required_package_specs = _required_package_tool_call_specs(canonical_tool_ids)

        if has_document_tools or required_package_specs:
            tool_tracker = ToolCallTracker()

        if has_document_tools:
            assert tool_tracker is not None
            output_guardrails.append(
                create_tool_required_output_guardrail(
                    tracker=tool_tracker,
                    minimum_calls=1,
                    error_message=(
                        "You must search or read the document before answering. "
                        "Use search_document, read_section, or read_subsection first."
                    ),
                )
            )
        elif required_package_specs:
            assert tool_tracker is not None
            required_spec = required_package_specs[0]
            guardrail_message = str(required_spec.get("guardrail_message") or "").strip()
            if not guardrail_message:
                raise ValueError(
                    "Package required_tool_call metadata must declare guardrail_message "
                    f"for tool '{required_spec['tool_id']}'."
                )
            output_guardrails.append(
                create_tool_required_output_guardrail(
                    tracker=tool_tracker,
                    minimum_calls=1,
                    error_message=guardrail_message,
                )
            )
        execution_context = _build_tool_execution_context(
            runtime_kwargs,
            tool_tracker=tool_tracker,
        )
        tools = resolve_tools(requested_tool_ids, execution_context)
    else:
        tools = []

    static_note_layers: List[PromptLayer] = []
    if "record_evidence" in canonical_tool_id_set:
        static_note_layers.append(
            make_static_runtime_layer(
                layer_id=f"{db_agent.agent_key}:core_generated:record_evidence_rules",
                title="Evidence verification runtime contract",
                content=_RECORD_EVIDENCE_RUNTIME_NOTE,
                provenance="backend_static",
                source_ref="src.lib.agent_studio.catalog_service:_RECORD_EVIDENCE_RUNTIME_NOTE",
            )
        )

    if system_snapshot is not None:
        from src.lib.benchmarks.system_snapshot import system_runtime_prompt

        prompt_bundle = system_runtime_prompt(system_snapshot, _build_runtime_context(
            runtime_kwargs=runtime_kwargs, canonical_tool_ids=canonical_tool_ids,
        ))
    elif execution_snapshot is not None:
        from src.lib.agent_studio.execution_snapshot import saved_runtime_prompt_bundle

        runtime_context = _build_runtime_context(
            runtime_kwargs=runtime_kwargs, canonical_tool_ids=canonical_tool_ids
        )
        if "get_agent_contract" in canonical_tool_id_set:
            from src.lib.agent_contracts import custom_agent_contract_runtime_note

            static_note_layers.append(
                make_static_runtime_layer(
                    layer_id=f"{db_agent.agent_key}:core_generated:agent_contract_note",
                    title="Custom agent contract runtime note",
                    content=custom_agent_contract_runtime_note(str(db_agent.agent_key)),
                    provenance="backend_generated",
                    source_ref="src.lib.agent_contracts:custom_agent_contract_runtime_note",
                )
            )
        if execution_snapshot.output_contract.output_mode == "profile_bound_generic":
            from src.lib.agent_studio.profile_tools import configure_profile_tools, profile_runtime_instruction

            if resolved_profile is None:
                raise ValueError("Profile-bound execution requires its authorized immutable profile")
            resolved_profile.require_receipt(execution_snapshot.output_contract.generic_profile_ref.model_dump(mode="json"))
            tools = configure_profile_tools(tools, resolved_profile)
            static_note_layers.append(
                make_static_runtime_layer(
                    layer_id=f"{db_agent.agent_key}:core_generated:profile_contract_note",
                    title="Profile-bound extraction contract",
                    content=profile_runtime_instruction(resolved_profile),
                    provenance="backend_generated",
                    source_ref="src.lib.agent_studio.profile_tools:profile_runtime_instruction",
                )
            )

        prompt_bundle = saved_runtime_prompt_bundle(
            execution_snapshot,
            active_groups=runtime_kwargs.get("active_groups", []) or [],
            runtime_context=runtime_context,
        )
    else:
        prompt_bundle = _build_runtime_instructions(
            db_agent=db_agent,
            runtime_kwargs=runtime_kwargs,
            canonical_tool_ids=canonical_tool_ids,
        )

    if static_note_layers and isinstance(prompt_bundle, PromptLayerBundle):
        prompt_bundle = append_static_layers_to_bundle(prompt_bundle, static_note_layers)
        extra_static_notes: List[str] = []
    else:
        extra_static_notes = [layer.content for layer in static_note_layers if layer.content]

    static_prefix = prompt_bundle.static_prefix()
    runtime_suffix = prompt_bundle.runtime_suffix()
    static_instructions = "\n\n".join(
        part.strip() for part in (static_prefix, *extra_static_notes) if part and part.strip()
    )
    if get_stable_prompts_layout_u_enabled():
        instructions = static_instructions
        run_developer_context = runtime_suffix.strip() or None
    else:
        instructions = "\n\n".join(
            part.strip()
            for part in (prompt_bundle.render(), *extra_static_notes)
            if part and part.strip()
        )
        run_developer_context = None

    model_id_override = str(kwargs.get("model_id_override") or "").strip()
    from src.lib.config.models_loader import resolve_model_id

    # Settings, provider, the agent-config event and every record name the model actually
    # requested: a replaced saved or override id is its current catalog entry (ALL-1708).
    effective_model_id = resolve_model_id(model_id_override or db_agent.model_id)
    if "model_temperature_override" in kwargs:
        effective_temperature = kwargs.get("model_temperature_override")
    else:
        effective_temperature = db_agent.model_temperature
    raw_reasoning = kwargs.get("model_reasoning_override", db_agent.model_reasoning)
    reasoning_effort = normalize_reasoning_effort(raw_reasoning)
    if raw_reasoning and reasoning_effort is None:
        logger.warning(
            "[CatalogService] Ignoring invalid reasoning level '%s' for agent '%s'",
            raw_reasoning,
            db_agent.agent_key,
        )

    model_provider_override = str(kwargs.get("model_provider_override") or "").strip() or None
    model_provider = (
        resolve_model_provider(
            effective_model_id,
            provider_override=model_provider_override,
        )
        if model_provider_override is not None
        else resolve_model_provider(effective_model_id)
    )

    model_settings = build_model_settings(
        model=effective_model_id,
        temperature=effective_temperature,
        reasoning_effort=reasoning_effort,
        tool_choice="auto" if tools else None,
        parallel_tool_calls=not uses_runtime_formatter_tools,
        verbosity="low"
        if (output_schema is None and bool(canonical_tool_id_set & DOCUMENT_TOOL_IDS))
        else None,
        provider_override=model_provider,
        prompt_cache=PromptCacheIdentity(
            agent_key=str(db_agent.agent_key),
            static_prompt=static_instructions or static_prefix,
        ),
    )

    runtime_agent = CatalogAgent(
        name=db_agent.name,
        instructions=instructions,
        model=get_model_for_agent(effective_model_id, provider_override=model_provider),
        model_settings=model_settings,
        tools=tools,
        output_type=output_schema,
        output_guardrails=output_guardrails,
        run_developer_context=run_developer_context,
    )
    if uses_runtime_formatter_tools:
        # Packaged formatters and custom agents built from them end the run once
        # the file is saved or chat output delivered; callers read the runtime
        # receipt, not a closing message (ALL-1496).
        from src.lib.openai_agents.tools.output_formatter_tools import (
            formatter_completion_tool_use_behavior,
        )

        runtime_agent.tool_use_behavior = formatter_completion_tool_use_behavior
    benchmark_route_slot = str(kwargs.get("benchmark_route_slot") or "").strip()
    if benchmark_route_slot:
        from src.lib.openai_agents.benchmark_routing import attach_benchmark_route

        attach_benchmark_route(runtime_agent, benchmark_route_slot)
    runtime_agent.agent_key = str(db_agent.agent_key)
    # Retain only reconstructible, non-credential constructor inputs. A later
    # targeted review reauthorizes the saved agent and compares its full contract.
    from src.lib.validation_review.extractor_phase import reconstruction_context
    runtime_agent.review_reconstruction_context = reconstruction_context(runtime_kwargs)
    from src.lib.observability.cost_context import agent_identity, attach_agent_cost_identity
    cost_identity = agent_identity(
        str(db_agent.agent_key), str(db_agent.name), getattr(db_agent, "category", None),
        execution_snapshot.fingerprint() if execution_snapshot is not None else
        prompt_bundle.hash,
    )
    cost_identity["provider"] = model_provider
    if runtime_kwargs.get("cost_node_id"):
        cost_identity["node_id"] = str(runtime_kwargs["cost_node_id"])
    attach_agent_cost_identity(runtime_agent, cost_identity)
    runtime_agent.cost_boundary = {
        "document_id": runtime_kwargs.get("document_id"),
        "user_id": runtime_kwargs.get("user_id"),
    }
    runtime_agent.generic_profile = resolved_profile
    runtime_agent.group_tool_exposure = group_tool_audit
    runtime_agent.authenticated_groups = tuple(
        group_tool_resolution.active_group_ids
    )
    if execution_snapshot is not None:
        from copy import deepcopy

        runtime_agent.execution_snapshot_fingerprint = execution_snapshot.fingerprint()
        runtime_agent.output_contract = execution_snapshot.output_contract.model_dump(mode="json")
        runtime_agent.curation_metadata = deepcopy(execution_snapshot.curation)
        runtime_agent.curation = deepcopy(execution_snapshot.curation)
        runtime_agent.structured_finalization = deepcopy(execution_snapshot.structured_finalization)
    elif system_snapshot is not None:
        from src.lib.benchmarks.frozen_flow import thaw_json

        runtime_agent.curation_metadata = thaw_json(system_snapshot.curation_metadata)
        runtime_agent.curation = thaw_json(system_snapshot.curation_metadata)
        runtime_agent.structured_finalization = thaw_json(system_snapshot.structured_finalization)
    else:
        _attach_live_curation_metadata(runtime_agent, db_agent, output_schema)
    prompt_run_id = set_pending_prompts(
        runtime_agent.name,
        # Saved manifests are the prompt evidence for a pin. Resolving active
        # PromptTemplate rows here would mislabel historical bytes as today's.
        [] if execution_snapshot is not None or system_snapshot is not None else list(prompt_templates_for_bundle(prompt_bundle)),
        effective_prompt_hash=prompt_bundle.hash,
        layer_manifest=prompt_bundle.to_manifest(),
    )
    bind_prompt_run(runtime_agent, prompt_run_id)

    from src.lib.openai_agents.langfuse_client import log_agent_config

    log_agent_config(
        agent_name=str(db_agent.name),
        instructions=instructions,
        model=str(effective_model_id),
        tools=canonical_tool_ids,
        model_settings={
            "temperature": effective_temperature,
            "reasoning": reasoning_effort,
        },
        metadata={
            "agent_key": str(db_agent.agent_key),
            "effective_prompt_hash": prompt_bundle.hash,
            "group_tool_exposure": group_tool_audit,
        },
        run_developer_context=run_developer_context,
    )
    return runtime_agent


def _attach_live_curation_metadata(runtime_agent, db_agent, output_schema):
    """Resolve deployment-owned metadata only for unpinned/system execution."""
    try:
        from src.lib.config.agent_loader import get_agent_by_folder, get_agent_definition

        agent_definition = get_agent_definition(str(db_agent.agent_key))
        if agent_definition is None:
            agent_definition = get_agent_by_folder(str(db_agent.agent_key))

        curation_definition = (
            agent_definition
            if _launchable_curation_metadata_from_definition(agent_definition) is not None
            else _inherited_curation_definition_for_db_agent(db_agent)
        )
        curation_metadata = _curation_metadata_from_definition(curation_definition)
        if curation_metadata is not None:
            runtime_agent.curation_metadata = dict(curation_metadata)
            runtime_agent.curation = dict(curation_metadata)

        structured_definition = agent_definition
        if structured_definition is None:
            for candidate_key in (
                getattr(db_agent, "template_source", None),
                getattr(db_agent, "group_rules_component", None),
            ):
                candidate_text = str(candidate_key or "")
                structured_definition = (
                    get_agent_definition(candidate_text)
                    or get_agent_by_folder(candidate_text)
                )
                if structured_definition is not None:
                    break
        structured_finalization = getattr(
            structured_definition,
            "structured_finalization",
            None,
        )
        if output_schema is not None and isinstance(structured_finalization, dict):
            runtime_agent.structured_finalization = dict(structured_finalization)
    except Exception:
        logger.debug(
            "Unable to attach structured finalization metadata for agent '%s'",
            getattr(db_agent, "agent_key", None),
            exc_info=True,
        )


class AgentRuntimeUnavailable(RuntimeError):
    """The configured agent cannot be retrieved because its runtime store failed."""


class SavedToolUnavailable(ValueError):
    """Current tool policy denies execution of a tool in the saved revision."""


def authorized_revision_tool_ids(db, saved, active_group_ids: list[str] | None) -> list[str]:
    """Apply the pinned execution path's group selection and current database tool policy."""
    from sqlalchemy import select
    from src.models.sql.tool_policy import ToolPolicy

    selected = resolve_group_tool_policy(saved.tool_ids, saved.group_tool_policy, active_group_ids).tool_ids
    if selected:
        executable = db.scalars(select(ToolPolicy.tool_key).where(
            ToolPolicy.tool_key.in_(selected), ToolPolicy.allow_execute.is_(True)))
        if set(selected).difference(executable):
            raise SavedToolUnavailable("A saved tool is no longer available for execution")
    return selected


def _get_db_agent_row(agent_id: str, kwargs: Dict[str, Any]) -> Optional[Any]:
    """Look up an active agent row by key from the unified agents table."""
    from sqlalchemy.exc import OperationalError, TimeoutError as DatabaseTimeoutError
    from src.models.sql.database import SessionLocal
    from src.lib.agent_studio.agent_service import get_agent_by_key

    db_user_id = _coerce_db_user_id(kwargs.get("db_user_id"))
    if db_user_id is None:
        db_user_id = _coerce_db_user_id(kwargs.get("user_id"))

    db = SessionLocal()
    try:
        row = get_agent_by_key(
            db,
            agent_id,
            user_id=db_user_id,
            active_group_ids=list(kwargs.get("authenticated_groups", []) or []),
        )
        if row is not None and agent_id.startswith("ca_"):
            from src.lib.agent_studio.custom_agent_service import saved_export_metadata
            row._saved_export_metadata = saved_export_metadata(row)
        return row
    except (OperationalError, DatabaseTimeoutError) as exc:
        # Do not turn an outage into an absent/unauthorized agent, or log raw SQL.
        raise AgentRuntimeUnavailable("Agent runtime lookup is temporarily unavailable") from exc
    finally:
        db.close()


def _resolve_system_agent_definition(agent_key: str) -> Optional[Any]:
    """Return the loaded AgentDefinition whose canonical system key matches ``agent_key``."""
    from src.lib.config.agent_loader import load_agent_definitions

    normalized_key = str(agent_key or "").strip()
    if not normalized_key:
        return None
    try:
        definitions = load_agent_definitions()
    except Exception:
        return None
    for agent_def in definitions.values():
        if canonical_system_agent_key(agent_def) == normalized_key:
            return agent_def
    return None


def resolve_system_validator_fast_path_authorization(
    agent_key: str,
    *,
    authenticated_groups: Optional[Sequence[str]] = None,
    user_id: Any = None,
    supported_prompt_source_file: Optional[str] = None,
    supported_prompt_content_hash: Optional[str] = None,
    supported_group_rule_source_files: Optional[Mapping[str, str]] = None,
    supported_group_rule_content_hashes: Optional[Mapping[str, str]] = None,
) -> tuple[bool, frozenset[str], Optional[str]]:
    """Verify runtime DB authorization, active status, canonical prompt provenance, and allowed tools.

    Returns ``(authorized, allowed_tool_ids, deny_reason)``. Any unauthorized,
    inactive, non-system, prompt-overridden, file-backed-overridden, or
    unproven-provenance validator returns ``(False, frozenset(), reason)`` so
    the caller bypasses fast-path cleanly without running on-demand prefetch
    or screening.
    """
    from src.lib.prompts.context import get_prompt_override

    active_groups = tuple(
        dict.fromkeys(
            str(group).strip().upper()
            for group in (authenticated_groups or ())
            if isinstance(group, str) and group.strip()
        )
    )

    override = get_prompt_override()
    if override is not None and override.agent_name == agent_key:
        if str(override.content or "").strip():
            return False, frozenset(), "active_prompt_override"
        group_map = override.group_overrides or {}
        if any(
            str(group_map.get(group) or "").strip()
            for group in active_groups
        ):
            return False, frozenset(), "active_group_prompt_override"

    try:
        db_agent = _get_db_agent_row(
            agent_key,
            {
                "authenticated_groups": list(authenticated_groups or ()),
                "user_id": user_id,
            },
        )
    except AgentRuntimeUnavailable:
        try:
            from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error

            report_runtime_exception(
                sanitized_runtime_error("Validator fast-path authorization database lookup failed"),
                component="validation_fast_path",
                operation="validator_fast_path_authorization_failed",
                level="warning",
                include_request=False,
            )
        except Exception:
            logger.warning(
                "Failed to report validator fast-path authorization database outage",
                extra={"sentry_skip_event": True},
            )
        return False, frozenset(), "agent_runtime_unavailable"

    if db_agent is None:
        return False, frozenset(), "agent_unauthorized_or_inactive"

    if str(getattr(db_agent, "visibility", "") or "").strip() != "system":
        return False, frozenset(), "non_system_validator_agent"

    db_group_overrides = getattr(db_agent, "group_prompt_overrides", None) or {}
    if isinstance(db_group_overrides, dict):
        if any(
            isinstance(val, str) and val.strip()
            for key, val in db_group_overrides.items()
            if not active_groups or str(key).strip().upper() in active_groups
        ):
            return False, frozenset(), "active_group_prompt_override"

    from src.lib.config.agent_sources import prompt_content_hash
    from src.lib.prompts import cache as prompt_cache

    if not prompt_cache.is_initialized():
        return False, frozenset(), "prompt_cache_unavailable"

    agent_def = _resolve_system_agent_definition(agent_key)
    owner_package_id = getattr(agent_def, "package_id", None) if agent_def is not None else None
    if agent_def is None or not owner_package_id:
        return False, frozenset(), "agent_provenance_unavailable"

    bundle_prompt = getattr(agent_def, "prompt_provenance", None)
    if (
        bundle_prompt is None
        or not getattr(bundle_prompt, "source_file", None)
        or not getattr(bundle_prompt, "content_hash", None)
    ):
        return False, frozenset(), "prompt_provenance_unavailable"
    if getattr(bundle_prompt, "package_id", None) != owner_package_id:
        return False, frozenset(), "file_backed_prompt_override_active"
    if (
        supported_prompt_source_file is not None
        and bundle_prompt.source_file != supported_prompt_source_file
    ):
        return False, frozenset(), "unsupported_prompt_source_active"
    if (
        supported_prompt_content_hash is not None
        and bundle_prompt.content_hash != supported_prompt_content_hash
    ):
        return False, frozenset(), "prompt_provenance_mismatch"

    sys_prompt = prompt_cache.get_prompt_optional(agent_key, prompt_type="system")
    if sys_prompt is None:
        return False, frozenset(), "system_prompt_template_missing"
    cached_sys_source = getattr(sys_prompt, "source_file", None)
    if not cached_sys_source:
        return False, frozenset(), "custom_prompt_template_active"
    if cached_sys_source != bundle_prompt.source_file:
        return False, frozenset(), "prompt_provenance_mismatch"
    cached_sys_content = getattr(sys_prompt, "content", None)
    if (
        not isinstance(cached_sys_content, str)
        or not cached_sys_content
        or prompt_content_hash(cached_sys_content) != bundle_prompt.content_hash
    ):
        return False, frozenset(), "prompt_provenance_mismatch"

    supported_group_map = (
        {
            str(group).strip().upper(): str(source_file)
            for group, source_file in supported_group_rule_source_files.items()
            if str(group).strip()
        }
        if supported_group_rule_source_files is not None
        else None
    )
    supported_group_hash_map = (
        {
            str(group).strip().upper(): str(content_hash)
            for group, content_hash in supported_group_rule_content_hashes.items()
            if str(group).strip()
        }
        if supported_group_rule_content_hashes is not None
        else None
    )
    group_rules_enabled = bool(getattr(db_agent, "group_rules_enabled", False))
    if not group_rules_enabled:
        if supported_group_map is not None and any(
            group in supported_group_map for group in active_groups
        ):
            return False, frozenset(), "group_rules_setting_mismatch"
    else:
        bundle_group_provenances = getattr(agent_def, "group_rule_provenances", None) or {}
        for group in active_groups:
            bundle_grp = bundle_group_provenances.get(group)
            grp_prompt = prompt_cache.get_prompt_optional(
                agent_key, prompt_type="group_rules", group_id=group
            )
            if bundle_grp is None:
                if grp_prompt is not None:
                    if not getattr(grp_prompt, "source_file", None):
                        return False, frozenset(), "custom_group_prompt_template_active"
                    return False, frozenset(), "group_rule_provenance_mismatch"
                if supported_group_map is not None and group in supported_group_map:
                    return False, frozenset(), "group_rule_provenance_mismatch"
                continue

            if (
                not getattr(bundle_grp, "source_file", None)
                or not getattr(bundle_grp, "content_hash", None)
            ):
                return False, frozenset(), "group_rule_provenance_unavailable"
            if getattr(bundle_grp, "package_id", None) != owner_package_id:
                return False, frozenset(), "file_backed_group_rule_override_active"
            if (
                supported_group_map is not None
                and supported_group_map.get(group) != bundle_grp.source_file
            ):
                return False, frozenset(), "unsupported_group_rule_source_active"
            if (
                supported_group_hash_map is not None
                and supported_group_hash_map.get(group) != bundle_grp.content_hash
            ):
                return False, frozenset(), "group_rule_provenance_mismatch"
            if grp_prompt is None:
                return False, frozenset(), "group_rule_provenance_mismatch"
            cached_grp_source = getattr(grp_prompt, "source_file", None)
            if not cached_grp_source:
                return False, frozenset(), "custom_group_prompt_template_active"
            if cached_grp_source != bundle_grp.source_file:
                return False, frozenset(), "group_rule_provenance_mismatch"
            cached_grp_content = getattr(grp_prompt, "content", None)
            if (
                not isinstance(cached_grp_content, str)
                or not cached_grp_content
                or prompt_content_hash(cached_grp_content) != bundle_grp.content_hash
            ):
                return False, frozenset(), "group_rule_provenance_mismatch"

    base_tool_ids = [
        str(tool_id).strip()
        for tool_id in (getattr(db_agent, "tool_ids", None) or ())
        if isinstance(tool_id, str) and tool_id.strip()
    ]
    raw_group_tool_policy = getattr(db_agent, "group_tool_policy", {}) or {}
    group_tool_resolution = resolve_group_tool_policy(
        base_tool_ids,
        raw_group_tool_policy,
        list(authenticated_groups or ()),
    )
    authorized_tools = frozenset(
        str(tool_id).strip()
        for tool_id in group_tool_resolution.tool_ids
        if isinstance(tool_id, str) and tool_id.strip()
    )
    return True, authorized_tools, None


def get_agent_by_id(agent_id: str, **kwargs: Any) -> Agent:
    """Create an agent by ID using the unified agents table only."""
    if "_benchmark_slot" in kwargs:
        raise ValueError("Use the explicit benchmark source construction boundary")
    if agent_id.startswith("ca_") or "execution_revision_id" in kwargs:
        return _get_pinned_agent_by_id(agent_id, **kwargs)
    db_agent = _get_db_agent_row(agent_id, kwargs)
    if db_agent is None:
        raise ValueError(
            f"Unknown agent_id: {agent_id}. "
            "Agent must exist in the unified agents table."
        )

    built = _create_db_agent(db_agent, **kwargs)
    if built is None:
        raise ValueError(
            f"Agent '{agent_id}' exists but could not be built from unified spec. "
            "Check unified runtime spec fields."
        )

    return built


def get_benchmark_agent_by_id(agent_id: str, *, benchmark_slot: str, **kwargs: Any) -> Agent:
    """Reauthorize an immutable source, then apply its server-owned cell route.

    execution_receipt identifies the source revision; benchmark_requested_*
    and the durable cell/ledger identify the experimental model actually used.
    Ordinary pinned construction continues to reject all setting overrides.
    """
    from src.lib.benchmarks.source_revisions import require_benchmark_source
    from src.lib.openai_agents.benchmark_routing import active_benchmark_route

    source = require_benchmark_source(benchmark_slot, agent_id)
    if active_benchmark_route(benchmark_slot) is None:
        raise ValueError("Benchmark source construction requires an active frozen model route")
    if any(key in kwargs for key in ("execution_revision_id", "execution_receipt", "_benchmark_slot")):
        raise ValueError("Benchmark source identity is selected only by the frozen cell")
    return _get_pinned_agent_by_id(
        agent_id, execution_revision_id=str(source.agent_revision_id),
        execution_receipt=source.model_dump(mode="json"), _benchmark_slot=benchmark_slot, **kwargs,
    )


def _get_pinned_agent_by_id(agent_id: str, *, _benchmark_slot: str | None = None, **kwargs: Any) -> Agent:
    """Authorize a pin against current visibility and saved group restrictions."""
    from uuid import UUID
    from sqlalchemy import select
    from src.models.sql.agent import Agent as DBAgent
    from src.models.sql.database import SessionLocal
    from src.lib.agent_studio.execution_revision_service import get_execution_revision
    from src.schemas.agent_execution_revision import AgentExecutionReceipt

    expected_receipt = kwargs.pop("execution_receipt", None)
    has_explicit_pin = "execution_revision_id" in kwargs
    revision_id = UUID(str(kwargs.pop("execution_revision_id"))) if has_explicit_pin else None
    user_id = _coerce_db_user_id(kwargs.get("db_user_id"))
    if user_id is None:
        user_id = _coerce_db_user_id(kwargs.get("user_id"))
    if user_id is None:
        raise ValueError("Authenticated user is required for pinned execution")
    with SessionLocal() as db:
        head = db.execute(select(DBAgent).where(DBAgent.agent_key == agent_id)).scalar_one_or_none()
        if head is None:
            raise ValueError("Executable agent revision not found")
        if not has_explicit_pin:
            if not head.is_active:
                raise ValueError("Custom agent is archived")
            revision_id = head.execution_revision_id
            if revision_id is None:
                raise ValueError("Custom agent has no saved executable configuration")
        revision, saved = get_execution_revision(
            db, head.id, revision_id, user_id,
            active_group_ids=list(kwargs.get("authenticated_groups", []) or []),
        )
        receipt = AgentExecutionReceipt(
            agent_id=head.id, agent_key=head.agent_key, agent_revision_id=revision.id,
            revision=revision.revision, fingerprint=revision.fingerprint,
            output_contract=saved.output_contract,
        )
        if expected_receipt is not None and AgentExecutionReceipt.model_validate(expected_receipt) != receipt:
            raise ValueError("Executable agent receipt does not match the authorized revision")
        authorized_revision_tool_ids(db, saved, kwargs.get("authenticated_groups"))
        resolved_profile = None
        if saved.output_contract.generic_profile_ref is not None:
            from src.lib.agent_studio.execution_revision_service import get_execution_profile_revision
            from src.lib.agent_studio.profile_conformance import ResolvedGenericProfile
            from src.schemas.generic_extraction_profile import normalize_profile_contract

            pin = saved.output_contract.generic_profile_ref
            profile_revision = get_execution_profile_revision(
                db, head.id, revision.id, user_id,
                active_group_ids=list(kwargs.get("authenticated_groups") or []),
            )
            resolved_profile = ResolvedGenericProfile(pin, normalize_profile_contract(profile_revision.contract))

    # Binding resolution opens a fresh policy session. Release the revision read first.
    built = _create_db_agent(head, execution_snapshot=saved, resolved_profile=resolved_profile,
                             _benchmark_slot=_benchmark_slot, **kwargs)
    if built is None:
        raise ValueError("Executable agent revision could not be built")
    built.execution_revision_id = str(receipt.agent_revision_id)
    built.execution_revision = receipt.revision
    built.execution_receipt = receipt.model_dump(mode="json")
    return built


def _merge_registry_required_params(
    agent_id: str,
    *,
    required_params: List[str],
    requires_document: bool,
) -> tuple[List[str], bool]:
    """Merge config-owned runtime requirements for shipped agents into DB metadata."""

    registry_entry = AGENT_REGISTRY.get(agent_id) or {}
    merged_required_params: List[str] = []
    seen_params: set[str] = set()

    for value in [*required_params, *(registry_entry.get("required_params", []) or [])]:
        normalized = str(value or "").strip()
        if not normalized or normalized in seen_params:
            continue
        seen_params.add(normalized)
        merged_required_params.append(normalized)

    merged_requires_document = bool(
        requires_document
        or registry_entry.get("requires_document", False)
        or "document_id" in merged_required_params
    )

    return merged_required_params, merged_requires_document


def _curation_metadata_from_definition(agent_definition: Any) -> Dict[str, Any] | None:
    curation = getattr(agent_definition, "curation", None)
    if curation is None:
        return None
    metadata = {
        "adapter_key": getattr(curation, "adapter_key", None),
        "launchable": bool(getattr(curation, "launchable", False)),
    }
    domain_pack_id = str(getattr(curation, "domain_pack_id", "") or "").strip()
    if domain_pack_id:
        metadata["domain_pack_id"] = domain_pack_id
    return metadata


def _launchable_curation_metadata_from_definition(
    agent_definition: Any,
) -> Dict[str, Any] | None:
    metadata = _curation_metadata_from_definition(agent_definition)
    if metadata is None:
        return None
    adapter_key = str(metadata.get("adapter_key") or "").strip()
    if not adapter_key or not bool(metadata.get("launchable", False)):
        return None
    return metadata


def _tool_ids_include_builder_finalizer(tool_ids: List[str]) -> bool:
    for tool_id in tool_ids:
        tool_info = TOOL_REGISTRY.get(tool_id)
        if isinstance(tool_info, dict) and bool(tool_info.get("builder_finalization")):
            return True
    return False


def _inherited_curation_definition_for_db_agent(db_agent: Any) -> Any | None:
    canonical_tool_ids = _canonical_tool_ids(list(getattr(db_agent, "tool_ids", []) or []))
    operates_on_document = "document_id" in _required_context_for_tool_ids(canonical_tool_ids)
    if not operates_on_document or not _tool_ids_include_builder_finalizer(canonical_tool_ids):
        return None

    for candidate_key in (
        getattr(db_agent, "template_source", None),
        getattr(db_agent, "group_rules_component", None),
    ):
        normalized_candidate = str(candidate_key or "").strip()
        if not normalized_candidate:
            continue
        normalized_candidate = require_canonical_agent_identity(
            normalized_candidate,
            field_name=f"Custom agent '{db_agent.agent_key}' template parent",
        )
        inherited_definition = get_agent_definition(normalized_candidate)
        if inherited_definition is None:
            inherited_definition = get_agent_by_folder(normalized_candidate)
        inherited_curation = getattr(inherited_definition, "curation", None)
        if (
            inherited_curation is not None
            and inherited_curation.launchable
            and str(getattr(inherited_curation, "adapter_key", "") or "").strip()
        ):
            return inherited_definition
    return None


def get_agent_metadata(agent_id: str, **kwargs: Any) -> Dict[str, Any]:
    """Get metadata about a unified agent (display name, requirements, etc.).

    Args:
        agent_id: Unified agent key from `agents.agent_key`.

    Returns:
        Dictionary with agent metadata:
            - agent_id: The agent's catalog ID
            - display_name: Human-readable name
            - requires_document: Whether the agent needs a document context
            - required_params: List of required parameter names

    Raises:
        ValueError: If agent_id is not found in the unified agents table
    """
    require_canonical_agent_identity(agent_id, field_name="Agent ID")

    from src.lib.config.agent_loader import get_agent_definition

    agent_definition = get_agent_definition(agent_id)
    resolved_db_agent = kwargs.pop("_resolved_db_agent", None)
    db_agent = (
        resolved_db_agent
        if resolved_db_agent is not None
        else _get_db_agent_row(agent_id, dict(kwargs))
    )
    curation_definition = (
        agent_definition
        if _launchable_curation_metadata_from_definition(agent_definition) is not None
        else None
    )
    if curation_definition is None and db_agent is not None:
        # The agent has no definition under its own (routing) key. This happens for
        # builder/materializer agents whose routing key differs from their definition
        # agent_id (e.g. gene_expression -> gene_expression_extraction). Such agents
        # legitimately have no output_schema_key -- the builder owns the canonical
        # output -- so an output schema cannot be the signal for "inherits curation".
        # Instead, follow the link the agent record already carries (template_source /
        # group_rules_component) and adopt that definition's curation only when the
        # parent definition explicitly declares itself launchable for curation. This is
        # data-driven (no hard-coded name table) and authoritative, and stays scoped to
        # document-context extraction agents.
        curation_definition = _inherited_curation_definition_for_db_agent(db_agent)

    curation_metadata = _curation_metadata_from_definition(curation_definition)
    if db_agent is not None:
        tool_ids = list(getattr(db_agent, "tool_ids", []) or [])
        required_params = _required_context_for_tool_ids(tool_ids)
        required_params, requires_document = _merge_registry_required_params(
            agent_id,
            required_params=required_params,
            requires_document="document_id" in required_params,
        )
        return {
            "agent_id": agent_id,
            "display_name": db_agent.name,
            **getattr(db_agent, "_saved_export_metadata", {}),
            "agent_revision_id": (
                str(db_agent.execution_revision_id)
                if agent_id.startswith("ca_") and getattr(db_agent, "execution_revision_id", None) else None
            ),
            "description": db_agent.description,
            "category": getattr(db_agent, "category", None)
            or (agent_definition.category if agent_definition is not None else None),
            "subcategory": (
                agent_definition.subcategory if agent_definition is not None else None
            ),
            "requires_document": requires_document,
            "required_params": required_params,
            "output_schema_key": getattr(db_agent, "output_schema_key", None),
            "is_active": bool(getattr(db_agent, "is_active", False)),
            "visibility": getattr(db_agent, "visibility", None),
            "curation": curation_metadata,
            "supervisor": {
                "enabled": bool(getattr(db_agent, "supervisor_enabled", False)),
                "batchable": bool(getattr(db_agent, "supervisor_batchable", False)),
            },
            "frontend": {
                "show_in_palette": bool(getattr(db_agent, "show_in_palette", True)),
            },
            "package_id": (
                agent_definition.package_id
                if agent_definition is not None
                else None
            ),
        }

    if agent_id == "task_input":
        return {
            "agent_id": agent_id,
            "display_name": "Initial Instructions",
            "description": "Define the curator's task that starts the flow",
            "category": "Input",
            "subcategory": "Input",
            "requires_document": False,
            "required_params": [],
            "output_schema_key": None,
            "is_active": True,
            "visibility": "system",
            "curation": None,
            "supervisor": {"enabled": False, "batchable": False},
            "frontend": {"show_in_palette": False},
            "package_id": None,
        }

    if agent_definition is not None:
        return {
            "agent_id": agent_id,
            "display_name": agent_definition.name,
            "description": agent_definition.description,
            "category": agent_definition.category,
            "subcategory": agent_definition.subcategory,
            "requires_document": agent_definition.requires_document,
            "required_params": list(agent_definition.required_params),
            "output_schema_key": agent_definition.output_schema,
            "is_active": True,
            "visibility": "system",
            "curation": curation_metadata,
            "supervisor": {
                "enabled": bool(agent_definition.supervisor_routing.enabled),
                "batchable": bool(agent_definition.supervisor_routing.batchable),
            },
            "frontend": {
                "show_in_palette": bool(agent_definition.frontend.show_in_palette),
            },
            "package_id": agent_definition.package_id,
        }

    raise ValueError(
        f"Unknown agent_id: {agent_id}. "
        "Agent metadata is only available for unified agents table records."
    )


def get_active_visible_agent_metadata(agent_id: str, **kwargs: Any) -> Dict[str, Any]:
    """Return metadata only for an active unified row visible to the caller."""

    require_canonical_agent_identity(agent_id, field_name="Agent ID")
    db_agent = _get_db_agent_row(agent_id, dict(kwargs))
    if db_agent is None:
        raise ValueError(
            f"Agent '{agent_id}' is not an active unified agent visible to this user."
        )
    return get_agent_metadata(agent_id, _resolved_db_agent=db_agent, **kwargs)


def list_available_agents(
    db_user_id: Optional[int] = None,
    authenticated_groups: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """List active unified agents with metadata.

    Args:
        db_user_id: Optional DB user ID to apply private/project visibility.
            When omitted, only system agents are returned.
    """
    from src.models.sql.agent import Agent as AgentRecord
    from src.models.sql.database import SessionLocal

    db = SessionLocal()
    try:
        keys = sorted(
            row[0]
            for row in db.query(AgentRecord.agent_key).filter(
                AgentRecord.is_active == True  # noqa: E712
            ).all()
        )
    finally:
        db.close()

    metadata_kwargs: Dict[str, Any] = {}
    if db_user_id is not None:
        metadata_kwargs["db_user_id"] = db_user_id
    metadata_kwargs["authenticated_groups"] = list(authenticated_groups or [])

    visible: List[Dict[str, Any]] = []
    for agent_id in keys:
        try:
            visible.append(
                get_active_visible_agent_metadata(agent_id, **metadata_kwargs)
            )
        except ValueError:
            continue
    return visible
