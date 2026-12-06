"""Atomic selected-source changes retain baseline and stale only affected inputs."""
import json
from copy import deepcopy
from uuid import uuid4

import pytest
from sqlalchemy import select

from src.lib.validation_history import store, selections
from src.lib.validation_review import admission, extraction_scheduling, extraction_results, source_selection, work
from src.lib.validation_review.decisions import ReviewContext
from src.models.sql.validation_history import ValidationFact
from tests.integration.persistence.test_chat_review_adapter import planned as planned, scope as scope, migrated as migrated
from tests.integration.persistence.test_extraction_followup_admission import request_args


def retained_proposal(item, *, merge=False, transport=False):
    entry = item.plan.envelope.extracted_objects[0]
    refs = entry.metadata["validation_history"]
    ids = refs["elements"]["evidence_code_curies"]
    values = ["eco:new"] if merge else ["eco:new", "eco:2"]
    relationships = ([{"item_key": "merged", "predecessor_ids": ids, "relationship": "merge", "reason": "Same reported assertion"}]
        if merge else [{"item_key": "revised", "predecessor_ids": ids[:1], "relationship": "revise", "reason": "New evidence"},
            {"item_key": "unchanged", "predecessor_ids": ids[1:], "relationship": "retain", "reason": "Still supported"}])
    return retain_list_proposal(item, values, relationships, transport=transport)


def retain_list_proposal(item, values, relationships, *, retired=(), new_evidence=(), transport=False):
    args = request_args(item)
    refs = item.plan.envelope.extracted_objects[0].metadata["validation_history"]
    context = ReviewContext(item.scope, item.ep, "supervisor")
    wid = extraction_scheduling.request(context, **args)
    claim = work.claim(item.scope, wid)
    assert claim is not None
    work.mark_submitted(item.scope, wid, claim["lease_token"])
    result = {"entries": [{"entry_id": refs["target_id"], "outcome": "proposed_correction",
        "assessment": "The Methods clarify the entry", "remaining_uncertainty": "", "evidence_record_ids": [],
        "proposed_values": [{"field_path": "evidence_code_curies", "value": values, "evidence_record_ids": [e["evidence_record_id"] for e in new_evidence],
            "collection_mappings": [{"collection_path": "evidence_code_curies",
                "source_collection_id": refs["fields"]["evidence_code_curies"], "items": relationships,
                "retired_item_ids": retired, "retirement_reason": "Removed by correction" if retired else ""}]}]}]}
    if transport:
        from src.schemas.validation_followup import TargetedFollowupTransport
        proposed = result["entries"][0]["proposed_values"][0]
        proposed["value_json"] = json.dumps(proposed.pop("value"))
        result = TargetedFollowupTransport.model_validate(result).decode()
    result = extraction_results.retain(item.scope, wid, claim["lease_token"], result, evidence_records=new_evidence)
    work.finish(item.scope, wid, claim["lease_token"], outcome=result)
    return context, result["contributions"][0]


_INDEXED_RECORDS = [
    {"evidence_record_id": "first", "field_path": "evidence_code_curies[0]", "verified_quote": "Quote A"},
    {"evidence_record_id": "second", "field_paths": ["evidence_code_curies[1]"], "verified_quote": "Quote B"},
    {"evidence_record_id": "list", "field_path": "evidence_code_curies", "verified_quote": "Quote C"},
]


@pytest.mark.parametrize("planned", [{"evidence_records": _INDEXED_RECORDS}], indirect=True)
@pytest.mark.parametrize(("mapping", "retired", "expected"), [
    ([("retain", [1]), ("retain", [0])], [], ["second", "first"]),
    ([("merge", [0, 1])], [], [None]),
    ([("split", [0]), ("retain", [1]), ("split", [0])], [], [None, "second", None]),
    ([("add", []), ("retain", [0]), ("retain", [1])], [], [None, "first", "second"]),
    ([("retain", [1])], [0], ["second"]),
], ids=["reorder", "merge", "split", "add", "retire"])
@pytest.mark.asyncio
async def test_selected_quote_labels_follow_stable_items_after_reload(planned, mapping, retired, expected):
    from src.lib.domain_packs.input_selectors import build_domain_validation_request
    from src.lib.validation_history.projection import read_dispatch_source
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider

    item = planned
    envelope = item.plan.envelope
    obj = envelope.extracted_objects[0]
    path = "evidence_code_curies"
    ids = obj.metadata["validation_history"]["elements"][path]
    values, relationships = [], []
    for index, (kind, predecessors) in enumerate(mapping):
        values.append(obj.payload[path][predecessors[0]] if kind == "retain" else f"eco:new{index}")
        relationships.append({"relationship": kind, "predecessor_ids": [ids[i] for i in predecessors],
                              "item_key": str(index), "reason": "Extractor correction"})
    new_quote = {"evidence_record_id": "corrected", "field_path": path + "[0]",
                 "verified_quote": "New quote", "document_id": item.scope.document_id}
    context, ref = retain_list_proposal(item, values, relationships, retired=[ids[i] for i in retired],
                                        new_evidence=[new_quote])
    checkpoint = checkpoint_provider(item)
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(context, checkpoint, operation_id="select-quote-order",
        contribution_ref=ref, field_paths=[path], evidence_ids=["corrected"],
        expected_source_sha=digest, reason="Select correction")

    projected = read_dispatch_source(item.plan.history_binding, checkpoint().envelope)
    refs = projected.extracted_objects[0].metadata["validation_history"]
    # A newly attached label starts in the selected order, even if an original
    # record used the same label for a different item.
    assert refs["evidence_label_anchors"]["corrected"][path + "[0]"] == {
        "target_id": refs["elements"][path][0], "suffix": [],
    }
    matches = item.plan.registry.match_bindings(projected)
    assert [m.field_path for m in matches] == [f"{path}[{i}]" for i in range(len(expected))]
    for index, match in enumerate(matches):
        request = build_domain_validation_request(match).request
        assert request is not None
        records = request.evidence
        wanted = {"list"}
        if expected[index] is not None:
            wanted.add(expected[index])
        if index == 0:
            wanted.add("corrected")
        assert {r["evidence_record_id"] for r in records} == wanted
    assert projected.metadata["evidence_records"] == [*_INDEXED_RECORDS, new_quote]
    assert store.read_baseline(item.scope, item.aid)["normalized"]["metadata"]["evidence_records"] == _INDEXED_RECORDS


