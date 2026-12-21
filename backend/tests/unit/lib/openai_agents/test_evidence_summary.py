"""Unit tests for evidence registry canonicalization helpers."""

import pytest

from src.lib.openai_agents.evidence_summary import (
    build_record_evidence_summary_record,
    canonicalize_structured_result_payload,
    extract_evidence_records_from_structured_result,
    normalize_evidence_records,
    structured_result_evidence_reference_report,
    structured_result_missing_evidence_record_refs,
    structured_result_requires_evidence,
)
from src.lib.openai_agents.models import (
    AlleleExtractionResultEnvelope,
    GeneExtractionResultEnvelope,
)
from packages.alliance.agents.allele_extractor.schema import (
    AlleleExtractionResultEnvelope as AllianceAlleleExtractionResultEnvelope,
)


def _record(
    *,
    entity: str,
    quote: str = "Shared sentence from the paper.",
    chunk_id: str = "chunk-1",
    page: int = 3,
    section: str = "Results",
) -> dict[str, object]:
    return {
        "entity": entity,
        "verified_quote": quote,
        "page": page,
        "section": section,
        "chunk_id": chunk_id,
    }


def test_canonicalize_keeps_distinct_live_records_when_entities_share_same_locator():
    payload = {
        "items": [
            {
                "label": "Actin 5C",
                "entity_type": "gene",
                "source_mentions": ["Actin 5C"],
                "evidence_record_ids": ["evidence-live-a"],
            },
            {
                "label": "Actin 87E",
                "entity_type": "gene",
                "source_mentions": ["Actin 87E"],
                "evidence_record_ids": ["evidence-live-b"],
            },
        ],
        "evidence_records": [],
        "run_summary": {"kept_count": 2},
    }

    canonical = canonicalize_structured_result_payload(
        payload,
        payload_evidence="model_written",
        preferred_evidence_records=[
            {**_record(entity="Actin 5C"), "evidence_record_id": "evidence-live-a"},
            {**_record(entity="Actin 87E"), "evidence_record_id": "evidence-live-b"},
        ],
    )

    assert canonical["evidence_records"] == [
        {**_record(entity="Actin 5C"), "evidence_record_id": "evidence-live-a"},
        {**_record(entity="Actin 87E"), "evidence_record_id": "evidence-live-b"},
    ]


def test_canonicalize_preserves_structured_evidence_when_preferred_records_empty():
    payload = {
        "items": [
            {
                "label": "vtg1",
                "entity_type": "gene",
                "source_mentions": ["vtg1"],
                "evidence_record_ids": ["EV1"],
            }
        ],
        "evidence_records": [
            {**_record(entity="vtg1"), "evidence_record_id": "EV1"}
        ],
        "run_summary": {"kept_count": 1},
    }

    canonical = canonicalize_structured_result_payload(
        payload,
        payload_evidence="model_written",
        preferred_evidence_records=[],
    )

    assert canonical["evidence_records"] == [
        {**_record(entity="vtg1"), "evidence_record_id": "EV1"}
    ]
    assert extract_evidence_records_from_structured_result(canonical, payload_evidence="persisted") == [
        {**_record(entity="vtg1"), "evidence_record_id": "EV1"}
    ]
    assert structured_result_evidence_reference_report(canonical)["evidence_record_count"] == 1


def test_canonicalize_merges_live_and_payload_evidence_records():
    payload = {
        "items": [
            {
                "label": "Actin 5C",
                "entity_type": "gene",
                "source_mentions": ["Actin 5C"],
                "evidence_record_ids": ["evidence-live-a"],
            },
            {
                "label": "vtg1",
                "entity_type": "gene",
                "source_mentions": ["vtg1"],
                "evidence_record_ids": ["EV1"],
            },
        ],
        "evidence_records": [
            {**_record(entity="vtg1"), "evidence_record_id": "EV1"}
        ],
        "run_summary": {"kept_count": 2},
    }

    canonical = canonicalize_structured_result_payload(
        payload,
        payload_evidence="model_written",
        preferred_evidence_records=[
            {**_record(entity="Actin 5C"), "evidence_record_id": "evidence-live-a"}
        ],
    )

    assert canonical["evidence_records"] == [
        {**_record(entity="Actin 5C"), "evidence_record_id": "evidence-live-a"},
        {**_record(entity="vtg1"), "evidence_record_id": "EV1"},
    ]


def test_canonicalize_replaces_same_id_record_and_preserves_revision_history():
    # A later record_evidence update of the same ID replaces the earlier recording
    # and keeps its revision history.
    updated_record = {
        **_record(
            entity="Actin 5C",
            quote="Updated exact source sentence.",
            chunk_id="chunk-2",
            page=5,
        ),
        "evidence_record_id": "evidence-live-a",
    }
    payload = {
        "items": [
            {
                "label": "Actin 5C",
                "entity_type": "gene",
                "source_mentions": ["Actin 5C"],
                "evidence_record_ids": ["evidence-live-a"],
            }
        ],
        "evidence_records": [dict(updated_record)],
        "run_summary": {"kept_count": 1},
    }
    previous_record = {
        **_record(
            entity="Actin 5C",
            quote="Previous exact source sentence.",
            chunk_id="chunk-1",
            page=4,
        ),
        "evidence_record_id": "evidence-live-a",
        "evidence_revision_history": [
            {
                "revision": 1,
                "previous_source": {
                    "verified_quote": "Earlier exact source sentence.",
                    "chunk_id": "chunk-0",
                },
            }
        ],
    }

    canonical = canonicalize_structured_result_payload(
        payload,
        payload_evidence="model_written",
        preferred_evidence_records=[previous_record, updated_record],
    )

    assert canonical["evidence_records"] == [
        {
            **updated_record,
            "evidence_revision_history": previous_record["evidence_revision_history"],
        }
    ]


def test_a_model_copy_never_replaces_the_recorded_source():
    # The model's copy repeats the ID with another quote; the recording stands.
    recorded = {
        **_record(entity="Actin 5C", quote="Recorded exact sentence.", chunk_id="chunk-1", page=4),
        "evidence_record_id": "evidence-live-a",
    }
    copy = {
        **_record(entity="Actin 5C", quote="Invented sentence.", chunk_id="chunk-9", page=99),
        "evidence_record_id": "evidence-live-a",
        "agent_note": "Model note.",
    }
    payload = {
        "items": [{"label": "Actin 5C", "entity_type": "gene", "source_mentions": ["Actin 5C"],
                   "evidence_record_ids": ["evidence-live-a"]}],
        "evidence_records": [copy],
        "run_summary": {"kept_count": 1},
    }

    canonical = canonicalize_structured_result_payload(
        payload, payload_evidence="model_written", preferred_evidence_records=[recorded],
    )

    [record] = canonical["evidence_records"]
    assert (record["verified_quote"], record["page"], record["chunk_id"]) == (
        "Recorded exact sentence.", 4, "chunk-1",
    )
    assert record["agent_note"] == "Model note."


def test_canonicalize_remaps_payload_refs_when_live_record_id_is_preferred():
    payload = {
        "items": [
            {
                "label": "vtg1",
                "entity_type": "gene",
                "source_mentions": ["vtg1"],
                "evidence_record_ids": ["EV1"],
            }
        ],
        "evidence_records": [
            {**_record(entity="vtg1"), "evidence_record_id": "EV1"}
        ],
        "run_summary": {"kept_count": 1},
    }

    canonical = canonicalize_structured_result_payload(
        payload,
        payload_evidence="model_written",
        preferred_evidence_records=[
            {**_record(entity="vtg1"), "evidence_record_id": "evidence-live-a"}
        ],
    )

    assert canonical["items"][0]["evidence_record_ids"] == ["evidence-live-a"]
    assert canonical["evidence_records"] == [
        {**_record(entity="vtg1"), "evidence_record_id": "evidence-live-a"}
    ]


