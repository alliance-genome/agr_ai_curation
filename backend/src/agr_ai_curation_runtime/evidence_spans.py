"""Deterministic source-text evidence spans for PDF chunks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
import hashlib
import json
import re
from typing import Any


EVIDENCE_SPANIZER_VERSION = "pdf_sentence_v1"
EVIDENCE_SPAN_HASH_ALGORITHM = "sha256"
EVIDENCE_SPAN_HASH_LENGTH = 8
EVIDENCE_SPAN_HASH_POLICY = (
    f"{EVIDENCE_SPAN_HASH_ALGORITHM}:{EVIDENCE_SPANIZER_VERSION}:"
    f"utf8:exact-source-text:{EVIDENCE_SPAN_HASH_LENGTH}"
)

_SENTENCE_SPAN_TYPE = "sentence"
_TABLE_ROW_SPAN_TYPE = "table_row"

_SPAN_ID_PATTERN = re.compile(
    r"^(?P<chunk_id>.+):s(?P<span_index>\d+):"
    r"c(?P<char_start>\d+)-c(?P<char_end>\d+):(?P<text_hash>[0-9a-f]{8})$"
)
_SENTENCE_TERMINATORS = frozenset(".!?")
_CLOSING_PUNCTUATION = frozenset("\"')]}”’")
_COMMON_ABBREVIATIONS = frozenset(
    {
        "al.",
        "approx.",
        "cf.",
        "dr.",
        "e.g.",
        "eq.",
        "etc.",
        "fig.",
        "i.e.",
        "inc.",
        "jr.",
        "mr.",
        "mrs.",
        "ms.",
        "no.",
        "prof.",
        "sr.",
        "supp.",
        "suppl.",
        "vs.",
    }
)
_TRAILING_BRACKET_CITATION_PATTERN = re.compile(
    r"(?:[ \t]*\[\s*\d+[A-Za-z]?(?:\s*[,;\-\u2010-\u2014]\s*\d+[A-Za-z]?)*\s*\])+(?=\s|$)"
)
_BRACKET_REFERENCE_PREFIX_PATTERN = re.compile(r"^\[\s*\d+[A-Za-z]?\s*\](?=\s)")
_TRAILING_SUPERSCRIPT_CITATION_PATTERN = re.compile(
    r"[1-9]\d*(?:\s*[,;\-\u2010-\u2014]\s*[1-9]\d*)*(?=\s|$)"
)
_BIBLIOGRAPHY_NUMBER_PATTERN = re.compile(r"(?:\d+(?:\.\d+)*|\d+[A-Za-z])")


class EvidenceSpanResolutionError(ValueError):
    """Raised when a span ID does not resolve against exact chunk text."""


@dataclass(frozen=True)
class EvidenceSpan:
    span_id: str
    span_index: int
    span_type: str
    text: str
    char_start: int
    char_end: int
    page_number: int | None = None
    section_title: str | None = None
    spanizer_version: str = EVIDENCE_SPANIZER_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ParsedEvidenceSpanId:
    chunk_id: str
    span_index: int
    char_start: int
    char_end: int
    text_hash: str


def _span_text_hash(text: str) -> str:
    digest = hashlib.sha256()
    digest.update(EVIDENCE_SPANIZER_VERSION.encode("utf-8"))
    digest.update(b"\0")
    digest.update(text.encode("utf-8"))
    return digest.hexdigest()[:EVIDENCE_SPAN_HASH_LENGTH]


def _format_span_id(
    *,
    chunk_id: str,
    span_index: int,
    char_start: int,
    char_end: int,
    text: str,
) -> str:
    text_hash = _span_text_hash(text)
    return f"{chunk_id}:s{span_index:04d}:c{char_start:04d}-c{char_end:04d}:{text_hash}"


def parse_evidence_span_id(span_id: str) -> ParsedEvidenceSpanId:
    if not isinstance(span_id, str):
        raise TypeError("span_id must be a string")

    match = _SPAN_ID_PATTERN.match(span_id)
    if not match:
        raise EvidenceSpanResolutionError("Invalid evidence span ID format")

    return ParsedEvidenceSpanId(
        chunk_id=match.group("chunk_id"),
        span_index=int(match.group("span_index")),
        char_start=int(match.group("char_start")),
        char_end=int(match.group("char_end")),
        text_hash=match.group("text_hash"),
    )


def chunk_table_segments(metadata: Any) -> list[dict[str, Any]]:
    """Table row segments a stored chunk's metadata records, in text order.

    Chunking writes ``table_segments`` (character ranges holding whole table
    rows) into chunk metadata. Chunks stored before that carry none and keep
    sentence spans. Metadata arrives as a mapping or as its stored JSON string.
    """

    if metadata is None:
        return []
    if isinstance(metadata, str):
        metadata = json.loads(metadata) if metadata.strip() else {}
    if not isinstance(metadata, Mapping):
        raise TypeError("Chunk metadata must be an object or JSON object string")
    segments = metadata.get("table_segments") or []
    if not isinstance(segments, list):
        raise TypeError("Chunk table_segments must be a list")
    return sorted((dict(segment) for segment in segments), key=lambda segment: segment["char_start"])


def _table_ranges(
    chunk_text: str, table_segments: Sequence[Mapping[str, Any]],
) -> list[tuple[int, int, int | None]]:
    """``(start, end, separator_start)`` per segment; the separator is the one chunking recorded."""
    ranges = sorted(
        (segment["char_start"], segment["char_end"], segment.get("separator_char_start"))
        for segment in table_segments
    )
    previous_end = 0
    for start, end, separator in ranges:
        if type(start) is not int or type(end) is not int or not previous_end <= start < end <= len(chunk_text):
            raise EvidenceSpanResolutionError("Chunk table segment does not fit the chunk text")
        if separator is not None and (
            type(separator) is not int or not start < separator < end or chunk_text[separator - 1] != "\n"
        ):
            raise EvidenceSpanResolutionError("Chunk table separator does not start a line of its segment")
        previous_end = end
    return ranges


def _span_type(char_start: int, char_end: int, table_ranges: Sequence[tuple[int, int, int | None]]) -> str:
    if any(start <= char_start and char_end <= end for start, end, _separator in table_ranges):
        return _TABLE_ROW_SPAN_TYPE
    return _SENTENCE_SPAN_TYPE


def build_evidence_spans(
    *,
    chunk_id: str,
    chunk_text: str,
    page_number: int | None = None,
    section_title: str | None = None,
    table_segments: Sequence[Mapping[str, Any]] = (),
) -> list[EvidenceSpan]:
    """Split source blocks into exact-text sentences, preserving chunk offsets.

    Blank lines delimit source blocks; single newlines can be PDF line wraps.
    Inside the chunk's table segments (structural metadata written at
    chunking, see ``chunk_table_segments``), each table row is one span of type
    ``table_row`` and only the separator line chunking recorded
    (``separator_char_start``) is no span. Text outside them
    is split exactly as before, so a chunk without table segments gets the same
    spans byte for byte. The span ID/hash contract remains unchanged: existing
    IDs resolve directly by their stored offsets/hash, independent of current
    segmentation choices.
    """

    table_ranges = _table_ranges(chunk_text, table_segments)
    spans: list[EvidenceSpan] = []
    for span_index, (char_start, char_end) in enumerate(_iter_span_offsets(chunk_text, table_ranges)):
        text = chunk_text[char_start:char_end]
        spans.append(
            EvidenceSpan(
                span_id=_format_span_id(
                    chunk_id=chunk_id,
                    span_index=span_index,
                    char_start=char_start,
                    char_end=char_end,
                    text=text,
                ),
                span_index=span_index,
                span_type=_span_type(char_start, char_end, table_ranges),
                text=text,
                char_start=char_start,
                char_end=char_end,
                page_number=page_number,
                section_title=section_title,
            )
        )
    return spans


def resolve_evidence_span_id(
    *,
    span_id: str,
    chunk_text: str,
    expected_chunk_id: str | None = None,
    page_number: int | None = None,
    section_title: str | None = None,
    table_segments: Sequence[Mapping[str, Any]] = (),
) -> EvidenceSpan:
    """Resolve a span ID by chunk ID, offsets, and exact source-text hash.

    ``table_segments`` is the same structural metadata ``build_evidence_spans``
    takes; a span inside one resolves as a ``table_row``.
    """

    parsed = parse_evidence_span_id(span_id)
    if expected_chunk_id is not None and parsed.chunk_id != expected_chunk_id:
        raise EvidenceSpanResolutionError("Evidence span chunk ID does not match chunk")

    if parsed.char_start < 0 or parsed.char_end <= parsed.char_start:
        raise EvidenceSpanResolutionError("Evidence span offsets are invalid")

    if parsed.char_end > len(chunk_text):
        raise EvidenceSpanResolutionError("Evidence span offsets exceed chunk text length")

    text = chunk_text[parsed.char_start:parsed.char_end]
    if _span_text_hash(text) != parsed.text_hash:
        raise EvidenceSpanResolutionError("Evidence span text hash does not match chunk text")

    return EvidenceSpan(
        span_id=span_id,
        span_index=parsed.span_index,
        span_type=_span_type(parsed.char_start, parsed.char_end, _table_ranges(chunk_text, table_segments)),
        text=text,
        char_start=parsed.char_start,
        char_end=parsed.char_end,
        page_number=page_number,
        section_title=section_title,
    )


def _iter_span_offsets(text: str, table_ranges: Sequence[tuple[int, int, int | None]]) -> list[tuple[int, int]]:
    offsets: list[tuple[int, int]] = []
    cursor = 0
    for start, end, separator in table_ranges:
        offsets.extend((cursor + lo, cursor + hi) for lo, hi in _iter_block_sentence_offsets(text[cursor:start]))
        offsets.extend(_iter_table_row_offsets(text, start, end, separator))
        cursor = end
    offsets.extend((cursor + lo, cursor + hi) for lo, hi in _iter_block_sentence_offsets(text[cursor:]))
    return offsets


def _iter_table_row_offsets(text: str, start: int, end: int, separator: int | None) -> list[tuple[int, int]]:
    """Every line of a segment is one row, except the separator line chunking recorded."""
    offsets: list[tuple[int, int]] = []
    line_start = start
    while line_start < end:
        line_end = text.find("\n", line_start, end)
        if line_end == -1:
            line_end = end
        if line_start != separator and text[line_start:line_end].strip():
            offsets.append((line_start, line_end))
        line_start = line_end + 1
    return offsets


def _iter_block_sentence_offsets(text: str) -> list[tuple[int, int]]:
    offsets: list[tuple[int, int]] = []
    block_start = 0
    # A source block can end without sentence punctuation (e.g. a heading).
    for boundary in re.finditer(r"\r?\n[ \t]*\r?\n", text):
        offsets.extend(
            (block_start + start, block_start + end)
            for start, end in _iter_sentence_offsets(text[block_start:boundary.start()])
        )
        block_start = boundary.end()
    offsets.extend(
        (block_start + start, block_start + end)
        for start, end in _iter_sentence_offsets(text[block_start:])
    )
    return offsets


def _iter_sentence_offsets(text: str) -> list[tuple[int, int]]:
    if not text:
        return []

    start = _next_non_whitespace(text, 0)
    if start >= len(text):
        return []

    spans: list[tuple[int, int]] = []
    cursor = start
    index = start
    while index < len(text):
        if text[index] not in _SENTENCE_TERMINATORS:
            index += 1
            continue

        end = index + 1
        while end < len(text) and text[end] in _CLOSING_PUNCTUATION:
            end += 1

        newline_index = text.rfind("\n", 0, index)
        physical_line_start = newline_index + 1 if newline_index >= 0 else 0
        starts_bracket_ref = bool(
            _BRACKET_REFERENCE_PREFIX_PATTERN.match(text[physical_line_start:index].lstrip())
        )

        # Keep trailing bracketed citations (attached or inline-spaced, e.g.
        # "previously.[23]", "previously. [23] [9b]", "before.[9b]") and
        # post-period numeric superscript citations ("previously.23",
        # "previously.1,2") on the sentence they cite, then split cleanly
        # before the next sentence. On a bracket-numbered reference line
        # ("[23] Liu et al. 2019. [24] Li et al. 2018."), do not pull a
        # space-separated next reference label back onto the prior entry.
        citation_match = (
            None
            if (starts_bracket_ref and end < len(text) and text[end] in " \t")
            else _TRAILING_BRACKET_CITATION_PATTERN.match(text, end)
        )
        if citation_match is not None:
            end = citation_match.end()
        elif (
            not _is_decimal_point(text, index)
            and not _is_abbreviation_period(text, index)
        ):
            superscript_citation_match = _TRAILING_SUPERSCRIPT_CITATION_PATTERN.match(text, end)
            if superscript_citation_match is not None:
                end = superscript_citation_match.end()

        next_start = _next_non_whitespace(text, end)
        if next_start >= len(text):
            break

        if _is_sentence_boundary(
            text,
            cursor=cursor,
            punctuation_index=index,
            end=end,
            next_start=next_start,
            starts_bracket_ref=starts_bracket_ref,
        ):
            if end > cursor:
                spans.append((cursor, end))
            cursor = next_start
            index = next_start
            continue

        index = end

    final_end = _previous_non_whitespace_end(text, len(text))
    if cursor < final_end:
        spans.append((cursor, final_end))
    return spans


def _next_non_whitespace(text: str, start: int) -> int:
    index = start
    while index < len(text) and text[index].isspace():
        index += 1
    return index


def _previous_non_whitespace_end(text: str, end: int) -> int:
    index = end
    while index > 0 and text[index - 1].isspace():
        index -= 1
    return index


def _is_sentence_boundary(
    text: str,
    *,
    cursor: int,
    punctuation_index: int,
    end: int,
    next_start: int,
    starts_bracket_ref: bool = False,
) -> bool:
    if next_start <= end:
        return False

    next_starts_bracket_ref = (
        ("\n" in text[end:next_start] or starts_bracket_ref)
        and bool(_BRACKET_REFERENCE_PREFIX_PATTERN.match(text[next_start:]))
    )
    if not next_starts_bracket_ref and not _looks_like_sentence_start(text[next_start]):
        return False

    if _is_decimal_point(text, punctuation_index):
        return False

    if _is_bibliography_or_list_number(text, cursor=cursor, punctuation_index=punctuation_index):
        return False

    if _is_abbreviation_period(text, punctuation_index):
        return False

    return True


def _looks_like_sentence_start(char: str) -> bool:
    return char.isupper() or char.isdigit() or char in "\"'({“‘"


def _is_bibliography_or_list_number(
    text: str,
    *,
    cursor: int,
    punctuation_index: int,
) -> bool:
    if text[punctuation_index] != ".":
        return False

    newline_index = text.rfind("\n", cursor, punctuation_index)
    line_start = newline_index + 1 if newline_index >= 0 else cursor
    prefix = text[line_start:punctuation_index].strip()
    return bool(prefix and _BIBLIOGRAPHY_NUMBER_PATTERN.fullmatch(prefix))


def _is_decimal_point(text: str, punctuation_index: int) -> bool:
    return (
        text[punctuation_index] == "."
        and punctuation_index > 0
        and punctuation_index + 1 < len(text)
        and text[punctuation_index - 1].isdigit()
        and text[punctuation_index + 1].isdigit()
    )


def _is_abbreviation_period(text: str, punctuation_index: int) -> bool:
    if text[punctuation_index] != ".":
        return False

    tail = text[max(0, punctuation_index - 16): punctuation_index + 1].lower()
    for abbreviation in _COMMON_ABBREVIATIONS:
        if tail.endswith(abbreviation):
            before_index = punctuation_index + 1 - len(abbreviation) - 1
            if before_index < 0 or not text[before_index].isalpha():
                return True

    prefix = text[:punctuation_index].rstrip()
    token_match = re.search(r"([A-Za-z]+)$", prefix)
    return bool(token_match and len(token_match.group(1)) == 1)


__all__ = [
    "EVIDENCE_SPAN_HASH_ALGORITHM",
    "EVIDENCE_SPAN_HASH_LENGTH",
    "EVIDENCE_SPAN_HASH_POLICY",
    "EVIDENCE_SPANIZER_VERSION",
    "EvidenceSpan",
    "EvidenceSpanResolutionError",
    "ParsedEvidenceSpanId",
    "build_evidence_spans",
    "chunk_table_segments",
    "parse_evidence_span_id",
    "resolve_evidence_span_id",
]
