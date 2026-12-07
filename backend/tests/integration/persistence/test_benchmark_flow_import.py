"""The resolver imports a curator's flow as their own private copy (design 8.3 and 15.2)."""

from copy import deepcopy
from dataclasses import replace
from uuid import UUID

import pytest
import sqlalchemy as sa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from pydantic import create_model
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.orm import Session

from src.api import benchmark_flow_imports as api
from src.lib.agent_studio import custom_agent_service as service
from src.lib.agent_studio import runtime_validation
from src.lib.benchmarks.execution_context import BenchmarkCuratorContext
from src.lib.config.models_loader import get_model, resolve_model_id
from src.lib.config import schema_discovery
from src.lib.agent_studio.execution_revision_service import (append_execution_revision,
                                                             authorize_execution_receipt)
from src.lib.agent_studio.execution_snapshot import capture_execution_snapshot
from src.lib.benchmarks.saved_flows import flow_summary
from src.lib.flow_transfer import importer
from src.lib.flow_transfer.bundle import check_bundle
from src.lib.flow_transfer.config import FlowImportConfig
from src.lib.flow_transfer.export import ExportCurator, evaluate_flow
from src.lib.flow_transfer.ids import derived_agent_key, derived_id
from src.lib.flow_transfer.importer import (ImportContext, ImportRefused, import_dependencies,
                                            import_flow, unchanged_import)
from src.lib.flows.execution_revisions import (flow_execution_revision_findings,
                                               resolve_flow_execution_revisions)
from src.lib.flows import execution_revisions
from src.models.sql import database
from src.models.sql import Agent, AgentExecutionRevision, BenchmarkFlowImport, CurationFlow
from src.models.sql.generic_extraction_profile import (GenericExtractionProfile,
                                                       GenericExtractionProfileRevision)
from src.schemas.agent_execution_revision import AgentExecutionSnapshot, AgentOutputContract
from src.schemas.flows import FlowDefinition
from src.schemas.generic_extraction_profile import GenericProfileContract
from .test_agent_execution_revision_persistence import builder_policies, execution_db  # noqa: F401
from .test_benchmark_flow_import_migration import run_flow_import_migration
from .test_flow_export import evaluate, profile_bound, share
from .test_generic_profile_persistence import profile_db  # noqa: F401
from .test_retired_model_conversion import make_agent, make_flow, receipt, world  # noqa: F401

ISSUER = "https://ai-curation-dev.example.org"
CURATOR_ISS = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_synthetic"


@pytest.fixture
def resolver(world):  # noqa: F811
    run_flow_import_migration(world)
    return world


def head(db, agent):
    return db.get(AgentExecutionRevision, agent.execution_revision_id)


def exported(db, flow, owner=1, groups=()):
    curator = ExportCurator(subject=f"sub-{owner}", issuer=CURATOR_ISS, user_id=owner,
                            groups=list(groups))
    evaluated = evaluate_flow(db, flow, curator, issuer=ISSUER, app_version="0.10.1",
                              exported_at="2026-10-06T10:00:00Z")
    assert evaluated.reason is None
    assert evaluated.bundle is not None
    return check_bundle(evaluated.bundle)


def context(user_id=2, groups=()):
    return ImportContext(user_id=user_id, subject=f"sub-{user_id}", groups=list(groups),
                         export_issuer=ISSUER)


def run_import(db, ctx, checked):
    done = unchanged_import(db, ctx, checked)
    if done is not None:
        return done
    import_dependencies(db, ctx, checked)
    return import_flow(db, ctx, checked)


def count(db, model):
    return db.scalar(sa.select(sa.func.count()).select_from(model))


def copy_of(db, agent, user_id=2):
    return db.scalar(sa.select(Agent).where(Agent.agent_key == derived_agent_key(
        agent.id, export_issuer=ISSUER, importer_sub=f"sub-{user_id}")))


