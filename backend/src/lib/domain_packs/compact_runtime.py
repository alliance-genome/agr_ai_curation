"""Shared tool boundary for compact validator decisions.

This layer knows invocation/request identity, not Alliance response formats.
Package adapters own lookup interpretation and canonical record projection.
The model-facing view applies only the package-neutral agr_lookup envelope view.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from copy import copy, deepcopy
from dataclasses import dataclass, replace
import json
import sys
import importlib
from typing import Any, Mapping, NoReturn, Protocol
from uuid import uuid4

from agents.tool_context import ToolContext
from pydantic import BaseModel
from pydantic import create_model

from agr_ai_curation_runtime.agr_lookup import lookup_model_view
from src.lib.agent_studio.tool_policy_service import require_registered_tool_policies
from src.lib.domain_packs.compact_decisions import (
    CanonicalValidatorRecord, DecisionContract, ValidatorDecisionWorkspace,
)
from src.lib.context import get_current_session_id, get_current_trace_id
from src.lib.observability.tool_results import ToolFailureState, classify_tool_result
from src.lib.openai_agents.tool_result_bounds import bounded_json_result, full_tool_results_requested, json_pointer_for_row, result_view_schema_properties
from src.schemas.domain_validator import DomainValidatorResultBase, ValidatorLookupAttempt
from src.lib.domain_packs.validator_guidance import VALIDATOR_FOLLOW_UP_GUIDANCE

# Page/detail arguments a validator lookup accepts; continuation always names
# the stored lookup instead of re-running it, so refs stay call-scoped.
_LOOKUP_VIEW_ARGUMENTS = ("lookup_ref", "result_offset", "detail_path", "detail_cursor")
# Runtime-owned fields of the model view; a provider response may not use them.
_RESERVED_VIEW_FIELDS = frozenset({"validator_record_refs", "validator_record_available_fields",
                                   "validator_lookup_refs"})


@dataclass(frozen=True)
class CapturedValidatorLookup:
    attempt: ValidatorLookupAttempt
    records: list[CanonicalValidatorRecord]


class LookupAdapter(Protocol):
    def __call__(
        self, contract: DecisionContract, tool_name: str, arguments: Mapping[str, Any],
        payload: Mapping[str, Any], /, *, request_scoped: bool = False,
    ) -> CapturedValidatorLookup:
        """Arguments always describe the full call, even when the planner scoped the payload."""
        ...


def fail_compact_assembly() -> NoReturn:
    """Report an adapter defect without source content, then stop the run."""
    from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error

    failure = sanitized_runtime_error("Compact validator assembly failed")
    report_runtime_exception(failure, component="compact_validator",
                             operation="compact_validator_assembly_failed")
    raise failure from None


def _stored_response_cap_metadata(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """Detect whether a captured provider response was already truncated before buffering."""
    cap_keys = ("display_capped", "discovery_capped", "result_capped", "bulk_display_capped")

    def _is_capped(mapping: Any) -> bool:
        return isinstance(mapping, Mapping) and any(bool(mapping.get(key)) for key in cap_keys)

    coverage = payload.get("coverage")
    data = payload.get("data")
    capped = _is_capped(coverage)
    if not capped and isinstance(coverage, Mapping) and isinstance(coverage.get("items"), list):
        capped = any(
            _is_capped(item.get("coverage")) for item in coverage["items"] if isinstance(item, Mapping)
        )
    if not capped and isinstance(data, Mapping) and isinstance(data.get("items"), list):
        capped = any(
            _is_capped(item.get("coverage")) for item in data["items"] if isinstance(item, Mapping)
        )
    if not capped:
        return None
    info: dict[str, Any] = {"provider_capped": True}
    if isinstance(coverage, Mapping):
        for key in ("discovered_count", "returned_count", "display_limit", "limit"):
            value = coverage.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                info[key] = value
    return info


class CompactValidatorRuntime:
    """One runtime per invocation, shared by its lookup and finalization tools."""

    def __init__(self, contracts: list[DecisionContract], adapter: LookupAdapter):
        self.workspace = ValidatorDecisionWorkspace(contracts)
        self.contracts = {contract.request.request_id: contract for contract in contracts}
        self._tool_failures = ToolFailureState()
        self.adapter = adapter
        self.lookup_tool_names: frozenset[str] = frozenset()
        self.source_catalog: list[dict[str, Any]] = []
        # Model views of captured lookups keyed by lookup_ref (the concrete call
        # id), scoped to this invocation; the model pages them without a re-run.
        # The complete responses stay in the workspace ledger.
        self._lookup_views: dict[str, dict[str, Any]] = {}

    def wrap_lookup_tool(
        self,
        tool: Any,
        *,
        capture_operational_failures: bool = False,
    ) -> Any:
        """Capture raw facts before downstream presentation/trace compaction.

        Batch lookup callers explicitly name their request scope. The adapter
        receives each request separately and must project only its records.
        Never infer that every bulk result belongs to every batch request.
        """
        wrapped = copy(tool)
        schema = deepcopy(tool.params_json_schema)
        if "validator_request_ids" in schema.get("properties", {}):
            raise ValueError("Lookup tool already declares validator_request_ids")
        if "lookup_ref" in schema.get("properties", {}):
            raise ValueError("Lookup tool already declares lookup_ref")
        properties = schema.setdefault("properties", {})
        # Stateless re-query continuation is replaced by stored-lookup paging.
        properties.pop("result_sha256", None)
        if "required" in schema:
            schema["required"] = [name for name in schema["required"] if name != "result_sha256"]
        view_properties = result_view_schema_properties()
        properties.update({
            "lookup_ref": {
                "type": ["string", "null"],
                "description": (
                    "Only to read a slice or detail field of an already-returned stored lookup "
                    "(the lookup is not run again). If coverage reports display_capped or "
                    "result_capped, omitted rows are not in the stored buffer; run a new lookup "
                    "without lookup_ref using a higher limit (or narrower filters) instead."
                ),
            },
            **{name: view_properties[name] for name in ("result_offset", "detail_path", "detail_cursor")},
        })
        if "result_offset" in properties and isinstance(properties["result_offset"], dict):
            properties["result_offset"] = {
                **properties["result_offset"],
                "description": (
                    "Optional starting row offset within the stored lookup buffer. Cannot "
                    "retrieve rows omitted by a provider's limit/display_capped cutoff; run a "
                    "new lookup without lookup_ref using a higher limit for those."
                ),
            }
        if getattr(tool, "strict_json_schema", False):
            schema["required"] = sorted({*schema.get("required", []), *_LOOKUP_VIEW_ARGUMENTS})
        batch = len(self.contracts) != 1
        if batch:
            schema.setdefault("properties", {})["validator_request_ids"] = {
                "type": "array", "minItems": 1, "uniqueItems": True,
                "items": {"type": "string"},
                "description": "Only the validator requests this lookup serves.",
            }
            schema.setdefault("required", []).append("validator_request_ids")
        wrapped.params_json_schema = schema

        async def invoke(context, arguments):
            supplied = json.loads(arguments)
            if not isinstance(supplied, dict):
                raise ValueError("Lookup arguments must be an object")
            if supplied.get("result_sha256") is not None:
                raise ValueError("Validator lookups continue with lookup_ref, not result_sha256")
            supplied.pop("result_sha256", None)
            view = {name: supplied.pop(name) for name in _LOOKUP_VIEW_ARGUMENTS if name in supplied}
            view = {name: value for name, value in view.items() if value is not None}
            if batch:
                request_ids = supplied.pop("validator_request_ids", None)
                if (not isinstance(request_ids, list) or not request_ids
                        or any(not isinstance(item, str) or item not in self.contracts for item in request_ids)
                        or len(request_ids) != len(set(request_ids))):
                    raise ValueError("Lookup requires unique known validator_request_ids")
            else:
                if "validator_request_ids" in supplied:
                    raise ValueError("Single-request lookup scope is supplied by the runtime")
                request_ids = list(self.contracts)
            if "lookup_ref" in view:
                # Paging a captured response skips the underlying registered callable.
                policy_key = getattr(tool, "registered_tool_policy_key", None)
                if policy_key is not None:
                    await asyncio.to_thread(require_registered_tool_policies, (policy_key,))
                stored = self._lookup_views.get(view.pop("lookup_ref"))
                if stored is None:
                    raise ValueError("Unknown lookup_ref for this validator run")
                # Only the original provider invocation owns the outage report.
                replay = self._bounded_lookup_view(stored, view)
                replay.pop("partial_source_failure", None)
                replay.pop("partial_source_failure_handled", None)
                replay.pop("lookup_failure_code", None)
                replay.pop("lookup_failure_handled", None)
                return json.dumps(replay)
            if view:
                raise ValueError("Continue a paged lookup with the lookup_ref from its result")
            # The lookup receives the arguments left after the view keys are removed;
            # its context carries those same arguments so a failure is reported
            # against what the lookup actually received.
            lookup_arguments = json.dumps(supplied)
            lookup_context = ToolContext(
                context=context.context, usage=context.usage, tool_name=context.tool_name,
                tool_call_id=context.tool_call_id, tool_arguments=lookup_arguments,
                tool_call=context.tool_call, agent=context.agent, run_config=context.run_config,
            )
            with full_tool_results_requested():
                original = await tool.on_invoke_tool(lookup_context, lookup_arguments)
            if isinstance(original, BaseModel):
                payload = original.model_dump(mode="json")
            elif isinstance(original, str):
                payload = json.loads(original)
            else:
                payload = deepcopy(original)
            if not isinstance(payload, dict):
                raise ValueError("Validator lookup must return a structured object")
            if _RESERVED_VIEW_FIELDS.intersection(payload):
                raise ValueError("Provider response uses reserved validator reference fields")
            # Tool-call IDs are runtime-owned. Test/direct invocation contexts
            # may not carry one; still allocate a unique concrete call identity.
            call_id = getattr(context, "tool_call_id", None) or f"lookup:{uuid4().hex}"
            # Non-streaming validator dispatch opts into wrapper capture so
            # transient DB/hydration failures report once to Sentry; streamed
            # specialist runs leave capture_operational_failures=False because
            # the stream consumer already owns returned-tool capture.
            if capture_operational_failures:
                outcome = classify_tool_result(payload)
                if outcome.operational_code is not None:
                    self._tool_failures.capture(
                        code=outcome.operational_code,
                        tool_name=tool.name,
                        invocation_id=call_id,
                        trace_id=get_current_trace_id(),
                        session_id=get_current_session_id(),
                    )
            captures = {
                request_id: self.adapter(self.contracts[request_id], tool.name,
                                         deepcopy(supplied), deepcopy(payload), request_scoped=False)
                for request_id in request_ids
            }
            catalog = []
            for request_id, captured in captures.items():
                refs = self.workspace.record_lookup(
                    request_id, call_id=call_id, attempt=captured.attempt,
                    records=captured.records, source_payload=payload,
                )
                for reference, record in zip(refs, captured.records):
                    catalog.append({
                        "request_id": request_id, "record_ref": reference,
                        "value": record.candidate.value, "label": record.candidate.label,
                        "source_path": record.source_path,
                        "available_fields": list(record.values),
                    })
            # No second copy of the rich records. The catalogue adds only the
            # runtime reference and the names usable for canonical field copies.
            # The workspace keeps the complete response; the model pages a view
            # that shows each returned row once (derived restatements dropped).
            stored = {
                "call_id": call_id,
                "view": lookup_model_view(payload),
                "catalog": catalog,
                "lookup_refs": [{"request_id": request_id, "lookup_ref": call_id}
                                for request_id in request_ids],
                "cap_info": _stored_response_cap_metadata(payload),
            }
            self._lookup_views[call_id] = stored
            return json.dumps(self._bounded_lookup_view(stored, {}))

        wrapped.on_invoke_tool = invoke
        return wrapped

    def seed_prefetched_lookup(
        self,
        request_ids: list[str],
        *,
        tool_name: str,
        arguments: Mapping[str, Any],
        payload: Mapping[str, Any],
        call_id: str | None = None,
        per_request_payloads: Mapping[str, Mapping[str, Any]] | None = None,
        view_payload: Mapping[str, Any] | None = None,
        per_request_ledger_path_remaps: Mapping[str, Mapping[str, str]] | None = None,
        per_request_view_path_remaps: Mapping[str, Mapping[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Pre-seed a completed deterministic read-only lookup into this runtime's ledger.

        All validation, adapter capture, and model-view construction happen before any
        workspace mutation so a rejected seed never leaves a partial lookup in the ledger.
        """
        if not isinstance(payload, Mapping) or _RESERVED_VIEW_FIELDS.intersection(payload):
            raise ValueError("Prefetched lookup payload is invalid or uses reserved fields")
        model_payload = view_payload if view_payload is not None else payload
        if not isinstance(model_payload, Mapping) or _RESERVED_VIEW_FIELDS.intersection(model_payload):
            raise ValueError("Prefetched model view payload is invalid or uses reserved fields")
        concrete_call_id = call_id or f"prefetch:{uuid4().hex}"
        captures = {}
        for request_id in request_ids:
            scoped = per_request_payloads.get(request_id) if per_request_payloads else None
            capture_payload = scoped if scoped is not None else payload
            if not isinstance(capture_payload, Mapping) or _RESERVED_VIEW_FIELDS.intersection(capture_payload):
                raise ValueError("Scoped prefetched lookup payload is invalid or uses reserved fields")
            captures[request_id] = self.adapter(
                self.contracts[request_id],
                tool_name,
                deepcopy(dict(arguments)),
                deepcopy(dict(capture_payload)),
                request_scoped=scoped is not None,
            )
        # Build the model view and pre-check duplicate call_id registration BEFORE
        # mutating the workspace ledger so failures stay completely atomic.
        model_view = lookup_model_view(dict(model_payload))
        for request_id in request_ids:
            if any(existing == concrete_call_id for existing, _ in self.workspace._lookups[request_id]):
                raise ValueError("Lookup call already registered for this request")

        def _remap_path(path: str | None, mapping: Mapping[str, str] | None) -> str | None:
            if not path or not mapping:
                return path
            if path in mapping:
                return mapping[path]
            for old_prefix, new_prefix in mapping.items():
                if old_prefix.endswith("/") and path.startswith(old_prefix):
                    return new_prefix + path[len(old_prefix):]
            return path

        catalog = []
        for request_id, captured in captures.items():
            ledger_map = (
                per_request_ledger_path_remaps.get(request_id)
                if per_request_ledger_path_remaps
                else None
            )
            view_map = (
                per_request_view_path_remaps.get(request_id)
                if per_request_view_path_remaps
                else None
            )
            ledger_records = [
                replace(record, source_path=_remap_path(record.source_path, ledger_map))
                if ledger_map
                else record
                for record in captured.records
            ]
            refs = self.workspace.record_lookup(
                request_id,
                call_id=concrete_call_id,
                attempt=captured.attempt,
                records=ledger_records,
                source_payload=payload,
            )
            for reference, orig_record, ledger_record in zip(refs, captured.records, ledger_records):
                view_path = (
                    _remap_path(orig_record.source_path, view_map)
                    if view_map
                    else ledger_record.source_path
                )
                catalog.append({
                    "request_id": request_id,
                    "record_ref": reference,
                    "value": ledger_record.candidate.value,
                    "label": ledger_record.candidate.label,
                    "source_path": view_path,
                    "available_fields": list(ledger_record.values),
                })
        stored = {
            "call_id": concrete_call_id,
            "view": model_view,
            "catalog": catalog,
            "lookup_refs": [
                {"request_id": request_id, "lookup_ref": concrete_call_id}
                for request_id in request_ids
            ],
            "cap_info": _stored_response_cap_metadata(model_payload),
        }
        self._lookup_views[concrete_call_id] = stored
        return {
            "tool_name": tool_name,
            "query": deepcopy(dict(arguments)),
            "lookup_ref": concrete_call_id,
            "result": self._bounded_lookup_view(stored, {}),
        }

    def _bounded_lookup_view(self, stored: Mapping[str, Any],
                             view: Mapping[str, Any]) -> dict[str, Any]:
        """Serve a captured lookup's model view whole for the requested selection.

        Capture already holds the complete provider response application-side;
        the model sees all selected rows with exactly their record references.
        Explicit offsets and detail paths select exact subsets.
        """
        model_view, catalog = stored["view"], stored["catalog"]
        complete = {**model_view, **_record_refs_view(catalog),
                    "validator_lookup_refs": stored["lookup_refs"]}
        if not view:
            return complete

        def refs_for_page(keys, mode, start, returned):
            if keys is None or mode != "items":
                return _record_refs_view(catalog if start == 0 else [])
            prefixes = [json_pointer_for_row(keys, index) for index in range(start, start + returned)]
            root = json_pointer_for_row(keys, 0).rsplit("/", 1)[0]
            rows = [entry for entry in catalog
                    if any((entry.get("source_path") or "") == prefix
                           or (entry.get("source_path") or "").startswith(prefix + "/")
                           for prefix in prefixes)]
            if start == 0:
                # Records located outside the paged rows travel with the first page.
                rows.extend(entry for entry in catalog
                            if not (entry.get("source_path") or "").startswith(root + "/"))
            return _record_refs_view(rows)

        cap_info = stored.get("cap_info")
        offset = view.get("result_offset", 0)
        detail_path = view.get("detail_path")
        try:
            bounded = bounded_json_result(
                {**model_view, "validator_lookup_refs": stored["lookup_refs"]},
                offset=offset,
                detail_path=detail_path,
                detail_cursor=view.get("detail_cursor"),
                continuation_args={"lookup_ref": stored["call_id"]},
                stateless=False,
                page_extras=refs_for_page,
            )
        except ValueError as exc:
            if (
                cap_info
                and not detail_path
                and isinstance(offset, int)
                and not isinstance(offset, bool)
                and offset > 0
                and "past the end of the" in str(exc)
            ):
                raise ValueError(
                    f"result_offset {offset} is past the buffered rows of this provider-capped "
                    "lookup; lookup_ref only pages rows already returned by the provider. "
                    "Run a new lookup without lookup_ref using a higher limit or narrower query "
                    "filters to retrieve additional rows."
                ) from exc
            raise
        if cap_info and not detail_path and isinstance(bounded, dict):
            page_meta = bounded.get("result_page")
            if isinstance(page_meta, dict):
                total_buffered = page_meta.get("total_items", 0)
                returned_items = page_meta.get("returned_items", 0)
                actual_offset = page_meta.get("offset", 0)
                page_meta["complete"] = False
                page_meta["provider_capped"] = True
                if "discovered_count" in cap_info:
                    page_meta["discovered_count"] = cap_info["discovered_count"]
                if returned_items == 0:
                    page_meta["instructions"] = (
                        f"The stored lookup buffer contains only {total_buffered} row(s) because "
                        f"the provider response was capped; result_offset={actual_offset} "
                        "is at the end of the buffered rows. Do not keep paging with "
                        "lookup_ref/result_offset; run a new lookup without lookup_ref using a "
                        "higher limit or narrower query filters to retrieve remaining rows."
                    )
                else:
                    page_meta["instructions"] = (
                        f"Returned {returned_items} buffered row(s) from offset {actual_offset} of "
                        f"{total_buffered} stored row(s), but the underlying provider response was "
                        "capped. Run a new lookup without lookup_ref using a higher limit or "
                        "narrower query filters to retrieve rows beyond the stored buffer."
                    )
        return bounded

    def assemble(
        self,
        raw_decision: Mapping[str, Any],
        *,
        inject_single_request_id: bool = True,
    ) -> DomainValidatorResultBase:
        if not isinstance(raw_decision, Mapping):
            raise ValueError("Validator decision must be an object")
        if inject_single_request_id and len(self.contracts) == 1:
            request_id = next(iter(self.contracts))
            raw_decision = {**raw_decision, "request_id": request_id}
        else:
            request_id = raw_decision.get("request_id")
            if not isinstance(request_id, str) or request_id not in self.contracts:
                raise ValueError("Unknown validator decision request")
        decision = self.contracts[request_id].decision_schema.model_validate(raw_decision)
        return self.workspace.assemble(decision)

    def assemble_batch(self, raw_decisions: list[dict[str, Any]]) -> tuple[DomainValidatorResultBase, ...]:
        identifiers = [decision.get("request_id") for decision in raw_decisions]
        if (any(not isinstance(item, str) for item in identifiers)
                or len(identifiers) != len(set(identifiers))
                or set(identifiers) != set(self.contracts)):
            raise ValueError("Finalize exactly one decision for every validator request")
        # Do not publish accepted state until every decision passes assembly.
        assembled = {
            decision["request_id"]: self.assemble(decision, inject_single_request_id=False)
            for decision in raw_decisions
        }
        return tuple(assembled[request_id] for request_id in self.contracts)


