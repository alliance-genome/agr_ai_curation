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
import time
from dataclasses import dataclass, field, replace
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
    CurationTypeaheadRouteOption,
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
class TypeaheadRouteTarget:
    """One selectable route inside a routed live typeahead binding."""

    route_value: str
    label: str
    match: ValidatorBindingMatch
    provider: TypeaheadProvider
    outputs: dict[str, str]
    optional_outputs: dict[str, str]


@dataclass(frozen=True)
class TypeaheadTarget:
    """Resolved live typeahead picker binding for one concrete embedded identity field."""

    match: ValidatorBindingMatch
    provider: TypeaheadProvider | None
    value_path: str
    spec: ResolvableSpec
    outputs: dict[str, str]
    resolvable_specs: Mapping[str, ResolvableSpec]
    optional_outputs: dict[str, str] = field(default_factory=dict)
    routes: tuple[TypeaheadRouteTarget, ...] = ()
    route_by_path: str | None = None

    @property
    def default_route(self) -> str | None:
        if not self.routes:
            return None
        current = self.match.binding.route_value
        if current and any(route.route_value == current for route in self.routes):
            return current
        return self.routes[0].route_value

    def available_route_options(self) -> list[CurationTypeaheadRouteOption]:
        return [
            CurationTypeaheadRouteOption(value=route.route_value, label=route.label)
            for route in self.routes
        ]

    def select_route(
        self, route_choice: str | None = None
    ) -> tuple[str | None, ValidatorBindingMatch, TypeaheadProvider, dict[str, str], dict[str, str]]:
        if not self.routes:
            if route_choice is not None:
                raise HTTPException(422, "Route selection is not supported for this typeahead field")
            assert self.provider is not None
            return (
                None,
                self.match,
                self.provider,
                dict(self.outputs),
                dict(self.optional_outputs),
            )
        chosen = route_choice if route_choice is not None else self.default_route
        for route in self.routes:
            if route.route_value == chosen:
                return (
                    route.route_value,
                    route.match,
                    route.provider,
                    dict(route.outputs),
                    dict(route.optional_outputs),
                )
        raise HTTPException(422, "Invalid typeahead route choice for this field")

    def build_context(
        self,
        *,
        scope_choice: str | None = None,
        route_choice: str | None = None,
    ) -> tuple[str | None, TypeaheadProvider, TypeaheadContext]:
        active_route, effective_match, effective_provider, _, _ = self.select_route(route_choice)
        obj = effective_match.object_envelope
        assert obj is not None
        literals = binding_literal_inputs(effective_match) or {}
        row_inputs = _row_inputs_for_match(effective_match, self.resolvable_specs)
        context = TypeaheadContext(
            domain_pack_id=effective_match.envelope.domain_pack_id,
            binding_id=effective_match.binding.binding_id,
            object_type=obj.object_type,
            value_path=self.value_path,
            literal_inputs=literals,
            row_inputs=row_inputs,
            scope_choice=scope_choice,
            route_choice=active_route,
        )
        return active_route, effective_provider, context

    def resolve_scope(
        self,
        *,
        scope_choice: str | None = None,
        route_choice: str | None = None,
    ) -> TypeaheadScope:
        _, provider, context = self.build_context(scope_choice=scope_choice, route_choice=route_choice)
        return provider.scope(context)

    def durable_fingerprint(
        self,
        scope_digest: str,
        identity: Mapping[str, Any],
        *,
        route_choice: str | None = None,
    ) -> str:
        """Deterministic durable selected_from fingerprint (zero network calls, never expires)."""
        if route_choice is not None:
            data: list[Any] = [
                "typeahead:v1",
                self.match.envelope.domain_pack_id,
                self.match.binding.binding_id,
                route_choice,
                scope_digest,
                identity,
            ]
        else:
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
        active_route: str | None = None
        if self.routes:
            current_route = self.match.binding.route_value
            if not current_route or not any(route.route_value == current_route for route in self.routes):
                return False
            active_route = current_route
        default_scope = self.resolve_scope(route_choice=active_route, scope_choice=None)
        candidate_scopes = [default_scope]
        if default_scope.supported and default_scope.scope_toggle_choice:
            candidate_scopes.append(
                self.resolve_scope(
                    route_choice=active_route,
                    scope_choice=default_scope.scope_toggle_choice,
                )
            )
        identity = {key: value.get(key) for key in self.spec.identity_keys}
        selected_from = override.get("selected_from")
        return any(
            scope.supported
            and selected_from == self.durable_fingerprint(
                scope.scope_digest,
                identity,
                route_choice=active_route,
            )
            for scope in candidate_scopes
        )