@pytest.fixture
def committed_import(resolver, monkeypatch):
    """Run the endpoint's real phase commits in fresh sessions, isolated by the fixture."""
    connection = resolver.get_bind()
    commits = []

    def sessions():
        session = Session(bind=connection, join_transaction_mode="create_savepoint")
        sa.event.listen(session, "after_commit", lambda _: commits.append(True))
        return session

    monkeypatch.setattr(api, "SessionLocal", sessions)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    monkeypatch.setattr(runtime_validation, "SessionLocal", sessions)
    monkeypatch.setattr(runtime_validation, "_load_expected_system_agent_keys", lambda: (set(), None))
    curator = BenchmarkCuratorContext(subject="sub-2", auth_provider="oidc", auth_issuer=CURATOR_ISS,
                                     db_user_id=2, active_groups=())
    config = FlowImportConfig(public_key=Ed25519PrivateKey.generate().public_key(), issuer=ISSUER)

    def run(checked):
        resolver.commit()
        commits.clear()
        return api._import(curator, config, checked)

    return run, sessions, commits


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("incompatible,reason", [
    ("model", "model_unavailable"), ("reasoning", "model_unavailable"), ("schema", "cannot_run"),
])
def test_destination_incompatibility_refuses_before_dependency_commit(
    resolver, committed_import, monkeypatch, existing, incompatible, reason,
):
    db = resolver
    run, sessions, commits = committed_import
    agent = make_agent(db, "Source-only configuration")
    source = make_flow(db, [(agent, head(db, agent))])
    first = run(exported(db, source)) if existing else None
    if first is not None:
        assert (first.outcome, first.version) == ("imported", 1)
        assert len(commits) == 2

    # Export is valid in the source catalog; the resolver lacks this configuration.
    saved = capture_execution_snapshot(db, agent, AgentOutputContract(output_state="none"))
    changes = {
        "model": {"model_id": "source-only-model"},
        "reasoning": {"model_reasoning": "minimal"},
        "schema": {"output_contract": AgentOutputContract(
            output_state="structured_extraction", output_mode="domain",
            output_schema_key="SourceOnlyEnvelope")},
    }
    saved = saved.model_copy(update=changes[incompatible])
    newer = append_execution_revision(db, agent, saved, user_id=1,
                                      expected_revision_id=agent.execution_revision_id)
    agent.model_id = "gpt-6.1-sol"  # Source rows are fixture scaffolding, not resolver copies.
    agent.output_schema_key = None
    definition = deepcopy(source.flow_definition)
    definition["nodes"][1]["data"]["agent_revision_id"] = str(newer.id)
    definition["nodes"][1]["data"]["execution_receipt"] = receipt(agent, newer)
    source.flow_definition = definition
    db.flush()
    destination_model = get_model("gpt-6.1-sol")
    assert destination_model is not None
    with monkeypatch.context() as source_catalog:
        source_model = replace(destination_model, reasoning_options=["minimal", "low", "medium", "high"])
        source_catalog.setattr(execution_revisions, "get_model", lambda _: source_model)
        resolve_schema = schema_discovery.resolve_output_schema
        source_schema = create_model("SourceOnlyEnvelope", value=(str, ...))
        source_catalog.setattr(schema_discovery, "resolve_output_schema", lambda key: (
            source_schema if key == "SourceOnlyEnvelope" else resolve_schema(key)))
        checked = exported(db, source)
    db.commit()
    with sessions() as session:
        before = (count(session, Agent), count(session, AgentExecutionRevision),
                  count(session, BenchmarkFlowImport), count(session, CurationFlow))
        copy = copy_of(session, agent)
        old_head = copy.execution_revision_id if copy else None

    refused = run(checked)

    assert (refused.outcome, refused.reason) == ("refused", reason)
    assert commits == []
    assert (refused.flow_id, refused.version) == ((first.flow_id, 1) if first is not None else (None, None))
    with sessions() as session:
        assert (count(session, Agent), count(session, AgentExecutionRevision),
                count(session, BenchmarkFlowImport), count(session, CurationFlow)) == before
        copy = copy_of(session, agent)
        if existing:
            assert first is not None
            assert copy.is_active and copy.model_id == resolve_model_id("gpt-6.1-sol")
            assert copy.execution_revision_id == old_head
            flow = session.get(CurationFlow, first.flow_id)
            assert flow_execution_revision_findings(session, flow.flow_definition, user_id=2,
                                                    active_group_ids=[]) == []
        else:
            assert copy is None
    report = runtime_validation.validate_and_cache_agent_runtime_contracts(strict_mode=False)
    assert report["errors"] == []


@pytest.mark.parametrize("active", [False, True])
def test_compatible_bundle_cannot_promote_an_incompatible_existing_head(
    resolver, committed_import, active,
):
    db = resolver
    run, sessions, commits = committed_import
    agent = make_agent(db, "Finder")
    source = make_flow(db, [(agent, head(db, agent))])
    first = run(exported(db, source))
    assert first.outcome == "imported" and len(commits) == 2

    # The local copy has newer history than the imported pin. Import selects that
    # history as its active head, even though the incoming snapshot is compatible.
    copy = copy_of(db, agent)
    snapshot = AgentExecutionSnapshot.model_validate(head(db, copy).snapshot)
    newer = append_execution_revision(
        db, copy, snapshot.model_copy(update={"model_id": "source-only-model"}),
        user_id=2, expected_revision_id=copy.execution_revision_id)
    copy.model_id = "gpt-6.1-sol"
    copy.is_active = active
    copy.description = "Keep local metadata on refusal"
    new_head = newer.id
    source.description = "New source version with the original compatible pin"
    checked = exported(db, source)
    db.commit()
    assert runtime_validation.validate_and_cache_agent_runtime_contracts(strict_mode=False)["errors"] == []

    refused = run(checked)

    assert (refused.outcome, refused.reason, refused.flow_id, refused.version) == (
        "refused", "model_unavailable", first.flow_id, 1)
    assert commits == []
    with sessions() as session:
        copy = copy_of(session, agent)
        assert copy.is_active == active and copy.model_id == "gpt-6.1-sol"
        assert copy.execution_revision_id == new_head
        assert copy.description == "Keep local metadata on refusal"
        assert count(session, BenchmarkFlowImport) == 1
    assert runtime_validation.validate_and_cache_agent_runtime_contracts(strict_mode=False)["errors"] == []


