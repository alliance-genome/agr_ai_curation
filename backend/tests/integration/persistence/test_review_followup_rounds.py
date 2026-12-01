"""Review reruns only when something can change, and curator rounds renew one re-check (ALL-1503)."""
from uuid import uuid4

import pytest
from agents import Agent

from src.lib.validation_history import selections, store
from src.lib.validation_review import admission, continuation, extraction_scheduling, reads, specialist_context
from src.lib.validation_review.audit import append_fact
from src.lib.validation_review.decisions import ReviewContext
from src.lib.validation_review.extractor_adapter import ExtractorAdapter
from src.lib.validation_review.extractor_phase import contract
from src.models.sql.validation_review import ValidationReviewEpisode
from tests.integration.persistence.test_chat_review_adapter import planned as planned
from tests.integration.persistence.test_extraction_followup_admission import request_args
from tests.integration.persistence.test_review_capabilities import EXTRACTION_TOOLS
from tests.integration.persistence.test_review_record_source import setup_record
from tests.integration.persistence.test_selected_value_authority import review
from tests.integration.persistence.test_validation_history import scope as scope, migrated as migrated


def source_agent():
    return Agent(name="Fixture extractor", model="fixture", instructions="Extract the records.")


def provenance():
    return {"agent_key": "fixture_extractor", "extractor_contract": contract(source_agent(), max_turns=3)}


def extractor(scope, aid, ep):
    return ExtractorAdapter(ReviewContext(scope, ep, "supervisor"), aid, authenticated_groups=(),
                            source_agent=source_agent(), checkpoint_provider=lambda: None)


def extraction_only_record(scope):
    """One extraction-only record whose saved extractor supports a targeted follow-up."""
    aid, _, record, *_ = setup_record(scope, provenance=provenance())
    ep = selections.start_episode(scope, aid, episode={
        "episode_id": uuid4().hex, "reason": "record review",
        "obligations": [{"target_id": record, "mode": "extraction_only"}],
    })
    sid = admission.create_scope(scope, operation_id=uuid4().hex, kind="document_run", targets=1, episodes=1)
    admission.attach_episode(scope, artifact_id=aid, episode_id=ep, scope_id=sid)
    return aid, ep, record


def used_followup(aid, ep, record):
    """The durable request fact is what consumes the re-check, as in extraction_scheduling.request."""
    with store.SessionLocal.begin() as db:
        append_fact(db, aid, operation_id="extraction-followup:" + uuid4().hex,
                    kind="extraction_followup_request", parent_id=ep,
                    body={"entry_ids": [record], "identity": uuid4().hex})


def packet_flag(adapter):
    context = adapter.context
    page = reads.review_packet(context.history_scope, context.episode_id, check_followup=adapter.check_followup)
    record, = [item for item in page["records"] if item["record"] is not None]
    return record["follow_up_available"]


@pytest.mark.asyncio
async def test_fresh_packet_checks_one_source_agent_for_all_records(scope, monkeypatch):
    import json
    from unittest.mock import AsyncMock, Mock
    from agents.tool_context import ToolContext
    from src.lib.validation_review.tools import create_tools
    from tests.integration.persistence.test_review_grouped_sources import _build, _object

    _, aid, ep, _, _ = _build(scope, [_object(1, []), _object(2, [])], [], provenance=provenance())
    adapter = extractor(scope, aid, ep)
    resolve = Mock(wraps=adapter.resolve_agent)
    monkeypatch.setattr(adapter, "resolve_agent", resolve)

    tools = create_tools(adapter.context, checkpoint_provider=adapter.checkpoint_provider, extractor=adapter,
                         select_source=AsyncMock(), assess_source=AsyncMock())
    read_packet = next(tool for tool in tools if tool.name == "read_review_packet")

    async def read(**arguments):
        encoded = json.dumps(arguments)
        context = ToolContext(context=None, tool_name=read_packet.name, tool_call_id="read", tool_arguments=encoded)
        return await read_packet.on_invoke_tool(context, encoded)

    matching = await read()
    assert [record["follow_up_available"] for record in matching["records"]] == [True, True]
    resolve.assert_called_once_with(adapter.receipt)

    adapter.source_agent.instructions = "Changed instructions."
    pinned = await read(packet_id=matching["packet_id"])
    assert pinned == matching
    resolve.assert_called_once()
    changed = await read()
    assert changed["packet_id"] != matching["packet_id"]
    assert [record["follow_up_available"] for record in changed["records"]] == [False, False]
    assert resolve.call_count == 2


