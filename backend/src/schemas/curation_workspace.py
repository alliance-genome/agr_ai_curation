"""Shared curation workspace contracts for substrate, evidence, validation, and submission.

These substrate contracts are intentionally project-agnostic. Concrete domain
behavior and downstream integration identifiers belong behind adapter-owned
interfaces rather than in the shared workspace substrate.
"""

from __future__ import annotations
from uuid import UUID

from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Literal, Mapping, Optional, Protocol, Sequence, runtime_checkable

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)

from pydantic.json_schema import SkipJsonSchema

from src.schemas.domain_envelope import DomainEnvelopeStatus, validate_field_path_syntax
from src.schemas.domain_validator import CandidateSearchSummary
from src.schemas.agent_execution_revision import AgentExecutionReceipt
from src.schemas.viewer_files import PendingSupplementRef, ViewerFileRef


class EvidenceAnchorKind(str, Enum):
    """Primary locator shape carried by an evidence anchor."""

    SNIPPET = "snippet"
    SENTENCE = "sentence"
    SECTION = "section"
    FIGURE = "figure"
    TABLE = "table"
    PAGE = "page"
    DOCUMENT = "document"


class EvidenceLocatorQuality(str, Enum):
    """Durability and precision of an evidence locator."""

    EXACT_QUOTE = "exact_quote"
    NORMALIZED_QUOTE = "normalized_quote"
    SECTION_ONLY = "section_only"
    PAGE_ONLY = "page_only"
    DOCUMENT_ONLY = "document_only"
    UNRESOLVED = "unresolved"


class EvidenceSupportsDecision(str, Enum):
    """How an anchor relates to the curator-facing decision it is attached to."""

    SUPPORTS = "supports"
    CONTRADICTS = "contradicts"
    NEUTRAL = "neutral"


class EvidenceAnchor(BaseModel):
    """Reusable evidence anchor contract shared across resolver, UI, and submission flows."""

    model_config = ConfigDict(extra='forbid')

    anchor_kind: EvidenceAnchorKind = Field(description="Primary anchor locator kind")
    locator_quality: EvidenceLocatorQuality = Field(
        description="Precision of the resolved locator"
    )
    supports_decision: EvidenceSupportsDecision = Field(
        description="Whether the anchor supports, contradicts, or only contextualizes the decision"
    )
    snippet_text: Optional[str] = Field(
        default=None,
        description="Primary evidence snippet sourced from PDFX markdown when available",
    )
    sentence_text: Optional[str] = Field(
        default=None,
        description="Sentence-level evidence text when available",
    )
    normalized_text: Optional[str] = Field(
        default=None,
        description="Normalized text used for matching when exact quote text diverges",
    )
    viewer_search_text: Optional[str] = Field(
        default=None,
        description="Best available text-layer search string for the real PDF viewer",
    )
    viewer_highlightable: bool = Field(
        default=False,
        description="Whether the viewer has enough quote text to reliably highlight this anchor",
    )
    page_number: Optional[int] = Field(
        default=None,
        ge=1,
        description="1-based PDF page number for the best available anchor location",
    )
    page_label: Optional[str] = Field(
        default=None,
        description="Viewer-facing page label when the PDF page label differs from page_number",
    )
    section_title: Optional[str] = Field(
        default=None,
        description="Primary section title associated with the anchor",
    )
    subsection_title: Optional[str] = Field(
        default=None,
        description="Secondary section locator associated with the anchor",
    )
    figure_reference: Optional[str] = Field(
        default=None,
        description="Figure reference associated with the anchor when present",
    )
    table_reference: Optional[str] = Field(
        default=None,
        description="Table reference associated with the anchor when present",
    )
    chunk_ids: list[str] = Field(
        default_factory=list,
        description="Resolved PDFX chunk identifiers contributing to this anchor",
    )


class ValidationCandidateMatch(BaseModel):
    """Candidate match surfaced by a field validator for ambiguous or conflicting values."""

    model_config = ConfigDict(extra='forbid')

    scientific_assessment: dict[str, Any] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Validator disposition, explanation and supporting evidence references",
    )
    label: Optional[str] = Field(
        default=None,
        description="Display label for the candidate match, when the validator gave one",
    )
    identifier: Optional[str] = Field(
        default=None,
        description="Stable identifier or CURIE for the candidate match when available",
    )
    matched_value: Optional[str] = Field(
        default=None,
        description="Submitted value, synonym, or alias that produced the match",
    )
    score: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Optional resolver confidence or ranking score",
    )


class FieldValidationStatus(str, Enum):
    """Per-field validation states surfaced to curator-facing editing flows."""

    VALIDATED = "validated"
    AMBIGUOUS = "ambiguous"
    NOT_FOUND = "not_found"
    INVALID_FORMAT = "invalid_format"
    CONFLICT = "conflict"
    UNRESOLVED = "unresolved"
    SKIPPED = "skipped"
    OVERRIDDEN = "overridden"


class FieldValidationResult(BaseModel):
    """Reusable field validation result contract."""

    model_config = ConfigDict(extra='forbid')

    status: FieldValidationStatus = Field(description="Field validation outcome")
    candidate_searches: dict[str, CandidateSearchSummary] = Field(
        default_factory=dict,
        exclude_if=lambda searches: not searches,
        description="Candidate search accounting keyed by validator request ID",
    )
    resolver: Optional[str] = Field(
        default=None,
        description="Resolver key or service name that produced the validation result",
    )
    candidate_matches: list[ValidationCandidateMatch] = Field(
        default_factory=list,
        description="Candidate matches returned by the resolver for ambiguous or conflicting fields",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Non-fatal warnings surfaced during validation",
    )


class SubmissionMode(str, Enum):
    """Submission lane requested by the curator workflow."""

    PREVIEW = "preview"
    EXPORT = "export"
    DIRECT_SUBMIT = "direct_submit"


# Adapter-owned key for a submission destination or integration target.
SubmissionTargetKey = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class SubmissionPayloadContract(BaseModel):
    """Transport-agnostic submission payload emitted by an adapter."""

    model_config = ConfigDict(extra='forbid')

    mode: SubmissionMode = Field(description="Requested submission mode")
    target_key: SubmissionTargetKey = Field(
        description="Adapter-owned key naming the downstream destination for this payload"
    )
    adapter_key: str = Field(description="Adapter-owned key that produced the payload")
    candidate_ids: list[str] = Field(
        default_factory=list,
        description="Candidate identifiers included in this payload",
    )
    payload_json: Optional[dict[str, Any] | list[Any]] = Field(
        default=None,
        description="Structured payload body for API or JSON-like export targets",
    )
    payload_text: Optional[str] = Field(
        default=None,
        description="Serialized text payload for XML, TSV, or similar export targets",
    )
    content_type: Optional[str] = Field(
        default=None,
        description="Content type for downstream preview, export, or submission consumers",
    )
    filename: Optional[str] = Field(
        default=None,
        description="Filename hint for export or upload targets",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Warnings emitted while constructing the submission payload",
    )

    @model_validator(mode="after")
    def validate_payload_variant(self) -> "SubmissionPayloadContract":
        """Require at least one payload representation while allowing dual formats."""

        if self.payload_json is None and self.payload_text is None:
            raise ValueError("Submission payloads must provide payload_json or payload_text")

        return self


@runtime_checkable
class SubmissionDomainAdapter(Protocol):
    """Adapter contract for building reusable submission payloads."""

    adapter_key: str
    supported_submission_modes: Sequence[SubmissionMode]
    supported_target_keys: Sequence[SubmissionTargetKey]

    def build_submission_payload(
        self,
        *,
        mode: SubmissionMode,
        target_key: SubmissionTargetKey,
        payload_context: Mapping[str, Any],
    ) -> SubmissionPayloadContract:
        """Build a submission payload for preview, export, or direct submission."""
        ...


class CurationWorkspaceBaseModel(BaseModel):
    """Base model for curation workspace substrate contracts."""

    model_config = ConfigDict(extra='forbid')


class CurationSessionStatus(str, Enum):
    """Top-level review-session lifecycle states."""

    NEW = "new"
    IN_PROGRESS = "in_progress"
    PAUSED = "paused"
    READY_FOR_SUBMISSION = "ready_for_submission"
    SUBMITTED = "submitted"
    REJECTED = "rejected"


class CurationCandidateStatus(str, Enum):
    """Curator-facing decision state for an individual candidate."""

    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class CurationCandidateSource(str, Enum):
    """How a workspace candidate entered the session."""

    EXTRACTED = "extracted"
    MANUAL = "manual"
    IMPORTED = "imported"


# Shared substrate keeps entity-type identifiers opaque. Current UI integrations
# may use literature-controlled ATP codes, but adapters own those values and the
# shared workspace contract must not enumerate them here.
CurationEntityTypeCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class CurationEntityTagSource(str, Enum):
    """Origin label used by the entity-tag review table."""

    AI = "ai"
    MANUAL = "manual"


class CurationEntityTagDbValidationStatus(str, Enum):
    """Database validation state displayed in the entity-tag table."""

    VALIDATED = "validated"
    AMBIGUOUS = "ambiguous"
    NOT_FOUND = "not_found"


class CurationCandidateAction(str, Enum):
    """Mutation actions supported by the candidate-review API surface."""

    ACCEPT = "accept"
    REJECT = "reject"
    RESET = "reset"


class CurationValidationSnapshotState(str, Enum):
    """Lifecycle state for a validation snapshot."""

    NOT_REQUESTED = "not_requested"
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"
    STALE = "stale"


class CurationValidationScope(str, Enum):
    """Scope of a validation snapshot payload."""

    CANDIDATE = "candidate"
    SESSION = "session"


class CurationActionType(str, Enum):
    """Immutable action-log events emitted by workspace mutations."""

    SESSION_CREATED = "session_created"
    SESSION_STATUS_UPDATED = "session_status_updated"
    # Nothing writes this since sessions became private to their creator
    # (ALL-1547); it stays so action-log rows written before then still load.
    SESSION_ASSIGNED = "session_assigned"
    CANDIDATE_CREATED = "candidate_created"
    CANDIDATE_DELETED = "candidate_deleted"
    CANDIDATE_UPDATED = "candidate_updated"
    ENVELOPE_FIELD_PATCHED = "envelope_field_patched"
    CURATOR_VALIDATION_OVERRIDE = "curator_validation_override"
    CANDIDATE_ACCEPTED = "candidate_accepted"
    CANDIDATE_REJECTED = "candidate_rejected"
    CANDIDATE_RESET = "candidate_reset"
    VALIDATION_REQUESTED = "validation_requested"
    VALIDATION_COMPLETED = "validation_completed"
    EVIDENCE_RECOMPUTED = "evidence_recomputed"
    EVIDENCE_MANUAL_ADDED = "evidence_manual_added"
    SUBMISSION_PREVIEWED = "submission_previewed"
    SUBMISSION_EXECUTED = "submission_executed"
    SUBMISSION_RETRIED = "submission_retried"
    DOCUMENT_REFERENCE_LINKED = "document_reference_linked"
    DOCUMENT_REFERENCE_UNLINKED = "document_reference_unlinked"


class CurationActorType(str, Enum):
    """Actor classes that can produce curation action-log entries."""

    USER = "user"
    SYSTEM = "system"
    ADAPTER = "adapter"


class CurationEnvelopeFieldPatchOperation(str, Enum):
    """Supported curator operations against one envelope object field."""

    REPLACE = "replace"
    # One atomic curator override of a resolvable value's identity: field_path
    # names one identity field of the value, value and before map its identity
    # keys to the new and current values.
    REPLACE_IDENTITY = "replace_identity"
    # Remove one element of a list of resolvable values: field_path names the
    # element, before is the stored element, value is null.
    REMOVE = "remove"


class CurationEvidenceSource(str, Enum):
    """Origin of a candidate evidence record."""

    EXTRACTED = "extracted"
    MANUAL = "manual"
    RECOMPUTED = "recomputed"


class CurationSessionSortField(str, Enum):
    """Server-side sort surface exposed by inventory and queue APIs."""

    PREPARED_AT = "prepared_at"
    LAST_WORKED_AT = "last_worked_at"
    STATUS = "status"
    DOCUMENT_TITLE = "document_title"
    ADAPTER = "adapter"
    CANDIDATE_COUNT = "candidate_count"
    VALIDATION = "validation"
    EVIDENCE = "evidence"


class CurationSortDirection(str, Enum):
    """Sort direction for inventory and queue APIs."""

    ASC = "asc"
    DESC = "desc"


class CurationQueueNavigationDirection(str, Enum):
    """Queue navigation direction for next-session APIs."""

    NEXT = "next"
    PREVIOUS = "previous"


class CurationSubmissionStatus(str, Enum):
    """Shared submission-status surface for preview, export, and submit flows."""

    PREVIEW_READY = "preview_ready"
    EXPORT_READY = "export_ready"
    PENDING = "pending"
    QUEUED = "queued"
    ACCEPTED = "accepted"
    VALIDATION_ERRORS = "validation_errors"
    CONFLICT = "conflict"
    MANUAL_REVIEW_REQUIRED = "manual_review_required"
    FAILED = "failed"


class CurationSubmissionAttemptState(str, Enum):
    """Durable delivery state for a direct-submission outbox attempt."""

    PENDING = "pending"
    SENDING = "sending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"


class CurationExtractionSourceKind(str, Enum):
    """Upstream source that produced an extraction envelope."""

    CHAT = "chat"
    FLOW = "flow"
    MANUAL_IMPORT = "manual_import"


class CurationActorRef(CurationWorkspaceBaseModel):
    """Reusable actor reference shared across sessions, views, and action log entries."""

    actor_id: Optional[str] = Field(default=None, description="Stable actor identifier")
    display_name: Optional[str] = Field(default=None, description="Human-friendly name")
    email: Optional[str] = Field(default=None, description="Actor email when available")


class CurationAdapterRef(CurationWorkspaceBaseModel):
    """Adapter metadata surfaced in inventory and workspace views."""

    adapter_key: str = Field(description="Canonical adapter identifier")
    display_label: Optional[str] = Field(
        default=None,
        description="UI-facing adapter label",
    )
    color_token: Optional[str] = Field(
        default=None,
        description="Optional design-token or semantic color name for adapter pills",
    )
    direct_submit_supported: bool = Field(
        default=False,
        description=(
            "Whether the session's adapter declares direct-submit target keys "
            "backed by a registered submission transport adapter."
        ),
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Adapter-owned display metadata that should not be interpreted by the substrate",
    )