def test_a_first_import_makes_private_copies_and_records_version_1(resolver):
    db = resolver
    agent = make_agent(db, "Finder")
    source = make_flow(db, [(agent, head(db, agent))])
    result = run_import(db, context(), exported(db, source))
    flow_id = derived_id("flow", source.id, export_issuer=ISSUER, importer_sub="sub-2")
    assert (result.outcome, result.version, result.flow_id) == ("imported", 1, flow_id)
    copy = db.get(CurationFlow, flow_id)
    assert (copy.user_id, copy.visibility, copy.name) == (2, "private", "Flow")
    agent_copy = copy_of(db, agent)
    assert (agent_copy.user_id, agent_copy.visibility, agent_copy.name) == (2, "private", "Finder")
    step = copy.flow_definition["nodes"][1]["data"]
    assert step["agent_id"] == agent_copy.agent_key
    assert step["agent_revision_id"] == str(agent_copy.execution_revision_id)
    revision = db.get(AgentExecutionRevision, agent_copy.execution_revision_id)
    assert revision.creator_id == 2 and revision.revision == head(db, agent).revision
    assert flow_execution_revision_findings(db, copy.flow_definition, user_id=2,
                                            active_group_ids=[]) == []
    [record] = db.scalars(sa.select(BenchmarkFlowImport)).all()
    assert (record.user_id, record.version, record.source_flow_id) == (2, 1, source.id)
    assert record.flow_revision == flow_summary(copy).revision
    assert record.pins == [{"node_id": "node_0", "source_agent_revision_id": str(head(db, agent).id),
                            "agent_revision_id": str(revision.id)}]


def test_reimporting_the_same_version_changes_nothing(resolver):
    db = resolver
    agent = make_agent(db, "Finder")
    source = make_flow(db, [(agent, head(db, agent))])
    first = run_import(db, context(), exported(db, source))
    digest = flow_summary(db.get(CurationFlow, first.flow_id)).revision
    before = (count(db, Agent), count(db, AgentExecutionRevision), count(db, BenchmarkFlowImport))
    again = run_import(db, context(), exported(db, source))
    assert (again.outcome, again.version, again.flow_id) == ("unchanged", 1, first.flow_id)
    assert (count(db, Agent), count(db, AgentExecutionRevision), count(db, BenchmarkFlowImport)) == before
    assert flow_summary(db.get(CurationFlow, first.flow_id)).revision == digest


def test_a_concurrent_repeat_of_the_same_version_says_nothing_changed(resolver):
    # Two tabs: both pass the early check, the second waits on the lock, then finds version 1.
    db = resolver
    agent = make_agent(db, "Finder")
    source = make_flow(db, [(agent, head(db, agent))])
    checked, ctx = exported(db, source), context()
    first = run_import(db, ctx, checked)
    import_dependencies(db, ctx, checked)
    again = import_flow(db, ctx, checked)
    assert (again.outcome, again.version, again.flow_id) == ("unchanged", 1, first.flow_id)
    assert count(db, BenchmarkFlowImport) == 1


def test_an_update_changes_the_same_flow_and_keeps_old_revisions(resolver, committed_import):
    db = resolver
    run, _, commits = committed_import
    agent = make_agent(db, "Finder")
    source = make_flow(db, [(agent, head(db, agent))])
    first = run(exported(db, source))
    assert len(commits) == 2
    old_receipt = deepcopy(db.get(CurationFlow, first.flow_id).flow_definition["nodes"][1]["data"]
                           ["execution_receipt"])
    service.update_custom_agent(db, agent, expected_revision_id=agent.execution_revision_id,
                                custom_prompt="Better instructions")
    newer = head(db, agent)
    definition = deepcopy(source.flow_definition)
    definition["nodes"][1]["data"]["agent_revision_id"] = str(newer.id)
    definition["nodes"][1]["data"]["execution_receipt"] = receipt(agent, newer)
    source.flow_definition = definition
    flag_modified(source, "flow_definition")
    db.flush()
    second = run(exported(db, source))
    assert len(commits) == 2
    assert (second.outcome, second.version, second.flow_id) == ("updated", 2, first.flow_id)
    assert copy_of(db, agent).execution_revision_id == derived_id(
        "agent_revision", newer.id, export_issuer=ISSUER, importer_sub="sub-2")
    assert db.get(AgentExecutionRevision, UUID(old_receipt["agent_revision_id"])) is not None
    # A run frozen before the update still resolves its old receipt.
    authorize_execution_receipt(db, old_receipt, 2, active_group_ids=[])
    versions = db.scalars(sa.select(BenchmarkFlowImport.version)
                          .order_by(BenchmarkFlowImport.version)).all()
    assert versions == [1, 2]


