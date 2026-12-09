import hashlib
import json
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.api import claude
from src.services.langfuse_run_reconstruction import serialize_payload


TRACE_ID = "856df16f1752cb53ee43dcb2f5ecfd16"


def _handler_request() -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace())


def _conversation_provider_result(chunk: dict) -> dict:
    data = {
        "field": "assistant_response",
        "chunk": chunk,
        "domain_envelope": None,
    }
    return {
        "status": "success",
        "data": data,
        "token_info": claude.create_token_info_dict(data),
        "error": None,
    }


def _large_analysis(call_count: int = 7) -> dict:
    tool_calls = []
    for index in range(call_count):
        tool_calls.append(
            {
                "id": f"observation-{index}",
                "call_id": f"call-{index}",
                "name": "inspect_large_result",
                "time": f"2026-08-28T00:00:{index:02d}Z",
                "duration": "1ms",
                "status": "ok",
                "input": {
                    "index": index,
                    "text": (f"input-{index}-" * 1400),
                },
                "tool_result": {
                    "summary": "S" * 5000,
                    "rows": [f"result-{index}-{row}" * 80 for row in range(200)],
                },
            }
        )
    return {
        "analysis": {
            "tool_calls": {
                "total_count": call_count,
                "unique_tools": ["inspect_large_result"],
                "duplicates": {"has_duplicates": False},
                "tool_calls": tool_calls,
            },
            "conversation": {
                "user_input": "question-" * 2500,
                "assistant_response": "answer-" * 3500,
            },
        }
    }


def _analyzer_shaped_analysis() -> dict:
    large_arguments = "😀\\\"argument-" * 2000
    legacy_result = "legacy-result-\\\"" * 2000
    calls = [
        {
            "id": f"generation-{index}",
            "call_id": "N/A",
            "name": "search_document",
            "input": {"query": large_arguments, "ordinal": index},
            "output": {
                "type": "function_call",
                "name": "search_document",
                "arguments": json.dumps({"query": large_arguments}),
                "status": "completed",
            },
            "tool_result": {"summary": f"result {index}", "raw": f"rows-{index}" * 3000},
        }
        for index in range(2)
    ]
    calls.append(
        {
            "id": "legacy-tool-observation",
            "name": "legacy_tool",
            "input": {"query": "legacy"},
            "output": legacy_result,
            "tool_result": None,
        }
    )
    return {
        "analysis": {
            "tool_calls": {
                "total_count": len(calls),
                "unique_tools": ["search_document", "legacy_tool"],
                "duplicates": {"has_duplicates": False},
                "tool_calls": calls,
            },
            "conversation": {},
        }
    }


@pytest.mark.asyncio
async def test_tool_call_summary_and_page_are_bounded_exact_reference_contracts():
    analyzed = _large_analysis()
    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        summary = await claude.get_tool_calls_summary(
            TRACE_ID,
            Mock(),
            page=2,
            page_size=3,
            source="local",
        )
        page = await claude.get_tool_calls_paginated(
            TRACE_ID,
            Mock(),
            page=1,
            page_size=2,
            tool_name=None,
            source="local",
        )

    assert [item.index for item in summary.data.tool_calls] == [3, 4, 5]
    assert summary.data.pagination.has_next is True
    assert summary.data.pagination.page == 2
    assert summary.data.next_call == {
        "trace_id": TRACE_ID,
        "page": 3,
        "page_size": 3,
    }
    assert all(
        len(item.result_summary) <= claude.TRACE_REVIEW_SUMMARY_MAX_CHARS
        for item in summary.data.tool_calls
    )

    assert len(page.tool_calls) == 2
    assert page.next_call == {
        "trace_id": TRACE_ID,
        "page": 2,
        "page_size": 2,
    }
    first = page.tool_calls[0]
    assert "input" not in first
    assert "tool_result" not in first
    fields = {item["field"]: item for item in first["exact_fields"]}
    expected_input = serialize_payload(analyzed["analysis"]["tool_calls"]["tool_calls"][0]["input"])
    assert fields["input"]["field_id"] == "tool_call:call-0:input"
    assert fields["input"]["sha256"] == hashlib.sha256(expected_input.encode("utf-8")).hexdigest()
    assert fields["input"]["next_call"] == {
        "trace_id": TRACE_ID,
        "call_id": "call-0",
        "field": "input",
        "start": 0,
    }


