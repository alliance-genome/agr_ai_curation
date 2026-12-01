from __future__ import annotations

import importlib.metadata
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import sys
import traceback

import pytest

from src.schemas.flows import FlowDefinition


def _load_smoke_module():
    repo_root = Path(__file__).resolve().parents[4]
    module_path = repo_root / "scripts" / "testing" / "dev_release_smoke.py"
    spec = importlib.util.spec_from_file_location("dev_release_smoke", module_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_CATALOG = {"models": [
    {"model_id": "gpt-6.2-sol", "supports_reasoning": True, "replaces": ["gpt-6.1-sol"],
     "reasoning_options": ["low", "medium", "high"], "default_reasoning": "medium"},
    {"model_id": "gpt-6.2-astra", "supports_reasoning": True, "replaces": ["gpt-6-astra"],
     "reasoning_options": ["low", "medium", "high", "xhigh"], "default_reasoning": "low"},
]}


def _catalog_response(smoke, url):
    """Answer the backend model-catalog GET that explicit model overrides trigger."""
    if url.endswith("/api/agent-studio/models"):
        return smoke.Response(status_code=200, body=b"{}", text="catalog", json_body=_CATALOG)
    return None


def test_compute_scope_limitations_includes_debug_relaxations():
    smoke = _load_smoke_module()
    args = SimpleNamespace(
        skip_sdk_pin_check=False,
        skip_provider_health=False,
        skip_user_info=True,
        skip_chat=False,
        skip_flow=True,
        skip_workspace=True,
        skip_batch=False,
        include_rerank_provider_smoke=False,
        allow_dev_mode_fallback=True,
        allow_duplicate_reuse=True,
    )

    assert smoke.compute_scope_limitations(args) == [
        "user_info",
        "flow",
        "workspace",
        "rerank_provider_smoke",
        "dev_mode_fallback",
        "duplicate_reuse",
    ]


def test_compute_scope_limitations_includes_sdk_pin_check_skip():
    smoke = _load_smoke_module()
    args = SimpleNamespace(
        skip_sdk_pin_check=True,
        skip_provider_health=False,
        skip_user_info=False,
        skip_chat=False,
        skip_flow=False,
        skip_workspace=False,
        skip_batch=False,
        include_rerank_provider_smoke=True,
        allow_dev_mode_fallback=False,
        allow_duplicate_reuse=False,
    )

    assert smoke.compute_scope_limitations(args) == ["sdk_pin_check"]


def test_parse_args_keeps_rerank_provider_smoke_opt_in_by_default():
    smoke = _load_smoke_module()

    args = smoke.parse_args([])

    assert args.auth_mode == "api-key"
    assert args.skip_sdk_pin_check is False
    assert args.include_rerank_provider_smoke is False
    assert args.rerank_provider_smoke_base_url == "http://localhost:8000"
    assert args.rerank_provider_smoke_script == "scripts/testing/rerank_provider_smoke_local.sh"
    assert args.chat_message == smoke.DEFAULT_CHAT_MESSAGE
    assert args.stream_chat_message == smoke.DEFAULT_STREAM_CHAT_MESSAGE
    assert args.stream_chat_message == smoke.DEFAULT_CHAT_MESSAGE
    assert "focus of the publication" in args.stream_chat_message
    assert args.chat_model == "gpt-6.2-sol"
    assert args.specialist_model == "gpt-6.2-sol"
    assert args.flow_model == "gpt-6.2-sol"


def test_parse_args_accepts_auth_mode_env_default(monkeypatch):
    monkeypatch.setenv("DEV_RELEASE_SMOKE_AUTH_MODE", "curator-cookie")
    smoke = _load_smoke_module()

    args = smoke.parse_args([])

    assert args.auth_mode == "curator-cookie"


def test_parse_args_accepts_explicit_dev_mode_env_default(monkeypatch):
    monkeypatch.setenv("DEV_RELEASE_SMOKE_AUTH_MODE", "dev-mode")
    smoke = _load_smoke_module()

    args = smoke.parse_args([])

    assert args.auth_mode == "dev-mode"


def test_resolve_auth_context_dev_mode_sends_no_credential(tmp_path):
    smoke = _load_smoke_module()
    args = smoke.parse_args(
        ["--auth-mode", "dev-mode", "--base-url", "http://127.0.0.1:8000"]
    )

    auth_context = smoke.resolve_auth_context(args, tmp_path / "missing.env")

    assert auth_context.mode == "dev-mode"
    assert auth_context.expected_auth_sub == "dev-user-123"
    assert "X-API-Key" not in auth_context.headers
    assert "Cookie" not in auth_context.headers


def test_resolve_auth_context_rejects_remote_dev_mode(tmp_path):
    smoke = _load_smoke_module()
    args = smoke.parse_args(
        ["--auth-mode", "dev-mode", "--base-url", "https://dev.example.org"]
    )

    with pytest.raises(smoke.SmokeFailure, match="loopback"):
        smoke.resolve_auth_context(args, tmp_path / "missing.env")


def test_parse_args_allows_stream_chat_message_override():
    smoke = _load_smoke_module()

    args = smoke.parse_args(["--stream-chat-message", "Stream this exact prompt."])

    assert args.chat_message == smoke.DEFAULT_CHAT_MESSAGE
    assert args.stream_chat_message == "Stream this exact prompt."


@pytest.mark.parametrize(
    ("download_info", "expected"),
    [
        (
            {"pdfx_json_available": True, "source_markdown_available": False},
            ("pdfx_json", True),
        ),
        (
            {"pdfx_json_available": False, "source_markdown_available": True},
            ("source_markdown", False),
        ),
        (
            {"pdfx_json_available": True, "source_markdown_available": True},
            ("pdfx_json", True),
        ),
    ],
)
def test_select_primary_text_artifact_supports_local_and_provider_ingestion(
    download_info, expected
):
    smoke = _load_smoke_module()

    assert smoke.select_primary_text_artifact(download_info) == expected


def test_select_primary_text_artifact_rejects_missing_text_artifacts():
    smoke = _load_smoke_module()

    with pytest.raises(
        smoke.SmokeFailure,
        match="either pdfx_json_available or source_markdown_available",
    ):
        smoke.select_primary_text_artifact(
            {"pdfx_json_available": False, "source_markdown_available": False}
        )


def test_resolve_auth_context_accepts_curator_id_token(tmp_path):
    smoke = _load_smoke_module()
    args = smoke.parse_args(
        [
            "--auth-mode",
            "curator-cookie",
            "--curator-id-token",
            "unit-curator-token",
            "--curator-username",
            "smoke-curator@example.org",
        ]
    )

    auth_context = smoke.resolve_auth_context(args, tmp_path / "missing.env")

    assert auth_context.mode == "curator-cookie"
    assert auth_context.used_api_key_auth is False
    assert auth_context.headers["Cookie"] == "auth_token=unit-curator-token"
    assert "X-API-Key" not in auth_context.headers
    assert auth_context.evidence == {
        "mode": "curator-cookie",
        "auth_source": "curator_id_token",
        "username": "smoke-curator@example.org",
        "expected_provider_groups": ["FBStaff", "FlyBaseCurator"],
    }


def test_check_current_user_accepts_curator_cookie_principal(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []

    def _fake_http_request(method, url, **kwargs):
        assert method == "GET"
        assert url == "http://backend.test/api/users/me"
        assert kwargs["headers"]["Cookie"] == "auth_token=unit-curator-token"
        return smoke.Response(
            status_code=200,
            body=b"{}",
            text="{}",
            json_body={
                "auth_sub": "cognito-user-123",
                "email": "smoke-curator@example.org",
                "provider_groups": ["FBStaff"],
            },
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    payload = smoke.check_current_user(
        base_url="http://backend.test",
        headers={"Cookie": "auth_token=unit-curator-token"},
        checks=checks,
        expected_auth_sub=None,
        expected_email=None,
        expected_auth_mode="curator-cookie",
        expected_provider_groups=("FBStaff",),
    )

    assert payload["auth_sub"] == "cognito-user-123"
    assert checks[0]["step"] == "current_user"


def test_check_current_user_rejects_curator_without_expected_provider_group(monkeypatch):
    smoke = _load_smoke_module()

    monkeypatch.setattr(
        smoke,
        "http_request",
        lambda *_args, **_kwargs: smoke.Response(
            status_code=200,
            body=b"{}",
            text="{}",
            json_body={
                "auth_sub": "cognito-user-123",
                "email": "smoke-curator@example.org",
                "provider_groups": ["OtherMODStaff"],
            },
        ),
    )

    with pytest.raises(smoke.SmokeFailure, match="expected ABC/Literature group"):
        smoke.check_current_user(
            base_url="http://backend.test",
            headers={"Cookie": "auth_token=unit-curator-token"},
            checks=[],
            expected_auth_sub=None,
            expected_email=None,
            expected_auth_mode="curator-cookie",
            expected_provider_groups=("FBStaff",),
        )


def test_check_current_user_accepts_dev_mode_curator_cookie_group_context(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []

    def _fake_http_request(method, url, **kwargs):
        assert method == "GET"
        assert url == "http://backend.test/api/users/me"
        assert kwargs["headers"]["Cookie"] == "auth_token=unit-curator-token"
        return smoke.Response(
            status_code=200,
            body=b"{}",
            text="{}",
            json_body={
                "auth_sub": "dev-user-123",
                "email": "dev@localhost",
                "provider_groups": ["FBStaff"],
            },
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    payload = smoke.check_current_user(
        base_url="http://backend.test",
        headers={"Cookie": "auth_token=unit-curator-token"},
        checks=checks,
        expected_auth_sub=None,
        expected_email=None,
        expected_auth_mode="curator-cookie",
        expected_provider_groups=("FBStaff",),
    )

    assert payload["auth_sub"] == "dev-user-123"
    assert checks[0]["step"] == "current_user"


def test_check_current_user_rejects_api_key_when_curator_cookie_expected(monkeypatch):
    smoke = _load_smoke_module()

    def _fake_http_request(method, url, **kwargs):
        del method, url, kwargs
        return smoke.Response(
            status_code=200,
            body=b"{}",
            text="{}",
            json_body={
                "auth_sub": "api-key-testuser",
                "email": "testuser@example.org",
                "provider_groups": ["FBStaff"],
            },
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    with pytest.raises(smoke.SmokeFailure, match="real curator principal"):
        smoke.check_current_user(
            base_url="http://backend.test",
            headers={"Cookie": "auth_token=unit-curator-token"},
            checks=[],
            expected_auth_sub=None,
            expected_email=None,
            expected_auth_mode="curator-cookie",
            expected_provider_groups=("FBStaff",),
        )


def _write_openai_agents_lockfile(repo_root: Path, version: str) -> Path:
    lockfile_path = repo_root / "backend" / "requirements.lock.txt"
    lockfile_path.parent.mkdir(parents=True, exist_ok=True)
    lockfile_path.write_text(
        "\n".join(
            [
                "# generated lockfile fixture",
                "openai==2.41.0",
                f"openai-agents=={version}",
                "openinference-instrumentation-openai-agents==1.6.1",
            ]
        ),
        encoding="utf-8",
    )
    return lockfile_path


@pytest.mark.parametrize(
    ("status", "body", "failure"),
    [
        (200, {"sdk_version": "0.17.4"}, None),
        (200, {"sdk_version": "0.12.5"}, "does not match lockfile pin"),
        (200, {}, "sdk_version"),
        (200, None, "sdk_version"),
        (200, {"sdk_version": 42}, "sdk_version"),
        (401, {"detail": "private response text"}, "HTTP 401"),
    ],
)
def test_check_sdk_version_pin_uses_backend_metadata(monkeypatch, tmp_path, status, body, failure):
    smoke = _load_smoke_module()
    lockfile_path = _write_openai_agents_lockfile(tmp_path, "0.17.4")
    headers = {"X-API-Key": "test-key"}
    path = "/api/admin/health/openai-agents"
    checks = []

    def no_local_distribution(distribution):
        raise importlib.metadata.PackageNotFoundError(distribution)

    def backend_response(method, url, **kwargs):
        assert (method, url) == ("GET", f"http://backend.test{path}")
        assert kwargs["headers"] == headers
        return smoke.Response(status_code=status, body=b"", text="", json_body=body)

    monkeypatch.setattr(importlib.metadata, "version", no_local_distribution)
    monkeypatch.setattr(smoke, "http_request", backend_response)
    args = dict(base_url="http://backend.test", headers=headers, checks=checks, repo_root=tmp_path)
    if failure:
        with pytest.raises(smoke.SmokeFailure, match=failure):
            smoke.check_sdk_version_pin(**args)
    else:
        assert smoke.check_sdk_version_pin(**args) == checks[0]["payload"]

    [check] = checks
    assert check["step"] == "sdk_version_pin"
    assert check["ok"] is (failure is None)
    assert check["status_code"] == status
    payload = check["payload"]
    assert payload["version_source"] == path
    assert payload["lockfile_path"] == str(lockfile_path)
    assert payload["lockfile_version"] == "0.17.4"
    if body and isinstance(body.get("sdk_version"), str):
        assert payload["installed_version"] == body["sdk_version"]
    assert "private response text" not in str(payload)
    assert "test-key" not in str(payload)


def test_check_sdk_version_pin_sanitizes_request_failure(monkeypatch, tmp_path):
    smoke = _load_smoke_module()
    _write_openai_agents_lockfile(tmp_path, "0.17.4")
    credential = "synthetic-credential-marker"
    checks = []

    def reject_header(method, url, *, headers):
        raise ValueError(f"Invalid header value: {headers['X-API-Key']!r}")

    monkeypatch.setattr(smoke, "http_request", reject_header)
    with pytest.raises(smoke.SmokeFailure) as failure:
        smoke.check_sdk_version_pin(
            base_url="http://backend.test",
            headers={"X-API-Key": credential},
            checks=checks,
            repo_root=tmp_path,
        )

    [check] = checks
    assert check["ok"] is False
    assert check["status_code"] == 0
    assert credential not in json.dumps(check)
    assert credential not in "".join(traceback.format_exception(failure.value))
    error = check["payload"]["error"]
    assert "/api/admin/health/openai-agents" in error
    assert "ValueError" in error
    assert error in str(failure.value)


def test_batch_plumbing_flow_projects_canonical_object_rows():
    smoke = _load_smoke_module()

    flow = smoke.build_batch_plumbing_flow_definition()

    nodes = {node["id"]: node for node in flow["nodes"]}
    pdf_goal = nodes["pdf_1"]["data"]["step_goal"]
    formatter_goal = nodes["json_1"]["data"]["step_goal"]
    projection_plan = nodes["json_1"]["data"]["projection_plan"]

    assert flow["version"] == "1.1"
    assert nodes["json_1"]["type"] == "output"
    assert flow["edges"][-1]["role"] == "output_attachment"
    FlowDefinition.model_validate(flow)
    assert "record_evidence" in pdf_goal
    assert "exactly one curatable item" in pdf_goal
    assert "evidence_record_id" in pdf_goal
    assert "canonical extraction object rows" in formatter_goal
    assert "evidence_record_ids" in formatter_goal
    assert "batch_release_smoke_result_json" in formatter_goal
    assert projection_plan["format"] == "json"
    assert projection_plan["row_source"] == "object"
    assert projection_plan["json_shape"] == "rows"
    assert projection_plan["filters"] == [
        {"field_ref": "object.evidence_record_ids", "op": "is_not_empty"}
    ]
    assert projection_plan["columns"] == [
        {"key": "item", "header": "Item", "field_ref": "object.label"},
        {
            "key": "evidence_record_ids",
            "header": "Evidence Record IDs",
            "field_ref": "object.evidence_record_ids",
        },
    ]


def test_require_batch_plumbing_payload_requires_canonical_object_rows():
    smoke = _load_smoke_module()

    # Canonical object rows carrying an evidence-record reference pass.
    smoke.require_batch_plumbing_payload(
        {
            "batch_release_smoke_result_json_json_1_6b19876eca52_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb_237f04d60ef132a9ef5eb3c77acab378.json": [
                {"item": "crb", "evidence_record_ids": ["evidence-abc123"]}
            ]
        },
        output_format="json",
    )

    # Obsolete ZIP-renamed prefixes are no longer the runtime export shape.
    with pytest.raises(smoke.SmokeFailure, match="runtime export naming shape"):
        smoke.require_batch_plumbing_payload(
            {
                "001_01_a29946ec6eff91abc3a648349be64860_batch_release_smoke_result_json_json_1_6b19876eca52.json": [
                    {"item": "crb", "evidence_record_ids": ["evidence-abc123"]}
                ]
            },
            output_format="json",
        )

    # Legacy timestamped names are also rejected.
    with pytest.raises(smoke.SmokeFailure, match="runtime export naming shape"):
        smoke.require_batch_plumbing_payload(
            {
                "001_batch_release_smoke_result_json_export_20260607T123456Z.json": [
                    {"item": "crb", "evidence_record_ids": ["evidence-abc123"]}
                ]
            },
            output_format="json",
        )

    # Unparsed (string) artifact fails.
    with pytest.raises(smoke.SmokeFailure, match="parsed JSON"):
        smoke.require_batch_plumbing_payload(
            {"batch_release_smoke_result.txt": '[{"item":"crb","evidence_record_ids":["evidence-abc123"]}]'},
            output_format="json",
        )

    # Rows without an evidence-record reference fail.
    with pytest.raises(smoke.SmokeFailure, match="evidence-record reference"):
        smoke.require_batch_plumbing_payload(
            {
                "batch_release_smoke_result_json_json_1_6b19876eca52_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb_237f04d60ef132a9ef5eb3c77acab378.json": [
                    {"item": "crb", "evidence_record_ids": []}
                ]
            },
            output_format="json",
        )


def test_batch_extraction_flow_preserves_real_extraction_requirements():
    smoke = _load_smoke_module()

    flow = smoke.build_batch_extraction_flow_definition()

    nodes = {node["id"]: node for node in flow["nodes"]}
    task_instructions = nodes["task_input_1"]["data"]["task_instructions"]
    gene_goal = nodes["gene_1"]["data"]["step_goal"]
    formatter_goal = nodes["json_1"]["data"]["step_goal"]
    projection_plan = nodes["json_1"]["data"]["projection_plan"]

    assert flow["version"] == "1.1"
    assert nodes["json_1"]["type"] == "output"
    assert flow["edges"][-1]["role"] == "output_attachment"
    FlowDefinition.model_validate(flow)
    assert "crb/Crumbs" in task_instructions
    assert "record_evidence" in task_instructions
    assert "Do not extract any other genes" in task_instructions
    assert "evidence_record_id" in gene_goal
    assert "batch_extraction_smoke_result" in formatter_goal
    assert "structured flow artifacts" in formatter_goal
    assert "evidence_record_id" in formatter_goal
    assert projection_plan["format"] == "json"
    assert projection_plan["row_source"] == "object"
    assert projection_plan["json_shape"] == "rows"
    assert projection_plan["filters"] == [
        {
            "field_ref": "object.evidence_record_ids",
            "op": "is_not_empty",
        }
    ]
    assert projection_plan["columns"] == [
        {
            "key": "gene",
            "header": "Gene",
            "field_ref": "object.label",
        },
        {
            "key": "evidence_record_ids",
            "header": "Evidence Record IDs",
            "field_ref": "object.evidence_record_ids",
        },
    ]


def test_require_batch_extraction_payload_requires_gene_and_evidence_reference():
    smoke = _load_smoke_module()

    smoke.require_batch_extraction_payload(
        {
            "result.json": [
                {
                    "gene": "crb",
                    "evidence_record_ids": ["0ef4ac66-e782-4f92-b483-9ec99ec7b510"],
                }
            ]
        }
    )

    with pytest.raises(smoke.SmokeFailure, match="crb/Crumbs"):
        smoke.require_batch_extraction_payload({"result.json": [{"gene": "ninaE"}]})

    with pytest.raises(smoke.SmokeFailure, match="evidence record"):
        smoke.require_batch_extraction_payload({"result.json": [{"gene": "crb"}]})

    with pytest.raises(smoke.SmokeFailure, match="parsed JSON"):
        smoke.require_batch_extraction_payload({"result.txt": "crb evidence_record_id"})

    with pytest.raises(smoke.SmokeFailure, match="attach an evidence record"):
        smoke.require_batch_extraction_payload(
            {"result.json": {"note": "crb", "evidence_record_id": "0ef4ac66-e782-4f92-b483-9ec99ec7b510"}}
        )

    with pytest.raises(smoke.SmokeFailure, match="attach an evidence record"):
        smoke.require_batch_extraction_payload(
            {"result.json": {"gene": "crb", "note": "missing evidence_record_id"}}
        )

    with pytest.raises(smoke.SmokeFailure, match="unrelated gene"):
        smoke.require_batch_extraction_payload(
            {
                "result.json": {
                    "genes": [
                        {
                            "gene": "crb",
                            "evidence_record_id": "0ef4ac66-e782-4f92-b483-9ec99ec7b510",
                        },
                        {
                            "gene": "ninaE",
                            "evidence_record_id": "bd2dde8e-5de9-41a0-8d2f-d64c01f84ef4",
                        },
                    ]
                }
            }
        )


def test_run_local_rerank_provider_smoke_reads_nested_evidence(monkeypatch, tmp_path):
    smoke = _load_smoke_module()
    script_path = tmp_path / "rerank_provider_smoke_local.sh"
    script_path.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    evidence_path = tmp_path / "rerank_provider_smoke.json"
    evidence_path.write_text(
        json.dumps(
            {
                "overall_status": "pass",
                "pass_count": 6,
                "fail_count": 0,
                "derived_checks": [{"test_id": "BEDROCK_COHERE_RERANK_BEHAVIOR", "result": "pass"}],
            }
        ),
        encoding="utf-8",
    )

    def _fake_run(cmd, **kwargs):
        del cmd, kwargs
        return SimpleNamespace(
            returncode=0,
            stdout=f"Rerank provider local smoke complete.\nEvidence file: {evidence_path}\n",
            stderr="",
        )

    monkeypatch.setattr(smoke.subprocess, "run", _fake_run)

    summary = smoke.run_local_rerank_provider_smoke(
        script_path=script_path,
        base_url="http://localhost:8000",
    )

    assert summary["overall_status"] == "pass"
    assert summary["evidence_file"] == str(evidence_path)
    assert summary["pass_count"] == 6
    assert summary["fail_count"] == 0


def test_run_local_rerank_provider_smoke_forwards_api_key_in_env(monkeypatch, tmp_path):
    smoke = _load_smoke_module()
    script_path = tmp_path / "rerank_provider_smoke_local.sh"
    script_path.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    evidence_path = tmp_path / "rerank_provider_smoke.json"
    evidence_path.write_text(
        json.dumps({"overall_status": "pass", "pass_count": 1, "fail_count": 0, "derived_checks": []}),
        encoding="utf-8",
    )

    monkeypatch.setenv("KEEP_EXISTING_VAR", "preserved")
    monkeypatch.delenv("TESTING_API_KEY", raising=False)
    captured: dict[str, object] = {}

    def _fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env")
        return SimpleNamespace(
            returncode=0,
            stdout=f"Evidence file: {evidence_path}\n",
            stderr="",
        )

    monkeypatch.setattr(smoke.subprocess, "run", _fake_run)

    smoke.run_local_rerank_provider_smoke(
        script_path=script_path,
        base_url="http://localhost:8000",
        api_key="resolved-admin-key",
    )

    env = captured["env"]
    assert isinstance(env, dict)
    assert env["TESTING_API_KEY"] == "resolved-admin-key"
    assert env["KEEP_EXISTING_VAR"] == "preserved"

    smoke.run_local_rerank_provider_smoke(
        script_path=script_path,
        base_url="http://localhost:8000",
        api_key=None,
    )

    env_without_key = captured["env"]
    assert isinstance(env_without_key, dict)
    assert "TESTING_API_KEY" not in env_without_key
    assert env_without_key["KEEP_EXISTING_VAR"] == "preserved"


def test_run_local_rerank_provider_smoke_rejects_failed_subprocess(monkeypatch, tmp_path):
    smoke = _load_smoke_module()
    script_path = tmp_path / "rerank_provider_smoke_local.sh"
    script_path.write_text("#!/usr/bin/env bash\n", encoding="utf-8")

    def _fake_run(cmd, **kwargs):
        del cmd, kwargs
        return SimpleNamespace(
            returncode=1,
            stdout="Rerank provider local smoke complete.\n",
            stderr="bedrock probe failed",
        )

    monkeypatch.setattr(smoke.subprocess, "run", _fake_run)

    with pytest.raises(smoke.SmokeFailure, match="Local rerank provider smoke failed"):
        smoke.run_local_rerank_provider_smoke(
            script_path=script_path,
            base_url="http://localhost:8000",
        )


def test_ensure_worker_ready_rejects_degraded_auth_even_when_worker_available(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []
    degraded_payload = {
        "status": "degraded",
        "worker_available": True,
        "worker_state": "ready",
        "status_error": "invalid auth mode",
        "error": "invalid auth mode",
    }

    def _fake_http_request(method, url, **kwargs):
        del method, url, kwargs
        return smoke.Response(
            status_code=200,
            body=b'{"status":"degraded"}',
            text='{"status":"degraded"}',
            json_body=degraded_payload,
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    with pytest.raises(smoke.SmokeFailure, match="not release-ready"):
        smoke.ensure_worker_ready(
            base_url="http://example.test",
            headers={},
            wake_timeout_seconds=1.0,
            poll_interval_seconds=0.0,
            checks=checks,
        )

    assert checks
    assert checks[0]["step"] == "pdf_extraction_health_initial"
    assert checks[0]["ok"] is False


def test_ensure_worker_ready_allows_healthy_payload_with_status_error(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []
    healthy_payload = {
        "status": "healthy",
        "worker_available": True,
        "worker_state": "ready",
        "status_error": "status network error",
        "error": None,
    }

    def _fake_http_request(method, url, **kwargs):
        del method, url, kwargs
        return smoke.Response(
            status_code=200,
            body=b'{"status":"healthy"}',
            text='{"status":"healthy"}',
            json_body=healthy_payload,
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    payload = smoke.ensure_worker_ready(
        base_url="http://example.test",
        headers={},
        wake_timeout_seconds=1.0,
        poll_interval_seconds=0.0,
        checks=checks,
    )

    assert payload == healthy_payload
    assert checks[0]["ok"] is True


def test_create_chat_session_posts_assistant_chat_kind(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []
    request_log: dict[str, object] = {}

    def _fake_http_request(method, url, **kwargs):
        request_log["method"] = method
        request_log["url"] = url
        request_log["kwargs"] = kwargs
        return smoke.Response(
            status_code=200,
            body=b'{"session_id":"session-123"}',
            text='{"session_id":"session-123"}',
            json_body={"session_id": "session-123"},
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    session_id = smoke.create_chat_session(
        base_url="http://example.test",
        headers={"X-API-Key": "test-key"},
        checks=checks,
    )

    assert session_id == "session-123"
    assert request_log["method"] == "POST"
    assert request_log["url"] == "http://example.test/api/chat/session"
    assert request_log["kwargs"] == {
        "headers": {"X-API-Key": "test-key"},
        "json_body": {"chat_kind": "assistant_chat"},
        "timeout": 20.0,
    }
    assert checks[-1]["step"] == "chat_session"
    assert checks[-1]["ok"] is True


def test_ask_streaming_chat_question_returns_trace_and_model_summary(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []
    sse_body = (
        'data: {"type":"RUN_STARTED","trace_id":"trace-123","model":"gpt-6.2-sol"}\n'
        "\n"
        'data: {"type":"CHUNK_PROVENANCE","chunk_id":"chunk-1"}\n'
        "\n"
        'data: {"type":"RUN_FINISHED","response":"This paper studies zebrafish development in one concise curator-facing sentence."}\n'
        "\n"
    )

    def _fake_http_request(method, url, **kwargs):
        del method, kwargs
        return _catalog_response(smoke, url) or smoke.Response(
            status_code=200,
            body=sse_body.encode("utf-8"),
            text=sse_body,
            json_body=None,
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    summary = smoke.ask_streaming_chat_question(
        base_url="http://example.test",
        headers={"X-API-Key": "test-key"},
        session_id="session-stream-1",
        message="Summarize the loaded paper.",
        chat_model="gpt-6.2-sol",
        specialist_model="gpt-6.2-sol",
        expected_model=None,
        chat_timeout_seconds=5.0,
        checks=checks,
    )

    assert summary["trace_id"] == "trace-123"
    assert summary["model"] == "gpt-6.2-sol"
    assert "RUN_STARTED" in summary["event_types"]
    assert "RUN_FINISHED" in summary["event_types"]
    assert "zebrafish" in summary["response_preview"].lower()
    assert checks[-1]["step"] == "chat_stream"


def test_ask_streaming_chat_question_accepts_durable_turn_completed(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []
    sse_body = (
        'data: {"type":"RUN_STARTED","trace_id":"trace-456","model":"gpt-6.2-sol"}\n'
        "\n"
        'data: {"type":"CHUNK_PROVENANCE","chunk_id":"chunk-1"}\n'
        "\n"
        'data: {"type":"TEXT_MESSAGE_CONTENT","delta":"crumbs "}\n'
        "\n"
        'data: {"type":"TEXT_MESSAGE_CONTENT","content":"(crb) is the main focus gene."}\n'
        "\n"
        'data: {"type":"turn_completed","trace_id":"trace-456","message":"Chat turn completed."}\n'
        "\n"
    )

    def _fake_http_request(method, url, **kwargs):
        del method, kwargs
        return _catalog_response(smoke, url) or smoke.Response(
            status_code=200,
            body=sse_body.encode("utf-8"),
            text=sse_body,
            json_body=None,
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    summary = smoke.ask_streaming_chat_question(
        base_url="http://example.test",
        headers={"X-API-Key": "test-key"},
        session_id="session-stream-1",
        message="What genes are the focus of the publication?",
        chat_model=None,
        specialist_model=None,
        expected_model="gpt-6.2-sol",
        chat_timeout_seconds=5.0,
        checks=checks,
    )

    assert summary["trace_id"] == "trace-456"
    assert summary["terminal_event"] == "turn_completed"
    assert "RUN_FINISHED" not in summary["event_types"]
    assert "crb" in summary["response_preview"].lower()
    assert checks[-1]["step"] == "chat_stream"


def test_ask_streaming_chat_question_accepts_structured_evidence_summary(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []
    sse_body = (
        'data: {"type":"RUN_STARTED","trace_id":"trace-789","model":"gpt-6.2-sol"}\n'
        "\n"
        'data: {"type":"evidence_summary","evidence_records":[{"record_id":"evidence-1","quote":"Crb organizes the rhabdomere.","chunk_id":"chunk-1"}]}\n'
        "\n"
        'data: {"type":"TEXT_MESSAGE_CONTENT","content":"The paper studies Crumbs-dependent photoreceptor organization."}\n'
        "\n"
        'data: {"type":"turn_completed","trace_id":"trace-789","message":"Chat turn completed."}\n'
        "\n"
    )

    def _fake_http_request(method, url, **kwargs):
        del method, kwargs
        return _catalog_response(smoke, url) or smoke.Response(
            status_code=200,
            body=sse_body.encode("utf-8"),
            text=sse_body,
            json_body=None,
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    summary = smoke.ask_streaming_chat_question(
        base_url="http://example.test",
        headers={"X-API-Key": "test-key"},
        session_id="session-stream-1",
        message="Summarize the loaded paper.",
        chat_model=None,
        specialist_model=None,
        expected_model="gpt-6.2-sol",
        chat_timeout_seconds=5.0,
        checks=checks,
    )

    assert summary["trace_id"] == "trace-789"
    assert "evidence_summary" in summary["event_types"]
    assert "CHUNK_PROVENANCE" not in summary["event_types"]
    assert "crumbs" in summary["response_preview"].lower()
    assert checks[-1]["step"] == "chat_stream"


def test_ask_streaming_chat_question_accepts_nonfatal_validator_warning(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []
    warning_event = {
        "type": "SPECIALIST_ERROR",
        "details": {
            "specialist": "Gene Extraction",
            "reason": "domain_validator_dispatch_error",
            "severity": "warning",
            "fatal": False,
            "error": "Validator dispatch recorded validator_error findings.",
        },
    }
    sse_body = (
        'data: {"type":"RUN_STARTED","trace_id":"trace-warning","model":"gpt-6.2-sol"}\n'
        "\n"
        'data: {"type":"evidence_summary","evidence_records":[{"record_id":"evidence-1","quote":"Crb organizes the rhabdomere.","chunk_id":"chunk-1"}]}\n'
        "\n"
        f"data: {json.dumps(warning_event)}\n"
        "\n"
        'data: {"type":"TEXT_MESSAGE_CONTENT","content":"The paper focuses on crb/Crumbs."}\n'
        "\n"
        'data: {"type":"turn_completed","trace_id":"trace-warning","message":"Chat turn completed."}\n'
        "\n"
    )

    def _fake_http_request(method, url, **kwargs):
        del method, kwargs
        return _catalog_response(smoke, url) or smoke.Response(
            status_code=200,
            body=sse_body.encode("utf-8"),
            text=sse_body,
            json_body=None,
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    summary = smoke.ask_streaming_chat_question(
        base_url="http://example.test",
        headers={"X-API-Key": "test-key"},
        session_id="session-stream-warning",
        message="What genes are the focus of the publication?",
        chat_model=None,
        specialist_model=None,
        expected_model="gpt-6.2-sol",
        chat_timeout_seconds=5.0,
        checks=checks,
    )

    assert summary["trace_id"] == "trace-warning"
    assert summary["nonfatal_error_events"] == [warning_event]
    assert smoke.collect_fatal_error_events([warning_event]) == []
    assert smoke.error_event_is_nonfatal({
        "type": "SPECIALIST_ERROR",
        "details": {"reason": "unexpected_warning", "severity": "warning"},
    }) is False
    assert checks[-1]["payload"]["nonfatal_error_events"] == [warning_event]


def test_ask_streaming_chat_question_rejects_fatal_specialist_error(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []
    fatal_event = {
        "type": "SPECIALIST_ERROR",
        "details": {
            "specialist": "Gene Extraction",
            "reason": "structured_finalization_missing",
            "severity": "error",
            "error": "Gene Extraction did not call mandatory finalization.",
        },
    }
    sse_body = (
        'data: {"type":"RUN_STARTED","trace_id":"trace-fatal","model":"gpt-6.2-sol"}\n'
        "\n"
        'data: {"type":"CHUNK_PROVENANCE","chunk_id":"chunk-1"}\n'
        "\n"
        f"data: {json.dumps(fatal_event)}\n"
        "\n"
        'data: {"type":"TEXT_MESSAGE_CONTENT","content":"The paper focuses on crb/Crumbs."}\n'
        "\n"
        'data: {"type":"turn_completed","trace_id":"trace-fatal","message":"Chat turn completed."}\n'
        "\n"
    )

    def _fake_http_request(method, url, **kwargs):
        del method, kwargs
        return _catalog_response(smoke, url) or smoke.Response(
            status_code=200,
            body=sse_body.encode("utf-8"),
            text=sse_body,
            json_body=None,
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    with pytest.raises(smoke.SmokeFailure, match="fatal error events"):
        smoke.ask_streaming_chat_question(
            base_url="http://example.test",
            headers={"X-API-Key": "test-key"},
            session_id="session-stream-fatal",
            message="What genes are the focus of the publication?",
            chat_model=None,
            specialist_model=None,
            expected_model="gpt-6.2-sol",
            chat_timeout_seconds=5.0,
            checks=checks,
        )


def test_execute_flow_accepts_nonfatal_validator_warning(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []
    warning_event = {
        "type": "SPECIALIST_ERROR",
        "details": {
            "specialist": "Gene Extraction",
            "reason": "domain_validator_dispatch_error",
            "severity": "warning",
            "fatal": False,
            "error": "Validator dispatch recorded validator_error findings.",
        },
    }
    sse_body = (
        'data: {"type":"FLOW_STARTED","flow_id":"flow-1"}\n'
        "\n"
        'data: {"type":"RUN_STARTED","trace_id":"trace-flow","model":"gpt-6.2-sol"}\n'
        "\n"
        f"data: {json.dumps(warning_event)}\n"
        "\n"
        'data: {"type":"FLOW_STEP_EVIDENCE","evidence_count":1}\n'
        "\n"
        'data: {"type":"TEXT_MESSAGE_CONTENT","content":"Extracted crb with one evidence record."}\n'
        "\n"
        'data: {"type":"FLOW_FINISHED","status":"completed","flow_run_id":"run-1","total_evidence_records":1}\n'
        "\n"
    )

    def _fake_http_request(method, url, **kwargs):
        del method, kwargs
        return _catalog_response(smoke, url) or smoke.Response(
            status_code=200,
            body=sse_body.encode("utf-8"),
            text=sse_body,
            json_body=None,
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    summary = smoke.execute_flow(
        base_url="http://example.test",
        headers={"X-API-Key": "test-key"},
        flow_id="flow-1",
        document_id="doc-1",
        user_query="Extract crb.",
        flow_timeout_seconds=5.0,
        checks=checks,
    )

    assert summary["flow_run_id"] == "run-1"
    assert summary["total_evidence_records"] == 1
    assert summary["nonfatal_error_events"] == [warning_event]
    assert checks[-1]["step"] == "execute_flow"
    assert checks[-1]["payload"]["nonfatal_error_events"] == [warning_event]


@pytest.mark.parametrize(
    "completion,status,evidence_count,error",
    [
        ({"type": "TEXT_MESSAGE_CONTENT", "content": " "}, "completed", 1, "visible text"),
        ({"type": "RUN_FINISHED", "response": "old contract"}, "completed", 1, "visible completion text"),
        ({"type": "TEXT_MESSAGE_CONTENT", "content": "result"}, "failed", 1, "did not complete successfully"),
        ({"type": "TEXT_MESSAGE_CONTENT", "content": "result"}, "completed", 0, "without persisted evidence"),
    ],
)
def test_execute_flow_rejects_invalid_visible_completion(monkeypatch, completion, status, evidence_count, error):
    smoke = _load_smoke_module()
    events = [
        {"type": "FLOW_STARTED", "flow_id": "flow-1"},
        {"type": "RUN_STARTED", "trace_id": "trace-flow"},
        {"type": "FLOW_STEP_EVIDENCE", "evidence_count": evidence_count},
        completion,
        {"type": "FLOW_FINISHED", "status": status, "flow_run_id": "run-1", "total_evidence_records": evidence_count},
    ]
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    monkeypatch.setattr(smoke, "http_request", lambda *args, **kwargs: smoke.Response(
        status_code=200, body=body.encode(), text=body, json_body=None))
    with pytest.raises(smoke.SmokeFailure, match=error):
        smoke.execute_flow(base_url="http://example.test", headers={}, flow_id="flow-1",
            document_id="doc-1", user_query="Extract crb.", flow_timeout_seconds=5, checks=[])


def test_execute_flow_rejects_fatal_specialist_error(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []
    fatal_event = {
        "type": "SPECIALIST_ERROR",
        "details": {
            "specialist": "Gene Extraction",
            "reason": "structured_finalization_missing",
            "severity": "error",
            "error": "Gene Extraction did not call mandatory finalization.",
        },
    }
    sse_body = (
        'data: {"type":"FLOW_STARTED","flow_id":"flow-1"}\n'
        "\n"
        'data: {"type":"RUN_STARTED","trace_id":"trace-flow","model":"gpt-6.2-sol"}\n'
        "\n"
        f"data: {json.dumps(fatal_event)}\n"
        "\n"
        'data: {"type":"FLOW_STEP_EVIDENCE","evidence_count":1}\n'
        "\n"
        'data: {"type":"TEXT_MESSAGE_CONTENT","content":"Extracted crb with one evidence record."}\n'
        "\n"
        'data: {"type":"FLOW_FINISHED","status":"completed","flow_run_id":"run-1","total_evidence_records":1}\n'
        "\n"
    )

    def _fake_http_request(method, url, **kwargs):
        del method, kwargs
        return _catalog_response(smoke, url) or smoke.Response(
            status_code=200,
            body=sse_body.encode("utf-8"),
            text=sse_body,
            json_body=None,
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    with pytest.raises(smoke.SmokeFailure, match="fatal error events"):
        smoke.execute_flow(
            base_url="http://example.test",
            headers={"X-API-Key": "test-key"},
            flow_id="flow-1",
            document_id="doc-1",
            user_query="Extract crb.",
            flow_timeout_seconds=5.0,
            checks=checks,
        )


def test_ask_streaming_chat_question_rejects_weak_evidence_summary(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []
    sse_body = (
        'data: {"type":"RUN_STARTED","trace_id":"trace-weak","model":"gpt-6.2-sol"}\n'
        "\n"
        'data: {"type":"evidence_summary","evidence_records":[{"record_id":"evidence-1"}]}\n'
        "\n"
        'data: {"type":"TEXT_MESSAGE_CONTENT","content":"The paper studies Crumbs-dependent photoreceptor organization."}\n'
        "\n"
        'data: {"type":"turn_completed","trace_id":"trace-weak","message":"Chat turn completed."}\n'
        "\n"
    )

    def _fake_http_request(method, url, **kwargs):
        del method, kwargs
        return _catalog_response(smoke, url) or smoke.Response(
            status_code=200,
            body=sse_body.encode("utf-8"),
            text=sse_body,
            json_body=None,
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    with pytest.raises(smoke.SmokeFailure, match="document grounding"):
        smoke.ask_streaming_chat_question(
            base_url="http://example.test",
            headers={"X-API-Key": "test-key"},
            session_id="session-stream-weak",
            message="Summarize the loaded paper.",
            chat_model=None,
            specialist_model=None,
            expected_model="gpt-6.2-sol",
            chat_timeout_seconds=5.0,
            checks=checks,
        )


def test_ask_streaming_chat_question_rejects_missing_trace_id(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []
    sse_body = (
        'data: {"type":"RUN_STARTED","model":"gpt-6.2-sol"}\n'
        "\n"
        'data: {"type":"CHUNK_PROVENANCE","chunk_id":"chunk-1"}\n'
        "\n"
        'data: {"type":"RUN_FINISHED","response":"This paper studies zebrafish development in one concise curator-facing sentence."}\n'
        "\n"
    )

    def _fake_http_request(method, url, **kwargs):
        del method, kwargs
        return _catalog_response(smoke, url) or smoke.Response(
            status_code=200,
            body=sse_body.encode("utf-8"),
            text=sse_body,
            json_body=None,
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    with pytest.raises(smoke.SmokeFailure, match="trace_id"):
        smoke.ask_streaming_chat_question(
            base_url="http://example.test",
            headers={"X-API-Key": "test-key"},
            session_id="session-stream-2",
            message="Summarize the loaded paper.",
            chat_model="gpt-6.2-sol",
            specialist_model="gpt-6.2-sol",
            expected_model=None,
            chat_timeout_seconds=5.0,
            checks=checks,
        )


def test_ask_chat_question_omits_model_overrides_when_not_requested(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []
    captured = {}

    def _fake_http_request(method, url, **kwargs):
        del method, url
        captured.update(kwargs)
        return smoke.Response(
            status_code=200,
            body=b'{"response":"crb is the focus gene"}',
            text='{"response":"crb is the focus gene"}',
            json_body={"response": "crb is the focus gene", "session_id": "session-defaults"},
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    answer = smoke.ask_chat_question(
        base_url="http://example.test",
        headers={"X-API-Key": "test-key"},
        session_id="session-defaults",
        message="What genes are the focus of the publication?",
        chat_model=None,
        specialist_model=None,
        chat_timeout_seconds=5.0,
        checks=checks,
    )

    assert answer == "crb is the focus gene"
    assert captured["json_body"] == {
        "message": "What genes are the focus of the publication?",
        "session_id": "session-defaults",
    }


def test_ask_streaming_chat_question_can_validate_runtime_default_model_without_request_override(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []
    captured = {}
    sse_body = (
        'data: {"type":"RUN_STARTED","trace_id":"trace-runtime","model":"gpt-6.2-sol"}\n'
        "\n"
        'data: {"type":"CHUNK_PROVENANCE","chunk_id":"chunk-1"}\n'
        "\n"
        'data: {"type":"RUN_FINISHED","response":"crumbs (crb) is the main focus gene."}\n'
        "\n"
    )

    def _fake_http_request(method, url, **kwargs):
        del method, url
        captured.update(kwargs)
        return smoke.Response(
            status_code=200,
            body=sse_body.encode("utf-8"),
            text=sse_body,
            json_body=None,
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    summary = smoke.ask_streaming_chat_question(
        base_url="http://example.test",
        headers={"X-API-Key": "test-key"},
        session_id="session-stream-runtime-defaults",
        message="What genes are the focus of the publication?",
        chat_model=None,
        specialist_model=None,
        expected_model="gpt-6.2-sol",
        chat_timeout_seconds=5.0,
        checks=checks,
    )

    assert captured["json_body"] == {
        "message": "What genes are the focus of the publication?",
        "session_id": "session-stream-runtime-defaults",
    }
    assert summary["trace_id"] == "trace-runtime"
    assert summary["model"] == "gpt-6.2-sol"
    assert "crb" in summary["response_preview"].lower()


def _execution_receipt():
    return {
        "agent_id": "00000000-0000-0000-0000-000000000001",
        "agent_key": "ca_test_agent",
        "agent_revision_id": "00000000-0000-0000-0000-000000000002",
        "revision": 1,
        "fingerprint": "sha256:" + "a" * 64,
        "output_contract": {"output_state": "none"},
    }


@pytest.mark.parametrize("wrong_agent", [False, True])
def test_create_smoke_agent_reads_exact_created_revision(monkeypatch, wrong_agent):
    smoke = _load_smoke_module()
    receipt = _execution_receipt()
    created = {"id": receipt["agent_id"], "agent_id": receipt["agent_key"], "name": "Smoke",
               "execution_revision_id": receipt["agent_revision_id"]}
    revision = {"id": receipt["agent_revision_id"], "agent_id": "wrong" if wrong_agent else receipt["agent_id"],
                "revision": 1, "fingerprint": receipt["fingerprint"], "snapshot": {"output_contract": receipt["output_contract"]}}
    calls = []
    def request(method, url, **kwargs):
        calls.append((method, url))
        if method == "POST":
            posted.append(kwargs["json_body"])
        return _catalog_response(smoke, url) or SimpleNamespace(
            status_code=201 if method == "POST" else 200,
            json_body=created if method == "POST" else revision, text="fixture")
    posted = []
    monkeypatch.setattr(smoke, "http_request", request)
    created_agent = smoke.create_custom_agent(base_url="http://fixture", headers={}, model_id="gpt-6.2-sol", checks=[])
    assert posted[0]["model_reasoning"] == "medium"
    if wrong_agent:
        with pytest.raises(smoke.SmokeFailure, match="does not match"):
            smoke.read_custom_agent_receipt(base_url="http://fixture", headers={}, custom_agent=created_agent)
    else:
        assert smoke.read_custom_agent_receipt(base_url="http://fixture", headers={}, custom_agent=created_agent) == receipt
    assert calls[-1] == ("GET", f"http://fixture/api/agent-studio/custom-agents/{receipt['agent_id']}/execution-revisions/{receipt['agent_revision_id']}")


def test_revision_read_failure_still_cleans_up_created_smoke_agent(monkeypatch):
    smoke = _load_smoke_module()
    args = smoke.parse_args(["--base-url", "http://fixture", "--skip-chat", "--skip-workspace",
                             "--skip-batch", "--skip-sdk-pin-check", "--skip-provider-health",
                             "--skip-user-info", "--allow-dev-mode-fallback"])
    monkeypatch.setattr(smoke, "resolve_auth_context", lambda *_: SimpleNamespace(
        evidence={}, used_api_key_auth=False, expected_auth_sub=None, expected_email=None,
        headers={}, expected_provider_groups=(), mode="dev-mode"))
    monkeypatch.setattr(smoke, "resolve_sample_pdf", lambda *_: Path(__file__))
    monkeypatch.setattr(smoke, "ensure_worker_ready", lambda **_: None)
    monkeypatch.setattr(smoke, "upload_pdf", lambda **_: ("existing-fixture", False))
    monkeypatch.setattr(smoke, "wait_for_processing_complete", lambda **_: {"chunk_count": 1})
    monkeypatch.setattr(smoke, "fetch_chunks", lambda **_: {"pagination": {"total_items": 1}})
    monkeypatch.setattr(smoke, "fetch_download_info", lambda **_: {"pdf_available": True})
    monkeypatch.setattr(smoke, "select_primary_text_artifact", lambda *_: ("source_markdown", False))
    monkeypatch.setattr(smoke, "download_document_artifact", lambda **_: {})
    receipt = _execution_receipt()
    def request(method, url, **kwargs):
        if method == "POST":
            return SimpleNamespace(status_code=201, text="created", json_body={
                "id": receipt["agent_id"], "agent_id": receipt["agent_key"], "name": "Smoke",
                "execution_revision_id": receipt["agent_revision_id"]})
        return _catalog_response(smoke, url) or SimpleNamespace(
            status_code=200 if url.endswith("/health") else 503, json_body={}, text="fixture")
    monkeypatch.setattr(smoke, "http_request", request)
    cleaned = []
    monkeypatch.setattr(smoke, "cleanup_custom_agent", lambda **kwargs: cleaned.append(kwargs["custom_agent_id"]))
    result = smoke.run(args)
    assert result["overall_status"] == "fail"
    assert "Executable revision read failed: 503" in result["error"]
    assert cleaned == [receipt["agent_id"]]


def test_build_flow_definition_keeps_release_smoke_flow_narrow():
    smoke = _load_smoke_module()

    flow_definition = smoke.build_flow_definition(
        agent_id="ca_test_agent",
        agent_name="Test Agent",
        execution_receipt=_execution_receipt(),
    )

    task_instructions = flow_definition["nodes"][0]["data"]["task_instructions"]
    step_goal = flow_definition["nodes"][1]["data"]["step_goal"]

    assert flow_definition["version"] == "1.1"
    assert flow_definition["nodes"][1]["data"]["execution_receipt"] == _execution_receipt()
    assert flow_definition["nodes"][1]["data"]["agent_revision_id"] == _execution_receipt()["agent_revision_id"]
    FlowDefinition.model_validate(flow_definition)
    assert "exactly one" in smoke.DEFAULT_FLOW_QUERY
    assert "crb/Crumbs" in smoke.DEFAULT_FLOW_QUERY
    assert "evidence record" in smoke.DEFAULT_FLOW_QUERY
    assert "Do not extract any other genes" in task_instructions
    assert "evidence_record_id" in task_instructions
    assert "evidence_record_id" in step_goal


def test_workspace_prep_chat_message_requires_extraction_before_prep():
    smoke = _load_smoke_module()

    message = smoke.DEFAULT_WORKSPACE_PREP_CHAT_MESSAGE

    assert "Extract exactly one" in message
    assert "crb/Crumbs" in message
    assert "record_evidence" in message
    assert "evidence_record_id" in message
    assert message != smoke.DEFAULT_CHAT_MESSAGE
    assert message != smoke.DEFAULT_STREAM_CHAT_MESSAGE


def test_require_safe_fixture_deletion_principal_rejects_non_test_user():
    smoke = _load_smoke_module()

    with pytest.raises(smoke.SmokeFailure, match="dedicated test/smoke principal"):
        smoke.require_safe_fixture_deletion_principal(
            {
                "auth_sub": "auth0|curator-prod-user",
                "sub": "auth0|curator-prod-user",
                "email": "curator@example.org",
                "user_id": "42",
            }
        )


def test_require_text_contains_any_snippet_accepts_focus_gene_answer():
    smoke = _load_smoke_module()

    smoke.require_text_contains_any_snippet(
        "The publication is mainly focused on crumbs (crb) in Drosophila photoreceptors.",
        snippets=("crb", "crumbs"),
        context="focus gene answer",
        raw_details="focus gene answer",
    )


def test_require_model_looks_expected_rejects_generic_object_repr():
    smoke = _load_smoke_module()

    with pytest.raises(smoke.SmokeFailure, match="did not match"):
        smoke.require_model_looks_expected(
            "<object object at 0x1234>",
            expected_model="gpt-6.2-sol",
            context="Streaming chat RUN_STARTED",
        )


def test_apply_cleanup_failures_to_evidence_marks_pass_run_failed():
    smoke = _load_smoke_module()
    evidence = {
        "overall_status": "pass",
        "checks": [
            {"step": "health", "ok": True},
            {"step": "cleanup_document_exception:doc-1", "ok": False, "status_code": 500},
        ],
    }

    smoke.apply_cleanup_failures_to_evidence(evidence)

    assert evidence["overall_status"] == "fail"
    assert evidence["cleanup_failures"] == [
        {"step": "cleanup_document_exception:doc-1", "ok": False, "status_code": 500}
    ]
    assert "cleanup_document_exception:doc-1" in evidence["error"]


def test_require_safe_fixture_deletion_principal_allows_dedicated_test_user():
    smoke = _load_smoke_module()

    smoke.require_safe_fixture_deletion_principal(
        {
            "auth_sub": "api-key-testuser",
            "sub": "api-key-testuser",
            "email": "smoke-test@example.org",
            "user_id": "test-user-42",
        }
    )


def test_resolve_secondary_pdf_rejects_explicit_same_content_copy(tmp_path):
    smoke = _load_smoke_module()
    primary = (tmp_path / "primary.pdf").resolve()
    duplicate = (tmp_path / "duplicate.pdf").resolve()
    primary.write_bytes(b"same-pdf-bytes")
    duplicate.write_bytes(b"same-pdf-bytes")

    with pytest.raises(smoke.SmokeFailure, match="differ in content"):
        smoke.resolve_secondary_pdf(primary, str(duplicate))


def test_resolve_secondary_pdf_skips_same_content_candidates(tmp_path, monkeypatch):
    smoke = _load_smoke_module()
    primary = (tmp_path / "sample_fly_publication.pdf").resolve()
    duplicate = (tmp_path / "copy_of_sample_fly_publication.pdf").resolve()
    distinct = (tmp_path / "micropub-biology-001725.pdf").resolve()
    primary.write_bytes(b"same-pdf-bytes")
    duplicate.write_bytes(b"same-pdf-bytes")
    distinct.write_bytes(b"different-pdf-bytes")

    monkeypatch.setattr(
        smoke,
        "build_default_fixture_candidates",
        lambda: [primary, duplicate, distinct],
    )

    assert smoke.resolve_secondary_pdf(primary, None) == distinct


def test_check_workspace_bootstrap_availability_requires_eligibility(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []

    def _fake_http_request(method, url, **kwargs):
        del method, url, kwargs
        return smoke.Response(
            status_code=200,
            body=b'{"eligible":false}',
            text='{"eligible":false}',
            json_body={"eligible": False},
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    with pytest.raises(smoke.SmokeFailure, match="not eligible"):
        smoke.check_workspace_bootstrap_availability(
            base_url="http://example.test",
            headers={"X-API-Key": "test-key"},
            document_id="doc-1",
            flow_run_id="flow-1",
            adapter_key="gene",
            checks=checks,
        )


def test_fetch_workspace_payload_accepts_entity_tags(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []

    def _fake_http_request(method, url, **kwargs):
        del method, url, kwargs
        payload = {
            "workspace": {
                "session": {"session_id": "session-1"},
                "candidates": [
                    {"candidate_id": "cand-1", "adapter_key": "gene"},
                ],
                "entity_tags": [
                    {"tag_id": "cand-1", "entity_name": "crb"},
                ],
                "active_candidate_id": "cand-1",
            }
        }
        return smoke.Response(
            status_code=200,
            body=b"{}",
            text="{}",
            json_body=payload,
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    payload = smoke.fetch_workspace_payload(
        base_url="http://example.test",
        headers={"X-API-Key": "test-key"},
        session_id="session-1",
        checks=checks,
    )

    assert payload["workspace"]["session"]["session_id"] == "session-1"
    assert checks[-1]["step"] == "workspace_fetch"
    assert checks[-1]["payload"]["candidate_count"] == 1
    assert checks[-1]["payload"]["entity_tag_count"] == 1
    assert checks[-1]["payload"]["domain_envelope_projection_backed"] is False


def test_fetch_workspace_payload_accepts_domain_envelope_projection_without_entity_tags(monkeypatch):
    smoke = _load_smoke_module()
    checks: list[dict] = []

    def _fake_http_request(method, url, **kwargs):
        del method, url, kwargs
        payload = {
            "workspace": {
                "session": {"session_id": "session-1"},
                "candidates": [
                    {
                        "candidate_id": "cand-1",
                        "adapter_key": "gene",
                        "projection_ref": {
                            "envelope_id": "env-1",
                            "object_id": "gene-1",
                        },
                    },
                ],
                "entity_tags": [],
                "validation_summary_projections": [
                    {
                        "envelope_id": "env-1",
                        "object_id": "gene-1",
                        "status": "resolved",
                    }
                ],
                "active_candidate_id": "cand-1",
            }
        }
        return smoke.Response(
            status_code=200,
            body=b"{}",
            text="{}",
            json_body=payload,
        )

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)

    payload = smoke.fetch_workspace_payload(
        base_url="http://example.test",
        headers={"X-API-Key": "test-key"},
        session_id="session-1",
        checks=checks,
    )

    assert payload["workspace"]["session"]["session_id"] == "session-1"
    assert checks[-1]["step"] == "workspace_fetch"
    assert checks[-1]["payload"]["candidate_count"] == 1
    assert checks[-1]["payload"]["entity_tag_count"] == 0
    assert checks[-1]["payload"]["domain_envelope_projection_backed"] is True


def test_explicit_chat_model_overrides_use_catalog_reasoning_not_minimal(monkeypatch):
    smoke = _load_smoke_module()
    captured = {}

    def _fake_http_request(method, url, **kwargs):
        catalog = _catalog_response(smoke, url)
        if catalog:
            return catalog
        captured.update(kwargs["json_body"])
        return smoke.Response(status_code=200, body=b"{}", text="ok",
                              json_body={"response": "crb is the focus gene", "session_id": "s1"})

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)
    smoke.ask_chat_question(
        base_url="http://example.test", headers={}, session_id="s1", message="Focus?",
        chat_model="gpt-6.2-astra", specialist_model="gpt-6.2-sol",
        chat_timeout_seconds=5.0, checks=[],
    )

    assert captured["supervisor_reasoning"] == "low"
    assert captured["specialist_reasoning"] == "medium"
    assert "minimal" not in captured.values()


def test_explicit_model_missing_from_catalog_fails_before_chat(monkeypatch):
    smoke = _load_smoke_module()
    urls = []

    def _fake_http_request(method, url, **kwargs):
        urls.append(url)
        return _catalog_response(smoke, url) or pytest.fail("chat must not be sent")

    monkeypatch.setattr(smoke, "http_request", _fake_http_request)
    with pytest.raises(smoke.SmokeFailure, match="not in the backend model catalog"):
        smoke.ask_streaming_chat_question(
            base_url="http://example.test", headers={}, session_id="s2", message="Focus?",
            chat_model="gpt-5.6-sol", specialist_model=None, expected_model=None,
            chat_timeout_seconds=5.0, checks=[],
        )
    assert urls == ["http://example.test/api/agent-studio/models"]


@pytest.mark.parametrize("output_format", ["json", "csv", "tsv"])
def test_batch_plumbing_accepts_storage_generated_versioned_names(tmp_path, output_format):
    import csv
    import io
    from src.lib.file_outputs.storage import FileOutputStorageService

    rows = [{"item": "crb", "evidence_record_ids": "evidence-abc123"}]
    if output_format == "json":
        content = json.dumps(rows)
    else:
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=list(rows[0]),
                                delimiter="," if output_format == "csv" else "\t")
        writer.writeheader()
        writer.writerows(rows)
        content = output.getvalue()
    path, _, _, _ = FileOutputStorageService(base_path=tmp_path).save_output(
        trace_id="a" * 32,
        session_id="batch-smoke-storage-contract",
        content=content,
        file_type=output_format,
        descriptor=f"batch_release_smoke_result_{output_format}_{output_format}_1_6b19876eca52",
        stable_filename=True,
        content_version="b" * 64,
    )
    if output_format == "json":
        parsed = json.loads(path.read_text())
    else:
        parsed = list(csv.DictReader(io.StringIO(path.read_text()),
                                    delimiter="," if output_format == "csv" else "\t"))
    _load_smoke_module().require_batch_plumbing_payload({path.name: parsed}, output_format=output_format)


@pytest.mark.parametrize("suffix", [
    "a" * 32,  # Old filename: missing content version.
    "b" * 63 + "_" + "a" * 32,
    "b" * 65 + "_" + "a" * 32,
    "B" * 64 + "_" + "a" * 32,
    "g" * 64 + "_" + "a" * 32,
    "b" * 64 + "_" + "a" * 31,
    "b" * 64 + "_" + "a" * 33,
    "b" * 64 + "_" + "a" * 32 + "_extra",
])
def test_batch_plumbing_rejects_malformed_versioned_names(suffix):
    smoke = _load_smoke_module()
    name = f"batch_release_smoke_result_json_json_1_6b19876eca52_{suffix}.json"
    with pytest.raises(smoke.SmokeFailure, match="runtime export naming shape"):
        smoke.require_batch_plumbing_payload(
            {name: [{"item": "crb", "evidence_record_ids": ["evidence-abc123"]}]},
            output_format="json",
        )


def test_batch_plumbing_rejects_one_invalid_name_among_valid_artifacts():
    smoke = _load_smoke_module()
    rows = [{"item": "crb", "evidence_record_ids": ["evidence-abc123"]}]
    prefix = "batch_release_smoke_result_json_json_1_6b19876eca52_"
    with pytest.raises(smoke.SmokeFailure, match="runtime export naming shape"):
        smoke.require_batch_plumbing_payload(
            {prefix + "b" * 64 + "_" + "a" * 32 + ".json": rows,
             prefix + "a" * 32 + ".json": rows}, output_format="json",
        )


def test_expected_models_resolve_through_the_backend_catalog(monkeypatch):
    """ALL-1708: a configured id the catalog has replaced is expected as its current entry,
    so a model version move does not break the release smoke."""
    smoke = _load_smoke_module()
    monkeypatch.setattr(smoke, "http_request", lambda method, url, **kwargs: _catalog_response(smoke, url))
    current = [smoke.catalog_current_model_id(base_url="http://example.test", headers={}, model_id=model)
               for model in ("gpt-6.1-sol", "gpt-6-astra", "gpt-6.2-sol")]
    assert current == ["gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.2-sol"]
    assert smoke.catalog_default_reasoning(base_url="http://example.test", headers={}, model_id="gpt-6-astra") == "low"