def _outputs_for_binding(
    match: ValidatorBindingMatch,
    path: str,
    spec: ResolvableSpec,
) -> tuple[dict[str, str], dict[str, str]] | None:
    def _dest_key(dest: Any) -> str | None:
        if not isinstance(dest, str):
            return None
        resolved = match.resolve_input_path(dest)
        parent, sep, leaf = resolved.rpartition(".")
        if path == "":
            return resolved if not sep else None
        return leaf if sep and parent == path else None

    required_outputs: dict[str, str] = {}
    for name, dest in match.binding.expected_result_fields.items():
        key = _dest_key(dest)
        if key is not None:
            required_outputs[key] = name
    optional_outputs: dict[str, str] = {}
    for name, dest in (match.binding.optional_result_fields or {}).items():
        key = _dest_key(dest)
        if key is not None and key not in required_outputs:
            optional_outputs[key] = name
    if (set(required_outputs) | set(optional_outputs)) != set(spec.identity_keys):
        return None
    return required_outputs, optional_outputs


def _route_display_label(
    registry: DomainPackValidationRegistry,
    fields: Mapping[str, Any],
    route_by_path: str | None,
    route_value: str,
) -> str:
    if route_by_path:
        field_def = fields.get(route_by_path)
        enum_ref = getattr(field_def, "enum_ref", None) if field_def is not None else None
        if enum_ref:
            enum_def = next(
                (item for item in registry.domain_pack.metadata.enum_definitions if item.enum_id == enum_ref),
                None,
            )
            if enum_def is not None:
                for entry in enum_def.values:
                    if entry.value == route_value and entry.label:
                        return entry.label
    return route_value.replace("_", " ").title()


def has_mirrored_picker_definitions(registry: DomainPackValidationRegistry) -> bool:
    """Return True iff the pack declares any mirrored validation result fields."""
    return any(
        field.metadata.get("validation_result_binding_id")
        and field.metadata.get("validation_result_field")
        for obj_def in registry.domain_pack.metadata.object_definitions
        for field in obj_def.fields
    )


def _mirrored_typeahead_target(
    registry: DomainPackValidationRegistry,
    envelope: DomainEnvelope,
    obj: CuratableObjectEnvelope,
    fields: Mapping[str, Any],
    path: str,
    spec: ResolvableSpec,
    adapters: Any,
    *,
    objects_by_ref: Mapping[tuple[str, str], CuratableObjectEnvelope] | None = None,
) -> TypeaheadTarget | None:
    """Resolve a live typeahead target for a value that mirrors a linked object's binding."""
    prefix = f"{path}." if path else ""
    mirrored = {key: fields.get(f"{prefix}{key}") for key in spec.identity_keys}
    binding_ids = {
        field.metadata.get("validation_result_binding_id") if field is not None else None
        for field in mirrored.values()
    }
    if len(binding_ids) != 1 or None in binding_ids or not all(
        field is not None and field.metadata.get("validation_result_field")
        for field in mirrored.values()
    ):
        return None
    binding_id = str(next(iter(binding_ids)))
    binding = next(
        (
            item
            for item in registry.bindings
            if item.binding_id == binding_id and item.state is ValidationBindingState.ACTIVE
        ),
        None,
    )
    if binding is None or binding.routes is not None or binding.validator_agent is None:
        return None
    provider = adapters.get_typeahead_provider(
        binding.validator_agent.package_id,
        binding.validator_agent.agent_id,
    )
    if provider is None:
        return None
    if not (
        binding.allow_protected_picker
        or curator_override_allowed(fields, path, spec)["overridable"]
    ):
        return None
    if objects_by_ref is None:
        objects_by_ref = {
            ref_key: item for item in envelope.extracted_objects for ref_key in item.ref_keys()
        }
    sources = [
        objects_by_ref[ref.ref_key()]
        for ref in obj.object_refs
        if ref.ref_key() in objects_by_ref
        and objects_by_ref[ref.ref_key()].object_type in binding.object_types
    ]
    if len(sources) != 1:
        return None
    source = sources[0]
    source_row = envelope.model_copy(update={"extracted_objects": [source]})
    source_match = next(
        (
            m
            for m in registry.match_bindings(source_row, states=[ValidationBindingState.ACTIVE])
            if m.object_envelope is source and m.binding.binding_id == binding_id
        ),
        None,
    )
    if source_match is None:
        return None
    outputs = {
        key: str(mirror_field.metadata["validation_result_field"])
        for key, mirror_field in mirrored.items()
        if mirror_field is not None
    }
    source_specs = declared_resolvable_fields(registry.domain_pack.metadata, source.object_type)
    return TypeaheadTarget(
        match=source_match,
        provider=provider,
        value_path=path,
        spec=spec,
        outputs=outputs,
        resolvable_specs=source_specs,
    )