@pytest.mark.parametrize("transport", [False, True])
def test_explicit_selection_changes_only_affected_input_and_rejects_stale_dispatch(planned, transport):
    item = planned
    original = store.read_baseline(item.scope, item.aid)
    requests = deepcopy(item.adapter.plan["initial_requests"])
    invocation = store.begin_execution(item.scope, item.aid, operation_id=uuid4().hex,
        receipt={"fixture": True}, requests=requests)
    context, ref = retained_proposal(item, transport=transport)
    retained = store.read_fact(item.scope, item.aid, ref["fact_id"])["content"]["proposal"]
    assert retained["proposed_values"][0]["value"] == ["eco:new", "eco:2"]
    assert "value_json" not in retained["proposed_values"][0]
    assert store.read_baseline(item.scope, item.aid) == original

    def inputs(db, envelope):
        result = {}
        for request, value in zip(requests, envelope.extracted_objects[0].payload["evidence_code_curies"], strict=True):
            frozen = deepcopy(request)
            frozen["request"]["selected_inputs"]["curie"] = value
            result[frozen["target_id"]] = frozen
        return result

    published = []
    with store.SessionLocal.begin() as db:
        digest = selections.source_state_digest(db, item.aid)
        result = source_selection.select_in_transaction(db, context, operation_id="choose-source",
            contribution_ref=ref, field_paths=["evidence_code_curies"], evidence_ids=[], expected_source_sha=digest,
            reason="Approve the proposed correction", source_envelope=item.plan.envelope,
            rebuild_inputs=inputs, publish=lambda db, env, reqs, changed, selection_id: published.append(env) or {})
        assert [change["target_id"] for change in result["affected_bindings"]] == [requests[0]["target_id"]]
        assert selections.source_state_digest(db, item.aid) != digest
    assert published[0].extracted_objects[0].payload["evidence_code_curies"] == ["eco:new", "eco:2"]
    assert store.read_baseline(item.scope, item.aid) == original
    from src.lib.validation_history.projection import read_dispatch_source
    refreshed = read_dispatch_source(item.plan.history_binding, item.plan.envelope)
    assert refreshed.extracted_objects[0].payload["evidence_code_curies"] == ["eco:new", "eco:2"]
    with store.SessionLocal() as db:
        attempts = [store._content(db, store._fact(db, item.aid, aid)) for aid in invocation["attempt_ids"]]
        assert not store._attempt_is_current(db, item.scope, item.aid, attempts[0])
        assert store._attempt_is_current(db, item.scope, item.aid, attempts[1])
    with pytest.raises(store.HistoryConflict, match="source input version is stale"):
        store.begin_execution(item.scope, item.aid, operation_id=uuid4().hex, receipt={}, requests=requests[:1])


def test_merge_inherits_attempts_without_deleting_predecessors(planned):
    from src.lib.validation_review.attempt_lineage import counts
    from src.lib.validation_review.source_projection import plan
    from src.schemas.validation_followup import ProposedSourceValue

    item = planned
    requests = deepcopy(item.adapter.plan["initial_requests"])
    store.begin_execution(item.scope, item.aid, operation_id=uuid4().hex, receipt={}, requests=requests)
    context, ref = retained_proposal(item, merge=True)
    with store.SessionLocal.begin() as db:
        contribution = store._content(db, store._fact(db, item.aid, ref["fact_id"]))
        planned_source = plan(item.plan.envelope.extracted_objects[0].model_dump(mode="json"),
            [ProposedSourceValue.model_validate(contribution["proposal"]["proposed_values"][0])], contribution_id=ref["fact_id"])
        for addition in planned_source["additions"]:
            store._append(db, item.aid, operation_id="fixture:" + addition["id"], kind="target",
                fact_id=addition["id"], parent_id=addition["parent_id"], body=addition["body"])
        new_id = planned_source["entry"]["metadata"]["validation_history"]["elements"]["evidence_code_curies"][0]
        binding = store.register_target_in_transaction(db, item.aid, identity="fixture-merged-binding",
            original={"binding_id": requests[0]["binding_id"]}, parent_target_id=new_id)
        ep, _ = admission.lock_episode(db, item.scope, item.ep)
        assert counts(db, ep, [binding])[binding] == 1
    merged_request = {**requests[0], "target_id": binding}
    store.begin_execution(item.scope, item.aid, operation_id=uuid4().hex, receipt={}, requests=[merged_request])
    with store.SessionLocal.begin() as db:
        ep, _ = admission.lock_episode(db, item.scope, item.ep)
        assert counts(db, ep, [binding])[binding] == 2
        assert all(store._fact(db, item.aid, old, kind="target") for old in planned_source["retired_ids"])


@pytest.mark.asyncio
async def test_adapter_selects_source_and_revalidates_only_changed_binding(planned, monkeypatch):
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    from tests.unit.lib.domain_packs.test_validator_dispatch import _result_payload
    from src.lib.validation_review.validator_adapter import RECONSIDERATION_INPUT

    item = planned
    original = store.read_baseline(item.scope, item.aid)
    calls = []

    def run(request, binding, **kwargs):
        calls.append((deepcopy(request.selected_inputs), RECONSIDERATION_INPUT.get()))
        return {**_result_payload(request, resolved_values={"curie": "ECO:resolved"}), "resolved_objects": []}

    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_runner", lambda: run)
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_batch_runner",
                        lambda: lambda *args, **kwargs: pytest.fail("Unexpected batch"))
    await item.adapter.initial()
    assert len(calls) == 2
    context, contribution = retained_proposal(item)
    checkpoint = checkpoint_provider(item)
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    arguments = dict(operation_id="adapter-select-source", contribution_ref=contribution,
        field_paths=["evidence_code_curies"], evidence_ids=[], expected_source_sha=digest,
        reason="The extractor clarified the first item from Methods")
    result = await item.adapter.select_source(context, checkpoint, **arguments)
    assert len(result["affected_bindings"]) == 1
    assert checkpoint().envelope.extracted_objects[0].payload["evidence_code_curies"] == ["eco:new", "eco:2"]
    assert await item.adapter.select_source(context, checkpoint, **arguments) == result
    target = result["affected_bindings"][0]["target_id"]
    assessment = dict(operation_id="assess-selected-source", selection_id=result["selection_id"],
        target_ids=[target], instructions="Assess the newly supplied clarification independently")
    outcome = await item.adapter.assess_source(context, **assessment)
    assert outcome["state"] == "completed"
    assert len(calls) == 3
    assert calls[-1][0]["curie"] == "eco:new"
    assert calls[-1][1] is not None
    supplied = calls[-1][1]["context"]["specialist_context"]
    assert supplied["original_entries"][0]["value"]["payload"]["evidence_code_curies"] == ["eco:1", "eco:2"]
    assert len(supplied["previous_validation"]) == 2
    assert supplied["contributions"][0]["reference"] == contribution
    assert supplied["supervisor_request"]["instructions"] == assessment["instructions"]
    replayed = await item.adapter.assess_source(context, **assessment)
    assert replayed["work_id"] == outcome["work_id"]
    assert replayed["state"] == "not_claimed"
    assert len(calls) == 3
    assert store.read_baseline(item.scope, item.aid) == original


