import re
from types import SimpleNamespace

from src.lib.agent_studio.models import ChatContext
from src.lib.agent_studio.prompt_builder import build_opus_system_prompt
from src.lib.agent_studio.studio_guide import read_studio_guide
from src.lib.prompts.assembly import PromptLayer, PromptLayerBundle, PromptLayerKind


def _guide_topic(topic: str) -> str:
    """Read one exact core guide topic (ALL-1292 moved flow references there)."""

    chunks = []
    arguments = {"topic": topic}
    while True:
        result = read_studio_guide(template="", render_diagnostic_tools=str, **arguments)
        chunks.append(result["content"])
        if result["complete"]:
            return "".join(chunks)
        arguments = result["next_call"]["arguments"]


def _layer(
    layer_id: str,
    kind: PromptLayerKind,
    title: str,
    content: str,
    *,
    editable: bool,
    locked: bool,
) -> PromptLayer:
    return PromptLayer(
        id=layer_id,
        kind=kind,
        title=title,
        content=content,
        provenance=f"fixture:{kind}",
        editable=editable,
        locked=locked,
        source_ref=f"fixture:{layer_id}",
        hash=f"hash:{layer_id}",
    )


def test_selected_agent_context_uses_canonical_group_prompt_layers_in_runtime_order(monkeypatch):
    monkeypatch.setattr(
        "src.lib.agent_studio.prompt_builder.build_package_diagnostic_tools_prompt",
        lambda: "DIAGNOSTIC TOOLS",
    )
    layers = (
        _layer("gene:core", "core_static", "Core contract", "LOCKED CORE", editable=False, locked=True),
        _layer(
            "gene:generated",
            "core_generated",
            "Generated contract",
            "GENERATED GUIDANCE",
            editable=False,
            locked=True,
        ),
        _layer("gene:base", "base_prompt", "Base prompt", "EDITABLE BASE", editable=True, locked=False),
        _layer(
            "gene:group:group-alpha",
            "group_rules",
            "Group alpha rules",
            "GROUP ALPHA RULES",
            editable=True,
            locked=False,
        ),
    )
    bundle = PromptLayerBundle(agent_id="gene", layers=layers, hash="bundle-hash")
    agent = SimpleNamespace(
        agent_id="gene",
        agent_name="Gene Agent",
        description="Curates genes.",
        tools=["gene_lookup"],
        has_group_rules=True,
        group_rules={"group-alpha": SimpleNamespace(content="LEGACY GROUP ONLY")},
        base_prompt="LEGACY BASE ONLY",
    )
    service = SimpleNamespace(
        get_agent=lambda agent_id: agent if agent_id == "gene" else None,
        get_effective_prompt_bundle=lambda agent_id, *, group_id=None: bundle,
    )

    def build(context, user_name):
        return build_opus_system_prompt(
            context, user_name=user_name,
            load_template=lambda: "{{PACKAGE_DIAGNOSTIC_TOOLS}}",
            list_model_definitions=lambda: [],
            get_prompt_catalog=lambda: service,
            prepare_trace_context=lambda _trace_id: None,
        )

    selected = build(ChatContext(session_id="first", selected_agent_id="gene", selected_group_id="group-alpha"),
                     "First curator")
    other = build(ChatContext(session_id="second"), "Second curator")
    assert selected.instructions.encode() == other.instructions.encode()
    assert "LOCKED CORE" not in selected.instructions
    assert other.run_developer_context is not None
    assert "LOCKED CORE" not in other.run_developer_context
    prompt = selected.run_developer_context
    assert prompt is not None

    assert 'selected_group="group-alpha"' in prompt
    assert 'kind="core_static" editable="false" locked="true"' in prompt
    assert 'kind="base_prompt" editable="true" locked="false"' in prompt
    assert prompt.index("LOCKED CORE") < prompt.index("GENERATED GUIDANCE")
    assert prompt.index("GENERATED GUIDANCE") < prompt.index("EDITABLE BASE")
    assert prompt.index("EDITABLE BASE") < prompt.index("GROUP ALPHA RULES")
    assert prompt.count("LOCKED CORE") == 1
    assert prompt.count("GENERATED GUIDANCE") == 1
    assert prompt.count("EDITABLE BASE") == 1
    assert prompt.count("GROUP ALPHA RULES") == 1

    combined_match = re.search(
        r'<combined_prompt agent="gene" selected_group="group-alpha">\n(.*?)\n</combined_prompt>',
        prompt,
        re.DOTALL,
    )
    assert combined_match is not None
    combined_prompt = combined_match.group(1)
    assert combined_prompt == bundle.render()

    expected_offset = 0
    for layer in layers:
        layer_match = re.search(
            rf'<prompt_layer order="\d+" kind="{layer.kind}"[^>]* '
            rf'content_start="(\d+)" content_end="(\d+)">',
            prompt,
        )
        assert layer_match is not None
        content_start, content_end = map(int, layer_match.groups())
        assert content_start == expected_offset
        assert combined_prompt[content_start:content_end] == layer.content
        expected_offset = content_end + len("\n\n")

    assert "LEGACY BASE ONLY" not in prompt
    assert "LEGACY GROUP ONLY" not in prompt


