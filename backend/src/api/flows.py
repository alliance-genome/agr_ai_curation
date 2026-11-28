"""Flow CRUD API endpoints for managing curation flows.

Section 3 of the Curation Flows implementation.
Provides endpoints to create, read, update, delete, and list user curation flows.

All endpoints require AWS Cognito JWT authentication via Security(get_auth_dependency()).
Owners control mutations; current project members can read and clone shared flows.
"""

import logging
from datetime import datetime, timezone
from collections.abc import Mapping
from typing import Any, Dict, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field

from ..lib.flows.access import get_visible_flow, visible_flow_filter, generate_clone_name
from ..lib.agent_studio.tool_idea_service import get_primary_project_id_for_user

from .auth import get_auth_dependency
from ..lib.http_errors import raise_sanitized_http_exception
from ..lib.document_files.historical_evidence import owned_historical_text_papers
from ..lib.flows.evidence_export import (
    FlowEvidenceExportFormat,
    FlowRunEvidenceExportDataError,
    FlowRunEvidenceExportNotFoundError,
    FlowRunEvidenceExportPermissionError,
    build_flow_evidence_export_artifact,
    resolve_authorized_flow_run_extraction_results,
)
from ..lib.flows.validation_attachments import (
    FlowValidationAttachmentError,
    apply_flow_validation_attachment_defaults,
    reconcile_revision_attachments,
)
from ..lib.flows.persisted_flow_migrations import (
    PersistedFlowMigrationError,
    validate_persisted_flow_definition,
)
from ..lib.flows.execution_revisions import resolve_flow_execution_revisions
from ..lib.flows.flow_service import save_flow_definition
from ..lib.agent_studio.catalog_service import (
    AGENT_REGISTRY,
    get_active_visible_agent_metadata,
)
from ..lib.group_rules import get_groups_from_provider_groups
from ..lib.agent_studio.refused_flow_steps import refused_flow_step
from ..lib.agent_studio.authoring_validation import (
    AuthoringValidationContext,
    report_authoring_validation_engine_failure,
    validate_flow_authoring_draft,
)
from ..lib.config.schema_discovery import resolve_output_schema
from ..lib.openai_agents.config import get_flow_list_page_size_default
from ..models.api_schemas import OperationResult
from ..models.sql import get_db, CurationFlow
from ..models.sql.user import User
from ..schemas.flows import (
    CreateFlowRequest,
    CloneFlowRequest,
    ShareFlowRequest,
    FlowDefinition,
    FlowListResponse,
    FlowResponse,
    FlowSummaryResponse,
    FlowValidationAttachmentGroup,
    FlowValidationAttachmentSelection,
    FlowValidationWarning,
    UpdateFlowRequest,
    VALIDATION_ATTACHMENT_EDGE_ROLE,
)
from ..services.user_service import principal_from_claims, provision_user_async


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/flows")
# Env-configurable via FLOW_LIST_PAGE_SIZE_DEFAULT (default 50); see config.py.
DEFAULT_FLOW_LIST_PAGE_SIZE = get_flow_list_page_size_default()


class _FlowDatabaseError(RuntimeError):
    """Sanitized flow database failure safe for logs and Sentry."""


class FlowDraftValidationRequest(BaseModel):
    """Exact, side-effect-free validation request used by proposal Apply."""

    flow_definition: FlowDefinition | Dict[str, Any]
    restoration_base: Dict[str, Any] | None = None
    phase: Literal["pre_apply", "post_apply"]
    expected_draft_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    current_draft_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class FlowRevisionSelectionRequest(BaseModel):
    flow_definition: FlowDefinition
    node_id: str
    agent_revision_id: UUID


