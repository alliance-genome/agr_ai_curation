"""Thin Alliance typeahead adapters backed by agr_curation_api_client (0.18.0+).

Discovery uses A-Team OpenSearch REST endpoints via
``client.api.autocomplete_ontology``, ``client.api.autocomplete_entities``, and
``client.api.autocomplete_references``.
Save-time canonicalization and obsolete checks use exact B-tree SQL lookups via
``client.db.get_ontology_term_exact``, ``client.db.get_entity_exact``, and
``client.db.get_reference_exact`` on an isolated read-only PostgreSQL pool
(``max_overflow=0``) so interactive curator traffic never shares validator pools.
"""

from __future__ import annotations

from datetime import timedelta
import hashlib
import json
import os
import re
import threading
import time
from typing import Any, Callable, Literal, Mapping

from src.lib.curation_workspace.adapter_registry import (
    TypeaheadContext,
    TypeaheadCurrentCheck,
    TypeaheadHit,
    TypeaheadRateLimitError,
    TypeaheadScope,
    TypeaheadUnavailableError,
)


# Matches agr_curation_api.db_methods.DatabaseMethods.search_anatomy_terms exactly
# so live typeahead and validator re-checks never disagree on anatomy ontology class.
_ANATOMY_BY_PROVIDER: dict[str, tuple[str, str]] = {
    "WB": ("WBBTTerm", "WormBase Anatomy (WBbt)"),
    "FB": ("UBERONTerm", "Uberon Anatomy"),
    "ZFIN": ("ZFATerm", "Zebrafish Anatomy (ZFA)"),
    "MGI": ("EMAPATerm", "Mouse Embryonic Anatomy (EMAPA)"),
    "XB": ("XBATerm", "Xenopus Anatomy (XAO)"),
    "RGD": ("UBERONTerm", "Uberon Anatomy"),
    "SGD": ("UBERONTerm", "Uberon Anatomy"),
}

_LIFE_STAGE_BY_PROVIDER: dict[str, tuple[str, str]] = {
    "WB": ("WBLSTerm", "WormBase Life Stage (WBls)"),
    "FB": ("FBDVTerm", "FlyBase Development (FBdv)"),
    "ZFIN": ("ZFSTerm", "Zebrafish Developmental Stages (ZFS)"),
    "MGI": ("MMUSDVTerm", "Mouse Developmental Stages (MmusDv)"),
    "XB": ("XBSTerm", "Xenopus Developmental Stages"),
}

_GO_ASPECT_LABELS: dict[str, str] = {
    "biological_process": "Biological Process",
    "molecular_function": "Molecular Function",
    "cellular_component": "Cellular Component",
}

_DEFAULT_TERM_TYPE_LABELS: dict[str, str] = {
    "DOTerm": "Disease Ontology (DOID)",
    "ECOTerm": "Evidence & Conclusion Ontology (Alliance ECO subset)",
    "GOTerm": "Gene Ontology (GO)",
    "MMOTerm": "Measurement Method Ontology (MMO)",
    "MPTerm": "Mammalian Phenotype Ontology (MP)",
    "WBPhenotypeTerm": "WormBase Phenotype Ontology (WBPhenotype)",
    "ZECOTerm": "Experimental Conditions Ontology (ZECO condition subset)",
    "XCOTerm": "Experimental Condition Ontology (XCO)",
    "CHEBITerm": "ChEBI Chemical Entities",
    "UBERONTerm": "Uberon Anatomy",
    "NCBITaxonTerm": "NCBI Taxonomy",
    "HPTerm": "Human Phenotype Ontology (HP)",
}

# Alliance policy subsets enforced identically during both live discovery and exact save verification.
_MANDATORY_SUBSET_BY_TERM_TYPE: dict[str, str] = {
    "ECOTerm": "agr_eco_terms",
    "ZECOTerm": "ZECO_0000267",
}

_ZFIN_UNSUPPORTED_PHENOTYPE_REASON = (
    "ZFIN post-composed Entity-Quality phenotypes are not supported for live ontology lookup yet."
)

_NCBI_TAXON_RE = re.compile(r"^NCBITaxon:\d+$")

_PROVIDER_TO_TAXA: dict[str, tuple[tuple[str, ...], str]] = {
    "MGI": (("NCBITaxon:10090",), "Mouse (MGI)"),
    "FB": (("NCBITaxon:7227",), "Fruit fly (FB)"),
    "WB": (("NCBITaxon:6239",), "Worm (WB)"),
    "ZFIN": (("NCBITaxon:7955",), "Zebrafish (ZFIN)"),
    "RGD": (("NCBITaxon:10116",), "Rat (RGD)"),
    "SGD": (("NCBITaxon:559292", "NCBITaxon:4932"), "Yeast (SGD)"),
    "HGNC": (("NCBITaxon:9606",), "Human (HGNC)"),
    "XB": (("NCBITaxon:8355", "NCBITaxon:8364"), "Xenopus (XB)"),
}

_TAXON_DISPLAY_LABELS: dict[str, str] = {
    "NCBITaxon:10090": "Mouse (NCBITaxon:10090)",
    "NCBITaxon:7227": "Fruit fly (NCBITaxon:7227)",
    "NCBITaxon:6239": "Worm (NCBITaxon:6239)",
    "NCBITaxon:7955": "Zebrafish (NCBITaxon:7955)",
    "NCBITaxon:10116": "Rat (NCBITaxon:10116)",
    "NCBITaxon:559292": "Yeast (NCBITaxon:559292)",
    "NCBITaxon:4932": "Yeast (NCBITaxon:4932)",
    "NCBITaxon:9606": "Human (NCBITaxon:9606)",
    "NCBITaxon:8355": "Xenopus laevis (NCBITaxon:8355)",
    "NCBITaxon:8364": "Xenopus tropicalis (NCBITaxon:8364)",
}

# Cross-species entity fields default to All species (curators can narrow to row species if known).
_CROSS_SPECIES_BINDING_IDS: frozenset[str] = frozenset(
    {
        "disease_with_gene_validation",
        "go_with_from_gene_validation",
    }
)