def test_flow_context_describes_grouped_output_sources(monkeypatch):
    monkeypatch.setattr(
        "src.lib.agent_studio.prompt_builder.build_package_diagnostic_tools_prompt",
        lambda: "DIAGNOSTIC TOOLS",
    )
    prompt = build_opus_system_prompt(
        ChatContext.model_validate({"active_tab": "flows"}),
        load_template=lambda: "{{PACKAGE_DIAGNOSTIC_TOOLS}}",
        list_model_definitions=lambda: [],
        get_prompt_catalog=lambda: None,
        prepare_trace_context=lambda _trace_id: None,
    ).run_developer_context
    assert prompt is not None

    assert (
        "one or more earlier extraction or typed validation nodes through ordered "
        "`source_steps`"
    ) in prompt
    assert "read studio guide topic `flow_design`" in prompt
    flow_design = _guide_topic("flow_design")
    assert "grouped sources are projected together in that declared order" in flow_design
    assert "exactly one extraction node" not in prompt + flow_design


def test_flow_context_describes_current_flow_manifest_and_detail_calls(monkeypatch):
    monkeypatch.setattr(
        "src.lib.agent_studio.prompt_builder.build_package_diagnostic_tools_prompt",
        lambda: "DIAGNOSTIC TOOLS",
    )
    prompt = build_opus_system_prompt(
        ChatContext.model_validate({"active_tab": "flows"}),
        load_template=lambda: "{{PACKAGE_DIAGNOSTIC_TOOLS}}",
        list_model_definitions=lambda: [],
        get_prompt_catalog=lambda: None,
        prepare_trace_context=lambda _trace_id: None,
    ).run_developer_context
    assert prompt is not None

    assert "ALWAYS call `get_current_flow` tool FIRST" in prompt
    assert "`current_flow_manifest_v1` contract" in prompt
    assert "`ordered_control_node_ids` and `executable_agent_node_ids`" in prompt
    assert "`output_node_ids` and `validation_sidecar_node_ids`" in prompt
    assert "`findings` and `has_critical_issues`" in prompt
    assert "targeted tools named in `detail_calls`" in prompt
    verification = _guide_topic("flow_verification")
    assert "`get_domain_pack_validation_plan" in verification
    assert 'get_prompt(agent_id, group_id, view="summary")' in verification
    assert "Clean markdown representation" not in prompt
    assert "`domain_envelope_analysis`" not in prompt


