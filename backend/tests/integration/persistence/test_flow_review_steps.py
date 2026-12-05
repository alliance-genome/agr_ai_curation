"""Database-enforced flow replay fences and honest review completion."""
from tests.sdk_tool_context_support import tool_context
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from sqlalchemy import delete, update
from sqlalchemy.exc import DBAPIError

from src.lib.validation_review import flow_steps, admission
from src.lib.validation_history import store
from src.models.sql.validation_review import FlowReviewStep
from tests.integration.persistence.test_chat_review_adapter import planned as planned, scope as scope, migrated as migrated


def test_concurrent_claim_never_resubmits_and_contract_is_immutable(scope):
    args = dict(run_id=uuid4().hex, node_id="extract", contract={"configured_agent": "saved", "query": "extract"})
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda _: flow_steps.claim(scope, **args), range(2)))
    assert sum(item["claimed"] for item in claims) == 1
    assert claims[0]["step_id"] == claims[1]["step_id"]
    with pytest.raises(store.HistoryConflict, match="configuration changed"):
        flow_steps.claim(scope, **{**args, "contract": {"configured_agent": "other"}})
    flow_steps.stop(scope, claims[0]["step_id"], interrupted=True, reason="cancelled")
    repeated = flow_steps.claim(scope, **args)
    assert not repeated["claimed"] and repeated["state"] == "interrupted"
    with pytest.raises(DBAPIError, match="cannot be replayed"):
        with store.SessionLocal.begin() as db:
            db.execute(update(FlowReviewStep).where(FlowReviewStep.id == repeated["step_id"]).values(state="started"))
    with pytest.raises(DBAPIError, match="retained"):
        with store.SessionLocal.begin() as db:
            db.execute(delete(FlowReviewStep).where(FlowReviewStep.id == repeated["step_id"]))


