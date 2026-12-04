from types import SimpleNamespace

import pytest

import src.lib.agent_studio.capability_catalog as catalog
import src.lib.agent_studio.flow_tools as flow_tools


def _agent(agent_id: str, *, visibility: str, user_id: int | None = None):
    return SimpleNamespace(
        agent_key=agent_id,
        name=agent_id.replace("_", " ").title(),
        description=f"Description for {agent_id}",
        visibility=visibility,
        user_id=user_id,
        category="Extraction",
        supervisor_enabled=False,
        show_in_palette=True,
        tool_ids=[],
        group_tool_policy={},
        output_schema_key=None,
        allowed_group_ids=[],
        model_id="gpt-test",
        model_reasoning="medium",
        version=3,
        updated_at="2026-09-04T00:00:00Z",
        template_source=None,
    )


@pytest.fixture
def sources(monkeypatch):
    from src.lib.config import groups_loader

    # Catalog extensions still load installed package definitions. Keep their
    # configured groups while adding neutral groups for these policy fixtures.
    configured_groups = groups_loader.get_valid_group_ids()
    monkeypatch.setattr(groups_loader, "get_valid_group_ids", lambda: [*configured_groups, "TEAM_A", "TEAM_C"])
    agents = [
        _agent("system_agent", visibility="system"),
        _agent("ca_owned", visibility="private", user_id=7),
        _agent("ca_shared", visibility="shared", user_id=9),
    ]
    monkeypatch.setattr(catalog, "list_agents_visible_to_user", lambda *_: agents)
    monkeypatch.setattr(catalog, "resolve_group_tool_policy", lambda tools, *_: SimpleNamespace(tool_ids=tools))
    monkeypatch.setattr(catalog, "_domain_envelope_detail", lambda _agent: None)
    monkeypatch.setattr(catalog, "list_model_definitions", lambda: [])
    monkeypatch.setattr(catalog, "list_groups", lambda: [])
    monkeypatch.setattr(
        catalog,
        "get_tool_policy_cache",
        lambda: SimpleNamespace(refresh=lambda _db: []),
    )
    monkeypatch.setattr(flow_tools, "list_available_flow_templates", lambda **_: [])
    return agents


def test_catalog_discovers_system_owned_and_shared_agents_with_current_identity(sources):
    records = catalog.build_authorized_capability_catalog(
        db=object(),
        context=catalog.CapabilityCatalogContext(user_id=7),
    )

    by_id = {record.resource_id: record for record in records if record.kind == "agent"}
    assert set(by_id) == {"system_agent", "ca_owned", "ca_shared"}
    assert by_id["system_agent"].authorization_scope == "system"
    assert by_id["ca_owned"].authorization_scope == "owned"
    assert by_id["ca_shared"].authorization_scope == "shared"
    assert by_id["ca_owned"].selectable is True
    assert by_id["ca_owned"].detail["identity_contract"] == {
        "phase": "saved_agent_id",
        "agent_revision_id": None,
        "profile_revision_id": None,
    }


def test_catalog_keeps_none_distinct_and_future_extensions_discoverable(sources):
    class Extension:
        def list_capabilities(self, **_kwargs):
            return [
                catalog.CapabilityRecord(
                    kind="validator_capability",
                    resource_id="future_validator",
                    name="Future validator",
                    description="Registered through the extension boundary",
                    selectable=False,
                    availability="incompatible",
                )
            ]

    result = catalog.search_capabilities(
        db=object(),
        context=catalog.CapabilityCatalogContext(user_id=7),
        extensions=[Extension()],
    )

    indexed = {(item["kind"], item["resource_id"]): item for item in result["results"]}
    assert indexed[("output_contract", "none")]["selectable"] is True
    assert indexed[("validator_capability", "future_validator")]["selectable"] is False
    assert ("output_contract", "unprofiled_generic") not in indexed
    assert indexed[("output_contract", "profile_bound_generic")]["selectable"] is True


