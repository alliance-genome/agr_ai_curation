"""The shipped extraction tier is independent of validation and saved model choices."""
import os
from pathlib import Path

import pytest

from src.lib.config.agent_loader import load_agent_definitions, reset_cache
from src.lib.config.models_loader import get_default_model, get_model, is_model_selectable, load_models, resolve_model_id
from src.lib.openai_agents.config import PromptCacheIdentity, build_model_settings

ROOT = Path(__file__).resolve().parents[5]
# ALL-1248: the seven packaged extractors run on Sol/medium. Since the November 2026 speed and cost
# hotfix, routing and output run on Sol/low too; only Agent Studio AI Chat stays on Astra.
# 2026-09-24: GPT-6.2 Sol replaced GPT-6.2 Sol (extraction) and GPT-6.2 Sol (validation).
EXTRACTORS = {
    'allele_extractor': 'allele_extractor',
    'disease_extractor': 'disease_extractor',
    'gene_extractor': 'gene_extractor',
    'gene_expression': 'gene_expression_extraction',
    'phenotype_extractor': 'phenotype_extractor',
    'pdf': 'pdf_extraction',
    'rgd_go_paper_curator': 'rgd_go_paper_curator',
    'gene_expression_topic_tag': 'gene_expression_topic_tag',
}
FORMATTERS = {'csv_formatter', 'tsv_formatter', 'json_formatter', 'chat_output'}
# Validators that read AGENT_GO_ANNOTATIONS_MODEL, overridden in the fixture below.
GO_ANNOTATIONS_ENV_AGENTS = {'go_annotations', 'rgd_go_evidence_policy'}


def _clear_model_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith('AGENT_') and key.endswith(('_MODEL', '_REASONING')):
            monkeypatch.delenv(key)
    monkeypatch.delenv('SUPERVISOR_MODEL', raising=False)


@pytest.fixture
def package_agents(monkeypatch):
    _clear_model_env(monkeypatch)
    # A deployment's GO validator override must not choose the paper curator model.
    monkeypatch.setenv('AGENT_GO_ANNOTATIONS_MODEL', 'gpt-6.2-astra')
    reset_cache()
    agents = load_agent_definitions(ROOT / 'packages/alliance/agents', force_reload=True)
    yield {agent.folder_name: agent for agent in agents.values()}
    reset_cache()


def _assert_effective(config, model, reasoning, label):
    # Package defaults may name a replaced id; they run on the entry replacing it (ALL-1708).
    assert (resolve_model_id(config.model), config.reasoning) == (model, reasoning), label
    settings = build_model_settings(config.model, temperature=config.temperature,
                                    reasoning_effort=config.reasoning,
                                    prompt_cache=PromptCacheIdentity(label, 'static'))
    assert settings.temperature is None, label
    assert settings.reasoning.effort == reasoning, label


def test_packaged_extractors_use_sol_medium_without_env_override(package_agents):
    for folder, agent_id in EXTRACTORS.items():
        agent = package_agents[folder]
        assert agent.agent_id == agent_id
        _assert_effective(agent.model_config, 'gpt-6.2-sol', 'medium', agent_id)


# Built-in validators using gpt-6.1-terra at high reasoning effort.
HIGH_REASONING_VALIDATORS = {'experimental_condition'}


def test_output_agents_use_sol_low_and_validators_use_terra(package_agents):
    for folder in FORMATTERS:
        _assert_effective(package_agents[folder].model_config, 'gpt-6.2-sol', 'low', folder)
    for folder in GO_ANNOTATIONS_ENV_AGENTS:
        assert resolve_model_id(package_agents[folder].model_config.model) == 'gpt-6.2-astra', folder
    for folder, agent in package_agents.items():
        if folder not in EXTRACTORS.keys() | FORMATTERS | GO_ANNOTATIONS_ENV_AGENTS:
            expected_reasoning = 'high' if folder in HIGH_REASONING_VALIDATORS else 'medium'
            _assert_effective(agent.model_config, 'gpt-6.1-terra', expected_reasoning, folder)


def test_all_builtin_validators_default_to_terra_without_env_override(monkeypatch):
    _clear_model_env(monkeypatch)
    reset_cache()
    try:
        agents = load_agent_definitions(ROOT / 'packages/alliance/agents', force_reload=True)
        validators = {a.folder_name: a for a in agents.values() if a.category == 'Validation'}
        assert len(validators) == 13
        assert GO_ANNOTATIONS_ENV_AGENTS <= validators.keys()
        assert HIGH_REASONING_VALIDATORS <= validators.keys()
        for folder, agent in validators.items():
            expected_reasoning = 'high' if folder in HIGH_REASONING_VALIDATORS else 'medium'
            _assert_effective(agent.model_config, 'gpt-6.1-terra', expected_reasoning, folder)
    finally:
        reset_cache()


def test_core_curation_and_review_agents_stay_on_sol_medium(monkeypatch):
    _clear_model_env(monkeypatch)
    reset_cache()
    try:
        agents = load_agent_definitions(ROOT / 'packages/core/agents', force_reload=True)
        for folder in ('curation_prep', 'curation_handoff', 'validation_reviewer'):
            agent = next(a for a in agents.values() if a.folder_name == folder)
            _assert_effective(agent.model_config, 'gpt-6.2-sol', 'medium', folder)
    finally:
        reset_cache()


