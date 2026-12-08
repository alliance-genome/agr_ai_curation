"""Tests for custom-agent service helpers."""

import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.models.sql.agent import Agent

from src.lib.agent_studio.custom_agent_service import (
    CUSTOM_AGENT_PREFIX,
    create_custom_agent,
    custom_main_prompt_for_parent,
    get_custom_agent_group_prompt,
    make_custom_agent_id,
    normalize_custom_overlay_for_parent,
    normalize_editable_group_prompt_overrides,
    normalize_group_prompt_overrides,
    parse_custom_agent_id,
)


@pytest.fixture(autouse=True)
def isolate_execution_persistence(monkeypatch):
    """These legacy unit fakes test draft policy, not SQL revision persistence.

    Real create/update/head/rollback coverage is in the persistence suite.
    """
    from src.lib.agent_studio import custom_agent_service as service
    from src.schemas.agent_execution_revision import initial_output_contract
    # CRUD fakes have no application prompt-cache startup. Template creation
    # now requires an available inherited base before saving its revision.
    monkeypatch.setattr(service, "build_agent_prompt_layers", lambda *_args, **_kwargs: SimpleNamespace(
        layers=[SimpleNamespace(kind="base_prompt", content="Template main instructions")],
    ))
    monkeypatch.setattr(service, "_record_execution_save", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        service, "_prepare_execution_update",
        lambda _db, agent, *_args: (None, SimpleNamespace(
            output_contract=initial_output_contract(agent.output_schema_key),
            tool_ids=[],  # These fakes cover the saved managed floor, not historical policy backfill.
            system_managed_tool_ids=[tool for tool in (agent.tool_ids or [])
                                     if tool in {"record_evidence", "finalize_allele_extraction"}],
            group_tool_policy=getattr(agent, "group_tool_policy", {}),
        )),
    )


def test_make_and_parse_custom_agent_id_round_trip():
    custom_uuid = uuid.uuid4()
    agent_id = make_custom_agent_id(custom_uuid)
    assert agent_id.startswith(CUSTOM_AGENT_PREFIX)
    assert parse_custom_agent_id(agent_id) == custom_uuid


def test_parse_custom_agent_id_rejects_invalid_values():
    assert parse_custom_agent_id("gene") is None
    assert parse_custom_agent_id("ca_not-a-uuid") is None
    assert parse_custom_agent_id("") is None


def test_normalize_group_prompt_overrides_cleans_keys_and_empty_values():
    normalized = normalize_group_prompt_overrides({
        " wb ": "WormBase custom rules",
        "FB": "",
        "": "ignored",
        "mgi": "Mouse rules",
    })

    assert normalized == {
        "WB": "WormBase custom rules",
        "MGI": "Mouse rules",
    }


def test_normalize_editable_group_prompt_overrides_rejects_locked_prompt_markers():
    with pytest.raises(ValueError, match="Locked core/generated prompt contracts"):
        normalize_editable_group_prompt_overrides({
            "WB": "Edited platform runtime contract prose.",
        })