def test_each_importer_gets_a_separate_copy_and_names_never_collide(resolver):
    db = resolver
    agent = make_agent(db, "Finder")
    source = make_flow(db, [(agent, head(db, agent))])
    checked = exported(db, source)
    teammate = run_import(db, context(user_id=2), checked)
    owner = run_import(db, context(user_id=1), checked)
    assert teammate.flow_id != owner.flow_id
    assert db.get(CurationFlow, owner.flow_id).name == "Flow (Copy)"
    assert copy_of(db, agent, user_id=1).name == "Finder (Copy)"
    assert db.get(CurationFlow, teammate.flow_id).name == "Flow"


def test_existing_names_of_the_importer_get_copy_names(resolver):
    db = resolver
    mine = make_agent(db, "Finder", user_id=2)
    make_flow(db, [(mine, head(db, mine))], user_id=2, name="Flow")
    agent = make_agent(db, "Finder")
    source = make_flow(db, [(agent, head(db, agent))])
    result = run_import(db, context(), exported(db, source))
    assert db.get(CurationFlow, result.flow_id).name == "Flow (Copy)"
    assert copy_of(db, agent).name == "Finder (Copy)"


def test_a_refused_save_changes_no_flow_and_a_retry_reuses_the_copies(resolver, monkeypatch):
    db = resolver
    agent = make_agent(db, "Finder")
    source = make_flow(db, [(agent, head(db, agent))])
    checked, ctx = exported(db, source), context()
    import_dependencies(db, ctx, checked)
    agents, revisions = count(db, Agent), count(db, AgentExecutionRevision)
    original = importer.save_flow_definition

    def refuse(*args, **kwargs):
        raise HTTPException(422, {"findings": [{"code": "unavailable_model", "severity": "error"}]})

    monkeypatch.setattr(importer, "save_flow_definition", refuse)
    savepoint = db.begin_nested()
    with pytest.raises(ImportRefused) as refused:
        import_flow(db, ctx, checked)
    savepoint.rollback()
    assert refused.value.reason == "model_unavailable"
    flow_id = derived_id("flow", source.id, export_issuer=ISSUER, importer_sub="sub-2")
    assert db.get(CurationFlow, flow_id) is None and count(db, BenchmarkFlowImport) == 0
    monkeypatch.setattr(importer, "save_flow_definition", original)
    assert run_import(db, ctx, checked).outcome == "imported"
    assert (count(db, Agent), count(db, AgentExecutionRevision)) == (agents, revisions)


def test_layouts_move_with_the_exported_receipts(resolver, monkeypatch):
    db = resolver
    agent = make_agent(db, "Finder")
    checked = exported(db, make_flow(db, [(agent, head(db, agent))], name="First"))
    seen = {}

    def spy(definition, catalogs, old_receipts):
        seen.update(old_receipts)
        return []

    monkeypatch.setattr(importer, "move_layouts", spy)
    run_import(db, context(), checked)
    assert seen == checked.receipts

    def stale(definition, catalogs, old_receipts):
        raise ValueError("stale layout")

    monkeypatch.setattr(importer, "move_layouts", stale)
    other = exported(db, make_flow(db, [(agent, head(db, agent))], name="Second"))
    with pytest.raises(ImportRefused) as refused:
        run_import(db, context(), other)
    assert refused.value.reason == "fields_need_choosing"


def test_a_group_restricted_step_is_refused_outside_the_group(resolver):
    db = resolver
    agent = make_agent(db, "Group finder")
    agent.allowed_group_ids = ["FB"]
    snapshot = capture_execution_snapshot(db, agent, AgentOutputContract(output_state="none"))
    row = append_execution_revision(db, agent, snapshot, user_id=1,
                                    expected_revision_id=agent.execution_revision_id)
    checked = exported(db, make_flow(db, [(agent, row)]), groups=("FB",))
    with pytest.raises(ImportRefused) as refused:
        run_import(db, context(groups=()), checked)
    assert refused.value.reason == "step_unavailable"


def test_a_pinned_output_structure_gets_a_private_copy(resolver, builder_policies):  # noqa: F811
    db = resolver
    agent = profile_bound(db, "Structured finder")
    source = make_flow(db, [(agent, head(db, agent))])
    checked = exported(db, source)
    ref = checked.snapshots[head(db, agent).id].output_contract.generic_profile_ref
    run_import(db, context(), checked)
    profile_id = derived_id("profile", ref.profile_id, export_issuer=ISSUER, importer_sub="sub-2")
    revision_id = derived_id("profile_revision", ref.profile_revision_id, export_issuer=ISSUER,
                             importer_sub="sub-2")
    profile = db.get(GenericExtractionProfile, profile_id)
    assert (profile.owner_id, profile.visibility, profile.head_revision) == (2, "private", ref.revision)
    copied = db.get(GenericExtractionProfileRevision, revision_id)
    assert (copied.creator_id, copied.fingerprint) == (2, ref.fingerprint)
    pinned = AgentExecutionSnapshot.model_validate(
        head(db, copy_of(db, agent)).snapshot).output_contract.generic_profile_ref
    assert (pinned.profile_id, pinned.profile_revision_id) == (profile_id, revision_id)
    [record] = db.scalars(sa.select(BenchmarkFlowImport)).all()
    assert record.pins[0]["profile_revision_id"] == str(revision_id)
    assert run_import(db, context(), exported(db, source)).outcome == "unchanged"


