"""Unit tests for pure-Python supplement validation and Markdown converters."""

from __future__ import annotations

import io
import zipfile

import openpyxl
import pytest
from pypdf import PdfWriter

from src.lib.document_files.supplement_converter import (
    LEGACY_FORMAT_ERROR_MESSAGE,
    SupplementValidationError,
    convert_supplement_to_markdown,
    validate_supplement_filename,
    validate_uploaded_pdf_bytes,
)
from src.lib.document_sources.file_assessment import (
    FileCheckLimits,
    FileProfile,
    assess_converted_file,
)
from src.lib.document_sources.file_reasons import FileReason


def _sample_limits() -> FileCheckLimits:
    return FileCheckLimits(
        max_bytes=1_000_000,
        few_characters_below=10,
        row_token_limit=8000,
        count_tokens=lambda text: len(text.split()),
        token_encoding="test",
    )


def _build_pdf_bytes(page_count: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(page_count):
        writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _build_xlsx_bytes(sheets: dict[str, list[list[object]]]) -> bytes:
    wb = openpyxl.Workbook()
    first = True
    for name, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet(title=name)
        if first:
            ws.title = name
            first = False
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def _build_docx_bytes(document_xml: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", document_xml)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("filename", "expected_stem", "expected_ext"),
    [
        ("Table_S1.xlsx", "Table_S1", "xlsx"),
        ("Table_S2.XLSX", "Table_S2", "xlsx"),
        ("Methods.docx", "Methods", "docx"),
        ("Dataset.csv", "Dataset", "csv"),
        ("Dataset.tsv", "Dataset", "tsv"),
        ("Notes.txt", "Notes", "txt"),
        ("Readme.md", "Readme", "md"),
        ("Figure_S1.PDF", "Figure_S1", "pdf"),
    ],
)
def test_validate_supplement_filename_accepts_allowed_formats(
    filename: str, expected_stem: str, expected_ext: str
) -> None:
    validated = validate_supplement_filename(filename)
    assert validated.filename == filename
    assert validated.stem == expected_stem
    assert validated.extension == expected_ext


@pytest.mark.parametrize("legacy_name", ["Table_S1.xls", "TABLE.XLS", "Methods.doc", "NOTES.DOC"])
def test_validate_supplement_filename_refuses_legacy_office_formats(legacy_name: str) -> None:
    with pytest.raises(SupplementValidationError) as exc_info:
        validate_supplement_filename(legacy_name)
    assert exc_info.value.code == "legacy_format_unsupported"
    assert exc_info.value.status_code == 422
    assert exc_info.value.message == LEGACY_FORMAT_ERROR_MESSAGE


@pytest.mark.parametrize(
    ("bad_name", "expected_code"),
    [
        ("", "invalid_filename"),
        ("../escape.pdf", "invalid_filename"),
        ("sub/table.xlsx", "invalid_filename"),
        ("sub\\table.xlsx", "invalid_filename"),
        ("bad\x00name.pdf", "invalid_filename"),
        ("bad\x07name.pdf", "invalid_filename"),
        ("bad\nname.xlsx", "invalid_filename"),
        ("bad\x7fname.docx", "invalid_filename"),
        (".xlsx", "unsupported_file_type"),
        ("archive.zip", "unsupported_file_type"),
        ("slides.pptx", "unsupported_file_type"),
        ("image.png", "unsupported_file_type"),
        ("noextension", "unsupported_file_type"),
    ],
)
def test_validate_supplement_filename_rejects_invalid_and_unsupported(
    bad_name: str, expected_code: str
) -> None:
    with pytest.raises(SupplementValidationError) as exc_info:
        validate_supplement_filename(bad_name)
    assert exc_info.value.code == expected_code


def test_convert_xlsx_multi_sheet_escapes_pipes_and_passes_r1_r7() -> None:
    raw = _build_xlsx_bytes(
        {
            "Strains": [
                ["Strain", "Allele | Notes", "Path\\Info"],
                ["S001", "a|b", "dir\\sub"],
                [None, None, None],
                ["S002", "line1\nline2", "ok"],
            ],
            "EmptySheet": [],
            "Counts": [
                ["Sample", "Count"],
                ["C1", 42],
            ],
        }
    )

    converted = convert_supplement_to_markdown(
        raw, filename="Table_S1.xlsx", extension="xlsx", stem="Table_S1"
    )
    assert converted.single_title_required is True
    assert converted.markdown.startswith("# Table_S1\n\n## Strains\n\n")
    assert "| Strain | Allele \\| Notes | Path\\\\Info |" in converted.markdown
    assert "| S001 | a\\|b | dir\\\\sub |" in converted.markdown
    assert "| S002 | line1 line2 | ok |" in converted.markdown
    assert "## Counts" in converted.markdown
    assert "EmptySheet" not in converted.markdown

    assessment = assess_converted_file(
        converted.markdown_bytes,
        FileProfile(single_title_required=converted.single_title_required),
        _sample_limits(),
    )
    assert not assessment.refused


def test_convert_xlsx_rejects_zip_bomb_and_xxe(monkeypatch) -> None:
    # Build a highly compressible archive that exceeds uncompressed byte budget.
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_ZIP_MAX_UNCOMPRESSED_BYTES", "1024")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/sheet1.xml", "A" * 4096)

    with pytest.raises(SupplementValidationError) as exc_info:
        convert_supplement_to_markdown(
            buf.getvalue(), filename="bomb.xlsx", extension="xlsx", stem="bomb"
        )
    assert exc_info.value.code == "zip_bomb_detected"

    # Now test XXE/DOCTYPE rejection.
    monkeypatch.delenv("DOCUMENT_SUPPLEMENT_ZIP_MAX_UNCOMPRESSED_BYTES", raising=False)
    xxe_buf = io.BytesIO()
    with zipfile.ZipFile(xxe_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><Types/>',
        )
    with pytest.raises(SupplementValidationError) as xxe_exc:
        convert_supplement_to_markdown(
            xxe_buf.getvalue(), filename="xxe.xlsx", extension="xlsx", stem="xxe"
        )
    assert xxe_exc.value.code == "unsafe_xml_detected"


