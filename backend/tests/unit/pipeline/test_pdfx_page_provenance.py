"""Contract tests for PDFX merged page-provenance consumption."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from src.lib.openai_agents.evidence_spans import build_evidence_spans
from src.lib.pipeline.chunk import chunk_parsed_document
from src.lib.pipeline.pdfx_page_provenance import (
    BOOKKEEPING_PAGE_METHODS,
    parse_merged_page_provenance,
)
from src.lib.pipeline.pdfx_parser import PDFXParser, markdown_to_pipeline_elements
from src.models.strategy import ChunkingMethod, ChunkingStrategy, StrategyName

FIXTURES = Path(__file__).parent / "fixtures"


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _sign(payload: dict) -> None:
    core = {key: value for key, value in payload.items() if key != "record_sha256"}
    payload["record_sha256"] = _sha256(_canonical_json(core))


def _page_payload(markdown: bytes, ranges: list[dict], *, page_count: int = 3) -> bytes:
    method_counts: dict[str, int] = {}
    method_bytes: dict[str, int] = {}
    source_counts: dict[str, int] = {}
    source_bytes: dict[str, int] = {}
    for item in ranges:
        size = item["byte_end"] - item["byte_start"]
        method = item["method"]
        source = item["source"]
        method_counts[method] = method_counts.get(method, 0) + 1
        method_bytes[method] = method_bytes.get(method, 0) + size
        source_counts[source] = source_counts.get(source, 0) + 1
        source_bytes[source] = source_bytes.get(source, 0) + size

    payload = {
        "schema": "pdfx-merged-page-provenance",
        "contract_version": "merged-page-provenance-v1",
        "pdf_sha256": _sha256(b"pdf"),
        "merged_markdown_sha256": _sha256(markdown),
        "merged_markdown_size_bytes": len(markdown),
        "audit_sha256": _sha256(b"audit"),
        "merge_contract_id": "pdfx-native-skeleton-primary-page-v1",
        "source_map_sha256": {"grobid": _sha256(b"source-map")},
        "expected_page_count": page_count,
        "ranges": ranges,
        "summary": {
            "range_counts_by_method": dict(sorted(method_counts.items())),
            "byte_counts_by_method": dict(sorted(method_bytes.items())),
            "range_counts_by_source": dict(sorted(source_counts.items())),
            "byte_counts_by_source": dict(sorted(source_bytes.items())),
        },
        "llm_receipts": [],
    }
    _sign(payload)
    return _canonical_json(payload) + b"\n"


def _range(start: int, end: int, page: int, *, method: str = "direct") -> dict:
    return {
        "byte_start": start,
        "byte_end": end,
        "page_number": page,
        "candidate_pages": [page],
        "method": method,
        "source": "grobid",
        "operation": None,
        "evidence_digest": _sha256(f"evidence:{start}:{end}".encode()),
        "range_id": _sha256(f"range:{start}:{end}".encode()),
    }


def test_page_index_uses_utf8_byte_offsets_and_exact_merged_binding():
    markdown = "# α title\n\nBody\n".encode("utf-8")
    body_start = markdown.index(b"Body")
    raw = _page_payload(
        markdown,
        [_range(0, body_start, 1), _range(body_start, len(markdown), 3)],
    )

    provenance = parse_merged_page_provenance(raw, merged_markdown=markdown)

    assert provenance.page_for_byte_offset(len("# α title\n\n".encode("utf-8"))) == 3
    assert provenance.page_for_byte_offset(body_start - 1) == 1
    assert provenance.receipt() == {
        "schema": "pdfx-merged-page-provenance",
        "contract_version": "merged-page-provenance-v1",
        "record_sha256": json.loads(raw)["record_sha256"],
        "expected_page_count": 3,
        "range_count": 2,
        "summary": json.loads(raw)["summary"],
    }


def test_markdown_elements_use_sidecar_first_content_page_for_spanning_blocks():
    markdown = "# Results\n\nFirst line\nsecond line\n\n- item\n"
    encoded = markdown.encode("utf-8")
    paragraph_start = encoded.index(b"First")
    second_line_start = encoded.index(b"second")
    list_start = encoded.index(b"- item")
    provenance = parse_merged_page_provenance(
        _page_payload(
            encoded,
            [
                _range(0, paragraph_start, 1),
                _range(paragraph_start, second_line_start, 2),
                _range(second_line_start, list_start, 3),
                _range(list_start, len(encoded), 3),
            ],
        ),
        merged_markdown=encoded,
    )

    elements = markdown_to_pipeline_elements(markdown, page_provenance=provenance)

    assert [element["metadata"]["page_number"] for element in elements] == [1, 2, 3]
    assert elements[1]["text"] == "First line second line"
    assert all("bbox" not in element["metadata"] for element in elements)
    assert all("provenance" not in element["metadata"] for element in elements)


def test_sidecar_pages_are_authoritative_over_legacy_marker_state():
    markdown = "<!-- page: 9 -->\n# Results\n"
    encoded = markdown.encode("utf-8")
    provenance = parse_merged_page_provenance(
        _page_payload(encoded, [_range(0, len(encoded), 2)], page_count=9),
        merged_markdown=encoded,
    )

    elements = markdown_to_pipeline_elements(markdown, page_provenance=provenance)

    assert [element["metadata"]["page_number"] for element in elements] == [2]


def test_tables_and_code_blocks_use_their_first_content_byte_page():
    markdown = "| A | B |\n| - | - |\n\n```text\nvalue\n```\n"
    encoded = markdown.encode("utf-8")
    code_start = encoded.index(b"```text")
    provenance = parse_merged_page_provenance(
        _page_payload(
            encoded,
            [
                _range(0, code_start, 1),
                _range(code_start, len(encoded), 2),
            ],
        ),
        merged_markdown=encoded,
    )

    elements = markdown_to_pipeline_elements(markdown, page_provenance=provenance)

    assert [element["metadata"]["content_type"] for element in elements] == [
        "table",
        "code_block",
    ]
    assert [element["metadata"]["page_number"] for element in elements] == [1, 2]


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda payload: payload.update(merged_markdown_sha256="0" * 64),
            "merged Markdown binding",
        ),
        (
            lambda payload: payload["ranges"][1].update(
                byte_start=payload["ranges"][0]["byte_end"] + 1
            ),
            "partition",
        ),
        (
            lambda payload: payload["ranges"][1].update(
                page_number=99, candidate_pages=[99]
            ),
            "range",
        ),
        (
            lambda payload: payload.update(
                merged_markdown_size_bytes=float(
                    payload["merged_markdown_size_bytes"]
                )
            ),
            "merged Markdown binding",
        ),
        (
            lambda payload: payload["ranges"][1].update(candidate_pages=[{}]),
            "range",
        ),
        (
            lambda payload: payload["ranges"][1].update(method={}),
            "range",
        ),
        (
            lambda payload: payload["summary"]["range_counts_by_method"].update(
                direct=float(
                    payload["summary"]["range_counts_by_method"]["direct"]
                )
            ),
            "summary",
        ),
    ],
)
def test_invalid_sidecar_contract_fails_closed(mutate, message):
    markdown = b"# Title\n\nBody\n"
    split = markdown.index(b"Body")
    payload = json.loads(
        _page_payload(markdown, [_range(0, split, 1), _range(split, len(markdown), 2)])
    )
    mutate(payload)
    _sign(payload)

    with pytest.raises(ValueError, match=message):
        parse_merged_page_provenance(_canonical_json(payload), merged_markdown=markdown)


def test_invalid_record_digest_fails_closed():
    markdown = b"# Title\n"
    payload = json.loads(_page_payload(markdown, [_range(0, len(markdown), 1)]))
    payload["record_sha256"] = "0" * 64

    with pytest.raises(ValueError, match="record digest"):
        parse_merged_page_provenance(_canonical_json(payload), merged_markdown=markdown)


@pytest.mark.parametrize(
    ("method", "expected_page"),
    [
        ("direct", 4),
        ("native_start_page", 4),
        ("deterministic_owner", 4),
        ("aligned_agreement", None),
        ("llm_selected", None),
        ("deterministic_fallback", None),
    ],
)
def test_page_for_byte_offset_returns_page_only_for_bookkeeping_methods(
    method: str,
    expected_page: int | None,
):
    markdown = b"# Heading\n\nBody text.\n"
    raw = _page_payload(
        markdown,
        [_range(0, len(markdown), 4, method=method)],
        page_count=6,
    )

    provenance = parse_merged_page_provenance(raw, merged_markdown=markdown)

    assert BOOKKEEPING_PAGE_METHODS == frozenset(
        {"direct", "native_start_page", "deterministic_owner"}
    )
    assert provenance.page_for_byte_offset(0) == expected_page
    assert provenance.page_for_byte_offset(markdown.index(b"Body")) == expected_page


def test_non_bookkeeping_sidecar_range_gives_no_page_even_with_legacy_page_marker():
    markdown = "<!-- page: 9 -->\n# Unplaced\n\nText without bookkeeping provenance.\n"
    encoded = markdown.encode("utf-8")
    provenance = parse_merged_page_provenance(
        _page_payload(
            encoded,
            [_range(0, len(encoded), 2, method="llm_selected")],
            page_count=9,
        ),
        merged_markdown=encoded,
    )

    elements = markdown_to_pipeline_elements(markdown, page_provenance=provenance)

    assert [element["metadata"]["page_number"] for element in elements] == [None, None]


@pytest.mark.asyncio
async def test_import_path_assigns_pages_only_for_bookkeeping_methods_across_all_six_methods(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("PDF_EXTRACTION_SERVICE_URL", "http://pdfx.local")
    monkeypatch.setenv("PDF_EXTRACTION_AUTH_MODE", "none")
    monkeypatch.setenv("PDF_EXTRACTION_MERGE", "true")
    monkeypatch.setenv("PDF_EXTRACTION_POLL_INTERVAL_SECONDS", "1")
    monkeypatch.setenv("PDF_EXTRACTION_DOWNLOAD_RETRY_SECONDS", "0")

    # Recorded PDFX-produced Markdown + page_provenance v1 sidecar containing all 6 methods.
    encoded = (FIXTURES / "pdfx_six_methods.md").read_bytes()
    sidecar_raw = (FIXTURES / "pdfx_six_methods_page_provenance.json").read_bytes()
    recorded_payload = json.loads(sidecar_raw)
    assert set(recorded_payload["summary"]["range_counts_by_method"]) == {
        "direct",
        "native_start_page",
        "deterministic_owner",
        "aligned_agreement",
        "llm_selected",
        "deterministic_fallback",
    }

    class _BytesResponse:
        def __init__(self, status: int, body: bytes):
            self.status = status
            self._body = body

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def read(self):
            return self._body

    class _DownloadSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, url, headers=None, timeout=None):
            del headers, timeout
            if url.endswith("/download/merged"):
                return _BytesResponse(200, encoded)
            if url.endswith("/download/page_provenance"):
                return _BytesResponse(200, sidecar_raw)
            raise AssertionError(f"Unexpected download URL: {url}")

    parser = PDFXParser()

    async def _submit_extraction(*_args, **_kwargs):
        return {"process_id": "proc-all1730"}

    async def _poll_until_complete(**_kwargs):
        return {"status": "complete"}

    monkeypatch.setattr(
        "src.lib.pipeline.pdfx_parser.aiohttp.ClientSession",
        lambda timeout: _DownloadSession(),
    )
    monkeypatch.setattr(parser, "_submit_extraction", _submit_extraction)
    monkeypatch.setattr(parser, "_poll_until_complete", _poll_until_complete)

    pdf_path = tmp_path / "paper.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n%test")

    parse_result = await parser.parse_pdf_document(
        pdf_path,
        "doc-all1730",
        "user-all1730",
        save_artifacts=False,
    )

    elements = parse_result["elements"]
    element_pages = {
        element["text"]: element["metadata"]["page_number"] for element in elements
    }
    assert element_pages == {
        # First content byte "# " is deterministic_owner (page 2); body is direct (page 2).
        "Owner Heading": 2,
        "Direct bookkeeping body.": 2,
        # Spanning grobid section with native_start_page (page 3).
        "Native Start Section": 3,
        "Spanning paragraph starts on page three.": 3,
        # Non-bookkeeping methods: aligned_agreement, llm_selected, deterministic_fallback.
        "Aligned Section": None,
        "Aligned candidate region paragraph.": None,
        "LLM Section": None,
        "Model selected page paragraph.": None,
        "Fallback Section": None,
        "Fallback defaulted page paragraph.": None,
    }
    assert parse_result["page_provenance"]["summary"] == recorded_payload["summary"]
    assert parse_result["page_provenance"]["record_sha256"] == recorded_payload["record_sha256"]

    strategy = ChunkingStrategy(
        strategy_name=StrategyName.RESEARCH,
        chunking_method=ChunkingMethod.BY_TITLE,
        max_characters=1500,
        overlap_characters=0,
        include_metadata=True,
        exclude_element_types=[],
    )
    chunks = await chunk_parsed_document(elements, strategy, "doc-all1730")

    assert [(chunk.section_title, chunk.page_number) for chunk in chunks] == [
        ("Owner Heading", 2),
        ("Native Start Section", 3),
        ("Aligned Section", None),
        ("LLM Section", None),
        ("Fallback Section", None),
    ]
    span_pages = _span_pages_for_chunks(chunks)
    assert span_pages["Owner Heading"] == 2
    assert span_pages["Direct bookkeeping body."] == 2
    assert span_pages["Native Start Section"] == 3
    assert span_pages["Spanning paragraph starts on page three."] == 3
    assert span_pages["Aligned Section"] is None
    assert span_pages["Aligned candidate region paragraph."] is None
    assert span_pages["LLM Section"] is None
    assert span_pages["Model selected page paragraph."] is None
    assert span_pages["Fallback Section"] is None
    assert span_pages["Fallback defaulted page paragraph."] is None


@pytest.mark.asyncio
async def test_all_fallback_page_map_produces_chunks_without_page_numbers():
    markdown = "# Abstract\n\nNo direct page evidence.\n\n# Discussion\n\nStill unplaced.\n"
    encoded = markdown.encode("utf-8")
    provenance = parse_merged_page_provenance(
        _page_payload(
            encoded,
            [_range(0, len(encoded), 1, method="deterministic_fallback")],
            page_count=3,
        ),
        merged_markdown=encoded,
    )

    elements = markdown_to_pipeline_elements(markdown, page_provenance=provenance)
    strategy = ChunkingStrategy(
        strategy_name=StrategyName.RESEARCH,
        chunking_method=ChunkingMethod.BY_TITLE,
        max_characters=1500,
        overlap_characters=0,
        include_metadata=True,
        exclude_element_types=[],
    )
    chunks = await chunk_parsed_document(elements, strategy, "doc-fallback")

    assert [element["metadata"]["page_number"] for element in elements] == [None] * 4
    assert [chunk.page_number for chunk in chunks] == [None, None]


def _span_pages_for_chunks(chunks) -> dict[str, int | None]:
    span_pages_by_text: dict[str, int | None] = {}
    for chunk in chunks:
        table_segments = [
            segment.model_dump() for segment in chunk.metadata.table_segments
        ]
        spans = build_evidence_spans(
            chunk_id=chunk.id,
            chunk_text=chunk.content,
            page_number=chunk.page_number,
            section_title=chunk.section_title,
            table_segments=table_segments,
        )
        for span in spans:
            span_pages_by_text[span.text] = span.page_number
    return span_pages_by_text


def _parse_parts_with_methods(parts: list[tuple[str, int, str]], *, page_count: int = 7):
    markdown = "".join(text for text, _, _ in parts)
    encoded = markdown.encode("utf-8")

    ranges = []
    cursor = 0
    for text, page, prov_method in parts:
        size = len(text.encode("utf-8"))
        ranges.append(_range(cursor, cursor + size, page, method=prov_method))
        cursor += size
    assert cursor == len(encoded)

    provenance = parse_merged_page_provenance(
        _page_payload(encoded, ranges, page_count=page_count),
        merged_markdown=encoded,
    )
    return markdown_to_pipeline_elements(markdown, page_provenance=provenance)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", [ChunkingMethod.BY_TITLE, ChunkingMethod.BY_PARAGRAPH])
async def test_mixed_bookkeeping_and_non_bookkeeping_neighbors_never_borrow_pages(
    method: ChunkingMethod,
):
    strategy = ChunkingStrategy(
        strategy_name=StrategyName.RESEARCH,
        chunking_method=method,
        max_characters=1500,
        overlap_characters=0,
        include_metadata=True,
        exclude_element_types=[],
    )

    # Non-bookkeeping heading followed by a bookkeeping paragraph ([None, 4]).
    pageless_then_paged_elements = _parse_parts_with_methods(
        [
            ("# Unplaced Heading\n\n", 4, "llm_selected"),
            ("Direct paragraph after unplaced heading.\n", 4, "direct"),
        ]
    )
    assert [el["metadata"]["page_number"] for el in pageless_then_paged_elements] == [None, 4]
    pageless_then_paged_chunks = await chunk_parsed_document(
        pageless_then_paged_elements, strategy, "doc-mixed-none-first"
    )
    pageless_then_paged_spans = _span_pages_for_chunks(pageless_then_paged_chunks)
    assert pageless_then_paged_spans["Unplaced Heading"] is None
    assert pageless_then_paged_spans["Direct paragraph after unplaced heading."] == 4

    # Bookkeeping heading followed by a non-bookkeeping paragraph ([2, None]).
    paged_then_pageless_elements = _parse_parts_with_methods(
        [
            ("# Paged Heading\n\n", 2, "direct"),
            ("Unplaced paragraph after paged heading.\n", 5, "llm_selected"),
        ]
    )
    assert [el["metadata"]["page_number"] for el in paged_then_pageless_elements] == [2, None]
    paged_then_pageless_chunks = await chunk_parsed_document(
        paged_then_pageless_elements, strategy, "doc-mixed-paged-first"
    )
    paged_then_pageless_spans = _span_pages_for_chunks(paged_then_pageless_chunks)
    assert paged_then_pageless_spans["Paged Heading"] == 2
    assert paged_then_pageless_spans["Unplaced paragraph after paged heading."] is None

    # Bookkeeping paragraph followed by a fallback table and nested mixed headings.
    combined_elements = _parse_parts_with_methods(
        [
            ("Direct paragraph before fallback table.\n\n", 3, "direct"),
            ("| Gene | Phenotype |\n| --- | --- |\n| zeta1 | lethal |\n\n", 6, "deterministic_fallback"),
            ("# Parent Bookkeeping\n\n", 2, "direct"),
            ("## Child Aligned\n\n", 2, "aligned_agreement"),
            ("Direct body under aligned child.\n", 7, "direct"),
        ]
    )
    assert [el["metadata"]["page_number"] for el in combined_elements] == [3, None, 2, None, 7]
    combined_chunks = await chunk_parsed_document(
        combined_elements, strategy, "doc-mixed-combined"
    )
    combined_spans = _span_pages_for_chunks(combined_chunks)
    assert combined_spans["Direct paragraph before fallback table."] == 3
    if method == ChunkingMethod.BY_TITLE:
        assert combined_spans["| zeta1 | lethal |"] is None
    else:
        zeta_pages = [
            page for text, page in combined_spans.items() if "zeta1" in text
        ]
        assert zeta_pages == [None]
    assert combined_spans["Parent Bookkeeping"] == 2
    assert combined_spans["Child Aligned"] is None
    assert combined_spans["Direct body under aligned child."] == 7


@pytest.mark.asyncio
async def test_heading_is_not_carried_into_oversized_body_with_different_page_trust():
    strategy = ChunkingStrategy(
        strategy_name=StrategyName.RESEARCH,
        chunking_method=ChunkingMethod.BY_TITLE,
        max_characters=500,
        overlap_characters=0,
        include_metadata=True,
        exclude_element_types=[],
    )
    long_body = "Long sentence. " * 50 + "end.\n"
    elements = _parse_parts_with_methods(
        [
            ("# Paged Heading\n\n", 2, "direct"),
            (long_body, 5, "llm_selected"),
            ("# Unplaced Heading\n\n", 6, "aligned_agreement"),
            (long_body, 7, "direct"),
        ]
    )

    chunks = await chunk_parsed_document(elements, strategy, "doc-mixed-oversized")

    assert chunks[0].content == "Paged Heading"
    assert chunks[0].page_number == 2
    unplaced_heading_index = next(
        idx for idx, chunk in enumerate(chunks) if chunk.content == "Unplaced Heading"
    )
    assert all(chunk.page_number is None for chunk in chunks[1:unplaced_heading_index])
    assert chunks[unplaced_heading_index].page_number is None
    assert all(chunk.page_number == 7 for chunk in chunks[unplaced_heading_index + 1 :])
