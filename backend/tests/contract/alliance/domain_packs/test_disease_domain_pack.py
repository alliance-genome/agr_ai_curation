"""Contract tests for the Alliance disease domain pack."""

from __future__ import annotations

import copy
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from tests.validation_history_unit_support import isolated_validation_history as isolated_validation_history, result_with_history_receipt


from src.lib.domain_packs.loader import load_domain_fixture_pack
from src.lib.domain_packs.input_selectors import build_domain_validation_request
from src.lib.domain_packs.materialization import (
    DomainPackMetadataReviewRowMaterializer,
    ValidatorResultMaterializationInput,
    materialize_validator_results_into_envelope,
    project_validation_summary_projections,
)
from src.lib.domain_packs.resolvable_values import (
    OUTCOME_MATCHED,
    RESOLVED,
    resolved_value,
    unresolved_value,
)
from src.lib.domain_packs.validator_dispatch import dispatch_active_validator_bindings
from src.lib.domain_packs.validation_registry import (
    DomainPackValidationRegistry,
    ValidationBindingState,
)
from src.schemas.domain_envelope import (
    CuratableObjectEnvelope,
    CuratableObjectStatus,
    DomainEnvelope,
    field_path_exists,
)
from src.schemas.domain_pack_metadata import DomainPackFieldType
from src.schemas.domain_validator import DomainValidatorResultBase, ValidatorFieldResolution

REPO_ROOT = Path(__file__).resolve().parents[5]
ALLIANCE_PYTHON_SRC = REPO_ROOT / "packages" / "alliance" / "python" / "src"
if str(ALLIANCE_PYTHON_SRC) not in sys.path:
    sys.path.insert(0, str(ALLIANCE_PYTHON_SRC))

from agr_ai_curation_alliance.domain_packs import (  # noqa: E402
    ALLIANCE_LINKML_COMMIT,
    OBJECT_ROLE_METADATA_KEY,
    load_alliance_domain_pack_registry,
)
from agr_ai_curation_alliance.domain_packs.disease import (  # noqa: E402
    DISEASE_DOMAIN_PACK_ID,
    DISEASE_DOMAIN_PACK_VERSION,
    DISEASE_FIXTURE_PACK_ID,
    DISEASE_LINKML_SCHEMA_ID,
    DISEASE_MODEL_ID,
    DISEASE_OBJECT_TYPE,
    DISEASE_VALIDATOR_STATES,
    get_disease_domain_pack_metadata_path,
    validate_pending_disease_envelope,
)

from .test_alliance_domain_pack_scaffold import (  # noqa: E402
    _assert_range_exists,
    _assert_source_file_matches,
    _cache_schema,
    _iter_linkml_provider_refs,
    _load_linkml_index,
)


pytestmark = pytest.mark.usefixtures("isolated_validation_history")


DISEASE_PACK_DIR = REPO_ROOT / "packages" / "alliance" / "domain_packs" / "disease"
FORBIDDEN_LEGACY_COLLECTIONS = {
    "items",
    "annotations",
    "genes",
    "alleles",
    "diseases",
    "chemicals",
    "phenotypes",
    "CurationPrepCandidate",
    "NormalizedCandidate",
    "normalized_payload",
    "annotation_drafts",
}


def _disease_pack():
    registry = load_alliance_domain_pack_registry()
    pack = registry.get_pack(DISEASE_DOMAIN_PACK_ID)
    assert pack is not None
    return pack


def _disease_object_definition():
    metadata = _disease_pack().metadata
    return next(
        item
        for item in metadata.object_definitions
        if item.object_type == DISEASE_OBJECT_TYPE
    )


def _staged_list(mentions: list[str], identity_keys: tuple[str, ...]) -> list[dict[str, Any]]:
    """An extractor-proposed list as the builder stages it: one unresolved value per entry."""

    return [unresolved_value(mention, identity_keys=identity_keys) for mention in mentions]


def _pack_fixture_envelope() -> DomainEnvelope:
    """The disease pack's declared fixture envelope: a pending, unvalidated disease annotation."""

    fixture_ref = load_alliance_domain_pack_registry().get_fixture_pack_ref(
        DISEASE_DOMAIN_PACK_ID,
        DISEASE_FIXTURE_PACK_ID,
    )
    assert fixture_ref is not None
    return load_domain_fixture_pack(DISEASE_PACK_DIR / fixture_ref.path).fixtures[0].envelope


def _iter_mapping_keys(value: Any):
    if isinstance(value, Mapping):
        yield from value.keys()
        for child in value.values():
            yield from _iter_mapping_keys(child)
    elif isinstance(value, list):
        for child in value:
            yield from _iter_mapping_keys(child)


def test_disease_domain_pack_loads_from_alliance_registry():
    registry = load_alliance_domain_pack_registry()
    loaded_pack = registry.get_pack(DISEASE_DOMAIN_PACK_ID)

    assert registry.failed_packs == ()
    assert loaded_pack is not None
    assert loaded_pack.metadata_path == get_disease_domain_pack_metadata_path()
    assert loaded_pack.metadata.version == DISEASE_DOMAIN_PACK_VERSION

    fixture_ref = registry.get_fixture_pack_ref(
        DISEASE_DOMAIN_PACK_ID,
        DISEASE_FIXTURE_PACK_ID,
    )
    assert fixture_ref is not None
    assert fixture_ref.path == "fixtures/tool_verified.yaml"


def test_disease_pack_declares_pending_assertion_metadata_and_validator_states():
    metadata = _disease_pack().metadata
    disease_object = _disease_object_definition()
    object_metadata = disease_object.metadata

    assert metadata.pack_id == DISEASE_DOMAIN_PACK_ID
    # FULL LinkML alignment (D1): the pack declares the concrete Gene/Allele/AGM subtypes
    # the builder materializes by subject kind. Abstract DiseaseAnnotation remains only as the
    # conceptual parent and unknown-subject fallback.
    object_types = [item.object_type for item in metadata.object_definitions]
    assert DISEASE_OBJECT_TYPE in object_types
    assert {
        "GeneDiseaseAnnotation",
        "AlleleDiseaseAnnotation",
        "AGMDiseaseAnnotation",
    } <= set(object_types)
    assert disease_object.model_ref == DISEASE_MODEL_ID
    assert metadata.status.value == "active"
    assert disease_object.definition_state.value == "stable"
    assert object_metadata[OBJECT_ROLE_METADATA_KEY] == "curatable_unit"
    assert object_metadata["assertion_kind"] == "pending_disease_assertion"
    assert "write_behavior" not in object_metadata
    assert "export_behavior" not in object_metadata
    assert "curatable_unit_object_type" not in metadata.metadata

    declared_curatable_types = {
        item.metadata.get("curatable_unit_object_type")
        for item in metadata.object_definitions
        if item.metadata.get("curatable_unit_object_type") is not None
    }
    assert declared_curatable_types == {
        "GeneDiseaseAnnotation",
        "AlleleDiseaseAnnotation",
        "AGMDiseaseAnnotation",
    }

    definition_state_summary = object_metadata["definition_state_summary"]
    assert {
        "disease_annotation_object",
        "disease_annotation_subject",
        "disease_relation",
        "evidence_code_curies",
        "condition_relations",
        "data_provider",
    } <= set(definition_state_summary["complete"])
    assert "under_development" not in definition_state_summary
    assert definition_state_summary["blocked"] == ["single_reference"]

    validators = metadata.metadata["validators"]
    assert tuple(validators) == DISEASE_VALIDATOR_STATES
    assert all(validators[state] for state in DISEASE_VALIDATOR_STATES)
    assert [
        validator["validator_id"] for validator in validators["under_development"]
    ] == ["disease_reference_materialization"]

    validator_bindings = metadata.metadata["validator_bindings"]
    binding_items = [
        *validator_bindings["active"],
        *validator_bindings["under_development"],
    ]
    binding_ids = {binding["binding_id"] for binding in binding_items}
    assert len(binding_items) == len(binding_ids)
    assert {
        "disease_ontology_term_lookup",
        "disease_relation_cv_lookup",
        "experimental_condition_validation",
        "disease_condition_relation_lookup",
        "disease_subject_materialization",
        "disease_reference_materialization",
        "disease_evidence_code_lookup",
        "disease_data_provider_lookup",
        # R4 optional-slot bindings.
        "disease_annotation_type_cv_lookup",
        "disease_genetic_sex_cv_lookup",
        "disease_qualifier_cv_lookup",
        "disease_with_gene_validation",
    } == binding_ids

    active_binding_ids = {
        binding["binding_id"] for binding in validator_bindings["active"]
    }
    assert {
        "disease_ontology_term_lookup",
        "disease_relation_cv_lookup",
        "disease_condition_relation_lookup",
        "disease_data_provider_lookup",
        # Composite experimental-condition validation is now ACTIVE (condition grain).
        "experimental_condition_validation",
    }.issubset(active_binding_ids)
    # D2 + D3 full LinkML alignment: subject + ECO evidence-code bindings moved to active.
    # Experimental conditions activated (composite validation at the condition grain).
    # D4 (reference) stays under_development (blocked: no durable reference identity at extraction).
    assert {
        "disease_reference_materialization",
    } == {binding["binding_id"] for binding in validator_bindings["under_development"]}
    assert {
        "disease_subject_materialization",
        "disease_evidence_code_lookup",
    }.issubset(active_binding_ids)
    disease_term_binding = next(
        binding
        for binding in validator_bindings["active"]
        if binding["binding_id"] == "disease_ontology_term_lookup"
    )
    assert disease_term_binding["validator_agent"] == {
        "package_id": "agr.alliance",
        "agent_id": "ontology_term_validation",
    }
    # The paper wording and the extractor's proposals are the inputs (ALL-1283); only the
    # validator result writes curie/name.
    assert disease_term_binding["input_fields"]["curie"] == {
        "source": "payload",
        "path": "disease_annotation_object.proposed_curie",
        "required": False,
    }
    assert disease_term_binding["input_fields"]["label"] == {
        "source": "payload",
        "path": "disease_annotation_object.mention",
        "required": True,
    }
    # Extraction never proposes a term name; the paper wording is the search input.
    assert "name" not in disease_term_binding["input_fields"]
    assert disease_term_binding["input_fields"]["source_mentions"] == {
        "source": "payload",
        "path": "source_mentions",
        "required": False,
        "allow_multiple": True,
        "context_only": True,
    }
    assert disease_term_binding["input_fields"]["ontology_term_type"]["source"] == (
        "literal"
    )
    assert disease_term_binding["input_fields"]["ontology_term_type"]["value"] == (
        "DOTerm"
    )
    assert disease_term_binding["input_fields"]["accepted_prefixes"]["source"] == (
        "literal"
    )
    assert disease_term_binding["input_fields"]["accepted_prefixes"]["value"] == [
        "DOID"
    ]
    assert disease_term_binding["expected_result_fields"] == {
        "curie": "disease_annotation_object.curie",
        "label": "disease_annotation_object.name",
    }
    # D3 full LinkML alignment: ECO evidence-code lookup is now ACTIVE.
    evidence_code_binding = next(
        binding
        for binding in validator_bindings["active"]
        if binding["binding_id"] == "disease_evidence_code_lookup"
    )
    # The evidence as the paper states it is searched; an ECO ID only when the paper prints it.
    assert evidence_code_binding["input_fields"]["label"] == {
        "source": "payload",
        "path": "evidence_code_curies.mention",
        "required": True,
    }
    assert evidence_code_binding["input_fields"]["curie"] == {
        "source": "payload",
        "path": "evidence_code_curies.proposed_curie",
        "required": False,
    }
    assert evidence_code_binding["input_fields"]["ontology_term_type"]["source"] == (
        "literal"
    )
    assert evidence_code_binding["input_fields"]["ontology_term_type"]["value"] == (
        "ECOTerm"
    )
    assert evidence_code_binding["input_fields"]["accepted_prefixes"]["source"] == (
        "literal"
    )
    assert evidence_code_binding["input_fields"]["accepted_prefixes"]["value"] == [
        "ECO"
    ]
    assert evidence_code_binding["expected_result_fields"] == {
        "curie": "evidence_code_curies.curie",
        "label": "evidence_code_curies.name",
    }