def test_saved_extraction_remains_pending_until_actual_decisions(planned):
    from src.lib.domain_envelopes.persistence import DomainEnvelopeCheckpointRequest

    item = planned
    step = flow_steps.claim(item.scope, run_id=uuid4().hex, node_id="extract", contract={"extractor": "saved"})
    bound = flow_steps.bind(item.scope, step["step_id"], artifact_id=item.aid, episode_id=item.ep, scope_id=item.scope_id)
    assert bound["state"] == "review_pending"
    assert flow_steps.bind(item.scope, step["step_id"], artifact_id=item.aid, episode_id=item.ep, scope_id=item.scope_id) == bound
    checkpoint = DomainEnvelopeCheckpointRequest(project_key="fixture", envelope=item.plan.envelope,
                                                expected_revision=0, source_extraction_result_id=uuid4())
    with pytest.raises(admission.ReviewStopped, match="flow_review_pending"):
        flow_steps.finish(item.scope, step["step_id"], checkpoint=checkpoint)
    stopped = flow_steps.stop(item.scope, step["step_id"], reason="review_pending")
    assert stopped["artifact_id"] == item.aid and stopped["episode_id"] == item.ep
    with pytest.raises(store.HistoryConflict, match="cannot complete"):
        flow_steps.finish(item.scope, step["step_id"], checkpoint=checkpoint)


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["automatic", "replaced", "supplemental"])
async def test_flow_capture_has_one_validator_pipeline_then_real_review_gate(planned, monkeypatch, selection):
    from datetime import datetime, timezone
    from agents import Agent
    from src.lib.validation_review.flow import FlowReview
    from src.lib.validation_review import decisions
    from src.lib.validation_history import runtime
    from src.schemas.domain_envelope import DomainEnvelope, CuratableObjectEnvelope
    from src.lib.domain_packs.validator_dispatch import ValidatorRuntimeContext
    from src.lib.observability.cost_context import attach_agent_cost_identity
    from tests.unit.lib.domain_packs.test_validator_dispatch import _result_payload
    from tests.integration.persistence.test_chat_review_adapter import entries_for
    from types import SimpleNamespace

    item = planned
    definition = item.pack.metadata.object_definitions[0]
    definition.metadata.update({
        "object_role": "curatable_unit",
        "supervisor_manifest": {"summary_fields": ["evidence_code_curies[0]", "evidence_code_curies[1]"]},
    })
    definition.fields.extend([
        definition.fields[0].model_copy(update={"field_path": f"evidence_code_curies[{index}]", "metadata": {}})
        for index in range(2)
    ])
    run_id = uuid4().hex
    supervisor = Agent(name="Configured Flow Supervisor", model="test", instructions="Policy")
    attach_agent_cost_identity(supervisor, {"agent_id": "supervisor", "agent_role": "supervisor"})
    step = flow_steps.claim(item.scope, run_id=run_id, node_id="extract", contract={"extractor": "saved"})
    groups = [{"state": selection, "binding_id": match.binding.binding_id,
               **({"validator_node_id": "chosen-validator"} if selection != "automatic" else {})}
              for match in item.plan.matches[:1]]
    nodes = {"chosen-validator": {"id": "chosen-validator", "data": {"agent_id": "gene"}}}
    parent_scope = admission.create_scope(item.scope, operation_id="batch:" + run_id,
        kind="discovered_batch", targets=0, episodes=0)
    flow = FlowReview(owner_id=item.scope.owner_id, document_id=item.scope.document_id,
        session_id=item.scope.session_id, turn_id=run_id, supervisor=supervisor,
        authenticated_groups=(), user_request="Extract evidence", flow_run_id=run_id,
        step_id=step["step_id"], node_id="extract", validation_groups=groups, parent_scope_id=parent_scope,
        configured_nodes=nodes,
        step_provenance={"flow_id": "fixture", "flow_name": "Fixture flow", "step": 1,
                         "agent_name": "Fixture extractor", "tool_name": "extract"},
        execution_context={"captured_at": datetime.now(timezone.utc).isoformat(), "source_kind": "flow",
            "flow_id": "fixture", "step_id": "extract", "agent_key": "fixture", "executed_query": "Extract evidence", "document": None})
    source_scope = store.HistoryScope(item.scope.owner_id, item.scope.document_id, uuid4().hex)
    env = DomainEnvelope(envelope_id=uuid4().hex, domain_pack_id=item.pack.pack_id,
        extracted_objects=[CuratableObjectEnvelope(object_type="Annotation", pending_ref_id="one",
                                                   payload={"evidence_code_curies": ["eco:1", "eco:2"]})])
    env = runtime.capture_extraction(scope=source_scope, producer_id=uuid4().hex,
        envelope=env, typed=env.model_dump(mode="json"), provenance={})
    calls = []
    def run(request, binding, **kwargs):
        calls.append(request.request_id)
        payload = {**_result_payload(request, resolved_values={"curie": "ECO:chosen"}), "resolved_objects": []}
        return payload
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_runner", lambda: run)
    monkeypatch.setattr("src.lib.validation_review.validator_adapter._default_package_scoped_validator_batch_runner",
                        lambda: lambda *args, **kwargs: pytest.fail("Unexpected batch"))
    if selection != "automatic":
        with pytest.raises(ValueError, match="not supported"):
            await flow.receive(env, item.pack, agent_key="fixture", adapter_key="fixture", tool_name="specialist-label",
                source_metadata={}, execution_receipt=None,
                context=ValidatorRuntimeContext(user_id=item.scope.owner_id,
                    document_id=item.scope.document_id, authenticated_groups=()))
        assert calls == []
        return
    await flow.receive(env, item.pack, agent_key="fixture", adapter_key="fixture", tool_name="specialist-label",
        source_metadata={"flow_id": "untrusted", "flow_name": "untrusted", "step": 99,
                         "agent_name": "untrusted", "tool_name": "untrusted", "execution_context": {}},
        execution_receipt=None, context=ValidatorRuntimeContext(user_id=item.scope.owner_id,
            document_id=item.scope.document_id, authenticated_groups=()))
    assert all(flow.record.metadata[key] == value for key, value in flow.step_provenance.items())
    assert flow.record.metadata["execution_context"] == flow.execution_context
    assert len(calls) == 2
    from src.models.sql.validation_review import ValidationReviewScope
    with store.SessionLocal() as db:
        parent = db.get(ValidationReviewScope, parent_scope)
        credited = admission._allowances(db, parent)
        assert "initial_tokens" not in credited
        assert "tokens_per_target" not in parent.contract["policy"]
        assert credited["extra_attempts"] is None
    ref = flow.reference(flow.record)
    assert flow.record.source_kind.value == "flow"
    envelope = DomainEnvelope.model_validate(flow.record.payload_json)
    fixture = SimpleNamespace(scope=source_scope, aid=ref["artifact_id"], ep=ref["episode_id"],
        plan=SimpleNamespace(envelope=envelope))
    def checkpoint():
        return flow.checkpoint(flow.record)
    assert checkpoint().flow_run_id == run_id
    assert checkpoint().source_extraction_result_id == flow.record.extraction_result_id
    async def review(record):
        decisions.record_decisions(flow.context(record), checkpoint_request=checkpoint(), operation_id="accept-flow",
            entries=entries_for(fixture, "accept"))
        return {"state": "completed", "output": "Reviewed saved answers"}
    monkeypatch.setattr(flow, "review_result", review)
    result = await flow.finish_review()
    assert result.extracted_objects[0].payload["evidence_code_curies"] == ["ECO:chosen", "ECO:chosen"]
    # Curator checkpoint publication rebuilds from the saved flow execution too,
    # after the request-local configured flow registry has gone away.
    from src.lib.validation_history.projection import republish_curator_checkpoint
    with store.SessionLocal.begin() as db:
        refreshed = republish_curator_checkpoint(db, result, revision=99, authenticated_groups=())
    assert refreshed.extracted_objects[0].payload == result.extracted_objects[0].payload
    await _assert_scoped_bootstrap(flow, item, monkeypatch)
    assert len(calls) == 2
    with store.SessionLocal() as db:
        row = db.get(FlowReviewStep, step["step_id"])
        assert row.state == "completed" and row.artifact_id == ref["artifact_id"]


