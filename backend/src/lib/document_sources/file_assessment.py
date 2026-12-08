"""Structural checks on one provider file's converted text (KANBAN-1976 / KANBAN-2294).

Every check counts bytes, characters, cells, pipes, headings or tokens; none
reads words for meaning. A file is refused by the first failing check; the
few-characters result (R3) is a note only and never refuses a file. When a
file's profile enables per-worksheet checks, ``## `` worksheet sections are
checked individually so passing sheets are kept while failing sheets are
recorded as omitted (refusing the workbook only when zero sheets pass or a
workbook-level check fails). Results are codes and measured values: the words
curators read live in the screens.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from src.lib.document_sources.file_reasons import CHECK_REASONS, FileReason, reason_in_group

# Bump when a check's code changes; thresholds are added to the version separately.
# Version 4 adds per-worksheet structural checks and sheet summaries for spreadsheets.
_CHECK_CODE_VERSION = "4"

_ALLOWED_CONTROL_CHARACTERS = frozenset("\t\n\r")
# Storage field bound for sanitized worksheet names (Excel/OOXML caps sheet names at 31 chars).
_MAX_SHEET_NAME_CHARS = 200
_WHITESPACE_RUN_RE = re.compile(r"\s+")


def normalize_md5(value: str | None) -> str | None:
    """Normalize a provider MD5 hex string to trimmed lowercase, or ``None`` when blank."""

    if value is None:
        return None
    normalized = value.strip().lower()
    return normalized or None


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def sanitize_sheet_name(raw: str | None) -> str | None:
    """Return a clean single-line sheet name bounded in length, or ``None`` when blank."""

    if raw is None:
        return None
    cleaned = "".join(
        " "
        if (ch == "\ufffd" or (ord(ch) < 32) or ord(ch) == 127)
        else ch
        for ch in raw
    )
    normalized = _WHITESPACE_RUN_RE.sub(" ", cleaned).strip()
    if not normalized:
        return None
    return normalized[:_MAX_SHEET_NAME_CHARS]


@dataclass(frozen=True, slots=True)
class FileProfile:
    """What the provider says about a file; core never assumes a provider's conventions."""

    # The first top-level title is the file's title, so it must have exactly one (R7).
    single_title_required: bool
    # Converted text is split into ``## `` worksheet sections checked individually.
    per_worksheet_checks: bool = False


@dataclass(frozen=True, slots=True)
class FileCheckLimits:
    max_bytes: int
    few_characters_below: int
    row_token_limit: int
    count_tokens: Callable[[str], int]
    # Names the token counter, so a different encoding re-checks stored R5 results.
    token_encoding: str
    # Workbook-level raw download/input cap when ``profile.per_worksheet_checks`` is true.
    spreadsheet_max_download_bytes: int = 5_000_000

    def download_cap_for(self, profile: FileProfile) -> int:
        """Maximum raw converted-text bytes to download/read for ``profile``."""

        return self.spreadsheet_max_download_bytes if profile.per_worksheet_checks else self.max_bytes

    @property
    def check_version(self) -> str:
        """Code version plus every threshold and the token encoding, so a change re-checks stored results."""

        thresholds = (
            f"{self.max_bytes}:{self.few_characters_below}:{self.row_token_limit}:"
            f"{self.token_encoding}:{self.spreadsheet_max_download_bytes}"
        )
        digest = hashlib.sha256(thresholds.encode("utf-8")).hexdigest()[:16]
        return f"{_CHECK_CODE_VERSION}-{digest}"

    def assessment_version(self, profile: FileProfile) -> str:
        """Version of a stored assessment for this file profile."""

        return (
            f"{self.check_version}-t{int(profile.single_title_required)}"
            f"-w{int(profile.per_worksheet_checks)}"
        )


