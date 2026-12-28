"""Unit tests for auth API endpoint handlers and edge paths."""

from unittest.mock import AsyncMock, Mock

import importlib
import logging
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, Response
from fastapi.security import SecurityScopes
from fastapi.testclient import TestClient
from auth_runtime.browser import REFRESH_COOKIE_NAME, SESSION_COOKIE_NAME, install_session_refresh_middleware

auth_api = importlib.import_module("src.api.auth")
TokenSet = importlib.import_module("auth_runtime.base").TokenSet


def _request(headers=None, cookies=None, base_url="https://app.example.org/", query_params=None):
    return SimpleNamespace(headers=headers or {}, cookies=cookies or {}, base_url=base_url, query_params=query_params or {})


def _assert_logout_cookie_expired(set_cookie_headers, cookie_name):
    header = next((value for value in set_cookie_headers if value.startswith(f"{cookie_name}=")), None)
    assert header is not None, f"Missing Set-Cookie header for {cookie_name}"

    cookie = SimpleCookie()
    cookie.load(header)
    morsel = cookie[cookie_name]
    expires_at = parsedate_to_datetime(morsel["expires"])
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    assert morsel.value == ""
    assert morsel["max-age"] == "0"
    assert morsel["path"] == "/"
    assert morsel["samesite"].lower() == "lax"
    assert expires_at <= datetime.now(timezone.utc)


def _assert_logout_cookies_expired(set_cookie_headers):
    _assert_logout_cookie_expired(set_cookie_headers, SESSION_COOKIE_NAME)
    _assert_logout_cookie_expired(set_cookie_headers, REFRESH_COOKIE_NAME)


@pytest.fixture
def logout_client():
    app = FastAPI()
    install_session_refresh_middleware(app, get_secure_cookies_fn=lambda: True)
    app.include_router(auth_api.router)
    with TestClient(app, base_url="https://app.example.org", follow_redirects=False) as client:
        yield client


@pytest.fixture(autouse=True)
def _reset_auth_provider_state():
    auth_api.reset_auth_provider_cache()
    try:
        yield
    finally:
        auth_api.reset_auth_provider_cache()


def test_get_provider_or_503_caches_success(monkeypatch):
    provider = SimpleNamespace(provider_name="oidc")
    calls = {"count": 0}

    def _factory():
        calls["count"] += 1
        return provider

    monkeypatch.setattr(auth_api, "create_auth_provider", _factory)
    first = auth_api._get_provider_or_503()
    second = auth_api._get_provider_or_503()
    assert first is provider
    assert second is provider
    assert calls["count"] == 1


@pytest.mark.parametrize("method,path", [("POST", "/api/auth/logout"), ("GET", "/api/auth/logout/redirect")])
@pytest.mark.parametrize("report_fails", [False, True])
def test_logout_cached_provider_failure(logout_client, monkeypatch, caplog, method, path, report_fails):
    factory = Mock(side_effect=ValueError("sensitive-provider-credential"))
    report = Mock(side_effect=RuntimeError("sensitive-report-error") if report_fails else None)
    monkeypatch.setattr(auth_api, "create_auth_provider", factory)
    monkeypatch.setattr(auth_api, "report_runtime_exception", report)

    for _ in range(2):
        for name in (SESSION_COOKIE_NAME, REFRESH_COOKIE_NAME):
            logout_client.cookies.set(name, f"sensitive-{name}", domain="app.example.org", path="/")
        response = logout_client.request(method, path)
        assert response.status_code == 503
        assert response.json() == {"detail": "Authentication not configured"}
        _assert_logout_cookies_expired(response.headers.get_list("set-cookie"))
        assert not logout_client.cookies

    factory.assert_called_once_with()
    report.assert_called_once()
    reported, = report.call_args.args
    assert str(reported) == "Authentication provider operation failed"
    assert reported.__cause__ is None and reported.__context__ is None
    assert report.call_args.kwargs == {
        "component": "authentication", "operation": "auth_configuration", "level": "error",
        "context": {"type": "ValueError"}, "include_request": False,
    }
    assert "sensitive-" not in caplog.text
    auth_logs = [record for record in caplog.records if record.name == auth_api.logger.name]
    assert len(auth_logs) == 1
    assert auth_logs[0].sentry_skip_event is True