def test_missing_evidence_record_refs_when_kept_count_positive_and_items_missing():
    assert structured_result_missing_evidence_record_refs(
        {
            "summary": "Retained a finding but dropped items.",
            "evidence_records": [
                {
                    **_record(entity="Actin 5C"),
                    "evidence_record_id": "evidence-live-a",
                }
            ],
            "run_summary": {"kept_count": 1},
        }
    ) is True


def test_schema_defined_retained_collection_satisfies_evidence_guard_without_items():
    payload = {
        "summary": "Retained one focal allele with verified evidence.",
        "curatable_objects": [
            {
                "object_type": "allele",
                "pending_ref_id": "allele-act5c",
                "payload": {
                    "mention": "Actin 5C",
                    "normalized_symbol": "Act5C",
                    "normalized_id": "FB:FBal0000001",
                    "associated_gene": "Act5C",
                    "confidence": "high",
                },
                "evidence_record_ids": ["evidence-live-a"],
            }
        ],
        "metadata": {
            "evidence_records": [
                {**_record(entity="Actin 5C"), "evidence_record_id": "evidence-live-a"}
            ]
        },
        "run_summary": {"kept_count": 1},
    }

    assert structured_result_requires_evidence(
        payload,
        expected_output_type=AlleleExtractionResultEnvelope,
    ) is True
    assert structured_result_missing_evidence_record_refs(
        payload,
        expected_output_type=AlleleExtractionResultEnvelope,
    ) is False


def test_schema_defined_auxiliary_lists_do_not_satisfy_retained_evidence_guard():
    payload = {
        "summary": "Kept count drifted positive but only raw mentions survived.",
        "metadata": {
            "raw_mentions": [
                {
                    "mention": "Actin 5C",
                    "entity_type": "allele",
                    "evidence_record_ids": ["evidence-live-a"],
                }
            ],
            "evidence_records": [
                {**_record(entity="Actin 5C"), "evidence_record_id": "evidence-live-a"}
            ],
        },
        "run_summary": {"kept_count": 1},
    }

    assert structured_result_missing_evidence_record_refs(
        payload,
        expected_output_type=AlleleExtractionResultEnvelope,
    ) is True


def test_evidence_reference_report_names_retained_items_missing_refs():
    report = structured_result_evidence_reference_report(
        {
            "curatable_objects": [
                {
                    "object_type": "gene",
                    "pending_ref_id": "gene-crb",
                    "payload": {
                        "mention": "crb",
                        "normalized_symbol": "crb",
                        "normalized_id": "FB:FBgn0259685",
                        "species": "Drosophila melanogaster",
                        "confidence": "high",
                    },
                    "evidence_record_ids": ["evidence-live-a"],
                },
                {
                    "object_type": "gene",
                    "pending_ref_id": "gene-ninae",
                    "payload": {
                        "mention": "ninaE",
                        "normalized_symbol": "ninaE",
                        "normalized_id": "FB:FBgn0002940",
                        "species": "Drosophila melanogaster",
                        "confidence": "high",
                        "source_mentions": ["ninaE"],
                    },
                    "evidence_record_ids": [],
                },
            ],
            "metadata": {
                "evidence_records": [
                    {**_record(entity="crb"), "evidence_record_id": "evidence-live-a"}
                ]
            },
            "run_summary": {"kept_count": 2},
        },
        expected_output_type=GeneExtractionResultEnvelope,
    )

    assert report["retained_item_count"] == 2
    assert report["evidence_record_count"] == 1
    assert report["evidence_record_ids"] == ["evidence-live-a"]
    assert report["missing_record_refs"] == [
        {
            "collection": "curatable_objects",
            "index": 1,
            "label": "ninaE",
            "normalized_id": "FB:FBgn0002940",
            "entity_type": "gene",
            "source_mentions": ["ninaE"],
        },
    ]


def test_domain_extraction_output_type_detects_curatable_object_evidence():
    payload = {
        "curatable_objects": [
            {
                "object_type": "gene",
                "pending_ref_id": "gene-crb",
                "payload": {"mention": "crb", "normalized_id": "FB:FBgn0259685"},
                "evidence_record_ids": ["evidence-live-a"],
            }
        ],
        "metadata": {
            "evidence_records": [
                {**_record(entity="crb"), "evidence_record_id": "evidence-live-a"}
            ]
        },
    }

    assert structured_result_requires_evidence(
        payload,
        expected_output_type=GeneExtractionResultEnvelope,
    ) is True
    assert structured_result_missing_evidence_record_refs(
        payload,
        expected_output_type=GeneExtractionResultEnvelope,
    ) is False


def test_record_evidence_summary_uses_resolved_output_chunk_id():
    resolved_chunk_id = "1b3651f8-7745-51a0-80f3-b3eafb70a558"

    record = build_record_evidence_summary_record(
        tool_name="record_evidence",
        tool_input={
            "entity": "Trp53 fl/fl ;Wwox fl/fl",
            "chunk_id": "stale-input-id",
            "claimed_quote": "The strains were bred in the source passage.",
        },
        tool_output={
            "status": "verified",
            "chunk_id": resolved_chunk_id,
            "verified_quote": "The strains were bred in the source passage.",
            "page": 11,
            "section": "Source Passage",
        },
    )

    assert record is not None
    assert record["chunk_id"] == resolved_chunk_id


def test_record_evidence_summary_preserves_span_provenance():
    span_ids = [
        "chunk-1:s0000:c0000-c0028:aaaabbbb",
        "chunk-2:s0001:c0100-c0142:ccccdddd",
    ]

    record = build_record_evidence_summary_record(
        tool_name="record_evidence",
        tool_input={"entity": "PAT-3 expression"},
        tool_output={
            "status": "verified",
            "document_id": "doc-expression",
            "span_ids": span_ids,
            "source_span_ids": span_ids,
            "chunk_id": "chunk-1",
            "chunk_ids": ["chunk-1", "chunk-2"],
            "verified_quote": "First exact sentence.\n\nSecond exact sentence.",
            "page": 9,
            "section": "Results",
            "source_fragments": [
                {
                    "span_id": span_ids[0],
                    "chunk_id": "chunk-1",
                    "document_id": "doc-expression",
                    "text": "First exact sentence.",
                    "char_start": 0,
                    "char_end": 21,
                    "text_hash": "aaaabbbb",
                    "page": 9,
                    "section": "Results",
                    "subsection": "Expression",
                    "anchor": {"anchor_kind": "sentence"},
                    "bbox": {"x": 1, "y": 2, "width": 3, "height": 4},
                },
                {
                    "span_id": span_ids[1],
                    "chunk_id": "chunk-2",
                    "document_id": "doc-expression",
                    "text": "Second exact sentence.",
                    "char_start": 100,
                    "char_end": 122,
                    "page": 9,
                    "section": "Results",
                    "bounding_boxes": [{"x": 5, "y": 6, "width": 7, "height": 8}],
                },
            ],
        },
    )

    assert record is not None
    assert record["document_id"] == "doc-expression"
    assert record["source_span_ids"] == span_ids
    assert record["chunk_ids"] == ["chunk-1", "chunk-2"]
    assert record["source_fragments"][0]["text_hash"] == "aaaabbbb"
    assert record["source_fragments"][0]["anchor"] == {"anchor_kind": "sentence"}
    assert record["source_fragments"][0]["bbox"] == {"x": 1, "y": 2, "width": 3, "height": 4}
    assert record["source_fragments"][1]["text_hash"] == "ccccdddd"
    assert record["source_fragments"][1]["bounding_boxes"] == [
        {"x": 5, "y": 6, "width": 7, "height": 8}
    ]


