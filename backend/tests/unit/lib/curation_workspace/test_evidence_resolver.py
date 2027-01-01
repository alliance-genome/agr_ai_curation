"""Unit tests for deterministic evidence-anchor resolution."""

from __future__ import annotations

from uuid import UUID

import pytest

from src.lib.curation_workspace.evidence_resolver import DeterministicEvidenceAnchorResolver
from src.lib.curation_workspace.pipeline import EvidenceResolutionContext, NormalizedCandidate
from src.schemas.curation_prep import CurationPrepCandidate
from src.schemas.curation_workspace import EvidenceAnchor, EvidenceAnchorKind, EvidenceLocatorQuality


# The evidence's file: its pieces are 0 to 99 of the paper. Made-up id.
_FILE_ID = UUID("6f1c2a9e-5b4d-4c3e-9a8b-7d6e5f4a3b2c")
_FILE_RANGE = (0, 99)


def _make_candidate(anchor_payload: dict, *, field_path: str = "gene_symbol") -> CurationPrepCandidate:
    return CurationPrepCandidate.model_validate(
        {
            "adapter_key": "gene",
            "payload": {
                "gene_symbol": "tinman",
                "anatomy_label": "embryonic heart",
                "is_negative": False,
            },
            "evidence_records": [
                {
                    "evidence_record_id": "evidence-1",
                    "source": "extracted",
                    "extraction_result_id": "extract-1",
                    "field_paths": [field_path],
                    "anchor": anchor_payload,
                    "notes": [],
                }
            ],
            "conversation_context_summary": "Conversation summary.",
        }
    )


def _make_anchor_payload(**overrides: object) -> dict:
    payload = {
        "anchor_kind": "snippet",
        "locator_quality": "exact_quote",
        "supports_decision": "supports",
        "snippet_text": "Verified quote from the paper.",
        "sentence_text": "Verified quote from the paper.",
        "normalized_text": None,
        "viewer_search_text": "Verified quote from the paper.",
        "page_number": 4,
        "page_label": None,
        "section_title": "Results",
        "subsection_title": "Expression analysis",
        "figure_reference": "Figure 2A",
        "table_reference": None,
        "chunk_ids": ["chunk-1"],
    }
    payload.update(overrides)
    return payload


def _make_context(*, current_user_id: str | None = None) -> EvidenceResolutionContext:
    return EvidenceResolutionContext(
        document_id="document-1",
        adapter_key="gene",
        prep_extraction_result_id="prep-result-1",
        candidate_index=0,
        current_user_id=current_user_id,
    )


def _make_normalized_candidate(candidate: CurationPrepCandidate) -> NormalizedCandidate:
    return NormalizedCandidate(
        prep_candidate=candidate,
        normalized_payload=dict(candidate.payload),
        draft_fields=[],
    )


def _resolve_anchor(
    candidate: CurationPrepCandidate,
    *,
    chunks: list[dict],
    resolve_against_document: bool = True,
    pages_trusted: bool = True,
) -> tuple[EvidenceAnchor, list[str], list[str]]:
    resolver = DeterministicEvidenceAnchorResolver(
        source_file_id=_FILE_ID,
        chunk_index_range=_FILE_RANGE,
        pages_trusted=pages_trusted,
        user_id_resolver=lambda _prep_result_id: "user-1",
        chunk_loader=lambda _document_id, _user_id: chunks,
        resolve_against_document=resolve_against_document,
    )
    result = resolver.resolve(
        candidate,
        normalized_candidate=_make_normalized_candidate(candidate),
        context=_make_context(),
    )
    resolved_record = result[0]
    return (
        EvidenceAnchor.model_validate(resolved_record.anchor),
        resolved_record.warnings,
        resolved_record.field_keys,
    )


def test_resolver_preserves_tool_verified_anchor_payload():
    candidate = _make_candidate(_make_anchor_payload())
    resolver = DeterministicEvidenceAnchorResolver(
        source_file_id=_FILE_ID, chunk_index_range=_FILE_RANGE, pages_trusted=True
    )

    result = resolver.resolve(
        candidate,
        normalized_candidate=_make_normalized_candidate(candidate),
        context=_make_context(),
    )

    assert len(result) == 1
    resolved_record = result[0]
    anchor = EvidenceAnchor.model_validate(resolved_record.anchor)

    assert resolved_record.field_keys == ["gene_symbol"]
    assert resolved_record.field_group_keys == []
    assert resolved_record.is_primary is True
    assert resolved_record.warnings == []
    assert anchor.anchor_kind is EvidenceAnchorKind.SNIPPET
    assert anchor.locator_quality is EvidenceLocatorQuality.EXACT_QUOTE
    assert anchor.snippet_text == "Verified quote from the paper."
    assert anchor.page_number == 4
    assert anchor.section_title == "Results"
    assert anchor.subsection_title == "Expression analysis"
    assert anchor.figure_reference == "Figure 2A"
    assert anchor.table_reference is None
    assert anchor.chunk_ids == ["chunk-1"]