@router.post("/select-revision")
async def select_flow_revision(
    request: FlowRevisionSelectionRequest,
    user: Dict[str, Any] = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Preview exact revision checks without saving a flow or changing an agent."""
    db_user = db.query(User).filter(User.auth_sub == str(user.get("sub") or "")).one_or_none()
    groups = get_groups_from_provider_groups(user.get("cognito:groups", []))
    candidate = request.flow_definition.model_copy(deep=True)
    node = next((node for node in candidate.nodes if node.id == request.node_id), None)
    if node is None or not node.data.agent_id.startswith("ca_"):
        raise HTTPException(422, detail="Select a custom agent step before choosing its revision.")
    node.data.agent_revision_id = request.agent_revision_id
    node.data.execution_receipt = None
    resolved = resolve_flow_execution_revisions(
        db, candidate, user_id=getattr(db_user, "id", None), active_group_ids=groups,
    )
    if resolved.entries_by_node.get(node.id) is None:
        raise HTTPException(422, detail="The selected agent revision is unavailable. Choose an accessible saved revision.")
    try:
        refreshed = reconcile_revision_attachments(
            resolved.definition, entries_by_node=resolved.entries_by_node,
            retargeted_node_ids=frozenset({node.id}), db=db,
        )
    except FlowValidationAttachmentError as exc:
        raise HTTPException(422, detail=str(exc)) from None
    return next(item.data.model_dump(mode="json") for item in refreshed.nodes if item.id == node.id)


def _sanitized_flow_db_error(orig_type_name: str, *, operation: str) -> _FlowDatabaseError:
    try:
        raise _FlowDatabaseError(f"Flow {operation} failed ({orig_type_name})") from None
    except _FlowDatabaseError as sanitized:
        sanitized.__context__ = None
        sanitized.__cause__ = None
        return sanitized


def _validated_flow_definition_payload(
    flow_definition: FlowDefinition,
    *,
    db_user_id: int | None = None,
    enforce_agent_step_policy: bool = False,
    enforce_agent_references: bool = False,
    active_group_ids: list[str] | None = None,
    db: Session | None = None,
) -> dict[str, Any]:
    """Return JSON accepted by the canonical exact-draft save validator."""

    try:
        validate_persisted_flow_definition(flow_definition.model_dump(mode="json"))
    except PersistedFlowMigrationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    context = AuthoringValidationContext.from_values(
        db_user_id=db_user_id,
        active_group_ids=active_group_ids,
    )
    resolved = resolve_flow_execution_revisions(
        db, flow_definition, user_id=db_user_id,
        active_group_ids=list(active_group_ids or []),
    )

    def _apply_defaults(candidate: FlowDefinition) -> FlowDefinition:
        if resolved.entries_by_node:
            return apply_flow_validation_attachment_defaults(
                candidate, entries_by_node=resolved.entries_by_node, db=db,
            )
        agent_registry, _ = _validation_attachment_agent_registry(
            candidate,
            db_user_id=db_user_id,
            active_group_ids=active_group_ids,
        )
        if agent_registry is None:
            return apply_flow_validation_attachment_defaults(candidate)
        return apply_flow_validation_attachment_defaults(
            candidate,
            agent_registry=agent_registry,
        )

    try:
        result = validate_flow_authoring_draft(
            resolved.definition,
            context=context,
            resolve_agent=lambda agent_id, auth: _flow_agent_policy_entry(
                agent_id,
                db_user_id=auth.db_user_id,
                active_group_ids=list(auth.active_group_ids),
            ),
            apply_attachment_defaults=_apply_defaults,
            phase="save",
            enforce_agent_references=enforce_agent_references,
            enforce_agent_step_policy=enforce_agent_step_policy,
            entries_by_node=resolved.entries_by_node,
            contract_findings=resolved.findings,
            projection_catalogs=resolved.projection_catalogs,
        )
    except Exception:
        report_authoring_validation_engine_failure(
            artifact_kind="flow",
            phase="save",
        )
        raise HTTPException(
            status_code=500,
            detail="Flow validation is temporarily unavailable",
        ) from None
    if not result.valid:
        raise HTTPException(status_code=422, detail=result.to_dict())
    validated_candidate = result.candidate
    if not isinstance(validated_candidate, FlowDefinition):
        report_authoring_validation_engine_failure(
            artifact_kind="flow",
            phase="save",
        )
        raise HTTPException(
            status_code=500,
            detail="Flow validation is temporarily unavailable",
        )
    return validated_candidate.model_dump(mode="json")


def _validated_flow_definition(
    flow_definition: FlowDefinition,
    *,
    db_user_id: int | None = None,
    enforce_agent_references: bool = False,
    active_group_ids: list[str] | None = None,
    preserve_historical_attachments: bool = False,
    entries_by_node: dict[str, dict[str, Any] | None] | None = None,
) -> FlowDefinition:
    """Return a flow definition hydrated with metadata-backed validation defaults."""

    if entries_by_node is None:
        agent_registry, unresolvable_custom_agent_ids = _validation_attachment_agent_registry(
            flow_definition, db_user_id=db_user_id, active_group_ids=active_group_ids,
        )
        unresolved_nodes = {
            node.id for node in flow_definition.nodes
            if node.data.agent_id in unresolvable_custom_agent_ids
        }
    else:
        agent_registry = None
        unresolved_nodes = {node_id for node_id, entry in entries_by_node.items() if entry is None}
    validation_input = flow_definition
    preserved_attachment_data: dict[
        str,
        tuple[
            list[FlowValidationAttachmentSelection],
            list[FlowValidationAttachmentGroup],
        ],
    ] = {}
    preserved_edges = None
    override_sources = {
        edge.source for edge in flow_definition.edges
        if edge.role == VALIDATION_ATTACHMENT_EDGE_ROLE
    }
    override_sources.update(
        node.id for node in flow_definition.nodes
        if any(group.state in {"replaced", "supplemental"} for group in node.data.validation_groups)
    )
    preserved_node_ids = unresolved_nodes | override_sources
    if preserve_historical_attachments and preserved_node_ids:
        validation_input = flow_definition.model_copy(deep=True)
        attachment_node_ids: set[str] = set()
        for node in validation_input.nodes:
            if node.id not in preserved_node_ids:
                continue
            attachment_node_ids.add(node.id)
            preserved_attachment_data[node.id] = (
                node.data.validation_attachments,
                node.data.validation_groups,
            )
            node.data.validation_attachments = []
            node.data.validation_groups = []
        preserved_edges = validation_input.edges
        validation_input.edges = [
            edge
            for edge in validation_input.edges
            if not (
                edge.role == VALIDATION_ATTACHMENT_EDGE_ROLE
                and edge.source in attachment_node_ids
            )
        ]
    try:
        if entries_by_node is not None:
            validated = apply_flow_validation_attachment_defaults(
                validation_input, entries_by_node=entries_by_node,
            )
        elif agent_registry is None:
            validated = apply_flow_validation_attachment_defaults(validation_input)
        else:
            validated = apply_flow_validation_attachment_defaults(
                validation_input,
                agent_registry=agent_registry,
            )
    except FlowValidationAttachmentError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if enforce_agent_references:
        _validate_flow_agent_references(
            validated,
            db_user_id=db_user_id,
            active_group_ids=active_group_ids,
        )
    for node in validated.nodes:
        preserved = preserved_attachment_data.get(node.id)
        if preserved is None:
            continue
        node.data.validation_attachments, node.data.validation_groups = preserved
    if preserved_edges is not None:
        validated.edges = preserved_edges
    return validated


def _validation_attachment_agent_registry(
    flow_definition: FlowDefinition,
    *,
    db_user_id: int | None,
    active_group_ids: list[str] | None = None,
) -> tuple[dict[str, dict[str, Any]] | None, set[str]]:
    """Add visible custom extractors to the validation-attachment registry."""

    if db_user_id is None:
        return None, set()

    custom_agent_ids = sorted(
        {
            str(node.data.agent_id or "").strip()
            for node in flow_definition.nodes
            if str(node.data.agent_id or "").strip().startswith("ca_")
        }
    )
    custom_entries: dict[str, dict[str, Any]] = {}
    unresolvable_custom_agent_ids: set[str] = set()
    for agent_id in custom_agent_ids:
        try:
            metadata = get_active_visible_agent_metadata(
                agent_id,
                db_user_id=db_user_id,
                authenticated_groups=list(active_group_ids or []),
            )
        except ValueError:
            unresolvable_custom_agent_ids.add(agent_id)
            continue
        curation = metadata.get("curation") if isinstance(metadata, dict) else None
        if not isinstance(curation, dict) or not str(
            curation.get("domain_pack_id") or ""
        ).strip():
            unresolvable_custom_agent_ids.add(agent_id)
            continue
        custom_entries[agent_id] = metadata

    if not custom_entries:
        return None, unresolvable_custom_agent_ids
    return {**AGENT_REGISTRY, **custom_entries}, unresolvable_custom_agent_ids


def _flow_agent_policy_entry(
    agent_id: str,
    *,
    db_user_id: int | None,
    active_group_ids: list[str] | None = None,
) -> dict[str, Any] | None:
    """Return the metadata needed to enforce ordinary-flow-step policy."""

    metadata_kwargs: dict[str, Any] = {}
    if db_user_id is not None:
        metadata_kwargs["db_user_id"] = db_user_id
    metadata_kwargs["authenticated_groups"] = list(active_group_ids or [])

    try:
        metadata = get_active_visible_agent_metadata(agent_id, **metadata_kwargs)
    except ValueError:
        return None

    if not isinstance(metadata, dict):
        return None

    category = str(metadata.get("category") or "").strip().lower()
    subcategory = str(metadata.get("subcategory") or "").strip().lower()
    output_schema_key = str(
        metadata.get("output_schema_key") or metadata.get("output_schema") or ""
    ).strip()
    is_extraction = "extract" in category or "extract" in subcategory
    is_typed_validation = bool(
        "validation" in category
        and output_schema_key
        and resolve_output_schema(output_schema_key) is not None
    )

    return {
        "name": metadata.get("display_name", agent_id),
        "category": metadata.get("category") or "",
        "subcategory": metadata.get("subcategory") or "",
        "output_schema_key": output_schema_key or None,
        "is_active": metadata.get("is_active", True),
        "visible": metadata.get("visible", True),
        "visibility": metadata.get("visibility"),
        "produces_flow_artifacts": is_extraction or is_typed_validation,
        "supervisor": metadata.get("supervisor") or {},
        "curation": metadata.get("curation"),
    }


def _validate_flow_agent_references(
    flow_definition: FlowDefinition,
    *,
    db_user_id: int | None,
    active_group_ids: list[str] | None = None,
) -> None:
    """Reject flows that reference agent_ids unavailable to the saving user."""

    missing_references = _missing_flow_agent_reference_messages(
        flow_definition,
        db_user_id=db_user_id,
        active_group_ids=active_group_ids,
    )
    if missing_references:
        raise HTTPException(
            status_code=422,
            detail=_missing_flow_agent_references_detail(missing_references),
        )


def _missing_flow_agent_reference_messages(
    flow_definition: FlowDefinition,
    *,
    db_user_id: int | None,
    active_group_ids: list[str] | None = None,
    entries_by_node: dict[str, dict[str, Any] | None] | None = None,
) -> list[str]:
    """Return messages for flow nodes that reference unavailable agents."""

    missing_references: list[str] = []
    for node in flow_definition.nodes:
        agent_id = str(node.data.agent_id or "").strip()
        if not agent_id or agent_id == "task_input":
            continue
        policy_entry = (
            entries_by_node[node.id]
            if entries_by_node is not None and node.id in entries_by_node
            else _flow_agent_policy_entry(
                agent_id, db_user_id=db_user_id, active_group_ids=active_group_ids,
            )
        )
        if policy_entry is not None:
            curation = policy_entry.get("curation")
            has_domain_pack = isinstance(curation, dict) and bool(
                str(curation.get("domain_pack_id") or "").strip()
            )
            if (
                agent_id.startswith("ca_")
                and node.data.validation_attachments
                and not has_domain_pack
            ):
                agent_name = str(node.data.agent_display_name or agent_id)
                missing_references.append(
                    f"node '{node.id}' ({agent_name}) references agent_id "
                    f"'{agent_id}', which no longer declares validation attachments"
                )
            continue
        agent_name = str(node.data.agent_display_name or agent_id)
        missing_references.append(
            f"node '{node.id}' ({agent_name}) references missing agent_id '{agent_id}'"
        )

    return missing_references


def _missing_flow_agent_references_detail(missing_references: list[str]) -> str:
    """Build the curator-facing unavailable-agent validation message."""

    return (
        "Flow references unavailable agent(s): "
        + "; ".join(missing_references)
        + ". Re-select an available agent before saving or running this flow."
    )


def _refused_step_warnings(
    flow_definition: FlowDefinition,
    *,
    entries_by_node: Mapping[str, Mapping[str, Any] | None],
    db_user_id: int | None,
    active_group_ids: list[str] | None,
    owner: bool,
) -> list[FlowValidationWarning]:
    """Mark each step the flow policy refuses, so the opened flow names it.

    The same description as the save refusal; a saved flow still opens.
    """
    warnings = []
    for node in flow_definition.nodes:
        agent_id = str(node.data.agent_id or "").strip()
        if not agent_id or agent_id == "task_input":
            continue
        entry = (
            entries_by_node[node.id]
            if node.id in entries_by_node
            else _flow_agent_policy_entry(agent_id, db_user_id=db_user_id, active_group_ids=active_group_ids)
        )
        refused = refused_flow_step(agent_id, entry, active_group_ids=list(active_group_ids or []), owner=owner)
        if refused is None:
            continue
        warnings.append(FlowValidationWarning(
            type="CRITICAL", code=refused.save_code, node_id=node.id,
            path=f"flow_definition.nodes.{node.id}", message=refused.explanation,
        ))
    return warnings


def _flow_to_response(
    flow: CurationFlow,
    *,
    viewer_user_id: int,
    active_group_ids: list[str] | None = None,
    db: Session | None = None,
) -> FlowResponse:
    """Convert a stored flow to an API response with validation defaults hydrated."""

    try:
        validate_persisted_flow_definition(flow.flow_definition)
    except PersistedFlowMigrationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    resolved = resolve_flow_execution_revisions(
        db, FlowDefinition.model_validate(flow.flow_definition),
        user_id=viewer_user_id, active_group_ids=list(active_group_ids or []),
    )
    flow_definition = _validated_flow_definition(
        resolved.definition,
        db_user_id=viewer_user_id,
        active_group_ids=active_group_ids,
        preserve_historical_attachments=True,
        entries_by_node=resolved.entries_by_node,
    )
    missing_references = _missing_flow_agent_reference_messages(
        flow_definition,
        db_user_id=viewer_user_id,
        active_group_ids=active_group_ids,
        entries_by_node=resolved.entries_by_node,
    )
    validation_warnings = [
        FlowValidationWarning(type="CRITICAL" if finding.severity == "error" else "WARNING", message=finding.message,
                              code=finding.code, node_id=finding.node_id, path=finding.path)
        for finding in resolved.findings
    ]
    validation_warnings.extend(_refused_step_warnings(
        flow_definition, entries_by_node=resolved.entries_by_node,
        db_user_id=viewer_user_id, active_group_ids=active_group_ids,
        owner=flow.user_id == viewer_user_id,
    ))
    if (any(edge.role == VALIDATION_ATTACHMENT_EDGE_ROLE for edge in flow_definition.edges)
            or any(group.state in {"replaced", "supplemental"}
                   for node in flow_definition.nodes for group in node.data.validation_groups)):
        validation_warnings.append(FlowValidationWarning(
            type="CRITICAL", code="unsupported_validator_override",
            message=("Replacement and supplemental validators are not supported in flows. "
                     "Remove the validator attachment connection and unused validator step, "
                     "then use the extractor's automatic checks."),
        ))
    if missing_references:
        validation_warnings.append(
            FlowValidationWarning(
                type="CRITICAL",
                message=_missing_flow_agent_references_detail(missing_references),
            )
        )
    return FlowResponse(
        id=flow.id,
        user_id=flow.user_id,
        visibility=flow.visibility,
        project_id=flow.project_id,
        shared_at=flow.shared_at,
        is_owner=flow.user_id == viewer_user_id,
        name=flow.name,
        description=flow.description,
        flow_definition=flow_definition,
        execution_count=flow.execution_count,
        last_executed_at=flow.last_executed_at,
        created_at=flow.created_at,
        updated_at=flow.updated_at,
        validation_warnings=validation_warnings,
        has_critical_issues=any(
            warning.type == "CRITICAL" for warning in validation_warnings
        ),
    )


async def verify_flow_ownership(
    db: Session,
    flow_id: UUID,
    auth_user: Dict[str, Any]
) -> CurationFlow:
    """Verify flow ownership and return flow if authorized.

    Args:
        db: Database session
        flow_id: Flow UUID to check
        auth_user: Authenticated user from AWS Cognito JWT

    Returns:
        CurationFlow if user owns it

    Raises:
        HTTPException: 404 if flow not found (including soft-deleted), 403 if not owned by user
    """
    # Get database user (creates if first login)
    db_user = await provision_user_async(principal_from_claims(auth_user))

    # Query flow - only active flows (is_active=True)
    flow = db.query(CurationFlow).filter(
        CurationFlow.id == flow_id,
        CurationFlow.is_active == True  # noqa: E712 - SQLAlchemy requires == for SQL
    ).first()

    if not flow:
        raise HTTPException(
            status_code=404,
            detail=f"Flow with ID {flow_id} not found"
        )

    # Verify ownership - return 403 for cross-user access
    if flow.user_id != db_user.id:
        raise HTTPException(
            status_code=403,
            detail="You do not have permission to access this flow"
        )

    return flow


def _flow_to_summary_response(flow: CurationFlow, viewer_user_id: int) -> FlowSummaryResponse:
    """Convert CurationFlow to FlowSummaryResponse with step_count.

    The step_count is computed from the number of nodes in flow_definition.
    """
    # Count nodes in flow_definition JSONB
    nodes = flow.flow_definition.get("nodes", []) if flow.flow_definition else []
    step_count = len(nodes)

    return FlowSummaryResponse(
        id=flow.id,
        user_id=flow.user_id,
        visibility=flow.visibility,
        project_id=flow.project_id,
        shared_at=flow.shared_at,
        is_owner=flow.user_id == viewer_user_id,
        name=flow.name,
        description=flow.description,
        step_count=step_count,
        execution_count=flow.execution_count,
        last_executed_at=flow.last_executed_at,
        created_at=flow.created_at,
        updated_at=flow.updated_at,
    )


def _safe_attachment_filename(filename: str) -> str:
    """Sanitize attachment filenames to prevent header injection."""

    return (
        filename
        .replace('"', "'")
        .replace("\r", "")
        .replace("\n", "")
        .replace("\x00", "")
    )


@router.get("", response_model=FlowListResponse)
async def list_flows(
    page: int = Query(1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(DEFAULT_FLOW_LIST_PAGE_SIZE, ge=1, le=100, description="Items per page (max 100)"),
    user: Dict[str, Any] = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> FlowListResponse:
    """List visible flows with pagination.

    Returns active owned and project-shared flows visible to the authenticated user,
    ordered by updated_at descending (most recently modified first).
    """
    # Get database user
    db_user = await provision_user_async(principal_from_claims(user))

    # Count total flows for user
    total_query = select(func.count(CurationFlow.id)).where(
        visible_flow_filter(db_user.id),
        CurationFlow.is_active == True  # noqa: E712
    )
    total = db.scalar(total_query) or 0

    # Paginate query
    offset = (page - 1) * page_size
    flows_query = (
        select(CurationFlow)
        .where(
            visible_flow_filter(db_user.id),
            CurationFlow.is_active == True  # noqa: E712
        )
        .order_by(CurationFlow.updated_at.desc())
        .offset(offset)
        .limit(page_size)
    )
    flows = db.scalars(flows_query).all()

    # Convert to summary responses (excludes full flow_definition)
    flow_summaries = [_flow_to_summary_response(flow, db_user.id) for flow in flows]

    logger.info('Listed %s flows for user %s (page %s)', len(flow_summaries), db_user.id, page)

    return FlowListResponse(
        flows=flow_summaries,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/runs/{flow_run_id}/evidence/export")
async def export_flow_evidence(
    flow_run_id: str,
    export_format: FlowEvidenceExportFormat = Query(
        ...,
        alias="format",
        description="Evidence export format: csv, tsv, or json",
    ),
    user: Dict[str, Any] = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> Response:
    """Export persisted, deduplicated flow evidence for one flow run."""

    auth_user_id = str(user.get("sub") or user.get("uid") or "").strip()
    if not auth_user_id:
        raise HTTPException(status_code=401, detail="Missing authenticated user subject")

    try:
        extraction_results = resolve_authorized_flow_run_extraction_results(
            db=db,
            flow_run_id=flow_run_id,
            user_id=auth_user_id,
        )
        artifact = build_flow_evidence_export_artifact(
            flow_run_id=flow_run_id,
            extraction_results=extraction_results,
            export_format=export_format,
            text_papers=owned_historical_text_papers(
                db, (record.document_id for record in extraction_results), auth_user_id,
            ),
        )
    except FlowRunEvidenceExportNotFoundError as exc:
        raise_sanitized_http_exception(
            logger,
            status_code=404,
            detail="Flow run evidence not found",
            log_message=f"Flow evidence export requested for missing flow run {flow_run_id}",
            exc=exc,
            level=logging.WARNING,
        )
    except FlowRunEvidenceExportPermissionError as exc:
        raise_sanitized_http_exception(
            logger,
            status_code=403,
            detail="Not authorized to export flow run evidence",
            log_message=(
                f"Unauthorized flow evidence export attempt for flow run {flow_run_id} "
                f"by user {auth_user_id}"
            ),
            exc=exc,
            level=logging.WARNING,
        )
    except FlowRunEvidenceExportDataError as exc:
        raise_sanitized_http_exception(
            logger,
            status_code=500,
            detail="Failed to export flow run evidence",
            log_message=f"Failed to build flow evidence export for flow run {flow_run_id}",
            exc=exc,
        )

    safe_filename = _safe_attachment_filename(artifact.filename)

    logger.info(
        "Exported %s evidence records for flow run %s as %s",
        artifact.record_count,
        flow_run_id,
        export_format.value,
    )

    return Response(
        content=artifact.payload_text,
        media_type=artifact.content_type,
        headers={
            "Content-Disposition": f'attachment; filename="{safe_filename}"',
        },
    )


@router.post("/validate-draft")
async def validate_flow_draft(
    request: FlowDraftValidationRequest,
    user: Dict[str, Any] = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Canonically validate a proposal candidate without persisting or applying it."""

    auth_sub = str(user.get("sub") or "").strip()
    db_user = db.query(User).filter(User.auth_sub == auth_sub).one_or_none()
    active_group_ids = get_groups_from_provider_groups(user.get("cognito:groups", []))
    context = AuthoringValidationContext.from_values(
        db_user_id=getattr(db_user, "id", None),
        active_group_ids=active_group_ids,
        expected_draft_fingerprint=request.expected_draft_fingerprint,
        current_draft_fingerprint=request.current_draft_fingerprint,
    )
    restoration_findings = None
    if request.restoration_base is not None:
        from src.lib.agent_studio.flow_restoration import inspect_instruction_restoration

        candidate = request.flow_definition
        if isinstance(candidate, FlowDefinition):
            candidate = candidate.model_dump(mode="json", exclude_unset=True)
        restoration_findings = inspect_instruction_restoration(request.restoration_base, candidate)
        if (restoration_findings is None
                or request.expected_draft_fingerprint != request.current_draft_fingerprint):
            raise HTTPException(status_code=422, detail="The draft is not an unchanged Initial Instructions restoration.")
    if not isinstance(request.flow_definition, FlowDefinition):
        from pydantic import ValidationError
        try:
            request.flow_definition = FlowDefinition.model_validate(
                request.flow_definition, context={"instruction_restoration": restoration_findings is not None},
            )
        except ValidationError:
            raise HTTPException(status_code=422, detail="The flow definition is invalid.") from None
    resolved = resolve_flow_execution_revisions(
        db, request.flow_definition, user_id=context.db_user_id,
        active_group_ids=active_group_ids,
    )

    def _apply_defaults(candidate: FlowDefinition) -> FlowDefinition:
        if resolved.entries_by_node:
            return apply_flow_validation_attachment_defaults(
                candidate, entries_by_node=resolved.entries_by_node, db=db,
            )
        agent_registry, _ = _validation_attachment_agent_registry(
            candidate,
            db_user_id=context.db_user_id,
            active_group_ids=active_group_ids,
        )
        return apply_flow_validation_attachment_defaults(
            candidate,
            **(
                {"agent_registry": agent_registry} if agent_registry is not None else {}
            ),
        )

    try:
        result = validate_flow_authoring_draft(
            request.flow_definition if restoration_findings is not None else resolved.definition,
            context=context,
            resolve_agent=lambda agent_id, auth: _flow_agent_policy_entry(
                agent_id,
                db_user_id=auth.db_user_id,
                active_group_ids=list(auth.active_group_ids),
            ),
            apply_attachment_defaults=_apply_defaults,
            phase=request.phase,
            enforce_agent_references=True,
            enforce_agent_step_policy=True,
            entries_by_node=resolved.entries_by_node,
            contract_findings=resolved.findings,
            projection_catalogs=resolved.projection_catalogs,
            instruction_restoration=restoration_findings is not None,
            hydrate_attachment_defaults=restoration_findings is None,
        )
    except Exception:
        report_authoring_validation_engine_failure(
            artifact_kind="flow",
            phase=request.phase,
        )
        raise HTTPException(
            status_code=500,
            detail="Flow validation is temporarily unavailable",
        ) from None
    logger.info(
        "Validated transient Flow Builder draft: phase=%s valid=%s findings=%s",
        request.phase,
        result.valid,
        len(result.findings),
    )
    response = result.to_dict()
    if restoration_findings is not None and request.restoration_base is not None:
        from src.lib.agent_studio.flow_restoration import inspect_instruction_restoration
        from src.lib.agent_studio.flow_tools import _proposal_candidate_payload
        preserved = result.candidate is not None and inspect_instruction_restoration(
            request.restoration_base, _proposal_candidate_payload(result.candidate),
        ) is not None
        response["restoration_only"] = result.valid and preserved
        response["valid"] = result.valid and preserved and not restoration_findings
        response["findings"] += [finding.to_dict() for finding in restoration_findings]
    return response


@router.get("/{flow_id}", response_model=FlowResponse)
async def get_flow(
    flow_id: UUID,
    user: Dict[str, Any] = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> FlowResponse:
    """Get a single flow by ID.

    Returns the full flow including flow_definition.
    """
    db_user = await provision_user_async(principal_from_claims(user))
    flow = get_visible_flow(db, flow_id, db_user.id)

    logger.info('Retrieved flow %s for user %s', flow_id, db_user.id)

    return _flow_to_response(
        flow,
        viewer_user_id=db_user.id,
        db=db,
        active_group_ids=get_groups_from_provider_groups(
            user.get("cognito:groups", [])
        ),
    )


@router.post("", response_model=FlowResponse, status_code=201)
async def create_flow(
    request: CreateFlowRequest,
    user: Dict[str, Any] = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> FlowResponse:
    """Create a new flow.

    The flow name must be unique for the user (among active flows).
    """
    # Get database user
    db_user = await provision_user_async(principal_from_claims(user))
    active_group_ids = get_groups_from_provider_groups(user.get("cognito:groups", []))

    # Create flow model
    flow = CurationFlow(
        user_id=db_user.id,
        visibility="private",
        project_id=None,
        shared_at=None,
        name=request.name,
        description=request.description,
        flow_definition=_validated_flow_definition_payload(
            request.flow_definition,
            db_user_id=db_user.id,
            enforce_agent_references=True,
            enforce_agent_step_policy=True,
            active_group_ids=active_group_ids,
            db=db,
        ),
    )

    try:
        db.add(flow)
        db.commit()
        db.refresh(flow)
    except Exception as e:
        db.rollback()
        original = e.orig if isinstance(e, IntegrityError) else e
        diagnostic = getattr(original, "diag", None)
        if (
            isinstance(e, IntegrityError)
            and getattr(original, "pgcode", None) == "23505"
            and getattr(diagnostic, "constraint_name", None) == "uq_user_flow_name_active"
        ):
            raise HTTPException(
                status_code=409,
                detail="A flow with this name already exists"
            ) from None
        # The API owns persistence after Agent Studio's side-effect-free proposal.
        # Report once through the HTTP facade without retaining SQL or flow content.
        raise_sanitized_http_exception(
            logger,
            status_code=500,
            detail="Database error while creating flow",
            log_message="Unexpected database error creating flow",
            exc=_sanitized_flow_db_error(type(original).__name__, operation="create"),
        )

    logger.info("Created flow %s '%s' for user %s", flow.id, flow.name, db_user.id)

    return _flow_to_response(flow, viewer_user_id=flow.user_id, active_group_ids=active_group_ids, db=db)


@router.put("/{flow_id}", response_model=FlowResponse)
async def update_flow(
    flow_id: UUID,
    request: UpdateFlowRequest,
    user: Dict[str, Any] = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> FlowResponse:
    """Update an existing flow (partial update).

    Only provided fields are updated. Flow name must remain unique for the user.
    """
    logger.info('[Flow Update] Starting update for flow %s', flow_id)
    logger.debug(
        "[Flow Update] Request payload: name=%s, description=%s, flow_definition=%s",
        request.name is not None,
        request.description is not None,
        request.flow_definition is not None,
    )

    flow = await verify_flow_ownership(db, flow_id, user)
    active_group_ids = get_groups_from_provider_groups(user.get("cognito:groups", []))
    logger.debug(
        "[Flow Update] Current flow state: name='%s', updated_at=%s",
        flow.name,
        flow.updated_at,
    )

    # Track what was updated for logging
    updates = []

    # Update name if provided
    if request.name is not None:
        logger.debug("[Flow Update] Changing name: '%s' -> '%s'", flow.name, request.name)
        flow.name = request.name
        updates.append("name")

    # Update description if provided (empty string clears it)
    if request.description is not None:
        flow.description = request.description if request.description else None
        updates.append("description")

    # Update flow_definition if provided
    if request.flow_definition is not None:
        # Log node count for visibility without dumping entire definition
        node_count = len(request.flow_definition.nodes) if request.flow_definition.nodes else 0
        edge_count = len(request.flow_definition.edges) if request.flow_definition.edges else 0
        logger.debug('[Flow Update] Updating flow_definition: %s nodes, %s edges', node_count, edge_count)
        save_flow_definition(db, flow, request.flow_definition, active_group_ids=active_group_ids)
        updates.append("flow_definition")

    # Only commit if something changed
    if updates:
        logger.info('[Flow Update] Committing changes to flow %s: %s', flow_id, ', '.join(updates))
        try:
            db.commit()
            logger.debug('[Flow Update] Commit completed, refreshing flow object')
            db.refresh(flow)
            logger.info('[Flow Update] Success - flow %s updated_at now: %s', flow_id, flow.updated_at)
        except IntegrityError as e:
            db.rollback()
            # Check if it's a unique constraint violation on name
            if "uq_user_flow_name_active" in str(e.orig).lower():
                raise HTTPException(
                    status_code=409,
                    detail="A flow with this name already exists"
                )
            # Wrap other integrity errors to avoid exposing database internals
            raise_sanitized_http_exception(
                logger,
                status_code=500,
                detail="Database error while updating flow",
                log_message=f"Unexpected database integrity error updating flow {flow_id}",
                exc=_sanitized_flow_db_error(type(e.orig).__name__, operation="update"),
            )
    else:
        logger.info('[Flow Update] No changes detected for flow %s', flow_id)

    return _flow_to_response(flow, viewer_user_id=flow.user_id, active_group_ids=active_group_ids, db=db)


@router.delete("/{flow_id}", response_model=OperationResult)
async def delete_flow(
    flow_id: UUID,
    user: Dict[str, Any] = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> OperationResult:
    """Soft delete a flow by setting is_active=False.

    The flow is not removed from the database, just marked as inactive.
    Deleted flows no longer appear in list queries or can be accessed.
    """
    flow = await verify_flow_ownership(db, flow_id, user)

    # Soft delete - set is_active to False
    flow.is_active = False
    db.commit()

    logger.info("Soft-deleted flow %s '%s'", flow_id, flow.name)

    return OperationResult(
        success=True,
        message=f"Flow '{flow.name}' has been deleted",
        operation="delete_flow",
    )


@router.post("/{flow_id}/share", response_model=FlowResponse)
async def share_flow(
    flow_id: UUID,
    request: ShareFlowRequest,
    user: Dict[str, Any] = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> FlowResponse:
    """Owner-controlled sharing; private visibility revokes project access."""
    flow = await verify_flow_ownership(db, flow_id, user)
    project_id = None
    if request.visibility == "project":
        try:
            project_id = get_primary_project_id_for_user(db, flow.user_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    flow.visibility = request.visibility
    flow.project_id = project_id
    flow.shared_at = datetime.now(timezone.utc) if project_id is not None else None
    db.commit()
    db.refresh(flow)
    return _flow_to_response(
        flow, viewer_user_id=flow.user_id, db=db,
        active_group_ids=get_groups_from_provider_groups(user.get("cognito:groups", [])),
    )


@router.post("/{flow_id}/clone", response_model=FlowResponse, status_code=201)
async def clone_flow(
    flow_id: UUID,
    request: CloneFlowRequest,
    user: Dict[str, Any] = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> FlowResponse:
    """Clone a visible definition privately; never copy run history or statistics."""
    db_user = await provision_user_async(principal_from_claims(user))
    source = get_visible_flow(db, flow_id, db_user.id)
    visible = _flow_to_response(
        source, viewer_user_id=db_user.id, db=db,
        active_group_ids=get_groups_from_provider_groups(user.get("cognito:groups", [])),
    )
    if visible.has_critical_issues:
        raise HTTPException(status_code=422, detail=visible.validation_warnings[0].message)
    return await create_flow(
        CreateFlowRequest(
            name=request.name or generate_clone_name(db, db_user.id, source.name),
            description=source.description,
            flow_definition=visible.flow_definition,
        ),
        user=user, db=db,
    )
