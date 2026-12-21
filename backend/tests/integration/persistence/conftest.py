"""Isolated conftest for persistence integration tests.

This conftest does NOT inherit the parent integration conftest's autouse
session-scoped mocks. It provides REAL Weaviate connections for testing
actual chunk persistence.

IMPORTANT: Environment variables must be set before store.py is imported,
because store.py validates them at module level.
"""

import os
import inspect
import asyncio
from pathlib import Path
from uuid import uuid4

import pytest
from weaviate.classes.config import Configure, DataType, Property
from weaviate.classes.query import Filter
from weaviate.classes.tenants import Tenant

from src.lib.weaviate_client.connection import WeaviateConnection

# Environment variables required by store.py (must be set BEFORE import)
os.environ.setdefault("EMBEDDING_MODEL", "text-embedding-3-small")
os.environ.setdefault("EMBEDDING_TOKEN_PREFLIGHT_ENABLED", "false")
os.environ.setdefault("EMBEDDING_MODEL_TOKEN_LIMIT", "8191")
os.environ.setdefault("EMBEDDING_TOKEN_SAFETY_MARGIN", "500")
os.environ.setdefault("CONTENT_PREVIEW_CHARS", "1600")
os.environ.setdefault("COST_LEDGER_DEPLOYMENT_ID", "persistence-test")
os.environ.setdefault("COST_LEDGER_BENCHMARK_SOURCE_NAMESPACE", "synthetic-benchmark")
os.environ.setdefault("WEAVIATE_BATCH_REQUESTS_PER_MINUTE", "5000")
os.environ["EMBEDDING_TOKEN_PREFLIGHT_ENABLED"] = "false"
# --confcutdir excludes tests/conftest.py. Keep fixture reviews offline here too.
# Quick-check tests opt in explicitly with a mock transport.
os.environ["VALIDATION_REVIEW_QUICK_CHECK_MODE"] = "off"

default_weaviate_host = "weaviate-test" if os.path.exists("/.dockerenv") else "127.0.0.1"
TEST_WEAVIATE_HOST = os.environ.get("WEAVIATE_HOST", default_weaviate_host)
TEST_WEAVIATE_PORT = int(os.environ.get("WEAVIATE_PORT", "8080"))
TEST_WEAVIATE_SCHEME = os.environ.get("WEAVIATE_SCHEME", "http")
TEST_TENANT_NAME = "test_persistence_user"
TEST_USER_ID = "test-persistence-user"


@pytest.fixture
def historical_migration_database(monkeypatch):
    """Exercise old upgrade paths without downgrading the forward-only ledger.

    A uniquely owned database keeps legacy DDL and seeded rows away from the
    session's current schema. Historical migrations inspect information_schema
    without schema filters, so a separate schema is insufficient isolation.
    """
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, event, text
    from sqlalchemy.engine import make_url
    from src.models.sql.database import engine

    database = f"migration_test_{uuid4().hex}"
    url = make_url(os.environ["DATABASE_URL"])
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{database}"'))

    def use_test_database(dialect, connection_record, args, kwargs):
        kwargs["dbname"] = database

    engine.dispose()
    event.listen(engine, "do_connect", use_test_database)
    try:
        with monkeypatch.context() as scoped:
            scoped.setenv("DATABASE_URL", url.set(database=database).render_as_string(hide_password=False))
            command.upgrade(Config(str(Path(__file__).resolve().parents[3] / "alembic.ini")), "c53c05e0925c")
            yield
    finally:
        engine.dispose()
        event.remove(engine, "do_connect", use_test_database)
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{database}"'))
        admin.dispose()


@pytest.fixture(autouse=True)
def source_envelope_guard(monkeypatch):
    """Every source a save builds, and every envelope it publishes, is a valid DomainEnvelope.

    Production trace 1b937f7b failed because the selection source kept findings on
    validated references it had dropped; no test ever validated that intermediate
    envelope. This guard observes only: it wraps the source projection and the
    publish callback of each source-changing save, records any envelope that fails
    validation, and fails the test at teardown. Code under test sees the same
    values and exceptions as without it. A test that deliberately builds an invalid
    source asserts on ``violations`` and clears them.
    """
    from importlib import import_module
    from pydantic import ValidationError
    from src.schemas.domain_envelope import DomainEnvelope

    violations = []

    def check(stage, envelope):
        try:
            DomainEnvelope.model_validate(envelope.model_dump(mode="json"))
        except ValidationError as error:
            violations.append((stage, str(error)))

    projection = import_module("src.lib.validation_history.projection")
    build_source = projection.source_envelope_in_transaction

    def guarded_source(*args, **kwargs):
        source = build_source(*args, **kwargs)
        check("source_envelope_in_transaction output", source)
        return source

    monkeypatch.setattr(projection, "source_envelope_in_transaction", guarded_source)

    def guarded_publish(publish):
        def publish_checked(db, envelope, *args):
            check("edited envelope before publish", envelope)
            return publish(db, envelope, *args)
        return publish_checked

    for module_name, name in (
        ("src.lib.validation_review.record_retirement", "retire_in_transaction"),
        ("src.lib.validation_review.record_retirement", "decide_in_transaction"),
        ("src.lib.validation_review.record_retirement", "restore_in_transaction"),
        ("src.lib.validation_review.source_selection", "select_in_transaction"),
    ):
        module = import_module(module_name)
        save = getattr(module, name)

        def guarded_save(*args, _save=save, **kwargs):
            return _save(*args, **{**kwargs, "publish": guarded_publish(kwargs["publish"])})

        monkeypatch.setattr(module, name, guarded_save)
    yield violations
    if violations:
        pytest.fail("Invalid envelope produced during the test:\n" + "\n".join(
            f"- {stage}: {message}" for stage, message in violations), pytrace=False)