@pytest.mark.asyncio
async def test_login_requires_configured_auth(monkeypatch):
    monkeypatch.setattr(auth_api, "is_auth_configured", lambda: False)
    with pytest.raises(HTTPException) as exc:
        await auth_api.login(_request())
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_login_handles_provider_url_generation_failure(monkeypatch):
    class _Provider:
        def get_login_url(self, *_args, **_kwargs):
            raise RuntimeError("provider down")

    async def _direct_threadpool(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(auth_api, "is_auth_configured", lambda: True)
    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: _Provider())
    monkeypatch.setattr(auth_api, "run_in_threadpool", _direct_threadpool)

    with pytest.raises(HTTPException) as exc:
        await auth_api.login(_request())
    assert exc.value.status_code == 503
    assert "provider unavailable" in exc.value.detail.lower()


@pytest.mark.asyncio
async def test_login_sets_pkce_and_state_cookies(monkeypatch):
    class _Provider:
        def get_login_url(self, state, code_challenge, method):
            assert state
            assert code_challenge
            assert method == "S256"
            return "https://issuer.example.org/authorize"

    async def _direct_threadpool(func, *args, **kwargs):
        return func(*args, **kwargs)

    generated = iter(["verifier-1", "state-1"])
    monkeypatch.setattr(auth_api, "is_auth_configured", lambda: True)
    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: _Provider())
    monkeypatch.setattr(auth_api, "run_in_threadpool", _direct_threadpool)
    monkeypatch.setattr(auth_api.secrets, "token_urlsafe", lambda _n: next(generated))
    monkeypatch.setattr(auth_api, "get_secure_cookies", lambda: False)

    monkeypatch.setattr(auth_api, "get_auth_oauth_cookie_max_age_seconds", lambda: 321)
    monkeypatch.setenv("AUTH_OAUTH_COOKIE_MAX_AGE_SECONDS", "invalid")

    response = await auth_api.login(_request())
    assert response.status_code == 302
    assert str(response.headers["location"]) == "https://issuer.example.org/authorize"
    set_cookie_headers = response.headers.getlist("set-cookie")
    assert any(header.startswith("oauth_state=") for header in set_cookie_headers)
    assert any(header.startswith("oauth_code_verifier=") for header in set_cookie_headers)
    assert all(
        "Max-Age=321" in header
        for header in set_cookie_headers
        if header.startswith(("oauth_state=", "oauth_code_verifier=", "oauth_destination="))
    )


@pytest.mark.asyncio
async def test_callback_redirects_to_login_when_oauth_state_missing():
    response = await auth_api.callback(
        request=_request(cookies={}),
        response=Response(),
        code="code",
        state="state",

    )
    assert response.status_code == 302
    assert str(response.headers["location"]) == "/api/auth/login"


@pytest.mark.asyncio
async def test_callback_redirects_to_login_on_state_mismatch():
    response = await auth_api.callback(
        request=_request(cookies={"oauth_state": "wrong", "oauth_code_verifier": "verifier"}),
        response=Response(),
        code="code",
        state="state",

    )
    assert response.status_code == 302
    assert str(response.headers["location"]) == "/api/auth/login"


@pytest.mark.asyncio
async def test_callback_redirects_when_code_verifier_missing():
    response = await auth_api.callback(
        request=_request(cookies={"oauth_state": "state"}),
        response=Response(),
        code="code",
        state="state",

    )
    assert response.status_code == 302
    assert str(response.headers["location"]) == "/api/auth/login"


@pytest.mark.asyncio
@pytest.mark.parametrize("destination,expected", [("home", "/"), ("cost", "/cost/"), ("https://evil.invalid", "/")])
async def test_callback_success_sets_auth_cookie_and_clears_pkce(monkeypatch, destination, expected):
    class _Provider:
        async def handle_callback(self, _code, _verifier):
            return TokenSet(id_token="jwt-token")

        async def validate_token(self, _token):
            return {"sub": "user-123"}

        def extract_principal(self, _claims):
            return SimpleNamespace(subject="user-123", email="u@example.org", display_name="User", groups=[])

    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: _Provider())
    monkeypatch.setattr(auth_api, "provision_user_async", AsyncMock(side_effect=lambda principal: SimpleNamespace(auth_sub=principal.subject)))
    monkeypatch.setattr(auth_api, "get_secure_cookies", lambda: False)
    monkeypatch.setattr(auth_api, "get_auth_session_cookie_max_age_seconds", lambda: 654)
    monkeypatch.setenv("AUTH_SESSION_COOKIE_MAX_AGE_SECONDS", "invalid")

    response = await auth_api.callback(
        request=_request(cookies={"oauth_state": "state", "oauth_code_verifier": "verifier", "oauth_destination": destination}),
        response=Response(),
        code="code",
        state="state",

    )
    assert response.status_code == 302
    assert str(response.headers["location"]) == expected
    set_cookie_headers = response.headers.getlist("set-cookie")
    assert any(header.startswith("auth_token=jwt-token") for header in set_cookie_headers)
    assert any(
        header.startswith("auth_token=jwt-token") and "Max-Age=654" in header
        for header in set_cookie_headers
    )
    assert any(header.startswith("oauth_state=") for header in set_cookie_headers)
    assert any(header.startswith("oauth_code_verifier=") for header in set_cookie_headers)


