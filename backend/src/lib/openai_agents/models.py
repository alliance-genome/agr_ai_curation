"""
Shared Pydantic models for OpenAI Agents structured outputs.
"""

from datetime import datetime
from typing import Any, List, Literal, Mapping, Optional
from pydantic import BaseModel, ConfigDict, Field, StrictStr, model_validator

from src.schemas.evidence_workspace import evidence_record_page, evidence_record_section
from src.schemas.curation_prep import CurationPrepAgentOutput  # noqa: F401 - re-exported here for runtime schema discovery.
from src.schemas.models.domain_envelope_extraction import DomainEnvelopeExtractionResult


# ============================================================================
# File Output Models
# ============================================================================

class FileInfo(BaseModel):
    """Information about a generated file output.

    This model is returned by file output tools (CSV, TSV, JSON formatters)
    and contains metadata needed for the frontend to render download links.

    Attributes:
        file_id: UUID for tracking and API endpoints
        filename: Full filename with extension (e.g., "genes_20250107T123456Z.csv")
        format: File format identifier ("csv", "tsv", "json")
        size_bytes: File size in bytes
        hash_sha256: SHA-256 hash for integrity verification
        mime_type: MIME type for download headers
        download_url: API endpoint for downloading the file
        created_at: Generation timestamp (UTC)
        trace_id: Langfuse trace ID for correlation
        session_id: Chat session ID
        curator_id: User who requested the file
    """
    file_id: str = Field(..., description="UUID for tracking and API endpoints")
    filename: str = Field(..., description="Full filename with extension")
    format: str = Field(..., description="File format: csv, tsv, or json")
    size_bytes: int = Field(..., description="File size in bytes")
    hash_sha256: str = Field(..., description="SHA-256 hash for integrity")
    mime_type: str = Field(..., description="MIME type for download")
    download_url: str = Field(..., description="API endpoint for download")
    created_at: datetime = Field(..., description="Generation timestamp (UTC)")
    trace_id: Optional[str] = Field(None, description="Langfuse trace ID")
    session_id: Optional[str] = Field(None, description="Chat session ID")
    curator_id: Optional[str] = Field(None, description="User who requested the file")
    flow_id: Optional[str] = Field(None, description="Owning flow ID for branched output")
    flow_run_id: Optional[str] = Field(None, description="Owning flow-run ID")
    formatter_node_id: Optional[str] = Field(None, description="Formatter graph node ID")
    source_node_id: Optional[str] = Field(
        None,
        description="First bound extraction graph node ID (single-source compatibility)",
    )
    source_node_ids: List[str] = Field(
        default_factory=list,
        description="Ordered extraction graph node IDs bound to this formatter",
    )
    formatter_label: Optional[str] = Field(None, description="Human-readable formatter label")
    source_label: Optional[str] = Field(
        None,
        description="First human-readable extraction label (single-source compatibility)",
    )
    source_labels: List[str] = Field(
        default_factory=list,
        description="Ordered human-readable labels for bound extraction sources",
    )
    source_extraction_result_ids: List[str] = Field(
        default_factory=list,
        description="Persisted extraction-result identities used by this output",
    )
    source_keys: List[str] = Field(
        default_factory=list,
        description="Canonical artifact source keys used by this output",
    )
    source_envelope_ids: List[str] = Field(
        default_factory=list,
        description="Canonical domain-envelope identities used by this output",
    )
    document_id: Optional[str] = Field(None, description="Source document ID")


_FILE_READY_EVENT_DETAIL_FIELDS = (
    "file_id",
    "filename",
    "format",
    "size_bytes",
    "mime_type",
    "download_url",
    "created_at",
    "flow_id",
    "flow_run_id",
    "formatter_node_id",
    "source_node_id",
    "source_node_ids",
    "formatter_label",
    "source_label",
    "source_labels",
    "source_extraction_result_ids",
    "source_keys",
    "source_envelope_ids",
    "document_id",
    # Records the review set aside in this file's sources (ALL-1561):
    # Counts and the included record keys, or None when there are none.
    "set_aside",
)


def missing_file_download_fields(file_info: Any) -> list[str]:
    """Identify incomplete download metadata in a formatter save receipt."""
    return [
        key for key in ("file_id", "filename", "download_url")
        if not isinstance(file_info, dict) or not isinstance(file_info.get(key), str)
        or not file_info[key].strip()
    ]


def file_ready_event_details(file_info: Mapping[str, Any]) -> dict[str, Any]:
    """Project safe FileInfo fields into the shared FILE_READY contract."""

    return {field: file_info.get(field) for field in _FILE_READY_EVENT_DETAIL_FIELDS}


class Citation(BaseModel):
    chunk_id: Optional[str] = None
    section_title: Optional[str] = None
    page_number: Optional[int] = None
    source: Optional[str] = None  # tool or agent that produced the citation


class Answer(BaseModel):
    answer: str
    citations: List[Citation] = []
    sources: List[str] = []  # tools or agents involved in the answer