@dataclass(frozen=True, slots=True)
class OmittedSheet:
    """One worksheet excluded during per-worksheet structural checks."""

    index: int
    name: str | None
    reason: FileReason
    measured_value: int | None = None
    limit_value: int | None = None

    def __post_init__(self) -> None:
        if not _is_strict_int(self.index) or self.index < 1:
            raise ValueError("OmittedSheet.index must be a positive integer")
        reason_in_group(self.reason.value, CHECK_REASONS, group_name="check reasons")
        if self.measured_value is not None and not _is_strict_int(self.measured_value):
            raise ValueError("OmittedSheet.measured_value must be an integer or None")
        if self.limit_value is not None and not _is_strict_int(self.limit_value):
            raise ValueError("OmittedSheet.limit_value must be an integer or None")

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "name": self.name,
            "reason": self.reason.value,
            "measured_value": self.measured_value,
            "limit_value": self.limit_value,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> OmittedSheet:
        if not isinstance(payload, Mapping):
            raise ValueError("OmittedSheet payload must be a mapping")
        raw_index = payload.get("index")
        raw_name = payload.get("name")
        raw_reason = payload.get("reason")
        raw_measured = payload.get("measured_value")
        raw_limit = payload.get("limit_value")
        if raw_name is not None and not isinstance(raw_name, str):
            raise ValueError("OmittedSheet.name must be a string or None")
        if not isinstance(raw_reason, str):
            raise ValueError("OmittedSheet.reason must be a string")
        return cls(
            index=raw_index,  # validated in __post_init__
            name=sanitize_sheet_name(raw_name),
            reason=reason_in_group(raw_reason, CHECK_REASONS, group_name="check reasons"),
            measured_value=raw_measured,
            limit_value=raw_limit,
        )


@dataclass(frozen=True, slots=True)
class SheetAssessmentSummary:
    """Per-worksheet assessment summary for a workbook checked sheet by sheet."""

    total_sheets: int
    kept_sheets: int
    omitted_sheets: tuple[OmittedSheet, ...] = ()

    def __post_init__(self) -> None:
        if not _is_strict_int(self.total_sheets) or self.total_sheets < 1:
            raise ValueError("SheetAssessmentSummary.total_sheets must be >= 1")
        if not _is_strict_int(self.kept_sheets) or self.kept_sheets < 0 or self.kept_sheets > self.total_sheets:
            raise ValueError("SheetAssessmentSummary.kept_sheets out of range")
        if self.kept_sheets + len(self.omitted_sheets) != self.total_sheets:
            raise ValueError("SheetAssessmentSummary kept_sheets + omitted_sheets must equal total_sheets")
        seen_indices: set[int] = set()
        for item in self.omitted_sheets:
            if item.index > self.total_sheets:
                raise ValueError("OmittedSheet.index exceeds total_sheets")
            if item.index in seen_indices:
                raise ValueError("Duplicate OmittedSheet.index in SheetAssessmentSummary")
            seen_indices.add(item.index)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_sheets": self.total_sheets,
            "kept_sheets": self.kept_sheets,
            "omitted_sheets": [sheet.to_dict() for sheet in self.omitted_sheets],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> SheetAssessmentSummary:
        if not isinstance(payload, Mapping):
            raise ValueError("SheetAssessmentSummary payload must be a mapping")
        raw_omitted = payload.get("omitted_sheets")
        if not isinstance(raw_omitted, list):
            raise ValueError("SheetAssessmentSummary.omitted_sheets must be a list")
        return cls(
            total_sheets=payload.get("total_sheets"),  # validated in __post_init__
            kept_sheets=payload.get("kept_sheets"),
            omitted_sheets=tuple(OmittedSheet.from_dict(item) for item in raw_omitted),
        )


@dataclass(frozen=True, slots=True)
class WorkbookSheet:
    """One ``## `` worksheet slice from a converted spreadsheet Markdown file."""

    index: int
    name: str | None
    raw_text: str


@dataclass(frozen=True, slots=True)
class FileAssessment:
    refused: bool
    reason: FileReason | None = None
    measured_value: int | None = None
    limit_value: int | None = None
    # R3: set only when the readable text is below the note threshold.
    few_characters_count: int | None = None
    # Per-worksheet summary when ``profile.per_worksheet_checks`` ran on >= 1 worksheet.
    sheet_summary: SheetAssessmentSummary | None = None

    def __post_init__(self) -> None:
        # Stored results are shared by every curator listing the file, so a code that is
        # not a check reason must never reach the table (read is checked again, loudly).
        if self.reason is not None:
            reason_in_group(self.reason.value, CHECK_REASONS, group_name="check reasons")


def _refused(
    reason: FileReason,
    measured: int | None = None,
    limit: int | None = None,
    *,
    sheet_summary: SheetAssessmentSummary | None = None,
) -> FileAssessment:
    return FileAssessment(
        refused=True,
        reason=reason,
        measured_value=measured,
        limit_value=limit,
        sheet_summary=sheet_summary,
    )


def _is_h1_heading(stripped: str) -> bool:
    return stripped.startswith("# ") or stripped == "#"


def _is_h2_heading(stripped: str) -> bool:
    return stripped.startswith("## ") or stripped == "##"