@pytest.mark.asyncio
async def test_adapter_merge_preserves_history_and_inherits_consumed_attempts(planned, monkeypatch):
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    from tests.unit.lib.domain_packs.test_validator_dispatch import _result_payload
    from src.lib.validation_review.attempt_lineage import counts

    item = planned
    calls = []
    def run(request, binding, **kwargs):
        calls.append(request.selected_inputs)
        return {**_result_payload(request, resolved_values={"curie": "ECO:resolved"}), "resolved_objects": []}
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_runner", lambda: run)
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_batch_runner",
                        lambda: lambda *args, **kwargs: pytest.fail("Unexpected batch"))
    await item.adapter.initial()
    context, contribution = retained_proposal(item, merge=True)
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    checkpoint = checkpoint_provider(item)
    result = await item.adapter.select_source(context, checkpoint, operation_id="merge-items",
        contribution_ref=contribution, field_paths=["evidence_code_curies"], evidence_ids=[],
        expected_source_sha=digest, reason="Approve the extractor's explicit merge")
    assert checkpoint().envelope.extracted_objects[0].payload["evidence_code_curies"] == ["eco:new"]
    assert len(result["affected_bindings"]) == 1
    target = result["affected_bindings"][0]["target_id"]
    with store.SessionLocal.begin() as db:
        ep, _ = admission.lock_episode(db, item.scope, item.ep)
        assert counts(db, ep, [target])[target] == 1
    outcome = await item.adapter.assess_source(context, operation_id="assess-merge",
        selection_id=result["selection_id"], target_ids=[target], instructions="Assess the merged assertion")
    assert outcome["state"] == "completed"
    assert len(calls) == 3
    with store.SessionLocal.begin() as db:
        ep, _ = admission.lock_episode(db, item.scope, item.ep)
        assert counts(db, ep, [target])[target] == 2
        assert len(list(db.scalars(select(ValidationFact).where(
            ValidationFact.artifact_id == item.aid, ValidationFact.kind == "attempt")))) == 3
    with pytest.raises(admission.ReviewStopped, match="scientific_attempts_exhausted"):
        await item.adapter.assess_source(context, operation_id="forbidden-third-assessment",
            selection_id=result["selection_id"], target_ids=[target], instructions="Try once more")
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_queued_old_input_is_stopped_before_provider(planned, monkeypatch):
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    from src.lib.validation_review import scheduling
    from src.models.sql.validation_review import ValidationReviewWork

    item = planned
    requests = item.adapter.plan["initial_requests"][:1]
    jobs = [item.adapter.job(request) for request in requests]
    [wid] = scheduling.initial(item.scope, item.ep, [{"operation_id": "queued-before-correction",
        "requests": requests, "receipt": item.adapter.receipt(jobs, batch_key=None)}])
    context, contribution = retained_proposal(item)
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    await item.adapter.select_source(context, checkpoint_provider(item), operation_id="correct-before-dispatch",
        contribution_ref=contribution, field_paths=["evidence_code_curies"], evidence_ids=[],
        expected_source_sha=digest, reason="Clarified before the queued validator ran")
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_runner",
                        lambda: pytest.fail("Stale work must not reach the provider"))
    with pytest.raises(admission.ReviewStopped, match="source_input_changed"):
        await item.adapter.execute(wid)
    with store.SessionLocal() as db:
        row = db.get(ValidationReviewWork, wid)
        assert row.state == "completed"
        assert row.outcome["state"] == "not_admitted"
        assert row.outcome["reason"] == "source_input_changed"


@pytest.mark.asyncio
@pytest.mark.parametrize('planned', ['nested'], indirect=True)
async def test_split_reparents_retained_and_revised_children_with_attempt_history(planned, monkeypatch):
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    from tests.unit.lib.domain_packs.test_validator_dispatch import _result_payload
    from src.lib.validation_review.attempt_lineage import counts
    from src.lib.validation_history.projection import read_dispatch_source
    from tests.unit.lib.validation_review.test_item_relationships import relation

    item = planned
    baseline = store.read_baseline(item.scope, item.aid)
    calls = []
    def run(request, binding, **kwargs):
        calls.append(request.selected_inputs)
        return {**_result_payload(request, resolved_values={'curie': 'ECO:resolved'}), 'resolved_objects': []}
    monkeypatch.setattr('src.lib.validation_review.validator_adapter._default_package_scoped_validator_runner', lambda: run)
    monkeypatch.setattr('src.lib.validation_review.validator_adapter._default_package_scoped_validator_batch_runner',
                        lambda: lambda *a, **kw: pytest.fail('Unexpected batch'))
    await item.adapter.initial()
    assert len(calls) == 2
    args = request_args(item)
    context = ReviewContext(item.scope, item.ep, 'supervisor')
    wid = extraction_scheduling.request(context, **args)
    claim = work.claim(item.scope, wid)
    work.mark_submitted(item.scope, wid, claim['lease_token'])
    refs = item.plan.envelope.extracted_objects[0].metadata['validation_history']
    gene, = refs['elements']['genes']
    a, b = refs['elements']['genes[0].aliases']
    expected = [{'aliases': ['eco:1']}, {'aliases': ['eco:new']}]
    mappings = [
        {'collection_path': 'genes', 'source_collection_id': refs['fields']['genes'],
         'items': [relation('first', [gene], 'split'), relation('second', [gene], 'split')]},
        {'collection_path': 'genes[0].aliases', 'source_collection_id': refs['fields']['genes[0].aliases'],
         'items': [relation('a', [a], 'retain')]},
        {'collection_path': 'genes[1].aliases', 'source_collection_id': refs['fields']['genes[0].aliases'],
         'items': [relation('b', [b], 'revise')]},
    ]
    for mapping in mappings:
        mapping.update(retired_item_ids=[], retirement_reason='')
    result = extraction_results.retain(item.scope, wid, claim['lease_token'], {'entries': [{
        'entry_id': refs['target_id'], 'outcome': 'proposed_correction', 'assessment': 'Two separate entities',
        'remaining_uncertainty': '', 'evidence_record_ids': [], 'proposed_values': [{
            'field_path': 'genes', 'value': expected, 'evidence_record_ids': [], 'collection_mappings': mappings}]}]}, evidence_records=[])
    work.finish(item.scope, wid, claim['lease_token'], outcome=result)
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    checkpoint = checkpoint_provider(item)
    selected = await item.adapter.select_source(context, checkpoint, operation_id='split-with-intact-children',
        contribution_ref=result['contributions'][0], field_paths=['genes'], evidence_ids=[],
        expected_source_sha=digest, reason='Approve the explicit relationships')
    source = read_dispatch_source(item.plan.history_binding, checkpoint().envelope)
    assert source.extracted_objects[0].payload['genes'] == expected
    new_refs = source.extracted_objects[0].metadata['validation_history']
    children = [new_refs['elements'][f'genes[{index}].aliases'][0] for index in range(2)]
    assert not set(children) & {a, b}
    targets = [entry['target_id'] for entry in selected['affected_bindings']]
    assert len(targets) == 2
    with store.SessionLocal.begin() as db:
        for child, predecessor in zip(children, [a, b], strict=True):
            fact = store._fact(db, item.aid, child, kind='target')
            assert store._content(db, fact)['origin']['predecessor_ids'] == [predecessor]
            store._require_active_target(db, item.aid, child)
            assert store._fact(db, item.aid, predecessor, kind='target')
            with pytest.raises(store.HistoryConflict):
                store._require_active_target(db, item.aid, predecessor)
        ep, _ = admission.lock_episode(db, item.scope, item.ep)
        assert set(counts(db, ep, targets).values()) == {1}
    outcome = await item.adapter.assess_source(context, operation_id='assess-split', selection_id=selected['selection_id'],
        target_ids=targets, instructions='Assess the two clarified entities')
    assert outcome['state'] == 'completed'
    assert len(calls) == 4
    with store.SessionLocal.begin() as db:
        ep, _ = admission.lock_episode(db, item.scope, item.ep)
        assert set(counts(db, ep, targets).values()) == {2}
    assert store.read_baseline(item.scope, item.aid) == baseline


