"""Picker contracts against the installed Alliance bindings and concrete list elements."""

import pytest
from fastapi import HTTPException

from src.lib.curation_workspace import cv_lookup_service as cv
from src.lib.curation_workspace.session_submission_service import _field_policy_blockers
from src.lib.domain_envelopes.patches import EnvelopeFieldPatch, EnvelopeFieldPatchOperation, apply_curator_field_patch
from src.lib.domain_packs.input_selectors import binding_literal_inputs
from src.lib.domain_packs.resolvable_values import unresolved_value
from src.lib.domain_packs.validation_registry import DomainPackValidationRegistry
from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope, FieldRef, ValidationFinding


def _context(pack, object_type, payload):
    loaded = cv.resolve_curation_domain_pack_by_id("agr.alliance." + pack)
    assert loaded is not None
    registry = DomainPackValidationRegistry.from_domain_pack(loaded)
    envelope = DomainEnvelope(
        envelope_id="row", domain_pack_id=loaded.pack_id,
        extracted_objects=[CuratableObjectEnvelope(object_type=object_type, object_id="item", payload=payload)],
    )
    return registry, envelope, envelope.extracted_objects[0]


def _disease(subject):
    return _context("disease", "DiseaseAnnotation", {
        "disease_annotation_subject": {"subject_type": subject},
        "disease_relation": unresolved_value("relation", identity_keys=("name", "vocabulary", "id")),
    })


@pytest.mark.parametrize("subject,sets", [
    ("gene", ["Gene Disease Relation", "Via Orthology Disease Relation"]),
    ("allele", ["Allele Disease Relation"]),
    ("agm", ["AGM Disease Relation"]),
])
def test_base_annotation_uses_live_subject_scope(monkeypatch, subject, sets):
    target = cv.require_picker(*_disease(subject), "disease_relation.name")
    assert not target.match.binding.curator_override_allowed
    calls = []

    def read(sql, params, timeout):
        calls.append(params)
        return [{"term_name": name, "label": name, "internal_id": index, "vocabulary": params["vocabulary"]}
                for index, name in enumerate(params["sets"])]

    monkeypatch.setattr(cv, "_cache", {})
    monkeypatch.setattr("agr_ai_curation_alliance.cv_lookup._read", read)
    options = list(cv.options(target))
    assert [option.label for option, _ in options] == sets
    assert calls == [{"vocabulary": "Disease Relation", "sets": sets, "term": None}]
    other = cv.require_picker(*_disease("gene" if subject != "gene" else "agm"), "disease_relation")
    with pytest.raises(HTTPException) as error:
        cv.resolve_selection(other, options[0][0].candidate_key)
    assert error.value.status_code == 422


@pytest.mark.parametrize("pack,object_type,payload,path,scope,keys", [
    ("disease", "DiseaseAnnotation", {}, "genetic_sex", {"vocabulary": "Genetic Sex"}, {"name", "id", "vocabulary"}),
    ("disease", "DiseaseAnnotation", {"disease_qualifier_names": [{}]}, "disease_qualifier_names[0].name",
     {"vocabulary": "Disease Qualifier"}, {"name"}),
    ("phenotype", "PhenotypeAnnotation", {"condition_relations": [{}]},
     "condition_relations[0].condition_relation_type.name",
     {"vocabulary": "Condition Relation Type", "subset": "Expression Condition Relation"}, {"name", "id", "vocabulary"}),
    ("disease", "DiseaseAnnotation", {"condition_relations": [{}, {}]},
     "condition_relations[1].condition_relation_type.name",
     {"vocabulary": "Condition Relation Type", "subset": "Expression Condition Relation"}, {"name", "id", "vocabulary"}),
    ("gene_expression", "GeneExpressionAnnotation", {}, "relation.name",
     {"vocabulary": "Expression Relation"}, {"name", "id", "vocabulary"}),
    ("gene_expression", "GeneExpressionAnnotation",
     {"expression_pattern": {"when_expressed": {"stage_uberon_slim_terms": [{}]}}},
     "expression_pattern.when_expressed.stage_uberon_slim_terms[0]",
     {"vocabulary": "Stage Uberon Slim Terms"}, {"name", "id", "vocabulary"}),
    ("disease", "DiseaseAnnotation", {}, "data_provider.abbreviation", {}, {"abbreviation"}),
])
def test_picker_derives_scope_and_complete_output_mapping(pack, object_type, payload, path, scope, keys):
    registry, envelope, obj = _context(pack, object_type, payload)
    target = cv.require_picker(registry, envelope, obj, path)
    assert binding_literal_inputs(target.match) == scope
    assert set(target.outputs) == keys
    for manual_path in (path, target.value_path, path.split("[")[0]):
        with pytest.raises(HTTPException) as error:
            cv.reject_manual_picker_edit(registry, object_type, manual_path)
        assert error.value.status_code == 422


