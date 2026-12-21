"""Authentication API router with provider abstraction."""

from __future__ import annotations

import logging
import os
import secrets
import threading

from typing import Any, Dict, List, Optional
import posixpath
from urllib.parse import unquote, urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.security import SecurityScopes
from jwt.exceptions import (
    DecodeError,
    ExpiredSignatureError,
    InvalidSignatureError,
    InvalidTokenError,
    MissingRequiredClaimError,
    PyJWKClientConnectionError,
    PyJWKClientError,
)

from auth_runtime.base import AuthProvider
from auth_runtime.oidc import is_operational_auth_failure, is_unknown_signing_key_error
from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error
from auth_runtime.browser import (
    REFRESH_COOKIE_NAME,
    authenticate_callback,
    create_pkce,
    decrypt_refresh_token,
    set_oauth_cookies,
    set_session_cookie,
    validate_or_refresh_browser_session,
)
from src.auth.factory import create_auth_provider
from src.config import get_secure_cookies, is_auth_configured, is_dev_mode
from src.lib.config import get_group
from src.lib.config.groups_loader import get_group_claim_key
from src.lib.http_errors import raise_sanitized_http_exception
from src.lib.openai_agents.config import (
    get_auth_oauth_cookie_max_age_seconds,
    get_auth_return_path_cookie_max_chars,
    get_auth_session_cookie_max_age_seconds,
)
from src.models.sql.database import get_db
from src.services.user_service import provision_user_async


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth", tags=["authentication"])

_provider: Optional[AuthProvider] = None
_provider_failed: bool = False
_provider_lock = threading.Lock()


def expected_token_failure_reason(exc: Exception) -> str:
    """Return a non-sensitive category for expected credential rejection."""
    if isinstance(exc, MissingRequiredClaimError) and exc.claim == "sub":
        return "missing_subject"
    if isinstance(exc, ExpiredSignatureError):
        return "expired"
    if isinstance(exc, InvalidSignatureError):
        return "invalid_signature"
    if isinstance(exc, DecodeError):
        return "malformed"
    return "invalid_claims"


def _get_provider_or_503() -> AuthProvider:
    """Get initialized auth provider or raise 503.

    Initialization failures are cached for the current process lifetime.
    After configuration changes, restart the process to retry initialization.
    """
    global _provider, _provider_failed

    if _provider is None and not _provider_failed:
        with _provider_lock:
            if _provider is None and not _provider_failed:
                try:
                    _provider = create_auth_provider()
                    _provider_failed = False
                    logger.info("Auth provider initialized: %s", _provider.provider_name)
                except Exception as exc:
                    _provider = None
                    _provider_failed = True
                    logger.error("Failed to initialize auth provider", extra={"sentry_skip_event": True})
                    _capture_auth_failure("auth_configuration", type(exc).__name__, include_request=False)

    if _provider is None:
        raise HTTPException(status_code=503, detail="Authentication not configured")
    return _provider


def _report_auth_failure(operation: str, exc: Exception) -> None:
    """Capture outages without promoting expected credential rejection or secrets."""
    if is_operational_auth_failure(exc):
        _capture_auth_failure(operation, type(exc).__name__, include_request=operation != "callback")


def _capture_auth_failure(operation: str, failure_type: str, *, include_request: bool) -> None:
    try:
        report_runtime_exception(
            sanitized_runtime_error("Authentication provider operation failed"),
            component="authentication", operation=operation, level="error",
            context={"type": failure_type},
            include_request=include_request,
        )
    except Exception:
        pass  # Reporting cannot change the authentication response.


_OAUTH_RETURN_TO_COOKIE_NAME = "oauth_return_to"