def test_resolver_document_lookup_enriches_quote_from_matching_chunk():
    candidate = _make_candidate(
        _make_anchor_payload(
            page_number=None,
            section_title=None,
            subsection_title=None,
            figure_reference=None,
            chunk_ids=[],
        )
    )

    anchor, warnings, field_keys = _resolve_anchor(
        candidate,
        chunks=[
            {
                "id": "chunk-1",
                "chunk_index": 0,
                "content": "Introductory text. Verified quote from the paper. Closing text.",
                "page_number": 3,
                "section_title": "Results",
                "subsection": "Association",
                "metadata": {},
            }
        ],
    )

    assert field_keys == ["gene_symbol"]
    assert anchor.locator_quality is EvidenceLocatorQuality.EXACT_QUOTE
    assert anchor.anchor_kind is EvidenceAnchorKind.SNIPPET
    assert anchor.page_number == 3
    assert anchor.section_title == "Results"
    assert anchor.subsection_title == "Association"
    assert anchor.viewer_search_text == "Verified quote from the paper."
    assert anchor.chunk_ids == ["chunk-1"]
    assert warnings == []


def test_resolver_matches_fly_publication_quote_with_spaced_crb_identifier():
    quote = (
        "The c rb 8F105 mutation induces a premature stop codon, resulting in a "
        "truncated protein lacking the C-terminal 23 amino acids."
    )
    candidate = _make_candidate(
        _make_anchor_payload(
            snippet_text=quote,
            sentence_text=quote,
            viewer_search_text=quote,
            page_number=6,
            section_title="2. Results and Discussion",
            subsection_title="Linking Phenotype to Genotype through Molecular Abundance of Eye Proteins",
            chunk_ids=[],
        )
    )

    anchor, warnings, field_keys = _resolve_anchor(
        candidate,
        chunks=[
            {
                "id": "chunk-crb-8f105",
                "chunk_index": 0,
                "content": (
                    "Molar abundance of Crb corroborated our expectations for the "
                    "different genetic lesions: crb 11A22 is a protein null allele and, "
                    "accordingly, the protein was not detected (Figure 5E). The c rb "
                    "8F105 mutation induces a premature stop codon, resulting in a "
                    "truncated protein lacking the C-terminal 23 amino acids. In line "
                    "with this, we detected, on average, 0.4 ± 0.1 fmoles Crb protein/eye "
                    "in c rb 8F105 as compared to 1.0 ± 0.1 fmoles/eye in control flies."
                ),
                "page_number": 6,
                "section_title": "2. Results and Discussion",
                "subsection": "Linking Phenotype to Genotype through Molecular Abundance of Eye Proteins",
                "metadata": {},
            }
        ],
    )

    assert field_keys == ["gene_symbol"]
    assert anchor.locator_quality is EvidenceLocatorQuality.EXACT_QUOTE
    assert anchor.page_number == 6
    assert (
        anchor.subsection_title
        == "Linking Phenotype to Genotype through Molecular Abundance of Eye Proteins"
    )
    assert anchor.viewer_search_text == quote
    assert anchor.chunk_ids == ["chunk-crb-8f105"]
    assert warnings == []


def test_resolver_uses_context_current_user_id_when_prep_result_has_no_user_id():
    candidate = _make_candidate(_make_anchor_payload(page_number=None, section_title=None, chunk_ids=[]))
    observed_users: list[str | None] = []

    resolver = DeterministicEvidenceAnchorResolver(
        source_file_id=_FILE_ID,
        chunk_index_range=_FILE_RANGE,
        pages_trusted=True,
        user_id_resolver=lambda _prep_result_id: None,
        chunk_loader=lambda _document_id, user_id: (
            observed_users.append(user_id)
            or [
                {
                    "id": "chunk-1",
                    "chunk_index": 0,
                    "content": "Verified quote from the paper.",
                    "page_number": 3,
                    "section_title": "Results",
                    "subsection": "Association",
                    "metadata": {},
                }
            ]
        ),
        resolve_against_document=True,
    )

    resolver.resolve(
        candidate,
        normalized_candidate=_make_normalized_candidate(candidate),
        context=_make_context(current_user_id="user-from-request"),
    )

    assert observed_users == ["user-from-request"]


