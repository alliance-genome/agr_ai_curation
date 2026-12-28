"""Generic OIDC authentication provider."""

from __future__ import annotations

import asyncio
import base64
import os
import threading
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

import httpx
import jwt
from jwt import PyJWKClient
from jwt.exceptions import InvalidTokenError, PyJWKClientConnectionError, PyJWKClientError

from .base import AuthPrincipal, AuthProvider, TokenSet


DEFAULT_JWT_ALGORITHMS = ["RS256", "RS384", "ES256", "ES384"]


class OIDCProviderResponseError(ValueError):
    """An identity provider returned an unusable protocol response."""


class OIDCClientAuthenticationError(OIDCProviderResponseError):
    """The token endpoint rejected the configured OAuth client."""


class OIDCInvalidGrantError(ValueError):
    """The token endpoint rejected the authorization code."""


class OIDCRefreshRejectedError(ValueError):
    """The identity provider permanently rejected a refresh token (e.g., invalid_grant)."""


def is_unknown_signing_key_error(exc: PyJWKClientError) -> bool:
    """Return whether PyJWT rejected the token because its key ID is unknown."""
    return str(exc).startswith("Unable to find a signing key that matches:")


def is_operational_auth_failure(exc: Exception) -> bool:
    """Distinguish provider failures from expected credential rejections."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500 or exc.response.status_code == 429
    if isinstance(exc, (OIDCProviderResponseError, httpx.RequestError, PyJWKClientConnectionError)):
        return True
    if isinstance(exc, PyJWKClientError):
        return not is_unknown_signing_key_error(exc)
    return not isinstance(exc, (InvalidTokenError, ValueError))


def _response_object(response: httpx.Response) -> Dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        raise OIDCProviderResponseError("Invalid OIDC JSON response") from None
    if not isinstance(payload, dict):
        raise OIDCProviderResponseError("Invalid OIDC response object")
    return payload


def _optional_refresh_token(payload: Dict[str, Any]) -> Optional[str]:
    refresh_token = payload.get("refresh_token")
    if refresh_token is not None and not isinstance(refresh_token, str):
        raise OIDCProviderResponseError("OIDC token response has invalid refresh_token type")
    return refresh_token


def _token_endpoint_payload(response: httpx.Response) -> Dict[str, Any]:
    # A missing route, unsupported POST or request timeout is a provider failure for either grant.
    if response.status_code in (404, 405, 408):
        raise OIDCProviderResponseError("OIDC token endpoint unavailable")
    response.raise_for_status()
    return _response_object(response)


def _code_exchange_payload(response: httpx.Response) -> Dict[str, Any]:
    if response.status_code in (400, 401):
        error = _response_object(response).get("error")
        if error == "invalid_client":
            raise OIDCClientAuthenticationError("OIDC client authentication failed")
        if error == "invalid_grant":
            raise OIDCInvalidGrantError("OIDC authorization code rejected")
    if response.status_code == 429 or response.is_server_error:
        raise OIDCProviderResponseError("OIDC token endpoint unavailable")
    return _token_endpoint_payload(response)


class OIDCAuthProvider(AuthProvider):
    """OIDC provider implementation with discovery."""

    def __init__(self, config: Dict[str, Any]):
        self.issuer_url = config["issuer_url"].rstrip("/")
        self.client_id = config["client_id"]
        self.audience = config.get("audience", self.client_id)
        self.validation_issuer = config.get("validation_issuer")
        self.client_secret = config.get("client_secret")
        self.redirect_uri = config.get("redirect_uri", "http://localhost:3002/auth/callback")
        self.scopes = config.get("scopes", "openid profile email")
        self.group_claim = config.get("group_claim", "groups")
        self.logout_url = config.get("logout_url")
        self.logout_redirect_param = config.get(
            "logout_redirect_param", "post_logout_redirect_uri"
        )
        self.timeout_seconds = float(config.get("timeout_seconds", os.getenv("AUTH_PROVIDER_TIMEOUT_SECONDS", "10")))
        self.jwks_timeout_seconds = (
            config["jwks_timeout_seconds"]
            if "jwks_timeout_seconds" in config
            else float(os.getenv("AUTH_JWKS_TIMEOUT_SECONDS", "30"))
        )
        self.jwks_cache_ttl_seconds = (
            config["jwks_cache_ttl_seconds"]
            if "jwks_cache_ttl_seconds" in config
            else int(os.getenv("AUTH_JWKS_CACHE_TTL_SECONDS", "300"))
        )
        self.clock_skew_seconds = config.get("clock_skew_seconds", 0)
        self.required_claims = list(config.get("required_claims", ()))
        self.verify_audience = bool(config.get("verify_audience", True))

        self._discovery: Optional[Dict[str, Any]] = None
        self._jwks_client: Optional[PyJWKClient] = None
        self._discovery_lock = threading.Lock()
        self._jwks_client_lock = threading.Lock()

    def _discover(self) -> Dict[str, Any]:
        if self._discovery is not None:
            return self._discovery

        with self._discovery_lock:
            if self._discovery is not None:
                return self._discovery

            discovery_url = f"{self.issuer_url}/.well-known/openid-configuration"
            response = httpx.get(discovery_url, timeout=self.timeout_seconds)
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError:
                # Discovery uses configured metadata, not user credentials;
                # every HTTP failure here is an operational provider failure.
                raise OIDCProviderResponseError("OIDC discovery request failed") from None
            self._discovery = _response_object(response)
        assert self._discovery is not None
        return self._discovery

    async def _discover_async(self) -> Dict[str, Any]:
        """Async wrapper to avoid blocking event loop on discovery HTTP call."""
        return await asyncio.to_thread(self._discover)

    def _get_jwks_client(self) -> PyJWKClient:
        if self._jwks_client is not None:
            return self._jwks_client

        with self._jwks_client_lock:
            if self._jwks_client is not None:
                return self._jwks_client

            discovery = self._discover()
            jwks_uri = discovery.get("jwks_uri")
            if not jwks_uri:
                raise OIDCProviderResponseError("OIDC discovery missing jwks_uri")

            jwks_options: Dict[str, Any] = {}
            if self.jwks_timeout_seconds is not None:
                jwks_options["timeout"] = self.jwks_timeout_seconds
            if self.jwks_cache_ttl_seconds is not None:
                jwks_options["lifespan"] = self.jwks_cache_ttl_seconds
            self._jwks_client = PyJWKClient(jwks_uri, **jwks_options)
        return self._jwks_client

    def _extract_groups(self, claims: Dict[str, Any]) -> List[str]:
        """Extract groups from a direct claim or dot-path (e.g. realm_access.roles)."""
        value: Any = claims
        for part in self.group_claim.split("."):
            if isinstance(value, dict):
                value = value.get(part)
            else:
                value = None
                break

        if value is None:
            return []
        if isinstance(value, list):
            return [str(v) for v in value]
        if isinstance(value, str):
            return [value]
        return []

    def get_login_url(
        self,
        state: str,
        code_challenge: str,
        code_challenge_method: str = "S256",
    ) -> str:
        discovery = self._discover()
        authorize_endpoint = discovery.get("authorization_endpoint")
        if not authorize_endpoint:
            raise OIDCProviderResponseError("OIDC discovery missing authorization_endpoint")

        params = {
            "client_id": self.client_id,
            "response_type": "code",
            "scope": self.scopes,
            "redirect_uri": self.redirect_uri,
            "state": state,
            "code_challenge_method": code_challenge_method,
            "code_challenge": code_challenge,
        }
        return f"{authorize_endpoint}?{urlencode(params)}"

    async def handle_callback(self, code: str, code_verifier: str) -> TokenSet:
        discovery = await self._discover_async()
        token_endpoint = discovery.get("token_endpoint")
        if not token_endpoint:
            raise OIDCProviderResponseError("OIDC discovery missing token_endpoint")

        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "code_verifier": code_verifier,
        }

        headers: Dict[str, str] = {"Content-Type": "application/x-www-form-urlencoded"}
        if self.client_secret:
            credentials = f"{self.client_id}:{self.client_secret}"
            credentials_b64 = base64.b64encode(credentials.encode("utf-8")).decode("utf-8")
            headers["Authorization"] = f"Basic {credentials_b64}"
        else:
            data["client_id"] = self.client_id

        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.post(
                token_endpoint,
                data=data,
                headers=headers,
            )
        payload = _code_exchange_payload(response)

        id_token = payload.get("id_token")
        if not isinstance(id_token, str) or not id_token:
            raise OIDCProviderResponseError("OIDC token response missing id_token or invalid type")

        return TokenSet(
            id_token=id_token,
            access_token=payload.get("access_token"),
            refresh_token=_optional_refresh_token(payload),
            expires_in=payload.get("expires_in"),
        )

    def _build_token_client_auth(self, data: Dict[str, str]) -> Dict[str, str]:
        headers: Dict[str, str] = {"Content-Type": "application/x-www-form-urlencoded"}
        if self.client_secret:
            credentials = f"{self.client_id}:{self.client_secret}"
            credentials_b64 = base64.b64encode(credentials.encode("utf-8")).decode("utf-8")
            headers["Authorization"] = f"Basic {credentials_b64}"
        else:
            data["client_id"] = self.client_id
        return headers

    async def refresh_tokens(self, refresh_token: str) -> TokenSet:
        discovery = await self._discover_async()
        token_endpoint = discovery.get("token_endpoint")
        if not token_endpoint:
            raise OIDCProviderResponseError("OIDC discovery missing token_endpoint")

        data = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
        headers = self._build_token_client_auth(data)

        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.post(
                token_endpoint,
                data=data,
                headers=headers,
            )

        if response.status_code in (400, 401):
            error_code = str(_response_object(response).get("error", "")).strip().lower()
            if error_code == "invalid_client":
                raise OIDCClientAuthenticationError("OIDC client authentication failed")
            if error_code in ("invalid_grant", "invalid_token"):
                raise OIDCRefreshRejectedError(f"Refresh token rejected: {error_code}")

        payload = _token_endpoint_payload(response)

        id_token = payload.get("id_token")
        if not isinstance(id_token, str) or not id_token:
            raise OIDCProviderResponseError("OIDC refresh response missing id_token or invalid type")

        return TokenSet(
            id_token=id_token,
            access_token=payload.get("access_token"),
            refresh_token=_optional_refresh_token(payload),
            expires_in=payload.get("expires_in"),
        )

    async def revoke_token(self, refresh_token: str) -> None:
        if not refresh_token:
            return
        discovery = await self._discover_async()
        revocation_endpoint = discovery.get("revocation_endpoint")
        if not revocation_endpoint:
            token_endpoint = discovery.get("token_endpoint")
            if isinstance(token_endpoint, str) and token_endpoint.endswith("/oauth2/token"):
                revocation_endpoint = token_endpoint[: -len("/token")] + "/revoke"
        if not revocation_endpoint:
            return

        data = {
            "token": refresh_token,
            "token_type_hint": "refresh_token",
        }
        headers = self._build_token_client_auth(data)

        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.post(
                revocation_endpoint,
                data=data,
                headers=headers,
            )
        response.raise_for_status()

    async def validate_token(self, token: str) -> Dict[str, Any]:
        discovery = await self._discover_async()
        jwks_client = self._get_jwks_client()
        signing_key = await asyncio.to_thread(jwks_client.get_signing_key_from_jwt, token)

        issuer = self.validation_issuer or discovery.get("issuer", self.issuer_url)
        options: Dict[str, Any] = {}
        if self.required_claims:
            options["require"] = self.required_claims
        if not self.verify_audience:
            options["verify_aud"] = False
        return await asyncio.to_thread(
            jwt.decode,
            token,
            signing_key.key,
            algorithms=DEFAULT_JWT_ALGORITHMS,
            audience=self.audience,
            issuer=issuer,
            leeway=self.clock_skew_seconds,
            options=options or None,
        )

    def extract_principal(self, claims: Dict[str, Any]) -> AuthPrincipal:
        groups = self._extract_groups(claims)
        return AuthPrincipal(
            subject=claims.get("sub", ""),
            email=claims.get("email"),
            display_name=claims.get("name") or claims.get("preferred_username") or claims.get("email"),
            groups=groups,
            raw_claims=claims,
            provider=self.provider_name,
        )

    def get_logout_url(self, redirect_uri: Optional[str] = None) -> Optional[str]:
        target = redirect_uri or self.redirect_uri

        if self.logout_url:
            params = {"client_id": self.client_id}
            if target:
                params[self.logout_redirect_param] = target
            return f"{self.logout_url}?{urlencode(params)}"

        discovery = self._discover()
        end_session_endpoint = discovery.get("end_session_endpoint")
        if not end_session_endpoint:
            return None

        params = {}
        if target:
            params[self.logout_redirect_param] = target
        if self.client_id:
            params["client_id"] = self.client_id
        if not params:
            return end_session_endpoint
        return f"{end_session_endpoint}?{urlencode(params)}"

    @property
    def provider_name(self) -> str:
        return "oidc"