def test_rejected_record_with_its_recheck_used_stops_with_an_honest_cause(scope):
    aid, ep, record = extraction_only_record(scope)
    context = ReviewContext(scope, ep, "supervisor")
    assert packet_flag(extractor(scope, aid, ep)) is True
    used_followup(aid, ep, record)
    assert packet_flag(extractor(scope, aid, ep)) is False
    review(scope, aid, ep, record, "baseline", action="reject")
    view = continuation.inspect(context, EXTRACTION_TOOLS, extractor(scope, aid, ep).check_followup)
    assert view["eligible"] == set()
    assert view["causes"] == [{"target_id": record, "code": "reviewer_left_pending", "decision": "reject"}]
    assert view["pending"] == [{"record_target_id": record, "why": "not_accepted", "recheck_left": False}]
    outcome = continuation.terminal(view, [{"tool": "request_targeted_extraction", "target_id": record,
                                            "code": "extraction_attempts_exhausted", "resource": record}], None)
    assert outcome["reason"] == "reviewer_left_pending"


@pytest.mark.parametrize("changed", [False, True])
def test_rejected_record_stays_eligible_only_when_its_recheck_can_run(scope, changed):
    aid, ep, record = extraction_only_record(scope)
    review(scope, aid, ep, record, "baseline", action="reject")
    adapter = extractor(scope, aid, ep)
    if changed:
        adapter.source_agent.instructions = "Changed extraction instructions."
    view = continuation.inspect(adapter.context, EXTRACTION_TOOLS, adapter.check_followup)
    assert view["eligible"] == (set() if changed else {record})
    assert view["causes"] == ([{"target_id": record, "code": "reviewer_left_pending", "decision": "reject"}]
                              if changed else [])
    assert view["pending"] == [{"record_target_id": record, "why": "not_accepted", "recheck_left": not changed}]


def test_new_input_after_the_decision_is_read_in_another_run(scope):
    aid, ep, record = extraction_only_record(scope)
    used_followup(aid, ep, record)
    review(scope, aid, ep, record, "baseline", action="defer")
    with store.SessionLocal.begin() as db:
        append_fact(db, aid, operation_id="late-contribution:" + uuid4().hex, kind="extraction_contribution",
                    target_id=record, parent_id=ep, body={"entry_id": record, "late": True})
    adapter = extractor(scope, aid, ep)
    view = continuation.inspect(adapter.context, EXTRACTION_TOOLS, adapter.check_followup)
    assert view["eligible"] == {record}


def test_a_decision_from_an_earlier_episode_does_not_settle_this_one(scope):
    aid, earlier, record = extraction_only_record(scope)
    used_followup(aid, earlier, record)
    review(scope, aid, earlier, record, "baseline", action="reject")
    later = selections.start_episode(scope, aid, episode={
        "episode_id": uuid4().hex, "reason": "later review",
        "obligations": [{"target_id": record, "mode": "extraction_only"}]})
    sid = admission.create_scope(scope, operation_id=uuid4().hex, kind="document_run", targets=1, episodes=1)
    admission.attach_episode(scope, artifact_id=aid, episode_id=later, scope_id=sid)
    adapter = extractor(scope, aid, later)
    view = continuation.inspect(adapter.context, EXTRACTION_TOOLS, adapter.check_followup)
    assert view["eligible"] == {record}
    assert view["pending"][0]["why"] == "not_decided"


@pytest.mark.parametrize("baseline", [True, False])
def test_followup_flag_and_eligibility_follow_what_the_request_allows(scope, baseline):
    # A validator-contributed record has no extraction baseline; the request refuses it.
    origin = None if baseline else {"kind": "validator_contribution", "completion_id": "x"}
    aid, ep, record, _, binding, *_ = setup_record(scope, provenance=provenance(), origin=origin)
    assert packet_flag(extractor(scope, aid, ep)) is baseline
    adapter = extractor(scope, aid, ep)
    view = continuation.inspect(adapter.context, {"request_targeted_extraction"}, adapter.check_followup)
    assert (binding in view["eligible"]) is baseline
    with store.SessionLocal() as db:
        if baseline:
            specialist_context.entry_coverage(db, aid, [record])
        else:
            with pytest.raises(store.HistoryAccessError):
                specialist_context.entry_coverage(db, aid, [record])