def test_discovered_batch_credits_are_shared_and_never_refill(planned):
    from src.models.sql.validation_review import ValidationReviewScope
    item = planned
    parent = admission.create_scope(item.scope, operation_id=uuid4().hex,
        kind="discovered_batch", targets=0, episodes=0)
    child = admission.create_scope(item.scope, operation_id=uuid4().hex,
        kind="discovered_document_run", targets=0, episodes=0, parent_id=parent)
    # The fixture is already admitted elsewhere. A separate episode/immutable
    # source is required; attempting to move its existing coverage must fail.
    with pytest.raises(store.HistoryConflict, match="scope identity conflict"):
        admission.attach_episode(item.scope, artifact_id=item.aid, episode_id=item.ep, scope_id=child)
    with store.SessionLocal() as db:
        parent_row = db.get(ValidationReviewScope, parent)
        child_row = db.get(ValidationReviewScope, child)
        assert admission._allowances(db, parent_row)["extra_attempts"] is None
        assert admission._allowances(db, child_row)["extra_attempts"] is None
        assert "initial_tokens" not in admission._allowances(db, parent_row)


@pytest.mark.asyncio
@pytest.mark.parametrize('accept', [True, False, 'empty', 'no_publication', 'unset', 'unresolved', 'accepted_manifest_failure', 'commit_failure', 'budget_exhausted', 'extractor_turns', 'extractor_timeout', 'set_aside'])
async def test_ordered_flow_wrapper_gates_next_step_and_never_reextracts(planned, monkeypatch, accept):
    """Real wrapper, source persistence, validators and decisions; only providers are fake."""
    import json
    from types import SimpleNamespace
    from agents import Agent, function_tool
    from src.lib.flows import executor
    from src.lib.validation_review.flow import FlowReview
    from src.lib.validation_review.chat import ACTIVE_CHAT_REVIEW
    from src.lib.validation_review import decisions
    from src.lib.validation_history import runtime
    from src.schemas.domain_envelope import DomainEnvelope, CuratableObjectEnvelope
    from src.lib.domain_packs.validator_dispatch import ValidatorRuntimeContext
    from src.lib.observability.cost_context import attach_agent_cost_identity
    from tests.unit.lib.domain_packs.test_validator_dispatch import _result_payload
    from tests.integration.persistence.test_chat_review_adapter import entries_for
    from tests.unit.lib.flows.test_executor import _make_flow, _agent_node, _metadata_from_registry

    item = planned
    definition = item.pack.metadata.object_definitions[0]
    definition.metadata.update({
        "object_role": "curatable_unit",
        "supervisor_manifest": {"summary_fields": ["evidence_code_curies[0]", "evidence_code_curies[1]"]},
    })
    definition.fields.extend([
        definition.fields[0].model_copy(update={"field_path": f"evidence_code_curies[{index}]", "metadata": {}})
        for index in range(2)
    ])
    run_id = uuid4().hex
    source_scope = store.HistoryScope(item.scope.owner_id, item.scope.document_id, uuid4().hex)
    supervisor = Agent(name='Configured supervisor', model='test', instructions='Review')
    attach_agent_cost_identity(supervisor, {'agent_id': 'supervisor', 'agent_role': 'supervisor'})
    env = DomainEnvelope(envelope_id=uuid4().hex, domain_pack_id=item.pack.pack_id,
        extracted_objects=[CuratableObjectEnvelope(object_type='Annotation', pending_ref_id='one',
            payload={'evidence_code_curies': ['eco:1', 'eco:2']})])
    if accept == 'unset':
        env.extracted_objects[0].payload['evidence_code_curies'][0] = None
        item.pack.metadata.metadata['validator_bindings']['active'][0]['input_fields']['curie'] = {
            'source': 'literal', 'value': 'fixture paper evidence',
        }
    if accept == 'empty':
        env.extracted_objects = []
    env = runtime.capture_extraction(scope=source_scope, producer_id=uuid4().hex,
        envelope=env, typed=env.model_dump(mode='json'), provenance={})
    calls = []
    if accept == 'budget_exhausted':
        async def stop_initial(self):
            raise admission.ReviewStopped('budget_exhausted', resource='reviewer_tokens')
        monkeypatch.setattr('src.lib.validation_review.validator_adapter.ValidatorAdapter.initial', stop_initial)
        monkeypatch.setattr('src.lib.curation_workspace.domain_envelope_normalization.domain_envelope_from_extraction_result',
                            lambda *a, **kw: env)
        monkeypatch.setattr(runtime, 'capture_extraction', lambda **kw: env)
    def validate(request, binding, **kwargs):
        calls.append('validate')
        if accept == 'unresolved' and request.selected_inputs['curie'] == 'eco:2':
            return {**_result_payload(request, status='unresolved', resolved_values={},
                missing_expected_fields=['curie'], outcome='not_found'), 'resolved_objects': []}
        return {**_result_payload(request, resolved_values={'curie': 'ECO:chosen'}), 'resolved_objects': []}
    monkeypatch.setattr('src.lib.validation_review.validator_adapter._default_package_scoped_validator_runner', lambda: validate)
    monkeypatch.setattr('src.lib.validation_review.validator_adapter._default_package_scoped_validator_batch_runner',
        lambda: lambda *a, **kw: pytest.fail('Unexpected batch dispatch'))
    monkeypatch.setattr(executor, 'get_agent_metadata', lambda key, **kw: _metadata_from_registry(key) if key == 'gene' else {'agent_id': key, 'display_name': 'Configured analysis', 'description': 'Analyze the reviewed result', 'requires_document': False, 'required_params': []})
    monkeypatch.setattr(executor, 'capture_source_document', lambda *_: None)
    monkeypatch.setattr(executor, 'get_agent_by_id', lambda key, **kw: Agent(name=key, instructions='Saved', model='test'))
    def fixture(review):
        ref = review.reference(review.record)
        return SimpleNamespace(scope=source_scope, aid=ref['artifact_id'], ep=ref['episode_id'],
            plan=SimpleNamespace(envelope=DomainEnvelope.model_validate(review.record.payload_json)))
    async def review(self, record):
        calls.append('review')
        if accept == 'empty':
            from src.lib.validation_review import reads
            review_context = self.context(record)
            rows = reads.outstanding(review_context.history_scope, review_context.episode_id)['rows']
            entries = [{**{key: row[key] for key in
                ('target_id', 'decision_unit_id', 'expected_version', 'extraction_ref')},
                'action': 'accept', 'reason': 'The saved empty extraction covers the requested scope'}
                for row in rows]
            decisions.record_decisions(review_context, checkpoint_request=self.checkpoint(record),
                operation_id='accept-empty', entries=entries)
        elif accept == 'set_aside':
            # ALL-1561: the second code is deferred; the real continuation view sets the record aside.
            from src.lib.validation_review import continuation
            entries = entries_for(fixture(self), 'accept')
            entries[1].update(action='defer', reason='The supplement is not available.')
            decisions.record_decisions(self.context(record), checkpoint_request=self.checkpoint(record),
                operation_id='accept-and-defer', entries=entries)
            return continuation.terminal(
                continuation.inspect(self.context(record), {'record_validation_review'}), [], 'Reviewed')
        elif accept and accept != 'no_publication':
            from sqlalchemy import event
            from sqlalchemy.orm import Session
            def reject_commit(session):
                raise RuntimeError('fixture review checkpoint commit rejected')
            if accept == 'commit_failure':
                event.listen(Session, 'before_commit', reject_commit)
            try:
                decisions.record_decisions(self.context(record), checkpoint_request=self.checkpoint(record),
                    operation_id='accept', entries=entries_for(fixture(self), 'accept'))
            finally:
                if accept == 'commit_failure':
                    event.remove(Session, 'before_commit', reject_commit)
        return {'state': 'completed' if accept else 'pending', 'output': 'Reviewed'}
    monkeypatch.setattr(FlowReview, 'review_result', review)
    def streaming(agent, tool_name, tool_description, specialist_name, **kwargs):
        @function_tool(name_override=tool_name, failure_error_function=None)
        async def invoke(query: str) -> str:
            if tool_name == 'ask_gene_specialist':
                calls.append('extract')
                if accept == 'extractor_turns':
                    from agents import MaxTurnsExceeded
                    raise MaxTurnsExceeded('extractor turns')
                if accept == 'extractor_timeout':
                    raise TimeoutError('extractor timed out')
                active = ACTIVE_CHAT_REVIEW.get()
                assert active is not None
                if accept == 'budget_exhausted':
                    from src.lib.openai_agents.streaming_tools import _dispatch_domain_envelope_validators_for_chat
                    payload = await _dispatch_domain_envelope_validators_for_chat(env.model_dump_json(),
                        history_scope_id=source_scope.session_id, producer_id='streamed-source', expected_output_type=None,
                        specialist_name='gene', tool_name=tool_name, source_agent_key='gene_extractor',
                        adapter_key='gene', is_builder_envelope=True, source_agent=agent, source_max_turns=4,
                        runtime_context=ValidatorRuntimeContext(user_id=item.scope.owner_id,
                            document_id=item.scope.document_id, authenticated_groups=()))
                else:
                    payload = await active.receive(env, item.pack, agent_key='gene', adapter_key='fixture',
                    tool_name=tool_name, execution_receipt=None, context=ValidatorRuntimeContext(
                        user_id=item.scope.owner_id, document_id=item.scope.document_id, authenticated_groups=()),
                    source_agent=agent)
                from src.lib.openai_agents.streaming_tools import add_specialist_event
                add_specialist_event({'type': executor.INTERNAL_EXTRACTION_RESULT_EVENT_TYPE,
                    'details': {'toolName': tool_name, 'success': True},
                    'internal': {'tool_output': payload, 'output_length': len(payload)}})
                return 'Saved extraction; review its reference'
            calls.append('next')
            return 'Next configured step completed'
        return invoke
    monkeypatch.setattr(executor, '_create_streaming_tool', streaming)
    extract = _agent_node('extract', 'gene')
    extract['data']['validation_groups'] = ([] if accept == 'no_publication' else
        [{'state': 'automatic', 'binding_id': item.plan.matches[0].binding.binding_id}])
    flow = _make_flow([extract, _agent_node('next', 'configured_analysis')])
    from src.lib.document_context import DocumentContext
    tools, _, _, state = executor.get_all_agent_tools(flow, include_unavailable=True,
        doc_context=DocumentContext(document_id=item.scope.document_id, user_id=item.scope.owner_id),
        document_id=item.scope.document_id, user_id=item.scope.owner_id, session_id=item.scope.session_id,
        flow_run_id=run_id, enable_result_inspection=True)
    state['supervisor'] = supervisor
    context = tool_context('step', run_config=None)
    if accept in ('extractor_turns', 'extractor_timeout'):
        from agents import MaxTurnsExceeded
        with pytest.raises(MaxTurnsExceeded if accept == 'extractor_turns' else TimeoutError):
            await tools[0].on_invoke_tool(context, json.dumps({'query': 'extract'}))
        assert state['next_tool_index'] == 0 and not state['completed_steps']
        assert calls == ['extract']
        pending = state['pending_review']
        assert pending.record is None
        with store.SessionLocal() as db:
            assert db.get(FlowReviewStep, pending.step_id).state == 'failed'
    elif accept == 'budget_exhausted':
        with pytest.raises(admission.ReviewStopped, match='budget_exhausted') as stopped:
            await tools[0].on_invoke_tool(context, json.dumps({'query': 'extract'}))
        assert state['next_tool_index'] == 0 and not state['completed_steps']
        assert calls == ['extract']
        pending = state['pending_review']
        assert pending.record is not None
        with store.SessionLocal() as db:
            assert db.get(FlowReviewStep, pending.step_id).state == 'review_pending'
        from src.lib.validation_review.flow_outcome import status_for_reason
        assert status_for_reason(stopped.value.reason) == 'review_exhausted'
    elif accept == 'accepted_manifest_failure':
        from copy import deepcopy
        from traceback import format_exception
        from sqlalchemy import select
        from src.lib.curation_workspace.models import CurationExtractionResultRecord, DomainEnvelopeModel
        from src.models.sql.validation_history import ValidationFact

        sensitive = 'FAKE_SENSITIVE_SELECTED_MANIFEST_CONTENT'
        original_builder = executor.build_extraction_manifest_page
        build_payloads, reports, retained = [], [], {}

        def snapshot():
            with store.SessionLocal() as db:
                source = db.scalar(select(CurationExtractionResultRecord).where(
                    CurationExtractionResultRecord.flow_run_id == run_id))
                artifact_id = source.extraction_metadata['flow_review']['artifact_id']
                facts = {fact.id: (fact.body_sha, store._content(db, fact))
                    for fact in db.scalars(select(ValidationFact).where(
                        ValidationFact.artifact_id == artifact_id))}
                checkpoint = db.get(DomainEnvelopeModel, env.envelope_id)
                return deepcopy({'original': source.payload_json, 'facts': facts,
                    'checkpoint': checkpoint.envelope_json, 'revision': checkpoint.revision})

        def build(payload, **kwargs):
            build_payloads.append(deepcopy(payload))
            if len(build_payloads) == 1:
                return original_builder(payload, **kwargs)
            assert len(build_payloads) == 2
            assert payload['metadata']['selected_projection']
            retained.update(snapshot())
            raise executor.ExtractionManifestError(sensitive)

        def report(error, **kwargs):
            assert error.__cause__ is None and error.__context__ is None
            assert sensitive not in ''.join(format_exception(error))
            reports.append((error, kwargs))
            return True

        monkeypatch.setattr(executor, 'build_extraction_manifest_page', build)
        monkeypatch.setattr(executor, 'report_runtime_exception', report)
        with pytest.raises(RuntimeError, match='^Flow selected result inspection manifest is unavailable$') as failed:
            await tools[0].on_invoke_tool(context, json.dumps({'query': 'extract'}))
        assert failed.value.__cause__ is None and failed.value.__context__ is None
        assert sensitive not in ''.join(format_exception(failed.value))
        assert reports == [(failed.value, {
            'component': 'flow_executor', 'operation': 'inspection_manifest_failed',
        })]
        assert len(build_payloads) == 2
        assert build_payloads[0]['extracted_objects'][0]['payload']['evidence_code_curies'] == ['eco:1', 'eco:2']
        assert build_payloads[1]['extracted_objects'][0]['payload']['evidence_code_curies'] == ['ECO:chosen', 'ECO:chosen']
        assert snapshot() == retained
        assert retained['original']['extracted_objects'][0]['payload']['evidence_code_curies'] == ['eco:1', 'eco:2']
        assert retained['checkpoint']['extracted_objects'][0]['payload']['evidence_code_curies'] == ['ECO:chosen', 'ECO:chosen']
        assert state['next_tool_index'] == 0 and not state['completed_steps']
        assert 'step order is strict' in (await tools[1].on_invoke_tool(context, json.dumps({'query': 'next'}))).lower()
        assert calls == ['extract', 'validate', 'validate', 'review']
        with store.SessionLocal() as db:
            saved_step = db.scalar(select(FlowReviewStep).where(FlowReviewStep.run_id == run_id))
            assert saved_step.state == 'completed'  # Durable review finished before rendering failed.
    elif accept == 'commit_failure':
        with pytest.raises(RuntimeError, match='fixture review checkpoint commit rejected'):
            await tools[0].on_invoke_tool(context, json.dumps({'query': 'extract'}))
        assert state['next_tool_index'] == 0 and not state['completed_steps']
        assert 'step order is strict' in (await tools[1].on_invoke_tool(context, json.dumps({'query': 'next'}))).lower()
        assert calls == ['extract', 'validate', 'validate', 'review']
        from sqlalchemy import select
        from src.lib.curation_workspace.models import CurationExtractionResultRecord, DomainEnvelopeModel
        with store.SessionLocal() as db:
            row = db.scalar(select(CurationExtractionResultRecord).where(CurationExtractionResultRecord.flow_run_id == run_id))
            assert row.payload_json['extracted_objects'][0]['payload']['evidence_code_curies'] == ['eco:1', 'eco:2']
            assert 'inspection_checkpoint' not in row.extraction_metadata
            checkpoint_row = db.get(DomainEnvelopeModel, env.envelope_id)
            assert checkpoint_row is None or checkpoint_row.revision == 1
            saved_step = db.scalar(select(FlowReviewStep).where(FlowReviewStep.run_id == run_id))
            assert saved_step.state != 'completed'
    elif accept == 'no_publication':
        from src.lib.openai_agents.result_inspection_views import accepted_view, InspectionViewUnavailable
        with pytest.raises(admission.ReviewStopped, match='flow_review_pending'):
            await tools[0].on_invoke_tool(context, json.dumps({'query': 'extract'}))
        assert not state['completed_steps'] and state['next_tool_index'] == 0
        with pytest.raises(InspectionViewUnavailable, match='awaiting explicit review'):
            accepted_view(state['pending_review'].record, user_id=item.scope.owner_id)
        assert calls == ['extract', 'review']
    elif accept == 'set_aside':
        handoff = await tools[0].on_invoke_tool(context, json.dumps({'query': 'extract'}))
        assert ('The review set aside 1 record it deferred or did not accept. They are listed here '
                'but are not accepted; a curator decides them.') in handoff
        # The listing marks which record that is.
        listed = [line for line in handoff.splitlines() if line.startswith('   status=')]
        assert len(listed) == 1 and 'review=set aside' in listed[0]
        completed = state['completed_steps'][0]
        record_target = completed['validated_candidate'].payload_json['extracted_objects'][0][
            'metadata']['validation_history']['target_id']
        assert completed['validation_review']['ready'] is False
        assert completed['validation_review']['set_aside_record_target_ids'] == [record_target]
        assert state['next_tool_index'] == 1
        await tools[1].on_invoke_tool(context, json.dumps({'query': 'next'}))
        assert calls == ['extract', 'validate', 'validate', 'review', 'next']
    elif accept == 'empty':
        handoff = await tools[0].on_invoke_tool(context, json.dumps({'query': 'extract'}))
        assert 'Current selected result (result_view="accepted")' in handoff
        assert 'Recommended supervisor action: report_empty_result' in handoff
        assert 'Objects found: 0' in handoff
        assert state['next_tool_index'] == 1
        await tools[1].on_invoke_tool(context, json.dumps({'query': 'next'}))
        assert calls == ['extract', 'review', 'next']
    elif accept:
        handoff = await tools[0].on_invoke_tool(context, json.dumps({'query': 'extract'}))
        assert 'Current selected result (result_view="accepted")' in handoff
        assert 'ECO:chosen' in handoff
        assert 'eco:1' not in handoff
        if accept == 'unresolved':
            assert 'eco:2' in handoff
            assert '"unresolved"' in handoff
        else:
            assert 'eco:2' not in handoff
        assert 'Post-validation view:' not in handoff
        handles = [line for line in handoff.splitlines() if 'inspect_results(' in line]
        assert handles and all('result_view="accepted"' in line for line in handles)
        assert state['next_tool_index'] == 1
        from src.lib.openai_agents.result_inspection_tool import make_result_inspection_tool
        completed = state['completed_steps'][0]
        result_ref = completed['inspection_result_ref']
        inspector = make_result_inspection_tool(scope_provider=lambda: {
            result_ref: completed['inspection_scope'],
        })
        from src.lib.context import _current_session_id, _current_user_id
        session_token = _current_session_id.set(item.scope.session_id)
        user_token = _current_user_id.set(item.scope.owner_id)
        try:
            inspected = await inspector.on_invoke_tool(context, json.dumps({
                'action': 'objects', 'result_ref': result_ref, 'result_view': 'accepted',
            }))
        finally:
            _current_user_id.reset(user_token)
            _current_session_id.reset(session_token)
        page = json.loads(inspected)
        assert page['status'] == 'ok', page
        assert 'ECO:chosen' in inspected and 'eco:1' not in inspected
        await tools[1].on_invoke_tool(context, json.dumps({'query': 'next'}))
        assert calls == ['extract', 'validate', 'validate', 'review', 'next']
        expected_values = ['ECO:chosen', 'eco:2' if accept == 'unresolved' else 'ECO:chosen']
        assert state['completed_steps'][0]['validated_candidate'].payload_json['extracted_objects'][0]['payload']['evidence_code_curies'] == expected_values
    else:
        with pytest.raises(admission.ReviewStopped, match='flow_review_pending'):
            await tools[0].on_invoke_tool(context, json.dumps({'query': 'extract'}))
        original_record = state['pending_review'].record.model_dump(mode='json')
        original_flow_name = flow.name
        flow.name = 'Renamed after first capture'
        assert state['next_tool_index'] == 0 and not state['completed_steps']
        assert 'step order is strict' in (await tools[1].on_invoke_tool(context, json.dumps({'query': 'next'}))).lower()
        with pytest.raises(admission.ReviewStopped, match='flow_step_already_submitted'):
            await tools[0].on_invoke_tool(context, json.dumps({'query': 'extract'}))
        assert calls == ['extract', 'validate', 'validate', 'review']
        pending = state['pending_review']
        assert pending.record.model_dump(mode='json') == original_record
        assert pending.record.metadata['flow_name'] == original_flow_name
        with store.SessionLocal() as db:
            saved = db.get(FlowReviewStep, pending.step_id)
            assert saved.state == 'review_pending' and saved.artifact_id

    if accept not in ('extractor_turns', 'extractor_timeout'):
        from sqlalchemy import select
        from src.lib.curation_workspace.models import CurationExtractionResultRecord
        from src.lib.curation_workspace.extraction_results import _canonical_payload_hash
        with store.SessionLocal() as db:
            rows = list(db.scalars(select(CurationExtractionResultRecord).where(
                CurationExtractionResultRecord.flow_run_id == run_id)))
            assert len(rows) == 1
            row = rows[0]
            assert row.extraction_metadata['flow_id'] == str(flow.id)
            assert row.extraction_metadata['flow_name'] == (original_flow_name if accept is False else flow.name)
            assert row.extraction_metadata['step'] == 1
            assert row.extraction_metadata['agent_name'] == _metadata_from_registry('gene')['display_name']
            assert row.extraction_metadata['tool_name'] == 'ask_gene_specialist'
            assert row.extraction_metadata['payload_hash'] == _canonical_payload_hash(row.payload_json)