def test_disease_pack_records_db_projection_and_representative_rows():
    object_metadata = _disease_object_definition().metadata
    db_projection = object_metadata["db_projection"]

    assert db_projection["base_table"] == "public.diseaseannotation"
    assert db_projection["concrete_tables"] == [
        "public.genediseaseannotation",
        "public.allelediseaseannotation",
        "public.agmdiseaseannotation",
    ]
    assert "public.experimentalcondition" in db_projection["condition_tables"]

    representative_rows = db_projection["representative_rows"]
    assert representative_rows == [
        {
            "row_id": 209127250,
            "subtype": "GeneDiseaseAnnotation",
            "subject_primary_external_id": "SGD:S000004578",
            "disease_curie": "DOID:0050730",
            "relation_name": "is_implicated_in",
            "data_provider": "SGD",
        },
        {
            "row_id": 209127267,
            "subtype": "AlleleDiseaseAnnotation",
            "subject_primary_external_id": "MGI:3689328",
            "disease_curie": "DOID:0111789",
            "relation_name": "is_implicated_in",
            "data_provider": "MGI",
        },
        {
            "row_id": 209127402,
            "subtype": "AGMDiseaseAnnotation",
            "subject_primary_external_id": "MGI:8308849",
            "disease_curie": "DOID:0111441",
            "relation_name": "is_model_of",
            "data_provider": "MGI",
        },
    ]
    assert db_projection["representative_condition_row"] == {
        "diseaseannotation_id": 209127194,
        "condition_relation_type": "has_condition",
        "condition_class_curie": "ZECO:0000111",
        "condition_id_curie": "ZECO:0000238",
        "condition_chemical_curie": "CHEBI:6909",
    }

    curation_db_ref = object_metadata["provider_refs"]["alliance_curation_db"]
    inspected_table_names = {
        table_name.removeprefix("public.")
        for table_name in curation_db_ref["inspected_tables"]
    }
    assert set(curation_db_ref["row_counts"]) == inspected_table_names
    assert (
        curation_db_ref["row_counts"]["conditionrelation_experimentalcondition"]
        == 23532
    )


def test_disease_pack_declares_validatable_disease_and_condition_fields(monkeypatch):
    monkeypatch.delenv(
        "EXPERIMENTAL_CONDITION_VALIDATOR_BATCH_MAX_SIZE",
        raising=False,
    )
    disease_object = _disease_object_definition()
    fields_by_path = {field.field_path: field for field in disease_object.fields}
    raw_validator_bindings = _disease_pack().metadata.metadata["validator_bindings"]
    validator_bindings = {
        binding["binding_id"]: binding
        for binding in [
            *raw_validator_bindings["active"],
            *raw_validator_bindings["under_development"],
        ]
    }
    referenced_validator_binding_ids = {
        field.metadata["validator_binding_id"]
        for field in disease_object.fields
        if field.metadata.get("validatable") is True
    }
    assert referenced_validator_binding_ids <= set(validator_bindings)

    required_fields = {
        field.field_path for field in disease_object.fields if field.required
    }
    assert required_fields == {
        "mention",
        "disease_annotation_object",
        # The paper wording is required; the validated name is empty until a validator runs.
        "disease_annotation_object.mention",
        "role",
        "confidence",
        "evidence_record_ids",
        "evidence_records",
    }
    assert fields_by_path["role"].field_type is DomainPackFieldType.ENUM
    assert fields_by_path["role"].enum_ref == "DiseaseAssertionRole"
    assert fields_by_path["confidence"].enum_ref == "DiseaseAssertionConfidence"

    disease_curie = fields_by_path["disease_annotation_object.curie"]
    assert disease_curie.metadata["validatable"] is True
    assert (
        disease_curie.metadata["validator_binding_id"] == "disease_ontology_term_lookup"
    )
    assert disease_curie.metadata["validator_state"] == "active"

    # Experimental conditions are declared with BARE nested paths now (the [0] literals are
    # retired); the nested fan-out engine indexes condition_relations[i].conditions[j].
    condition_fields = {
        "condition_relations",
        "condition_relations.conditions",
        "condition_relations.conditions.condition_class.curie",
        "condition_relations.conditions.condition_chemical.curie",
        "condition_relations.conditions.condition_taxon.curie",
    }
    assert condition_fields.issubset(fields_by_path)
    # No legacy [0] condition field_paths remain.
    assert not any(
        "condition_relations[0]" in path for path in fields_by_path
    )
    # Both list levels are declared multivalued so the engine fans the cartesian product.
    for multivalued_path in ("condition_relations", "condition_relations.conditions"):
        field = fields_by_path[multivalued_path]
        assert field.metadata["multivalued"] is True
        assert field.multivalued is True
        # Conditions are now wired (no longer under_development gated metadata).
        assert field.metadata["definition_state_category"] == "complete"
        assert "protected" not in field.metadata
    # The ExperimentalCondition object (condition_relations.conditions) is the ONE composite
    # fan-out target and is ACTIVE.
    conditions_field = fields_by_path["condition_relations.conditions"]
    assert conditions_field.metadata["validatable"] is True
    assert conditions_field.metadata["validator_state"] == "active"
    assert (
        conditions_field.metadata["validator_binding_id"]
        == "experimental_condition_validation"
    )
    # The relation type fans per relation through the (already active) CV lookup.
    condition_relation_type = fields_by_path[
        "condition_relations.condition_relation_type.name"
    ]
    assert condition_relation_type.metadata["validator_state"] == "active"
    assert (
        condition_relation_type.metadata["validator_binding_id"]
        == "disease_condition_relation_lookup"
    )
    composite_binding = validator_bindings["experimental_condition_validation"]
    assert composite_binding["validator_agent"] == {
        "package_id": "agr.alliance",
        "agent_id": "experimental_condition_validation",
    }
    # The ONE fan-out target is the ExperimentalCondition object.
    assert composite_binding["applies_to"]["field_paths"] == [
        "condition_relations.conditions"
    ]
    # Per-condition component input_fields use BARE nested paths (the engine substitutes (i, j)).
    # The extractor's CURIE is a proposal and the component's paper wording rides alongside.
    assert composite_binding["input_fields"]["condition_class_curie"]["path"] == (
        "condition_relations.conditions.condition_class.proposed_curie"
    )
    assert composite_binding["input_fields"]["condition_class_name"]["path"] == (
        "condition_relations.conditions.condition_class.mention"
    )
    # Every component is its own write-back target; an absent one is never required.
    assert composite_binding["expected_result_fields"] == {
        "condition_class_curie": "condition_relations.conditions.condition_class.curie",
        "condition_class_name": "condition_relations.conditions.condition_class.name",
        "condition_id_curie": "condition_relations.conditions.condition_id.curie",
        "condition_id_name": "condition_relations.conditions.condition_id.name",
        "condition_chemical_curie": "condition_relations.conditions.condition_chemical.curie",
        "condition_chemical_name": "condition_relations.conditions.condition_chemical.name",
        "condition_taxon_curie": "condition_relations.conditions.condition_taxon.curie",
        "condition_taxon_name": "condition_relations.conditions.condition_taxon.name",
    }
    # The relation context is a sibling under the OUTER multivalued list.
    assert composite_binding["input_fields"]["condition_relation_type"]["path"] == (
        "condition_relations.condition_relation_type.mention"
    )
    assert composite_binding["input_fields"]["evidence_quotes"] == {
        "source": "evidence_record",
        "output": "quote_bundle",
        "allow_multiple": True,
        "required": False,
        "context_only": True,
    }
    assert composite_binding["input_fields"]["source_mentions"] == {
        "source": "payload",
        "path": "source_mentions",
        "required": False,
        "allow_multiple": True,
        "context_only": True,
    }
    # Composite binding is batchable.
    assert composite_binding["batch"]["enabled"] is True
    assert composite_binding["batch"]["family"] == "experimental_condition_validation"
    assert composite_binding["batch"]["max_size"] == 4

    # D4 stays blocked: no durable reference identity is available at chat-extraction time.
    blocked_fields = {
        "single_reference",
    }
    for field_path in blocked_fields:
        field = fields_by_path[field_path]
        assert field.definition_state.value == "in_development"
        assert field.metadata["validator_state"] == "under_development"
        assert field.metadata["definition_state_category"] == "blocked"
        binding = validator_bindings[field.metadata["validator_binding_id"]]
        assert binding["state_explanation"]

    # D2 + D3 full LinkML alignment: subject and ECO evidence-code fields are now ACTIVE (unblocked).
    activated_fields = {
        "disease_annotation_subject.subject_identifier": "disease_subject_materialization",
        "evidence_code_curies": "disease_evidence_code_lookup",
    }
    for field_path, binding_id in activated_fields.items():
        field = fields_by_path[field_path]
        assert field.metadata["validatable"] is True
        assert field.metadata["validator_state"] == "active"
        assert field.metadata["validator_binding_id"] == binding_id
        assert binding_id in validator_bindings

    # Per-element validation: ECO evidence codes, disease qualifier names, and
    # with/from gene identifiers are declared multivalued (bare field_path +
    # multivalued: true), so every staged element is validated, not just [0].
    for multivalued_path in (
        "evidence_code_curies",
        "disease_qualifier_names",
        "with_gene_identifiers",
    ):
        multivalued_field = fields_by_path[multivalued_path]
        assert multivalued_field.metadata["multivalued"] is True
        assert multivalued_field.multivalued is True

    for field_path in ("data_provider", "data_provider.abbreviation"):
        field = fields_by_path[field_path]
        assert field.definition_state.value == "stable"
        assert field.metadata["validator_state"] == "active"
        assert field.metadata["definition_state_category"] == "complete"
        binding = validator_bindings[field.metadata["validator_binding_id"]]
        assert binding["validator_agent"]["agent_id"] == "data_provider_validation"