@pytest.mark.parametrize("planned", ["absent"], indirect=True)
@pytest.mark.asyncio
async def test_source_publication_retires_absence_coverage_and_rejects_late_answer(planned):
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    from src.lib.validation_history.projection import read_published_projection

    item = planned
    original = store.read_baseline(item.scope, item.aid)
    frozen = item.adapter.plan["initial_requests"]
    assert len(frozen) == 1
    old_target = frozen[0]["target_id"]
    execution = store.begin_execution(item.scope, item.aid, operation_id=uuid4().hex,
                                     receipt={"fixture": True}, requests=frozen)
    args = request_args(item)
    root = args["entry_ids"][0]
    context = ReviewContext(item.scope, item.ep, "supervisor")
    wid = extraction_scheduling.request(context, **args)
    claim = work.claim(item.scope, wid)
    work.mark_submitted(item.scope, wid, claim["lease_token"])
    proposal = {"entries": [{"entry_id": root, "outcome": "proposed_correction",
        "assessment": "The Methods clarify the omitted value", "remaining_uncertainty": "",
        "evidence_record_ids": [], "proposed_values": [{"field_path": "optional",
            "value": {"term": "new extracted wording"}, "evidence_record_ids": [],
            "collection_mappings": []}]}]}
    from src.schemas.validation_followup import TargetedFollowupTransport
    proposed = proposal["entries"][0]["proposed_values"][0]
    proposed["value_json"] = json.dumps(proposed.pop("value"))
    decoded = TargetedFollowupTransport.model_validate(proposal).decode()
    retained = extraction_results.retain(item.scope, wid, claim["lease_token"], decoded, evidence_records=[])
    stored = store.read_fact(item.scope, item.aid, retained["contributions"][0]["fact_id"])["content"]["proposal"]
    assert stored["proposed_values"][0]["value"] == {"term": "new extracted wording"}
    assert "value_json" not in stored["proposed_values"][0]
    work.finish(item.scope, wid, claim["lease_token"], outcome=retained)
    checkpoint = checkpoint_provider(item)
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    result = await item.adapter.select_source(context, checkpoint,
        operation_id="populate-absent-source", contribution_ref=retained["contributions"][0],
        field_paths=["optional"], evidence_ids=[], expected_source_sha=digest,
        reason="Explicitly use the extractor clarification")
    assert not result["publication"]["ready"]
    manifest = selections.read_manifest(item.scope, item.aid, episode_id=item.ep)
    assert len(manifest["units"]) == 1
    assert manifest["units"][0]["target_id"] != old_target
    current = checkpoint().envelope
    projection, pending = read_published_projection(item.scope, current.metadata["selected_projection"])
    assert projection.extracted_objects[0].payload == {"optional": {"term": "new extracted wording"}}
    assert not pending["ready"]
    late = store.complete_attempt(item.scope, item.aid, execution["attempt_ids"][0],
        state="completed", result={"status": "resolved", "resolved_values": {"curie": "obsolete answer"}},
        diagnostics={})
    assert late is not None  # Retain the late answer as history, never as current.
    with store.SessionLocal() as db:
        assert not store._current(db, item.aid, old_target)["active"]
        attempt = store._content(db, store._fact(db, item.aid, execution["attempt_ids"][0]))
        assert not store._attempt_is_current(db, item.scope, item.aid, attempt)
    assert store.read_baseline(item.scope, item.aid) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("planned,parent_accepted", [("absence-dependent-optional", False),
    ("absence-dependent-optional", True), ("dependent-writeback", True)], indirect=["planned"])
async def test_evidence_selection_never_bypasses_dependent_absence_prerequisites(planned, parent_accepted, monkeypatch):
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider, absence_entry
    from src.lib.validation_review import decisions, source_inputs
    item = planned
    context = ReviewContext(item.scope, item.ep, "supervisor")
    checkpoint = checkpoint_provider(item)
    matches = {match.binding.binding_id: match for match in item.plan.matches}
    from src.lib.validation_history import runtime
    child = runtime.binding_target(item.plan.history_binding, matches["fixture.dependent"])
    parent_match = next(m for m in item.plan.matches if m.binding.binding_id != "fixture.dependent")
    parent = runtime.binding_target(item.plan.history_binding, parent_match)
    writeback = bool(item.plan.initial_jobs)
    if writeback:
        from tests.unit.lib.domain_packs.test_validator_dispatch import _result_payload
        from tests.integration.persistence.test_chat_review_adapter import entries_for
        monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_runner",
            lambda: lambda request, **kwargs: {**_result_payload(request, resolved_values={"curie": "ECO:SELECTED"}),
                                              "resolved_objects": []})
        await item.adapter.initial()
    if parent_accepted:
        entries = (entries_for(item, "accept", binding_id=parent_match.binding.binding_id) if writeback
                   else [absence_entry(item, target_id=parent)])
        decisions.record_decisions(context, checkpoint_request=checkpoint(), operation_id="first-parent-review", entries=entries)
        await item.adapter.advance(checkpoint)
    args = request_args(item)
    wid = extraction_scheduling.request(context, **args)
    claim = work.claim(item.scope, wid)
    work.mark_submitted(item.scope, wid, claim["lease_token"])
    evidence = [{"evidence_record_id": "clarifying-methods", "verified_quote": "No cellular localization was reported.",
                 "section": "Methods", "document_id": item.scope.document_id}]
    result = {"entries": [{"entry_id": args["entry_ids"][0], "outcome": "additional_information",
        "assessment": "Additional Methods context for the supervisor", "remaining_uncertainty": "",
        "evidence_record_ids": ["clarifying-methods"], "proposed_values": []}]}
    retained = extraction_results.retain(item.scope, wid, claim["lease_token"], result, evidence_records=evidence)
    work.finish(item.scope, wid, claim["lease_token"], outcome=retained)
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    selection = await item.adapter.select_source(context, checkpoint, operation_id="select-clarification",
        contribution_ref=retained["contributions"][0], field_paths=[], evidence_ids=["clarifying-methods"],
        expected_source_sha=digest, reason="Use the extractor's additional supplied context")
    with store.SessionLocal() as db:
        fact = source_inputs.latest(db, item.aid, child)
        assert fact is not None
        if writeback:
            body = store._content(db, fact)
            assert not source_inputs.is_applicability(body)
            assert body["request"]["request"]["selected_inputs"]["query"] == "ECO:SELECTED"
            assert body["request"]["requires_prerequisites"]
            assert body["request"]["prerequisite_targets"] == [parent]
            assert body["request"]["prerequisites"]
        else:
            assert store._content(db, fact)["input"]["runs_after"] == list(matches["fixture.dependent"].binding.runs_after)
            with pytest.raises(store.HistoryConflict):
                source_inputs.require_applicability(db, item.aid, child, fact.id, scope=item.scope)
    if writeback:
        from src.lib.validation_review import scheduling
        with pytest.raises(admission.ReviewStopped, match="prerequisite_reconsideration_required"):
            await item.adapter.assess_source(context, operation_id="refuse-stale-parent",
                selection_id=selection["selection_id"], target_ids=[child], instructions="Review selected source")
        deferred = decisions.record_decisions(context, checkpoint_request=checkpoint(), operation_id="defer-old-child",
            entries=entries_for(item, "defer", binding_id="fixture.dependent"))
        await item.adapter.assess_source(context, operation_id="refresh-parent",
            selection_id=selection["selection_id"], target_ids=[parent], instructions="Check the additional source context")
        decisions.record_decisions(context, checkpoint_request=checkpoint(), operation_id="accept-refreshed-parent",
            entries=entries_for(item, "accept", binding_id=parent_match.binding.binding_id)[-1:])
        item.adapter.prepare_inputs(checkpoint)
        wid = scheduling.reconsider(context, operation_id="retry-child-with-current-parent",
            parent_decision_id=deferred["decision_id"], target_ids=[child], instructions="Use the refreshed parent",
            evidence_refs=[], refresh_inputs=item.adapter.refresh_inputs, rebind_receipt=item.adapter.rebind_receipt)
        outcome = await item.adapter.execute(wid)
        assert outcome["state"] == "completed"
        decisions.record_decisions(context, checkpoint_request=checkpoint(), operation_id="accept-refreshed-child",
            entries=entries_for(item, "accept", binding_id="fixture.dependent")[-1:])
        assert selections.read_manifest(item.scope, item.aid, episode_id=item.ep)["ready"]
        return
    decisions.record_decisions(context, checkpoint_request=checkpoint(), operation_id="review-clarified-parent",
        entries=[absence_entry(item, target_id=parent)])
    await item.adapter.advance(checkpoint)
    decisions.record_decisions(context, checkpoint_request=checkpoint(), operation_id="review-clarified-child",
        entries=[absence_entry(item, target_id=child)])
    assert selections.read_manifest(item.scope, item.aid, episode_id=item.ep)["ready"]
    assert checkpoint().envelope.extracted_objects[0].payload == {"optional": {}}


