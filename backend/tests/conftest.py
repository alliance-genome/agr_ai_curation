"""
Pytest configuration and fixtures for backend tests.
"""
import importlib.util
import os
import inspect
import socket
import sys
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Iterable

import asyncio
import pytest

logger = logging.getLogger(__name__)

# Add the project-level scripts directory to Python path
# This allows tests to import from scripts like: from scripts.validate_current_agents import ...
# The scripts directory is mounted at /app/scripts in the Docker container
scripts_path = Path("/app/scripts")
if scripts_path.exists() and str(scripts_path) not in sys.path:
    sys.path.insert(0, str(scripts_path.parent))  # Add /app to path


def _ensure_rapidfuzz_test_stub() -> None:
    """Provide a minimal rapidfuzz stub when the dependency is unavailable."""
    if "rapidfuzz" in sys.modules or importlib.util.find_spec("rapidfuzz") is not None:
        return

    sys.modules["rapidfuzz"] = SimpleNamespace(
        fuzz=SimpleNamespace(
            partial_ratio_alignment=lambda *_args, **_kwargs: SimpleNamespace(
                dest_start=0,
                dest_end=0,
                score=0.0,
            )
        )
    )


_ensure_rapidfuzz_test_stub()


def _running_in_docker() -> bool:
    """Best-effort detection for containerized test execution."""
    return Path("/.dockerenv").exists()


def _default_database_url() -> str:
    """Build default test database URL without hardcoding full credential URI literals."""
    db_user = os.environ.get("TEST_DB_USER", "postgres")
    db_password = os.environ.get("TEST_DB_PASSWORD", "postgres")
    db_name = os.environ.get("TEST_DB_NAME", "ai_curation")
    if _running_in_docker():
        db_host = os.environ.get("TEST_DB_HOST", "postgres-test")
        db_port = os.environ.get("TEST_DB_PORT", "5432")
    else:
        db_host = os.environ.get("TEST_DB_HOST", "127.0.0.1")
        db_port = os.environ.get("TEST_DB_PORT", "15434")
    return f"postgresql://{db_user}:{db_password}@{db_host}:{db_port}/{db_name}"


# Keep backend tests deterministic across host `.venv` runs and Docker CI runs.
# Host runs should target docker-compose published ports; container runs should
# target in-network service names.
if "DATABASE_URL" not in os.environ:
    os.environ["DATABASE_URL"] = _default_database_url()

if "WEAVIATE_HOST" not in os.environ:
    os.environ["WEAVIATE_HOST"] = "weaviate-test" if _running_in_docker() else "127.0.0.1"

os.environ.setdefault("WEAVIATE_PORT", "8080")
os.environ.setdefault("WEAVIATE_SCHEME", "http")

# Model / LLM config is now sourced from .env with fail-fast (no code fallback).
# Seed test defaults so suites that hit a default-model/reasoning code path have
# values; tests that exercise the missing-var fail-fast monkeypatch.delenv these.
os.environ.setdefault("DEFAULT_AGENT_MODEL", "gpt-6.1-sol")
os.environ.setdefault("DEFAULT_AGENT_REASONING", "medium")
os.environ.setdefault("EMBEDDING_MODEL", "text-embedding-3-small")
os.environ.setdefault("HIERARCHY_LLM_MODEL", "gpt-6.1-sol")
os.environ.setdefault("HIERARCHY_LLM_REASONING", "low")
# Force quick-check mode to off in tests (even when running inside a dev container
# that inherits VALIDATION_REVIEW_QUICK_CHECK_MODE=strict_skip from docker-compose.yml);
# tests covering strict_skip or the unset default override explicitly via monkeypatch.
os.environ["VALIDATION_REVIEW_QUICK_CHECK_MODE"] = "off"
os.environ["VALIDATION_REVIEW_QUICK_CHECK_PROVIDER"] = "openai"


@pytest.fixture(autouse=True)
def _ensure_required_model_env(monkeypatch):
    """Guarantee required model/LLM env vars exist for every test.

    Model/LLM config is now fail-fast (no code fallback). Without this, a single
    test that clears or pops one of these env vars would cascade into unrelated
    failures across the suite. Re-asserting them per test isolates that pollution.
    Tests that intentionally exercise the missing-var fail-fast clear the var in
    their own body, which still takes effect during the test.
    """
    for key, value in (
        ("DEFAULT_AGENT_MODEL", "gpt-6.1-sol"),
        ("DEFAULT_AGENT_REASONING", "medium"),
        ("EMBEDDING_MODEL", "text-embedding-3-small"),
        ("HIERARCHY_LLM_MODEL", "gpt-6.1-sol"),
        ("HIERARCHY_LLM_REASONING", "low"),
    ):
        if key not in os.environ:
            monkeypatch.setenv(key, value)
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_MODE", "off")
    monkeypatch.setenv("VALIDATION_REVIEW_QUICK_CHECK_PROVIDER", "openai")
    yield


