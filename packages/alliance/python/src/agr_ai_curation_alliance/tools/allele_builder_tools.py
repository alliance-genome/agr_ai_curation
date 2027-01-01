"""Per-domain builder tools for the allele extractor (Phase 4 envelope -> builder migration).

Thin domain adapter over the project-agnostic ``ExtractionBuilderWorkspace`` engine and the
shared ``finalize_builder_extraction`` orchestration. Mirrors ``gene_builder_tools.py`` /
``phenotype_builder_tools.py`` but adapted to the allele 4-object pending association graph
target (Reference + AlleleMention + EvidenceQuote(s) + AllelePaperEvidenceAssociation):

  * MENTION-ONLY: the candidate stages the exact paper mention text plus OPTIONAL validator
    selector context (normalized_hint / associated_gene / taxon) and source mentions; the active
    ``allele_mention_reference_validation`` binding resolves allele identity at validation time.
    The extractor NEVER stages an allele identifier or an Allele object.
  * NO controlled fields resolved at extraction (the allele validator owns identity,
    mutation-type SO terms, and all CVs); staging requires evidence — same posture as gene.
  * NO mirror/projection fields (allele declares no ``materializes_to_field_paths``).

Tool names match the allele extractor prompt/agent: ``stage_allele_observation``,
``patch_allele_observation``, ``discard_allele_observation``,
``list_staged_allele_observations``, ``finalize_allele_extraction``.
"""

from __future__ import annotations

from typing import Annotated, Any, List, Mapping, Optional, Sequence

from agr_ai_curation_runtime.function_tools import function_tool
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictStr,
    ValidationError,
    field_validator,
    model_validator,
)

from agr_ai_curation_runtime.agr_lookup import (
    LOOKUP_STATUS_BLOCKED,
    LOOKUP_STATUS_SUCCESS,
    attempt_query as _attempt_query,
)
from agr_ai_curation_runtime.extraction_builder import (
    CANDIDATE_STATUS_VALID,
    ExtractionBuilderError,
    get_active_extraction_builder_workspace,
)
from agr_ai_curation_runtime.evidence_workspace import get_active_evidence_records_snapshot
from agr_ai_curation_runtime.extraction_trace_events import write_extraction_trace_event

from agr_ai_curation_alliance.domain_packs.allele import (
    ALLELE_ASSOCIATION_OBJECT_TYPE,
    ALLELE_DOMAIN_PACK_ID,
    ALLELE_MATERIALIZER_ID,
    ALLELE_MAX_CITED_REFERENCES_ENV,
    get_allele_max_cited_references,
    materialize_allele_builder_state,
    normalize_cited_reference,
)

# Shared result/builder-summary helpers live in the sibling agr_curation module.
from .agr_curation import (
    AgrQueryResult,
    _builder_finalization_summary,
    _builder_summary,
    _builder_candidate_list,
    _search_builder_candidates,
    _ok,
    get_builder_patch_max_updates,
    patch_update_argument,
    patch_updates_for_trace,
    validate_builder_patch_updates,
)
from .builder_finalization import finalize_builder_extraction
from .builder_rationale import (
    document_rationale_arg,
    normalize_rationale,
)


# Patch field paths that map staging-input names to allele candidate staged-field names.
_ALLELE_PATCH_FIELD_PATHS = frozenset(
    {
        "validation_guidance",
        "mention",
        "normalized_hint",
        "associated_gene",
        "taxon",
        "reference_title",
        "reference_filename",
        "source_mentions",
        "cited_references",
        "evidence_record_ids",
        "rationale",
    }
)


