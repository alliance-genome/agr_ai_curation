"""Alliance package-owned curation adapter registrations."""

from __future__ import annotations

from agr_ai_curation_alliance.cv_lookup import data_providers, vocabulary_scope_label, vocabulary_terms
from agr_ai_curation_alliance.typeahead import (
    ALLIANCE_AGM_TYPEAHEAD_PROVIDER,
    ALLIANCE_ALLELE_TYPEAHEAD_PROVIDER,
    ALLIANCE_GENE_TYPEAHEAD_PROVIDER,
    ALLIANCE_ONTOLOGY_TYPEAHEAD_PROVIDER,
    ALLIANCE_REFERENCE_TYPEAHEAD_PROVIDER,
)
from agr_ai_curation_alliance.domain_packs.allele import (
    AllelePaperEvidenceExportAdapter,
    AllelePaperEvidenceSubmissionAdapter,
    materialize_allele_builder_state,
)
from agr_ai_curation_alliance.domain_packs.disease import (
    DiseaseAnnotationExportAdapter,
    DiseaseAnnotationSubmissionBlockerAdapter,
    materialize_disease_builder_state,
)
from agr_ai_curation_alliance.domain_packs.disease.legacy import (
    DiseaseReviewRowMaterializer,
    legacy_display_payload as disease_legacy_display_payload,
    validate_disease_envelope,
)
from agr_ai_curation_alliance.domain_packs.gene import (
    GeneMentionEvidenceExportAdapter,
    materialize_gene_builder_state,
)
from agr_ai_curation_alliance.domain_packs.generic import (
    GENERIC_DOMAIN_PACK_ID,
    get_generated_generic_domain_pack,
    materialize_generic_builder_state,
)
from agr_ai_curation_alliance.domain_packs.loader import get_alliance_domain_pack
from agr_ai_curation_alliance.domain_packs.go import materialize_go_builder_state
from agr_ai_curation_alliance.domain_packs.go.legacy import (
    GOReviewRowMaterializer,
    legacy_display_payload as go_legacy_display_payload,
    validate_go_envelope,
)
from agr_ai_curation_alliance.domain_packs.gene_expression import (
    GeneExpressionExportAdapter,
    GeneExpressionSubmissionAdapter,
    materialize_gene_expression_builder_state,
    validate_pending_gene_expression_envelope,
)
from agr_ai_curation_alliance.domain_packs.gene_expression.legacy import (
    GeneExpressionReviewRowMaterializer,
    legacy_display_payload as gene_expression_legacy_display_payload,
)
from agr_ai_curation_alliance.domain_packs.phenotype import (
    PhenotypeAnnotationExportAdapter,
    PhenotypeAnnotationSubmissionBlockerAdapter,
    materialize_phenotype_builder_state,
    normalize_phenotype_extraction_payload,
)
from agr_ai_curation_alliance.validation_prefetch import (
    ALLIANCE_PACKAGE_ID,
    ALLIANCE_VALIDATION_PREFETCH_PLANNER,
)
from agr_ai_curation_alliance.domain_packs.topic_entity_tag import (
    TOPIC_ENTITY_TAG_ADAPTER_KEY,
    TOPIC_ENTITY_TAG_DOMAIN_PACK_ID,
    TopicTagAbcSubmissionAdapter,
)
from agr_ai_curation_alliance.domain_packs.topic_entity_tag.export import TopicTagExportAdapter
from src.lib.curation_adapters.reference import (
    REFERENCE_ADAPTER_KEY,
    ReferenceCandidateNormalizer,
)
from src.lib.curation_adapters.structured_payload import (
    StructuredPayloadCandidateNormalizer,
)
from src.lib.domain_packs.materialization import (
    DomainPackMetadataReviewRowMaterializer,
)
from src.lib.curation_workspace.export_adapters.json_bundle import JsonBundleExportAdapter
from src.schemas.curation_workspace import CurationCVOptionPresentation


