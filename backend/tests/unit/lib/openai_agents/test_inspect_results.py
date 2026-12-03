"""Tests for the persisted extraction result inspector."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from src.lib.openai_agents import inspect_results as inspect_results_module
from src.schemas.curation_workspace import CurationExtractionSourceKind
from src.schemas.domain_pack_metadata import (
    DomainPackFieldDefinition,
    DomainPackFieldType,
    DomainPackMetadata,
    DomainPackObjectDefinition,
)


RESULT_ID = "11111111-1111-1111-1111-111111111111"
DOCUMENT_ID = "22222222-2222-2222-2222-222222222222"


class _InspectRecord:
    def __init__(self, **overrides):
        payload = {
            "extraction_result_id": RESULT_ID,
            "document_id": DOCUMENT_ID,
            "adapter_key": "fixture.inspect",
            "agent_key": "fixture_agent",
            "source_kind": CurationExtractionSourceKind.CHAT,
            "origin_session_id": "session-1",
            "trace_id": "trace-1",
            "flow_run_id": None,
            "user_id": "user-1",
            "candidate_count": 1,
            "conversation_summary": "Fixture extraction result.",
            "payload_json": _payload(),
            "created_at": datetime(2026, 6, 13, 12, 0, tzinfo=timezone.utc),
        }
        payload.update(overrides)
        for key, value in payload.items():
            setattr(self, key, value)


def _metadata() -> DomainPackMetadata:
    return DomainPackMetadata(
        pack_id="fixture.inspect",
        display_name="Fixture Inspect Pack",
        version="0.1.0",
        metadata_api_version="1.0.0",
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="Assertion",
                display_name="Assertion",
                metadata={
                    "object_role": "curatable_unit",
                    "supervisor_manifest": {
                        "primary_label_field": "label",
                        "secondary_label_field": "symbol",
                        "summary_fields": ["curie", "taxon"],
                    },
                },
                fields=[
                    DomainPackFieldDefinition(
                        field_path="label",
                        field_type=DomainPackFieldType.STRING,
                        display_name="Label",
                    ),
                    DomainPackFieldDefinition(
                        field_path="symbol",
                        field_type=DomainPackFieldType.STRING,
                        display_name="Symbol",
                    ),
                    DomainPackFieldDefinition(
                        field_path="curie",
                        field_type=DomainPackFieldType.STRING,
                        display_name="Validated CURIE",
                    ),
                    DomainPackFieldDefinition(
                        field_path="taxon",
                        field_type=DomainPackFieldType.STRING,
                        display_name="Taxon",
                    ),
                    DomainPackFieldDefinition(
                        field_path="verified_quote",
                        field_type=DomainPackFieldType.STRING,
                    ),
                ],
            )
        ],
    )


def _payload() -> dict:
    return {
        "envelope_id": "env-inspect",
        "domain_pack_id": "fixture.inspect",
        "status": "validated",
        "extracted_objects": [
            {
                "object_type": "Assertion",
                "object_role": "curatable_unit",
                "pending_ref_id": "assertion-1",
                "status": "validated",
                "payload": {
                    "label": "APOE association",
                    "symbol": "APOE",
                    "curie": "TEST:0001",
                    "taxon": "NCBITaxon:9606",
                    "verified_quote": "This evidence quote must not appear in manifests.",
                },
                "evidence_record_ids": ["evidence-1"],
            }
        ],
        "validation_findings": [
            {
                "severity": "warning",
                "status": "open",
                "message": "Review the mapped identifier.",
                "field_ref": {
                    "object_ref": {
                        "pending_ref_id": "assertion-1",
                        "object_type": "Assertion",
                    },
                    "field_path": "curie",
                },
            }
        ],
        "metadata": {
            "evidence_records": [
                {
                    "evidence_record_id": "evidence-1",
                    "verified_quote": "The paper states APOE is associated with disease.",
                    "page": 4,
                    "section": "Results",
                }
            ]
        },
    }


def _payload_with_objects(object_count: int) -> dict:
    payload = _payload()
    payload["extracted_objects"] = [
        {
            "object_type": "Assertion",
            "object_role": "curatable_unit",
            "pending_ref_id": f"assertion-{index + 1}",
            "status": "validated",
            "payload": {
                "label": f"Assertion {index + 1}",
                "symbol": f"SYM{index + 1}",
                "curie": f"TEST:{index + 1:04d}",
                "taxon": "NCBITaxon:9606",
                "verified_quote": "Hidden quote.",
            },
            "evidence_record_ids": [f"evidence-{index + 1}"],
        }
        for index in range(object_count)
    ]
    payload["validation_findings"] = []
    payload["metadata"] = {"evidence_records": []}
    return payload


def _payload_with_values(
    *,
    label: str,
    symbol: str,
    quote: str,
    evidence_id: str = "evidence-1",
) -> dict:
    payload = deepcopy(_payload())
    obj = payload["extracted_objects"][0]
    obj["pending_ref_id"] = f"assertion-{symbol.lower()}"
    obj["payload"]["label"] = label
    obj["payload"]["symbol"] = symbol
    obj["evidence_record_ids"] = [evidence_id]
    payload["validation_findings"][0]["field_ref"]["object_ref"] = {
        "pending_ref_id": obj["pending_ref_id"],
        "object_type": "Assertion",
    }
    payload["metadata"]["evidence_records"] = [
        {
            "evidence_record_id": evidence_id,
            "verified_quote": quote,
            "page": 7,
            "section": "Results",
        }
    ]
    return payload


@pytest.fixture(autouse=True)
def _patch_context(monkeypatch):
    monkeypatch.setattr(inspect_results_module, "get_current_session_id", lambda: "session-1")
    monkeypatch.setattr(inspect_results_module, "get_current_user_id", lambda: "user-1")
    monkeypatch.setattr(
        inspect_results_module.document_state,
        "get_document",
        lambda _user_id: {"id": DOCUMENT_ID},
    )
    monkeypatch.setattr(
        "src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id",
        lambda domain_pack_id: _metadata()
        if domain_pack_id == "fixture.inspect"
        else None,
    )


def _patch_records(monkeypatch, records):
    monkeypatch.setattr(
        inspect_results_module,
        "list_extraction_results",
        lambda **_kwargs: list(records),
    )


@pytest.mark.asyncio
async def test_inspect_results_help_uses_canonical_result_refs_only():
    payload = json.loads(await inspect_results_module.inspect_results(action="help"))

    assert payload["status"] == "ok"
    assert payload["result_ref_format"] == "extraction-result:<uuid> or validator-result:<uuid>"
    assert "current-turn" not in json.dumps(payload)
    assert "current_chat" not in json.dumps(payload)


@pytest.mark.asyncio
async def test_inspect_results_summary_uses_manifest_without_evidence_text(monkeypatch):
    _patch_records(monkeypatch, [_InspectRecord()])

    summary = json.loads(await inspect_results_module.inspect_results(action="summary"))
    objects = json.loads(
        await inspect_results_module.inspect_results(
            action="objects", result_ref=f"extraction-result:{RESULT_ID}"
        )
    )

    assert summary["status"] == "ok"
    assert summary["result_ref"] == f"extraction-result:{RESULT_ID}"
    assert summary["inventory"]["object_count"] == 1
    assert summary["inventory"]["objects_by_validation_state"] == {
        "open": 1, "resolved": 0, "none": 0,
    }
    assert objects["objects"][0]["display_label"] == "APOE association"
    assert objects["objects"][0]["fields"] == {
        "curie": "TEST:0001",
        "taxon": "NCBITaxon:9606",
    }
    assert objects["field_labels"] == {"curie": "Validated CURIE", "taxon": "Taxon"}
    for payload in (summary, objects):
        serialized = json.dumps(payload)
        assert "This evidence quote must not appear" not in serialized
        assert "paper states APOE" not in serialized


@pytest.mark.asyncio
async def test_inspect_results_rejects_raw_uuid_and_transient_refs(monkeypatch):
    def _unexpected_list(**_kwargs):
        raise AssertionError("result lookup should not run for invalid refs")

    monkeypatch.setattr(inspect_results_module, "list_extraction_results", _unexpected_list)

    raw_uuid = json.loads(
        await inspect_results_module.inspect_results(
            action="summary",
            result_ref=RESULT_ID,
        )
    )
    transient = json.loads(
        await inspect_results_module.inspect_results(
            action="summary",
            result_ref="current-turn:1",
        )
    )

    assert raw_uuid["error_code"] == "raw_uuid_result_ref"
    assert transient["error_code"] == "invalid_result_ref"


@pytest.mark.asyncio
async def test_inspect_results_result_ref_defaults_to_current_chat(monkeypatch):
    cross_session_record = _InspectRecord(origin_session_id="other-session")

    def _list_records(**kwargs):
        if kwargs == {"user_id": "user-1"}:
            return [cross_session_record]
        return []

    monkeypatch.setattr(inspect_results_module, "list_extraction_results", _list_records)

    default_lookup = json.loads(
        await inspect_results_module.inspect_results(
            action="summary",
            result_ref=f"extraction-result:{RESULT_ID}",
        )
    )
    explicit_all_authorized = json.loads(
        await inspect_results_module.inspect_results(
            action="summary",
            target="all_authorized",
            result_ref=f"extraction-result:{RESULT_ID}",
        )
    )

    assert default_lookup["status"] == "no_context"
    assert explicit_all_authorized["status"] == "ok"


@pytest.mark.asyncio
async def test_inspect_results_flow_run_target_requires_flow_run_id(monkeypatch):
    def _unexpected_list(**_kwargs):
        raise AssertionError("flow_run lookup should not run without flow_run_id")

    monkeypatch.setattr(inspect_results_module, "list_extraction_results", _unexpected_list)

    payload = json.loads(
        await inspect_results_module.inspect_results(
            action="list",
            target="flow_run",
        )
    )

    assert payload["error_code"] == "flow_run_required"


@pytest.mark.asyncio
async def test_inspect_results_field_requires_yaml_manifest_field(monkeypatch):
    _patch_records(monkeypatch, [_InspectRecord()])

    visible = json.loads(
        await inspect_results_module.inspect_results(
            action="field",
            result_ref=f"extraction-result:{RESULT_ID}",
            object_ref="assertion-1",
            field_path="curie",
        )
    )
    evidence_path = json.loads(
        await inspect_results_module.inspect_results(
            action="field",
            result_ref=f"extraction-result:{RESULT_ID}",
            object_ref="assertion-1",
            field_path="verified_quote",
        )
    )
    hidden = json.loads(
        await inspect_results_module.inspect_results(
            action="field",
            result_ref=f"extraction-result:{RESULT_ID}",
            object_ref="assertion-1",
            field_path="not_declared",
        )
    )

    assert visible["status"] == "ok"
    assert visible["value"] == "TEST:0001"
    assert evidence_path["error_code"] == "evidence_path_requires_evidence_action"
    assert hidden["error_code"] == "field_not_supervisor_visible"


@pytest.mark.asyncio
async def test_inspect_results_objects_preserves_manifest_pages_above_list_limit(monkeypatch):
    _patch_records(
        monkeypatch,
        [_InspectRecord(payload_json=_payload_with_objects(25))],
    )

    response = await inspect_results_module.inspect_results(
        action="objects",
        result_ref=f"extraction-result:{RESULT_ID}",
        limit=25,
    )

    payload = json.loads(response)
    assert payload["status"] == "ok"
    assert len(payload["objects"]) == 25
    assert payload["next_cursor"] is None
    assert "truncated_count" not in json.dumps(payload["objects"])
    assert "Hidden quote" not in json.dumps(payload["objects"])


@pytest.mark.asyncio
async def test_inspect_results_evidence_inventory_hides_text_until_object_ref(monkeypatch):
    _patch_records(monkeypatch, [_InspectRecord()])

    inventory = json.loads(
        await inspect_results_module.inspect_results(
            action="evidence",
            result_ref=f"extraction-result:{RESULT_ID}",
        )
    )
    evidence = json.loads(
        await inspect_results_module.inspect_results(
            action="evidence",
            result_ref=f"extraction-result:{RESULT_ID}",
            object_ref="assertion-1",
        )
    )

    assert inventory["status"] == "ok"
    assert inventory["evidence_inventory"] == [
        {
            "object_ref": "assertion-1",
            "object_type": "Assertion",
            "status": "validated",
            "evidence_count": 1,
        }
    ]
    assert "paper states APOE" not in json.dumps(inventory)
    assert evidence["status"] == "ok"
    assert evidence["evidence"] == [
        {
            "index": 0,
            "evidence_record_id": "evidence-1",
            "page": 4,
            "section": "Results",
            "verified_quote": "The paper states APOE is associated with disease.",
        }
    ]


@pytest.mark.asyncio
async def test_inspect_results_search_returns_bounded_prior_evidence_matches(monkeypatch):
    older_id = "33333333-3333-3333-3333-333333333333"
    newer_id = "44444444-4444-4444-4444-444444444444"
    captured_calls = []

    older_record = _InspectRecord(
        extraction_result_id=older_id,
        payload_json=_payload_with_values(
            label="Endogenous tumor observation",
            symbol="TUM",
            quote="Endogenous tumor cells were retained for downstream analysis.",
            evidence_id="evidence-old",
        ),
        created_at=datetime(2026, 6, 13, 12, 0, tzinfo=timezone.utc),
    )
    newer_record = _InspectRecord(
        extraction_result_id=newer_id,
        payload_json=_payload_with_values(
            label="Unrelated control observation",
            symbol="CTRL",
            quote="Control tissue was not scored as tumor evidence.",
            evidence_id="evidence-new",
        ),
        created_at=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )

    def _list_records(**kwargs):
        captured_calls.append(kwargs)
        return [older_record, newer_record]

    monkeypatch.setattr(inspect_results_module, "list_extraction_results", _list_records)

    response = await inspect_results_module.inspect_results(
        action="search",
        target="current_document",
        query="endogenous tumor",
        limit=1,
    )

    payload = json.loads(response)
    assert payload["status"] == "ok"
    assert payload["action"] == "search"
    assert payload["target"] == "current_document"
    assert payload["query"] == "endogenous tumor"
    assert payload["total_count"] == 2
    assert payload["truncated"] is True
    assert payload["next_cursor"] == "1"
    assert captured_calls == [{"document_id": DOCUMENT_ID, "user_id": "user-1"}]
    first_match = payload["matches"][0]
    assert first_match["result_ref"] == f"extraction-result:{older_id}"
    assert first_match["extraction_result_id"] == older_id
    assert first_match["object_ref"] == "assertion-tum"
    assert first_match["adapter_key"] == "fixture.inspect"
    assert first_match["agent_key"] == "fixture_agent"
    assert first_match["document_id"] == DOCUMENT_ID
    assert first_match["created_at"] == "2026-06-13T12:00:00+00:00"
    assert first_match["match_type"] in {"evidence_text", "manifest_field"}
    assert "Endogenous tumor" in first_match["snippet"]


@pytest.mark.asyncio
async def test_inspect_results_search_without_query_browses_object_previews(monkeypatch):
    _patch_records(monkeypatch, [_InspectRecord()])

    response = await inspect_results_module.inspect_results(
        action="search",
        target="this_chat",
    )

    payload = json.loads(response)
    assert payload["status"] == "ok"
    assert payload["query"] is None
    assert payload["total_count"] == 1
    assert payload["matches"][0]["result_ref"] == f"extraction-result:{RESULT_ID}"
    assert payload["matches"][0]["match_type"] == "object_preview"
    assert "label: APOE association" in payload["matches"][0]["snippet"]
    assert "paper states APOE" not in json.dumps(payload)


@pytest.mark.asyncio
async def test_inspect_results_search_empty_scope_returns_empty_match_set(monkeypatch):
    _patch_records(monkeypatch, [])

    response = await inspect_results_module.inspect_results(
        action="search",
        target="this_chat",
        query="endogenous tumor",
    )

    payload = json.loads(response)
    assert payload["status"] == "ok"
    assert payload["action"] == "search"
    assert payload["target"] == "this_chat"
    assert payload["query"] == "endogenous tumor"
    assert payload["matches"] == []
    assert payload["total_count"] == 0
    assert payload["truncated"] is False
    assert payload["next_cursor"] is None


@pytest.mark.asyncio
async def test_inspect_results_search_latest_targets_newest_result_only(monkeypatch):
    older_record = _InspectRecord(
        extraction_result_id="55555555-5555-5555-5555-555555555555",
        payload_json=_payload_with_values(
            label="Older shared tumor observation",
            symbol="OLD",
            quote="Shared tumor evidence from the older run.",
        ),
        created_at=datetime(2026, 6, 13, 12, 0, tzinfo=timezone.utc),
    )
    newer_record = _InspectRecord(
        extraction_result_id="66666666-6666-6666-6666-666666666666",
        payload_json=_payload_with_values(
            label="Newer shared tumor observation",
            symbol="NEW",
            quote="Shared tumor evidence from the newer run.",
        ),
        created_at=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
    )
    _patch_records(monkeypatch, [older_record, newer_record])

    response = await inspect_results_module.inspect_results(
        action="search",
        target="latest",
        query="shared tumor",
    )

    payload = json.loads(response)
    assert payload["status"] == "ok"
    assert payload["matches"]
    assert {
        match["extraction_result_id"]
        for match in payload["matches"]
    } == {"66666666-6666-6666-6666-666666666666"}


def _payload_with_mixed_findings() -> dict:
    payload = _payload()
    payload["validation_findings"] = [
        {
            "severity": "warning",
            "status": "open",
            "message": "Review the mapped identifier.",
            "field_ref": {
                "object_ref": {
                    "pending_ref_id": "assertion-1",
                    "object_type": "Assertion",
                },
                "field_path": "curie",
            },
        },
        {
            "severity": "error",
            "status": "open",
            "message": "Identifier did not resolve.",
            "object_ref": {
                "pending_ref_id": "assertion-1",
                "object_type": "Assertion",
            },
        },
        {
            "severity": "blocker",
            "status": "open",
            "message": "Required field is missing.",
            "object_ref": {
                "pending_ref_id": "assertion-1",
                "object_type": "Assertion",
            },
        },
        {
            "severity": "info",
            "status": "resolved",
            "message": "Identifier resolved cleanly.",
            "object_ref": {
                "pending_ref_id": "assertion-1",
                "object_type": "Assertion",
            },
        },
    ]
    return payload


@pytest.mark.asyncio
async def test_inspect_results_list_splits_validation_warning_and_error_counts(monkeypatch):
    _patch_records(
        monkeypatch,
        [_InspectRecord(payload_json=_payload_with_mixed_findings())],
    )

    response = await inspect_results_module.inspect_results(action="list")

    payload = json.loads(response)
    assert payload["status"] == "ok"
    assert len(payload["results"]) == 1
    summary = payload["results"][0]
    # warning severity -> warnings; error + blocker -> errors; info is ignored.
    assert summary["validation_warning_count"] == 1
    assert summary["validation_error_count"] == 2
    # The old single combined count is no longer emitted.
    assert "validation_finding_count" not in summary


@pytest.mark.asyncio
async def test_inspect_results_validation_filters_by_object_and_field(monkeypatch):
    _patch_records(monkeypatch, [_InspectRecord()])

    response = await inspect_results_module.inspect_results(
        action="validation",
        result_ref=f"extraction-result:{RESULT_ID}",
        object_ref="assertion-1",
        field_path="curie",
    )

    payload = json.loads(response)
    assert payload["status"] == "ok"
    assert payload["finding_count"] == 1
    assert payload["validation_findings"][0]["field_path"] == "curie"
    assert payload["validation_findings"][0]["message"] == "Review the mapped identifier."


@pytest.mark.asyncio
async def test_canonical_extraction_metadata_evidence_is_resolved(monkeypatch):
    payload = _payload()
    evidence = payload['metadata'].pop('evidence_records')
    payload['metadata']['extraction_metadata'] = {'evidence_records': evidence}
    payload['extracted_objects'][0]['payload'].pop('verified_quote')
    _patch_records(monkeypatch, [_InspectRecord(payload_json=payload)])
    captures = []
    monkeypatch.setattr(inspect_results_module, 'report_runtime_exception', lambda *a, **k: captures.append(k))
    result = json.loads(await inspect_results_module.inspect_results(action='evidence', object_ref='assertion-1'))
    assert result['status'] == 'ok'
    assert result['evidence'][0]['verified_quote'] == evidence[0]['verified_quote']
    assert not captures


@pytest.mark.asyncio
async def test_unresolved_evidence_reports_honest_error_and_sanitized_capture(monkeypatch):
    payload = _payload()
    payload['metadata'] = {}
    payload['extracted_objects'][0]['payload'].pop('verified_quote')
    _patch_records(monkeypatch, [_InspectRecord(payload_json=payload)])
    captures = []
    monkeypatch.setattr(inspect_results_module, 'report_runtime_exception', lambda *a, **k: captures.append(k))
    result = json.loads(await inspect_results_module.inspect_results(action='evidence', object_ref='assertion-1'))
    assert result['status'] == 'error'
    assert result['error_code'] == 'evidence_unavailable'
    assert captures[0]['operation'] == 'evidence_resolution_failed'
    assert captures[0]['context'] == {'extraction_result_id': RESULT_ID, 'requested_evidence_count': 1, 'missing_evidence_count': 1}


@pytest.mark.asyncio
async def test_custom_detail_navigation_preserves_parts_and_complete_text(monkeypatch):
    payload = _payload()
    payload['domain_pack_id'] = 'generic'
    text = 'first line\n second line\tend'
    payload['extracted_objects'][0]['payload']['attributes'] = {'source': {'name': text, 'number': 0, 'known': False, 'unknown': None}, 'names': ['A', 'B']}
    _patch_records(monkeypatch, [_InspectRecord(payload_json=payload)])
    # Below the 27-char text (withheld) but above the refs and paths passed in,
    # which share this limit as caller input.
    monkeypatch.setattr(inspect_results_module, '_FIELD_TEXT_LIMIT', 24)
    async def read(**kw):
        return json.loads(await inspect_results_module.inspect_results(action='details', object_ref='assertion-1', **kw))
    root = await read(limit=1)
    assert root['entries'][0]['field_path'] == 'attributes.source'
    assert root['next_cursor'] == '1'
    assert (await read(limit=1, cursor='1'))['entries'][0]['kind'] == 'list'
    parts = await read(field_path='attributes.source')
    assert [e['value'] for e in parts['entries'][1:]] == [0, False, None]
    # Longer than the inline allowance: withheld with an exact read call.
    assert parts['entries'][0]['value']['withheld'] is True
    whole = await read(field_path='attributes.source.name')
    assert whole['value'] == text
    assert whole['complete'] is True
    assert (await read(field_path='attributes.names[1]'))['value'] == 'B'
    monkeypatch.setattr(inspect_results_module, '_FIELD_TEXT_LIMIT', 1000)
    assert (await read(field_path='metadata'))['status'] == 'error'
    assert (await read(field_path='attributes.absent'))['error_code'] == 'field_not_found'


@pytest.mark.asyncio
async def test_evidence_pages_isolate_objects_and_report_only_missing_page(monkeypatch):
    payload = _payload()
    first = payload['extracted_objects'][0]
    first['payload'].pop('verified_quote')
    second = deepcopy(first)
    second['pending_ref_id'] = 'assertion-2'
    second['evidence_record_ids'] = ['evidence-2']
    payload['extracted_objects'].append(second)
    # Both objects' quotes live in the same canonical inventory. Only the
    # requested object's references may be exposed, even across pagination.
    base = payload['metadata'].pop('evidence_records')[0]
    second_quote = {**base, 'evidence_record_id': 'evidence-2', 'verified_quote': 'OTHER OBJECT'}
    payload['metadata']['extraction_metadata'] = {'evidence_records': [base, second_quote]}
    first['evidence_record_ids'].append('missing')
    _patch_records(monkeypatch, [_InspectRecord(payload_json=payload)])
    captures = []
    monkeypatch.setattr(inspect_results_module, 'report_runtime_exception', lambda *a, **k: captures.append(k))
    good = json.loads(await inspect_results_module.inspect_results(action='evidence', object_ref='assertion-1', limit=1))
    assert good['status'] == 'ok'
    assert good['next_cursor'] == '1'
    assert 'OTHER OBJECT' not in json.dumps(good)
    assert not captures
    bad = json.loads(await inspect_results_module.inspect_results(action='evidence', object_ref='assertion-1', limit=1, cursor=good['next_cursor']))
    assert bad['error_code'] == 'evidence_unavailable'
    assert len(captures) == 1
    first['evidence_record_ids'] = []
    empty = json.loads(await inspect_results_module.inspect_results(action='evidence', object_ref='assertion-1'))
    assert empty['status'] == 'ok'
    assert empty['evidence'] == []
    assert len(captures) == 1


@pytest.mark.asyncio
async def test_details_preserves_existing_authorization_and_domain_boundaries(monkeypatch):
    _patch_records(monkeypatch, [])
    unavailable = json.loads(await inspect_results_module.inspect_results(action='details', object_ref='assertion-1'))
    assert unavailable['status'] == 'no_context'
    _patch_records(monkeypatch, [_InspectRecord()])
    denied = json.loads(await inspect_results_module.inspect_results(action='details', object_ref='assertion-1'))
    assert denied['error_code'] == 'field_not_supervisor_visible'


def _resolvable_metadata() -> DomainPackMetadata:
    return DomainPackMetadata(
        pack_id="fixture.inspect",
        display_name="Fixture Inspect Pack",
        version="0.1.0",
        metadata_api_version="1.0.0",
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="Assertion",
                display_name="Assertion",
                metadata={
                    "object_role": "curatable_unit",
                    "supervisor_manifest": {"primary_label_field": "label", "summary_fields": ["gene.curie"]},
                },
                fields=[
                    DomainPackFieldDefinition(field_path="label", field_type=DomainPackFieldType.STRING),
                    DomainPackFieldDefinition(
                        field_path="gene", field_type=DomainPackFieldType.OBJECT,
                        metadata={"display": {"label": "name", "id": "curie", "mention": "mention"}},
                    ),
                    DomainPackFieldDefinition(field_path="gene.curie", field_type=DomainPackFieldType.STRING,
                                              display_name="Gene CURIE"),
                    DomainPackFieldDefinition(field_path="gene.name", field_type=DomainPackFieldType.STRING),
                ],
            )
        ],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("events", "shown"), [
    ([], None),  # stored before the contract, never verified: no identity to show
    ([{"materialized_field_paths": ["gene.curie"]}], "G:1"),  # a validator wrote it
])
async def test_supervisor_objects_read_values_like_exports(monkeypatch, events, shown):
    """ALL-1283 review M7: the legacy rule and validator coverage apply to supervisor views."""

    monkeypatch.setattr(
        "src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id",
        lambda domain_pack_id: _resolvable_metadata() if domain_pack_id == "fixture.inspect" else None,
    )
    payload = _payload()
    payload["validation_findings"] = []
    obj = payload["extracted_objects"][0]
    obj["payload"] = {"label": "APOE association", "gene": {"curie": "G:1", "name": "unc-54"}}
    obj["metadata"] = {"validator_resolved_value_materialization": events}
    _patch_records(monkeypatch, [_InspectRecord(payload_json=payload)])

    objects = json.loads(await inspect_results_module.inspect_results(
        action="objects", result_ref=f"extraction-result:{RESULT_ID}"))

    assert objects["objects"][0]["fields"].get("gene.curie") == shown


@pytest.mark.asyncio
async def test_saved_explanation_is_discoverable_and_exactly_readable(monkeypatch):
    explanation = "  No eligible disease annotations. αβ\n" + "Exclusion and uncertainty. " * 10000
    payload = _payload()
    payload["specialist_explanation"] = explanation
    _patch_records(monkeypatch, [_InspectRecord(payload_json=payload)])
    summary = json.loads(await inspect_results_module.inspect_results(action="summary"))
    call = summary["specialist_explanation"]["read"]
    chunks = []
    while call is not None:
        response = json.loads(await inspect_results_module.inspect_results(**call))
        assert response["status"] == "ok"
        if "value" in response:
            chunks.append(response["value"])
        else:
            chunks.append(response["detail"]["content"])
        call = response.get("next_call")
    assert "".join(chunks) == explanation


@pytest.mark.asyncio
async def test_completed_scope_search_does_not_expose_same_session_other_run(monkeypatch):
    from src.lib.openai_agents import result_inspection_views as views
    allowed = _InspectRecord(flow_run_id="run-1")
    foreign = _InspectRecord(extraction_result_id="33333333-3333-3333-3333-333333333333", flow_run_id="run-2")
    _patch_records(monkeypatch, [allowed, foreign])
    monkeypatch.setattr(views, "readable_document_ids", lambda records, **kw: {DOCUMENT_ID})
    ref = f"extraction-result:{RESULT_ID}"
    scope = {ref: {"user_id": "user-1", "origin_session_id": "session-1", "document_id": DOCUMENT_ID, "flow_run_id": "run-1"}}
    response = json.loads(await inspect_results_module.inspect_results(action="list", target="this_chat", authorized_refs=scope))
    assert [row["result_ref"] for row in response["results"]] == [ref]
    rejected = json.loads(await inspect_results_module.inspect_results(action="summary", result_ref="extraction-result:33333333-3333-3333-3333-333333333333", authorized_refs=scope))
    assert rejected["error_code"] == "unauthorized_bound_ref"
    for key in scope[ref]:
        bad_scope = {ref: {**scope[ref], key: "foreign"}}
        denied = json.loads(await inspect_results_module.inspect_results(action="summary", result_ref=ref, authorized_refs=bad_scope))
        assert denied["error_code"] == "no_context"
    monkeypatch.setattr(views, "readable_document_ids", lambda *args, **kw: set())
    revoked = json.loads(await inspect_results_module.inspect_results(action="summary", result_ref=ref, authorized_refs=scope))
    assert revoked["error_code"] == "no_context"


@pytest.mark.asyncio
async def test_post_validation_view_is_explicit_and_exact_with_pinned_reads(monkeypatch):
    from unittest.mock import MagicMock
    from src.lib.openai_agents import result_inspection_views as views
    from src.lib.validation_history import checkpoints
    from src.models.sql.validation_history import ValidationCheckpoint

    original = vars(_InspectRecord())
    original["payload_json"]["specialist_explanation"] = "Original extractor explanation"
    original["metadata"] = {"inspection_checkpoint": {"envelope_id": "saved-envelope", "revision": 2}}
    validated = deepcopy(original["payload_json"])
    validated["specialist_explanation"] = "Validated checkpoint explanation"

    def checkpoint(revision, body_sha):
        return ValidationCheckpoint(
            envelope_id="saved-envelope", revision=revision, body_sha=body_sha,
            source_extraction_result_id=RESULT_ID, document_id=DOCUMENT_ID,
        )

    rows = {("saved-envelope", 2): checkpoint(2, "saved-body")}
    bodies = {"saved-body": validated}
    db = MagicMock()
    db.__enter__.return_value = db

    def get_checkpoint(model, key):
        assert model is ValidationCheckpoint
        return rows.get(key)

    db.get.side_effect = get_checkpoint
    monkeypatch.setattr(checkpoints, "read_checkpoint_body", lambda session, sha: bodies[sha])
    monkeypatch.setattr(views, "SessionLocal", lambda: db)
    monkeypatch.setattr(views, "readable_document_ids", lambda *args, **kw: {DOCUMENT_ID})
    _patch_records(monkeypatch, [original])
    ref = f"extraction-result:{RESULT_ID}"
    source = json.loads(await inspect_results_module.inspect_results(action="explanation", result_ref=ref))
    result = json.loads(await inspect_results_module.inspect_results(action="explanation", result_ref=ref, result_view="post_validation"))
    assert result["value"] == validated["specialist_explanation"]
    assert source["value"] == original["payload_json"]["specialist_explanation"]
    assert result["result_view"] == "post_validation"
    assert result["envelope_revision"] == 2
    page = json.loads(await inspect_results_module.inspect_results(action="objects", result_ref=ref, result_view="post_validation", limit=1))
    assert page["result_view"] == "post_validation"
    rows[("saved-envelope", 3)] = checkpoint(3, "newer-body")
    bodies["newer-body"] = {**validated, "specialist_explanation": "Newer checkpoint explanation"}
    stale = json.loads(await inspect_results_module.inspect_results(action="explanation", result_ref=ref, result_view="post_validation", envelope_revision=2))
    assert stale["value"] == validated["specialist_explanation"]
    assert original["payload_json"] != validated


@pytest.mark.asyncio
async def test_missing_post_validation_never_substitutes_original(monkeypatch):
    _patch_records(monkeypatch, [vars(_InspectRecord())])
    response = json.loads(await inspect_results_module.inspect_results(action="summary", result_ref=f"extraction-result:{RESULT_ID}", result_view="post_validation"))
    assert response["error_code"] == "result_view_unavailable"


def test_shared_tool_schema_and_description_support_both_views():
    from src.lib.openai_agents.result_inspection_tool import make_result_inspection_tool
    chat = make_result_inspection_tool()
    flow = make_result_inspection_tool(scope_provider=lambda: {})
    assert chat.params_json_schema == flow.params_json_schema
    assert chat.description == flow.description
    assert "result_view" in chat.params_json_schema["properties"]
    assert "envelope_revision" in chat.params_json_schema["properties"]
    assert "authorized_refs" not in chat.params_json_schema["properties"]


@pytest.mark.asyncio
async def test_checkpoint_store_failure_is_reported_without_sensitive_response(monkeypatch, caplog):
    from src.lib.openai_agents import result_inspection_views as views
    _patch_records(monkeypatch, [vars(_InspectRecord())])
    failure = RuntimeError("fake-secret-document-content")
    def fail(*args, **kwargs):
        raise failure
    monkeypatch.setattr(views, "validation_view", fail)
    reports = []
    monkeypatch.setattr(inspect_results_module, "report_runtime_exception", lambda exc, **kw: reports.append((exc, kw)))
    response = await inspect_results_module.inspect_results(action="summary", result_ref=f"extraction-result:{RESULT_ID}", result_view="post_validation")
    assert json.loads(response)["error_code"] == "inspection_failed"
    assert "fake-secret" not in response
    assert str(failure) not in caplog.text
    warning, = [r for r in caplog.records if r.getMessage() == "Saved result inspection failed"]
    assert warning.exc_info is None
    assert warning.error_type == "RuntimeError"
    assert warning.sentry_skip_event is True
    assert len(reports) == 1
    assert "fake-secret" not in str(reports[0][0])
    assert reports[0][0].__cause__ is None
    assert reports[0][0].__context__ is None
    assert "fake-secret" not in json.dumps(reports[0][1])


@pytest.mark.asyncio
async def test_search_retains_supported_matches_alongside_legacy_list_payload(monkeypatch):
    _patch_records(monkeypatch, [
        _InspectRecord(),
        _InspectRecord(extraction_result_id="33333333-3333-3333-3333-333333333333", payload_json=[{"legacy": "payload"}]),
    ])
    response = json.loads(await inspect_results_module.inspect_results(action="search", target="this_chat"))
    assert response["status"] == "ok"
    assert response["matches"]
    assert response["unsupported_result_count"] == 1


@pytest.mark.asyncio
async def test_latest_missing_version_never_selects_an_older_extraction(monkeypatch):
    from src.lib.openai_agents import result_inspection_views as views
    latest = vars(_InspectRecord(created_at=datetime(2026, 10, 22, tzinfo=timezone.utc)))
    older = vars(_InspectRecord(extraction_result_id="33333333-3333-3333-3333-333333333333"))
    _patch_records(monkeypatch, [older, latest])
    def resolve(record, **kwargs):
        assert record["extraction_result_id"] == RESULT_ID, "Must not substitute the older result"
        raise views.InspectionViewUnavailable("Newest checkpoint unavailable")
    monkeypatch.setattr(views, "validation_view", resolve)
    response = json.loads(await inspect_results_module.inspect_results(action="summary", result_view="post_validation"))
    assert response["error_code"] == "result_view_unavailable"
    search = json.loads(await inspect_results_module.inspect_results(action="search", result_view="post_validation"))
    assert search["matches"] == []
    assert len(search["unavailable_views"]) == 1


@pytest.mark.asyncio
async def test_flow_capability_ignores_unrelated_metadata_but_pins_validation_view(monkeypatch):
    from src.lib.openai_agents import result_inspection_views as views
    record = _InspectRecord(metadata={"idempotency_key": "step-key", "flow_step_key": "step-1", "later_link": "new"})
    _patch_records(monkeypatch, [record])
    monkeypatch.setattr(views, "readable_document_ids", lambda *a, **kw: {DOCUMENT_ID})
    ref = f"extraction-result:{RESULT_ID}"
    scope = {ref: {"metadata": {"idempotency_key": "step-key", "flow_step_key": "step-1"},
                   "post_validation_checkpoint": {"envelope_id": "checkpoint", "revision": 2}}}
    original = json.loads(await inspect_results_module.inspect_results(action="summary", result_ref=ref, authorized_refs=scope))
    assert original["status"] == "ok"
    unavailable = json.loads(await inspect_results_module.inspect_results(action="summary", result_ref=ref, result_view="post_validation", authorized_refs=scope))
    assert unavailable["error_code"] == "result_view_unavailable"


@pytest.mark.asyncio
async def test_conflicting_evidence_reports_integrity_conflict_not_load_failure(monkeypatch):
    payload = _payload()
    original = payload['metadata']['evidence_records'][0]
    payload['metadata']['evidence_records'].append({**original, 'verified_quote': 'Conflicting source'})
    _patch_records(monkeypatch, [_InspectRecord(payload_json=payload)])
    captures = []
    monkeypatch.setattr(inspect_results_module, 'report_runtime_exception', lambda *a, **k: captures.append(k))
    result = json.loads(await inspect_results_module.inspect_results(action='evidence', object_ref='assertion-1'))
    assert result['error_code'] == 'evidence_conflict'
    assert result['conflicting_evidence_count'] == 1
    assert captures[0]['operation'] == 'evidence_integrity_conflict'
    assert 'Conflicting source' not in str(captures)


@pytest.mark.asyncio
async def test_search_builds_one_evidence_index_for_all_objects(monkeypatch):
    payload = _payload()
    second = deepcopy(payload['extracted_objects'][0])
    second['pending_ref_id'] = 'assertion-2'
    payload['extracted_objects'].append(second)
    _patch_records(monkeypatch, [_InspectRecord(payload_json=payload)])
    build = inspect_results_module._envelope_evidence_snapshot
    calls = []
    def counted(envelope):
        calls.append(envelope.envelope_id)
        return build(envelope)
    monkeypatch.setattr(inspect_results_module, '_envelope_evidence_snapshot', counted)
    response = json.loads(await inspect_results_module.inspect_results(action='search', query='gene'))
    assert response['status'] == 'ok'
    assert len(calls) == 1