@pytest.mark.asyncio
async def test_analyzer_formats_have_unique_selectors_and_no_inline_exact_output():
    analyzed = _analyzer_shaped_analysis()
    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        page = await claude.get_tool_calls_paginated(
            TRACE_ID,
            Mock(),
            page=1,
            page_size=3,
            tool_name=None,
            source="local",
        )
        second_call = await claude.get_tool_call_detail(
            TRACE_ID,
            "generation-1",
            Mock(),
            field="input",
            start=0,
            max_chars=None,
            source="local",
        )
    legacy_reconstructed, legacy_chunks = await _reconstruct_tool_field(
        analyzed,
        "tool_result",
        call_id="legacy-tool-observation",
    )

    assert [call["call_id"] for call in page.tool_calls] == [
        "generation-0",
        "generation-1",
        "legacy-tool-observation",
    ]
    assert all("output" not in call for call in page.tool_calls)
    assert all("input" not in call and "tool_result" not in call for call in page.tool_calls)
    legacy_fields = {item["field"]: item for item in page.tool_calls[2]["exact_fields"]}
    expected_legacy = analyzed["analysis"]["tool_calls"]["tool_calls"][2]["output"]
    assert legacy_fields["tool_result"]["sha256"] == hashlib.sha256(
        expected_legacy.encode("utf-8")
    ).hexdigest()
    assert "output" not in second_call.tool_call
    assert second_call.chunk["field_id"] == "tool_call:generation-1:input"
    assert legacy_reconstructed == expected_legacy
    assert {chunk["sha256"] for chunk in legacy_chunks} == {
        hashlib.sha256(expected_legacy.encode("utf-8")).hexdigest()
    }




async def _reconstruct_tool_field(
    analyzed: dict,
    field: Literal["input", "tool_result", "thought", "metadata", "domain_envelope"],
    call_id: str = "call-0",
) -> tuple[str, list[dict]]:
    chunks = []
    start = 0
    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        while True:
            response = await claude.get_tool_call_detail(
                TRACE_ID,
                call_id,
                Mock(),
                field=field,
                start=start,
                max_chars=2048,
                source="local",
            )
            chunks.append(response.chunk)
            if response.chunk["complete"]:
                break
            assert response.chunk["next_call"] == {
                "trace_id": TRACE_ID,
                "call_id": call_id,
                "field": field,
                "start": response.chunk["end"],
                "max_chars": 2048,
            }
            start = response.chunk["next_start"]
    return "".join(chunk["serialized"] for chunk in chunks), chunks


@pytest.mark.asyncio
async def test_call_scoped_domain_envelopes_reconstruct_the_selected_call_exactly():
    analyzed = _large_analysis(call_count=2)
    calls = analyzed["analysis"]["tool_calls"]["tool_calls"]
    calls[0]["domain_envelope"] = {
        "found": True,
        "object_ids": [f"first-{index}" for index in range(40)],
        "finding_ids": ["finding-first"],
    }
    calls[1]["domain_envelope"] = {
        "found": True,
        "object_ids": [f"second-{index}" for index in range(55)],
        "finding_ids": ["finding-second"],
    }

    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        page = await claude.get_tool_calls_paginated(
            TRACE_ID,
            Mock(),
            page=1,
            page_size=2,
            tool_name=None,
            source="local",
        )

    by_call = {item["call_id"]: item for item in page.tool_calls}
    for index, call in enumerate(calls):
        call_id = f"call-{index}"
        collection_ref = by_call[call_id]["domain_envelope"]["collections"]["object_ids"]
        assert collection_ref["next_call"] == {
            "trace_id": TRACE_ID,
            "call_id": call_id,
            "field": "domain_envelope",
            "start": 0,
            }
        reconstructed, chunks = await _reconstruct_tool_field(
            analyzed,
            "domain_envelope",
            call_id=call_id,
        )
        assert json.loads(reconstructed) == call["domain_envelope"]
        assert all(chunk["field"] == "domain_envelope" for chunk in chunks)