def test_an_operational_stop_is_not_reported_as_records_the_reviewer_left(scope):
    from types import SimpleNamespace
    from src.lib.validation_review.chat import ChatReview

    aid, ep, record = extraction_only_record(scope)
    used_followup(aid, ep, record)
    review(scope, aid, ep, record, "baseline", action="reject")
    admission.cancel(scope, ep, actor_id=scope.owner_id, reason="curator stop")
    adapter = extractor(scope, aid, ep)
    view = continuation.inspect(adapter.context, EXTRACTION_TOOLS, adapter.check_followup)
    outcome = continuation.terminal(view, [], None)
    assert outcome["reason"] == "cancelled" and outcome["pending"] == []
    context = SimpleNamespace(review_notes=lambda **kwargs: [{"outcome": outcome}])
    assert ChatReview.render_review_notes(context).endswith(
        "Review paused: cancelled. Saved results and history are retained.")


def test_a_curator_decision_in_this_round_stops_reviewer_runs(scope):
    aid, ep, record = extraction_only_record(scope)
    used_followup(aid, ep, record)
    with store.SessionLocal.begin() as db:
        selections.decide_episode_in_transaction(
            db, scope, aid, episode_id=ep, operation_id=uuid4().hex,
            actor={"type": "curator", "id": scope.owner_id},
            entries=[{"target_id": record, "expected_version": store._current(db, aid, record)["version"],
                      "action": "reject", "subject": "baseline", "reason": "Curator judgment"}])
    adapter = extractor(scope, aid, ep)
    view = continuation.inspect(adapter.context, EXTRACTION_TOOLS, adapter.check_followup)
    assert view["eligible"] == set()
    assert view["causes"] == [{"target_id": record, "code": "curator_authority_required"}]
    assert view["pending"] == [{"record_target_id": record, "why": "curator_decision", "recheck_left": False}]


def test_an_envelope_level_unit_is_pending_for_the_extraction_as_a_whole(scope):
    from types import SimpleNamespace
    from src.lib.validation_review.chat import ChatReview
    from tests.integration.persistence.test_selected_value_authority import answer, episode

    # An unconstrained envelope binding sits directly under the envelope root, outside any record.
    aid = store.capture_baseline(scope, producer_id=uuid4().hex, subject_kind="extracted",
                                 typed={"original": "x"}, normalized={"extracted_objects": [], "metadata": {}},
                                 provenance=provenance())
    root = store.register_target(scope, aid, identity="envelope",
                                 original={"envelope_id": "env", "baseline_target": True})
    binding = store.register_target(scope, aid, identity="envelope-binding:fixture",
                                    original={"binding_id": "fixture"}, parent_target_id=root)
    ep = episode(scope, aid, binding)
    sid = admission.create_scope(scope, operation_id=uuid4().hex, kind="document_run", targets=1, episodes=1)
    admission.attach_episode(scope, artifact_id=aid, episode_id=ep, scope_id=sid)
    answer(scope, aid, binding)
    adapter = extractor(scope, aid, ep)
    view = continuation.inspect(adapter.context, EXTRACTION_TOOLS, adapter.check_followup)
    assert [item["record_target_id"] for item in view["pending"]] == [None]
    saved = []
    context = SimpleNamespace(
        context=lambda record: ReviewContext(scope, ep, "supervisor"),
        reference=lambda record: {"artifact_id": aid}, review_summary_operation=lambda context: uuid4().hex,
        turn_id="turn", checkpoint=lambda record: pytest.fail("No record needs the saved source"),
        saved_review_outcome=lambda record: None)
    context.record_labels = lambda record, ids, **kwargs: ChatReview.record_labels(context, record, ids, **kwargs)
    outcome = continuation.terminal(view, [], None)
    ChatReview.retain_review_outcome(context, SimpleNamespace(extraction_result_id="result"), outcome)
    with store.SessionLocal() as db:
        from sqlalchemy import select
        from src.models.sql.validation_history import ValidationFact
        fact = db.scalar(select(ValidationFact).where(ValidationFact.artifact_id == aid,
                                                      ValidationFact.kind == "review_supervisor_summary"))
        saved.append(store._content(db, fact)["outcome"])
    rendered = ChatReview.render_review_notes(SimpleNamespace(review_notes=lambda **kwargs: [{"outcome": saved[0]}]))
    assert "Review finished with 1 record still pending: the extraction as a whole (the reviewer did not decide it" \
        in rendered