def test_record_evidence_summary_ignores_terminal_unverified_retry_result():
    record = build_record_evidence_summary_record(
        tool_name="record_evidence",
        tool_input={
            "entity": "LSL-DTA",
            "chunk_id": "b247a1a2-a6fa-2176-46ff-b814431e61c8",
            "claimed_quote": "LSL-DTA (Strain NO. 009669) mice were kindly provided by Dr. Ming O Li.",
        },
        tool_output={
            "status": "not_found",
            "chunk_id": "b247a1a2-a6fa-2176-46ff-b814431e61c8",
            "message": "Exact quote not found in this chunk after repeated attempts.",
            "terminal": True,
            "retry_exhausted": True,
        },
    )

    assert record is None


def test_canonicalize_preserves_conjoined_multi_span_record_and_prunes_discarded():
    active_record = {
        **_record(
            entity="PAT-3 expression in mechanosensory neurons",
            quote="First exact sentence.\n\nSecond exact sentence.",
            chunk_id="chunk-1",
            page=9,
            section="Results",
        ),
        "evidence_record_id": "evidence-active",
        "document_id": "doc-expression",
        "chunk_ids": ["chunk-1", "chunk-2"],
        "source_span_ids": [
            "chunk-1:s0000:c0000-c0021:aaaabbbb",
            "chunk-2:s0001:c0100-c0122:ccccdddd",
        ],
        "source_fragments": [
            {
                "span_id": "chunk-1:s0000:c0000-c0021:aaaabbbb",
                "chunk_id": "chunk-1",
                "document_id": "doc-expression",
                "text": "First exact sentence.",
                "char_start": 0,
                "char_end": 21,
                "text_hash": "aaaabbbb",
                "page": 9,
                "section": "Results",
            },
            {
                "span_id": "chunk-2:s0001:c0100-c0122:ccccdddd",
                "chunk_id": "chunk-2",
                "document_id": "doc-expression",
                "text": "Second exact sentence.",
                "char_start": 100,
                "char_end": 122,
                "text_hash": "ccccdddd",
                "page": 9,
                "section": "Results",
            },
        ],
    }
    discarded_record = {
        **_record(entity="discarded finding"),
        "evidence_record_id": "evidence-discarded",
        "source_span_ids": ["chunk-3:s0000:c0000-c0021:eeeeffff"],
    }
    payload = {
        "curatable_objects": [
            {
                "object_type": "gene_expression",
                "pending_ref_id": "expression-pat-3",
                "payload": {"gene": {"symbol": "pat-3"}},
                "evidence_record_ids": ["evidence-active"],
            }
        ],
        "metadata": {"evidence_records": [active_record, discarded_record]},
        "run_summary": {"kept_count": 1},
    }

    canonical = canonicalize_structured_result_payload(payload, payload_evidence="model_written")

    assert canonical["curatable_objects"][0]["evidence_record_ids"] == ["evidence-active"]
    assert canonical["metadata"]["evidence_records"] == [active_record]
    assert canonical["metadata"]["evidence_records"][0]["source_span_ids"] == active_record["source_span_ids"]
    assert len(canonical["metadata"]["evidence_records"][0]["source_fragments"]) == 2


def test_extract_evidence_records_from_domain_envelope_extraction_metadata():
    envelope = {
        "envelope_id": "gene-expression-envelope",
        "domain_pack_id": "gene_expression",
        "extracted_objects": [
            {
                "object_type": "GeneExpressionAnnotation",
                "pending_ref_id": "expression-flcn-brain",
                "payload": {
                    "gene": {"symbol": "flcn"},
                    "anatomy": {"label": "brain"},
                },
                "evidence_record_ids": ["evidence-flcn-brain"],
            }
        ],
        "metadata": {
            "extraction_metadata": {
                "evidence_records": [
                    {
                        **_record(
                            entity="flcn",
                            quote="flcn transcripts were detected in the embryonic brain.",
                            page=6,
                            section="Results",
                            chunk_id="chunk-flcn",
                        ),
                        "evidence_record_id": "evidence-flcn-brain",
                    }
                ]
            }
        },
    }

    assert extract_evidence_records_from_structured_result(envelope, payload_evidence="persisted") == [
        {
            **_record(
                entity="flcn",
                quote="flcn transcripts were detected in the embryonic brain.",
                page=6,
                section="Results",
                chunk_id="chunk-flcn",
            ),
            "evidence_record_id": "evidence-flcn-brain",
        }
    ]


def test_extract_evidence_records_from_domain_envelope_object_payload():
    envelope = {
        "envelope_id": "gene-envelope",
        "domain_pack_id": "gene",
        "extracted_objects": [
            {
                "object_type": "gene_mention_evidence",
                "object_role": "validated_reference",
                "pending_ref_id": "gene-crb",
                "payload": {
                    "mention": "Crumbs",
                    "evidence_record_id": "evidence-crb",
                    "verified_quote": "Crumbs regulates R8 cell fate.",
                    "page": 3,
                    "section": "Results",
                    "chunk_id": "chunk-crb",
                },
                "evidence_record_ids": ["evidence-crb"],
            }
        ],
        "metadata": {},
    }

    assert extract_evidence_records_from_structured_result(envelope, payload_evidence="persisted") == [
        {
            "entity": "Crumbs",
            "verified_quote": "Crumbs regulates R8 cell fate.",
            "page": 3,
            "section": "Results",
            "chunk_id": "chunk-crb",
            "evidence_record_id": "evidence-crb",
        }
    ]


def test_canonicalize_prunes_unreferenced_live_evidence_from_domain_envelope():
    crb_record = {
        **_record(
            entity="crumbs",
            quote="Crumbs protein acts as a positional cue for rhabdomere.",
            page=13,
            section="Results",
            chunk_id="chunk-crb",
        ),
        "evidence_record_id": "evidence-crb",
    }
    ninae_record = {
        **_record(
            entity="ninaE",
            quote="Decreased levels of Rh1 induced by mutating the ninaE gene.",
            page=14,
            section="Results",
            chunk_id="chunk-ninae",
        ),
        "evidence_record_id": "evidence-ninae",
    }
    opsin_record = {
        **_record(
            entity="Opsin",
            quote="Crumbs abundance was lower than the abundance of Opsin.",
            page=13,
            section="Results",
            chunk_id="chunk-opsin",
        ),
        "evidence_record_id": "evidence-opsin",
    }
    envelope = {
        "envelope_id": "gene-envelope",
        "domain_pack_id": "gene",
        "extracted_objects": [
            {
                "object_type": "gene_mention_evidence",
                "pending_ref_id": "gene-crb",
                "payload": {
                    "mention": "crumbs",
                    "evidence_record_id": "evidence-crb",
                },
                "evidence_record_ids": ["evidence-crb"],
            },
            {
                "object_type": "gene_mention_evidence",
                "pending_ref_id": "gene-ninae",
                "payload": {
                    "mention": "ninaE",
                    "evidence_record_id": "evidence-ninae",
                },
                "evidence_record_ids": ["evidence-ninae"],
            },
        ],
        "metadata": {"evidence_records": [crb_record, ninae_record]},
    }

    canonical = canonicalize_structured_result_payload(
        envelope,
        payload_evidence="model_written",
        preferred_evidence_records=[crb_record, opsin_record, ninae_record],
    )

    assert [
        record["evidence_record_id"]
        for record in canonical["metadata"]["evidence_records"]
    ] == ["evidence-crb", "evidence-ninae"]
    assert extract_evidence_records_from_structured_result(canonical, payload_evidence="persisted") == [
        crb_record,
        ninae_record,
    ]