@pytest.mark.asyncio
async def test_maximum_tool_call_pages_fit_and_replay_without_skipping():
    analyzed = _large_analysis(call_count=claude.TRACE_REVIEW_PAGE_SIZE)
    calls = analyzed["analysis"]["tool_calls"]["tool_calls"]
    for index, call in enumerate(calls):
        for key in ("id", "name", "time", "duration", "model", "url", "method", "status", "status_code"):
            call[key] = f"{key}-{index}-" + key[0] * 500
        call["thought"] = f"thought-{index}-" * 1_500
        call["domain_envelope"] = {
            "found": True,
            "summary": {"object_count": 200, "finding_count": 200},
            "object_ids": [f"object-{index}-{item}" for item in range(200)],
            "finding_ids": [f"finding-{index}-{item}" for item in range(200)],
        }

    async def replay(endpoint, result_builder):
        arguments = {"page": 1, "page_size": claude.TRACE_REVIEW_PAGE_SIZE, "item_offset": 0}
        seen = []
        with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
            while True:
                response = await endpoint(TRACE_ID, Mock(), source="local", **arguments)
                seen.extend(result_builder(response)[0])
                provider_result = result_builder(response)[1]
                assert provider_result["token_info"]["serialized_chars"] > 0
                next_call = response.next_call if hasattr(response, "next_call") else response.data.next_call
                if next_call is None:
                    break
                assert next_call.get("item_offset", 0) > arguments.get("item_offset", -1) or next_call["page"] > arguments["page"]
                arguments = {
                    "page": next_call["page"],
                    "page_size": next_call["page_size"],
                    "item_offset": next_call.get("item_offset", 0),
                }
        return seen

    async def get_page(*args, **kwargs):
        return await claude.get_tool_calls_paginated(*args, tool_name=None, **kwargs)

    page_indexes = await replay(
        get_page,
        lambda response: (
            [item["index"] for item in response.tool_calls],
            {**response.model_dump(), "error": None},
        ),
    )
    summary_indexes = await replay(
        claude.get_tool_calls_summary,
        lambda response: (
            [item.index for item in response.data.tool_calls],
            {**response.model_dump(), "error": None},
        ),
    )
    assert page_indexes == list(range(len(calls)))
    assert summary_indexes == list(range(len(calls)))


@pytest.mark.asyncio
async def test_large_thought_and_unknown_metadata_are_bounded_and_exactly_reconstructable():
    analyzed = _large_analysis(call_count=10)
    call = analyzed["analysis"]["tool_calls"]["tool_calls"][0]
    call["thought"] = "reasoning-😀-" * 1_400
    call["model"] = "provider-model-metadata-" * 700
    call["call_id"] = "oversized-call-id-" * 800
    call["unknown_analyzer_metadata"] = "must-not-leak-" * 2_000

    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        page = await claude.get_tool_calls_paginated(
            TRACE_ID,
            Mock(),
            page=1,
            page_size=10,
            tool_name=None,
            source="local",
        )

    provider_page = {
        "status": "success",
        "tool_calls": page.tool_calls,
        "pagination": page.pagination.model_dump(),
        "next_call": page.next_call,
        "token_info": page.token_info.model_dump(),
        "filter_applied": page.filter_applied,
        "error": None,
    }
    assert len(json.dumps(provider_page, default=str)) < 12_000
    assert "unknown_analyzer_metadata" not in page.tool_calls[0]
    assert "thought" not in page.tool_calls[0]
    thought_ref = next(
        field for field in page.tool_calls[0]["exact_fields"] if field["field"] == "thought"
    )
    metadata_ref = next(
        field for field in page.tool_calls[0]["exact_fields"] if field["field"] == "metadata"
    )
    assert thought_ref["total_char_count"] > 13_000
    assert metadata_ref["total_char_count"] > 13_000

    selector = claude._tool_call_selector(call, 0)
    assert selector.startswith("sha256:")
    reconstructed, chunks = await _reconstruct_tool_field(
        analyzed,
        "thought",
        call_id=selector,
    )
    assert reconstructed == call["thought"]
    assert all(chunk["returned_char_count"] > 0 for chunk in chunks)
    assert all(
        len(json.dumps({
            "status": "success",
            "tool_call": page.tool_calls[0],
            "chunk": chunk,
            "token_info": claude.create_token_info_dict({"chunk": chunk}),
            "error": None,
        }, default=str)) < 12_000
        for chunk in chunks
    )
    reconstructed_metadata, _ = await _reconstruct_tool_field(
        analyzed,
        "metadata",
        call_id=selector,
    )
    assert json.loads(reconstructed_metadata)["model"] == call["model"]
    assert json.loads(reconstructed_metadata)["call_id"] == call["call_id"]


