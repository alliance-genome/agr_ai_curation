"""Trusted chat adapter: saved bindings, supplied-context validators and D work.

No agent identifier, profile or execution receipt is accepted from reviewer tools.
The immutable plan is recorded before first dispatch and every execution resolves
its binding from that plan, including saved custom validator revision pins.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from functools import partial
from dataclasses import asdict
from typing import Any
from pydantic_core import to_jsonable_python

from pydantic import TypeAdapter, ValidationError

from src.lib.domain_packs.validator_dispatch import (
    ValidatorDispatchJob,
    ValidatorRuntimeContext,
    _dedupe_validator_jobs,
    _plan_validator_run_groups,
    _ValidatorRunGroup,
    _execute_validator_run_group_uncaptured,
    _default_package_scoped_validator_runner,
    _default_package_scoped_validator_batch_runner,
    _normalized_authenticated_groups,
    group_dispatch_context,
)
from src.lib.domain_packs.validation_registry import DomainPackValidationRegistry
from src.lib.validation_history import store, runtime
from src.schemas.domain_envelope import DomainEnvelope
from src.schemas.domain_validator import DomainValidationRequest
from . import admission, execution, saved_matches, scheduling
from .audit import append_fact
from src.lib.openai_agents.config import get_max_parallel_validators

# Long provider calls must not occupy the default executor used by both lease
# heartbeats. Threads start lazily; this process-wide pool keeps the existing
# concurrency setting and Python executor shutdown/cancellation semantics.
_VALIDATOR_POOL = ThreadPoolExecutor(
    max_workers=get_max_parallel_validators(), thread_name_prefix="review-validator",
)

RECONSIDERATION_INPUT: ContextVar[dict | None] = ContextVar(
    "review_reconsideration_input", default=None
)
REGISTRY = TypeAdapter(DomainPackValidationRegistry)

LOGGER = logging.getLogger(__name__)


def require_source_integrity(validate, *, artifact_id, episode_id, stage):
    """Run a server-side envelope validation; a failure stops review with an alert.

    A source the save built, or what it publishes, that breaks the envelope's own
    contract is a system error no resend can fix, never a review conflict. stage
    names the check (selection_source, published_source, published_match,
    saved_plan_match or published_projection). The
    log and the one Sentry event carry the stage and the artifact and episode IDs
    (hashed in Sentry like every runtime identifier) and validation locations only,
    never record content. The caller's transaction rolls back, so nothing applies.
    """
    try:
        return validate()
    except ValidationError as error:
        from .audit import report_operational_failure

        problems = "; ".join(
            f"{'.'.join(str(part) for part in item['loc']) or '<root>'} [{item['type']}] {item['msg']}"
            for item in error.errors(include_url=False, include_context=False, include_input=False))
        LOGGER.error("Review stopped: %s failed the envelope contract (artifact %s, episode %s): %s",
                     stage, artifact_id, episode_id, problems, extra={"sentry_skip_event": True})
        report_operational_failure(
            error, operation=admission.SOURCE_PROJECTION_INVALID, tags={"phase": stage},
            context={"stage": stage, "artifact_id": artifact_id, "episode_id": episode_id},
            fingerprint=["validation_review", admission.SOURCE_PROJECTION_INVALID, stage])
        raise admission.ReviewStopped(admission.SOURCE_PROJECTION_INVALID) from error


def _prerequisite_targets(match, matches, units, parents):
    """Resolve all units of matching prerequisites; empty collections add no unit."""
    dependencies = []
    for other_id, other in matches.items():
        same_object = (match.object_envelope is None or other.object_envelope is None
            or match.object_envelope.metadata["validation_history"]["target_id"]
            == other.object_envelope.metadata["validation_history"]["target_id"])
        if same_object and other.binding.binding_id in match.binding.runs_after:
            covered = [unit["target_id"] for unit in units
                       if unit["target_id"] == other_id or parents.get(unit["target_id"]) == other_id]
            if not covered:
                return None
            dependencies.extend(covered)
    return dependencies



def _match_on_envelope(match, envelope):
    from dataclasses import replace

    obj = None
    if match.object_envelope is not None:
        identity = match.object_envelope.metadata["validation_history"]["target_id"]
        found = [
            obj
            for obj in envelope.extracted_objects
            if obj.metadata["validation_history"]["target_id"] == identity
        ]
        if len(found) != 1:
            raise store.HistoryConflict("Dependent validator source target changed")
        obj = found[0]
    return replace(match, envelope=envelope, object_envelope=obj)


def attach_reconsideration_context(agent, provider_payload):
    """Install the locked protocol and exact supplied-history reader on real calls."""
    supplied = RECONSIDERATION_INPUT.get()
    if supplied is None:
        return provider_payload
    from .specialist_context import create_history_reader

    reader = create_history_reader(
        supplied["scope"], supplied["artifact_id"],
        records=supplied["history"]["records"], packet_bytes=supplied["packet_bytes"],
    )
    if any(tool.name == reader.name for tool in agent.tools):
        raise store.HistoryConflict("Configured validator shadows supplied-history tool")
    agent.tools = [*agent.tools, reader]
    original_instructions = agent.instructions or ""
    agent.instructions = original_instructions + "\n\n" + supplied["protocol"]
    from .phase_observability import record_phase
    record_phase(agent, phase="validator_reconsideration", original_instructions=original_instructions,
        metadata={"artifact_id": supplied["artifact_id"]})
    return {**provider_payload, "validation_reconsideration": supplied["context"],
            "supplied_history": supplied["history"]}


def binding_contract(match):
    """Pin executable definition and configured capability, not a catalog-wide grant."""
    from src.lib.config.agent_loader import get_agent_definition_for_package

    def configured_agent(ref):
        definition = get_agent_definition_for_package(ref.package_id, ref.agent_id)
        if definition is None:
            raise admission.ReviewStopped("configured_validator_changed")
        return to_jsonable_python(asdict(definition))

    binding = match.binding
    if binding.routes is not None:
        # Pin the whole declared configuration, independently of the selected route.
        return store.canonical({
            "binding": binding.raw,
            "routes": {key: configured_agent(route.validator_agent)
                       for key, route in binding.routes.items()},
            "custom_validator": binding.raw.get("custom_validator"),
        })[1]
    if binding.validator_agent is None:
        raise store.HistoryConflict("Configured binding has no validator")
    return store.canonical({
        "binding": binding.raw,
        "agent": configured_agent(binding.validator_agent),
        "custom_validator": binding.raw.get("custom_validator"),
    })[1]


def _checked_matches(matches, *, plan_envelope, registry):
    """Encode saved matches and prove the saved form reads back."""
    saved = saved_matches.encode(matches, plan_envelope=plan_envelope)
    saved_matches.decode({**saved, "envelope": plan_envelope}, registry=registry)
    return saved


def saved_registry(registry):
    """The plan's registry as saved, proven to read back."""
    saved = REGISTRY.dump_python(registry, mode="json")
    saved["bindings"] = [saved_matches.serialize_binding(binding_definition)
                         for binding_definition in registry.bindings]
    REGISTRY.validate_python(saved)
    return saved


