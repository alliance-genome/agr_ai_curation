"""Controlled vocabulary validation agent schema."""

from typing import Any, ClassVar, Optional

from pydantic import Field, StrictBool, StrictInt, StrictStr

from src.schemas.domain_validator import (
    DomainValidatorBaseModel,
    DomainValidatorResultBase,
    ValidatorPacketCandidateList,
    ValidatorPacketContract,
)


COMPACT_VALIDATOR_RUNTIME = ("agr.alliance", "agr_ai_curation_alliance.compact_adapter:build_compact_validator_runtime")


class ControlledVocabularyCandidateDetail(DomainValidatorBaseModel):
    """Controlled vocabulary candidate facts preserved alongside generic candidates."""

    internal_id: StrictInt = Field(description="Internal vocabularyterm ID")
    vocabulary: StrictStr = Field(description="Vocabulary name returned by lookup")
    term_name: StrictStr = Field(description="Canonical vocabulary term name")
    vocabulary_label: Optional[StrictStr] = Field(
        default=None, description="Curator-facing vocabulary label"
    )
    abbreviation: Optional[StrictStr] = Field(
        default=None, description="Vocabulary term abbreviation"
    )
    definition: Optional[StrictStr] = Field(
        default=None, description="Vocabulary term definition"
    )
    obsolete: StrictBool = Field(description="Whether the vocabulary term is obsolete")
    synonyms: list[StrictStr] = Field(
        default_factory=list,
        description="Controlled vocabulary synonyms returned by lookup",
    )
    match_type: Optional[StrictStr] = Field(
        default=None,
        description="Lookup match type, such as exact_name, abbreviation, synonym, or partial_name",
    )
    matched_value: Optional[StrictStr] = Field(
        default=None, description="Input value or returned value that matched this candidate"
    )
    context: dict[str, Any] = Field(
        default_factory=dict,
        description="Vocabulary policy, binding, and lookup context used for the candidate",
    )


class ControlledVocabularyValidationResult(DomainValidatorResultBase):
    """Canonical result schema for Alliance controlled vocabulary validators."""

    __envelope_class__ = True
    __packet_contract__: ClassVar[ValidatorPacketContract] = ValidatorPacketContract(
        candidate_lists=(
            ValidatorPacketCandidateList(
                field_name="controlled_vocabulary_candidates",
                identity_fields=("internal_id",),
            ),
        ),
    )

    controlled_vocabulary_candidates: list[ControlledVocabularyCandidateDetail] = Field(
        default_factory=list,
        description="Vocabulary-specific candidates considered or resolved by lookup",
    )