@pytest.mark.asyncio
async def test_trace_and_tool_summaries_project_large_collections_to_exact_views():
    analyzed = _large_analysis(call_count=2)
    retained_edits = [
        {"envelope_id": "env-1", "record_object_id": "record-1", "object_id": "ref-1", "value_path": "name"},
    ]
    analyzed["analysis"]["summary"] = {
        "trace_id": TRACE_ID,
        "trace_name": "large summary",
        "domain_envelope": {
            "found": True,
            "summary": {"object_count": 500, "finding_count": 500, "blocker_count": 250},
            "object_ids": [f"object-{index}-" + "x" * 100 for index in range(500)],
            "finding_ids": [f"finding-{index}-" + "y" * 100 for index in range(500)],
            "curator_edits_not_applied": retained_edits,
        },
    }
    analyzed["analysis"]["domain_envelope"] = analyzed["analysis"]["summary"]["domain_envelope"]
    analyzed["analysis"]["trace_summary"] = {"has_errors": False}
    analyzed["analysis"]["tool_calls"]["unique_tools"] = [
        f"tool-{index}-" + "z" * 100 for index in range(500)
    ]

    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        trace_summary = await claude.get_trace_summary(TRACE_ID, Mock(), source="local")
        next_call = trace_summary.data["domain_envelope"]["collections"]["curator_edits_not_applied"]["next_call"]
        retained_page = await claude.get_trace_view(request=Mock(), source="local", **next_call)
        assert retained_page.data["page"]["items"] == retained_edits
        tool_summary = await claude.get_tool_calls_summary(
            TRACE_ID, Mock(), page=1, page_size=2, source="local"
        )

    for response in (trace_summary, tool_summary):
        provider_result = {
            "status": "success",
            "data": response.data if isinstance(response.data, dict) else response.data.model_dump(),
            "token_info": response.token_info.model_dump(),
            "error": None,
        }
        assert len(json.dumps(provider_result, default=str)) < 12_000
    assert trace_summary.data["domain_envelope"]["collections"]["object_ids"]["next_call"] == {
        "trace_id": TRACE_ID,
        "view_name": "domain_envelope",
        "section": "object_ids",
        "offset": 0,
        "limit": claude.TRACE_REVIEW_AGGREGATE_PAGE_SIZE,
    }
    assert trace_summary.data["unique_tools"]["total_items"] == 500
    assert tool_summary.data.unique_tools["complete"] is False

    expected_sections = {
        "domain_envelope": (
            "object_ids",
            analyzed["analysis"]["domain_envelope"]["object_ids"],
        ),
        "tool_calls": (
            "unique_tools",
            analyzed["analysis"]["tool_calls"]["unique_tools"],
        ),
    }
    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        for view_name, (section, expected_items) in expected_sections.items():
            replayed = []
            offset = 0
            while True:
                response = await claude.get_trace_view(
                    TRACE_ID,
                    view_name,
                    Mock(),
                    source="local",
                    section=section,
                    offset=offset,
                    limit=claude.TRACE_REVIEW_AGGREGATE_PAGE_SIZE,
                    item_start=0,
                )
                replayed.extend(response.data["page"]["items"])
                next_call = response.data["page"]["next_call"]
                if next_call is None:
                    break
                assert next_call["view_name"] == view_name
                assert next_call["section"] == section
                assert next_call["offset"] > offset
                offset = next_call["offset"]
            assert replayed == expected_items