@pytest.mark.asyncio
async def test_callback_raises_for_provider_failure(monkeypatch, caplog):
    class _Provider:
        async def handle_callback(self, _code, _verifier):
            raise RuntimeError("bad exchange")

        async def validate_token(self, _token):
            return {}

        def extract_principal(self, _claims):
            return SimpleNamespace(subject="unused")

    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: _Provider())
    caplog.set_level(logging.ERROR, logger=auth_api.logger.name)

    with pytest.raises(HTTPException) as exc:
        await auth_api.callback(
            request=_request(cookies={"oauth_state": "state", "oauth_code_verifier": "verifier"}),
            response=Response(),
            code="code",
            state="state",

        )
    assert exc.value.status_code == 400
    assert exc.value.detail == "Authentication callback failed"
    assert "bad exchange" in caplog.text


@pytest.mark.asyncio
async def test_callback_raises_when_principal_subject_missing(monkeypatch):
    class _Provider:
        async def handle_callback(self, _code, _verifier):
            return TokenSet(id_token="jwt-token")

        async def validate_token(self, _token):
            return {"sub": "missing"}

        def extract_principal(self, _claims):
            return SimpleNamespace(subject="")

    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: _Provider())

    with pytest.raises(HTTPException) as exc:
        await auth_api.callback(
            request=_request(cookies={"oauth_state": "state", "oauth_code_verifier": "verifier"}),
            response=Response(),
            code="code",
            state="state",

        )
    assert exc.value.status_code == 400


def test_build_mock_user_attribute_error():
    user = auth_api._build_mock_user({"sub": "abc"})
    assert user.sub == "abc"
    with pytest.raises(AttributeError):
        _ = user.missing


def test_with_group_claim_aliases_includes_cognito_fallback(monkeypatch):
    monkeypatch.setattr(auth_api, "get_group_claim_key", lambda: "custom:groups")
    payload = auth_api._with_group_claim_aliases({"sub": "u"}, ["devs"])
    assert payload["custom:groups"] == ["devs"]
    assert payload["groups"] == ["devs"]
    assert payload["cognito:groups"] == ["devs"]


@pytest.mark.asyncio
async def test_get_user_from_cookie_impl_dev_mode_unknown_group_fallback(monkeypatch):
    monkeypatch.delenv("TESTING_API_KEY", raising=False)
    monkeypatch.setattr(auth_api, "is_dev_mode", lambda: True)
    monkeypatch.setenv("DEV_USER_GROUPS", "WB")
    monkeypatch.setattr(auth_api, "get_group", lambda _id: None)

    user = await auth_api._get_user_from_cookie_impl(_request(), SecurityScopes())
    assert "wb-curators" in user["groups"]


@pytest.mark.asyncio
async def test_get_user_from_cookie_impl_rejects_principal_missing_subject(monkeypatch, caplog):
    class _Provider:
        async def validate_token(self, _token):
            return {"ok": True}

        def extract_principal(self, _claims):
            return SimpleNamespace(subject="", email="u@example.org", display_name="User", provider="oidc", groups=[])

    monkeypatch.delenv("TESTING_API_KEY", raising=False)
    monkeypatch.setattr(auth_api, "is_dev_mode", lambda: False)
    monkeypatch.setattr(auth_api, "is_auth_configured", lambda: True)
    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: _Provider())
    caplog.set_level(logging.INFO, logger=auth_api.logger.name)

    with pytest.raises(HTTPException) as exc:
        await auth_api._get_user_from_cookie_impl(_request(cookies={"auth_token": "jwt"}), SecurityScopes())
    assert exc.value.status_code == 401
    assert len(
        [
            record
            for record in caplog.records
            if record.message == "Authentication token rejected"
            and record.reason == "missing_subject"
        ]
    ) == 1
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