class CurationDocumentReferenceSource(str, Enum):
    """Where a document's reference in its literature source came from."""

    IMPORTED = "imported"
    CURATOR_LINK = "curator_link"


class CurationDocumentReferenceStatus(str, Enum):
    """Outcome of finding, linking or unlinking a document's reference."""

    FOUND = "found"
    LINKED = "linked"
    UNLINKED = "unlinked"
    INVALID_IDENTIFIER = "invalid_identifier"
    NOT_FOUND = "not_found"
    ACCESS_DENIED = "access_denied"
    TOKEN_UNAVAILABLE = "token_unavailable"
    SOURCE_UNAVAILABLE = "source_unavailable"


class CurationDocumentReferenceRequest(CurationWorkspaceBaseModel):
    """One curator-entered identifier. The server resolves it; nothing else is accepted."""

    identifier: str = Field(min_length=1, description="Identifier to look up")


class CurationDocumentReferenceResult(CurationWorkspaceBaseModel):
    """Result of a reference lookup or change, written for the curator to read."""

    status: CurationDocumentReferenceStatus = Field(description="What happened")
    message: str = Field(description="Curator-readable explanation")
    reference_curie: Optional[str] = Field(default=None, description="Reference found or linked")
    reference_title: Optional[str] = Field(default=None, description="Title of that paper")
    provider: Optional[str] = Field(default=None, description="Source provider identifier")
    external_ids: Optional[dict[str, str | list[str]]] = Field(
        default=None,
        description="Sanitized external publication identifiers (e.g., pmid, doi)",
    )


class CurationDocumentRef(CurationWorkspaceBaseModel):
    """Canonical document metadata needed by inventory and workspace clients."""

    document_id: str = Field(description="Workspace document identifier")
    title: str = Field(description="Primary document title")
    filename: Optional[str] = Field(default=None, description="Name of the stored file")
    pmid: Optional[str] = Field(default=None, description="PMID when available")
    doi: Optional[str] = Field(default=None, description="DOI when available")
    citation_label: Optional[str] = Field(
        default=None,
        description="Compact citation text used in inventory rows",
    )
    pdf_url: Optional[str] = Field(
        default=None,
        description="Resolved PDF URL or signed asset URL for the viewer",
    )
    viewer_url: Optional[str] = Field(
        default=None,
        description="Viewer route or PDF asset URL used by the frontend viewer",
    )
    page_count: Optional[int] = Field(
        default=None,
        description="Page count for the attached PDF when available",
    )
    publication_year: Optional[int] = Field(
        default=None,
        description="Publication year when available",
    )
    reference_curie: Optional[str] = Field(
        default=None,
        description="The paper's reference in the document's literature source, when known",
    )
    reference_source: Optional[CurationDocumentReferenceSource] = Field(
        default=None,
        description="Whether that reference came from an import or a curator link",
    )


class CurationSessionDocumentRef(CurationDocumentRef):
    """The session's document with its files, for the inventory and the workspace viewer.

    Submissions, their retry fingerprints and exports use ``CurationDocumentRef``,
    without files, so a file joining the paper never changes them.
    """

    files: list[ViewerFileRef] = Field(description="Every file of the paper, in tab order")
    reference_title: Optional[str] = Field(
        default=None,
        description="Title of the curator-linked literature reference, when linked",
    )
    provider_supplement_count: int = Field(
        default=0,
        ge=0,
        description="Count of live provider-sourced supplemental files attached to this paper",
    )
    pending_supplements: list[PendingSupplementRef] = Field(
        default_factory=list,
        description="Supplemental files on this paper that are not readable yet",
    )


class CurationDateRange(CurationWorkspaceBaseModel):
    """Reusable inclusive date-range filter contract."""

    from_at: Optional[datetime] = Field(default=None, description="Inclusive range start")
    to_at: Optional[datetime] = Field(default=None, description="Inclusive range end")

    @model_validator(mode="after")
    def validate_range(self) -> "CurationDateRange":
        """Require monotonic date ranges when both ends are present."""

        if (
            self.from_at is not None
            and self.to_at is not None
            and self.to_at < self.from_at
        ):
            raise ValueError("Curation date ranges must not end before they start")

        return self


class CurationEvidenceQualityCounts(CurationWorkspaceBaseModel):
    """Counts of evidence anchors by locator quality."""

    exact_quote: int = Field(default=0, ge=0)
    normalized_quote: int = Field(default=0, ge=0)
    section_only: int = Field(default=0, ge=0)
    page_only: int = Field(default=0, ge=0)
    document_only: int = Field(default=0, ge=0)
    unresolved: int = Field(default=0, ge=0)


class CurationEvidenceSummary(CurationWorkspaceBaseModel):
    """Aggregated evidence quality and resolution metrics for candidates or sessions."""

    total_anchor_count: int = Field(
        default=0,
        ge=0,
        description="Total evidence anchors in scope",
    )
    resolved_anchor_count: int = Field(
        default=0,
        ge=0,
        description="Anchors resolved to an exact, normalized, section, or page location",
    )
    viewer_highlightable_anchor_count: int = Field(
        default=0,
        ge=0,
        description="Anchors likely highlightable in the real PDF text layer",
    )
    quality_counts: CurationEvidenceQualityCounts = Field(
        default_factory=CurationEvidenceQualityCounts,
        description="Per-quality aggregate counts",
    )
    degraded: bool = Field(
        default=False,
        description="Whether degraded evidence quality warnings should be surfaced to the curator",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Curator-facing evidence quality warnings",
    )

    @model_validator(mode="after")
    def validate_counts(self) -> "CurationEvidenceSummary":
        """Keep evidence count aggregates internally consistent."""

        if self.resolved_anchor_count > self.total_anchor_count:
            raise ValueError("Resolved anchor count cannot exceed total anchor count")
        if self.viewer_highlightable_anchor_count > self.total_anchor_count:
            raise ValueError(
                "Viewer-highlightable anchor count cannot exceed total anchor count"
            )

        return self


class CurationValidationCounts(CurationWorkspaceBaseModel):
    """Aggregated validation counts across all relevant fields."""

    validated: int = Field(default=0, ge=0)
    ambiguous: int = Field(default=0, ge=0)
    not_found: int = Field(default=0, ge=0)
    invalid_format: int = Field(default=0, ge=0)
    conflict: int = Field(default=0, ge=0)
    unresolved: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)
    overridden: int = Field(default=0, ge=0)


class CurationValidationSummary(CurationWorkspaceBaseModel):
    """Summary validation state reused in inventory rows, candidates, and session payloads."""

    state: CurationValidationSnapshotState = Field(
        default=CurationValidationSnapshotState.NOT_REQUESTED,
        description="Current validation lifecycle state",
    )
    counts: CurationValidationCounts = Field(
        default_factory=CurationValidationCounts,
        description="Per-status validation counts",
    )
    last_validated_at: Optional[datetime] = Field(
        default=None,
        description="Timestamp of the latest completed validation snapshot",
    )
    stale_field_keys: list[str] = Field(
        default_factory=list,
        description="Fields whose validation results are stale after draft edits",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Validation warnings that should be surfaced in inventory or workspace views",
    )


class CurationSessionProgress(CurationWorkspaceBaseModel):
    """Candidate review progress surfaced in inventory and workspace headers."""

    total_candidates: int = Field(default=0, ge=0)
    reviewed_candidates: int = Field(default=0, ge=0)
    pending_candidates: int = Field(default=0, ge=0)
    accepted_candidates: int = Field(default=0, ge=0)
    rejected_candidates: int = Field(default=0, ge=0)
    manual_candidates: int = Field(default=0, ge=0)
    hidden_candidates: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_progress(self) -> "CurationSessionProgress":
        """Require reviewed counts to stay within the total candidate count."""

        if self.reviewed_candidates > self.total_candidates:
            raise ValueError("Reviewed candidate count cannot exceed total candidates")
        if self.pending_candidates > self.total_candidates:
            raise ValueError("Pending candidate count cannot exceed total candidates")

        return self


class CurationCandidateSubmissionReadiness(CurationWorkspaceBaseModel):
    """Per-candidate submission readiness emitted by preview and submit endpoints."""

    candidate_id: str = Field(description="Candidate identifier")
    ready: bool = Field(description="Whether the candidate is ready for submission")
    blocking_reasons: list[str] = Field(
        default_factory=list,
        description="Blocking reasons preventing preview or submission",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Non-blocking submission warnings",
    )
    blockers: list["CurationSubmissionReadinessBlocker"] = Field(
        default_factory=list,
        description="Object/field-addressable domain-envelope blockers for export or submission",
    )


class CurationSubmissionReadinessBlocker(CurationWorkspaceBaseModel):
    """Provider-neutral readiness blocker for domain-envelope export/submission."""

    envelope_id: str = Field(description="Domain envelope containing the blocker")
    object_id: Optional[str] = Field(
        default=None,
        description="Stable envelope object identifier when the blocker is object-scoped",
    )
    field_path: Optional[str] = Field(
        default=None,
        description="Object-local field path when the blocker is field-scoped",
    )
    severity: str = Field(description="Provider-neutral blocker severity")
    status: str = Field(description="Resolution/status value for the blocker")
    code: Optional[str] = Field(
        default=None,
        description="Framework, validator, or domain-pack blocker code",
    )
    message: str = Field(description="Curator-facing blocker message")
    provider_refs: dict[str, Any] = Field(
        default_factory=dict,
        description="Provider or schema references available for this blocker",
    )
    projection_ref: dict[str, Any] = Field(
        default_factory=dict,
        description="Projection metadata available for the target object or field",
    )
    details: dict[str, Any] = Field(
        default_factory=dict,
        description="Structured framework or adapter-owned blocker details",
    )


class CurationDraftField(CurationWorkspaceBaseModel):
    """Generic editable field state shared by workspace editors and autosave flows."""

    field_key: str = Field(description="Stable adapter-owned field identifier")
    label: str = Field(description="Curator-facing field label")
    value: Optional[Any] = Field(
        default=None,
        description="Current curator-visible value",
    )
    seed_value: Optional[Any] = Field(
        default=None,
        description="AI-seeded value before curator edits",
    )
    field_type: Optional[str] = Field(
        default=None,
        description="Adapter-owned widget or data-type hint",
    )
    group_key: Optional[str] = Field(
        default=None,
        description="Adapter-owned section or field-group identifier",
    )
    group_label: Optional[str] = Field(
        default=None,
        description="Curator-facing section label",
    )
    order: int = Field(default=0, ge=0, description="Sort order inside the draft")
    required: bool = Field(default=False, description="Whether the field is required")
    read_only: bool = Field(
        default=False,
        description="Whether the field should be rendered as read-only",
    )
    dirty: bool = Field(
        default=False,
        description="Whether the curator changed the field from its AI seed value",
    )
    stale_validation: bool = Field(
        default=False,
        description="Whether validation should be refreshed after draft edits",
    )
    evidence_anchor_ids: list[str] = Field(
        default_factory=list,
        description="Evidence anchor identifiers linked to this field",
    )
    validation_result: Optional[FieldValidationResult] = Field(
        default=None,
        description="Latest field-level validation result",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Adapter-owned field metadata for rendering or validation hints",
    )


class CurationDraft(CurationWorkspaceBaseModel):
    """Editable candidate draft with adapter-owned fields and autosave metadata."""

    draft_id: str = Field(description="Draft identifier")
    candidate_id: str = Field(description="Owning candidate identifier")
    adapter_key: str = Field(description="Adapter responsible for the draft shape")
    version: int = Field(default=1, ge=1, description="Monotonic draft version")
    title: Optional[str] = Field(
        default=None,
        description="Optional draft-level title surfaced in the editor header",
    )
    summary: Optional[str] = Field(
        default=None,
        description="Optional adapter-owned summary or context text",
    )
    fields: list[CurationDraftField] = Field(
        default_factory=list,
        description="Ordered editable field states",
    )
    notes: Optional[str] = Field(
        default=None,
        description="Curator notes stored with the draft",
    )
    created_at: datetime = Field(description="Draft creation timestamp")
    updated_at: datetime = Field(description="Latest draft mutation timestamp")
    last_saved_at: Optional[datetime] = Field(
        default=None,
        description="Latest successful autosave or manual save timestamp",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Adapter-owned draft metadata",
    )


def _absent_when_unrecorded(field_schema: dict[str, Any]) -> None:
    """Describe ``file_id`` as the wire carries it: a string when recorded, else no key."""

    field_schema.pop("default", None)


def _without_unrecorded_file(record: Any, serialized: dict[str, Any]) -> dict[str, Any]:
    """Leave ``file_id`` out of evidence saved before files were recorded.

    Such evidence then serializes exactly as before 0.12.0, so submission
    payloads, exports and intent fingerprints of existing records are unchanged.
    """

    if record.file_id is None:
        serialized.pop("file_id", None)
    return serialized


class CurationEvidenceRecord(CurationWorkspaceBaseModel):
    """Workspace-owned wrapper around the reusable evidence anchor contract."""

    anchor_id: str = Field(description="Stable workspace evidence identifier")
    candidate_id: str = Field(description="Owning candidate identifier")
    source: CurationEvidenceSource = Field(
        description="How the evidence record entered the candidate workspace",
    )
    field_keys: list[str] = Field(
        default_factory=list,
        description="Field identifiers supported by this evidence anchor",
    )
    field_group_keys: list[str] = Field(
        default_factory=list,
        description="Field-group or section identifiers supported by this evidence anchor",
    )
    is_primary: bool = Field(
        default=False,
        description="Whether the anchor is the primary evidence record for its target field(s)",
    )
    anchor: EvidenceAnchor = Field(description="Resolved evidence anchor payload")
    file_id: str | SkipJsonSchema[None] = Field(
        default=None,
        json_schema_extra=_absent_when_unrecorded,
        description=(
            "The paper file this evidence quotes (pdf_document_files id). Every record "
            "made since 0.12.0 has one; absent means saved before files were recorded"
        ),
    )
    created_at: datetime = Field(description="Evidence record creation timestamp")
    updated_at: datetime = Field(description="Latest evidence record mutation timestamp")
    warnings: list[str] = Field(
        default_factory=list,
        description="Warnings or degraded-mode notes for this evidence record",
    )

    @model_serializer(mode="wrap")
    def serialize_without_unrecorded_file(self, handler):
        return _without_unrecorded_file(self, handler(self))