def test_disease_pack_linkml_class_slot_attribute_and_range_refs_exist(tmp_path: Path):
    schema_cache_dir, _env_values = _cache_schema(tmp_path)
    index = _load_linkml_index(schema_cache_dir)
    metadata = _disease_pack().metadata

    provider_refs = tuple(_iter_linkml_provider_refs(metadata))
    assert provider_refs

    for provider_ref in provider_refs:
        assert provider_ref["commit"] == ALLIANCE_LINKML_COMMIT
        assert provider_ref["schema_ref"] == "alliance.linkml"

        class_name = provider_ref.get("class")
        if class_name is not None:
            assert (
                class_name in index["classes"]
            ), f"LinkML class {class_name} is missing from pinned schema"
            actual_file, class_definition = index["classes"][class_name]
            if "slot" not in provider_ref:
                _assert_source_file_matches(
                    provider_ref=provider_ref,
                    actual_file=actual_file,
                    ref_kind="class",
                    ref_name=class_name,
                )

            attribute_name = provider_ref.get("attribute")
            if attribute_name is not None:
                attributes = class_definition.get("attributes") or {}
                assert attribute_name in attributes
                if "range" in provider_ref:
                    assert attributes[attribute_name]["range"] == provider_ref["range"]

        slot_name = provider_ref.get("slot")
        if slot_name is not None:
            assert (
                slot_name in index["slots"]
            ), f"LinkML slot {slot_name} is missing from pinned schema"
            actual_file, _definition = index["slots"][slot_name]
            _assert_source_file_matches(
                provider_ref=provider_ref,
                actual_file=actual_file,
                ref_kind="slot",
                ref_name=slot_name,
            )

        _assert_range_exists(index, provider_ref)


def test_the_disease_pack_fixture_is_a_valid_pending_envelope():
    envelope = _pack_fixture_envelope()

    assert validate_pending_disease_envelope(envelope) == ()
    assert envelope.domain_pack_id == DISEASE_DOMAIN_PACK_ID
    assert envelope.schema_ref.schema_id == DISEASE_LINKML_SCHEMA_ID
    annotation = envelope.extracted_objects[0]
    assert annotation.status is CuratableObjectStatus.PENDING
    assert annotation.metadata[OBJECT_ROLE_METADATA_KEY] == "curatable_unit"
    # Every value is staged unvalidated: only a validator fills its identity (ALL-1283).
    assert annotation.payload["disease_annotation_object"]["curie"] is None
    assert annotation.payload["disease_annotation_object"]["lookup_outcome"] == "not_validated"
    assert field_path_exists(annotation.payload, "evidence_records[0].verified_quote")


def test_the_disease_pack_fixture_omits_legacy_semantic_stores():
    observed_keys = set(
        _iter_mapping_keys(_pack_fixture_envelope().model_dump(mode="python"))
    )
    assert FORBIDDEN_LEGACY_COLLECTIONS.isdisjoint(observed_keys)


def test_pending_disease_validator_rejects_legacy_semantic_store():
    envelope = _pack_fixture_envelope()
    legacy_envelope = envelope.model_copy(
        update={"metadata": {**envelope.metadata, "diseases": []}},
    )

    findings = validate_pending_disease_envelope(legacy_envelope)
    assert [finding.code for finding in findings] == [
        "alliance.disease.legacy_semantic_store_present"
    ]


def test_disease_evidence_code_lookup_validates_every_staged_element():
    """A 2+-element evidence_code_curies payload fans out to one validator target
    per element — every ECO code is validated, not just ``[0]``."""

    pack = _disease_pack()
    registry = DomainPackValidationRegistry.from_domain_pack(pack)
    evidence = ["IMP", "genetic interaction", "ECO:0000501"]
    staged = _staged_list(evidence, ("curie", "name"))
    staged[2]["proposed_curie"] = "ECO:0000501"  # the paper printed this one's ID
    envelope = DomainEnvelope(
        envelope_id="disease-multivalued-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneDiseaseAnnotation",
                pending_ref_id="gene-disease-1",
                payload={"evidence_code_curies": staged},
            )
        ],
    )

    matches = registry.match_bindings(
        envelope, states=[ValidationBindingState.ACTIVE]
    )
    evidence_matches = [
        match
        for match in matches
        if match.binding.binding_id == "disease_evidence_code_lookup"
        and match.field_definition is not None
    ]

    # One match per staged element, each indexed.
    assert [match.element_index for match in evidence_matches] == [0, 1, 2]
    assert [match.field_path for match in evidence_matches] == [
        "evidence_code_curies[0]",
        "evidence_code_curies[1]",
        "evidence_code_curies[2]",
    ]

    # Each element resolves its own curie into the validator request and write-back.
    requests = [
        build_domain_validation_request(match).request for match in evidence_matches
    ]
    assert [request.selected_inputs["label"] for request in requests] == evidence
    assert [request.selected_inputs.get("curie") for request in requests] == [None, None, "ECO:0000501"]
    assert [
        request.expected_result_fields["curie"] for request in requests
    ] == [
        "evidence_code_curies[0].curie",
        "evidence_code_curies[1].curie",
        "evidence_code_curies[2].curie",
    ]


def test_disease_qualifier_cv_lookup_validates_every_staged_element():
    """A 2+-element disease_qualifier_names payload fans out to one validator target
    per element — every qualifier name is validated, not just ``[0]``."""

    pack = _disease_pack()
    registry = DomainPackValidationRegistry.from_domain_pack(pack)
    qualifier_names = ["severe", "early-onset", "progressive"]
    envelope = DomainEnvelope(
        envelope_id="disease-qualifier-multivalued-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneDiseaseAnnotation",
                pending_ref_id="gene-disease-1",
                payload={"disease_qualifier_names": _staged_list(qualifier_names, ("name",))},
            )
        ],
    )

    matches = registry.match_bindings(
        envelope, states=[ValidationBindingState.ACTIVE]
    )
    qualifier_matches = [
        match
        for match in matches
        if match.binding.binding_id == "disease_qualifier_cv_lookup"
        and match.field_definition is not None
    ]

    # One match per staged element, each indexed.
    assert [match.element_index for match in qualifier_matches] == [0, 1, 2]
    assert [match.field_path for match in qualifier_matches] == [
        "disease_qualifier_names[0]",
        "disease_qualifier_names[1]",
        "disease_qualifier_names[2]",
    ]

    # Each element resolves its own term_name into the validator request and write-back.
    requests = [
        build_domain_validation_request(match).request for match in qualifier_matches
    ]
    assert [
        request.selected_inputs["term_name"] for request in requests
    ] == qualifier_names
    assert [
        request.expected_result_fields["term_name"] for request in requests
    ] == [
        "disease_qualifier_names[0].name",
        "disease_qualifier_names[1].name",
        "disease_qualifier_names[2].name",
    ]


def test_disease_relation_lookup_projects_sibling_expected_result_fields():
    pack = _disease_pack()
    registry = DomainPackValidationRegistry.from_domain_pack(pack)
    envelope = DomainEnvelope(
        envelope_id="disease-relation-projection-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneDiseaseAnnotation",
                pending_ref_id="gene-disease-1",
                payload={
                    "disease_relation": unresolved_value(
                        "implicated in", identity_keys=("name",)
                    ),
                    "disease_annotation_subject": unresolved_value(
                        "Appl",
                        identity_keys=("subject_identifier", "subject_label"),
                        subject_type="gene",
                    ),
                },
            )
        ],
    )
    matches = [
        match
        for match in registry.match_bindings(
            envelope,
            states=[ValidationBindingState.ACTIVE],
        )
        if match.binding.binding_id == "disease_relation_cv_lookup"
    ]
    assert len(matches) == 1
    request = build_domain_validation_request(matches[0]).request
    assert request is not None

    result = materialize_validator_results_into_envelope(
        envelope,
        pack.metadata,
        [
            ValidatorResultMaterializationInput(
                match=matches[0],
                request=request,
                result=result_with_history_receipt(DomainValidatorResultBase(
                    status="resolved",
                    request_id=request.request_id,
                    validator_binding_id=request.validator_binding_id,
                    validator_agent=request.validator_agent,
                    target=request.target,
                    resolved_values={
                        "term_name": "is_implicated_in",
                        "vocabulary": "Gene Disease Relation",
                        "internal_id": "4011",
                    },
                    resolved_objects=[],
                    missing_expected_fields=[],
                    candidates=[],
                    lookup_attempts=[
                        {
                            "provider": "agr_curation_query",
                            "method": "search_controlled_vocabulary",
                            "query": {
                                "vocabulary": "Gene Disease Relation",
                                "term_name": "is_implicated_in",
                            },
                            "result_count": 1,
                            "outcome": "success",
                        }
                    ],
                    curator_message="Resolved disease relation.",
                    explanation="Resolved relation vocabulary from fixture.",
                )),
            )
        ],
    )

    payload = result.envelope.extracted_objects[0].payload
    # The validator's term, vocabulary and id land on the relation value; the extractor's
    # chosen text stays as the value's mention.
    assert payload["disease_relation"] == {
        "name": "is_implicated_in",
        "vocabulary": "Gene Disease Relation",
        "id": "4011",
        "mention": "implicated in",
        "resolution_state": RESOLVED,
        "lookup_outcome": OUTCOME_MATCHED,
        "validator_explanation": "Resolved relation vocabulary from fixture.",
        "validator_curator_message": "Resolved disease relation.",
    }
    summaries = project_validation_summary_projections(
        result.envelope,
        envelope_revision=1,
        object_id="gene-disease-1",
    )
    assert {
        summary.field_path: summary.status.value
        for summary in summaries
        if summary.field_path is not None
    } == {
        "disease_relation.name": "resolved",
        "disease_relation.vocabulary": "resolved",
        "disease_relation.id": "resolved",
    }