@pytest.mark.asyncio
@pytest.mark.parametrize("planned", ["unsupported-preflight"], indirect=True)
async def test_selected_source_retains_unsupported_applicability_without_dispatch(planned):
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    from src.lib.validation_review import source_inputs
    item = planned
    await item.adapter.initial()
    original = store.read_baseline(item.scope, item.aid)
    context, contribution = retained_proposal(item)
    checkpoint = checkpoint_provider(item)
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    result = await item.adapter.select_source(context, checkpoint,
        operation_id="unsupported-source-selection", contribution_ref=contribution,
        field_paths=["evidence_code_curies"], evidence_ids=[], expected_source_sha=digest,
        reason="Read the new paper clarification")
    assert result["affected_bindings"]
    with store.SessionLocal() as db:
        for affected in result["affected_bindings"]:
            fact = source_inputs.latest(db, item.aid, affected["target_id"])
            body = store._content(db, fact)
            assert body["request"] is None
            assert body["input"]["unsupported_preflight"]
        assert not list(db.scalars(select(ValidationFact).where(
            ValidationFact.artifact_id == item.aid, ValidationFact.kind == "attempt")))
    target = result["affected_bindings"][0]["target_id"]
    with store.SessionLocal() as db:
        selected_ref = source_inputs.reference(source_inputs.latest(db, item.aid, target))
    await item.adapter.initial()
    with store.SessionLocal() as db:
        assert source_inputs.reference(source_inputs.latest(db, item.aid, target)) == selected_ref
    with pytest.raises(admission.ReviewStopped, match="required_inputs_unavailable"):
        await item.adapter.assess_source(context, operation_id="cannot-run-unsupported",
            selection_id=result["selection_id"], target_ids=[target], instructions="Check again")
    assert store.read_baseline(item.scope, item.aid) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("planned", [None, "unsupported-preflight"], indirect=True)
async def test_explicit_curator_round_is_not_suppressed_by_prior_selected_source(planned, monkeypatch):
    from datetime import datetime, timezone
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider
    from tests.unit.lib.domain_packs.test_validator_dispatch import _result_payload
    from src.lib.curation_workspace import review_operations as ops
    from src.lib.curation_workspace.models import CurationCandidate, CurationReviewSession, DomainEnvelopeModel
    from src.models.sql.validation_review import WorkspaceReviewOperation
    from src.schemas.curation_workspace import CurationCandidateSource
    from src.lib.validation_review.validator_adapter import ValidatorAdapter, RECONSIDERATION_INPUT
    from src.lib.validation_review import source_inputs
    from auth_runtime.base import AuthPrincipal

    item = planned
    calls = []
    def run(request, binding, **kwargs):
        calls.append((dict(request.selected_inputs), RECONSIDERATION_INPUT.get()))
        return {**_result_payload(request, resolved_values={"curie": "ECO:confirmed"}), "resolved_objects": []}
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_runner", lambda: run)
    await item.adapter.initial()
    unsupported = not calls
    context, contribution = retained_proposal(item)
    checkpoint = checkpoint_provider(item)
    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    selected = await item.adapter.select_source(context, checkpoint,
        operation_id="first-round-source", contribution_ref=contribution,
        field_paths=["evidence_code_curies"], evidence_ids=[], expected_source_sha=digest,
        reason="Use the extractor clarification")
    target = selected["affected_bindings"][0]["target_id"]
    with store.SessionLocal() as db:
        old_ref = source_inputs.reference(source_inputs.latest(db, item.aid, target))
    # A real workspace operation declares the fresh episode, same artifact,
    # stable binding targets, explicit curator intent and new guidance.
    with store.SessionLocal.begin() as db:
        session = CurationReviewSession(adapter_key="fixture", document_id=item.scope.document_id,
            created_by_id=item.scope.owner_id, prepared_at=datetime.now(timezone.utc))
        db.add(session)
        db.flush()
        model = db.get(DomainEnvelopeModel, item.plan.envelope.envelope_id)
        model.session_id = session.id
        obj = checkpoint().envelope.extracted_objects[0]
        candidate = CurationCandidate(session=session, adapter_key="fixture", source=CurationCandidateSource.MANUAL,
            envelope_id=model.envelope_id, object_id=obj.object_id or obj.pending_ref_id,
            envelope_revision=model.revision)
        db.add(candidate)
        db.flush()
        submitted = ops.submit(db, owner_id=item.scope.owner_id, session_id=str(session.id),
            request_id=str(uuid4()), candidate_ids=[str(candidate.id)], guidance="Please revalidate the clarified record", groups=[])
        operation = db.get(WorkspaceReviewOperation, submitted["operation_id"])
        operation.state, operation.lease_token = "preparing", "review-regression"
    monkeypatch.setattr("src.lib.curation_workspace.review_authorization.get_current_subject_resolver",
        lambda: lambda subject: AuthPrincipal(subject=subject, provider="fixture", groups=[]))
    _, groups, artifacts = ops.prepare(submitted["operation_id"], "review-regression")
    current = artifacts[0]
    adapter = ValidatorAdapter(item.scope, item.aid, current["episode_id"], current["plan_ref"], authenticated_groups=groups)
    assert adapter.episode_id != item.ep
    assert any(request["target_id"] == target for request in adapter.plan["initial_requests"])
    before = len(calls)
    classified = []
    classify = source_inputs.unsupported_input
    def classify_current(match, request, target_id, **kwargs):
        classified.append((target_id, dict(request.selected_inputs)))
        return classify(match, request, target_id, **kwargs)
    monkeypatch.setattr(source_inputs, "unsupported_input", classify_current)
    await adapter.initial()
    assert any(target_id == target for target_id, _ in classified)
    if unsupported:
        assert len(calls) == before
        with store.SessionLocal() as db:
            fact = source_inputs.latest(db, item.aid, target)
            body = store._content(db, fact)
            assert source_inputs.is_applicability(body)
            assert body["input"]["selected_inputs"]["label"] == "eco:new"
            assert source_inputs.reference(fact) != old_ref
            with pytest.raises(store.HistoryConflict):
                source_inputs.require_applicability(db, item.aid, target, old_ref["fact_id"],
                    scope=item.scope, sha256=old_ref["sha256"])
    else:
        assert len(calls) > before
        assert any(inputs.get("curie") == "eco:new" for inputs, _ in calls[before:])
        assert "Please revalidate the clarified record" in str(calls[-1][1])
    after = len(calls)
    await adapter.initial()
    assert len(calls) == after