class CurationValidationSnapshot(CurationWorkspaceBaseModel):
    """Detailed validation snapshot reused by candidate and session validation endpoints."""

    snapshot_id: str = Field(description="Validation snapshot identifier")
    scope: CurationValidationScope = Field(description="Validation scope")
    session_id: str = Field(description="Owning session identifier")
    candidate_id: Optional[str] = Field(
        default=None,
        description="Candidate identifier when scope is candidate",
    )
    adapter_key: Optional[str] = Field(
        default=None,
        description="Adapter key responsible for the validation plan",
    )
    envelope_id: Optional[str] = Field(
        default=None,
        description="Domain envelope validated by this candidate snapshot when applicable",
    )
    envelope_revision: Optional[int] = Field(
        default=None,
        ge=1,
        description="Domain envelope revision validated by this candidate snapshot",
    )
    state: CurationValidationSnapshotState = Field(
        description="Lifecycle state of this validation snapshot",
    )
    field_results: dict[str, FieldValidationResult] = Field(
        default_factory=dict,
        description="Latest validation result for each field key in scope",
    )
    summary: CurationValidationSummary = Field(
        description="Aggregated validation summary for the snapshot",
    )
    requested_at: Optional[datetime] = Field(
        default=None,
        description="Timestamp when validation was requested",
    )
    completed_at: Optional[datetime] = Field(
        default=None,
        description="Timestamp when validation completed",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Snapshot-level warnings or degraded-mode notes",
    )


class DomainEnvelopeProjectionRef(CurationWorkspaceBaseModel):
    """Reference to the envelope/object revision represented by a workspace projection."""

    envelope_id: str = Field(description="Domain envelope identifier")
    object_id: str = Field(description="Stable domain envelope object identifier")
    envelope_revision: int = Field(
        ge=1,
        description="Envelope revision represented by this projection",
    )


class DomainEnvelopeValidationStatus(str, Enum):
    """Curator-facing validation projection status derived from envelope findings."""

    UNRESOLVED = "unresolved"
    PLANNED = "planned"
    BLOCKED = "blocked"
    UNDER_DEVELOPMENT = "under_development"
    RESOLVED = "resolved"
    WAIVED = "waived"


class DomainEnvelopeEvidenceAnchorProjection(CurationWorkspaceBaseModel):
    """Regenerable evidence navigation anchor projected from a domain envelope."""

    anchor_id: str = Field(description="Stable projection identifier for this evidence anchor")
    evidence_record_id: str = Field(description="Envelope evidence record identifier")
    envelope_id: str = Field(description="Source domain envelope identifier")
    object_id: str = Field(description="Stable envelope object identifier supported by the anchor")
    object_type: Optional[str] = Field(default=None, description="Envelope object type")
    field_path: Optional[str] = Field(
        default=None,
        description="Relative object payload field path supported by this anchor",
    )
    envelope_revision: int = Field(
        ge=1,
        description="Envelope revision represented by this projection",
    )
    document_id: Optional[str] = Field(
        default=None,
        description="Workspace or source document identifier used for viewer navigation",
    )
    file_id: str | SkipJsonSchema[None] = Field(
        default=None,
        json_schema_extra=_absent_when_unrecorded,
        description=(
            "The paper file the evidence record quotes (its stored file_id). Every record "
            "made since 0.12.0 has one; absent means saved before files were recorded"
        ),
    )
    quote: Optional[str] = Field(
        default=None,
        description="Best available quote or snippet text for curator display",
    )
    page_number: Optional[int] = Field(
        default=None,
        ge=1,
        description="1-based PDF page number for the evidence location",
    )
    page_label: Optional[str] = Field(default=None, description="Viewer-facing page label")
    chunk_id: Optional[str] = Field(default=None, description="Primary source chunk identifier")
    chunk_ids: list[str] = Field(
        default_factory=list,
        description="Source chunk identifiers contributing to this anchor",
    )
    section_title: Optional[str] = Field(default=None, description="Source section title")
    subsection_title: Optional[str] = Field(default=None, description="Source subsection title")
    figure_reference: Optional[str] = Field(default=None, description="Source figure locator")
    table_reference: Optional[str] = Field(default=None, description="Source table locator")
    source_id: Optional[str] = Field(default=None, description="Provider-owned source identifier")
    source_title: Optional[str] = Field(default=None, description="Provider-owned source title")
    source_url: Optional[str] = Field(default=None, description="Provider-owned source URL")
    anchor: EvidenceAnchor = Field(description="Reusable evidence anchor payload")
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Projection metadata retained from the envelope evidence record",
    )

    @model_serializer(mode="wrap")
    def serialize_without_unrecorded_file(self, handler):
        return _without_unrecorded_file(self, handler(self))


class DomainEnvelopeValidationFindingProjection(CurationWorkspaceBaseModel):
    """One envelope validation finding projected for workspace display."""

    finding_id: str = Field(description="Stable validation finding identifier")
    envelope_id: str = Field(description="Source domain envelope identifier")
    object_id: Optional[str] = Field(
        default=None,
        description="Stable target object identifier when the finding is object-scoped",
    )
    object_type: Optional[str] = Field(default=None, description="Target object type")
    field_path: Optional[str] = Field(
        default=None,
        description="Relative object payload field path when the finding is field-scoped",
    )
    envelope_revision: int = Field(
        ge=1,
        description="Envelope revision represented by this finding projection",
    )
    severity: str = Field(description="Envelope validation finding severity")
    finding_status: str = Field(description="Raw envelope validation finding status")
    summary_status: DomainEnvelopeValidationStatus = Field(
        description="Workspace validation state derived from finding metadata",
    )
    code: Optional[str] = Field(default=None, description="Validator-owned code")
    message: str = Field(description="Curator-facing validation message")
    details: dict[str, Any] = Field(
        default_factory=dict,
        description="Validator-owned structured finding details",
    )


class DomainEnvelopeValidationSummaryProjection(CurationWorkspaceBaseModel):
    """Validation summary grouped at envelope, object, or field scope."""

    summary_id: str = Field(description="Stable summary projection identifier")
    envelope_id: str = Field(description="Source domain envelope identifier")
    object_id: Optional[str] = Field(
        default=None,
        description="Stable target object identifier when scoped to an object",
    )
    object_type: Optional[str] = Field(default=None, description="Target object type")
    field_path: Optional[str] = Field(
        default=None,
        description="Relative object payload field path when scoped to a field",
    )
    envelope_revision: int = Field(
        ge=1,
        description="Envelope revision represented by this summary projection",
    )
    status: DomainEnvelopeValidationStatus = Field(
        description="Highest-priority validation status in this object/field group",
    )
    highest_severity: Optional[str] = Field(
        default=None,
        description="Highest validation finding severity in this object/field group",
    )
    finding_count: int = Field(default=0, ge=0)
    open_finding_count: int = Field(default=0, ge=0)
    finding_ids: list[str] = Field(default_factory=list)
    codes: list[str] = Field(default_factory=list)
    messages: list[str] = Field(default_factory=list)
    findings: list[DomainEnvelopeValidationFindingProjection] = Field(default_factory=list)


class DomainEnvelopeReviewCuratorOverride(CurationWorkspaceBaseModel):
    """Who set a value's identity by curator validation override, and when."""

    actor_id: str = Field(description="The curator who made the override")
    actor_display_name: str = Field(description="The curator's display name")
    at: str = Field(description="When the override was made (ISO 8601)")


class _ReviewDisplayPair(CurationWorkspaceBaseModel):
    """Presentation only. Neither member participates in edits or layout matching."""

    primary_label: str | None = Field(default=None, description="Human-readable label, retaining scientific markup")
    identifier_text: str | None = Field(default=None, description="Identifier paired with the displayed label")


class DomainEnvelopeReviewResolvedValue(_ReviewDisplayPair):
    """One validated value a review field shows: the paper's wording and the validation result.

    Read from the stored value with the shared resolvable-value rules
    (``src.lib.domain_packs.resolvable_values``), including the read-time
    legacy rule for values stored before resolution tracking (ALL-1283). A
    stored value that breaks the contract reads as unresolved/invalid_schema
    with a curator-facing ``issue``.
    """

    value_path: str = Field(description="Payload path of the value; empty for the object itself")
    display_text: str = Field(description='The value as validated: "label (ID)", or UNRESOLVED')
    mention: str | None = Field(
        default=None,
        description='Paper wording; a legacy value\'s stored text reads "... (legacy, unverified)"',
    )
    resolution_state: str = Field(description="resolved or unresolved")
    lookup_outcome: str = Field(description="Code of the lookup outcome")
    lookup_result: str = Field(description='The lookup outcome in plain words, e.g. "Not found"')
    validator_explanation: str | None = Field(
        default=None,
        description="The validator's own explanation, or the fixed not-validated/legacy sentence",
    )
    validator_curator_message: str | None = Field(
        default=None,
        description="The validator's curator message, kept apart from its explanation",
    )
    issue: str | None = Field(
        default=None,
        description=(
            "A curator-facing sentence when the stored value could not be read; the value "
            "then reads as unresolved (the technical detail is logged)"
        ),
    )
    curator_override: DomainEnvelopeReviewCuratorOverride | None = Field(
        default=None,
        description="Set when a curator's identity edit resolved the value (lookup_outcome curator_override)",
    )
    override_disagreements: list[str] = Field(
        default_factory=list,
        description="Open warnings where a validator disagrees with the curator override",
    )
    identity_field_paths: list[str] = Field(
        default_factory=list,
        description="Payload paths of the value's identity keys (what a curator edits or clears)",
    )
    id_key: str | None = Field(default=None, description="The value's identifier key (e.g. curie)")
    label_key: str | None = Field(default=None, description="The value's name key (e.g. name)")
    validated_keys: list[str] = Field(
        default_factory=list,
        description="Further identity keys only a validator fills (e.g. taxon)",
    )
    stored_identity: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Each identity key's value as stored (null when absent): the `before` of a "
            "replace_identity curator override"
        ),
    )
    stored_value: dict[str, Any] | None = Field(
        default=None,
        description=(
            "The value as stored, for a saved profile's attribute value (the `before` of its "
            "whole-value replace override; profile values take no replace_identity) and for a "
            "list element (the `before` of its removal); null otherwise"
        ),
    )
    container_protected: bool = Field(
        default=False,
        description="The value's own field is protected, which blocks a curator override",
    )
    overridable: bool = Field(
        default=False,
        description=(
            "A curator may override this value: its own field is not protected and every "
            "identity field is declared editable"
        ),
    )

    @model_validator(mode="after")
    def _check_vocabularies(self) -> "DomainEnvelopeReviewResolvedValue":
        from src.lib.domain_packs.resolvable_values import (
            LOOKUP_OUTCOME_LABELS,
            LOOKUP_OUTCOMES,
            OUTCOME_CURATOR_OVERRIDE,
            RESOLUTION_STATES,
            UNRESOLVED,
        )

        if self.resolution_state not in RESOLUTION_STATES:
            raise ValueError(f"resolution_state must be one of {RESOLUTION_STATES}")
        if self.issue is not None and self.resolution_state != UNRESOLVED:
            raise ValueError("an unreadable stored value reads as unresolved")
        if (self.curator_override is not None) != (self.lookup_outcome == OUTCOME_CURATOR_OVERRIDE):
            raise ValueError("a curator_override outcome carries its override record, and only it")
        if self.override_disagreements and self.curator_override is None:
            raise ValueError("only a curator override has override disagreements")
        if self.lookup_outcome not in LOOKUP_OUTCOMES:
            raise ValueError(f"lookup_outcome must be one of {LOOKUP_OUTCOMES}")
        if self.lookup_result != LOOKUP_OUTCOME_LABELS[self.lookup_outcome]:
            raise ValueError("lookup_result must be the plain words for lookup_outcome")
        return self


class DomainEnvelopeReviewFieldResolution(CurationWorkspaceBaseModel):
    """What a review field shows for the validated values it is, belongs to, or contains."""

    display_text: str = Field(
        description=(
            'Main cell text: the validated value, "label (ID)", or UNRESOLVED; for a '
            "value's own leaf, that leaf in plain words"
        ),
    )
    values: list[DomainEnvelopeReviewResolvedValue] = Field(
        min_length=1,
        description="Each validated value behind the field, in payload order",
    )
    leaf_key: str | None = Field(
        default=None,
        description=(
            "The contract key (mention, resolution_state, lookup_outcome, validator_explanation, "
            "validator_curator_message) when the field is one of its value's own leaves"
        ),
    )

    @model_validator(mode="after")
    def _check_leaf_key(self) -> "DomainEnvelopeReviewFieldResolution":
        from src.lib.domain_packs.resolvable_values import CONTRACT_KEYS

        if self.leaf_key is not None and self.leaf_key not in CONTRACT_KEYS:
            raise ValueError(f"leaf_key must be one of {CONTRACT_KEYS}")
        if self.leaf_key is not None and len(self.values) != 1:
            raise ValueError("a value's own leaf belongs to exactly one value")
        return self


class DomainEnvelopeReviewRowSummaryField(_ReviewDisplayPair):
    """One provider-neutral summary field projected from a domain envelope object."""

    field_path: str = Field(description="Object-payload field path represented by this value")
    label: str = Field(description="Curator-facing field label from the domain-pack materializer")
    value: Any | None = Field(default=None, description="JSON-compatible projected field value")
    field_type: str | None = Field(
        default=None,
        description="Provider-neutral field type declared by the domain pack when available",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Domain-pack-owned metadata for this projected field",
    )
    resolution: DomainEnvelopeReviewFieldResolution | None = Field(
        default=None,
        description=(
            "Extracted vs validated reading when the field is, belongs to, or contains "
            "declared resolvable values"
        ),
    )