def curator_round(scope, aid, predecessor, record):
    episode = selections.start_episode(scope, aid, episode={
        "episode_id": uuid4().hex, "reason": "Curator requested another round",
        "obligations": [{"target_id": record, "mode": "extraction_only"}]})
    root = admission.create_scope(scope, operation_id=uuid4().hex, kind="workspace_operation", targets=1, episodes=1)
    sid = admission.create_scope(scope, operation_id=uuid4().hex, kind="document_run", targets=1, episodes=1,
                                 parent_id=root)
    admission.attach_episode(scope, artifact_id=aid, episode_id=episode, scope_id=sid, predecessor_id=predecessor,
                             renewal_actor_id=scope.owner_id, renewal_reason="Explicit curator round",
                             curator_round=True)
    return episode


def test_packet_flag_reopens_in_a_curator_round_and_closes_after_its_recheck(scope):
    aid, ep, record = extraction_only_record(scope)
    used_followup(aid, ep, record)
    assert packet_flag(extractor(scope, aid, ep)) is False
    renewed = curator_round(scope, aid, ep, record)
    assert packet_flag(extractor(scope, aid, renewed)) is True
    used_followup(aid, renewed, record)
    assert packet_flag(extractor(scope, aid, renewed)) is False
    assert packet_flag(extractor(scope, aid, ep)) is False


@pytest.mark.asyncio
async def test_curator_round_keeps_saved_evidence_after_tool_revocation(scope, monkeypatch):
    from contextlib import nullcontext
    from sqlalchemy import select
    from src.lib.agent_studio import catalog_service, custom_agent_service
    from src.lib.agent_studio.custom_profile_validators import runtime_validator_user_id
    from src.lib.openai_agents import langfuse_client
    from src.models.sql import database
    from src.models.sql.tool_policy import ToolPolicy
    from src.models.sql.validation_history import ValidationFact

    owner = runtime_validator_user_id(scope.owner_id)
    monkeypatch.setenv("OPENAI_API_KEY", "test-only-not-a-credential")
    monkeypatch.setattr(langfuse_client, "log_agent_config", lambda **kwargs: None)
    # Keep the policy change local to the catalog transaction.
    with store.SessionLocal() as db:
        monkeypatch.setattr(database, "SessionLocal", lambda: nullcontext(db))
        head = custom_agent_service.create_custom_agent(
            db, owner, "Paper extractor", custom_prompt="Extract records.", model_id="gpt-6.1-sol",
            include_group_rules=False, tool_ids=["read_chunk"],
        )
        agent = catalog_service.get_agent_by_id(
            head.agent_key, db_user_id=owner, user_id=scope.owner_id, document_id=scope.document_id,
            authenticated_groups=[], active_groups=[],
        )
        aid, ep, target, *_ = setup_record(scope, provenance={
            "agent_key": head.agent_key, "execution_receipt": agent.execution_receipt,
            "extractor_contract": contract(agent, max_turns=3),
        })
        episode = curator_round(scope, aid, ep, target)
        adapter = ExtractorAdapter(ReviewContext(scope, episode, "supervisor"), aid,
                                   authenticated_groups=(), checkpoint_provider=lambda: None)
        assert packet_flag(adapter) is True

        db.get(ToolPolicy, "read_chunk").allow_execute = False
        db.flush()
        packet = reads.review_packet(scope, episode, check_followup=adapter.check_followup)
        record, = packet["records"]
        assert record["target_id"] == target
        assert record["follow_up_available"] is False
        citation, = record["evidence"]
        assert packet["evidence"][citation]["quote"] == "β source"
        selection, = review(scope, aid, episode, target, "baseline", action="defer")
        decision = store.read_fact(scope, aid, selection)["parent_id"]
        with pytest.raises(admission.ReviewStopped, match="configured_extractor_changed"):
            await adapter.request(operation_id="recheck", parent_decision_id=decision,
                                  entry_ids=[target], instructions="Check the paper again.")
        assert db.scalar(select(ValidationFact.id).where(
            ValidationFact.parent_id == episode, ValidationFact.kind == "extraction_followup_request")) is None
        assert extraction_scheduling.attempt_counts(
            db, db.get(ValidationReviewEpisode, episode), [target]) == {target: 1}


