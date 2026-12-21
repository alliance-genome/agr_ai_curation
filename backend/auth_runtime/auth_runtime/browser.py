"""Shared PKCE, callback validation, refresh-cookie encryption, and browser session handling."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import secrets
import time
from dataclasses import dataclass
from typing import Any, Callable

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from jwt.exceptions import ExpiredSignatureError, MissingRequiredClaimError

from .base import AuthPrincipal, AuthProvider, TokenSet
from .oidc import OIDCProviderResponseError, OIDCRefreshRejectedError, is_operational_auth_failure

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "auth_token"
REFRESH_COOKIE_NAME = "auth_refresh"
DEFAULT_REFRESH_COOKIE_MAX_AGE_SECONDS = 30 * 24 * 60 * 60  # 30 days
DEFAULT_PROACTIVE_REFRESH_WINDOW_SECONDS = 30 * 60  # 30 minutes


@dataclass
class _InflightRefresh:
    task: asyncio.Task[TokenSet]
    proactive_report_claimed: bool = False


_INFLIGHT_REFRESHES: dict[str, _InflightRefresh] = {}


def _clear_refresh_coalescing_state() -> None:
    """Reset in-process refresh coalescing state (intended for unit tests)."""
    _INFLIGHT_REFRESHES.clear()


def _parse_int_env(name: str, default: int, *, minimum: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return max(minimum, default)
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    return max(minimum, parsed)


def create_pkce() -> tuple[str, str, str]:
    verifier = secrets.token_urlsafe(32)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    return secrets.token_urlsafe(32), verifier, challenge


def set_oauth_cookies(
    response: Any, state: str, verifier: str, *, secure: bool, max_age: int | None = None
) -> None:
    if max_age is None:
        max_age = max(1, int(os.getenv("AUTH_OAUTH_COOKIE_MAX_AGE_SECONDS", "600")))
    for key, value in (("oauth_state", state), ("oauth_code_verifier", verifier)):
        response.set_cookie(
            key=key,
            value=value,
            httponly=True,
            secure=secure,
            samesite="lax",
            max_age=max_age,
        )


async def authenticate_callback(
    provider: AuthProvider, code: str, verifier: str
) -> tuple[TokenSet, AuthPrincipal]:
    tokens = await provider.handle_callback(code, verifier)
    claims = await provider.validate_token(tokens.id_token)
    principal = provider.extract_principal(claims)
    return tokens, principal


def get_refresh_cookie_max_age_seconds() -> int:
    return _parse_int_env(
        "AUTH_REFRESH_COOKIE_MAX_AGE_SECONDS",
        DEFAULT_REFRESH_COOKIE_MAX_AGE_SECONDS,
        minimum=60,
    )


def get_proactive_refresh_window_seconds() -> int:
    return _parse_int_env(
        "AUTH_PROACTIVE_REFRESH_WINDOW_SECONDS",
        DEFAULT_PROACTIVE_REFRESH_WINDOW_SECONDS,
        minimum=0,
    )


def _derive_fernet_key(raw_secret: str) -> bytes:
    digest = hashlib.sha256(f"agr-ai-curation-refresh-v1:{raw_secret}".encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def _get_refresh_cipher() -> MultiFernet | None:
    """Build a rotation-capable MultiFernet cipher for the browser refresh cookie.

    Reads ONLY the dedicated AUTH_REFRESH_COOKIE_KEYS (comma-separated, primary first)
    and AUTH_REFRESH_COOKIE_KEY env vars. Never derives keys from provider client secrets
    so main backend and TraceReview cannot diverge or silently wipe each other's cookie.
    When neither dedicated setting is configured, refresh cookies are disabled.
    """
    dedicated_keys: list[str] = []
    multi = os.getenv("AUTH_REFRESH_COOKIE_KEYS", "").strip()
    if multi:
        dedicated_keys.extend(part.strip() for part in multi.split(",") if part.strip())

    single = os.getenv("AUTH_REFRESH_COOKIE_KEY", "").strip()
    if single and single not in dedicated_keys:
        dedicated_keys.append(single)

    if not dedicated_keys:
        return None

    return MultiFernet([Fernet(_derive_fernet_key(k)) for k in dedicated_keys])


def encrypt_refresh_token(refresh_token: str) -> str | None:
    if not refresh_token:
        return None
    cipher = _get_refresh_cipher()
    if cipher is None:
        return None
    return cipher.encrypt(refresh_token.encode("utf-8")).decode("ascii")


def decrypt_refresh_token(cookie_value: str | None) -> str | None:
    if not cookie_value:
        return None
    cipher = _get_refresh_cipher()
    if cipher is None:
        return None
    try:
        return cipher.decrypt(
            cookie_value.encode("ascii"),
            ttl=get_refresh_cookie_max_age_seconds(),
        ).decode("utf-8")
    except (InvalidToken, UnicodeError, ValueError):
        return None


def set_session_cookie(
    response: Any,
    token: str,
    *,
    secure: bool,
    max_age: int | None = None,
    refresh_token: str | None = None,
    refresh_max_age: int | None = None,
    delete_oauth_cookies: bool = True,
    clear_missing_refresh: bool = True,
) -> None:
    if max_age is None:
        max_age = _parse_int_env("AUTH_SESSION_COOKIE_MAX_AGE_SECONDS", 86400, minimum=1)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        path="/",
        httponly=True,
        secure=secure,
        samesite="lax",
        max_age=max_age,
    )
    if refresh_token:
        encrypted = encrypt_refresh_token(refresh_token)
        if encrypted:
            response.set_cookie(
                key=REFRESH_COOKIE_NAME,
                value=encrypted,
                path="/",
                httponly=True,
                secure=secure,
                samesite="lax",
                max_age=refresh_max_age
                if refresh_max_age is not None
                else get_refresh_cookie_max_age_seconds(),
            )
        else:
            logger.warning(
                "Refresh token received but no refresh cookie encryption key is configured; "
                "configure AUTH_REFRESH_COOKIE_KEYS or AUTH_REFRESH_COOKIE_KEY to enable silent refresh"
            )
            if clear_missing_refresh:
                response.delete_cookie(
                    key=REFRESH_COOKIE_NAME,
                    path="/",
                    secure=secure,
                    samesite="lax",
                )
    elif clear_missing_refresh:
        response.delete_cookie(
            key=REFRESH_COOKIE_NAME,
            path="/",
            secure=secure,
            samesite="lax",
        )
    if delete_oauth_cookies:
        for key in ("oauth_state", "oauth_code_verifier"):
            response.delete_cookie(key=key, secure=secure, samesite="lax")


def clear_session_cookies(response: Any, *, secure: bool) -> None:
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/", secure=secure, samesite="lax")
    response.delete_cookie(key=REFRESH_COOKIE_NAME, path="/", secure=secure, samesite="lax")


def _coalesce_refresh(provider: AuthProvider, refresh_token: str) -> _InflightRefresh:
    """Coalesce concurrent in-flight refreshes for the same refresh token."""
    cache_key = f"{id(provider)}:{hashlib.sha256(refresh_token.encode('utf-8')).hexdigest()}"

    inflight = _INFLIGHT_REFRESHES.get(cache_key)
    if inflight is None:
        async def _run() -> TokenSet:
            try:
                return await provider.refresh_tokens(refresh_token)
            finally:
                _INFLIGHT_REFRESHES.pop(cache_key, None)

        inflight = _InflightRefresh(asyncio.create_task(_run()))
        _INFLIGHT_REFRESHES[cache_key] = inflight

    return inflight


async def validate_or_refresh_browser_session(
    request: Any,
    provider: AuthProvider,
    *,
    proactive_window_seconds: int | None = None,
    report_proactive_failure: Callable[[str], None] | None = None,
) -> tuple[dict[str, Any], AuthPrincipal]:
    """Validate auth_token cookie, silently refreshing via auth_refresh when expired or near expiry.

    The optional proactive failure reporter receives only the operational exception class name.
    Records refreshed cookies on ``request.state`` so the shared HTTP middleware can attach
    ``Set-Cookie`` headers on any response type (including ``JSONResponse`` and ``StreamingResponse``).
    """
    if proactive_window_seconds is None:
        proactive_window_seconds = get_proactive_refresh_window_seconds()

    is_auth_subrequest = str(request.headers.get("x-auth-subrequest", "")).strip() == "1"
    token = request.cookies.get(SESSION_COOKIE_NAME)
    encrypted_refresh = request.cookies.get(REFRESH_COOKIE_NAME)
    refresh_token = None if is_auth_subrequest else decrypt_refresh_token(encrypted_refresh)
    if not is_auth_subrequest and encrypted_refresh and refresh_token is None:
        request.state._clear_auth_refresh = True

    async def _attempt_refresh(
        inflight: _InflightRefresh, *, proactive: bool = False,
    ) -> tuple[dict[str, Any], AuthPrincipal]:
        try:
            refreshed = await asyncio.shield(inflight.task)
        except OIDCRefreshRejectedError:
            request.state._clear_auth_refresh = True
            raise ExpiredSignatureError("Refresh token rejected by provider") from None
        try:
            claims = await provider.validate_token(refreshed.id_token)
            principal = provider.extract_principal(claims)
            if not principal.subject:
                raise MissingRequiredClaimError("sub")
        except Exception as exc:
            if not proactive or is_operational_auth_failure(exc):
                raise
            # The provider just issued this token in a successful refresh response.
            raise OIDCProviderResponseError("Refresh response contains an invalid ID token") from None

        request.state.refreshed_id_token = refreshed.id_token
        request.state._refreshed_auth_token = refreshed.id_token
        if refreshed.refresh_token:
            request.state._refreshed_auth_refresh = refreshed.refresh_token
        return claims, principal

    if token:
        try:
            claims = await provider.validate_token(token)
            principal = provider.extract_principal(claims)
        except ExpiredSignatureError:
            if not refresh_token:
                raise
            return await _attempt_refresh(_coalesce_refresh(provider, refresh_token))

        exp = claims.get("exp")
        if (
            refresh_token
            and proactive_window_seconds > 0
            and isinstance(exp, (int, float))
            and exp <= time.time() + proactive_window_seconds
        ):
            inflight = _coalesce_refresh(provider, refresh_token)
            try:
                return await _attempt_refresh(inflight, proactive=True)
            except Exception as exc:
                if inflight.proactive_report_claimed or not is_operational_auth_failure(exc):
                    return claims, principal
                failure_type = type(exc).__name__
                logger.warning(
                    "Proactive token refresh failed while current token is still valid: %s",
                    failure_type,
                    extra={"sentry_skip_event": True},
                )
                if report_proactive_failure is not None:
                    # Only the exchange is shared. Each request validates replacement tokens separately.
                    if inflight.task.done() and inflight.task.exception() is exc:
                        inflight.proactive_report_claimed = True
                    try:
                        report_proactive_failure(failure_type)
                    except Exception:
                        logger.warning("Proactive refresh failure could not be reported", extra={"sentry_skip_event": True})
        return claims, principal

    if refresh_token:
        return await _attempt_refresh(_coalesce_refresh(provider, refresh_token))

    raise ExpiredSignatureError("Missing authentication token")


def install_session_refresh_middleware(
    app: Any,
    *,
    get_secure_cookies_fn: Callable[[], bool],
    get_session_max_age_fn: Callable[[], int] | None = None,
) -> None:
    """Attach Set-Cookie headers for tokens refreshed during request authentication."""

    @app.middleware("http")
    async def _session_refresh_cookie_middleware(request: Any, call_next: Any):
        response = await call_next(request)
        secure = bool(get_secure_cookies_fn())
        clear_session = getattr(request.state, "_clear_auth_session", False)
        refreshed_token = getattr(request.state, "_refreshed_auth_token", None)
        rotated_refresh = getattr(request.state, "_refreshed_auth_refresh", None)
        clear_refresh = getattr(request.state, "_clear_auth_refresh", False)

        if clear_session:
            clear_session_cookies(response, secure=secure)
        elif refreshed_token:
            max_age = get_session_max_age_fn() if get_session_max_age_fn else None
            set_session_cookie(
                response,
                refreshed_token,
                secure=secure,
                max_age=max_age,
                refresh_token=rotated_refresh,
                delete_oauth_cookies=False,
                clear_missing_refresh=False,
            )
        elif clear_refresh:
            response.delete_cookie(
                key=REFRESH_COOKIE_NAME,
                path="/",
                secure=secure,
                samesite="lax",
            )
        return response