@pytest.mark.asyncio
async def test_trace_summary_exposes_bounded_files_read_and_pages_large_lists():
    analyzed = _large_analysis(call_count=1)
    analyzed["analysis"]["summary"] = {"trace_id": TRACE_ID, "trace_name": "files summary"}

    # Pre-0.12.0 trace without files_read stays None.
    analyzed["analysis"]["trace_summary"] = {"has_errors": False, "files_read": None}
    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        older = await claude.get_trace_summary(TRACE_ID, Mock(), source="local")
    assert older.data["files_read"] is None

    # Empty files_read stays an empty complete list.
    analyzed["analysis"]["trace_summary"] = {"has_errors": False, "files_read": []}
    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        empty = await claude.get_trace_summary(TRACE_ID, Mock(), source="local")
    assert empty.data["files_read"] == {
        "total_items": 0,
        "items": [],
        "complete": True,
        "next_call": None,
    }

    # Normal run returns all files inline with complete=True.
    small_files = [
        {"file_id": "file-1", "file_name": "main.pdf"},
        {"file_id": "file-2", "file_name": "Table_S1.xlsx"},
    ]
    analyzed["analysis"]["trace_summary"] = {"has_errors": False, "files_read": small_files}
    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        normal = await claude.get_trace_summary(TRACE_ID, Mock(), source="local")
    assert normal.data["files_read"] == {
        "total_items": 2,
        "items": small_files,
        "complete": True,
        "next_call": None,
    }

    # Oversized list stays bounded and continues losslessly via get_trace_view.
    many_files = [
        {"file_id": f"file-{index}", "file_name": f"Supplement_{index}_" + "a" * 260}
        for index in range(12)
    ]
    analyzed["analysis"]["trace_summary"] = {"has_errors": False, "files_read": many_files}
    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        summary = await claude.get_trace_summary(TRACE_ID, Mock(), source="local")
        assert len(json.dumps(summary.data, default=str)) < 12_000
        assert summary.data["files_read"]["total_items"] == 12
        assert summary.data["files_read"]["complete"] is False
        next_call = summary.data["files_read"]["next_call"]
        assert next_call == {
            "trace_id": TRACE_ID,
            "view_name": "trace_summary",
            "section": "files_read",
            "offset": 0,
            "limit": claude.TRACE_REVIEW_AGGREGATE_PAGE_SIZE,
        }
        replayed = []
        while next_call is not None:
            page = await claude.get_trace_view(request=Mock(), source="local", **next_call)
            replayed.extend(page.data["page"]["items"])
            next_call = page.data["page"]["next_call"]
        assert replayed == many_files

    # Malformed containers and entries fail explicitly instead of masquerading as empty/complete.
    for malformed in (
        (),
        {"file_id": "file-1", "file_name": "main.pdf"},
        "main.pdf",
        [{}],
        [{"file_id": "file-1", "file_name": ""}],
        ["main.pdf"],
        [
            *[{"file_id": f"file-{index}", "file_name": f"doc_{index}.pdf"} for index in range(6)],
            {"file_id": "file-bad"},
        ],
    ):
        analyzed["analysis"]["trace_summary"] = {"has_errors": False, "files_read": malformed}
        with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
            bad = await claude.get_trace_summary(TRACE_ID, Mock(), source="local")
        assert bad.data["files_read"]["status"] == "error"
        assert bad.data["files_read"]["complete"] is False
        assert bad.data["files_read"]["next_call"] is None
        assert "Malformed files_read" in bad.data["files_read"]["error"]


@pytest.mark.asyncio
async def test_trace_summary_exposes_reading_scope_and_bounded_selected_file_ids():
    analyzed = _large_analysis(call_count=1)
    analyzed["analysis"]["summary"] = {"trace_id": TRACE_ID, "trace_name": "reading summary"}

    # Pre-0.13.0 trace without reading_scope / selected_file_ids stays None.
    analyzed["analysis"]["trace_summary"] = {
        "has_errors": False,
        "reading_scope": None,
        "selected_file_ids": None,
    }
    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        older = await claude.get_trace_summary(TRACE_ID, Mock(), source="local")
    assert older.data["reading_scope"] is None
    assert older.data["selected_file_ids"] is None

    # Normal run returns reading_scope and selected_file_ids inline with complete=True.
    analyzed["analysis"]["trace_summary"] = {
        "has_errors": False,
        "reading_scope": "selected_files",
        "selected_file_ids": ["file-1", "file-2"],
    }
    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        normal = await claude.get_trace_summary(TRACE_ID, Mock(), source="local")
    assert normal.data["reading_scope"] == "selected_files"
    assert normal.data["selected_file_ids"] == {
        "total_items": 2,
        "items": ["file-1", "file-2"],
        "complete": True,
        "next_call": None,
    }

    # Oversized selected_file_ids list stays bounded and continues via get_trace_view.
    many_ids = [f"file-{index}" for index in range(12)]
    analyzed["analysis"]["trace_summary"] = {
        "has_errors": False,
        "reading_scope": "all_ready_files",
        "selected_file_ids": many_ids,
    }
    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        summary = await claude.get_trace_summary(TRACE_ID, Mock(), source="local")
        assert summary.data["selected_file_ids"]["total_items"] == 12
        assert summary.data["selected_file_ids"]["complete"] is False
        next_call = summary.data["selected_file_ids"]["next_call"]
        assert next_call == {
            "trace_id": TRACE_ID,
            "view_name": "trace_summary",
            "section": "selected_file_ids",
            "offset": claude.TRACE_REVIEW_AGGREGATE_PAGE_SIZE,
            "limit": claude.TRACE_REVIEW_AGGREGATE_PAGE_SIZE,
        }
        replayed = list(summary.data["selected_file_ids"]["items"])
        while next_call is not None:
            page = await claude.get_trace_view(request=Mock(), source="local", **next_call)
            replayed.extend(page.data["page"]["items"])
            next_call = page.data["page"]["next_call"]
        assert replayed == many_ids

    # Malformed values return explicit error dicts.
    analyzed["analysis"]["trace_summary"] = {
        "has_errors": False,
        "reading_scope": 123,
        "selected_file_ids": ["file-1", ""],
    }
    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        bad = await claude.get_trace_summary(TRACE_ID, Mock(), source="local")
    assert bad.data["reading_scope"]["status"] == "error"
    assert bad.data["selected_file_ids"]["status"] == "error"
    assert bad.data["selected_file_ids"]["complete"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["input", "tool_result"])