def sanitize_return_path(raw: Optional[str]) -> Optional[str]:
    """Validate a same-origin relative post-login return path.

    Rejects absolute URLs, protocol-relative URLs, non-ASCII/control characters,
    backslashes, dot-segments, double slashes, and `/api/auth` loops. Returns
    the validated relative path or ``None`` when invalid.
    """
    if not isinstance(raw, str) or not raw or len(raw) > get_auth_return_path_cookie_max_chars():
        return None
    if raw != raw.strip():
        return None
    if "\\" in raw or any(ord(ch) < 0x20 or ord(ch) >= 0x7F for ch in raw):
        return None
    if not raw.startswith("/") or raw.startswith("//"):
        return None

    parsed = urlparse(raw)
    if parsed.scheme or parsed.netloc:
        return None
    if not parsed.path.startswith("/") or "//" in parsed.path:
        return None
    if any(segment in (".", "..") for segment in parsed.path.split("/")):
        return None

    decoded_path = unquote(parsed.path)
    if "\\" in decoded_path or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in decoded_path):
        return None
    if not decoded_path.startswith("/") or "//" in decoded_path:
        return None
    if any(segment in (".", "..") for segment in decoded_path.split("/")):
        return None

    normalized_path = posixpath.normpath(decoded_path).lower()
    raw_lower_path = parsed.path.lower()
    for candidate_path in (raw_lower_path, normalized_path):
        if candidate_path == "/api/auth" or candidate_path.startswith("/api/auth/"):
            return None

    return raw


@router.get("/login")
async def login(request: Request) -> RedirectResponse:
    """Initiate OAuth2 authorization code flow with PKCE."""
    if not is_auth_configured():
        raise HTTPException(status_code=503, detail="Authentication not configured")

    provider = _get_provider_or_503()

    state, code_verifier, code_challenge = create_pkce()

    try:
        authorize_url = await run_in_threadpool(
            provider.get_login_url, state, code_challenge, "S256"
        )
    except Exception as exc:
        _report_auth_failure("login", exc)
        logger.error("Failed to build login URL", extra={"sentry_skip_event": True})
        raise HTTPException(status_code=503, detail="Authentication provider unavailable")

    redirect_response = RedirectResponse(url=authorize_url, status_code=302)
    oauth_cookie_max_age = get_auth_oauth_cookie_max_age_seconds()
    is_cost_destination = request.query_params.get("destination") == "cost"
    redirect_response.set_cookie(
        key="oauth_destination", value="cost" if is_cost_destination else "home",
        httponly=True, secure=get_secure_cookies(), samesite="lax", max_age=oauth_cookie_max_age,
    )
    sanitized_return_to = (
        None
        if is_cost_destination
        else sanitize_return_path(request.query_params.get("return_to"))
    )
    if sanitized_return_to and sanitized_return_to != "/":
        redirect_response.set_cookie(
            key=_OAUTH_RETURN_TO_COOKIE_NAME,
            value=sanitized_return_to,
            httponly=True,
            secure=get_secure_cookies(),
            samesite="lax",
            max_age=oauth_cookie_max_age,
        )
    elif request.cookies.get(_OAUTH_RETURN_TO_COOKIE_NAME):
        redirect_response.delete_cookie(
            key=_OAUTH_RETURN_TO_COOKIE_NAME,
            httponly=True,
            secure=get_secure_cookies(),
            samesite="lax",
        )
    set_oauth_cookies(
        redirect_response, state, code_verifier,
        secure=get_secure_cookies(), max_age=oauth_cookie_max_age,
    )
    return redirect_response