def test_logout_success_clears_cookies_and_returns_provider_logout_url(monkeypatch, logout_client):
    class _Provider:
        redirect_uri = "https://issuer.example.org/callback"

        def get_logout_url(self, redirect_uri):
            return f"https://issuer.example.org/logout?redirect={redirect_uri}"

    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: _Provider())
    logout_client.cookies.set(SESSION_COOKIE_NAME, "session", domain="app.example.org", path="/")
    result = logout_client.post("/api/auth/logout")
    payload = result.json()
    assert payload["status"] == "logged_out"
    assert "issuer.example.org/logout" in payload["logout_url"]
    set_cookie_headers = result.headers.get_list("set-cookie")
    _assert_logout_cookies_expired(set_cookie_headers)


def test_logout_endpoint_allows_missing_auth_cookie(monkeypatch, logout_client):
    class _Provider:
        redirect_uri = "https://issuer.example.org/callback"

        def get_logout_url(self, redirect_uri):
            return f"https://issuer.example.org/logout?redirect={redirect_uri}"

    monkeypatch.delenv("TESTING_API_KEY", raising=False)
    monkeypatch.setattr(auth_api, "is_dev_mode", lambda: False)
    monkeypatch.setattr(auth_api, "is_auth_configured", lambda: True)
    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: _Provider())

    response = logout_client.post("/api/auth/logout")
    assert response.status_code == 200
    assert response.json()["status"] == "logged_out"
    assert "issuer.example.org/logout" in response.json()["logout_url"]
    set_cookie_headers = response.headers.get_list("set-cookie")
    _assert_logout_cookies_expired(set_cookie_headers)


def test_logout_redirect_clears_cookies_and_redirects_to_provider_logout_url(monkeypatch, logout_client):
    class _Provider:
        redirect_uri = "https://issuer.example.org/callback"

        def get_logout_url(self, redirect_uri):
            return f"https://issuer.example.org/logout?redirect={redirect_uri}"

    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: _Provider())

    response = logout_client.get("/api/auth/logout/redirect")
    assert response.status_code == 302
    assert (
        str(response.headers["location"])
        == "https://issuer.example.org/logout?redirect=https://issuer.example.org/"
    )
    set_cookie_headers = response.headers.get_list("set-cookie")
    _assert_logout_cookies_expired(set_cookie_headers)


def test_logout_redirect_uses_app_root_when_provider_has_no_logout_url(monkeypatch, logout_client):
    captured = {}

    class _Provider:
        redirect_uri = "https://login.example.org/callback"

        def get_logout_url(self, redirect_uri):
            captured["redirect_uri"] = redirect_uri
            return None

    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: _Provider())

    response = logout_client.get("/api/auth/logout/redirect")
    assert response.status_code == 302
    assert captured["redirect_uri"] == "https://login.example.org/"
    assert str(response.headers["location"]) == "https://app.example.org/"
    set_cookie_headers = response.headers.get_list("set-cookie")
    _assert_logout_cookies_expired(set_cookie_headers)


def test_auth_compat_get_user_property_returns_impl():
    assert auth_api.auth.get_user is auth_api._get_user_from_cookie_impl


@pytest.mark.asyncio
async def test_browser_auth_rejects_retired_cognito_cookie(monkeypatch):
    monkeypatch.setattr(auth_api, "is_dev_mode", lambda: False)
    monkeypatch.setattr(auth_api, "is_auth_configured", lambda: True)
    with pytest.raises(HTTPException) as exc:
        await auth_api._get_user_from_cookie_impl(_request(cookies={"cognito_token": "legacy-token"}))
    assert exc.value.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,expected", [("timeout", True), ("server", True), ("invalid_grant", False), ("invalid_token", False), ("malformed", True)])
@pytest.mark.parametrize("report_fails", [False, True])
async def test_callback_operational_reporting_preserves_response(monkeypatch, kind, expected, report_fails):
    import httpx
    from auth_runtime.oidc import OIDCProviderResponseError
    from jwt.exceptions import InvalidTokenError
    errors = {
        "timeout": httpx.ConnectTimeout("sensitive-provider-details"),
        "server": httpx.HTTPStatusError("sensitive-provider-details", request=httpx.Request("POST", "https://example.org/token"), response=httpx.Response(503)),
        "invalid_grant": httpx.HTTPStatusError("sensitive-provider-details", request=httpx.Request("POST", "https://example.org/token"), response=httpx.Response(400, json={"error": "invalid_grant"})),
        "invalid_token": InvalidTokenError("sensitive-provider-details"),
        "malformed": OIDCProviderResponseError("sensitive-provider-details"),
    }
    async def fail(*args):
        raise errors[kind]
    calls = []
    def report(exc, **kwargs):
        calls.append((str(exc), kwargs))
        if report_fails:
            raise RuntimeError("report failed")
    monkeypatch.setattr(auth_api, "authenticate_callback", fail)
    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: object())
    monkeypatch.setattr(auth_api, "report_runtime_exception", report)
    with pytest.raises(HTTPException) as caught:
        await auth_api.callback(_request(cookies={"oauth_state": "s", "oauth_code_verifier": "v"}), Response(), "c", "s")
    assert caught.value.status_code == 400
    assert bool(calls) == expected
    assert "sensitive-provider-details" not in str(calls)