def typeahead_targets(
    registry: DomainPackValidationRegistry,
    envelope: DomainEnvelope,
    obj: CuratableObjectEnvelope,
    *,
    objects_by_ref: Mapping[tuple[str, str], CuratableObjectEnvelope] | None = None,
) -> Iterator[TypeaheadTarget]:
    """Yield unique concrete typeahead picker targets for one envelope object."""
    specs = declared_resolvable_fields(registry.domain_pack.metadata, obj.object_type)
    if not specs:
        return
    fields = {field.field_path: field for field in registry.object_definitions_by_type[obj.object_type].fields}
    row = envelope.model_copy(update={"extracted_objects": [obj]})
    seen: set[tuple[str, str]] = set()
    covered_paths: set[str] = set()
    adapters = load_curation_adapter_registry()
    for match in registry.match_bindings(row, states=[ValidationBindingState.ACTIVE]):
        if match.object_envelope is not obj:
            continue
        if match.field_path:
            target = _resolvable_target(match.field_path, specs)
            if target is None:
                continue
            path, spec, _ = target
        elif "" in specs:
            path, spec = "", specs[""]
        else:
            continue
        dedup_key = (match.binding.binding_id, path)
        if dedup_key in seen:
            continue
        if not (
            match.binding.allow_protected_picker
            or curator_override_allowed(fields, path, spec)["overridable"]
        ):
            continue

        if match.binding.routes is not None:
            route_targets: list[TypeaheadRouteTarget] = []
            for route_key, route in match.binding.routes.items():
                provider = adapters.get_typeahead_provider(
                    route.validator_agent.package_id,
                    route.validator_agent.agent_id,
                )
                if provider is None:
                    continue
                route_match = replace(match, binding=match.binding.for_route(route_key))
                mapped = _outputs_for_binding(route_match, path, spec)
                if mapped is None:
                    continue
                req_outputs, opt_outputs = mapped
                route_targets.append(
                    TypeaheadRouteTarget(
                        route_value=route_key,
                        label=_route_display_label(
                            registry,
                            fields,
                            match.binding.route_by_path,
                            route_key,
                        ),
                        match=route_match,
                        provider=provider,
                        outputs=req_outputs,
                        optional_outputs=opt_outputs,
                    )
                )
            if not route_targets:
                continue
            seen.add(dedup_key)
            covered_paths.add(path)
            route_by_path = (
                match.resolve_input_path(match.binding.route_by_path)
                if match.binding.route_by_path
                else None
            )
            yield TypeaheadTarget(
                match=match,
                provider=None,
                value_path=path,
                spec=spec,
                outputs={},
                resolvable_specs=specs,
                optional_outputs={},
                routes=tuple(route_targets),
                route_by_path=route_by_path,
            )
            continue

        agent = match.binding.validator_agent
        if agent is None:
            continue
        provider = adapters.get_typeahead_provider(agent.package_id, agent.agent_id)
        if provider is None:
            continue
        mapped = _outputs_for_binding(match, path, spec)
        if mapped is None:
            continue
        req_outputs, opt_outputs = mapped
        seen.add(dedup_key)
        covered_paths.add(path)
        yield TypeaheadTarget(
            match=match,
            provider=provider,
            value_path=path,
            spec=spec,
            outputs=req_outputs,
            resolvable_specs=specs,
            optional_outputs=opt_outputs,
        )

    for path, spec in specs.items():
        if path in covered_paths:
            continue
        mirrored_target = _mirrored_typeahead_target(
            registry, envelope, obj, fields, path, spec, adapters, objects_by_ref=objects_by_ref
        )
        if mirrored_target is not None:
            covered_paths.add(path)
            yield mirrored_target