def split_workbook_markdown(text: str) -> tuple[str, list[WorkbookSheet]]:
    """Split converted spreadsheet Markdown into preamble + ordered ``## `` worksheets."""

    preamble_lines: list[str] = []
    sheets: list[WorkbookSheet] = []
    current_name: str | None = None
    current_lines: list[str] | None = None

    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if _is_h2_heading(stripped):
            if current_lines is not None:
                sheets.append(WorkbookSheet(
                    index=len(sheets) + 1,
                    name=current_name,
                    raw_text="".join(current_lines),
                ))
            current_name = sanitize_sheet_name(stripped[2:])
            current_lines = [line]
        elif current_lines is not None:
            current_lines.append(line)
        else:
            preamble_lines.append(line)

    if current_lines is not None:
        sheets.append(WorkbookSheet(
            index=len(sheets) + 1,
            name=current_name,
            raw_text="".join(current_lines),
        ))
    return "".join(preamble_lines), sheets


def filter_workbook_markdown(text: str, assessment: FileAssessment) -> str:
    """Keep the preamble and passing worksheets, dropping any sheets recorded in ``assessment.sheet_summary``."""

    summary = assessment.sheet_summary
    if summary is None or not summary.omitted_sheets:
        return text
    preamble, sheets = split_workbook_markdown(text)
    if len(sheets) != summary.total_sheets:
        raise ValueError(
            f"Workbook sheet count mismatch while filtering: found {len(sheets)}, "
            f"expected {summary.total_sheets}"
        )
    omitted_indices = {sheet.index for sheet in summary.omitted_sheets}
    kept_parts = [sheet.raw_text for sheet in sheets if sheet.index not in omitted_indices]
    if not kept_parts:
        raise ValueError("Cannot filter workbook Markdown when zero worksheets passed")
    return preamble + "".join(kept_parts)


def _count_bad_characters(text: str) -> int:
    return sum(
        1
        for character in text
        if character == "\ufffd"
        or (ord(character) < 32 and character not in _ALLOWED_CONTROL_CHARACTERS)
        or ord(character) == 127
    )


def _check_body_text(
    text: str,
    limits: FileCheckLimits,
) -> tuple[FileReason | None, int | None, int | None, int, int]:
    """Run R2 and R4–R6 on decoded text; returns ``(reason, measured, limit, readable_chars, h1_count)``."""

    from src.lib.pipeline.table_chunking import is_table_separator_row, split_table_cells

    bad_characters = _count_bad_characters(text)
    if bad_characters:
        return FileReason.INVALID_TEXT, bad_characters, 0, 0, 0

    lines = text.splitlines()
    readable = 0
    titles = 0
    table: list[str] = []

    def check_table(rows: list[str]) -> tuple[FileReason, int | None, int | None] | None:
        if len(rows) < 2 or not is_table_separator_row(rows[1]):
            return FileReason.TABLE_CELLS_MISMATCH, None, None
        width = len(split_table_cells(rows[0]))
        for row in rows[2:]:
            if is_table_separator_row(row):
                return FileReason.TABLE_STRAY_SEPARATOR, None, None
            cells = len(split_table_cells(row))
            if cells != width:
                return FileReason.TABLE_CELLS_MISMATCH, cells, width
        for row in [rows[0], *rows[2:]]:
            tokens = limits.count_tokens(row)
            if tokens > limits.row_token_limit:
                return FileReason.TABLE_ROW_TOO_WIDE, tokens, limits.row_token_limit
        return None

    for line in [*lines, ""]:
        stripped = line.strip()
        if stripped.startswith("|"):
            table.append(stripped)
            continue
        if table:
            table_error = check_table(table)
            if table_error is not None:
                return table_error[0], table_error[1], table_error[2], readable, titles
            readable += sum(
                len("".join(cell.split()))
                for row in [table[0], *table[2:]]
                for cell in split_table_cells(row)
            )
            table = []
        if stripped.startswith("#"):
            if _is_h1_heading(stripped):
                titles += 1
            continue
        readable += len("".join(stripped.split()))

    return None, None, None, readable, titles