@pytest.mark.asyncio
async def test_login_outage_report_cannot_break_503(monkeypatch):
    import httpx
    from unittest.mock import Mock
    provider = SimpleNamespace(get_login_url=Mock(side_effect=httpx.ConnectTimeout("sensitive")))
    monkeypatch.setattr(auth_api, "is_auth_configured", lambda: True)
    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: provider)
    report = Mock(side_effect=RuntimeError("report failed"))
    monkeypatch.setattr(auth_api, "report_runtime_exception", report)
    with pytest.raises(HTTPException) as caught:
        await auth_api.login(_request())
    assert caught.value.status_code == 503 and report.call_count == 1
    assert report.call_args.kwargs["operation"] == "login"


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 404])
@pytest.mark.parametrize("operation", ["login", "callback"])
@pytest.mark.parametrize("report_fails", [False, True])
async def test_discovery_http_failure_reporting_preserves_response(
    monkeypatch, caplog, status_code, operation, report_fails,
):
    import httpx
    from unittest.mock import Mock
    from auth_runtime.oidc import OIDCAuthProvider

    provider = OIDCAuthProvider({
        "issuer_url": "https://sensitive-issuer.example.org",
        "client_id": "sensitive-client",
        "client_secret": "sensitive-secret",
    })
    discovery_response = httpx.Response(
        status_code, text="sensitive-provider-payload",
        headers={"x-provider-detail": "sensitive-provider-header"},
        request=httpx.Request(
            "GET", f"{provider.issuer_url}/.well-known/openid-configuration",
            headers={"Authorization": "Bearer sensitive-credential"},
        ),
    )
    discovery_get = Mock(return_value=discovery_response)
    monkeypatch.setattr("auth_runtime.oidc.httpx.get", discovery_get)
    monkeypatch.setattr(auth_api, "is_auth_configured", lambda: True)
    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: provider)
    report = Mock(side_effect=RuntimeError("report failed") if report_fails else None)
    monkeypatch.setattr(auth_api, "report_runtime_exception", report)
    caplog.set_level(logging.ERROR, logger=auth_api.logger.name)

    with pytest.raises(HTTPException) as caught:
        if operation == "login":
            await auth_api.login(_request())
        else:
            await auth_api.callback(
                _request(cookies={"oauth_state": "s", "oauth_code_verifier": "sensitive-verifier"}),
                Response(), "sensitive-code", "s",
            )

    assert caught.value.status_code == (503 if operation == "login" else 400)
    assert caught.value.detail == (
        "Authentication provider unavailable" if operation == "login"
        else "Authentication callback failed"
    )
    discovery_get.assert_called_once_with(
        f"{provider.issuer_url}/.well-known/openid-configuration",
        timeout=provider.timeout_seconds,
    )
    assert provider._discovery is None
    assert report.call_count == 1
    reported = report.call_args.args[0]
    assert str(reported) == "Authentication provider operation failed"
    assert reported.__traceback__ is not None
    assert reported.__cause__ is None
    assert reported.__context__ is None
    assert report.call_args.kwargs == {
        "component": "authentication", "operation": operation, "level": "error",
        "context": {"type": "OIDCProviderResponseError"}, "include_request": operation == "login",
    }
    assert "sensitive" not in str(report.call_args)
    assert "sensitive" not in caplog.text
    assert all(getattr(record, "sentry_skip_event", False) for record in caplog.records)


