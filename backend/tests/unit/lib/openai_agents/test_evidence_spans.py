"""Unit tests for deterministic PDF evidence spans."""

import pytest

from src.lib.openai_agents.evidence_spans import (
    EVIDENCE_SPAN_HASH_POLICY,
    EVIDENCE_SPANIZER_VERSION,
    EvidenceSpanResolutionError,
    build_evidence_spans,
    parse_evidence_span_id,
    resolve_evidence_span_id,
)


def test_build_evidence_spans_is_deterministic_and_preserves_exact_offsets():
    text = (
        "First sentence.  Second sentence mentions crb mutants.\n"
        "Fig. 2 shows the result. Final sentence"
    )

    first = build_evidence_spans(
        chunk_id="chunk-abc",
        chunk_text=text,
        page_number=9,
        section_title="Results",
    )
    second = build_evidence_spans(
        chunk_id="chunk-abc",
        chunk_text=text,
        page_number=9,
        section_title="Results",
    )

    assert [span.span_id for span in first] == [span.span_id for span in second]
    assert [span.text for span in first] == [
        "First sentence.",
        "Second sentence mentions crb mutants.",
        "Fig. 2 shows the result.",
        "Final sentence",
    ]
    assert first[1].text == text[first[1].char_start:first[1].char_end]
    assert first[1].page_number == 9
    assert first[1].section_title == "Results"
    assert first[1].spanizer_version == EVIDENCE_SPANIZER_VERSION
    assert EVIDENCE_SPANIZER_VERSION in EVIDENCE_SPAN_HASH_POLICY
    assert "sha256" in EVIDENCE_SPAN_HASH_POLICY


def test_resolve_evidence_span_id_parses_offsets_and_validates_hash():
    text = "Alpha sentence. Beta sentence supports evidence."
    spans = build_evidence_spans(chunk_id="chunk-abc", chunk_text=text)
    selected = spans[1]

    parsed = parse_evidence_span_id(selected.span_id)
    assert parsed.chunk_id == "chunk-abc"
    assert parsed.span_index == 1
    assert parsed.char_start == selected.char_start
    assert parsed.char_end == selected.char_end

    resolved = resolve_evidence_span_id(
        span_id=selected.span_id,
        chunk_text=text,
        expected_chunk_id="chunk-abc",
        page_number=4,
        section_title="Results",
    )

    assert resolved.text == "Beta sentence supports evidence."
    assert resolved.text == text[selected.char_start:selected.char_end]
    assert resolved.page_number == 4
    assert resolved.section_title == "Results"


def test_parse_evidence_span_id_accepts_more_than_four_span_digits():
    parsed = parse_evidence_span_id("chunk-abc:s12345:c0000-c0005:deadbeef")

    assert parsed.chunk_id == "chunk-abc"
    assert parsed.span_index == 12345
    assert parsed.char_start == 0
    assert parsed.char_end == 5
    assert parsed.text_hash == "deadbeef"


def test_parse_evidence_span_id_rejects_non_string_values():
    with pytest.raises(TypeError, match="span_id must be a string"):
        parse_evidence_span_id(None)  # type: ignore[arg-type]


def test_resolve_evidence_span_id_rejects_wrong_chunk_or_changed_text():
    text = "Alpha sentence. Beta sentence supports evidence."
    selected = build_evidence_spans(chunk_id="chunk-abc", chunk_text=text)[1]

    with pytest.raises(EvidenceSpanResolutionError, match="chunk ID"):
        resolve_evidence_span_id(
            span_id=selected.span_id,
            chunk_text=text,
            expected_chunk_id="other-chunk",
        )

    changed_text = text.replace("Beta", "Gamma")
    with pytest.raises(EvidenceSpanResolutionError, match="hash"):
        resolve_evidence_span_id(
            span_id=selected.span_id,
            chunk_text=changed_text,
            expected_chunk_id="chunk-abc",
        )


def test_source_blocks_without_punctuation_are_independent_but_line_wraps_are_not():
    text = "Heading without punctuation\n\nMice received B. acidifaciens and\nwere studied. Next sentence.\n \nAnother heading\n\nFinal paragraph"
    spans = build_evidence_spans(chunk_id="blocks", chunk_text=text)
    assert [s.text for s in spans] == [
        "Heading without punctuation", "Mice received B. acidifaciens and\nwere studied.",
        "Next sentence.", "Another heading", "Final paragraph",
    ]
    for span in spans:
        assert span.text == text[span.char_start:span.char_end]
        assert resolve_evidence_span_id(span_id=span.span_id, chunk_text=text).text == span.text


def test_trailing_bracket_citations_stay_attached_to_the_preceding_sentence():
    text = (
        "Mettl14<f/f> and Ythdf2<f/f> mice were described previously.[23] "
        "Albumin-Cre mice (JAX, 0 03574) were also described before.[9b] "
        "Mice were crossed as reported.[40–42] Final observation."
    )
    spans = build_evidence_spans(chunk_id="pmid-40278833", chunk_text=text)

    assert [span.text for span in spans] == [
        "Mettl14<f/f> and Ythdf2<f/f> mice were described previously.[23]",
        "Albumin-Cre mice (JAX, 0 03574) were also described before.[9b]",
        "Mice were crossed as reported.[40–42]",
        "Final observation.",
    ]
    for span in spans:
        assert span.text == text[span.char_start:span.char_end]
        assert resolve_evidence_span_id(span_id=span.span_id, chunk_text=text).text == span.text


