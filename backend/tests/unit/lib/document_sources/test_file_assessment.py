"""Per-file structural checks R1 to R7: one failing case per check and its passing twin."""

from __future__ import annotations

import pytest

from src.lib.document_sources.file_assessment import (
    FileCheckLimits,
    FileProfile,
    OmittedSheet,
    SheetAssessmentSummary,
    assess_converted_file,
    filter_workbook_markdown,
    summarize_assessments,
)
from src.lib.document_sources.file_reasons import FileReason


def _limits(**overrides) -> FileCheckLimits:
    values = dict(
        max_bytes=10_000,
        few_characters_below=20,
        row_token_limit=50,
        # One token per character keeps the arithmetic visible in the tests.
        count_tokens=len,
        token_encoding="made-up-encoding",
    )
    values.update(overrides)
    return FileCheckLimits(**values)


PLAIN = FileProfile(single_title_required=False)
TITLED = FileProfile(single_title_required=True)
WORKBOOK = FileProfile(single_title_required=True, per_worksheet_checks=True)

TABLE = (
    "# Made-up workbook\n\n"
    "Sheet one lists made-up strains and their scores.\n\n"
    "| strain | score |\n"
    "| --- | --- |\n"
    "| s1 | 1 |\n"
    "| s2 | 2 |\n"
)


def _assess(text: str, profile: FileProfile = PLAIN, **limits) -> object:
    return assess_converted_file(text.encode("utf-8"), profile, _limits(**limits))


def test_a_well_formed_file_passes_with_no_note():
    result = _assess(TABLE, TITLED)
    assert result.refused is False and result.reason is None
    assert result.few_characters_count is None


def test_r1_too_large_is_refused_and_the_limit_passes():
    content = "x" * 101
    assert _assess(content, max_bytes=100).reason is FileReason.TOO_LARGE
    refused = _assess(content, max_bytes=100)
    assert (refused.measured_value, refused.limit_value) == (101, 100)
    assert _assess("x" * 100, max_bytes=100, few_characters_below=0).refused is False


@pytest.mark.parametrize(
    "content",
    [b"\xff\xfe not utf-8", "bad � char".encode(), "nul \x00 char".encode(), "bell \x07".encode(),
     "del \x7f".encode()],
)
def test_r2_damaged_or_control_characters_are_refused(content):
    result = assess_converted_file(content, PLAIN, _limits())
    assert result.reason is FileReason.INVALID_TEXT


def test_r2_tabs_and_both_line_endings_pass():
    assert _assess("a\tb\r\nc\nmore readable text here", few_characters_below=0).refused is False


def test_r3_few_characters_is_a_note_only_with_the_count():
    result = _assess("# Title\n\n![figure](image.png)\n", few_characters_below=200)
    assert result.refused is False
    assert result.few_characters_count == len("![figure](image.png)")


def test_r3_does_not_count_headings_pipes_or_separator_rows():
    text = "# Heading words\n\n| a | b |\n| --- | --- |\n| cd | e |\n"
    assert _assess(text, few_characters_below=100).few_characters_count == len("abcde")


def test_r4_table_without_a_separator_line_is_refused():
    text = "| strain | score |\n| s1 | 1 |\n"
    assert _assess(text).reason is FileReason.TABLE_CELLS_MISMATCH


def test_r4_row_with_a_different_number_of_cells_is_refused():
    text = TABLE + "| s3 | 3 | extra |\n"
    result = _assess(text)
    assert result.reason is FileReason.TABLE_CELLS_MISMATCH
    assert (result.measured_value, result.limit_value) == (3, 2)


def test_r4_an_escaped_pipe_inside_a_cell_is_not_a_cell_boundary():
    text = TABLE + "| a \\| b | 4 |\n"
    assert _assess(text).refused is False


def test_r4_an_escaped_backslash_before_a_pipe_is_a_cell_boundary():
    # Pinned to the shared splitter (check code version 2): two backslashes then a pipe end a cell.
    text = TABLE + "| a \\\\| b | 4 |\n"
    result = _assess(text)
    assert result.reason is FileReason.TABLE_CELLS_MISMATCH
    assert (result.measured_value, result.limit_value) == (3, 2)


def test_r5_a_row_over_the_token_limit_is_refused():
    wide = "| " + "w" * 60 + " | 1 |"
    text = TABLE + wide + "\n"
    result = _assess(text, row_token_limit=50)
    assert result.reason is FileReason.TABLE_ROW_TOO_WIDE
    assert result.measured_value == len(wide) and result.limit_value == 50
    assert _assess(text, row_token_limit=len(wide)).refused is False


def test_r6_a_separator_row_inside_the_data_is_refused():
    text = TABLE + "| --- | --- |\n| s4 | 4 |\n"
    assert _assess(text).reason is FileReason.TABLE_STRAY_SEPARATOR