def test_scope_cannot_be_widened_or_forged():
    context = _disease("unknown")
    with pytest.raises(HTTPException, match="scope"):
        list(cv.options(cv.require_picker(*context, "disease_relation")))
    for path in ("disease_relation.mention", "disease_relation[0].name", "disease_qualifier_names[2].name"):
        with pytest.raises(HTTPException, match="picker"):
            cv.require_picker(*context, path)


def test_canonical_override_settles_only_its_findings_and_readiness_checks_live_scope(monkeypatch):
    registry, envelope, obj = _disease("gene")
    field_path = "disease_relation.name"
    envelope.validation_findings.extend([
        ValidationFinding(finding_id=path, severity="blocker", message="Unresolved", code="unresolved",
                          field_ref=FieldRef(object_ref=obj.to_object_ref(), field_path=path))
        for path in (field_path, "genetic_sex.name", "disease_relation.mention")
    ])
    envelope.validation_findings.append(ValidationFinding(
        finding_id="independent", severity="blocker", message="Separate check", code="unresolved",
        field_ref=FieldRef(object_ref=obj.to_object_ref(), field_path=field_path),
        details={"validation_metadata": {"validator_binding_id": "independent_check"}},
    ))
    target = cv.require_picker(registry, envelope, obj, field_path)
    row = {"label": "is_marker_via_orthology", "term_name": "is_marker_via_orthology",
           "vocabulary": "Disease Relation", "internal_id": 123}
    monkeypatch.setattr(cv, "_cache", {})
    monkeypatch.setattr("agr_ai_curation_alliance.cv_lookup._read", lambda *args: [row])
    option, _ = next(cv.options(target))
    result = apply_curator_field_patch(
        envelope, registry.domain_pack, EnvelopeFieldPatch(
            envelope_id="row", object_id="item", expected_revision=1, operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            **cv.resolve_selection(target, option.candidate_key),
        ), current_revision=1, actor_id="curator", actor_display_name="Curator",
    )
    assert result.accepted, result.errors
    assert [f.status.value for f in result.envelope.validation_findings] == ["resolved", "open", "open", "open"]
    updated = result.envelope.extracted_objects[0]
    value = updated.payload["disease_relation"]
    assert value["lookup_outcome"] == "curator_override"
    assert (value["name"], value["vocabulary"], value["id"]) == (row["term_name"], row["vocabulary"], 123)
    assert value["curator_override"]["verified_on_server"] is True
    assert value["curator_override"]["selected_from"] == option.candidate_key
    assert value["mention"] == "relation"

    def blockers():
        assert target.match.policy is not None
        return _field_policy_blockers(
            registry=registry, envelope=result.envelope, object_id="item", domain_object=updated,
            field_definitions={}, field_policies={field_path: target.match.policy}, projection_ref={},
        )[0]

    assert not blockers()
    updated.payload["disease_annotation_subject"]["subject_type"] = "allele"
    assert blockers()[0].code == "domain_envelope.curator_override_not_allowed"
    updated.payload["disease_annotation_subject"]["subject_type"] = "gene"
    value["curator_override"].pop("verified_on_server")
    assert blockers()[0].code == "domain_envelope.curator_override_not_allowed"
    # Picking the same tuple as a prior manual edit must still record a new verified decision.
    current = cv.require_picker(registry, result.envelope, updated, field_path)
    selected = apply_curator_field_patch(
        result.envelope, registry.domain_pack, EnvelopeFieldPatch(
            envelope_id="row", object_id="item", expected_revision=2, operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            **cv.resolve_selection(current, option.candidate_key),
        ), current_revision=2, actor_id="curator", actor_display_name="Curator",
    )
    assert selected.accepted
    assert current.verified(selected.envelope.extracted_objects[0].payload["disease_relation"])


@pytest.mark.parametrize("pack,object_type", [
    ("disease", "DiseaseAnnotation"),
    ("gene_expression", "GeneExpressionAnnotation"),
])
def test_protected_provider_allows_only_verified_selection(monkeypatch, pack, object_type):
    registry, envelope, obj = _context(pack, object_type, {
        "data_provider": unresolved_value("MGI", identity_keys=("abbreviation",)),
    })
    target = cv.require_picker(registry, envelope, obj, "data_provider.abbreviation")
    monkeypatch.setattr(cv, "_cache", {})
    monkeypatch.setattr("agr_ai_curation_alliance.cv_lookup._read", lambda *args: [
        {"label": "MGI", "abbreviation": "MGI", "species": ["Mus musculus (NCBITaxon:10090)"]},
    ])
    option, _ = next(cv.options(target))
    assert option.details["species"] == ["Mus musculus (NCBITaxon:10090)"]
    patch = cv.resolve_selection(target, option.candidate_key)

    def save():
        return apply_curator_field_patch(
            envelope, registry.domain_pack, EnvelopeFieldPatch(
                envelope_id="row", object_id="item", expected_revision=1,
                operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY, **patch,
            ), current_revision=1, actor_id="curator", actor_display_name="Curator",
        )

    result = save()
    assert result.accepted, result.errors
    assert result.after == {"abbreviation": "MGI"}
    patch.pop("verified_candidate_key")
    assert not save().accepted
    if pack == "disease":
        with pytest.raises(HTTPException):
            cv.require_picker(registry, envelope, obj, "annotation_type.name")