def test_spaced_bracket_and_post_period_numeric_citations_split_cleanly():
    spaced = "Mice were described previously. [23] Genotypes were identified by PCR [21]."
    spaced_spans = build_evidence_spans(chunk_id="spaced-bracket", chunk_text=spaced)
    assert [span.text for span in spaced_spans] == [
        "Mice were described previously. [23]",
        "Genotypes were identified by PCR [21].",
    ]
    for span in spaced_spans:
        assert span.text == spaced[span.char_start:span.char_end]
        assert resolve_evidence_span_id(span_id=span.span_id, chunk_text=spaced).text == span.text

    sup = (
        "Mice were described previously.23 Albumin-Cre mice were used.1,2 "
        "The ratio was 3.14 in cohort alpha. Final sentence."
    )
    sup_spans = build_evidence_spans(chunk_id="sup-citations", chunk_text=sup)
    assert [span.text for span in sup_spans] == [
        "Mice were described previously.23",
        "Albumin-Cre mice were used.1,2",
        "The ratio was 3.14 in cohort alpha.",
        "Final sentence.",
    ]
    for span in sup_spans:
        assert span.text == sup[span.char_start:span.char_end]
        assert resolve_evidence_span_id(span_id=span.span_id, chunk_text=sup).text == span.text

    # Multiple space-separated bracket citations and words ending in "al." (like "survival.")
    # still split cleanly before the following sentence, while genuine "et al." does not.
    multi_bracket = "Mice were described previously. [23] [9b] Genotypes were identified by PCR [21]."
    multi_bracket_spans = build_evidence_spans(chunk_id="multi-bracket", chunk_text=multi_bracket)
    assert [span.text for span in multi_bracket_spans] == [
        "Mice were described previously. [23] [9b]",
        "Genotypes were identified by PCR [21].",
    ]

    survival = "The mice showed normal survival.23 Genotypes were identified by PCR [21]."
    survival_spans = build_evidence_spans(chunk_id="survival-al", chunk_text=survival)
    assert [span.text for span in survival_spans] == [
        "The mice showed normal survival.23",
        "Genotypes were identified by PCR [21].",
    ]

    et_al = "Smith et al. reported the original knockout line."
    assert [span.text for span in build_evidence_spans(chunk_id="et-al", chunk_text=et_al)] == [et_al]

    # Bracket-numbered bibliography entries split into distinct spans on both
    # newline-separated and same-line boundaries without pulling [24] backward.
    multiline_refs = "[23] Liu et al. 2019.\n[24] Li et al. 2018."
    multiline_spans = build_evidence_spans(chunk_id="multiline-bracket", chunk_text=multiline_refs)
    assert [span.text for span in multiline_spans] == [
        "[23] Liu et al. 2019.",
        "[24] Li et al. 2018.",
    ]

    sameline_refs = "[23] Liu et al. 2019. Mouse models. [24] Li et al. 2018."
    sameline_spans = build_evidence_spans(chunk_id="sameline-bracket", chunk_text=sameline_refs)
    assert [span.text for span in sameline_spans] == [
        "[23] Liu et al. 2019.",
        "Mouse models.",
        "[24] Li et al. 2018.",
    ]


def test_bibliography_numbers_and_dois_do_not_split_citations():
    text = (
        "40. Ghilardi N, Kljavin N, Chen Q. 2004. Compromised responses in IL-23-deficient mice. "
        "J Immunol 172:2827–2833. doi:10.4049/jimmunol.172.5.2827\n\n"
        "41. Ye P, Rodriguez FH. 2001. Requirement of IL-17 receptor signaling. "
        "doi:10.1016/j.cell.2024.01.001\n\n"
        "42. Zheng M et al. 2016. Study details. https://doi.org/10.1038/s41586-024-07123-4\n\n"
        "23a. Liu J et al. 2019. Biochim Biophys Acta Mol Basis Dis. doi:10.1016/j.bbadis.2019.04.011"
    )
    spans = build_evidence_spans(chunk_id="pmid-40862610", chunk_text=text)

    assert not any(span.text in {"40.", "41.", "42.", "23a."} for span in spans)
    assert spans[0].text.startswith("40. Ghilardi N")
    assert any("doi:10.4049/jimmunol.172.5.2827" in span.text for span in spans)
    assert any("doi:10.1016/j.cell.2024.01.001" in span.text for span in spans)
    assert any("https://doi.org/10.1038/s41586-024-07123-4" in span.text for span in spans)
    assert any("doi:10.1016/j.bbadis.2019.04.011" in span.text for span in spans)
    for span in spans:
        assert span.text == text[span.char_start:span.char_end]
        assert resolve_evidence_span_id(span_id=span.span_id, chunk_text=text).text == span.text


def test_single_newline_bibliography_numbers_stay_attached_and_prose_years_still_split():
    refs = (
        "40. Ghilardi N et al. doi:10.4049/jimmunol.172.5.2827.\n"
        "41. Ye P et al. doi:10.1165/ajrcmb.25.3.4422."
    )
    ref_spans = build_evidence_spans(chunk_id="refs-inline", chunk_text=refs)
    assert [span.text for span in ref_spans] == [
        "40. Ghilardi N et al. doi:10.4049/jimmunol.172.5.2827.",
        "41. Ye P et al. doi:10.1165/ajrcmb.25.3.4422.",
    ]

    prose = "The cohort was generated in 2024. See Supp. Fig. 1C for survival curves. Next sentence."
    prose_spans = build_evidence_spans(chunk_id="prose-years", chunk_text=prose)
    assert [span.text for span in prose_spans] == [
        "The cohort was generated in 2024.",
        "See Supp. Fig. 1C for survival curves.",
        "Next sentence.",
    ]
