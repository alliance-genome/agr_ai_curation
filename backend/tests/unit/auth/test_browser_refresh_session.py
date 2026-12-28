"""Unit tests for 30-day encrypted refresh cookies and silent browser session refresh."""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient
from jwt.exceptions import DecodeError, ExpiredSignatureError

from auth_runtime.base import AuthPrincipal, AuthProvider, TokenSet
from auth_runtime.browser import (
    REFRESH_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    _clear_refresh_coalescing_state,
    clear_session_cookies,
    decrypt_refresh_token,
    encrypt_refresh_token,
    install_session_refresh_middleware,
    set_session_cookie,
    validate_or_refresh_browser_session,
)
from auth_runtime.oidc import OIDCAuthProvider, OIDCRefreshRejectedError


@pytest.fixture(autouse=True)
def _reset_coalescing_cache():
    _clear_refresh_coalescing_state()
    yield
    _clear_refresh_coalescing_state()


class _StubProvider(AuthProvider):
    def __init__(self, *, validate_fn=None, refresh_fn=None):
        self._validate_fn = validate_fn
        self._refresh_fn = refresh_fn

    def get_login_url(self, state: str, code_challenge: str, code_challenge_method: str = "S256") -> str:
        return "https://idp.example/login"

    async def handle_callback(self, code: str, code_verifier: str) -> TokenSet:
        return TokenSet(id_token="id-tok", refresh_token="ref-tok")

    async def validate_token(self, token: str):
        return await self._validate_fn(token)

    async def refresh_tokens(self, refresh_token: str) -> TokenSet:
        return await self._refresh_fn(refresh_token)

    def extract_principal(self, claims):
        return AuthPrincipal(
            subject=claims["sub"],
            email=claims.get("email"),
            display_name=claims.get("name"),
            provider="stub",
        )

    def get_logout_url(self, redirect_uri=None):
        return "https://idp.example/logout"

    @property
    def provider_name(self) -> str:
        return "stub"


def test_refresh_token_encryption_and_key_rotation(monkeypatch):
    monkeypatch.delenv("AUTH_REFRESH_COOKIE_KEYS", raising=False)
    monkeypatch.setenv("AUTH_REFRESH_COOKIE_KEY", "old-key-material")
    encrypted = encrypt_refresh_token("refresh-secret-value")
    assert encrypted is not None
    assert "refresh-secret-value" not in encrypted
    assert decrypt_refresh_token(encrypted) == "refresh-secret-value"

    # Rotating to a new primary key while retaining old key still decrypts existing cookies.
    monkeypatch.setenv("AUTH_REFRESH_COOKIE_KEYS", "new-primary-key,old-key-material")
    assert decrypt_refresh_token(encrypted) == "refresh-secret-value"
    assert decrypt_refresh_token("not-a-valid-fernet-token") is None


@pytest.mark.asyncio
async def test_oidc_refresh_tokens_distinguishes_invalid_grant_from_transient_503(monkeypatch):
    provider = OIDCAuthProvider(
        {
            "issuer_url": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_example",
            "client_id": "client-1",
            "client_secret": "client-secret-placeholder",
        }
    )
    provider._discovery = {
        "token_endpoint": "https://auth.example/oauth2/token",
        "issuer": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_example",
    }

    def _mock_client(status_code: int, body: dict):
        req = httpx.Request("POST", "https://auth.example/oauth2/token")
        resp = httpx.Response(status_code, json=body, request=req)
        client = AsyncMock()
        client.__aenter__.return_value.post.return_value = resp
        return client

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _mock_client(200, {"id_token": "fresh-id"}))
    tokens = await provider.refresh_tokens("good-refresh")
    assert tokens.id_token == "fresh-id"

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: _mock_client(400, {"error": "invalid_grant"}),
    )
    with pytest.raises(OIDCRefreshRejectedError):
        await provider.refresh_tokens("revoked-refresh")

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: _mock_client(503, {"error": "temporarily_unavailable"}),
    )
    with pytest.raises(httpx.HTTPStatusError):
        await provider.refresh_tokens("transient-refresh")