def test_convert_xlsx_enforces_row_and_column_limits(monkeypatch) -> None:
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_MAX_TABLE_ROWS", "2")
    raw = _build_xlsx_bytes({"Sheet1": [["A", "B"], [1, 2], [3, 4]]})
    with pytest.raises(SupplementValidationError) as exc_info:
        convert_supplement_to_markdown(raw, filename="rows.xlsx", extension="xlsx", stem="rows")
    assert exc_info.value.code == "too_many_table_rows"

    monkeypatch.delenv("DOCUMENT_SUPPLEMENT_MAX_TABLE_ROWS", raising=False)
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_MAX_TABLE_COLUMNS", "2")
    wide = _build_xlsx_bytes({"Sheet1": [["A", "B", "C"]]})
    with pytest.raises(SupplementValidationError) as col_exc:
        convert_supplement_to_markdown(wide, filename="cols.xlsx", extension="xlsx", stem="cols")
    assert col_exc.value.code == "too_many_table_columns"


def test_convert_docx_extracts_headings_paragraphs_lists_and_tables() -> None:
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        "<w:p><w:pPr><w:pStyle w:val=\"Heading1\"/></w:pPr><w:r><w:t>Experimental Setup</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Cells were grown at 25C.</w:t></w:r></w:p>"
        "<w:p><w:pPr><w:numPr><w:ilvl w:val=\"0\"/></w:numPr></w:pPr><w:r><w:t>Replicate one</w:t></w:r></w:p>"
        "<w:tbl>"
        "<w:tr><w:tc><w:p><w:r><w:t>Condition</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>Value | Unit</w:t></w:r></w:p></w:tc></w:tr>"
        "<w:tr><w:tc><w:p><w:r><w:t>Control</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>10 uM</w:t></w:r></w:p></w:tc></w:tr>"
        "</w:tbl>"
        "</w:body>"
        "</w:document>"
    )
    converted = convert_supplement_to_markdown(
        _build_docx_bytes(xml), filename="Methods_S1.docx", extension="docx", stem="Methods_S1"
    )
    assert converted.single_title_required is True
    assert "# Methods_S1" in converted.markdown
    assert "## Experimental Setup" in converted.markdown
    assert "Cells were grown at 25C." in converted.markdown
    assert "- Replicate one" in converted.markdown
    assert "| Condition | Value \\| Unit |" in converted.markdown
    assert "| Control | 10 uM |" in converted.markdown

    assessment = assess_converted_file(
        converted.markdown_bytes,
        FileProfile(single_title_required=converted.single_title_required),
        _sample_limits(),
    )
    assert not assessment.refused