class DomainEnvelopeReviewRow(CurationWorkspaceBaseModel):
    """Provider-neutral review row regenerated from a persisted domain envelope."""

    envelope_id: str = Field(description="Domain envelope identifier")
    object_id: str = Field(description="Stable domain envelope object identifier")
    envelope_revision: int = Field(
        ge=1,
        description="Envelope revision represented by this row",
    )
    domain_pack_id: str = Field(description="Domain pack that owns this object")
    domain_pack_version: str | None = Field(
        default=None,
        description="Domain pack version used to interpret this object",
    )
    object_type: str = Field(description="Domain-pack object type")
    object_role: str | None = Field(
        default=None,
        description="Domain-pack object role, such as curatable_unit or validated_reference",
    )
    status: str = Field(description="Provider-neutral object lifecycle status")
    validation_state: str = Field(description="Aggregated validation state for this object")
    projection_type: str = Field(description="Materializer-owned projection type")
    projection_key: str = Field(description="Materializer-owned projection key")
    display_label: str | None = Field(
        default=None,
        description="Primary row label emitted by the domain-pack materializer",
    )
    secondary_label: str | None = Field(
        default=None,
        description="Secondary row label emitted by the domain-pack materializer",
    )
    summary_fields: list[DomainEnvelopeReviewRowSummaryField] = Field(
        default_factory=list,
        description="Provider-neutral row summary fields emitted by the materializer",
    )
    schema_provider: str | None = Field(
        default=None,
        description="Schema provider for this object when declared",
    )
    schema_ref: dict[str, Any] = Field(
        default_factory=dict,
        description="Provider-neutral schema reference for this object",
    )
    object_model_ref: dict[str, Any] = Field(
        default_factory=dict,
        description="Domain-pack object/model reference metadata",
    )
    model_field_ref: dict[str, Any] = Field(
        default_factory=dict,
        description="Domain-pack field reference metadata keyed by field path",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Non-semantic projection metadata for UI/state consumers",
    )


class DomainEnvelopeReviewRowsResponse(CurationWorkspaceBaseModel):
    """Response containing review rows regenerated from one persisted envelope revision."""

    envelope_id: str = Field(description="Domain envelope identifier")
    envelope_revision: int = Field(ge=1, description="Envelope revision materialized")
    row_count: int = Field(ge=0, description="Number of regenerated review rows")
    rows: list[DomainEnvelopeReviewRow] = Field(
        default_factory=list,
        description="Review rows regenerated from the persisted envelope",
    )


class CurationCandidate(CurationWorkspaceBaseModel):
    """Curator-reviewable candidate with draft, evidence, and validation state."""

    candidate_id: str = Field(description="Candidate identifier")
    execution_receipt: AgentExecutionReceipt | None = None
    session_id: str = Field(description="Owning session identifier")
    source: CurationCandidateSource = Field(description="Candidate origin")
    status: CurationCandidateStatus = Field(description="Current curator decision state")
    order: int = Field(default=0, ge=0, description="Display order in the candidate queue")
    adapter_key: str = Field(description="Adapter responsible for the candidate shape")
    display_label: Optional[str] = Field(
        default=None,
        description="Primary queue label shown to curators",
    )
    secondary_label: Optional[str] = Field(
        default=None,
        description="Secondary queue label or summary value",
    )
    conversation_summary: Optional[str] = Field(
        default=None,
        description="Condensed upstream conversation or extraction context",
    )
    extraction_result_id: Optional[str] = Field(
        default=None,
        description="Extraction result that seeded this candidate when available",
    )
    projection_ref: Optional[DomainEnvelopeProjectionRef] = Field(
        default=None,
        description="Envelope/object revision represented by this workspace projection",
    )
    normalized_payload: dict[str, Any] = Field(
        default_factory=dict,
        description="Adapter-owned normalized candidate payload persisted for deterministic review flows",
    )
    draft: CurationDraft = Field(description="Editable draft state")
    evidence_anchors: list[CurationEvidenceRecord] = Field(
        default_factory=list,
        description="Evidence anchors linked to this candidate",
    )
    evidence_anchor_projections: list[DomainEnvelopeEvidenceAnchorProjection] = Field(
        default_factory=list,
        description="Regenerable evidence anchors projected from the represented envelope object",
    )
    validation: Optional[CurationValidationSummary] = Field(
        default=None,
        description="Current validation summary for the candidate",
    )
    has_active_validators: bool = Field(
        default=True,
        description=(
            "False when the record's domain pack has no active validator for this "
            "object, so the curator's decision is not waiting on a validation result"
        ),
    )
    validation_summary_projections: list[DomainEnvelopeValidationSummaryProjection] = Field(
        default_factory=list,
        description="Object- and field-scoped validation summaries projected from envelope findings",
    )
    evidence_summary: Optional[CurationEvidenceSummary] = Field(
        default=None,
        description="Current evidence summary for the candidate",
    )
    created_at: datetime = Field(description="Candidate creation timestamp")
    updated_at: datetime = Field(description="Latest candidate mutation timestamp")
    last_reviewed_at: Optional[datetime] = Field(
        default=None,
        description="Latest time the candidate was actively reviewed",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Adapter-owned candidate metadata",
    )


class CurationEntityTagEvidence(CurationWorkspaceBaseModel):
    """Sentence-level evidence preview payload for the entity-tag table."""

    sentence_text: str = Field(description="Sentence quote shown in the evidence preview pane")
    page_number: Optional[int] = Field(
        default=None,
        ge=1,
        description="1-based PDF page number for the quote when available",
    )
    section_title: Optional[str] = Field(
        default=None,
        description="Section label associated with the quote when available",
    )
    chunk_ids: list[str] = Field(
        default_factory=list,
        description="Resolved chunk identifiers supporting the evidence quote",
    )


class CurationEntityTag(CurationWorkspaceBaseModel):
    """UI-facing entity tag record rendered in the workspace table."""

    tag_id: str = Field(description="Stable entity-tag identifier")
    entity_name: str = Field(description="Primary display value for the extracted entity")
    entity_type: CurationEntityTypeCode = Field(
        description="Adapter-owned entity-type identifier shown in the table",
    )
    species: str = Field(description="Species column value, empty when not populated")
    topic: str = Field(description="Topic column value, empty when not populated")
    db_status: CurationEntityTagDbValidationStatus = Field(
        description="Database validation state shown in the table",
    )
    db_entity_id: Optional[str] = Field(
        default=None,
        description="Resolved Alliance database identifier when validation matched a record",
    )
    source: CurationEntityTagSource = Field(description="Whether the row came from AI extraction or manual entry")
    decision: CurationCandidateStatus = Field(description="Current curator decision for the row")
    evidence: Optional[CurationEntityTagEvidence] = Field(
        default=None,
        description="Sentence-level evidence preview payload when available",
    )
    notes: Optional[str] = Field(
        default=None,
        description="Draft notes associated with the underlying candidate",
    )
    projection_ref: Optional[DomainEnvelopeProjectionRef] = Field(
        default=None,
        description="Envelope/object revision represented by this workspace projection",
    )


class CurationExportPayloadContext(CurationWorkspaceBaseModel):
    """Deterministic adapter input for export bundles built from approved candidates."""

    historical_text_document_id: str | None = Field(default=None, exclude=True)

    session_id: str = Field(description="Owning session identifier")
    document: Optional[CurationDocumentRef] = Field(
        default=None,
        description="Document metadata included with the export bundle",
    )
    session_validation: Optional[CurationValidationSnapshot] = Field(
        default=None,
        description="Session-level validation snapshot captured for the export",
    )
    candidate_ids: list[str] = Field(
        default_factory=list,
        description="Candidate identifiers included in this export bundle",
    )
    candidate_count: int = Field(
        default=0,
        ge=0,
        description="Total curator-approved candidates included in the export bundle",
    )
    candidates: list[CurationCandidate] = Field(
        default_factory=list,
        description="Ordered approved legacy candidates with draft and evidence payloads",
    )
    domain_envelope_candidates: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Ordered approved candidates whose semantic source is a domain envelope object",
    )
    domain_envelopes: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Persisted domain envelope snapshots used to build this export",
    )
    readiness_blockers: list[CurationSubmissionReadinessBlocker] = Field(
        default_factory=list,
        description="Domain-envelope blockers evaluated before export payload generation",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Non-fatal warnings emitted while preparing the export context",
    )

    @model_validator(mode="after")
    def validate_candidates(self) -> "CurationExportPayloadContext":
        """Keep candidate identifiers and approved-candidate invariants aligned."""

        domain_candidate_ids = [
            item.get("candidate_id")
            for item in self.domain_envelope_candidates
            if isinstance(item.get("candidate_id"), str)
        ]
        exported_candidate_count = len(self.candidates) + len(domain_candidate_ids)
        if self.candidate_count != exported_candidate_count:
            raise ValueError("Export candidate count must match the number of candidates")
        if len(self.candidate_ids) != self.candidate_count:
            raise ValueError("Export candidate_ids must align with candidate_count")

        expected_candidate_ids = [
            candidate.candidate_id for candidate in self.candidates
        ] + domain_candidate_ids
        if self.candidate_ids != expected_candidate_ids:
            raise ValueError(
                "Export candidate_ids must preserve the ordered candidate identifiers"
            )

        for candidate in self.candidates:
            if candidate.status != CurationCandidateStatus.ACCEPTED:
                raise ValueError("Export payload candidates must be curator-approved")
            for evidence_record in candidate.evidence_anchors:
                if evidence_record.candidate_id != candidate.candidate_id:
                    raise ValueError(
                        "Export evidence anchors must reference their owning candidate"
                    )

        return self


class CurationActionLogEntry(CurationWorkspaceBaseModel):
    """Immutable action log record for session and candidate mutations."""

    action_id: str = Field(description="Immutable action-log identifier")
    session_id: str = Field(description="Owning session identifier")
    candidate_id: Optional[str] = Field(
        default=None,
        description="Affected candidate identifier when the action is candidate-scoped",
    )
    draft_id: Optional[str] = Field(
        default=None,
        description="Affected draft identifier when the action mutated a draft",
    )
    action_type: CurationActionType = Field(description="Kind of logged action")
    actor_type: CurationActorType = Field(description="Actor category")
    actor: Optional[CurationActorRef] = Field(
        default=None,
        description="Expanded actor reference when available",
    )
    occurred_at: datetime = Field(description="Timestamp of the logged action")
    previous_session_status: Optional[CurationSessionStatus] = Field(
        default=None,
        description="Previous session status when the action changed the session state",
    )
    new_session_status: Optional[CurationSessionStatus] = Field(
        default=None,
        description="New session status when the action changed the session state",
    )
    previous_candidate_status: Optional[CurationCandidateStatus] = Field(
        default=None,
        description="Previous candidate status when the action changed the candidate state",
    )
    new_candidate_status: Optional[CurationCandidateStatus] = Field(
        default=None,
        description="New candidate status when the action changed the candidate state",
    )
    changed_field_keys: list[str] = Field(
        default_factory=list,
        description="Draft field keys mutated by the action",
    )
    evidence_anchor_ids: list[str] = Field(
        default_factory=list,
        description="Evidence anchor identifiers touched by the action",
    )
    reason: Optional[str] = Field(
        default=None,
        description="Optional curator or system reason attached to the action",
    )
    message: Optional[str] = Field(
        default=None,
        description="Optional human-readable action summary",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Transport or adapter metadata for the action entry",
    )


class CurationSessionFilters(CurationWorkspaceBaseModel):
    """Reusable inventory and queue filter contract for session list APIs and saved views.

    Every list is the caller's own sessions; there is no scope or curator filter.
    """

    statuses: list[CurationSessionStatus] = Field(default_factory=list)
    adapter_keys: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    flow_run_id: Optional[str] = Field(
        default=None,
        description="Optional flow-run filter for grouped inventory views",
    )
    origin_session_id: Optional[str] = Field(
        default=None,
        description="Optional upstream chat or flow session identifier filter",
    )
    document_id: Optional[str] = Field(
        default=None,
        description="Optional document filter",
    )
    search: Optional[str] = Field(
        default=None,
        description="Free-text query across title, identifiers, and primary candidate labels",
    )
    prepared_between: Optional[CurationDateRange] = Field(
        default=None,
        description="Prepared-at date range filter",
    )
    last_worked_between: Optional[CurationDateRange] = Field(
        default=None,
        description="Last-worked date range filter",
    )
    saved_view_id: Optional[str] = Field(
        default=None,
        description="Saved view applied to the current inventory query",
    )


class CurationSavedView(CurationWorkspaceBaseModel):
    """Named saved filter view for inventory and queue navigation."""

    view_id: str = Field(description="Saved-view identifier")
    name: str = Field(description="Curator-facing saved-view name")
    description: Optional[str] = Field(
        default=None,
        description="Optional saved-view description",
    )
    filters: CurationSessionFilters = Field(description="Persisted filter contract")
    sort_by: CurationSessionSortField = Field(description="Persisted sort field")
    sort_direction: CurationSortDirection = Field(description="Persisted sort direction")
    is_default: bool = Field(
        default=False,
        description="Whether the saved view should be selected by default",
    )
    created_by: Optional[CurationActorRef] = Field(
        default=None,
        description="Curator who created the saved view",
    )
    created_at: datetime = Field(description="Saved-view creation timestamp")
    updated_at: datetime = Field(description="Latest saved-view update timestamp")


class CurationPageInfo(CurationWorkspaceBaseModel):
    """Standard page metadata for list-style curation APIs."""

    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=25, ge=1, le=200)
    total_items: int = Field(default=0, ge=0)
    total_pages: int = Field(default=0, ge=0)
    has_next_page: bool = Field(default=False)
    has_previous_page: bool = Field(default=False)


class CurationFlowRunSummary(CurationWorkspaceBaseModel):
    """Aggregate session-group summary for flow-run grouping inventory views."""

    flow_run_id: str = Field(description="Flow-run identifier")
    display_label: Optional[str] = Field(
        default=None,
        description="Optional curator-facing flow-run label",
    )
    session_count: int = Field(default=0, ge=0)
    reviewed_count: int = Field(default=0, ge=0)
    pending_count: int = Field(default=0, ge=0)
    submitted_count: int = Field(default=0, ge=0)
    last_activity_at: Optional[datetime] = Field(
        default=None,
        description="Most recent session activity within the flow run",
    )


class CurationQueueContext(CurationWorkspaceBaseModel):
    """Filtered queue-navigation context for inventory and workspace shells."""

    filters: CurationSessionFilters = Field(description="Active filter context")
    sort_by: CurationSessionSortField = Field(description="Active sort field")
    sort_direction: CurationSortDirection = Field(description="Active sort direction")
    position: Optional[int] = Field(
        default=None,
        ge=1,
        description="1-based position of the current session inside the filtered queue",
    )
    total_sessions: Optional[int] = Field(
        default=None,
        ge=0,
        description="Total sessions in the filtered queue",
    )
    previous_session_id: Optional[str] = Field(
        default=None,
        description="Previous session identifier in queue order",
    )
    next_session_id: Optional[str] = Field(
        default=None,
        description="Next session identifier in queue order",
    )