def _build_test_app(provider: AuthProvider) -> FastAPI:
    app = FastAPI()
    install_session_refresh_middleware(app, get_secure_cookies_fn=lambda: True)

    async def dep(request: Request):
        try:
            claims, principal = await validate_or_refresh_browser_session(request, provider)
            return {"sub": principal.subject, "exp": claims["exp"]}
        except ExpiredSignatureError:
            raise HTTPException(status_code=401, detail="Not authenticated") from None
        except httpx.HTTPStatusError:
            raise HTTPException(status_code=503, detail="Provider unavailable") from None

    @app.get("/json")
    async def json_route(user=Depends(dep)):
        return JSONResponse(content=user)

    @app.get("/stream")
    async def stream_route(user=Depends(dep)):
        async def gen():
            yield f"data: {user['sub']}\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.post("/clear")
    async def clear_route():
        resp = JSONResponse({"ok": True})
        clear_session_cookies(resp, secure=True)
        return resp

    return app


def test_middleware_sets_refreshed_cookie_on_json_and_streaming_responses(monkeypatch):
    monkeypatch.setenv("AUTH_REFRESH_COOKIE_KEY", "test-key-for-middleware")
    encrypted = encrypt_refresh_token("valid-refresh")
    assert encrypted is not None

    async def validate_fn(tok: str):
        if tok == "expired-id":
            raise ExpiredSignatureError("expired")
        if tok == "fresh-id":
            return {"sub": "user-1", "exp": int(time.time()) + 86400}
        raise AssertionError(f"Unexpected token {tok}")

    async def refresh_fn(rt: str):
        assert rt == "valid-refresh"
        return TokenSet(id_token="fresh-id")

    client = TestClient(_build_test_app(_StubProvider(validate_fn=validate_fn, refresh_fn=refresh_fn)))

    for path in ("/json", "/stream"):
        res = client.get(
            path,
            cookies={SESSION_COOKIE_NAME: "expired-id", REFRESH_COOKIE_NAME: encrypted},
        )
        assert res.status_code == 200
        set_cookies = res.headers.get_list("set-cookie")
        assert any(c.startswith(f"{SESSION_COOKIE_NAME}=fresh-id;") for c in set_cookies)


def test_transient_503_preserves_refresh_cookie_while_invalid_grant_clears_it(monkeypatch):
    monkeypatch.setenv("AUTH_REFRESH_COOKIE_KEY", "test-key-for-errors")
    encrypted = encrypt_refresh_token("some-refresh")
    assert encrypted is not None

    async def always_expired(_tok: str):
        raise ExpiredSignatureError("expired")

    # 1. Transient 503 preserves auth_refresh cookie.
    async def transient_503(_rt: str):
        req = httpx.Request("POST", "https://auth.example/oauth2/token")
        raise httpx.HTTPStatusError("503", request=req, response=httpx.Response(503, request=req))

    c503 = TestClient(_build_test_app(_StubProvider(validate_fn=always_expired, refresh_fn=transient_503)))
    r503 = c503.get("/json", cookies={SESSION_COOKIE_NAME: "expired", REFRESH_COOKIE_NAME: encrypted})
    assert r503.status_code == 503
    assert not any(REFRESH_COOKIE_NAME in c for c in r503.headers.get_list("set-cookie"))

    # 2. Permanent invalid_grant returns 401 and clears auth_refresh cookie.
    async def rejected(_rt: str):
        raise OIDCRefreshRejectedError("invalid_grant")

    c401 = TestClient(_build_test_app(_StubProvider(validate_fn=always_expired, refresh_fn=rejected)))
    r401 = c401.get("/json", cookies={SESSION_COOKIE_NAME: "expired", REFRESH_COOKIE_NAME: encrypted})
    assert r401.status_code == 401
    set_cookies = r401.headers.get_list("set-cookie")
    assert any(REFRESH_COOKIE_NAME in c and "Max-Age=0" in c for c in set_cookies)