def test_convert_docx_blocks_xxe_and_corrupt_zip() -> None:
    xxe_xml = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE doc [<!ENTITY secret SYSTEM "file:///etc/passwd">]>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>&secret;</w:t></w:r></w:p></w:body></w:document>"
    )
    with pytest.raises(SupplementValidationError) as exc_info:
        convert_supplement_to_markdown(
            _build_docx_bytes(xxe_xml), filename="evil.docx", extension="docx", stem="evil"
        )
    assert exc_info.value.code == "unsafe_xml_detected"

    with pytest.raises(SupplementValidationError) as corrupt_exc:
        convert_supplement_to_markdown(
            b"not a zip file", filename="corrupt.docx", extension="docx", stem="corrupt"
        )
    assert corrupt_exc.value.code == "invalid_office_file"


def test_convert_csv_tsv_txt_md_and_binary_rejection() -> None:
    csv_bytes = b"\xef\xbb\xbfID,Label\r\n1,Alpha|Beta\r\n2,Gamma\r\n"
    csv_md = convert_supplement_to_markdown(
        csv_bytes, filename="data.csv", extension="csv", stem="data"
    )
    assert "| ID | Label |" in csv_md.markdown
    assert "| 1 | Alpha\\|Beta |" in csv_md.markdown
    assert not assess_converted_file(
        csv_md.markdown_bytes, FileProfile(single_title_required=True), _sample_limits()
    ).refused

    tsv_md = convert_supplement_to_markdown(
        b"ColA\tColB\n10\t20\n", filename="data.tsv", extension="tsv", stem="data"
    )
    assert "| ColA | ColB |" in tsv_md.markdown
    assert "| 10 | 20 |" in tsv_md.markdown

    txt_md = convert_supplement_to_markdown(
        b"Line one\r\nLine two\r\n", filename="notes.txt", extension="txt", stem="notes"
    )
    assert txt_md.markdown.startswith("# notes\n\nLine one\nLine two\n")
    assert txt_md.single_title_required is False

    md_out = convert_supplement_to_markdown(
        b"## Custom Notes\n\nDetails here.\n", filename="notes.md", extension="md", stem="notes"
    )
    assert md_out.markdown == "## Custom Notes\n\nDetails here.\n"
    assert md_out.single_title_required is False

    with pytest.raises(SupplementValidationError) as bin_exc:
        convert_supplement_to_markdown(
            b"abc\x00def", filename="bad.txt", extension="txt", stem="bad"
        )
    assert bin_exc.value.code == "invalid_text"

    with pytest.raises(SupplementValidationError) as utf8_exc:
        convert_supplement_to_markdown(
            b"\xff\xfe\xfd", filename="bad.csv", extension="csv", stem="bad"
        )
    assert utf8_exc.value.code == "invalid_text"


def test_validate_uploaded_pdf_bytes_checks_magic_pages_and_limits(monkeypatch) -> None:
    pdf_bytes = _build_pdf_bytes(page_count=2)
    validated = validate_uploaded_pdf_bytes(pdf_bytes)
    assert validated.page_count == 2
    assert validated.size == len(pdf_bytes)
    assert len(validated.sha256) == 64
    assert len(validated.md5) == 32

    with pytest.raises(SupplementValidationError) as header_exc:
        validate_uploaded_pdf_bytes(b"NOT A PDF")
    assert header_exc.value.code == "pdf_invalid"

    with pytest.raises(SupplementValidationError) as corrupt_exc:
        validate_uploaded_pdf_bytes(b"%PDF-1.7\ngarbage")
    assert corrupt_exc.value.code == "pdf_invalid"

    monkeypatch.setenv("PDF_UPLOAD_MAX_PAGE_COUNT", "1")
    with pytest.raises(SupplementValidationError) as page_exc:
        validate_uploaded_pdf_bytes(pdf_bytes)
    assert page_exc.value.code == "pdf_page_limit"