def test_canonicalize_copies_payload_evidence_ids_to_curatable_objects():
    payload = {
        "curatable_objects": [
            {
                "object_type": "EvidenceQuote",
                "object_role": "metadata_only",
                "pending_ref_id": "quote-1",
                "payload": {
                    "evidence_record_id": "evidence-quote-1",
                    "verified_quote": "Notch mutant clones showed smooth eye facets.",
                    "page": 4,
                    "section": "Results",
                    "chunk_id": "chunk-notch",
                },
            },
            {
                "object_type": "Reference",
                "object_role": "validated_reference",
                "pending_ref_id": "reference-1",
                "payload": {"title": "Notch Controls Cell Adhesion in the Drosophila Eye"},
            },
            {
                "object_type": "AllelePaperEvidenceAssociation",
                "object_role": "curatable_unit",
                "pending_ref_id": "association-1",
                "payload": {
                    "association_kind": "allele_paper_evidence",
                    "evidence_record_ids": ["evidence-quote-1"],
                },
                "evidence_record_ids": ["evidence-quote-1"],
            },
        ],
        "metadata": {
            "evidence_records": [
                {
                    **_record(
                        entity="Notch",
                        quote="Notch mutant clones showed smooth eye facets.",
                        page=4,
                        section="Results",
                        chunk_id="chunk-notch",
                    ),
                    "evidence_record_id": "evidence-quote-1",
                }
            ]
        },
        "run_summary": {"kept_count": 1},
    }

    canonical = canonicalize_structured_result_payload(payload, payload_evidence="model_written")
    report = structured_result_evidence_reference_report(canonical)
    schema_report = structured_result_evidence_reference_report(
        canonical,
        expected_output_type=AllianceAlleleExtractionResultEnvelope,
    )

    assert canonical["curatable_objects"][0]["evidence_record_ids"] == [
        "evidence-quote-1"
    ]
    assert report["missing_record_refs"] == []
    assert schema_report["missing_record_refs"] == []
    assert structured_result_missing_evidence_record_refs(canonical) is False
    assert (
        structured_result_missing_evidence_record_refs(
            canonical,
            expected_output_type=AllianceAlleleExtractionResultEnvelope,
        )
        is False
    )


# ALL-1460 P8b: evidence names its file; a file without pages gives no page.
_FILE_ID = "6f1c2a9e-5b4d-4c3e-9a8b-7d6e5f4a3b2c"
_TABLE_SPAN = "4c1e2a9e-5b4d-4c3e-9a8b-7d6e5f4a3b2c:s0002:c0000-c0017:1a2b3c4d"


def _page_less_tool_output(**overrides):
    # The shape record_evidence returns for a row of a converted spreadsheet.
    output = {
        "status": "verified",
        "entity": "abc-1",
        "document_id": "doc-1",
        "file_id": _FILE_ID,
        "file_name": "Supplementary Table 2",
        "span_ids": [_TABLE_SPAN],
        "source_span_ids": [_TABLE_SPAN],
        "chunk_id": "4c1e2a9e-5b4d-4c3e-9a8b-7d6e5f4a3b2c",
        "chunk_ids": ["4c1e2a9e-5b4d-4c3e-9a8b-7d6e5f4a3b2c"],
        "verified_quote": "| abc-1 | 3 | 5 |",
        "section": "Sheet1",
        "source_fragments": [
            {
                "span_id": _TABLE_SPAN,
                "chunk_id": "4c1e2a9e-5b4d-4c3e-9a8b-7d6e5f4a3b2c",
                "document_id": "doc-1",
                "file_id": _FILE_ID,
                "file_name": "Supplementary Table 2",
                "text": "| abc-1 | 3 | 5 |",
                "char_start": 0,
                "char_end": 17,
                "text_hash": "1a2b3c4d",
                "span_index": 2,
                "span_type": "table_row",
                "spanizer_version": "pdf_sentence_v1",
                "section": "Sheet1",
            }
        ],
        "evidence_record_id": "evidence-page-less",
    }
    output.update(overrides)
    return output


def test_record_evidence_summary_keeps_page_less_evidence_that_names_its_file():
    record = build_record_evidence_summary_record(
        tool_name="record_evidence",
        tool_input={"entity": "abc-1"},
        tool_output=_page_less_tool_output(),
    )

    assert record is not None
    assert record["file_id"] == _FILE_ID
    assert record["file_name"] == "Supplementary Table 2"
    assert record["page"] is None
    assert record["source_fragments"][0]["file_id"] == _FILE_ID
    assert record["source_fragments"][0]["file_name"] == "Supplementary Table 2"
    assert "page" not in record["source_fragments"][0]


def test_record_evidence_summary_still_drops_page_less_evidence_without_a_file():
    output = _page_less_tool_output()
    output.pop("file_id")
    output.pop("file_name")

    assert (
        build_record_evidence_summary_record(
            tool_name="record_evidence",
            tool_input={"entity": "abc-1"},
            tool_output=output,
        )
        is None
    )


def test_stored_page_less_evidence_that_names_its_file_is_kept():
    stored = _page_less_tool_output()
    stored.pop("status")

    [record] = normalize_evidence_records([stored])

    assert record["file_id"] == _FILE_ID
    assert record["page"] is None
    assert record["evidence_record_id"] == "evidence-page-less"


def test_stored_page_less_evidence_without_a_file_is_still_dropped():
    stored = _page_less_tool_output()
    for key in ("status", "file_id", "file_name"):
        stored.pop(key)

    assert normalize_evidence_records([stored]) == []


def test_evidence_saved_before_files_were_recorded_normalizes_as_before():
    # A record as stored before 0.12.0: a page, no file. Expected output is what
    # origin/main a88e06413 produced for it.
    stored = {
        "entity": "abc-1",
        "verified_quote": "abc-1 was detected in the tested sample.",
        "page": 7,
        "section": "Results",
        "chunk_id": "chunk-7",
        "document_id": "doc-1",
        "source_span_ids": ["chunk-7:s0000:c0000-c0040:aaaabbbb"],
        "source_fragments": [
            {
                "span_id": "chunk-7:s0000:c0000-c0040:aaaabbbb",
                "chunk_id": "chunk-7",
                "text": "abc-1 was detected in the tested sample.",
                "page": 7,
            }
        ],
        "evidence_record_id": "evidence-1",
    }

    assert normalize_evidence_records([stored]) == [
        {
            "entity": "abc-1",
            "verified_quote": "abc-1 was detected in the tested sample.",
            "page": 7,
            "section": "Results",
            "chunk_id": "chunk-7",
            "document_id": "doc-1",
            "source_span_ids": ["chunk-7:s0000:c0000-c0040:aaaabbbb"],
            "source_fragments": [
                {
                    "span_id": "chunk-7:s0000:c0000-c0040:aaaabbbb",
                    "chunk_id": "chunk-7",
                    "text": "abc-1 was detected in the tested sample.",
                    "text_hash": "aaaabbbb",
                    "page": 7,
                }
            ],
            "evidence_record_id": "evidence-1",
        }
    ]