@router.get("/callback")
async def callback(
    request: Request,
    response: Response,
    code: str,
    state: str,
) -> RedirectResponse:
    """Handle OAuth callback, provision user, and set auth cookie."""
    _ = response  # FastAPI injects this, kept for backward-compatible signature.

    stored_state = request.cookies.get("oauth_state")
    if not stored_state:
        logger.info("OAuth state cookie missing - redirecting to fresh login")
        return RedirectResponse(url="/api/auth/login", status_code=302)
    if stored_state != state:
        logger.warning("OAuth state mismatch - redirecting to fresh login")
        return RedirectResponse(url="/api/auth/login", status_code=302)

    code_verifier = request.cookies.get("oauth_code_verifier")
    if not code_verifier:
        logger.info("OAuth code_verifier cookie missing - redirecting to fresh login")
        return RedirectResponse(url="/api/auth/login", status_code=302)

    provider = _get_provider_or_503()
    try:
        tokens, principal = await authenticate_callback(provider, code, code_verifier)
    except Exception as exc:
        _report_auth_failure("callback", exc)
        raise_sanitized_http_exception(
            logger,
            status_code=400,
            detail="Authentication callback failed",
            log_message="Authentication callback failed",
            exc=exc,
        )

    if not principal.subject:
        raise HTTPException(status_code=400, detail="Authenticated principal missing subject")

    db_user = await provision_user_async(principal)
    logger.info("User authenticated and provisioned: %s", db_user.auth_sub)

    if request.cookies.get("oauth_destination") == "cost":
        redirect_target = "/cost/"
    else:
        redirect_target = sanitize_return_path(request.cookies.get(_OAUTH_RETURN_TO_COOKIE_NAME)) or "/"

    redirect_response = RedirectResponse(url=redirect_target, status_code=302)
    redirect_response.delete_cookie(key="oauth_destination")
    redirect_response.delete_cookie(
        key=_OAUTH_RETURN_TO_COOKIE_NAME,
        httponly=True,
        secure=get_secure_cookies(),
        samesite="lax",
    )
    set_session_cookie(
        redirect_response,
        tokens.id_token,
        secure=get_secure_cookies(),
        max_age=get_auth_session_cookie_max_age_seconds(),
        refresh_token=getattr(tokens, "refresh_token", None),
        clear_missing_refresh=True,
    )
    return redirect_response