_STRUCTURED_ADAPTER_DOMAIN_PACKS = {
    "allele": "agr.alliance.allele",
    "disease": "agr.alliance.disease",
    "gene": "gene",
    "generic": GENERIC_DOMAIN_PACK_ID,
    "gene_expression": "agr.alliance.gene_expression",
    "go": "agr.alliance.go",
    "phenotype": "agr.alliance.phenotype",
    TOPIC_ENTITY_TAG_ADAPTER_KEY: TOPIC_ENTITY_TAG_DOMAIN_PACK_ID,
}
# Review-only adapters: they register no export adapter and no submission transport.
_REVIEW_ONLY_ADAPTERS = {"go"}
_DOMAIN_EXPORT_ADAPTERS = {
    "allele": AllelePaperEvidenceExportAdapter,
    "disease": DiseaseAnnotationExportAdapter,
    "gene": GeneMentionEvidenceExportAdapter,
    "generic": JsonBundleExportAdapter,
    TOPIC_ENTITY_TAG_ADAPTER_KEY: TopicTagExportAdapter,
    "gene_expression": GeneExpressionExportAdapter,
    "phenotype": PhenotypeAnnotationExportAdapter,
}
_DOMAIN_SUBMISSION_TRANSPORTS = {
    "allele": AllelePaperEvidenceSubmissionAdapter,
    "disease": DiseaseAnnotationSubmissionBlockerAdapter,
    "gene_expression": GeneExpressionSubmissionAdapter,
    "phenotype": PhenotypeAnnotationSubmissionBlockerAdapter,
    TOPIC_ENTITY_TAG_ADAPTER_KEY: TopicTagAbcSubmissionAdapter,
}
_DOMAIN_ENVELOPE_VALIDATORS = {
    "disease": validate_disease_envelope,
    "gene_expression": validate_pending_gene_expression_envelope,
    "go": validate_go_envelope,
}
_LEGACY_DISPLAY_MAPPERS = {
    "disease": disease_legacy_display_payload,
    "gene_expression": gene_expression_legacy_display_payload,
    "go": go_legacy_display_payload,
}
_REVIEW_ROW_MATERIALIZERS = {
    "disease": DiseaseReviewRowMaterializer,
    "gene_expression": GeneExpressionReviewRowMaterializer,
    "go": GOReviewRowMaterializer,
}
_EXTRACTION_PAYLOAD_NORMALIZERS = {
    "phenotype": normalize_phenotype_extraction_payload,
}
_BUILDER_CANDIDATE_MATERIALIZERS = {
    "allele": materialize_allele_builder_state,
    "disease": materialize_disease_builder_state,
    "gene": materialize_gene_builder_state,
    "generic": materialize_generic_builder_state,
    "gene_expression": materialize_gene_expression_builder_state,
    "go": materialize_go_builder_state,
    "phenotype": materialize_phenotype_builder_state,
}


_ALLIANCE_VOCABULARY_OPTION_PRESENTATION = CurationCVOptionPresentation(
    description_field="description",
    search_fields=["term_name"],
    subtitle_field="vocabulary",
    subtitle_prefix="Allowed values",
)
_ALLIANCE_DATA_PROVIDER_OPTION_PRESENTATION = CurationCVOptionPresentation(
    primary_label_field="display_name",
    identifier_field="abbreviation",
    description_field="description",
    description_list_field="species",
    search_fields=["display_name", "abbreviation", "species"],
)


