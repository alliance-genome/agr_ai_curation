"""Pure-Python validation and Markdown conversion for manually uploaded supplements.

Supports ``.pdf`` (validated here, extracted via PDFX or an upstream provider),
``.xlsx``, ``.docx``, ``.csv``, ``.tsv``, ``.txt``, and ``.md`` using only the
Python standard library plus locked ``openpyxl`` and ``lxml``. Legacy ``.xls``
and ``.doc`` formats are refused explicitly with curator-facing guidance.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from lxml import etree

from src.lib.document_sources.file_assessment import OmittedSheet, sanitize_sheet_name
from src.lib.document_sources.file_reasons import FileReason
from src.lib.openai_agents.config import (
    get_document_file_max_converted_text_bytes,
    get_document_file_max_pdf_bytes,
    get_document_spreadsheet_max_download_bytes,
    get_document_supplement_max_table_columns,
    get_document_supplement_max_table_rows,
    get_document_supplement_upload_max_bytes,
    get_document_supplement_zip_max_entries,
    get_document_supplement_zip_max_ratio,
    get_document_supplement_zip_max_uncompressed_bytes,
    get_document_supplement_zip_ratio_min_uncompressed_bytes,
    get_pdf_upload_max_page_count,
)
from src.lib.pipeline.upload import pdf_page_count

ALLOWED_SUPPLEMENT_EXTENSIONS: tuple[str, ...] = (
    "pdf",
    "xlsx",
    "docx",
    "csv",
    "tsv",
    "txt",
    "md",
)
ALLOWED_SUPPLEMENT_EXTENSION_SET: frozenset[str] = frozenset(ALLOWED_SUPPLEMENT_EXTENSIONS)
LEGACY_UNSUPPORTED_EXTENSIONS: tuple[str, ...] = ("xls", "doc")
LEGACY_UNSUPPORTED_EXTENSION_SET: frozenset[str] = frozenset(LEGACY_UNSUPPORTED_EXTENSIONS)

LEGACY_FORMAT_ERROR_MESSAGE = (
    "Legacy .xls/.doc formats are not supported. "
    "Please convert to .xlsx, .docx, or .pdf and try again."
)

_CONTENT_TYPE_BY_EXTENSION: dict[str, str] = {
    "pdf": "application/pdf",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "csv": "text/csv",
    "tsv": "text/tab-separated-values",
    "txt": "text/plain",
    "md": "text/markdown",
}

_ZIP_READ_CHUNK_BYTES = 65_536
_ALLOWED_ZIP_COMPRESS_TYPES = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
_WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = f"{{{_WORD_NS}}}"
_HEADING_STYLE_RE = re.compile(r"^(?:heading|titre|überschrift)\s*(\d+)$", re.IGNORECASE)
_SPACE_RUN_RE = re.compile(r"[ \t]{2,}")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffd]")
_CELL_REF_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?(\d+)$")
_ARCHIVE_ERRORS = (
    zipfile.BadZipFile,
    zlib.error,
    NotImplementedError,
    EOFError,
    OSError,
    RuntimeError,
    ValueError,
)


class SupplementValidationError(ValueError):
    """Structured validation or conversion error for an uploaded supplement."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 422,
        measured_value: int | None = None,
        limit_value: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.measured_value = measured_value
        self.limit_value = limit_value


@dataclass(frozen=True, slots=True)
class ValidatedSupplementName:
    """Sanitized filename parts for an uploaded supplement."""

    filename: str
    stem: str
    extension: str
    content_type: str


@dataclass(frozen=True, slots=True)
class ValidatedUploadedPdf:
    """Validated metadata for an uploaded PDF supplement."""

    page_count: int
    sha256: str
    md5: str
    size: int


@dataclass(frozen=True, slots=True)
class ConvertedSupplementMarkdown:
    """Locally converted Markdown ready for R1-R7 assessment and chunking."""

    markdown: str
    markdown_bytes: bytes
    sha256: str
    single_title_required: bool
    per_worksheet_checks: bool = False
    total_sheets: int | None = None
    sheet_index_map: tuple[int, ...] = ()
    pre_omitted_sheets: tuple[OmittedSheet, ...] = ()


def validate_supplement_filename(raw_filename: str | None) -> ValidatedSupplementName:
    """Validate a single safe supplement filename and its extension."""
    filename = (raw_filename or "").strip()
    if (
        not filename
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in filename)
        or "/" in filename
        or "\\" in filename
        or filename in {".", ".."}
        or Path(filename).name != filename
        or len(filename) > 255
    ):
        raise SupplementValidationError(
            "invalid_filename",
            "Please provide a valid filename without path separators or control characters.",
            status_code=400,
        )

    suffix = Path(filename).suffix
    extension = suffix.lstrip(".").lower()
    stem = Path(filename).stem.strip()
    if extension in LEGACY_UNSUPPORTED_EXTENSION_SET:
        raise SupplementValidationError(
            "legacy_format_unsupported",
            LEGACY_FORMAT_ERROR_MESSAGE,
            status_code=422,
        )
    if extension not in ALLOWED_SUPPLEMENT_EXTENSION_SET:
        allowed_display = ", ".join(f".{ext}" for ext in ALLOWED_SUPPLEMENT_EXTENSIONS)
        raise SupplementValidationError(
            "unsupported_file_type",
            f"Unsupported file type. Allowed formats: {allowed_display}.",
            status_code=422,
        )
    if not stem:
        raise SupplementValidationError(
            "invalid_filename",
            "Filename must include a non-empty name before the file extension.",
            status_code=400,
        )
    return ValidatedSupplementName(
        filename=filename,
        stem=stem,
        extension=extension,
        content_type=_CONTENT_TYPE_BY_EXTENSION[extension],
    )