async def _assert_scoped_bootstrap(flow, item, monkeypatch):
    """Exercise the public bootstrap with only the fixture adapter registration added."""
    from dataclasses import replace
    from sqlalchemy import select
    from src.lib.curation_workspace import adapter_registry, curation_prep_service, pipeline
    from src.lib.curation_workspace.bootstrap_service import bootstrap_document_session
    from src.lib.curation_workspace.models import CurationExtractionResultRecord, DomainEnvelopeModel
    from src.lib.domain_envelopes.persistence import (
        DomainEnvelopePersistenceError, write_domain_envelope_checkpoint,
    )
    from src.lib.domain_packs.materialization import DomainPackMetadataReviewRowMaterializer
    from src.models.sql.validation_history import ValidationFact
    from src.schemas.curation_workspace import CurationDocumentBootstrapRequest

    registry = adapter_registry.load_curation_adapter_registry()
    materializer = DomainPackMetadataReviewRowMaterializer(item.pack.metadata)

    class FixtureRegistry:
        def get_review_row_materializer(self, key):
            return materializer if key == "fixture" else registry.get_review_row_materializer(key)

        def get_review_row_materializer_for_domain_pack(self, key):
            return materializer if key == item.pack.pack_id else registry.get_review_row_materializer_for_domain_pack(key)

        def __getattr__(self, key):
            return getattr(registry, key)

    monkeypatch.setattr(adapter_registry, "load_curation_adapter_registry", lambda: FixtureRegistry())
    monkeypatch.setattr(curation_prep_service, "load_curation_adapter_registry", lambda: FixtureRegistry())
    monkeypatch.setattr(pipeline, "resolve_curation_domain_pack_by_id", lambda _: item.pack)
    checkpoint = flow.checkpoint(flow.record)
    assert checkpoint.flow_run_id == flow.flow_run_id
    # Null is never a wildcard; stale pre-fix scope and genuine other-flow scope
    # are rejected by the same real checkpoint writer before any mutation.
    for wrong_run in (None, uuid4().hex):
        with store.SessionLocal.begin() as db:
            with pytest.raises(DomainEnvelopePersistenceError, match="different flow_run_id"):
                write_domain_envelope_checkpoint(db, replace(checkpoint, flow_run_id=wrong_run))

    ref = flow.reference(flow.record)
    with store.SessionLocal() as db:
        original = db.get(CurationExtractionResultRecord, flow.record.extraction_result_id).payload_json
        facts = {row.id: row.body_sha for row in db.scalars(select(ValidationFact).where(
            ValidationFact.artifact_id == ref["artifact_id"]))}
        request = CurationDocumentBootstrapRequest(adapter_key="fixture",
            flow_run_id=flow.flow_run_id, origin_session_id=flow.session_id)
        first = await bootstrap_document_session(item.scope.document_id, request,
            current_user_id=item.scope.owner_id, active_groups=(), db=db)
        second = await bootstrap_document_session(item.scope.document_id, request,
            current_user_id=item.scope.owner_id, active_groups=(), db=db)
        assert first.created and not second.created
        assert first.session.session_id == second.session.session_id
        db.expire_all()
        assert db.get(CurationExtractionResultRecord, flow.record.extraction_result_id).payload_json == original
        row = db.get(DomainEnvelopeModel, checkpoint.envelope.envelope_id)
        assert row.flow_run_id == flow.flow_run_id
        assert row.envelope_json["extracted_objects"][0]["payload"]["evidence_code_curies"] == ["ECO:chosen", "ECO:chosen"]
        after = {row.id: row.body_sha for row in db.scalars(select(ValidationFact).where(
            ValidationFact.artifact_id == ref["artifact_id"]))}
        assert all(after[fact_id] == digest for fact_id, digest in facts.items())