def test_disease_condition_relation_lookup_projects_indexed_sibling_fields():
    pack = _disease_pack()
    registry = DomainPackValidationRegistry.from_domain_pack(pack)
    envelope = DomainEnvelope(
        envelope_id="disease-condition-relation-projection-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneDiseaseAnnotation",
                pending_ref_id="gene-disease-1",
                payload={
                    "condition_relations": [
                        {
                            "condition_relation_type": unresolved_value(
                                "has_condition", identity_keys=("name",)
                            ),
                            "conditions": [
                                {
                                    "condition_summary": "heat shock",
                                }
                            ],
                        }
                    ],
                },
            )
        ],
    )
    matches = [
        match
        for match in registry.match_bindings(
            envelope,
            states=[ValidationBindingState.ACTIVE],
        )
        if match.binding.binding_id == "disease_condition_relation_lookup"
    ]
    assert len(matches) == 1
    assert matches[0].field_path == "condition_relations[0].condition_relation_type.name"
    request = build_domain_validation_request(matches[0]).request
    assert request is not None
    assert request.expected_result_fields == {
        "term_name": "condition_relations[0].condition_relation_type.name",
        "vocabulary": "condition_relations[0].condition_relation_type.vocabulary",
        "internal_id": "condition_relations[0].condition_relation_type.id",
    }

    result = materialize_validator_results_into_envelope(
        envelope,
        pack.metadata,
        [
            ValidatorResultMaterializationInput(
                match=matches[0],
                request=request,
                result=result_with_history_receipt(DomainValidatorResultBase(
                    status="resolved",
                    request_id=request.request_id,
                    validator_binding_id=request.validator_binding_id,
                    validator_agent=request.validator_agent,
                    target=request.target,
                    resolved_values={
                        "term_name": "has_condition",
                        "vocabulary": "Condition Relation Type",
                        "internal_id": "200000001",
                    },
                    resolved_objects=[],
                    missing_expected_fields=[],
                    candidates=[],
                    lookup_attempts=[
                        {
                            "provider": "agr_curation_query",
                            "method": "search_controlled_vocabulary",
                            "query": {
                                "vocabulary": "Condition Relation Type",
                                "term_name": "has_condition",
                            },
                            "result_count": 1,
                            "outcome": "success",
                        }
                    ],
                    curator_message="Resolved condition relation.",
                    explanation="Resolved condition relation from fixture.",
                )),
            )
        ],
    )

    relation_type = result.envelope.extracted_objects[0].payload["condition_relations"][0][
        "condition_relation_type"
    ]
    assert relation_type == {
        "name": "has_condition",
        "vocabulary": "Condition Relation Type",
        "id": "200000001",
        "mention": "has_condition",
        "resolution_state": RESOLVED,
        "lookup_outcome": OUTCOME_MATCHED,
        "validator_explanation": "Resolved condition relation from fixture.",
        "validator_curator_message": "Resolved condition relation.",
    }
    summaries = project_validation_summary_projections(
        result.envelope,
        envelope_revision=1,
        object_id="gene-disease-1",
    )
    assert {
        summary.field_path: summary.status.value
        for summary in summaries
        if summary.field_path is not None
    } == {
        "condition_relations[0].condition_relation_type.name": "resolved",
        "condition_relations[0].condition_relation_type.vocabulary": "resolved",
        "condition_relations[0].condition_relation_type.id": "resolved",
    }


def test_disease_with_gene_validation_validates_every_staged_element():
    """A 2+-element with_gene_identifiers payload fans out to one validator target
    per element — every with/from gene is validated, not just ``[0]``."""

    pack = _disease_pack()
    registry = DomainPackValidationRegistry.from_domain_pack(pack)
    gene_wordings = ["Appl", "Psn", "FBgn0000003"]
    staged = _staged_list(gene_wordings, ("primary_external_id", "gene_symbol", "taxon"))
    staged[2]["proposed_primary_external_id"] = "FB:FBgn0000003"  # the paper printed this ID
    envelope = DomainEnvelope(
        envelope_id="disease-with-gene-multivalued-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneDiseaseAnnotation",
                pending_ref_id="gene-disease-1",
                payload={"with_gene_identifiers": staged},
            )
        ],
    )

    matches = registry.match_bindings(
        envelope, states=[ValidationBindingState.ACTIVE]
    )
    with_gene_matches = [
        match
        for match in matches
        if match.binding.binding_id == "disease_with_gene_validation"
        and match.field_definition is not None
    ]

    # One match per staged element, each indexed.
    assert [match.element_index for match in with_gene_matches] == [0, 1, 2]
    assert [match.field_path for match in with_gene_matches] == [
        "with_gene_identifiers[0]",
        "with_gene_identifiers[1]",
        "with_gene_identifiers[2]",
    ]

    # Each element sends its own paper wording (and any printed ID) and gets its own write-back.
    requests = [
        build_domain_validation_request(match).request for match in with_gene_matches
    ]
    assert [request.selected_inputs["mention"] for request in requests] == gene_wordings
    assert [request.selected_inputs.get("proposed_gene_id") for request in requests] == [
        None, None, "FB:FBgn0000003",
    ]
    assert [
        request.expected_result_fields["primary_external_id"] for request in requests
    ] == [
        "with_gene_identifiers[0].primary_external_id",
        "with_gene_identifiers[1].primary_external_id",
        "with_gene_identifiers[2].primary_external_id",
    ]


# ---------------------------------------------------------------------------
# Per-element validator BATCHING for the three multivalued disease fields.
#
# These guard the batch optimization: a multivalued field fans out to one
# validation request per element, and the three opted-in bindings must group
# those per-element requests into a SINGLE batch run (not N individual runs)
# while still mapping each result back to its own request_id (resolved stays
# resolved — batching must not regress the working N-individual-call path).
# ---------------------------------------------------------------------------

_BATCH_ENABLED_DISEASE_BINDINGS = {
    "disease_evidence_code_lookup",
    "disease_qualifier_cv_lookup",
    "disease_with_gene_validation",
}


def _disease_result_payload(request, *, resolved_values: dict[str, Any]):
    """A minimal resolved DomainValidatorResultBase-compatible payload."""

    return {
        "status": "resolved",
        "request_id": request.request_id,
        "validator_binding_id": request.validator_binding_id,
        "validator_agent": request.validator_agent.model_dump(mode="json"),
        "target": request.target.model_dump(mode="json"),
        "resolved_values": resolved_values,
        "resolved_objects": [
            {
                "object_type": "DiseaseAnnotationInput",
                "canonical_id": next(iter(resolved_values.values()), None),
                "payload": dict(resolved_values),
            }
        ],
        "missing_expected_fields": [],
        "candidates": [],
        "lookup_attempts": [
            {
                "provider": "deterministic_contract_lookup",
                "method": "exact_match",
                "query": dict(resolved_values),
                "result_count": 1,
                "outcome": "success",
            }
        ],
        "curator_message": None,
        "explanation": "Deterministic batch contract result.",
    }


def test_three_multivalued_disease_bindings_are_batch_enabled():
    """The three multivalued disease bindings must opt into batch execution with
    a unique family so per-element requests for one field group into one batch."""

    pack = _disease_pack()
    registry = DomainPackValidationRegistry.from_domain_pack(pack)
    by_id = {
        binding.binding_id: binding
        for binding in registry.bindings
        if binding.binding_id in _BATCH_ENABLED_DISEASE_BINDINGS
    }

    assert set(by_id) == _BATCH_ENABLED_DISEASE_BINDINGS

    families = set()
    for binding_id, binding in by_id.items():
        assert binding.batch_enabled is True, binding_id
        assert binding.batch_family, binding_id
        assert binding.batch_max_size and binding.batch_max_size >= 2, binding_id
        families.add(binding.batch_family)

    # Distinct families keep the three bindings in separate batch groups.
    assert len(families) == len(by_id)


def test_evidence_code_multivalued_field_groups_into_one_batch():
    """A 2-element evidence_code_curies field drives EXACTLY ONE batch run that
    receives both jobs and maps each result back to its own request_id resolved
    — proving the batched-agent path resolves the same elements the individual
    path would, with no regression to unresolved."""

    pack = _disease_pack()
    evidence_code_curies = ["ECO:0000315", "ECO:0000316"]
    staged = _staged_list(["IMP", "IGI"], ("curie", "name"))
    for value, curie in zip(staged, evidence_code_curies):
        value["proposed_curie"] = curie  # the paper printed each ECO ID
    envelope = DomainEnvelope(
        envelope_id="disease-evidence-batch-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneDiseaseAnnotation",
                pending_ref_id="gene-disease-batch-1",
                payload={"evidence_code_curies": staged},
            )
        ],
    )

    batch_calls: list[list[str]] = []

    def _single_runner(request, *, binding):
        # The evidence-code binding is batch-enabled; it must NOT fall back to
        # the single runner. Other always-on bindings (e.g. the constant
        # annotation_type CV lookup) legitimately resolve via the single runner.
        if binding.binding_id == "disease_evidence_code_lookup":
            raise AssertionError(
                "batch-enabled evidence_code binding must use the batch runner, "
                "not the single runner"
            )
        return _disease_result_payload(
            request,
            resolved_values=dict(request.selected_inputs),
        )

    def _batch_runner(jobs, *, binding):
        batch_calls.append(
            [job.request.selected_inputs.get("curie") for job in jobs]
        )
        return [
            _disease_result_payload(
                job.request,
                resolved_values={
                    "curie": job.request.selected_inputs["curie"],
                    "label": job.request.selected_inputs["label"],
                },
            )
            for job in jobs
        ]

    result = dispatch_active_validator_bindings(
        envelope,
        pack,
        runner=_single_runner,
        batch_runner=_batch_runner,
        max_parallel_validators=1,
    )

    evidence_results = [
        item
        for item in result.validator_results
        if item.validator_binding_id == "disease_evidence_code_lookup"
    ]

    # Exactly one batch run handled both elements.
    assert batch_calls == [evidence_code_curies]
    assert result.batch_validator_run_count >= 1

    # Both elements resolved, mapped back to their own request_id + curie.
    assert len(evidence_results) == 2
    assert {item.status for item in evidence_results} == {"resolved"}
    resolved_curies = sorted(
        item.resolved_values.get("curie") for item in evidence_results
    )
    assert resolved_curies == sorted(evidence_code_curies)
    assert len({item.request_id for item in evidence_results}) == 2