@pytest.fixture(autouse=True)
def _stop_text_cleanup_worker():
    """Leave no text clean-up thread running after a test that imported text."""
    yield
    # Only a test that loaded the clean-up module can have started its worker;
    # importing it here would import the whole pipeline package.
    text_cleanup = sys.modules.get("src.lib.pipeline.text_cleanup")
    if text_cleanup is not None:
        text_cleanup.shutdown_text_cleanup()


@pytest.fixture(autouse=True)
def _reset_agent_loader_cache():
    """Reset the global agent-definition cache around each test.

    Several tests `load_agent_definitions(force_reload=True)` against fixture
    package paths, which leaves the process-global agent cache pointing at fixture
    agents. Without isolation that leaks into unrelated tests (they then resolve
    fixture/empty registries instead of the real packages), producing order-
    dependent failures. Resetting to the uninitialized state means each test
    re-loads the real packages on first access.
    """
    from src.lib.config import agent_loader

    agent_loader.reset_cache()
    yield
    agent_loader.reset_cache()


def _reset_sentry_sdk_state() -> None:
    """Restore Sentry SDK scopes to an inactive client if sentry_sdk was imported."""
    sentry_sdk = sys.modules.get("sentry_sdk")
    if sentry_sdk is not None:
        closed_clients: set[int] = set()
        for getter_name in ("get_current_scope", "get_isolation_scope", "get_global_scope"):
            getter = getattr(sentry_sdk, getter_name, None)
            if not callable(getter):
                continue
            scope = getter()
            if scope is None:
                continue
            client = getattr(scope, "client", None)
            if client is not None and id(client) not in closed_clients:
                closed_clients.add(id(client))
                is_active = getattr(client, "is_active", None)
                close_client = getattr(client, "close", None)
                if callable(is_active) and is_active() and callable(close_client):
                    close_client(timeout=0)
            set_client = getattr(scope, "set_client", None)
            if callable(set_client):
                set_client(None)
            clear_scope = getattr(scope, "clear", None)
            if callable(clear_scope):
                clear_scope()
            for attr in ("_event_processors", "_error_processors"):
                processors = getattr(scope, attr, None)
                if isinstance(processors, list):
                    processors.clear()

    sentry_mod = sys.modules.get("src.lib.observability.sentry")
    if sentry_mod is not None:
        reset_fn = getattr(sentry_mod, "_reset_sentry_for_tests", None)
        if callable(reset_fn):
            reset_fn()


@pytest.fixture(autouse=True)
def _reset_sentry_state():
    """Prevent process-global Sentry SDK state from leaking between tests.

    Tests that call ``sentry_sdk.init(...)`` (or tear down with a bare
    ``sentry_sdk.init()``) leave an active process-global client with default
    integrations such as ``FastApiIntegration`` attached, which leaks into
    unrelated tests running later in the same xdist worker.
    """
    _reset_sentry_sdk_state()
    yield
    _reset_sentry_sdk_state()