class _SavedStructure:
    """Stands in for a pinned output structure; the real rules are unit-tested."""

    def __init__(self, *, absent=(), issues=()):
        self.absent, self.issues = set(absent), list(issues)

    def absent_when_null(self, field_path):
        return field_path in self.absent

    def without_absent_nulls(self, field_path, value):
        return value

    def validate_payload(self, payload, *, candidate_id=None, bounded=True):
        return [{"candidate_id": candidate_id, "actual_kind": "null", **issue} for issue in self.issues]


def _retain_null(item, monkeypatch, structure):
    monkeypatch.setattr(extraction_results, "saved_structure", lambda db, receipt: structure)
    args = request_args(item)
    refs = item.plan.envelope.extracted_objects[0].metadata["validation_history"]
    context = ReviewContext(item.scope, item.ep, "supervisor")
    wid = extraction_scheduling.request(context, **args)
    claim = work.claim(item.scope, wid)
    work.mark_submitted(item.scope, wid, claim["lease_token"])
    result = {"entries": [{"entry_id": refs["target_id"], "outcome": "proposed_correction",
        "assessment": "The supplier is not supported", "remaining_uncertainty": "", "evidence_record_ids": [],
        "proposed_values": [{"field_path": "note", "value": None, "evidence_record_ids": []}]}]}
    result = extraction_results.retain(item.scope, wid, claim["lease_token"], result, evidence_records=[])
    work.finish(item.scope, wid, claim["lease_token"], outcome=result)
    return context, result["contributions"][0]


def _select(item, context, ref, published):
    with store.SessionLocal.begin() as db:
        return source_selection.select_in_transaction(db, context, operation_id=uuid4().hex,
            contribution_ref=ref, field_paths=["note"], evidence_ids=[],
            expected_source_sha=selections.source_state_digest(db, item.aid), reason="Unsupported supplier",
            source_envelope=item.plan.envelope, rebuild_inputs=lambda db, envelope: {},
            publish=lambda db, env, reqs, changed, selection_id: published.append(env) or {})


def test_nonconforming_proposal_is_stored_not_selectable_with_its_structure_issues(planned, monkeypatch):
    item = planned
    issue = {"field_path": "attributes.name", "reason": "wrong_type", "expected": "string",
             "message": "Supply a string supported by evidence; values are not coerced."}
    context, ref = _retain_null(item, monkeypatch, _SavedStructure(issues=[issue]))
    body = store.read_fact(item.scope, item.aid, ref["fact_id"])["content"]
    assert body["selectable"] is False
    assert body["structural_failure"] == "output_structure_conformance"
    entry_id = item.plan.envelope.extracted_objects[0].metadata["validation_history"]["target_id"]
    assert body["structural_issues"] == [{"candidate_id": entry_id, **issue}]
    with pytest.raises(source_selection.StructuralRefusal) as refused:
        _select(item, context, ref, [])
    assert refused.value.issues == body["structural_issues"]


@pytest.mark.parametrize("absent", [True, False])
def test_null_on_a_may_be_absent_field_is_selectable_and_applies_as_removal(planned, monkeypatch, absent):
    item = planned
    structure = _SavedStructure(absent={"note"} if absent else ())
    context, ref = _retain_null(item, monkeypatch, structure)
    body = store.read_fact(item.scope, item.aid, ref["fact_id"])["content"]
    assert body["selectable"] is True and body["structural_issues"] == [] and body["unselectable_fields"] == {}
    published = []
    assert _select(item, context, ref, published)["selection_id"]
    payload = published[0].extracted_objects[0].payload
    # Left out when the structure says the field may be absent; a plain null otherwise.
    assert ("note" not in payload) if absent else (payload["note"] is None)
    assert payload["evidence_code_curies"] == ["eco:1", "eco:2"]