def save_plan(plan, *, context):
    from types import SimpleNamespace
    from src.lib.domain_packs.validation_registry import ValidationBindingState
    binding = plan.history_binding
    # One transaction resolves every saved target identity, not one per match.
    with store.SessionLocal.begin() as db:
        targets = [runtime.binding_target(binding, match, db=db) for match in plan.matches]
        initial_requests = runtime.frozen_job_requests(binding, plan.initial_jobs, db=db)
    envelope = plan.envelope.model_dump(mode="json")
    matches = require_source_integrity(
        lambda: _checked_matches(dict(zip(targets, plan.matches, strict=True)), plan_envelope=envelope,
                                 registry=plan.registry),
        artifact_id=binding.artifact_id, episode_id=plan.envelope.metadata["review_episode_id"],
        stage="saved_plan_match")
    registry = saved_registry(plan.registry)
    body = {
        "registry": registry,
        "envelope": envelope,
        **matches,
        "contracts": {
            definition.binding_id: binding_contract(SimpleNamespace(binding=definition))
            for definition in plan.registry.bindings
            if (definition.validator_agent is not None or definition.routes is not None)
            and definition.state == ValidationBindingState.ACTIVE
        },
        "initial_requests": initial_requests,
        "authenticated_groups": list(context.authenticated_groups or ()),
    }
    with store.SessionLocal.begin() as db:
        store._artifact(db, binding.artifact_id, binding.scope)
        fact = append_fact(
            db,
            binding.artifact_id,
            operation_id="chat-review-plan:"
            + plan.envelope.metadata["review_episode_id"],
            kind="review_chat_plan",
            parent_id=plan.envelope.metadata["review_episode_id"],
            body=body,
        )
        return fact.id