@pytest.mark.parametrize("titles", [0, 2])
def test_r7_needs_exactly_one_top_level_title_when_the_profile_asks(titles):
    text = "".join(f"# Title {n}\n\n" for n in range(titles)) + "## Sheet\n\nsome readable text\n"
    result = _assess(text, TITLED, few_characters_below=0)
    assert result.reason is FileReason.TITLE_COUNT
    assert (result.measured_value, result.limit_value) == (titles, 1)
    assert _assess(text, PLAIN, few_characters_below=0).refused is False


def test_assessment_version_changes_with_each_threshold_encoding_and_title_rule():
    base = _limits().assessment_version(PLAIN)
    assert _limits(max_bytes=10_001).assessment_version(PLAIN) != base
    assert _limits(few_characters_below=21).assessment_version(PLAIN) != base
    assert _limits(row_token_limit=51).assessment_version(PLAIN) != base
    assert _limits(token_encoding="another-encoding").assessment_version(PLAIN) != base
    assert _limits().assessment_version(TITLED) != base


def test_the_summary_counts_results_and_notes_only():
    summary = summarize_assessments(
        [TABLE.encode(), b"\xff", "short".encode()], PLAIN, _limits(),
    )
    assert summary["files"] == 3
    assert summary["results"] == {"invalid_text": 1, "ok": 2}
    assert summary["few_characters_notes"] == 1
    assert summary["check_version"] == _limits().check_version


def test_a_code_that_is_not_a_check_reason_is_refused_before_it_can_be_stored():
    """Stored results are shared by every curator; a non-check code must never reach the table (review F1)."""

    from src.lib.document_sources.file_assessment import FileAssessment
    from src.lib.document_sources.file_reasons import FileReasonGroupError

    with pytest.raises(FileReasonGroupError):
        FileAssessment(refused=True, reason=FileReason.ALREADY_IN_PAPER)
    assert FileAssessment(refused=True, reason=FileReason.TITLE_COUNT).reason is FileReason.TITLE_COUNT


def test_per_worksheet_fully_rescues_multi_sheet_workbook_over_per_sheet_cap():
    sheet_a = "## Summary\n\n| gene | note |\n| --- | --- |\n| g1 | " + ("a" * 80) + " |\n\n"
    sheet_b = "## Details\n\n| gene | note |\n| --- | --- |\n| g2 | " + ("b" * 80) + " |\n"
    workbook = "# Workbook Title\n\n" + sheet_a + sheet_b
    raw = workbook.encode("utf-8")
    assert len(raw) > 220

    # Per-file fails R1 (> 220 bytes), per-worksheet passes because each sheet <= 220 bytes and total <= 1000.
    per_file = assess_converted_file(raw, TITLED, _limits(max_bytes=220, row_token_limit=200))
    assert per_file.refused is True and per_file.reason is FileReason.TOO_LARGE

    per_sheet = assess_converted_file(
        raw, WORKBOOK, _limits(max_bytes=220, spreadsheet_max_download_bytes=1000, row_token_limit=200),
    )
    assert per_sheet.refused is False
    assert per_sheet.sheet_summary == SheetAssessmentSummary(total_sheets=2, kept_sheets=2, omitted_sheets=())
    assert filter_workbook_markdown(workbook, per_sheet) == workbook


def test_per_worksheet_partly_rescues_workbook_and_filters_failing_sheets():
    good_sheet = "## Summary\n\n| strain | score |\n| --- | --- |\n| s1 | 10 |\n\n"
    wide_sheet = "## Raw_Counts\n\n| strain | score |\n| --- | --- |\n| " + ("w" * 80) + " | 2 |\n\n"
    oversized_sheet = "## Huge_Dump\n\n| strain | score |\n| --- | --- |\n| s3 | " + ("z" * 400) + " |\n\n"
    stray_sep_sheet = "## Broken_Table\n\n| strain | score |\n| --- | --- |\n| --- | --- |\n\n"
    bad_char_sheet = "## Bad\x07Sheet\n\n| strain | score |\n| --- | --- |\n| s5\x00 | 5 |\n\n"
    second_good = "## Legend\n\n| term | meaning |\n| --- | --- |\n| wt | wild type |\n"
    workbook = (
        "# Workbook Title\n\n"
        + good_sheet
        + wide_sheet
        + oversized_sheet
        + stray_sep_sheet
        + bad_char_sheet
        + second_good
    )

    result = assess_converted_file(
        workbook.encode("utf-8"),
        WORKBOOK,
        _limits(max_bytes=300, spreadsheet_max_download_bytes=5000, row_token_limit=60, few_characters_below=10),
    )
    assert result.refused is False
    assert result.few_characters_count is None
    assert result.sheet_summary is not None
    assert result.sheet_summary.total_sheets == 6
    assert result.sheet_summary.kept_sheets == 2
    omitted = result.sheet_summary.omitted_sheets
    assert [(s.index, s.name, s.reason) for s in omitted] == [
        (2, "Raw_Counts", FileReason.TABLE_ROW_TOO_WIDE),
        (3, "Huge_Dump", FileReason.TOO_LARGE),
        (4, "Broken_Table", FileReason.TABLE_STRAY_SEPARATOR),
        (5, "Bad Sheet", FileReason.INVALID_TEXT),
    ]

    filtered = filter_workbook_markdown(workbook, result)
    assert filtered == "# Workbook Title\n\n" + good_sheet + second_good
    # Filtered workbook must pass strict single-body assessment too.
    rechecked = assess_converted_file(
        filtered.encode("utf-8"),
        TITLED,
        _limits(max_bytes=1000, row_token_limit=60, few_characters_below=10),
    )
    assert rechecked.refused is False


