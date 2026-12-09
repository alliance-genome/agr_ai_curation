from __future__ import annotations

import http.server
import importlib.util
import json
import stat
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest


def _load_smoke_module():
    repo_root = Path(__file__).resolve().parents[4]
    module_path = repo_root / "scripts" / "testing" / "abc_topic_entity_tag_write_smoke.py"
    spec = importlib.util.spec_from_file_location("abc_topic_entity_tag_write_smoke", module_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _response(smoke, status_code: int, payload: Any = None, text: str | None = None):
    if text is None:
        if payload is None:
            text = ""
        else:
            text = json.dumps(payload)
    body = text.encode("utf-8")
    return smoke.dev_smoke.Response(
        status_code=status_code,
        body=body,
        text=text,
        json_body=payload,
    )


def _base_config(smoke, **overrides: Any):
    defaults: dict[str, Any] = {
        "base_url": "https://stage-literature-rest.alliancegenome.org",
        "timeout_seconds": 20.0,
        "aws_cli_timeout_seconds": 30.0,
        "error_text_limit": 500,
        "reference": "AGRKB:101000001304281",
        "mod": "ZFIN",
        "topic": "ATP:0000041",
        "cross_mod": "WB",
        "check_cross_mod": True,
        "id_token": "unit-test-token",
        "aws_profile": None,
        "aws_region": "us-east-1",
        "user_pool_id": "us-east-1_d3eK6SYpI",
        "client_id": "test-cognito-client-id",
        "client_secret": None,
        "curator_username": None,
        "curator_password": None,
    }
    defaults.update(overrides)
    return smoke.TopicEntityTagWriteSmokeConfig(**defaults)


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://literature-rest.alliancegenome.org",
        "https://literature-rest.alliancegenome.org/",
        "http://literature-rest.alliancegenome.org",
        "http://stage-literature-rest.alliancegenome.org",
        "https://prod-literature-rest.alliancegenome.org",
        "https://example.com",
        "https://stage-literature-rest.alliancegenome.org.evil.com",
        "https://stage-literature-rest.alliancegenome.org@literature-rest.alliancegenome.org",
        "https://stage-.alliancegenome.org",
        "https://stage-literature-rest.alliancegenome.org?foo=bar",
        "https://stage-literature-rest.alliancegenome.org?",
        "https://stage-literature-rest.alliancegenome.org#",
        "http://localhost:abc",
        "http://localhost:99999",
        "ftp://localhost:8000",
        "",
        "not-a-url",
    ],
)
def test_validate_stage_base_url_rejects_production_non_tls_and_external_hosts(bad_url: str):
    smoke = _load_smoke_module()
    with pytest.raises(smoke.TopicEntityTagWriteSmokeFailure):
        smoke.validate_stage_base_url(bad_url)


def test_run_smoke_does_not_leak_unvalidated_userinfo_base_url_in_summary():
    smoke = _load_smoke_module()
    embedded_user = "unit-user"
    embedded_val = "unit-pass"
    bad_url = (
        f"https://{embedded_user}:{embedded_val}"
        "@stage-literature-rest.alliancegenome.org"
    )
    config = _base_config(smoke, base_url=bad_url)
    auth_calls: list[str] = []

    def token_provider(cfg):
        auth_calls.append(cfg.base_url)
        raise AssertionError("Token provider must not be called for invalid URL")

    result = smoke.run_smoke(config, token_provider=token_provider)

    assert result.exit_code == 1
    assert result.summary["overall_status"] == "fail"
    assert result.summary["base_url"] is None
    assert auth_calls == []
    serialized = json.dumps(result.summary)
    assert embedded_user not in serialized
    assert embedded_val not in serialized