def _with_selected_fields_output(db, source, source_node="node_0"):
    """Add a JSON file output step whose layout copies a field current for ``source_node``."""
    definition = deepcopy(source.flow_definition)
    plan = {"format": "json", "row_source": "object", "row_strategy": "wide_union",
            "selection_mode": "selected_fields", "missing_value": None,
            "selected_sources": [{"node_id": source_node, "schema_fingerprint": "sha256:unset"}],
            "columns": [{"key": "Name in article", "field_ref": "object.attribute.paper_name",
                         "source_node_id": source_node}]}
    definition["nodes"].append({
        "id": "output", "type": "output", "position": {"x": 300, "y": 0},
        "data": {"agent_id": "json_formatter", "agent_display_name": "JSON File Formatter",
                 "output_key": "export", "projection_plan": plan}})
    definition["edges"].append({"id": "e_out", "source": source_node, "target": "output",
                                "role": "output_attachment"})
    # Choosing the fields records the source's current catalog fingerprint.
    resolved = resolve_flow_execution_revisions(
        db, FlowDefinition.model_validate(definition), user_id=source.user_id, active_group_ids=[])
    catalog = resolved.projection_catalogs[source_node]
    plan["selected_sources"][0]["schema_fingerprint"] = catalog["schema_fingerprint"]
    source.flow_definition = definition
    flag_modified(source, "flow_definition")
    db.flush()
    assert flow_execution_revision_findings(db, source.flow_definition, user_id=source.user_id,
                                            active_group_ids=[]) == []
    return catalog


def test_a_selected_fields_layout_follows_the_copied_step(resolver, builder_policies):  # noqa: F811
    db = resolver
    agent = make_agent(db, "Structured finder")
    service.update_custom_agent(
        db, agent, expected_revision_id=agent.execution_revision_id,
        new_generic_profile=GenericProfileContract.model_validate({
            "name": "Things", "semantic_class": "thing", "fields": [{
                "key": "paper_name", "required": True, "nullable": True,
                "source_labels": ["Name in article"], "value_schema": {"kind": "string"}}]}))
    source = make_flow(db, [(agent, head(db, agent))])
    before = _with_selected_fields_output(db, source)

    result = run_import(db, context(), exported(db, source))

    assert result.outcome == "imported"
    copy = db.get(CurationFlow, result.flow_id)
    resolved = resolve_flow_execution_revisions(
        db, FlowDefinition.model_validate(copy.flow_definition), user_id=2, active_group_ids=[])
    current = resolved.projection_catalogs["node_0"]["schema_fingerprint"]
    output = next(node for node in copy.flow_definition["nodes"] if node["id"] == "output")
    [selected] = output["data"]["projection_plan"]["selected_sources"]
    assert selected["schema_fingerprint"] == current != before["schema_fingerprint"]
    assert flow_execution_revision_findings(db, copy.flow_definition, user_id=2,
                                            active_group_ids=[]) == []


def _validator_revision(db, validator, *, groups=(), tools=(), temperature=0.0):
    from src.lib.config.agent_loader import canonical_system_agent_key, get_agent_definition_for_package

    template = get_agent_definition_for_package("agr.alliance", "allele_validation")
    assert template is not None
    original = AgentExecutionSnapshot.model_validate(head(db, validator).snapshot)
    saved = original.model_copy(update={
        "template_source": canonical_system_agent_key(template), "allowed_group_ids": list(groups),
        "tool_ids": list(tools), "model_temperature": temperature,
        "output_contract": AgentOutputContract(output_state="structured_extraction",
            output_mode="domain", output_schema_key=template.output_schema),
    })
    return append_execution_revision(db, validator, saved, user_id=1,
                                     expected_revision_id=validator.execution_revision_id)


def _mapped_contract(db, validator=None, *, groups=(), binding_id="allele_mention_reference_validation"):
    from src.lib.agent_studio.profile_mapping_service import capability_catalog

    if validator is not None:
        binding_id += f"--custom--{validator.execution_revision_id}"
    capability = next(cap for cap in capability_catalog(db=db, user_id=1, active_group_ids=groups)
                      if cap.ref.binding_id == binding_id)
    return GenericProfileContract.model_validate({
        "name": "Records", "semantic_class": "record",
        "fields": [{"key": key, "nullable": True, "value_schema": {"kind": "string"}}
                   for key in ("mention", "identifier")],
        "validator_mappings": [{"mapping_id": "validator_1", "capability_ref": capability.ref.model_dump(),
            "capability_fingerprint": capability.fingerprint(), "inputs": {"mention": {"field_path": "attributes.mention"}},
            "outputs": {"curie": "attributes.identifier"},
            "policy": {"unresolved": "requires_curator_review", "blocks_readiness": True}}],
    })