class CurationSubmissionRecord(CurationWorkspaceBaseModel):
    """Submission preview, export, or execution result for a workspace session."""

    submission_id: str = Field(description="Submission record identifier")
    session_id: str = Field(description="Owning session identifier")
    adapter_key: str = Field(description="Adapter responsible for the payload")
    mode: SubmissionMode = Field(description="Submission mode used for this record")
    target_key: SubmissionTargetKey = Field(
        description="Adapter-owned key naming the downstream target used for this record"
    )
    status: CurationSubmissionStatus = Field(description="Submission lifecycle status")
    idempotency_key: Optional[str] = Field(
        default=None,
        description="Stable request identity used for direct-submission deduplication",
    )
    attempt_state: Optional[CurationSubmissionAttemptState] = Field(
        default=None,
        description="Durable external-delivery state for direct submissions",
    )
    attempt_state_history: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Append-only audit history of durable delivery-state transitions",
    )
    retention_expires_at: Optional[datetime] = Field(
        default=None,
        description="Earliest time a terminal submission attempt is eligible for cleanup",
    )
    readiness: list[CurationCandidateSubmissionReadiness] = Field(
        default_factory=list,
        description="Per-candidate readiness used for preview or submission gating",
    )
    payload: Optional[SubmissionPayloadContract] = Field(
        default=None,
        description="Generated payload snapshot when preview/export is available",
    )
    requested_at: datetime = Field(description="Timestamp when preview or submission was requested")
    completed_at: Optional[datetime] = Field(
        default=None,
        description="Timestamp when preview/export/submission completed",
    )
    external_reference: Optional[str] = Field(
        default=None,
        description="External job, submission, or export reference when available",
    )
    response_message: Optional[str] = Field(
        default=None,
        description="Human-readable response summary from the downstream target",
    )
    validation_errors: list[str] = Field(
        default_factory=list,
        description="Submission validation errors returned by the adapter or downstream target",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Non-fatal submission warnings",
    )
    submission_state: dict[str, Any] = Field(
        default_factory=dict,
        description="Provider-neutral state returned by the submission target",
    )
    target_result_history: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Append-only target result history returned by the submission adapter",
    )


class ExtractionFileRead(CurationWorkspaceBaseModel):
    """One paper file whose text the model was shown while producing a result (ALL-1460)."""

    file_id: str = Field(description="The pdf_document_files row id")
    file_name: str = Field(description="The file's display name when it was read")
    role: Optional[str] = Field(
        default=None, description="main or supplement, when the file was read; null for files read before 0.12.0",
    )
    converted_artifact_id: Optional[str] = Field(
        default=None,
        description="The provider's converted-text artifact id when the file was read, when the file came from the provider",
    )
    converted_artifact_sha256: Optional[str] = Field(
        default=None, description="SHA-256 of the converted artifact when the file was read, when recorded",
    )
    removed: Optional[bool] = Field(
        default=None,
        description=(
            "Whether the file had been removed from the paper by the time this result was saved. The name, "
            "role and converted-text details always describe the file as it was when the AI read it; null "
            "for results saved before 0.12.0."
        ),
    )


class CurationExtractionResultRecord(CurationWorkspaceBaseModel):
    """Persisted extraction envelope contract used for replay and session bootstrap."""

    extraction_result_id: str = Field(description="Extraction result identifier")
    execution_receipt: AgentExecutionReceipt | None = None
    document_id: str = Field(description="Document identifier")
    adapter_key: Optional[str] = Field(
        default=None,
        description="Adapter that will consume or produced the extraction envelope",
    )
    agent_key: str = Field(description="Agent or pipeline key that produced the envelope")
    source_kind: CurationExtractionSourceKind = Field(
        description="Originating execution surface for the extraction envelope",
    )
    origin_session_id: Optional[str] = Field(
        default=None,
        description="Upstream chat or flow session identifier",
    )
    trace_id: Optional[str] = Field(
        default=None,
        description="Trace identifier linking this envelope to observability data",
    )
    flow_run_id: Optional[str] = Field(
        default=None,
        description="Flow-run identifier when the extraction originated from a flow",
    )
    user_id: Optional[str] = Field(
        default=None,
        description="User identifier associated with the extraction run",
    )
    candidate_count: int = Field(
        default=0,
        ge=0,
        description="Candidate count inside the structured extraction envelope",
    )
    conversation_summary: Optional[str] = Field(
        default=None,
        description="Condensed upstream conversation summary",
    )
    payload_json: dict[str, Any] | list[Any] = Field(
        description="Persisted extraction envelope payload",
    )
    idempotency_key: Optional[str] = Field(
        default=None,
        description="Persistence idempotency key for duplicate-prevention debugging",
    )
    payload_hash: Optional[str] = Field(
        default=None,
        description="Canonical payload hash used by idempotent persistence paths",
    )
    created_at: datetime = Field(description="Persistence timestamp")
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Storage or transport metadata for the persisted extraction envelope",
    )
    files_read: list[ExtractionFileRead] | SkipJsonSchema[None] = Field(
        default=None,
        json_schema_extra=_absent_when_unrecorded,
        description=(
            "The paper files whose text the model was shown while producing this result. "
            "Absent for results saved before files were recorded; empty when none was read"
        ),
    )

    @model_serializer(mode="wrap")
    def serialize_without_unrecorded_files_read(self, handler):
        serialized = handler(self)
        if self.files_read is None:
            serialized.pop("files_read", None)
        return serialized


class CurationSessionSummary(CurationWorkspaceBaseModel):
    """Inventory-facing session summary shared by list, next, and grouped responses."""

    session_id: str = Field(description="Session identifier")
    status: CurationSessionStatus = Field(description="Session lifecycle status")
    adapter: CurationAdapterRef = Field(description="Adapter/profile metadata")
    document: CurationSessionDocumentRef = Field(description="Document metadata and files")
    flow_run_id: Optional[str] = Field(
        default=None,
        description="Flow-run identifier when the session came from a batch flow",
    )
    progress: CurationSessionProgress = Field(description="Candidate review progress")
    validation: Optional[CurationValidationSummary] = Field(
        default=None,
        description="Aggregated validation status for the session",
    )
    evidence: Optional[CurationEvidenceSummary] = Field(
        default=None,
        description="Aggregated evidence quality summary for the session",
    )
    current_candidate_id: Optional[str] = Field(
        default=None,
        description="Current candidate selected within the session",
    )
    created_by: Optional[CurationActorRef] = Field(
        default=None,
        description="Actor that created the session",
    )
    prepared_at: datetime = Field(description="Timestamp when the session became available")
    last_worked_at: Optional[datetime] = Field(
        default=None,
        description="Most recent curator interaction timestamp",
    )
    notes: Optional[str] = Field(
        default=None,
        description="Session-level curator notes",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Curator-facing session warnings",
    )
    tags: list[str] = Field(
        default_factory=list,
        description="Generic labels used by inventory filters or saved views",
    )


class CurationWorkspaceLayout(CurationWorkspaceBaseModel):
    """Resolved column layout persisted on a review session at flow handoff."""

    columns: list[str] = Field(
        default_factory=list,
        description="Ordered grid field paths displayed after the pinned Object column",
    )


class CurationLayoutHiddenBy(CurationWorkspaceBaseModel):
    """Exact-match rule that hid a candidate during flow handoff."""

    field_label: str = Field(description="Curator-facing field label of the matching rule")
    value: str = Field(description="Rule value that matched this record")


class CurationHiddenRecord(CurationWorkspaceBaseModel):
    """Read-only summary of a candidate hidden by the flow's Curation window layout."""

    candidate_id: str = Field(description="Hidden candidate identifier")
    display_label: Optional[str] = Field(
        default=None,
        description="Object label shown in the read-only hidden records list",
    )
    layout_hidden_by: Optional[CurationLayoutHiddenBy] = Field(
        default=None,
        description="Rule label and value that hid this record",
    )
    envelope_id: Optional[str] = Field(
        default=None,
        description="Source domain envelope identifier, preserved for benchmark export options",
    )
    envelope_revision: Optional[int] = Field(
        default=None,
        description="Source domain envelope revision",
    )
    validation_state: Optional[str] = Field(
        default=None,
        description="Object-level validation state for a hidden supporting record when present",
    )
    validation_summary: Optional[str] = Field(
        default=None,
        description="Concise summary of open validation findings on a hidden supporting record",
    )


class CurationReviewSession(CurationSessionSummary):
    """Detailed review session payload used by workspace responses and mutations."""

    workspace_download_formats: dict[str, str] = Field(
        default_factory=dict,
        description="Export target keys and format labels available from the review workspace",
    )
    session_version: int = Field(default=1, ge=1, description="Monotonic session version")
    workspace_layout: Optional[CurationWorkspaceLayout] = Field(
        default=None,
        description="Resolved column layout applied at flow handoff, or null for the default full view",
    )
    execution_receipts: list[AgentExecutionReceipt] = Field(default_factory=list)
    extraction_results: list[CurationExtractionResultRecord] = Field(
        default_factory=list,
        description="Extraction envelopes that seeded or influenced this session",
    )
    extraction_pending_supplements: list[PendingSupplementRef] = Field(
        default_factory=list,
        description=(
            "Supplements that were still pending at extraction time and were not "
            "read by any extraction result feeding this session"
        ),
    )
    latest_submission: Optional[CurationSubmissionRecord] = Field(
        default=None,
        description="Latest preview, export, or submission record for the session",
    )
    submitted_at: Optional[datetime] = Field(
        default=None,
        description="Timestamp when the session was submitted",
    )
    paused_at: Optional[datetime] = Field(
        default=None,
        description="Timestamp when the session was paused",
    )
    rejection_reason: Optional[str] = Field(
        default=None,
        description="Optional session-level rejection reason",
    )


class CurationWorkspace(CurationWorkspaceBaseModel):
    """Hydrated workspace payload consumed by page shells and detail endpoints."""

    review_rows: list[DomainEnvelopeReviewRowsResponse] = Field(default_factory=list)
    retired_records: list[dict[str, Any]] = Field(default_factory=list)
    hidden_records: list[CurationHiddenRecord] = Field(default_factory=list)
    retirable_records: list[dict[str, Any]] = Field(default_factory=list)
    session: CurationReviewSession = Field(description="Detailed review session payload")
    entity_tags: list[CurationEntityTag] = Field(
        default_factory=list,
        description="Ordered entity-tag rows rendered in the workspace review table",
    )
    candidates: list[CurationCandidate] = Field(
        default_factory=list,
        description="Ordered candidate queue for the session",
    )
    evidence_anchor_projections: list[DomainEnvelopeEvidenceAnchorProjection] = Field(
        default_factory=list,
        description="Session-scoped evidence anchors regenerated from domain envelopes",
    )
    validation_summary_projections: list[DomainEnvelopeValidationSummaryProjection] = Field(
        default_factory=list,
        description="Session-scoped validation summaries, including envelope-level findings",
    )
    active_candidate_id: Optional[str] = Field(
        default=None,
        description="Currently focused candidate in the workspace",
    )
    queue_context: Optional[CurationQueueContext] = Field(
        default=None,
        description="Filtered queue navigation context when the workspace was opened from inventory",
    )
    action_log: list[CurationActionLogEntry] = Field(
        default_factory=list,
        description="Immutable session and candidate action-log records",
    )
    submission_history: list[CurationSubmissionRecord] = Field(
        default_factory=list,
        description="Submission preview, export, and execution history",
    )
    saved_view_context: Optional[CurationSavedView] = Field(
        default=None,
        description="Saved-view context that opened the workspace when applicable",
    )


class CurationSessionStats(CurationWorkspaceBaseModel):
    """Aggregate counts powering inventory summary cards and dashboards."""

    total_sessions: int = Field(default=0, ge=0)
    adapter_count: int = Field(default=0, ge=0)
    new_sessions: int = Field(default=0, ge=0)
    in_progress_sessions: int = Field(default=0, ge=0)
    ready_for_submission_sessions: int = Field(default=0, ge=0)
    paused_sessions: int = Field(default=0, ge=0)
    submitted_sessions: int = Field(default=0, ge=0)
    rejected_sessions: int = Field(default=0, ge=0)
    submitted_last_7_days: int = Field(default=0, ge=0)


class CurationSessionListRequest(CurationWorkspaceBaseModel):
    """Inventory list query contract for paginated session browsing."""

    filters: CurationSessionFilters = Field(default_factory=CurationSessionFilters)
    sort_by: CurationSessionSortField = Field(
        default=CurationSessionSortField.PREPARED_AT
    )
    sort_direction: CurationSortDirection = Field(
        default=CurationSortDirection.DESC
    )
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=25, ge=1, le=200)
    group_by_flow_run: bool = Field(
        default=False,
        description="Whether the response should include grouped flow-run metadata",
    )


class CurationSessionListResponse(CurationWorkspaceBaseModel):
    """Paginated inventory response for session lists."""

    sessions: list[CurationSessionSummary] = Field(default_factory=list)
    page_info: CurationPageInfo = Field(default_factory=CurationPageInfo)
    applied_filters: CurationSessionFilters = Field(
        default_factory=CurationSessionFilters
    )
    sort_by: CurationSessionSortField = Field(
        default=CurationSessionSortField.PREPARED_AT
    )
    sort_direction: CurationSortDirection = Field(
        default=CurationSortDirection.DESC
    )
    flow_run_groups: list[CurationFlowRunSummary] = Field(default_factory=list)


class CurationSessionStatsRequest(CurationWorkspaceBaseModel):
    """Stats query contract for inventory summary cards."""

    filters: CurationSessionFilters = Field(default_factory=CurationSessionFilters)


class CurationSessionStatsResponse(CurationWorkspaceBaseModel):
    """Inventory stats response."""

    stats: CurationSessionStats = Field(description="Aggregate session counts")
    applied_filters: CurationSessionFilters = Field(
        default_factory=CurationSessionFilters
    )


class CurationFlowRunListRequest(CurationWorkspaceBaseModel):
    """Request contract for grouped flow-run summaries."""

    filters: CurationSessionFilters = Field(default_factory=CurationSessionFilters)


class CurationFlowRunListResponse(CurationWorkspaceBaseModel):
    """Response contract for grouped flow-run summaries."""

    flow_runs: list[CurationFlowRunSummary] = Field(default_factory=list)
    applied_filters: CurationSessionFilters = Field(
        default_factory=CurationSessionFilters
    )