def test_normalize_custom_overlay_removes_only_protected_parent_layers(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    layers = (
        SimpleNamespace(kind="core_static", content="LOCKED CORE"),
        SimpleNamespace(kind="core_generated", content="GENERATED CONTRACT"),
        SimpleNamespace(kind="base_prompt", content="PARENT BASE"),
    )
    monkeypatch.setattr(
        service,
        "build_agent_prompt_layers",
        lambda *_args, **_kwargs: SimpleNamespace(layers=layers),
    )

    result = normalize_custom_overlay_for_parent(
        "gene",
        "LOCKED CORE\n\nPARENT BASE\n\nGENERATED CONTRACT\n\n    Indented example.",
    )

    assert result.status == "deduplicated"
    assert result.content == "PARENT BASE\n\n    Indented example."
    assert result.removed_layer_kinds == ["core_static", "core_generated"]


def test_normalize_custom_overlay_flags_ambiguous_locked_copy(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    monkeypatch.setattr(
        service,
        "build_agent_prompt_layers",
        lambda *_args, **_kwargs: SimpleNamespace(layers=()),
    )

    result = normalize_custom_overlay_for_parent(
        "gene",
        "Partial Platform Runtime Contract prose with local edits.",
    )

    assert result.status == "needs_review"
    assert result.warning


def test_normalize_custom_overlay_flags_mixed_exact_and_ambiguous_locked_copy(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    layers = (
        SimpleNamespace(kind="core_static", content="LOCKED CORE"),
        SimpleNamespace(kind="generated_contract", content="Generated contract body."),
    )
    monkeypatch.setattr(
        service,
        "build_agent_prompt_layers",
        lambda *_args, **_kwargs: SimpleNamespace(layers=layers),
    )

    result = normalize_custom_overlay_for_parent(
        "gene",
        (
            "LOCKED CORE\n\n"
            "Edited Platform Runtime Contract prose with local curator edits.\n\n"
            "Keep curator guidance."
        ),
    )

    assert result.status == "needs_review"
    assert result.content == (
        "Edited Platform Runtime Contract prose with local curator edits.\n\n"
        "Keep curator guidance."
    )
    assert result.removed_layer_kinds == ["core_static"]
    assert "Custom-agent prompt" in (result.warning or "")


def test_custom_main_prompt_expands_legacy_curator_overlay_with_parent_base(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    layers = (
        SimpleNamespace(kind="core_static", content="LOCKED CORE"),
        SimpleNamespace(kind="base_prompt", content="PARENT BASE"),
    )
    monkeypatch.setattr(
        service,
        "build_agent_prompt_layers",
        lambda *_args, **_kwargs: SimpleNamespace(layers=layers),
    )

    result = custom_main_prompt_for_parent(
        "gene_expression",
        "<curator_overlay>\nKeep this ZFIN-specific behavior.\n</curator_overlay>",
    )

    assert result == (
        "PARENT BASE\n\n"
        "## Custom instructions\n"
        "Keep this ZFIN-specific behavior."
    )


def test_custom_main_prompt_leaves_full_main_prompt_unchanged(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    def fail_build(*_args, **_kwargs):
        raise AssertionError("parent prompt should not be loaded")

    monkeypatch.setattr(service, "build_agent_prompt_layers", fail_build)

    assert custom_main_prompt_for_parent(
        "gene_expression",
        "Full editable base prompt.\n\n## Custom instructions\nKeep this.",
    ) == "Full editable base prompt.\n\n## Custom instructions\nKeep this."


@pytest.mark.parametrize(("editable_text", "expected"), [
    ("PARENT BASE\n\nKeep curator guidance.", "PARENT BASE\n\nKeep curator guidance."),
    ("Keep curator guidance.", "PARENT BASE\n\n## Custom instructions\nKeep curator guidance."),
])
def test_custom_main_prompt_deduplicates_legacy_copied_locked_layers(monkeypatch, editable_text, expected):
    import src.lib.agent_studio.custom_agent_service as service

    layers = (
        SimpleNamespace(kind="core_static", content="Platform Runtime Contract\nDo not edit."),
        SimpleNamespace(kind="base_prompt", content="PARENT BASE"),
    )
    monkeypatch.setattr(
        service,
        "build_agent_prompt_layers",
        lambda *_args, **_kwargs: SimpleNamespace(layers=layers),
    )

    result = custom_main_prompt_for_parent(
        "gene_expression",
        f"Platform Runtime Contract\nDo not edit.\n\n{editable_text}",
    )

    assert result == expected


def test_custom_main_prompt_rejects_ambiguous_locked_prompt_copy(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    monkeypatch.setattr(
        service,
        "build_agent_prompt_layers",
        lambda *_args, **_kwargs: SimpleNamespace(layers=()),
    )

    with pytest.raises(ValueError, match="Custom-agent prompt"):
        custom_main_prompt_for_parent(
            "gene_expression",
            "Partial Platform Runtime Contract prose with curator edits.",
        )


def test_get_custom_agent_group_prompt_prefers_override():
    override_content = get_custom_agent_group_prompt(
        parent_agent_key="gene_validation",
        group_id="WB",
        group_prompt_overrides={"WB": "custom wb rules"},
    )
    assert override_content == "custom wb rules"


def test_get_custom_agent_group_prompt_rejects_locked_override():
    with pytest.raises(ValueError, match="Locked core/generated prompt contracts"):
        get_custom_agent_group_prompt(
            parent_agent_key="gene_validation",
            group_id="WB",
            group_prompt_overrides={"WB": "Platform Runtime Contract\nDo not edit."},
        )


def test_get_custom_agent_group_prompt_falls_back_to_cached_rules(monkeypatch):
    def _get_prompt_optional(agent_name, prompt_type, group_id=None):
        if agent_name == "gene_validation" and prompt_type == "group_rules" and group_id == "WB":
            return type("Prompt", (), {"content": "cached wb rules"})()
        return None

    fake_cache_module = SimpleNamespace(get_prompt_optional=_get_prompt_optional)

    monkeypatch.setitem(__import__("sys").modules, "src.lib.prompts.cache", fake_cache_module)

    content = get_custom_agent_group_prompt(
        parent_agent_key="gene_validation",
        group_id="WB",
        group_prompt_overrides={},
    )
    assert content == "cached wb rules"


@pytest.fixture
def template_save(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    class FakeQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def first(self):
            return None

    class FakeDB:
        def add(self, _obj):
            return None

        def flush(self):
            return None

        def query(self, *_args, **_kwargs):
            return FakeQuery()

    monkeypatch.setattr(
        service,
        "_resolve_system_template_agent",
        lambda _db, _agent_id, **_kwargs: SimpleNamespace(
            agent_key="gene_validation",
            instructions="base system prompt",
            model_id="gpt-6.2-sol",
            model_temperature=0.1,
            model_reasoning="medium",
            tool_ids=["agr_curation_query"],
            output_schema_key=None,
            category="Validation",
            allowed_group_ids=[],
            visibility="system", template_source=None, name="Gene validator",
            description="", icon="", group_rules_enabled=False,
            group_prompt_overrides={},
        ),
    )
    monkeypatch.setattr(
        service,
        "get_model",
        lambda _model_id: SimpleNamespace(model_id=_model_id),
    )

    base = "Stage the retained candidates.  \nKeep each citation.\n\n\nThen finalize."
    monkeypatch.setattr(service, "build_agent_prompt_layers", lambda *_args, **_kwargs: SimpleNamespace(
        layers=[SimpleNamespace(kind="core_static", content="Locked runtime contract"),
                SimpleNamespace(kind="base_prompt", content=base)],
    ))
    from src.lib.agent_studio.execution_snapshot import capture_execution_snapshot
    from src.schemas.agent_execution_revision import AgentOutputContract
    from src.lib.prompts import cache
    monkeypatch.setattr(cache, "get_all_active_prompts", lambda: {})
    monkeypatch.setattr(service, "get_tool_policy_cache", lambda: SimpleNamespace(
        list_all=lambda _db: [SimpleNamespace(tool_key="agr_curation_query", allow_attach=True)],
    ))
    snapshots = []
    monkeypatch.setattr(service, "_record_execution_save", lambda db, head, **_kwargs: snapshots.append(
        capture_execution_snapshot(db, head, AgentOutputContract(output_state="none"))
    ))
    monkeypatch.setattr(service, "get_agent_by_key", lambda *_args, **_kwargs:
                        service._resolve_system_template_agent(None, "gene_validation"))
    return FakeDB(), base, snapshots


@pytest.mark.parametrize("system_clone", [False, True])
def test_create_custom_agent_creates_unified_custom_agent(template_save, monkeypatch, system_clone):
    from src.lib.agent_studio import custom_agent_service as service
    from src.lib.agent_studio.execution_snapshot import saved_runtime_prompt_bundle

    db, base, snapshots = template_save
    custom = (
        service.clone_visible_agent_for_user(db, 7, "gene_validation", name="My Agent")
        if system_clone else service.create_custom_agent(
            db=db, user_id=7, template_source="gene_validation", name="My Agent",
            output_schema_key="   ", output_schema_key_provided=True,
        )
    )

    assert custom.template_source == "gene_validation"
    assert custom.user_id == 7
    assert custom.agent_key.startswith("ca_")
    assert custom.instructions == base
    assert custom.output_schema_key is None
    monkeypatch.setattr(service, "build_agent_prompt_layers", lambda *_args, **_kwargs: pytest.fail("live lookup"))
    assert base in saved_runtime_prompt_bundle(snapshots[0]).render()


@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize("suffix", ["", "\n\nKeep the curator's added rule."], ids=["parent-only", "parent-plus-rule"])
def test_saved_main_prompt_matches_workshop_and_runtime(template_save, operation, suffix):
    from src.lib.agent_studio import custom_agent_service as service
    from src.lib.agent_studio.execution_snapshot import saved_runtime_prompt_bundle

    db, base, snapshots = template_save
    prompt = base + suffix
    custom = service.create_custom_agent(
        db, 7, "My Agent", template_source="gene_validation",
        custom_prompt=prompt if operation == "create" else "Previous draft",
    )
    if operation == "update":
        service.update_custom_agent(db, custom, custom_prompt=prompt)

    assert custom.instructions == prompt
    workshop = service.custom_agent_to_dict(custom)
    assert workshop["custom_prompt"] == prompt
    assert workshop["custom_prompt_overlay_status"] == "clean"
    saved = snapshots[-1]
    assert saved.instructions == prompt
    runtime_layers = saved_runtime_prompt_bundle(saved).layers
    assert [layer.content for layer in runtime_layers if layer.kind == "base_prompt"] == [prompt]


@pytest.mark.parametrize("suffix", ["", "\n\nKeep the added rule."], ids=["parent-only", "parent-plus-rule"])
def test_clone_and_restore_saved_main_prompt(template_save, monkeypatch, suffix):
    from src.lib.agent_studio import custom_agent_service as service, execution_revision_service as revisions
    from src.lib.agent_studio.execution_snapshot import saved_runtime_prompt_bundle

    db, base, snapshots = template_save
    prompt = base + suffix
    source = service.create_custom_agent(db, 7, "Source", template_source="gene_validation", custom_prompt=prompt)
    source.execution_revision_id = uuid.uuid4()
    saved = snapshots[-1]
    monkeypatch.setattr(revisions, "get_execution_revision", lambda *_args, **_kwargs: (None, saved))
    append = Mock()
    monkeypatch.setattr(revisions, "append_execution_revision", append)

    clone = service.clone_saved_custom_agent(db, 7, source, name="Copy")
    assert service.custom_agent_to_dict(clone)["custom_prompt"] == clone.instructions == prompt
    cloned = append.call_args.args[2]
    assert cloned.instructions == prompt
    assert prompt in saved_runtime_prompt_bundle(cloned).render()

    append.reset_mock()
    previous_revision_id = source.execution_revision_id
    source.instructions = "Later edit"
    source.execution_revision_id = uuid.uuid4()
    restore_db = Mock()
    restore_db.execute.return_value.scalar_one_or_none.return_value = source
    revisions.restore_execution_revision(
        restore_db, source.id, previous_revision_id, user_id=7,
        expected_revision_id=source.execution_revision_id, active_group_ids=[],
    )
    assert service.custom_agent_to_dict(source)["custom_prompt"] == source.instructions == prompt
    restored = append.call_args.args[2]
    assert restored.instructions == prompt
    assert prompt in saved_runtime_prompt_bundle(restored).render()


@pytest.mark.parametrize("unavailable", [False, True])
def test_inherit_empty_main_prompt_rejects_missing_template_guidance(monkeypatch, unavailable):
    import src.lib.agent_studio.custom_agent_service as service

    def build(*_args, **_kwargs):
        if unavailable:
            raise RuntimeError("Prompt cache unavailable")
        return SimpleNamespace(layers=[])

    monkeypatch.setattr(service, "build_agent_prompt_layers", build)
    with pytest.raises(ValueError, match="Cannot inherit"):
        service.inherit_empty_main_prompt("gene_extractor", "")
    assert service.inherit_empty_main_prompt(None, "") == ""
    assert service.inherit_empty_main_prompt("gene_extractor", "Explicit replacement") == "Explicit replacement"


@pytest.mark.parametrize("retired_alias", ["gene", "allele", "chemical"])
def test_system_template_resolver_rejects_retired_alias_before_query(retired_alias):
    import src.lib.agent_studio.custom_agent_service as service

    class QueryRejectingDB:
        def query(self, *_args, **_kwargs):
            raise AssertionError("retired aliases must fail before querying stale rows")

    with pytest.raises(ValueError, match="retired agent ID"):
        service._resolve_system_template_agent(QueryRejectingDB(), retired_alias)


def test_create_custom_agent_requires_model_for_scratch_mode():
    import src.lib.agent_studio.custom_agent_service as service

    class FakeQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def first(self):
            return None

    class FakeDB:
        def add(self, _obj):
            return None

        def flush(self):
            return None

        def query(self, *_args, **_kwargs):
            return FakeQuery()

    with pytest.raises(ValueError, match="model_id is required when template_source is not provided"):
        service.create_custom_agent(
            db=FakeDB(),
            user_id=7,
            name="Scratch Agent",
            template_source=None,
            model_id=None,
        )


def test_create_custom_agent_rejects_locked_group_prompt_override():
    import src.lib.agent_studio.custom_agent_service as service

    class FakeQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def first(self):
            return None

    class FakeDB:
        def query(self, *_args, **_kwargs):
            return FakeQuery()

    with pytest.raises(ValueError, match="Locked core/generated prompt contracts"):
        service.create_custom_agent(
            db=FakeDB(),
            user_id=7,
            name="Locked Group Override",
            template_source=None,
            model_id="gpt-5.5",
            group_prompt_overrides={
                "WB": "Generated runtime contract\nCurator tried to copy this.",
            },
        )


def test_plain_structured_output_language_is_allowed_in_editable_prompts():
    import src.lib.agent_studio.custom_agent_service as service

    prompt = (
        "Use structured output when it helps the curator compare candidate "
        "rows, but keep the explanation concise."
    )

    service.reject_locked_prompt_markers(prompt, target="Custom agent main prompt")
    normalization = service.normalize_custom_overlay_for_parent(None, prompt)

    assert normalization.status == "clean"
    assert normalization.content == prompt


def test_create_custom_agent_rejects_non_attachable_tool_ids(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    class FakeQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def first(self):
            return None

    class FakeDB:
        def add(self, _obj):
            return None

        def flush(self):
            return None

        def query(self, *_args, **_kwargs):
            return FakeQuery()

    monkeypatch.setattr(
        service,
        "get_tool_policy_cache",
        lambda: SimpleNamespace(
            list_all=lambda _db: [
                SimpleNamespace(tool_key="agr_curation_query", allow_attach=True),
                SimpleNamespace(tool_key="admin_only_tool", allow_attach=False),
            ],
        ),
    )
    monkeypatch.setattr(service, "get_model", lambda _model_id: SimpleNamespace(model_id=_model_id))

    with pytest.raises(ValueError, match="not attachable"):
        service.create_custom_agent(
            db=FakeDB(),
            user_id=7,
            name="Tool Guardrail Agent",
            template_source=None,
            model_id="gpt-5.5",
            tool_ids=["admin_only_tool"],
        )


def test_create_custom_agent_allows_inherited_system_managed_tool_ids(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    class FakeQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def first(self):
            return None

    class FakeDB:
        def add(self, _obj):
            return None

        def flush(self):
            return None

        def query(self, *_args, **_kwargs):
            return FakeQuery()

    monkeypatch.setattr(
        service,
        "_resolve_system_template_agent",
        lambda _db, _agent_id, **_kwargs: SimpleNamespace(
            agent_key="allele_extractor",
            instructions="base system prompt",
            model_id="gpt-5.5",
            model_temperature=0.1,
            model_reasoning="medium",
            tool_ids=[
                "search_document",
                "record_evidence",
                "finalize_allele_extraction",
            ],
            output_schema_key=None,
            category="Extraction",
            allowed_group_ids=[],
            group_tool_policy={
                "rules": [
                    {
                        "tool_id": "search_document",
                        "allowed_group_ids": ["ZFIN"],
                        "field_paths": ["expression_experiment.specimen_genomic_model"],
                    }
                ]
            },
        ),
    )
    monkeypatch.setattr(
        service,
        "get_tool_policy_cache",
        lambda: SimpleNamespace(
            list_all=lambda _db: [
                SimpleNamespace(tool_key="search_document", allow_attach=True),
            ],
        ),
    )
    monkeypatch.setattr(service, "get_model", lambda _model_id: SimpleNamespace(model_id=_model_id))

    custom = service.create_custom_agent(
        db=FakeDB(),
        user_id=7,
        template_source="allele_extractor",
        name="MGI Allele Extractor",
        tool_ids=["search_document", "record_evidence"],
    )

    assert custom.tool_ids == [
        "search_document",
        "record_evidence",
        "finalize_allele_extraction",
    ]
    assert custom.group_tool_policy == {
        "rules": [
            {
                "tool_id": "search_document",
                "allowed_group_ids": ["ZFIN"],
                "field_paths": ["expression_experiment.specimen_genomic_model"],
            }
        ]
    }


def test_create_custom_agent_rejects_model_schema_with_finalize_tool(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    class FakeQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def first(self):
            return None

    class FakeDB:
        def add(self, _obj):
            return None

        def flush(self):
            return None

        def query(self, *_args, **_kwargs):
            return FakeQuery()

    monkeypatch.setattr(
        service,
        "_resolve_system_template_agent",
        lambda _db, _agent_id, **_kwargs: SimpleNamespace(
            agent_key="allele_extractor",
            instructions="base system prompt",
            model_id="gpt-5.5",
            model_temperature=0.1,
            model_reasoning="medium",
            tool_ids=["search_document", "record_evidence", "finalize_allele_extraction"],
            output_schema_key="AlleleVariantExtractionEnvelope",
            category="Extraction",
            allowed_group_ids=[],
        ),
    )
    monkeypatch.setattr(
        service,
        "get_tool_policy_cache",
        lambda: SimpleNamespace(
            list_all=lambda _db: [
                SimpleNamespace(tool_key="search_document", allow_attach=True),
            ],
        ),
    )
    monkeypatch.setattr(
        service,
        "get_model",
        lambda _model_id: SimpleNamespace(model_id=_model_id),
    )
    monkeypatch.setattr(
        service,
        "_builder_finalization_tool_ids",
        lambda: {"finalize_allele_extraction"},
    )

    with pytest.raises(ValueError, match="cannot be combined with builder"):
        service.create_custom_agent(
            db=FakeDB(),
            user_id=7,
            template_source="allele_extractor",
            name="MGI Allele Extractor",
            tool_ids=["search_document", "record_evidence"],
        )


def test_create_custom_agent_preserves_inherited_system_managed_tool_ids(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    class FakeQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def first(self):
            return None

    class FakeDB:
        def add(self, _obj):
            return None

        def flush(self):
            return None

        def query(self, *_args, **_kwargs):
            return FakeQuery()

    monkeypatch.setattr(
        service,
        "_resolve_system_template_agent",
        lambda _db, _agent_id, **_kwargs: SimpleNamespace(
            agent_key="allele_extractor",
            instructions="base system prompt",
            model_id="gpt-5.5",
            model_temperature=0.1,
            model_reasoning="medium",
            tool_ids=[
                "search_document",
                "record_evidence",
                "finalize_allele_extraction",
            ],
            output_schema_key=None,
            category="Extraction",
            allowed_group_ids=[],
        ),
    )
    monkeypatch.setattr(
        service,
        "get_tool_policy_cache",
        lambda: SimpleNamespace(
            list_all=lambda _db: [
                SimpleNamespace(tool_key="search_document", allow_attach=True),
                SimpleNamespace(tool_key="record_evidence", allow_attach=False),
            ],
        ),
    )
    monkeypatch.setattr(service, "get_model", lambda _model_id: SimpleNamespace(model_id=_model_id))

    custom = service.create_custom_agent(
        db=FakeDB(),
        user_id=7,
        template_source="allele_extractor",
        name="MGI Allele Extractor",
        tool_ids=["search_document"],
    )

    assert custom.tool_ids == [
        "search_document",
        "record_evidence",
        "finalize_allele_extraction",
    ]


def test_create_custom_agent_rejects_unknown_inherited_non_runtime_tool_ids(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    class FakeQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def first(self):
            return None

    class FakeDB:
        def query(self, *_args, **_kwargs):
            return FakeQuery()

    monkeypatch.setattr(
        service,
        "_resolve_system_template_agent",
        lambda _db, _agent_id, **_kwargs: SimpleNamespace(
            agent_key="typo_template",
            instructions="base system prompt",
            model_id="gpt-5.5",
            model_temperature=0.1,
            model_reasoning="medium",
            tool_ids=["search_document", "recrod_evidence"],
            output_schema_key="DemoEnvelope",
            category="Extraction",
            allowed_group_ids=[],
        ),
    )
    monkeypatch.setattr(
        service,
        "get_tool_policy_cache",
        lambda: SimpleNamespace(
            list_all=lambda _db: [
                SimpleNamespace(tool_key="search_document", allow_attach=True),
            ],
        ),
    )
    monkeypatch.setattr(service, "get_model", lambda _model_id: SimpleNamespace(model_id=_model_id))

    with pytest.raises(ValueError, match="Unknown tool_ids: recrod_evidence"):
        service.create_custom_agent(
            db=FakeDB(),
            user_id=7,
            template_source="typo_template",
            name="Broken Template Copy",
            tool_ids=["search_document", "recrod_evidence"],
        )


def test_update_custom_agent_rejects_unknown_tool_ids(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    class FakeQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def first(self):
            return None

    class FakeDB:
        def add(self, _obj):
            return None

        def query(self, *_args, **_kwargs):
            return FakeQuery()

    custom_agent = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=7,
        name="Existing Agent",
        custom_prompt="Prompt",
        group_prompt_overrides={},
        include_group_rules=True,
        model_id="gpt-5.5",
        model_temperature=0.1,
        model_reasoning=None,
        tool_ids=[],
        output_schema_key=None,
        allowed_group_ids=[],
        inherited_allowed_group_ids=[],
    )

    monkeypatch.setattr(
        service,
        "get_tool_policy_cache",
        lambda: SimpleNamespace(
            list_all=lambda _db: [
                SimpleNamespace(tool_key="agr_curation_query", allow_attach=True),
            ],
        ),
    )

    with pytest.raises(ValueError, match="Unknown tool_ids"):
        service.update_custom_agent(
            db=FakeDB(),
            custom_agent=custom_agent,
            tool_ids=["missing_tool"],
        )


def test_update_custom_agent_rejects_model_schema_with_finalize_tool(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    custom_agent = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=7,
        name="Existing Agent",
        custom_prompt="Prompt",
        group_prompt_overrides={},
        include_group_rules=True,
        model_id="gpt-5.5",
        model_temperature=0.1,
        model_reasoning=None,
        tool_ids=["search_document", "finalize_allele_extraction"],
        output_schema_key="AlleleVariantExtractionEnvelope",
        template_source=None,
        allowed_group_ids=[],
        inherited_allowed_group_ids=[],
    )

    monkeypatch.setattr(
        service,
        "_builder_finalization_tool_ids",
        lambda: {"finalize_allele_extraction"},
    )

    with pytest.raises(ValueError, match="cannot be combined with builder"):
        service.update_custom_agent(
            db=SimpleNamespace(),
            custom_agent=custom_agent,
            description="Updated description",
        )


def test_update_custom_agent_rejects_locked_group_prompt_override():
    import src.lib.agent_studio.custom_agent_service as service

    custom_agent = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=7,
        name="Existing Agent",
        custom_prompt="Prompt",
        group_prompt_overrides={},
        include_group_rules=True,
        model_id="gpt-5.5",
        model_temperature=0.1,
        model_reasoning=None,
        tool_ids=[],
        output_schema_key=None,
        allowed_group_ids=[],
        inherited_allowed_group_ids=[],
    )

    with pytest.raises(ValueError, match="Locked core/generated prompt contracts"):
        service.update_custom_agent(
            db=SimpleNamespace(),
            custom_agent=custom_agent,
            group_prompt_overrides={
                "WB": "Platform Runtime Contract\nCurator tried to copy this.",
            },
        )

    assert custom_agent.group_prompt_overrides == {}


def test_update_custom_agent_preserves_inherited_system_managed_tool_ids(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    custom_agent = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=7,
        name="Existing Agent",
        custom_prompt="Prompt",
        group_prompt_overrides={},
        include_group_rules=True,
        model_id="gpt-6.1-sol",
        model_temperature=0.1,
        model_reasoning=None,
        tool_ids=[
            "search_document",
            "record_evidence",
            "finalize_allele_extraction",
        ],
        output_schema_key=None,
        template_source="allele_extractor",
        allowed_group_ids=[],
        inherited_allowed_group_ids=[],
    )

    monkeypatch.setattr(
        service,
        "_resolve_system_template_agent",
        lambda _db, _agent_id, **_kwargs: SimpleNamespace(
            tool_ids=[
                "search_document",
                "record_evidence",
                "finalize_allele_extraction",
            ],
        ),
    )
    monkeypatch.setattr(
        service,
        "get_tool_policy_cache",
        lambda: SimpleNamespace(
            list_all=lambda _db: [
                SimpleNamespace(tool_key="search_document", allow_attach=True),
                SimpleNamespace(tool_key="record_evidence", allow_attach=False),
            ],
        ),
    )
    monkeypatch.setattr(service, "resolve_output_schema", lambda _key: object())

    service.update_custom_agent(
        db=SimpleNamespace(),
        custom_agent=custom_agent,
        tool_ids=["search_document"],
    )

    assert custom_agent.tool_ids == [
        "search_document",
        "record_evidence",
        "finalize_allele_extraction",
    ]


def test_update_custom_agent_preserves_inherited_system_managed_tool_ids_when_policy_missing(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    custom_agent = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=7,
        name="Existing Agent",
        custom_prompt="Prompt",
        group_prompt_overrides={},
        include_group_rules=True,
        model_id="gpt-6.1-sol",
        model_temperature=0.1,
        model_reasoning=None,
        tool_ids=[
            "search_document",
            "record_evidence",
            "finalize_allele_extraction",
        ],
        output_schema_key=None,
        template_source="allele_extractor",
        allowed_group_ids=[],
        inherited_allowed_group_ids=[],
    )

    monkeypatch.setattr(
        service,
        "_resolve_system_template_agent",
        lambda _db, _agent_id, **_kwargs: SimpleNamespace(
            tool_ids=[
                "search_document",
                "record_evidence",
                "finalize_allele_extraction",
            ],
        ),
    )
    monkeypatch.setattr(
        service,
        "get_tool_policy_cache",
        lambda: SimpleNamespace(
            list_all=lambda _db: [
                SimpleNamespace(tool_key="search_document", allow_attach=True),
            ],
        ),
    )
    monkeypatch.setattr(service, "resolve_output_schema", lambda _key: object())

    service.update_custom_agent(
        db=SimpleNamespace(),
        custom_agent=custom_agent,
        tool_ids=["search_document", "record_evidence"],
    )

    assert custom_agent.tool_ids == [
        "search_document",
        "record_evidence",
        "finalize_allele_extraction",
    ]


def test_update_custom_agent_rejects_clearing_existing_tool_ids_without_override():
    import src.lib.agent_studio.custom_agent_service as service

    class FakeDB:
        pass

    custom_agent = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=7,
        name="Existing Agent",
        custom_prompt="Prompt",
        group_prompt_overrides={},
        include_group_rules=True,
        model_id="gpt-5.5",
        model_temperature=0.1,
        model_reasoning=None,
        tool_ids=["agr_curation_query"],
        output_schema_key=None,
        allowed_group_ids=[],
        inherited_allowed_group_ids=[],
    )

    with pytest.raises(ValueError, match="Refusing to clear all tool_ids"):
        service.update_custom_agent(
            db=FakeDB(),
            custom_agent=custom_agent,
            tool_ids=[],
        )


def test_create_custom_agent_rejects_unknown_model_id(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    class FakeQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def first(self):
            return None

    class FakeDB:
        def add(self, _obj):
            return None

        def flush(self):
            return None

        def query(self, *_args, **_kwargs):
            return FakeQuery()

    monkeypatch.setattr(service, "get_model", lambda _model_id: None)

    with pytest.raises(ValueError, match="Unknown model_id"):
        service.create_custom_agent(
            db=FakeDB(),
            user_id=7,
            name="Bad Model Agent",
            template_source=None,
            model_id="unknown-model",
        )


def test_update_custom_agent_rejects_unknown_model_id(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    class FakeQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def first(self):
            return None

    class FakeDB:
        def add(self, _obj):
            return None

        def query(self, *_args, **_kwargs):
            return FakeQuery()

    custom_agent = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=7,
        name="Existing Agent",
        custom_prompt="Prompt",
        group_prompt_overrides={},
        include_group_rules=True,
        model_id="gpt-5.5",
        model_temperature=0.1,
        model_reasoning=None,
        tool_ids=[],
        output_schema_key=None,
        allowed_group_ids=[],
        inherited_allowed_group_ids=[],
    )
    monkeypatch.setattr(service, "get_model", lambda _model_id: None)

    with pytest.raises(ValueError, match="Unknown model_id"):
        service.update_custom_agent(
            db=FakeDB(),
            custom_agent=custom_agent,
            model_id="not-real",
        )


def test_create_custom_agent_rejects_non_curator_visible_model(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    class FakeQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def first(self):
            return None

    class FakeDB:
        def add(self, _obj):
            return None

        def flush(self):
            return None

        def query(self, *_args, **_kwargs):
            return FakeQuery()

    monkeypatch.setattr(
        service,
        "get_model",
        lambda _model_id: SimpleNamespace(model_id=_model_id, curator_visible=False),
    )

    with pytest.raises(ValueError, match="Model is not selectable in Agent Workshop"):
        create_custom_agent(
            db=FakeDB(),
            user_id=7,
            name="Hidden Model Agent",
            template_source=None,
            model_id="gpt-5.5",
        )


def test_set_custom_agent_visibility_sets_project_membership(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    project_id = uuid.uuid4()
    monkeypatch.setattr(service, "_get_primary_project_id_for_user", lambda _db, _uid: project_id)

    custom_agent = SimpleNamespace(
        user_id=7,
        visibility="private",
        project_id=None,
        shared_at=None,
    )

    updated = service.set_custom_agent_visibility(
        db=SimpleNamespace(),
        custom_agent=custom_agent,
        user_id=7,
        visibility="project",
    )

    assert updated.visibility == "project"
    assert updated.project_id == project_id
    assert updated.shared_at is not None


def test_clone_visible_agent_for_user_clones_from_visible_source(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    source = SimpleNamespace(
        agent_key="ca_source",
        visibility="project",
        name="Shared Agent",
        template_source="gene_validation",
        instructions="prompt",
        group_prompt_overrides={"WB": "rules"},
        description="desc",
        icon="🔧",
        group_rules_enabled=True,
        model_id="gpt-5.5",
        tool_ids=["agr_curation_query"],
        output_schema_key=None,
        category="Validation",
        model_temperature=0.1,
        model_reasoning="medium",
        allowed_group_ids=["RGD"],
        group_tool_policy={
            "rules": [
                {
                    "tool_id": "agr_curation_query",
                    "allowed_group_ids": ["RGD"],
                    "field_paths": ["annotation.subject"],
                }
            ]
        },
    )
    observed = {}

    monkeypatch.setattr(service, "get_agent_by_key", lambda _db, _key, user_id=None, **_kwargs: source)
    monkeypatch.setattr(service, "_generate_clone_name", lambda _db, _uid, _name: "Shared Agent (Copy)")
    monkeypatch.setattr(service, "_has_active_custom_name", lambda _db, _uid, _name: False)
    monkeypatch.setattr(
        service,
        "normalize_custom_overlay_for_parent",
        lambda *_args, **_kwargs: SimpleNamespace(
            content="prompt",
            status="clean",
            removed_layer_kinds=[],
            warning=None,
        ),
    )

    def _fake_clone_saved(_db, user_id, selected_source, **kwargs):
        observed.update(kwargs)
        observed["user_id"] = user_id
        observed["source"] = selected_source
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(service, "clone_saved_custom_agent", _fake_clone_saved)

    service.clone_visible_agent_for_user(
        db=SimpleNamespace(),
        user_id=7,
        source_agent_key="ca_source",
        name=None,
    )

    assert observed["user_id"] == 7
    assert observed["name"] == "Shared Agent (Copy)"
    assert observed["source"] is source
    assert observed["allowed_group_ids"] is None  # resolved from the saved source, not mutable head


def test_clone_visible_agent_rejects_widening_source_restriction(monkeypatch):
    import src.lib.agent_studio.custom_agent_service as service

    source = SimpleNamespace(
        agent_key="restricted",
        visibility="system",
        name="Restricted",
        template_source=None,
        allowed_group_ids=["RGD"],
    )
    monkeypatch.setattr(service, "get_agent_by_key", lambda *_args, **_kwargs: source)
    monkeypatch.setattr(service, "_has_active_custom_name", lambda *_args: False)

    with pytest.raises(ValueError, match="cannot widen"):
        service.clone_visible_agent_for_user(
            db=SimpleNamespace(),
            user_id=7,
            source_agent_key="restricted",
            name="Widened",
            allowed_group_ids=[],
        )


def test_inherited_access_floor_blocks_later_widening():
    import src.lib.agent_studio.custom_agent_service as service

    custom_agent = SimpleNamespace(
        id=uuid.uuid4(),
        template_source="system_template",
        inherited_allowed_group_ids=["RGD"],
    )

    assert service._validate_inherited_access_floor(
        custom_agent, ["RGD"]  # type: ignore[arg-type]
    ) == ["RGD"]
    with pytest.raises(ValueError, match="cannot widen"):
        service._validate_inherited_access_floor(
            custom_agent, []  # type: ignore[arg-type]
        )


def _restricted_custom_agent(**overrides):
    values = {
        "id": uuid.uuid4(),
        "user_id": 7,
        "name": "Restricted clone",
        "instructions": "Current prompt",
        "group_prompt_overrides": {},
        "template_source": "system_template",
        "model_id": "gpt-6.1-sol",
        "model_temperature": 0.1,
        "model_reasoning": None,
        "tool_ids": [],
        "output_schema_key": None,
        "allowed_group_ids": ["WB", "RGD"],
        "inherited_allowed_group_ids": ["WB", "RGD"],
        "version": 4,
    }
    values.update(overrides)
    return Agent(**values)


class _AccessFloorDB:
    def __init__(self, target=None):
        self.target = target
        self.added = []

    def query(self, *_args, **_kwargs):
        return self

    def filter(self, *_args, **_kwargs):
        return self

    def first(self):
        return self.target

    def add(self, value):
        self.added.append(value)


@pytest.mark.parametrize("requested", [[], ["WB", "RGD", "MGI"]])
def test_update_restricted_clone_rejects_access_widening(requested):
    import src.lib.agent_studio.custom_agent_service as service

    custom_agent = _restricted_custom_agent()

    with pytest.raises(ValueError, match="cannot widen"):
        service.update_custom_agent(
            db=_AccessFloorDB(),
            custom_agent=custom_agent,
            allowed_group_ids=requested,
        )

    assert custom_agent.allowed_group_ids == ["WB", "RGD"]
    assert custom_agent.version == 4


def test_update_restricted_clone_allows_narrowing_without_legacy_prompt_writes():
    import src.lib.agent_studio.custom_agent_service as service

    custom_agent = _restricted_custom_agent()
    db = _AccessFloorDB()

    updated = service.update_custom_agent(
        db=db,
        custom_agent=custom_agent,
        allowed_group_ids=["RGD"],
    )

    assert updated.allowed_group_ids == ["RGD"]
    assert updated.version == 5
    assert db.added == []  # Immutable revision boundary is tested in PostgreSQL.


@pytest.mark.parametrize("cleared_schema", [None, "   "])
def test_update_can_explicitly_clear_inherited_output_schema_to_none(cleared_schema):
    import src.lib.agent_studio.custom_agent_service as service

    custom_agent = _restricted_custom_agent(
        output_schema_key="PackagedEnvelope",
        tool_ids=[],
    )

    updated = service.update_custom_agent(
        db=_AccessFloorDB(),
        custom_agent=custom_agent,
        output_schema_key=cleared_schema,
        output_schema_key_provided=True,
    )

    assert updated.output_schema_key is None


def test_update_restricted_clone_missing_floor_fails_closed():
    import src.lib.agent_studio.custom_agent_service as service

    custom_agent = _restricted_custom_agent()
    custom_agent.inherited_allowed_group_ids = None

    with pytest.raises(TypeError, match="NoneType.*iterable"):
        service.update_custom_agent(
            db=_AccessFloorDB(),
            custom_agent=custom_agent,
            allowed_group_ids=[],
        )

    assert custom_agent.allowed_group_ids == ["WB", "RGD"]




@pytest.mark.parametrize("visibility,owner,member,allowed", [
    ("private", 1, False, True),
    ("private", 2, True, False),
    ("project", 1, True, True),
    ("project", 2, True, True),
    ("project", 2, False, False),
])
def test_custom_agent_visible_read_membership(monkeypatch, visibility, owner, member, allowed):
    from unittest.mock import MagicMock
    from src.lib.agent_studio import custom_agent_service as service

    project = uuid.uuid4()
    record = SimpleNamespace(user_id=owner, visibility=visibility, project_id=project)
    db = MagicMock()
    db.query.return_value.filter.return_value = db.query.return_value
    db.query.return_value.first.return_value = record
    monkeypatch.setattr(service, "get_project_ids_for_user", lambda *_: {project} if member else set())
    if allowed:
        assert service.get_custom_agent_visible_to_user(db, uuid.uuid4(), 1) is record
    else:
        with pytest.raises(service.CustomAgentAccessError):
            service.get_custom_agent_visible_to_user(db, uuid.uuid4(), 1)


def test_nonowner_cannot_change_custom_agent_visibility():
    from unittest.mock import MagicMock
    from src.lib.agent_studio import custom_agent_service as service

    db = MagicMock()
    with pytest.raises(service.CustomAgentAccessError):
        service.set_custom_agent_visibility(db, Agent(user_id=2), 1, "private")
    db.flush.assert_not_called()


@pytest.mark.parametrize("member", [True, False])
def test_visible_agent_list_filters_private_nonmember_and_inactive(monkeypatch, member):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from src.lib.agent_studio import custom_agent_service as service

    project, other = uuid.uuid4(), uuid.uuid4()
    engine = create_engine("sqlite://")
    expected = set()
    with engine.begin() as connection:
        connection.exec_driver_sql("""CREATE TABLE agents (
            id UUID, user_id INTEGER, project_id UUID, visibility TEXT,
            agent_key TEXT, is_active BOOLEAN, template_source TEXT,
            updated_at DATETIME, created_at DATETIME
        )""")
        for owner, visibility, project_id, active, template, key in (
            (1, "private", None, True, "gene", "ca_own"),
            (1, "project", project, True, "gene", "ca_own_shared"),
            (2, "private", project, True, "gene", "ca_private"),
            (2, "project", project, True, "gene", "ca_shared"),
            (2, "project", other, True, "gene", "ca_outside"),
            (2, "project", project, False, "gene", "ca_inactive"),
            (2, "project", project, True, "other", "ca_other_template"),
            (None, "system", None, True, "gene", "system_gene"),
        ):
            agent_id = uuid.uuid4()
            connection.exec_driver_sql("INSERT INTO agents VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
                                      (agent_id.hex, owner, project_id.hex if project_id else None,
                                       visibility, key, active, template))
            if key == "ca_own" or (member and key in {"ca_own_shared", "ca_shared"}):
                expected.add(agent_id)
    monkeypatch.setattr(service, "get_project_ids_for_user", lambda *_: {project} if member else set())
    with Session(engine) as session:
        # Project IDs only; the production service supplies every filter/order clause.
        db = SimpleNamespace(query=lambda _: session.query(Agent.id))
        rows = service.list_custom_agents_visible_to_user(db, 1, template_source="gene")
        assert {row.id for row in rows} == expected
    engine.dispose()


@pytest.mark.parametrize("system_clone", [False, True])
@pytest.mark.parametrize("source_reasoning", ["medium", "high"])
def test_builtin_validator_on_hidden_terra_clones_and_templates_to_catalog_default(
    template_save, monkeypatch, system_clone, source_reasoning
):
    from src.lib.agent_studio import custom_agent_service as service
    from src.lib.config.models_loader import get_model, load_models

    load_models(force_reload=True)
    db, _base, _snapshots = template_save
    validator_template = SimpleNamespace(
        agent_key="experimental_condition_validation",
        instructions="base system prompt",
        model_id="gpt-6.1-terra",
        model_temperature=0.1,
        model_reasoning=source_reasoning,
        tool_ids=["agr_curation_query"],
        output_schema_key=None,
        category="Validation",
        allowed_group_ids=[],
        visibility="system",
        template_source=None,
        name="Experimental Condition Validation Agent",
        description="",
        icon="🧪",
        group_rules_enabled=False,
        group_prompt_overrides={},
    )
    monkeypatch.setattr(service, "_resolve_system_template_agent", lambda *_a, **_k: validator_template)
    monkeypatch.setattr(service, "get_agent_by_key", lambda *_a, **_k: validator_template)
    monkeypatch.setattr(service, "get_model", get_model)

    custom = (
        service.clone_visible_agent_for_user(db, 7, "experimental_condition_validation", name="My Copy")
        if system_clone
        else service.create_custom_agent(
            db=db,
            user_id=7,
            template_source="experimental_condition_validation",
            name="My Copy",
        )
    )

    assert custom.model_id == "gpt-6.2-sol"
    assert custom.model_reasoning == source_reasoning


def test_explicit_hidden_terra_selection_still_rejected_on_template_create(template_save, monkeypatch):
    from src.lib.agent_studio import custom_agent_service as service
    from src.lib.config.models_loader import get_model, load_models

    load_models(force_reload=True)
    db, _base, _snapshots = template_save
    monkeypatch.setattr(service, "get_model", get_model)

    with pytest.raises(ValueError, match="Model is not selectable in Agent Workshop: gpt-6.1-terra"):
        service.create_custom_agent(
            db=db,
            user_id=7,
            template_source="gene_validation",
            name="Explicit Hidden Model",
            model_id="gpt-6.1-terra",
        )


def test_cloning_hidden_validator_clears_unsupported_reasoning_on_fallback(template_save, monkeypatch):
    from src.lib.agent_studio import custom_agent_service as service
    from src.lib.config import models_loader

    db, _base, _snapshots = template_save
    validator_template = SimpleNamespace(
        agent_key="experimental_condition_validation",
        instructions="base system prompt",
        model_id="gpt-6.1-terra",
        model_temperature=0.1,
        model_reasoning="high",
        tool_ids=["agr_curation_query"],
        output_schema_key=None,
        category="Validation",
        allowed_group_ids=[],
        visibility="system",
        template_source=None,
        name="Experimental Condition Validation Agent",
        description="",
        icon="🧪",
        group_rules_enabled=False,
        group_prompt_overrides={},
    )
    fallback_model = SimpleNamespace(
        model_id="fallback-no-reasoning",
        provider="openai",
        default=True,
        curator_visible=True,
        supports_reasoning=True,
        reasoning_options=[],
        default_reasoning=None,
    )
    hidden_model = SimpleNamespace(
        model_id="gpt-6.1-terra",
        provider="openai",
        default=False,
        curator_visible=False,
        supports_reasoning=True,
        reasoning_options=["low", "medium", "high"],
        default_reasoning="medium",
    )
    catalog = {m.model_id: m for m in (fallback_model, hidden_model)}
    monkeypatch.setattr(service, "_resolve_system_template_agent", lambda *_a, **_k: validator_template)
    monkeypatch.setattr(service, "get_agent_by_key", lambda *_a, **_k: validator_template)
    monkeypatch.setattr(service, "get_model", lambda model_id: catalog.get(model_id))
    monkeypatch.setattr(models_loader, "get_default_model", lambda: fallback_model)
    monkeypatch.setattr(models_loader, "is_model_selectable", lambda m: bool(m.curator_visible))
    monkeypatch.setattr(models_loader, "resolve_model_id", lambda model_id: model_id)

    custom = service.clone_visible_agent_for_user(
        db, 7, "experimental_condition_validation", name="Cleared Reasoning Copy"
    )

    assert custom.model_id == "fallback-no-reasoning"
    assert custom.model_reasoning is None


def test_cloning_hidden_validator_fails_cleanly_when_default_provider_disabled(template_save, monkeypatch):
    from src.lib.agent_studio import custom_agent_service as service
    from src.lib.config.models_loader import get_model, load_models

    load_models(force_reload=True)
    monkeypatch.setenv("LLM_DISABLED_PROVIDERS", "openai")
    db, _base, _snapshots = template_save
    validator_template = SimpleNamespace(
        agent_key="experimental_condition_validation",
        instructions="base system prompt",
        model_id="gpt-6.1-terra",
        model_temperature=0.1,
        model_reasoning="high",
        tool_ids=["agr_curation_query"],
        output_schema_key=None,
        category="Validation",
        allowed_group_ids=[],
        visibility="system",
        template_source=None,
        name="Experimental Condition Validation Agent",
        description="",
        icon="🧪",
        group_rules_enabled=False,
        group_prompt_overrides={},
    )
    monkeypatch.setattr(service, "_resolve_system_template_agent", lambda *_a, **_k: validator_template)
    monkeypatch.setattr(service, "get_agent_by_key", lambda *_a, **_k: validator_template)
    monkeypatch.setattr(service, "get_model", get_model)

    with pytest.raises(ValueError, match="disabled"):
        service.clone_visible_agent_for_user(
            db, 7, "experimental_condition_validation", name="Disabled OpenAI Copy"
        )