def test_convert_docx_blocks_utf16_and_padded_doctype_xxe() -> None:
    utf16_xml = (
        '<?xml version="1.0" encoding="UTF-16"?>'
        '<!DOCTYPE doc [<!ENTITY xxe "boom">]>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>Hi</w:t></w:r></w:p></w:body></w:document>"
    ).encode("utf-16")
    buf_utf16 = io.BytesIO()
    with zipfile.ZipFile(buf_utf16, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", utf16_xml)
    with pytest.raises(SupplementValidationError) as exc_utf16:
        convert_supplement_to_markdown(
            buf_utf16.getvalue(), filename="utf16.docx", extension="docx", stem="utf16"
        )
    assert exc_utf16.value.code == "unsafe_xml_detected"

    padding = "<!--" + ("x" * 70_000) + "-->"
    padded_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"{padding}"
        '<!DOCTYPE doc [<!ENTITY xxe "boom">]>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>Hi</w:t></w:r></w:p></w:body></w:document>"
    )
    with pytest.raises(SupplementValidationError) as exc_padded:
        convert_supplement_to_markdown(
            _build_docx_bytes(padded_xml), filename="padded.docx", extension="docx", stem="padded"
        )
    assert exc_padded.value.code == "unsafe_xml_detected"


def test_convert_xlsx_enforces_incremental_converted_text_budget(monkeypatch) -> None:
    monkeypatch.setenv("DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES", "512")
    repeated = "A" * 200
    raw = _build_xlsx_bytes({"Sheet1": [["Header"], *[[repeated] for _ in range(20)]]})
    with pytest.raises(SupplementValidationError) as exc_info:
        convert_supplement_to_markdown(raw, filename="expand.xlsx", extension="xlsx", stem="expand")
    assert exc_info.value.code == "too_large"
    assert exc_info.value.limit_value == 512


def test_convert_office_rejects_unsupported_zip_method_and_manifest_xxe() -> None:
    # 1. Unsupported compression method (BZIP2) must be rejected before decompression.
    bzip_buf = io.BytesIO()
    with zipfile.ZipFile(bzip_buf, "w", compression=zipfile.ZIP_BZIP2) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'><w:body/></w:document>")
    with pytest.raises(SupplementValidationError) as method_exc:
        convert_supplement_to_markdown(
            bzip_buf.getvalue(), filename="bzip.docx", extension="docx", stem="bzip"
        )
    assert method_exc.value.code == "invalid_office_file"

    # 2. [Content_Types].xml Override targeting a non-.xml part with a DOCTYPE must be blocked.
    override_buf = io.BytesIO()
    with zipfile.ZipFile(override_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/xl/custom_sheet.bin" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "xl/custom_sheet.bin",
            '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><worksheet/>',
        )
    with pytest.raises(SupplementValidationError) as override_exc:
        convert_supplement_to_markdown(
            override_buf.getvalue(), filename="override.xlsx", extension="xlsx", stem="override"
        )
    assert override_exc.value.code == "unsafe_xml_detected"