def test_per_worksheet_enforces_single_title_rule_file_wide():
    workbook_two_titles = (
        "# Workbook Title\n\n"
        "## Summary\n\n| strain | score |\n| --- | --- |\n| s1 | 10 |\n\n"
        "## Rogue_Title\n\n# Second Top-Level Title\n\n| strain | score |\n| --- | --- |\n| s2 | 20 |\n"
    )
    refused = assess_converted_file(
        workbook_two_titles.encode("utf-8"),
        WORKBOOK,
        _limits(max_bytes=1000, spreadsheet_max_download_bytes=5000, row_token_limit=100),
    )
    assert refused.refused is True
    assert refused.reason is FileReason.TITLE_COUNT
    assert (refused.measured_value, refused.limit_value) == (2, 1)
    assert refused.sheet_summary is None


def test_per_worksheet_refuses_when_zero_sheets_pass_or_download_cap_exceeded():
    all_bad = (
        "# Workbook\n\n"
        "## Wide1\n\n| a | b |\n| --- | --- |\n| " + ("w" * 80) + " | 1 |\n\n"
        "## Sep2\n\n| a | b |\n| --- | --- |\n| --- | --- |\n"
    )
    refused = assess_converted_file(
        all_bad.encode("utf-8"),
        WORKBOOK,
        _limits(max_bytes=1000, spreadsheet_max_download_bytes=5000, row_token_limit=50),
    )
    assert refused.refused is True
    assert refused.reason is FileReason.TABLE_ROW_TOO_WIDE
    assert refused.sheet_summary is not None
    assert refused.sheet_summary.total_sheets == 2
    assert refused.sheet_summary.kept_sheets == 0
    assert len(refused.sheet_summary.omitted_sheets) == 2

    # Workbook exceeding spreadsheet_max_download_bytes is refused before splitting.
    over_download = assess_converted_file(
        all_bad.encode("utf-8"),
        WORKBOOK,
        _limits(max_bytes=1000, spreadsheet_max_download_bytes=50, row_token_limit=50),
    )
    assert over_download.refused is True
    assert over_download.reason is FileReason.TOO_LARGE
    assert over_download.limit_value == 50
    assert over_download.sheet_summary is None


def test_per_worksheet_zero_sheet_workbook_falls_back_to_single_body():
    tiny = "# Empty Workbook\n"
    result = assess_converted_file(
        tiny.encode("utf-8"),
        WORKBOOK,
        _limits(max_bytes=500, spreadsheet_max_download_bytes=2000, few_characters_below=200),
    )
    assert result.refused is False
    assert result.few_characters_count == 0
    assert result.sheet_summary is None

    # A 0-sheet file exceeding max_bytes (even if under download cap) is still refused.
    huge_no_sheets = ("# Title\n\n" + ("x" * 600)).encode("utf-8")
    refused = assess_converted_file(
        huge_no_sheets,
        WORKBOOK,
        _limits(max_bytes=500, spreadsheet_max_download_bytes=2000),
    )
    assert refused.refused is True
    assert refused.reason is FileReason.TOO_LARGE
    assert refused.limit_value == 500


def test_assessment_version_is_v4_and_varies_with_workbook_profile_and_download_cap():
    base = _limits().assessment_version(PLAIN)
    assert base.startswith("4-")
    assert _limits().assessment_version(WORKBOOK) != _limits().assessment_version(TITLED)
    assert _limits(spreadsheet_max_download_bytes=2_000_000).assessment_version(WORKBOOK) != (
        _limits(spreadsheet_max_download_bytes=5_000_000).assessment_version(WORKBOOK)
    )
    assert _limits(max_bytes=100, spreadsheet_max_download_bytes=500).download_cap_for(TITLED) == 100
    assert _limits(max_bytes=100, spreadsheet_max_download_bytes=500).download_cap_for(WORKBOOK) == 500


def test_sheet_summary_round_trip_and_validation():
    summary = SheetAssessmentSummary(
        total_sheets=4,
        kept_sheets=3,
        omitted_sheets=(
            OmittedSheet(
                index=2,
                name="Raw_Counts",
                reason=FileReason.TABLE_ROW_TOO_WIDE,
                measured_value=9200,
                limit_value=7691,
            ),
        ),
    )
    assert SheetAssessmentSummary.from_dict(summary.to_dict()) == summary
    with pytest.raises(ValueError):
        SheetAssessmentSummary(total_sheets=2, kept_sheets=2, omitted_sheets=summary.omitted_sheets)