@pytest.fixture
def signed_import(resolver, committed_import, monkeypatch):
    from datetime import datetime, timezone
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.lib.flow_transfer.config import FlowExportConfig
    from src.lib.flow_transfer.signing import sign_bundle

    _, _, commits = committed_import
    key = Ed25519PrivateKey.generate()
    export_config = FlowExportConfig(signer=key, issuer=ISSUER, bearer_client_ids=("test",))
    monkeypatch.setattr(api, "_config", lambda: FlowImportConfig(public_key=key.public_key(), issuer=ISSUER))
    monkeypatch.setenv("BENCHMARK_API_ENABLED", "true")
    # The same authenticated subject has different database IDs in the two deployments.
    curator = BenchmarkCuratorContext(subject="sub-1", auth_provider="oidc", auth_issuer=CURATOR_ISS,
                                      db_user_id=2, active_groups=())
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[api.require_benchmark_curator] = lambda: curator
    with TestClient(app) as client:
        def post(bundle):
            resolver.commit()
            commits.clear()
            signature = sign_bundle(bundle, config=export_config, now=datetime.now(timezone.utc))
            return client.post("/api/v1/benchmarks/flow-imports", json={"bundle": bundle, "signature": signature})

        yield post, commits


def _mapped_finder(db, name, contract, groups=()):
    finder = make_agent(db, name)
    service.update_custom_agent(db, finder, expected_revision_id=finder.execution_revision_id,
                                new_generic_profile=contract, active_group_ids=list(groups))
    return finder


@pytest.mark.usefixtures("builder_policies")
def test_custom_validator_closure_import_and_history(resolver, signed_import, monkeypatch):
    from types import SimpleNamespace
    from src.lib.agent_studio.custom_profile_validators import build_custom_validator_agent
    from src.lib.benchmarks.source_revisions import benchmark_source_revisions
    from src.lib.openai_agents import langfuse_client
    from src.lib.openai_agents.benchmark_routing import benchmark_route_plan
    from src.lib.agent_studio.profile_conformance import ResolvedGenericProfile
    from src.lib.domain_packs.profile_validation import compile_profile_validation
    from src.lib.flows.validation_attachments import domain_pack_validation_registries
    from src.schemas.agent_execution_revision import AgentExecutionReceipt, GenericProfileRevisionDraft

    db = resolver
    post, commits = signed_import

    def run(checked):
        response = post(checked.bundle.model_dump(mode="json"))
        assert response.status_code == 200
        return api.FlowImportOutcome.model_validate(response.json())

    validator = make_agent(db, "Custom validator")
    older = _validator_revision(db, validator)
    contract = _mapped_contract(db, validator)
    finder = _mapped_finder(db, "Finder", contract)
    source = make_flow(db, [(finder, head(db, finder))])
    importer.save_flow_definition(db, source, FlowDefinition.model_validate(source.flow_definition), active_group_ids=[])
    [selection] = source.flow_definition["nodes"][1]["data"]["validation_attachments"]
    assert selection["enabled"]
    newer = _validator_revision(db, validator, temperature=0.25)
    checked = exported(db, source)
    assert set(checked.snapshots) == {finder.execution_revision_id, older.id}
    first = run(checked)
    assert (first.outcome, first.version) == ("imported", 1)
    assert first.runnable, first.run_problem
    curator = BenchmarkCuratorContext(subject="sub-1", auth_provider="oidc", auth_issuer=CURATOR_ISS,
                                      db_user_id=2, active_groups=())
    contracts = api.saved_flow_contracts(db, curator, first.flow_id)
    [frozen_stage] = [stage for stage in contracts.stages if stage.role == "validation"]
    assert run(checked).outcome == "unchanged" and not commits

    def copied_receipt():
        db.expire_all()
        flow = db.get(CurationFlow, first.flow_id)
        return AgentExecutionReceipt.model_validate(flow.flow_definition["nodes"][1]["data"]["execution_receipt"])

    def verify_compilation(execution, source_revision):
        pin = execution.output_contract.generic_profile_ref
        row = db.get(GenericExtractionProfileRevision, pin.profile_revision_id)
        profile = ResolvedGenericProfile(pin, GenericProfileContract.model_validate(row.contract))
        compiled = compile_profile_validation(execution, profile,
            domain_pack_validation_registries()["generic"].domain_pack, user_id=2, db=db)
        assert not compiled.unavailable
        [cap] = compiled.capabilities
        [mapping] = profile.contract.validator_mappings
        assert mapping.policy.blocks_readiness
        assert mapping.capability_fingerprint == cap.fingerprint()
        assert mapping.capability_fingerprint != contract.validator_mappings[0].capability_fingerprint
        assert pin.fingerprint == row.fingerprint == profile.contract.fingerprint()
        copied_id = derived_id("agent_revision", source_revision.id, export_issuer=ISSUER, importer_sub="sub-1")
        assert mapping.capability_ref.binding_id.endswith(f"--custom--{copied_id}")
        [binding] = compiled.registry.bindings
        assert binding.raw["custom_validator"]["revision_id"] == str(copied_id)
        assert binding.raw["custom_validator"]["fingerprint"] == db.get(AgentExecutionRevision, copied_id).fingerprint
        return binding.raw["custom_validator"]

    frozen = copied_receipt()
    verify_compilation(frozen, older)
    base = checked.snapshots[finder.execution_revision_id].output_contract.generic_profile_ref
    service.update_custom_agent(db, finder, expected_revision_id=finder.execution_revision_id,
        revise_generic_profile=GenericProfileRevisionDraft(base=base, contract=_mapped_contract(db, validator)))
    definition = deepcopy(source.flow_definition)
    definition["nodes"][1]["data"].update(agent_revision_id=str(finder.execution_revision_id),
                                           execution_receipt=receipt(finder, head(db, finder)),
                                           validation_attachments=[], validation_groups=[])
    source.flow_definition = definition
    db.flush()
    updated = run(exported(db, source))
    assert (updated.outcome, updated.version, updated.flow_id) == ("updated", 2, first.flow_id)
    assert updated.runnable
    verify_compilation(copied_receipt(), newer)
    old_pin = verify_compilation(frozen, older)
    # Build the validator a job frozen at version 1 would dispatch, after updating the copy.
    monkeypatch.setenv("OPENAI_API_KEY", "test-only-not-a-credential")
    monkeypatch.setattr(langfuse_client, "log_agent_config", lambda **kwargs: None)
    slot = frozen_stage.route_slot
    assert slot is not None and frozen_stage.execution_receipt is not None and frozen_stage.default_route is not None
    with benchmark_source_revisions({slot: frozen_stage.execution_receipt}), benchmark_route_plan(
        {slot: frozen_stage.default_route},
    ):
        built = build_custom_validator_agent(old_pin, SimpleNamespace(
            user_id="2", document_id=None, authenticated_groups=[]), benchmark_slot=slot)
    assert built.execution_receipt == frozen_stage.execution_receipt.model_dump(mode="json")


