from pathlib import Path

import pytest
import yaml


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _load_prompt_content(relative_path: str) -> str:
    prompt_path = _repo_root() / relative_path
    data = yaml.safe_load(prompt_path.read_text(encoding="utf-8"))
    content = data.get("content")
    if content is None:
        raise ValueError(f"Missing 'content' key in {prompt_path}")
    return str(content)


@pytest.mark.parametrize(
    "relative_path",
    [
        "packages/alliance/agents/json_formatter/prompt.yaml",
    ],
)
def test_json_formatter_prompt_uses_runtime_tool_contract(relative_path: str):
    content = _load_prompt_content(relative_path)

    for required in (
        "inspect_output_artifacts",
        "inspect_output_rows",
        "inspect_field_values",
        "build_default_projection_plan",
        "validate_output_projection",
        "preview_output_projection",
        "finalize_and_save",
        "requested_identifier_refs",
        "formatter_cannot_complete",
        "source-backed",
        "JSON-shape",
        "filename_hint",
        "source_ref",
        "latest `extraction-result:<uuid>`",
        "Do not build replacement JSON payloads",
    ):
        assert required in content

    for forbidden in (
        "save_json_file",
        "data_json",
    ):
        assert forbidden not in content

    assert "Do not paste JSON content" in content
    assert "\nFormatted JSON output:\n" not in content


def test_json_prompt_keeps_one_field_per_requested_field_without_fallbacks():
    content = _load_prompt_content("packages/alliance/agents/json_formatter/prompt.yaml")

    assert "Map each requested field to one source field" in content
    assert "Outputs cannot choose between fields per row" in content
    assert 'no conditional or fallback fields ("if X is missing use Y")' in content
    assert "offer the resolved field and its paper-wording field side by side" in content
    assert "Never use `concat` or `pair_join` to merge a resolved field with its paper mention" in content
    assert "met by the requested field's own saved resolution state" in content