def test_resolver_caches_document_chunks_for_same_document_and_user():
    candidate = _make_candidate(_make_anchor_payload(page_number=None, section_title=None, chunk_ids=[]))
    load_calls: list[tuple[str, str | None]] = []

    resolver = DeterministicEvidenceAnchorResolver(
        source_file_id=_FILE_ID,
        chunk_index_range=_FILE_RANGE,
        pages_trusted=True,
        user_id_resolver=lambda _prep_result_id: "user-1",
        chunk_loader=lambda document_id, user_id: (
            load_calls.append((document_id, user_id))
            or [
                {
                    "id": "chunk-1",
                    "chunk_index": 0,
                    "content": "Verified quote from the paper.",
                    "page_number": 3,
                    "section_title": "Results",
                    "subsection": "Association",
                    "metadata": {},
                }
            ]
        ),
        resolve_against_document=True,
    )

    resolver.resolve(
        candidate,
        normalized_candidate=_make_normalized_candidate(candidate),
        context=_make_context(),
    )
    resolver.resolve(
        candidate,
        normalized_candidate=_make_normalized_candidate(candidate),
        context=_make_context(),
    )

    assert load_calls == [("document-1", "user-1")]


def test_resolver_moves_table_literal_into_table_reference():
    candidate = _make_candidate(
        _make_anchor_payload(
            figure_reference="Table 3",
            table_reference=None,
        ),
        field_path="anatomy_label",
    )
    resolver = DeterministicEvidenceAnchorResolver(
        source_file_id=_FILE_ID, chunk_index_range=_FILE_RANGE, pages_trusted=True
    )

    result = resolver.resolve(
        candidate,
        normalized_candidate=_make_normalized_candidate(candidate),
        context=_make_context(),
    )

    anchor = EvidenceAnchor.model_validate(result[0].anchor)

    assert result[0].field_keys == ["anatomy_label"]
    assert anchor.figure_reference is None
    assert anchor.table_reference == "Table 3"


def test_resolver_finds_a_table_row_quote_in_its_stored_piece_exactly():
    """P4: a table-row quote is an exact line of a whole-row table piece, pipes and all,
    so record-time resolution matches it exactly. (Only the PDF viewer, which searches
    the PDF's own text layer, needs the row's cell text.)"""

    row = "| XS1 | 3 | 5 | 4.0 |"
    candidate = _make_candidate(
        _make_anchor_payload(
            snippet_text=row,
            sentence_text=row,
            viewer_search_text=row,
            page_number=None,
            section_title=None,
            subsection_title=None,
            figure_reference=None,
            chunk_ids=[],
        )
    )

    anchor, warnings, _field_keys = _resolve_anchor(
        candidate,
        chunks=[
            {
                "id": "chunk-7",
                "chunk_index": 7,
                "content": "| Line | Rep 1 | Rep 2 | Mean |\n| --- | --- | --- | --- |\n| N2 | 12 | 14 | 13.0 |\n" + row,
                "page_number": 4,
                "section_title": "Sheet1",
                "metadata": {},
            }
        ],
    )

    assert anchor.locator_quality is EvidenceLocatorQuality.EXACT_QUOTE
    assert anchor.chunk_ids == ["chunk-7"]
    assert anchor.page_number == 4
    assert warnings == []


def _two_file_chunks(quote: str) -> list[dict]:
    # The same sentence in the main paper (piece 3) and in a supplement (piece 120).
    return [
        {
            "id": "main-piece",
            "chunk_index": 3,
            "content": f"Main text. {quote} More main text.",
            "page_number": 2,
            "section_title": "Results",
            "metadata": {},
        },
        {
            "id": "supplement-piece",
            "chunk_index": 120,
            "content": f"Sheet text. {quote} More sheet text.",
            "page_number": None,
            "section_title": "Sheet1",
            "metadata": {},
        },
    ]