def _declare_packaged_binding(monkeypatch, binding_id):
    from src.lib.flows import validation_attachments

    registries = validation_attachments.domain_pack_validation_registries()
    registry, binding = next(
        (registry, binding) for registry in registries.values() for binding in registry.bindings
        if binding.binding_id == "allele_mention_reference_validation"
    )
    declared = replace(binding, binding_id=binding_id, raw={**binding.raw, "binding_id": binding_id})
    registries[registry.domain_pack.pack_id] = replace(registry, bindings=(*registry.bindings, declared))
    monkeypatch.setattr(validation_attachments, "_domain_pack_validation_registries", lambda: registries)


@pytest.mark.usefixtures("builder_policies")
@pytest.mark.parametrize("binding_id", [
    "allele_mention_reference_validation", "lookup--custom--review",
    "lookup--custom--00000000-0000-4000-8000-000000000001",
])
def test_packaged_validator_import_preserves_capability_identity(resolver, committed_import, monkeypatch, binding_id):
    from src.lib.config.agent_loader import canonical_system_agent_key, get_agent_definition_for_package

    db = resolver
    if binding_id != "allele_mention_reference_validation":
        _declare_packaged_binding(monkeypatch, binding_id)
    template = get_agent_definition_for_package("agr.alliance", "allele_validation")
    assert template is not None
    db.add(Agent(agent_key=canonical_system_agent_key(template), visibility="system", name=template.name,
                 instructions="Packaged validator", model_id="gpt-6.1-sol", output_schema_key=template.output_schema))
    db.flush()
    contract = _mapped_contract(db, binding_id=binding_id)
    finder = _mapped_finder(db, "Finder", contract)
    source = make_flow(db, [(finder, head(db, finder))])
    checked = exported(db, source)
    assert not checked.validators and len(checked.bundle.agents) == 1
    run, _, _ = committed_import
    result = run(checked)
    assert result.outcome == "imported" and result.runnable
    [record] = db.scalars(sa.select(BenchmarkFlowImport)).all()
    copied = db.get(GenericExtractionProfileRevision, UUID(record.pins[0]["profile_revision_id"]))
    assert copied.contract == contract.model_dump(mode="json") and copied.fingerprint == contract.fingerprint()


@pytest.mark.usefixtures("builder_policies")
def test_shared_validator_must_be_accessible_to_exporting_curator(resolver):
    db = resolver
    validator = make_agent(db, "Private validator")
    pin = _validator_revision(db, validator)
    contract = _mapped_contract(db, validator)
    finders = [_mapped_finder(db, name, contract) for name in ("First", "Second")]
    flow = make_flow(db, [(agent, head(db, agent)) for agent in finders])
    share(db, flow, *finders)
    denied = evaluate(db, flow, user_id=2)
    assert denied.reason == "step_unavailable" and denied.bundle is None
    share(db, validator)
    checked = exported(db, flow, owner=2)
    assert len(checked.bundle.profiles) == 2
    assert list(checked.validators) == [pin.id]