@pytest.mark.parametrize("redirect_status", [301, 302, 307])
def test_stage_http_request_refuses_redirects_to_production_and_never_forwards_auth(
    redirect_status: int,
):
    smoke = _load_smoke_module()
    received_paths: list[str] = []

    class RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            received_paths.append(self.path)
            self.send_response(redirect_status)
            self.send_header(
                "Location",
                "https://literature-rest.alliancegenome.org/topic_entity_tag/validate",
            )
            self.end_headers()

        def log_message(self, format, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(smoke.TopicEntityTagWriteSmokeFailure, match="redirect"):
            smoke.stage_http_request(
                "POST",
                f"http://127.0.0.1:{port}/topic_entity_tag/validate",
                headers={"Authorization": "Bearer unit-bearer-token"},
                json_body={"reference_curie": "AGRKB:101000001304281"},
                timeout=5.0,
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    assert received_paths == ["/topic_entity_tag/validate"]


def test_stage_http_request_refuses_non_stage_origin_before_network_call():
    smoke = _load_smoke_module()
    with pytest.raises(smoke.TopicEntityTagWriteSmokeFailure, match="non-stage"):
        smoke.stage_http_request(
            "GET",
            "https://literature-rest.alliancegenome.org/reference/AGRKB:101000001304281",
            timeout=1.0,
        )


def test_redact_summary_recursively_handles_secrets_with_quotes_and_backslashes():
    smoke = _load_smoke_module()
    tricky_value = 'unit"val\\slash\nand-quote'
    summary = {
        "error": {"message": f"failed with {tricky_value} inside"},
        "steps": [{"detail": f"nested {tricky_value}", "ok": False, "count": 2}],
    }
    redacted = smoke._redact_summary(summary, (tricky_value,))

    assert redacted["error"]["message"] == "failed with <redacted> inside"
    assert redacted["steps"][0]["detail"] == "nested <redacted>"
    assert redacted["steps"][0]["ok"] is False
    assert redacted["steps"][0]["count"] == 2
    assert tricky_value not in json.dumps(redacted)


@pytest.mark.parametrize(
    ("valid_url", "expected"),
    [
        (
            "https://stage-literature-rest.alliancegenome.org",
            "https://stage-literature-rest.alliancegenome.org",
        ),
        (
            "https://stage-literature-rest.alliancegenome.org/",
            "https://stage-literature-rest.alliancegenome.org",
        ),
        (
            "https://stage-blue.alliancegenome.org",
            "https://stage-blue.alliancegenome.org",
        ),
        ("http://localhost:8000", "http://localhost:8000"),
        ("http://127.0.0.1:8080/", "http://127.0.0.1:8080"),
        ("https://localhost:8443", "https://localhost:8443"),
    ],
)
def test_validate_stage_base_url_accepts_stage_and_local_hosts(valid_url: str, expected: str):
    smoke = _load_smoke_module()
    assert smoke.validate_stage_base_url(valid_url) == expected


def test_run_smoke_refuses_production_url_before_any_auth_or_http_call():
    smoke = _load_smoke_module()
    config = _base_config(smoke, base_url="https://literature-rest.alliancegenome.org")
    http_calls: list[tuple[str, str]] = []
    auth_calls: list[str] = []

    def requester(method, url, **kwargs):
        http_calls.append((method, url))
        raise AssertionError("HTTP requester must not be called for production URL")

    def token_provider(cfg):
        auth_calls.append(cfg.base_url)
        raise AssertionError("Token provider must not be called for production URL")

    result = smoke.run_smoke(
        config,
        requester=requester,
        token_provider=token_provider,
    )

    assert result.exit_code == 1
    assert result.summary["overall_status"] == "fail"
    assert result.summary["base_url"] is None
    assert http_calls == []
    assert auth_calls == []
    assert "non-stage" in result.summary["error"]["message"].lower()


def test_build_validate_payload_omits_all_forbidden_fields():
    smoke = _load_smoke_module()
    payload = smoke.build_validate_payload(
        reference_curie="AGRKB:101000001304281",
        topic="ATP:0000041",
        mod_abbreviation="ZFIN",
        negated=True,
        note="test note",
    )

    assert set(payload.keys()) == {
        "reference_curie",
        "topic",
        "mod_abbreviation",
        "negated",
        "note",
    }
    for forbidden in (
        "data_context",
        "created_by",
        "updated_by",
        "rationale",
        "confidence_level",
        "confidence_score",
    ):
        assert forbidden not in payload


def test_run_smoke_happy_path_full_lifecycle_and_redaction():
    smoke = _load_smoke_module()
    test_token = "unit-id-token-value"
    config = _base_config(smoke, id_token=test_token)
    calls: list[dict[str, Any]] = []
    tag_state: dict[str, Any] = {}
    tag_id = 987654

    def requester(method, url, **kwargs):
        calls.append({"method": method, "url": url, "kwargs": kwargs})
        headers = kwargs.get("headers") or {}
        assert headers["Authorization"] == f"Bearer {test_token}"
        assert kwargs["timeout"] == config.timeout_seconds

        if method == "GET" and url == f"{config.base_url}/reference/{config.reference}":
            return _response(
                smoke,
                200,
                {
                    "curie": config.reference,
                    "mod_corpus_associations": [
                        {"mod_abbreviation": "WB", "corpus": False},
                        {"mod_abbreviation": "ZFIN", "corpus": True},
                    ],
                },
            )

        if method == "POST" and url == f"{config.base_url}/topic_entity_tag/validate":
            body = kwargs["json_body"]
            assert set(body.keys()) == {
                "reference_curie",
                "topic",
                "mod_abbreviation",
                "negated",
                "note",
            }
            for forbidden in smoke.FORBIDDEN_PAYLOAD_FIELDS:
                assert forbidden not in body

            if body["mod_abbreviation"] == "WB":
                return _response(smoke, 403, {"detail": "Cross-MOD write forbidden"})

            if not tag_state:
                assert body["negated"] is True
                tag_state["record"] = {
                    "topic_entity_tag_id": tag_id,
                    "reference_curie": body["reference_curie"],
                    "topic": body["topic"],
                    "negated": body["negated"],
                    "note": body["note"],
                }
                return _response(
                    smoke,
                    201,
                    {"outcome": "created", "topic_entity_tag_id": tag_id},
                )

            existing = tag_state["record"]
            if existing["negated"] == body["negated"] and existing["note"] == body["note"]:
                return _response(
                    smoke,
                    200,
                    {"outcome": "unchanged", "topic_entity_tag_id": tag_id},
                )

            existing["negated"] = body["negated"]
            existing["note"] = body["note"]
            return _response(
                smoke,
                200,
                {"outcome": "updated", "topic_entity_tag_id": tag_id},
            )

        if method == "GET" and url == f"{config.base_url}/topic_entity_tag/{tag_id}":
            if "record" not in tag_state:
                return _response(smoke, 404, {"detail": "Not found"})
            return _response(smoke, 200, dict(tag_state["record"]))

        if method == "DELETE" and url == f"{config.base_url}/topic_entity_tag/{tag_id}":
            tag_state.pop("record", None)
            return _response(smoke, 204)

        raise AssertionError(f"Unexpected request: {method} {url}")

    result = smoke.run_smoke(
        config,
        requester=requester,
        now=datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc),
        run_id="unit-run-01",
    )

    assert result.exit_code == 0
    assert result.summary["overall_status"] == "pass"
    assert result.summary["topic_entity_tag_id"] == tag_id
    assert result.summary["cleanup"]["attempted"] is True
    assert result.summary["cleanup"]["deleted"] is True
    assert result.summary["cleanup"]["verified_404"] is True
    assert result.summary["cleanup"]["failures"] == []

    assert [(c["method"], c["url"]) for c in calls] == [
        ("GET", f"{config.base_url}/reference/{config.reference}"),
        ("POST", f"{config.base_url}/topic_entity_tag/validate"),
        ("POST", f"{config.base_url}/topic_entity_tag/validate"),
        ("POST", f"{config.base_url}/topic_entity_tag/validate"),
        ("POST", f"{config.base_url}/topic_entity_tag/validate"),
        ("GET", f"{config.base_url}/topic_entity_tag/{tag_id}"),
        ("DELETE", f"{config.base_url}/topic_entity_tag/{tag_id}"),
        ("GET", f"{config.base_url}/topic_entity_tag/{tag_id}"),
    ]

    serialized = json.dumps(result.summary)
    assert test_token not in serialized


@pytest.mark.parametrize(
    "associations",
    [
        [],
        [{"mod_abbreviation": "ZFIN", "corpus": False}],
        [{"mod_abbreviation": "ZFIN", "corpus": None}],
        [{"mod_abbreviation": "WB", "corpus": True}],
        None,
    ],
)
def test_run_smoke_refuses_to_write_when_corpus_check_fails(associations: Any):
    smoke = _load_smoke_module()
    config = _base_config(smoke)
    calls: list[tuple[str, str]] = []

    def requester(method, url, **kwargs):
        calls.append((method, url))
        if method == "GET" and url == f"{config.base_url}/reference/{config.reference}":
            return _response(
                smoke,
                200,
                {
                    "curie": config.reference,
                    "mod_corpus_associations": associations,
                },
            )
        raise AssertionError(f"Should not issue write/other requests after corpus failure: {method} {url}")

    result = smoke.run_smoke(config, requester=requester)

    assert result.exit_code == 1
    assert result.summary["overall_status"] == "fail"
    assert len(calls) == 1
    assert calls[0][0] == "GET"
    assert "corpus=True" in result.summary["error"]["message"]


@pytest.mark.parametrize("fail_on_step", ["unchanged_retry", "update_tag"])
def test_run_smoke_guarantees_delete_cleanup_on_mid_run_failure(fail_on_step: str):
    smoke = _load_smoke_module()
    config = _base_config(smoke, check_cross_mod=False)
    tag_id = 424242
    post_count = 0
    deleted_ids: list[int] = []
    verified_404 = False

    def requester(method, url, **kwargs):
        nonlocal post_count, verified_404
        if method == "GET" and url == f"{config.base_url}/reference/{config.reference}":
            return _response(
                smoke,
                200,
                {"mod_corpus_associations": [{"mod_abbreviation": "ZFIN", "corpus": True}]},
            )
        if method == "POST" and url == f"{config.base_url}/topic_entity_tag/validate":
            post_count += 1
            if post_count == 1:
                return _response(
                    smoke,
                    200,
                    {"outcome": "created", "topic_entity_tag_id": tag_id},
                )
            if post_count == 2:
                if fail_on_step == "unchanged_retry":
                    return _response(
                        smoke,
                        200,
                        {"outcome": "updated", "topic_entity_tag_id": tag_id},
                    )
                return _response(
                    smoke,
                    200,
                    {"outcome": "unchanged", "topic_entity_tag_id": tag_id},
                )
            if post_count == 3 and fail_on_step == "update_tag":
                return _response(smoke, 500, {"detail": "Simulated stage error"})
        if method == "DELETE" and url == f"{config.base_url}/topic_entity_tag/{tag_id}":
            deleted_ids.append(tag_id)
            return _response(smoke, 204)
        if method == "GET" and url == f"{config.base_url}/topic_entity_tag/{tag_id}":
            verified_404 = True
            return _response(smoke, 404, {"detail": "Not found"})
        raise AssertionError(f"Unexpected call: {method} {url}")

    result = smoke.run_smoke(config, requester=requester)

    assert result.exit_code == 1
    assert result.summary["overall_status"] == "fail"
    assert deleted_ids == [tag_id]
    assert verified_404 is True
    assert result.summary["cleanup"]["attempted"] is True
    assert result.summary["cleanup"]["deleted"] is True
    assert result.summary["cleanup"]["verified_404"] is True
    assert result.summary["cleanup"]["failures"] == []


def test_run_smoke_does_not_delete_preexisting_tag_when_create_returns_unchanged():
    smoke = _load_smoke_module()
    config = _base_config(smoke, check_cross_mod=False)
    methods_called: list[str] = []

    def requester(method, url, **kwargs):
        methods_called.append(method)
        if method == "GET" and url == f"{config.base_url}/reference/{config.reference}":
            return _response(
                smoke,
                200,
                {"mod_corpus_associations": [{"mod_abbreviation": "ZFIN", "corpus": True}]},
            )
        if method == "POST" and url == f"{config.base_url}/topic_entity_tag/validate":
            return _response(
                smoke,
                200,
                {"outcome": "unchanged", "topic_entity_tag_id": 777},
            )
        raise AssertionError(f"Unexpected call: {method} {url}")

    result = smoke.run_smoke(config, requester=requester)

    assert result.exit_code == 1
    assert "DELETE" not in methods_called
    assert result.summary["cleanup"]["attempted"] is False


def test_run_smoke_fails_if_post_delete_verification_is_not_404():
    smoke = _load_smoke_module()
    config = _base_config(smoke, check_cross_mod=False)
    tag_id = 555111
    post_count = 0
    deleted = False

    def requester(method, url, **kwargs):
        nonlocal post_count, deleted
        if method == "GET" and url == f"{config.base_url}/reference/{config.reference}":
            return _response(
                smoke,
                200,
                {"mod_corpus_associations": [{"mod_abbreviation": "ZFIN", "corpus": True}]},
            )
        if method == "POST" and url == f"{config.base_url}/topic_entity_tag/validate":
            post_count += 1
            outcomes = {1: "created", 2: "unchanged", 3: "updated"}
            return _response(
                smoke,
                200,
                {"outcome": outcomes[post_count], "topic_entity_tag_id": tag_id},
            )
        if method == "GET" and url == f"{config.base_url}/topic_entity_tag/{tag_id}":
            return _response(
                smoke,
                200,
                {
                    "topic_entity_tag_id": tag_id,
                    "reference_curie": config.reference,
                    "topic": config.topic,
                    "negated": False,
                    "note": "KANBAN-2252 stage smoke v2 (unit-run-02)",
                },
            )
        if method == "DELETE" and url == f"{config.base_url}/topic_entity_tag/{tag_id}":
            deleted = True
            return _response(smoke, 200)
        raise AssertionError(f"Unexpected call: {method} {url}")

    result = smoke.run_smoke(config, requester=requester, run_id="unit-run-02")

    assert deleted is True
    assert result.exit_code == 1
    assert result.summary["overall_status"] == "fail"
    assert result.summary["cleanup"]["deleted"] is True
    assert result.summary["cleanup"]["verified_404"] is False
    assert result.summary["cleanup"]["failures"]


def test_parse_args_prefers_mod_specific_curator_credentials_and_defaults(tmp_path, monkeypatch):
    smoke = _load_smoke_module()
    env_file = tmp_path / ".env"
    env_file.write_text(
        "ABC_LITERATURE_READY_UPLOAD_SMOKE_AWS_PROFILE=agr-dev\n"
        "COGNITO_CLIENT_ID=test-cognito-client-id\n"
        "ABC_LITERATURE_READY_UPLOAD_SMOKE_CURATOR_USERNAME=fb-curator@example.org\n"
        "ABC_LITERATURE_READY_UPLOAD_SMOKE_CURATOR_PASSWORD=unit-password\n"
        "ABC_LITERATURE_ZFIN_SMOKE_CURATOR_USERNAME=zfin-curator@example.org\n"
        "ABC_LITERATURE_ZFIN_SMOKE_CURATOR_PASSWORD=test-password\n",
        encoding="utf-8",
    )
    for var in (
        "ABC_TET_WRITE_SMOKE_BASE_URL",
        "ABC_TET_WRITE_SMOKE_TIMEOUT_SECONDS",
        "ABC_TET_WRITE_SMOKE_REFERENCE",
        "ABC_TET_WRITE_SMOKE_MOD",
        "ABC_TET_WRITE_SMOKE_TOPIC",
        "ABC_TET_WRITE_SMOKE_CROSS_MOD",
        "ABC_TET_WRITE_SMOKE_ID_TOKEN",
        "ABC_TET_WRITE_SMOKE_AWS_PROFILE",
        "ABC_TET_WRITE_SMOKE_CLIENT_ID",
        "ABC_LITERATURE_READY_UPLOAD_SMOKE_CLIENT_ID",
        "ABC_LITERATURE_SMOKE_CLIENT_ID",
        "COGNITO_CLIENT_ID",
        "ABC_TET_WRITE_SMOKE_CURATOR_USERNAME",
        "ABC_TET_WRITE_SMOKE_CURATOR_PASSWORD",
        "ABC_LITERATURE_READY_UPLOAD_SMOKE_AWS_PROFILE",
        "ABC_LITERATURE_SMOKE_AWS_PROFILE",
        "AWS_PROFILE",
    ):
        monkeypatch.delenv(var, raising=False)

    cfg = smoke.config_from_args(smoke.parse_args(["--env-file", str(env_file)]))

    assert cfg.base_url == "https://stage-literature-rest.alliancegenome.org"
    assert cfg.timeout_seconds == 20.0
    assert cfg.error_text_limit == 500
    assert cfg.reference == "AGRKB:101000001304281"
    assert cfg.mod == "ZFIN"
    assert cfg.topic == "ATP:0000041"
    assert cfg.cross_mod == "WB"
    assert cfg.check_cross_mod is True
    assert cfg.aws_profile == "agr-dev"
    assert cfg.client_id == "test-cognito-client-id"
    assert cfg.curator_username == "zfin-curator@example.org"
    assert cfg.curator_password == "test-password"


def test_config_from_args_auto_skips_cross_mod_when_equal_to_mod():
    smoke = _load_smoke_module()
    cfg = smoke.config_from_args(
        smoke.parse_args(["--env-file", "", "--mod", "WB", "--cross-mod", "WB"])
    )
    assert cfg.check_cross_mod is False


def test_acquire_cognito_id_token_uses_aws_cli_json_file_without_password_in_argv():
    smoke = _load_smoke_module()
    curator_pw = "unit-curator-password"
    discovered_client_secret = "unit-client-secret"
    config = _base_config(
        smoke,
        id_token=None,
        aws_profile="agr-stage",
        client_secret=None,
        curator_username="zfin-smoke@example.org",
        curator_password=curator_pw,
    )
    seen_cmds: list[list[str]] = []
    seen_json: dict[str, Any] = {}
    seen_auth_files: list[Path] = []

    def fake_runner(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        assert all(curator_pw not in part for part in cmd)
        assert all(discovered_client_secret not in part for part in cmd)
        if cmd[:3] == ["aws", "cognito-idp", "describe-user-pool-client"]:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps(
                    {"UserPoolClient": {"ClientSecret": discovered_client_secret}}
                ),
                stderr="",
            )
        assert cmd[:3] == ["aws", "cognito-idp", "admin-initiate-auth"]
        idx = cmd.index("--cli-input-json")
        file_arg = cmd[idx + 1]
        assert file_arg.startswith("file://")
        auth_file = Path(file_arg.removeprefix("file://"))
        seen_auth_files.append(auth_file)
        assert stat.S_IMODE(auth_file.stat().st_mode) == 0o600
        seen_json.update(json.loads(auth_file.read_text("utf-8")))
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps({"AuthenticationResult": {"IdToken": "unit-acquired-token"}}),
            stderr="",
        )

    token = smoke.acquire_cognito_id_token(config, runner=fake_runner)

    assert len(seen_auth_files) == 1
    assert not seen_auth_files[0].exists()
    assert not seen_auth_files[0].parent.exists()

    expected_hash = smoke.live_smoke.cognito_secret_hash(
        "zfin-smoke@example.org",
        "test-cognito-client-id",
        discovered_client_secret,
    )
    assert token == "unit-acquired-token"
    assert len(seen_cmds) == 2
    assert seen_cmds[0][:3] == ["aws", "cognito-idp", "describe-user-pool-client"]
    assert seen_cmds[1][:3] == ["aws", "cognito-idp", "admin-initiate-auth"]
    assert "--profile" in seen_cmds[0]
    assert "--profile" in seen_cmds[1]
    assert seen_json == {
        "UserPoolId": "us-east-1_d3eK6SYpI",
        "ClientId": "test-cognito-client-id",
        "AuthFlow": "ADMIN_USER_PASSWORD_AUTH",
        "AuthParameters": {
            "USERNAME": "zfin-smoke@example.org",
            "PASSWORD": curator_pw,
            "SECRET_HASH": expected_hash,
        },
    }