def _is_tcp_reachable(host: str, port: int, timeout: float = 0.4) -> bool:
    """Return True when a TCP endpoint is reachable within a short timeout."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _bootstrap_weaviate_schema() -> None:
    """Best-effort bootstrap for shared test Weaviate collections.

    Many integration/contract tests assume `PDFDocument` and `DocumentChunk`
    collections exist. In local host `.venv` runs that is often not true, which
    causes broad 500 failures unrelated to tested behavior.
    """
    host = os.environ.get("WEAVIATE_HOST", "127.0.0.1")
    port = int(os.environ.get("WEAVIATE_PORT", "8080"))
    scheme = os.environ.get("WEAVIATE_SCHEME", "http")
    url = f"{scheme}://{host}:{port}"
    if not _is_tcp_reachable(host, port):
        return

    try:
        from weaviate.classes.config import Configure, DataType, Property
        from src.lib.weaviate_client.connection import WeaviateConnection

        conn = WeaviateConnection(url=url)
        conn.connect()
    except Exception as exc:
        logger.warning("Skipping Weaviate schema bootstrap; failed to connect to %s: %s", url, exc)
        return

    def _ensure_collection(client, name: str, properties: Iterable[Property]) -> None:
        property_list = list(properties)
        required_property_names = {getattr(prop, "name", None) for prop in property_list}
        required_property_names.discard(None)

        def _extract_collection_names(raw_collections) -> set[str]:
            if isinstance(raw_collections, dict):
                return {str(k) for k in raw_collections.keys()}
            if isinstance(raw_collections, list):
                return {str(item) for item in raw_collections}
            return set()

        try:
            existing = client.collections.list_all(simple=True)
        except TypeError:
            # Some client versions don't support the `simple` kwarg.
            try:
                existing = client.collections.list_all()
            except Exception:
                existing = {}
        except Exception:
            existing = {}

        existing_names = {n.lower() for n in _extract_collection_names(existing)}
        if name.lower() in existing_names:
            try:
                collection = client.collections.get(name)
                config = collection.config.get()
                existing_properties = {
                    getattr(prop, "name", None)
                    for prop in (getattr(config, "properties", None) or [])
                }
                existing_properties.discard(None)
                if required_property_names.issubset(existing_properties):
                    return
                # Avoid destructive mutations of shared local test instances.
                logger.warning(
                    "Collection %s exists but is missing required properties: %s",
                    name,
                    sorted(required_property_names - existing_properties),
                )
                return
            except Exception as exc:
                logger.warning("Unable to inspect existing collection %s: %s", name, exc)
                return
        try:
            client.collections.create(
                name=name,
                vectorizer_config=Configure.Vectorizer.none(),
                multi_tenancy_config=Configure.multi_tenancy(enabled=True),
                properties=property_list,
            )
        except Exception as exc:
            # Allow concurrent/repeated bootstrap runs to proceed idempotently.
            if "already exists" not in str(exc).lower():
                raise

    try:
        with conn.session() as client:
            _ensure_collection(
                client,
                "DocumentChunk",
                [
                    Property(name="documentId", data_type=DataType.TEXT),
                    Property(name="chunkIndex", data_type=DataType.INT),
                    Property(name="content", data_type=DataType.TEXT),
                    Property(name="contentPreview", data_type=DataType.TEXT),
                    Property(name="elementType", data_type=DataType.TEXT),
                    Property(name="pageNumber", data_type=DataType.INT),
                    Property(name="sectionTitle", data_type=DataType.TEXT),
                    Property(name="sectionPath", data_type=DataType.TEXT_ARRAY),
                    Property(name="parentSection", data_type=DataType.TEXT),
                    Property(name="subsection", data_type=DataType.TEXT),
                    Property(name="isTopLevel", data_type=DataType.TEXT),
                    Property(name="contentType", data_type=DataType.TEXT),
                    Property(name="metadata", data_type=DataType.TEXT),
                    Property(name="embeddingTimestamp", data_type=DataType.DATE),
                    Property(name="docItemProvenance", data_type=DataType.TEXT),
                ],
            )
            _ensure_collection(
                client,
                "PDFDocument",
                [
                    Property(name="filename", data_type=DataType.TEXT),
                    Property(name="fileSize", data_type=DataType.INT),
                    Property(name="creationDate", data_type=DataType.DATE),
                    Property(name="lastAccessedDate", data_type=DataType.DATE),
                    Property(name="uploadDate", data_type=DataType.DATE),
                    Property(name="processingStatus", data_type=DataType.TEXT),
                    Property(name="embeddingStatus", data_type=DataType.TEXT),
                    Property(name="chunkCount", data_type=DataType.INT),
                    Property(name="vectorCount", data_type=DataType.INT),
                    Property(name="metadata", data_type=DataType.TEXT),
                ],
            )
    finally:
        try:
            close_result = conn.close()
            if inspect.isawaitable(close_result):
                asyncio.run(close_result)
        except Exception:
            pass


@pytest.fixture(scope="session", autouse=True)
def bootstrap_shared_weaviate_schema():
    """Session bootstrap for tests that touch Weaviate-backed routes."""
    _bootstrap_weaviate_schema()


@pytest.fixture(autouse=True)
def reopen_shared_worker_pools():
    """Ensure FastAPI TestClient lifespan teardowns do not leave shared pools gated closed for later tests."""
    from src.lib.batch.processor import reopen_batch_paper_pool
    from src.lib.domain_packs.validator_dispatch import reopen_extraction_validator_pool

    reopen_batch_paper_pool()
    reopen_extraction_validator_pool()
    try:
        yield
    finally:
        reopen_batch_paper_pool()
        reopen_extraction_validator_pool()