def _condition_relation_type(mention: str) -> dict[str, Any]:
    return unresolved_value(mention, identity_keys=("name",))


def _condition_term(mention: str, proposed_curie: str) -> dict[str, Any]:
    return unresolved_value(mention, identity_keys=("curie",), proposed_curie=proposed_curie)


def _two_condition_payload() -> dict[str, Any]:
    """A disease annotation carrying one relation with TWO experimental conditions."""

    return {
        "mention": "rapamycin-modulated disease model",
        "disease_annotation_object": unresolved_value(
            "rapamycin-modulated disease model",
            identity_keys=("curie", "name"),
            proposed_curie="DOID:0050730",
        ),
        "role": "primary",
        "confidence": "high",
        "data_provider": unresolved_value("MGI", identity_keys=("abbreviation",)),
        "source_mentions": ["rapamycin-modulated disease model"],
        "evidence_record_ids": ["evidence-1"],
        "evidence_records": [
            {
                "evidence_record_id": "evidence-1",
                "verified_quote": "treated with 3 pM rapamycin at 37C",
                "page": 2,
                "section": "Results",
                "chunk_id": "chunk-9",
            }
        ],
        "condition_relations": [
            {
                "condition_relation_type": _condition_relation_type("has_condition"),
                "conditions": [
                    {
                        "condition_class": _condition_term("chemical treatment", "ZECO:0000111"),
                        "condition_chemical": _condition_term("rapamycin", "CHEBI:9168"),
                        "condition_summary": "treated with 3 pM rapamycin",
                    },
                    {
                        "condition_class": _condition_term("temperature exposure", "ZECO:0000160"),
                        "condition_summary": "incubated at 37C",
                    },
                ],
            }
        ],
    }


def test_experimental_condition_binding_fans_out_one_composite_per_condition():
    pack = _disease_pack()
    registry = DomainPackValidationRegistry.from_domain_pack(pack)
    envelope = DomainEnvelope(
        envelope_id="disease-conditions-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="DiseaseAnnotation",
                pending_ref_id="disease-conditions-1",
                payload=_two_condition_payload(),
            )
        ],
    )

    matches = registry.match_bindings(
        envelope, states=[ValidationBindingState.ACTIVE]
    )

    # The composite binding fans out ONE match per ExperimentalCondition (2 conditions -> 2).
    composite_matches = [
        match
        for match in matches
        if match.binding.binding_id == "experimental_condition_validation"
    ]
    assert len(composite_matches) == 2
    # Each composite target is a distinct nested ExperimentalCondition object.
    assert [match.field_path for match in composite_matches] == [
        "condition_relations[0].conditions[0]",
        "condition_relations[0].conditions[1]",
    ]
    assert [match.element_index_path for match in composite_matches] == [(0, 0), (0, 1)]

    # The relation-type CV lookup fans out PER RELATION (1 relation -> 1 match).
    relation_matches = [
        match
        for match in matches
        if match.binding.binding_id == "disease_condition_relation_lookup"
    ]
    assert len(relation_matches) == 1
    assert relation_matches[0].field_path == (
        "condition_relations[0].condition_relation_type.name"
    )

    # Each per-condition composite request resolves THIS condition's own components AND the
    # shared relation context (the sibling under the outer multivalued list).
    requests = [build_domain_validation_request(match) for match in composite_matches]
    first = requests[0].request
    second = requests[1].request
    assert first is not None
    assert second is not None

    # Each component's proposed CURIE and paper wording reach the composite validator.
    assert first.selected_inputs["condition_class_curie"] == "ZECO:0000111"
    assert first.selected_inputs["condition_class_name"] == "chemical treatment"
    assert first.selected_inputs["condition_chemical_curie"] == "CHEBI:9168"
    assert first.selected_inputs["condition_chemical_name"] == "rapamycin"
    assert first.selected_inputs["condition_statement"] == "treated with 3 pM rapamycin"
    # Relation context substituted from the OUTER multivalued index (relation 0).
    assert first.selected_inputs["condition_relation_type"] == "has_condition"
    assert first.selected_inputs["source_mentions"] == [
        "rapamycin-modulated disease model"
    ]

    assert second.selected_inputs["condition_class_curie"] == "ZECO:0000160"
    # The second condition stated no chemical -> that optional component is absent.
    assert "condition_chemical_curie" not in second.selected_inputs
    assert second.selected_inputs["condition_statement"] == "incubated at 37C"
    assert second.selected_inputs["condition_relation_type"] == "has_condition"
    assert second.selected_inputs["source_mentions"] == [
        "rapamycin-modulated disease model"
    ]

    # The two composite requests are distinct and target their own indexed condition.
    assert first.target.field_path == "condition_relations[0].conditions[0]"
    assert second.target.field_path == "condition_relations[0].conditions[1]"
    assert first.request_id != second.request_id
    # Both carry the annotation's backend-resolved evidence (evidence contract: no LLM quote).
    assert first.evidence and first.evidence[0]["verified_quote"]


def test_two_relations_fan_out_per_relation_and_per_condition():
    """Two condition_relations, each with conditions, exercise BOTH fan-out levels."""

    pack = _disease_pack()
    registry = DomainPackValidationRegistry.from_domain_pack(pack)
    payload = _two_condition_payload()
    # Add a SECOND relation holding one condition.
    payload["condition_relations"].append(
        {
            "condition_relation_type": _condition_relation_type("induced_by"),
            "conditions": [
                {
                    "condition_class": _condition_term("radiation exposure", "ZECO:0000240"),
                    "condition_summary": "exposed to ionizing radiation",
                }
            ],
        }
    )
    envelope = DomainEnvelope(
        envelope_id="disease-conditions-2rel-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="DiseaseAnnotation",
                pending_ref_id="disease-conditions-2rel-1",
                payload=payload,
            )
        ],
    )

    matches = registry.match_bindings(
        envelope, states=[ValidationBindingState.ACTIVE]
    )
    composite_matches = [
        match
        for match in matches
        if match.binding.binding_id == "experimental_condition_validation"
    ]
    # 2 conditions in relation 0 + 1 condition in relation 1 = 3 composite validations.
    assert [match.field_path for match in composite_matches] == [
        "condition_relations[0].conditions[0]",
        "condition_relations[0].conditions[1]",
        "condition_relations[1].conditions[0]",
    ]
    # The relation-type CV lookup fans out per relation (2 relations -> 2 matches).
    relation_matches = [
        match
        for match in matches
        if match.binding.binding_id == "disease_condition_relation_lookup"
    ]
    assert [match.field_path for match in relation_matches] == [
        "condition_relations[0].condition_relation_type.name",
        "condition_relations[1].condition_relation_type.name",
    ]

    # The condition in relation 1 resolves relation 1's relation type (outer index substituted).
    requests = {
        match.field_path: build_domain_validation_request(match).request
        for match in composite_matches
    }
    assert (
        requests["condition_relations[1].conditions[0]"].selected_inputs[
            "condition_relation_type"
        ]
        == "induced_by"
    )
    assert (
        requests["condition_relations[0].conditions[0]"].selected_inputs[
            "condition_relation_type"
        ]
        == "has_condition"
    )


# --- ALL-1283: validator write-back onto resolvable values --------------------------------------


def _validator_result(request, *, status: str, resolved_values: dict[str, Any], outcome: str):
    return result_with_history_receipt(DomainValidatorResultBase(
        status=status,
        request_id=request.request_id,
        validator_binding_id=request.validator_binding_id,
        validator_agent=request.validator_agent,
        target=request.target,
        resolved_values=resolved_values,
        resolved_objects=[],
        missing_expected_fields=[],
        candidates=[],
        lookup_attempts=[
            {
                "provider": "agr_curation_query",
                "method": "search_ontology_terms",
                "query": {"term": "fixture"},
                "result_count": 1 if outcome == "success" else 0,
                "outcome": outcome,
            }
        ],
        curator_message="Fixture decision.",
        explanation="Fixture explanation.",
    ))


def _materialize(envelope: DomainEnvelope, binding_id: str, decide) -> dict[str, Any]:
    pack = _disease_pack()
    registry = DomainPackValidationRegistry.from_domain_pack(pack)
    matches = [
        match
        for match in registry.match_bindings(envelope, states=[ValidationBindingState.ACTIVE])
        if match.binding.binding_id == binding_id
    ]
    inputs = []
    seen: set[str] = set()
    for match in matches:
        request = build_domain_validation_request(match).request
        assert request is not None
        if request.request_id in seen:
            continue
        seen.add(request.request_id)
        inputs.append(
            ValidatorResultMaterializationInput(match=match, request=request, result=decide(request))
        )
    result = materialize_validator_results_into_envelope(envelope, pack.metadata, inputs)
    return result.envelope.extracted_objects[0].payload


def _term_envelope() -> DomainEnvelope:
    return DomainEnvelope(
        envelope_id="disease-writeback-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneDiseaseAnnotation",
                pending_ref_id="gene-disease-1",
                payload={
                    "mention": "Andersen syndrome",
                    "disease_annotation_object": unresolved_value(
                        "Andersen syndrome",
                        identity_keys=("curie", "name"),
                        proposed_curie="DOID:0050434",
                    ),
                    "source_mentions": ["Andersen syndrome"],
                },
            )
        ],
    )


def test_disease_term_resolves_in_place_and_keeps_the_paper_wording():
    def decide(request):
        assert request.selected_inputs["label"] == "Andersen syndrome"
        assert request.selected_inputs["curie"] == "DOID:0050434"
        return _validator_result(
            request,
            status="resolved",
            resolved_values={"curie": "DOID:0050434", "label": "Andersen-Tawil syndrome"},
            outcome="success",
        )

    payload = _materialize(_term_envelope(), "disease_ontology_term_lookup", decide)

    assert payload["disease_annotation_object"] == {
        "proposed_curie": "DOID:0050434",
        "curie": "DOID:0050434",
        "name": "Andersen-Tawil syndrome",
        "mention": "Andersen syndrome",
        "resolution_state": RESOLVED,
        "lookup_outcome": OUTCOME_MATCHED,
        "validator_explanation": "Fixture explanation.",
        "validator_curator_message": "Fixture decision.",
    }