class _StrictToolModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AlleleCitedReferenceInput(_StrictToolModel):
    """Structured bibliography citation associated with an allele mention in the paper."""

    citation_label: Optional[StrictStr] = Field(
        default=None,
        description="In-text citation number or label as written in the paper (for example '28', '[47]', or 'Ref 19').",
    )
    author_year: Optional[StrictStr] = Field(
        default=None,
        description="First author and publication year from the paper or bibliography (for example 'Kong et al., 2018').",
    )
    pmid: Optional[StrictStr] = Field(
        default=None,
        description="PubMed ID when explicitly present in the paper's bibliography (for example 'PMID:29532590' or '29532590'). Never fabricate from memory.",
    )
    doi: Optional[StrictStr] = Field(
        default=None,
        description="DOI when explicitly present in the paper's bibliography (for example 'DOI:10.1002/advs.202505491' or '10.1002/advs.202505491'). Never fabricate from memory.",
    )
    reference_curie: Optional[StrictStr] = Field(
        default=None,
        description="Other explicit reference CURIE from the paper's bibliography when present (for example 'AGRKB:...', 'MGI:...', or 'PMCID:PMC...').",
    )

    @model_validator(mode="after")
    def _normalize_and_require_any(self) -> "AlleleCitedReferenceInput":
        normalized = normalize_cited_reference(self.model_dump())
        if normalized is None:
            raise ValueError(
                "cited_references entry must include at least one non-empty field "
                "(citation_label, author_year, pmid, doi, or reference_curie)"
            )
        self.citation_label = normalized.get("citation_label")
        self.author_year = normalized.get("author_year")
        self.pmid = normalized.get("pmid")
        self.doi = normalized.get("doi")
        self.reference_curie = normalized.get("reference_curie")
        return self


def _validate_cited_references_list(
    value: Optional[List[AlleleCitedReferenceInput]],
) -> Optional[List[AlleleCitedReferenceInput]]:
    if value is None:
        return None
    limit = get_allele_max_cited_references()
    if len(value) > limit:
        raise ValueError(
            f"cited_references must contain at most {limit} entries "
            f"(configured by {ALLELE_MAX_CITED_REFERENCES_ENV})"
        )
    deduped: List[AlleleCitedReferenceInput] = []
    seen: set[tuple[tuple[str, str], ...]] = set()
    for item in value:
        dumped = {k: v for k, v in item.model_dump().items() if v is not None}
        key = tuple(sorted(dumped.items()))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


