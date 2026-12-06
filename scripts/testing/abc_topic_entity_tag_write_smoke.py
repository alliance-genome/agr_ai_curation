#!/usr/bin/env python3
"""Run a stage-only ABC topic-entity-tag write/read/delete live smoke (KANBAN-2252).

Verifies the live ABC Literature stage write/read/delete contract for
``/topic_entity_tag/validate`` and ``/topic_entity_tag/{id}``:
1. Fail-closed stage-only base URL validation (never allows production ABC).
2. ``GET /reference/{reference_curie}`` corpus membership verification for MOD.
3. Optional cross-MOD negative guard (``POST /topic_entity_tag/validate`` -> 403).
4. ``POST /topic_entity_tag/validate`` create (``negated: true``, strict 5-field payload).
5. Identical re-POST idempotency check (``outcome == "unchanged"``).
6. In-place update (``negated: false``, updated note -> ``outcome == "updated"``).
7. ``GET /topic_entity_tag/{id}`` readback verification against v2 fields.
8. Guaranteed ``try/finally`` ``DELETE /topic_entity_tag/{id}`` + post-delete 404 check.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence, cast

_SCRIPT_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_SCRIPT_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_REPO_ROOT))

from scripts.testing import abc_literature_live_smoke as live_smoke  # noqa: E402
from scripts.testing import dev_release_smoke as dev_smoke  # noqa: E402


DEFAULT_BASE_URL = "https://stage-literature-rest.alliancegenome.org"
DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_AWS_CLI_TIMEOUT_SECONDS = 30.0
DEFAULT_ERROR_TEXT_LIMIT = 500
DEFAULT_REFERENCE = "AGRKB:101000001304281"
DEFAULT_MOD = "ZFIN"
DEFAULT_TOPIC = "ATP:0000041"
DEFAULT_CROSS_MOD = "WB"
DEFAULT_AWS_REGION = "us-east-1"
DEFAULT_USER_POOL_ID = "us-east-1_d3eK6SYpI"
DEFAULT_CLIENT_ID = ""
DEFAULT_LOCAL_ENV_FILE = Path.home() / ".agr_ai_curation" / ".env"

ALLOWED_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
STAGE_HOST_PATTERN = re.compile(
    r"^stage-[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.alliancegenome\.org$"
)
ALLOWED_PAYLOAD_FIELDS = frozenset(
    {"reference_curie", "topic", "mod_abbreviation", "negated", "note"}
)
FORBIDDEN_PAYLOAD_FIELDS = frozenset(
    {
        "data_context",
        "created_by",
        "updated_by",
        "rationale",
        "confidence_level",
        "confidence_score",
    }
)

_LOCAL_ENV_CACHE: dict[Path, dict[str, str]] = {}


class TopicEntityTagWriteSmokeFailure(RuntimeError):
    """Raised when the stage topic-entity-tag write smoke fails or refuses to run."""


@dataclass(frozen=True)
class TopicEntityTagWriteSmokeConfig:
    base_url: str
    timeout_seconds: float
    aws_cli_timeout_seconds: float
    error_text_limit: int
    reference: str
    mod: str
    topic: str
    cross_mod: str
    check_cross_mod: bool
    id_token: str | None
    aws_profile: str | None
    aws_region: str
    user_pool_id: str
    client_id: str
    client_secret: str | None
    curator_username: str | None
    curator_password: str | None


@dataclass
class TopicEntityTagWriteSmokeResult:
    exit_code: int
    summary: dict[str, Any]


HttpRequester = Callable[..., dev_smoke.Response]
TokenProvider = Callable[[TopicEntityTagWriteSmokeConfig], str]
CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _repo_root_from_script() -> Path:
    return Path(__file__).resolve().parents[2]


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def _local_env_values(env_file: str | None = None) -> dict[str, str]:
    raw_path = (
        env_file
        if env_file is not None
        else os.getenv("ABC_TET_WRITE_SMOKE_ENV_FILE")
    )
    if raw_path == "":
        return {}
    path = (
        Path(os.path.expandvars(raw_path)).expanduser()
        if raw_path
        else DEFAULT_LOCAL_ENV_FILE
    )
    if not path.is_absolute():
        path = _repo_root_from_script() / path
    if path not in _LOCAL_ENV_CACHE:
        _LOCAL_ENV_CACHE[path] = _parse_env_file(path)
    return _LOCAL_ENV_CACHE[path]


def _env_first(
    *names: str,
    default: str = "",
    local_env: dict[str, str] | None = None,
) -> str:
    for name in names:
        value = os.getenv(name)
        if value is not None and value.strip():
            return value.strip()
    env_map = local_env if local_env is not None else _local_env_values()
    for name in names:
        value = env_map.get(name)
        if value is not None and value.strip():
            return value.strip()
    return default


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise TopicEntityTagWriteSmokeFailure(message)


def _truncate_redacted(
    value: str,
    secret_values: Iterable[str],
    limit: int,
) -> str:
    redacted = live_smoke.redact_text(value, secret_values)
    if limit > 0 and len(redacted) > limit:
        return redacted[:limit] + "...<truncated>"
    return redacted


def _redact_value(value: Any, secret_values: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return live_smoke.redact_text(value, secret_values)
    if isinstance(value, dict):
        return {
            live_smoke.redact_text(str(k), secret_values): _redact_value(v, secret_values)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_value(item, secret_values) for item in value]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return live_smoke.redact_text(str(value), secret_values)


def _redact_summary(
    summary: dict[str, Any],
    secret_values: Iterable[str],
) -> dict[str, Any]:
    secrets_tuple = tuple(s for s in secret_values if s)
    return cast(dict[str, Any], _redact_value(summary, secrets_tuple))


def validate_stage_base_url(base_url: str) -> str:
    """Fail closed unless base_url targets HTTPS stage-*.alliancegenome.org or localhost/127.0.0.1."""
    cleaned = base_url.strip().rstrip("/")
    if not cleaned:
        raise TopicEntityTagWriteSmokeFailure("Refusing empty ABC base URL.")

    parsed = urllib.parse.urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()

    if not scheme or not hostname:
        raise TopicEntityTagWriteSmokeFailure(
            f"Refusing malformed ABC base URL (missing scheme or host): {cleaned!r}"
        )
    if parsed.username is not None or parsed.password is not None:
        raise TopicEntityTagWriteSmokeFailure(
            "Refusing ABC base URL containing embedded userinfo credentials."
        )
    try:
        _ = parsed.port
    except ValueError as exc:
        raise TopicEntityTagWriteSmokeFailure(
            f"Refusing ABC base URL with invalid port: {cleaned!r}"
        ) from exc
    if "?" in cleaned or "#" in cleaned or parsed.query or parsed.fragment:
        raise TopicEntityTagWriteSmokeFailure(
            f"Refusing ABC base URL containing query or fragment: {cleaned!r}"
        )

    if hostname in ALLOWED_LOCAL_HOSTS:
        if scheme not in {"http", "https"}:
            raise TopicEntityTagWriteSmokeFailure(
                f"Refusing local ABC base URL with unsupported scheme {scheme!r}: {cleaned!r}"
            )
        return cleaned

    if STAGE_HOST_PATTERN.fullmatch(hostname):
        if scheme != "https":
            raise TopicEntityTagWriteSmokeFailure(
                f"Refusing non-HTTPS stage ABC base URL (TLS required): {cleaned!r}"
            )
        return cleaned

    raise TopicEntityTagWriteSmokeFailure(
        f"Refusing non-stage ABC base URL {cleaned!r}; only "
        "https://stage-*.alliancegenome.org (or localhost/127.0.0.1 for local tests) "
        "is permitted."
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect handler: never follow HTTP redirects or forward auth headers."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        target_host = urllib.parse.urlsplit(newurl).netloc or "<unknown>"
        raise TopicEntityTagWriteSmokeFailure(
            f"Refusing HTTP {code} redirect to {target_host!r}; "
            "stage smoke never follows redirects."
        )


def stage_http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    data: bytes | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dev_smoke.Response:
    """Issue a single stage-only HTTP request without following redirects."""
    parsed = urllib.parse.urlsplit(url)
    if not parsed.scheme or not parsed.netloc:
        raise TopicEntityTagWriteSmokeFailure(
            f"Refusing malformed request URL (missing scheme or host): {url!r}"
        )
    # Re-validate request origin before opening any network connection.
    validate_stage_base_url(f"{parsed.scheme}://{parsed.netloc}")

    request_headers = dict(headers or {})
    body = data
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")

    request = urllib.request.Request(
        url,
        data=body,
        headers=request_headers,
        method=method.upper(),
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(request, timeout=timeout) as response:
            raw_body = response.read()
            text = raw_body.decode("utf-8", errors="replace")
            return dev_smoke.Response(
                status_code=response.status,
                body=raw_body,
                text=text,
                json_body=dev_smoke.decode_json(text),
            )
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            location = exc.headers.get("Location", "") if exc.headers else ""
            target_host = urllib.parse.urlsplit(location).netloc or "<unknown>"
            raise TopicEntityTagWriteSmokeFailure(
                f"Refusing HTTP {exc.code} redirect to {target_host!r}; "
                "stage smoke never follows redirects."
            ) from exc
        raw_body = exc.read()
        text = raw_body.decode("utf-8", errors="replace")
        return dev_smoke.Response(
            status_code=exc.code,
            body=raw_body,
            text=text,
            json_body=dev_smoke.decode_json(text),
        )
    except urllib.error.URLError as exc:
        raise TopicEntityTagWriteSmokeFailure(f"{method} {url} failed: {exc}") from exc


def build_validate_payload(
    *,
    reference_curie: str,
    topic: str,
    mod_abbreviation: str,
    negated: bool,
    note: str,
) -> dict[str, Any]:
    """Construct the strict 5-field POST /topic_entity_tag/validate request payload."""
    payload: dict[str, Any] = {
        "reference_curie": reference_curie,
        "topic": topic,
        "mod_abbreviation": mod_abbreviation,
        "negated": negated,
        "note": note,
    }
    keys = set(payload.keys())
    if keys != ALLOWED_PAYLOAD_FIELDS or (keys & FORBIDDEN_PAYLOAD_FIELDS):
        raise TopicEntityTagWriteSmokeFailure(
            f"Validate payload violated field contract: {sorted(keys)}"
        )
    return payload


def _bearer_headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "agr-ai-curation-abc-tet-write-smoke/1.0",
    }


def _json_object_response(
    response: dev_smoke.Response,
    *,
    context: str,
    secret_values: Iterable[str],
    error_text_limit: int,
) -> dict[str, Any]:
    if not isinstance(response.json_body, dict):
        snippet = _truncate_redacted(response.text, secret_values, error_text_limit)
        raise TopicEntityTagWriteSmokeFailure(
            f"{context} response was not a JSON object: HTTP {response.status_code} {snippet}"
        )
    return cast(dict[str, Any], response.json_body)


def _discover_cognito_client_secret(
    config: TopicEntityTagWriteSmokeConfig,
    *,
    runner: CommandRunner,
    secret_values: Iterable[str],
) -> str | None:
    cmd = [
        "aws",
        "cognito-idp",
        "describe-user-pool-client",
        "--user-pool-id",
        config.user_pool_id,
        "--client-id",
        config.client_id,
        "--region",
        config.aws_region,
        "--output",
        "json",
    ]
    if config.aws_profile:
        cmd.extend(["--profile", config.aws_profile])

    try:
        completed = runner(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=config.aws_cli_timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        raise TopicEntityTagWriteSmokeFailure(
            f"AWS CLI cognito-idp describe-user-pool-client timed out after "
            f"{config.aws_cli_timeout_seconds:.0f}s."
        ) from exc
    except OSError as exc:
        raise TopicEntityTagWriteSmokeFailure(
            f"Failed to invoke AWS CLI for Cognito client discovery: {exc}"
        ) from exc

    if completed.returncode != 0:
        err_text = _truncate_redacted(
            completed.stderr or completed.stdout,
            secret_values,
            config.error_text_limit,
        )
        raise TopicEntityTagWriteSmokeFailure(
            f"AWS CLI cognito-idp describe-user-pool-client failed "
            f"(exit {completed.returncode}): {err_text}"
        )

    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise TopicEntityTagWriteSmokeFailure(
            "AWS CLI cognito-idp describe-user-pool-client returned invalid JSON."
        ) from exc

    client_obj = payload.get("UserPoolClient") if isinstance(payload, dict) else None
    secret = client_obj.get("ClientSecret") if isinstance(client_obj, dict) else None
    return secret.strip() if isinstance(secret, str) and secret.strip() else None


def acquire_cognito_id_token(
    config: TopicEntityTagWriteSmokeConfig,
    *,
    runner: CommandRunner = subprocess.run,
) -> str:
    """Return configured IdToken or acquire one via AWS CLI cognito-idp admin-initiate-auth."""
    if config.id_token:
        return config.id_token

    if not config.curator_username or not config.curator_password:
        raise TopicEntityTagWriteSmokeFailure(
            "Missing authentication: set ABC_TET_WRITE_SMOKE_ID_TOKEN or provide "
            "curator username/password (ABC_TET_WRITE_SMOKE_CURATOR_USERNAME and "
            "ABC_TET_WRITE_SMOKE_CURATOR_PASSWORD, or matching MOD smoke credentials)."
        )
    if not config.user_pool_id or not config.client_id:
        raise TopicEntityTagWriteSmokeFailure(
            "Cognito user_pool_id and client_id are required to acquire an IdToken."
        )

    client_secret = config.client_secret
    if not client_secret:
        client_secret = _discover_cognito_client_secret(
            config,
            runner=runner,
            secret_values=(config.curator_password,),
        )

    auth_parameters: dict[str, str] = {
        "USERNAME": config.curator_username,
        "PASSWORD": config.curator_password,
    }
    secret_hash = ""
    if client_secret:
        secret_hash = live_smoke.cognito_secret_hash(
            config.curator_username,
            config.client_id,
            client_secret,
        )
        auth_parameters["SECRET_HASH"] = secret_hash

    auth_input = {
        "UserPoolId": config.user_pool_id,
        "ClientId": config.client_id,
        "AuthFlow": "ADMIN_USER_PASSWORD_AUTH",
        "AuthParameters": auth_parameters,
    }
    secrets_to_redact = (
        config.curator_password,
        client_secret or "",
        secret_hash,
    )

    with tempfile.TemporaryDirectory(prefix="abc-tet-smoke-auth-") as tmp_dir:
        input_path = Path(tmp_dir) / "auth.json"
        fd = os.open(input_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(auth_input, handle)

        cmd = [
            "aws",
            "cognito-idp",
            "admin-initiate-auth",
            "--region",
            config.aws_region,
            "--cli-input-json",
            f"file://{input_path}",
            "--output",
            "json",
        ]
        if config.aws_profile:
            cmd.extend(["--profile", config.aws_profile])

        try:
            completed = runner(
                cmd,
                check=False,
                capture_output=True,
                text=True,
                timeout=config.aws_cli_timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            raise TopicEntityTagWriteSmokeFailure(
                f"AWS CLI cognito-idp admin-initiate-auth timed out after "
                f"{config.aws_cli_timeout_seconds:.0f}s."
            ) from exc
        except OSError as exc:
            raise TopicEntityTagWriteSmokeFailure(
                f"Failed to invoke AWS CLI for Cognito auth: {exc}"
            ) from exc

    if completed.returncode != 0:
        err_text = _truncate_redacted(
            completed.stderr or completed.stdout,
            secrets_to_redact,
            config.error_text_limit,
        )
        raise TopicEntityTagWriteSmokeFailure(
            f"AWS CLI cognito-idp admin-initiate-auth failed "
            f"(exit {completed.returncode}): {err_text}"
        )

    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise TopicEntityTagWriteSmokeFailure(
            "AWS CLI cognito-idp admin-initiate-auth returned invalid JSON."
        ) from exc

    auth_result = payload.get("AuthenticationResult") if isinstance(payload, dict) else None
    id_token = auth_result.get("IdToken") if isinstance(auth_result, dict) else None
    if not isinstance(id_token, str) or not id_token.strip():
        raise TopicEntityTagWriteSmokeFailure(
            "AWS CLI cognito-idp admin-initiate-auth response did not include "
            "AuthenticationResult.IdToken."
        )
    return id_token.strip()


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    env_file_default = os.getenv(
        "ABC_TET_WRITE_SMOKE_ENV_FILE",
        os.getenv("ABC_LITERATURE_READY_UPLOAD_SMOKE_ENV_FILE", str(DEFAULT_LOCAL_ENV_FILE)),
    )
    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument("--env-file", default=env_file_default)
    pre_parser.add_argument("--mod", default=None)
    pre_args, _ = pre_parser.parse_known_args(argv)

    _LOCAL_ENV_CACHE.clear()
    local_env = _local_env_values(pre_args.env_file)

    resolved_mod = (
        pre_args.mod.strip()
        if pre_args.mod is not None and pre_args.mod.strip()
        else _env_first(
            "ABC_TET_WRITE_SMOKE_MOD",
            default=DEFAULT_MOD,
            local_env=local_env,
        )
    )
    mod_env_token = re.sub(r"[^A-Z0-9]+", "_", resolved_mod.upper()).strip("_")

    username_env_names = ["ABC_TET_WRITE_SMOKE_CURATOR_USERNAME"]
    password_env_names = ["ABC_TET_WRITE_SMOKE_CURATOR_PASSWORD"]
    if mod_env_token:
        username_env_names.append(f"ABC_LITERATURE_{mod_env_token}_SMOKE_CURATOR_USERNAME")
        password_env_names.append(f"ABC_LITERATURE_{mod_env_token}_SMOKE_CURATOR_PASSWORD")
    username_env_names.append("ABC_LITERATURE_READY_UPLOAD_SMOKE_CURATOR_USERNAME")
    password_env_names.append("ABC_LITERATURE_READY_UPLOAD_SMOKE_CURATOR_PASSWORD")

    parser = argparse.ArgumentParser(
        description=(
            "Run the stage-only ABC topic-entity-tag write/read/delete live smoke "
            "(KANBAN-2252). Refuses non-stage URLs before any network request and "
            "guarantees DELETE cleanup of any created tag."
        )
    )
    parser.add_argument(
        "--env-file",
        default=pre_args.env_file,
        help=(
            "Optional local uncommitted .env file consulted for defaults. "
            "Pass '' to disable local env file lookup."
        ),
    )
    parser.add_argument(
        "--base-url",
        default=_env_first(
            "ABC_TET_WRITE_SMOKE_BASE_URL",
            default=DEFAULT_BASE_URL,
            local_env=local_env,
        ),
        help=(
            "ABC Literature stage base URL. Must be https://stage-*.alliancegenome.org "
            "(or localhost/127.0.0.1 for local tests)."
        ),
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=float(
            _env_first(
                "ABC_TET_WRITE_SMOKE_TIMEOUT_SECONDS",
                default=str(DEFAULT_TIMEOUT_SECONDS),
                local_env=local_env,
            )
        ),
    )
    parser.add_argument(
        "--aws-cli-timeout-seconds",
        type=float,
        default=float(
            _env_first(
                "ABC_TET_WRITE_SMOKE_AWS_CLI_TIMEOUT_SECONDS",
                "ABC_LITERATURE_READY_UPLOAD_SMOKE_AWS_API_TIMEOUT_SECONDS",
                "ABC_LITERATURE_SMOKE_AWS_API_TIMEOUT_SECONDS",
                default=str(DEFAULT_AWS_CLI_TIMEOUT_SECONDS),
                local_env=local_env,
            )
        ),
    )
    parser.add_argument(
        "--error-text-limit",
        type=int,
        default=int(
            _env_first(
                "ABC_TET_WRITE_SMOKE_ERROR_TEXT_LIMIT",
                default=str(DEFAULT_ERROR_TEXT_LIMIT),
                local_env=local_env,
            )
        ),
    )
    parser.add_argument(
        "--reference",
        default=_env_first(
            "ABC_TET_WRITE_SMOKE_REFERENCE",
            default=DEFAULT_REFERENCE,
            local_env=local_env,
        ),
    )
    parser.add_argument(
        "--mod",
        default=resolved_mod,
    )
    parser.add_argument(
        "--topic",
        default=_env_first(
            "ABC_TET_WRITE_SMOKE_TOPIC",
            default=DEFAULT_TOPIC,
            local_env=local_env,
        ),
    )
    parser.add_argument(
        "--cross-mod",
        default=_env_first(
            "ABC_TET_WRITE_SMOKE_CROSS_MOD",
            default=DEFAULT_CROSS_MOD,
            local_env=local_env,
        ),
        help="Different MOD abbreviation used for the negative 403 cross-MOD guard check.",
    )
    parser.add_argument(
        "--check-cross-mod",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Run the negative cross-MOD 403 check before writing. Defaults to enabled "
            "whenever --cross-mod differs from --mod."
        ),
    )
    parser.add_argument(
        "--id-token",
        default=_env_first(
            "ABC_TET_WRITE_SMOKE_ID_TOKEN",
            default="",
            local_env=local_env,
        ),
        help="Optional Cognito IdToken. Never emitted in output.",
    )
    parser.add_argument(
        "--aws-profile",
        default=_env_first(
            "ABC_TET_WRITE_SMOKE_AWS_PROFILE",
            "ABC_LITERATURE_READY_UPLOAD_SMOKE_AWS_PROFILE",
            "ABC_LITERATURE_SMOKE_AWS_PROFILE",
            "AWS_PROFILE",
            default="",
            local_env=local_env,
        ),
    )
    parser.add_argument(
        "--aws-region",
        default=_env_first(
            "ABC_TET_WRITE_SMOKE_AWS_REGION",
            "ABC_LITERATURE_READY_UPLOAD_SMOKE_AWS_REGION",
            "ABC_LITERATURE_SMOKE_AWS_REGION",
            "AWS_REGION",
            default=DEFAULT_AWS_REGION,
            local_env=local_env,
        ),
    )
    parser.add_argument(
        "--user-pool-id",
        default=_env_first(
            "ABC_TET_WRITE_SMOKE_USER_POOL_ID",
            "ABC_LITERATURE_READY_UPLOAD_SMOKE_USER_POOL_ID",
            "ABC_LITERATURE_SMOKE_USER_POOL_ID",
            default=DEFAULT_USER_POOL_ID,
            local_env=local_env,
        ),
    )
    parser.add_argument(
        "--client-id",
        default=_env_first(
            "ABC_TET_WRITE_SMOKE_CLIENT_ID",
            "ABC_LITERATURE_READY_UPLOAD_SMOKE_CLIENT_ID",
            "ABC_LITERATURE_SMOKE_CLIENT_ID",
            "COGNITO_CLIENT_ID",
            default=DEFAULT_CLIENT_ID,
            local_env=local_env,
        ),
    )
    parser.add_argument(
        "--client-secret",
        default=_env_first(
            "ABC_TET_WRITE_SMOKE_CLIENT_SECRET",
            "ABC_LITERATURE_READY_UPLOAD_SMOKE_CLIENT_SECRET",
            "ABC_LITERATURE_SMOKE_CLIENT_SECRET",
            default="",
            local_env=local_env,
        ),
        help=(
            "Optional Cognito app client secret. Discovered automatically via "
            "describe-user-pool-client when omitted. Never emitted in output."
        ),
    )
    parser.add_argument(
        "--curator-username",
        default=_env_first(*username_env_names, default="", local_env=local_env),
    )
    parser.add_argument(
        "--curator-password",
        default=_env_first(*password_env_names, default="", local_env=local_env),
        help="Curator password for AWS CLI Cognito auth. Never emitted in output.",
    )
    return parser.parse_args(argv)


def config_from_args(args: argparse.Namespace) -> TopicEntityTagWriteSmokeConfig:
    mod = args.mod.strip()
    cross_mod = args.cross_mod.strip()
    if args.check_cross_mod is None:
        check_cross_mod = bool(cross_mod and cross_mod.upper() != mod.upper())
    else:
        check_cross_mod = bool(args.check_cross_mod)

    return TopicEntityTagWriteSmokeConfig(
        base_url=args.base_url.strip().rstrip("/"),
        timeout_seconds=args.timeout_seconds,
        aws_cli_timeout_seconds=args.aws_cli_timeout_seconds,
        error_text_limit=args.error_text_limit,
        reference=args.reference.strip(),
        mod=mod,
        topic=args.topic.strip(),
        cross_mod=cross_mod,
        check_cross_mod=check_cross_mod,
        id_token=args.id_token.strip() or None,
        aws_profile=args.aws_profile.strip() or None,
        aws_region=args.aws_region.strip(),
        user_pool_id=args.user_pool_id.strip(),
        client_id=args.client_id.strip(),
        client_secret=args.client_secret or None,
        curator_username=args.curator_username.strip() or None,
        curator_password=args.curator_password or None,
    )


def verify_reference_corpus(
    *,
    base_url: str,
    config: TopicEntityTagWriteSmokeConfig,
    token: str,
    requester: HttpRequester,
    secret_values: Iterable[str],
    steps: list[dict[str, Any]],
) -> dict[str, Any]:
    encoded_ref = urllib.parse.quote(config.reference, safe=":")
    url = f"{base_url}/reference/{encoded_ref}"
    response = requester(
        "GET",
        url,
        headers=_bearer_headers(token),
        timeout=config.timeout_seconds,
    )
    if response.status_code != 200:
        snippet = _truncate_redacted(response.text, secret_values, config.error_text_limit)
        steps.append(
            {
                "step": "reference_corpus_check",
                "ok": False,
                "status_code": response.status_code,
                "reference": config.reference,
                "mod": config.mod,
            }
        )
        raise TopicEntityTagWriteSmokeFailure(
            f"GET /reference/{config.reference} failed: HTTP {response.status_code} {snippet}"
        )

    payload = _json_object_response(
        response,
        context="GET /reference",
        secret_values=secret_values,
        error_text_limit=config.error_text_limit,
    )
    associations = payload.get("mod_corpus_associations")
    matched = False
    matched_entry: dict[str, Any] | None = None
    if isinstance(associations, list):
        for entry in associations:
            if (
                isinstance(entry, dict)
                and entry.get("mod_abbreviation") == config.mod
                and entry.get("corpus") is True
            ):
                matched = True
                matched_entry = entry
                break

    steps.append(
        {
            "step": "reference_corpus_check",
            "ok": matched,
            "status_code": response.status_code,
            "reference": config.reference,
            "mod": config.mod,
            "corpus_true": matched,
        }
    )
    _require(
        matched,
        (
            f"Refusing to write: {config.reference} does not have "
            f"mod_corpus_associations entry with mod_abbreviation={config.mod!r} "
            "and corpus=True."
        ),
    )
    return matched_entry or {}


def _is_valid_tag_id(raw_tag_id: Any) -> bool:
    return (
        isinstance(raw_tag_id, (int, str))
        and not isinstance(raw_tag_id, bool)
        and bool(str(raw_tag_id).strip())
    )


def verify_cross_mod_guard(
    *,
    base_url: str,
    config: TopicEntityTagWriteSmokeConfig,
    token: str,
    run_id: str,
    requester: HttpRequester,
    secret_values: Iterable[str],
    steps: list[dict[str, Any]],
    created_tag_ids: list[int | str] | None = None,
) -> None:
    _require(
        bool(config.cross_mod) and config.cross_mod.upper() != config.mod.upper(),
        (
            f"--check-cross-mod requires --cross-mod ({config.cross_mod!r}) "
            f"to differ from --mod ({config.mod!r})."
        ),
    )
    payload = build_validate_payload(
        reference_curie=config.reference,
        topic=config.topic,
        mod_abbreviation=config.cross_mod,
        negated=True,
        note=f"KANBAN-2252 stage smoke cross-mod guard ({run_id})",
    )
    response = requester(
        "POST",
        f"{base_url}/topic_entity_tag/validate",
        headers=_bearer_headers(token),
        json_body=payload,
        timeout=config.timeout_seconds,
    )
    ok = response.status_code == 403
    unexpected_created_id: int | str | None = None
    if not ok and isinstance(response.json_body, dict):
        raw_tag_id = response.json_body.get("topic_entity_tag_id")
        if response.json_body.get("outcome") == "created" and _is_valid_tag_id(raw_tag_id):
            unexpected_created_id = raw_tag_id
            if created_tag_ids is not None:
                created_tag_ids.append(raw_tag_id)

    step_entry: dict[str, Any] = {
        "step": "cross_mod_guard",
        "ok": ok,
        "status_code": response.status_code,
        "cross_mod": config.cross_mod,
    }
    if unexpected_created_id is not None:
        step_entry["unexpected_created_tag_id"] = unexpected_created_id
    steps.append(step_entry)
    if not ok:
        snippet = _truncate_redacted(response.text, secret_values, config.error_text_limit)
        raise TopicEntityTagWriteSmokeFailure(
            f"Expected HTTP 403 for cross-MOD write ({config.cross_mod}), "
            f"got HTTP {response.status_code}: {snippet}"
        )


def run_smoke(
    config: TopicEntityTagWriteSmokeConfig,
    *,
    requester: HttpRequester = stage_http_request,
    token_provider: TokenProvider = acquire_cognito_id_token,
    now: datetime | None = None,
    run_id: str | None = None,
) -> TopicEntityTagWriteSmokeResult:
    """Execute the stage-only ABC topic-entity-tag write/read/delete live smoke."""
    now = now or _utc_now()
    run_id = run_id or f"{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"

    steps: list[dict[str, Any]] = []
    cleanup_failures: list[str] = []
    token: str | None = None
    created_tag_id: int | str | None = None
    created_tag_ids: list[int | str] = []
    status = "fail"
    exit_code = 1
    validated_base_url: str | None = None

    summary: dict[str, Any] = {
        "timestamp_utc": now.isoformat(),
        "run_id": run_id,
        "overall_status": status,
        "base_url": None,
        "reference": config.reference,
        "mod": config.mod,
        "topic": config.topic,
        "cross_mod": config.cross_mod if config.check_cross_mod else None,
        "auth_source": "id_token" if config.id_token else "aws_cli_cognito",
        "topic_entity_tag_id": None,
        "steps": steps,
        "cleanup": {
            "attempted": False,
            "deleted": False,
            "verified_404": False,
            "failures": cleanup_failures,
        },
    }

    try:
        # Step 1: Hard fail-closed stage-only URL guard BEFORE any auth or HTTP call.
        validated_base_url = validate_stage_base_url(config.base_url)
        summary["base_url"] = validated_base_url
        steps.append(
            {
                "step": "validate_stage_base_url",
                "ok": True,
                "base_url": validated_base_url,
            }
        )

        # Acquire auth token only after the stage URL guard passes.
        token = token_provider(config)
        _require(
            isinstance(token, str) and bool(token.strip()),
            "Token provider returned an empty Cognito IdToken.",
        )
        token = token.strip()
        secret_values = (
            token,
            config.id_token or "",
            config.curator_password or "",
            config.client_secret or "",
        )

        # Step 2: Confirm reference belongs to MOD's corpus (corpus is True).
        verify_reference_corpus(
            base_url=validated_base_url,
            config=config,
            token=token,
            requester=requester,
            secret_values=secret_values,
            steps=steps,
        )

        # Step 3: Optional negative cross-MOD 403 guard.
        if config.check_cross_mod:
            verify_cross_mod_guard(
                base_url=validated_base_url,
                config=config,
                token=token,
                run_id=run_id,
                requester=requester,
                secret_values=secret_values,
                steps=steps,
                created_tag_ids=created_tag_ids,
            )
        else:
            steps.append(
                {
                    "step": "cross_mod_guard",
                    "ok": True,
                    "skipped": True,
                    "reason": (
                        "cross_mod matches mod"
                        if config.cross_mod.upper() == config.mod.upper()
                        else "disabled"
                    ),
                }
            )

        # Step 4: Create tag via POST /topic_entity_tag/validate (v1, negated=True).
        v1_note = f"KANBAN-2252 stage smoke v1 ({run_id})"
        v1_payload = build_validate_payload(
            reference_curie=config.reference,
            topic=config.topic,
            mod_abbreviation=config.mod,
            negated=True,
            note=v1_note,
        )
        create_resp = requester(
            "POST",
            f"{validated_base_url}/topic_entity_tag/validate",
            headers=_bearer_headers(token),
            json_body=v1_payload,
            timeout=config.timeout_seconds,
        )
        if create_resp.status_code not in {200, 201}:
            snippet = _truncate_redacted(
                create_resp.text, secret_values, config.error_text_limit
            )
            steps.append(
                {
                    "step": "create_tag",
                    "ok": False,
                    "status_code": create_resp.status_code,
                }
            )
            raise TopicEntityTagWriteSmokeFailure(
                f"Create POST /topic_entity_tag/validate failed: "
                f"HTTP {create_resp.status_code} {snippet}"
            )
        create_body = _json_object_response(
            create_resp,
            context="Create POST /topic_entity_tag/validate",
            secret_values=secret_values,
            error_text_limit=config.error_text_limit,
        )
        create_outcome = create_body.get("outcome")
        raw_tag_id = create_body.get("topic_entity_tag_id")
        if create_outcome == "created" and _is_valid_tag_id(raw_tag_id):
            created_tag_id = raw_tag_id
            created_tag_ids.append(raw_tag_id)
            summary["topic_entity_tag_id"] = created_tag_id
        create_ok = create_outcome == "created" and created_tag_id is not None
        steps.append(
            {
                "step": "create_tag",
                "ok": create_ok,
                "status_code": create_resp.status_code,
                "outcome": create_outcome,
                "topic_entity_tag_id": raw_tag_id,
            }
        )
        _require(
            create_ok,
            (
                "Expected outcome='created' and a non-empty topic_entity_tag_id from "
                f"create POST /topic_entity_tag/validate, got outcome={create_outcome!r}, "
                f"topic_entity_tag_id={raw_tag_id!r}."
            ),
        )

        # Step 5: Identical re-POST -> outcome == "unchanged", same topic_entity_tag_id.
        retry_resp = requester(
            "POST",
            f"{validated_base_url}/topic_entity_tag/validate",
            headers=_bearer_headers(token),
            json_body=v1_payload,
            timeout=config.timeout_seconds,
        )
        if retry_resp.status_code != 200:
            snippet = _truncate_redacted(
                retry_resp.text, secret_values, config.error_text_limit
            )
            steps.append(
                {
                    "step": "unchanged_retry",
                    "ok": False,
                    "status_code": retry_resp.status_code,
                }
            )
            raise TopicEntityTagWriteSmokeFailure(
                f"Idempotent re-POST failed: HTTP {retry_resp.status_code} {snippet}"
            )
        retry_body = _json_object_response(
            retry_resp,
            context="Idempotent POST /topic_entity_tag/validate",
            secret_values=secret_values,
            error_text_limit=config.error_text_limit,
        )
        retry_outcome = retry_body.get("outcome")
        retry_tag_id = retry_body.get("topic_entity_tag_id")
        retry_ok = retry_outcome == "unchanged" and str(retry_tag_id) == str(created_tag_id)
        steps.append(
            {
                "step": "unchanged_retry",
                "ok": retry_ok,
                "status_code": retry_resp.status_code,
                "outcome": retry_outcome,
                "topic_entity_tag_id": retry_tag_id,
            }
        )
        _require(
            retry_ok,
            (
                f"Expected outcome='unchanged' and topic_entity_tag_id={created_tag_id!r}, "
                f"got outcome={retry_outcome!r}, topic_entity_tag_id={retry_tag_id!r}."
            ),
        )

        # Step 6: In-place update (negated=False, updated note) -> outcome == "updated".
        v2_note = f"KANBAN-2252 stage smoke v2 ({run_id})"
        v2_payload = build_validate_payload(
            reference_curie=config.reference,
            topic=config.topic,
            mod_abbreviation=config.mod,
            negated=False,
            note=v2_note,
        )
        update_resp = requester(
            "POST",
            f"{validated_base_url}/topic_entity_tag/validate",
            headers=_bearer_headers(token),
            json_body=v2_payload,
            timeout=config.timeout_seconds,
        )
        if update_resp.status_code != 200:
            snippet = _truncate_redacted(
                update_resp.text, secret_values, config.error_text_limit
            )
            steps.append(
                {
                    "step": "update_tag",
                    "ok": False,
                    "status_code": update_resp.status_code,
                }
            )
            raise TopicEntityTagWriteSmokeFailure(
                f"In-place update POST failed: HTTP {update_resp.status_code} {snippet}"
            )
        update_body = _json_object_response(
            update_resp,
            context="Update POST /topic_entity_tag/validate",
            secret_values=secret_values,
            error_text_limit=config.error_text_limit,
        )
        update_outcome = update_body.get("outcome")
        update_tag_id = update_body.get("topic_entity_tag_id")
        update_ok = update_outcome == "updated" and str(update_tag_id) == str(created_tag_id)
        steps.append(
            {
                "step": "update_tag",
                "ok": update_ok,
                "status_code": update_resp.status_code,
                "outcome": update_outcome,
                "topic_entity_tag_id": update_tag_id,
            }
        )
        _require(
            update_ok,
            (
                f"Expected outcome='updated' and topic_entity_tag_id={created_tag_id!r}, "
                f"got outcome={update_outcome!r}, topic_entity_tag_id={update_tag_id!r}."
            ),
        )

        # Step 7: GET /topic_entity_tag/{id} readback verification against v2 fields.
        encoded_id = urllib.parse.quote(str(created_tag_id), safe="")
        get_resp = requester(
            "GET",
            f"{validated_base_url}/topic_entity_tag/{encoded_id}",
            headers=_bearer_headers(token),
            timeout=config.timeout_seconds,
        )
        if get_resp.status_code != 200:
            snippet = _truncate_redacted(
                get_resp.text, secret_values, config.error_text_limit
            )
            steps.append(
                {
                    "step": "readback_tag",
                    "ok": False,
                    "status_code": get_resp.status_code,
                }
            )
            raise TopicEntityTagWriteSmokeFailure(
                f"GET /topic_entity_tag/{created_tag_id} failed: "
                f"HTTP {get_resp.status_code} {snippet}"
            )
        get_body = _json_object_response(
            get_resp,
            context=f"GET /topic_entity_tag/{created_tag_id}",
            secret_values=secret_values,
            error_text_limit=config.error_text_limit,
        )
        mismatches: list[str] = []
        if str(get_body.get("topic_entity_tag_id")) != str(created_tag_id):
            mismatches.append(
                f"topic_entity_tag_id={get_body.get('topic_entity_tag_id')!r} != {created_tag_id!r}"
            )
        if get_body.get("reference_curie") != config.reference:
            mismatches.append(
                f"reference_curie={get_body.get('reference_curie')!r} != {config.reference!r}"
            )
        if get_body.get("topic") != config.topic:
            mismatches.append(f"topic={get_body.get('topic')!r} != {config.topic!r}")
        if get_body.get("negated") is not False:
            mismatches.append(f"negated={get_body.get('negated')!r} != False")
        if get_body.get("note") != v2_note:
            mismatches.append(f"note={get_body.get('note')!r} != {v2_note!r}")

        steps.append(
            {
                "step": "readback_tag",
                "ok": not mismatches,
                "status_code": get_resp.status_code,
                "topic_entity_tag_id": get_body.get("topic_entity_tag_id"),
                "reference_curie": get_body.get("reference_curie"),
                "topic": get_body.get("topic"),
                "negated": get_body.get("negated"),
                "note_matches_v2": get_body.get("note") == v2_note,
            }
        )
        _require(
            not mismatches,
            f"GET /topic_entity_tag/{created_tag_id} readback mismatch: {'; '.join(mismatches)}",
        )

        status = "pass"
        exit_code = 0
    except Exception as exc:
        status = "fail"
        exit_code = 1
        secret_values = (
            token or "",
            config.id_token or "",
            config.curator_password or "",
            config.client_secret or "",
        )
        summary["error"] = {
            "type": type(exc).__name__,
            "message": _truncate_redacted(
                str(exc),
                secret_values,
                config.error_text_limit,
            ),
        }
    finally:
        # Step 8: Guaranteed cleanup of any tag created during this run.
        secret_values = (
            token or "",
            config.id_token or "",
            config.curator_password or "",
            config.client_secret or "",
        )
        if created_tag_ids and validated_base_url and token:
            summary["cleanup"]["attempted"] = True
            if summary["topic_entity_tag_id"] is None:
                summary["topic_entity_tag_id"] = created_tag_ids[0]
            all_deleted = True
            all_verified_404 = True
            for tag_id_to_clean in created_tag_ids:
                encoded_id = urllib.parse.quote(str(tag_id_to_clean), safe="")
                tag_deleted = False
                tag_verified_404 = False
                tag_delete_status: int | None = None
                tag_verify_status: int | None = None
                try:
                    delete_resp = requester(
                        "DELETE",
                        f"{validated_base_url}/topic_entity_tag/{encoded_id}",
                        headers=_bearer_headers(token),
                        timeout=config.timeout_seconds,
                    )
                    tag_delete_status = delete_resp.status_code
                    tag_deleted = delete_resp.status_code in {200, 204}
                    summary["cleanup"]["delete_status_code"] = delete_resp.status_code
                    if not tag_deleted:
                        snippet = _truncate_redacted(
                            delete_resp.text, secret_values, config.error_text_limit
                        )
                        cleanup_failures.append(
                            f"DELETE /topic_entity_tag/{tag_id_to_clean} returned "
                            f"HTTP {delete_resp.status_code}: {snippet}"
                        )
                    else:
                        verify_resp = requester(
                            "GET",
                            f"{validated_base_url}/topic_entity_tag/{encoded_id}",
                            headers=_bearer_headers(token),
                            timeout=config.timeout_seconds,
                        )
                        tag_verify_status = verify_resp.status_code
                        tag_verified_404 = verify_resp.status_code == 404
                        summary["cleanup"]["verify_status_code"] = verify_resp.status_code
                        if not tag_verified_404:
                            snippet = _truncate_redacted(
                                verify_resp.text, secret_values, config.error_text_limit
                            )
                            cleanup_failures.append(
                                f"Post-delete GET /topic_entity_tag/{tag_id_to_clean} returned "
                                f"HTTP {verify_resp.status_code} (expected 404): {snippet}"
                            )
                except Exception as cleanup_exc:
                    cleanup_failures.append(
                        _truncate_redacted(
                            f"Cleanup failed for tag {tag_id_to_clean}: "
                            f"{type(cleanup_exc).__name__}: {cleanup_exc}",
                            secret_values,
                            config.error_text_limit,
                        )
                    )

                all_deleted = all_deleted and tag_deleted
                all_verified_404 = all_verified_404 and tag_verified_404
                steps.append(
                    {
                        "step": "cleanup_delete_and_verify_404",
                        "ok": tag_deleted and tag_verified_404,
                        "topic_entity_tag_id": tag_id_to_clean,
                        "delete_status_code": tag_delete_status,
                        "verify_status_code": tag_verify_status,
                    }
                )

            summary["cleanup"]["deleted"] = all_deleted
            summary["cleanup"]["verified_404"] = all_verified_404

        if cleanup_failures:
            status = "fail"
            exit_code = 1

        summary["overall_status"] = status
        summary = _redact_summary(summary, secret_values)

    return TopicEntityTagWriteSmokeResult(exit_code=exit_code, summary=summary)


def main(argv: Sequence[str] | None = None) -> int:
    config = config_from_args(parse_args(argv))
    result = run_smoke(config)
    print(json.dumps(result.summary, indent=2, sort_keys=True))
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