def register_curation_adapters(registry) -> None:
    """Register the Alliance curation adapters needed by the shared workspace runtime."""

    structured_normalizer = StructuredPayloadCandidateNormalizer()
    for adapter_key, domain_pack_id in _STRUCTURED_ADAPTER_DOMAIN_PACKS.items():
        domain_pack = _domain_pack_for(adapter_key, domain_pack_id)
        export_adapter = _export_adapter_for(adapter_key)
        submission_transport_adapters = _submission_transport_adapters_for(adapter_key)
        registry.register_adapter(
            adapter_key=adapter_key,
            candidate_normalizer=structured_normalizer,
            export_adapter=export_adapter,
            submission_transport_adapters=submission_transport_adapters,
            domain_pack=domain_pack,
            domain_envelope_validator=_domain_envelope_validator_for(adapter_key),
            extraction_payload_normalizer=_extraction_payload_normalizer_for(adapter_key),
            review_row_materializer=_REVIEW_ROW_MATERIALIZERS.get(
                adapter_key, DomainPackMetadataReviewRowMaterializer
            )(metadata=domain_pack.metadata),
            legacy_display_mapper=_LEGACY_DISPLAY_MAPPERS.get(adapter_key),
            builder_candidate_materializer=_BUILDER_CANDIDATE_MATERIALIZERS.get(adapter_key),
        )

    registry.register_cv_provider(
        ALLIANCE_PACKAGE_ID,
        "controlled_vocabulary_validation",
        vocabulary_terms,
        option_presentation=_ALLIANCE_VOCABULARY_OPTION_PRESENTATION,
        scope_label_resolver=vocabulary_scope_label,
    )
    registry.register_cv_provider(
        ALLIANCE_PACKAGE_ID,
        "data_provider_validation",
        data_providers,
        option_presentation=_ALLIANCE_DATA_PROVIDER_OPTION_PRESENTATION,
    )
    registry.register_typeahead_provider(
        ALLIANCE_PACKAGE_ID,
        "ontology_term_validation",
        ALLIANCE_ONTOLOGY_TYPEAHEAD_PROVIDER,
    )
    registry.register_typeahead_provider(
        ALLIANCE_PACKAGE_ID,
        "gene_validation",
        ALLIANCE_GENE_TYPEAHEAD_PROVIDER,
    )
    registry.register_typeahead_provider(
        ALLIANCE_PACKAGE_ID,
        "allele_validation",
        ALLIANCE_ALLELE_TYPEAHEAD_PROVIDER,
    )
    registry.register_typeahead_provider(
        ALLIANCE_PACKAGE_ID,
        "agm_validation",
        ALLIANCE_AGM_TYPEAHEAD_PROVIDER,
    )
    registry.register_typeahead_provider(
        ALLIANCE_PACKAGE_ID,
        "reference_validation",
        ALLIANCE_REFERENCE_TYPEAHEAD_PROVIDER,
    )
    registry.register_validation_prefetch_planner(
        package_id=ALLIANCE_PACKAGE_ID,
        planner=ALLIANCE_VALIDATION_PREFETCH_PLANNER,
    )

    registry.register_adapter(
        adapter_key=REFERENCE_ADAPTER_KEY,
        candidate_normalizer=ReferenceCandidateNormalizer(),
        export_adapter=JsonBundleExportAdapter(adapter_key=REFERENCE_ADAPTER_KEY),
        )


def _domain_pack_for(adapter_key: str, domain_pack_id: str):
    if adapter_key == GENERIC_DOMAIN_PACK_ID:
        return get_generated_generic_domain_pack()
    return get_alliance_domain_pack(domain_pack_id)


def _export_adapter_for(adapter_key: str):
    if adapter_key in _REVIEW_ONLY_ADAPTERS:
        return None
    export_adapter_factory = _DOMAIN_EXPORT_ADAPTERS[adapter_key]
    if adapter_key == "gene_expression":
        return export_adapter_factory()
    return export_adapter_factory(adapter_key=adapter_key)


def _submission_transport_adapters_for(adapter_key: str):
    submission_adapter_factory = _DOMAIN_SUBMISSION_TRANSPORTS.get(adapter_key)
    if submission_adapter_factory is None:
        return ()
    return (submission_adapter_factory(),)


def _domain_envelope_validator_for(adapter_key: str):
    return _DOMAIN_ENVELOPE_VALIDATORS.get(adapter_key)


def _extraction_payload_normalizer_for(adapter_key: str):
    return _EXTRACTION_PAYLOAD_NORMALIZERS.get(adapter_key)
