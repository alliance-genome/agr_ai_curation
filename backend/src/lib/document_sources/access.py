"""Request-scoped document-source access helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fastapi import Request

from src.config import is_dev_mode
from src.lib.config.groups_loader import (
    get_group_claim_key,
    get_groups_for_provider_groups,
)
from src.lib.document_sources.models import ProviderBearerKind
from src.lib.document_sources.dev_reader_auth import (
    get_development_reader_credentials,
    development_reader_required,
)


@dataclass(frozen=True, slots=True)
class DocumentSourceRequestContext:
    """Request-local authorization context for provider-backed imports."""

    provider_groups: tuple[str, ...]
    authorized_group_ids: tuple[str, ...]
    bearer_kind: ProviderBearerKind
    curator_token: str | None = field(default=None, repr=False)

    @property
    def has_curator_token(self) -> bool:
        """Return whether a bearer-capable curator token is available."""
        return bool(self.curator_token)


def curator_login_expires_at(user: Mapping[str, Any], bearer_kind: ProviderBearerKind) -> float | None:
    """The curator's login expiry from the validated claims (``exp``, optional in the claims)."""

    if bearer_kind is not ProviderBearerKind.CURATOR:
        return None
    expires = user.get("exp")
    return float(expires) if expires is not None else None


async def build_document_source_request_context(
    *,
    request: Request | None,
    user_claims: Mapping[str, Any],
    allow_development_reader: bool = True,
) -> DocumentSourceRequestContext:
    """Build provider access context from validated user claims and cookies.

    Authorization always comes from the requesting user's own groups. In
    login-free development the provider bearer is the package's machine reader,
    which may see every provider file, so these groups are the only access gate.
    Write paths disable the reader and receive no bearer in that mode.
    The raw token is kept only in this in-memory request object. It must not be
    logged, serialized, stored, or returned to the browser.
    """

    provider_groups = _extract_provider_groups(user_claims)
    if development_reader_required():
        curator_token = (await get_development_reader_credentials()).token if allow_development_reader else None
        bearer_kind = ProviderBearerKind.SERVICE
    else:
        curator_token = extract_curator_token(request, user_claims)
        bearer_kind = ProviderBearerKind.CURATOR
    authorized_group_ids = tuple(get_groups_for_provider_groups(list(provider_groups)))
    return DocumentSourceRequestContext(
        provider_groups=provider_groups,
        authorized_group_ids=authorized_group_ids,
        bearer_kind=bearer_kind,
        curator_token=curator_token,
    )


def _extract_provider_groups(user_claims: Mapping[str, Any]) -> tuple[str, ...]:
    candidate_keys = [get_group_claim_key(), "groups", "cognito:groups"]
    seen: set[str] = set()
    groups: list[str] = []
    for key in candidate_keys:
        raw_value = user_claims.get(key)
        for group in _coerce_group_values(raw_value):
            if group not in seen:
                seen.add(group)
                groups.append(group)
    return tuple(groups)


def _coerce_group_values(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return tuple(part.strip() for part in value.split(",") if part.strip())
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return tuple(str(part).strip() for part in value if str(part).strip())
    return ()


def extract_curator_token(
    request: Request | None,
    user_claims: Mapping[str, Any],
    *,
    require_verified_issuer: bool = False,
) -> str | None:
    """Return the validated browser curator token for the current request, if any."""

    if request is None:
        return None
    if require_verified_issuer and not _claims_have_verified_issuer(user_claims):
        return None
    if _claims_allow_cookie_token(user_claims):
        token = (
            getattr(getattr(request, "state", None), "refreshed_id_token", None)
            or request.cookies.get("auth_token")
        )
        if token:
            return token
    return None


def _claims_have_verified_issuer(user_claims: Mapping[str, Any]) -> bool:
    if is_dev_mode():
        return False
    issuer = user_claims.get("iss")
    return isinstance(issuer, str) and bool(issuer.strip())


def _claims_allow_cookie_token(user_claims: Mapping[str, Any]) -> bool:
    subject = str(user_claims.get("sub") or user_claims.get("uid") or "")
    return not subject.startswith("api-key-")