async def test_large_tool_call_fields_reconstruct_exactly_with_stable_hashes(
    field: Literal["input", "tool_result"],
):
    analyzed = _large_analysis(call_count=1)
    reconstructed, chunks = await _reconstruct_tool_field(analyzed, field)
    expected = serialize_payload(analyzed["analysis"]["tool_calls"]["tool_calls"][0][field])

    assert reconstructed == expected
    assert chunks[-1]["complete"] is True
    assert chunks[-1]["next_call"] is None
    assert {chunk["field_id"] for chunk in chunks} == {f"tool_call:call-0:{field}"}
    assert {chunk["sha256"] for chunk in chunks} == {
        hashlib.sha256(expected.encode("utf-8")).hexdigest()
    }
    assert [(chunk["start"], chunk["end"]) for chunk in chunks] == [
        (index * 2048, min((index + 1) * 2048, len(expected)))
        for index in range(len(chunks))
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "analyzer_field"),
    [("user_query", "user_input"), ("assistant_response", "assistant_response")],
)
async def test_large_conversation_fields_reconstruct_exactly(
    field: Literal["user_query", "assistant_response"],
    analyzer_field: str,
):
    analyzed = _large_analysis(call_count=0)
    expected = analyzed["analysis"]["conversation"][analyzer_field]
    chunks = []
    start = 0
    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        while True:
            response = await claude.get_trace_conversation(
                TRACE_ID,
                Mock(),
                field=field,
                start=start,
                max_chars=1024,
                source="local",
            )
            chunks.append(response.data.chunk)
            if response.data.chunk["complete"]:
                break
            start = response.data.chunk["next_start"]

    assert "".join(chunk["serialized"] for chunk in chunks) == expected
    assert {chunk["field_id"] for chunk in chunks} == {f"conversation:{field}"}
    assert {chunk["sha256"] for chunk in chunks} == {
        hashlib.sha256(expected.encode("utf-8")).hexdigest()
    }


def test_default_exact_chunk_returns_full_text():
    value = "realistic payload text " * 1000
    chunk = claude._exact_text_chunk(
        field_id="conversation:assistant_response",
        field="assistant_response",
        value=value,
        start=0,
        max_chars=None,
        next_call={"field": "assistant_response"},
    )

    assert chunk["returned_char_count"] == len(value)
    assert chunk["serialized"] == value and chunk["complete"]


@pytest.mark.parametrize("value", ["😀" * 10_000, "\\\"quoted\\\\value" * 2000])
def test_default_exact_chunk_preserves_json_escaping(value: str):
    chunk = claude._exact_text_chunk(
        field_id="conversation:assistant_response",
        field="assistant_response",
        value=value,
        start=0,
        max_chars=None,
        next_call={"trace_id": TRACE_ID, "field": "assistant_response"},
    )
    response = _conversation_provider_result(chunk)

    assert chunk["end"] == len(value)
    assert chunk["returned_char_count"] == len(chunk["serialized"])
    assert response["data"]["chunk"]["serialized"] == value
    assert chunk["next_call"] is None