# ============================================================================
# Generic PDF Extraction Structured Output Models
# ============================================================================

class PdfEvidenceSourceFragment(BaseModel):
    """Exact source fragment selected by record_evidence span IDs."""

    span_id: Optional[str] = Field(None, description="Backend-generated evidence span ID")
    chunk_id: Optional[str] = Field(None, description="Source chunk identifier")
    document_id: Optional[str] = Field(None, description="Source document identifier")
    file_id: Optional[str] = Field(None, description="Paper file this quote comes from, as returned by record_evidence. Copy it; do not write your own")
    file_name: Optional[str] = Field(None, description="Name of the paper file this quote comes from, as returned by record_evidence")
    text: Optional[str] = Field(None, description="Exact source text for this fragment")
    char_start: Optional[int] = Field(None, ge=0, description="0-based start offset in the chunk")
    char_end: Optional[int] = Field(None, ge=0, description="0-based exclusive end offset in the chunk")
    text_hash: Optional[str] = Field(None, description="Source-text hash encoded in the span ID")
    page: Optional[int] = Field(None, ge=1, description="1-based page number containing the fragment")
    section: Optional[str] = Field(None, description="Document section containing the fragment")
    subsection: Optional[str] = Field(None, description="Subsection containing the fragment")
    figure_reference: Optional[str] = Field(None, description="Figure or table locator, if available")
    span_index: Optional[int] = Field(None, ge=0, description="Span index within the source chunk")
    span_type: Optional[str] = Field(None, description="Span segmentation type")
    spanizer_version: Optional[str] = Field(None, description="Spanizer version that generated the span")
    anchor: Optional[dict[str, Any]] = Field(None, description="Optional source anchor payload")
    bbox: Optional[dict[str, Any]] = Field(None, description="Optional bounding box payload")
    bounding_boxes: Optional[list[dict[str, Any]]] = Field(None, description="Optional bounding boxes")


class PdfEvidenceRecord(BaseModel):
    """Verified evidence record for generic document extraction."""

    evidence_record_id: Optional[str] = Field(
        None,
        description="Stable ID returned by record_evidence for this verified quote"
    )
    entity: str = Field(
        ...,
        description="Display label for the extracted claim or entity this quote supports"
    )
    verified_quote: str = Field(
        ...,
        description="Quote verified by record_evidence"
    )
    page: Optional[int] = Field(
        ...,
        ge=1,
        description=(
            "1-based page containing the quote, as returned by record_evidence; empty when "
            "the file has no page numbers (for example a converted spreadsheet)"
        ),
    )
    section: Optional[str] = Field(
        ...,
        description=(
            "Top-level document section containing the quote, as returned by record_evidence"
            "; empty when the file has no heading before the quote"
        ),
    )
    chunk_id: str = Field(
        ...,
        description="Primary source chunk identifier used for the evidence record"
    )
    chunk_ids: Optional[List[str]] = Field(
        None,
        description="All source chunk identifiers for conjoined multi-span evidence"
    )
    document_id: Optional[str] = Field(
        None,
        description="Source document identifier for the evidence record"
    )
    file_id: Optional[str] = Field(None, description="Paper file this quote comes from, as returned by record_evidence. Copy it; do not write your own")
    file_name: Optional[str] = Field(None, description="Name of the paper file this quote comes from, as returned by record_evidence")
    source_span_ids: Optional[List[str]] = Field(
        None,
        description="Backend-generated span IDs selected by record_evidence"
    )
    source_fragments: Optional[List[PdfEvidenceSourceFragment]] = Field(
        None,
        description="Exact source fragments selected by record_evidence span IDs"
    )
    subsection: Optional[str] = Field(
        None,
        description="Subsection heading containing the quote, if available"
    )
    figure_reference: Optional[str] = Field(
        None,
        description="Figure or table reference associated with the quote, if available"
    )

    @model_validator(mode="after")
    def _page_unless_file_has_none(self) -> "PdfEvidenceRecord":
        located = {"page": self.page, "section": self.section, "file_id": self.file_id}
        if not evidence_record_page(located)[0]:
            raise ValueError("page is required unless the evidence names a file (file_id)")
        if not evidence_record_section(located)[0]:
            raise ValueError("section is required unless the evidence names a file (file_id)")
        return self


class PdfMentionCandidate(BaseModel):
    """Raw mention harvested from the document before retention/exclusion."""

    model_config = ConfigDict(extra="forbid")

    mention: str = Field(
        ...,
        description="Mention text exactly as written in the paper"
    )
    entity_type: Optional[str] = Field(
        None,
        description="Best-effort entity or claim type such as strain, method, finding, or reagent"
    )
    evidence_record_ids: List[StrictStr] = Field(
        default_factory=list,
        description="Stable IDs of verified evidence records supporting why this mention was considered"
    )