class CurationFlowRunSessionsRequest(CurationWorkspaceBaseModel):
    """Request contract for sessions under a specific flow run."""

    flow_run_id: str = Field(description="Flow-run identifier")
    filters: CurationSessionFilters = Field(default_factory=CurationSessionFilters)
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=25, ge=1, le=200)


class CurationFlowRunSessionsResponse(CurationWorkspaceBaseModel):
    """Response contract for grouped sessions under a specific flow run."""

    flow_run: CurationFlowRunSummary = Field(description="Selected flow-run summary")
    sessions: list[CurationSessionSummary] = Field(default_factory=list)
    page_info: CurationPageInfo = Field(default_factory=CurationPageInfo)


class CurationSavedViewListResponse(CurationWorkspaceBaseModel):
    """Response contract for listing saved inventory views."""

    views: list[CurationSavedView] = Field(default_factory=list)


class CurationSavedViewCreateRequest(CurationWorkspaceBaseModel):
    """Request contract for creating or updating a saved inventory view."""

    name: str = Field(description="Saved-view name")
    description: Optional[str] = Field(default=None, description="Optional description")
    filters: CurationSessionFilters = Field(description="Persisted filter contract")
    sort_by: CurationSessionSortField = Field(description="Persisted sort field")
    sort_direction: CurationSortDirection = Field(description="Persisted sort direction")
    is_default: bool = Field(default=False)


class CurationSavedViewCreateResponse(CurationWorkspaceBaseModel):
    """Response contract for saved-view create or update mutations."""

    view: CurationSavedView = Field(description="Saved-view payload")


class CurationSavedViewDeleteResponse(CurationWorkspaceBaseModel):
    """Response contract for deleting a saved inventory view."""

    deleted_view_id: str = Field(description="Deleted saved-view identifier")


class CurationNextSessionRequest(CurationWorkspaceBaseModel):
    """Request contract for queue-mode next or previous session navigation."""

    current_session_id: Optional[str] = Field(
        default=None,
        description="Current session identifier used as the navigation anchor",
    )
    direction: CurationQueueNavigationDirection = Field(
        default=CurationQueueNavigationDirection.NEXT
    )
    filters: CurationSessionFilters = Field(default_factory=CurationSessionFilters)
    sort_by: CurationSessionSortField = Field(
        default=CurationSessionSortField.PREPARED_AT
    )
    sort_direction: CurationSortDirection = Field(
        default=CurationSortDirection.DESC
    )


class CurationNextSessionResponse(CurationWorkspaceBaseModel):
    """Response contract for queue-mode navigation."""

    session: Optional[CurationSessionSummary] = Field(
        default=None,
        description="Resolved next or previous session summary",
    )
    queue_context: CurationQueueContext = Field(description="Updated queue context")


class CurationWorkspaceRequest(CurationWorkspaceBaseModel):
    """Request contract for hydrating a workspace session detail payload."""

    session_id: str = Field(description="Session identifier")
    candidate_id: Optional[str] = Field(
        default=None,
        description="Optional candidate identifier to focus during hydration",
    )
    include_action_log: bool = Field(default=True)
    include_submission_history: bool = Field(default=False)


class CurationWorkspaceResponse(CurationWorkspaceBaseModel):
    """Hydrated workspace response contract."""

    workspace: CurationWorkspace = Field(description="Hydrated workspace payload")


class CurationSessionCreateRequest(CurationWorkspaceBaseModel):
    """Request contract for manual review-session creation."""

    document_id: str = Field(description="Document identifier")
    adapter_key: str = Field(description="Adapter that will own the session")
    notes: Optional[str] = Field(default=None, description="Initial session notes")
    tags: list[str] = Field(
        default_factory=list,
        description="Optional generic labels to attach to the new session",
    )


class CurationSessionCreateResponse(CurationWorkspaceBaseModel):
    """Response contract for manual review-session creation."""

    created: bool = Field(description="Whether the request created a new session")
    session: CurationReviewSession = Field(description="Created review session payload")


class CurationDocumentBootstrapRequest(CurationWorkspaceBaseModel):
    """Request contract for replaying persisted prep output into a review session."""

    adapter_key: Optional[str] = Field(
        default=None,
        description="Optional adapter key to scope bootstrap selection",
    )
    flow_run_id: Optional[str] = Field(
        default=None,
        description="Optional flow-run identifier used to scope bootstrap selection",
    )
    origin_session_id: Optional[str] = Field(
        default=None,
        description="Optional upstream chat or flow session identifier used to scope bootstrap selection",
    )


class CurationDocumentBootstrapResponse(CurationWorkspaceBaseModel):
    """Response contract for document bootstrap mutations."""

    created: bool = Field(
        description="Whether the bootstrap created a new session instead of refreshing one"
    )
    session: CurationReviewSession = Field(description="Created or refreshed review session payload")


class CurationDocumentBootstrapAvailabilityResponse(CurationWorkspaceBaseModel):
    """Response contract for document bootstrap availability checks."""

    eligible: bool = Field(
        description="Whether a matching persisted curation prep result exists for bootstrap"
    )


class CurationSessionUpdateRequest(CurationWorkspaceBaseModel):
    """Request contract for patching session status, notes, or current candidate."""

    session_id: str = Field(description="Session identifier")
    expected_session_version: Optional[int] = Field(
        default=None,
        ge=1,
        description="Session version that must still own this mutation",
    )
    intent_owner: Optional[str] = Field(
        default=None,
        description="Client operation owner for a monotonic latest-intent mutation",
    )
    intent_generation: Optional[int] = Field(
        default=None,
        ge=1,
        description="Monotonic generation within the client operation owner",
    )
    status: Optional[CurationSessionStatus] = Field(
        default=None,
        description="New session status",
    )
    notes: Optional[str] = Field(default=None, description="Updated session notes")
    current_candidate_id: Optional[str] = Field(
        default=None,
        description="Candidate to mark as currently active for resume flows",
    )

    @model_validator(mode="after")
    def validate_latest_intent(self) -> "CurationSessionUpdateRequest":
        if (self.intent_owner is None) != (self.intent_generation is None):
            raise ValueError("intent_owner and intent_generation must be provided together")
        if self.intent_owner is not None and "current_candidate_id" not in self.model_fields_set:
            raise ValueError("latest-intent fields require current_candidate_id")
        if self.intent_owner is not None and self.expected_session_version is None:
            raise ValueError("latest-intent fields require expected_session_version")
        return self


class CurationSessionUpdateResponse(CurationWorkspaceBaseModel):
    """Response contract for session patch mutations."""

    session: CurationReviewSession = Field(description="Updated session payload")
    action_log_entry: Optional[CurationActionLogEntry] = Field(
        default=None,
        description="Action-log entry emitted by the patch mutation",
    )


class CurationDraftFieldChange(CurationWorkspaceBaseModel):
    """Patch payload for mutating one or more draft fields."""

    field_key: str = Field(description="Field identifier to mutate")
    confirm_unresolved: bool = Field(default=False, description="Explicit curator confirmation of a flagged plain value, including unchanged text")
    value: Optional[Any] = Field(default=None, description="New field value")
    revert_to_seed: bool = Field(
        default=False,
        description="Whether the field should be reset back to its AI-seeded value",
    )


class CurationCandidateDraftUpdateRequest(CurationWorkspaceBaseModel):
    """Request contract for autosave or explicit draft updates."""

    session_id: str = Field(description="Owning session identifier")
    candidate_id: str = Field(description="Candidate identifier")
    draft_id: str = Field(description="Draft identifier")
    expected_version: Optional[int] = Field(
        default=None,
        ge=1,
        description="Optimistic-concurrency draft version check",
    )
    field_changes: list[CurationDraftFieldChange] = Field(
        default_factory=list,
        description="Field-level changes to apply to the draft",
    )
    notes: Optional[str] = Field(
        default=None,
        description="Optional draft-level notes update",
    )
    autosave: bool = Field(
        default=True,
        description="Whether the update originated from autosave versus an explicit save action",
    )


class CurationCandidateDraftUpdateResponse(CurationWorkspaceBaseModel):
    """Response contract for draft updates."""

    candidate: CurationCandidate = Field(description="Updated candidate payload")
    draft: CurationDraft = Field(description="Updated draft payload")
    validation_snapshot: Optional[CurationValidationSnapshot] = Field(
        default=None,
        description="Validation snapshot when the update triggered revalidation",
    )
    action_log_entry: Optional[CurationActionLogEntry] = Field(
        default=None,
        description="Action-log entry emitted by the draft update",
    )


_FORBIDDEN_CV_PRESENTATION_DETAIL_KEYS = frozenset({"candidate_key", "internal_id"})


class CurationCVOptionPresentation(CurationWorkspaceBaseModel):
    """Generic provider-declared display hints for controlled-vocabulary options."""

    primary_label_field: str | None = None
    identifier_field: str | None = None
    description_field: str | None = None
    description_list_field: str | None = None
    search_fields: list[str] = Field(default_factory=list)
    subtitle_field: str | None = None
    subtitle_prefix: str | None = None

    @model_validator(mode="after")
    def _validate_detail_field_keys(self) -> "CurationCVOptionPresentation":
        def _clean_key(value: str | None, *, field_name: str) -> str | None:
            if value is None:
                return None
            stripped = value.strip()
            if not stripped:
                raise ValueError(f"CurationCVOptionPresentation.{field_name} must not be blank")
            if stripped in _FORBIDDEN_CV_PRESENTATION_DETAIL_KEYS:
                raise ValueError(
                    f"CurationCVOptionPresentation.{field_name} must not expose opaque key '{stripped}'"
                )
            return stripped

        self.primary_label_field = _clean_key(self.primary_label_field, field_name="primary_label_field")
        self.identifier_field = _clean_key(self.identifier_field, field_name="identifier_field")
        self.description_field = _clean_key(self.description_field, field_name="description_field")
        self.description_list_field = _clean_key(self.description_list_field, field_name="description_list_field")
        self.subtitle_field = _clean_key(self.subtitle_field, field_name="subtitle_field")
        if self.subtitle_prefix is not None:
            stripped_prefix = self.subtitle_prefix.strip()
            self.subtitle_prefix = stripped_prefix or None

        cleaned_search: list[str] = []
        seen_search: set[str] = set()
        for raw_key in self.search_fields:
            cleaned = _clean_key(raw_key, field_name="search_fields")
            assert cleaned is not None
            if cleaned not in seen_search:
                seen_search.add(cleaned)
                cleaned_search.append(cleaned)
        self.search_fields = cleaned_search
        return self


class CurationCVOption(CurationWorkspaceBaseModel):
    candidate_key: str
    label: str
    details: dict[str, Any]


class CurationCVOptionsResponse(CurationWorkspaceBaseModel):
    envelope_revision: int
    current_candidate_key: str | None = None
    scope_label: str | None = None
    option_presentation: CurationCVOptionPresentation | None = None
    options: list[CurationCVOption]


class CurationTypeaheadRouteOption(CurationWorkspaceBaseModel):
    """One selectable target route for a routed live typeahead binding."""

    value: str
    label: str