@pytest.mark.parametrize("pack,object_type,payload,path", [
    ("disease", "DiseaseAnnotation", {"disease_qualifier_names": [{"mention": "qualifier"}]},
     "disease_qualifier_names[0]"),
    ("disease", "DiseaseAnnotation", {"condition_relations": [{"condition_relation_type": {"mention": "relation"}}]},
     "condition_relations[0].condition_relation_type"),
    ("gene_expression", "GeneExpressionAnnotation",
     {"expression_pattern": {"when_expressed": {"stage_uberon_slim_terms": [{"mention": "stage"}]}}},
     "expression_pattern.when_expressed.stage_uberon_slim_terms[0]"),
])
def test_indexed_picker_uses_concrete_value_and_binding_readiness(monkeypatch, pack, object_type, payload, path):
    registry, envelope, obj = _context(pack, object_type, payload)
    target = cv.require_picker(registry, envelope, obj, path)
    monkeypatch.setattr(cv, "_cache", {})
    monkeypatch.setattr("agr_ai_curation_alliance.cv_lookup._read", lambda sql, params, timeout: [
        {"term_name": "term", "label": "term", "internal_id": 42, "vocabulary": params["vocabulary"]},
    ])
    option, identity = next(cv.options(target))
    result = apply_curator_field_patch(
        envelope, registry.domain_pack, EnvelopeFieldPatch(
            envelope_id="row", object_id="item", expected_revision=1, operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            **cv.resolve_selection(target, option.candidate_key),
        ), current_revision=1, actor_id="curator", actor_display_name="Curator",
    )
    assert result.accepted, result.errors
    assert result.after == identity
    policy = target.match.policy
    assert policy is not None
    assert not _field_policy_blockers(
        registry=registry, envelope=result.envelope, object_id="item", domain_object=result.envelope.extracted_objects[0],
        field_definitions={}, field_policies={policy.field_path: policy}, projection_ref={},
    )[0]


def test_alliance_provider_uses_a_dedicated_read_only_connection(monkeypatch):
    from unittest.mock import MagicMock

    target = cv.require_picker(*_disease("gene"), "disease_relation")
    resolver, connect = MagicMock(), MagicMock()
    resolver.get_connection_url.return_value = "postgresql://fixture/catalogue"
    monkeypatch.setattr("src.lib.database.curation_resolver.get_curation_resolver", lambda: resolver)
    monkeypatch.setattr("agr_ai_curation_alliance.cv_lookup.psycopg2.connect", connect)
    connection = connect.return_value
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = []
    scope = binding_literal_inputs(target.match)
    assert scope is not None
    assert target.provider(scope, 7) == []
    connect.assert_called_once_with("postgresql://fixture/catalogue", connect_timeout=7,
                                    options="-c statement_timeout=7000")
    resolver.get_db_client.assert_not_called()
    connection.set_session.assert_called_once_with(readonly=True)
    connection.close.assert_called_once_with()


def test_alliance_cv_providers_declare_explicit_option_presentations():
    for subject, expected_scope_label in (
        ("gene", "Allowed relations for gene rows"),
        ("allele", "Allowed relations for allele rows"),
        ("agm", "Allowed relations for AGM rows"),
    ):
        vocab_target = cv.require_picker(*_disease(subject), "disease_relation")
        assert vocab_target.option_presentation is not None
        assert vocab_target.option_presentation.primary_label_field is None
        assert vocab_target.option_presentation.subtitle_field == "vocabulary"
        assert vocab_target.option_presentation.subtitle_prefix == "Allowed values"
        assert vocab_target.option_presentation.search_fields == ["term_name"]
        assert vocab_target.scope_label_resolver is not None
        scope = binding_literal_inputs(vocab_target.match)
        assert scope is not None
        assert vocab_target.scope_label_resolver(scope) == expected_scope_label

    non_disease_rel_target = cv.require_picker(*_context("disease", "DiseaseAnnotation", {}), "genetic_sex")
    assert non_disease_rel_target.scope_label_resolver is not None
    non_disease_rel_scope = binding_literal_inputs(non_disease_rel_target.match)
    assert non_disease_rel_scope is not None
    assert non_disease_rel_target.scope_label_resolver(non_disease_rel_scope) is None

    provider_target = cv.require_picker(*_context("disease", "DiseaseAnnotation", {}), "data_provider.abbreviation")
    assert provider_target.option_presentation is not None
    assert provider_target.option_presentation.primary_label_field == "display_name"
    assert provider_target.option_presentation.identifier_field == "abbreviation"
    assert provider_target.option_presentation.description_field == "description"
    assert provider_target.option_presentation.description_list_field == "species"
    assert provider_target.option_presentation.search_fields == ["display_name", "abbreviation", "species"]
    assert provider_target.scope_label_resolver is None