def test_record_evidence_summary_keeps_section_less_evidence_that_names_its_file():
    # Text before a file's first heading has no section; record_evidence omits it.
    output = _page_less_tool_output()
    output.pop("section")
    output["source_fragments"][0].pop("section")

    record = build_record_evidence_summary_record(
        tool_name="record_evidence",
        tool_input={"entity": "abc-1"},
        tool_output=output,
    )

    assert record is not None
    assert (record["section"], record["page"], record["file_id"]) == (None, None, _FILE_ID)
    [stored] = normalize_evidence_records([{**output, "status": "verified"}])
    assert stored["section"] is None


def test_section_less_evidence_without_a_file_is_still_dropped():
    output = _page_less_tool_output(page=3)
    for key in ("section", "file_id", "file_name"):
        output.pop(key)

    assert build_record_evidence_summary_record(
        tool_name="record_evidence", tool_input={"entity": "abc-1"}, tool_output=output,
    ) is None



def _recorded_record(**overrides):
    record = _page_less_tool_output(page=4)
    record.pop("status")
    record["source_fragments"][0]["page"] = 4
    record.update(overrides)
    return record


def _canonical_after_copy(copy):
    payload = {
        "items": [{"label": "abc-1", "entity_type": "gene", "source_mentions": ["abc-1"],
                   "evidence_record_ids": ["evidence-page-less"]}],
        "evidence_records": [copy],
        "run_summary": {"kept_count": 1},
    }
    canonical = canonicalize_structured_result_payload(
        payload, preferred_evidence_records=[_recorded_record()], payload_evidence="model_written",
    )
    [record] = canonical["evidence_records"]
    return record


def test_a_copy_without_the_file_does_not_erase_the_recorded_file():
    copy = {key: value for key, value in _recorded_record().items()
            if key not in ("file_id", "file_name", "source_fragments")}

    record = _canonical_after_copy({**copy, "agent_note": "Seen in Table 2."})

    assert (record["file_id"], record["file_name"]) == (_FILE_ID, "Supplementary Table 2")
    assert record["source_fragments"][0]["file_id"] == _FILE_ID
    assert record["agent_note"] == "Seen in Table 2."


def test_a_copy_without_the_page_does_not_null_a_recorded_page():
    copy = {key: value for key, value in _recorded_record().items() if key != "page"}

    record = _canonical_after_copy(copy)

    assert record["page"] == 4


def test_a_copy_naming_a_fake_file_with_invented_spans_and_page_changes_nothing():
    fake_span = "4c1e2a9e-5b4d-4c3e-9a8b-7d6e5f4a3b2c:s0009:c0000-c0010:deadbeef"
    copy = _recorded_record(
        file_id="00000000-0000-0000-0000-00000000fake", file_name="Invented.xlsx",
        verified_quote="An invented quote.", source_span_ids=[fake_span], page=99,
    )

    record = _canonical_after_copy(copy)

    assert (record["file_id"], record["file_name"]) == (_FILE_ID, "Supplementary Table 2")
    assert (record["verified_quote"], record["page"]) == ("| abc-1 | 3 | 5 |", 4)
    assert record["source_span_ids"] == [_TABLE_SPAN]


def test_a_copy_cannot_add_a_file_to_a_record_saved_before_files_were_recorded():
    recorded = {**_record(entity="abc-1", page=3), "evidence_record_id": "evidence-old"}
    copy = {**recorded, "file_id": "00000000-0000-0000-0000-00000000fake", "file_name": "Invented.xlsx"}
    payload = {
        "items": [{"label": "abc-1", "entity_type": "gene", "source_mentions": ["abc-1"],
                   "evidence_record_ids": ["evidence-old"]}],
        "evidence_records": [copy],
        "run_summary": {"kept_count": 1},
    }

    canonical = canonicalize_structured_result_payload(
        payload, payload_evidence="model_written", preferred_evidence_records=[recorded],
    )

    [record] = canonical["evidence_records"]
    assert "file_id" not in record
    assert "file_name" not in record


def test_a_model_written_record_that_names_a_file_but_was_never_recorded_is_dropped(caplog):
    import logging

    invented = {key: value for key, value in _recorded_record().items()}
    invented["evidence_record_id"] = "evidence-invented"
    payload = {
        "items": [{"label": "abc-1", "entity_type": "gene", "source_mentions": ["abc-1"],
                   "evidence_record_ids": ["evidence-invented"]}],
        "evidence_records": [invented],
        "run_summary": {"kept_count": 1},
    }

    with caplog.at_level(logging.WARNING):
        canonical = canonicalize_structured_result_payload(
            payload, payload_evidence="model_written", preferred_evidence_records=[],
        )

    assert canonical["evidence_records"] == []
    assert any("never recorded" in message for message in caplog.messages)


def test_a_second_record_evidence_call_for_the_same_entity_still_records():
    second_span = "4c1e2a9e-5b4d-4c3e-9a8b-7d6e5f4a3b2c:s0003:c0018-c0035:5e6f7a8b"
    first = _recorded_record()
    second = _recorded_record(
        evidence_record_id="evidence-page-less-2", verified_quote="| abc-1 | 4 | 6 |",
        source_span_ids=[second_span],
    )
    payload = {
        "items": [{"label": "abc-1", "entity_type": "gene", "source_mentions": ["abc-1"],
                   "evidence_record_ids": ["evidence-page-less", "evidence-page-less-2"]}],
        "evidence_records": [],
        "run_summary": {"kept_count": 1},
    }

    canonical = canonicalize_structured_result_payload(
        payload, payload_evidence="model_written", preferred_evidence_records=[first, second],
    )

    assert [record["evidence_record_id"] for record in canonical["evidence_records"]] == [
        "evidence-page-less", "evidence-page-less-2",
    ]


def test_persisted_results_keep_their_records_as_stored():
    stored = _recorded_record()
    payload = {
        "items": [{"label": "abc-1", "entity_type": "gene", "source_mentions": ["abc-1"],
                   "evidence_record_ids": ["evidence-page-less"]}],
        "evidence_records": [stored],
        "run_summary": {"kept_count": 1},
    }

    canonical = canonicalize_structured_result_payload(payload, payload_evidence="persisted")

    [record] = canonical["evidence_records"]
    assert record["file_id"] == _FILE_ID



def _payload_with_copy(copy, *, evidence_ids=("EV1",)):
    return {
        "items": [{"label": "abc-1", "entity_type": "gene", "source_mentions": ["abc-1"],
                   "evidence_record_ids": list(evidence_ids)}],
        "evidence_records": [copy],
        "run_summary": {"kept_count": 1},
    }


def test_a_correct_copy_with_its_own_id_is_remapped_to_the_recording():
    recorded = _recorded_record()
    copy = {**recorded, "evidence_record_id": "EV1"}

    canonical = canonicalize_structured_result_payload(
        _payload_with_copy(copy), payload_evidence="model_written", preferred_evidence_records=[recorded],
    )

    assert canonical["items"][0]["evidence_record_ids"] == ["evidence-page-less"]
    [record] = canonical["evidence_records"]
    assert (record["evidence_record_id"], record["file_id"]) == ("evidence-page-less", _FILE_ID)