def test_unresolved_disease_term_records_why_and_never_gains_an_identity():
    def decide(request):
        return _validator_result(request, status="unresolved", resolved_values={}, outcome="not_found")

    payload = _materialize(_term_envelope(), "disease_ontology_term_lookup", decide)

    term = payload["disease_annotation_object"]
    assert term["resolution_state"] == "unresolved"
    assert term["lookup_outcome"] == "not_found"
    assert term["curie"] is None
    assert term["name"] is None
    assert term["mention"] == "Andersen syndrome"
    assert term["validator_explanation"] == "Fixture explanation."


def _review_list(envelope, payload, field_path):
    obj = envelope.extracted_objects[0].model_copy(update={"payload": payload})
    [row] = DomainPackMetadataReviewRowMaterializer(_disease_pack().metadata).materialize(
        envelope.model_copy(update={"extracted_objects": [obj]}), envelope_revision=2,
    )
    return next(field for field in row.metadata["workspace_fields"] if field["field_path"] == field_path)


def test_each_evidence_code_records_its_own_validator_result():
    envelope = DomainEnvelope(
        envelope_id="disease-eco-writeback-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneDiseaseAnnotation",
                pending_ref_id="gene-disease-1",
                payload={"evidence_code_curies": _staged_list(["mutant phenotype", "IGI"], ("curie", "name"))},
            )
        ],
    )

    def decide(request):
        if request.selected_inputs["label"] == "mutant phenotype":
            return _validator_result(
                request, status="resolved", outcome="success",
                resolved_values={"curie": "ECO:0000315", "label": "mutant phenotype evidence used in manual assertion"},
            )
        return _validator_result(request, status="unresolved", resolved_values={}, outcome="not_found")

    payload = _materialize(envelope, "disease_evidence_code_lookup", decide)

    resolved, unresolved = payload["evidence_code_curies"]
    assert (resolved["curie"], resolved["resolution_state"], resolved["mention"]) == (
        "ECO:0000315",
        RESOLVED,
        "mutant phenotype",
    )
    assert (unresolved["curie"], unresolved["resolution_state"], unresolved["lookup_outcome"]) == (
        None,
        "unresolved",
        "not_found",
    )
    assert unresolved["mention"] == "IGI"
    assert resolved["name"] == "mutant phenotype evidence used in manual assertion"
    assert unresolved["name"] is None
    field = _review_list(envelope, payload, "evidence_code_curies")
    first, second = field["resolution"]["values"]
    assert first["primary_label"] == resolved["name"]
    assert first["identifier_text"] == resolved["curie"]
    assert second["primary_label"] is None
    assert field["primary_label"] is None
    assert field["resolution"]["display_text"] == f"{resolved['name']} (ECO:0000315) | UNRESOLVED"


def test_with_gene_writes_back_symbol_and_taxon_per_element():
    envelope = _term_envelope()
    envelope.extracted_objects[0].payload["with_gene_identifiers"] = _staged_list(
        ["Lrrk2", "TP53"], ("primary_external_id", "gene_symbol", "taxon"),
    )

    def decide(request):
        symbol = request.selected_inputs["mention"]
        identifier, taxon = {
            "Lrrk2": ("MGI:1913975", "NCBITaxon:10090"),
            "TP53": ("HGNC:11998", "NCBITaxon:9606"),
        }[symbol]
        return _validator_result(
            request, status="resolved", outcome="success",
            resolved_values={"primary_external_id": identifier, "symbol": symbol, "taxon": taxon},
        )

    payload = _materialize(envelope, "disease_with_gene_validation", decide)
    assert [(item["gene_symbol"], item["taxon"]) for item in payload["with_gene_identifiers"]] == [
        ("Lrrk2", "NCBITaxon:10090"), ("TP53", "NCBITaxon:9606"),
    ]
    field = _review_list(envelope, payload, "with_gene_identifiers")
    assert [(item["primary_label"], item["identifier_text"]) for item in field["resolution"]["values"]] == [
        ("Lrrk2 (Mus musculus)", "MGI:1913975"), ("TP53 (Homo sapiens)", "HGNC:11998"),
    ]


def test_each_condition_component_records_its_own_composite_decision():
    """ALL-1283 Q3: the composite condition validator's per-component decisions land on each
    component; an absent component is untouched and the relation type keeps its own state."""

    envelope = DomainEnvelope(
        envelope_id="disease-condition-writeback-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneDiseaseAnnotation",
                pending_ref_id="gene-disease-1",
                payload=_two_condition_payload(),
            )
        ],
    )

    def decide(request):
        assert "condition_id_curie" in request.expected_result_fields
        result = _validator_result(request, status="unresolved", resolved_values={}, outcome="not_found")
        if request.target.field_path.endswith("conditions[0]"):
            resolutions = {
                "condition_class_curie": {
                    "status": "resolved", "lookup_outcome": "matched",
                    "resolved_values": {
                        "condition_class_curie": "ZECO:0000111",
                        "condition_class_name": "chemical treatment",
                    },
                    "explanation": "Class matches.",
                },
                "condition_chemical_curie": {
                    "status": "unresolved", "lookup_outcome": "not_found",
                    "explanation": "No ChEBI term for this CURIE.",
                },
            }
        else:
            resolutions = {
                "condition_class_curie": {
                    "status": "unresolved", "lookup_outcome": "not_validated",
                    "explanation": "Not checked.",
                },
            }
        return result.model_copy(update={"field_resolutions": {
            key: ValidatorFieldResolution.model_validate(value) for key, value in resolutions.items()
        }})

    payload = _materialize(envelope, "experimental_condition_validation", decide)

    first, second = payload["condition_relations"][0]["conditions"]
    assert first["condition_class"]["resolution_state"] == RESOLVED
    assert (first["condition_class"]["curie"], first["condition_class"]["name"]) == (
        "ZECO:0000111",
        "chemical treatment",
    )
    assert first["condition_class"]["mention"] == "chemical treatment"
    assert first["condition_chemical"]["resolution_state"] == "unresolved"
    assert first["condition_chemical"]["lookup_outcome"] == "not_found"
    assert first["condition_chemical"]["curie"] is None
    assert first["condition_chemical"]["validator_explanation"] == "No ChEBI term for this CURIE."
    assert "condition_id" not in first
    assert second["condition_class"]["lookup_outcome"] == "not_validated"
    assert payload["condition_relations"][0]["condition_relation_type"]["lookup_outcome"] == "not_validated"


# --- ALL-1283: disease records stored in the previous format ------------------------------------


def _previous_format_payload() -> dict[str, Any]:
    """A GeneDiseaseAnnotation payload exactly as the builder stored it before ALL-1283."""

    return {
        "annotation_kind": "disease_assertion",
        "annotation_type_name": "manually_curated",
        "mention": "Alzheimer's disease",
        "disease_annotation_object": {"curie": "DOID:10652", "name": "Alzheimer's disease"},
        "disease_annotation_subject": {
            "resolution_state": "pending_entity_resolution",
            "subject_identifier": "FB:FBgn0000108",
            "subject_label": "Appl",
            "subject_type": "gene",
        },
        "role": "model_context",
        "confidence": "high",
        "data_provider": {"abbreviation": "FB"},
        "disease_relation_name": "is_implicated_in",
        "disease_relation_vocabulary": "Disease Relation",
        "disease_relation_id": "4011",
        "evidence_code_curies": ["ECO:0000315"],
        "genetic_sex_name": "male",
        "disease_qualifier_names": ["severity_of"],
        "with_gene_identifiers": ["FB:FBgn0003089"],
        "source_mentions": ["a transgenic Drosophila model of Alzheimer's disease"],
        "rationale": "Stored before the extracted-vs-validated contract.",
        "negated": False,
    }


def test_previous_format_disease_values_display_as_legacy_paper_wording_only():
    from agr_ai_curation_alliance.domain_packs.disease.legacy import (
    is_previous_format,
    previous_format_display_payload,
)

    from src.lib.domain_packs.resolvable_values import declared_resolvable_fields, effective_payload

    stored = _previous_format_payload()
    reshaped = previous_format_display_payload(stored)
    # The mapper only reshapes (no state); the shared legacy rule reads the values once.
    assert reshaped["disease_relation"] == {
        "name": "is_implicated_in", "vocabulary": "Disease Relation", "id": "4011",
    }
    # List elements stay as stored; the shared legacy rule reads plain strings at declared paths.
    assert reshaped["evidence_code_curies"] == ["ECO:0000315"]
    display = effective_payload(
        reshaped,
        declared_resolvable_fields(_disease_pack().metadata, "GeneDiseaseAnnotation"),
        object_metadata={},
    )

    assert is_previous_format(stored)
    assert stored == _previous_format_payload()  # The stored record is never rewritten.
    assert display["disease_relation"]["mention"] == "is_implicated_in (legacy, unverified)"
    assert display["disease_relation"]["name"] is None
    assert display["disease_relation"]["lookup_outcome"] == "legacy_unverified"
    assert display["annotation_type"]["mention"] == "manually_curated (legacy, unverified)"
    assert display["genetic_sex"]["mention"] == "male (legacy, unverified)"
    assert display["evidence_code_curies"][0]["mention"] == "ECO:0000315 (legacy, unverified)"
    assert display["evidence_code_curies"][0]["curie"] is None
    assert display["disease_qualifier_names"][0]["mention"] == "severity_of (legacy, unverified)"
    assert display["with_gene_identifiers"][0]["mention"] == "FB:FBgn0003089 (legacy, unverified)"
    for previous_key in ("disease_relation_name", "disease_relation_vocabulary", "disease_relation_id",
                         "genetic_sex_name", "annotation_type_name"):
        assert previous_key not in display
    assert not is_previous_format(
        _annotation_payload_from_builder()
    ), "current builder output is never read as the previous format"


def _annotation_payload_from_builder() -> dict[str, Any]:
    return {
        "mention": "Alzheimer's disease",
        "disease_annotation_object": unresolved_value("Alzheimer's disease", identity_keys=("curie", "name")),
        "data_provider": unresolved_value("FB", identity_keys=("abbreviation",)),
        "evidence_code_curies": _staged_list(["ECO:0000315"], ("curie", "name")),
    }


def test_previous_format_disease_record_gets_one_revalidation_finding():
    from agr_ai_curation_alliance.domain_packs.disease.legacy import (
    PREVIOUS_FORMAT_MESSAGE,
    validate_disease_envelope,
)

    envelope = DomainEnvelope(
        envelope_id="disease-previous-format-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneDiseaseAnnotation",
                pending_ref_id="gene-disease-old",
                payload=_previous_format_payload(),
            ),
            CuratableObjectEnvelope(
                object_type="GeneDiseaseAnnotation",
                pending_ref_id="gene-disease-new",
                payload=_annotation_payload_from_builder(),
            ),
        ],
    )

    finding, = validate_disease_envelope(envelope)

    assert finding.message == PREVIOUS_FORMAT_MESSAGE
    assert finding.message == "Recorded in the previous disease format; re-run extraction to validate."
    assert finding.object_ref.pending_ref_id == "gene-disease-old"