@pytest.fixture
def callback_sentry_events(monkeypatch):
    import sentry_sdk
    from sentry_sdk.transport import Transport
    from src.lib.observability.sentry import before_send

    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", "true")
    events = []

    class MemoryTransport(Transport):
        def capture_envelope(self, envelope):
            events.extend(item.get_event() for item in envelope.items if item.headers["type"] == "event")

    with sentry_sdk.Client(
        dsn="https://public@example.invalid/1", transport=MemoryTransport, before_send=before_send,
        default_integrations=False, include_local_variables=False,
    ) as client, sentry_sdk.isolation_scope() as scope:
        scope.set_client(client)
        scope.add_event_processor(lambda event, hint: {**event, "request": {"query_string": "code=private-code"}})
        yield events


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body,category", [
    (401, {"error": "invalid_client"}, "OIDCClientAuthenticationError"),
    (400, {"error": "invalid_client"}, "OIDCClientAuthenticationError"),
    (400, {"error": "invalid_grant"}, None),
    (401, {"error": "invalid_grant"}, None),
    (403, {"error": "access_denied"}, None),
    (404, {"error": "invalid_grant"}, "OIDCProviderResponseError"),
    (405, {"error": "invalid_grant"}, "OIDCProviderResponseError"),
    (408, {"error": "invalid_grant"}, "OIDCProviderResponseError"),
    (429, {"error": "invalid_grant"}, "OIDCProviderResponseError"),
    (503, {"error": "invalid_grant"}, "OIDCProviderResponseError"),
    (200, {"id_token": "private-id", "refresh_token": ["private-value"]}, "OIDCProviderResponseError"),
])
@pytest.mark.parametrize("report_fails", [False, True])
async def test_callback_token_endpoint_rejection(
    monkeypatch, caplog, callback_sentry_events, status, body, category, report_fails,
):
    import httpx
    from auth_runtime.oidc import OIDCAuthProvider

    provider = OIDCAuthProvider({
        "issuer_url": "https://issuer.example.org", "client_id": "client",
        "client_secret": "private-secret",
    })
    endpoint = "https://issuer.example.org/token"
    provider._discovery = {"token_endpoint": endpoint}
    validate = AsyncMock(return_value={"sub": "curator"})
    monkeypatch.setattr(provider, "validate_token", validate)
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json={
        **body, "error_description": "private-body", "access_token": "private-token",
    }))
    client = httpx.AsyncClient(transport=transport)
    monkeypatch.setattr("auth_runtime.oidc.httpx.AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: provider)
    report = Mock(
        wraps=auth_api.report_runtime_exception,
        side_effect=RuntimeError("private-reporter") if report_fails else None,
    )
    monkeypatch.setattr(auth_api, "report_runtime_exception", report)

    with pytest.raises(HTTPException) as caught:
        await auth_api.callback(
            _request(cookies={"oauth_state": "s", "oauth_code_verifier": "private-verifier"}),
            Response(), "private-code", "s",
        )
    assert (caught.value.status_code, caught.value.detail) == (400, "Authentication callback failed")
    validate.assert_not_awaited()
    assert "private-" not in caplog.text
    assert all(getattr(record, "sentry_skip_event", False) for record in caplog.records)
    if category is None or report_fails:
        assert callback_sentry_events == []
    else:
        event, = callback_sentry_events
        assert event["contexts"]["runtime_exception"] == {
            "component": "authentication", "operation": "callback", "type": category,
        }
        assert "request" not in event
        assert "private-" not in repr(event)
    if category is None:
        report.assert_not_called()
    else:
        report.assert_called_once()
        reported, = report.call_args.args
        assert str(reported) == "Authentication provider operation failed"
        assert reported.__cause__ is reported.__context__ is None
        assert report.call_args.kwargs == {
            "component": "authentication", "operation": "callback", "level": "error",
            "context": {"type": category}, "include_request": False,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("id_token", [{"bad": "shape"}, ["token"], 123, True, None, ""])
async def test_malformed_token_response_is_reported_at_callback(monkeypatch, id_token):
    import httpx
    from unittest.mock import AsyncMock, Mock
    from auth_runtime.oidc import OIDCAuthProvider

    provider = OIDCAuthProvider({
        "issuer_url": "https://issuer.example.org",
        "client_id": "client",
        "redirect_uri": "https://app.example.org/auth/callback",
    })
    monkeypatch.setattr(provider, "_discover_async", AsyncMock(return_value={
        "token_endpoint": "https://issuer.example.org/token",
    }))
    monkeypatch.setattr(provider, "validate_token", AsyncMock(side_effect=AssertionError("invalid token shape reached validation")))
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.post.return_value = httpx.Response(
        200, json={"id_token": id_token},
        request=httpx.Request("POST", "https://issuer.example.org/token"),
    )
    monkeypatch.setattr("auth_runtime.oidc.httpx.AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: provider)
    report = Mock()
    monkeypatch.setattr(auth_api, "report_runtime_exception", report)
    with pytest.raises(HTTPException) as caught:
        await auth_api.callback(
            _request(cookies={"oauth_state": "s", "oauth_code_verifier": "v"}),
            Response(), "c", "s",
        )
    assert caught.value.status_code == 400
    assert report.call_count == 1
    assert report.call_args.kwargs["context"]["type"] == "OIDCProviderResponseError"


def test_logout_reports_provider_failures_without_leaking_tokens_and_clears_cookies(monkeypatch, logout_client):
    from auth_runtime.browser import encrypt_refresh_token

    monkeypatch.setenv("AUTH_REFRESH_COOKIE_KEY", "test-logout-report-key")
    encrypted_refresh = encrypt_refresh_token("sensitive-refresh-secret")
    assert encrypted_refresh is not None

    class _FailingProvider:
        async def revoke_token(self, _token):
            raise RuntimeError("sensitive-revoke-error")

        def get_logout_url(self, _redirect_uri):
            raise RuntimeError("sensitive-logout-url-error")

    report = Mock()
    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: _FailingProvider())
    monkeypatch.setattr(auth_api, "report_runtime_exception", report)

    logout_client.cookies.set(REFRESH_COOKIE_NAME, encrypted_refresh, domain="app.example.org", path="/")
    res = logout_client.post("/api/auth/logout")
    assert res.status_code == 200
    _assert_logout_cookies_expired(res.headers.get_list("set-cookie"))

    operations = [call.kwargs["operation"] for call in report.call_args_list]
    assert operations == ["auth_logout_revoke", "auth_logout"]
    for call in report.call_args_list:
        assert "sensitive-" not in str(call)


@pytest.mark.parametrize(
    "valid_path",
    [
        "/",
        "/open?reference=AGRKB:101000001310396",
        "/open?reference=AGRKB%3A1&reference=PMID%3A2",
        "/weaviate/add-literature?reference=PMID:12345678",
        "/curation?view=mine#section",
        "/paper/%CE%B1",
    ],
)
def test_sanitize_return_path_accepts_same_origin_relative_paths(valid_path):
    assert auth_api.sanitize_return_path(valid_path) == valid_path


@pytest.mark.parametrize(
    "invalid_path",
    [
        None,
        "",
        "   ",
        " /open?reference=AGRKB:1",
        "https://evil.example/open",
        "http://evil.example/open",
        "//evil.example/open",
        "///evil.example/open",
        "/\\evil.example",
        "\\/evil.example",
        "/%5cevil.example",
        "/%2f/evil.example",
        "/.//evil.example",
        "/foo/..//evil.example",
        "/open?reference=α",
        "/open#section—1",
        "javascript:alert(1)",
        "/open\r\nSet-Cookie: evil=1",
        "/open\x00?reference=AGRKB:1",
        "/api/auth",
        "/api/auth/login",
        "/api/auth/callback?code=abc&state=xyz",
        "/API/AUTH/login",
        "/api/auth%2flogin",
        "/foo/../api/auth/login",
        "/" + ("a" * 2100),
    ],
)
def test_sanitize_return_path_rejects_open_redirects_and_auth_loops(invalid_path):
    assert auth_api.sanitize_return_path(invalid_path) is None


@pytest.mark.parametrize("value", ["0", "-1", "12px", "1.5"])
def test_return_path_rejects_invalid_cookie_limit(monkeypatch, value):
    monkeypatch.setenv("AUTH_RETURN_PATH_COOKIE_MAX_CHARS", value)
    with pytest.raises(ValueError, match="AUTH_RETURN_PATH_COOKIE_MAX_CHARS"):
        auth_api.sanitize_return_path("/open")


@pytest.mark.asyncio
@pytest.mark.parametrize("configured,limit", [(None, 2048), ("64", 64), ("3072", 3072)])
async def test_login_and_callback_enforce_cookie_return_path_limit(monkeypatch, configured, limit):
    if configured is None:
        monkeypatch.delenv("AUTH_RETURN_PATH_COOKIE_MAX_CHARS", raising=False)
    else:
        monkeypatch.setenv("AUTH_RETURN_PATH_COOKIE_MAX_CHARS", configured)

    provider = Mock()
    provider.get_login_url.return_value = "https://issuer.example.org/authorize"
    provider.handle_callback = AsyncMock(return_value=TokenSet(id_token="jwt-token"))
    provider.validate_token = AsyncMock(return_value={"sub": "user-123"})
    provider.extract_principal.return_value = SimpleNamespace(subject="user-123")
    monkeypatch.setattr(auth_api, "is_auth_configured", lambda: True)
    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: provider)
    monkeypatch.setattr(auth_api, "provision_user_async", AsyncMock(return_value=SimpleNamespace(auth_sub="user-123")))
    monkeypatch.setattr(auth_api, "get_secure_cookies", lambda: False)

    at_limit = "/" + "a" * (limit - 1)
    for path, accepted in [(at_limit, True), (at_limit + "b", False), ("/api/auth%2flogin", False)]:
        login = await auth_api.login(_request(query_params={"return_to": path}))
        cookies = SimpleCookie()
        for header in login.headers.getlist("set-cookie"):
            cookies.load(header)
        if accepted:
            assert cookies["oauth_return_to"].value == path
        else:
            assert "oauth_return_to" not in cookies

        # Revalidate even a cookie supplied independently of this login.
        callback = await auth_api.callback(
            request=_request(cookies={
                "oauth_state": "state", "oauth_code_verifier": "verifier", "oauth_return_to": path,
            }),
            response=Response(), code="code", state="state",
        )
        assert callback.headers["location"] == (path if accepted else "/")


@pytest.mark.asyncio
async def test_login_sets_and_clears_oauth_return_to_cookie(monkeypatch):
    class _Provider:
        def get_login_url(self, _state, _code_challenge, _method):
            return "https://issuer.example.org/authorize"

    async def _direct_threadpool(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(auth_api, "is_auth_configured", lambda: True)
    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: _Provider())
    monkeypatch.setattr(auth_api, "run_in_threadpool", _direct_threadpool)
    monkeypatch.setattr(auth_api, "get_secure_cookies", lambda: False)
    monkeypatch.setattr(auth_api, "get_auth_oauth_cookie_max_age_seconds", lambda: 321)

    valid_response = await auth_api.login(
        _request(query_params={"return_to": "/open?reference=AGRKB:101000001310396"})
    )
    valid_cookies = valid_response.headers.getlist("set-cookie")
    assert any(
        header.startswith('oauth_return_to="/open?reference=AGRKB:101000001310396"')
        or header.startswith("oauth_return_to=/open?reference=AGRKB:101000001310396")
        for header in valid_cookies
    )

    rejected_response = await auth_api.login(
        _request(
            query_params={"return_to": "//evil.example"},
            cookies={"oauth_return_to": "/open?reference=OLD"},
        )
    )
    rejected_cookies = rejected_response.headers.getlist("set-cookie")
    assert any(
        header.startswith("oauth_return_to=") and "Max-Age=0" in header
        for header in rejected_cookies
    )

    cost_response = await auth_api.login(
        _request(
            query_params={"destination": "cost", "return_to": "/open?reference=AGRKB:1"},
            cookies={"oauth_return_to": "/open?reference=OLD"},
        )
    )
    cost_cookies = cost_response.headers.getlist("set-cookie")
    assert any(
        header.startswith("oauth_return_to=") and "Max-Age=0" in header
        for header in cost_cookies
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("destination", "return_to_cookie", "expected_location"),
    [
        ("home", "/open?reference=AGRKB:101000001310396", "/open?reference=AGRKB:101000001310396"),
        ("home", "//evil.example/phish", "/"),
        ("home", "https://evil.example/phish", "/"),
        ("home", "/api/auth/login", "/"),
        ("cost", "/open?reference=AGRKB:101000001310396", "/cost/"),
    ],
)
async def test_callback_honors_validated_oauth_return_to_and_clears_cookie(
    monkeypatch,
    destination,
    return_to_cookie,
    expected_location,
):
    class _Provider:
        async def handle_callback(self, _code, _verifier):
            return TokenSet(id_token="jwt-token")

        async def validate_token(self, _token):
            return {"sub": "user-123"}

        def extract_principal(self, _claims):
            return SimpleNamespace(subject="user-123", email="u@example.org", display_name="User", groups=[])

    monkeypatch.setattr(auth_api, "_get_provider_or_503", lambda: _Provider())
    monkeypatch.setattr(
        auth_api,
        "provision_user_async",
        AsyncMock(side_effect=lambda principal: SimpleNamespace(auth_sub=principal.subject)),
    )
    monkeypatch.setattr(auth_api, "get_secure_cookies", lambda: False)
    monkeypatch.setattr(auth_api, "get_auth_session_cookie_max_age_seconds", lambda: 654)

    response = await auth_api.callback(
        request=_request(
            cookies={
                "oauth_state": "state",
                "oauth_code_verifier": "verifier",
                "oauth_destination": destination,
                "oauth_return_to": return_to_cookie,
            }
        ),
        response=Response(),
        code="code",
        state="state",
    )

    assert response.status_code == 302
    assert str(response.headers["location"]) == expected_location
    set_cookie_headers = response.headers.getlist("set-cookie")
    assert any(
        header.startswith("oauth_return_to=")
        and "Max-Age=0" in header
        and "HttpOnly" in header
        and "SameSite=lax" in header
        for header in set_cookie_headers
    )