def test_schema_null_builder_is_an_explicit_output_capability(sources, monkeypatch):
    from src.schemas.agent_execution_revision import DomainExtractionRef

    ref = DomainExtractionRef(package_id="fixture.package", agent_id="fixture_builder", domain_pack_id="fixture.domain")
    calls = []
    def resolve(agent_key, *, active_group_ids):
        calls.append((agent_key, active_group_ids))
        return ref if agent_key == "system_agent" else None
    monkeypatch.setattr(catalog, "domain_extraction_ref_for_agent", resolve)
    context = catalog.CapabilityCatalogContext(user_id=7, active_group_ids=("TEAM_A",))
    records = catalog.build_authorized_capability_catalog(db=object(), context=context)
    builders = [item for item in records if item.kind == "output_contract" and item.detail.get("contract_kind") == "packaged_builder"]
    assert len(builders) == 1
    builder = builders[0]
    assert builder.resource_id == "builder:fixture.package:fixture_builder"
    assert builder.detail["output_contract"] == {
        "output_state": "structured_extraction", "output_mode": "domain",
        "output_schema_key": None, "domain_extraction_ref": ref.model_dump(),
    }
    assert builder.selectable
    assert calls == [("system_agent", ["TEAM_A"])]  # custom agents cannot advertise installed capabilities


def test_unauthorized_builder_is_not_projected_as_an_output_choice(sources, monkeypatch):
    monkeypatch.setattr(catalog, "domain_extraction_ref_for_agent", lambda *_args, **_kwargs: None)
    records = catalog.build_authorized_capability_catalog(db=object(), context=catalog.CapabilityCatalogContext(user_id=7))
    assert not any(item.detail.get("contract_kind") == "packaged_builder" for item in records)


def test_hidden_system_agent_records_show_in_palette_false_and_omits_builder_format(sources, monkeypatch):
    from src.schemas.agent_execution_revision import DomainExtractionRef

    sources[0].show_in_palette = False
    ref = DomainExtractionRef(package_id="fixture.package", agent_id="fixture_builder", domain_pack_id="fixture.domain")
    monkeypatch.setattr(catalog, "domain_extraction_ref_for_agent", lambda *_args, **_kwargs: ref)

    records = catalog.build_authorized_capability_catalog(db=object(), context=catalog.CapabilityCatalogContext(user_id=7))
    system_record = next(item for item in records if item.kind == "agent" and item.resource_id == "system_agent")
    assert system_record.detail["show_in_palette"] is False
    assert system_record.detail["domain_extraction_ref"] is None
    assert not any(item.detail.get("contract_kind") == "packaged_builder" for item in records)


def test_small_capability_detail_is_complete_in_one_authorized_call(sources):
    context = catalog.CapabilityCatalogContext(user_id=7)
    search = catalog.search_capabilities(db=object(), context=context, kinds=["agent"])
    item = search["results"][0]
    detail = catalog.get_capability_detail(
        db=object(), context=context, kind=item["kind"], resource_id=item["resource_id"],
        catalog_fingerprint=search["catalog_fingerprint"],
    )
    assert detail["view"] == "complete"
    assert detail["detail"]
    assert detail["next_call"] is None
    assert detail["authorization"] == "reauthorized"


def test_detail_reauthorizes_fingerprint_and_uses_hash_addressed_chunks(sources):
    context = catalog.CapabilityCatalogContext(user_id=7)
    search = catalog.search_capabilities(
        db=object(), context=context, kinds=["agent"], limit=1
    )
    item = search["results"][0]
    continuation = search["next_call"]["arguments"]
    assert continuation["catalog_fingerprint"] == search["catalog_fingerprint"]
    summary = catalog.get_capability_detail(
        db=object(),
        context=context,
        kind=item["kind"],
        resource_id=item["resource_id"],
        catalog_fingerprint=search["catalog_fingerprint"],
    )
    chunk = catalog.get_capability_detail(
        db=object(),
        context=context,
        kind=item["kind"],
        resource_id=item["resource_id"],
        catalog_fingerprint=search["catalog_fingerprint"],
        detail_hash=summary["detail_hash"],
        start=0,
        max_chars=80,
    )
    assert chunk["authorization"] == "reauthorized"
    assert chunk["content"]
    with pytest.raises(catalog.CapabilityCatalogRequestError, match="Search again"):
        catalog.get_capability_detail(
            db=object(),
            context=context,
            kind=item["kind"],
            resource_id=item["resource_id"],
            catalog_fingerprint="sha256:stale",
        )