def later_episode(item, *, predecessor, curator_round):
    with store.SessionLocal() as db:
        obligations = store._content(db, store._fact(db, item.aid, item.ep))["obligations"]
        previous_scope = db.get(ValidationReviewEpisode, predecessor).scope_id
    episode = selections.start_episode(item.scope, item.aid, episode={
        "episode_id": str(uuid4()), "reason": "Another review round", "obligations": obligations})
    if curator_round:
        root = admission.create_scope(item.scope, operation_id=str(uuid4()), kind="workspace_operation",
                                      targets=len(obligations), episodes=1)
        sid = admission.create_scope(item.scope, operation_id=str(uuid4()), kind="document_run",
                                     targets=len(obligations), episodes=1, parent_id=root)
    else:
        sid = previous_scope
    admission.attach_episode(item.scope, artifact_id=item.aid, episode_id=episode, scope_id=sid,
                             predecessor_id=predecessor, renewal_actor_id=item.scope.owner_id,
                             renewal_reason="Explicit renewal", curator_round=curator_round)
    return episode


def followup_args(item, episode):
    """request_args, with the parent decision recorded in ``episode``."""
    args = request_args(item)
    with store.SessionLocal.begin() as db:
        parent = store._fact(db, item.aid, args["parent_decision_id"], kind="decision")
        op = uuid4().hex
        moved = store._append(db, item.aid, operation_id="decision:" + op, kind="decision",
                              body=store._content(db, parent))
        store._append(db, item.aid, operation_id="episode-disposition:" + op,
                      kind="episode_disposition", parent_id=episode, body={"selection_ids": []})
    return {**args, "operation_id": uuid4().hex, "parent_decision_id": moved.id}


def test_curator_round_renews_one_recheck_and_machine_renewal_does_not(planned):
    item = planned
    first = ReviewContext(item.scope, item.ep, "supervisor")
    args = request_args(item)
    extraction_scheduling.request(first, **args)
    # Inside the round, a new operation ID cannot reset the allowance.
    with pytest.raises(admission.ReviewStopped, match="extraction_attempts_exhausted"):
        extraction_scheduling.request(first, **{**args, "operation_id": uuid4().hex})
    machine = later_episode(item, predecessor=item.ep, curator_round=False)
    with pytest.raises(admission.ReviewStopped, match="extraction_attempts_exhausted"):
        extraction_scheduling.request(ReviewContext(item.scope, machine, "supervisor"),
                                      **followup_args(item, machine))
    curator = later_episode(item, predecessor=machine, curator_round=True)
    renewed = ReviewContext(item.scope, curator, "supervisor")
    work_id = extraction_scheduling.request(renewed, **followup_args(item, curator))
    with store.SessionLocal() as db:
        from src.models.sql.validation_review import ValidationReviewWork
        attempt = db.get(ValidationReviewWork, work_id).payload["specialist_input"]["context"]["attempt"]
        assert attempt[args["entry_ids"][0]] == {"ordinal": 2, "ceiling": 2, "remaining_after": 0}
    with pytest.raises(admission.ReviewStopped, match="extraction_attempts_exhausted"):
        extraction_scheduling.request(renewed, **followup_args(item, curator))
    with store.SessionLocal() as db:
        counts = {episode: extraction_scheduling.attempt_counts(
            db, db.get(ValidationReviewEpisode, episode), args["entry_ids"])[args["entry_ids"][0]]
            for episode in (item.ep, machine, curator)}
    assert counts == {item.ep: 2, machine: 2, curator: 2}
