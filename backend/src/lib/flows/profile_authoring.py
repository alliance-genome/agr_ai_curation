"""Saved-profile field discovery and compatibility for formatter attachments."""
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from src.lib.agent_studio.authoring_validation import AuthoringValidationFinding, FindingSeverity
from src.lib.curation_workspace.execution_contracts import resolve_receipt_profile
from src.lib.executable_flow_graph import project_executable_flow_graph
from src.lib.flows.output_projection import (
    FlowOutputProjectionPlan, projection_plan_field_refs, projection_plan_predicates,
    split_list_errors,
)
from src.lib.flows.profile_projection import profile_projection_fields
from src.schemas.agent_execution_revision import AgentExecutionReceipt
from src.schemas.flows import FlowDefinition
from src.lib.flows.export_fields import (
    packaged_domain_pack,
    packaged_export_fields,
    profile_export_fields,
    source_catalog,
)
from src.lib.flows.curation_layout import (
    CURATION_HANDOFF_AGENT_ID,
    CURATION_LAYOUT_UNPROFILED_UNSUPPORTED_REASON,
    curation_layout_findings,
    domain_pack_curation_layout_spec,
)
from src.lib.flows.selected_export import selection_errors


def _is_system_extraction_agent(agent_id: str) -> bool:
    """True when a built-in system agent can produce structured extraction results."""

    if agent_id in {"task_input", CURATION_HANDOFF_AGENT_ID, "curation_prep"}:
        return False
    from src.lib.config.agent_loader import canonical_system_agent_key, list_agents

    for agent in list_agents():
        if agent_id not in {canonical_system_agent_key(agent), agent.agent_id}:
            continue
        category = str(agent.category or "").strip().lower()
        subcategory = str(agent.subcategory or "").strip().lower()
        if "extract" in category or "extract" in subcategory:
            return True
        if agent.curation and (agent.curation.adapter_key or agent.curation.domain_pack_id):
            return True
        return False
    return False