def max_upload_bytes_for_extension(extension: str) -> int:
    """Return the configured maximum raw upload size for ``extension``."""
    if extension.lower() == "pdf":
        return get_document_file_max_pdf_bytes()
    return get_document_supplement_upload_max_bytes()


def validate_uploaded_pdf_bytes(content: bytes) -> ValidatedUploadedPdf:
    """Validate uploaded PDF bytes structurally without saving them to disk."""
    size = len(content)
    if size == 0:
        raise SupplementValidationError(
            "empty_file",
            "Uploaded file is empty.",
            status_code=400,
        )
    max_bytes = get_document_file_max_pdf_bytes()
    if size > max_bytes:
        raise SupplementValidationError(
            "pdf_too_large",
            f"PDF exceeds the maximum allowed supplement size ({max_bytes} bytes).",
            status_code=422,
            measured_value=size,
            limit_value=max_bytes,
        )
    if not content.startswith(b"%PDF-"):
        raise SupplementValidationError(
            "pdf_invalid",
            "Uploaded file does not have a valid PDF header.",
            status_code=422,
        )
    try:
        pages = pdf_page_count(io.BytesIO(content))
    except Exception as exc:  # noqa: BLE001 - untrusted PDF bytes
        raise SupplementValidationError(
            "pdf_invalid",
            "Uploaded PDF could not be read or appears corrupted.",
            status_code=422,
        ) from exc
    if pages < 1:
        raise SupplementValidationError(
            "pdf_invalid",
            "Uploaded PDF must contain at least one page.",
            status_code=422,
        )
    max_pages = get_pdf_upload_max_page_count()
    if pages > max_pages:
        raise SupplementValidationError(
            "pdf_page_limit",
            f"Uploaded PDF has {pages} pages, exceeding the limit of {max_pages} pages.",
            status_code=422,
            measured_value=pages,
            limit_value=max_pages,
        )
    return ValidatedUploadedPdf(
        page_count=pages,
        sha256=hashlib.sha256(content).hexdigest(),
        md5=hashlib.md5(content).hexdigest(),
        size=size,
    )


def convert_supplement_to_markdown(
    content: bytes,
    *,
    filename: str,
    extension: str,
    stem: str,
) -> ConvertedSupplementMarkdown:
    """Convert non-PDF supplement bytes into clean Markdown for assessment and indexing."""
    if not content:
        raise SupplementValidationError(
            "empty_file",
            "Uploaded file is empty.",
            status_code=400,
        )
    max_raw_bytes = get_document_supplement_upload_max_bytes()
    if len(content) > max_raw_bytes:
        raise SupplementValidationError(
            "file_too_large",
            f"Uploaded file exceeds the maximum allowed size ({max_raw_bytes} bytes).",
            status_code=422,
            measured_value=len(content),
            limit_value=max_raw_bytes,
        )

    ext = extension.lower().lstrip(".")
    title = _clean_heading_text(stem) or _clean_heading_text(filename) or "Supplement"
    per_worksheet_checks = False
    total_sheets: int | None = None
    sheet_index_map: tuple[int, ...] = ()
    pre_omitted_sheets: tuple[OmittedSheet, ...] = ()
    if ext == "xlsx":
        markdown, total_sheets, sheet_index_map, pre_omitted_sheets = _convert_xlsx_to_markdown(
            content, title=title
        )
        single_title_required = True
        per_worksheet_checks = True
    elif ext == "docx":
        markdown = _convert_docx_to_markdown(content, title=title)
        single_title_required = True
    elif ext == "csv":
        markdown = _convert_delimited_to_markdown(content, title=title, delimiter=",")
        single_title_required = True
    elif ext == "tsv":
        markdown = _convert_delimited_to_markdown(content, title=title, delimiter="\t")
        single_title_required = True
    elif ext == "txt":
        markdown = _convert_text_to_markdown(content, title=title, is_markdown=False)
        single_title_required = False
    elif ext == "md":
        markdown = _convert_text_to_markdown(content, title=title, is_markdown=True)
        single_title_required = False
    else:
        raise SupplementValidationError(
            "unsupported_file_type",
            f"Unsupported non-PDF supplement format: .{ext}",
            status_code=422,
        )

    markdown_bytes = markdown.encode("utf-8")
    return ConvertedSupplementMarkdown(
        markdown=markdown,
        markdown_bytes=markdown_bytes,
        sha256=hashlib.sha256(markdown_bytes).hexdigest(),
        single_title_required=single_title_required,
        per_worksheet_checks=per_worksheet_checks,
        total_sheets=total_sheets,
        sheet_index_map=sheet_index_map,
        pre_omitted_sheets=pre_omitted_sheets,
    )


def _clean_heading_text(text: str) -> str:
    cleaned = _CONTROL_CHAR_RE.sub(" ", text.replace("\r", " ").replace("\n", " "))
    return _SPACE_RUN_RE.sub(" ", cleaned).strip()