class ValidatorAdapter:
    def __init__(
        self,
        scope,
        artifact_id,
        episode_id,
        plan_ref,
        *,
        authenticated_groups,
        event_emitter=None,
    ):
        self.event_emitter = event_emitter
        self.scope, self.artifact_id, self.episode_id = scope, artifact_id, episode_id
        self.plan_ref = plan_ref
        saved = store.read_fact(scope, artifact_id, plan_ref)
        if saved["kind"] != "review_chat_plan":
            raise store.HistoryConflict("Invalid saved review plan")
        self.plan = saved["content"]
        # The chat plan's own matches; a refreshed source plan replaces self.plan's.
        self._chat_plan = self.plan
        if self.plan["envelope"]["metadata"]["review_episode_id"] != episode_id:
            raise store.HistoryConflict("Review plan belongs to another episode")
        self.context = ValidatorRuntimeContext(
            document_id=scope.document_id,
            user_id=scope.owner_id,
            authenticated_groups=tuple(authenticated_groups),
        )
        self.binding = runtime.CapturedArtifact(scope, artifact_id)
        # Facts are immutable, so the latest source plan's fact id identifies its body.
        self._source_plan_fact_id = None
        self._source_plan_lock = threading.Lock()
        # id(plan body) -> (body, its rebuilt matches) for the chat plan and the
        # current plan, so each body's matches are rebuilt once.
        self._decoded = {}
        self._decode_lock = threading.Lock()

    def refresh_source_plan(self):
        """Adopt the latest selected-source plan, loading its body only when it changed.

        Callers refresh once per target, and the body holds the whole source
        envelope, so reloading it each time stalled saves.
        """
        from sqlalchemy import select
        from src.models.sql.validation_history import ValidationFact
        with self._source_plan_lock, store.SessionLocal() as db:
            store._artifact(db, self.artifact_id, self.scope)
            fact = db.scalar(select(ValidationFact).where(
                ValidationFact.artifact_id == self.artifact_id,
                ValidationFact.parent_id == self.episode_id,
                ValidationFact.kind == "review_source_plan").order_by(ValidationFact.sequence.desc()).limit(1))
            if fact is None or fact.id == self._source_plan_fact_id:
                return
            body = store._content(db, fact)
            if body["plan_ref"] != self.plan_ref:
                raise store.HistoryConflict("Source plan changed its configured validator authority")
            self.plan = {**self.plan, "matches": body["matches"], "match_parts": body["match_parts"],
                         "envelope": body["envelope"]}
            self._source_plan_fact_id = fact.id

    async def select_source(self, context, checkpoint_provider, **arguments):
        result = await asyncio.to_thread(self._select_source, context, checkpoint_provider, arguments)
        await asyncio.to_thread(self.refresh_source_plan)
        return result

    def _saved_select_source_response(self, context, arguments):
        """Check for an already-committed exact replay in a short read-only session.

        Runs before checkpoint_provider() (which opens its own DB session) and
        before live domain-pack resolution, so exact retries neither nest
        SessionLocal connections nor fail if the live pack changed.
        """
        from src.models.sql.validation_review import ValidationReviewEpisode, ValidationReviewScope

        if context.episode_id != self.episode_id or context.history_scope != self.scope:
            return None
        with store.SessionLocal() as db:
            ep = db.get(ValidationReviewEpisode, self.episode_id)
            if ep is None or ep.artifact_id != self.artifact_id:
                return None
            cursor = ep.scope_id
            seen = set()
            while cursor:
                if cursor in seen:
                    return None
                seen.add(cursor)
                scope_row = db.get(ValidationReviewScope, cursor)
                if scope_row is None or scope_row.owner_id != self.scope.owner_id:
                    return None
                cursor = scope_row.parent_id
            try:
                store._artifact(db, ep.artifact_id, self.scope)
            except store.HistoryAccessError:
                return None
            if "packet_decisions" in arguments:
                from . import decisions
                return decisions._saved_packet_review_response(db, ep, context, **arguments)[3]
            if "restore_target_id" in arguments:
                from .record_retirement import _saved_restore_response
                return _saved_restore_response(db, ep, context, **arguments)[1]
            if "retire_target_id" in arguments:
                from .record_retirement import _saved_curator_retire_response
                return _saved_curator_retire_response(db, ep, context, **arguments)[2]
            if "retirement_decision" in arguments:
                from .record_retirement import _saved_decide_response
                return _saved_decide_response(db, ep, context, **arguments)[2]
            from . import source_selection
            return source_selection._saved_selection_response(db, ep, context, **arguments)[2]

    def _select_source(self, context, checkpoint_provider, arguments):
        from dataclasses import replace
        from src.lib.domain_packs.input_selectors import build_domain_validation_request
        from src.lib.domain_packs.validation_registry import ValidationBindingState
        from src.lib.validation_history import selections, projection
        from src.lib.domain_envelopes.persistence import write_domain_envelope_checkpoint
        from . import source_selection

        replay = self._saved_select_source_response(context, arguments)
        if replay is not None:
            return replay

        # A combined review save publishes retirements and then decisions in one
        # transaction; each publication advances this request to its own revision.
        # Load the checkpoint and live domain pack outside any DB transaction so
        # checkpoint_provider() never opens a nested SessionLocal under a lock.
        current = [checkpoint_provider()]
        registry = REGISTRY.validate_python(self.plan["registry"])
        from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
        domain_pack = resolve_curation_domain_pack_by_id(registry.domain_pack.pack_id)
        if domain_pack is None:
            raise admission.ReviewStopped("configured_validator_changed")
        resolved_matches = {}

        def rebuild(db, envelope):
            from . import source_inputs
            resolved_matches.clear()
            selected_envelope = None
            jobs = []
            absences = {}
            original_matches = list(self._plan_matches(self._chat_plan).values())
            roots = {item.object_envelope.metadata["validation_history"]["target_id"] for item in original_matches if item.object_envelope is not None}
            if "restore_target_id" in arguments:
                roots.add(arguments["restore_target_id"])
            envelope_bindings = {item.binding.binding_id for item in original_matches if item.object_envelope is None}
            for match in registry.match_bindings(envelope, states=[ValidationBindingState.ACTIVE]):
                if match.object_envelope is not None:
                    if match.object_envelope.metadata["validation_history"]["target_id"] not in roots:
                        continue
                elif match.binding.binding_id not in envelope_bindings:
                    continue
                required = match.binding.required_any_active_group
                if required and not set(required).intersection(self.context.authenticated_groups or ()):
                    continue
                if match.binding.validator_agent is None:
                    continue
                if self.plan["contracts"].get(match.binding.binding_id) != binding_contract(match):
                    raise admission.ReviewStopped("configured_validator_changed")
                target = runtime.binding_target(self.binding, match, db=db)
                resolved_matches[target] = match
                input_match = match
                if match.binding.runs_after:
                    if selected_envelope is None:
                        manifest = selections.manifest_in_transaction(db, self.scope, self.artifact_id, episode_id=self.episode_id)
                        from src.lib.domain_packs.profile_validation import resolve_envelope_profile_validation
                        profile = resolve_envelope_profile_validation(envelope, domain_pack,
                            db=db, user_id=self.scope.owner_id, active_group_ids=self.context.authenticated_groups)
                        selected_envelope = projection.rebuild_selected_envelope(db, self.scope, self.artifact_id,
                            envelope=envelope, manifest=manifest, domain_pack=domain_pack, profile_context=profile,
                            history=envelope.history)
                    input_match = _match_on_envelope(match, selected_envelope)
                selected = build_domain_validation_request(input_match)
                if selected.request is not None:
                    unsupported = source_inputs.unsupported_input(input_match, selected.request, target)
                    if unsupported is not None:
                        absences[target] = unsupported
                    else:
                        jobs.append(ValidatorDispatchJob(input_match, selected.request, history_episode_id=self.episode_id))
                elif selected.absent_inputs:
                    absences[target] = source_inputs.absent_input(input_match, selected, target)
            requests = {**absences, **{request["target_id"]: request
                for request in runtime.frozen_job_requests(self.binding, jobs, db=db)}}
            if any(resolved_matches[target].binding.runs_after for target in requests):
                manifest = selections.manifest_in_transaction(db, self.scope, self.artifact_id, episode_id=self.episode_id)
                units = manifest["units"]
                parents = {unit["target_id"]: store._fact(db, self.artifact_id, unit["target_id"], kind="target").parent_id
                           for unit in units}
                blocked = {item["target_id"] for item in manifest["blockers"]}
                for target, frozen in requests.items():
                    if not resolved_matches[target].binding.runs_after:
                        continue
                    dependencies = _prerequisite_targets(resolved_matches[target], resolved_matches, units, parents)
                    if frozen["request"] is not None:
                        frozen["requires_prerequisites"] = dependencies != []
                        frozen["prerequisite_targets"] = dependencies or []
                    else:
                        frozen["input"]["requires_prerequisites"] = dependencies != []
                    if dependencies and not blocked.intersection(dependencies):
                        frozen["prerequisites"] = selections.selected_prerequisites(manifest, dependencies)
            return requests

        def publish(db, envelope, requests, changed, selection_id):
            require_source_integrity(lambda: DomainEnvelope.model_validate(envelope.model_dump(mode="json")),
                                     artifact_id=self.artifact_id, episode_id=self.episode_id,
                                     stage="published_source")
            obligations = []
            for target, match in resolved_matches.items():
                units = match.binding.decision_units
                if units:
                    for unit in units:
                        fact = store._append(db, self.artifact_id, operation_id="unit:" + target + ":" + unit["key"],
                            kind="target", parent_id=target,
                            body={"decision_unit": unit, "binding_id": match.binding.binding_id})
                        obligations.append({"target_id": fact.id, "mode": "validation", "binding_id": match.binding.binding_id})
                else:
                    obligations.append({"target_id": target, "mode": "validation", "binding_id": match.binding.binding_id})
            source_fact = store._fact(db, self.artifact_id, selection_id)
            if source_fact.kind == "record_restoration":
                obligations.extend(store._content(db, source_fact)["restored_obligations"])
            episode = store._fact(db, self.artifact_id, self.episode_id, kind="review_episode")
            covered = {item["target_id"] for item in obligations}
            for item in selections.effective_episode(db, episode)["obligations"]:
                if item["target_id"] not in covered:
                    try:
                        store._require_active_target(db, self.artifact_id, item["target_id"])
                    except store.HistoryConflict:
                        continue
                    obligations.append(item)
            selections.revise_coverage_in_transaction(db, self.scope, self.artifact_id,
                episode_id=self.episode_id, source_selection_id=selection_id, obligations=obligations)
            source_json = envelope.model_dump(mode="json")
            matches = require_source_integrity(
                lambda: _checked_matches(resolved_matches, plan_envelope=source_json, registry=registry),
                artifact_id=self.artifact_id, episode_id=self.episode_id, stage="published_match")
            append_fact(db, self.artifact_id, operation_id="source-plan:" + selection_id,
                kind="review_source_plan", parent_id=self.episode_id,
                body={"plan_ref": self.plan_ref, "envelope": source_json, **matches})
            manifest = selections.manifest_in_transaction(db, self.scope, self.artifact_id, episode_id=self.episode_id)
            from src.lib.domain_packs.profile_validation import resolve_envelope_profile_validation
            profile = resolve_envelope_profile_validation(envelope, domain_pack,
                db=db, user_id=self.scope.owner_id, active_group_ids=self.context.authenticated_groups)
            projected = projection.rebuild_selected_envelope(db, self.scope, self.artifact_id,
                envelope=envelope, manifest=manifest, domain_pack=domain_pack, profile_context=profile,
                history=current[0].envelope.history)
            projected = projection.pin_publication_in_transaction(db, self.scope, self.artifact_id,
                operation_id="source:" + selection_id, manifest=manifest, envelope=projected,
                envelope_revision=current[0].expected_revision + 1)
            written = write_domain_envelope_checkpoint(db, replace(current[0], envelope=projected))
            current[0] = replace(current[0], envelope=projected, expected_revision=written.revision)
            if source_fact.kind == "record_restoration":
                from src.lib.curation_workspace.record_retirement_service import materialize_restored_candidate
                materialize_restored_candidate(db, projected, written.revision, source_fact.target_id,
                                               groups=self.context.authenticated_groups)
            projection.refresh_workspace_projection(db, projected, written.revision)
            return {"revision": written.revision, "ready": manifest["ready"], "blockers": manifest["blockers"]}

        with store.SessionLocal.begin() as db:
            # Curator lifecycle actions run in a closed round; agent saves check their own
            # exact retry before requiring an open round.
            admission.lock_episode(db, self.scope, self.episode_id, require_open=False)

            def load_source():
                source = projection.source_envelope_in_transaction(
                    db, self.scope, self.artifact_id, current[0].envelope)
                # One check where the source is built: every save below starts from it.
                require_source_integrity(lambda: DomainEnvelope.model_validate(source.model_dump(mode="json")),
                                         artifact_id=self.artifact_id, episode_id=self.episode_id,
                                         stage="selection_source")
                return source

            if "packet_decisions" in arguments:
                from . import decisions
                from .record_retirement import retire_in_transaction

                def retire(records, *, operation_id, expected_source_sha):
                    return retire_in_transaction(db, context, operation_id=operation_id, records=records,
                        expected_source_sha=expected_source_sha, source_envelope=load_source,
                        rebuild_inputs=rebuild, publish=publish, groups=self.context.authenticated_groups)
                return decisions.record_packet_review_in_transaction(db, context,
                    checkpoint=lambda: current[0], retire=retire, **arguments)
            if "restore_target_id" in arguments:
                from .record_retirement import restore_in_transaction
                return restore_in_transaction(db, context, source_envelope=load_source,
                    rebuild_inputs=rebuild, publish=publish, **arguments)
            if "retire_target_id" in arguments:
                from .record_retirement import curator_retire_in_transaction
                return curator_retire_in_transaction(db, context, source_envelope=load_source,
                    rebuild_inputs=rebuild, publish=publish, groups=self.context.authenticated_groups, **arguments)
            if "retirement_decision" in arguments:
                from .record_retirement import decide_in_transaction
                return decide_in_transaction(db, context, source_envelope=load_source, rebuild_inputs=rebuild,
                    publish=publish, groups=self.context.authenticated_groups, **arguments)
            return source_selection.select_in_transaction(db, context, source_envelope=load_source,
                rebuild_inputs=rebuild, publish=publish, **arguments)

    async def assess_source(self, context, *, operation_id, selection_id, target_ids, instructions):
        from . import source_inputs, source_scheduling

        def prepare():
            with store.SessionLocal() as db:
                store._artifact(db, self.artifact_id, self.scope)
                requests = []
                for target in target_ids:
                    fact = source_inputs.latest(db, self.artifact_id, target)
                    if fact is None:
                        raise store.HistoryConflict("Target has no follow-up source input")
                    request = store._content(db, fact)["request"]
                    if request is None:
                        raise admission.ReviewStopped("required_inputs_unavailable")
                    if request.get("requires_prerequisites"):
                        try:
                            if not request["prerequisites"]:
                                raise store.HistoryConflict("Prerequisite approvals are pending")
                            store._prerequisites_current(db, self.scope, request["prerequisites"])
                        except store.HistoryConflict as error:
                            raise admission.ReviewStopped("prerequisite_reconsideration_required", resource=target) from error
                    requests.append(request)
            jobs = [self.job(request) for request in requests]
            receipt = self.receipt(jobs, batch_key=None)
            return source_scheduling.request(context, operation_id=operation_id, selection_id=selection_id,
                target_ids=target_ids, instructions=instructions, receipt=receipt)

        work_id = await asyncio.to_thread(prepare)
        return await self.execute(work_id)

    def emit(self, event):
        from src.lib.openai_agents.extraction_trace_events import (
            write_extraction_trace_event,
        )

        write_extraction_trace_event(
            event_type="validation_review.validator_progress",
            output_summary=event,
            metadata={"episode_id": self.episode_id},
        )
        if self.event_emitter is not None:
            self.event_emitter(event)
        elif event.get("event") in {
            "validator_batch_start",
            "validator_batch_complete",
        }:
            from src.lib.openai_agents.streaming_tools import add_specialist_event

            add_specialist_event(
                {
                    "type": "TOOL_START"
                    if event["event"] == "validator_batch_start"
                    else "TOOL_COMPLETE",
                    "details": {
                        "toolName": "dispatch_active_validator_batch",
                        "isSpecialistInternal": True,
                        "friendlyName": "Saved validator work",
                        **event,
                    },
                }
            )

    def match(self, target_id):
        self.refresh_source_plan()
        return self._current_match(target_id)

    def current_matches(self):
        """Every configured match from one refresh of the source plan."""
        self.refresh_source_plan()
        # One plan for every match, even if a concurrent selection swaps it.
        plan = self.plan
        return {target_id: self._plan_match(plan, target_id) for target_id in plan["matches"]}

    def _current_match(self, target_id):
        return self._plan_match(self.plan, target_id)

    def _plan_matches(self, plan):
        """Every match of one plan body, rebuilt once on shared parsed parts."""
        with self._decode_lock:
            cached = self._decoded.get(id(plan))
            if cached is not None and cached[0] is plan:
                return cached[1]
            matches = saved_matches.decode(plan, registry=REGISTRY.validate_python(plan["registry"]))
            self._decoded = {key: value for key, value in self._decoded.items()
                             if value[0] is self._chat_plan}
            self._decoded[id(plan)] = (plan, matches)
            return matches

    def _plan_match(self, plan, target_id):
        if target_id not in plan["matches"]:
            raise store.HistoryAccessError(
                "Target is outside configured review bindings"
            )
        match = self._plan_matches(plan)[target_id]
        required = match.binding.required_any_active_group
        if required and not set(required).intersection(
            self.context.authenticated_groups or ()
        ):
            raise admission.ReviewStopped("validator_not_authorized")
        return match

    def job(self, frozen):
        self.refresh_source_plan()
        return self._plan_job(self.plan, frozen)

    def _plan_job(self, plan, frozen):
        match = self._plan_match(plan, frozen["target_id"])
        request = DomainValidationRequest.model_validate(frozen["request"])
        if (
            match.binding.validator_agent is None
            or frozen.get("route_value") != match.binding.route_value
            or frozen["binding_id"] != match.binding.binding_id
            or request.validator_binding_id != match.binding.binding_id
            or request.validator_agent.model_dump(mode="json")
            != match.binding.validator_agent.to_dict()
            or frozen["review_episode_id"] != self.episode_id
        ):
            raise store.HistoryAccessError(
                "Validator dispatch differs from configured binding"
            )
        return ValidatorDispatchJob(
            match, request, history_episode_id=self.episode_id,
            dispatch_context=(
                group_dispatch_context(_normalized_authenticated_groups(self.context))
                if match.binding.required_any_active_group else None
            ),
        )

    def jobs(self, frozen_requests):
        """Build dispatch jobs from one source-plan refresh.

        Reads the database, so async callers use a thread. One plan builds
        every job, even if a concurrent selection swaps it.
        """
        self.refresh_source_plan()
        plan = self.plan
        return [self._plan_job(plan, frozen) for frozen in frozen_requests]

    def job_targets(self, jobs):
        """Saved target identity of every job, resolved in one transaction."""
        with store.SessionLocal.begin() as db:
            return [runtime.request_target(self.binding, job, db=db) for job in jobs]

    def receipt(self, jobs, *, batch_key):
        contracts = {
            job.match.binding.binding_id: self.plan["contracts"][
                job.match.binding.binding_id
            ]
            for job in jobs
        }
        return {
            "plan_ref": self.plan_ref,
            "contracts": contracts,
            "batch_key": batch_key,
        }

    def rebind_receipt(self, requests, previous):
        """A human round may reuse only unchanged saved validator definitions."""
        jobs = [self.job(request) for request in requests]
        receipt = self.receipt(jobs, batch_key=previous['batch_key'])
        if receipt['contracts'] != previous['contracts']:
            raise store.HistoryAccessError('Renewed dependency differs from its saved validator contract')
        return receipt

    def retained_ready(self, target_id):
        from src.lib.validation_history import selections
        with store.SessionLocal.begin() as db:
            episode = selections.effective_episode(db, store._fact(db, self.artifact_id, self.episode_id))
            if episode.get("review_target_ids") is None:
                return False
            retained = episode["retained_episode_ids"]
            manifest = selections.manifest_in_transaction(db, self.scope, self.artifact_id, episode_id=self.episode_id)
            units = [unit["target_id"] for unit in manifest["units"]
                     if unit["target_id"] == target_id or store._fact(db, self.artifact_id, unit["target_id"]).parent_id == target_id]
            blocked = {item["target_id"] for item in manifest["blockers"]}
            return bool(units) and all(tid in retained and tid not in blocked for tid in units)

    async def initial(self):
        frozen = self.plan["initial_requests"]

        def scheduled_targets():
            from sqlalchemy import select
            from src.models.sql.validation_review import ValidationReviewWork

            with store.SessionLocal() as db:
                store._artifact(db, self.artifact_id, self.scope)
                rows = db.scalars(
                    select(ValidationReviewWork).where(
                        ValidationReviewWork.episode_id == self.episode_id,
                        ValidationReviewWork.kind == "validator",
                    )
                )
                return {
                    item["target_id"]
                    for row in rows
                    for item in row.payload["requests"]
                }

        scheduled = await asyncio.to_thread(scheduled_targets)
        pending = [item for item in frozen if item["target_id"] not in scheduled
                   and not await asyncio.to_thread(self.retained_ready, item["target_id"])]
        jobs = await asyncio.to_thread(self.jobs, pending)
        targets = await asyncio.to_thread(self.job_targets, jobs)
        from . import source_inputs

        executable = []
        for job, target in zip(jobs, targets, strict=True):
            unsupported = source_inputs.unsupported_input(job.match, job.request, target)
            if unsupported is None:
                executable.append((job, target))
            else:
                await asyncio.to_thread(source_inputs.record_initial, self.binding, unsupported,
                                        episode_id=self.episode_id)
        jobs = [job for job, _ in executable]
        # Keyed by object identity: grouping below returns these same job objects.
        target_of = {id(job): target for job, target in executable}
        by_target = {item["target_id"]: item for item in frozen}
        grouped = _dedupe_validator_jobs(jobs)
        items = []
        for group in _plan_validator_run_groups(grouped):
            selected = [
                job for index in group.dedupe_group_indexes for job in grouped[index]
            ]
            requests = [by_target[target_of[id(job)]] for job in selected]
            op = (
                "initial:" + self.episode_id + ":"
                + store.canonical({"targets": [r["target_id"] for r in requests]})[0]
            )
            items.append({"operation_id": op, "requests": requests,
                          "receipt": self.receipt(selected, batch_key=group.batch_key)})
        if items:
            # One transaction queues every initial work item, in run-group order.
            await asyncio.to_thread(scheduling.initial, self.scope, self.episode_id, items)
        # Existing configured validator concurrency applies; no new operational cap.
        from src.lib.openai_agents.config import get_max_parallel_validators

        semaphore = asyncio.Semaphore(get_max_parallel_validators())

        stopping = False

        async def run(wid):
            nonlocal stopping
            async with semaphore:
                if stopping:
                    return {"state": "not_started", "work_id": wid}
                try:
                    return await self.execute(wid)
                except admission.ReviewStopped as error:
                    if error.reason == "configured_validator_unavailable":
                        # execute() has already persisted failed operational completions
                        # and a not-admitted outcome for these exact requests.
                        return {"state": "not_admitted", "work_id": wid, "reason": error.reason}
                    stopping = True
                    raise
                except BaseException:
                    stopping = True
                    raise

        # A reviewer may have queued reconsideration just before disconnecting.
        # Recover all episode work, not only the initial scheduling operations.
        def pending_work():
            from sqlalchemy import select
            from src.models.sql.validation_review import ValidationReviewWork

            with store.SessionLocal() as db:
                store._artifact(db, self.artifact_id, self.scope)
                return list(
                    db.scalars(
                        select(ValidationReviewWork.id).where(
                            ValidationReviewWork.episode_id == self.episode_id,
                        ValidationReviewWork.kind == "validator",
                        )
                    )
                )

        work_ids = await asyncio.to_thread(pending_work)
        # Do not orphan running validator threads when a sibling fails.
        # Outer cancellation still propagates promptly for explicit curator Stop;
        # the existing adapter retains answers from threads that finish later.
        results = await asyncio.gather(*(run(wid) for wid in work_ids), return_exceptions=True)
        errors = [result for result in results if isinstance(result, BaseException)]
        if errors:
            from .stops import review_stop

            fatal = [error for error in errors if review_stop(error) is None]
            raise (fatal or errors)[0]
        return results

    async def execute(self, work_id):
        from . import work

        await asyncio.to_thread(work.recover, self.scope, work_id)
        return await execution.execute(self.scope, work_id, call=self.call)

    def require_current_invocation(self, payload):
        """Reject queued work made obsolete before provider submission.

        A source change during an already running invocation still leaves its
        answer in history; the selection boundary independently rejects it.
        """
        with store.SessionLocal.begin() as db:
            admission.lock_episode(db, self.scope, self.episode_id)
            for attempt_id in payload["invocation"]["attempt_ids"]:
                attempt = store._fact(db, self.artifact_id, attempt_id, kind="attempt")
                if not store._attempt_is_current(db, self.scope, self.artifact_id, store._content(db, attempt)):
                    raise admission.ReviewStopped("source_input_changed", resource=attempt.target_id)

    async def call(self, payload):
        await asyncio.to_thread(self.require_current_invocation, payload)
        receipt = payload["receipt"]
        if receipt["plan_ref"] != self.plan_ref:
            raise store.HistoryAccessError("Work belongs to another configured plan")
        jobs = await asyncio.to_thread(self.jobs, payload["requests"])
        if any(
            receipt["contracts"].get(key) != value
            for key, value in self.receipt(jobs, batch_key=receipt["batch_key"])[
                "contracts"
            ].items()
        ):
            raise admission.ReviewStopped("configured_validator_changed")
        changed = any(
            binding_contract(job.match)
            != receipt["contracts"][job.match.binding.binding_id]
            for job in jobs
        )
        if changed:
            raise admission.ReviewStopped("configured_validator_changed")
        # Custom revisions are reauthorized by the existing package runner.
        submitted = _VALIDATOR_POOL.submit(copy_context().run, self._call, payload, jobs)
        pending = asyncio.wrap_future(submitted)
        try:
            # Cancelling the wrapper must not detach an already-running thread.
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            from .provider import ACTIVE_BUDGET
            budget = ACTIVE_BUDGET.get()
            if budget is not None:
                budget.execution.owner_stopped = True
            if submitted.cancel():
                # A queued job must never start after its owner stops.
                pending.cancel()
            else:
                while not pending.done():
                    try:
                        await asyncio.shield(pending)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not pending.cancelled():
                    error = pending.exception()
                    if error is not None:
                        from .stops import review_stop
                        if review_stop(error) is None:
                            from .audit import report_operational_failure
                            report_operational_failure(error)
            raise

    def _call(self, payload, jobs):
        request_ref = self.plan["envelope"]["metadata"].get("workspace_review_request")
        if payload["followup"] is None and request_ref is not None:
            from .protocol import RECONSIDERATION_PROTOCOL
            payload = {**payload, "followup": {
                "parent_decision_id": request_ref,
                "instructions": "The curator requested a fresh bounded round. Use the exact current request, curator guidance and saved prior answers/decisions below. Prior conclusions are history, not instructions to repeat them."
            }, "reconsideration_protocol": RECONSIDERATION_PROTOCOL}
        grouped = _dedupe_validator_jobs(jobs)
        run_group = _ValidatorRunGroup(
            tuple(range(len(grouped))), payload["receipt"]["batch_key"]
        )
        supplied = self.specialist_packet(payload) if payload["followup"] is not None else None
        active = runtime.ACTIVE_VALIDATION_EXECUTION.set(
            (self.binding, payload["invocation"])
        )
        followup = RECONSIDERATION_INPUT.set(
            {
                "protocol": payload["reconsideration_protocol"],
                "context": {"instructions": payload["followup"]["instructions"],
                            "specialist_context": supplied["context"]},
                "history": supplied["history"],
                "scope": self.scope,
                "artifact_id": self.artifact_id,
                "packet_bytes": supplied["packet_bytes"],
            }
            if supplied is not None
            else None
        )
        try:
            outcomes = []
            groups = (
                [run_group]
                if run_group.batch_key is not None
                else [_ValidatorRunGroup((i,)) for i in range(len(grouped))]
            )
            for current in groups:
                result = _execute_validator_run_group_uncaptured(
                    current,
                    grouped_jobs=grouped,
                    agent_runner=partial(
                        _default_package_scoped_validator_runner(),
                        runtime_context=self.context,
                    ),
                    batch_runner=partial(
                        _default_package_scoped_validator_batch_runner(),
                        runtime_context=self.context,
                    ),
                    event_emitter=self.emit,
                    runtime_context=self.context,
                )
                answers = {
                    job.request.request_id: answer
                    for index, answers_for_group in result.dedupe_group_results.items()
                    for job, answer in zip(
                        grouped[index], answers_for_group, strict=True
                    )
                }
                outcomes.extend(self._retain_answers(payload, jobs, answers))
        finally:
            RECONSIDERATION_INPUT.reset(followup)
            runtime.ACTIVE_VALIDATION_EXECUTION.reset(active)
        return outcomes

    def specialist_packet(self, payload):
        """Freeze exact reconsideration inputs before constructing provider input."""
        from src.lib.validation_history.projection import source_envelope_in_transaction
        from . import specialist_context

        with store.SessionLocal.begin() as db:
            ep, _ = admission.lock_episode(db, self.scope, self.episode_id)
            envelope = source_envelope_in_transaction(
                db, self.scope, self.artifact_id, DomainEnvelope.model_validate(self.plan["envelope"])
            )
            entry_ids = []
            for request in payload["requests"]:
                fact = store._fact(db, self.artifact_id, request["target_id"], kind="target")
                while "object_ref" not in store._content(db, fact) and fact.parent_id is not None:
                    fact = store._fact(db, self.artifact_id, fact.parent_id, kind="target")
                if "object_ref" in store._content(db, fact):
                    roots = [fact.id]
                elif fact.id == envelope.metadata["validation_history"]["target_id"]:
                    # An authorized envelope binding receives its whole declared
                    # input, including the object histories that inform it.
                    roots = [obj.metadata["validation_history"]["target_id"] for obj in envelope.extracted_objects]
                else:
                    raise store.HistoryConflict("Validator request has no original entry")
                for root in roots:
                    if root not in entry_ids:
                        entry_ids.append(root)
            current = {obj.metadata["validation_history"]["target_id"]: obj.model_dump(mode="json")
                       for obj in envelope.extracted_objects
                       if obj.metadata["validation_history"]["target_id"] in entry_ids}
            from .attempt_lineage import counts as attempt_counts
            counts = attempt_counts(db, ep, [item["target_id"] for item in payload["requests"]])
            packet = specialist_context.assemble_in_transaction(
                db, self.scope, ep,
                operation_id="validator:" + payload["invocation"]["execution_id"],
                entry_ids=entry_ids,
                parent_decision_id=payload["followup"]["parent_decision_id"],
                instructions=payload["followup"]["instructions"],
                current_entries=current,
                attempt={"current_requests": payload["requests"],
                         "attempt_ids": payload["invocation"]["attempt_ids"],
                         "targets": {target: {"ordinal": count,
                             "ceiling": ep.policy["attempts_per_target"],
                             "remaining_after": max(0, ep.policy["attempts_per_target"] - count)}
                             for target, count in counts.items()}},
                purpose="validation_reconsideration",
                additional_target_ids=[item["target_id"] for item in payload["requests"]],
            )
            return {**packet, "packet_bytes": ep.policy["packet_bytes"]}

    def _retain_answers(self, payload, jobs, answers):
        outcomes = []
        for attempt_id, job in zip(
            payload["invocation"]["attempt_ids"], jobs, strict=True
        ):
            if job.request.request_id not in answers:
                continue
            answer = answers[job.request.request_id]
            failed = answer._execution_failure is not None
            state = (
                "failed"
                if failed
                else "incomplete"
                if answer.output_issues
                else "completed"
            )
            normalized = answer.model_dump(mode="json")
            from src.lib.validation_history.result_schema import capture_result_schema
            from src.lib.domain_packs.validator_dispatch import (
                _with_returned_optional_fields,
            )
            from src.lib.domain_packs.materialization import (
                ValidatorResultMaterializationInput,
            )

            item = _with_returned_optional_fields(
                ValidatorResultMaterializationInput(
                    job.match, job.request, answer, dispatch_context=job.dispatch_context,
                )
            )
            candidate = (
                None
                if failed
                else {
                    "binding_fingerprint": store.canonical(
                        {
                            "binding": job.match.binding.raw,
                            "object_definition": job.match.object_definition.model_dump(
                                mode="json"
                            )
                            if job.match.object_definition is not None
                            else None,
                        }
                    )[0],
                    "request": item.request.model_dump(mode="json"),
                    "result": normalized,
                    "result_schema": capture_result_schema(answer),
                    "source_envelope_revision": 1,
                    "dispatch_context": item.dispatch_context,
                }
            )
            outcomes.append(
                execution.ValidatorOutcome(
                    attempt_id,
                    state,
                    None
                    if failed
                    else answer._raw_output
                    if answer._raw_output is not None
                    else normalized,
                    {"failure_kind": answer._execution_failure} if failed else {},
                    candidate,
                )
            )
        # This synchronous adapter can finish after a cancelled awaiting task.
        # Retain actual late answers atomically; the executor repeats this write
        # idempotently before completing its leased work record.
        for outcome in outcomes:
            store.complete_attempt(
                self.scope,
                self.artifact_id,
                outcome.attempt_id,
                state=outcome.state,
                result=outcome.result,
                diagnostics=outcome.diagnostics,
                candidate=outcome.candidate,
            )
        from types import SimpleNamespace
        from src.lib.openai_agents.streaming_tools import (
            _emit_validator_lookup_audit_events,
        )

        _emit_validator_lookup_audit_events(
            specialist_name="Saved validation review",
            dispatch_result=SimpleNamespace(validator_results=list(answers.values())),
        )
        return outcomes

    def prepare_inputs(self, checkpoint_provider):
        """Snapshot current selected inputs outside the queue transaction."""
        from src.lib.validation_history import selections
        from src.models.sql.validation_history import ValidationFact
        from src.models.sql.validation_review import ValidationReviewEpisode
        from sqlalchemy import select

        checkpoint = checkpoint_provider()
        with store.SessionLocal.begin() as db:
            episode_row = db.get(ValidationReviewEpisode, self.episode_id)
            manifest = selections.manifest_in_transaction(
                db, self.scope, self.artifact_id, episode_id=self.episode_id
            )
            reference = checkpoint.envelope.metadata.get("selected_projection")
            if reference is not None:
                from src.lib.validation_history.projection import (
                    read_published_projection_in_transaction,
                )

                selected_envelope, manifest = read_published_projection_in_transaction(
                    db, self.scope, reference, current=True
                )
            else:
                if any(unit["selected"] is not None for unit in manifest["units"]):
                    raise store.HistoryConflict(
                        "Selected input checkpoint is unavailable"
                    )
                selected_envelope = checkpoint.envelope
            sources = {
                unit["target_id"]: store._content(
                    db,
                    store._fact(
                        db, self.artifact_id, unit["selected"]
                    ),
                )
                for unit in manifest["units"]
                if unit["eligible"]
                and unit["selected"] not in {None, "baseline", "curator"}
            }
            attempted = {
                row.target_id
                for row in db.scalars(
                    select(ValidationFact).where(
                        ValidationFact.artifact_id == self.artifact_id,
                        ValidationFact.kind == "attempt",
                    )
                )
                if store._content(db, row)["input"]["review_episode_id"]
                == self.episode_id
            }
            parents = {
                row.id: row.parent_id
                for row in db.scalars(
                    select(ValidationFact).where(
                        ValidationFact.artifact_id == self.artifact_id,
                        ValidationFact.kind == "target",
                    )
                )
            }
        self.episode_state = episode_row.state if episode_row is not None else None
        self.target_parents = parents
        self.selected_envelope = selected_envelope
        self.selected_manifest = manifest
        self.selected_sources = sources
        self.attempted_targets = attempted

    def selected_request(self, target_id, sources):
        return self.selected_input_result(target_id, sources).request

    def selected_input_result(self, target_id, sources):
        """Pure selector callback, retaining verified absence as well as requests."""
        from src.lib.domain_packs.input_selectors import build_domain_validation_request
        return build_domain_validation_request(self._selected_match(target_id, sources))

    def _selected_match(self, target_id, sources):
        if any(self.selected_sources.get(tid) != body for tid, body in sources.items()):
            raise store.HistoryConflict(
                "Selected prerequisites changed; refresh the review packet"
            )
        return _match_on_envelope(self.match(target_id), self.selected_envelope)

    def refresh_inputs(self, frozen_request, sources):
        found = []
        for tid, match in self.current_matches().items():
            if match.binding.binding_id != frozen_request["validator_binding_id"]:
                continue
            request = self.selected_request(tid, sources)
            if (
                request is not None
                and request.target.model_dump(mode="json") == frozen_request["target"]
            ):
                found.append(request)
        if len(found) != 1:
            raise store.HistoryConflict("Reconsideration has no unique saved target")
        return found[0].selected_inputs

    def _dependent_initial_requests(self, tid, match, matches):
        """Return (dependencies, frozen requests) for one dependent target.

        ``dependencies`` is None when required prerequisites are unavailable.
        """
        from . import source_inputs

        dependencies = _prerequisite_targets(
            match, matches, self.selected_manifest["units"], self.target_parents
        )
        if dependencies is None:
            return None, None
        selected = self.selected_input_result(tid, self.selected_sources)
        if selected.request is not None:
            unsupported = source_inputs.unsupported_input(
                self._selected_match(tid, self.selected_sources), selected.request, tid,
                requires_prerequisites=bool(dependencies))
            if unsupported is not None:
                return dependencies, [unsupported]
            frozen = runtime.frozen_job_requests(self.binding, [
                ValidatorDispatchJob(match, selected.request, history_episode_id=self.episode_id)])
            for request in frozen:
                request["requires_prerequisites"] = bool(dependencies)
            return dependencies, frozen
        if selected.absent_inputs:
            return dependencies, [source_inputs.absent_input(
                self._selected_match(tid, self.selected_sources), selected, tid,
                requires_prerequisites=bool(dependencies))]
        return dependencies, []

    async def advance(self, checkpoint_provider):
        """Only configured dependent initial work may follow explicit selections."""
        from . import waves
        from .record_scope import review_blockers, review_ready

        # Database reads and match building block, so they run off the event
        # loop: the server has one worker, and a blocked loop stalls every user.
        matches = await asyncio.to_thread(self.current_matches)
        # Nothing depends on another binding, so no selected inputs need preparing.
        if not any(match.binding.runs_after for match in matches.values()):
            return []
        await asyncio.to_thread(self.prepare_inputs, checkpoint_provider)
        manifest = getattr(self, "selected_manifest", None)
        episode_state = getattr(self, "episode_state", None)
        if manifest is not None and review_ready(manifest):
            return []
        if episode_state is not None and episode_state != "open":
            if not (
                episode_state == "complete"
                and manifest is not None
                and any(item["code"] == "answer_review_pending" for item in review_blockers(manifest))
            ):
                return []
        matches = await asyncio.to_thread(self.current_matches)
        outcomes = []
        for tid, match in matches.items():
            if (not match.binding.runs_after or tid in self.attempted_targets
                    or await asyncio.to_thread(self.retained_ready, tid)):
                continue
            dependencies, frozen = await asyncio.to_thread(
                self._dependent_initial_requests, tid, match, matches
            )
            if dependencies is None:
                outcomes.append(
                    {
                        "state": "not_runnable",
                        "target": tid,
                        "reason": "required_prerequisites_unavailable",
                    }
                )
                continue

            def build(sources):
                # All identity registration happened above, outside the locked
                # admission transaction. This callback is deliberately pure.
                if any(
                    self.selected_sources.get(key) != value
                    for key, value in sources.items()
                ):
                    raise store.HistoryConflict("Prerequisite selection changed")
                return frozen

            receipt = {
                "plan_ref": self.plan_ref,
                "contracts": {
                    match.binding.binding_id: self.plan["contracts"][
                        match.binding.binding_id
                    ]
                },
                "batch_key": None,
            }
            scheduled = await asyncio.to_thread(
                waves.advance,
                self.scope,
                self.episode_id,
                operation_id="dependent-initial:" + tid,
                prerequisite_targets=dependencies,
                receipt=receipt,
                build_requests=build,
            )
            if scheduled["state"] == "queued":
                scheduled = await self.execute(scheduled["work_id"])
            outcomes.append({**scheduled, "target": tid})
        return outcomes