def test_supervisor_uses_sol_low(monkeypatch):
    _clear_model_env(monkeypatch)
    reset_cache()
    try:
        agents = load_agent_definitions(ROOT / 'packages/core/agents', force_reload=True)
        supervisor = next(a for a in agents.values() if a.folder_name == 'supervisor')
        _assert_effective(supervisor.model_config, 'gpt-6.2-sol', 'low', 'supervisor')
    finally:
        reset_cache()


def test_extractor_model_env_override_still_applies(monkeypatch):
    _clear_model_env(monkeypatch)
    monkeypatch.setenv('AGENT_GENE_EXTRACTOR_MODEL', 'gpt-6.2-astra')
    reset_cache()
    try:
        agents = load_agent_definitions(ROOT / 'packages/alliance/agents', force_reload=True)
        gene = next(a for a in agents.values() if a.folder_name == 'gene_extractor')
        assert (gene.model_config.model, gene.model_config.reasoning) == ('gpt-6.2-astra', 'medium')
    finally:
        reset_cache()


def test_validator_reasoning_env_overrides_apply(monkeypatch):
    _clear_model_env(monkeypatch)
    monkeypatch.setenv('AGENT_EXPERIMENTAL_CONDITION_REASONING', 'low')
    monkeypatch.setenv('AGENT_GENE_REASONING', 'high')
    reset_cache()
    try:
        agents = load_agent_definitions(ROOT / 'packages/alliance/agents', force_reload=True)
        by_folder = {a.folder_name: a for a in agents.values()}
        _assert_effective(by_folder['experimental_condition'].model_config, 'gpt-6.1-terra', 'low', 'experimental_condition')
        _assert_effective(by_folder['gene'].model_config, 'gpt-6.1-terra', 'high', 'gene')
    finally:
        reset_cache()


def test_catalog_defaults_new_agents_to_sol_medium_and_keeps_terra_hidden():
    load_models(force_reload=True)
    astra = get_model('gpt-6.2-astra')
    sol = get_model('gpt-6.2-sol')
    terra = get_model('gpt-6.1-terra')
    assert get_default_model().model_id == 'gpt-6.2-sol'
    assert sol.default and sol.curator_visible and sol.default_reasoning == 'medium'
    assert not astra.default and astra.curator_visible and astra.default_reasoning == 'low'
    assert terra is not None
    assert not terra.default and not terra.curator_visible and not is_model_selectable(terra)
    assert terra.provider == 'openai' and terra.default_reasoning == 'medium'
    assert terra.reasoning_options == ['low', 'medium', 'high']
    assert not terra.supports_temperature and terra.supports_tool_search
    settings = build_model_settings(sol.model_id, reasoning_effort='medium',
                                    prompt_cache=PromptCacheIdentity('new_agent', 'static'))
    assert settings.reasoning.effort == 'medium'
    terra_settings = build_model_settings(terra.model_id, reasoning_effort='high',
                                          prompt_cache=PromptCacheIdentity('validator', 'static'))
    assert terra_settings.temperature is None
    assert terra_settings.reasoning.effort == 'high'


def test_retired_sol_and_terra_models_are_not_in_the_catalog():
    load_models(force_reload=True)
    assert get_model('gpt-5.6-sol') is None
    assert get_model('gpt-5.6-terra') is None
    assert get_model('gpt-6-sol') is None
    sol = get_model('gpt-6.2-sol')
    # Curators get low, medium and high only; the API's xhigh and max are not offered.
    assert sol.reasoning_options == ['low', 'medium', 'high']
    assert not sol.supports_temperature and sol.supports_tool_search


def _env_example() -> Path:
    # The test containers mount the repository's env example under /workspace.
    mounted = Path('/workspace/.env.example')
    return mounted if mounted.exists() else ROOT / '.env.example'


def test_only_agent_studio_chat_defaults_to_astra(monkeypatch):
    """No packaged agent and no shipped env default selects Astra except Studio chat."""
    from src.lib.agent_studio.openai_runtime import resolve_agent_studio_model

    _clear_model_env(monkeypatch)
    monkeypatch.delenv('AGENT_STUDIO_OPENAI_MODEL', raising=False)
    monkeypatch.delenv('AGENT_STUDIO_REASONING_EFFORT', raising=False)
    reset_cache()
    try:
        for folder in ('packages/core/agents', 'packages/alliance/agents'):
            agents = load_agent_definitions(ROOT / folder, force_reload=True)
            on_astra = sorted(a.folder_name for a in agents.values() if resolve_model_id(a.model_config.model) == 'gpt-6.2-astra')
            assert on_astra == [], (folder, on_astra)
            reset_cache()
    finally:
        reset_cache()
    assert resolve_agent_studio_model() == ('gpt-6.2-astra', 'medium')
    assert _astra_env_defaults(_env_example().read_text()) == ['AGENT_STUDIO_OPENAI_MODEL']


def _astra_env_defaults(text: str) -> list[str]:
    keys = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('#') or '=' not in stripped:
            continue
        key, value = stripped.split('=', 1)
        value = value.split(' #', 1)[0].strip().strip('"').strip("'")
        if resolve_model_id(value) == 'gpt-6.2-astra':
            keys.append(key.strip())
    return sorted(keys)


def test_astra_env_scan_reads_quoted_and_commented_values():
    text = 'A=gpt-6.2-astra\nB="gpt-6.2-astra"\nC=gpt-6.2-astra  # note\n# D=gpt-6.2-astra\nE=gpt-6.2-sol\n'
    assert _astra_env_defaults(text) == ['A', 'B', 'C']