@pytest.mark.asyncio
async def test_source_selection_retiring_final_pending_element_closes_episode_and_allows_replay(planned, monkeypatch):
    """Selecting a correction that retires the last pending obligation closes the episode and preserves exact replay."""
    from src.lib.validation_review import decisions
    from src.models.sql.validation_review import ValidationReviewEpisode
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider, entries_for
    from tests.unit.lib.domain_packs.test_validator_dispatch import _result_payload

    item = planned
    monkeypatch.setattr(
        "src.lib.validation_review.validator_adapter._default_package_scoped_validator_runner",
        lambda: lambda request, binding, **kw: {
            **_result_payload(request, resolved_values={"curie": "ECO:resolved"}),
            "resolved_objects": [],
        },
    )
    monkeypatch.setattr(
        "src.lib.validation_review.validator_adapter._default_package_scoped_validator_batch_runner",
        lambda: lambda *args, **kwargs: pytest.fail("Unexpected batch"),
    )
    await item.adapter.initial()

    checkpoint = checkpoint_provider(item)
    context = ReviewContext(item.scope, item.ep, "supervisor")
    # Accept only the first element's binding, leaving the second element pending.
    all_entries = entries_for(item, "accept")
    assert len(all_entries) == 2
    decisions.record_decisions(
        context,
        checkpoint_request=checkpoint(),
        operation_id="accept-first-element-only",
        entries=all_entries[:1],
    )
    with store.SessionLocal() as db:
        assert db.get(ValidationReviewEpisode, item.ep).state == "open"

    # Follow-up retains the already-accepted first element and retires the pending second element.
    args = request_args(item)
    entry = item.plan.envelope.extracted_objects[0]
    refs = entry.metadata["validation_history"]
    ids = refs["elements"]["evidence_code_curies"]
    wid = extraction_scheduling.request(context, **args)
    claim = work.claim(item.scope, wid)
    assert claim is not None
    work.mark_submitted(item.scope, wid, claim["lease_token"])
    proposal = {"entries": [{"entry_id": refs["target_id"], "outcome": "proposed_correction",
        "assessment": "Second evidence code is unsupported", "remaining_uncertainty": "", "evidence_record_ids": [],
        "proposed_values": [{"field_path": "evidence_code_curies", "value": ["eco:1"], "evidence_record_ids": [],
            "collection_mappings": [{"collection_path": "evidence_code_curies",
                "source_collection_id": refs["fields"]["evidence_code_curies"],
                "items": [{"item_key": "kept", "predecessor_ids": ids[:1], "relationship": "retain", "reason": "Supported"}],
                "retired_item_ids": ids[1:], "retirement_reason": "Unsupported in paper"}]}]}]}
    retained = extraction_results.retain(item.scope, wid, claim["lease_token"], proposal, evidence_records=[])
    work.finish(item.scope, wid, claim["lease_token"], outcome=retained)
    contribution = retained["contributions"][0]

    with store.SessionLocal() as db:
        digest = selections.source_state_digest(db, item.aid)
    arguments = dict(
        operation_id="select-drops-last-pending",
        contribution_ref=contribution,
        field_paths=["evidence_code_curies"],
        evidence_ids=[],
        expected_source_sha=digest,
        reason="Drop the unsupported pending evidence code",
    )
    result = await item.adapter.select_source(context, checkpoint, **arguments)
    assert result["publication"]["ready"] is True

    with store.SessionLocal() as db:
        assert db.get(ValidationReviewEpisode, item.ep).state == "complete"

    # Exact replay of the closing source selection succeeds idempotently.
    assert await item.adapter.select_source(context, checkpoint, **arguments) == result

    # A subsequent non-matching operation sees the closed episode.
    with store.SessionLocal() as db:
        new_digest = selections.source_state_digest(db, item.aid)
    with pytest.raises(admission.ReviewStopped, match="complete"):
        await item.adapter.select_source(
            context,
            checkpoint,
            operation_id="select-after-close",
            contribution_ref=contribution,
            field_paths=["evidence_code_curies"],
            evidence_ids=[],
            expected_source_sha=new_digest,
            reason="Should fail on closed episode",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("planned", ["absence-dependent-optional"], indirect=True)
async def test_advance_returns_empty_and_tool_replay_succeeds_after_closing_accepted_absence_wave(planned):
    """Replaying a closing review save via the public tool does not fail in advance() on a surviving accepted-absence runs_after validator."""
    from agents.tool_context import ToolContext
    from src.lib.validation_history import runtime
    from src.lib.validation_review import decisions
    from src.lib.validation_review.tools import create_tools
    from src.models.sql.validation_review import ValidationReviewEpisode
    from tests.integration.persistence.test_chat_review_adapter import absence_entry, checkpoint_provider

    item = planned
    context = ReviewContext(item.scope, item.ep, "supervisor")
    checkpoint = checkpoint_provider(item)
    matches = {match.binding.binding_id: match for match in item.plan.matches}
    parent = runtime.binding_target(item.plan.history_binding, matches["fixture.evidence_lookup"])
    child = runtime.binding_target(item.plan.history_binding, matches["fixture.dependent"])

    # Accept the parent optional absence and advance to materialize the dependent child's applicability fact.
    decisions.record_decisions(
        context,
        checkpoint_request=checkpoint(),
        operation_id="accept-parent-absence",
        entries=[absence_entry(item, target_id=parent)],
    )
    advanced = await item.adapter.advance(checkpoint)
    assert advanced[0]["reason"] == "applicability_review_required"

    # Close the episode through the public record_validation_review tool (which calls advance_work()).
    tools = create_tools(
        context,
        checkpoint_provider=checkpoint,
        advance_work=lambda: item.adapter.advance(checkpoint),
    )
    save_tool = next(tool for tool in tools if tool.name == "record_validation_review")
    payload = json.dumps({
        "operation_id": "accept-final-dependent-absence",
        "packet_id": None,
        "packet_decisions": None,
        "entries": [absence_entry(item, target_id=child)],
    })
    first = await save_tool.on_invoke_tool(
        ToolContext(context=None, tool_name=save_tool.name, tool_call_id="call-1", tool_arguments=payload),
        payload,
    )
    assert first["ready"] is True
    assert first["dependent_work"] == []

    with store.SessionLocal() as db:
        assert db.get(ValidationReviewEpisode, item.ep).state == "complete"

    # Direct advance() and exact public tool replay must both succeed without ReviewStopped("complete").
    assert await item.adapter.advance(checkpoint) == []
    replayed = await save_tool.on_invoke_tool(
        ToolContext(context=None, tool_name=save_tool.name, tool_call_id="call-2", tool_arguments=payload),
        payload,
    )
    assert replayed == first


@pytest.mark.asyncio
@pytest.mark.parametrize("planned", ["absence-dependent-optional"], indirect=True)
async def test_closing_save_replay_after_curator_restore_returns_saved_response_without_advance_failure(planned):
    """After a closing save and a later curator restore (manifest pending, episode still complete), replay succeeds."""
    from agents.tool_context import ToolContext
    from src.lib.validation_history import runtime
    from src.lib.validation_review import decisions
    from src.lib.validation_review.tools import create_tools
    from src.models.sql.validation_review import ValidationReviewEpisode
    from tests.integration.persistence.test_chat_review_adapter import absence_entry, checkpoint_provider

    item = planned
    context = ReviewContext(item.scope, item.ep, "supervisor")
    checkpoint = checkpoint_provider(item)
    root = item.plan.envelope.extracted_objects[0].metadata["validation_history"]["target_id"]
    matches = {match.binding.binding_id: match for match in item.plan.matches}
    parent = runtime.binding_target(item.plan.history_binding, matches["fixture.evidence_lookup"])
    child = runtime.binding_target(item.plan.history_binding, matches["fixture.dependent"])

    decisions.record_decisions(
        context,
        checkpoint_request=checkpoint(),
        operation_id="accept-parent-before-close",
        entries=[absence_entry(item, target_id=parent)],
    )
    advanced = await item.adapter.advance(checkpoint)
    assert advanced[0]["reason"] == "applicability_review_required"

    advance_calls = 0

    async def tracked_advance():
        nonlocal advance_calls
        advance_calls += 1
        return await item.adapter.advance(checkpoint)

    tools = create_tools(
        context,
        checkpoint_provider=checkpoint,
        advance_work=tracked_advance,
    )
    save_tool = next(tool for tool in tools if tool.name == "record_validation_review")
    payload = json.dumps({
        "operation_id": "close-before-curator-restore",
        "packet_id": None,
        "packet_decisions": None,
        "entries": [absence_entry(item, target_id=child)],
    })
    first = await save_tool.on_invoke_tool(
        ToolContext(context=None, tool_name=save_tool.name, tool_call_id="call-1", tool_arguments=payload),
        payload,
    )
    assert first["ready"] is True
    assert first["dependent_work"] == []
    assert advance_calls == 0

    # Curator retires and restores the record, making the live manifest pending while the episode stays complete.
    curator = ReviewContext(item.scope, item.ep, item.scope.owner_id, actor_type="curator")
    retired = await item.adapter.select_source(
        curator, checkpoint, operation_id="curator-retire-closed",
        retire_target_id=root, expected_version=0, reason="Temporarily remove",
    )
    assert retired["retired"] is True
    with store.SessionLocal() as db:
        retired_version = store._current(db, item.aid, root)["version"]
    restored = await item.adapter.select_source(
        curator, checkpoint, operation_id="curator-restore-closed",
        restore_target_id=root, expected_version=retired_version, reason="Bring back for review",
    )
    assert restored["publication"]["ready"] is False
    with store.SessionLocal() as db:
        assert db.get(ValidationReviewEpisode, item.ep).state == "complete"
        assert selections.manifest_in_transaction(db, item.scope, item.aid, episode_id=item.ep)["ready"] is False

    # Direct advance() on the closed episode returns [] cleanly without ReviewStopped("complete").
    assert await item.adapter.advance(checkpoint) == []

    # Exact replay of the closing save via the public tool returns the saved response cleanly with dependent_work == [].
    replayed = await save_tool.on_invoke_tool(
        ToolContext(context=None, tool_name=save_tool.name, tool_call_id="call-2", tool_arguments=payload),
        payload,
    )
    assert replayed == first
    assert replayed["dependent_work"] == []
    assert advance_calls == 0


@pytest.mark.asyncio
async def test_source_selection_scopes_operation_id_per_episode(planned):
    """Two episodes on the same artifact using the same operation_id never replay or collide across episodes."""
    from dataclasses import replace
    from src.lib.validation_review.validator_adapter import ValidatorAdapter, save_plan
    from tests.integration.persistence.test_chat_review_adapter import checkpoint_provider

    item = planned
    context1, contribution1 = retained_proposal(item)
    checkpoint = checkpoint_provider(item)
    with store.SessionLocal() as db:
        digest1 = selections.source_state_digest(db, item.aid)
    args1 = dict(
        operation_id="shared-source-op",
        contribution_ref=contribution1,
        field_paths=["evidence_code_curies"],
        evidence_ids=[],
        expected_source_sha=digest1,
        reason="Apply round 1 correction",
    )
    first = await item.adapter.select_source(context1, checkpoint, **args1)

    # Start a second review episode on the same artifact.
    with store.SessionLocal() as db:
        previous = selections.effective_episode(db, store._fact(db, item.aid, item.ep))
    ep2 = selections.start_episode(item.scope, item.aid, episode={
        "episode_id": str(uuid4()),
        "reason": "Second review round on same artifact",
        "obligations": previous["obligations"],
    })
    parent = admission.create_scope(item.scope, operation_id=str(uuid4()), kind="workspace_operation", targets=2, episodes=1)
    sid = admission.create_scope(item.scope, operation_id=str(uuid4()), kind="document_run", targets=2, episodes=1, parent_id=parent)
    admission.attach_episode(
        item.scope, artifact_id=item.aid, episode_id=ep2, scope_id=sid,
        predecessor_id=item.ep, renewal_actor_id=item.scope.owner_id,
        renewal_reason="Second review round", curator_round=True,
    )
    envelope2 = checkpoint().envelope.model_copy(deep=True)
    envelope2.metadata["review_episode_id"] = ep2
    plan2 = replace(item.plan, envelope=envelope2, initial_jobs=())
    adapter2 = ValidatorAdapter(item.scope, item.aid, ep2, save_plan(plan2, context=item.adapter.context), authenticated_groups=())
    context2 = ReviewContext(item.scope, ep2, "supervisor")

    # Calling episode 2 with episode 1's exact operation_id and arguments does NOT replay episode 1's response.
    with pytest.raises(store.HistoryConflict, match="Source selection version changed"):
        await adapter2.select_source(context2, checkpoint, **args1)

    # Retain a new contribution in episode 2 and select it with the exact same operation_id without collision.
    entry = checkpoint().envelope.extracted_objects[0]
    root_id = entry.metadata["validation_history"]["target_id"]
    with store.SessionLocal.begin() as db:
        op = uuid4().hex
        parent_dec = store._append(db, item.aid, operation_id="decision:" + op, kind="decision",
            body={"actor": {"type": "agent", "id": "supervisor"},
                  "entries": [{"target_id": root_id, "action": "defer", "reason": "Check Methods"}]})
        store._append(db, item.aid, operation_id="episode-disposition:" + op,
            kind="episode_disposition", parent_id=ep2, body={"selection_ids": []})
        parent_dec_id = parent_dec.id
    wid = extraction_scheduling.request(
        context2,
        operation_id="ep2-followup",
        parent_decision_id=parent_dec_id,
        entry_ids=[root_id],
        instructions="Check Methods for supporting quote",
        receipt={"agent_key": "fixture_extractor", "execution_receipt": None, "contract": {}},
        current_entries={root_id: entry.model_dump(mode="json")},
    )
    claim = work.claim(item.scope, wid)
    assert claim is not None
    work.mark_submitted(item.scope, wid, claim["lease_token"])
    evidence = [{"evidence_record_id": "ep2-quote", "verified_quote": "Confirmed in Methods.",
                 "section": "Methods", "document_id": item.scope.document_id}]
    retained2 = extraction_results.retain(item.scope, wid, claim["lease_token"], {"entries": [{
        "entry_id": root_id, "outcome": "additional_information", "assessment": "Supporting quote found",
        "remaining_uncertainty": "", "evidence_record_ids": ["ep2-quote"], "proposed_values": [],
    }]}, evidence_records=evidence)
    work.finish(item.scope, wid, claim["lease_token"], outcome=retained2)

    with store.SessionLocal() as db:
        digest2 = selections.source_state_digest(db, item.aid)
    args2 = dict(
        operation_id="shared-source-op",
        contribution_ref=retained2["contributions"][0],
        field_paths=[],
        evidence_ids=["ep2-quote"],
        expected_source_sha=digest2,
        reason="Attach round 2 evidence",
    )
    second = await adapter2.select_source(context2, checkpoint, **args2)
    assert second["selection_id"] != first["selection_id"]

    # Same-episode exact replays still return each episode's own saved response.
    assert await item.adapter.select_source(context1, checkpoint, **args1) == first
    assert await adapter2.select_source(context2, checkpoint, **args2) == second