def test_a_copy_with_its_own_id_and_another_file_keeps_the_recorded_file():
    recorded = _recorded_record()
    copy = {**recorded, "evidence_record_id": "EV1",
            "file_id": "00000000-0000-0000-0000-00000000fake", "file_name": "Invented.xlsx"}

    canonical = canonicalize_structured_result_payload(
        _payload_with_copy(copy), payload_evidence="model_written", preferred_evidence_records=[recorded],
    )

    assert canonical["items"][0]["evidence_record_ids"] == ["evidence-page-less"]
    [record] = canonical["evidence_records"]
    assert (record["file_id"], record["file_name"]) == (_FILE_ID, "Supplementary Table 2")


def test_an_inline_evidence_blob_naming_an_unrecorded_file_is_dropped_and_traced(monkeypatch):
    from src.lib.openai_agents import extraction_trace_events

    events = []
    monkeypatch.setattr(
        extraction_trace_events, "write_extraction_trace_event", lambda **event: events.append(event),
    )
    blob = {
        "entity": "abc-1", "verified_quote": "An invented quote.", "page": 99, "section": "Results",
        "chunk_id": "chunk-9", "file_id": "fake", "file_name": "Invented.xlsx",
        "evidence_record_id": "evidence-blob",
    }
    payload = {
        "items": [{"label": "abc-1", "entity_type": "gene", "source_mentions": ["abc-1"],
                   "evidence": [blob]}],
        "evidence_records": [],
        "run_summary": {"kept_count": 1},
    }

    canonical = canonicalize_structured_result_payload(
        payload, payload_evidence="model_written", preferred_evidence_records=[_recorded_record()],
    )

    assert all(record.get("file_id") != "fake" for record in canonical["evidence_records"])
    assert canonical["items"][0]["evidence_record_ids"] == []
    assert events == [{
        "event_type": "evidence.unrecorded_records_dropped",
        "output_summary": {
            "dropped_evidence_records": [
                {"evidence_record_id": "evidence-blob", "code": "unrecorded_file_evidence"}
            ],
            "count": 1,
        },
    }]


def test_an_inline_blob_copying_a_recording_is_remapped():
    recorded = _recorded_record()
    payload = {
        "items": [{"label": "abc-1", "entity_type": "gene", "source_mentions": ["abc-1"],
                   "evidence": [{**recorded, "evidence_record_id": "evidence-blob"}]}],
        "evidence_records": [],
        "run_summary": {"kept_count": 1},
    }

    canonical = canonicalize_structured_result_payload(
        payload, payload_evidence="model_written", preferred_evidence_records=[recorded],
    )

    assert canonical["items"][0]["evidence_record_ids"] == ["evidence-page-less"]


def test_record_evidence_summary_verified_payload_invalid_fields_logs_error_and_reports_sanitized_sentry(
    monkeypatch,
    caplog,
):
    import logging

    from src.lib.observability.sentry import _redact_runtime_exception_context

    reports = []

    def _fake_report_runtime_exception(exc, **kwargs):
        reports.append((exc, kwargs))
        return True

    monkeypatch.setattr(
        "src.lib.observability.runtime.report_runtime_exception",
        _fake_report_runtime_exception,
    )

    output = _page_less_tool_output(
        entity="SecretEntityName",
        verified_quote="Confidential paper sentence that must not enter Sentry.",
        evidence_record_id="evidence-secret-id",
        **{"sensitive_custom_key_from_paper": "ignored"},
    )
    output.pop("file_id")
    output.pop("file_name")
    output.pop("section")

    with caplog.at_level(logging.DEBUG, logger="src.lib.openai_agents.evidence_summary"):
        result = build_record_evidence_summary_record(
            tool_name="record_evidence",
            tool_input={"entity": "SecretEntityName"},
            tool_output=output,
        )

    assert result is None
    error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(error_records) == 1
    assert getattr(error_records[0], "sentry_skip_event", False) is True
    assert "invalid_fields=section,page" in error_records[0].getMessage()
    assert "SecretEntityName" not in error_records[0].getMessage()
    assert "Confidential paper sentence" not in error_records[0].getMessage()
    assert "evidence-secret-id" not in error_records[0].getMessage()
    assert "sensitive_custom_key_from_paper" not in error_records[0].getMessage()

    assert len(reports) == 1
    exc, kwargs = reports[0]
    assert isinstance(exc, RuntimeError)
    assert exc.__cause__ is None and exc.__context__ is None
    assert str(exc) == "Verified record_evidence payload failed evidence summary validation"
    assert kwargs["component"] == "evidence_summary"
    assert kwargs["operation"] == "verified_evidence_dropped"
    assert kwargs["level"] == "error"
    assert kwargs["include_request"] is False
    assert kwargs["tags"] == {
        "tool_name": "record_evidence",
        "failure_type": "invalid_verified_summary_fields",
    }
    assert kwargs["fingerprint"] == [
        "evidence_summary",
        "verified_evidence_dropped",
        "tool_summary",
        "section,page",
    ]
    expected_context = {
        "step": "tool_summary",
        "invalid_field_count": 2,
        "invalid_entity": False,
        "invalid_quote": False,
        "invalid_section": True,
        "invalid_locator_id": False,
        "invalid_page": True,
        "has_file_id": False,
        "has_evidence_record_id": True,
        "has_input_payload": True,
    }
    assert kwargs["context"] == expected_context
    # Every context field survives Sentry runtime_exception redaction without leaking content.
    assert _redact_runtime_exception_context(
        {"component": kwargs["component"], "operation": kwargs["operation"], **kwargs["context"]}
    ) == {"component": "evidence_summary", "operation": "verified_evidence_dropped", **expected_context}


def test_record_evidence_summary_survives_sentry_report_failure(monkeypatch, caplog):
    import logging

    def _boom(*_args, **_kwargs):
        raise RuntimeError("sentry unavailable")

    monkeypatch.setattr(
        "src.lib.observability.runtime.report_runtime_exception",
        _boom,
    )
    output = _page_less_tool_output()
    output.pop("file_id")
    output.pop("file_name")

    with caplog.at_level(logging.ERROR, logger="src.lib.openai_agents.evidence_summary"):
        result = build_record_evidence_summary_record(
            tool_name="record_evidence",
            tool_input={"entity": "abc-1"},
            tool_output=output,
        )

    assert result is None
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_record_evidence_summary_keeps_verified_output_when_tool_input_missing(
    monkeypatch,
    caplog,
):
    import logging

    reports = []
    monkeypatch.setattr(
        "src.lib.observability.runtime.report_runtime_exception",
        lambda exc, **kwargs: reports.append((exc, kwargs)) or True,
    )

    with caplog.at_level(logging.WARNING, logger="src.lib.openai_agents.evidence_summary"):
        record = build_record_evidence_summary_record(
            tool_name="record_evidence",
            tool_input=None,
            tool_output=_page_less_tool_output(),
        )

    assert record is not None
    assert record["entity"] == "abc-1"
    assert record["evidence_record_id"] == "evidence-page-less"
    assert reports == []
    assert caplog.records == []