def test_search_continuation_rejects_changed_authorization_snapshot(sources):
    context = catalog.CapabilityCatalogContext(user_id=7)
    first = catalog.search_capabilities(
        db=object(), context=context, kinds=["agent"], limit=1
    )
    continuation = first["next_call"]["arguments"]
    sources.pop()

    with pytest.raises(catalog.CapabilityCatalogRequestError, match="changed"):
        catalog.search_capabilities(
            db=object(),
            context=context,
            kinds=continuation["kinds"],
            cursor=continuation["cursor"],
            limit=continuation["limit"],
            catalog_fingerprint=continuation["catalog_fingerprint"],
        )


def test_catalog_bound_reports_only_sanitized_counts(sources, monkeypatch):
    monkeypatch.setattr(catalog, "get_agent_studio_capability_catalog_max_records", lambda: 1)
    with pytest.raises(catalog.CapabilityCatalogUnavailable) as raised:
        catalog.build_authorized_capability_catalog(
            db=object(),
            context=catalog.CapabilityCatalogContext(user_id=7),
        )
    context = raised.value.sanitized_context()
    assert context["bound_exceeded"] is True
    assert context["candidate_count"] > context["bound"]
    assert "system_agent" not in str(context)


def test_catalog_projects_live_models_tools_and_registered_output_contracts(
    sources, monkeypatch
):
    sources[1].output_schema_key = "gene_result"
    models = [
        SimpleNamespace(
            model_id="gpt-visible",
            name="Visible model",
            description="Available to curators",
            curator_visible=True,
            supports_reasoning=True,
            supports_temperature=False,
            reasoning_options=["low", "high"],
            provider="openai",
            guidance="Use for extraction",
            default=True,
            default_reasoning="high",
            reasoning_descriptions={"high": "More analysis"},
            recommended_for=["extraction"],
            avoid_for=[],
        ),
        SimpleNamespace(model_id="hidden", curator_visible=False),
    ]
    policies = [
        SimpleNamespace(
            tool_key="search_document",
            display_name="Search document",
            description="Find evidence",
            category="Documents",
            curator_visible=True,
            allow_attach=True,
            allow_execute=True,
            config={"allowed_group_ids": ["TEAM_C"]},
        ),
        SimpleNamespace(
            tool_key="blocked_tool",
            display_name="Blocked",
            description="Not executable",
            category="Other",
            curator_visible=True,
            allow_attach=False,
            allow_execute=False,
            config={},
        ),
    ]
    monkeypatch.setattr(catalog, "list_model_definitions", lambda: models)
    monkeypatch.setattr(
        catalog,
        "get_tool_policy_cache",
        lambda: SimpleNamespace(refresh=lambda _db: policies),
    )
    monkeypatch.setattr(catalog, "has_tool_binding", lambda tool_id: tool_id == "search_document")
    monkeypatch.setattr(catalog, "tool_requires_document", lambda tool_id: tool_id == "search_document")

    class GeneResult:
        """Structured gene result."""

        @classmethod
        def model_json_schema(cls):
            return {"type": "object", "properties": {"gene_id": {"type": "string"}}}

    monkeypatch.setattr(
        catalog,
        "resolve_output_schema",
        lambda key: GeneResult if key == "gene_result" else None,
    )
    records = catalog.build_authorized_capability_catalog(
        db=object(),
        context=catalog.CapabilityCatalogContext(
            user_id=7, active_group_ids=("TEAM_C",)
        ),
    )
    indexed = {(record.kind, record.resource_id): record for record in records}
    assert ("model", "gpt-visible") in indexed
    assert ("model", "hidden") not in indexed
    document_tool = indexed[("tool", "search_document")]
    assert document_tool.compatibility["requires_document"] is True
    assert document_tool.selectable is True
    assert indexed[("tool", "blocked_tool")].availability == "unavailable"
    assert indexed[("output_contract", "gene_result")].detail["json_schema"][
        "type"
    ] == "object"


def test_custom_output_remains_discoverable_but_not_flow_selectable(sources):
    sources[1].category = "Output"
    records = catalog.build_authorized_capability_catalog(
        db=object(),
        context=catalog.CapabilityCatalogContext(user_id=7),
    )
    custom = next(record for record in records if record.resource_id == "ca_owned")
    assert custom.selectable is True
    assert custom.compatibility["flow_selectable"] is False