@pytest.mark.parametrize(
    ("chunk_index_range", "expected_chunk"),
    [((0, 99), "main-piece"), ((100, 130), "supplement-piece")],
    ids=["main_file", "supplement_file"],
)
def test_resolver_searches_only_the_evidence_file(chunk_index_range, expected_chunk):
    quote = "Verified quote from the paper."
    candidate = _make_candidate(_make_anchor_payload(page_number=None, chunk_ids=[]))
    resolver = DeterministicEvidenceAnchorResolver(
        source_file_id=_FILE_ID,
        chunk_index_range=chunk_index_range,
        pages_trusted=True,
        user_id_resolver=lambda _prep_result_id: "user-1",
        chunk_loader=lambda _document_id, _user_id: _two_file_chunks(quote),
        resolve_against_document=True,
    )

    [record] = resolver.resolve(
        candidate,
        normalized_candidate=_make_normalized_candidate(candidate),
        context=_make_context(),
    )

    assert record.source_file_id == _FILE_ID
    assert EvidenceAnchor.model_validate(record.anchor).chunk_ids == [expected_chunk]
    assert record.warnings == []


def test_resolver_refuses_a_piece_without_a_piece_number():
    candidate = _make_candidate(_make_anchor_payload(chunk_ids=[]))
    chunks = _two_file_chunks("Verified quote from the paper.")
    del chunks[0]["chunk_index"]
    resolver = DeterministicEvidenceAnchorResolver(
        source_file_id=_FILE_ID,
        chunk_index_range=_FILE_RANGE,
        pages_trusted=True,
        user_id_resolver=lambda _prep_result_id: "user-1",
        chunk_loader=lambda _document_id, _user_id: chunks,
        resolve_against_document=True,
    )

    with pytest.raises(ValueError, match="has no chunk_index"):
        resolver.resolve(
            candidate,
            normalized_candidate=_make_normalized_candidate(candidate),
            context=_make_context(),
        )


@pytest.mark.parametrize("pages_trusted, page", [(True, 3), (False, None)],
                         ids=["upload read by the extraction service", "file from provider-converted text"])
def test_a_resolved_anchor_takes_a_stored_page_only_from_a_file_with_real_pages(pages_trusted, page):
    # ALL-1460: the workspace resolver (POST /curation-workspace/evidence/resolve and
    # /recompute) applies the same rule as the reading tools and record_evidence.
    candidate = _make_candidate(_make_anchor_payload(page_number=None, section_title=None, chunk_ids=[]))
    chunks = [{"id": "chunk-1", "chunk_index": 0, "content": "Verified quote from the paper.",
               "page_number": 3, "section_title": "Results", "metadata": {}}]

    anchor, _warnings, _keys = _resolve_anchor(candidate, chunks=chunks, pages_trusted=pages_trusted)

    assert anchor.page_number == page


@pytest.mark.parametrize(
    ("chunk_text", "expected_quality"),
    [
        (
            "Ptprc<a> (B6 CD45.1) and Esr1<tm1Ksk+/-> mice were purchased from JAX.",
            EvidenceLocatorQuality.EXACT_QUOTE,
        ),
        (
            "Ptprca (B6 CD45.1) and Esr1tm1Ksk+/- mice were purchased from JAX.",
            EvidenceLocatorQuality.NORMALIZED_QUOTE,
        ),
        (
            "Ptprc a (B6 CD45.1) and Esr1 tm1Ksk+/- mice were purchased from JAX.",
            EvidenceLocatorQuality.NORMALIZED_QUOTE,
        ),
    ],
    ids=["preserved-chunk", "flattened-pdf-text", "spaced-pdf-text"],
)
def test_resolver_matches_preserved_superscript_quotes_against_raw_pdf_variants(
    chunk_text: str,
    expected_quality: EvidenceLocatorQuality,
):
    quote = "Ptprc<a> (B6 CD45.1) and Esr1<tm1Ksk+/-> mice were purchased from JAX."
    candidate = _make_candidate(
        _make_anchor_payload(
            snippet_text=quote,
            sentence_text=quote,
            viewer_search_text=quote,
            page_number=None,
            section_title=None,
            subsection_title=None,
            figure_reference=None,
            chunk_ids=[],
        )
    )

    anchor, warnings, _keys = _resolve_anchor(
        candidate,
        chunks=[
            {
                "id": "chunk-mice",
                "chunk_index": 0,
                "content": f"Mice. {chunk_text} Additional details.",
                "page_number": 7,
                "section_title": "Materials and methods",
                "subsection": "Mice",
                "metadata": {},
            }
        ],
    )

    assert anchor.locator_quality is expected_quality
    assert anchor.chunk_ids == ["chunk-mice"]
    assert anchor.page_number == 7
    assert anchor.section_title == "Materials and methods"
    assert anchor.subsection_title == "Mice"
    assert warnings == []