def _escape_markdown_cell(value: Any) -> str:
    if value is None:
        return ""
    raw = str(value)
    raw = raw.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    raw = _CONTROL_CHAR_RE.sub("", raw)
    raw = raw.replace("\\", "\\\\").replace("|", "\\|")
    return _SPACE_RUN_RE.sub(" ", raw).strip()


def _format_markdown_table(rows: list[list[str]]) -> list[str]:
    """Render normalized rows as a GitHub-flavored Markdown table."""
    if not rows:
        return []
    width = max((len(row) for row in rows), default=0)
    if width == 0:
        return []
    padded = [row + [""] * (width - len(row)) for row in rows]
    header = padded[0]
    if not any(cell for cell in header):
        header = [f"Column {index + 1}" for index in range(width)]
        data_rows = padded[1:]
    else:
        data_rows = padded[1:]
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in range(width)) + " |",
    ]
    for row in data_rows:
        lines.append("| " + " | ".join(row) + " |")
    return lines


def _assert_safe_xml_bytes(member_bytes: bytes) -> etree._Element:
    """Parse XML strictly with entities/DTD disabled and reject any DOCTYPE or DTD.

    Uses ``lxml.etree.XMLParser`` directly so UTF-16/UTF-32 encodings and long
    leading comments/whitespace before ``<!DOCTYPE`` cannot bypass validation.
    """
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        huge_tree=False,
        recover=False,
    )
    try:
        root = etree.fromstring(member_bytes, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise SupplementValidationError(
            "invalid_office_file",
            "Uploaded Office XML content could not be parsed.",
            status_code=422,
        ) from exc
    tree = root.getroottree()
    docinfo = tree.docinfo
    if docinfo.doctype or docinfo.internalDTD is not None or docinfo.externalDTD is not None:
        raise SupplementValidationError(
            "unsafe_xml_detected",
            "Uploaded Office file contains disallowed XML entity or DOCTYPE declarations.",
            status_code=422,
        )
    return root


def _rels_target_paths(rels_member_name: str, rels_root: etree._Element) -> set[str]:
    """Resolve non-external relationship target paths inside the ZIP container."""
    from posixpath import dirname, normpath

    # In OOXML, _rels/foo.xml.rels sits next to foo.xml's parent folder.
    rels_dir = dirname(rels_member_name)
    base_dir = dirname(rels_dir) if rels_dir.endswith("_rels") else rels_dir
    targets: set[str] = set()
    for elem in rels_root.iter():
        if not isinstance(elem.tag, str) or not elem.tag.endswith("Relationship"):
            continue
        if (elem.get("TargetMode") or "").strip().lower() == "external":
            continue
        target = (elem.get("Target") or "").strip()
        if not target:
            continue
        if target.startswith("/"):
            normalized = normpath(target.lstrip("/"))
        elif base_dir:
            normalized = normpath(f"{base_dir}/{target}")
        else:
            normalized = normpath(target)
        if not normalized.startswith(".."):
            targets.add(normalized)
    return targets


def _content_types_xml_override_paths(content_types_root: etree._Element) -> set[str]:
    """Extract normalized ZIP paths for XML ``Override`` parts in ``[Content_Types].xml``."""
    from posixpath import normpath

    targets: set[str] = set()
    for elem in content_types_root.iter():
        if not isinstance(elem.tag, str) or not elem.tag.endswith("Override"):
            continue
        content_type = (elem.get("ContentType") or "").strip().lower()
        part_name = (elem.get("PartName") or "").strip()
        if not part_name:
            continue
        if "xml" not in content_type and not part_name.lower().endswith((".xml", ".rels")):
            continue
        normalized = normpath(part_name.lstrip("/"))
        if not normalized.startswith(".."):
            targets.add(normalized)
    return targets


def _looks_like_xml_bytes(member_bytes: bytes) -> bool:
    stripped = member_bytes.lstrip(b"\x00\xef\xbb\xbf\xff\xfe \t\r\n")
    return stripped.startswith(b"<")


def _check_zip_container_safety(
    content: bytes, *, required_member: str | None = None
) -> dict[str, tuple[bytes, etree._Element]]:
    """Validate ZIP container limits and return bounded, DTD-free XML members.

    Restricts compression methods to STORED/DEFLATED, reads every member with a
    strict cumulative decompressed byte cap so spoofed central-directory sizes
    cannot bypass zip-bomb protections, and parses all XML/rels members plus any
    XML parts referenced by ``.rels`` or ``[Content_Types].xml`` ``Override``
    entries with ``lxml`` DTD/entity resolution disabled.
    """
    max_entries = get_document_supplement_zip_max_entries()
    max_uncompressed = get_document_supplement_zip_max_uncompressed_bytes()
    max_ratio = get_document_supplement_zip_max_ratio()
    ratio_min_bytes = get_document_supplement_zip_ratio_min_uncompressed_bytes()
    compressed_size = max(1, len(content))

    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
    except _ARCHIVE_ERRORS as exc:
        raise SupplementValidationError(
            "invalid_office_file",
            "Uploaded Office file is not a valid archive.",
            status_code=422,
        ) from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            raise SupplementValidationError(
                "zip_bomb_detected",
                f"Uploaded archive contains {len(infos)} entries, exceeding the limit of {max_entries}.",
                status_code=422,
                measured_value=len(infos),
                limit_value=max_entries,
            )

        declared_uncompressed = sum(max(0, info.file_size) for info in infos)
        if declared_uncompressed > max_uncompressed:
            raise SupplementValidationError(
                "zip_bomb_detected",
                f"Uploaded archive expands past the uncompressed size limit ({max_uncompressed} bytes).",
                status_code=422,
                measured_value=declared_uncompressed,
                limit_value=max_uncompressed,
            )
        if (
            declared_uncompressed > ratio_min_bytes
            and (declared_uncompressed / compressed_size) > max_ratio
        ):
            raise SupplementValidationError(
                "zip_bomb_detected",
                "Uploaded archive compression ratio exceeds the safety limit.",
                status_code=422,
                measured_value=int(declared_uncompressed / compressed_size),
                limit_value=max_ratio,
            )

        names = {info.filename for info in infos}
        if required_member is not None and required_member not in names:
            raise SupplementValidationError(
                "invalid_office_file",
                f"Uploaded Office file is missing required content ({required_member}).",
                status_code=422,
            )

        xml_members: dict[str, tuple[bytes, etree._Element]] = {}
        non_xml_members: dict[str, bytes] = {}
        rels_targets: set[str] = set()
        content_types_xml_targets: set[str] = set()
        total_actual_bytes = 0
        for info in infos:
            if info.is_dir():
                continue
            if info.compress_type not in _ALLOWED_ZIP_COMPRESS_TYPES:
                raise SupplementValidationError(
                    "invalid_office_file",
                    "Uploaded Office file uses an unsupported ZIP compression method.",
                    status_code=422,
                )
            member_buf = bytearray()
            try:
                with zf.open(info, "r") as member_stream:
                    while True:
                        chunk = member_stream.read(_ZIP_READ_CHUNK_BYTES)
                        if not chunk:
                            break
                        total_actual_bytes += len(chunk)
                        if total_actual_bytes > max_uncompressed:
                            raise SupplementValidationError(
                                "zip_bomb_detected",
                                f"Uploaded archive expands past the uncompressed size limit ({max_uncompressed} bytes).",
                                status_code=422,
                                measured_value=total_actual_bytes,
                                limit_value=max_uncompressed,
                            )
                        if (
                            total_actual_bytes > ratio_min_bytes
                            and (total_actual_bytes / compressed_size) > max_ratio
                        ):
                            raise SupplementValidationError(
                                "zip_bomb_detected",
                                "Uploaded archive compression ratio exceeds the safety limit.",
                                status_code=422,
                                measured_value=int(total_actual_bytes / compressed_size),
                                limit_value=max_ratio,
                            )
                        member_buf.extend(chunk)
            except SupplementValidationError:
                raise
            except _ARCHIVE_ERRORS as exc:
                raise SupplementValidationError(
                    "invalid_office_file",
                    "Uploaded Office file could not be read or appears corrupted.",
                    status_code=422,
                ) from exc

            member_bytes = bytes(member_buf)
            lower_name = info.filename.lower()
            if lower_name.endswith((".xml", ".rels")):
                root = _assert_safe_xml_bytes(member_bytes)
                xml_members[info.filename] = (member_bytes, root)
                if lower_name.endswith(".rels"):
                    rels_targets.update(_rels_target_paths(info.filename, root))
                elif lower_name == "[content_types].xml":
                    content_types_xml_targets.update(_content_types_xml_override_paths(root))
            else:
                non_xml_members[info.filename] = member_bytes

        # Validate any XML part named in [Content_Types].xml Overrides unconditionally,
        # and any .rels target whose payload starts like XML.
        for target_name in content_types_xml_targets:
            if target_name in non_xml_members:
                root = _assert_safe_xml_bytes(non_xml_members[target_name])
                xml_members[target_name] = (non_xml_members[target_name], root)
        for target_name in rels_targets - content_types_xml_targets:
            if target_name in non_xml_members and _looks_like_xml_bytes(non_xml_members[target_name]):
                root = _assert_safe_xml_bytes(non_xml_members[target_name])
                xml_members[target_name] = (non_xml_members[target_name], root)

    return xml_members


def _col_letters_to_index(letters: str) -> int:
    index = 0
    for ch in letters.upper():
        index = index * 26 + (ord(ch) - ord("A") + 1)
    return index


def _validate_xlsx_dimension_ref(ref: str, *, max_rows: int, max_cols: int) -> None:
    """Validate an Excel ``<dimension ref="..."/>`` range against row/column caps."""
    parts = [part.strip() for part in ref.split(":") if part.strip()]
    if not parts or len(parts) > 2:
        return
    for endpoint in parts:
        match = _CELL_REF_RE.match(endpoint)
        if not match:
            continue
        col_idx = _col_letters_to_index(match.group(1))
        row_idx = int(match.group(2))
        if col_idx > max_cols:
            raise SupplementValidationError(
                "too_many_table_columns",
                f"Spreadsheet dimension exceeds the maximum supported column limit ({max_cols}).",
                status_code=422,
                measured_value=col_idx,
                limit_value=max_cols,
            )
        if row_idx > max_rows:
            raise SupplementValidationError(
                "too_many_table_rows",
                f"Spreadsheet dimension exceeds the maximum supported row limit ({max_rows}).",
                status_code=422,
                measured_value=row_idx,
                limit_value=max_rows,
            )


def _validate_xlsx_worksheet_bounds(
    xml_members: dict[str, tuple[bytes, etree._Element]],
    *,
    max_rows: int,
    max_cols: int,
) -> None:
    """Reject sparse Excel worksheets whose XML row/column coordinates exceed limits."""
    for _member_name, (_raw, root) in xml_members.items():
        tag = root.tag if isinstance(root.tag, str) else ""
        if not (tag == "worksheet" or tag.endswith("}worksheet")):
            continue
        dimension_el = next(
            (
                child
                for child in root
                if isinstance(child.tag, str)
                and (child.tag == "dimension" or child.tag.endswith("}dimension"))
            ),
            None,
        )
        if dimension_el is not None:
            dim_ref = (dimension_el.get("ref") or "").strip()
            if dim_ref:
                _validate_xlsx_dimension_ref(dim_ref, max_rows=max_rows, max_cols=max_cols)
        sheet_data = next(
            (
                child
                for child in root
                if isinstance(child.tag, str)
                and (child.tag == "sheetData" or child.tag.endswith("}sheetData"))
            ),
            None,
        )
        if sheet_data is None:
            continue
        row_count = 0
        for row_el in sheet_data:
            if not (isinstance(row_el.tag, str) and (row_el.tag == "row" or row_el.tag.endswith("}row"))):
                continue
            row_count += 1
            if row_count > max_rows:
                raise SupplementValidationError(
                    "too_many_table_rows",
                    f"Spreadsheet exceeds the maximum supported row limit ({max_rows}).",
                    status_code=422,
                    measured_value=row_count,
                    limit_value=max_rows,
                )
            row_num_raw = (row_el.get("r") or "").strip()
            if row_num_raw.isdigit() and int(row_num_raw) > max_rows:
                raise SupplementValidationError(
                    "too_many_table_rows",
                    f"Spreadsheet row coordinate exceeds the maximum supported row limit ({max_rows}).",
                    status_code=422,
                    measured_value=int(row_num_raw),
                    limit_value=max_rows,
                )
            cell_count = 0
            for cell_el in row_el:
                if not (isinstance(cell_el.tag, str) and (cell_el.tag == "c" or cell_el.tag.endswith("}c"))):
                    continue
                cell_count += 1
                if cell_count > max_cols:
                    raise SupplementValidationError(
                        "too_many_table_columns",
                        f"Spreadsheet exceeds the maximum supported column limit ({max_cols}).",
                        status_code=422,
                        measured_value=cell_count,
                        limit_value=max_cols,
                    )
                ref = (cell_el.get("r") or "").strip()
                if ref:
                    match = _CELL_REF_RE.match(ref)
                    if match:
                        col_idx = _col_letters_to_index(match.group(1))
                        cell_row_idx = int(match.group(2))
                        if col_idx > max_cols:
                            raise SupplementValidationError(
                                "too_many_table_columns",
                                f"Spreadsheet column coordinate exceeds the maximum supported column limit ({max_cols}).",
                                status_code=422,
                                measured_value=col_idx,
                                limit_value=max_cols,
                            )
                        if cell_row_idx > max_rows:
                            raise SupplementValidationError(
                                "too_many_table_rows",
                                f"Spreadsheet row coordinate exceeds the maximum supported row limit ({max_rows}).",
                                status_code=422,
                                measured_value=cell_row_idx,
                                limit_value=max_rows,
                            )


def _estimate_padded_table_bytes(row_count: int, max_width: int, cell_text_bytes: int) -> int:
    """Return exact lower-bound UTF-8 bytes of a padded Markdown table including separators."""
    if row_count <= 0 or max_width <= 0:
        return 0
    # Each row: "| " + cells joined by " | " + " |\n" => cell_bytes + 3*width + 2
    # Separator row: "| " + "---" joined by " | " + " |\n" => 6*width + 2
    return cell_text_bytes + row_count * (3 * max_width + 2) + (6 * max_width + 2)


def _check_output_byte_budget(current_bytes: int, max_bytes: int) -> None:
    if current_bytes > max_bytes:
        raise SupplementValidationError(
            "too_large",
            f"Converted text exceeds the maximum allowed file size ({max_bytes} bytes).",
            status_code=422,
            measured_value=current_bytes,
            limit_value=max_bytes,
        )


def _convert_xlsx_to_markdown(
    content: bytes, *, title: str
) -> tuple[str, int, tuple[int, ...], tuple[OmittedSheet, ...]]:
    import openpyxl

    xml_members = _check_zip_container_safety(content, required_member="[Content_Types].xml")
    max_rows = get_document_supplement_max_table_rows()
    max_cols = get_document_supplement_max_table_columns()
    max_sheet_bytes = get_document_file_max_converted_text_bytes()
    max_workbook_bytes = get_document_spreadsheet_max_download_bytes()
    _validate_xlsx_worksheet_bounds(xml_members, max_rows=max_rows, max_cols=max_cols)

    try:
        workbook = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - untrusted spreadsheet bytes
        raise SupplementValidationError(
            "invalid_office_file",
            "Uploaded Excel workbook could not be opened. Ensure it is a valid .xlsx file.",
            status_code=422,
        ) from exc

    sections: list[str] = [f"# {title}"]
    scanned_workbook_bytes = len(sections[0].encode("utf-8")) + 1
    _check_output_byte_budget(scanned_workbook_bytes, max_workbook_bytes)
    non_empty_sheet_count = 0
    kept_sheet_indices: list[int] = []
    pre_omitted: list[OmittedSheet] = []

    try:
        for sheet_name in workbook.sheetnames:
            worksheet = workbook[sheet_name]
            # Ignore understated/overstated <dimension> hints so populated cells are never
            # omitted and spoofed dimensions cannot force empty-grid padding.
            worksheet.reset_dimensions()
            sheet_rows: list[list[str]] = []
            max_used_col = 0
            sheet_cell_text_bytes = 0
            scanned_rows = 0
            current_sheet_index: int | None = None
            sheet_oversized = False
            clean_sheet_title = _clean_heading_text(sheet_name) or "Sheet"
            sheet_heading_bytes = len(f"## {clean_sheet_title}\n\n".encode("utf-8"))
            for raw_row in worksheet.iter_rows(values_only=True):
                scanned_rows += 1
                if scanned_rows > max_rows:
                    raise SupplementValidationError(
                        "too_many_table_rows",
                        f"Sheet '{sheet_name}' exceeds the maximum supported row limit ({max_rows}).",
                        status_code=422,
                        measured_value=scanned_rows,
                        limit_value=max_rows,
                    )
                if len(raw_row) > max_cols:
                    # Check whether columns beyond max_cols actually hold non-empty values.
                    if any(cell is not None and str(cell).strip() != "" for cell in raw_row[max_cols:]):
                        raise SupplementValidationError(
                            "too_many_table_columns",
                            f"Sheet '{sheet_name}' exceeds the maximum supported column limit ({max_cols}).",
                            status_code=422,
                            measured_value=len(raw_row),
                            limit_value=max_cols,
                        )
                    raw_row = raw_row[:max_cols]

                escaped = [_escape_markdown_cell(cell) for cell in raw_row]
                # Trim trailing empty cells per row.
                while escaped and not escaped[-1]:
                    escaped.pop()
                if not escaped:
                    continue
                if current_sheet_index is None:
                    non_empty_sheet_count += 1
                    current_sheet_index = non_empty_sheet_count
                if len(sheet_rows) >= max_rows:
                    raise SupplementValidationError(
                        "too_many_table_rows",
                        f"Sheet '{sheet_name}' exceeds the maximum supported row limit ({max_rows}).",
                        status_code=422,
                        measured_value=len(sheet_rows) + 1,
                        limit_value=max_rows,
                    )
                sheet_cell_text_bytes += sum(len(cell.encode("utf-8")) for cell in escaped)
                max_used_col = max(max_used_col, len(escaped))
                sheet_rows.append(escaped)
                projected_sheet_bytes = sheet_heading_bytes + _estimate_padded_table_bytes(
                    len(sheet_rows), max_used_col, sheet_cell_text_bytes
                )
                # Count ALL scanned sheets (kept or omitted) against the workbook download cap
                # to match provider download bounds and prevent multi-sheet amplification DoS.
                _check_output_byte_budget(
                    scanned_workbook_bytes + 2 + projected_sheet_bytes,
                    max_workbook_bytes,
                )
                if projected_sheet_bytes > max_sheet_bytes:
                    scanned_workbook_bytes += 2 + projected_sheet_bytes
                    pre_omitted.append(OmittedSheet(
                        index=current_sheet_index,
                        name=sanitize_sheet_name(clean_sheet_title),
                        reason=FileReason.TOO_LARGE,
                        measured_value=projected_sheet_bytes,
                        limit_value=max_sheet_bytes,
                    ))
                    sheet_oversized = True
                    break

            if sheet_oversized or not sheet_rows or max_used_col == 0 or current_sheet_index is None:
                continue

            normalized_rows = [row + [""] * (max_used_col - len(row)) for row in sheet_rows]
            table_lines = _format_markdown_table(normalized_rows)
            section_text = f"## {clean_sheet_title}\n\n" + "\n".join(table_lines)
            section_bytes = len((section_text + "\n").encode("utf-8"))
            scanned_workbook_bytes += 2 + len(section_text.encode("utf-8"))
            _check_output_byte_budget(scanned_workbook_bytes, max_workbook_bytes)
            if section_bytes > max_sheet_bytes:
                pre_omitted.append(OmittedSheet(
                    index=current_sheet_index,
                    name=sanitize_sheet_name(clean_sheet_title),
                    reason=FileReason.TOO_LARGE,
                    measured_value=section_bytes,
                    limit_value=max_sheet_bytes,
                ))
                continue
            kept_sheet_indices.append(current_sheet_index)
            sections.append(section_text)
    except SupplementValidationError:
        raise
    except (IndexError, KeyError, TypeError, OverflowError, *_ARCHIVE_ERRORS) as exc:
        raise SupplementValidationError(
            "invalid_office_file",
            "Uploaded Excel workbook could not be read or appears corrupted.",
            status_code=422,
        ) from exc
    finally:
        workbook.close()

    if non_empty_sheet_count == 0:
        raise SupplementValidationError(
            "empty_content",
            "The spreadsheet contains no readable text or table data.",
            status_code=422,
        )
    if not kept_sheet_indices:
        first_omitted = pre_omitted[0]
        raise SupplementValidationError(
            "too_large",
            f"Converted text exceeds the maximum allowed file size ({max_sheet_bytes} bytes).",
            status_code=422,
            measured_value=first_omitted.measured_value,
            limit_value=max_sheet_bytes,
        )
    return (
        "\n\n".join(sections) + "\n",
        non_empty_sheet_count,
        tuple(kept_sheet_indices),
        tuple(pre_omitted),
    )


def _extract_docx_paragraph_text(paragraph_el: etree._Element) -> str:
    parts: list[str] = []
    for node in paragraph_el.iter():
        tag = node.tag
        if tag == f"{_W}t" and node.text:
            parts.append(node.text)
        elif tag == f"{_W}tab":
            parts.append(" ")
        elif tag in (f"{_W}br", f"{_W}cr"):
            parts.append(" ")
    raw = "".join(parts)
    raw = _CONTROL_CHAR_RE.sub("", raw)
    return _SPACE_RUN_RE.sub(" ", raw).strip()


def _docx_heading_level(paragraph_el: etree._Element) -> int | None:
    ppr = paragraph_el.find(f"{_W}pPr")
    if ppr is None:
        return None
    pstyle = ppr.find(f"{_W}pStyle")
    if pstyle is None:
        return None
    val = (pstyle.get(f"{_W}val") or "").strip()
    if not val:
        return None
    if val.lower() == "title":
        return 2
    match = _HEADING_STYLE_RE.match(val)
    if match:
        level = int(match.group(1))
        # Offset by +1 so document H1 remains the single top-level title.
        return min(6, max(2, level + 1))
    return None


def _docx_is_list_item(paragraph_el: etree._Element) -> bool:
    ppr = paragraph_el.find(f"{_W}pPr")
    if ppr is None:
        return False
    return ppr.find(f"{_W}numPr") is not None


def _convert_docx_table(
    table_el: etree._Element,
    *,
    max_rows: int,
    max_cols: int,
    remaining_bytes: int,
    max_output_bytes: int,
) -> list[str]:
    rows: list[list[str]] = []
    max_width = 0
    cell_text_bytes = 0
    for tr in table_el.findall(f"{_W}tr"):
        cells: list[str] = []
        for tc in tr.findall(f"{_W}tc"):
            para_texts = [
                text
                for p in tc.findall(f"{_W}p")
                if (text := _extract_docx_paragraph_text(p))
            ]
            cells.append(_escape_markdown_cell(" ".join(para_texts)))
        if len(cells) > max_cols:
            raise SupplementValidationError(
                "too_many_table_columns",
                f"A table in the Word document exceeds the maximum column limit ({max_cols}).",
                status_code=422,
                measured_value=len(cells),
                limit_value=max_cols,
            )
        if not any(cells):
            continue
        if len(rows) >= max_rows:
            raise SupplementValidationError(
                "too_many_table_rows",
                f"A table in the Word document exceeds the maximum row limit ({max_rows}).",
                status_code=422,
                measured_value=len(rows) + 1,
                limit_value=max_rows,
            )
        cell_text_bytes += sum(len(cell.encode("utf-8")) for cell in cells)
        max_width = max(max_width, len(cells))
        rows.append(cells)
        projected_bytes = _estimate_padded_table_bytes(len(rows), max_width, cell_text_bytes)
        if projected_bytes > remaining_bytes:
            _check_output_byte_budget(
                max_output_bytes - remaining_bytes + projected_bytes,
                max_output_bytes,
            )

    if not rows or max_width == 0:
        return []
    normalized = [row + [""] * (max_width - len(row)) for row in rows]
    return _format_markdown_table(normalized)


def _convert_docx_to_markdown(content: bytes, *, title: str) -> str:
    xml_members = _check_zip_container_safety(content, required_member="word/document.xml")
    document_entry = xml_members.get("word/document.xml")
    if document_entry is None:
        raise SupplementValidationError(
            "invalid_office_file",
            "Uploaded Word document is missing word/document.xml.",
            status_code=422,
        )
    _document_xml, root = document_entry

    body = root.find(f"{_W}body")
    if body is None:
        raise SupplementValidationError(
            "invalid_office_file",
            "Uploaded Word document has no readable body.",
            status_code=422,
        )

    max_rows = get_document_supplement_max_table_rows()
    max_cols = get_document_supplement_max_table_columns()
    max_output_bytes = get_document_file_max_converted_text_bytes()

    blocks: list[str] = [f"# {title}"]
    output_bytes = len(blocks[0].encode("utf-8"))
    found_content = False

    for child in body:
        if child.tag == f"{_W}p":
            text = _extract_docx_paragraph_text(child)
            if not text:
                continue
            found_content = True
            heading_level = _docx_heading_level(child)
            if heading_level is not None:
                block = f"{'#' * heading_level} {text}"
            elif _docx_is_list_item(child):
                block = f"- {text}"
            else:
                block = text
            output_bytes += 2 + len(block.encode("utf-8"))
            _check_output_byte_budget(output_bytes, max_output_bytes)
            blocks.append(block)
        elif child.tag == f"{_W}tbl":
            table_lines = _convert_docx_table(
                child,
                max_rows=max_rows,
                max_cols=max_cols,
                remaining_bytes=max(0, max_output_bytes - output_bytes),
                max_output_bytes=max_output_bytes,
            )
            if not table_lines:
                continue
            found_content = True
            block = "\n".join(table_lines)
            output_bytes += 2 + len(block.encode("utf-8"))
            _check_output_byte_budget(output_bytes, max_output_bytes)
            blocks.append(block)

    if not found_content:
        raise SupplementValidationError(
            "empty_content",
            "The Word document contains no readable text or tables.",
            status_code=422,
        )
    return "\n\n".join(blocks) + "\n"


def _decode_utf8_text(content: bytes) -> str:
    if b"\x00" in content:
        raise SupplementValidationError(
            "invalid_text",
            "Uploaded text file contains binary NUL bytes and cannot be indexed as text.",
            status_code=422,
        )
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SupplementValidationError(
            "invalid_text",
            "Uploaded file is not valid UTF-8 text.",
            status_code=422,
        ) from exc


def _convert_delimited_to_markdown(content: bytes, *, title: str, delimiter: str) -> str:
    text = _decode_utf8_text(content)
    max_rows = get_document_supplement_max_table_rows()
    max_cols = get_document_supplement_max_table_columns()
    max_output_bytes = get_document_file_max_converted_text_bytes()

    rows: list[list[str]] = []
    max_width = 0
    prefix_bytes = len(f"# {title}\n\n".encode("utf-8"))
    cell_text_bytes = 0
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    try:
        for raw_row in reader:
            if len(raw_row) > max_cols:
                if any(cell.strip() for cell in raw_row[max_cols:]):
                    raise SupplementValidationError(
                        "too_many_table_columns",
                        f"Table exceeds the maximum supported column limit ({max_cols}).",
                        status_code=422,
                        measured_value=len(raw_row),
                        limit_value=max_cols,
                    )
                raw_row = raw_row[:max_cols]
            escaped = [_escape_markdown_cell(cell) for cell in raw_row]
            while escaped and not escaped[-1]:
                escaped.pop()
            if not escaped:
                continue
            if len(rows) >= max_rows:
                raise SupplementValidationError(
                    "too_many_table_rows",
                    f"Table exceeds the maximum supported row limit ({max_rows}).",
                    status_code=422,
                    measured_value=len(rows) + 1,
                    limit_value=max_rows,
                )
            cell_text_bytes += sum(len(cell.encode("utf-8")) for cell in escaped)
            max_width = max(max_width, len(escaped))
            rows.append(escaped)
            projected_bytes = prefix_bytes + _estimate_padded_table_bytes(
                len(rows), max_width, cell_text_bytes
            )
            _check_output_byte_budget(projected_bytes, max_output_bytes)
    except csv.Error as exc:
        raise SupplementValidationError(
            "invalid_text",
            "Uploaded delimited file could not be parsed as CSV/TSV.",
            status_code=422,
        ) from exc

    if not rows or max_width == 0:
        raise SupplementValidationError(
            "empty_content",
            "The uploaded CSV/TSV file contains no readable rows.",
            status_code=422,
        )

    normalized = [row + [""] * (max_width - len(row)) for row in rows]
    table_lines = _format_markdown_table(normalized)
    markdown = f"# {title}\n\n" + "\n".join(table_lines) + "\n"
    _check_output_byte_budget(len(markdown.encode("utf-8")), max_output_bytes)
    return markdown


def _convert_text_to_markdown(content: bytes, *, title: str, is_markdown: bool) -> str:
    text = _decode_utf8_text(content)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        raise SupplementValidationError(
            "empty_content",
            "The uploaded text file is empty.",
            status_code=422,
        )
    max_output_bytes = get_document_file_max_converted_text_bytes()
    if is_markdown:
        markdown = normalized + "\n"
    else:
        markdown = f"# {title}\n\n{normalized}\n"
    _check_output_byte_budget(len(markdown.encode("utf-8")), max_output_bytes)
    return markdown


def iter_allowed_extensions_with_dot() -> list[str]:
    """Return allowed extensions prefixed with a dot for UI file pickers."""
    return [f".{ext}" for ext in ALLOWED_SUPPLEMENT_EXTENSIONS]


def iter_legacy_extensions_with_dot() -> list[str]:
    """Return explicitly rejected legacy extensions prefixed with a dot."""
    return [f".{ext}" for ext in LEGACY_UNSUPPORTED_EXTENSIONS]


def strip_element_page_numbers(elements: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Ensure every pipeline element for a page-less supplement has ``page_number = None``."""
    cleaned: list[dict[str, Any]] = []
    for element in elements:
        copy_el = dict(element)
        metadata = dict(copy_el.get("metadata") or {})
        metadata["page_number"] = None
        copy_el["metadata"] = metadata
        cleaned.append(copy_el)
    return cleaned


__all__ = [
    "ALLOWED_SUPPLEMENT_EXTENSIONS",
    "ALLOWED_SUPPLEMENT_EXTENSION_SET",
    "ConvertedSupplementMarkdown",
    "LEGACY_FORMAT_ERROR_MESSAGE",
    "LEGACY_UNSUPPORTED_EXTENSIONS",
    "LEGACY_UNSUPPORTED_EXTENSION_SET",
    "SupplementValidationError",
    "ValidatedSupplementName",
    "ValidatedUploadedPdf",
    "convert_supplement_to_markdown",
    "iter_allowed_extensions_with_dot",
    "iter_legacy_extensions_with_dot",
    "max_upload_bytes_for_extension",
    "strip_element_page_numbers",
    "validate_supplement_filename",
    "validate_uploaded_pdf_bytes",
]