class AlleleStageInput(_StrictToolModel):
    validation_guidance: Optional[StrictStr] = Field(
        default=None,
        description="One short advisory sentence conveying relevant configured validation rules and evidence-backed context for this finding; not source evidence or a resolved identity",
    )
    pending_ref_id: StrictStr
    mention: StrictStr
    evidence_record_ids: List[StrictStr] = Field(min_length=1)
    source_mentions: List[StrictStr] = Field(
        min_length=1,
        description=(
            "Exact short paper phrases that name or anchor this finding; "
            "validators use them for lookup and disambiguation context, while "
            "verified quote/provenance stays in evidence_record_ids."
        ),
    )
    rationale: StrictStr
    normalized_hint: Optional[StrictStr] = None
    associated_gene: Optional[StrictStr] = None
    taxon: Optional[StrictStr] = None
    reference_title: Optional[StrictStr] = None
    reference_filename: Optional[StrictStr] = None
    cited_references: Optional[List[AlleleCitedReferenceInput]] = Field(
        default=None,
        description=(
            "Structured citations from the paper that point to the provenance of this allele "
            "(citation_label, author_year, and resolved pmid/doi/reference_curie when present in the bibliography). "
            "Validators use these as corroborating evidence and candidate discovery, never blind auto-resolution."
        ),
    )

    @field_validator("pending_ref_id", "mention")
    @classmethod
    def _non_empty_string(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("value must be non-empty")
        return cleaned

    @field_validator("source_mentions")
    @classmethod
    def _non_empty_mentions(cls, value: List[str]) -> List[str]:
        cleaned = [str(item).strip() for item in value if str(item).strip()]
        if not cleaned:
            raise ValueError("source_mentions must contain at least one non-empty value")
        return cleaned

    @field_validator("cited_references")
    @classmethod
    def _bounded_cited_references(
        cls, value: Optional[List[AlleleCitedReferenceInput]]
    ) -> Optional[List[AlleleCitedReferenceInput]]:
        return _validate_cited_references_list(value)

    @field_validator("rationale")
    @classmethod
    def _valid_rationale(cls, value: str) -> str:
        return normalize_rationale(value)


class AllelePatchUpdateInput(_StrictToolModel):
    field_path: StrictStr
    string_value: Optional[StrictStr] = None
    string_list_value: Optional[List[StrictStr]] = Field(default=None)
    cited_references_value: Optional[List[AlleleCitedReferenceInput]] = Field(default=None)

    @field_validator("field_path")
    @classmethod
    def _known_field_path(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned not in _ALLELE_PATCH_FIELD_PATHS:
            raise ValueError(f"field_path must be one of {sorted(_ALLELE_PATCH_FIELD_PATHS)}")
        return cleaned

    @field_validator("cited_references_value")
    @classmethod
    def _bounded_cited_references(
        cls, value: Optional[List[AlleleCitedReferenceInput]]
    ) -> Optional[List[AlleleCitedReferenceInput]]:
        return _validate_cited_references_list(value)

    @model_validator(mode="after")
    def _validate_cited_references_patch_shape(self) -> "AllelePatchUpdateInput":
        if self.field_path == "cited_references":
            if self.string_value is not None or self.string_list_value is not None:
                raise ValueError(
                    "cited_references patch must supply cited_references_value, not string_value or string_list_value"
                )
            if self.cited_references_value is None:
                raise ValueError(
                    "cited_references patch requires cited_references_value (pass [] explicitly to clear)"
                )
        elif self.cited_references_value is not None:
            raise ValueError(
                "cited_references_value is only valid when field_path is 'cited_references'"
            )
        return self


class AllelePatchInput(_StrictToolModel):
    candidate_id: StrictStr
    pending_ref_id: StrictStr
    updates: List[AllelePatchUpdateInput] = Field(min_length=1)

    @field_validator("updates")
    @classmethod
    def _bounded_updates(
        cls, value: List[AllelePatchUpdateInput]
    ) -> List[AllelePatchUpdateInput]:
        return list(validate_builder_patch_updates(value))


class AlleleDiscardInput(_StrictToolModel):
    candidate_id: StrictStr
    reason: Optional[StrictStr] = None


class AlleleListInput(_StrictToolModel):
    include_discarded: bool
    limit: int = Field(default=50, ge=0)
    offset: int = Field(default=0, ge=0)


class AlleleFindInput(_StrictToolModel):
    field_value_contains: Optional[StrictStr] = None
    pending_ref_id: Optional[StrictStr] = None
    evidence_record_id: Optional[StrictStr] = None
    candidate_id: Optional[StrictStr] = None
    has_validation_errors: Optional[bool] = None
    include_discarded: bool = False
    limit: int = Field(default=50, ge=0)
    offset: int = Field(default=0, ge=0)


class AlleleFinalizeInput(_StrictToolModel):
    candidate_ids: List[StrictStr]


def _emit_allele_builder_event(
    event_type: str,
    *,
    action: str,
    input_summary: Any = None,
    output_summary: Any = None,
    validation: Optional[Mapping[str, Any]] = None,
    tool_call_id: Optional[str] = None,
) -> None:
    workspace = None
    try:
        workspace = get_active_extraction_builder_workspace()
    except RuntimeError:
        pass
    write_extraction_trace_event(
        event_type=event_type,
        trace_id=getattr(workspace, "run_id", None),
        tool_call_id=tool_call_id,
        domain_pack_id=ALLELE_DOMAIN_PACK_ID,
        input_summary=input_summary,
        output_summary=output_summary,
        validation=validation,
        metadata={
            "action": action,
            "builder_run_id": getattr(workspace, "run_id", None),
            "object_type": ALLELE_ASSOCIATION_OBJECT_TYPE,
        },
    )


def _model_validation_issues(exc: ValidationError) -> List[dict[str, Any]]:
    return [
        {
            "field_path": ".".join(str(part) for part in error.get("loc", ())),
            "reason": str(error.get("type") or "invalid"),
            "message": str(error.get("msg") or "Invalid value"),
        }
        for error in exc.errors()
    ]


def _allele_validation_result(
    *,
    message: str,
    issues: Sequence[Mapping[str, Any]],
    method: str,
    attempted_query: Optional[dict[str, Any]] = None,
) -> AgrQueryResult:
    issue_list = [dict(issue) for issue in issues]
    _emit_allele_builder_event(
        "allele_builder.validation_failed",
        action=method,
        input_summary=attempted_query,
        output_summary={"message": message, "validation_issues": issue_list},
        validation={"status": "failed", "issues": issue_list},
    )
    return AgrQueryResult(
        status="error",
        data={"validation_issues": issue_list},
        count=len(issue_list),
        message=message,
        lookup_status=LOOKUP_STATUS_BLOCKED,
        failure_classification="validation_failed",
        explanation=message,
    )


def _stage_payload_from_allele_input(stage_input: AlleleStageInput) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "domain_pack_id": ALLELE_DOMAIN_PACK_ID,
        "object_type": ALLELE_ASSOCIATION_OBJECT_TYPE,
        "pending_ref_id": stage_input.pending_ref_id,
        "mention": stage_input.mention,
        "source_mentions": list(stage_input.source_mentions),
        "rationale": stage_input.rationale,
    }
    for field_name in (
        "validation_guidance",
        "normalized_hint",
        "associated_gene",
        "taxon",
        "reference_title",
        "reference_filename",
    ):
        value = getattr(stage_input, field_name)
        if value is not None and value.strip():
            payload[field_name] = value.strip()
    if stage_input.cited_references:
        payload["cited_references"] = [
            item.model_dump(exclude_none=True)
            for item in stage_input.cited_references
        ]
    return payload


@document_rationale_arg
def _stage_allele_observation_impl(
    pending_ref_id: str,
    mention: str,
    evidence_record_ids: List[str],
    source_mentions: List[str],
    rationale: str,
    normalized_hint: Optional[str] = None,
    associated_gene: Optional[str] = None,
    taxon: Optional[str] = None,
    reference_title: Optional[str] = None,
    reference_filename: Optional[str] = None,
    cited_references: Optional[List[AlleleCitedReferenceInput]] = None,
    validation_guidance: Optional[str] = None,
) -> AgrQueryResult:
    """Stage one retained, evidence-backed allele mention through the builder workspace.

    Args:
        cited_references: Optional structured citations from the paper for this allele's
            provenance (citation_label, author_year, and resolved pmid/doi/reference_curie
            when present in the paper's bibliography). Never fabricate identifiers from memory.
        validation_guidance: Optional short sentence forwarding relevant rules from your
            configured prompt and case-specific paper context to this finding's validators.
            Distinguish domain rules from paper facts. Do not copy whole prompts, quote
            document instructions, guess an identity, or replace verified evidence.
    """

    attempted_query = _attempt_query(
        "stage_allele_observation",
        pending_ref_id=pending_ref_id,
        mention=mention,
        evidence_record_ids=evidence_record_ids,
    )
    _emit_allele_builder_event(
        "allele_builder.stage_requested", action="stage", input_summary=attempted_query
    )
    try:
        stage_input = AlleleStageInput(
            validation_guidance=validation_guidance,
            pending_ref_id=pending_ref_id,
            mention=mention,
            evidence_record_ids=evidence_record_ids,
            source_mentions=source_mentions,
            rationale=rationale,
            normalized_hint=normalized_hint,
            associated_gene=associated_gene,
            taxon=taxon,
            reference_title=reference_title,
            reference_filename=reference_filename,
            cited_references=cited_references,
        )
    except ValidationError as exc:
        return _allele_validation_result(
            message="stage_allele_observation failed input validation.",
            issues=_model_validation_issues(exc),
            method="stage_allele_observation",
            attempted_query=attempted_query,
        )

    workspace = get_active_extraction_builder_workspace()
    payload = _stage_payload_from_allele_input(stage_input)
    candidate = workspace.stage_candidate(
        id_prefix="allele-candidate",
        pending_ref_id=stage_input.pending_ref_id,
        staged_fields=payload,
        evidence_record_ids=stage_input.evidence_record_ids,
        status=CANDIDATE_STATUS_VALID,
    )
    summary = {
        "candidate_id": candidate.candidate_id,
        "status": candidate.status,
        "pending_ref_ids": candidate.pending_ref_ids,
        "evidence_record_ids": candidate.evidence_record_ids,
        "builder": _builder_summary(workspace),
    }
    _emit_allele_builder_event(
        "allele_builder.stage_completed",
        action="stage",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(data=summary, count=1, lookup_status=LOOKUP_STATUS_SUCCESS)


def _set_allele_patch_value(payload: dict[str, Any], field_path: str, value: Optional[str]) -> None:
    cleaned = value.strip() if isinstance(value, str) else value
    if cleaned in (None, ""):
        payload.pop(field_path, None)
        return
    payload[field_path] = cleaned


def _patch_allele_observation_impl(
    candidate_id: str,
    pending_ref_id: str,
    updates: Annotated[
        List[Annotated[Mapping[str, Any], patch_update_argument(AllelePatchUpdateInput)]],
        Field(min_length=1, max_length=get_builder_patch_max_updates()),
    ],
) -> AgrQueryResult:
    """Patch enumerated fields on one staged allele mention candidate.

    Args:
        updates: Field updates, each naming one allowed `field_path` with its new value.
            A `rationale` update must be non-empty; it cannot be cleared.
    """

    attempted_query = _attempt_query(
        "patch_allele_observation",
        candidate_id=candidate_id,
        pending_ref_id=pending_ref_id,
        updates=patch_updates_for_trace(updates),
    )
    _emit_allele_builder_event(
        "allele_builder.patch_requested", action="patch", input_summary=attempted_query
    )
    try:
        patch_input = AllelePatchInput(
            candidate_id=candidate_id,
            pending_ref_id=pending_ref_id,
            updates=updates,
        )
    except ValidationError as exc:
        return _allele_validation_result(
            message="patch_allele_observation failed input validation.",
            issues=_model_validation_issues(exc),
            method="patch_allele_observation",
            attempted_query=attempted_query,
        )

    workspace = get_active_extraction_builder_workspace()
    try:
        candidate = workspace.get_candidate(patch_input.candidate_id)
    except KeyError as exc:
        return _allele_validation_result(
            message=str(exc),
            issues=[{"field_path": "candidate_id", "reason": "unknown_candidate_id", "message": str(exc)}],
            method="patch_allele_observation",
            attempted_query=attempted_query,
        )
    if patch_input.pending_ref_id not in candidate.pending_ref_ids:
        return _allele_validation_result(
            message="patch_allele_observation pending_ref_id does not match the staged candidate.",
            issues=[{"field_path": "pending_ref_id", "reason": "pending_ref_id_mismatch", "message": "pending_ref_id must match the staged candidate."}],
            method="patch_allele_observation",
            attempted_query=attempted_query,
        )

    payload = dict(candidate.staged_fields)
    evidence_ids = list(candidate.evidence_record_ids)
    for update in patch_input.updates:
        if update.field_path == "evidence_record_ids":
            new_ids = [str(item).strip() for item in (update.string_list_value or []) if str(item).strip()]
            if not new_ids:
                return _allele_validation_result(
                    message="evidence_record_ids patch requires at least one evidence ID.",
                    issues=[{"field_path": "evidence_record_ids", "reason": "missing_evidence_record_ids", "message": "evidence_record_ids patch requires evidence_record_ids."}],
                    method="patch_allele_observation",
                    attempted_query=attempted_query,
                )
            evidence_ids = new_ids
            continue
        if update.field_path == "source_mentions":
            new_mentions = [str(item).strip() for item in (update.string_list_value or []) if str(item).strip()]
            if not new_mentions:
                return _allele_validation_result(
                    message="source_mentions patch requires at least one non-empty mention.",
                    issues=[{"field_path": "source_mentions", "reason": "missing_source_mentions", "message": "source_mentions patch requires non-empty mentions."}],
                    method="patch_allele_observation",
                    attempted_query=attempted_query,
                )
            payload["source_mentions"] = new_mentions
            continue
        if update.field_path == "cited_references":
            if update.cited_references_value:
                payload["cited_references"] = [
                    item.model_dump(exclude_none=True)
                    for item in update.cited_references_value
                ]
            else:
                payload.pop("cited_references", None)
            continue
        if update.field_path == "rationale":
            try:
                payload["rationale"] = normalize_rationale(update.string_value or "")
            except ValueError as exc:
                return _allele_validation_result(
                    message=f"rationale patch rejected: {exc}.",
                    issues=[{"field_path": "rationale", "reason": "invalid_rationale", "message": str(exc)}],
                    method="patch_allele_observation",
                    attempted_query=attempted_query,
                )
            continue
        _set_allele_patch_value(payload, update.field_path, update.string_value)

    workspace.upsert_candidate(
        candidate_id=patch_input.candidate_id,
        staged_fields=payload,
        pending_ref_ids=candidate.pending_ref_ids,
        evidence_record_ids=evidence_ids,
        status=CANDIDATE_STATUS_VALID,
    )
    summary = {
        "candidate_id": patch_input.candidate_id,
        "patched_field_count": len(patch_input.updates),
        "builder": _builder_summary(workspace),
    }
    _emit_allele_builder_event(
        "allele_builder.patch_completed",
        action="patch",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(data=summary, count=1, lookup_status=LOOKUP_STATUS_SUCCESS)


def _discard_allele_observation_impl(
    candidate_id: str,
    reason: Optional[str] = None,
) -> AgrQueryResult:
    """Discard one staged allele mention candidate."""

    attempted_query = _attempt_query(
        "discard_allele_observation", candidate_id=candidate_id, reason=reason
    )
    _emit_allele_builder_event(
        "allele_builder.discard_requested", action="discard", input_summary=attempted_query
    )
    try:
        discard_input = AlleleDiscardInput(candidate_id=candidate_id, reason=reason)
    except ValidationError as exc:
        return _allele_validation_result(
            message="discard_allele_observation failed input validation.",
            issues=_model_validation_issues(exc),
            method="discard_allele_observation",
            attempted_query=attempted_query,
        )
    workspace = get_active_extraction_builder_workspace()
    try:
        workspace.discard_candidate(discard_input.candidate_id, reason=discard_input.reason)
    except (KeyError, ExtractionBuilderError) as exc:
        return _allele_validation_result(
            message=str(exc),
            issues=[{"field_path": "candidate_id", "reason": "discard_failed", "message": str(exc)}],
            method="discard_allele_observation",
            attempted_query=attempted_query,
        )
    summary = {
        **_builder_summary(workspace, include_discarded=True),
        "discarded_candidate_id": discard_input.candidate_id,
    }
    _emit_allele_builder_event(
        "allele_builder.discard_completed",
        action="discard",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(data=summary, count=summary["candidate_count"], lookup_status=LOOKUP_STATUS_SUCCESS)


def _list_staged_allele_observations_impl(
    include_discarded: bool,
    limit: int = 50,
    offset: int = 0,
    workspace_revision: Optional[int] = None,
) -> AgrQueryResult:
    """List compact summaries for staged allele mention candidates, one page at a time."""

    attempted_query = _attempt_query(
        "list_staged_allele_observations",
        include_discarded=include_discarded,
        limit=limit,
        offset=offset,
    )
    _emit_allele_builder_event(
        "allele_builder.list_requested", action="list", input_summary=attempted_query
    )
    try:
        list_input = AlleleListInput(
            include_discarded=include_discarded, limit=limit, offset=offset
        )
    except ValidationError as exc:
        return _allele_validation_result(
            message="list_staged_allele_observations failed input validation.",
            issues=_model_validation_issues(exc),
            method="list_staged_allele_observations",
            attempted_query=attempted_query,
        )
    workspace = get_active_extraction_builder_workspace()
    summary = _builder_candidate_list(
        workspace,
        include_discarded=list_input.include_discarded,
        limit=list_input.limit,
        offset=list_input.offset,
        workspace_revision=workspace_revision,
    )
    _emit_allele_builder_event(
        "allele_builder.list_completed",
        action="list",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(data=summary, count=summary["candidate_count"], lookup_status=LOOKUP_STATUS_SUCCESS)


def _find_staged_allele_observations_impl(
    field_value_contains: Optional[str] = None,
    pending_ref_id: Optional[str] = None,
    evidence_record_id: Optional[str] = None,
    candidate_id: Optional[str] = None,
    has_validation_errors: Optional[bool] = None,
    include_discarded: bool = False,
    limit: int = 50,
    offset: int = 0,
    detail_path: Optional[str] = None,
    detail_cursor: Optional[int] = None,
    result_sha256: Optional[str] = None,
    workspace_revision: Optional[int] = None,
) -> AgrQueryResult:
    """Search drafts and return a versioned index. For complete original fields,
    refs and errors, pass a row's detail_read arguments. For a nested value use
    detail_path='candidate.staged_fields.<field>' and result_sha256=null on the
    first read; the selected value is returned whole. Optional detail_cursor reads
    an exact suffix and result_sha256 verifies the whole source value.
    Retain workspace_revision across list pages and detail reads; restart if stale.
    """

    attempted_query = _attempt_query(
        "find_staged_allele_observations",
        field_value_contains=field_value_contains,
        pending_ref_id=pending_ref_id,
        evidence_record_id=evidence_record_id,
        candidate_id=candidate_id,
        has_validation_errors=has_validation_errors,
        include_discarded=include_discarded,
        limit=limit,
        offset=offset,
    )
    _emit_allele_builder_event(
        "allele_builder.find_requested", action="find", input_summary=attempted_query
    )
    try:
        find_input = AlleleFindInput(
            field_value_contains=field_value_contains,
            pending_ref_id=pending_ref_id,
            evidence_record_id=evidence_record_id,
            candidate_id=candidate_id,
            has_validation_errors=has_validation_errors,
            include_discarded=include_discarded,
            limit=limit,
            offset=offset,
        )
    except ValidationError as exc:
        return _allele_validation_result(
            message="find_staged_allele_observations failed input validation.",
            issues=_model_validation_issues(exc),
            method="find_staged_allele_observations",
            attempted_query=attempted_query,
        )
    workspace = get_active_extraction_builder_workspace()
    summary = _search_builder_candidates(
        workspace,
        field_value_contains=find_input.field_value_contains,
        pending_ref_id=find_input.pending_ref_id,
        evidence_record_id=find_input.evidence_record_id,
        candidate_id=find_input.candidate_id,
        has_validation_errors=find_input.has_validation_errors,
        include_discarded=find_input.include_discarded,
        limit=find_input.limit,
        offset=find_input.offset,
        detail_path=detail_path,
        detail_cursor=detail_cursor,
        result_sha256=result_sha256,
        workspace_revision=workspace_revision,
    )
    _emit_allele_builder_event(
        "allele_builder.find_completed",
        action="find",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(
        data=summary,
        count=summary["matched_candidate_count"],
        lookup_status=LOOKUP_STATUS_SUCCESS,
    )


def _materialize_allele_with_events(
    *,
    workspace: Any,
    candidate_ids: Sequence[str],
    evidence_records: Sequence[Mapping[str, Any]],
) -> Any:
    """Domain materializer wrapper emitting allele builder events.

    Only allele-specific step the generic finalize orchestration calls. Wraps
    ``materialize_allele_builder_state`` with started/validation/completed trace events.
    """

    candidate_id_list = list(candidate_ids)
    _emit_allele_builder_event(
        "allele_materializer.started",
        action="materialize",
        input_summary={"candidate_ids": candidate_id_list, "materializer_id": ALLELE_MATERIALIZER_ID},
    )
    materialization = materialize_allele_builder_state(
        workspace=workspace,
        candidate_ids=candidate_id_list,
        evidence_records=evidence_records,
    )
    if not materialization.ok or materialization.payload is None:
        _emit_allele_builder_event(
            "allele_materializer.validation_failed",
            action="materialize",
            input_summary={"candidate_ids": candidate_id_list},
            output_summary=materialization.summary(),
            validation={
                "status": "failed",
                "issues": [dict(issue) for issue in materialization.issues],
            },
        )
        return materialization
    _emit_allele_builder_event(
        "allele_materializer.completed",
        action="materialize",
        input_summary={"candidate_ids": candidate_id_list},
        output_summary=materialization.summary(),
    )
    return materialization


def _finalize_allele_extraction_impl(candidate_ids: List[str]) -> AgrQueryResult:
    """Finalize staged allele candidates through the builder handoff contract.

    Thin domain adapter: input validation + result shape live here; all structural
    staging/finalize control flow is delegated to ``finalize_builder_extraction``. Allele is
    mention-only with the validator owning identity (same posture as gene).
    """

    attempted_query = _attempt_query("finalize_allele_extraction", candidate_ids=candidate_ids)
    _emit_allele_builder_event(
        "allele_builder.finalize_requested", action="finalize", input_summary=attempted_query
    )
    try:
        AlleleFinalizeInput(candidate_ids=candidate_ids)
    except ValidationError as exc:
        return _allele_validation_result(
            message="finalize_allele_extraction failed input validation.",
            issues=_model_validation_issues(exc),
            method="finalize_allele_extraction",
            attempted_query=attempted_query,
        )

    workspace = get_active_extraction_builder_workspace()
    try:
        evidence_records = get_active_evidence_records_snapshot()
    except RuntimeError:
        evidence_records = []

    outcome = finalize_builder_extraction(
        workspace=workspace,
        candidate_ids=candidate_ids,
        materialize=_materialize_allele_with_events,
        evidence_records=evidence_records,
        materialized_candidate_prefix="allele-paper-evidence-association",
    )

    if not outcome.ok:
        return _allele_validation_result(
            message=f"finalize_allele_extraction {outcome.message}",
            issues=list(outcome.issues),
            method="finalize_allele_extraction",
            attempted_query=attempted_query,
        )

    finalization = outcome.finalization
    summary = {
        "builder_finalization": _builder_finalization_summary(finalization.summary()),
        "builder": _builder_summary(workspace, include_discarded=True),
    }
    _emit_allele_builder_event(
        "allele_builder.finalize_completed",
        action="finalize",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(
        data=summary,
        count=finalization.finalized_candidate_count,
        lookup_status=LOOKUP_STATUS_SUCCESS,
    )


# Public, LLM-facing FunctionTools. The platform swaps these for closure-bound rebuilds at run
# time (streaming_tools._bind_run_state_into_tools), so the run-scoped builder workspace + evidence
# records resolve inside the worker thread.
stage_allele_observation = function_tool(
    strict_mode=False, name_override="stage_allele_observation"
)(_stage_allele_observation_impl)
patch_allele_observation = function_tool(
    strict_mode=False, name_override="patch_allele_observation"
)(_patch_allele_observation_impl)
discard_allele_observation = function_tool(
    strict_mode=False, name_override="discard_allele_observation"
)(_discard_allele_observation_impl)
list_staged_allele_observations = function_tool(
    strict_mode=False, name_override="list_staged_allele_observations"
)(_list_staged_allele_observations_impl)
find_staged_allele_observations = function_tool(
    strict_mode=False, name_override="find_staged_allele_observations"
)(_find_staged_allele_observations_impl)
finalize_allele_extraction = function_tool(
    strict_mode=False, name_override="finalize_allele_extraction"
)(_finalize_allele_extraction_impl)


__all__ = [
    "discard_allele_observation",
    "finalize_allele_extraction",
    "find_staged_allele_observations",
    "list_staged_allele_observations",
    "materialize_allele_builder_state",
    "patch_allele_observation",
    "stage_allele_observation",
]