def _record_refs_view(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Model-facing record refs, with the field names most of them share listed once.

    Candidates of one lookup usually offer the same field names, so the list
    travels once per served result or page; a ref keeps its own
    ``available_fields`` only when its names differ. Stored entries are unchanged.
    """
    if not entries:
        return {"validator_record_refs": []}
    counts = Counter(frozenset(entry["available_fields"]) for entry in entries)
    shared = max(counts, key=counts.__getitem__)
    return {
        "validator_record_available_fields": next(
            entry["available_fields"] for entry in entries if frozenset(entry["available_fields"]) == shared),
        "validator_record_refs": [
            {key: value for key, value in entry.items() if key != "available_fields"}
            if frozenset(entry["available_fields"]) == shared else entry
            for entry in entries
        ],
    }


def runtime_for_schema(
    requests,
    *,
    result_schema,
    profile_request_ids=(),
    input_text=None,
    evidence=(),
    authenticated_groups=None,
):
    """Resolve the package-owned factory exported alongside the result schema."""
    module = sys.modules.get(getattr(result_schema, "__module__", ""))
    declaration = getattr(module, "COMPACT_VALIDATOR_RUNTIME", None)
    if declaration is None:
        return None
    from src.lib.config.package_default_sources import resolve_packages_dir
    from src.lib.packages.registry import load_package_registry
    from src.lib.packages.import_paths import extend_sys_path_for_package
    package_id, import_path = declaration
    package = load_package_registry(resolve_packages_dir(None)).get_package(package_id)
    if package is None:
        raise ValueError("Compact validator schema must belong to a loaded runtime package")
    extend_sys_path_for_package(package)
    module_name, attribute = import_path.split(":", 1)
    factory = getattr(importlib.import_module(module_name), attribute)
    return factory(
        requests,
        result_schema=result_schema,
        profile_request_ids=profile_request_ids,
        input_text=input_text,
        evidence=evidence,
        authenticated_groups=tuple(authenticated_groups) if authenticated_groups is not None else None,
    )


def prepare_compact_tools(agent, runtime, *, capture_lookup_failures: bool = False):
    agent.tools = [
        runtime.wrap_lookup_tool(
            tool,
            capture_operational_failures=capture_lookup_failures,
        )
        if getattr(tool, "name", None) in runtime.lookup_tool_names
        else tool
        for tool in getattr(agent, "tools", [])
    ]
    # Canonical output is the accepted server-side assembly, never another
    # model-authored copy after the finalization tool returns.
    agent.output_type = None


def _single_request_finalization(runtime, *, batch: bool) -> bool:
    return not batch and len(runtime.contracts) == 1


def compact_finalization_schema(tool, runtime, *, batch=False):
    decision_type = next(iter(runtime.contracts.values())).decision_schema
    fields: dict[str, Any] = {
        "results" if batch else "result": (list[decision_type] if batch else decision_type, ...),
    }
    model = create_model("CompactValidatorFinalizationInput", **fields)
    if hasattr(tool, "params_json_schema"):
        schema = model.model_json_schema()
        if _single_request_finalization(runtime, batch=batch):
            target = schema["properties"]["result"]
            if "$ref" in target and target["$ref"].startswith("#/$defs/"):
                target = schema["$defs"][target["$ref"][len("#/$defs/"):]]
            target.get("properties", {}).pop("request_id", None)
            if "required" in target:
                target["required"] = [name for name in target["required"] if name != "request_id"]
        tool.params_json_schema = schema
    return tool


def compact_repair_instructions(runtime, *, batch=False) -> tuple[str, ...]:
    """Describe the actual decision schema, never the assembled result schema."""
    single = _single_request_finalization(runtime, batch=batch)
    permitted = {
        request_id: [
            name for name in contract.decision_schema.model_fields
            if not (single and name == "request_id")
        ]
        for request_id, contract in runtime.contracts.items()
    }
    return (
        ("Resubmit results with exactly one decision per request. " if batch else
         "Resubmit result with one decision for this request. ")
        + "Permitted decision fields by request: " + json.dumps(permitted),
        "Correct the reported structural problem using the tool's declared schema and "
        "this invocation's authorized references. Select only available source fields for "
        "record slots; use scientific values only for slots that declare that option.",
        "The application assembles source values, request metadata and lookup history. "
        "Do not reconstruct or submit the canonical result or add fields outside the decision schema.",
        "Preserve your scientific judgment, explanation and valid selections. Change status "
        "only if your assessment changes, never to satisfy a lookup-outcome label.",
        "Preserve unresolved_questions as follow-up questions for the caller to assess. "
        "They do not by themselves make a resolved result incomplete or require redispatch.",
    )


def compact_finalization_static_instruction(runtime, *, tool_name, batch=False) -> str:
    """Return the static compact-decision prose identical across runs of this validator."""
    # Lookup tools accept validator_request_ids only when they serve more than
    # one request (wrap_lookup_tool); a single-request run must not be told to pass it.
    scoped_lookups = len(runtime.contracts) != 1
    return (
        "Runtime compact-decision contract: this replaces prior instructions to author a complete "
        "validator result or copy provider facts, identity metadata, or lookup_attempts. "
        "This current runtime contract also supersedes earlier blanket requirements to call a lookup "
        "before every validator response or require a successful lookup outcome solely to accept a "
        "scientific judgment, including requirements in saved generated runtime layers. "
        "Preserve the curator's scientific criteria and requested task. "
        "Make the scientific judgment, assess candidates with the returned validator_record_refs, "
        "and select authoritative fields for requested slots. A record ref's selectable fields are "
        "the validator_record_available_fields of the same tool response (page), unless the ref lists "
        "its own available_fields; never carry that list across responses or pages. "
        "Preserve ambiguity, explanations, and evidence references. Follow each request's domain_contract for its package-specific "
        "decision shape; component slots are distinct from root slots. "
        "Decide whether tools are needed. A scientific judgment grounded in supplied evidence does not "
        "require a lookup. Database-verification claims and record slots still require supporting source "
        "records; never invent references or lookup history. When the task explicitly requires database "
        "verification, missing support remains incomplete. An explicit unresolved scientific judgment "
        "can be complete without a lookup; do not call a tool merely to prove validation ran. "
        "The program copies source facts, request identity and actual lookup counts into the canonical result. "
        f"Call {tool_name} with {'results containing exactly one compact decision per request' if batch else 'result containing one compact decision'} "
        "using the tool's declared schema. Repair rejected decisions; stop after acceptance. "
        "unresolved_questions lists follow-up questions for the caller to assess, including "
        "whether another validator call is useful. Preserve them even for a resolved decision; "
        "questions alone do not make output incomplete or require redispatch. "
        "Do not output or reconstruct the complete canonical result. "
        + ("For batch lookups, validator_request_ids must identify only the requests served by that call. "
           if scoped_lookups else "")
        + "Each reference is valid only for its named request and this invocation. "
        "source_path is a JSON pointer into the lookup response, distinguishing records with identical IDs or labels. "
        "Derived restatements of returned rows are omitted; the program keeps the complete response.\n"
        + VALIDATOR_FOLLOW_UP_GUIDANCE
    )


def compact_finalization_runtime_context(runtime) -> str:
    """Return per-run compact validator slot contracts and source catalog (Layout U)."""
    contracts = [{"request_id": identifier,
                  "expected_slots": list(contract.request.expected_result_fields),
                  "optional_slots": list(contract.request.optional_result_fields or {}),
                  "record_slot_fields": dict(contract.record_slot_fields),
                  "scientific_slots": list(contract.scientific_slots),
                  "domain_contract": deepcopy(dict(contract.domain_contract))}
                 for identifier, contract in runtime.contracts.items()]
    return (
        "Slot contracts: " + json.dumps(contracts)
        + " Supplied-context/scientific-option references (not database verification): "
        + json.dumps(runtime.source_catalog)
    )


def compact_finalization_instruction(runtime, *, tool_name, batch=False):
    static_text = compact_finalization_static_instruction(runtime, tool_name=tool_name, batch=batch)
    runtime_text = compact_finalization_runtime_context(runtime)
    static_head, _, follow_up = static_text.partition("\n" + VALIDATOR_FOLLOW_UP_GUIDANCE)
    return f"{static_head} {runtime_text}\n{VALIDATOR_FOLLOW_UP_GUIDANCE}{follow_up}"