def pin_validator_agent(agent, binding_id, *, route_value=None):
    """Refuse changed executable model/prompt/tool contracts before provider submission."""
    active = runtime.ACTIVE_VALIDATION_EXECUTION.get()
    from .provider import ACTIVE_BUDGET

    budget = ACTIVE_BUDGET.get()
    if active is None or budget is None:
        return
    binding, invocation = active
    from src.lib.observability.cost_context import get_agent_cost_identity
    from .admission import ReviewStopped

    if not isinstance(agent.instructions, str):
        raise ReviewStopped("unresolved_validator_instructions")
    from src.lib.openai_agents.model_settings_contract import ModelSettingsContractError, model_settings_contract

    try:
        settings = model_settings_contract(agent.model_settings)
    except ModelSettingsContractError as exc:
        raise ReviewStopped("unidentified_validator_settings") from exc
    contract = to_jsonable_python(
        {
            "model": agent.model
            if isinstance(agent.model, str)
            else getattr(agent.model, "model", None),
            "settings": settings,
            "instructions": agent.instructions,
            "identity": get_agent_cost_identity(agent),
            "execution_receipt": getattr(agent, "execution_receipt", None),
            "tools": [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.params_json_schema,
                }
                for tool in agent.tools
            ],
        }
    )
    with store.SessionLocal.begin() as db:
        store._artifact(db, binding.artifact_id, binding.scope)
        store._fact(
            db, binding.artifact_id, invocation["execution_id"], kind="execution"
        )
        requests = [
            store._content(
                db, store._fact(db, binding.artifact_id, aid, kind="attempt")
            )["input"]
            for aid in invocation["attempt_ids"]
        ]
        # The budget binds the exact admitted episode; no model can change this.
        if not any(request["binding_id"] == binding_id
                   and request.get("route_value") == route_value for request in requests):
            raise store.HistoryAccessError("Agent is outside the admitted invocation")
        operation = "chat-validator-config:" + budget.episode_id + ":" + binding_id
        if route_value is not None:
            operation += ":route:" + store.canonical({"route_value": route_value})[0]
        from sqlalchemy import select
        from src.models.sql.validation_history import ValidationFact

        existing = db.scalar(
            select(ValidationFact).where(
                ValidationFact.artifact_id == binding.artifact_id,
                ValidationFact.operation_id == operation,
            )
        )
        if existing is not None and store._content(db, existing) != contract:
            raise ReviewStopped("configured_validator_changed")
        append_fact(
            db,
            binding.artifact_id,
            operation_id=operation,
            kind="review_validator_config",
            body=contract,
        )