@pytest.mark.parametrize("failure,repeat,expected", [
    ("missing", False, (400, "invalid_bundle")),
    ("source_fingerprint", False, (200, "cannot_run")),
    ("group_denied", False, (200, "step_unavailable")),
    ("group_denied_with_packaged_collision", False, (200, "step_unavailable")),
    ("tool_denied", False, (200, "step_unavailable")),
    ("tool_denied", True, (200, "step_unavailable")),
    ("direct_tool_denied", False, (200, "step_unavailable")),
    ("direct_tool_denied", True, (200, "step_unavailable")),
    ("validator_role_denied", False, (200, "step_unavailable")),
    ("validator_role_denied", True, (200, "step_unavailable")),
])
def test_custom_validator_import_refusal_leaves_no_dependencies(
    resolver, signed_import, builder_policies, monkeypatch, failure, repeat, expected,  # noqa: F811
):
    from src.lib.packages import tool_roles
    from src.models.sql.profile_validator_capability import (
        ProfileValidatorCapability, ProfileValidatorCapabilityReference,
    )

    db = resolver
    post, commits = signed_import
    groups = ("FB",) if failure in {"group_denied", "group_denied_with_packaged_collision"} else ()
    validator = make_agent(db, "Private validator")
    tools = []
    policy = None
    if failure in {"tool_denied", "validator_role_denied"}:
        from src.models.sql.tool_policy import ToolPolicy
        policy = ToolPolicy(tool_key="agr_curation_query", display_name="Query", category="Test",
                            allow_attach=True, allow_execute=True, curator_visible=True)
        db.add(policy)
        tools.append(policy.tool_key)
    _validator_revision(db, validator, groups=groups, tools=tools)
    finder = _mapped_finder(db, "Finder", _mapped_contract(db, validator, groups=groups), groups)
    flow = make_flow(db, [(finder, head(db, finder))])
    bundle = exported(db, flow, groups=groups).bundle.model_dump(mode="json")
    previous_flow = None
    if repeat:
        imported = post(bundle).json()
        assert imported["outcome"] == "imported"
        previous_flow = imported["flow_id"]
    if failure == "group_denied_with_packaged_collision":
        # Even an available packaged capability at the destination key cannot stand in for a denied pin.
        revision_id = derived_id("agent_revision", validator.execution_revision_id,
                                 export_issuer=ISSUER, importer_sub="sub-1")
        _declare_packaged_binding(monkeypatch, f"allele_mention_reference_validation--custom--{revision_id}")
    elif failure == "direct_tool_denied":
        step_tools = head(db, finder).snapshot["tool_ids"]
        policy = next(policy for policy in builder_policies if policy.tool_key in step_tools)
        policy.allow_execute = False
    elif failure == "validator_role_denied":
        [tool] = tools
        metadata = tool_roles.tool_metadata_by_name()
        restricted = {**metadata, tool: {**metadata[tool], "paper_source": True}}
        monkeypatch.setattr(tool_roles, "tool_metadata_by_name", lambda: restricted)
    elif policy is not None:
        policy.allow_execute = False
        db.flush()
        assert evaluate(db, flow).reason == "step_unavailable"
    elif failure == "missing":
        bundle["agents"] = [agent for agent in bundle["agents"] if agent["source_agent_id"] != str(validator.id)]
    elif failure == "source_fingerprint":
        # A self-consistent signed profile whose pinned capability differs from the installed binding.
        profile = bundle["profiles"][0]["revisions"][0]
        profile["contract"]["validator_mappings"][0]["capability_fingerprint"] = "sha256:" + "0" * 64
        profile["fingerprint"] = GenericProfileContract.model_validate(profile["contract"]).fingerprint()
        step = next(agent for agent in bundle["agents"] if agent["source_agent_id"] == str(finder.id))["revisions"][0]
        output = step["snapshot"]["output_contract"]
        output["generic_profile_ref"]["fingerprint"] = profile["fingerprint"]
        step["fingerprint"] = AgentExecutionSnapshot.model_validate(step["snapshot"]).fingerprint()
        bundle["flow"]["definition"]["nodes"][1]["data"]["execution_receipt"].update(
            fingerprint=step["fingerprint"], output_contract=output)
    models = (Agent, AgentExecutionRevision, GenericExtractionProfile, GenericExtractionProfileRevision,
              ProfileValidatorCapability, ProfileValidatorCapabilityReference, CurationFlow, BenchmarkFlowImport)
    before = [count(db, model) for model in models]
    response = post(bundle)
    assert response.status_code == expected[0]
    if response.status_code == 400:
        assert response.json()["detail"] == {"code": expected[1]}
    else:
        result = response.json()
        assert (result["outcome"], result["reason"], result["flow_id"]) == ("refused", expected[1], previous_flow)
        assert result["version"] == (1 if previous_flow else None)
    assert validator.name not in response.text and str(validator.id) not in response.text
    assert not commits
    assert [count(db, model) for model in models] == before