def test_convert_xlsx_rejects_sparse_extreme_coordinates_before_openpyxl(monkeypatch) -> None:
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_MAX_TABLE_COLUMNS", "50")
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_MAX_TABLE_ROWS", "50")

    sparse_col_buf = io.BytesIO()
    with zipfile.ZipFile(sparse_col_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row r="1"><c r="XFD1"><v>1</v></c></row></sheetData>'
            "</worksheet>",
        )
    with pytest.raises(SupplementValidationError) as col_exc:
        convert_supplement_to_markdown(
            sparse_col_buf.getvalue(), filename="sparse_col.xlsx", extension="xlsx", stem="sparse_col"
        )
    assert col_exc.value.code == "too_many_table_columns"

    sparse_row_buf = io.BytesIO()
    with zipfile.ZipFile(sparse_row_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row r="999999"><c r="A999999"><v>1</v></c></row></sheetData>'
            "</worksheet>",
        )
    with pytest.raises(SupplementValidationError) as row_exc:
        convert_supplement_to_markdown(
            sparse_row_buf.getvalue(), filename="sparse_row.xlsx", extension="xlsx", stem="sparse_row"
        )
    assert row_exc.value.code == "too_many_table_rows"


def test_convert_xlsx_validates_dimension_resets_understated_and_maps_lazy_errors(monkeypatch) -> None:
    # 1. Overstated <dimension ref="A1:XFD10"/> is refused before openpyxl opens the workbook.
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_MAX_TABLE_COLUMNS", "50")
    overstated_buf = io.BytesIO()
    with zipfile.ZipFile(overstated_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<dimension ref="A1:XFD10"/>'
            '<sheetData><row r="1"><c r="A1"><v>1</v></c></row></sheetData>'
            "</worksheet>",
        )
    with pytest.raises(SupplementValidationError) as dim_exc:
        convert_supplement_to_markdown(
            overstated_buf.getvalue(), filename="overdim.xlsx", extension="xlsx", stem="overdim"
        )
    assert dim_exc.value.code == "too_many_table_columns"

    # 2. Understated <dimension ref="A1:A1"/> must NOT silently drop populated cells (reset_dimensions).
    monkeypatch.delenv("DOCUMENT_SUPPLEMENT_MAX_TABLE_COLUMNS", raising=False)
    valid_bytes = _build_xlsx_bytes({"Sheet1": [["Col1", "Col2"], ["Val1", "HiddenByDim"]]})
    rewritten_buf = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(valid_bytes), "r") as src_zf,
        zipfile.ZipFile(rewritten_buf, "w", compression=zipfile.ZIP_DEFLATED) as dst_zf,
    ):
        for info in src_zf.infolist():
            data = src_zf.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                text = data.decode("utf-8")
                if "<dimension" in text:
                    import re as _re

                    text = _re.sub(r'<dimension ref="[^"]*"\s*/>', '<dimension ref="A1:A1"/>', text)
                else:
                    text = text.replace("<sheetData>", '<dimension ref="A1:A1"/><sheetData>', 1)
                data = text.encode("utf-8")
            dst_zf.writestr(info.filename, data)
    converted = convert_supplement_to_markdown(
        rewritten_buf.getvalue(), filename="underdim.xlsx", extension="xlsx", stem="underdim"
    )
    assert "HiddenByDim" in converted.markdown

    # 3. Corrupted lazy cell decoding (out-of-range shared string index) -> 422 invalid_office_file.
    corrupt_sst_buf = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(valid_bytes), "r") as src_zf,
        zipfile.ZipFile(corrupt_sst_buf, "w", compression=zipfile.ZIP_DEFLATED) as dst_zf,
    ):
        for info in src_zf.infolist():
            data = src_zf.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                text = data.decode("utf-8")
                text = text.replace(
                    "<sheetData>",
                    '<sheetData><row r="1"><c r="A1" t="s"><v>99999</v></c></row>',
                    1,
                )
                # Keep only the corrupted row so openpyxl hits IndexError during iter_rows.
                start = text.index("<sheetData>")
                end = text.index("</sheetData>") + len("</sheetData>")
                text = (
                    text[:start]
                    + '<sheetData><row r="1"><c r="A1" t="s"><v>99999</v></c></row></sheetData>'
                    + text[end:]
                )
                data = text.encode("utf-8")
            dst_zf.writestr(info.filename, data)
    with pytest.raises(SupplementValidationError) as lazy_exc:
        convert_supplement_to_markdown(
            corrupt_sst_buf.getvalue(), filename="bad_sst.xlsx", extension="xlsx", stem="bad_sst"
        )
    assert lazy_exc.value.code == "invalid_office_file"
    assert lazy_exc.value.status_code == 422