def _build_mock_user(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Return dict supporting both key and attribute access."""

    class MockUser(dict):
        def __getattr__(self, item: str) -> Any:
            try:
                return self[item]
            except KeyError as exc:
                raise AttributeError(item) from exc

    return MockUser(payload)


def _with_group_claim_aliases(payload: Dict[str, Any], groups: List[str]) -> Dict[str, Any]:
    """Populate configured group claim plus compatibility aliases."""
    group_claim_key = get_group_claim_key()
    payload[group_claim_key] = groups
    payload["groups"] = groups
    if group_claim_key != "cognito:groups":
        payload["cognito:groups"] = groups
    return payload


async def _get_user_from_cookie_impl(
    request: Request,
    security_scopes: SecurityScopes = SecurityScopes(),
) -> Dict[str, Any]:
    """Read auth token cookie and return validated user claims."""
    _ = security_scopes

    # API key bypass (used by tests/ops workflows)
    api_key_header = request.headers.get("X-API-Key")
    testing_api_key = os.getenv("TESTING_API_KEY")
    if api_key_header and testing_api_key and api_key_header == testing_api_key:
        api_user_id = os.getenv("TESTING_API_KEY_USER", "test-user")
        api_user_email = os.getenv("TESTING_API_KEY_EMAIL", "test@localhost")
        api_user_groups_str = os.getenv("TESTING_API_KEY_GROUPS", "developers")
        claim_groups = [g.strip() for g in api_user_groups_str.split(",") if g.strip()]
        payload = {
            "sub": f"api-key-{api_user_id}",
            "uid": f"api-key-{api_user_id}",
            "email": api_user_email,
            "name": f"API Key User ({api_user_id})",
        }
        return _build_mock_user(_with_group_claim_aliases(payload, claim_groups))

    if is_dev_mode():
        dev_user_groups = os.getenv("DEV_USER_GROUPS") or os.getenv("DEV_USER_MODS", "")
        claim_groups: List[str] = ["developers"]
        if dev_user_groups:
            parsed_groups = [g.strip().upper() for g in dev_user_groups.split(",") if g.strip()]
            for group_id in parsed_groups:
                group_def = get_group(group_id)
                if group_def and group_def.provider_groups:
                    claim_groups.append(group_def.provider_groups[0])
                else:
                    claim_groups.append(f"{group_id.lower()}-curators")

        payload = {
            "sub": os.getenv("DEV_USER_SUB", "dev-user-123"),
            "uid": os.getenv("DEV_USER_SUB", "dev-user-123"),
            "email": os.getenv("DEV_USER_EMAIL", "dev@localhost"),
            "name": os.getenv("DEV_USER_NAME", "Dev User"),
        }
        return _build_mock_user(_with_group_claim_aliases(payload, claim_groups))

    if not is_auth_configured():
        raise HTTPException(status_code=401, detail="Not authenticated")

    token = request.cookies.get("auth_token")
    has_refresh = bool(request.cookies.get(REFRESH_COOKIE_NAME))
    if not token and not has_refresh:
        raise HTTPException(status_code=401, detail="Not authenticated")

    provider = _get_provider_or_503()
    try:
        claims, principal = await validate_or_refresh_browser_session(
            request, provider,
            report_proactive_failure=lambda failure_type: _capture_auth_failure(
                "auth_proactive_refresh", failure_type, include_request=False,
            ),
        )
        if not principal.subject:
            raise MissingRequiredClaimError("sub")

        payload = {
            "sub": principal.subject,
            "uid": principal.subject,
            # Only validated provider claims establish an issuer. Development
            # and API-key identities deliberately have no remote handoff issuer.
            "iss": claims.get("iss"),
            "email": principal.email,
            "name": principal.display_name or principal.email,
            "provider": principal.provider,
            # When the validated login expires (epoch seconds): long imports
            # keep a reserve before it. The token itself is never copied here.
            "exp": claims.get("exp"),
        }
        payload = _with_group_claim_aliases(payload, principal.groups)
        return _build_mock_user(payload)
    except PyJWKClientConnectionError as exc:
        raise_sanitized_http_exception(
            logger,
            status_code=503,
            detail="Authentication provider unavailable",
            log_message="Authentication provider unavailable during token validation",
            exc=exc,
        )
    except PyJWKClientError as exc:
        if not is_unknown_signing_key_error(exc):
            raise_sanitized_http_exception(
                logger,
                status_code=503,
                detail="Authentication provider unavailable",
                log_message="Authentication provider returned unusable signing keys",
                exc=exc,
            )
        logger.info(
            "Authentication token rejected",
            extra={"reason": "unknown_signing_key"},
        )
        raise HTTPException(status_code=401, detail="Invalid authentication token")
    except InvalidTokenError as exc:
        logger.info(
            "Authentication token rejected",
            extra={"reason": expected_token_failure_reason(exc)},
        )
        raise HTTPException(status_code=401, detail="Invalid authentication token")
    except Exception as exc:
        raise_sanitized_http_exception(
            logger,
            status_code=503,
            detail="Authentication provider unavailable",
            log_message="Unexpected authentication provider failure",
            exc=exc,
        )


def get_auth_dependency():
    """Get auth dependency for protected endpoints."""
    return Depends(_get_user_from_cookie_impl)


async def _get_user_or_trace_review_service_impl(
    request: Request,
    security_scopes: SecurityScopes = SecurityScopes(),
) -> Dict[str, Any]:
    """Authenticate a browser user or the narrowly trusted diagnostics service."""
    authorization = request.headers.get("authorization", "")
    if authorization:
        expected_token = os.getenv("TRACE_REVIEW_INTERNAL_API_TOKEN", "").strip()
        scheme, separator, token = authorization.partition(" ")
        if (
            not expected_token
            or not separator
            or scheme.lower() != "bearer"
            or not secrets.compare_digest(token.strip(), expected_token)
        ):
            raise HTTPException(status_code=401, detail="Invalid TraceReview service token.")
        return {
            "sub": "trace-review-internal-service",
            "token_use": "internal_service",
        }
    return await _get_user_from_cookie_impl(request, security_scopes)


def get_auth_or_trace_review_service_dependency():
    """Get the dependency used only by diagnostics routes with service callers."""
    return Depends(_get_user_or_trace_review_service_impl)


def reset_auth_provider_cache() -> None:
    """Clear process-local auth provider initialization state."""
    global _provider, _provider_failed

    with _provider_lock:
        _provider = None
        _provider_failed = False


def _build_logout_redirect_uri(request: Request, provider: AuthProvider) -> str:
    """Build post-logout redirect URI using provider config when available."""
    provider_redirect_uri = getattr(provider, "redirect_uri", None)
    if isinstance(provider_redirect_uri, str) and provider_redirect_uri:
        parsed = urlparse(provider_redirect_uri)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}/"

    return str(request.base_url).rstrip("/") + "/"


def _build_app_root_url(request: Request) -> str:
    """Build the browser destination when the provider has no logout page."""
    return str(request.base_url).rstrip("/") + "/"


async def _revoke_refresh_cookie_best_effort(request: Request, provider: AuthProvider) -> None:
    refresh_token = decrypt_refresh_token(request.cookies.get(REFRESH_COOKIE_NAME))
    if not refresh_token:
        return
    try:
        await provider.revoke_token(refresh_token)
    except Exception as exc:
        _report_auth_failure("auth_logout_revoke", exc)
        logger.warning("Best-effort refresh token revocation failed: %s", type(exc).__name__)


@router.post("/logout")
async def logout(
    request: Request,
) -> JSONResponse:
    """Logout endpoint - revokes refresh token, clears auth cookies, returns provider logout URL."""
    request.state._clear_auth_session = True
    provider = _get_provider_or_503()
    await _revoke_refresh_cookie_best_effort(request, provider)
    redirect_uri = _build_logout_redirect_uri(request, provider)
    try:
        logout_url = await run_in_threadpool(provider.get_logout_url, redirect_uri)
    except Exception as exc:
        _report_auth_failure("auth_logout", exc)
        logger.warning("Provider logout URL lookup failed during logout: %s", type(exc).__name__)
        logout_url = None
    return JSONResponse(
        content={
            "status": "logged_out",
            "message": "User session terminated successfully",
            "logout_url": logout_url,
        }
    )


@router.get("/logout/redirect")
async def logout_redirect(request: Request) -> RedirectResponse:
    """Logout endpoint for browser navigation flows that must process Set-Cookie."""
    request.state._clear_auth_session = True
    provider = _get_provider_or_503()
    await _revoke_refresh_cookie_best_effort(request, provider)
    redirect_uri = _build_logout_redirect_uri(request, provider)
    try:
        logout_url = await run_in_threadpool(provider.get_logout_url, redirect_uri)
    except Exception as exc:
        _report_auth_failure("auth_logout", exc)
        logger.warning("Provider logout URL lookup failed during logout redirect: %s", type(exc).__name__)
        logout_url = None
    app_root_url = _build_app_root_url(request)
    redirect_target = logout_url
    if not redirect_target:
        # If the provider has no logout page, finish on the app origin so the
        # browser still handles cookie deletion on a first-party navigation.
        redirect_target = app_root_url

    return RedirectResponse(url=redirect_target, status_code=302)


class _AuthCompat:
    """Compatibility wrapper for test dependency overrides."""

    @property
    def get_user(self):
        return _get_user_from_cookie_impl


auth = _AuthCompat()

__all__ = [
    "router",
    "get_auth_dependency",
    "get_auth_or_trace_review_service_dependency",
    "expected_token_failure_reason",
    "get_db",
    "is_unknown_signing_key_error",
    "auth",
    "reset_auth_provider_cache",
]