@pytest.mark.asyncio
@pytest.mark.parametrize("report_fails", [False, True])
@pytest.mark.parametrize("status,body,failure_type,clear_refresh", [
    (404, {"error": "invalid_grant"}, "OIDCProviderResponseError", False),
    (405, {"error": "invalid_grant"}, "OIDCProviderResponseError", False),
    (408, {"error": "invalid_grant"}, "OIDCProviderResponseError", False),
    (503, {"error": "invalid_grant"}, "HTTPStatusError", False),
    (200, {"id_token": None}, "OIDCProviderResponseError", False),
    (200, {"id_token": "private-id", "refresh_token": {"key": "private-value"}}, "OIDCProviderResponseError", False),
    (200, {"id_token": "private-id", "refresh_token": False}, "OIDCProviderResponseError", False),
    (401, {"error": "invalid_client"}, "OIDCClientAuthenticationError", False),
    (400, {"error": "invalid_grant"}, None, True),
    (401, {"error": "invalid_token"}, None, True),
    (403, {"error": "access_denied"}, None, False),
])
async def test_main_proactive_refresh_failure(
    monkeypatch, caplog, status, body, failure_type, clear_refresh, report_fails,
):
    from src.api import auth

    monkeypatch.setenv("AUTH_REFRESH_COOKIE_KEY", "test-key")
    monkeypatch.setenv("AUTH_PROACTIVE_REFRESH_WINDOW_SECONDS", "300")
    monkeypatch.setattr(auth, "is_dev_mode", lambda: False)
    monkeypatch.setattr(auth, "is_auth_configured", lambda: True)
    provider = OIDCAuthProvider({"issuer_url": "https://issuer.example", "client_id": "client"})
    provider._discovery = {"token_endpoint": "https://issuer.example/token"}
    exp = int(time.time()) + 60
    monkeypatch.setattr(provider, "validate_token", AsyncMock(return_value={"sub": "curator", "exp": exp}))
    monkeypatch.setattr(auth, "_get_provider_or_503", lambda: provider)
    monkeypatch.setattr(auth, "get_group_claim_key", lambda: "groups")
    exchange = Mock(return_value=httpx.Response(status, json={**body, "detail": "private-response"}))
    client = httpx.AsyncClient(transport=httpx.MockTransport(exchange))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)
    report = Mock(side_effect=RuntimeError("private-reporter") if report_fails else None)
    monkeypatch.setattr(auth, "report_runtime_exception", report)
    cookies = {SESSION_COOKIE_NAME: "private-token", REFRESH_COOKIE_NAME: encrypt_refresh_token("private-refresh")}
    requests = [
        SimpleNamespace(cookies=cookies, headers={"Authorization": "private-header"}, state=SimpleNamespace())
        for _ in range(2)
    ]

    users = await asyncio.gather(*(auth._get_user_from_cookie_impl(req) for req in requests))

    assert [(user["sub"], user["exp"]) for user in users] == [("curator", exp)] * 2
    assert provider.validate_token.await_args_list == [call("private-token")] * 2
    exchange.assert_called_once()
    for req in requests:
        assert vars(req.state) == ({"_clear_auth_refresh": True} if clear_refresh else {})
    if failure_type is None:
        report.assert_not_called()
    else:
        report.assert_called_once()
        error, = report.call_args.args
        assert str(error) == "Authentication provider operation failed"
        assert error.__context__ is error.__cause__ is None
        assert report.call_args.kwargs == {
            "component": "authentication", "operation": "auth_proactive_refresh", "level": "error",
            "context": {"type": failure_type}, "include_request": False,
        }
    assert "private-" not in caplog.text
    assert all(getattr(record, "sentry_skip_event", False) for record in caplog.records)