def test_acquire_cognito_id_token_redacts_password_and_client_secret_on_cli_error():
    smoke = _load_smoke_module()
    curator_pw = "unit-password"
    client_val = "unit-client-secret"
    config = _base_config(
        smoke,
        id_token=None,
        client_secret=client_val,
        curator_username="zfin-smoke@example.org",
        curator_password=curator_pw,
    )

    def failing_runner(cmd, **kwargs):
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=254,
            stdout="",
            stderr=f"NotAuthorizedException with {curator_pw} and {client_val}",
        )

    with pytest.raises(smoke.TopicEntityTagWriteSmokeFailure) as exc_info:
        smoke.acquire_cognito_id_token(config, runner=failing_runner)

    assert curator_pw not in str(exc_info.value)
    assert client_val not in str(exc_info.value)
    assert "<redacted>" in str(exc_info.value)


@pytest.mark.parametrize("bad_tag_id", [True, False, {}, [], "", "   "])
def test_run_smoke_rejects_invalid_created_tag_id_types_without_delete(bad_tag_id: Any):
    smoke = _load_smoke_module()
    config = _base_config(smoke, check_cross_mod=False)
    methods_called: list[str] = []

    def requester(method, url, **kwargs):
        methods_called.append(method)
        if method == "GET" and url == f"{config.base_url}/reference/{config.reference}":
            return _response(
                smoke,
                200,
                {"mod_corpus_associations": [{"mod_abbreviation": "ZFIN", "corpus": True}]},
            )
        if method == "POST" and url == f"{config.base_url}/topic_entity_tag/validate":
            return _response(
                smoke,
                201,
                {"outcome": "created", "topic_entity_tag_id": bad_tag_id},
            )
        raise AssertionError(f"Unexpected call: {method} {url}")

    result = smoke.run_smoke(config, requester=requester)

    assert result.exit_code == 1
    assert "DELETE" not in methods_called
    assert result.summary["topic_entity_tag_id"] is None
    assert result.summary["cleanup"]["attempted"] is False