def test_flow_context_requires_complete_targeted_verification_evidence(monkeypatch):
    monkeypatch.setattr(
        "src.lib.agent_studio.prompt_builder.build_package_diagnostic_tools_prompt",
        lambda: "DIAGNOSTIC TOOLS",
    )
    prompt = build_opus_system_prompt(
        ChatContext.model_validate({"active_tab": "flows"}),
        load_template=lambda: "{{PACKAGE_DIAGNOSTIC_TOOLS}}",
        list_model_definitions=lambda: [],
        get_prompt_catalog=lambda: None,
        prepare_trace_context=lambda _trace_id: None,
    ).run_developer_context
    assert prompt is not None

    assert "read studio guide topic `flow_verification`" in prompt
    assert "Duplicate `output_key` is HIGH unless authoritative validation" in prompt
    assert 'required source content remains unread' in prompt
    prompt = prompt + _guide_topic("flow_verification") + _guide_topic("flow_design")
    assert 'get_available_agents(category="Output")' in prompt
    assert 'get_prompt(agent_id, group_id, view="summary")' in prompt
    assert 'view="effective_prompt"' in prompt
    assert 'required source content remains unread' in prompt
    assert "every nonempty active `custom_instructions`" in prompt
    assert 'get_current_flow_topology(section="all")' in prompt
    assert 'view="complete_plan"' in prompt
    assert "verification INCOMPLETE" in prompt
    assert 'section="prompt_manifest"' in prompt
    assert "never substitute the template prompt" in prompt
    assert 'click "Choose output fields"' in prompt
    assert "returned `next_call` until `complete=true`" in prompt
    assert "`next_call` through ordinary pages and exact record chunks until" in prompt
    assert "`truncated=false` and no `next_cursor` remains" in prompt
    assert "`scheduled_validators`" in prompt
    assert "method/PDF-level `get_tool_details(tool_id, agent_id)`" in prompt
    assert "Output agents are attachment branches with ordered `source_steps`" in prompt
    assert "Duplicate `output_key` is HIGH unless authoritative validation" in prompt


def test_flow_authoring_guidance_preserves_incremental_choices_and_explicit_override(monkeypatch):
    monkeypatch.setattr(
        "src.lib.agent_studio.prompt_builder.build_package_diagnostic_tools_prompt",
        lambda: "DIAGNOSTIC TOOLS",
    )
    prompt = build_opus_system_prompt(
        ChatContext.model_validate({"active_tab": "flows"}),
        load_template=lambda: "{{PACKAGE_DIAGNOSTIC_TOOLS}}",
        list_model_definitions=lambda: [],
        get_prompt_catalog=lambda: None,
        prepare_trace_context=lambda _trace_id: None,
    ).run_developer_context
    assert prompt is not None
    for instruction in (
        "guide a conversation one decision at a time",
        "just Initial Instructions",
        "explicitly requests a complete",
        "After Cancel or a failed Apply",
        "explicit Save",
        "pre-made agent",
        "never interpret that as\n  no output step",
        "what the output should contain, not just its file type",
        "custom_instructions",
        "compare the curator's requested information",
        "changing its prompt alone does not extend its fixed",
    ):
        assert instruction in prompt


def test_imported_chat_context_keeps_original_session_separate_from_studio(monkeypatch):
    from src.lib.agent_studio.context import prepare_trace_context
    monkeypatch.setattr(
        "src.lib.agent_studio.prompt_builder.build_package_diagnostic_tools_prompt", lambda: "",
    )
    prompt = build_opus_system_prompt(
        ChatContext(session_id="studio-session", source_session_id="original-main-chat", trace_id="original-trace"),
        load_template=lambda: "{{PACKAGE_DIAGNOSTIC_TOOLS}}",
        list_model_definitions=lambda: [], get_prompt_catalog=lambda: None,
        prepare_trace_context=prepare_trace_context,
    ).run_developer_context
    assert prompt is not None
    assert '"original-main-chat"' in prompt
    assert "get_chat_conversation" in prompt
    assert "original-trace" in prompt
    assert "Do not treat a request to discuss the chat" in prompt and "automatic fault-finding review" in prompt
    assert "Flows tab" in prompt


def test_trace_review_score_page_limit_contract(monkeypatch):
    from src.lib.openai_agents.config import get_trace_review_langfuse_score_page_limit
    for setting, expected in [("7", 7), ("0", 1), ("101", 100), ("invalid", 100)]:
        monkeypatch.setenv("TRACE_REVIEW_LANGFUSE_SCORE_PAGE_LIMIT", setting)
        assert get_trace_review_langfuse_score_page_limit() == expected