def test_cancellation_during_flow_admission_retains_linked_source(planned, monkeypatch):
    import asyncio
    from threading import Event

    from src.lib.domain_packs.validator_dispatch import ValidatorRuntimeContext
    from src.lib.validation_history import runtime
    from src.lib.validation_review.flow import FlowReview
    from src.models.sql.validation_review import ValidationReviewEpisode
    from src.schemas.domain_envelope import DomainEnvelope

    scope, pack = planned.scope, planned.pack
    run_id = uuid4().hex
    step = flow_steps.claim(scope, run_id=run_id, node_id="extract", contract={})
    flow = FlowReview(scope.owner_id, scope.document_id, scope.session_id, run_id, None, (), "extract",
                      flow_run_id=run_id, step_id=step["step_id"], node_id="extract",
                      step_provenance={"tool_name": "extract"})
    env = DomainEnvelope(envelope_id=uuid4().hex, domain_pack_id=pack.pack_id, extracted_objects=[])
    env = runtime.capture_extraction(scope=scope, producer_id=uuid4().hex, envelope=env,
                                     typed=env.model_dump(mode="json"), provenance={})

    # Suspend the admission transaction after the source is saved. Cancellation
    # interrupts the awaiting coroutine while the database thread can still commit.
    admitted, release = Event(), Event()
    append_fact = admission.append_fact

    def pause_before_commit(db, artifact_id, **kwargs):
        fact = append_fact(db, artifact_id, **kwargs)
        if kwargs["kind"] == "review_admission":
            admitted.set()
            assert release.wait(10)
        return fact

    monkeypatch.setattr(admission, "append_fact", pause_before_commit)

    async def cancel_admission():
        task = asyncio.create_task(flow.receive(
            env, pack, agent_key="fixture", adapter_key="fixture", tool_name="extract",
            execution_receipt=None, context=ValidatorRuntimeContext(
                user_id=scope.owner_id, document_id=scope.document_id, authenticated_groups=())))
        try:
            if not await asyncio.to_thread(admitted.wait, 10):
                await task
                pytest.fail("Flow never reached episode admission")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()

    asyncio.run(cancel_admission())  # Joins the committing thread, as the batch worker does.
    flow_steps.interrupt_batch_document(run_id=run_id, document_id=scope.document_id, owner_id=scope.owner_id)
    claim = flow_steps.claim(scope, run_id=run_id, node_id="extract", contract={})
    assert claim["state"] == "interrupted"
    assert claim["artifact_id"] == env.metadata["validation_history"]["artifact_id"]
    with store.SessionLocal() as db:
        assert db.get(ValidationReviewEpisode, claim["episode_id"]).state == "cancelled"
    flow.restore_source(claim)
    assert flow.record.payload_json["envelope_id"] == env.envelope_id
