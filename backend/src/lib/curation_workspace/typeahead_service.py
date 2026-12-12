"""Domain-neutral live typeahead search and save-time exact-ID verification."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Iterator, Mapping
from uuid import UUID
from weakref import WeakKeyDictionary

from fastapi import HTTPException
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from src.lib.curation_workspace.adapter_registry import (
    TypeaheadContext,
    TypeaheadCurrentCheck,
    TypeaheadProvider,
    TypeaheadRateLimitError,
    TypeaheadScope,
    TypeaheadUnavailableError,
    load_curation_adapter_registry,
    resolve_curation_domain_pack_by_id,
)
from src.lib.curation_workspace.session_queries import (
    load_domain_envelope_row_for_patch,
    load_envelope_candidates_for_patch,
)
from src.lib.curation_workspace.workspace_layout import require_visible_candidate_for_curator_write
from src.lib.domain_envelopes.patches import _resolvable_target, curator_override_allowed
from src.lib.domain_packs.input_selectors import _value_at_path, binding_literal_inputs
from src.lib.domain_packs.resolvable_values import (
    ResolvableSpec,
    declared_resolvable_fields,
    is_curator_override,
)
from src.lib.domain_packs.validation_registry import (
    DomainPackValidationRegistry,
    ValidationBindingState,
    ValidatorBindingMatch,
)
from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error
from src.lib.openai_agents.config import (
    get_workspace_typeahead_acquire_timeout_ms,
    get_workspace_typeahead_debounce_ms,
    get_workspace_typeahead_max_results,
    get_workspace_typeahead_min_query_chars,
    get_workspace_typeahead_search_concurrency,
    get_workspace_typeahead_signing_secret,
    get_workspace_typeahead_token_ttl_seconds,
    get_workspace_typeahead_verify_concurrency,
    is_workspace_typeahead_enabled,
)
from src.schemas.curation_workspace import (
    CurationTypeaheadOption,
    CurationTypeaheadRequest,
    CurationTypeaheadResponse,
)
from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope, validate_field_path_syntax

logger = logging.getLogger(__name__)

TYPEAHEAD_TOKEN_PREFIX = "ta1."
_TOKEN_VERSION = 1
_EPHEMERAL_SIGNING_SECRET = secrets.token_bytes(32)

# Separate pre-dispatch asyncio.Semaphores per event loop and configured limit
# so live typing bursts can never block save-time exact verification or LLM validators.
_search_semaphores: WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]] = WeakKeyDictionary()
_verify_semaphores: WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]] = WeakKeyDictionary()
_sync_verify_lock = threading.Lock()
_sync_verify_semaphore: tuple[int, threading.BoundedSemaphore] | None = None


def _configured_worker_count() -> int:
    highest = 1
    for var in ("BACKEND_WORKERS", "WEB_CONCURRENCY", "UVICORN_WORKERS"):
        raw = os.getenv(var, "").strip()
        if raw:
            try:
                parsed = int(raw)
                if parsed > highest:
                    highest = parsed
            except ValueError:
                continue
    return highest


def _signing_secret() -> bytes:
    configured = get_workspace_typeahead_signing_secret()
    if configured:
        return configured.encode("utf-8")
    if _configured_worker_count() > 1:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "typeahead_misconfigured",
                "message": (
                    "WORKSPACE_TYPEAHEAD_SIGNING_SECRET must be configured when running "
                    "multiple backend workers."
                ),
            },
        )
    return _EPHEMERAL_SIGNING_SECRET


def _semaphore_for(
    store: WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]],
    limit: int,
) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    cached = store.get(loop)
    if cached is not None and cached[0] == limit:
        return cached[1]
    sem = asyncio.Semaphore(limit)
    store[loop] = (limit, sem)
    return sem


def _sync_verify_sem(limit: int) -> threading.BoundedSemaphore:
    global _sync_verify_semaphore
    with _sync_verify_lock:
        if _sync_verify_semaphore is None or _sync_verify_semaphore[0] != limit:
            _sync_verify_semaphore = (limit, threading.BoundedSemaphore(limit))
        return _sync_verify_semaphore[1]


async def _acquire_or_fail_fast(sem: asyncio.Semaphore, *, kind: str) -> None:
    timeout_seconds = get_workspace_typeahead_acquire_timeout_ms() / 1000.0
    try:
        await asyncio.wait_for(sem.acquire(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=503,
            detail={
                "error": f"typeahead_{kind}_busy",
                "message": "Live lookup service is temporarily busy. Please try again in a moment.",
            },
        ) from None


def is_typeahead_candidate_key(candidate_key: str | None) -> bool:
    """Return True when candidate_key carries the stateless typeahead token prefix."""
    return isinstance(candidate_key, str) and candidate_key.startswith(TYPEAHEAD_TOKEN_PREFIX)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + padding)


def _sign_token(payload: Mapping[str, Any]) -> str:
    payload_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sig = hmac.new(_signing_secret(), payload_bytes, hashlib.sha256).digest()
    return f"{TYPEAHEAD_TOKEN_PREFIX}{_b64url_encode(payload_bytes)}.{_b64url_encode(sig)}"


def _verify_token(token: str) -> dict[str, Any]:
    if not is_typeahead_candidate_key(token):
        raise HTTPException(422, "Invalid typeahead selection token")
    body = token[len(TYPEAHEAD_TOKEN_PREFIX) :]
    parts = body.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise HTTPException(422, "Malformed typeahead selection token")
    try:
        payload_bytes = _b64url_decode(parts[0])
        provided_sig = _b64url_decode(parts[1])
    except Exception as exc:
        raise HTTPException(422, "Malformed typeahead selection token") from exc

    expected_sig = hmac.new(_signing_secret(), payload_bytes, hashlib.sha256).digest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise HTTPException(422, "Invalid typeahead selection signature")

    try:
        parsed = json.loads(payload_bytes.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(422, "Malformed typeahead selection payload") from exc

    if not isinstance(parsed, dict) or parsed.get("v") != _TOKEN_VERSION:
        raise HTTPException(422, "Unsupported typeahead selection token version")

    expires_at = parsed.get("exp")
    if not isinstance(expires_at, (int, float)) or time.time() > float(expires_at):
        raise HTTPException(
            status_code=422,
            detail={
                "error": "typeahead_token_expired",
                "message": "Your lookup selection expired. Please search and select the term again.",
            },
        )
    return parsed


def _row_inputs_for_match(
    match: ValidatorBindingMatch,
    resolvable_specs: Mapping[str, ResolvableSpec],
) -> dict[str, Any]:
    """Collect concrete payload input values for a matched binding.

    When a binding selector points at a declared resolvable field's raw mention key
    (e.g., ``data_provider.mention``) and that resolvable object already carries a
    populated canonical identity key (e.g., ``data_provider.abbreviation``), prefer
    the canonical identity so scope derivation reflects validated values and curator
    picker overrides cleanly.
    """
    obj = match.object_envelope
    if obj is None:
        return {}
    collected: dict[str, Any] = {}
    for name, selector in match.binding.input_fields.items():
        if selector.source != "payload" or not selector.path:
            continue
        resolved_path = match.resolve_input_path(selector.path)
        target_info = _resolvable_target(resolved_path, resolvable_specs)
        if target_info is not None:
            parent_path, spec, leaf_key = target_info
            if parent_path and leaf_key == spec.mention_key:
                parent_val, parent_found = _value_at_path(obj.payload, parent_path)
                if parent_found and isinstance(parent_val, Mapping):
                    for id_key in (spec.id_key, spec.label_key, *spec.identity_keys):
                        if not id_key:
                            continue
                        candidate = parent_val.get(id_key)
                        if candidate is not None and (not isinstance(candidate, str) or candidate.strip() != ""):
                            collected[name] = candidate
                            break
                    if name in collected:
                        continue
        value, found = _value_at_path(obj.payload, resolved_path)
        if found:
            collected[name] = value
    return collected


@dataclass(frozen=True)
class TypeaheadTarget:
    """Resolved live typeahead picker binding for one concrete embedded identity field."""

    match: ValidatorBindingMatch
    provider: TypeaheadProvider
    value_path: str
    spec: ResolvableSpec
    outputs: dict[str, str]
    resolvable_specs: Mapping[str, ResolvableSpec]

    def build_context(self, *, scope_choice: str | None = None) -> TypeaheadContext:
        obj = self.match.object_envelope
        assert obj is not None
        literals = binding_literal_inputs(self.match) or {}
        row_inputs = _row_inputs_for_match(self.match, self.resolvable_specs)
        return TypeaheadContext(
            domain_pack_id=self.match.envelope.domain_pack_id,
            binding_id=self.match.binding.binding_id,
            object_type=obj.object_type,
            value_path=self.value_path,
            literal_inputs=literals,
            row_inputs=row_inputs,
            scope_choice=scope_choice,
        )

    def resolve_scope(self, *, scope_choice: str | None = None) -> TypeaheadScope:
        return self.provider.scope(self.build_context(scope_choice=scope_choice))

    def durable_fingerprint(self, scope_digest: str, identity: Mapping[str, Any]) -> str:
        """Deterministic durable selected_from fingerprint (zero network calls, never expires)."""
        data = [
            "typeahead:v1",
            self.match.envelope.domain_pack_id,
            self.match.binding.binding_id,
            scope_digest,
            identity,
        ]
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode("utf-8")).hexdigest()

    def verified(self, value: Mapping[str, Any]) -> bool:
        """Verify persisted curator override against current row scope without network I/O."""
        if not is_curator_override(value):
            return False
        override = value.get("curator_override")
        if not isinstance(override, Mapping) or override.get("verified_on_server") is not True:
            return False
        scope = self.resolve_scope()
        if not scope.supported:
            return False
        identity = {key: value.get(key) for key in self.spec.identity_keys}
        return override.get("selected_from") == self.durable_fingerprint(scope.scope_digest, identity)


def typeahead_targets(
    registry: DomainPackValidationRegistry,
    envelope: DomainEnvelope,
    obj: CuratableObjectEnvelope,
) -> Iterator[TypeaheadTarget]:
    """Yield unique concrete typeahead picker targets for one envelope object."""
    specs = declared_resolvable_fields(registry.domain_pack.metadata, obj.object_type)
    if not specs:
        return
    fields = {field.field_path: field for field in registry.object_definitions_by_type[obj.object_type].fields}
    row = envelope.model_copy(update={"extracted_objects": [obj]})
    seen: set[tuple[str, str]] = set()
    adapters = load_curation_adapter_registry()
    for match in registry.match_bindings(row, states=[ValidationBindingState.ACTIVE]):
        if match.object_envelope is not obj or not match.field_path:
            continue
        agent = match.binding.validator_agent
        if agent is None:
            continue
        provider = adapters.get_typeahead_provider(agent.package_id, agent.agent_id)
        if provider is None:
            continue
        target = _resolvable_target(match.field_path, specs)
        if target is None:
            continue
        path, spec, _ = target
        if not path:
            continue
        dedup_key = (match.binding.binding_id, path)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        if not (
            match.binding.allow_protected_picker
            or curator_override_allowed(fields, path, spec)["overridable"]
        ):
            continue
        outputs = {
            dest.rpartition(".")[2]: name
            for name, dest in match.binding.expected_result_fields.items()
            if isinstance(dest, str) and match.resolve_input_path(dest).rpartition(".")[0] == path
        }
        if set(outputs) != set(spec.identity_keys):
            continue
        yield TypeaheadTarget(match, provider, path, spec, outputs, specs)


def require_typeahead_picker(
    registry: DomainPackValidationRegistry,
    envelope: DomainEnvelope,
    obj: CuratableObjectEnvelope,
    field_path: str,
) -> TypeaheadTarget:
    matches = [
        target
        for target in typeahead_targets(registry, envelope, obj)
        if field_path == target.value_path
        or field_path in {f"{target.value_path}.{key}" for key in target.spec.identity_keys}
    ]
    if len(matches) != 1:
        raise HTTPException(422, "Field does not have a unique typeahead picker in this row")
    return matches[0]


def _load_target_for_request(
    db: Session,
    session_id: UUID,
    envelope_id: str,
    object_id: str,
    field_path: str,
    *,
    expected_revision: int | None = None,
    token_revision: Any = None,
    release_read_tx: bool = False,
) -> tuple[int, DomainEnvelope, CuratableObjectEnvelope, TypeaheadTarget]:
    try:
        try:
            validate_field_path_syntax(field_path)
        except ValueError as exc:
            raise HTTPException(422, "Invalid typeahead field path") from exc
        row = load_domain_envelope_row_for_patch(db, envelope_id)
        if row is None or row.session_id != session_id:
            raise HTTPException(404, "Domain envelope not found")
        row_revision = int(row.revision)
        if expected_revision is not None and (
            expected_revision != row_revision
            or (token_revision is not None and token_revision != row_revision)
        ):
            raise HTTPException(409, "Envelope revision changed. Please re-run your lookup selection.")
        envelope = DomainEnvelope.model_validate(row.envelope_json)
        obj = next((o for o in envelope.extracted_objects if object_id in (o.object_id, o.pending_ref_id)), None)
        candidates = load_envelope_candidates_for_patch(db, session_id=session_id, envelope_id=envelope_id)
        linked = [c for c in candidates if obj and c.object_id and c.object_id in (obj.object_id, obj.pending_ref_id)]
        if obj is None or not linked:
            raise HTTPException(404, "Review object not found")
        for candidate in linked:
            require_visible_candidate_for_curator_write(candidate)
        pack = resolve_curation_domain_pack_by_id(envelope.domain_pack_id)
        if pack is None:
            raise HTTPException(422, "Domain pack unavailable for typeahead lookup")
        target = require_typeahead_picker(DomainPackValidationRegistry.from_domain_pack(pack), envelope, obj, field_path)
        return row_revision, envelope, obj, target
    finally:
        if release_read_tx:
            db.rollback()


def _current_identity_snapshot(target: TypeaheadTarget, obj: CuratableObjectEnvelope) -> dict[str, Any]:
    current, _ = _value_at_path(obj.payload, target.value_path)
    if not isinstance(current, Mapping):
        return {}
    return {
        key: current.get(key)
        for key in target.spec.identity_keys
        if current.get(key) is not None
        and (not isinstance(current.get(key), str) or current.get(key).strip() != "")
    }


def _report_sanitized_provider_failure(exc: Exception, *, operation: str) -> None:
    error_type = type(exc).__name__
    report_runtime_exception(
        sanitized_runtime_error(f"Workspace typeahead {operation} provider failure ({error_type})"),
        component="curation_workspace_typeahead",
        operation=operation,
        tags={"error_type": error_type},
        context={"operation": operation, "error_type": error_type},
        fingerprint=["curation_workspace_typeahead", operation, error_type],
        include_request=False,
    )


def _map_provider_exception(exc: Exception, *, operation: str) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, TypeaheadRateLimitError):
        return HTTPException(
            status_code=429,
            detail={
                "error": "typeahead_rate_limited",
                "message": "Upstream lookup service rate-limited requests. Please wait a moment and try again.",
            },
        )
    _report_sanitized_provider_failure(exc, operation=operation)
    if isinstance(exc, (TypeaheadUnavailableError, TimeoutError)):
        return HTTPException(
            status_code=503,
            detail={
                "error": "typeahead_unavailable",
                "message": "Live lookup service is temporarily unavailable. Existing values are unchanged.",
            },
        )
    logger.warning(
        "Typeahead %s failed unexpectedly (%s)",
        operation,
        type(exc).__name__,
        extra={"sentry_skip_event": True},
    )
    return HTTPException(
        status_code=503,
        detail={
            "error": "typeahead_unavailable",
            "message": "Live lookup service is temporarily unavailable. Existing values are unchanged.",
        },
    )


async def search_typeahead(
    db: Session,
    session_id: UUID,
    envelope_id: str,
    request: CurationTypeaheadRequest,
) -> CurationTypeaheadResponse:
    """Run bounded live typeahead search with pre-dispatch admission control."""
    if not is_workspace_typeahead_enabled():
        raise HTTPException(
            status_code=503,
            detail={
                "error": "typeahead_disabled",
                "message": "Live typeahead lookup is currently disabled by server configuration.",
            },
        )
    # Fail fast before DB or upstream calls if multi-worker signing config is invalid.
    _signing_secret()

    min_chars = get_workspace_typeahead_min_query_chars()
    debounce_ms = get_workspace_typeahead_debounce_ms()

    # Acquire search admission slot BEFORE any app-DB or threadpool work so typing
    # bursts never starve live LLM validators or curator saves.
    search_sem = _semaphore_for(_search_semaphores, get_workspace_typeahead_search_concurrency())
    await _acquire_or_fail_fast(search_sem, kind="search")
    try:
        row_revision, envelope, obj, target = await run_in_threadpool(
            _load_target_for_request,
            db,
            session_id,
            envelope_id,
            request.object_id,
            request.field_path,
            release_read_tx=True,
        )
        scope = target.resolve_scope(scope_choice=request.scope_choice)

        if not scope.supported:
            return CurationTypeaheadResponse(
                status="unsupported",
                envelope_revision=row_revision,
                min_query_chars=min_chars,
                debounce_ms=debounce_ms,
                scope_label=scope.scope_label,
                unsupported_reason=scope.unsupported_reason or "Live lookup is not supported for this field scope.",
                options=[],
            )

        current_check: TypeaheadCurrentCheck | None = None
        if request.include_current_status:
            current_identity = _current_identity_snapshot(target, obj)
            if current_identity:
                try:
                    current_check = await run_in_threadpool(target.provider.check_current, scope, current_identity)
                except Exception as exc:
                    # Report unexpected provider failures to Sentry without blocking modal open.
                    _report_sanitized_provider_failure(exc, operation="check_current")
                    logger.debug("Optional current-value status check skipped (%s)", type(exc).__name__)
                    current_check = None

        trimmed_query = request.query.strip()
        if len(trimmed_query) < min_chars:
            return CurationTypeaheadResponse(
                status="query_too_short",
                envelope_revision=row_revision,
                min_query_chars=min_chars,
                debounce_ms=debounce_ms,
                scope_label=scope.scope_label,
                current_status=current_check.status if current_check else None,  # type: ignore[arg-type]
                current_warning=current_check.warning if current_check else None,
                options=[],
            )

        max_results = get_workspace_typeahead_max_results()
        try:
            hits = await run_in_threadpool(target.provider.search, scope, trimmed_query, max_results)
        except Exception as exc:
            raise _map_provider_exception(exc, operation="search") from None
    finally:
        search_sem.release()

    ttl_seconds = get_workspace_typeahead_token_ttl_seconds()
    expires_at = int(time.time()) + ttl_seconds
    options: list[CurationTypeaheadOption] = []
    for hit in hits[:max_results]:
        token_payload = {
            "v": _TOKEN_VERSION,
            "sid": str(session_id),
            "eid": envelope_id,
            "rev": row_revision,
            "oid": request.object_id,
            "vp": target.value_path,
            "pid": envelope.domain_pack_id,
            "bid": target.match.binding.binding_id,
            "sd": scope.scope_digest,
            "loc": hit.locator,
            "sc": request.scope_choice,
            "exp": expires_at,
        }
        options.append(
            CurationTypeaheadOption(
                candidate_key=_sign_token(token_payload),
                label=hit.label,
                identifier=hit.identifier,
                synonyms=list(hit.synonyms),
                matched_synonym=hit.matched_synonym,
                details=dict(hit.details),
            )
        )

    return CurationTypeaheadResponse(
        status="ok" if options else "no_match",
        envelope_revision=row_revision,
        min_query_chars=min_chars,
        debounce_ms=debounce_ms,
        scope_label=scope.scope_label,
        current_status=current_check.status if current_check else None,  # type: ignore[arg-type]
        current_warning=current_check.warning if current_check else None,
        options=options,
    )


def _validate_token_claims(
    claims: Mapping[str, Any],
    *,
    session_id: UUID,
    envelope_id: str,
    row_revision: int,
    expected_revision: int,
    object_id: str,
    envelope: DomainEnvelope,
    target: TypeaheadTarget,
) -> tuple[TypeaheadScope, str]:
    if expected_revision != row_revision or claims.get("rev") != row_revision:
        raise HTTPException(409, "Envelope revision changed. Please re-run your lookup selection.")

    scope_choice = claims.get("sc") if isinstance(claims.get("sc"), str) else None
    scope = target.resolve_scope(scope_choice=scope_choice)
    if not scope.supported:
        raise HTTPException(422, scope.unsupported_reason or "Typeahead lookup is unsupported for this field scope")

    expected_claims = {
        "sid": str(session_id),
        "eid": envelope_id,
        "oid": object_id,
        "vp": target.value_path,
        "pid": envelope.domain_pack_id,
        "bid": target.match.binding.binding_id,
        "sd": scope.scope_digest,
    }
    if any(claims.get(k) != v for k, v in expected_claims.items()):
        raise HTTPException(422, "Typeahead selection does not match this field or row scope")

    locator = claims.get("loc")
    if not isinstance(locator, str) or not locator.strip():
        raise HTTPException(422, "Invalid typeahead selection locator")
    return scope, locator.strip()


def _build_verified_patch_payload(
    target: TypeaheadTarget,
    obj: CuratableObjectEnvelope,
    scope: TypeaheadScope,
    resolved_record: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if not isinstance(resolved_record, Mapping):
        raise HTTPException(422, "Selected term could not be verified or is obsolete/out-of-scope")

    identity: dict[str, Any] = {}
    for dest_key, result_field in target.outputs.items():
        val = resolved_record.get(result_field)
        if val is None or (isinstance(val, str) and not val.strip()):
            raise HTTPException(422, "Verified canonical record is missing required identity fields")
        identity[dest_key] = val

    current, _ = _value_at_path(obj.payload, target.value_path)
    before = {key: current.get(key) if isinstance(current, Mapping) else None for key in target.spec.identity_keys}
    durable_key = target.durable_fingerprint(scope.scope_digest, identity)
    return {
        "field_path": f"{target.value_path}.{target.spec.identity_keys[0]}",
        "before": before,
        "value": identity,
        "verified_candidate_key": durable_key,
        "verified_binding_id": target.match.binding.binding_id,
    }


def resolve_typeahead_selection_sync(
    db: Session,
    session_id: UUID,
    envelope_id: str,
    *,
    object_id: str,
    field_path: str,
    expected_revision: int,
    candidate_key: str,
) -> dict[str, Any]:
    """Bounded synchronous variant used when patch_envelope_field is invoked outside the async route."""
    claims = _verify_token(candidate_key)
    row_revision, envelope, obj, target = _load_target_for_request(
        db,
        session_id,
        envelope_id,
        object_id,
        field_path,
        expected_revision=expected_revision,
        token_revision=claims.get("rev"),
        release_read_tx=False,
    )
    scope, locator = _validate_token_claims(
        claims,
        session_id=session_id,
        envelope_id=envelope_id,
        row_revision=row_revision,
        expected_revision=expected_revision,
        object_id=object_id,
        envelope=envelope,
        target=target,
    )
    sem = _sync_verify_sem(get_workspace_typeahead_verify_concurrency())
    timeout_seconds = get_workspace_typeahead_acquire_timeout_ms() / 1000.0
    if not sem.acquire(timeout=timeout_seconds):
        raise HTTPException(
            status_code=503,
            detail={
                "error": "typeahead_verify_busy",
                "message": "Live lookup service is temporarily busy. Please try again in a moment.",
            },
        )
    try:
        try:
            resolved_record = target.provider.resolve(scope, locator)
        except Exception as exc:
            raise _map_provider_exception(exc, operation="resolve") from None
    finally:
        sem.release()
    return _build_verified_patch_payload(target, obj, scope, resolved_record)


async def resolve_typeahead_selection(
    db: Session,
    session_id: UUID,
    envelope_id: str,
    *,
    object_id: str,
    field_path: str,
    expected_revision: int,
    candidate_key: str,
) -> dict[str, Any]:
    """Verify a signed typeahead selection token and run one exact-ID canonical DB lookup."""
    claims = _verify_token(candidate_key)
    verify_sem = _semaphore_for(_verify_semaphores, get_workspace_typeahead_verify_concurrency())
    await _acquire_or_fail_fast(verify_sem, kind="verify")
    try:
        row_revision, envelope, obj, target = await run_in_threadpool(
            _load_target_for_request,
            db,
            session_id,
            envelope_id,
            object_id,
            field_path,
            expected_revision=expected_revision,
            token_revision=claims.get("rev"),
            release_read_tx=True,
        )
        scope, locator = _validate_token_claims(
            claims,
            session_id=session_id,
            envelope_id=envelope_id,
            row_revision=row_revision,
            expected_revision=expected_revision,
            object_id=object_id,
            envelope=envelope,
            target=target,
        )
        try:
            resolved_record = await run_in_threadpool(target.provider.resolve, scope, locator)
        except Exception as exc:
            raise _map_provider_exception(exc, operation="resolve") from None
    finally:
        verify_sem.release()

    return _build_verified_patch_payload(target, obj, scope, resolved_record)