class CurationTypeaheadRequest(CurationWorkspaceBaseModel):
    """Request payload for live remote typeahead search in Review & Curate."""

    object_id: str = Field(min_length=1, description="Target review object identifier")
    field_path: str = Field(min_length=1, description="Resolvable value or identity leaf path")
    query: str = Field(default="", description="Curator search text")
    scope_choice: str | None = Field(default=None, description="Optional caller-selected scope mode")
    route_choice: str | None = Field(
        default=None,
        description="Optional caller-selected route for routed bindings",
    )
    include_current_status: bool = Field(
        default=False,
        description="When true, verify whether the currently persisted value is obsolete",
    )

    @field_validator("field_path")
    @classmethod
    def _validate_field_path(cls, value: str) -> str:
        return validate_field_path_syntax(value)

    @field_validator("query")
    @classmethod
    def _validate_query_length(cls, value: str) -> str:
        from src.lib.openai_agents.config import get_workspace_typeahead_max_query_chars

        max_chars = get_workspace_typeahead_max_query_chars()
        if len(value) > max_chars:
            raise ValueError(f"Typeahead query must be at most {max_chars} characters.")
        return value

    @field_validator("scope_choice", "route_choice")
    @classmethod
    def _validate_choice_length(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from src.lib.openai_agents.config import get_workspace_typeahead_max_scope_choice_chars

        max_chars = get_workspace_typeahead_max_scope_choice_chars()
        if len(value) > max_chars:
            raise ValueError(f"Typeahead choice must be at most {max_chars} characters.")
        return value


class CurationTypeaheadOption(CurationWorkspaceBaseModel):
    """One selectable live typeahead option carrying a stateless signed candidate_key."""

    candidate_key: str
    label: str
    identifier: str | None = None
    synonyms: list[str] = Field(default_factory=list)
    matched_synonym: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class CurationTypeaheadResponse(CurationWorkspaceBaseModel):
    """Response payload for live remote typeahead search."""

    status: Literal["ok", "no_match", "query_too_short", "unsupported"]
    envelope_revision: int
    min_query_chars: int
    debounce_ms: int = 300
    scope_label: str | None = None
    scope_toggle_label: str | None = None
    scope_toggle_active: bool = False
    scope_toggle_choice: str | None = None
    available_routes: list[CurationTypeaheadRouteOption] = Field(default_factory=list)
    active_route: str | None = None
    unsupported_reason: str | None = None
    current_status: Literal["valid", "obsolete", "unverified"] | None = None
    current_warning: str | None = None
    options: list[CurationTypeaheadOption] = Field(default_factory=list)


class CurationEnvelopeFieldPatchRequest(CurationWorkspaceBaseModel):
    """Request contract for curator field-path patches against an envelope object."""

    session_id: str = Field(description="Owning review session identifier")
    envelope_id: str = Field(description="Persisted domain envelope identifier")
    expected_revision: int = Field(
        ge=1,
        description="Optimistic-concurrency envelope revision check",
    )
    object_id: str = Field(description="Stable envelope object identifier to patch")
    field_path: str = Field(description="Object-local payload field path to patch")
    operation: CurationEnvelopeFieldPatchOperation = Field(
        default=CurationEnvelopeFieldPatchOperation.REPLACE,
        description="Patch operation to apply",
    )
    before: Optional[Any] = Field(
        default=None,
        description="Client-observed field value before the edit",
    )
    confirm_unresolved: bool = Field(default=False, description="Explicit curator confirmation of a flagged plain value, including unchanged text")
    value: Optional[Any] = Field(default=None, description="New field value")
    candidate_key: str | None = Field(default=None, min_length=1, description="Server-issued CV option key")
    selected_value_action: Optional[Literal["withdraw_override", "restore_selected"]] = None
    selection_reference: Optional[dict[str, Any]] = Field(
        default=None, description="Exact published selection reference for an explicit historical restore",
    )
    reason: Optional[str] = Field(
        default=None,
        description="Optional curator reason for the edit",
    )
    patch_id: Optional[str] = Field(
        default=None,
        description="Optional caller-owned idempotency and audit identifier",
    )

    @model_validator(mode="after")
    def _validate_picker(self):
        if self.candidate_key is not None and (
            self.operation != CurationEnvelopeFieldPatchOperation.REPLACE_IDENTITY
            or self.value is not None or self.before is not None or self.confirm_unresolved
            or self.selected_value_action is not None or self.selection_reference is not None
        ):
            raise ValueError("A picker selection requires replace_identity with only a candidate_key")
        return self

    @field_validator("field_path")
    @classmethod
    def _validate_field_path(cls, value: str) -> str:
        return validate_field_path_syntax(value)


class CurationEnvelopeFieldPatchResponse(CurationWorkspaceBaseModel):
    """Response contract for an accepted curator envelope field patch."""

    accepted: bool = Field(description="Whether the patch was accepted")
    envelope_id: str = Field(description="Patched domain envelope identifier")
    previous_revision: int = Field(description="Envelope revision before the patch")
    envelope_revision: int = Field(description="Envelope revision after the patch")
    object_id: str = Field(description="Patched envelope object identifier")
    object_type: Optional[str] = Field(
        default=None,
        description="Domain-pack object type for the patched object",
    )
    field_path: str = Field(description="Patched object-local field path")
    operation: CurationEnvelopeFieldPatchOperation = Field(
        description="Patch operation that was accepted",
    )
    before: Optional[Any] = Field(default=None, description="Field value before patch")
    value: Optional[Any] = Field(default=None, description="Field value after patch")
    projection_ref: DomainEnvelopeProjectionRef = Field(
        description="Current envelope/object projection after the patch",
    )
    candidates: list[CurationCandidate] = Field(
        description="Updated visible candidate projections for the entire patched envelope",
    )
    session: Optional[CurationReviewSession] = Field(
        default=None,
        description="Updated review session when a workspace projection exists",
    )
    action_log_entry: Optional[CurationActionLogEntry] = Field(
        default=None,
        description="Workspace action-log entry emitted by the accepted patch",
    )
    history_event_ids: list[str] = Field(
        default_factory=list,
        description="Envelope history events appended by the accepted patch",
    )


class CurationValidationFindingWaiveRequest(CurationWorkspaceBaseModel):
    """Request contract for waiving one concrete envelope validation finding."""

    session_id: str = Field(description="Owning curation session identifier")
    envelope_id: str = Field(description="Domain envelope identifier")
    expected_revision: int = Field(
        ge=1,
        description="Envelope revision reviewed before applying the waiver",
    )
    finding_id: str = Field(description="Stable validation finding identifier to waive")
    comment: Optional[str] = Field(
        default=None,
        description="Optional curator audit comment for the waiver action",
    )

    @field_validator("envelope_id", "finding_id")
    @classmethod
    def _validate_non_empty_strings(cls, value: str, info) -> str:
        if not value.strip():
            raise ValueError(f"{info.field_name} must not be empty")
        if value != value.strip():
            raise ValueError(f"{info.field_name} must not include surrounding whitespace")
        return value

    @field_validator("comment")
    @classmethod
    def _normalize_comment(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class CurationValidationFindingWaiveResponse(CurationWorkspaceBaseModel):
    """Response contract for a curator validation-finding waiver action."""

    envelope_id: str = Field(description="Domain envelope identifier")
    previous_revision: int = Field(ge=1, description="Envelope revision before the waiver")
    envelope_revision: int = Field(ge=1, description="Envelope revision after the waiver")
    finding_id: str = Field(description="Validation finding that was waived")
    previous_status: str = Field(description="Finding status before the waiver")
    new_status: str = Field(description="Finding status after the waiver")
    action_log_entry: CurationActionLogEntry = Field(
        description="Action-log entry emitted by the waiver mutation",
    )
    session: CurationReviewSession = Field(description="Updated session payload")


class CurationCandidateDecisionRequest(CurationWorkspaceBaseModel):
    """Request contract for candidate accept, reject, or reset actions."""

    session_id: str = Field(description="Owning session identifier")
    candidate_id: str = Field(description="Candidate identifier")
    action: CurationCandidateAction = Field(description="Decision action to perform")
    reason: Optional[str] = Field(
        default=None,
        description="Optional curator reason, especially for reject or reset flows",
    )
    advance_queue: bool = Field(
        default=True,
        description="Whether the response should include next-candidate navigation hints",
    )


class CurationCandidateDecisionResponse(CurationWorkspaceBaseModel):
    """Response contract for candidate decision mutations."""

    entity_tag: CurationEntityTag | None
    candidate: CurationCandidate = Field(description="Updated candidate payload")
    session: CurationReviewSession = Field(description="Updated session payload")
    next_candidate_id: Optional[str] = Field(
        default=None,
        description="Next candidate to focus after the decision when queue advance was requested",
    )
    action_log_entry: CurationActionLogEntry = Field(
        description="Action-log entry emitted by the decision",
    )


class CurationBulkAcceptRequest(CurationWorkspaceBaseModel):
    """Candidate IDs and the modification timestamps visible to the curator."""

    expected_updated_at: dict[UUID, datetime] = Field(min_length=1)


class CurationBulkAcceptResponse(CurationWorkspaceBaseModel):
    session: CurationReviewSession
    candidates: list[CurationCandidate]
    entity_tags: list[CurationEntityTag]
    action_log: list[CurationActionLogEntry]


class CurationCandidateDeleteResponse(CurationWorkspaceBaseModel):
    """Response contract for candidate deletion mutations."""

    deleted_candidate_id: str = Field(description="Deleted candidate identifier")
    session: CurationReviewSession = Field(description="Updated session payload")
    action_log_entry: CurationActionLogEntry = Field(
        description="Action-log entry emitted by the delete mutation",
    )


class CurationManualCandidateCreateRequest(CurationWorkspaceBaseModel):
    """Request contract for creating manual candidates inside a session."""

    session_id: str = Field(description="Owning session identifier")
    agent_revision_id: UUID | None = Field(
        default=None,
        description="Exact source revision already retained by this session; required when several are available",
    )
    adapter_key: str = Field(description="Adapter that will own the manual candidate")
    source: CurationCandidateSource = Field(
        default=CurationCandidateSource.MANUAL,
        description="Candidate source, defaulting to manual",
    )
    display_label: Optional[str] = Field(
        default=None,
        description="Primary queue label for the new candidate",
    )
    draft: CurationDraft = Field(description="Initial draft payload for the new candidate")
    evidence_anchors: list[CurationEvidenceRecord] = Field(
        default_factory=list,
        description="Optional evidence records linked at creation time",
    )


class CurationManualCandidateCreateResponse(CurationWorkspaceBaseModel):
    """Response contract for manual candidate creation."""

    candidate: CurationCandidate = Field(description="Created candidate payload")
    session: CurationReviewSession = Field(description="Updated session payload")
    action_log_entry: CurationActionLogEntry = Field(
        description="Action-log entry emitted by the create mutation",
    )


class CurationEvidenceResolveRequest(CurationWorkspaceBaseModel):
    """Request contract for on-demand evidence resolution."""

    session_id: str = Field(description="Owning session identifier")
    candidate_id: str = Field(description="Candidate identifier")
    field_key: Optional[str] = Field(
        default=None,
        description="Field key whose evidence should be resolved",
    )
    anchor: EvidenceAnchor = Field(
        description="Anchor payload to resolve or enrich against workspace context",
    )
    file_id: str = Field(
        description=(
            "The paper file to resolve the evidence in (pdf_document_files id); "
            "only that file's text is searched"
        ),
    )
    replace_existing: bool = Field(
        default=False,
        description="Whether matching existing evidence should be replaced",
    )


class CurationEvidenceResolveResponse(CurationWorkspaceBaseModel):
    """Response contract for on-demand evidence resolution."""

    evidence_record: CurationEvidenceRecord = Field(description="Resolved evidence record")
    candidate: CurationCandidate = Field(description="Updated candidate payload")


class CurationManualEvidenceCreateRequest(CurationWorkspaceBaseModel):
    """Request contract for curator-created manual evidence links."""

    session_id: str = Field(description="Owning session identifier")
    candidate_id: str = Field(description="Candidate identifier")
    field_keys: list[str] = Field(
        default_factory=list,
        description="Field identifiers linked to the manual evidence",
    )
    field_group_keys: list[str] = Field(
        default_factory=list,
        description="Field-group identifiers linked to the manual evidence",
    )
    anchor: EvidenceAnchor = Field(description="Manual evidence anchor payload")
    file_id: str = Field(
        description="The paper file this evidence quotes (pdf_document_files id)",
    )
    is_primary: bool = Field(default=False)


class CurationManualEvidenceCreateResponse(CurationWorkspaceBaseModel):
    """Response contract for manual evidence creation."""

    evidence_record: CurationEvidenceRecord = Field(description="Created evidence record")
    candidate: CurationCandidate = Field(description="Updated candidate payload")
    action_log_entry: CurationActionLogEntry = Field(
        description="Action-log entry emitted by the manual evidence mutation",
    )


class CurationEvidenceRecomputeRequest(CurationWorkspaceBaseModel):
    """Request contract for bulk evidence re-resolution."""

    session_id: str = Field(description="Owning session identifier")
    candidate_ids: list[str] = Field(
        default_factory=list,
        description="Optional candidate subset to recompute; empty means all candidates in the session",
    )
    force: bool = Field(
        default=False,
        description="Whether to recompute even when evidence is not currently marked stale",
    )


class CurationEvidenceNotRecomputed(CurationWorkspaceBaseModel):
    """One evidence anchor that recompute left unchanged, and why."""

    anchor_id: str = Field(description="Evidence anchor identifier")
    code: Literal["saved_before_files_were_recorded"] = Field(
        description=(
            "Why it was left unchanged: saved_before_files_were_recorded means the "
            "anchor has no file, so there is no file to search"
        ),
    )


class CurationEvidenceRecomputeResponse(CurationWorkspaceBaseModel):
    """Response contract for bulk evidence re-resolution."""

    session: CurationReviewSession = Field(description="Updated session payload")
    updated_evidence_records: list[CurationEvidenceRecord] = Field(default_factory=list)
    not_recomputed: list[CurationEvidenceNotRecomputed] = Field(
        default_factory=list,
        description="Evidence anchors left unchanged, each with a code",
    )
    action_log_entry: CurationActionLogEntry = Field(
        description="Action-log entry emitted by the recompute mutation",
    )


class CurationCandidateValidationRequest(CurationWorkspaceBaseModel):
    """Request contract for candidate-level validation."""

    session_id: str = Field(description="Owning session identifier")
    candidate_id: str = Field(description="Candidate identifier")
    field_keys: list[str] = Field(
        default_factory=list,
        description="Optional field subset to validate; empty means validate the whole candidate",
    )
    force: bool = Field(default=False, description="Whether to bypass snapshot freshness checks")


class CurationCandidateValidationResponse(CurationWorkspaceBaseModel):
    """Response contract for candidate-level validation."""

    candidate: CurationCandidate = Field(description="Updated candidate payload")
    validation_snapshot: CurationValidationSnapshot = Field(
        description="Completed validation snapshot",
    )


class CurationSessionValidationRequest(CurationWorkspaceBaseModel):
    """Request contract for validate-all session operations."""

    session_id: str = Field(description="Session identifier")
    candidate_ids: list[str] = Field(
        default_factory=list,
        description="Optional candidate subset to validate; empty means validate the whole session",
    )
    force: bool = Field(default=False, description="Whether to bypass snapshot freshness checks")


class CurationSessionValidationResponse(CurationWorkspaceBaseModel):
    """Response contract for validate-all session operations."""

    session: CurationReviewSession = Field(description="Updated session payload")
    session_validation: CurationValidationSnapshot = Field(
        description="Aggregated session-level validation snapshot",
    )
    candidate_validations: list[CurationValidationSnapshot] = Field(default_factory=list)


class CurationSubmissionPreviewRequest(CurationWorkspaceBaseModel):
    """Request contract for submission preview and export payload generation."""

    session_id: str = Field(description="Session identifier")
    mode: SubmissionMode = Field(description="Preview or export mode")
    target_key: Optional[SubmissionTargetKey] = Field(
        default=None,
        description=(
            "Optional adapter-owned key naming the downstream preview or export "
            "target; when omitted the backend resolves the adapter default"
        ),
    )
    candidate_ids: list[str] = Field(
        default_factory=list,
        description="Optional candidate subset; empty means include all eligible candidates",
    )
    include_payload: bool = Field(
        default=True,
        description="Whether to include the generated payload in the response",
    )
    expected_envelope_revisions: dict[str, int] = Field(
        default_factory=dict,
        description="Optional optimistic revision checks keyed by domain envelope identifier",
    )


class SubmissionConfirmationField(CurationWorkspaceBaseModel):
    label: str
    value: str
    appearance: Literal["text", "identifier", "warning", "success"] = "text"


class SubmissionConfirmationGroup(CurationWorkspaceBaseModel):
    heading: str | None = None
    fields: list[SubmissionConfirmationField] = Field(min_length=1)


class SubmissionConfirmationSummary(CurationWorkspaceBaseModel):
    """Display-only fields supplied by the adapter after direct-submit preflight."""

    groups: list[SubmissionConfirmationGroup] = Field(min_length=1)
    ready_context: str | None = Field(default=None, description="Context shown alongside ready status")


class CurationSubmissionPreviewResponse(CurationWorkspaceBaseModel):
    """Response contract for submission preview and export payload generation."""

    submission: CurationSubmissionRecord = Field(
        description="Preview or export submission record",
    )
    confirmation_summary: SubmissionConfirmationSummary | None = None
    preview_proof: str | None = Field(
        default=None, description="Opaque receipt for a ready direct confirmation preview",
    )
    session_validation: Optional[CurationValidationSnapshot] = Field(
        default=None,
        description="Validation snapshot evaluated before preview generation",
    )


class CurationSubmissionExecuteRequest(CurationWorkspaceBaseModel):
    """Request contract for executing a direct submission."""

    session_id: str = Field(description="Session identifier")
    idempotency_key: str = Field(
        min_length=1,
        description="Stable unique identity that must be reused when this request is retried",
    )
    preview_proof: str | None = Field(
        default=None,
        description=(
            "Required for a first send with adapter confirmation. Return the preview "
            "proof with its submission_id as idempotency_key."
        ),
    )
    target_key: SubmissionTargetKey = Field(
        description="Adapter-owned key naming the downstream submission target"
    )
    candidate_ids: list[str] = Field(
        default_factory=list,
        description="Optional candidate subset; empty means submit all eligible candidates",
    )
    mode: SubmissionMode = Field(
        default=SubmissionMode.DIRECT_SUBMIT,
        description="Submission mode, defaulting to direct submission",
    )
    expected_envelope_revisions: dict[str, int] = Field(
        default_factory=dict,
        description="Optional optimistic revision checks keyed by domain envelope identifier",
    )


class CurationSubmissionExecuteResponse(CurationWorkspaceBaseModel):
    """Response contract for direct submission execution."""

    submission: CurationSubmissionRecord = Field(description="Completed submission record")
    session: CurationReviewSession = Field(description="Updated session payload")
    action_log_entry: CurationActionLogEntry = Field(
        description="Action-log entry emitted by the submit mutation",
    )


class CurationSubmissionRetryRequest(CurationWorkspaceBaseModel):
    """Request contract for retrying a prior submission attempt."""

    submission_id: str = Field(description="Submission identifier")
    reason: Optional[str] = Field(
        default=None,
        description="Optional human-readable retry note",
    )
    expected_envelope_revisions: dict[str, int] = Field(
        default_factory=dict,
        description="Optional optimistic revision checks keyed by domain envelope identifier",
    )


class CurationSubmissionRetryResponse(CurationWorkspaceBaseModel):
    """Response contract for submission retry mutations."""

    submission: CurationSubmissionRecord = Field(description="Retried submission record")
    action_log_entry: CurationActionLogEntry = Field(
        description="Action-log entry emitted by the retry mutation",
    )


class CurationSubmissionHistoryResponse(CurationWorkspaceBaseModel):
    """Response contract for fetching a single submission history record."""

    submission: CurationSubmissionRecord = Field(description="Submission history payload")


class CurationBenchmarkSnapshotCreateRequest(CurationWorkspaceBaseModel):
    """Optimistic request for one immutable current-revision snapshot."""

    expected_revision: int = Field(ge=1)


class CurationBenchmarkSchemaReference(CurationWorkspaceBaseModel):
    """Stable schema identity retained with an exported envelope."""

    schema_id: str
    schema_version: Optional[str]


class CurationBenchmarkSnapshotProvenance(CurationWorkspaceBaseModel):
    """Document and flow provenance for a persisted envelope revision."""

    document_id: str
    flow_run_id: Optional[str]


class CurationBenchmarkSnapshotBundleV1(CurationWorkspaceBaseModel):
    """Exact immutable benchmark handoff bundle for a persisted envelope revision."""

    schema_version: Literal["curation-benchmark-snapshot/v1"]
    snapshot_id: str
    session_id: str
    envelope_id: str
    envelope_revision: int = Field(ge=1)
    envelope_status: DomainEnvelopeStatus
    curation_state: Literal["ai_untouched", "curator_modified"]
    schema_references: list[CurationBenchmarkSchemaReference]
    provenance: CurationBenchmarkSnapshotProvenance
    exported_at: datetime
    envelope_digest: str
    envelope: dict[str, Any]


class CurationBenchmarkSnapshotCreateResponse(CurationWorkspaceBaseModel):
    """Locator and immutable identity returned after snapshot creation."""

    snapshot_id: str
    schema_version: Literal["curation-benchmark-snapshot/v1"]
    envelope_revision: int = Field(ge=1)
    envelope_digest: str
    download_path: str


class CurationBenchmarkDestination(CurationWorkspaceBaseModel):
    """Non-secret configured benchmark handoff destination."""

    destination_id: str
    label: str


class CurationBenchmarkDestinationListResponse(CurationWorkspaceBaseModel):
    """Configured destinations safe to display to authenticated curators."""

    destinations: list[CurationBenchmarkDestination]


class CurationBenchmarkHandoffRequest(CurationWorkspaceBaseModel):
    """Configured server-side destination selected by stable identifier only."""

    destination_id: str = Field(min_length=1)


class CurationBenchmarkHandoffResponse(CurationWorkspaceBaseModel):
    """Durable snapshot handoff receipt without private destination details."""

    handoff_id: str
    snapshot_id: str
    destination_id: str
    status: Literal["succeeded", "failed", "unknown"]
    receipt_id: Optional[str] = None
    redirect_path: Optional[str] = Field(
        default=None,
        description="Backend-approved absolute destination URL, present only after successful handoff",
    )


class CurationBenchmarkErrorDetail(CurationWorkspaceBaseModel):
    """Stable, sanitized benchmark snapshot API error."""

    error: str
    message: str


class CurationBenchmarkErrorResponse(CurationWorkspaceBaseModel):
    """FastAPI error envelope for benchmark snapshot operations."""

    detail: CurationBenchmarkErrorDetail


class CurationExtractionPersistenceRequest(CurationWorkspaceBaseModel):
    """Request contract for persisting structured extraction envelopes."""

    document_id: str = Field(description="Document identifier")
    execution_receipt: AgentExecutionReceipt | None = None
    agent_key: str = Field(description="Agent or pipeline key that produced the envelope")
    source_kind: CurationExtractionSourceKind = Field(
        description="Execution surface that produced the envelope",
    )
    adapter_key: str = Field(
        description=(
            "Adapter key associated with the envelope. "
            "Curation prep persistence requires exactly one adapter key."
        ),
    )
    origin_session_id: Optional[str] = Field(
        default=None,
        description="Originating chat or flow session identifier",
    )
    trace_id: Optional[str] = Field(
        default=None,
        description="Trace identifier linking persistence back to observability data",
    )
    flow_run_id: Optional[str] = Field(
        default=None,
        description="Flow-run identifier when the envelope came from a flow",
    )
    user_id: Optional[str] = Field(
        default=None,
        description="User identifier associated with the extraction run",
    )
    candidate_count: int = Field(default=0, ge=0)
    conversation_summary: Optional[str] = Field(
        default=None,
        description="Condensed upstream conversation summary",
    )
    payload_json: dict[str, Any] | list[Any] = Field(
        description="Structured extraction envelope payload",
    )
    idempotency_key: Optional[str] = Field(
        default=None,
        description="Optional duplicate-prevention key for idempotent persistence",
    )
    payload_hash: Optional[str] = Field(
        default=None,
        description="Optional canonical payload hash for idempotent persistence",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Storage or transport metadata for persistence",
    )
    history_invocation_ids: Optional[list[str]] = Field(
        default=None,
        description=(
            "The producing agent invocations (the extraction agent and its fan-out writers), "
            "when known; their reads are the result's files read. Otherwise the files read "
            "are those of the whole run (trace)"
        ),
    )
    files_read_unrecorded: bool = Field(
        default=False,
        description=(
            "The producing invocations cannot be known with certainty: files read stays "
            "NULL (not recorded) rather than a partial list"
        ),
    )
    input_files_read: Optional[list[Optional[list[ExtractionFileRead]]]] = Field(
        default=None,
        description=(
            "For a result derived from saved results (Prepare for Curation): each input's "
            "stored files read. The result's files read are their union, or NULL if any "
            "input has none recorded; no history lookup is made"
        ),
    )
    pending_supplements_at_extraction: Optional[list[PendingSupplementRef]] = Field(
        default=None,
        description=(
            "Optional snapshot of supplements that were still pending when the producing run "
            "established its reading scope. None falls back to active scope context or DB lookup; "
            "an empty list explicitly records that no supplements were pending."
        ),
    )

    @model_validator(mode="after")
    def validate_curation_prep_adapter_key(self) -> "CurationExtractionPersistenceRequest":
        """Require prep persistence payloads to retain a single adapter owner."""

        if self.execution_receipt is not None and (
            not self.agent_key.startswith("ca_") or self.execution_receipt.agent_key != self.agent_key
        ):
            raise ValueError("Extraction receipt must identify the producing custom agent")
        if self.agent_key == "curation_prep" and not str(self.adapter_key or "").strip():
            raise ValueError("Curation prep persistence requires exactly one adapter key.")

        return self


class CurationExtractionPersistenceResponse(CurationWorkspaceBaseModel):
    """Response contract for persisted extraction envelopes."""

    extraction_result: CurationExtractionResultRecord = Field(
        description="Persisted extraction result record",
    )


__all__ = [
    "CurationActionLogEntry",
    "CurationActionType",
    "CurationActorRef",
    "CurationActorType",
    "CurationAdapterRef",
    "CurationBenchmarkErrorResponse",
    "CurationBenchmarkHandoffRequest",
    "CurationBenchmarkHandoffResponse",
    "CurationBenchmarkSchemaReference",
    "CurationBenchmarkSnapshotBundleV1",
    "CurationBenchmarkSnapshotCreateRequest",
    "CurationBenchmarkSnapshotCreateResponse",
    "CurationBenchmarkSnapshotProvenance",
    "CurationCandidate",
    "CurationCandidateAction",
    "CurationCandidateDeleteResponse",
    "CurationBulkAcceptRequest",
    "CurationBulkAcceptResponse",
    "CurationCandidateDecisionRequest",
    "CurationCandidateDecisionResponse",
    "CurationCandidateDraftUpdateRequest",
    "CurationCandidateDraftUpdateResponse",
    "CurationCandidateSource",
    "CurationCandidateStatus",
    "CurationCandidateSubmissionReadiness",
    "CurationCandidateValidationRequest",
    "CurationCandidateValidationResponse",
    "CurationDateRange",
    "CurationDocumentBootstrapRequest",
    "CurationDocumentBootstrapAvailabilityResponse",
    "CurationDocumentBootstrapResponse",
    "CurationDocumentRef",
    "CurationSessionDocumentRef",
    "CurationDraft",
    "CurationDraftField",
    "CurationDraftFieldChange",
    "CurationEntityTag",
    "CurationEntityTagDbValidationStatus",
    "CurationEntityTagEvidence",
    "CurationEntityTagSource",
    "CurationEntityTypeCode",
    "CurationCVOption",
    "CurationCVOptionPresentation",
    "CurationCVOptionsResponse",
    "CurationEnvelopeFieldPatchOperation",
    "CurationEnvelopeFieldPatchRequest",
    "CurationEnvelopeFieldPatchResponse",
    "CurationEvidenceQualityCounts",
    "CurationEvidenceRecord",
    "CurationEvidenceRecomputeRequest",
    "CurationEvidenceRecomputeResponse",
    "CurationEvidenceResolveRequest",
    "CurationEvidenceResolveResponse",
    "CurationEvidenceSource",
    "CurationEvidenceSummary",
    "CurationExtractionPersistenceRequest",
    "CurationExtractionPersistenceResponse",
    "CurationExtractionResultRecord",
    "CurationExtractionSourceKind",
    "CurationFlowRunListRequest",
    "CurationFlowRunListResponse",
    "CurationFlowRunSessionsRequest",
    "CurationFlowRunSessionsResponse",
    "CurationFlowRunSummary",
    "CurationManualCandidateCreateRequest",
    "CurationManualCandidateCreateResponse",
    "CurationManualEvidenceCreateRequest",
    "CurationManualEvidenceCreateResponse",
    "CurationNextSessionRequest",
    "CurationNextSessionResponse",
    "CurationPageInfo",
    "CurationQueueContext",
    "CurationQueueNavigationDirection",
    "CurationReviewSession",
    "CurationSavedView",
    "CurationSavedViewCreateRequest",
    "CurationSavedViewCreateResponse",
    "CurationSavedViewDeleteResponse",
    "CurationSavedViewListResponse",
    "CurationSessionCreateRequest",
    "CurationSessionCreateResponse",
    "CurationSessionFilters",
    "CurationSessionListRequest",
    "CurationSessionListResponse",
    "CurationSessionProgress",
    "CurationSessionSortField",
    "CurationSessionStats",
    "CurationSessionStatsRequest",
    "CurationSessionStatsResponse",
    "CurationSessionStatus",
    "CurationSessionSummary",
    "CurationSessionUpdateRequest",
    "CurationSessionUpdateResponse",
    "CurationSortDirection",
    "CurationSubmissionExecuteRequest",
    "CurationSubmissionExecuteResponse",
    "CurationSubmissionHistoryResponse",
    "CurationSubmissionPreviewRequest",
    "CurationSubmissionPreviewResponse",
    "SubmissionConfirmationField",
    "SubmissionConfirmationGroup",
    "SubmissionConfirmationSummary",
    "CurationSubmissionRecord",
    "CurationSubmissionRetryRequest",
    "CurationSubmissionRetryResponse",
    "CurationSubmissionAttemptState",
    "CurationSubmissionStatus",
    "CurationValidationCounts",
    "CurationValidationScope",
    "CurationValidationFindingWaiveRequest",
    "CurationValidationFindingWaiveResponse",
    "CurationValidationSnapshot",
    "CurationValidationSnapshotState",
    "CurationValidationSummary",
    "CurationWorkspace",
    "CurationWorkspaceRequest",
    "CurationWorkspaceResponse",
    "DomainEnvelopeEvidenceAnchorProjection",
    "DomainEnvelopeProjectionRef",
    "DomainEnvelopeReviewCuratorOverride",
    "DomainEnvelopeReviewFieldResolution",
    "DomainEnvelopeReviewResolvedValue",
    "DomainEnvelopeReviewRow",
    "DomainEnvelopeReviewRowSummaryField",
    "DomainEnvelopeReviewRowsResponse",
    "DomainEnvelopeValidationFindingProjection",
    "DomainEnvelopeValidationStatus",
    "DomainEnvelopeValidationSummaryProjection",
    "EvidenceAnchor",
    "EvidenceAnchorKind",
    "EvidenceLocatorQuality",
    "EvidenceSupportsDecision",
    "FieldValidationResult",
    "FieldValidationStatus",
    "SubmissionDomainAdapter",
    "SubmissionMode",
    "SubmissionPayloadContract",
    "SubmissionTargetKey",
    "ValidationCandidateMatch",
]
