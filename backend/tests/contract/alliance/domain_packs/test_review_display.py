"""Review display metadata on real Alliance pack paths and projected draft fields."""

import sys
from pathlib import Path

import pytest

from src.lib.curation_workspace.pipeline import _draft_fields_from_review_row
from src.lib.domain_packs.materialization import DomainPackMetadataReviewRowMaterializer
from src.lib.domain_packs.resolvable_values import resolved_value
from src.lib.flows.curation_layout import evaluate_hide_rules_for_candidate
from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope
from src.schemas.flows import CurationLayoutHideRule

ALLIANCE_SRC = Path(__file__).resolve().parents[5] / "packages/alliance/python/src"
if str(ALLIANCE_SRC) not in sys.path:
    sys.path.insert(0, str(ALLIANCE_SRC))

from agr_ai_curation_alliance.domain_packs import load_alliance_domain_pack_registry  # noqa: E402


def _row(pack_id, object_type, payload):
    pack = load_alliance_domain_pack_registry().get_pack(pack_id)
    assert pack is not None
    envelope = DomainEnvelope(
        envelope_id="review-display", domain_pack_id=pack_id,
        extracted_objects=[CuratableObjectEnvelope(object_id="row", object_type=object_type, payload=payload)],
    )
    [row] = DomainPackMetadataReviewRowMaterializer(pack.metadata).materialize(envelope, envelope_revision=1)
    return row


def _fields(row):
    return {field["field_path"]: field for field in row.metadata["workspace_fields"]}


def _assert_pair(field, label, identifier):
    assert (field["primary_label"], field["identifier_text"]) == (label, identifier)
    assert field["value"] == identifier


def test_disease_identity_enum_and_scalar_hide_matching():
    row = _row("agr.alliance.disease", "GeneDiseaseAnnotation", {
        "disease_annotation_object": resolved_value("Andersen", {
            "curie": "DOID:0050434", "name": "Andersen-Tawil syndrome",
        }),
        "disease_annotation_subject": resolved_value("Lrrk2", {
            "subject_identifier": "MGI:1913975", "subject_label": "Lrrk2",
        }, subject_type="gene"),
    })
    fields = _fields(row)
    path = "disease_annotation_object.curie"
    _assert_pair(fields[path], "Andersen-Tawil syndrome", "DOID:0050434")
    assert fields[path]["resolution"]["display_text"] == "DOID:0050434"
    ref = "object.pack.GeneDiseaseAnnotation." + path
    rule = CurationLayoutHideRule(field=ref, values=["DOID:0050434"])
    match = evaluate_hide_rules_for_candidate(
        {"review_row_metadata": row.metadata}, [], [rule], field_paths_by_ref={ref: path},
    )
    assert match is not None and match["value"] == "DOID:0050434"
    subject = fields["disease_annotation_subject.subject_type"]
    assert subject["metadata"]["options"][2] == {"value": "agm", "label": "Affected genomic model"}
    assert subject["primary_label"] == "Gene"


def test_expression_nested_term_and_numeric_reference():
    row = _row("agr.alliance.gene_expression", "GeneExpressionAnnotation", {
        "single_reference": resolved_value("paper", {"reference_id": 881990, "title": "A <i>title</i>"}),
        "expression_pattern": {"where_expressed": {"anatomical_structure": resolved_value(
            "site", {"curie": "ZFA:0000109", "name": "structure"},
        )}},
    })
    fields = _fields(row)
    _assert_pair(fields["expression_pattern.where_expressed.anatomical_structure.curie"], "structure", "ZFA:0000109")
    reference = fields["single_reference.reference_id"]
    assert reference["value"] == 881990
    assert (reference["primary_label"], reference["identifier_text"]) == ("A <i>title</i>", "881990")


def test_phenotype_keeps_indexed_path():
    row = _row("agr.alliance.phenotype", "PhenotypeAnnotation", {
        "phenotype_terms": [resolved_value("term", {"curie": "MP:1", "label": "First term"})],
    })
    _assert_pair(_fields(row)["phenotype_terms[0].curie"], "First term", "MP:1")


@pytest.mark.parametrize("pack,object_type,id_key,label_key,taxon_key", [
    ("gene", "gene_mention_evidence", "primary_external_id", "gene_symbol", "taxon"),
    ("agr.alliance.allele", "AllelePaperEvidenceAssociation", "allele_identifier", "allele_label", "allele_taxon"),
])
def test_root_identity_markup_and_independent_species(pack, object_type, id_key, label_key, taxon_key):
    symbol = "crb<sup>4</sup><sub>a</sub><em>b</em>"
    fields = _fields(_row(pack, object_type, resolved_value("crb", {
        id_key: "FB:1", label_key: symbol, taxon_key: "NCBITaxon:7227",
    })))
    _assert_pair(fields[id_key], symbol, "FB:1")
    assert fields[label_key]["primary_label"] == fields[label_key]["value"] == symbol
    assert fields[label_key]["identifier_text"] == "FB:1"
    _assert_pair(fields[taxon_key], "Drosophila melanogaster", "NCBITaxon:7227")


def test_go_species_and_reference_siblings():
    fields = _fields(_row("agr.alliance.go", "GOCuratableObject", {
        "gene_product": resolved_value("product", {"curie": "RGD:1", "label": "Product"}, taxon_curie="NCBITaxon:10116"),
        "reference_curie": resolved_value("paper", {"curie": "AGRKB:1", "pmid": "123", "doi": "10.123/test"}),
    }))
    _assert_pair(fields["gene_product.curie"], "Product", "RGD:1")
    _assert_pair(fields["gene_product.taxon_curie"], "Rattus norvegicus", "NCBITaxon:10116")
    for key in ("pmid", "doi"):
        field = fields[f"reference_curie.{key}"]
        assert field["primary_label"] is None and field["identifier_text"] is None


def test_topic_enum_and_boolean_options_reach_the_draft():
    row = _row("agr.alliance.topic_entity_tag", "topic_entity_tag", {"topic": "ATP:0000041", "negated": False})
    topic = _fields(row)["topic"]
    label = "gene expression in wild type"
    _assert_pair(topic, label, "ATP:0000041")
    assert topic["metadata"]["options"] == [{"value": "ATP:0000041", "label": label}]
    draft = {field.field_key: field for field in _draft_fields_from_review_row(row)}
    assert draft["topic"].metadata["options"] == topic["metadata"]["options"]
    assert draft["topic"].metadata["primary_label"] == label
    assert draft["topic"].read_only
    assert draft["negated"].metadata["options"] == [
        {"value": False, "label": "Has data (Positive)"},
        {"value": True, "label": "No data (Negative)"},
    ]