def profile_projection_findings(
    db: Session | None, definition: FlowDefinition, entries: dict[str, dict[str, Any] | None],
    catalogs: dict[str, dict] | None = None,
) -> list[AuthoringValidationFinding]:
    """Enrich transient resolved entries, never copy profile definitions to flow JSON."""
    graph = project_executable_flow_graph(definition, raise_on_invalid=False)
    nodes = {node.id: node for node in definition.nodes}
    findings: list[AuthoringValidationFinding] = []
    resolved_profiles: dict[str, Any] = {}

    def finding(
        output_id: str,
        code: str,
        message: str,
        severity: FindingSeverity = "error",
        *,
        fix_hint: str = "Inspect the saved source field catalog and verify the formatter projection before saving.",
    ) -> None:
        findings.append(AuthoringValidationFinding(
            code=code, severity=severity, node_id=output_id,
            path=f"flow_definition.nodes.{output_id}.data.projection_plan",
            message=message,
            fix_hint=fix_hint,
        ))

    for attachment in graph.output_attachments:
        output = nodes[attachment.output_node_id]
        declared: dict[str, list[dict[str, Any]]] = {}
        unprofiled = False
        packaged = False
        has_profile = False
        source_catalogs = {}
        for source_id in attachment.source_node_ids:
            entry = entries.get(source_id)
            if not entry:
                # System sources use their installed package, not a custom
                # execution receipt. This profile catalog cannot declare them.
                packaged = not nodes[source_id].data.agent_id.startswith("ca_") or packaged
                if packaged:
                    domain_pack = packaged_domain_pack(nodes[source_id].data.agent_id)
                    fields = packaged_export_fields(nodes[source_id].data.agent_id)
                    spec = domain_pack_curation_layout_spec(domain_pack) if domain_pack is not None else None
                    supported = bool(spec and spec.columns)
                    source_catalogs[source_id] = source_catalog(
                        fields,
                        curation_layout_supported=supported,
                        curation_layout_unsupported_reason=(
                            None if supported else CURATION_LAYOUT_UNPROFILED_UNSUPPORTED_REASON
                        ),
                        curation_has_supporting_rows=spec.has_supporting_rows if spec is not None else None,
                    )
                continue
            receipt = AgentExecutionReceipt.model_validate(entry["execution_receipt"])
            if receipt.output_contract.output_mode == "unprofiled_generic":
                unprofiled = True
            if receipt.output_contract.output_mode == "domain":
                packaged = True
            if receipt.output_contract.generic_profile_ref is None:
                is_domain = receipt.output_contract.output_mode == "domain"
                domain_pack = packaged_domain_pack(nodes[source_id].data.agent_id, entry) if is_domain else None
                fields = packaged_export_fields(nodes[source_id].data.agent_id, entry) if packaged else []
                spec = domain_pack_curation_layout_spec(domain_pack) if domain_pack is not None else None
                supported = bool(spec and spec.columns)
                source_catalogs[source_id] = source_catalog(
                    fields,
                    entry["execution_receipt"],
                    curation_layout_supported=supported,
                    curation_layout_unsupported_reason=(
                        None if supported else CURATION_LAYOUT_UNPROFILED_UNSUPPORTED_REASON
                    ),
                    curation_has_supporting_rows=spec.has_supporting_rows if spec is not None else None,
                )
                if fields:
                    entry["projection_catalog"] = source_catalogs[source_id]
                    entry["projection_fields"] = source_catalogs[source_id]["fields"]
                continue
            has_profile = True
            try:
                if db is None:
                    raise ValueError("Saved profile database is unavailable")
                profile = resolve_receipt_profile(db, receipt)
                if profile is None:
                    raise ValueError("Saved profile is unavailable")
                resolved_profiles[source_id] = profile
                fields = profile_export_fields(
                    profile_projection_fields(profile.contract),
                    contract=profile.contract,
                )
                source_catalogs[source_id] = source_catalog(
                    fields,
                    entry["execution_receipt"],
                    curation_layout_supported=True,
                )
                entry["projection_catalog"] = source_catalogs[source_id]
                entry["projection_fields"] = source_catalogs[source_id]["fields"]
                for field in fields:
                    declared.setdefault(field["ref"], []).append(field)
            except ValueError:
                finding(output.id, "unavailable_projection_profile", f"Source '{source_id}' has an unavailable or mismatched saved output structure.")
        if catalogs is not None:
            catalogs.update(source_catalogs)
        if output.data.export_execution_mode == "direct":
            from src.lib.openai_agents.config import get_flow_selected_fields_direct_export
            if not get_flow_selected_fields_direct_export():
                finding(
                    output.id,
                    "direct_export_unavailable",
                    "Direct export is not enabled on this server.",
                    fix_hint="Ask an administrator to enable direct export on this server, or switch the output step to an agent-formatted export.",
                )
            if not output.data.projection_plan or output.data.projection_plan.get("selection_mode") != "selected_fields":
                finding(output.id, "direct_export_requires_fields", "Choose structured output fields before using direct export.")
        if output.data.projection_plan is None:
            continue
        try:
            plan = FlowOutputProjectionPlan.model_validate(output.data.projection_plan)
        except ValidationError as exc:
            for error in exc.errors(include_input=False, include_context=False, include_url=False):
                suffix = ".".join(str(part) for part in error["loc"])
                findings.append(AuthoringValidationFinding(
                    code="invalid_profile_projection", severity="error", node_id=output.id,
                    path=f"flow_definition.nodes.{output.id}.data.projection_plan" + (f".{suffix}" if suffix else ""),
                    message=error["msg"],
                    fix_hint="Inspect the formatter_projection_plan output contract schema and correct this field before saving.",
                ))
            continue
        # The Workshop proposal/save path must reject the same static split
        # errors as export, even without any extracted rows. Actual list sizes
        # and expanded-header collisions are still checked at render time.
        for column in plan.columns:
            if column.split_list is not None:
                for message in split_list_errors(plan, column):
                    finding(output.id, "invalid_profile_projection", message)
        if plan.selection_mode == "selected_fields":
            from src.lib.flows.formatter_capability import resolved_formatter_format
            expected_format = resolved_formatter_format(output.data.agent_id, entries.get(output.id))
            for message in selection_errors(plan, source_catalogs, expected_format):
                finding(output.id, "invalid_selected_export", message)
        if not (has_profile or unprofiled):
            continue
        for ref in projection_plan_field_refs(plan):
            if ref.startswith("attributes."):
                finding(output.id, "invalid_projection_field_reference",
                        f"'{ref}' is a structure path, not an executable formatter field reference. "
                        "Read get_current_flow_projection_plan with view=source_fields and use each field's ref.")
                continue
            if not ref.startswith("object.attribute.") or ref in declared:
                continue
            if unprofiled:
                finding(output.id, "unprofiled_projection_field", f"Field '{ref}' has no declared profile contract on the unprofiled generic source; runtime values are not guaranteed.", "warning")
            elif packaged:
                # A profile cannot declare a packaged source's fields. Preserve
                # its existing runtime reference checks, without reinterpreting
                # it as exploratory/unprofiled generic output.
                continue
            else:
                finding(output.id, "undeclared_projection_field", f"Field '{ref}' is not declared by the attached saved profile revisions. It may have been removed or renamed.")
        for filter_spec in projection_plan_predicates(plan):
            if filter_spec.op not in {"gt", "gte", "lt", "lte"}:
                continue
            specs = declared.get(filter_spec.field_ref, [])
            if specs and any(spec["value_type"] not in {"integer", "number"} for spec in specs):
                # Runtime artifact keys/result IDs are not saved graph node IDs.
                # Mixed attached types can be valid when the plan selects only
                # a numeric source; the runtime checks the actual selected rows.
                selective = bool(plan.source_keys or plan.source_extraction_result_ids)
                potentially_numeric = unprofiled or packaged or any(
                    spec["value_type"] in {"integer", "number"} for spec in specs
                )
                if selective and potentially_numeric:
                    finding(output.id, "runtime_projection_source_type_check",
                            f"Numeric predicate field '{filter_spec.field_ref}' has differing or package-owned source types. "
                            "The selected sources are checked before export; profile-bound sources must declare a scalar number.", "warning")
                else:
                    finding(output.id, "incompatible_projection_field_type", f"Numeric predicate field '{filter_spec.field_ref}' is not a scalar number in the saved profile.")

    handoff_nodes = [
        node for node in definition.nodes
        if node.data.agent_id == CURATION_HANDOFF_AGENT_ID
    ]
    if handoff_nodes:
        ordered_control = list(graph.ordered_control_node_ids)
        handoff_catalogs: dict[str, dict[str, Any]] = {}
        handoff_source_kinds: dict[str, str] = {}
        earlier_candidate_ids: list[str] = []
        seen_earlier: set[str] = set()
        for handoff in handoff_nodes:
            if handoff.id not in ordered_control:
                continue
            for candidate_id in ordered_control[: ordered_control.index(handoff.id)]:
                if candidate_id not in seen_earlier:
                    seen_earlier.add(candidate_id)
                    earlier_candidate_ids.append(candidate_id)

        for source_id in earlier_candidate_ids:
            source_node = nodes.get(source_id)
            if source_node is None:
                continue
            agent_id = source_node.data.agent_id
            if agent_id in {"task_input", CURATION_HANDOFF_AGENT_ID, "curation_prep"}:
                continue

            if agent_id.startswith("ca_"):
                entry = entries.get(source_id)
                if not entry:
                    handoff_source_kinds[source_id] = "custom_profile_unavailable"
                    continue
                receipt = AgentExecutionReceipt.model_validate(entry["execution_receipt"])
                if receipt.output_contract.output_state != "structured_extraction":
                    continue
                if (
                    receipt.output_contract.output_mode == "profile_bound_generic"
                    and receipt.output_contract.generic_profile_ref is not None
                ):
                    try:
                        profile = resolved_profiles.get(source_id)
                        if profile is None:
                            if db is None:
                                raise ValueError("Saved profile database is unavailable")
                            profile = resolve_receipt_profile(db, receipt)
                            if profile is None:
                                raise ValueError("Saved profile is unavailable")
                            resolved_profiles[source_id] = profile
                        fields = profile_export_fields(
                            profile_projection_fields(profile.contract),
                            contract=profile.contract,
                        )
                        catalog = source_catalog(
                            fields,
                            entry["execution_receipt"],
                            curation_layout_supported=True,
                        )
                        entry["projection_catalog"] = catalog
                        entry["projection_fields"] = catalog["fields"]
                        handoff_catalogs[source_id] = catalog
                        handoff_source_kinds[source_id] = "custom_profile"
                    except ValueError:
                        handoff_source_kinds[source_id] = "custom_profile_unavailable"
                else:
                    is_domain = receipt.output_contract.output_mode == "domain"
                    domain_pack = packaged_domain_pack(agent_id, entry) if is_domain else None
                    fields = packaged_export_fields(agent_id, entry) if domain_pack is not None else []
                    spec = domain_pack_curation_layout_spec(domain_pack) if domain_pack is not None else None
                    supported = bool(spec and spec.columns)
                    catalog = source_catalog(
                        fields,
                        entry["execution_receipt"],
                        curation_layout_supported=supported,
                        curation_layout_unsupported_reason=(
                            None if supported else CURATION_LAYOUT_UNPROFILED_UNSUPPORTED_REASON
                        ),
                        curation_has_supporting_rows=spec.has_supporting_rows if spec is not None else None,
                    )
                    if fields:
                        entry["projection_catalog"] = catalog
                        entry["projection_fields"] = catalog["fields"]
                    handoff_catalogs[source_id] = catalog
                    handoff_source_kinds[source_id] = (
                        "built_in_domain" if supported else "unprofiled_generic"
                    )
            elif _is_system_extraction_agent(agent_id):
                domain_pack = packaged_domain_pack(agent_id)
                fields = packaged_export_fields(agent_id) if domain_pack is not None else []
                spec = domain_pack_curation_layout_spec(domain_pack) if domain_pack is not None else None
                supported = bool(spec and spec.columns)
                catalog = source_catalog(
                    fields,
                    curation_layout_supported=supported,
                    curation_layout_unsupported_reason=(
                        None if supported else CURATION_LAYOUT_UNPROFILED_UNSUPPORTED_REASON
                    ),
                    curation_has_supporting_rows=spec.has_supporting_rows if spec is not None else None,
                )
                handoff_catalogs[source_id] = catalog
                handoff_source_kinds[source_id] = (
                    "built_in_domain" if supported else "unprofiled_generic"
                )

        if catalogs is not None:
            catalogs.update(handoff_catalogs)
        findings.extend(
            curation_layout_findings(
                definition,
                graph=graph,
                source_catalogs=handoff_catalogs,
                source_kinds=handoff_source_kinds,
            )
        )
    return findings