def _assess_single_body(
    content: bytes,
    profile: FileProfile,
    limits: FileCheckLimits,
    *,
    top_level_title_count: int | None = None,
) -> FileAssessment:
    if len(content) > limits.max_bytes:
        return _refused(FileReason.TOO_LARGE, len(content), limits.max_bytes)
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return _refused(FileReason.INVALID_TEXT)
    reason, measured, limit, readable, titles = _check_body_text(text, limits)
    if reason is not None:
        return _refused(reason, measured, limit)
    if top_level_title_count is not None:
        titles = top_level_title_count
    if profile.single_title_required and titles != 1:
        return _refused(FileReason.TITLE_COUNT, titles, 1)
    return FileAssessment(
        refused=False,
        few_characters_count=readable if readable < limits.few_characters_below else None,
    )


def _assess_per_worksheet(
    content: bytes,
    profile: FileProfile,
    limits: FileCheckLimits,
    *,
    top_level_title_count: int | None = None,
) -> FileAssessment:
    download_cap = limits.download_cap_for(profile)
    if len(content) > download_cap:
        return _refused(FileReason.TOO_LARGE, len(content), download_cap)
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return _refused(FileReason.INVALID_TEXT)

    preamble, sheets = split_workbook_markdown(text)
    if not sheets:
        # 0-sheet workbook (e.g. tiny title-only file): evaluate as a standard single-body file.
        return _assess_single_body(
            content, profile, limits, top_level_title_count=top_level_title_count,
        )

    preamble_bytes = len(preamble.encode("utf-8"))
    if preamble_bytes > limits.max_bytes:
        return _refused(FileReason.TOO_LARGE, preamble_bytes, limits.max_bytes)
    pre_reason, pre_measured, pre_limit, pre_readable, _pre_titles = _check_body_text(preamble, limits)
    if pre_reason is not None:
        return _refused(pre_reason, pre_measured, pre_limit)
    # R7 (single top-level title) stays file-wide across the original workbook.
    if profile.single_title_required:
        total_titles = (
            top_level_title_count
            if top_level_title_count is not None
            else sum(1 for line in text.splitlines() if _is_h1_heading(line.strip()))
        )
        if total_titles != 1:
            return _refused(FileReason.TITLE_COUNT, total_titles, 1)

    total_readable = pre_readable
    omitted: list[OmittedSheet] = []
    kept_count = 0

    for sheet in sheets:
        sheet_bytes = len(sheet.raw_text.encode("utf-8"))
        if sheet_bytes > limits.max_bytes:
            omitted.append(OmittedSheet(
                index=sheet.index,
                name=sheet.name,
                reason=FileReason.TOO_LARGE,
                measured_value=sheet_bytes,
                limit_value=limits.max_bytes,
            ))
            continue
        sheet_reason, sheet_measured, sheet_limit, sheet_readable, _sheet_titles = _check_body_text(
            sheet.raw_text, limits,
        )
        if sheet_reason is not None:
            omitted.append(OmittedSheet(
                index=sheet.index,
                name=sheet.name,
                reason=sheet_reason,
                measured_value=sheet_measured,
                limit_value=sheet_limit,
            ))
            continue
        kept_count += 1
        total_readable += sheet_readable

    summary = SheetAssessmentSummary(
        total_sheets=len(sheets),
        kept_sheets=kept_count,
        omitted_sheets=tuple(omitted),
    )
    if kept_count == 0:
        first = omitted[0]
        return _refused(
            first.reason,
            first.measured_value,
            first.limit_value,
            sheet_summary=summary,
        )
    return FileAssessment(
        refused=False,
        few_characters_count=total_readable if total_readable < limits.few_characters_below else None,
        sheet_summary=summary,
    )


def assess_converted_file(
    content: bytes,
    profile: FileProfile,
    limits: FileCheckLimits,
    *,
    top_level_title_count: int | None = None,
) -> FileAssessment:
    """Run R1–R7, checking worksheets individually when ``profile.per_worksheet_checks`` is true."""

    if profile.per_worksheet_checks:
        return _assess_per_worksheet(
            content, profile, limits, top_level_title_count=top_level_title_count,
        )
    return _assess_single_body(
        content, profile, limits, top_level_title_count=top_level_title_count,
    )


def summarize_assessments(contents, profile: FileProfile, limits: FileCheckLimits) -> dict:
    """Counts by result and reason over many files' bytes; no names, ids or text."""

    from collections import Counter

    results: Counter[str] = Counter()
    notes = 0
    for content in contents:
        assessment = assess_converted_file(content, profile, limits)
        results[assessment.reason.value if assessment.refused else "ok"] += 1
        notes += 1 if assessment.few_characters_count is not None else 0
    return {
        "files": sum(results.values()),
        "results": dict(sorted(results.items())),
        "few_characters_notes": notes,
        "check_version": limits.check_version,
    }