class PdfExtractionItem(BaseModel):
    """Retained generic extraction item for document-grounded answers."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(
        ...,
        description="Canonical display label for the retained item or claim"
    )
    entity_type: Optional[str] = Field(
        None,
        description="Generic type such as strain, method, construct, result, or conclusion"
    )
    normalized_id: Optional[str] = Field(
        None,
        description="Stable identifier only when explicitly supported by the document or downstream tooling"
    )
    source_mentions: List[str] = Field(
        default_factory=list,
        description="Mention strings that support this retained item"
    )
    evidence_record_ids: List[StrictStr] = Field(
        default_factory=list,
        description="Stable IDs of verified evidence records supporting the retained item"
    )


class PdfExclusionRecord(BaseModel):
    """Candidate rejected during generic PDF extraction."""

    model_config = ConfigDict(extra="forbid")

    mention: str = Field(
        ...,
        description="Mention or candidate label that was excluded"
    )
    entity_type: Optional[str] = Field(
        None,
        description="Best-effort type for the excluded candidate"
    )
    reason_code: str = Field(
        ...,
        description="Short machine-friendly reason code explaining the exclusion"
    )
    evidence_record_ids: List[StrictStr] = Field(
        default_factory=list,
        description="Stable IDs of verified evidence records supporting the exclusion decision"
    )
    details: Optional[str] = Field(
        None,
        description="Optional curator-facing explanation of the exclusion"
    )


class PdfAmbiguityRecord(BaseModel):
    """Ambiguous candidate requiring curator follow-up."""

    model_config = ConfigDict(extra="forbid")

    mention: str = Field(
        ...,
        description="Ambiguous mention or candidate label"
    )
    entity_type: Optional[str] = Field(
        None,
        description="Best-effort type for the ambiguous mention"
    )
    why_ambiguous: str = Field(
        ...,
        description="Why the mention could not be resolved confidently"
    )
    recommended_followup: Optional[str] = Field(
        None,
        description="Suggested curator follow-up to resolve the ambiguity"
    )
    evidence_record_ids: List[StrictStr] = Field(
        default_factory=list,
        description="Stable IDs of verified evidence records associated with the ambiguity"
    )


class PdfExtractionRunSummary(BaseModel):
    """Run-level counts and warnings for generic PDF extraction."""

    model_config = ConfigDict(extra="forbid")

    candidate_count: int = Field(
        0,
        ge=0,
        description="Number of candidate mentions or claims considered"
    )
    kept_count: int = Field(
        0,
        ge=0,
        description="Number of retained items in the final answer"
    )
    excluded_count: int = Field(
        0,
        ge=0,
        description="Number of excluded candidates"
    )
    ambiguous_count: int = Field(
        0,
        ge=0,
        description="Number of ambiguous candidates requiring follow-up"
    )
    warnings: List[str] = Field(
        default_factory=list,
        description="Run-level warnings and caveats"
    )


class PdfExtractionResultEnvelope(BaseModel):
    """Canonical backend output for evidence-backed generic PDF extraction."""

    answer: str = Field(
        ...,
        description="Concise plain-language answer for the supervisor to present to the user"
    )
    summary: Optional[str] = Field(
        None,
        description="Brief run summary or caveat summary for audit views"
    )
    items: List[PdfExtractionItem] = Field(
        default_factory=list,
        description="Retained items or claim labels supported by verified evidence"
    )
    raw_mentions: List[PdfMentionCandidate] = Field(
        default_factory=list,
        description="Raw candidates considered during extraction"
    )
    evidence_records: List[PdfEvidenceRecord] = Field(
        default_factory=list,
        description=(
            "Canonical verified evidence registry populated by the backend from "
            "record_evidence tool calls; this is not model-authored quote text"
        )
    )
    normalization_notes: List[str] = Field(
        default_factory=list,
        description="Normalization or interpretation notes for curator review"
    )
    exclusions: List[PdfExclusionRecord] = Field(
        default_factory=list,
        description="Candidates excluded from the final answer with explicit reasons"
    )
    ambiguities: List[PdfAmbiguityRecord] = Field(
        default_factory=list,
        description="Ambiguous candidates requiring curator follow-up"
    )
    run_summary: PdfExtractionRunSummary = Field(
        default_factory=PdfExtractionRunSummary,
        description="Run-level extraction counts and warnings"
    )


class PdfExtractionFinalizationEnvelope(BaseModel):
    """Model-facing ID-only finalization payload for generic PDF extraction."""

    model_config = ConfigDict(extra="forbid")

    answer: str = Field(
        ...,
        description="Concise plain-language answer for the supervisor to present to the user"
    )
    summary: Optional[str] = Field(
        None,
        description="Brief run summary or caveat summary for audit views"
    )
    items: List[PdfExtractionItem] = Field(
        default_factory=list,
        description=(
            "Retained items or claim labels. Cite evidence only with "
            "evidence_record_ids returned by record_evidence."
        )
    )
    raw_mentions: List[PdfMentionCandidate] = Field(
        default_factory=list,
        description=(
            "Raw candidates considered during extraction. Cite evidence only "
            "with evidence_record_ids returned by record_evidence."
        )
    )
    normalization_notes: List[str] = Field(
        default_factory=list,
        description="Normalization or interpretation notes for curator review"
    )
    exclusions: List[PdfExclusionRecord] = Field(
        default_factory=list,
        description=(
            "Candidates excluded from the final answer. Cite evidence only with "
            "evidence_record_ids returned by record_evidence."
        )
    )
    ambiguities: List[PdfAmbiguityRecord] = Field(
        default_factory=list,
        description=(
            "Ambiguous candidates requiring curator follow-up. Cite evidence "
            "only with evidence_record_ids returned by record_evidence."
        )
    )
    run_summary: PdfExtractionRunSummary = Field(
        default_factory=PdfExtractionRunSummary,
        description="Run-level extraction counts and warnings"
    )


# ============================================================================
# Gene Expression Structured Output Models
# ============================================================================

class Reagent(BaseModel):
    """Reagent information for expression pattern annotation."""
    type: Optional[str] = Field(
        None,
        description="Type of reagent (e.g., 'transcriptional_fusion', 'translational_fusion', "
                    "'CRISPR_knockin', 'antibody')"
    )
    name: Optional[str] = Field(
        None,
        description="Name or construct ID (e.g., 'dmd-3::YFP', 'fsIs2')"
    )
    genotype: Optional[str] = Field(
        None,
        description="Full genotype syntax (e.g., 'fsIs2 [dmd-3::YFP, cc::GFP]')"
    )
    strain: Optional[str] = Field(
        None,
        description="Strain identifier (e.g., 'DF268', 'OH15732')"
    )


class ExpressionPattern(BaseModel):
    """A single expression pattern observation."""
    anatomy_label: Optional[str] = Field(
        None,
        description="Anatomical location label (e.g., 'linker cell', 'pharynx'). "
                    "Do NOT include ontology IDs - just the label."
    )
    life_stage_label: Optional[str] = Field(
        None,
        description="Developmental/life stage label (e.g., 'L3 larval stage', 'embryonic'). "
                    "Do NOT include ontology IDs - just the label."
    )
    go_cc_label: Optional[str] = Field(
        None,
        description="GO Cellular Component label (e.g., 'nucleus', 'cytoplasm'). "
                    "Do NOT include ontology IDs - just the label."
    )
    temporal_qualifier: Optional[str] = Field(
        None,
        description="Temporal qualifier (e.g., 'mid-stage II', 'early L4', 'during gastrulation')"
    )
    sex_specificity: Optional[str] = Field(
        None,
        description="Sex-specific expression (e.g., 'male only', 'hermaphrodite only')"
    )
    is_negative: bool = Field(
        False,
        description="True if this is negative evidence ('NOT expressed in...')"
    )


class ExpressionEvidence(BaseModel):
    """Evidence supporting the expression pattern."""
    text: Optional[str] = Field(
        None,
        description="Full evidence paragraph(s) from the paper"
    )
    page_numbers: List[int] = Field(
        default_factory=list,
        description="Page numbers where the evidence was found"
    )
    figure_references: List[str] = Field(
        default_factory=list,
        description="Figure references (e.g., ['Fig 2A', 'Figure 3B-D'])"
    )
    internal_citations: List[str] = Field(
        default_factory=list,
        description="Internal citations (e.g., ['Mason et al., 2008', 'Pereira et al., 2019'])"
    )


class GeneExpressionAnnotation(BaseModel):
    """
    A single gene expression annotation - one row per expression pattern.

    COMPLETELY FLAT structure (no nested lists) for strict JSON schema compatibility.
    Each annotation represents exactly ONE expression pattern observation.
    Reagent, Pattern, and Evidence fields are all inlined.

    If a gene has 3 expression patterns, create 3 separate annotations.
    """
    # Gene identification
    gene_symbol: str = Field(
        ...,
        description="Gene symbol (e.g., 'dmd-3', 'daf-16')"
    )
    gene_id: Optional[str] = Field(
        None,
        description="Gene identifier (e.g., 'WBGene00000915')"
    )

    # Inlined Reagent fields
    reagent_type: Optional[str] = Field(
        None,
        description="Type of reagent (e.g., 'transcriptional_fusion', 'translational_fusion', "
                    "'CRISPR_knockin', 'antibody')"
    )
    reagent_name: Optional[str] = Field(
        None,
        description="Name or construct ID (e.g., 'dmd-3::YFP', 'fsIs2')"
    )
    reagent_genotype: Optional[str] = Field(
        None,
        description="Full genotype syntax (e.g., 'fsIs2 [dmd-3::YFP, cc::GFP]')"
    )
    reagent_strain: Optional[str] = Field(
        None,
        description="Strain identifier (e.g., 'DF268', 'OH15732')"
    )

    # Inlined Expression Pattern fields (was nested ExpressionPattern object)
    anatomy_label: Optional[str] = Field(
        None,
        description="Anatomical location label (e.g., 'linker cell', 'pharynx'). "
                    "Do NOT include ontology IDs - just the label."
    )
    life_stage_label: Optional[str] = Field(
        None,
        description="Developmental/life stage label (e.g., 'L3 larval stage', 'embryonic'). "
                    "Do NOT include ontology IDs - just the label."
    )
    go_cc_label: Optional[str] = Field(
        None,
        description="GO Cellular Component label (e.g., 'nucleus', 'cytoplasm'). "
                    "Do NOT include ontology IDs - just the label."
    )
    temporal_qualifier: Optional[str] = Field(
        None,
        description="Temporal qualifier (e.g., 'mid-stage II', 'early L4', 'during gastrulation')"
    )
    sex_specificity: Optional[str] = Field(
        None,
        description="Sex-specific expression (e.g., 'male only', 'hermaphrodite only')"
    )
    is_negative: bool = Field(
        False,
        description="True if this is negative evidence ('NOT expressed in...')"
    )

    # Inlined Evidence fields
    evidence_text: Optional[str] = Field(
        None,
        description="Full evidence paragraph(s) from the paper"
    )
    evidence_page_numbers: List[int] = Field(
        default_factory=list,
        description="Page numbers where the evidence was found"
    )
    evidence_figure_references: List[str] = Field(
        default_factory=list,
        description="Figure references (e.g., ['Fig 2A', 'Figure 3B-D'])"
    )
    evidence_internal_citations: List[str] = Field(
        default_factory=list,
        description="Internal citations (e.g., ['Mason et al., 2008', 'Pereira et al., 2019'])"
    )


class GeneExpressionEnvelope(DomainEnvelopeExtractionResult):
    """Structured output for gene-expression domain-envelope extraction."""


# ============================================================================
# Phenotype Extraction Structured Output Models
# ============================================================================

class PhenotypeCandidateTerm(BaseModel):
    """Candidate ontology term resolution for a phenotype mention."""
    label: str = Field(
        ...,
        description="Candidate phenotype term label"
    )
    term_id: Optional[str] = Field(
        None,
        description="Candidate phenotype ontology identifier when available"
    )


class PhenotypeObservation(BaseModel):
    """A single phenotype assertion extracted from the paper."""
    mention: str = Field(
        ...,
        description="Phenotype assertion text as stated in the paper"
    )
    normalized_label: Optional[str] = Field(
        None,
        description="Best normalized phenotype label when confidently resolved"
    )
    normalized_id: Optional[str] = Field(
        None,
        description="Best normalized phenotype identifier when confidently resolved"
    )
    polarity: Optional[str] = Field(
        None,
        description="Phenotype direction/context (e.g., increased, decreased, absent, abnormal)"
    )
    confidence: Literal["high", "medium", "low"] = Field(
        "medium",
        description="Extractor confidence in normalized phenotype mapping"
    )
    candidate_terms: List[PhenotypeCandidateTerm] = Field(
        default_factory=list,
        description="Alternative candidate terms considered for mapping"
    )
    evidence_record_ids: List[StrictStr] = Field(
        default_factory=list,
        description="Stable IDs of verified evidence records supporting this phenotype assertion"
    )


class PhenotypeResultEnvelope(DomainEnvelopeExtractionResult):
    """Structured output for phenotype domain-envelope extraction."""


# ============================================================================
# Allele Extraction Structured Output Models
# ============================================================================

class AlleleExtractionFinding(BaseModel):
    """A single retained allele/variant assertion."""
    mention: str = Field(
        ...,
        description="Allele/variant notation exactly as written in the paper"
    )
    normalized_symbol: Optional[str] = Field(
        None,
        description="Normalized allele/variant symbol when resolved"
    )
    normalized_id: Optional[str] = Field(
        None,
        description="Database identifier when resolved (e.g., WB:WBVar...)"
    )
    associated_gene: Optional[str] = Field(
        None,
        description="Associated gene symbol/ID if supported by evidence"
    )
    confidence: Literal["high", "medium", "low"] = Field(
        "medium",
        description="Extractor confidence in normalization and classification"
    )
    evidence_record_ids: List[StrictStr] = Field(
        default_factory=list,
        description="Stable IDs of verified evidence records supporting this retained allele/variant assertion"
    )


class AlleleExtractionResultEnvelope(DomainEnvelopeExtractionResult):
    """Structured output for allele/variant domain-envelope extraction."""


# ============================================================================
# Disease Extraction Structured Output Models
# ============================================================================

class DiseaseExtractionFinding(BaseModel):
    """A single retained disease assertion."""
    mention: str = Field(
        ...,
        description="Disease mention exactly as written in the paper"
    )
    normalized_label: Optional[str] = Field(
        None,
        description="Normalized disease label when resolved"
    )
    normalized_id: Optional[str] = Field(
        None,
        description="Normalized ontology identifier when resolved (DOID/MONDO)"
    )
    role: Literal["primary", "background", "comparative", "model_context", "unspecified"] = Field(
        "unspecified",
        description="Disease mention role within paper context"
    )
    confidence: Literal["high", "medium", "low"] = Field(
        "medium",
        description="Extractor confidence in normalization and role classification"
    )
    evidence_record_ids: List[StrictStr] = Field(
        default_factory=list,
        description="Stable IDs of verified evidence records supporting this retained disease assertion"
    )


class DiseaseExtractionResultEnvelope(DomainEnvelopeExtractionResult):
    """Structured output for disease domain-envelope extraction."""


# ============================================================================
# Gene Extraction Structured Output Models
# ============================================================================

class GeneExtractionFinding(BaseModel):
    """A single retained gene assertion."""
    mention: str = Field(
        ...,
        description="Gene mention exactly as written in the paper"
    )
    normalized_symbol: Optional[str] = Field(
        None,
        description="Normalized gene symbol when resolved"
    )
    normalized_id: Optional[str] = Field(
        None,
        description="Database identifier when resolved (e.g., WB:WBGene...)"
    )
    species: Optional[str] = Field(
        None,
        description="Species/taxon context when explicitly supported"
    )
    confidence: Literal["high", "medium", "low"] = Field(
        "medium",
        description="Extractor confidence in normalization and classification"
    )
    evidence_record_ids: List[StrictStr] = Field(
        default_factory=list,
        description="Stable IDs of verified evidence records supporting this retained gene assertion"
    )


class GeneExtractionResultEnvelope(DomainEnvelopeExtractionResult):
    """Structured output for gene domain-envelope extraction."""


# ============================================================================
# Gene Curation Structured Output Models
# ============================================================================

class GenomicLocation(BaseModel):
    """Genomic location information for a gene."""
    chromosome: Optional[str] = Field(None, description="Chromosome name")
    start: Optional[int] = Field(None, description="Start position")
    end: Optional[int] = Field(None, description="End position")
    strand: Optional[str] = Field(None, description="Strand (+ or -)")


class CrossReference(BaseModel):
    """Cross-reference to external database."""
    database: str = Field(..., description="Database name (e.g., 'NCBI', 'UniProt', 'Ensembl')")
    identifier: str = Field(..., description="Identifier in that database")
    url: Optional[str] = Field(None, description="URL to the resource")


class GeneResult(BaseModel):
    """
    Structured output for Gene Curation queries.

    Contains comprehensive gene information from the AGR Curation Database.
    """
    gene_id: str = Field(
        ...,
        description="Gene CURIE/ID in Alliance format (e.g., 'WB:WBGene00001234')"
    )
    symbol: str = Field(
        ...,
        description="Gene symbol (e.g., 'daf-16', 'FOXO3')"
    )
    name: Optional[str] = Field(
        None,
        description="Full gene name"
    )
    species: str = Field(
        ...,
        description="Species name (e.g., 'Caenorhabditis elegans')"
    )
    data_provider: str = Field(
        ...,
        description="Data provider code (WB, FB, MGI, HGNC, ZFIN, RGD, SGD)"
    )
    gene_type: Optional[str] = Field(
        None,
        description="Gene type (e.g., 'protein_coding', 'ncRNA')"
    )
    genomic_location: Optional[GenomicLocation] = Field(
        None,
        description="Genomic location information"
    )
    cross_references: List[CrossReference] = Field(
        default_factory=list,
        description="Cross-references to external databases"
    )
    synonyms: List[str] = Field(
        default_factory=list,
        description="Alternative gene symbols/names"
    )


class GeneResultEnvelope(BaseModel):
    """
    Envelope for returning multiple gene results.

    Use this when a query may return multiple genes (e.g., batch lookups,
    partial matches, or queries for multiple symbols).
    """
    results: List[GeneResult] = Field(
        default_factory=list,
        description="List of gene results"
    )
    query_summary: Optional[str] = Field(
        None,
        description="Brief summary of what was queried and found"
    )
    not_found: List[str] = Field(
        default_factory=list,
        description="List of symbols/IDs that were not found in the database"
    )


# ============================================================================
# Allele Curation Structured Output Models
# ============================================================================

class FullnameAttribution(BaseModel):
    """
    Attribution information extracted from allele fullname suffix.

    IMPORTANT: This is HEURISTIC extraction based on naming conventions.
    The extracted value is the text after the last comma in the fullname,
    which TYPICALLY contains creator or institution info for MGI/RGD alleles,
    but this is not guaranteed.

    The LLM should use this as a strong indicator but not definitive proof.
    Always cross-reference with the full allele name field.
    """
    value: str = Field(
        ...,
        description="The extracted text from the fullname suffix (e.g., 'Joshua Scallan', "
                    "'Centre for Modeling Human Disease')"
    )
    confidence: Literal["probable", "uncertain"] = Field(
        ...,
        description="Extraction confidence: 'probable' means the pattern matches expected "
                    "creator/institution format (2+ words), 'uncertain' means the regex matched "
                    "but the pattern is atypical (single word or unusual format)"
    )
    source: Literal["fullname_suffix"] = Field(
        "fullname_suffix",
        description="Data provenance - always 'fullname_suffix' indicating this was extracted "
                    "via regex from the allele's fullname field, not a verified author field"
    )


class AlleleResult(BaseModel):
    """
    Structured output for Allele Curation queries.

    Contains comprehensive allele information from the AGR Curation Database.
    """
    allele_id: str = Field(
        ...,
        description="Allele CURIE/ID in Alliance format (e.g., 'WB:WBVar00012345')"
    )
    symbol: str = Field(
        ...,
        description="Allele symbol (e.g., 'e1370', 'tm1978')"
    )
    name: Optional[str] = Field(
        None,
        description="Full allele name"
    )
    species: str = Field(
        ...,
        description="Species name (e.g., 'Caenorhabditis elegans')"
    )
    data_provider: str = Field(
        ...,
        description="Data provider code (WB, FB, MGI, HGNC, ZFIN, RGD, SGD)"
    )
    associated_gene: Optional[str] = Field(
        None,
        description="Associated gene symbol or ID"
    )
    is_obsolete: bool = Field(
        False,
        description="True if this allele is obsolete"
    )
    is_extinct: bool = Field(
        False,
        description="True if this allele is extinct"
    )
    synonyms: List[str] = Field(
        default_factory=list,
        description="Alternative allele symbols/names"
    )
    fullname_attribution: Optional[FullnameAttribution] = Field(
        None,
        description="Attribution info extracted from allele fullname suffix (MGI/RGD only). "
                    "HEURISTIC extraction - use as strong indicator, not definitive proof. "
                    "Null for WB/SGD (no fullnames), ZFIN (fullnames are IDs), FB (descriptive names), "
                    "or when extraction pattern doesn't match."
    )


class AlleleResultEnvelope(BaseModel):
    """
    Envelope for returning multiple allele results.

    Use this when a query may return multiple alleles (e.g., batch lookups,
    partial matches, or queries for multiple symbols).
    """
    results: List[AlleleResult] = Field(
        default_factory=list,
        description="List of allele results"
    )
    query_summary: Optional[str] = Field(
        None,
        description="Brief summary of what was queried and found"
    )
    not_found: List[str] = Field(
        default_factory=list,
        description="List of symbols/IDs that were not found in the database"
    )


# ============================================================================
# Disease Ontology Structured Output Models
# ============================================================================

class DiseaseRelationship(BaseModel):
    """A relationship to another disease term."""
    doid: str = Field(..., description="DOID of the related term (e.g., 'DOID:14330')")
    name: str = Field(..., description="Name of the related term")
    relationship_type: str = Field(..., description="Relationship type (e.g., 'is_a', 'part_of')")


class DiseaseResult(BaseModel):
    """
    Structured output for Disease Ontology queries.

    Contains disease information from the Disease Ontology database.
    """
    doid: str = Field(
        ...,
        description="Disease Ontology ID (e.g., 'DOID:14330')"
    )
    name: str = Field(
        ...,
        description="Disease name"
    )
    definition: Optional[str] = Field(
        None,
        description="Disease definition"
    )
    is_obsolete: bool = Field(
        False,
        description="True if this term is obsolete"
    )
    parents: List[DiseaseRelationship] = Field(
        default_factory=list,
        description="Parent disease terms"
    )
    children: List[DiseaseRelationship] = Field(
        default_factory=list,
        description="Child disease terms"
    )
    synonyms: List[str] = Field(
        default_factory=list,
        description="Disease synonyms"
    )
    xrefs: List[str] = Field(
        default_factory=list,
        description="Cross-references to other databases"
    )


# ============================================================================
# Chemical Ontology (ChEBI) Structured Output Models
# ============================================================================

class ChemicalClassification(BaseModel):
    """A classification/parent in the ChEBI ontology."""
    chebi_id: str = Field(..., description="ChEBI ID of the parent (e.g., 'CHEBI:24651')")
    name: str = Field(..., description="Name of the parent term")
    relationship: str = Field(
        "is_a",
        description="Relationship type (e.g., 'is_a', 'has_role')"
    )


class ChemicalResult(BaseModel):
    """
    Structured output for Chemical Ontology (ChEBI) queries.

    Contains chemical entity information from the ChEBI database.
    """
    chebi_id: str = Field(
        ...,
        description="ChEBI ID (e.g., 'CHEBI:17234')"
    )
    name: str = Field(
        ...,
        description="Chemical name"
    )
    definition: Optional[str] = Field(
        None,
        description="Chemical definition"
    )
    formula: Optional[str] = Field(
        None,
        description="Molecular formula (e.g., 'C6H12O6')"
    )
    inchi: Optional[str] = Field(
        None,
        description="InChI identifier"
    )
    smiles: Optional[str] = Field(
        None,
        description="SMILES structure"
    )
    classifications: List[ChemicalClassification] = Field(
        default_factory=list,
        description="Parent classifications in the ontology"
    )
    synonyms: List[str] = Field(
        default_factory=list,
        description="Chemical synonyms"
    )


# ============================================================================
# Gene Ontology (GO) Structured Output Models
# ============================================================================

class GORelationship(BaseModel):
    """A relationship to another GO term."""
    go_id: str = Field(..., description="GO ID (e.g., 'GO:0003677')")
    name: str = Field(..., description="GO term name")
    relationship_type: str = Field(..., description="Relationship type (e.g., 'is_a', 'part_of')")


class GOTermResult(BaseModel):
    """
    Structured output for Gene Ontology term queries.

    Contains GO term information from the QuickGO API.
    """
    go_id: str = Field(
        ...,
        description="GO ID (e.g., 'GO:0003677')"
    )
    name: str = Field(
        ...,
        description="GO term name"
    )
    aspect: str = Field(
        ...,
        description="GO aspect: 'molecular_function', 'biological_process', or 'cellular_component'"
    )
    definition: Optional[str] = Field(
        None,
        description="GO term definition"
    )
    is_obsolete: bool = Field(
        False,
        description="True if this term is obsolete"
    )
    children: List[GORelationship] = Field(
        default_factory=list,
        description="Direct child terms (more specific)"
    )
    ancestors: List[GORelationship] = Field(
        default_factory=list,
        description="Ancestor terms (more general)"
    )
    synonyms: List[str] = Field(
        default_factory=list,
        description="GO term synonyms"
    )


class GOTermResultEnvelope(BaseModel):
    """
    Envelope for returning multiple GO term results.

    Use this when a query may return multiple GO terms (e.g., batch lookups,
    partial matches, or queries for multiple terms).
    """
    results: List[GOTermResult] = Field(
        default_factory=list,
        description="List of GO term results"
    )
    query_summary: Optional[str] = Field(
        None,
        description="Brief summary of what was queried and found"
    )
    not_found: List[str] = Field(
        default_factory=list,
        description="List of terms/IDs that were not found"
    )


# ============================================================================
# GO Annotations Structured Output Models
# ============================================================================

class GOAnnotation(BaseModel):
    """A single GO annotation for a gene."""
    go_id: str = Field(..., description="GO term ID (e.g., 'GO:0003677')")
    go_name: str = Field(..., description="GO term name")
    aspect: str = Field(..., description="GO aspect (MF, BP, CC)")
    evidence_code: str = Field(..., description="Evidence code (e.g., 'IDA', 'IMP', 'IEA')")
    evidence_label: Optional[str] = Field(None, description="Evidence code description")
    assigned_by: Optional[str] = Field(None, description="Curation source")
    is_manual: bool = Field(
        False,
        description="True if this is a manually curated annotation"
    )
    qualifier: Optional[str] = Field(
        None,
        description="Qualifier (e.g., 'NOT', 'contributes_to')"
    )


class GOAnnotationsResult(BaseModel):
    """
    Structured output for GO Annotations queries.

    Contains GO annotations for a specific gene.
    """
    gene_id: str = Field(
        ...,
        description="Gene ID in Alliance format (e.g., 'WB:WBGene00000898')"
    )
    gene_symbol: Optional[str] = Field(
        None,
        description="Gene symbol"
    )
    annotations: List[GOAnnotation] = Field(
        default_factory=list,
        description="List of GO annotations"
    )
    manual_count: int = Field(
        0,
        description="Number of manually curated annotations"
    )
    automatic_count: int = Field(
        0,
        description="Number of automatic/electronic annotations"
    )


# ============================================================================
# Orthologs Structured Output Models
# ============================================================================

class OrthologGene(BaseModel):
    """Information about an ortholog gene."""
    gene_id: str = Field(..., description="Gene ID in Alliance format")
    symbol: str = Field(..., description="Gene symbol")
    species: str = Field(..., description="Species name")
    data_provider: str = Field(..., description="Data provider (WB, FB, MGI, HGNC, etc.)")


class OrthologRelationship(BaseModel):
    """A single orthology relationship."""
    ortholog: OrthologGene = Field(..., description="The ortholog gene")
    confidence: str = Field(..., description="Confidence level (high, moderate, low)")
    is_best_score: bool = Field(False, description="Whether this is the best scoring ortholog")
    methods_matched: List[str] = Field(
        default_factory=list,
        description="Prediction methods that support this orthology"
    )
    methods_not_matched: List[str] = Field(
        default_factory=list,
        description="Prediction methods that don't support this orthology"
    )


class OrthologsResult(BaseModel):
    """
    Structured output for Orthologs queries.

    Contains orthology relationships for a gene.
    """
    query_gene: OrthologGene = Field(
        ...,
        description="The gene that was queried"
    )
    orthologs: List[OrthologRelationship] = Field(
        default_factory=list,
        description="List of ortholog relationships"
    )
    high_confidence_count: int = Field(
        0,
        description="Number of high-confidence orthologs"
    )
    species_represented: List[str] = Field(
        default_factory=list,
        description="List of species with orthologs found"
    )