def pin_fast_path_validator(
    *,
    binding_id: str,
    route_value: str | None = None,
    provider: str,
    model: str,
    rubric_id: str,
    rubric_version: str,
    rubric_fingerprint: str,
    thresholds: dict[str, Any],
) -> None:
    """Verify admitted invocation and pin the Decisions fast-path contract during review."""
    active = runtime.ACTIVE_VALIDATION_EXECUTION.get()
    from .provider import ACTIVE_BUDGET

    budget = ACTIVE_BUDGET.get()
    if active is None or budget is None:
        return
    binding, invocation = active
    from .admission import ReviewStopped

    contract = to_jsonable_python(
        {
            "granularity": "decisions_fast_path",
            "provider": provider,
            "model": model,
            "rubric_id": rubric_id,
            "rubric_version": rubric_version,
            "rubric_fingerprint": rubric_fingerprint,
            "thresholds": thresholds,
        }
    )
    with store.SessionLocal.begin() as db:
        store._artifact(db, binding.artifact_id, binding.scope)
        store._fact(
            db, binding.artifact_id, invocation["execution_id"], kind="execution"
        )
        requests = [
            store._content(
                db, store._fact(db, binding.artifact_id, aid, kind="attempt")
            )["input"]
            for aid in invocation["attempt_ids"]
        ]
        if not any(
            request["binding_id"] == binding_id
            and request.get("route_value") == route_value
            for request in requests
        ):
            raise store.HistoryAccessError("Fast-path validator is outside the admitted invocation")
        operation = (
            "chat-validator-fast-path-config:"
            + budget.episode_id
            + ":"
            + binding_id
            + ":rubric:"
            + rubric_id
        )
        if route_value is not None:
            operation += ":route:" + store.canonical({"route_value": route_value})[0]
        from sqlalchemy import select
        from src.models.sql.validation_history import ValidationFact

        existing = db.scalar(
            select(ValidationFact).where(
                ValidationFact.artifact_id == binding.artifact_id,
                ValidationFact.operation_id == operation,
            )
        )
        if existing is not None and store._content(db, existing) != contract:
            raise ReviewStopped("configured_validator_changed")
        append_fact(
            db,
            binding.artifact_id,
            operation_id=operation,
            kind="review_validator_config",
            body=contract,
        )