@pytest.mark.asyncio
async def test_proactive_report_claim_is_per_exchange(monkeypatch):
    monkeypatch.setenv("AUTH_REFRESH_COOKIE_KEY", "test-key")
    cookies = {SESSION_COOKIE_NAME: "current", REFRESH_COOKIE_NAME: encrypt_refresh_token("private-refresh")}
    refresh = AsyncMock(side_effect=RuntimeError("private-provider"))
    provider = _StubProvider(
        validate_fn=AsyncMock(return_value={"sub": "curator", "exp": int(time.time()) + 60}),
        refresh_fn=refresh,
    )
    report = Mock(side_effect=RuntimeError("private-reporter"))

    async def authenticate(reporter):
        req = SimpleNamespace(cookies=cookies, headers={}, state=SimpleNamespace())
        return await validate_or_refresh_browser_session(
            req, provider, proactive_window_seconds=300, report_proactive_failure=reporter,
        )

    # A waiter without a reporter must leave the shared failure available to the others.
    for attempt in (1, 2):
        users = await asyncio.gather(authenticate(None), authenticate(report), authenticate(report))
        assert all(principal.subject == "curator" for _, principal in users)
        assert refresh.await_count == attempt
        assert report.call_args_list == [call("RuntimeError")] * attempt


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["malformed", "missing_subject"])
async def test_expired_session_rejects_invalid_replacement(monkeypatch, caplog, reason):
    from src.api import auth

    monkeypatch.setenv("AUTH_REFRESH_COOKIE_KEY", "test-key")
    monkeypatch.setattr(auth, "is_dev_mode", lambda: False)
    monkeypatch.setattr(auth, "is_auth_configured", lambda: True)
    replacement = DecodeError("private-invalid-token") if reason == "malformed" else {"sub": ""}
    provider = _StubProvider(
        validate_fn=AsyncMock(side_effect=[ExpiredSignatureError(), replacement]),
        refresh_fn=AsyncMock(return_value=TokenSet(id_token="private-id", refresh_token="private-rotated")),
    )
    monkeypatch.setattr(auth, "_get_provider_or_503", lambda: provider)
    report = Mock(wraps=auth.raise_sanitized_http_exception)
    monkeypatch.setattr(auth, "raise_sanitized_http_exception", report)
    runtime_report = Mock()
    monkeypatch.setattr(auth, "report_runtime_exception", runtime_report)
    request = SimpleNamespace(
        cookies={SESSION_COOKIE_NAME: "expired", REFRESH_COOKIE_NAME: encrypt_refresh_token("private-refresh")},
        headers={}, state=SimpleNamespace(),
    )

    with caplog.at_level(logging.INFO, logger=auth.logger.name), pytest.raises(HTTPException) as exc:
        await auth._get_user_from_cookie_impl(request)

    assert exc.value.status_code == 401
    assert exc.value.detail == "Invalid authentication token"
    assert vars(request.state) == {}
    assert [r.reason for r in caplog.records if r.message == "Authentication token rejected"] == [reason]
    report.assert_not_called()
    runtime_report.assert_not_called()


def test_dedicated_key_ring_excludes_provider_secret_and_enforces_ttl(monkeypatch):
    monkeypatch.delenv("AUTH_REFRESH_COOKIE_KEYS", raising=False)
    monkeypatch.delenv("AUTH_REFRESH_COOKIE_KEY", raising=False)
    monkeypatch.setenv("COGNITO_CLIENT_SECRET", "provider-secret-only")
    # Provider secrets are never used as a silent fallback encryption key.
    assert encrypt_refresh_token("refresh-via-provider") is None

    monkeypatch.setenv("AUTH_REFRESH_COOKIE_KEYS", "dedicated-primary")
    encrypted_with_dedicated = encrypt_refresh_token("refresh-via-dedicated")
    assert encrypted_with_dedicated is not None
    assert decrypt_refresh_token(encrypted_with_dedicated) == "refresh-via-dedicated"

    # Server-side TTL rejects cookies older than AUTH_REFRESH_COOKIE_MAX_AGE_SECONDS.
    monkeypatch.setenv("AUTH_REFRESH_COOKIE_MAX_AGE_SECONDS", "60")
    from cryptography.fernet import Fernet
    from auth_runtime.browser import _derive_fernet_key, get_refresh_cookie_max_age_seconds

    expired_cookie = Fernet(_derive_fernet_key("dedicated-primary")).encrypt_at_time(
        b"expired-refresh",
        current_time=int(time.time()) - 120,
    ).decode("ascii")
    assert decrypt_refresh_token(expired_cookie) is None

    # Invalid integer env values fail loudly instead of silently masking misconfiguration.
    monkeypatch.setenv("AUTH_REFRESH_COOKIE_MAX_AGE_SECONDS", "not-an-int")
    with pytest.raises(ValueError, match="AUTH_REFRESH_COOKIE_MAX_AGE_SECONDS must be an integer"):
        get_refresh_cookie_max_age_seconds()