def test_record_evidence_summary_verified_missing_entity_without_input_reports_error(
    monkeypatch,
    caplog,
):
    import logging

    reports = []
    monkeypatch.setattr(
        "src.lib.observability.runtime.report_runtime_exception",
        lambda exc, **kwargs: reports.append((exc, kwargs)) or True,
    )
    output = _page_less_tool_output(entity="   ")

    with caplog.at_level(logging.ERROR, logger="src.lib.openai_agents.evidence_summary"):
        result = build_record_evidence_summary_record(
            tool_name="record_evidence",
            tool_input=None,
            tool_output=output,
        )

    assert result is None
    assert len(reports) == 1
    assert reports[0][1]["context"]["invalid_entity"] is True
    assert reports[0][1]["context"]["has_input_payload"] is False
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_record_evidence_summary_non_verified_and_other_tools_stay_quiet(
    monkeypatch,
    caplog,
):
    import logging

    reports = []
    monkeypatch.setattr(
        "src.lib.observability.runtime.report_runtime_exception",
        lambda exc, **kwargs: reports.append((exc, kwargs)) or True,
    )

    cases = [
        ("read_chunk", {"chunk_index": 0}, {"status": "verified", "entity": ""}),
        ("record_evidence", {"entity": "abc-1"}, {"status": "not_found", "message": "not found"}),
        ("record_evidence", {"entity": "abc-1"}, {"status": "forbidden", "message": "forbidden"}),
        ("record_evidence", {"entity": "abc-1"}, {"status": "discarded", "message": "discarded"}),
        ("record_evidence", {"entity": "abc-1"}, {"status": "needs_source_read", "saved": False}),
        ("record_evidence", {"entity": "abc-1"}, {"status": "invalid_request", "saved": False}),
        ("record_evidence", {"entity": "abc-1"}, {"status": "invalid_arguments", "saved": False}),
        ("record_evidence", {"entity": "abc-1"}, "plain text tool error"),
        ("record_evidence", {"entity": "abc-1"}, None),
    ]

    with caplog.at_level(logging.WARNING, logger="src.lib.openai_agents.evidence_summary"):
        for tool_name, tool_input, tool_output in cases:
            assert (
                build_record_evidence_summary_record(
                    tool_name=tool_name,
                    tool_input=tool_input,
                    tool_output=tool_output,
                )
                is None
            )

    assert reports == []
    assert caplog.records == []


def test_record_evidence_summary_rejects_non_string_core_fields(monkeypatch, caplog):
    import logging

    reports = []
    monkeypatch.setattr(
        "src.lib.observability.runtime.report_runtime_exception",
        lambda exc, **kwargs: reports.append((exc, kwargs)) or True,
    )
    output = _page_less_tool_output(
        entity=123,
        verified_quote={"text": "abc"},
        chunk_id=["chunk-1"],
    )

    with caplog.at_level(logging.ERROR, logger="src.lib.openai_agents.evidence_summary"):
        result = build_record_evidence_summary_record(
            tool_name="record_evidence",
            tool_input={"entity": 123, "chunk_id": ["chunk-1"]},
            tool_output=output,
        )

    assert result is None
    assert len(reports) == 1
    ctx = reports[0][1]["context"]
    assert ctx["invalid_entity"] is True
    assert ctx["invalid_quote"] is True
    assert ctx["invalid_locator_id"] is True
    assert ctx["invalid_field_count"] == 3


def test_chat_tool_event_projection_does_not_duplicate_runner_drop_report(
    monkeypatch,
    caplog,
):
    import logging

    from src.api.chat_common import _build_evidence_record_from_tool_event

    reports = []
    monkeypatch.setattr(
        "src.lib.observability.runtime.report_runtime_exception",
        lambda exc, **kwargs: reports.append((exc, kwargs)) or True,
    )
    broken_output = _page_less_tool_output()
    broken_output.pop("file_id")
    broken_output.pop("file_name")

    event = {
        "type": "TOOL_COMPLETE",
        "details": {"toolName": "record_evidence"},
        "internal": {
            "tool_input": {"entity": "abc-1"},
            "tool_output": broken_output,
        },
    }

    with caplog.at_level(logging.WARNING, logger="src.lib.openai_agents.evidence_summary"):
        assert _build_evidence_record_from_tool_event(event) is None

    assert reports == []
    assert caplog.records == []


def test_generic_normalization_and_model_written_verified_status_stay_quiet(
    monkeypatch,
    caplog,
):
    import logging

    reports = []
    monkeypatch.setattr(
        "src.lib.observability.runtime.report_runtime_exception",
        lambda exc, **kwargs: reports.append((exc, kwargs)) or True,
    )

    broken_model_written = _page_less_tool_output()
    broken_model_written.pop("file_id")
    broken_model_written.pop("file_name")
    broken_model_written.pop("source_fragments")

    persisted_domain_object = {
        "extracted_objects": [
            {
                "object_type": "gene_mention",
                "payload": {"status": "verified", "symbol": "flcn"},
            }
        ]
    }
    model_payload = {
        "items": [{"label": "abc-1", "entity_type": "gene", "source_mentions": ["abc-1"],
                   "evidence_record_ids": []}],
        "evidence_records": [broken_model_written],
        "run_summary": {"kept_count": 1},
    }

    with caplog.at_level(logging.WARNING, logger="src.lib.openai_agents.evidence_summary"):
        assert normalize_evidence_records([broken_model_written]) == []
        assert extract_evidence_records_from_structured_result(
            persisted_domain_object, payload_evidence="persisted"
        ) == []
        canonical = canonicalize_structured_result_payload(
            model_payload, payload_evidence="model_written", preferred_evidence_records=[]
        )

    assert canonical["evidence_records"] == []
    assert reports == []
    assert caplog.records == []


def test_recorded_registry_reports_corrupted_preferred_records_without_status_and_skips_discarded(
    monkeypatch,
    caplog,
):
    import logging

    reports = []
    monkeypatch.setattr(
        "src.lib.observability.runtime.report_runtime_exception",
        lambda exc, **kwargs: reports.append((exc, kwargs)) or True,
    )

    # Corrupted summary record (status already stripped by build_record_evidence_summary_record)
    corrupted_summary = _recorded_record()
    corrupted_summary.pop("file_id")
    corrupted_summary.pop("file_name")
    corrupted_summary.pop("page")

    discarded_recorded = {**corrupted_summary, "workspace_status": "discarded"}
    not_found_recorded = {**corrupted_summary, "status": "not_found"}

    base_payload = {
        "items": [{"label": "abc-1", "entity_type": "gene", "source_mentions": ["abc-1"],
                   "evidence_record_ids": []}],
        "evidence_records": [],
        "run_summary": {"kept_count": 1},
    }

    with caplog.at_level(logging.WARNING, logger="src.lib.openai_agents.evidence_summary"):
        canonicalize_structured_result_payload(
            base_payload,
            payload_evidence="model_written",
            preferred_evidence_records=[discarded_recorded, not_found_recorded],
        )
        assert reports == []
        assert caplog.records == []

        canonicalize_structured_result_payload(
            base_payload,
            payload_evidence="model_written",
            preferred_evidence_records=[corrupted_summary],
        )

    assert len(reports) == 1
    assert reports[0][1]["component"] == "evidence_summary"
    assert reports[0][1]["operation"] == "verified_evidence_dropped"
    assert reports[0][1]["context"]["step"] == "recorded_registry"
    assert reports[0][1]["context"]["invalid_page"] is True
    assert "has_input_payload" not in reports[0][1]["context"]
    assert any(
        r.levelno == logging.ERROR and getattr(r, "sentry_skip_event", False) is True
        for r in caplog.records
    )