@pytest.mark.asyncio
async def test_conversation_chunks_fit_complete_reduced_provider_envelope(monkeypatch):
    value = "ordinary exact conversation text " * 400
    analyzed = _large_analysis(call_count=0)
    analyzed["analysis"]["conversation"]["assistant_response"] = value
    chunks = []
    start = 0

    with patch("src.api.claude._ensure_trace_analyzed", new=AsyncMock(return_value=analyzed)):
        while True:
            response = await claude.get_trace_conversation(
                TRACE_ID,
                Mock(),
                field="assistant_response",
                start=start,
                max_chars=None,
                source="local",
            )
            provider_result = {
                "status": "success",
                "data": response.data.model_dump(),
                "token_info": response.token_info.model_dump(),
                "error": None,
            }
            assert provider_result["data"]["chunk"]["serialized"] == value
            chunks.append(response.data.chunk)
            if response.data.chunk["complete"]:
                break
            start = response.data.chunk["next_start"]

    assert "".join(chunk["serialized"] for chunk in chunks) == value
    assert all(chunk["returned_char_count"] > 0 for chunk in chunks)


def test_exact_chunk_without_explicit_range_returns_every_character():
    chunk = claude._exact_text_chunk(field_id="conversation:assistant_response", field="assistant_response",
        value="exact text" * 2000, start=0, max_chars=None,
        next_call={"trace_id": TRACE_ID, "field": "assistant_response"},
        )
    assert chunk["serialized"] == "exact text" * 2000
    assert chunk["complete"] is True and chunk["next_call"] is None


def _large_payload_trace() -> dict:
    observations = []
    for index in range(12):
        observations.append(
            {
                "id": f"observation-{index}",
                "name": f"large-observation-{index}",
                "type": "SPAN",
                "startTime": f"2026-08-28T01:00:{index:02d}Z",
                "input": f"observation-input-{index}-" * 800,
                "output": f"observation-output-{index}-" * 800,
            }
        )
    return {
        "domain_envelope_analysis": {"found": False, "summary": {}},
        "raw_trace": {
            "id": TRACE_ID,
            "name": "large payload trace",
            "timestamp": "2026-08-28T01:00:00Z",
            "input": "trace-input-" * 1800,
            "output": "trace-output-" * 1800,
        },
        "observations": observations,
        "scores": [],
        "metadata": {},
    }


@pytest.mark.asyncio
async def test_payload_inventory_page_and_exact_payload_chunks_stay_bounded_and_reconstruct():
    trace_data = _large_payload_trace()
    with patch("src.api.claude.TraceExtractor") as extractor_cls:
        extractor_cls.return_value.extract_complete_trace.return_value = trace_data
        inventory = await claude.get_langfuse_payloads(
            TRACE_ID,
            request=_handler_request(),
            source="local",
            sort="chronological",
            limit=claude.TRACE_REVIEW_PAGE_SIZE,
            offset=0,
            section="payloads",
        )

        payloads = inventory.data["page"]["items"]
        assert len(payloads) == claude.TRACE_REVIEW_AGGREGATE_PAGE_SIZE
        assert all("value" not in payload and "serialized" not in payload for payload in payloads)
        assert inventory.data["page"]["next_offset"] == claude.TRACE_REVIEW_AGGREGATE_PAGE_SIZE
        assert len(json.dumps(inventory.model_dump())) < 12_000

        payload_id = f"trace:{TRACE_ID}:output"
        expected = trace_data["raw_trace"]["output"]
        chunks = []
        start = 0
        while True:
            response = await claude.get_langfuse_payload(
                TRACE_ID,
                request=_handler_request(),
                source="local",
                payload_id=payload_id,
                scope=None,
                observation_id=None,
                field=None,
                start=start,
                max_chars=1024,
            )
            chunk = response.data["payload"]
            chunks.append(chunk)
            if chunk["complete"]:
                break
            assert chunk["next_call"] == {
                "trace_id": TRACE_ID,
                "payload_id": payload_id,
                "start": chunk["end"],
                "max_chars": 1024,
            }
            start = chunk["next_start"]

    assert "".join(chunk["serialized"] for chunk in chunks) == expected
    assert {chunk["sha256"] for chunk in chunks} == {
        hashlib.sha256(expected.encode("utf-8")).hexdigest()
    }
    assert chunks[-1]["complete"] is True
    assert chunks[-1]["next_call"] is None