def test_login_callback_clears_stale_refresh_cookie_when_omitted(monkeypatch):
    monkeypatch.setenv("AUTH_REFRESH_COOKIE_KEY", "test-login-key")
    resp = Response()
    set_session_cookie(resp, "new-id-token", secure=True, refresh_token=None, clear_missing_refresh=True)
    cookies = [v.decode() for k, v in resp.raw_headers if k == b"set-cookie"]
    assert any(c.startswith(f"{SESSION_COOKIE_NAME}=new-id-token;") for c in cookies)
    assert any(c.startswith(f"{REFRESH_COOKIE_NAME}=") and "Max-Age=0" in c for c in cookies)


@pytest.mark.asyncio
async def test_concurrent_and_staggered_refreshes_coalesce_single_provider_call(monkeypatch):
    monkeypatch.setenv("AUTH_REFRESH_COOKIE_KEY", "test-coalesce-key")
    encrypted = encrypt_refresh_token("rotating-refresh-1")
    assert encrypted is not None

    calls = 0

    async def validate_fn(tok: str):
        if tok == "expired-id":
            raise ExpiredSignatureError("expired")
        return {"sub": "user-1", "exp": int(time.time()) + 3600}

    async def refresh_fn(rt: str):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return TokenSet(id_token="rotated-id-2", refresh_token="rotating-refresh-2")

    provider = _StubProvider(validate_fn=validate_fn, refresh_fn=refresh_fn)

    def make_req():
        return SimpleNamespace(
            cookies={SESSION_COOKIE_NAME: "expired-id", REFRESH_COOKIE_NAME: encrypted},
            headers={},
            state=SimpleNamespace(),
        )

    req1, req2 = make_req(), make_req()
    await asyncio.gather(
        validate_or_refresh_browser_session(req1, provider),
        validate_or_refresh_browser_session(req2, provider),
    )
    assert calls == 1
    assert req1.state.refreshed_id_token == "rotated-id-2"
    assert req2.state.refreshed_id_token == "rotated-id-2"
    assert req1.state._refreshed_auth_refresh == "rotating-refresh-2"
    assert req2.state._refreshed_auth_refresh == "rotating-refresh-2"


@pytest.mark.asyncio
async def test_auth_subrequest_skips_refresh_and_revoke_checks_status(monkeypatch):
    monkeypatch.setenv("AUTH_REFRESH_COOKIE_KEY", "test-subreq-key")
    encrypted = encrypt_refresh_token("valid-refresh")
    assert encrypted is not None

    refresh_called = False

    async def validate_fn(_tok: str):
        raise ExpiredSignatureError("expired")

    async def refresh_fn(_rt: str):
        nonlocal refresh_called
        refresh_called = True
        return TokenSet(id_token="fresh-id")

    req = SimpleNamespace(
        cookies={SESSION_COOKIE_NAME: "expired", REFRESH_COOKIE_NAME: encrypted},
        headers={"x-auth-subrequest": "1"},
        state=SimpleNamespace(),
    )
    with pytest.raises(ExpiredSignatureError):
        await validate_or_refresh_browser_session(req, _StubProvider(validate_fn=validate_fn, refresh_fn=refresh_fn))
    assert not refresh_called

    provider = OIDCAuthProvider(
        {
            "issuer_url": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_example",
            "client_id": "client-1",
            "client_secret": "client-secret-placeholder",
        }
    )
    provider._discovery = {
        "revocation_endpoint": "https://auth.example/oauth2/revoke",
        "issuer": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_example",
    }
    hreq = httpx.Request("POST", "https://auth.example/oauth2/revoke")
    hresp = httpx.Response(503, request=hreq)
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value.post.return_value = hresp
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: mock_client)
    with pytest.raises(httpx.HTTPStatusError):
        await provider.revoke_token("rt-123")


def test_middleware_clears_session_cookies_on_logout_503():
    app = FastAPI()
    install_session_refresh_middleware(app, get_secure_cookies_fn=lambda: True)

    @app.get("/logout-fail")
    async def logout_fail(request: Request):
        request.state._clear_auth_session = True
        raise HTTPException(status_code=503, detail="Authentication provider unavailable")

    client = TestClient(app)
    res = client.get("/logout-fail")
    assert res.status_code == 503
    set_cookies = res.headers.get_list("set-cookie")
    assert any(c.startswith(f"{SESSION_COOKIE_NAME}=") and "Max-Age=0" in c for c in set_cookies)
    assert any(c.startswith(f"{REFRESH_COOKIE_NAME}=") and "Max-Age=0" in c for c in set_cookies)