_ENTITY_PLURAL_LABELS: dict[str, str] = {
    "gene": "genes",
    "allele": "alleles",
    "agm": "affected genomic models",
}

_ENTITY_SINGULAR_LABELS: dict[str, str] = {
    "gene": "gene",
    "allele": "allele",
    "agm": "affected genomic model",
}


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        parsed = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, parsed)


def _scope_digest(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _normalize_go_aspect(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower().replace(" ", "_")
    aliases = {
        "bp": "biological_process",
        "mf": "molecular_function",
        "cc": "cellular_component",
        "p": "biological_process",
        "f": "molecular_function",
        "c": "cellular_component",
    }
    normalized = aliases.get(cleaned, cleaned)
    return normalized if normalized in _GO_ASPECT_LABELS else None


def _normalize_provider(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().upper()
    return cleaned or None


def _find_matched_synonym(query: str, label: str, identifier: str | None, synonyms: list[str]) -> str | None:
    q = query.strip().casefold()
    if not q:
        return None
    if q in label.casefold() or (identifier and q in identifier.casefold()):
        return None
    for syn in synonyms:
        if q in syn.casefold():
            return syn
    return None


def _build_default_api_client() -> Any:
    """Build a dedicated REST client for A-Team OpenSearch autocomplete.

    Fails closed when no explicit token is configured so we never invoke
    implicit Cognito admin-token acquisition during interactive traffic.
    """
    from agr_curation_api import AGRCurationAPIClient, APIConfig

    base_url = (
        os.getenv("AGR_TYPEAHEAD_API_URL", "").strip()
        or os.getenv("ATEAM_API_URL", "").strip()
        or "https://curation.alliancegenome.org/api"
    )
    api_token = os.getenv("AGR_TYPEAHEAD_API_TOKEN", "").strip() or None
    raw_auth_mode = os.getenv("AGR_TYPEAHEAD_AUTH_MODE", "").strip().lower()
    if not raw_auth_mode:
        auth_mode = "api_token"
    elif raw_auth_mode in ("api_token", "bearer"):
        auth_mode = raw_auth_mode
    else:
        raise TypeaheadUnavailableError(
            f"Unsupported AGR_TYPEAHEAD_AUTH_MODE '{raw_auth_mode}'."
        )

    if not api_token:
        raise TypeaheadUnavailableError(
            "AGR_TYPEAHEAD_API_TOKEN is required for live ontology typeahead discovery."
        )

    search_concurrency = _env_int("WORKSPACE_TYPEAHEAD_SEARCH_CONCURRENCY", 8, minimum=1)
    connect_ms = _env_int("WORKSPACE_TYPEAHEAD_CONNECT_TIMEOUT_MS", 500, minimum=50)
    read_ms = _env_int("WORKSPACE_TYPEAHEAD_READ_TIMEOUT_MS", 1500, minimum=100)

    api_config = APIConfig(
        base_url=base_url,
        auth_token=api_token,
        auth_mode=auth_mode,  # type: ignore[arg-type]
        connect_timeout=timedelta(milliseconds=connect_ms),
        timeout=timedelta(milliseconds=read_ms),
        pool_connections=search_concurrency,
        pool_maxsize=search_concurrency,
    )
    return AGRCurationAPIClient(config=api_config)


def _build_default_db_client() -> Any:
    """Build an isolated read-only PostgreSQL DatabaseMethods client.

    Fails closed when no explicit curation-DB URL is configured so we never
    fall back to ``DatabaseConfig()`` (writable defaults / unrelated env vars).
    """
    from agr_ai_curation_runtime import get_curation_resolver
    from agr_curation_api import DatabaseConfig, DatabaseMethods

    db_url = get_curation_resolver().get_connection_url()
    if not db_url:
        raise TypeaheadUnavailableError(
            "Curation database connection URL is not configured for ontology verification."
        )
    db_config = DatabaseConfig(
        connection_url=db_url,
        pool_size=_env_int("WORKSPACE_TYPEAHEAD_DB_POOL_SIZE", 4, minimum=1),
        max_overflow=0,
        pool_timeout=_env_int("WORKSPACE_TYPEAHEAD_DB_POOL_TIMEOUT_MS", 250, minimum=50) / 1000.0,
        statement_timeout_ms=_env_int("WORKSPACE_TYPEAHEAD_DB_STATEMENT_TIMEOUT_MS", 750, minimum=100),
        read_only=True,
    )
    return DatabaseMethods(db_config)


def _slim_match_rank(query_cf: str, *, curie: str, name: str, synonyms: list[str]) -> tuple[int, str, str] | None:
    """Return a deterministic sort key if a slim term matches ``query_cf``, else ``None``."""
    curie_cf = curie.casefold()
    name_cf = name.casefold()
    if curie_cf == query_cf or name_cf == query_cf:
        return (0, name_cf, curie_cf)
    if curie_cf.startswith(query_cf) or name_cf.startswith(query_cf):
        return (1, name_cf, curie_cf)
    if query_cf in curie_cf or query_cf in name_cf:
        return (2, name_cf, curie_cf)
    for syn in synonyms:
        syn_cf = syn.casefold()
        if syn_cf == query_cf:
            return (3, name_cf, curie_cf)
        if syn_cf.startswith(query_cf):
            return (4, name_cf, curie_cf)
        if query_cf in syn_cf:
            return (5, name_cf, curie_cf)
    return None


def _translate_typeahead_exception(exc: Exception, *, label: str = "Alliance lookup") -> Exception:
    if isinstance(exc, (TypeaheadRateLimitError, TypeaheadUnavailableError)):
        return exc
    name = type(exc).__name__
    if name == "AGRRateLimitError":
        return TypeaheadRateLimitError(f"Upstream {label} rate-limited")
    if name in (
        "AGRAPIError",
        "AGRTimeoutError",
        "AGRConnectionError",
        "AGRAuthenticationError",
        "AGRServiceUnavailableError",
        "AGRValidationError",
    ) or isinstance(exc, (TimeoutError, ConnectionError, RuntimeError, OSError)):
        return TypeaheadUnavailableError(f"{label} unavailable ({name})")
    return exc


class _AllianceTypeaheadClients:
    """Shared isolated API + verify-DB + search-DB client pool container.

    Sharing one container across all Alliance typeahead providers keeps total
    DB connections bounded (two isolated pools per worker: save-time verification
    and interactive search/current checks) while allowing per-instance factory
    injection in tests.
    """

    def __init__(
        self,
        *,
        client_factory: Callable[[], Any] | None = None,
        verify_db_factory: Callable[[], Any] | None = None,
        search_db_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._client_factory = client_factory
        self._verify_db_factory = verify_db_factory
        self._search_db_factory = search_db_factory
        self._lock = threading.Lock()
        self._injected_client: Any | None = None
        self._api_client: Any | None = None
        self._verify_db_client: Any | None = None
        self._search_db_client: Any | None = None

    def _get_injected_client(self) -> Any:
        assert self._client_factory is not None
        with self._lock:
            if self._injected_client is None:
                self._injected_client = self._client_factory()
            return self._injected_client

    def get_api(self) -> Any:
        if self._client_factory is not None:
            return self._get_injected_client().api
        with self._lock:
            if self._api_client is None:
                self._api_client = _build_default_api_client()
            return self._api_client.api

    def get_verify_db(self) -> Any:
        if self._verify_db_factory is not None:
            with self._lock:
                if self._verify_db_client is None:
                    self._verify_db_client = self._verify_db_factory()
                return self._verify_db_client
        if self._client_factory is not None:
            return self._get_injected_client().db
        with self._lock:
            if self._verify_db_client is None:
                self._verify_db_client = _build_default_db_client()
            return self._verify_db_client

    def get_search_db(self) -> Any:
        if self._search_db_factory is not None:
            with self._lock:
                if self._search_db_client is None:
                    self._search_db_client = self._search_db_factory()
                return self._search_db_client
        if self._client_factory is not None:
            return self._get_injected_client().db
        with self._lock:
            if self._search_db_client is None:
                self._search_db_client = _build_default_db_client()
            return self._search_db_client

    def close(self) -> None:
        with self._lock:
            clients = [
                self._injected_client,
                self._api_client,
                self._verify_db_client,
                self._search_db_client,
            ]
            self._injected_client = None
            self._api_client = None
            self._verify_db_client = None
            self._search_db_client = None
        for client in clients:
            if client is not None and callable(getattr(client, "close", None)):
                client.close()


class AllianceOntologyTypeaheadProvider:
    """Alliance ontology discovery (A-Team OpenSearch) + exact verification (curation-db)."""

    def __init__(
        self,
        *,
        client_factory: Callable[[], Any] | None = None,
        verify_db_factory: Callable[[], Any] | None = None,
        search_db_factory: Callable[[], Any] | None = None,
        clients: _AllianceTypeaheadClients | None = None,
    ) -> None:
        if any(f is not None for f in (client_factory, verify_db_factory, search_db_factory)):
            self._clients = _AllianceTypeaheadClients(
                client_factory=client_factory,
                verify_db_factory=verify_db_factory,
                search_db_factory=search_db_factory,
            )
        else:
            self._clients = clients or _AllianceTypeaheadClients()
        self._lock = threading.Lock()
        # In-process TTL cache + per-scope single-flight locks for small explicit allowlists.
        self._slim_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._slim_fill_locks: dict[str, threading.Lock] = {}

    def _get_api(self) -> Any:
        return self._clients.get_api()

    def _get_verify_db(self) -> Any:
        return self._clients.get_verify_db()

    def _get_search_db(self) -> Any:
        return self._clients.get_search_db()

    def close(self) -> None:
        with self._lock:
            self._slim_cache.clear()
            self._slim_fill_locks.clear()
        self._clients.close()

    def scope(self, context: TypeaheadContext) -> TypeaheadScope:
        literals = context.literal_inputs
        row_inputs = context.row_inputs

        family = str(literals.get("ontology_family") or "").strip().lower()
        lookup_method = str(literals.get("lookup_method") or "").strip()
        term_type = str(literals.get("ontology_term_type") or "").strip() or None
        raw_allowlist = literals.get("allowed_term_curies")
        allowed_curies = sorted(
            {str(c).strip() for c in raw_allowlist if isinstance(c, str) and c.strip()}
        ) if isinstance(raw_allowlist, (list, tuple, set)) else []

        namespace: str | None = None
        scope_label: str | None = None

        if family == "go" or lookup_method == "search_go_terms" or term_type == "GOTerm":
            term_type = "GOTerm"
            namespace = _normalize_go_aspect(literals.get("go_aspect")) or _normalize_go_aspect(row_inputs.get("go_aspect"))
            scope_label = (
                f"Gene Ontology ({_GO_ASPECT_LABELS[namespace]})"
                if namespace is not None
                else _DEFAULT_TERM_TYPE_LABELS["GOTerm"]
            )
        elif family == "anatomy" or lookup_method == "search_anatomy_terms":
            provider = _normalize_provider(row_inputs.get("data_provider"))
            mapped = _ANATOMY_BY_PROVIDER.get(provider or "")
            if mapped is None:
                reason = (
                    f"Anatomy lookup is not supported for data provider '{provider}'."
                    if provider
                    else "Select a supported Data Provider on this row before searching anatomy terms."
                )
                return TypeaheadScope(
                    supported=False,
                    scope_digest=_scope_digest({"supported": False, "family": "anatomy", "provider": provider}),
                    unsupported_reason=reason,
                )
            term_type, scope_label = mapped
        elif family == "life_stage" or lookup_method == "search_life_stage_terms":
            provider = _normalize_provider(row_inputs.get("data_provider"))
            mapped = _LIFE_STAGE_BY_PROVIDER.get(provider or "")
            if mapped is None:
                reason = (
                    f"Life-stage lookup is not supported for data provider '{provider}'."
                    if provider
                    else "Select a supported Data Provider on this row before searching life-stage terms."
                )
                return TypeaheadScope(
                    supported=False,
                    scope_digest=_scope_digest({"supported": False, "family": "life_stage", "provider": provider}),
                    unsupported_reason=reason,
                )
            term_type, scope_label = mapped
        elif family == "phenotype" and not term_type:
            provider = _normalize_provider(row_inputs.get("data_provider"))
            taxon_id = str(row_inputs.get("taxon_id") or "").strip() or None
            if provider == "ZFIN" or taxon_id == "NCBITaxon:7955":
                return TypeaheadScope(
                    supported=False,
                    scope_digest=_scope_digest({"supported": False, "family": "phenotype", "provider": "ZFIN"}),
                    scope_label="ZFIN Phenotype (Entity-Quality)",
                    unsupported_reason=_ZFIN_UNSUPPORTED_PHENOTYPE_REASON,
                )
            mappings = literals.get("provider_taxon_ontology_mappings")
            if isinstance(mappings, list) and provider and taxon_id:
                for entry in mappings:
                    if not isinstance(entry, Mapping):
                        continue
                    entry_provider = _normalize_provider(entry.get("data_provider"))
                    entry_taxon = str(entry.get("taxon_id") or "").strip() or None
                    if (
                        entry_provider is not None
                        and entry_taxon is not None
                        and entry_provider == provider
                        and entry_taxon == taxon_id
                    ):
                        candidate_type = str(entry.get("ontology_term_type") or "").strip()
                        if candidate_type:
                            term_type = candidate_type
                            break
            if not term_type:
                return TypeaheadScope(
                    supported=False,
                    scope_digest=_scope_digest(
                        {"supported": False, "family": "phenotype", "provider": provider, "taxon_id": taxon_id}
                    ),
                    unsupported_reason=(
                        "Live phenotype ontology lookup requires a matching supported Data Provider and Taxon pair "
                        "(for example MGI + NCBITaxon:10090 or WB + NCBITaxon:6239)."
                    ),
                )

        if not term_type:
            return TypeaheadScope(
                supported=False,
                scope_digest=_scope_digest({"supported": False, "binding_id": context.binding_id}),
                unsupported_reason="Live ontology lookup is not configured for this field.",
            )

        subset = _MANDATORY_SUBSET_BY_TERM_TYPE.get(term_type)
        endpoint = term_type.lower()
        if scope_label is None:
            if allowed_curies and term_type == "UBERONTerm":
                scope_label = f"Uberon anatomy slim ({len(allowed_curies)} allowed terms)"
            else:
                scope_label = _DEFAULT_TERM_TYPE_LABELS.get(term_type, term_type)

        scope_data: dict[str, Any] = {
            "ontology_term_type": term_type,
            "endpoint": endpoint,
            "namespace": namespace,
            "subset": subset,
            "allowed_term_curies": allowed_curies,
        }
        return TypeaheadScope(
            supported=True,
            scope_digest=_scope_digest(scope_data),
            scope_data=scope_data,
            scope_label=scope_label,
        )

    def _translate_exception(self, exc: Exception) -> Exception:
        return _translate_typeahead_exception(exc, label="Alliance ontology lookup")

    def _fetch_allowed_slim_terms(self, scope: TypeaheadScope) -> list[dict[str, Any]]:
        allowed_curies = list(scope.scope_data.get("allowed_term_curies") or ())
        term_type = scope.scope_data.get("ontology_term_type")
        namespace = scope.scope_data.get("namespace")
        subset = scope.scope_data.get("subset")

        try:
            db = self._get_search_db()
            resolved_terms: list[dict[str, Any]] = []
            get_with_synonyms = getattr(db, "get_ontology_term", None)
            for curie in allowed_curies:
                record = db.get_ontology_term_exact(
                    curie,
                    ontology_type=term_type,
                    namespace=namespace,
                    subset=subset,
                    include_obsolete=False,
                    include_internal=False,
                )
                if record is None:
                    continue
                canonical_curie = str(record.curie).strip()
                raw_synonyms: list[Any] = []
                if callable(get_with_synonyms):
                    term_with_synonyms = get_with_synonyms(canonical_curie)
                    if term_with_synonyms is not None:
                        raw_synonyms = list(getattr(term_with_synonyms, "synonyms", None) or [])
                synonyms = [str(s).strip() for s in raw_synonyms if isinstance(s, str) and s.strip()]
                resolved_terms.append(
                    {
                        "curie": canonical_curie,
                        "name": str(record.name or "").strip(),
                        "namespace": getattr(record, "namespace", None),
                        "subsets": list(getattr(record, "subsets", None) or []),
                        "synonyms": synonyms,
                    }
                )
            return resolved_terms
        except Exception as exc:
            raise self._translate_exception(exc) from None

    def _load_allowed_slim_terms(self, scope: TypeaheadScope) -> list[dict[str, Any]]:
        """Resolve an explicit allowlist (e.g. 26-term UBERON slim) directly via exact DB lookups.

        Avoids OpenSearch overfetch truncation on broad queries like ``"system"`` or ``"organ"``,
        coalesces concurrent cold cache fills per scope, and respects
        ``WORKSPACE_CV_CACHE_TTL_SECONDS=0`` to disable caching.
        """
        ttl_seconds = _env_int("WORKSPACE_CV_CACHE_TTL_SECONDS", 300, minimum=0)
        if ttl_seconds == 0:
            return self._fetch_allowed_slim_terms(scope)

        now = time.monotonic()
        with self._lock:
            cached = self._slim_cache.get(scope.scope_digest)
            if cached is not None and cached[0] > now:
                return cached[1]
            fill_lock = self._slim_fill_locks.get(scope.scope_digest)
            if fill_lock is None:
                fill_lock = threading.Lock()
                self._slim_fill_locks[scope.scope_digest] = fill_lock

        with fill_lock:
            now = time.monotonic()
            with self._lock:
                cached = self._slim_cache.get(scope.scope_digest)
                if cached is not None and cached[0] > now:
                    return cached[1]

            resolved_terms = self._fetch_allowed_slim_terms(scope)
            with self._lock:
                self._slim_cache[scope.scope_digest] = (time.monotonic() + ttl_seconds, resolved_terms)
            return resolved_terms

    def _search_allowed_slim(self, scope: TypeaheadScope, query: str, limit: int) -> list[TypeaheadHit]:
        max_synonyms = _env_int("WORKSPACE_TYPEAHEAD_MAX_SYNONYMS", 5, minimum=0)
        slim_terms = self._load_allowed_slim_terms(scope)
        query_cf = query.strip().casefold()
        ranked: list[tuple[tuple[int, str, str], dict[str, Any]]] = []
        for entry in slim_terms:
            curie = entry["curie"]
            name = entry["name"]
            synonyms = entry["synonyms"]
            if not query_cf:
                rank = (0, name.casefold(), curie.casefold())
            else:
                rank = _slim_match_rank(query_cf, curie=curie, name=name, synonyms=synonyms)
                if rank is None:
                    continue
            ranked.append((rank, entry))
        ranked.sort(key=lambda item: item[0])

        results: list[TypeaheadHit] = []
        for _, entry in ranked[:limit]:
            curie = entry["curie"]
            name = entry["name"]
            synonyms = entry["synonyms"]
            matched_syn = _find_matched_synonym(query, name, curie, synonyms)
            results.append(
                TypeaheadHit(
                    locator=curie,
                    label=name or curie,
                    identifier=curie,
                    synonyms=tuple(synonyms[:max_synonyms]) if max_synonyms > 0 else (),
                    matched_synonym=matched_syn,
                    details={
                        "curie": curie,
                        "namespace": entry["namespace"],
                        "subsets": list(entry["subsets"]),
                        "abbreviation": None,
                    },
                )
            )
        return results

    def search(self, scope: TypeaheadScope, query: str, limit: int) -> list[TypeaheadHit]:
        if not scope.supported:
            return []
        allowed_curies = tuple(scope.scope_data.get("allowed_term_curies") or ())
        if allowed_curies:
            return self._search_allowed_slim(scope, query, limit)

        endpoint = str(scope.scope_data["endpoint"])
        namespace = scope.scope_data.get("namespace")
        subset = scope.scope_data.get("subset")
        max_synonyms = _env_int("WORKSPACE_TYPEAHEAD_MAX_SYNONYMS", 5, minimum=0)

        try:
            api = self._get_api()
            raw_hits = api.autocomplete_ontology(
                endpoint,
                query,
                namespace=namespace,
                subset=subset,
                include_obsolete=False,
                include_internal=False,
                limit=limit,
            )
        except Exception as exc:
            raise self._translate_exception(exc) from None

        results: list[TypeaheadHit] = []
        for item in raw_hits:
            curie = str(item.locator).strip()
            if not curie:
                continue
            synonyms = [str(s).strip() for s in (item.synonyms or []) if isinstance(s, str) and s.strip()]
            matched_syn = _find_matched_synonym(query, item.label, curie, synonyms)
            results.append(
                TypeaheadHit(
                    locator=curie,
                    label=item.label,
                    identifier=item.identifier or curie,
                    synonyms=tuple(synonyms[:max_synonyms]) if max_synonyms > 0 else (),
                    matched_synonym=matched_syn,
                    details={
                        "curie": curie,
                        "namespace": item.namespace,
                        "subsets": list(item.subsets or []),
                        "abbreviation": (item.details or {}).get("abbreviation"),
                    },
                )
            )
            if len(results) >= limit:
                break
        return results

    def resolve(
        self,
        scope: TypeaheadScope,
        locator: str,
        *,
        secondary_locator: str | None = None,
    ) -> Mapping[str, Any] | None:
        if not scope.supported:
            return None
        curie = locator.strip()
        if not curie:
            return None
        allowed_curies = set(scope.scope_data.get("allowed_term_curies") or ())
        if allowed_curies and curie not in allowed_curies:
            return None

        try:
            db = self._get_verify_db()
            record = db.get_ontology_term_exact(
                curie,
                ontology_type=scope.scope_data.get("ontology_term_type"),
                namespace=scope.scope_data.get("namespace"),
                subset=scope.scope_data.get("subset"),
                include_obsolete=False,
                include_internal=False,
            )
        except Exception as exc:
            raise self._translate_exception(exc) from None

        if record is None:
            return None
        if allowed_curies and record.curie not in allowed_curies:
            return None

        return {
            "curie": record.curie,
            "name": record.name,
            "label": record.name,
            "namespace": record.namespace,
            "subsets": list(record.subsets or []),
        }

    def check_current(
        self, scope: TypeaheadScope, current_identity: Mapping[str, Any]
    ) -> TypeaheadCurrentCheck | None:
        if not scope.supported:
            return None
        curie = str(current_identity.get("curie") or "").strip()
        if not curie:
            return None

        try:
            db = self._get_search_db()
            record = db.get_ontology_term_exact(
                curie,
                ontology_type=scope.scope_data.get("ontology_term_type"),
                include_obsolete=True,
                include_internal=True,
            )
        except Exception as exc:
            raise self._translate_exception(exc) from None

        if record is None:
            return TypeaheadCurrentCheck(
                status="unverified",
                warning=f"Current term {curie} was not found in the active ontology scope.",
            )
        if getattr(record, "obsolete", False):
            return TypeaheadCurrentCheck(
                status="obsolete",
                warning=f"Current term {record.curie} ({record.name}) is obsolete. Select a replacement.",
            )
        if getattr(record, "internal", False):
            return TypeaheadCurrentCheck(
                status="unverified",
                warning=f"Current term {record.curie} ({record.name}) is an internal term and cannot be submitted.",
            )
        allowed_curies = set(scope.scope_data.get("allowed_term_curies") or ())
        if allowed_curies and record.curie not in allowed_curies:
            return TypeaheadCurrentCheck(
                status="unverified",
                warning=f"Current term {record.curie} is outside the allowed slim terms for this field.",
            )
        required_subset = scope.scope_data.get("subset")
        if required_subset and required_subset not in (record.subsets or []):
            return TypeaheadCurrentCheck(
                status="unverified",
                warning=f"Current term {record.curie} is outside the required subset ({required_subset}).",
            )
        required_namespace = scope.scope_data.get("namespace")
        if required_namespace and (record.namespace or "").strip().lower() != str(required_namespace).strip().lower():
            return TypeaheadCurrentCheck(
                status="unverified",
                warning=f"Current term {record.curie} is outside the required namespace ({required_namespace}).",
            )
        return TypeaheadCurrentCheck(status="valid", warning=None)


def _normalize_taxon_curie(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    return cleaned if _NCBI_TAXON_RE.match(cleaned) else None


def _taxon_display_label(taxon_curie: str | None) -> str | None:
    if not taxon_curie:
        return None
    return _TAXON_DISPLAY_LABELS.get(taxon_curie, taxon_curie)


def _derive_row_taxa(context: TypeaheadContext) -> tuple[tuple[str, ...], str | None]:
    """Derive field/row species taxa and human-readable label from structured inputs."""
    row_inputs = context.row_inputs
    literals = context.literal_inputs

    for source in (row_inputs, literals):
        for key in ("taxon_hint", "taxon_id", "taxon", "proposed_taxon", "subject_taxon"):
            taxon = _normalize_taxon_curie(source.get(key))
            if taxon is not None:
                return (taxon,), _taxon_display_label(taxon)

    for source in (row_inputs, literals):
        for key in ("data_provider", "data_provider_hint", "provider_context"):
            provider = _normalize_provider(source.get(key))
            if provider and provider in _PROVIDER_TO_TAXA:
                return _PROVIDER_TO_TAXA[provider]

    return (), None


class AllianceEntityTypeaheadProvider:
    """Alliance Gene / Allele / AGM live typeahead + exact B-tree DB verification."""

    def __init__(
        self,
        entity_type: Literal["gene", "allele", "agm"],
        *,
        client_factory: Callable[[], Any] | None = None,
        verify_db_factory: Callable[[], Any] | None = None,
        search_db_factory: Callable[[], Any] | None = None,
        clients: _AllianceTypeaheadClients | None = None,
    ) -> None:
        self._entity_type = entity_type
        if any(f is not None for f in (client_factory, verify_db_factory, search_db_factory)):
            self._clients = _AllianceTypeaheadClients(
                client_factory=client_factory,
                verify_db_factory=verify_db_factory,
                search_db_factory=search_db_factory,
            )
        else:
            self._clients = clients or _AllianceTypeaheadClients()

    def close(self) -> None:
        self._clients.close()

    def scope(self, context: TypeaheadContext) -> TypeaheadScope:
        plural = _ENTITY_PLURAL_LABELS[self._entity_type]
        raw_choice = (context.scope_choice or "").strip().lower() or "default"
        if raw_choice not in ("default", "all", "narrow"):
            return TypeaheadScope(
                supported=False,
                scope_digest=_scope_digest(
                    {"supported": False, "entity_type": self._entity_type, "scope_choice": raw_choice}
                ),
                unsupported_reason=f"Unsupported scope choice '{raw_choice}' for {plural} lookup.",
            )

        row_taxa, row_species_label = _derive_row_taxa(context)
        is_cross_species = context.binding_id in _CROSS_SPECIES_BINDING_IDS

        if row_taxa:
            if is_cross_species:
                if raw_choice == "narrow":
                    active_taxa = row_taxa
                    scope_label = f"{row_species_label} {plural}"
                    toggle_active = False
                    toggle_choice = "default"
                else:
                    active_taxa = ()
                    scope_label = f"All species {plural}"
                    toggle_active = True
                    toggle_choice = "narrow"
            else:
                if raw_choice == "all":
                    active_taxa = ()
                    scope_label = f"All species {plural}"
                    toggle_active = True
                    toggle_choice = "default"
                else:
                    active_taxa = row_taxa
                    scope_label = f"{row_species_label} {plural}"
                    toggle_active = False
                    toggle_choice = "all"
            toggle_label: str | None = "All species"
        else:
            active_taxa = ()
            scope_label = f"All species {plural}"
            toggle_label = None
            toggle_active = False
            toggle_choice = None

        scope_data: dict[str, Any] = {
            "entity_type": self._entity_type,
            "taxa": list(active_taxa),
        }
        return TypeaheadScope(
            supported=True,
            scope_digest=_scope_digest(scope_data),
            scope_data=scope_data,
            scope_label=scope_label,
            scope_toggle_label=toggle_label,
            scope_toggle_active=toggle_active,
            scope_toggle_choice=toggle_choice,
        )

    def search(self, scope: TypeaheadScope, query: str, limit: int) -> list[TypeaheadHit]:
        if not scope.supported:
            return []
        taxa = tuple(scope.scope_data.get("taxa") or ())
        max_synonyms = _env_int("WORKSPACE_TYPEAHEAD_MAX_SYNONYMS", 5, minimum=0)

        try:
            api = self._clients.get_api()
            raw_hits = api.autocomplete_entities(
                self._entity_type,
                query,
                limit=limit,
                taxa=taxa or None,
                include_obsolete=False,
                include_internal=False,
                expand_compact_allele=True,
            )
        except Exception as exc:
            raise _translate_typeahead_exception(exc, label=f"Alliance {self._entity_type} lookup") from None

        results: list[TypeaheadHit] = []
        for item in raw_hits:
            locator = str(item.locator or "").strip()
            if not locator:
                continue
            synonyms = [str(s).strip() for s in (item.synonyms or []) if isinstance(s, str) and s.strip()]
            matched_syn = _find_matched_synonym(query, item.label, locator, synonyms)
            taxon_curie = str(item.taxon_curie).strip() if getattr(item, "taxon_curie", None) else None
            secondary = str(item.secondary_locator).strip() if getattr(item, "secondary_locator", None) else None
            subtitle = _taxon_display_label(taxon_curie)
            results.append(
                TypeaheadHit(
                    locator=locator,
                    secondary_locator=secondary,
                    label=item.label or locator,
                    identifier=item.identifier or locator,
                    synonyms=tuple(synonyms[:max_synonyms]) if max_synonyms > 0 else (),
                    matched_synonym=matched_syn,
                    details={
                        "entity_type": self._entity_type,
                        "taxon_curie": taxon_curie,
                        "secondary_locator": secondary,
                        "subtitle": subtitle,
                    },
                )
            )
            if len(results) >= limit:
                break
        return results

    def resolve(
        self,
        scope: TypeaheadScope,
        locator: str,
        *,
        secondary_locator: str | None = None,
    ) -> Mapping[str, Any] | None:
        if not scope.supported:
            return None
        cleaned = locator.strip()
        if not cleaned:
            return None
        taxa = tuple(scope.scope_data.get("taxa") or ())

        try:
            db = self._clients.get_verify_db()
            record = db.get_entity_exact(
                cleaned,
                entity_type=self._entity_type,
                secondary_identifier=secondary_locator,
                taxa=taxa or None,
                include_obsolete=False,
                include_internal=False,
            )
        except Exception as exc:
            raise _translate_typeahead_exception(exc, label=f"Alliance {self._entity_type} verification") from None

        if record is None:
            return None

        canonical_id = str(record.primary_external_id or record.curie or "").strip()
        if not canonical_id:
            return None
        canonical_symbol = str(record.symbol or record.format_text or "").strip() or None
        return {
            "primary_external_id": canonical_id,
            "curie": canonical_id,
            "agm_id": canonical_id,
            "symbol": canonical_symbol,
            "gene_symbol": canonical_symbol,
            "label": canonical_symbol,
            "taxon": record.taxon_curie,
            "data_provider": record.data_provider,
            "alliance_curie": record.curie,
        }

    def check_current(
        self, scope: TypeaheadScope, current_identity: Mapping[str, Any]
    ) -> TypeaheadCurrentCheck | None:
        if not scope.supported:
            return None
        ident = ""
        for key in ("subject_identifier", "primary_external_id", "allele_identifier", "curie", "agm_id"):
            raw = current_identity.get(key)
            if isinstance(raw, str) and raw.strip():
                ident = raw.strip()
                break
        if not ident:
            return None

        singular = _ENTITY_SINGULAR_LABELS[self._entity_type]
        try:
            db = self._clients.get_search_db()
            record = db.get_entity_exact(
                ident,
                entity_type=self._entity_type,
                include_obsolete=True,
                include_internal=True,
            )
        except Exception as exc:
            raise _translate_typeahead_exception(exc, label=f"Alliance {self._entity_type} verification") from None

        if record is None:
            return TypeaheadCurrentCheck(
                status="unverified",
                warning=f"Current {singular} {ident} was not found in Alliance records.",
            )
        display_name = record.symbol or record.primary_external_id or record.curie
        if getattr(record, "obsolete", False):
            return TypeaheadCurrentCheck(
                status="obsolete",
                warning=f"Current {singular} {ident} ({display_name}) is obsolete. Select a replacement.",
            )
        if getattr(record, "internal", False):
            return TypeaheadCurrentCheck(
                status="unverified",
                warning=f"Current {singular} {ident} ({display_name}) is internal and cannot be submitted.",
            )
        return TypeaheadCurrentCheck(status="valid", warning=None)


def _extract_reference_xrefs(cross_references: Any) -> tuple[str | None, str | None, list[str]]:
    pmid: str | None = None
    doi: str | None = None
    cleaned_list: list[str] = []
    if not isinstance(cross_references, (list, tuple)):
        return None, None, cleaned_list
    for raw in cross_references:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        cleaned_list.append(cleaned)
        upper = cleaned.upper()
        if pmid is None and upper.startswith("PMID:"):
            pmid = cleaned
        elif doi is None and upper.startswith("DOI:"):
            doi = cleaned
    return pmid, doi, cleaned_list


class AllianceReferenceTypeaheadProvider:
    """Alliance literature reference discovery + two-step exact curation-db reference.id resolution."""

    def __init__(
        self,
        *,
        client_factory: Callable[[], Any] | None = None,
        verify_db_factory: Callable[[], Any] | None = None,
        search_db_factory: Callable[[], Any] | None = None,
        clients: _AllianceTypeaheadClients | None = None,
    ) -> None:
        if any(f is not None for f in (client_factory, verify_db_factory, search_db_factory)):
            self._clients = _AllianceTypeaheadClients(
                client_factory=client_factory,
                verify_db_factory=verify_db_factory,
                search_db_factory=search_db_factory,
            )
        else:
            self._clients = clients or _AllianceTypeaheadClients()

    def close(self) -> None:
        self._clients.close()

    def scope(self, context: TypeaheadContext) -> TypeaheadScope:
        raw_choice = (context.scope_choice or "").strip().lower() or "default"
        if raw_choice != "default":
            return TypeaheadScope(
                supported=False,
                scope_digest=_scope_digest({"supported": False, "entity_type": "reference", "scope_choice": raw_choice}),
                unsupported_reason=f"Unsupported scope choice '{raw_choice}' for reference lookup.",
            )
        scope_data = {"entity_type": "reference"}
        return TypeaheadScope(
            supported=True,
            scope_digest=_scope_digest(scope_data),
            scope_data=scope_data,
            scope_label="Alliance Literature References (AGRKB / PMID / DOI)",
        )

    def search(self, scope: TypeaheadScope, query: str, limit: int) -> list[TypeaheadHit]:
        if not scope.supported:
            return []
        try:
            api = self._clients.get_api()
            raw_hits = api.autocomplete_references(query, limit=limit)
        except Exception as exc:
            raise _translate_typeahead_exception(exc, label="Alliance reference lookup") from None

        results: list[TypeaheadHit] = []
        for item in raw_hits:
            curie = str(item.locator or "").strip()
            if not curie:
                continue
            details = item.details if isinstance(item.details, Mapping) else {}
            title = str(details.get("title") or "").strip() or None
            short_citation = str(details.get("short_citation") or details.get("citation") or "").strip() or None
            pmid, doi, xrefs = _extract_reference_xrefs(details.get("cross_references"))
            if pmid is None and getattr(item, "secondary_locator", None):
                sec = str(item.secondary_locator).strip()
                if sec.upper().startswith("PMID:"):
                    pmid = sec
            label = title or short_citation or str(item.label or "").strip() or curie
            identifier = pmid or curie
            subtitle_parts = [part for part in (short_citation, curie if identifier != curie else None) if part]
            subtitle = " · ".join(subtitle_parts) if subtitle_parts else None
            results.append(
                TypeaheadHit(
                    locator=curie,
                    secondary_locator=pmid,
                    label=label,
                    identifier=identifier,
                    details={
                        "curie": curie,
                        "pmid": pmid,
                        "doi": doi,
                        "title": title,
                        "short_citation": short_citation,
                        "cross_references": xrefs,
                        "subtitle": subtitle,
                    },
                )
            )
            if len(results) >= limit:
                break
        return results

    def resolve(
        self,
        scope: TypeaheadScope,
        locator: str,
        *,
        secondary_locator: str | None = None,
    ) -> Mapping[str, Any] | None:
        if not scope.supported:
            return None
        curie = locator.strip()
        if not curie:
            return None

        # Step 1: exact B-tree SQL lookup in curation-db for authoritative integer reference.id.
        try:
            db = self._clients.get_verify_db()
            db_ref = db.get_reference_exact(
                curie,
                include_obsolete=False,
                include_internal=False,
            )
        except Exception as exc:
            raise _translate_typeahead_exception(exc, label="Alliance reference verification") from None

        if db_ref is None or db_ref.reference_id is None or not db_ref.curie:
            return None
        canonical_curie = str(db_ref.curie).strip()

        # Step 2: exact curie.keyword literature lookup for canonical title + active PMID/DOI xrefs.
        verify_limit = _env_int("WORKSPACE_TYPEAHEAD_VERIFY_MAX_RESULTS", 2, minimum=2)
        try:
            api = self._clients.get_api()
            raw_hits = api.autocomplete_references(canonical_curie, limit=verify_limit)
        except Exception as exc:
            raise _translate_typeahead_exception(exc, label="Alliance reference metadata verification") from None

        exact_hits = [
            hit for hit in raw_hits
            if str(getattr(hit, "locator", "") or "").strip().casefold() == canonical_curie.casefold()
        ]
        if len(exact_hits) != 1:
            return None

        matched = exact_hits[0]
        details = matched.details if isinstance(matched.details, Mapping) else {}
        pmid, doi, xrefs = _extract_reference_xrefs(details.get("cross_references"))
        if pmid is None and getattr(matched, "secondary_locator", None):
            sec = str(matched.secondary_locator).strip()
            if sec.upper().startswith("PMID:"):
                pmid = sec
                if sec.casefold() not in {x.casefold() for x in xrefs}:
                    xrefs.append(sec)

        if secondary_locator:
            expected_sec = secondary_locator.strip().casefold()
            active_xrefs_cf = {x.casefold() for x in xrefs}
            if expected_sec and expected_sec not in active_xrefs_cf:
                return None

        title = str(details.get("title") or "").strip() or None
        short_citation = (
            str(details.get("short_citation") or details.get("citation") or "").strip()
            or str(db_ref.short_citation or "").strip()
            or None
        )
        return {
            "reference_id": int(db_ref.reference_id),
            "curie": canonical_curie,
            "title": title,
            "short_citation": short_citation,
            "pmid": pmid,
            "doi": doi,
        }

    def check_current(
        self, scope: TypeaheadScope, current_identity: Mapping[str, Any]
    ) -> TypeaheadCurrentCheck | None:
        if not scope.supported:
            return None
        curie = str(current_identity.get("curie") or "").strip()
        if not curie:
            return None

        try:
            db = self._clients.get_search_db()
            record = db.get_reference_exact(
                curie,
                include_obsolete=True,
                include_internal=False,
            )
        except Exception as exc:
            raise _translate_typeahead_exception(exc, label="Alliance reference verification") from None

        if record is None:
            return TypeaheadCurrentCheck(
                status="unverified",
                warning=f"Current reference {curie} was not found in Alliance records.",
            )
        if getattr(record, "obsolete", False):
            label = record.short_citation or curie
            return TypeaheadCurrentCheck(
                status="obsolete",
                warning=f"Current reference {curie} ({label}) is obsolete. Select a replacement.",
            )
        return TypeaheadCurrentCheck(status="valid", warning=None)


_SHARED_TYPEAHEAD_CLIENTS = _AllianceTypeaheadClients()
ALLIANCE_ONTOLOGY_TYPEAHEAD_PROVIDER = AllianceOntologyTypeaheadProvider(clients=_SHARED_TYPEAHEAD_CLIENTS)
ALLIANCE_GENE_TYPEAHEAD_PROVIDER = AllianceEntityTypeaheadProvider("gene", clients=_SHARED_TYPEAHEAD_CLIENTS)
ALLIANCE_ALLELE_TYPEAHEAD_PROVIDER = AllianceEntityTypeaheadProvider("allele", clients=_SHARED_TYPEAHEAD_CLIENTS)
ALLIANCE_AGM_TYPEAHEAD_PROVIDER = AllianceEntityTypeaheadProvider("agm", clients=_SHARED_TYPEAHEAD_CLIENTS)
ALLIANCE_REFERENCE_TYPEAHEAD_PROVIDER = AllianceReferenceTypeaheadProvider(clients=_SHARED_TYPEAHEAD_CLIENTS)