def test_search_reauthorizes_tools_despite_warm_library_cache(sources, monkeypatch):
    import time
    from src.lib.agent_studio.tool_policy_service import ToolPolicyCacheService

    cache = ToolPolicyCacheService()
    cache._entries = [SimpleNamespace(
        tool_key="revoked_tool", display_name="Revoked tool", description="Hidden now",
        category="Other", curator_visible=True, allow_attach=True, allow_execute=True,
        config={},
    )]
    cache._loaded_at_monotonic = time.monotonic()
    monkeypatch.setattr(cache, "_load", lambda _db: [SimpleNamespace(curator_visible=False)])
    monkeypatch.setattr(catalog, "get_tool_policy_cache", lambda: cache)
    monkeypatch.setattr(catalog, "has_tool_binding", lambda _: True)
    monkeypatch.setattr(catalog, "tool_requires_document", lambda _: False)
    result = catalog.search_capabilities(
        db=object(), context=catalog.CapabilityCatalogContext(user_id=7), kinds=["tool"],
    )
    assert result["results"] == []


def test_search_cannot_return_a_nonadvancing_empty_page(sources, monkeypatch):
    sources[0].description = "x" * 10_000
    result = catalog.search_capabilities(
        db=object(), context=catalog.CapabilityCatalogContext(user_id=7),
        kinds=["agent"], query="system_agent",
    )
    assert result["results"]
    assert result["results"][0]["description"] == "x" * 10_000


@pytest.mark.parametrize("accessible", [True, False])
def test_catalog_reports_authorized_saved_revision_identity(sources, monkeypatch, accessible):
    from uuid import uuid4

    agent = sources[1]
    agent.id = uuid4()
    agent.execution_revision_id = uuid4()
    profile_revision_id = uuid4()
    calls = []

    def resolve(db, agent_id, revision_id, user_id, *, active_group_ids):
        calls.append((agent_id, revision_id, user_id, active_group_ids))
        if not accessible:
            raise catalog.ExecutionRevisionNotFoundError("Unavailable")
        return SimpleNamespace(id=revision_id), SimpleNamespace(
            template_source=None,
            default_export_execution_mode=None,
            output_contract=SimpleNamespace(generic_profile_ref=SimpleNamespace(
                profile_revision_id=profile_revision_id,
            )),
        )

    monkeypatch.setattr(catalog, "get_execution_revision", resolve)
    records = catalog._agent_records(
        object(), catalog.CapabilityCatalogContext(user_id=7, active_group_ids=("TEAM_A",)),
    )
    record = next(item for item in records if item.resource_id == agent.agent_key)
    assert calls == [(agent.id, agent.execution_revision_id, 7, ["TEAM_A"])]
    assert record.selectable is accessible
    if accessible:
        assert record.detail["identity_contract"] == {
            "phase": "saved_agent_revision",
            "agent_revision_id": str(agent.execution_revision_id),
            "profile_revision_id": str(profile_revision_id),
        }
    else:
        assert record.availability == "unavailable"
        assert record.detail["identity_contract"]["agent_revision_id"] is None


def test_flow_catalog_exposes_canonical_projection_schema_for_read_only_discovery(sources):
    from src.lib.flows.output_projection import FlowOutputProjectionPlan

    records = catalog.build_authorized_capability_catalog(
        db=object(),
        context=catalog.CapabilityCatalogContext(user_id=7, active_tab="flows", artifact_kind="flow"),
    )
    plan = next(record for record in records if record.resource_id == "formatter_projection_plan")
    assert plan.kind == "output_contract"
    assert plan.selectable is False
    assert plan.detail["json_schema"] == FlowOutputProjectionPlan.model_json_schema()
    properties = plan.detail["json_schema"]["properties"]
    assert "object" in properties["row_source"]["enum"]
    assert "objects" not in properties["row_source"]["enum"]
    assert "key" in plan.detail["json_schema"]["$defs"]["FlowOutputColumnSpec"]["required"]

    from src.schemas.flows import FlowCurationLayout

    layout = next(record for record in records if record.resource_id == "curation_handoff_layout")
    assert layout.kind == "output_contract"
    assert layout.selectable is False
    assert layout.detail["contract_kind"] == "curation_handoff_layout"
    assert layout.detail["json_schema"] == FlowCurationLayout.model_json_schema()
    assert "exact" in layout.detail["usage"].lower()