@pytest.fixture(scope="session")
def weaviate_url() -> str:
    """Build the Weaviate URL from environment."""
    return f"{TEST_WEAVIATE_SCHEME}://{TEST_WEAVIATE_HOST}:{TEST_WEAVIATE_PORT}"


@pytest.fixture(scope="session")
def weaviate_connection(weaviate_url):
    """Create a real Weaviate connection for the test session."""
    WeaviateConnection._instance = None

    connection = WeaviateConnection(url=weaviate_url)
    connection.connect()

    with connection.session() as client:
        assert client.is_ready(), (
            f"Weaviate at {weaviate_url} is not ready. "
            "Ensure docker-compose.test.yml weaviate-test service is running."
        )

    yield connection

    try:
        close_result = connection.close()
        if inspect.isawaitable(close_result):
            asyncio.run(close_result)
    except Exception:
        pass
    finally:
        WeaviateConnection._instance = None


@pytest.fixture(scope="session")
def setup_collections(weaviate_connection):
    """Create DocumentChunk and PDFDocument collections with vectorizer=none."""
    with weaviate_connection.session() as client:
        for name in ["DocumentChunk", "PDFDocument"]:
            try:
                client.collections.delete(name)
            except Exception:
                pass

        client.collections.create(
            name="DocumentChunk",
            vectorizer_config=Configure.Vectorizer.none(),
            multi_tenancy_config=Configure.multi_tenancy(enabled=True),
            properties=[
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

        client.collections.create(
            name="PDFDocument",
            vectorizer_config=Configure.Vectorizer.none(),
            multi_tenancy_config=Configure.multi_tenancy(enabled=True),
            properties=[
                Property(name="filename", data_type=DataType.TEXT),
                Property(name="fileSize", data_type=DataType.INT),
                Property(name="uploadDate", data_type=DataType.DATE),
                Property(name="creationDate", data_type=DataType.DATE),
                Property(name="lastAccessedDate", data_type=DataType.DATE),
                Property(name="processingStatus", data_type=DataType.TEXT),
                Property(name="embeddingStatus", data_type=DataType.TEXT),
                Property(name="chunkCount", data_type=DataType.INT),
                Property(name="vectorCount", data_type=DataType.INT),
                Property(name="metadata", data_type=DataType.TEXT),
            ],
        )

        chunk_col = client.collections.get("DocumentChunk")
        pdf_col = client.collections.get("PDFDocument")
        chunk_col.tenants.create([Tenant(name=TEST_TENANT_NAME)])
        pdf_col.tenants.create([Tenant(name=TEST_TENANT_NAME)])

    yield

    with weaviate_connection.session() as client:
        for name in ["DocumentChunk", "PDFDocument"]:
            try:
                client.collections.delete(name)
            except Exception:
                pass


@pytest.fixture
def clean_chunks(weaviate_connection, setup_collections):
    """Delete all chunks from the test tenant after each test."""
    yield

    with weaviate_connection.session() as client:
        collection = client.collections.get("DocumentChunk").with_tenant(TEST_TENANT_NAME)
        try:
            result = collection.query.fetch_objects(limit=10000)
            for obj in result.objects:
                collection.data.delete_by_id(obj.uuid)
        except Exception:
            pass


@pytest.fixture
def chunk_collection(weaviate_connection, setup_collections):
    """Get tenant-scoped DocumentChunk collection for direct queries."""
    with weaviate_connection.session() as client:
        yield client.collections.get("DocumentChunk").with_tenant(TEST_TENANT_NAME)


def count_persisted_chunks(weaviate_connection, document_id: str) -> int:
    """Independently count persisted chunks for a document."""
    with weaviate_connection.session() as client:
        collection = client.collections.get("DocumentChunk").with_tenant(TEST_TENANT_NAME)
        result = collection.query.fetch_objects(
            filters=Filter.by_property("documentId").equal(document_id),
            limit=10000,
        )
        return len(result.objects)


def fetch_persisted_chunks(weaviate_connection, document_id: str):
    """Independently fetch all persisted chunks for a document."""
    with weaviate_connection.session() as client:
        collection = client.collections.get("DocumentChunk").with_tenant(TEST_TENANT_NAME)
        result = collection.query.fetch_objects(
            filters=Filter.by_property("documentId").equal(document_id),
            limit=10000,
        )
        return result.objects