def test_convert_xlsx_per_worksheet_budget_rescues_multi_sheet_and_skips_oversized_sheets(monkeypatch) -> None:
    monkeypatch.setenv("DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES", "260")
    monkeypatch.setenv("DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES", "1500")

    # 1. Two small sheets whose combined size exceeds 260 bytes (per-sheet cap) both convert cleanly.
    sheet_row = "A" * 60
    full_rescue_raw = _build_xlsx_bytes({
        "Summary": [["Gene", "Note"], ["g1", sheet_row], ["g2", sheet_row]],
        "Details": [["Gene", "Note"], ["g3", sheet_row], ["g4", sheet_row]],
    })
    converted_full = convert_supplement_to_markdown(
        full_rescue_raw, filename="multi.xlsx", extension="xlsx", stem="multi"
    )
    assert converted_full.per_worksheet_checks is True
    assert len(converted_full.markdown_bytes) > 260
    assert converted_full.total_sheets == 2
    assert converted_full.sheet_index_map == (1, 2)
    assert converted_full.pre_omitted_sheets == ()
    assert "## Summary" in converted_full.markdown
    assert "## Details" in converted_full.markdown

    # 2. One good sheet + one oversized sheet (> 260 bytes): good sheet kept, oversized recorded.
    huge_row = "B" * 120
    partial_raw = _build_xlsx_bytes({
        "GoodSheet": [["Gene", "Score"], ["g1", "10"]],
        "HugeSheet": [["Gene", "Blob"], *[[f"g{i}", huge_row] for i in range(6)]],
        "Legend": [["Term", "Meaning"], ["wt", "wild type"]],
    })
    converted_partial = convert_supplement_to_markdown(
        partial_raw, filename="partial.xlsx", extension="xlsx", stem="partial"
    )
    assert converted_partial.per_worksheet_checks is True
    assert converted_partial.total_sheets == 3
    assert converted_partial.sheet_index_map == (1, 3)
    assert len(converted_partial.pre_omitted_sheets) == 1
    omitted = converted_partial.pre_omitted_sheets[0]
    assert omitted.index == 2
    assert omitted.name == "HugeSheet"
    assert omitted.reason is FileReason.TOO_LARGE
    assert omitted.limit_value == 260
    assert "## GoodSheet" in converted_partial.markdown
    assert "## Legend" in converted_partial.markdown
    assert "## HugeSheet" not in converted_partial.markdown

    # 3. Multi-sheet workbook exceeding DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES fails loudly.
    monkeypatch.setenv("DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES", "300")
    with pytest.raises(SupplementValidationError) as workbook_exc:
        convert_supplement_to_markdown(
            full_rescue_raw, filename="too_big_wb.xlsx", extension="xlsx", stem="too_big_wb"
        )
    assert workbook_exc.value.code == "too_large"
    assert workbook_exc.value.limit_value == 300

    # 4. Omitted oversized sheets ALSO count against DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES
    # so a workbook with many huge skipped sheets cannot bypass the workbook cap.
    monkeypatch.setenv("DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES", "200")
    monkeypatch.setenv("DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES", "500")
    many_oversized_raw = _build_xlsx_bytes({
        "Small": [["Gene", "Score"], ["g1", "1"]],
        "Big1": [["Gene", "Blob"], *[[f"a{i}", "X" * 80] for i in range(4)]],
        "Big2": [["Gene", "Blob"], *[[f"b{i}", "Y" * 80] for i in range(4)]],
        "Big3": [["Gene", "Blob"], *[[f"c{i}", "Z" * 80] for i in range(4)]],
    })
    with pytest.raises(SupplementValidationError) as scanned_cap_exc:
        convert_supplement_to_markdown(
            many_oversized_raw, filename="many_big.xlsx", extension="xlsx", stem="many_big"
        )
    assert scanned_cap_exc.value.code == "too_large"
    assert scanned_cap_exc.value.limit_value == 500
