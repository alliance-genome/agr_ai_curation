"""Durable quota and delivery tests use real commits and concurrent sessions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from src.lib.validation_history import store as h
from src.lib.validation_review import admission as a, work as w
from src.models.sql.validation_review import ValidationReviewWork as Work
from tests.integration.persistence.test_validation_history import (
    scope as scope,
    migrated as migrated,
    artifact,
)
from tests.integration.persistence.test_selected_value_authority import binding, episode

from tests.integration.persistence.test_curator_selected_authority import scenario as scenario


def admitted(scope, *, parent=None, operation=None):
    aid = artifact(scope)
    tid = binding(scope, aid)
    ep = episode(scope, aid, tid)
    sid = a.create_scope(
        scope,
        operation_id=operation or uuid4().hex,
        kind="document_run",
        targets=1,
        episodes=1,
        parent_id=parent,
    )
    a.attach_episode(scope, artifact_id=aid, episode_id=ep, scope_id=sid)
    return aid, ep, sid


def queue(scope, ep):
    with h.SessionLocal.begin() as db:
        return w.enqueue_in_transaction(
            db,
            scope,
            ep,
            operation_id=uuid4().hex,
            payload={"request": "frozen", "invocation": {"attempt_ids": []}},
            charges={"extra_attempts": 1},
        )


def expire(work_id):
    with h.SessionLocal.begin() as db:
        row = db.get(Work, work_id)
        row.lease_until = a.now() - timedelta(seconds=1)


def test_concurrent_reservation_cannot_overspend(scope, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_REVIEWER_TOOLS", "1")
    _, ep, _ = admitted(scope)

    def reserve(_):
        try:
            return a.reserve(
                scope,
                ep,
                operation_id=uuid4().hex,
                charges={"reviewer_tools": 1},
                request={},
            )
        except a.ReviewStopped as exc:
            assert exc.resource == "reviewer_tools"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, range(2)))
    assert sum(value is not None for value in results) == 1
    assert a.status(scope, ep)["budgets"][-1]["remaining"]["reviewer_tools"] == 0


def test_scope_retry_freezes_policy_across_config_change(scope, monkeypatch):
    operation = uuid4().hex
    _, _, sid = admitted(scope, operation=operation)
    monkeypatch.setenv("VALIDATION_REVIEW_INSTRUCTION_CHARS", "12000")
    assert (
        a.create_scope(
            scope, operation_id=operation, kind="document_run", targets=1, episodes=1
        )
        == sid
    )


def test_unknown_usage_is_visible_then_reconciles_once(scope):
    _, ep, _ = admitted(scope)
    rid = a.reserve(scope, ep, operation_id="provider:call", charges={"reviewer_tokens": 0},
                    request={"usage_metered": True})
    a.reconcile(scope, ep, rid, actual=None)
    usage = a.status(scope, ep)["budgets"][-1]["provider_usage"]
    assert usage["uncertain_calls"] == 1 and not usage["complete"]
    a.reconcile(scope, ep, rid, actual={"reviewer_tokens": 200})
    a.reconcile(scope, ep, rid, actual={"reviewer_tokens": 200})
    usage = a.status(scope, ep)["budgets"][-1]["provider_usage"]
    assert usage["reported_tokens"]["reviewer_tokens"] == 200 and usage["complete"]
    with pytest.raises(h.HistoryConflict):
        a.reconcile(scope, ep, rid, actual={"reviewer_tokens": 100})


def test_overrun_is_retained_and_stops_new_work(scope):
    _, ep, _ = admitted(scope)
    rid = a.reserve(
        scope, ep, operation_id="call", charges={"reviewer_tools": 10}, request={}
    )
    a.reconcile(scope, ep, rid, actual={"reviewer_tools": 11})
    assert a.status(scope, ep)["state"] == "provider_budget_overrun"
    with pytest.raises(a.ReviewStopped):
        queue(scope, ep)


def test_claim_recovery_fences_old_worker_and_submission_is_not_repeated(scope):
    _, ep, _ = admitted(scope)
    wid = queue(scope, ep)
    first = w.claim(scope, wid)
    assert w.claim(scope, wid) is None
    expire(wid)
    assert w.recover(scope, wid) == "queued"
    second = w.claim(scope, wid)
    assert second["lease_token"] != first["lease_token"]
    with pytest.raises(h.HistoryConflict):
        w.mark_submitted(scope, wid, first["lease_token"])
    w.mark_submitted(scope, wid, second["lease_token"])
    expire(wid)
    assert w.recover(scope, wid) == "uncertain"
    assert w.claim(scope, wid) is None
    w.finish(scope, wid, second["lease_token"], outcome={"answer": "late"})
    w.finish(scope, wid, second["lease_token"], outcome={"answer": "late"})
    with pytest.raises(h.HistoryConflict):
        w.finish(scope, wid, second["lease_token"], outcome={"answer": "changed"})
    assert not a.status(scope, ep)["ready"]


def test_initial_attempt_and_outbox_are_atomic_and_idempotent(scope):
    from src.lib.validation_review import scheduling
    from src.models.sql.validation_history import ValidationFact

    aid, ep, _ = admitted(scope)
    with h.SessionLocal() as db:
        target = db.scalar(
            select(ValidationFact).where(
                ValidationFact.artifact_id == aid, ValidationFact.kind == "target"
            )
        )
        tid = target.id
    request = {
        "target_id": tid,
        "binding_id": "fixture",
        "review_episode_id": ep,
        "request": {"evidence": "original"},
    }
    item = {"operation_id": "initial", "requests": [request],
            "receipt": {"agent_revision": "saved-custom-7"}}
    first = scheduling.initial(scope, ep, [item])
    assert scheduling.initial(scope, ep, [item]) == first
    with pytest.raises(h.HistoryConflict, match="initial attempt"):
        scheduling.initial(scope, ep, [{**item, "operation_id": "another"}])
    with h.SessionLocal() as db:
        attempts = db.scalars(
            select(ValidationFact).where(
                ValidationFact.artifact_id == aid, ValidationFact.kind == "attempt"
            )
        ).all()
        assert len(attempts) == 1


def test_exact_history_is_readable_in_many_bounded_pages(scope, monkeypatch):
    from src.lib.validation_review import reads

    monkeypatch.setenv("VALIDATION_REVIEW_PACKET_BYTES", "512")
    aid, ep, _ = admitted(scope)
    with h.SessionLocal.begin() as db:
        fact = h._append(
            db, aid, operation_id="large", kind="test", body={"text": 'α"\\' * 2000}
        )
        fid, sha = fact.id, fact.body_sha
    offset, chunks = 0, []
    while offset is not None:
        page = reads.read(scope, ep, fact_id=fid, sha256=sha, offset=offset)
        assert reads._wire_size(page) <= 512
        chunks.append(page["content"])
        offset = page["next_offset"]
    import json

    assert json.loads("".join(chunks)) == {"text": 'α"\\' * 2000}
    assert len(chunks) > 10


@pytest.mark.asyncio
async def test_reconsideration_retains_saved_custom_receipt_and_caps_attempts(scope):
    from src.lib.validation_review import scheduling
    from src.lib.validation_review.decisions import ReviewContext
    from src.lib.validation_history import selections
    from src.models.sql.validation_history import ValidationFact

    aid, ep, _ = admitted(scope)
    with h.SessionLocal() as db:
        tid = db.scalar(
            select(ValidationFact.id).where(
                ValidationFact.artifact_id == aid, ValidationFact.kind == "target"
            )
        )
    request = {
        "target_id": tid,
        "binding_id": "fixture",
        "review_episode_id": ep,
        "request": {"evidence": "original"},
    }
    [wid] = scheduling.initial(scope, ep, [{
        "operation_id": "initial",
        "requests": [request],
        "receipt": {"agent_revision": "custom-7", "fingerprint": "exact"},
    }])
    with h.SessionLocal() as db:
        att = db.get(Work, wid).payload["invocation"]["attempt_ids"][0]
    completion = h.complete_attempt(
        scope,
        aid,
        att,
        state="completed",
        result={"value": "proposed", "caveat": "uncertainty"},
        diagnostics={},
    )
    with h.SessionLocal.begin() as db:
        selections.decide_episode_in_transaction(
            db,
            scope,
            aid,
            episode_id=ep,
            operation_id="reject",
            actor={"type": "agent", "id": "reviewer"},
            entries=[
                {
                    "target_id": tid,
                    "expected_version": 0,
                    "action": "reject",
                    "subject": completion,
                    "reason": "Please reconsider",
                }
            ],
        )
        parent = db.scalar(
            select(ValidationFact.id).where(
                ValidationFact.artifact_id == aid,
                ValidationFact.operation_id == "decision:reject",
            )
        )
    context = ReviewContext(scope, ep, "reviewer")
    args = dict(
        operation_id="retry",
        parent_decision_id=parent,
        target_ids=[tid],
        instructions="Check the supplied distinction; disagree if warranted",
        evidence_refs=[],
    )
    retry = scheduling.reconsider(context, **args)
    assert scheduling.reconsider(context, **args) == retry
    with h.SessionLocal() as db:
        work = db.get(Work, retry)
        assert work.payload["receipt"]["agent_revision"] == "custom-7"
        assert work.payload["requests"][0]["request"] == request["request"]
        assert work.payload["identity"]["parent_decision_id"] == parent
    with pytest.raises(a.ReviewStopped, match="scientific_attempts"):
        scheduling.reconsider(context, **{**args, "operation_id": "third"})
    assert not a.status(scope, ep)["ready"]
    from src.lib.validation_review.execution import execute, ValidatorOutcome

    async def answer(payload):
        assert payload["receipt"]["agent_revision"] == "custom-7"
        assert payload["followup"]["instructions"] == args["instructions"]
        return [
            ValidatorOutcome(
                item, "completed", {"status": "resolved", "value": "corrected"}, {}
            )
            for item in payload["invocation"]["attempt_ids"]
        ]

    await execute(scope, retry, call=answer)
    with h.SessionLocal.begin() as db:
        second = db.get(Work, retry).payload["invocation"]["attempt_ids"][0]
        completion = db.scalar(
            select(ValidationFact.id).where(
                ValidationFact.parent_id == second, ValidationFact.kind == "completion"
            )
        )
        selections.decide_episode_in_transaction(
            db,
            scope,
            aid,
            episode_id=ep,
            operation_id="accept_retry",
            actor={"type": "agent", "id": "reviewer"},
            entries=[
                {
                    "target_id": tid,
                    "expected_version": h._current(db, aid, tid)["version"],
                    "action": "accept",
                    "subject": completion,
                    "reason": "Corrected answer is solid",
                }
            ],
        )
    assert a.status(scope, ep)["ready"]




def test_public_decisions_publish_atomically_and_replay_without_new_revision(
    scope, scenario
):
    from src.lib.validation_review.decisions import ReviewContext, record_decisions
    from src.lib.domain_envelopes.persistence import DomainEnvelopeCheckpointRequest
    from src.lib.validation_history.projection import read_published_projection

    x = scenario
    x.episode_fn()
    sid = a.create_scope(
        scope, operation_id=uuid4().hex, kind="document_run", targets=1, episodes=1
    )
    a.attach_episode(scope, artifact_id=x.aid, episode_id=x.episode, scope_id=sid)
    completed = x.propose("ECO:NEW")
    answer = h.read_fact(scope, x.aid, completed)
    with h.SessionLocal() as db:
        version = h._current(db, x.aid, x.target)["version"]
    request = DomainEnvelopeCheckpointRequest(
        project_key="fixture",
        envelope=x.env,
        expected_revision=x.revision,
        document_id=scope.document_id,
        adapter_key="fixture",
        source_extraction_result_id=x.source,
    )
    entry = {
        "target_id": x.target,
        "decision_unit_id": x.target,
        "logical_attempt_id": answer["parent_id"],
        "expected_version": version,
        "action": "accept",
        "reason": "Solid answer with a caveat",
    }
    context = ReviewContext(scope, x.episode, "supervisor")
    result = record_decisions(
        context, checkpoint_request=request, operation_id="review", entries=[entry]
    )
    assert result["ready"]
    assert (
        record_decisions(
            context, checkpoint_request=request, operation_id="review", entries=[entry]
        )
        == result
    )
    projected, _ = read_published_projection(
        scope, result["publication"], finalized=True
    )
    assert projected.extracted_objects[0].payload["evidence_code_curies"] == ["ECO:NEW"]
    with pytest.raises(h.HistoryConflict, match="identity"):
        record_decisions(
            context,
            checkpoint_request=request,
            operation_id="review",
            entries=[{**entry, "action": "reject"}],
        )


def test_deadline_expires_without_publishing_or_resetting_on_resume(scope, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_DEADLINE_SECONDS", "1800")
    from src.models.sql.validation_review import ValidationReviewEpisode

    _, ep, _ = admitted(scope)
    wid = queue(scope, ep)
    claimed = w.claim(scope, wid)
    w.mark_submitted(scope, wid, claimed["lease_token"])
    with h.SessionLocal() as db:
        row = db.get(ValidationReviewEpisode, ep)
        future = row.started_at + timedelta(seconds=row.policy["deadline_seconds"] + 1)
    monkeypatch.setattr(a, "now", lambda: future)
    assert a.status(scope, ep)["state"] == "expired"
    assert w.recover(scope, wid) == "uncertain"
    w.finish(scope, wid, claimed["lease_token"], outcome={"late": "preserved"})
    assert not a.status(scope, ep)["ready"]
    with pytest.raises(a.ReviewStopped, match="expired"):
        queue(scope, ep)


def test_parent_quota_is_shared_by_document_artifacts_and_cannot_be_inflated(
    scope, monkeypatch
):
    from dataclasses import replace

    monkeypatch.setenv("VALIDATION_REVIEW_REVIEWER_TOOLS", "1")
    parent = a.create_scope(
        scope,
        operation_id=uuid4().hex,
        kind="workspace_operation",
        targets=2,
        episodes=2,
    )
    other_scope = replace(scope, session_id=uuid4().hex)
    _, ep1, _ = admitted(scope, parent=parent)
    _, ep2, _ = admitted(other_scope, parent=parent)
    a.reserve(scope, ep1, operation_id=uuid4().hex, charges={"reviewer_tools": 1}, request={})
    a.reserve(other_scope, ep2, operation_id=uuid4().hex, charges={"reviewer_tools": 1}, request={})
    with pytest.raises(a.ReviewStopped, match="budget_exhausted"):
        a.reserve(other_scope, ep2, operation_id=uuid4().hex, charges={"reviewer_tools": 1}, request={})
    with pytest.raises(h.HistoryConflict, match="parent coverage"):
        a.create_scope(
            scope,
            operation_id=uuid4().hex,
            kind="document_run",
            targets=1,
            episodes=1,
            parent_id=parent,
        )


def test_dependent_wave_waits_for_explicit_review_then_pins_selected_answer(scope):
    from src.lib.validation_review import scheduling, waves
    from src.lib.validation_history import selections

    aid = artifact(scope)
    first = binding(scope, aid)
    second = h.register_target(
        scope, aid, identity="dependent", original={"binding_id": "dependent"}
    )
    ep = selections.start_episode(
        scope,
        aid,
        episode={
            "episode_id": uuid4().hex,
            "reason": "two waves",
            "obligations": [
                {"target_id": first, "mode": "validation", "binding_id": "fixture"},
                {"target_id": second, "mode": "validation", "binding_id": "dependent"},
            ],
        },
    )
    sid = a.create_scope(
        scope, operation_id=uuid4().hex, kind="document_run", targets=2, episodes=1
    )
    a.attach_episode(scope, artifact_id=aid, episode_id=ep, scope_id=sid)
    [wid] = scheduling.initial(scope, ep, [{
        "operation_id": "initial",
        "receipt": {"revision": "fixed"},
        "requests": [
            {
                "target_id": first,
                "binding_id": "fixture",
                "review_episode_id": ep,
                "request": {"mention": "original"},
            }
        ],
    }])
    with h.SessionLocal() as db:
        att = db.get(Work, wid).payload["invocation"]["attempt_ids"][0]
    completion = h.complete_attempt(
        scope,
        aid,
        att,
        state="completed",
        result={"status": "resolved", "value": "selected"},
        diagnostics={},
    )
    built = []

    def build(sources):
        built.append(sources)
        return [
            {
                "target_id": second,
                "binding_id": "dependent",
                "request": {
                    "selected_inputs": {"input": sources[first]["result"]["value"]},
                    "evidence": ["original"],
                },
            }
        ]

    args = dict(
        operation_id="wave2",
        prerequisite_targets=[first],
        receipt={"revision": "dependent"},
        build_requests=build,
    )
    assert waves.advance(scope, ep, **args)["state"] == "awaiting_review"
    assert not built
    with h.SessionLocal.begin() as db:
        selections.decide_episode_in_transaction(
            db,
            scope,
            aid,
            episode_id=ep,
            operation_id="accept",
            actor={"type": "agent", "id": "reviewer"},
            entries=[
                {
                    "target_id": first,
                    "expected_version": 0,
                    "action": "accept",
                    "subject": completion,
                    "reason": "Solid",
                }
            ],
        )
    with pytest.raises(ValueError, match="selected_inputs"):
        waves.advance(
            scope,
            ep,
            **{
                **args,
                "operation_id": "bad-shape",
                "build_requests": lambda sources: [
                    {
                        "target_id": second,
                        "binding_id": "dependent",
                        "request": {"input": "stale location"},
                    }
                ],
            },
        )
    result = waves.advance(scope, ep, **args)
    assert (
        result["state"] == "queued" and result["prerequisites"][0]["target_id"] == first
    )
    with h.SessionLocal() as db:
        payload = db.get(Work, result["work_id"]).payload
        assert payload["requests"][0]["request"]["selected_inputs"] == {
            "input": "selected"
        }
        assert payload["requests"][0]["review_episode_id"] == ep
    assert not a.status(scope, ep)["ready"]
    from src.models.sql.validation_history import ValidationFact
    from src.lib.validation_review.decisions import ReviewContext

    def decide(tid, answer, action):
        op = uuid4().hex
        with h.SessionLocal.begin() as db:
            selections.decide_episode_in_transaction(
                db,
                scope,
                aid,
                episode_id=ep,
                operation_id=op,
                actor={"type": "agent", "id": "reviewer"},
                entries=[
                    {
                        "target_id": tid,
                        "expected_version": h._current(db, aid, tid)["version"],
                        "action": action,
                        "subject": answer,
                        "reason": "Explicit review",
                    }
                ],
            )
            return db.scalar(
                select(ValidationFact.id).where(
                    ValidationFact.operation_id == "decision:" + op
                )
            )

    b1 = payload["invocation"]["attempt_ids"][0]
    b1_answer = h.complete_attempt(
        scope, aid, b1, state="completed", result={"value": "B1"}, diagnostics={}
    )
    b_parent = decide(second, b1_answer, "reject")
    a_parent = decide(first, completion, "accept")
    ctx = ReviewContext(scope, ep, "reviewer")
    a2_work = scheduling.reconsider(
        ctx,
        operation_id="a2",
        parent_decision_id=a_parent,
        target_ids=[first],
        instructions="Check again",
        evidence_refs=[],
    )
    with h.SessionLocal() as db:
        a2 = db.get(Work, a2_work).payload["invocation"]["attempt_ids"][0]
    a2_answer = h.complete_attempt(
        scope, aid, a2, state="completed", result={"value": "A2"}, diagnostics={}
    )
    retry_args = dict(
        operation_id="b2",
        parent_decision_id=b_parent,
        target_ids=[second],
        instructions="Use explicitly selected prerequisite",
        evidence_refs=[],
    )
    # A new answer is not a prerequisite selection until explicitly reviewed.
    decide(first, a2_answer, "accept")
    with pytest.raises(a.ReviewStopped, match="adapter_required"):
        scheduling.reconsider(ctx, **retry_args)
    refreshed = []

    def refresh(request, sources):
        refreshed.append(sources)
        assert request["evidence"] == ["original"]
        return {"input": sources[first]["result"]["value"]}

    b2_work = scheduling.reconsider(ctx, **retry_args, refresh_inputs=refresh)
    with h.SessionLocal() as db:
        b2_payload = db.get(Work, b2_work).payload
        assert b2_payload["requests"][0]["request"]["selected_inputs"] == {
            "input": "A2"
        }
        assert b2_payload["requests"][0]["request"]["evidence"] == ["original"]
        assert (
            b2_payload["requests"][0]["prerequisites"]
            != payload["requests"][0]["prerequisites"]
        )
        assert b2_payload["receipt"] == {"revision": "dependent"}
        assert "request_id" not in b2_payload["requests"][0]["request"]
    assert scheduling.reconsider(ctx, **retry_args, refresh_inputs=refresh) == b2_work
    assert len(refreshed) == 1
    with pytest.raises(a.ReviewStopped, match="scientific_attempts"):
        scheduling.reconsider(
            ctx, **{**retry_args, "operation_id": "b3"}, refresh_inputs=refresh
        )


@pytest.mark.asyncio
async def test_fake_executor_uses_frozen_requests_and_leaves_answer_unreviewed(scope):
    from src.lib.validation_review import scheduling, execution
    from src.models.sql.validation_history import ValidationFact

    aid, ep, _ = admitted(scope)
    with h.SessionLocal() as db:
        tid = db.scalar(
            select(ValidationFact.id).where(
                ValidationFact.artifact_id == aid, ValidationFact.kind == "target"
            )
        )
    [wid] = scheduling.initial(scope, ep, [{
        "operation_id": "initial",
        "receipt": {"revision": "custom-7"},
        "requests": [
            {
                "target_id": tid,
                "binding_id": "fixture",
                "review_episode_id": ep,
                "request": {"mention": "original"},
            }
        ],
    }])
    calls = []

    async def fake(payload):
        calls.append(payload)
        assert payload["receipt"] == {"revision": "custom-7"}
        return [
            execution.ValidatorOutcome(
                attempt,
                "completed",
                {"status": "unresolved", "caveat": "ambiguous"},
                {},
            )
            for attempt in payload["invocation"]["attempt_ids"]
        ]

    assert (await execution.execute(scope, wid, call=fake))["state"] == "completed"
    assert (await execution.execute(scope, wid, call=fake))["state"] == "not_claimed"
    assert len(calls) == 1
    assert not a.status(scope, ep)["ready"]


def test_grouped_public_review_accepts_caveat_and_unresolved_but_omissions_stay_pending(
    scope, tmp_path, monkeypatch
):
    from src.lib.domain_packs.validation_registry import DomainPackValidationRegistry
    from src.lib.domain_packs.input_selectors import build_domain_validation_request
    from src.lib.domain_packs.validator_dispatch import ValidatorDispatchJob
    from src.lib.domain_packs.materialization import ValidatorResultMaterializationInput
    from src.lib.validation_history import runtime, selections
    from src.lib.validation_history.candidates import retain_candidates
    from src.lib.validation_review.decisions import ReviewContext, record_decisions
    from src.lib.domain_envelopes.persistence import DomainEnvelopeCheckpointRequest
    from src.schemas.domain_envelope import DomainEnvelope, CuratableObjectEnvelope
    from src.schemas.domain_validator import DomainValidatorResultBase
    from tests.unit.lib.domain_packs.test_validator_dispatch import (
        _multivalued_dispatch_pack,
        _result_payload,
    )

    pack = _multivalued_dispatch_pack(tmp_path)
    monkeypatch.setattr(
        "src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id",
        lambda _: pack,
    )
    env = DomainEnvelope(
        envelope_id=uuid4().hex,
        domain_pack_id=pack.pack_id,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="Annotation",
                pending_ref_id=f"obj-{i}",
                payload={"evidence_code_curies": [f"eco:{i}"]},
            )
            for i in range(5)
        ],
    )
    env = runtime.capture_extraction(
        scope=scope,
        producer_id=uuid4().hex,
        typed=env.model_dump(mode="json"),
        envelope=env,
        provenance={},
    )
    aid = env.metadata["validation_history"]["artifact_id"]
    bound = runtime.CapturedArtifact(scope, aid)
    matches = DomainPackValidationRegistry.from_domain_pack(pack).match_bindings(env)
    env = selections.declare_envelope_episode(bound, env, matches)
    ep = env.metadata["review_episode_id"]
    sid = a.create_scope(
        scope, operation_id=uuid4().hex, kind="document_run", targets=5, episodes=1
    )
    a.attach_episode(scope, artifact_id=aid, episode_id=ep, scope_id=sid)
    jobs = [
        ValidatorDispatchJob(
            match, build_domain_validation_request(match).request, history_episode_id=ep
        )
        for match in matches
    ]
    invocation = runtime.begin_jobs(
        bound, jobs, operation_id="group", receipt={"revision": "fixture"}
    )
    results = []
    for i, job in enumerate(jobs):
        data = _result_payload(
            job.request,
            status="unresolved" if i == 2 else "resolved",
            resolved_values={} if i == 2 else {"curie": f"ECO:{i}"},
        )
        data["resolved_objects"] = []
        data["unresolved_questions"] = ["A caveat remains"] if i == 1 else []
        results.append(DomainValidatorResultBase.model_validate(data))
    runtime.complete_jobs(bound, invocation, results)
    env = retain_candidates(
        env,
        [
            ValidatorResultMaterializationInput(j.match, j.request, r)
            for j, r in zip(jobs, results)
        ],
        scope=scope,
        source_envelope_revision=1,
    ).envelope
    entries = []
    for i, (job, attempt_id) in enumerate(zip(jobs, invocation["attempt_ids"])):
        if i == 4:
            continue
        tid = runtime.request_target(bound, job)
        entries.append(
            {
                "target_id": tid,
                "decision_unit_id": tid,
                "logical_attempt_id": attempt_id,
                "expected_version": 0,
                "action": "reject" if i == 3 else "accept",
                "reason": "Explicit model judgment",
            }
        )
    output = record_decisions(
        ReviewContext(scope, ep, "reviewer"),
        operation_id="group-review",
        entries=entries,
        checkpoint_request=DomainEnvelopeCheckpointRequest(
            project_key="fixture",
            envelope=env,
            expected_revision=0,
            document_id=scope.document_id,
            adapter_key="fixture",
            source_extraction_result_id=uuid4(),
        ),
    )
    assert not output["ready"] and len(output["applied"]) == 4
    manifest = selections.read_manifest(scope, aid, episode_id=ep)
    assert sum(unit["review"] == "accept" for unit in manifest["units"]) == 3
    assert any(
        unit["scientific_status"] == "unresolved" and unit["eligible"]
        for unit in manifest["units"]
    )
    assert len({item["target_id"] for item in manifest["blockers"]}) == 2


def test_uncertain_attempt_can_be_acknowledged_without_fabricating_a_completion(scope):
    from src.lib.validation_review import scheduling
    from src.lib.validation_history import selections
    from src.models.sql.validation_history import ValidationFact

    aid, ep, _ = admitted(scope)
    with h.SessionLocal() as db:
        tid = db.scalar(
            select(ValidationFact.id).where(
                ValidationFact.artifact_id == aid, ValidationFact.kind == "target"
            )
        )
    [wid] = scheduling.initial(scope, ep, [{
        "operation_id": "initial",
        "receipt": {"revision": "fixed"},
        "requests": [
            {
                "target_id": tid,
                "binding_id": "fixture",
                "review_episode_id": ep,
                "request": {"mention": "original"},
            }
        ],
    }])
    claim = w.claim(scope, wid)
    w.mark_submitted(scope, wid, claim["lease_token"])
    w.mark_uncertain(scope, wid, claim["lease_token"], reason="worker_disconnected")
    att = claim["payload"]["invocation"]["attempt_ids"][0]
    with h.SessionLocal.begin() as db:
        selections.decide_episode_in_transaction(
            db,
            scope,
            aid,
            episode_id=ep,
            operation_id="ack",
            actor={"type": "agent", "id": "reviewer"},
            entries=[
                {
                    "target_id": tid,
                    "expected_version": 0,
                    "action": "acknowledge_failure",
                    "subject": att,
                    "reason": "Outcome is unknown",
                }
            ],
        )
        assert not db.scalar(
            select(ValidationFact.id).where(
                ValidationFact.artifact_id == aid, ValidationFact.kind == "completion"
            )
        )
    # An acknowledged unknown attempt must not prevent a successful retry from
    # becoming ready, even when the original provider never supplies an answer.
    from src.lib.validation_review.decisions import ReviewContext

    with h.SessionLocal() as db:
        parent = db.scalar(
            select(ValidationFact.id).where(
                ValidationFact.artifact_id == aid,
                ValidationFact.operation_id == "decision:ack",
            )
        )
    retry = scheduling.reconsider(
        ReviewContext(scope, ep, "reviewer"),
        operation_id="retry",
        parent_decision_id=parent,
        target_ids=[tid],
        instructions="Try again",
        evidence_refs=[],
    )
    with h.SessionLocal() as db:
        retry_attempt = db.get(Work, retry).payload["invocation"]["attempt_ids"][0]
    answer = h.complete_attempt(
        scope,
        aid,
        retry_attempt,
        state="completed",
        result={"value": "good"},
        diagnostics={},
    )
    with h.SessionLocal.begin() as db:
        selections.decide_episode_in_transaction(
            db,
            scope,
            aid,
            episode_id=ep,
            operation_id="accept-retry",
            actor={"type": "agent", "id": "reviewer"},
            entries=[
                {
                    "target_id": tid,
                    "expected_version": h._current(db, aid, tid)["version"],
                    "action": "accept",
                    "subject": answer,
                    "reason": "Solid",
                }
            ],
        )
    assert a.status(scope, ep)["ready"]
    late = h.complete_attempt(
        scope,
        aid,
        att,
        state="completed",
        result={"status": "resolved", "value": "late"},
        diagnostics={},
    )
    manifest = selections.read_manifest(scope, aid, episode_id=ep)
    assert not manifest["ready"]
    assert any(item["code"] == "answer_review_pending" for item in manifest["blockers"])
    assert h.read_fact(scope, aid, late)["content"]["result"]["value"] == "late"


def test_live_lease_heartbeat_and_recovery_cancellation_keep_fixed_deadline(
    scope, monkeypatch
):
    from src.models.sql.validation_review import ValidationReviewEpisode

    _, ep, _ = admitted(scope)
    wid = queue(scope, ep)
    claim = w.claim(scope, wid)
    w.mark_submitted(scope, wid, claim["lease_token"])
    with h.SessionLocal() as db:
        started = db.get(ValidationReviewEpisode, ep).started_at
    future = a.now() + timedelta(seconds=40)
    monkeypatch.setattr(w, "now", lambda: future)
    w.heartbeat(scope, wid, claim["lease_token"])
    future += timedelta(seconds=40)
    assert w.recover(scope, wid) == "submitted"  # past original 60s lease
    with h.SessionLocal() as db:
        assert db.get(ValidationReviewEpisode, ep).started_at == started
    with pytest.raises(a.ReviewStopped, match="lease_lost"):
        w.heartbeat(scope, wid, "wrong-token")
    a.cancel(scope, ep, actor_id=scope.owner_id, reason="Explicit stop")
    with pytest.raises(a.ReviewStopped, match="cancelled"):
        w.heartbeat(scope, wid, claim["lease_token"])
    assert w.recover(scope, wid) == "uncertain"
    w.finish(scope, wid, claim["lease_token"], outcome={"answer": "late"})
    assert a.status(scope, ep)["state"] == "cancelled"


def test_requeued_work_can_be_cancelled_without_audit_identity_collision(scope):
    _, ep, _ = admitted(scope)
    wid = queue(scope, ep)
    w.claim(scope, wid)
    expire(wid)
    assert w.recover(scope, wid) == "queued"
    a.cancel(scope, ep, actor_id=scope.owner_id, reason="Stop recovered work")
    assert w.recover(scope, wid) == "cancelled"
    assert w.recover(scope, wid) == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("sdk_wrapped", [False, True])
async def test_pre_send_refusal_records_reason_without_unknown_completion(
    scope, monkeypatch, sdk_wrapped
):
    from src.lib.validation_review import scheduling, execution
    from src.models.sql.validation_history import ValidationFact

    aid, ep, _ = admitted(scope)
    with h.SessionLocal() as db:
        tid = db.scalar(
            select(ValidationFact.id).where(
                ValidationFact.artifact_id == aid, ValidationFact.kind == "target"
            )
        )
    [wid] = scheduling.initial(scope, ep, [{
        "operation_id": "initial",
        "receipt": {},
        "requests": [
            {
                "target_id": tid,
                "binding_id": "fixture",
                "review_episode_id": ep,
                "request": {},
            }
        ],
    }])

    reports = []
    monkeypatch.setattr(
        "src.lib.validation_review.audit.report_operational_failure", reports.append
    )

    async def refuse(_):
        try:
            raise a.ReviewStopped("budget_exhausted", resource="initial_tokens")
        except a.ReviewStopped as stop:
            if sdk_wrapped:
                from agents import UserError

                raise UserError("SDK tool failed") from stop
            raise

    with pytest.raises(a.ReviewStopped, match="budget_exhausted"):
        await execution.execute(scope, wid, call=refuse)
    assert not reports
    with h.SessionLocal() as db:
        row = db.get(Work, wid)
        assert row.outcome == {
            "state": "not_admitted",
            "reason": "budget_exhausted",
            "resource": "initial_tokens",
        }
        completion = db.scalar(
            select(ValidationFact).where(
                ValidationFact.artifact_id == aid, ValidationFact.kind == "completion"
            )
        )
        assert h._content(db, completion)["state"] == "failed"
        assert not db.scalar(
            select(ValidationFact).where(
                ValidationFact.artifact_id == aid,
                ValidationFact.kind == "review_uncertainty",
            )
        )


def test_warning_thresholds_are_durable_and_idempotent(scope, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_REVIEWER_TOOLS", "256")
    from src.models.sql.validation_history import ValidationFact

    aid, ep, _ = admitted(scope)
    for op, count in (("warning", 192), ("critical", 39)):
        a.reserve(
            scope, ep, operation_id=op, charges={"reviewer_tools": count}, request={}
        )
        a.reserve(
            scope, ep, operation_id=op, charges={"reviewer_tools": count}, request={}
        )
    with h.SessionLocal() as db:
        facts = list(
            db.scalars(
                select(ValidationFact).where(
                    ValidationFact.artifact_id == aid,
                    ValidationFact.kind == "review_budget_warning",
                )
            )
        )
        assert len(facts) == 4  # run and episode at both thresholds
        assert {h._content(db, f)["threshold"] for f in facts} == {75, 90}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_limit", [256, 1])
async def test_real_runner_factory_tools_and_measured_seam_with_fake_provider(
    scope, monkeypatch, tool_limit
):
    from unittest.mock import AsyncMock
    from agents import Agent, RunConfig
    from src.lib.validation_review import reviewer
    from src.lib.validation_review.continuation import ReviewerStalled
    from src.lib.validation_review.decisions import ReviewContext
    from src.lib.observability.cost_context import attach_agent_cost_identity
    from tests.integration.persistence.test_selected_value_authority import answer
    from tests.unit.lib.openai_agents.test_model_request_measurement import (
        FakeResponsesWSModel,
        _tool_call,
        _final,
    )

    reports = []
    monkeypatch.setattr(
        "src.lib.validation_review.audit.report_operational_failure", reports.append
    )
    monkeypatch.setenv("VALIDATION_REVIEW_REVIEWER_TOOLS", str(tool_limit))
    monkeypatch.setenv("VALIDATION_REVIEW_INITIAL_CORRECTIVE_CONTINUATIONS", "0")
    aid, ep, _ = admitted(scope)
    answer(scope, aid, binding(scope, aid))
    monkeypatch.setenv(
        "AGENT_MODEL_CAPACITY_OVERRIDES_JSON",
        '{"gpt-test":{"context_window_tokens":1050000,"max_input_tokens":922000,"max_output_tokens":128000}}',
    )
    monkeypatch.setattr(
        "src.lib.openai_agents.context_capacity.NativeCapacityRequest.count",
        AsyncMock(return_value=1000),
    )
    model = FakeResponsesWSModel(
        [
            _tool_call(
                "read_validation_history",
                "bad",
                '{"fact_id":"missing","sha256":"missing","offset":0}',
            ),
            _tool_call("get_validation_review_status", "status"),
            _final("Still pending"),
        ]
    )
    agent = Agent(name="reviewer", model=model, instructions="Review the ledger")
    attach_agent_cost_identity(
        agent, {"agent_id": "validation_reviewer", "agent_role": "supervisor"}
    )
    monkeypatch.setattr(
        "src.lib.agent_studio.catalog_service.get_agent_by_id",
        lambda *args, **kwargs: agent,
    )
    context = ReviewContext(scope, ep, "reviewer")
    configured = reviewer.create_reviewer(
        context, checkpoint_provider=lambda: None, authenticated_groups=[]
    )
    result = await reviewer.run(
        context, configured, input="Review", run_config=RunConfig(tracing_disabled=True)
    )
    calls = 3 if tool_limit == 256 else 2
    if tool_limit == 256:
        assert result["output"] == "Still pending"
        # The scripted reviewer read status but left its eligible answer undecided.
        assert result["reason"] == "reviewer_stalled"
        assert len(reports) == 1 and isinstance(reports[0], ReviewerStalled)
    else:
        assert result["state"] == "needs_curator_review"
        assert (
            result["reason"] == "budget_exhausted"
            and result["resource"] == "reviewer_tools"
        )
        assert not reports
    assert len(model.calls) == calls
    budget = a.status(scope, ep)["budgets"][-1]["remaining"]
    assert budget["reviewer_turns"] is None
    assert budget["reviewer_tools"] == max(0, tool_limit - 2)
    assert "reviewer_tokens" not in budget
    assert a.status(scope, ep)["budgets"][-1]["provider_usage"]["reported_tokens"]["reviewer_tokens"] == calls * 1280
    assert not result["review"]["ready"]
    a.cancel(scope, ep, actor_id=scope.owner_id, reason="Done reviewing")
    stopped = await reviewer.run(
        context, configured, input="Review", run_config=RunConfig(tracing_disabled=True)
    )
    assert (
        stopped["state"] == "needs_curator_review" and stopped["reason"] == "cancelled"
    )
    assert len(model.calls) == calls


def test_32_target_run_shares_16_extra_allowance_across_two_episodes(scope):
    from src.lib.validation_history import selections

    sid = a.create_scope(
        scope, operation_id=uuid4().hex, kind="document_run", targets=32, episodes=2
    )
    episodes = []
    for index in range(2):
        aid = h.capture_baseline(
            scope,
            producer_id=f"step:{index}",
            subject_kind="extracted",
            typed={"mention": "original"},
            normalized={"items": []},
            provenance={},
        )
        targets = [
            h.register_target(
                scope, aid, identity=f"target:{n}", original={"binding_id": "fixture"}
            )
            for n in range(16)
        ]
        ep = selections.start_episode(
            scope,
            aid,
            episode={
                "episode_id": uuid4().hex,
                "reason": "Extraction step",
                "obligations": [
                    {"target_id": tid, "mode": "validation", "binding_id": "fixture"}
                    for tid in targets
                ],
            },
        )
        a.attach_episode(scope, artifact_id=aid, episode_id=ep, scope_id=sid)
        episodes.append(ep)
    a.reserve(
        scope,
        episodes[0],
        operation_id="sixteen-extras",
        charges={"extra_attempts": 16},
        request={},
    )
    # Whole-review extra_per_run ceiling is retired: >16 extra attempts succeed
    # while per-target attempts_per_target remains enforced separately.
    a.reserve(
        scope,
        episodes[1],
        operation_id="seventeenth",
        charges={"extra_attempts": 1},
        request={},
    )
    remaining = a.status(scope, episodes[1])["budgets"][0]["remaining"]
    assert remaining["extra_attempts"] is None


@pytest.mark.parametrize("expired", [False, True])
def test_late_answer_reopens_public_review_without_refilling_budgets(
    scope, scenario, monkeypatch, expired
):
    monkeypatch.setenv("VALIDATION_REVIEW_DEADLINE_SECONDS", "1800")
    from copy import deepcopy
    from dataclasses import replace
    from src.lib.validation_review import scheduling
    from src.lib.validation_review.decisions import ReviewContext, record_decisions
    from src.lib.domain_envelopes.persistence import DomainEnvelopeCheckpointRequest
    from src.lib.validation_history.projection import read_published_projection
    from src.models.sql.validation_history import ValidationFact
    from src.models.sql.validation_review import ValidationReviewEpisode

    x = scenario
    old_answer = h.read_fact(scope, x.aid, x.first)
    old_attempt = h.read_fact(scope, x.aid, old_answer["parent_id"])
    x.episode_fn()
    sid = a.create_scope(
        scope, operation_id=uuid4().hex, kind="document_run", targets=1, episodes=1
    )
    a.attach_episode(scope, artifact_id=x.aid, episode_id=x.episode, scope_id=sid)
    request = deepcopy(old_attempt["content"]["input"])
    request["review_episode_id"] = x.episode
    [wid] = scheduling.initial(scope, x.episode, [{
        "operation_id": "unknown",
        "requests": [request],
        "receipt": {"revision": "saved"},
    }])
    claimed = w.claim(scope, wid)
    w.mark_submitted(scope, wid, claimed["lease_token"])
    w.mark_uncertain(scope, wid, claimed["lease_token"], reason="disconnected")
    original_attempt = claimed["payload"]["invocation"]["attempt_ids"][0]
    context = ReviewContext(scope, x.episode, "reviewer")
    checkpoint = DomainEnvelopeCheckpointRequest(
        project_key="fixture",
        envelope=x.env,
        expected_revision=x.revision,
        document_id=scope.document_id,
        adapter_key="fixture",
        source_extraction_result_id=x.source,
    )

    def decide(attempt, action):
        nonlocal checkpoint
        with h.SessionLocal() as db:
            version = h._current(db, x.aid, x.target)["version"]
        response = record_decisions(
            context,
            checkpoint_request=checkpoint,
            operation_id=uuid4().hex,
            entries=[
                {
                    "target_id": x.target,
                    "decision_unit_id": x.target,
                    "logical_attempt_id": attempt,
                    "expected_version": version,
                    "action": action,
                    "reason": "Explicit review",
                }
            ],
        )
        projected, _ = read_published_projection(scope, response["publication"])
        checkpoint = replace(
            checkpoint,
            envelope=projected,
            expected_revision=response["envelope_revision"],
        )
        return response

    acknowledged = decide(original_attempt, "acknowledge_failure")
    retry = scheduling.reconsider(
        context,
        operation_id="retry",
        parent_decision_id=acknowledged["decision_id"],
        target_ids=[x.target],
        instructions="Check original supplied evidence",
        evidence_refs=[],
    )
    with h.SessionLocal() as db:
        attempt = db.get(Work, retry).payload["invocation"]["attempt_ids"][0]
    retry_completion = h.complete_attempt(
        scope,
        x.aid,
        attempt,
        state="completed",
        result=old_answer["content"]["result"],
        diagnostics={},
    )
    # Actor adapters retain the normalized candidate after durable completion,
    # exactly as existing runtime producers do before public publication.
    from src.lib.validation_history.candidates import retain_candidates
    from src.lib.domain_packs.validation_registry import DomainPackValidationRegistry
    from src.lib.domain_packs.materialization import ValidatorResultMaterializationInput
    from src.schemas.domain_validator import (
        DomainValidationRequest,
        DomainValidatorResultBase,
    )

    completion = h.read_fact(scope, x.aid, retry_completion)
    result = DomainValidatorResultBase.model_validate(completion["content"]["result"])
    result._history_ref = {
        "artifact_id": x.aid,
        "session_id": scope.session_id,
        "attempt_id": attempt,
        "fact_id": retry_completion,
        "body_sha256": completion["sha256"],
        "execution_state": "completed",
        "sequence": completion["sequence"],
        "created_at": completion["created_at"],
    }
    match = DomainPackValidationRegistry.from_domain_pack(x.pack).match_bindings(x.env)[
        0
    ]
    retained = retain_candidates(
        checkpoint.envelope,
        [
            ValidatorResultMaterializationInput(
                match,
                DomainValidationRequest.model_validate(request["request"]),
                result,
            )
        ],
        scope=scope,
        source_envelope_revision=checkpoint.expected_revision,
    )
    checkpoint = replace(checkpoint, envelope=retained.envelope)
    assert decide(attempt, "accept")["ready"]
    before = a.status(scope, x.episode)
    with h.SessionLocal() as db:
        ep = db.get(ValidationReviewEpisode, x.episode)
        assert ep.state == "complete"
        started, deadline = ep.started_at, ep.policy["deadline_seconds"]
    h.complete_attempt(
        scope,
        x.aid,
        original_attempt,
        state="completed",
        result=old_answer["content"]["result"],
        diagnostics={},
    )
    if expired:
        monkeypatch.setattr(a, "now", lambda: started + timedelta(seconds=deadline + 1))
    status = a.status(scope, x.episode)
    assert not status["ready"] and status["state"] == (
        "expired" if expired else "pending"
    )
    assert status["budgets"] == before["budgets"]
    if expired:
        with pytest.raises(a.ReviewStopped, match="expired"):
            decide(original_attempt, "reject")
    else:
        rejected = decide(original_attempt, "reject")
        assert not rejected[
            "ready"
        ]  # C keeps the selection, but the latest review is reject.
        assert decide(attempt, "accept")[
            "ready"
        ]  # explicit reaffirmation, never autoaccept
        assert h.complete_attempt(
            scope,
            x.aid,
            original_attempt,
            state="completed",
            result=old_answer["content"]["result"],
            diagnostics={},
        )
        assert a.status(scope, x.episode)[
            "ready"
        ]  # identical late completion cannot reopen again
    with h.SessionLocal() as db:
        assert db.get(ValidationReviewEpisode, x.episode).started_at == started
        assert db.scalar(
            select(ValidationFact.id).where(
                ValidationFact.artifact_id == x.aid,
                ValidationFact.kind == "review_reopened",
            )
        )


def test_discovered_coverage_preserves_shared_extra_cap_and_frozen_policy(scope, monkeypatch):
    """Discovering more extraction artifacts keeps frozen policy and uncapped extra attempts."""
    sid = a.create_scope(scope, operation_id="chat-turn", kind="discovered_document_run", targets=0, episodes=0)
    episodes = []
    for index in range(17):
        aid = h.capture_baseline(scope, producer_id=f"extract-{index}", subject_kind="extracted",
            typed={}, normalized={}, provenance={})
        tid = binding(scope, aid)
        ep = episode(scope, aid, tid)
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert list(pool.map(lambda _: a.attach_episode(scope, artifact_id=aid,
                episode_id=ep, scope_id=sid), range(2))) == [ep, ep]
        episodes.append(ep)
        a.reserve(scope, ep, operation_id="retry", charges={"extra_attempts": 1}, request={})
        if index == 0:
            monkeypatch.setenv("VALIDATION_REVIEW_INSTRUCTION_CHARS", "12345")
    from src.models.sql.validation_review import ValidationReviewCoverage, ValidationReviewScope
    with h.SessionLocal() as db:
        rows = db.scalars(select(ValidationReviewCoverage).where(ValidationReviewCoverage.scope_id == sid)).all()
        assert len(rows) == 17
        assert all(row.allowances["extra_attempts"] is None for row in rows)
        scope_row = db.get(ValidationReviewScope, sid)
        assert scope_row.contract["allowances"]["extra_attempts"] is None
        assert scope_row.contract["policy"]["instruction_chars"] == 8000
    remaining = a.status(scope, episodes[-1])["budgets"][0]["remaining"]
    assert remaining["extra_attempts"] is None


def test_over_100_decisions_and_over_100_evidence_refs_succeed_without_whole_review_ceilings(
    scope, monkeypatch
):
    """Retiring VALIDATION_REVIEW_DECISION_ENTRIES and VALIDATION_REVIEW_EVIDENCE_REFS lets large papers complete in one call."""
    from types import SimpleNamespace
    from src.lib.validation_history import selections
    from src.lib.validation_review import decisions as decisions_module
    from src.lib.validation_review import scheduling
    from src.lib.validation_review.decisions import ReviewContext, record_decisions
    from src.models.sql.validation_history import ValidationFact
    from src.models.sql.validation_review import ValidationReviewWork as Work

    count = 105
    aid = h.capture_baseline(
        scope,
        producer_id="large-paper",
        subject_kind="extracted",
        typed={"items": list(range(count))},
        normalized={"items": list(range(count))},
        provenance={},
    )
    targets = [
        h.register_target(
            scope, aid, identity=f"target:{idx}", original={"binding_id": "fixture"}
        )
        for idx in range(count)
    ]
    ep = selections.start_episode(
        scope,
        aid,
        episode={
            "episode_id": uuid4().hex,
            "reason": "Large paper extraction",
            "obligations": [
                {"target_id": tid, "mode": "validation", "binding_id": "fixture"}
                for tid in targets
            ],
        },
    )
    sid = a.create_scope(
        scope, operation_id=uuid4().hex, kind="document_run", targets=count, episodes=1
    )
    a.attach_episode(scope, artifact_id=aid, episode_id=ep, scope_id=sid)

    # Record and complete initial validation attempts for all 105 targets.
    wids = scheduling.initial(
        scope,
        ep,
        [
            {
                "operation_id": f"init-{idx}",
                "requests": [
                    {
                        "target_id": tid,
                        "binding_id": "fixture",
                        "review_episode_id": ep,
                        "request": {"evidence": f"ev-{idx}"},
                    }
                ],
                "receipt": {"agent_key": "fixture"},
            }
            for idx, tid in enumerate(targets)
        ],
    )
    attempt_ids = []
    with h.SessionLocal() as db:
        for wid in wids:
            attempt_ids.append(db.get(Work, wid).payload["invocation"]["attempt_ids"][0])
    for idx, att_id in enumerate(attempt_ids):
        h.complete_attempt(
            scope,
            aid,
            att_id,
            state="completed",
            result={"value": f"proposed-{idx}"},
            diagnostics={},
        )

    def _decide_only(db, hscope, *, checkpoint_request, episode_id, operation_id, actor, entries):
        selections.decide_episode_in_transaction(
            db,
            hscope,
            aid,
            episode_id=episode_id,
            operation_id=operation_id,
            actor=actor,
            entries=entries,
        )
        return (
            SimpleNamespace(metadata={"selected_projection": {"publication_id": "pub-105"}}),
            {"ready": False, "obligations": [], "blockers": []},
            SimpleNamespace(revision=1),
        )

    monkeypatch.setattr(decisions_module, "publish_decisions_in_transaction", _decide_only)
    checkpoint_stub = SimpleNamespace(
        envelope=SimpleNamespace(metadata={"validation_history": {"artifact_id": aid}})
    )

    # Record 105 review decisions in ONE atomic call (formerly blocked at 100).
    context = ReviewContext(scope, ep, "reviewer")
    decision_entries = [
        {
            "target_id": tid,
            "decision_unit_id": tid,
            "logical_attempt_id": att_id,
            "expected_version": 0,
            "action": "reject",
            "reason": "Needs follow-up check",
        }
        for tid, att_id in zip(targets, attempt_ids, strict=True)
    ]
    assert len(decision_entries) == count
    decision_res = record_decisions(
        context,
        checkpoint_request=checkpoint_stub,
        operation_id="reject-all-105",
        entries=decision_entries,
    )
    assert len(decision_res["applied"]) == count
    parent_decision_id = decision_res["decision_id"]
    with h.SessionLocal() as db:
        assert (
            db.scalar(
                select(ValidationFact.id).where(ValidationFact.id == parent_decision_id)
            )
            == parent_decision_id
        )
        baseline_sha = h._artifact(db, aid, scope).baseline_sha

    # Request reconsideration naming all 105 targets (>16 per-run, >64 per-batch)
    # AND 105 evidence refs (>100) in ONE call.
    evidence_refs = [{"fact_id": "baseline", "sha256": baseline_sha} for _ in range(count)]
    wid = scheduling.reconsider(
        context,
        operation_id="reconsider-all-105",
        parent_decision_id=parent_decision_id,
        target_ids=targets,
        instructions="Recheck all 105 targets with full evidence",
        evidence_refs=evidence_refs,
    )
    assert wid
    # Per-target attempts_per_target=2 is STILL enforced: a 3rd attempt on targets[0] stops.
    with pytest.raises(a.ReviewStopped) as exc_info:
        scheduling.reconsider(
            context,
            operation_id="third-attempt-blocked",
            parent_decision_id=parent_decision_id,
            target_ids=[targets[0]],
            instructions="Third attempt should stop at attempts_per_target=2",
            evidence_refs=[],
        )
    assert exc_info.value.reason == "scientific_attempts_exhausted"


def test_migration_f2247a1b2c3d_strips_retired_policy_keys_from_existing_rows(scope):
    """Pre-existing scopes/episodes carrying retired whole-review ceiling keys deserialize after migration."""
    import importlib.util
    from pathlib import Path
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy import text
    from src.lib.validation_review.policy import ReviewLimits
    from src.models.sql.validation_review import (
        ValidationReviewEpisode,
        ValidationReviewScope,
    )

    aid, ep, sid = admitted(scope)
    legacy_keys = {
        "extra_per_run": 16,
        "extra_per_batch": 64,
        "decision_entries": 100,
        "evidence_refs": 100,
    }
    with h.SessionLocal.begin() as db:
        # Simulate pre-upgrade persisted rows written before f2247a1b2c3d.
        db.execute(
            text(
                "ALTER TABLE validation_review_scopes "
                "DISABLE TRIGGER protect_validation_review_scopes"
            )
        )
        db.execute(
            text(
                "ALTER TABLE validation_review_episodes "
                "DISABLE TRIGGER protect_validation_review_episodes"
            )
        )
        try:
            scope_row = db.get(ValidationReviewScope, sid)
            ep_row = db.get(ValidationReviewEpisode, ep)
            assert scope_row is not None and ep_row is not None
            scope_row.contract = {
                **scope_row.contract,
                "policy": {**scope_row.contract["policy"], **legacy_keys},
                "allowances": {**scope_row.contract["allowances"], "extra_attempts": 16},
            }
            ep_row.policy = {**ep_row.policy, **legacy_keys}
            ep_row.allowances = {**ep_row.allowances, "extra_attempts": 16}
            db.flush()
        finally:
            db.execute(
                text(
                    "ALTER TABLE validation_review_scopes "
                    "ENABLE TRIGGER protect_validation_review_scopes"
                )
            )
            db.execute(
                text(
                    "ALTER TABLE validation_review_episodes "
                    "ENABLE TRIGGER protect_validation_review_episodes"
                )
            )

    migration_path = (
        Path(__file__).resolve().parents[3]
        / "alembic"
        / "versions"
        / "f2247a1b2c3d_retire_whole_review_ceiling_policy_keys.py"
    )
    spec = importlib.util.spec_from_file_location("mig_f2247a1b2c3d", migration_path)
    assert spec is not None and spec.loader is not None
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)

    with h.SessionLocal.begin() as db:
        conn = db.connection()
        ctx = MigrationContext.configure(conn)
        orig_op = mig.op
        mig.op = Operations(ctx)
        try:
            mig.upgrade()
        finally:
            mig.op = orig_op

    with h.SessionLocal() as db:
        scope_row = db.get(ValidationReviewScope, sid)
        ep_row = db.get(ValidationReviewEpisode, ep)
        assert scope_row is not None and ep_row is not None
        for key in legacy_keys:
            assert key not in scope_row.contract["policy"]
            assert key not in ep_row.policy
        assert scope_row.contract["allowances"]["extra_attempts"] is None
        assert ep_row.allowances["extra_attempts"] is None
        # Deserialization into ReviewLimits succeeds cleanly
        assert isinstance(ReviewLimits(**scope_row.contract["policy"]), ReviewLimits)
        assert isinstance(ReviewLimits(**ep_row.policy), ReviewLimits)


def test_curator_can_grant_new_bounded_round_without_erasing_usage(scope, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_REVIEWER_TURNS", "64")
    monkeypatch.setenv("VALIDATION_REVIEW_REVIEWER_TOOLS", "256")
    monkeypatch.setenv("VALIDATION_REVIEW_DEADLINE_SECONDS", "1800")
    from src.models.sql.validation_review import ValidationReviewScope, ValidationReviewEpisode
    aid, old, old_scope = admitted(scope)
    with h.SessionLocal.begin() as db:
        prior = db.get(ValidationReviewEpisode, old)
        prior.charged = dict(prior.allowances)
        prior.started_at = a.now() - timedelta(days=1)
        old_charges = dict(prior.charged)
    with h.SessionLocal() as db:
        old_fact = h._fact(db, aid, old)
        target = h._content(db, old_fact)['obligations'][0]['target_id']
    new = episode(scope, aid, target)
    parent = a.create_scope(scope, operation_id='explicit-curator-action',
                            kind='workspace_operation', targets=1, episodes=1)
    child = a.create_scope(scope, operation_id='explicit-curator-action:document',
                           kind='document_run', targets=1, episodes=1, parent_id=parent)
    args = dict(artifact_id=aid, episode_id=new, scope_id=child, predecessor_id=old,
                renewal_actor_id=scope.owner_id, renewal_reason='Curator requested another round',
                curator_round=True)
    assert a.attach_episode(scope, **args) == new
    rid = a.reserve(scope, new, operation_id='provider:new-call', charges={'reviewer_tokens': 0}, request={'usage_metered': True})
    a.reconcile(scope, new, rid, actual={'reviewer_tokens': 100})
    assert a.attach_episode(scope, **args) == new
    with h.SessionLocal() as db:
        assert db.get(ValidationReviewEpisode, old).charged == old_charges
        assert db.get(ValidationReviewEpisode, new).charged == {'reviewer_tokens': 100}
        assert db.get(ValidationReviewScope, child).charged == {'reviewer_tokens': 100}
    with pytest.raises(a.ReviewStopped, match='superseded'):
        a.reserve(scope, old, operation_id='late-call', charges={'reviewer_tokens': 0}, request={'usage_metered': True})


def test_fresh_round_requires_explicit_curator_and_workspace_parent(scope):
    aid, old, old_scope = admitted(scope)
    with h.SessionLocal() as db:
        target = h._content(db, h._fact(db, aid, old))['obligations'][0]['target_id']
    new = episode(scope, aid, target)
    child = a.create_scope(scope, operation_id=uuid4().hex,
                           kind='document_run', targets=1, episodes=1)
    with pytest.raises(h.HistoryConflict, match='workspace operation'):
        a.attach_episode(scope, artifact_id=aid, episode_id=new, scope_id=child,
                         predecessor_id=old, renewal_actor_id=scope.owner_id,
                         renewal_reason='Explicit', curator_round=True)
    parent = a.create_scope(scope, operation_id=uuid4().hex,
                            kind='workspace_operation', targets=1, episodes=1)
    child = a.create_scope(scope, operation_id=uuid4().hex,
                           kind='document_run', targets=1, episodes=1, parent_id=parent)
    with pytest.raises(h.HistoryAccessError, match='authenticated owner'):
        a.attach_episode(scope, artifact_id=aid, episode_id=new, scope_id=child,
                         predecessor_id=old, renewal_actor_id='not-owner',
                         renewal_reason='Explicit', curator_round=True)


@pytest.mark.parametrize('state', ['cancelled', 'expired', 'exhausted'])
def test_curator_decision_is_independent_of_machine_allowance(scope, scenario, state, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_REVIEWER_TURNS", "64")
    monkeypatch.setenv("VALIDATION_REVIEW_REVIEWER_TOOLS", "256")
    monkeypatch.setenv("VALIDATION_REVIEW_DEADLINE_SECONDS", "1800")
    from src.lib.validation_review.decisions import ReviewContext, record_decisions
    from src.lib.domain_envelopes.persistence import DomainEnvelopeCheckpointRequest
    from src.models.sql.validation_review import ValidationReviewEpisode
    x = scenario
    x.episode_fn()
    sid = a.create_scope(scope, operation_id=uuid4().hex, kind='document_run', targets=1, episodes=1)
    a.attach_episode(scope, artifact_id=x.aid, episode_id=x.episode, scope_id=sid)
    answer = h.read_fact(scope, x.aid, x.propose('ECO:HUMAN_ACCEPTED'))
    with h.SessionLocal.begin() as db:
        ep = db.get(ValidationReviewEpisode, x.episode)
        if state == 'cancelled':
            ep.state = 'cancelled'
        elif state == 'expired':
            ep.started_at = a.now() - timedelta(days=1)
        else:
            ep.charged = dict(ep.allowances)
        charged = dict(ep.charged)
        version = h._current(db, x.aid, x.target)['version']
    result = record_decisions(ReviewContext(scope, x.episode, scope.owner_id, actor_type='curator'),
        checkpoint_request=DomainEnvelopeCheckpointRequest(project_key='fixture', envelope=x.env,
            expected_revision=x.revision, document_id=scope.document_id, adapter_key='fixture',
            source_extraction_result_id=x.source), operation_id=uuid4().hex,
        entries=[{'target_id': x.target, 'decision_unit_id': x.target, 'logical_attempt_id': answer['parent_id'],
                  'expected_version': version, 'action': 'accept', 'reason': 'Curator reviewed the saved answer'}])
    assert result['ready']
    with h.SessionLocal() as db:
        assert db.get(ValidationReviewEpisode, x.episode).charged == charged


def metered_call(scope, ep, amount, pool="initial_tokens"):
    rid = a.reserve(scope, ep, operation_id="provider:" + uuid4().hex,
                    charges={pool: 0}, request={"usage_metered": True})
    a.reconcile(scope, ep, rid, actual={pool: amount})
    return rid


def test_three_calls_and_long_work_cross_retired_token_allowances(scope):
    _, ep, _ = admitted(scope)
    total = 0
    for amount in [8379, 8744, 9050, 200000, 1000000]:
        metered_call(scope, ep, amount)
        total += amount
        result = a.status(scope, ep)
        assert result["state"] == "pending"
        assert result["warnings"] == []
        for row in result["budgets"]:
            assert "initial_tokens" not in row["remaining"]
            assert row["provider_usage"]["reported_tokens"]["initial_tokens"] == total
    assert total > 1000000


def test_concurrent_actual_usage_settles_once_across_parent_and_children(scope):
    from dataclasses import replace
    parent = a.create_scope(scope, operation_id=uuid4().hex, kind="workspace_operation", targets=2, episodes=2)
    _, ep1, _ = admitted(scope, parent=parent)
    other = replace(scope, session_id=uuid4().hex)
    _, ep2, _ = admitted(other, parent=parent)
    def run(pair):
        context, ep = pair
        rid = metered_call(context, ep, 200000)
        a.reconcile(context, ep, rid, actual={"initial_tokens": 200000})
    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(run, [(scope, ep1), (other, ep2)]))
    for context, ep in [(scope, ep1), (other, ep2)]:
        budgets = a.status(context, ep)["budgets"]
        assert budgets[0]["provider_usage"]["reported_tokens"]["initial_tokens"] == 400000
        assert budgets[-1]["provider_usage"]["reported_tokens"]["initial_tokens"] == 200000


def test_speculative_token_charges_rejected_but_structural_quotas_enforced(scope, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_REVIEWER_TURNS", "64")
    _, ep, _ = admitted(scope)
    with pytest.raises(ValueError, match="not reserved"):
        a.reserve(scope, ep, operation_id="provider:bad", charges={"initial_tokens": 128000}, request={})
    with pytest.raises(a.ReviewStopped) as stopped:
        a.reserve(scope, ep, operation_id="provider:turns", charges={"initial_tokens": 0, "reviewer_turns": 65}, request={"usage_metered": True})
    assert stopped.value.resource == "reviewer_turns"


@pytest.mark.parametrize("scenario", ["component"], indirect=True)
def test_public_component_decision_uses_parent_target_and_covered_child(scope, scenario):
    """Follow the provider-facing identity instructions through real publication."""
    from src.lib.validation_review.decisions import ReviewContext, record_decisions
    from src.lib.domain_envelopes.persistence import DomainEnvelopeCheckpointRequest
    from src.lib.validation_history.projection import read_published_projection

    x = scenario
    sid = a.create_scope(scope, operation_id=uuid4().hex, kind="document_run",
                         targets=1, episodes=1)
    a.attach_episode(scope, artifact_id=x.aid, episode_id=x.episode, scope_id=sid)
    completion = x.propose("ECO:VALIDATED")
    answer = h.read_fact(scope, x.aid, completion)
    attempt = h.read_fact(scope, x.aid, answer["parent_id"])
    parent = attempt["content"]["input"]["target_id"]
    child, = attempt["content"]["coverage"]
    assert parent == x.target and child != parent
    with h.SessionLocal() as db:
        version = h._current(db, x.aid, child)["version"]
    checkpoint = DomainEnvelopeCheckpointRequest(
        project_key="fixture", envelope=x.env, expected_revision=x.revision,
        document_id=scope.document_id, adapter_key="fixture",
        source_extraction_result_id=x.source,
    )
    context = ReviewContext(scope, x.episode, "supervisor")
    entry = dict(target_id=parent, decision_unit_id=child,
                 logical_attempt_id=attempt["id"], expected_version=version,
                 action="accept", reason="The component answer resolves this identity")
    with pytest.raises(h.HistoryConflict, match="Answer is outside this episode/target/unit"):
        record_decisions(context, checkpoint_request=checkpoint,
                         operation_id="incorrect-parent", entries=[{**entry, "decision_unit_id": parent}])
    result = record_decisions(context, checkpoint_request=checkpoint,
                              operation_id="correct-child", entries=[entry])
    assert result["applied"] == [{"decision_unit_id": child, "action": "accept"}]
    assert result["ready"]
    projected, _ = read_published_projection(scope, result["publication"], finalized=True)
    assert projected.extracted_objects[0].payload["evidence_code_curies"] == ["ECO:VALIDATED"]


def test_uncapped_review_crosses_old_boundaries_without_resetting_history(scope, monkeypatch):
    from src.models.sql.validation_review import ValidationReviewEpisode, ValidationReviewScope
    for name in ("REVIEWER_TURNS", "REVIEWER_TOOLS", "DEADLINE_SECONDS"):
        monkeypatch.delenv("VALIDATION_REVIEW_" + name, raising=False)
    _, ep, sid = admitted(scope)
    first = a.reserve(scope, ep, operation_id="before-old-boundary",
                      charges={"reviewer_turns": 64, "reviewer_tools": 256}, request={})
    future = a.now() + timedelta(hours=2)
    monkeypatch.setattr(a, "now", lambda: future)
    second = a.reserve(scope, ep, operation_id="after-old-boundary",
                       charges={"reviewer_turns": 200, "reviewer_tools": 300}, request={})
    assert first != second
    assert a.reserve(scope, ep, operation_id="after-old-boundary",
                     charges={"reviewer_turns": 200, "reviewer_tools": 300}, request={}) == second
    with h.SessionLocal() as db:
        assert a.remaining_reviewer_turns(db, scope, ep) is None
        for row in (db.get(ValidationReviewEpisode, ep), db.get(ValidationReviewScope, sid)):
            assert row.charged["reviewer_turns"] == 264
            assert row.charged["reviewer_tools"] == 556
    report = a.status(scope, ep)
    assert report["state"] == "pending"  # Unseen science never becomes accepted.
    assert not report["warnings"]
    assert all(x["remaining"]["reviewer_turns"] is None for x in report["budgets"])
    a.cancel(scope, ep, actor_id=scope.owner_id, reason="Explicit stop")
    with pytest.raises(a.ReviewStopped, match="cancelled"):
        a.reserve(scope, ep, operation_id="after-cancel", charges={"reviewer_turns": 1}, request={})


def test_explicit_turn_cap_is_frozen_and_sdk_uses_remaining_allowance(scope, monkeypatch):
    monkeypatch.setenv("VALIDATION_REVIEW_REVIEWER_TURNS", "70")
    _, ep, _ = admitted(scope)
    a.reserve(scope, ep, operation_id="used", charges={"reviewer_turns": 65}, request={})
    monkeypatch.delenv("VALIDATION_REVIEW_REVIEWER_TURNS")
    with h.SessionLocal() as db:
        assert a.remaining_reviewer_turns(db, scope, ep) == 5
    a.reserve(scope, ep, operation_id="last", charges={"reviewer_turns": 5}, request={})
    with h.SessionLocal() as db, pytest.raises(a.ReviewStopped) as stopped:
        a.remaining_reviewer_turns(db, scope, ep)
    assert stopped.value.resource == "reviewer_turns"


def test_extraction_assessment_is_selected_unresolved_without_rewriting_source(scope, tmp_path, monkeypatch):
    from src.lib.validation_history import runtime, selections
    from src.lib.validation_history.projection import read_published_projection, rebuild_selected_envelope
    from src.lib.validation_review.decisions import ReviewContext, record_decisions
    from src.lib.domain_envelopes.persistence import DomainEnvelopeCheckpointRequest
    from src.schemas.domain_envelope import DomainEnvelope, CuratableObjectEnvelope
    from tests.unit.lib.domain_packs.test_validator_dispatch import _multivalued_dispatch_pack

    pack = _multivalued_dispatch_pack(tmp_path)
    from dataclasses import replace
    from src.schemas.domain_pack_metadata import DomainPackFieldDefinition
    definition = pack.metadata.object_definitions[0]
    definition = definition.model_copy(update={"fields": [*definition.fields,
        DomainPackFieldDefinition(field_path="statement", field_type="string", metadata={"editable": True}),
        DomainPackFieldDefinition(field_path="description", field_type="string", metadata={"editable": True}),
        DomainPackFieldDefinition(field_path="items", field_type="array", metadata={"editable": True}),
        DomainPackFieldDefinition(field_path="nullable_identity", field_type="object",
            metadata={"display": {"label": "name", "id": "curie", "mention": "mention"}}),
    ]})
    pack = replace(pack, metadata=pack.metadata.model_copy(update={"object_definitions": [definition]}))
    monkeypatch.setattr("src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id", lambda _: pack)
    env = DomainEnvelope(envelope_id=uuid4().hex, domain_pack_id=pack.pack_id,
        extracted_objects=[CuratableObjectEnvelope(object_type="Annotation", pending_ref_id="one",
            payload={"statement": None, "description": "Original text", "items": ["first", "second"], "nullable_identity": None,
                "identity": {"mention": "paper", "resolution_state": "unresolved", "lookup_outcome": "not_found"}})])
    env = runtime.capture_extraction(scope=scope, producer_id=uuid4().hex, envelope=env, typed=env.model_dump(mode="json"), provenance={})
    aid = env.metadata["validation_history"]["artifact_id"]
    env = selections.declare_envelope_episode(runtime.CapturedArtifact(scope, aid), env, [])
    ep = env.metadata["review_episode_id"]
    sid = a.create_scope(scope, operation_id=uuid4().hex, kind="document_run", targets=1, episodes=1)
    a.attach_episode(scope, artifact_id=aid, episode_id=ep, scope_id=sid)
    tid = env.extracted_objects[0].metadata["validation_history"]["target_id"]
    with h.SessionLocal() as db:
        baseline = h._artifact(db, aid, scope).baseline_sha
    request = DomainEnvelopeCheckpointRequest(project_key="fixture", envelope=env, expected_revision=0,
        document_id=scope.document_id, adapter_key="fixture", source_extraction_result_id=uuid4())
    entry = {"target_id": tid, "decision_unit_id": tid, "expected_version": 0,
        "extraction_ref": baseline, "action": "accept", "reason": "Assessment complete; evidence remains uncertain",
        "unresolved_fields": [{"field_path": "statement", "explanation": "Paper did not establish the use"},
            {"field_path": "items[1]", "explanation": "Ambiguous item"}]}
    context = ReviewContext(scope, ep, "reviewer")
    # Structural failures do not consume the review or manufacture a finding.
    for path in ("missing", "items", "items[5]", "description[0]", "identity.mention", "nullable_identity"):
        bad = {**entry, "unresolved_fields": [{"field_path": path, "explanation": "Unknown"}]}
        with pytest.raises((ValueError, h.HistoryConflict)):
            record_decisions(context, checkpoint_request=request, operation_id="bad-" + path, entries=[bad])
    for invalid in (
        {**entry, "expected_version": 99},
        {**entry, "decision_unit_id": str(uuid4())},
        {**entry, "action": "defer"},
        {**entry, "unresolved_fields": [entry["unresolved_fields"][0]] * 2},
    ):
        with pytest.raises((ValueError, h.HistoryConflict)):
            record_decisions(context, checkpoint_request=request, operation_id=uuid4().hex, entries=[invalid])
    result = record_decisions(context, checkpoint_request=request, operation_id="assessment", entries=[entry])
    assert result["ready"]
    assert record_decisions(context, checkpoint_request=request, operation_id="assessment", entries=[entry]) == result
    projected, _ = read_published_projection(scope, result["publication"], finalized=True)
    assert projected.extracted_objects[0].payload == env.extracted_objects[0].payload
    findings = projected.validation_findings
    assert {f.field_ref.field_path for f in findings} == {"statement", "items[1]"}
    assert all(f.code == "validation_review.assessment_unresolved" and f.status.value == "open" for f in findings)
    assert all(f.details["review_assessment"]["actor"] == {"type": "agent", "id": "reviewer"} for f in findings)
    with h.SessionLocal.begin() as db:
        manifest = selections.manifest_in_transaction(db, scope, aid, episode_id=ep)
        rebuilt = rebuild_selected_envelope(db, scope, aid, envelope=projected, manifest=manifest, domain_pack=pack,
            history=projected.history)
    assert [f.finding_id for f in rebuilt.validation_findings] == [f.finding_id for f in findings]
    assert rebuilt.history == projected.history

    # Display indexes can change; uncertainty follows the stable collection item.
    from src.lib.validation_history.assessments import project_assessments
    reordered = projected.model_copy(deep=True)
    obj = reordered.extracted_objects[0]
    obj.payload["items"].reverse()
    obj.metadata["validation_history"]["elements"]["items"].reverse()
    with h.SessionLocal.begin() as db:
        reordered = project_assessments(db, aid, reordered, manifest)
    item_finding = next(f for f in reordered.validation_findings if f.field_ref.field_path == "items[0]")
    original_item = next(f for f in findings if f.field_ref.field_path == "items[1]")
    assert item_finding.finding_id == original_item.finding_id
    assert reordered.extracted_objects[0].payload["items"][0] == "second"

    # A collection editor changes only its edited leaf unless it explicitly
    # confirms the displayed uncertainties. An unaffected sibling stays open.
    from src.lib.domain_envelopes.patches import EnvelopeFieldPatch, apply_curator_field_patch
    extra = original_item.model_copy(update={"finding_id": "second-assessment", "field_ref":
        original_item.field_ref.model_copy(update={"field_path": "items[0]"})})
    two_items = projected.model_copy(update={"validation_findings": [*findings, extra]})
    collection_patch = EnvelopeFieldPatch(envelope_id=projected.envelope_id, expected_revision=1,
        object_id="one", field_path="items", before=["first", "second"], value=["edited", "second"])
    edited = apply_curator_field_patch(two_items, pack, collection_patch, current_revision=1,
        actor_id=scope.owner_id, actor_display_name="Curator")
    assert edited.accepted, edited.errors
    assert {f.field_ref.field_path: f.status.value for f in edited.envelope.validation_findings} == {
        "statement": "open", "items[0]": "resolved", "items[1]": "open"}

    # An explicit unchanged-value confirmation is an immutable curator overlay.
    from src.lib.domain_envelopes.patches import EnvelopeFieldPatch, apply_curator_field_patch
    from src.lib.domain_envelopes.persistence import write_domain_envelope_checkpoint
    from src.lib.validation_history import curator_authority
    patch = EnvelopeFieldPatch(envelope_id=projected.envelope_id, expected_revision=1,
        object_id="one", field_path="statement", before=None, value=None)
    unchanged = apply_curator_field_patch(projected, pack, patch, current_revision=1,
        actor_id=scope.owner_id, actor_display_name="Curator")
    assert unchanged.accepted
    assert all(f.status.value == "open" for f in unchanged.envelope.validation_findings)
    confirmed = apply_curator_field_patch(projected, pack, replace(patch, confirm_unresolved=True), current_revision=1,
        actor_id=scope.owner_id, actor_display_name="Curator")
    assert confirmed.accepted, confirmed.errors
    assert {f.field_ref.field_path: f.status.value for f in confirmed.envelope.validation_findings} == {
        "statement": "resolved", "items[1]": "open"}
    with h.SessionLocal.begin() as db:
        write_domain_envelope_checkpoint(db, replace(request, envelope=confirmed.envelope, expected_revision=1))
    with h.SessionLocal.begin() as db:
        assert len(curator_authority.active_overlays(db, aid)) == 1
        rebuilt = rebuild_selected_envelope(db, scope, aid, envelope=confirmed.envelope, manifest=manifest, domain_pack=pack,
            history=confirmed.envelope.history)
    assert {f.field_ref.field_path: f.status.value for f in rebuilt.validation_findings} == {
        "statement": "resolved", "items[1]": "open"}
    assert rebuilt.extracted_objects[0].payload == env.extracted_objects[0].payload

    # Revocation removes the selected assessment; old publications remain exact.
    curator = ReviewContext(scope, ep, scope.owner_id, actor_type="curator")
    revoked = record_decisions(curator, checkpoint_request=replace(request,
        envelope=confirmed.envelope, expected_revision=2), operation_id="revoke-assessment",
        entries=[{"target_id": tid, "decision_unit_id": tid, "expected_version": 1,
                  "action": "revoke", "reason": "Reconsider assessment"}])
    assert not revoked["ready"]
    withdrawn, _ = read_published_projection(scope, revoked["publication"])
    assert not withdrawn.validation_findings
    original, _ = read_published_projection(scope, result["publication"])
    assert all(f.status.value == "open" for f in original.validation_findings)
    selected_again = record_decisions(curator, checkpoint_request=replace(request,
        envelope=withdrawn, expected_revision=3), operation_id="select-new-assessment",
        entries=[{**entry, "expected_version": 2}])
    assert selected_again["ready"]
    reselected, _ = read_published_projection(scope, selected_again["publication"], finalized=True)
    assert {f.field_ref.field_path: f.status.value for f in reselected.validation_findings} == {
        "statement": "resolved", "items[1]": "open"}

    # A size-changing edit cannot silently decide which shifted item was edited.
    unconfirmed_removal = apply_curator_field_patch(reselected, pack,
        replace(collection_patch, expected_revision=4, value=["second"]),
        current_revision=4, actor_id=scope.owner_id, actor_display_name="Curator")
    assert not unconfirmed_removal.accepted
    removed_open = apply_curator_field_patch(reselected, pack,
        replace(collection_patch, expected_revision=4, value=["first"], confirm_unresolved=True),
        current_revision=4, actor_id=scope.owner_id, actor_display_name="Curator")
    assert removed_open.accepted, removed_open.errors
    # Rehearse this branch transactionally, then retain the unchanged-confirm path below.
    with h.SessionLocal() as db:
        write_domain_envelope_checkpoint(db, replace(request, envelope=removed_open.envelope, expected_revision=4))
        current_manifest = selections.manifest_in_transaction(db, scope, aid, episode_id=ep)
        removed_replay = rebuild_selected_envelope(db, scope, aid, envelope=removed_open.envelope,
            manifest=current_manifest, domain_pack=pack, history=removed_open.envelope.history)
        assert removed_replay.extracted_objects[0].payload["items"] == ["first"]
        assert all(f.status.value == "resolved" for f in removed_replay.validation_findings)
        db.rollback()

    # Real collection-editor acknowledgement persists at the leaf, not its list.
    collection_confirmation = apply_curator_field_patch(reselected, pack,
        replace(collection_patch, expected_revision=4, value=["first", "second"], confirm_unresolved=True),
        current_revision=4, actor_id=scope.owner_id, actor_display_name="Curator")
    assert collection_confirmation.accepted, collection_confirmation.errors
    with h.SessionLocal.begin() as db:
        write_domain_envelope_checkpoint(db, replace(request,
            envelope=collection_confirmation.envelope, expected_revision=4))
    with h.SessionLocal.begin() as db:
        current_manifest = selections.manifest_in_transaction(db, scope, aid, episode_id=ep)
        rebuilt = rebuild_selected_envelope(db, scope, aid,
            envelope=collection_confirmation.envelope, manifest=current_manifest, domain_pack=pack,
            history=collection_confirmation.envelope.history)
        overlays = curator_authority.active_overlays(db, aid)
        assert any(change["path"] == "items[1]" for _, body in overlays for change in body["changes"])
    assert all(f.status.value == "resolved" for f in rebuilt.validation_findings)
    assert rebuilt.extracted_objects[0].payload == env.extracted_objects[0].payload

    # Removing an assessed item through a whole-list editor remains settled
    # after replay of the structural parent overlay, without reviving the item.
    shortened = apply_curator_field_patch(rebuilt, pack,
        replace(collection_patch, expected_revision=5, value=["first"]),
        current_revision=5, actor_id=scope.owner_id, actor_display_name="Curator")
    assert shortened.accepted, shortened.errors
    with h.SessionLocal.begin() as db:
        write_domain_envelope_checkpoint(db, replace(request, envelope=shortened.envelope, expected_revision=5))
    with h.SessionLocal.begin() as db:
        replayed = rebuild_selected_envelope(db, scope, aid, envelope=shortened.envelope,
            manifest=current_manifest, domain_pack=pack, history=shortened.envelope.history)
    assert replayed.extracted_objects[0].payload["items"] == ["first"]
    assert all(f.status.value == "resolved" for f in replayed.validation_findings)

    # Revoking the assessment does not withdraw a curator's saved value authority.
    revoked_again = record_decisions(curator, checkpoint_request=replace(request,
        envelope=replayed, expected_revision=6), operation_id="revoke-again",
        entries=[{"target_id": tid, "decision_unit_id": tid, "expected_version": 3,
                  "action": "revoke", "reason": "Reconsider without losing curator edits"}])
    revoked_projection, _ = read_published_projection(scope, revoked_again["publication"])
    assert not revoked_projection.validation_findings
    with h.SessionLocal() as db:
        preserve = curator_authority.has_active_overlay(db, revoked_projection, "one", "statement")
    assert preserve
    edited_again = apply_curator_field_patch(revoked_projection, pack,
        replace(patch, expected_revision=7, value="Curator's newer value", preserve_curator_authority=preserve),
        current_revision=7, actor_id=scope.owner_id, actor_display_name="Curator")
    assert edited_again.accepted, edited_again.errors
    with h.SessionLocal.begin() as db:
        write_domain_envelope_checkpoint(db, replace(request, envelope=edited_again.envelope, expected_revision=7))
    final_selection = record_decisions(curator, checkpoint_request=replace(request,
        envelope=edited_again.envelope, expected_revision=8), operation_id="accept-after-edit",
        entries=[{**entry, "expected_version": 4}])
    final_projection, _ = read_published_projection(scope, final_selection["publication"], finalized=True)
    assert final_projection.extracted_objects[0].payload["statement"] == "Curator's newer value"
    assert final_projection.extracted_objects[0].payload["items"] == ["first"]
    assert all(f.status.value == "resolved" for f in final_projection.validation_findings)


def test_work_heartbeat_does_not_wait_for_scientific_packet_locks(scope):
    """Packet preparation cannot prevent a live worker renewing ownership."""
    from threading import Event
    aid, ep, _ = admitted(scope)
    wid = queue(scope, ep)
    claim = w.claim(scope, wid)
    assert claim is not None
    w.mark_submitted(scope, wid, claim["lease_token"])
    with h.SessionLocal() as db:
        before = db.get(Work, wid).lease_until
    started = Event()

    def renew():
        started.set()
        w.heartbeat(scope, wid, claim["lease_token"])

    with ThreadPoolExecutor(max_workers=1) as pool:
        with h.SessionLocal.begin() as preparation:
            a.lock_episode(preparation, scope, ep)
            pending = pool.submit(renew)
            assert started.wait(5)
            # Failure guard, not production policy: renewal must commit before
            # these locks release, irrespective of the packet preparation cost.
            pending.result(timeout=3)
        with h.SessionLocal() as db:
            row = db.get(Work, wid)
            assert row.lease_until > before
            assert row.lease_token == claim["lease_token"]
            assert row.state == "submitted"


@pytest.mark.parametrize("invalid", ["token", "expired", "completed", "episode"])
def test_provider_admission_rolls_back_when_work_ownership_is_invalid(scope, invalid):
    from src.models.sql.validation_review import ValidationReviewReservation
    aid, ep, _ = admitted(scope)
    wid = queue(scope, ep)
    claim = w.claim(scope, wid)
    assert claim is not None
    w.mark_submitted(scope, wid, claim["lease_token"])
    token = claim["lease_token"]
    if invalid == "token":
        token = "different-worker"
    elif invalid == "expired":
        expire(wid)
    elif invalid == "completed":
        w.finish(scope, wid, token, outcome={"fixture": "done"})
    else:
        _, ep, _ = admitted(scope)
    operation = "provider:" + uuid4().hex
    with pytest.raises(a.ReviewStopped, match="worker_lease_lost"):
        a.reserve(scope, ep, operation_id=operation, charges={"initial_tokens": 0},
                  request={"work_id": wid, "usage_metered": True}, work_id=wid, lease_token=token)
    with h.SessionLocal() as db:
        assert db.scalar(select(ValidationReviewReservation).where(
            ValidationReviewReservation.operation_id == operation)) is None


@pytest.mark.asyncio
async def test_claimed_work_renews_while_submission_waits_on_scientific_lock(scope, monkeypatch):
    import asyncio
    from threading import Event
    from src.lib.validation_review.execution import _while_owned

    _, ep, _ = admitted(scope)
    wid = queue(scope, ep)
    claim = w.claim(scope, wid)
    assert claim is not None
    renewed = Event()
    original = w.heartbeat

    def heartbeat(*args):
        original(*args)
        renewed.set()

    monkeypatch.setattr(w, "heartbeat", heartbeat)
    task = None
    try:
        with h.SessionLocal.begin() as preparation:
            a.lock_episode(preparation, scope, ep)
            task = asyncio.create_task(_while_owned(
                w.submit_owned(scope, wid, claim["lease_token"]),
                scope, wid, claim["lease_token"], 0.03,
            ))
            assert await asyncio.to_thread(renewed.wait, 5)
            assert not task.done()
        await asyncio.wait_for(task, 5)
        with h.SessionLocal() as db:
            assert db.get(Work, wid).state == "submitted"
    finally:
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