def test_run_smoke_cleans_up_tag_accidentally_created_by_cross_mod_guard():
    smoke = _load_smoke_module()
    config = _base_config(smoke, check_cross_mod=True)
    unexpected_tag_id = 888999
    deleted_ids: list[int] = []
    verified_404 = False

    def requester(method, url, **kwargs):
        nonlocal verified_404
        if method == "GET" and url == f"{config.base_url}/reference/{config.reference}":
            return _response(
                smoke,
                200,
                {"mod_corpus_associations": [{"mod_abbreviation": "ZFIN", "corpus": True}]},
            )
        if method == "POST" and url == f"{config.base_url}/topic_entity_tag/validate":
            assert kwargs["json_body"]["mod_abbreviation"] == "WB"
            return _response(
                smoke,
                201,
                {"outcome": "created", "topic_entity_tag_id": unexpected_tag_id},
            )
        if method == "DELETE" and url == f"{config.base_url}/topic_entity_tag/{unexpected_tag_id}":
            deleted_ids.append(unexpected_tag_id)
            return _response(smoke, 204)
        if method == "GET" and url == f"{config.base_url}/topic_entity_tag/{unexpected_tag_id}":
            verified_404 = True
            return _response(smoke, 404, {"detail": "Not found"})
        raise AssertionError(f"Unexpected call: {method} {url}")

    result = smoke.run_smoke(config, requester=requester)

    assert result.exit_code == 1
    assert result.summary["overall_status"] == "fail"
    assert result.summary["topic_entity_tag_id"] == unexpected_tag_id
    assert deleted_ids == [unexpected_tag_id]
    assert verified_404 is True
    assert result.summary["cleanup"]["attempted"] is True
    assert result.summary["cleanup"]["deleted"] is True
    assert result.summary["cleanup"]["verified_404"] is True
    assert result.summary["cleanup"]["failures"] == []