def test_previous_format_disease_record_reads_as_legacy_in_review_rows():
    from agr_ai_curation_alliance.domain_packs.disease.legacy import DiseaseReviewRowMaterializer

    stored = _previous_format_payload()
    envelope = DomainEnvelope(
        envelope_id="disease-previous-format-review-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneDiseaseAnnotation",
                pending_ref_id="gene-disease-old",
                payload=stored,
                evidence_record_ids=[],
            )
        ],
    )

    [row] = DiseaseReviewRowMaterializer(metadata=_disease_pack().metadata).materialize(
        envelope, envelope_revision=1
    )

    fields = {field["field_path"]: field["value"] for field in row.metadata["workspace_fields"]}
    assert fields["disease_relation.mention"] == "is_implicated_in (legacy, unverified)"
    assert fields["disease_relation.name"] is None
    assert envelope.extracted_objects[0].payload == _previous_format_payload()


def test_old_disease_record_gets_exactly_the_one_previous_format_finding():
    """The previous-format finding marks the object not validatable: structural checks and
    validator dispatch skip it, so the curator sees only that one finding."""

    from agr_ai_curation_alliance.domain_packs.disease.legacy import (
    PREVIOUS_FORMAT_FINDING_CODE,
    validate_disease_envelope,
)
    from src.lib.domain_packs.structural_checks import run_domain_envelope_structural_checks

    envelope = DomainEnvelope(
        envelope_id="disease-previous-format-pipeline-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneDiseaseAnnotation",
                pending_ref_id="gene-disease-old",
                payload=_previous_format_payload(),
            )
        ],
    )
    finding, = validate_disease_envelope(envelope)
    assert finding.details["not_validatable"] is True
    flagged = envelope.model_copy(update={"validation_findings": [finding]})

    structural = run_domain_envelope_structural_checks(flagged, _disease_pack())

    def runner(request, *, binding):
        raise AssertionError(f"no validator runs on a previous-format record: {binding.binding_id}")

    dispatched = dispatch_active_validator_bindings(flagged, _disease_pack(), runner=runner)

    assert structural.appended_findings == ()
    assert dispatched.appended_findings == ()
    assert [item.code for item in flagged.validation_findings] == [PREVIOUS_FORMAT_FINDING_CODE]


def test_extractor_proposals_are_declared_but_never_export_columns():
    from src.lib.flows.export_fields import _pack_export_fields

    pack = _disease_pack()
    proposal_fields = [
        field.field_path
        for obj in pack.metadata.object_definitions
        for field in obj.fields
        if ".proposed_" in field.field_path
    ]
    catalog_paths = {entry["payload_path"] for entry in _pack_export_fields(pack)}

    assert proposal_fields
    assert catalog_paths.isdisjoint(proposal_fields)
    assert "disease_annotation_object.mention" in catalog_paths


@pytest.mark.parametrize("output_format", ["csv", "tsv"])
def test_review_labels_preserve_saved_disease_exports(output_format):
    from src.lib.flows.export_fields import _pack_export_fields, source_catalog
    from src.lib.flows.output_projection import FlowOutputColumnSpec, FlowOutputProjectionPlan, FlowOutputSelectedSource
    from src.lib.flows.selected_export import selection_errors

    # Saved from the disease catalog at 3620c550 with no execution receipt.
    saved_fingerprint = "sha256:0653cf0b81a0521c6a07997cf5dfb3a849839774cd13c3c319c367d298a1f542"
    plan = FlowOutputProjectionPlan(
        format=output_format,
        row_source="object",
        row_strategy="wide_union",
        selection_mode="selected_fields",
        selected_sources=[FlowOutputSelectedSource(node_id="disease", schema_fingerprint=saved_fingerprint)],
        columns=[
            FlowOutputColumnSpec(
                key="disease_id",
                source_node_id="disease",
                field_ref="object.pack.GeneDiseaseAnnotation.disease_annotation_object.curie",
            )
        ],
    )
    catalog = source_catalog(_pack_export_fields(_disease_pack()))
    assert selection_errors(plan, {"disease": catalog}, output_format) == []
    assert catalog["schema_fingerprint"] == saved_fingerprint


def test_a_curator_edit_never_makes_a_current_record_the_previous_format():
    """Review #7: only a record with no contract state at all is the previous format."""

    from agr_ai_curation_alliance.domain_packs.disease.legacy import (
    is_previous_format,
    validate_disease_envelope,
)

    edited = {
        **_annotation_payload_from_builder(),
        "annotation_type": unresolved_value("manually_curated", identity_keys=("name",)),
        # A curator replaced the term with a bare edit and typed a with/from gene as text.
        "disease_annotation_object": {"curie": "DOID:10652", "name": "Alzheimer's disease"},
        "with_gene_identifiers": ["FB:FBgn0003089"],
    }
    envelope = DomainEnvelope(
        envelope_id="disease-edited-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneDiseaseAnnotation",
                pending_ref_id="gene-disease-edited",
                payload=edited,
            )
        ],
    )

    assert not is_previous_format(edited)
    assert validate_disease_envelope(envelope) == ()
    assert is_previous_format(_previous_format_payload())


def test_a_later_unresolved_result_overrules_a_resolved_disease_term():
    """The validator is the authority: re-validating a resolved term as unresolved keeps the
    overruled identity only under overruled_* (informational), leaves the extractor's
    proposal untouched, and the export then blocks on it."""

    def resolve(request):
        return _validator_result(
            request, status="resolved",
            resolved_values={"curie": "DOID:0050434", "label": "Andersen-Tawil syndrome"},
            outcome="success",
        )

    resolved_payload = _materialize(_term_envelope(), "disease_ontology_term_lookup", resolve)
    resolved_envelope = _term_envelope()
    resolved_envelope.extracted_objects[0].payload.update(resolved_payload)

    def overrule(request):
        return _validator_result(request, status="unresolved", resolved_values={}, outcome="not_found")

    payload = _materialize(resolved_envelope, "disease_ontology_term_lookup", overrule)

    term = payload["disease_annotation_object"]
    assert (term["resolution_state"], term["lookup_outcome"]) == ("unresolved", "not_found")
    assert (term["curie"], term["name"]) == (None, None)
    assert (term["overruled_curie"], term["overruled_name"]) == ("DOID:0050434", "Andersen-Tawil syndrome")
    assert term["proposed_curie"] == "DOID:0050434"
    assert "proposed_name" not in term
    assert term["mention"] == "Andersen syndrome"

    from agr_ai_curation_alliance.domain_packs._resolvable_payloads import export_identity

    identity, blocker = export_identity(
        candidate={"object": {"metadata": {}}}, payload=payload, field_path="disease_annotation_object",
        identity_keys=("curie", "name"), code="fixture.unresolved", label="Disease term",
    )
    assert identity is None
    assert blocker["details"]["lookup_outcome"] == "not_found"


# --- ALL-1283: the curator validation override ---------------------------------------------------


def _override_envelope() -> DomainEnvelope:
    payload = {
        **_two_condition_payload(),
        "disease_relation": unresolved_value("implicated in", identity_keys=("name",)),
        "evidence_code_curies": _staged_list(["ECO:0000315", "IMP"], ("curie", "name")),
        "annotation_type": unresolved_value("manually_curated", identity_keys=("name",)),
    }
    return DomainEnvelope(
        envelope_id="disease-override-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[
            CuratableObjectEnvelope(object_type="GeneDiseaseAnnotation", object_id="gda-1", payload=payload)
        ],
    )


def _curator_patch(envelope: DomainEnvelope, field_path: str, value: Any, *, before: Any, identity: bool = False):
    from src.lib.domain_envelopes.patches import (
    EnvelopeFieldPatch,
    EnvelopeFieldPatchOperation,
    apply_curator_field_patch,
)

    operation = (
        EnvelopeFieldPatchOperation.REPLACE_IDENTITY if identity else EnvelopeFieldPatchOperation.REPLACE
    )
    return apply_curator_field_patch(
        envelope,
        _disease_pack(),
        EnvelopeFieldPatch(
            envelope_id=envelope.envelope_id, expected_revision=1, object_id="gda-1",
            field_path=field_path, before=before, value=value, operation=operation,
        ),
        current_revision=1,
        actor_id="curator-7", actor_display_name="curator-7",
    )


def _value_at(payload: Mapping[str, Any], value_path: str) -> Any:
    from src.schemas.domain_envelope import parse_field_path

    value: Any = payload
    for part in parse_field_path(value_path):
        value = value[part]
    return value


def _resolved_gene_subject_envelope() -> DomainEnvelope:
    envelope = _override_envelope()
    envelope.extracted_objects[0].payload["disease_annotation_subject"] = resolved_value(
        "Pax6",
        {"subject_identifier": "MGI:97490", "subject_label": "Pax6"},
        subject_type="gene",
    )
    return envelope