def test_specialist_canonicalization_and_evidence_enforcement_report_corrupted_live_record_once(
    monkeypatch,
):
    import json

    from src.lib.openai_agents import streaming_tools

    reports = []
    monkeypatch.setattr(
        "src.lib.observability.runtime.report_runtime_exception",
        lambda exc, **kwargs: reports.append((exc, kwargs)) or True,
    )
    monkeypatch.setattr(streaming_tools, "add_specialist_event", lambda _event: None)

    valid_live = _recorded_record(evidence_record_id="ev-valid")
    corrupted_live = _recorded_record(evidence_record_id="ev-corrupted")
    corrupted_live.pop("file_id")
    corrupted_live.pop("file_name")
    corrupted_live.pop("page")

    rejected_payload = {
        "summary": "Retained one gene with missing ref.",
        "curatable_objects": [
            {
                "object_type": "gene",
                "pending_ref_id": "gene-abc-1",
                "payload": {"mention": "abc-1", "normalized_id": "FB:FBgn0000001"},
                "evidence_record_ids": [],
            }
        ],
        "metadata": {"evidence_records": []},
        "run_summary": {"kept_count": 1},
    }
    valid_payload = {
        "summary": "Retained one gene.",
        "curatable_objects": [
            {
                "object_type": "gene",
                "pending_ref_id": "gene-abc-1",
                "payload": {"mention": "abc-1", "normalized_id": "FB:FBgn0000001"},
                "evidence_record_ids": ["ev-valid"],
            }
        ],
        "metadata": {"evidence_records": []},
        "run_summary": {"kept_count": 1},
    }

    read_tool_calls = [
        streaming_tools.SpecialistToolCall(tool_name="read_chunk", tool_args={"chunk_index": 0})
    ]
    reported_drop_ids: set[str] = set()
    rejected_feedback = streaming_tools._structured_specialist_finalization_feedback(
        rejected_payload,
        expected_output_type=GeneExtractionResultEnvelope,
        finalization_config={"checks": ["pdf_evidence"]},
        tool_calls=read_tool_calls,
        live_evidence_records=[valid_live, corrupted_live],
        reported_drop_ids=reported_drop_ids,
    )
    assert rejected_feedback.accepted_payload is None
    assert len(reports) == 1

    accepted_feedback = streaming_tools._structured_specialist_finalization_feedback(
        valid_payload,
        expected_output_type=GeneExtractionResultEnvelope,
        finalization_config={"checks": ["pdf_evidence"]},
        tool_calls=read_tool_calls,
        live_evidence_records=[valid_live, dict(corrupted_live)],
        reported_drop_ids=reported_drop_ids,
    )
    assert accepted_feedback.accepted_payload is not None
    assert len(reports) == 1

    from unittest.mock import Mock
    from src.lib.openai_agents.extraction_builder_workspace import stage_extraction_payload

    stage_extraction_payload(
        accepted_feedback.accepted_payload,
        workspace=Mock(),
        candidate_id="runner_structured_result",
        evidence_records=[valid_live, dict(corrupted_live)],
        reported_drop_ids=reported_drop_ids,
    )
    assert len(reports) == 1

    raw_output = json.dumps(valid_payload)
    canonical_text = streaming_tools._canonicalize_structured_output_text(
        raw_output,
        expected_output_type=GeneExtractionResultEnvelope,
        preferred_evidence_records=[valid_live, dict(corrupted_live)],
        reported_drop_ids=reported_drop_ids,
    )
    streaming_tools._emit_specialist_evidence_summary_or_raise(
        specialist_name="Gene Extractor",
        tool_name="ask_gene_extractor",
        expected_output_type=GeneExtractionResultEnvelope,
        final_output=canonical_text,
        live_evidence_records=[valid_live, corrupted_live],
        authored_evidence_record_ids={"ev-valid"},
    )
    extract_evidence_records_from_structured_result(
        canonical_text,
        payload_evidence="model_written",
        preferred_evidence_records=[valid_live, corrupted_live],
    )

    assert len(reports) == 1
    assert reports[0][1]["context"]["step"] == "recorded_registry"

    # A distinct malformed evidence_record_id is still reported, not suppressed by object reuse.
    distinct_corrupted = {**corrupted_live, "evidence_record_id": "ev-corrupted-2"}
    canonicalize_structured_result_payload(
        valid_payload,
        payload_evidence="model_written",
        preferred_evidence_records=[valid_live, distinct_corrupted],
        reported_drop_ids=reported_drop_ids,
    )
    assert len(reports) == 2


def test_canonicalize_prunes_all_evidence_when_all_extracted_objects_retired():
    retired_record = {
        **_record(
            entity="w*",
            quote="w* served as the genetic background control.",
            page=7,
            section="Methods",
            chunk_id="chunk-w",
        ),
        "evidence_record_id": "evidence-w-star",
    }
    all_empty_envelope = {
        "envelope_id": "allele-envelope-empty",
        "domain_pack_id": "example.allele",
        "extracted_objects": [],
        "metadata": {
            "evidence_records": [retired_record],
            "extraction_metadata": {"evidence_records": [retired_record]},
        },
    }
    reference_only_envelope = {
        "envelope_id": "allele-envelope-ref-only",
        "domain_pack_id": "example.allele",
        "extracted_objects": [
            {
                "object_type": "Reference",
                "object_role": "validated_reference",
                "pending_ref_id": "paper-reference-1",
                "payload": {"title": "Crumbs alleles"},
                "evidence_record_ids": [],
            }
        ],
        "metadata": {
            "extraction_metadata": {"evidence_records": [retired_record]},
        },
    }

    for envelope in (all_empty_envelope, reference_only_envelope):
        canonical = canonicalize_structured_result_payload(
            envelope,
            payload_evidence="persisted",
        )
        assert canonical["metadata"]["extraction_metadata"]["evidence_records"] == []
        if "evidence_records" in canonical["metadata"]:
            assert canonical["metadata"]["evidence_records"] == []
        assert extract_evidence_records_from_structured_result(
            envelope,
            payload_evidence="persisted",
        ) == []


@pytest.mark.parametrize(
    "references, expected_ids",
    [
        pytest.param({}, [], id="omitted"),
        pytest.param({"evidence_record_ids": []}, [], id="empty"),
        pytest.param({"evidence_record_ids": ["EV1"]}, ["EV1"], id="referenced"),
    ],
)
def test_item_evidence_pruning_is_idempotent(references, expected_ids):
    recorded = _recorded_record(evidence_record_id="EV1")
    recorded.pop("span_ids")  # Stored records use source_span_ids.
    unused = {**_record(entity="other"), "evidence_record_id": "EV2"}
    payload = {
        "items": [{"label": "abc-1", **references}],
        "evidence_records": [recorded, unused],
        "run_summary": {"kept_count": 1},
    }

    first = canonicalize_structured_result_payload(payload, payload_evidence="persisted")
    second = canonicalize_structured_result_payload(first, payload_evidence="persisted")
    staged = canonicalize_structured_result_payload(
        {**payload, "evidence_records": []},
        preferred_evidence_records=[recorded, unused],
        payload_evidence="model_written",
    )

    assert staged == first == second
    assert first["items"][0]["evidence_record_ids"] == expected_ids
    expected_records = [recorded] if expected_ids else []
    assert first["evidence_records"] == expected_records
    for value in (payload, first):
        assert extract_evidence_records_from_structured_result(
            value, payload_evidence="persisted",
        ) == expected_records


def test_canonicalize_distinguishes_empty_items_from_a_standalone_registry():
    evidence_record = {**_record(entity="TP53"), "evidence_record_id": "evidence-tp53"}
    registry = {"evidence_records": [evidence_record]}
    assert canonicalize_structured_result_payload(registry, payload_evidence="persisted") == registry
    assert canonicalize_structured_result_payload(
        {**registry, "items": []},
        payload_evidence="persisted",
    )["evidence_records"] == []