def test_resolver_matches_flattened_quote_against_preserved_superscript_chunk():
    quote = "Ptprca (B6 CD45.1) mice were purchased from JAX."
    candidate = _make_candidate(
        _make_anchor_payload(
            snippet_text=quote,
            sentence_text=quote,
            viewer_search_text=quote,
            page_number=None,
            section_title=None,
            subsection_title=None,
            figure_reference=None,
            chunk_ids=[],
        )
    )

    anchor, warnings, _keys = _resolve_anchor(
        candidate,
        chunks=[
            {
                "id": "chunk-sup",
                "chunk_index": 0,
                "content": "Mice. Ptprc<a> (B6 CD45.1) mice were purchased from JAX.",
                "page_number": 7,
                "section_title": "Materials and methods",
                "subsection": "Mice",
                "metadata": {},
            }
        ],
    )

    assert anchor.locator_quality is EvidenceLocatorQuality.NORMALIZED_QUOTE
    assert anchor.chunk_ids == ["chunk-sup"]
    assert anchor.page_number == 7
    assert warnings == []


@pytest.mark.parametrize(
    ("query", "chunk_text", "expected_matched"),
    [
        ("Mice carrying Ptprca", "Mice carrying Ptprc<a>", "Mice carrying Ptprc<a>"),
        ("Mice carrying Ptprc a", "Mice carrying Ptprc<a>", "Mice carrying Ptprc<a>"),
        ("Esr1tm1Ksk+/-", "Mice carrying Esr1<tm1Ksk><+/->", "Esr1<tm1Ksk><+/->"),
    ],
    ids=["terminal-flattened", "terminal-spaced", "adjacent-split-superscripts"],
)
def test_resolver_preserves_closing_angle_bracket_on_terminal_and_adjacent_superscripts(
    query: str,
    chunk_text: str,
    expected_matched: str,
):
    candidate = _make_candidate(
        _make_anchor_payload(
            snippet_text=None,
            sentence_text=None,
            normalized_text=query,
            viewer_search_text=None,
            page_number=None,
            section_title=None,
            subsection_title=None,
            figure_reference=None,
            chunk_ids=[],
        )
    )

    anchor, warnings, _keys = _resolve_anchor(
        candidate,
        chunks=[
            {
                "id": "chunk-term",
                "chunk_index": 0,
                "content": chunk_text,
                "page_number": 7,
                "section_title": "Methods",
                "metadata": {},
            }
        ],
    )

    assert anchor.locator_quality is EvidenceLocatorQuality.NORMALIZED_QUOTE
    assert anchor.snippet_text == expected_matched
    assert anchor.chunk_ids == ["chunk-term"]
    assert warnings == []


def test_resolver_flattens_adjacent_split_superscripts_in_quote_against_flattened_pdf():
    quote = "Esr1<tm1Ksk><+/-> and Ca<2><+> were measured."
    candidate = _make_candidate(
        _make_anchor_payload(
            snippet_text=quote,
            sentence_text=quote,
            viewer_search_text=quote,
            page_number=None,
            section_title=None,
            subsection_title=None,
            figure_reference=None,
            chunk_ids=[],
        )
    )

    anchor, warnings, _keys = _resolve_anchor(
        candidate,
        chunks=[
            {
                "id": "chunk-adj",
                "chunk_index": 0,
                "content": "Results. Esr1tm1Ksk+/- and Ca2+ were measured.",
                "page_number": 5,
                "section_title": "Results",
                "metadata": {},
            }
        ],
    )

    assert anchor.locator_quality is EvidenceLocatorQuality.NORMALIZED_QUOTE
    assert anchor.chunk_ids == ["chunk-adj"]
    assert warnings == []


def test_resolver_preserves_supplementary_figure_reference_when_coalescing():
    quote = "Mice lacking the IL-22 receptor (Il22ra1−/−) were tested (Supp Fig. 1C)."
    candidate = _make_candidate(
        _make_anchor_payload(
            snippet_text=quote,
            sentence_text=quote,
            viewer_search_text=quote,
            figure_reference=None,
            page_number=None,
            section_title=None,
            subsection_title=None,
            chunk_ids=[],
        )
    )

    anchor, warnings, _keys = _resolve_anchor(
        candidate,
        chunks=[
            {
                "id": "chunk-supp",
                "chunk_index": 0,
                "content": quote,
                "page_number": 4,
                "section_title": "Results",
                "metadata": {},
            }
        ],
    )

    assert anchor.figure_reference == "Supp Fig. 1C"
    assert warnings == []