@pytest.mark.parametrize(("field_path", "identity", "value_path"), [
    (
        "disease_annotation_object.curie",
        {"curie": "DOID:0050730", "name": "rapamycin-modulated disease"},
        "disease_annotation_object",
    ),
    (
        "disease_annotation_subject.subject_identifier",
        {"subject_identifier": "MGI:97491", "subject_label": "Pax7"},
        "disease_annotation_subject",
    ),
    (
        "disease_relation.name",
        {"name": "is_implicated_in", "vocabulary": "Disease Relation", "id": "4011"},
        "disease_relation",
    ),
    (
        "evidence_code_curies[1].curie",
        {"curie": "ECO:0000315", "name": "mutant phenotype evidence used in manual assertion"},
        "evidence_code_curies[1]",
    ),
    (
        "condition_relations[0].conditions[1].condition_class.curie",
        {"curie": "ZECO:0000160", "name": "temperature exposure"},
        "condition_relations[0].conditions[1].condition_class",
    ),
    (
        "condition_relations[0].condition_relation_type.name",
        # A validated key may be entered empty, but it must be named.
        {"name": "has_condition", "vocabulary": "Condition Relation Type", "id": None},
        "condition_relations[0].condition_relation_type",
    ),
])
def test_a_curator_can_override_any_disease_identity(field_path, identity, value_path):
    """ALL-1283: one replace_identity patch overrides a value's whole identity, for terms, the
    subject, fixed-choice values, list elements and condition components alike; the result is
    a resolved curator_override value with its audit event."""

    from src.lib.domain_envelopes.patches import EnvelopeFieldPatchStatus
    from src.lib.domain_packs.resolvable_values import CURATOR_OVERRIDE_METADATA_KEY

    envelope = _resolved_gene_subject_envelope()
    current = _value_at(envelope.extracted_objects[0].payload, value_path)
    before = {key: current.get(key) for key in identity}

    result = _curator_patch(envelope, field_path, identity, before=before, identity=True)

    assert result.status is EnvelopeFieldPatchStatus.ACCEPTED, result.errors
    obj = result.envelope.extracted_objects[0]
    overridden = _value_at(obj.payload, value_path)
    assert {key: overridden[key] for key in identity} == identity
    assert (overridden["resolution_state"], overridden["lookup_outcome"]) == (RESOLVED, "curator_override")
    assert overridden["mention"] == current["mention"]
    assert overridden["curator_override"]["actor_id"] == "curator-7"
    [event] = obj.metadata[CURATOR_OVERRIDE_METADATA_KEY]
    assert (event["value_path"], event["field_path"]) == (value_path, field_path)


def test_a_first_disease_override_names_every_identity_key():
    from src.lib.domain_envelopes.patches import EnvelopeFieldPatchStatus

    envelope = _override_envelope()
    single = _curator_patch(envelope, "disease_annotation_object.curie", "DOID:0050730", before=None)

    assert single.status is EnvelopeFieldPatchStatus.REJECTED
    assert single.errors == ("Enter both the identifier and the name for a curator override.",)
    assert single.envelope.extracted_objects[0].payload == envelope.extracted_objects[0].payload

    # A vocabulary lookup writes the term's vocabulary and internal ID too, so they are
    # part of the identity a first override names.
    name_only = _curator_patch(
        envelope, "disease_relation.name", {"name": "is_implicated_in"},
        before={"name": None}, identity=True,
    )
    assert name_only.errors == ("Enter the vocabulary and the id for a curator override.",)


@pytest.mark.parametrize(("field_path", "value", "before"), [
    ("disease_relation.mention", "is_model_of", "implicated in"),
    ("disease_relation.lookup_outcome", "matched", "not_validated"),
    ("evidence_code_curies[0].proposed_curie", "ECO:0000316", None),
    ("annotation_type.name", "manually_curated", None),
    ("data_provider.abbreviation", "ZFIN", None),
    ("rationale", "Edited.", None),
])
def test_disease_wording_state_hints_and_workflow_context_stay_read_only(field_path, value, before):
    from src.lib.domain_envelopes.patches import EnvelopeFieldPatchStatus

    result = _curator_patch(_override_envelope(), field_path, value, before=before)

    assert result.status is EnvelopeFieldPatchStatus.REJECTED


def test_a_curator_cannot_reroute_a_resolved_subject_from_gene_to_allele():
    """subject_type picks the export subtype and the subject check writes it, so no edit may
    change it: not the leaf, not a whole-subject edit, not an identity patch (reviewer probe)."""

    from src.lib.domain_envelopes.patches import EnvelopeFieldPatchStatus

    envelope = _resolved_gene_subject_envelope()
    subject = copy.deepcopy(envelope.extracted_objects[0].payload["disease_annotation_subject"])
    identity = {"subject_identifier": "MGI:1856149", "subject_label": "Pax6<Sey>"}

    leaf = _curator_patch(envelope, "disease_annotation_subject.subject_type", "allele", before="gene")
    whole = _curator_patch(
        envelope, "disease_annotation_subject", {**subject, **identity, "subject_type": "allele"},
        before=subject,
    )
    atomic = _curator_patch(
        envelope, "disease_annotation_subject.subject_identifier", {**identity, "subject_type": "allele"},
        before={"subject_identifier": "MGI:97490", "subject_label": "Pax6", "subject_type": "gene"},
        identity=True,
    )

    assert leaf.status is EnvelopeFieldPatchStatus.REJECTED
    assert leaf.errors == ("field_path 'disease_annotation_subject.subject_type' is protected",)
    for rejected in (whole, atomic):
        assert rejected.status is EnvelopeFieldPatchStatus.REJECTED
        assert "cannot change subject_type" in rejected.errors[0]
        assert rejected.envelope.extracted_objects[0].payload["disease_annotation_subject"] == subject


def test_a_whole_subject_override_keeps_the_subject_type():
    from src.lib.domain_envelopes.patches import EnvelopeFieldPatchStatus

    envelope = _resolved_gene_subject_envelope()
    subject = copy.deepcopy(envelope.extracted_objects[0].payload["disease_annotation_subject"])

    result = _curator_patch(
        envelope, "disease_annotation_subject",
        {**subject, "subject_identifier": "MGI:97491", "subject_label": "Pax7"}, before=subject,
    )

    assert result.status is EnvelopeFieldPatchStatus.ACCEPTED, result.errors
    overridden = result.envelope.extracted_objects[0].payload["disease_annotation_subject"]
    assert (overridden["subject_identifier"], overridden["subject_type"], overridden["lookup_outcome"]) == (
        "MGI:97491", "gene", "curator_override")


def test_a_condition_component_override_clears_its_blocker_through_revalidation_and_preview():
    """B3: override the one present component, revalidate (the validator still cannot find it),
    then check submission readiness: nothing about that condition blocks."""

    from src.lib.curation_workspace.session_submission_service import _finding_blocks_readiness
    from src.lib.domain_envelopes.patches import EnvelopeFieldPatchStatus
    from src.schemas.domain_envelope import ValidationFindingStatus

    component = "condition_relations[0].conditions[1].condition_class"
    envelope = _override_envelope()
    overridden = _curator_patch(
        envelope, f"{component}.curie", {"curie": "ZECO:0000160", "name": "temperature exposure"},
        before={"curie": None, "name": None}, identity=True,
    )
    assert overridden.status is EnvelopeFieldPatchStatus.ACCEPTED, overridden.errors

    pack = _disease_pack()
    registry = DomainPackValidationRegistry.from_domain_pack(pack)
    inputs = []
    for match in registry.match_bindings(overridden.envelope, states=[ValidationBindingState.ACTIVE]):
        if match.binding.binding_id != "experimental_condition_validation":
            continue
        request = build_domain_validation_request(match).request
        if not request.target.field_path.endswith("conditions[1]"):
            continue
        inputs.append(ValidatorResultMaterializationInput(
            match=match, request=request,
            result=_validator_result(request, status="unresolved", resolved_values={}, outcome="not_found"),
        ))
    assert inputs
    revalidated = materialize_validator_results_into_envelope(overridden.envelope, pack.metadata, inputs)

    blocking = [
        finding for finding in revalidated.envelope.validation_findings
        if finding.status is ValidationFindingStatus.OPEN and _finding_blocks_readiness(finding)
    ]
    assert blocking == []
    assert any(finding.code == "domain_pack.curator_override" for finding in revalidated.appended_findings)
    value = _value_at(revalidated.envelope.extracted_objects[0].payload, component)
    assert (value["curie"], value["lookup_outcome"]) == ("ZECO:0000160", "curator_override")


def test_demoting_a_disease_subject_keeps_its_routing_subject_type():
    """Contract review S1: subject_type is routing context, not identity, so a decisive
    demotion of a resolved subject never clears it."""

    envelope = DomainEnvelope(
        envelope_id="disease-subject-demotion-env",
        domain_pack_id=DISEASE_DOMAIN_PACK_ID,
        extracted_objects=[CuratableObjectEnvelope(
            object_type="GeneDiseaseAnnotation", pending_ref_id="gene-disease-1",
            payload={
                "mention": "Appl",
                "disease_annotation_subject": unresolved_value(
                    "Appl", identity_keys=("subject_identifier", "subject_label"),
                    subject_type="gene", proposed_subject_identifier="FB:FBgn0000108",
                ),
                "source_mentions": ["Appl"],
            },
        )],
    )

    def resolve(request):
        # The gene subject routes to the gene validator, whose results never carry the
        # routing subject_type.
        assert request.validator_agent.agent_id == "gene_validation"
        return _validator_result(
            request, status="resolved", outcome="success",
            resolved_values={"primary_external_id": "FB:FBgn0000108", "symbol": "Appl"},
        )

    envelope.extracted_objects[0].payload.update(_materialize(envelope, "disease_subject_materialization", resolve))
    assert envelope.extracted_objects[0].payload["disease_annotation_subject"]["resolution_state"] == "resolved"

    def demote(request):
        return _validator_result(request, status="unresolved", resolved_values={}, outcome="not_found")

    subject = _materialize(envelope, "disease_subject_materialization", demote)["disease_annotation_subject"]

    assert (subject["resolution_state"], subject["lookup_outcome"]) == ("unresolved", "not_found")
    assert (subject["subject_identifier"], subject["subject_label"]) == (None, None)
    assert subject["overruled_subject_identifier"] == "FB:FBgn0000108"
    assert subject["subject_type"] == "gene"
    assert "overruled_subject_type" not in subject


def test_a_curator_removes_the_lone_disease_evidence_code():
    """W2-B1: removing the only evidence code is accepted; the envelope still validates."""

    from src.lib.domain_envelopes.patches import (
    EnvelopeFieldPatch,
    EnvelopeFieldPatchOperation,
    apply_curator_field_patch,
)

    envelope = _override_envelope()
    envelope.extracted_objects[0].payload["evidence_code_curies"] = _staged_list(["IMP"], ("curie", "name"))
    [element] = envelope.extracted_objects[0].payload["evidence_code_curies"]
    envelope.extracted_objects[0].metadata["validation_history"] = {"fields": {}, "elements": {"evidence_code_curies": ["evidence-1"]}}

    result = apply_curator_field_patch(
        envelope, _disease_pack(),
        EnvelopeFieldPatch(envelope_id=envelope.envelope_id, expected_revision=1, object_id="gda-1",
                           field_path="evidence_code_curies[0]", before=element, value=None,
                           operation=EnvelopeFieldPatchOperation.REMOVE),
        current_revision=1, actor_id="curator-7", actor_display_name="Curator Seven",
    )

    assert result.accepted, result.errors
    assert result.envelope.extracted_objects[0].payload["evidence_code_curies"] == []
    DomainEnvelope.model_validate(result.envelope.model_dump(mode="json"))