def require_typeahead_picker(
    registry: DomainPackValidationRegistry,
    envelope: DomainEnvelope,
    obj: CuratableObjectEnvelope,
    field_path: str,
) -> TypeaheadTarget:
    def _matches_path(target: TypeaheadTarget) -> bool:
        if target.value_path == "":
            return field_path in set(target.spec.identity_keys)
        return field_path == target.value_path or field_path in {
            f"{target.value_path}.{key}" for key in target.spec.identity_keys
        }

    matches = [
        target
        for target in typeahead_targets(registry, envelope, obj)
        if _matches_path(target)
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
    current = obj.payload if target.value_path == "" else _value_at_path(obj.payload, target.value_path)[0]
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
        active_route, provider, context = target.build_context(
            scope_choice=request.scope_choice,
            route_choice=request.route_choice,
        )
        scope = provider.scope(context)
        available_routes = target.available_route_options()

        if not scope.supported:
            return CurationTypeaheadResponse(
                status="unsupported",
                envelope_revision=row_revision,
                min_query_chars=min_chars,
                debounce_ms=debounce_ms,
                scope_label=scope.scope_label,
                scope_toggle_label=scope.scope_toggle_label,
                scope_toggle_active=scope.scope_toggle_active,
                scope_toggle_choice=scope.scope_toggle_choice,
                available_routes=available_routes,
                active_route=active_route,
                unsupported_reason=scope.unsupported_reason or "Live lookup is not supported for this field scope.",
                options=[],
            )

        current_check: TypeaheadCurrentCheck | None = None
        should_check_current = request.include_current_status and (
            not target.routes or active_route == target.match.binding.route_value
        )
        if should_check_current:
            current_identity = _current_identity_snapshot(target, obj)
            if current_identity:
                try:
                    current_check = await run_in_threadpool(provider.check_current, scope, current_identity)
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
                scope_toggle_label=scope.scope_toggle_label,
                scope_toggle_active=scope.scope_toggle_active,
                scope_toggle_choice=scope.scope_toggle_choice,
                available_routes=available_routes,
                active_route=active_route,
                current_status=current_check.status if current_check else None,  # type: ignore[arg-type]
                current_warning=current_check.warning if current_check else None,
                options=[],
            )

        max_results = get_workspace_typeahead_max_results()
        try:
            hits = await run_in_threadpool(provider.search, scope, trimmed_query, max_results)
        except Exception as exc:
            raise _map_provider_exception(exc, operation="search") from None
    finally:
        search_sem.release()

    ttl_seconds = get_workspace_typeahead_token_ttl_seconds()
    expires_at = int(time.time()) + ttl_seconds
    options: list[CurationTypeaheadOption] = []
    for hit in hits[:max_results]:
        token_payload: dict[str, Any] = {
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
        if active_route is not None:
            token_payload["rc"] = active_route
        if hit.secondary_locator:
            token_payload["sloc"] = hit.secondary_locator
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
        scope_toggle_label=scope.scope_toggle_label,
        scope_toggle_active=scope.scope_toggle_active,
        scope_toggle_choice=scope.scope_toggle_choice,
        available_routes=available_routes,
        active_route=active_route,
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
) -> tuple[str | None, TypeaheadProvider, dict[str, str], dict[str, str], TypeaheadScope, str, str | None]:
    if expected_revision != row_revision or claims.get("rev") != row_revision:
        raise HTTPException(409, "Envelope revision changed. Please re-run your lookup selection.")

    raw_route_choice = claims.get("rc")
    if raw_route_choice is not None and not isinstance(raw_route_choice, str):
        raise HTTPException(422, "Invalid typeahead selection route")
    if target.routes and raw_route_choice is None:
        raise HTTPException(422, "Typeahead selection is missing required route claim")
    active_route, _, provider, required_outputs, optional_outputs = target.select_route(raw_route_choice)

    scope_choice = claims.get("sc") if isinstance(claims.get("sc"), str) else None
    scope = target.resolve_scope(scope_choice=scope_choice, route_choice=active_route)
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
    raw_secondary = claims.get("sloc")
    if raw_secondary is not None and not isinstance(raw_secondary, str):
        raise HTTPException(422, "Invalid typeahead selection secondary locator")
    secondary_locator = raw_secondary.strip() if isinstance(raw_secondary, str) and raw_secondary.strip() else None
    return active_route, provider, required_outputs, optional_outputs, scope, locator.strip(), secondary_locator


