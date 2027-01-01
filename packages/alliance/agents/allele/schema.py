"""Allele validation agent schema."""

from typing import ClassVar, Optional

from pydantic import Field, StrictStr

from src.schemas.domain_validator import (
    CandidateSearchSummary,
    DomainValidatorBaseModel,
    DomainValidatorResultBase,
    ValidatorPacketCandidateList,
    ValidatorPacketContract,
)


COMPACT_VALIDATOR_RUNTIME = ("agr.alliance", "agr_ai_curation_alliance.compact_adapter:build_compact_validator_runtime")


class AlleleFullnameAttribution(DomainValidatorBaseModel):
    """Heuristic attribution facts preserved from allele lookup results."""

    value: StrictStr = Field(description="Attribution value from the allele fullname")
    confidence: StrictStr = Field(description="Attribution confidence from the lookup")
    source: StrictStr = Field(description="Attribution source from the lookup")


class AlleleCandidateDetail(DomainValidatorBaseModel):
    """Alliance allele candidate facts preserved alongside generic candidates."""

    allele_id: StrictStr = Field(
        description="Allele CURIE in Alliance format, such as MGI:3689906"
    )
    symbol: StrictStr = Field(description="Allele symbol returned by the lookup")
    species: Optional[StrictStr] = Field(
        default=None, description="Full species name returned by the lookup"
    )
    data_provider: Optional[StrictStr] = Field(
        default=None, description="Provider code explicitly returned on this allele record; null when absent, never inferred from species, identifier prefix, or query filters"
    )
    name: Optional[StrictStr] = Field(
        default=None, description="Full allele name returned by the lookup"
    )
    associated_gene: Optional[StrictStr] = Field(
        default=None, description="Associated gene symbol or ID returned by the lookup"
    )
    is_obsolete: Optional[bool] = Field(
        default=None, description="Whether the lookup marked this allele obsolete"
    )
    is_extinct: Optional[bool] = Field(
        default=None, description="Whether the lookup marked this allele extinct"
    )
    synonyms: list[StrictStr] = Field(
        default_factory=list,
        description="Synonyms or alternate names returned by the lookup",
    )
    fullname_attribution: Optional[AlleleFullnameAttribution] = Field(
        default=None,
        description="Heuristic creator or institution attribution from the lookup",
    )
    match_type: Optional[StrictStr] = Field(
        default=None, description="Lookup match type, such as exact, prefix, synonym, or cited_reference"
    )
    reference_count: Optional[int] = Field(
        default=None,
        description="Number of active curated references linked to this allele in the Alliance Curation Database",
    )
    mutation_description: Optional[StrictStr] = Field(
        default=None,
        description="Public curated mutation_description note from the Alliance Curation Database when present",
    )


class AlleleResultEnvelope(DomainValidatorResultBase):
    """Canonical result schema for Alliance allele validator agents."""

    __envelope_class__ = True
    __packet_contract__: ClassVar[ValidatorPacketContract] = ValidatorPacketContract(
        candidate_lists=(
            ValidatorPacketCandidateList(
                field_name="allele_candidates",
                identity_fields=("allele_id",),
                omits_excluded=True,
            ),
        ),
    )

    search_summary: CandidateSearchSummary | None = Field(
        default=None, description="Runtime accounting for allele discovery and scientific assessment",
    )
    allele_candidates: list[AlleleCandidateDetail] = Field(
        default_factory=list,
        description="Records the validator selected or retained as plausible. All assessments, including exclusions, are in candidates.",
    )