def _build_verified_patch_payload(
    target: TypeaheadTarget,
    obj: CuratableObjectEnvelope,
    scope: TypeaheadScope,
    resolved_record: Mapping[str, Any] | None,
    *,
    active_route: str | None = None,
    required_outputs: Mapping[str, str] | None = None,
    optional_outputs: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    if not isinstance(resolved_record, Mapping):
        raise HTTPException(422, "Selected term could not be verified or is obsolete/out-of-scope")

    req_map = required_outputs if required_outputs is not None else target.outputs
    opt_map = optional_outputs if optional_outputs is not None else target.optional_outputs

    identity: dict[str, Any] = {}
    for dest_key, result_field in req_map.items():
        val = resolved_record.get(result_field)
        if val is None or (isinstance(val, str) and not val.strip()):
            raise HTTPException(422, "Verified canonical record is missing required identity fields")
        identity[dest_key] = val
    for dest_key, result_field in opt_map.items():
        val = resolved_record.get(result_field)
        identity[dest_key] = None if (val is None or (isinstance(val, str) and not val.strip())) else val

    current = obj.payload if target.value_path == "" else _value_at_path(obj.payload, target.value_path)[0]
    before = {key: current.get(key) if isinstance(current, Mapping) else None for key in target.spec.identity_keys}
    durable_key = target.durable_fingerprint(scope.scope_digest, identity, route_choice=active_route)
    primary_field_path = (
        target.spec.identity_keys[0]
        if target.value_path == ""
        else f"{target.value_path}.{target.spec.identity_keys[0]}"
    )
    payload: dict[str, Any] = {
        "field_path": primary_field_path,
        "before": before,
        "value": identity,
        "verified_candidate_key": durable_key,
        "verified_binding_id": target.match.binding.binding_id,
    }
    if target.route_by_path and active_route is not None:
        # Always include the active route companion on every verified routed selection so
        # override audits and _atomic_identity_anchors retain complete companion membership.
        payload["companion_updates"] = {target.route_by_path: active_route}
    return payload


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
        (
            active_route,
            provider,
            required_outputs,
            optional_outputs,
            scope,
            locator,
            secondary_locator,
        ) = _validate_token_claims(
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
            resolved_record = await run_in_threadpool(
                provider.resolve,
                scope,
                locator,
                secondary_locator=secondary_locator,
            )
        except Exception as exc:
            raise _map_provider_exception(exc, operation="resolve") from None
    finally:
        verify_sem.release()

    return _build_verified_patch_payload(
        target,
        obj,
        scope,
        resolved_record,
        active_route=active_route,
        required_outputs=required_outputs,
        optional_outputs=optional_outputs,
    )
