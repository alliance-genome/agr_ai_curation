"""Unit tests covering the FastAPI startup sequence."""

import importlib
import logging
import os
import shutil
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI

from src.lib.config import groups_loader


def _main_module():
    """Always resolve the current main module to avoid stale reload references."""
    return importlib.import_module("main")


@pytest.fixture(autouse=True)
def set_pdf_extraction_timeout(monkeypatch):
    """Set PDF_EXTRACTION_TIMEOUT to valid value for all tests in this module."""
    monkeypatch.setenv("PDF_EXTRACTION_TIMEOUT", "300")
    monkeypatch.delenv("BENCHMARK_ROOT", raising=False)
    monkeypatch.delenv("AGR_BOOTSTRAP_PACKAGE_ENVS_ON_START", raising=False)
    monkeypatch.delenv("AGR_PACKAGE_ENVS_PREPARED", raising=False)
    monkeypatch.setenv("WEAVIATE_EXPECTED_VERSION", "1.31.18")



@pytest.fixture(autouse=True)
def pdf_recovery_lifecycle(monkeypatch):
    from src.lib.pdf_jobs import recovery
    start, stop = MagicMock(), AsyncMock()
    monkeypatch.setattr(recovery, "schedule_pdf_job_recovery", start)
    monkeypatch.setattr(recovery, "stop_pdf_job_recovery", stop)
    return start, stop


def make_connection(list_all_return=None):
    connection = MagicMock()
    connection.connect_to_weaviate = AsyncMock()
    connection.close = AsyncMock()

    client = MagicMock()
    client.collections.list_all.return_value = list_all_return if list_all_return is not None else []
    client.get_meta.return_value = {"version": "1.31.18"}

    @contextmanager
    def session():
        yield client

    connection.session.side_effect = session
    return connection, client


def test_create_app_registers_benchmark_sources_without_loading_catalog(monkeypatch):
    main = _main_module()
    monkeypatch.setattr(main, "initialize_sentry_if_configured", lambda: None)
    monkeypatch.setattr(main, "ensure_writable_directory", lambda _path: None)

    application = main.create_app()

    assert application.state.benchmark_input_resolver_extensions == ()
    assert not hasattr(application.state, "benchmark_input_resolvers")
    assert any(route.path == "/api/v1/benchmarks/jobs" for route in application.routes)
    assert any(
        route.path == "/api/v1/benchmarks/sources/materialize"
        for route in application.routes
    )
    assert {
        (route.path, method)
        for route in application.routes
        if route.path.startswith("/api/v1/benchmarks/sources/document-conversions")
        for method in getattr(route, "methods", ())
    } == {
        ("/api/v1/benchmarks/sources/document-conversions", "POST"),
        ("/api/v1/benchmarks/sources/document-conversions/bundles", "POST"),
        ("/api/v1/benchmarks/sources/document-conversions/{conversion_id}", "GET"),
    }
    assert any(route.path == "/api/flow-exports/{flow_id}" for route in application.routes)
    assert any(route.path == "/api/v1/benchmarks/flow-imports" for route in application.routes)


async def test_startup_stops_on_partial_flow_transfer_config(monkeypatch):
    main = _main_module()
    for key in ("FLOW_EXPORT_SIGNING_KEY", "FLOW_EXPORT_BEARER_CLIENT_IDS",
                "FLOW_IMPORT_EXPORT_ISSUER", "FLOW_IMPORT_EXPORT_PUBLIC_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FLOW_EXPORT_ISSUER", "https://ai-curation-dev.example.org")
    with pytest.raises(RuntimeError, match="FLOW_EXPORT"):
        async with main.lifespan(FastAPI()):
            pass


@pytest.mark.parametrize("key", [
    "OPENAI_MODEL_RETRY_INITIAL_DELAY", "OPENAI_MODEL_RETRY_MAX_DELAY", "OPENAI_MODEL_RETRY_MULTIPLIER",
])
@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "-0.1", "invalid", ""])
async def test_startup_stops_on_invalid_model_retry_backoff(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(RuntimeError, match=f"{key} must be a finite, non-negative number"):
        async with _main_module().lifespan(FastAPI()):
            pytest.fail("Invalid backoff reached application startup")


@pytest.mark.parametrize("key,value", [
    ("VALIDATION_REVIEW_QUICK_CHECK_PROVIDER", "anthropic"),
    ("VALIDATION_REVIEW_QUICK_CHECK_MODE", "on"),
    ("VALIDATION_REVIEW_QUICK_CHECK_TIMEOUT_SECONDS", "0"),
    ("VALIDATION_REVIEW_QUICK_CHECK_MAX_RETRIES", "-1"),
    ("VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS", "9999"),
])
async def test_startup_stops_on_invalid_quick_check_setting(monkeypatch, key, value):
    main = _main_module()
    monkeypatch.setenv(key, value)
    with pytest.raises(RuntimeError, match=key):
        async with main.lifespan(FastAPI()):
            pass


@pytest.mark.parametrize("key,value", [
    # An .env that still pins the old 2 s poll fails the deploy (KANBAN-1976 / ALL-1460, P7w).
    ("DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS", "2"),
    ("DOCUMENT_SOURCE_DEAD_WAIT_POLLS", "1"),
    # The supplement wait's listing read every 20 s: 540 reads in 3 hours (P7b, card 31).
    ("DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS", "20"),
])
async def test_startup_stops_on_unsafe_document_source_wait_setting(monkeypatch, key, value):
    main = _main_module()
    monkeypatch.setenv(key, value)
    with pytest.raises(RuntimeError, match=key):
        async with main.lifespan(FastAPI()):
            pass


class TestPdfExtractionTimeoutValidation:
    def test_low_timeout_recommends_canonical_default(self, monkeypatch):
        monkeypatch.setenv("PDF_EXTRACTION_TIMEOUT", "299")

        with pytest.raises(RuntimeError) as exc_info:
            _main_module()._validate_pdf_extraction_timeout()

        message = str(exc_info.value)
        assert "must be at least 300 seconds" in message
        assert "PDF_EXTRACTION_TIMEOUT=3600" in message


class TestInitializeWeaviateCollections:
    @pytest.mark.asyncio
    async def test_creates_missing_collections(self):
        connection, client = make_connection(list_all_return=["PDFDocument"])

        await _main_module().initialize_weaviate_collections(connection)

        created = client.collections.create.call_args_list
        assert len(created) == 1
        assert created[0].kwargs["name"] == "DocumentChunk"
        content_property = next(
            prop
            for prop in created[0].kwargs["properties"]
            if prop.name == "content"
        )
        assert content_property.skip_vectorization is False
        assert content_property.vectorize_property_name is False
        non_content_properties = [
            prop
            for prop in created[0].kwargs["properties"]
            if prop.name != "content"
        ]
        assert all(prop.skip_vectorization is True for prop in non_content_properties)

    @pytest.mark.asyncio
    async def test_skips_existing_collections(self):
        connection, client = make_connection(list_all_return=["DocumentChunk", "PDFDocument"])

        await _main_module().initialize_weaviate_collections(connection)
        client.collections.create.assert_not_called()

    @pytest.mark.asyncio
    async def test_fails_without_mutating_existing_non_multitenant_collection(self):
        connection, client = make_connection(list_all_return=["DocumentChunk"])
        legacy_config = SimpleNamespace(
            multi_tenancy_config=SimpleNamespace(enabled=False),
        )
        client.collections.get.return_value = SimpleNamespace(
            config=SimpleNamespace(get=MagicMock(return_value=legacy_config)),
        )

        with pytest.raises(
            RuntimeError,
            match=(
                "Back up and export the collection, delete it in an "
                "operator-controlled maintenance window.*"
                "WEAVIATE_BACKUPS.md#legacy-non-multitenant-collection-migration"
            ),
        ):
            await _main_module().initialize_weaviate_collections(connection)

        client.collections.delete.assert_not_called()
        client.collections.create.assert_not_called()

    @pytest.mark.asyncio
    async def test_warns_when_existing_document_chunk_vectorization_has_drift(self, caplog):
        connection, client = make_connection(list_all_return=["DocumentChunk", "PDFDocument"])
        stale_document_config = SimpleNamespace(
            multi_tenancy_config=SimpleNamespace(enabled=True),
            vectorizer_config=SimpleNamespace(
                model={"model": "text-embedding-3-small"}
            ),
            properties=[
                SimpleNamespace(
                    name="content",
                    data_type=SimpleNamespace(value="text"),
                    vectorizer_config=SimpleNamespace(
                        skip=False,
                        vectorize_property_name=True,
                    ),
                ),
                SimpleNamespace(
                    name="metadata",
                    data_type=SimpleNamespace(value="text"),
                    vectorizer_config=SimpleNamespace(
                        skip=False,
                        vectorize_property_name=True,
                    ),
                ),
                SimpleNamespace(
                    name="pageNumber",
                    data_type=SimpleNamespace(value="int"),
                    vectorizer_config=SimpleNamespace(
                        skip=False,
                        vectorize_property_name=True,
                    ),
                ),
            ],
        )
        current_pdf_config = SimpleNamespace(
            multi_tenancy_config=SimpleNamespace(enabled=True),
            properties=[],
        )
        client.collections.get.side_effect = [
            SimpleNamespace(config=SimpleNamespace(get=MagicMock(return_value=stale_document_config))),
            SimpleNamespace(config=SimpleNamespace(get=MagicMock(return_value=current_pdf_config))),
        ]
        caplog.set_level("WARNING", logger="main")

        await _main_module().initialize_weaviate_collections(connection)

        drift_record = next(
            record
            for record in caplog.records
            if getattr(record, "operation", None) == "weaviate_schema_drift"
        )
        assert drift_record.schema_drift["vectorized_properties"] == ["content", "metadata"]
        assert drift_record.schema_drift["content_vectorizes_property_name"] is True
        client.collections.delete.assert_not_called()

    @pytest.mark.asyncio
    async def test_creates_all_when_none_exist(self):
        connection, client = make_connection(list_all_return=[])

        await _main_module().initialize_weaviate_collections(connection)
        created_names = {call.kwargs["name"] for call in client.collections.create.call_args_list}
        assert created_names == {"DocumentChunk", "PDFDocument"}


class TestReadinessDatabaseResolution:
    def test_curation_readiness_uses_canonical_resolver(self):
        main = _main_module()
        resolver = MagicMock()
        resolver.get_connection_url.return_value = "postgresql://db.example/curation"

        with patch.object(
            main,
            "get_postgres_connection_resolver",
            return_value=resolver,
        ) as resolver_factory, patch.object(
            main,
            "_check_database_connection",
            return_value={"status": "connected", "required": True},
        ) as connection_check:
            result = main._check_curation_database(required=True)

        resolver_factory.assert_called_once_with("curation_db")
        connection_check.assert_called_once_with(
            "Curation database",
            "postgresql://db.example/curation",
            required=True,
        )
        assert result == {"status": "connected", "required": True}

    def test_curation_readiness_surfaces_invalid_resolver_config(self):
        main = _main_module()
        resolver = MagicMock()
        resolver.get_connection_url.side_effect = ValueError("invalid credentials source")

        with patch.object(
            main,
            "get_postgres_connection_resolver",
            return_value=resolver,
        ), patch.object(main, "_check_database_connection") as connection_check:
            result = main._check_curation_database(required=False)

        connection_check.assert_not_called()
        assert result == {
            "status": "invalid_config",
            "required": False,
            "error_type": "ValueError",
        }


class TestLifespan:
    """Tests for the application lifespan context manager.

    These tests mock the various initialization subsystems to focus on
    the Weaviate connection lifecycle.
    """

    @pytest.fixture(autouse=True)
    def mock_subsystems(self):
        """Mock external subsystems and let startup load its configured groups."""
        with patch("main.SessionLocal") as mock_session, \
             patch("src.lib.config.prompt_loader.load_prompts", return_value={"base_prompts": 0, "group_rules": 0}), \
             patch(
                 "src.lib.agent_studio.system_agent_sync.sync_system_agents",
                 return_value={
                     "inserted": 0,
                     "updated": 0,
                     "reactivated": 0,
                     "deactivated": 0,
                     "discovered": 0,
                 },
             ), \
             patch("src.lib.prompts.cache.initialize"), \
             patch("src.lib.agent_studio.catalog_service.validate_active_agent_output_schemas") as mock_validate_schemas, \
             patch(
                 "src.lib.agent_studio.runtime_validation.validate_and_cache_agent_runtime_contracts",
                 return_value={
                     "status": "healthy",
                     "strict_mode": False,
                     "validated_at": "2026-02-25T00:00:00+00:00",
                     "errors": [],
                     "warnings": [],
                     "agents": [],
                     "summary": {"agent_count": 0},
                 },
             ) as mock_validate_agents, \
             patch("src.lib.config.connections_loader.load_connections", return_value=[]) as mock_load_connections, \
             patch("src.lib.config.connections_loader.get_required_connections", return_value=[]) as mock_get_required_connections, \
             patch("src.lib.config.connections_loader.get_optional_connections", return_value=[]) as mock_get_optional_connections, \
             patch(
                 "src.lib.config.connections_loader.check_required_services_healthy",
                 new_callable=AsyncMock,
                 return_value=(True, []),
             ) as mock_check_required_health, \
             patch(
                 "src.lib.config.provider_validation.validate_and_cache_provider_runtime_contracts",
                 return_value={
                     "status": "healthy",
                     "strict_mode": True,
                     "validated_at": "2026-02-23T00:00:00+00:00",
                     "errors": [],
                     "warnings": [],
                     "providers": [],
                     "models": [],
                     "summary": {},
                 },
             ), \
             patch("src.lib.openai_agents.langfuse_client.is_langfuse_configured", return_value=False), \
             patch("src.lib.batch.recovery.schedule_startup_batch_recovery", return_value=0), \
             patch(
                 "src.lib.benchmarks.document_conversions.reconcile_stale_conversions",
                 return_value=(),
             ) as mock_reconcile_conversions, \
             patch(
                 "src.lib.curation_workspace.submission_attempt_cleanup.schedule_submission_attempt_cleanup"
             ) as mock_schedule_submission_cleanup, \
             patch(
                 "src.lib.curation_workspace.submission_attempt_cleanup.stop_submission_attempt_cleanup",
                 new_callable=AsyncMock,
             ) as mock_stop_submission_cleanup:
            # Mock the database session context manager
            mock_db = MagicMock()
            mock_session.return_value = mock_db
            # Agent access validation reads the groups registry during startup.
            groups_loader.reset_cache()
            yield {
                "db": mock_db,
                "validate_schemas": mock_validate_schemas,
                "validate_agents": mock_validate_agents,
                "load_connections": mock_load_connections,
                "get_required_connections": mock_get_required_connections,
                "get_optional_connections": mock_get_optional_connections,
                "check_required_health": mock_check_required_health,
                "schedule_submission_cleanup": mock_schedule_submission_cleanup,
                "reconcile_conversions": mock_reconcile_conversions,
                "stop_submission_cleanup": mock_stop_submission_cleanup,
            }
            groups_loader.reset_cache()

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections")
    async def test_startup_populates_cold_groups_registry(self, _mock_init, mock_conn_cls):
        mock_conn_cls.return_value, _ = make_connection()
        assert not groups_loader.is_initialized()
        async with _main_module().lifespan(FastAPI()):
            assert groups_loader.is_initialized()
            assert groups_loader.get_valid_group_ids()

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections")
    async def test_checks_required_service_health_in_strict_mode(self, mock_init, mock_conn_cls, mock_subsystems):
        connection, _ = make_connection()
        mock_conn_cls.return_value = connection
        reranker_service = MagicMock()
        reranker_service.service_id = "reranker"
        mock_subsystems["load_connections"].return_value = {"reranker": reranker_service}
        mock_subsystems["get_required_connections"].return_value = [reranker_service]
        mock_subsystems["get_optional_connections"].return_value = []

        app = FastAPI()

        async with _main_module().lifespan(app):
            pass

        mock_subsystems["check_required_health"].assert_awaited_once()

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections")
    async def test_refuses_to_start_on_a_different_engine_version(self, mock_init, mock_conn_cls, mock_subsystems, caplog):
        from src.lib.weaviate_client.engine_version import WeaviateEngineVersionMismatch

        connection, client = make_connection()
        client.get_meta.return_value = {"version": "1.40.7"}
        mock_conn_cls.return_value = connection

        with pytest.raises(WeaviateEngineVersionMismatch, match="the server reports 1.40.7"):
            async with _main_module().lifespan(FastAPI()):
                pass
        mock_init.assert_not_called()
        # The named mismatch is the last error; no misleading "no connection" line.
        assert "engine version mismatch" in caplog.text
        assert "cannot start without Weaviate database connection" not in caplog.text

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections")
    async def test_starts_on_the_pinned_engine_version(self, mock_init, mock_conn_cls, mock_subsystems):
        connection, client = make_connection()
        mock_conn_cls.return_value = connection

        async with _main_module().lifespan(FastAPI()):
            pass

        client.get_meta.assert_called()
        mock_init.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections")
    async def test_starts_and_stops_submission_cleanup(self, mock_init, mock_conn_cls, mock_subsystems, pdf_recovery_lifecycle):
        connection, _ = make_connection()
        mock_conn_cls.return_value = connection

        async with _main_module().lifespan(FastAPI()):
            pdf_recovery_lifecycle[0].assert_called_once_with()
            pdf_recovery_lifecycle[1].assert_not_awaited()
            mock_subsystems["schedule_submission_cleanup"].assert_called_once_with()
            mock_subsystems["stop_submission_cleanup"].assert_not_awaited()

        mock_subsystems["stop_submission_cleanup"].assert_awaited_once_with()
        pdf_recovery_lifecycle[1].assert_awaited_once_with()

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections")
    async def test_fails_interrupted_benchmark_document_conversions_at_startup(
        self, mock_init, mock_conn_cls, mock_subsystems
    ):
        connection, _ = make_connection()
        mock_conn_cls.return_value = connection

        async with _main_module().lifespan(FastAPI()):
            mock_subsystems["reconcile_conversions"].assert_called_once_with()

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections")
    async def test_skips_optional_reranker_health_in_strict_mode(self, mock_init, mock_conn_cls, mock_subsystems):
        connection, _ = make_connection()
        mock_conn_cls.return_value = connection
        reranker_service = MagicMock()
        reranker_service.service_id = "reranker"
        mock_subsystems["load_connections"].return_value = {"reranker": reranker_service}
        mock_subsystems["get_required_connections"].return_value = []
        mock_subsystems["get_optional_connections"].return_value = [reranker_service]

        app = FastAPI()

        async with _main_module().lifespan(app):
            pass

        mock_subsystems["check_required_health"].assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_provider", ["", "   ", "unknown_provider"])
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections")
    async def test_rejects_blank_or_unsupported_rerank_provider_in_strict_mode(
        self, mock_init, mock_conn_cls, mock_subsystems, monkeypatch, bad_provider
    ):
        connection, _ = make_connection()
        mock_conn_cls.return_value = connection
        monkeypatch.setenv("RERANK_PROVIDER", bad_provider)
        mock_subsystems["load_connections"].return_value = {}
        mock_subsystems["get_required_connections"].return_value = []
        mock_subsystems["get_optional_connections"].return_value = []

        app = FastAPI()

        with pytest.raises(RuntimeError, match="Unsupported RERANK_PROVIDER"):
            async with _main_module().lifespan(app):
                pass

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections")
    async def test_successful_startup(self, mock_init, mock_conn_cls):
        connection, client = make_connection()
        mock_conn_cls.return_value = connection

        with patch("main.maybe_prepare_package_tool_environments_on_start", return_value=False) as mock_prewarm:
            app = FastAPI()

            async with _main_module().lifespan(app):
                mock_conn_cls.assert_called_once()
                connection.connect_to_weaviate.assert_awaited_once()
                client.collections.list_all.assert_called()
                mock_init.assert_awaited_once_with(connection)
            mock_prewarm.assert_called_once_with()

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections")
    async def test_fail_fast_on_package_environment_prepare_error(self, mock_init, mock_conn_cls):
        connection, _ = make_connection()
        mock_conn_cls.return_value = connection

        app = FastAPI()

        with patch("main.maybe_prepare_package_tool_environments_on_start", side_effect=RuntimeError("package bootstrap failed")):
            with pytest.raises(RuntimeError, match="package bootstrap failed"):
                async with _main_module().lifespan(app):
                    pass
        mock_conn_cls.assert_not_called()
        mock_init.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    async def test_fail_fast_on_connection_error(self, mock_conn_cls):
        connection, _ = make_connection()
        connection.connect_to_weaviate.side_effect = RuntimeError("boom")
        mock_conn_cls.return_value = connection

        app = FastAPI()

        with pytest.raises(RuntimeError, match="boom"):
            async with _main_module().lifespan(app):
                pass

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections", side_effect=RuntimeError("bad collections"))
    async def test_fail_fast_on_collection_error(self, mock_init, mock_conn_cls):
        connection, _ = make_connection()
        mock_conn_cls.return_value = connection

        app = FastAPI()

        with pytest.raises(RuntimeError, match="bad collections"):
            async with _main_module().lifespan(app):
                pass
        connection.close.assert_not_called()

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections")
    @patch.dict(os.environ, {
        "WEAVIATE_HOST": "example",
        "WEAVIATE_PORT": "9090",
        "WEAVIATE_SCHEME": "https",
        "WEAVIATE_API_KEY": "production-key",
    })
    async def test_uses_environment_configuration(self, mock_init, mock_conn_cls):
        connection, _ = make_connection()
        mock_conn_cls.return_value = connection

        app = FastAPI()

        async with _main_module().lifespan(app):
            mock_conn_cls.assert_called_with(
                url="https://example:9090",
                api_key="production-key",
            )
            mock_init.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections")
    async def test_cleanup_on_shutdown(self, mock_init, mock_conn_cls, monkeypatch):
        from src.lib.agent_studio import catalog_service
        from src.lib.packages import package_runner

        create_runner = MagicMock()
        monkeypatch.setattr(package_runner, "PackageToolRunner", create_runner)
        monkeypatch.setattr(catalog_service, "_load_package_tool_registry", MagicMock())
        catalog_service.close_package_tool_runner()
        create_runner.assert_not_called()

        connection, _ = make_connection()
        mock_conn_cls.return_value = connection

        app = FastAPI()

        async with _main_module().lifespan(app):
            retained = catalog_service._get_package_tool_runner()
            assert catalog_service._get_package_tool_runner() is retained

        create_runner.assert_called_once()
        create_runner.return_value.close.assert_called_once_with()
        assert catalog_service._package_tool_runner is None

        connection.close.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections")
    async def test_calls_output_schema_validation(self, mock_init, mock_conn_cls, mock_subsystems):
        connection, _ = make_connection()
        mock_conn_cls.return_value = connection

        app = FastAPI()

        async with _main_module().lifespan(app):
            pass

        mock_subsystems["validate_schemas"].assert_called_once_with(mock_subsystems["db"])

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections")
    async def test_calls_agent_runtime_validation(self, mock_init, mock_conn_cls, mock_subsystems):
        connection, _ = make_connection()
        mock_conn_cls.return_value = connection

        app = FastAPI()

        async with _main_module().lifespan(app):
            pass

        mock_subsystems["validate_agents"].assert_called_once()

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    async def test_fail_fast_on_output_schema_validation_error(self, mock_conn_cls, mock_subsystems):
        connection, _ = make_connection()
        mock_conn_cls.return_value = connection
        mock_subsystems["validate_schemas"].side_effect = RuntimeError("unknown output schema")

        app = FastAPI()

        with pytest.raises(RuntimeError, match="unknown output schema"):
            async with _main_module().lifespan(app):
                pass

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections")
    @patch("src.lib.config.provider_validation.validate_and_cache_provider_runtime_contracts")
    async def test_fail_fast_on_provider_validation_error(self, mock_validate, _mock_init, mock_conn_cls):
        connection, _ = make_connection()
        mock_conn_cls.return_value = connection
        mock_validate.side_effect = RuntimeError("LLM provider validation failed: missing OPENAI_API_KEY")

        app = FastAPI()

        with pytest.raises(RuntimeError, match="LLM provider validation failed"):
            async with _main_module().lifespan(app):
                pass
        mock_conn_cls.assert_not_called()
        _mock_init.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("main.WeaviateConnection")
    @patch("main.initialize_weaviate_collections")
    @patch("src.lib.agent_studio.runtime_validation.validate_and_cache_agent_runtime_contracts")
    async def test_fail_fast_on_agent_runtime_validation_error(self, mock_validate, _mock_init, mock_conn_cls):
        connection, _ = make_connection()
        mock_conn_cls.return_value = connection
        mock_validate.side_effect = RuntimeError("Agent runtime validation failed: ca_bad tools drifted")

        app = FastAPI()

        with pytest.raises(RuntimeError, match="Agent runtime validation failed"):
            async with _main_module().lifespan(app):
                pass

@pytest.mark.asyncio
async def test_lifespan_supports_core_only_runtime_packages(
    monkeypatch,
    tmp_path,
    request,
):
    repo_root = Path(__file__).resolve().parents[3]
    runtime_root = tmp_path / "runtime"
    packages_dir = runtime_root / "packages"
    shutil.copytree(repo_root / "packages" / "core", packages_dir / "agr.core")

    monkeypatch.setenv("AGR_RUNTIME_ROOT", str(runtime_root))
    monkeypatch.setenv("AGR_RUNTIME_PACKAGES_DIR", str(packages_dir))
    monkeypatch.setenv("EMBEDDING_MODEL", "text-embedding-3-large")
    monkeypatch.setenv("EMBEDDING_TOKEN_PREFLIGHT_ENABLED", "true")
    monkeypatch.setenv("EMBEDDING_MODEL_TOKEN_LIMIT", "8192")
    monkeypatch.setenv("EMBEDDING_TOKEN_SAFETY_MARGIN", "512")
    monkeypatch.setenv("CONTENT_PREVIEW_CHARS", "400")

    from src.lib.agent_studio import catalog_service
    from src.lib.config import agent_loader, connections_loader, prompt_loader, schema_discovery
    from src.lib.config.models_loader import reset_cache as reset_model_cache
    from src.lib.config.providers_loader import reset_cache as reset_provider_cache

    agent_loader.reset_cache()
    connections_loader.reset_cache()
    prompt_loader.reset_cache()
    schema_discovery.reset_cache()
    reset_model_cache()
    reset_provider_cache()
    catalog_service.clear_package_tool_runtime_caches()
    request.addfinalizer(catalog_service.clear_package_tool_runtime_caches)

    main = _main_module()
    connection, client = make_connection()

    class QueryStub:
        def filter(self, *_args, **_kwargs):
            return self

        def order_by(self, *_args, **_kwargs):
            return self

        def all(self):
            return []

        def first(self):
            return None

    class DBStub:
        def __init__(self):
            self.added = []
            self.committed = False

        def query(self, *_args, **_kwargs):
            return QueryStub()

        def execute(self, *_args, **_kwargs):
            result = MagicMock()
            result.scalar.return_value = True
            return result

        def add(self, item):
            self.added.append(item)

        def commit(self):
            self.committed = True

        def rollback(self):
            return None

        def close(self):
            return None

    db = DBStub()

    with patch.object(main, "WeaviateConnection", return_value=connection), \
         patch.object(main, "initialize_weaviate_collections", AsyncMock()), \
         patch.object(main, "SessionLocal", return_value=db), \
         patch(
             "src.lib.config.provider_validation.validate_and_cache_provider_runtime_contracts",
             return_value={
                 "status": "healthy",
                 "strict_mode": True,
                 "validated_at": "2026-03-18T00:00:00+00:00",
                 "errors": [],
                 "warnings": [],
                 "providers": [],
                 "models": [],
                 "summary": {"provider_count": 0, "model_count": 0},
             },
         ), \
         patch("src.lib.prompts.cache.initialize"), \
         patch("src.lib.config.groups_loader.load_groups", return_value={}), \
         patch(
             "src.lib.agent_studio.system_agent_sync.sync_system_agents",
             return_value={
                 "inserted": 0,
                 "updated": 0,
                 "reactivated": 0,
                 "deactivated": 0,
                 "discovered": 5,
             },
         ), \
         patch("src.lib.agent_studio.catalog_service.validate_active_agent_output_schemas"), \
         patch(
             "src.lib.agent_studio.runtime_validation._fetch_active_agents",
             lambda: [
                 SimpleNamespace(
                     agent_key=agent_key,
                     name=agent_key,
                     visibility="system",
                     user_id=None,
                     project_id=None,
                     template_source=agent_key,
                     model_id={
                         "chat_output": "gpt-6.1-sol",
                         "curation_handoff": "gpt-6.1-sol",
                         "curation_prep": "gpt-6.1-sol",
                         "supervisor": "gpt-6.1-sol",
                         "validation_reviewer": "gpt-6.1-sol",
                     }[agent_key],
                     model_reasoning=None,
                     tool_ids=[],
                     output_schema_key=None,
                 )
                 for agent_key in (
                     "chat_output",
                     "curation_handoff",
                     "curation_prep",
                     "supervisor",
                     "validation_reviewer",
                 )
             ],
         ), \
         patch("src.lib.config.connections_loader.load_connections", return_value={}), \
         patch("src.lib.config.connections_loader.get_required_connections", return_value=[]), \
         patch("src.lib.config.connections_loader.get_optional_connections", return_value=[]), \
         patch(
             "src.lib.config.connections_loader.check_required_services_healthy",
             new_callable=AsyncMock,
             return_value=(True, []),
         ), \
         patch("src.lib.openai_agents.langfuse_client.is_langfuse_configured", return_value=False), \
         patch("src.lib.batch.recovery.schedule_startup_batch_recovery", return_value=0), \
         patch(
             "src.lib.benchmarks.document_conversions.reconcile_stale_conversions",
             return_value=(),
         ), \
         patch(
             "src.lib.curation_workspace.submission_attempt_cleanup.schedule_submission_attempt_cleanup"
         ), \
         patch(
             "src.lib.curation_workspace.submission_attempt_cleanup.stop_submission_attempt_cleanup",
             new_callable=AsyncMock,
         ):
        async with main.lifespan(FastAPI()):
            pass

    client.collections.list_all.assert_called()
    assert db.committed is True
    assert any(getattr(item, "agent_name", None) == "supervisor" for item in db.added)


def _startup_validation_subsystems(
    main_module,
    connection,
    agents,
    *,
    expected_system_keys,
    package_required_tool_ids=None,
):
    """Build patch context managers to run real startup agent runtime validation."""
    from contextlib import ExitStack

    stack = ExitStack()
    mock_db = MagicMock()
    stack.enter_context(patch.object(main_module, "WeaviateConnection", return_value=connection))
    stack.enter_context(patch.object(main_module, "initialize_weaviate_collections", AsyncMock()))
    stack.enter_context(patch.object(main_module, "SessionLocal", return_value=mock_db))
    stack.enter_context(
        patch("src.lib.config.prompt_loader.load_prompts", return_value={"base_prompts": 0, "group_rules": 0})
    )
    stack.enter_context(
        patch(
            "src.lib.agent_studio.system_agent_sync.sync_system_agents",
            return_value={
                "inserted": 0,
                "updated": 0,
                "reactivated": 0,
                "deactivated": 0,
                "discovered": 0,
            },
        )
    )
    stack.enter_context(patch("src.lib.prompts.cache.initialize"))
    stack.enter_context(patch("src.lib.agent_studio.catalog_service.validate_active_agent_output_schemas"))
    stack.enter_context(patch("src.lib.config.connections_loader.load_connections", return_value=[]))
    stack.enter_context(patch("src.lib.config.connections_loader.get_required_connections", return_value=[]))
    stack.enter_context(patch("src.lib.config.connections_loader.get_optional_connections", return_value=[]))
    stack.enter_context(
        patch(
            "src.lib.config.connections_loader.check_required_services_healthy",
            new_callable=AsyncMock,
            return_value=(True, []),
        )
    )
    stack.enter_context(
        patch(
            "src.lib.config.provider_validation.validate_and_cache_provider_runtime_contracts",
            return_value={
                "status": "healthy",
                "strict_mode": True,
                "validated_at": "2026-02-23T00:00:00+00:00",
                "errors": [],
                "warnings": [],
                "providers": [],
                "models": [],
                "summary": {},
            },
        )
    )
    stack.enter_context(
        patch("src.lib.openai_agents.langfuse_client.is_langfuse_configured", return_value=False)
    )
    stack.enter_context(patch("src.lib.batch.recovery.schedule_startup_batch_recovery", return_value=0))
    stack.enter_context(
        patch("src.lib.benchmarks.document_conversions.reconcile_stale_conversions", return_value=())
    )
    stack.enter_context(
        patch("src.lib.curation_workspace.submission_attempt_cleanup.schedule_submission_attempt_cleanup")
    )
    stack.enter_context(
        patch(
            "src.lib.curation_workspace.submission_attempt_cleanup.stop_submission_attempt_cleanup",
            new_callable=AsyncMock,
        )
    )
    stack.enter_context(
        patch("src.lib.agent_studio.runtime_validation._fetch_active_agents", lambda: list(agents))
    )
    stack.enter_context(
        patch("src.lib.agent_studio.runtime_validation._fetch_head_output_contracts", lambda _rows: {})
    )
    stack.enter_context(
        patch(
            "src.lib.agent_studio.runtime_validation._load_expected_system_agent_keys",
            lambda: (set(expected_system_keys), None),
        )
    )
    stack.enter_context(patch("src.lib.agent_studio.runtime_validation.load_models", lambda: None))
    stack.enter_context(
        patch(
            "src.lib.agent_studio.runtime_validation.list_models",
            lambda: [SimpleNamespace(model_id="gpt-5.4-mini")],
        )
    )
    stack.enter_context(
        patch(
            "src.lib.agent_studio.runtime_validation._load_runtime_policy",
            lambda: {
                "tool_bindings": {
                    "demo_search_tool": {"required_context": []},
                    "demo_helper_tool": {"required_context": []},
                    "finalize_demo": {"required_context": []},
                },
                "canonicalize_tool_id": lambda tool_id: tool_id,
                "document_tool_ids": set(),
                "package_required_tool_ids": set(package_required_tool_ids or set()),
            },
        )
    )
    return stack


@pytest.mark.asyncio
async def test_lifespan_logs_three_custom_agent_warnings_and_preserves_summary_line(
    monkeypatch,
    caplog,
):
    from src.lib.agent_studio import runtime_validation
    from src.lib.packages import tool_roles

    monkeypatch.delenv("AGENT_RUNTIME_STRICT_MODE", raising=False)
    monkeypatch.setenv("STARTUP_ENV_SECRET_CHECK", "SECRET_ENV_VALUE_DO_NOT_LOG")
    monkeypatch.setattr(tool_roles, "builder_finalization_tool_names", lambda: frozenset({"finalize_demo"}))

    prompt_sentinel = "CUSTOM_AGENT_PROMPT_SENTINEL_NEVER_LOG"
    curator_sentinel = "Curator Pat Example"

    agents = [
        SimpleNamespace(
            agent_key="demo_system_template",
            name="Demo System Template",
            instructions=prompt_sentinel,
            category=None,
            visibility="system",
            user_id=None,
            project_id=None,
            template_source=None,
            model_id="gpt-5.4-mini",
            model_reasoning=None,
            tool_ids=["demo_search_tool"],
            output_schema_key=None,
        ),
        SimpleNamespace(
            agent_key="ca_custom_missing_critical",
            name=f"{curator_sentinel} Custom Agent 1",
            instructions=prompt_sentinel,
            category=None,
            visibility="private",
            user_id=101,
            project_id=None,
            template_source="demo_system_template",
            model_id="gpt-5.4-mini",
            model_reasoning=None,
            tool_ids=[],
            output_schema_key=None,
        ),
        SimpleNamespace(
            agent_key="ca_custom_missing_template",
            name=f"{curator_sentinel} Custom Agent 2",
            instructions=prompt_sentinel,
            category=None,
            visibility="project",
            user_id=102,
            project_id="proj-1",
            template_source="retired_template",
            model_id="gpt-5.4-mini",
            model_reasoning=None,
            tool_ids=["demo_helper_tool"],
            output_schema_key=None,
        ),
        SimpleNamespace(
            agent_key="ca_custom_missing_finalizer",
            name=f"{curator_sentinel} Custom Agent 3",
            instructions=prompt_sentinel,
            category="Extraction",
            visibility="private",
            user_id=103,
            project_id=None,
            template_source=None,
            model_id="gpt-5.4-mini",
            model_reasoning=None,
            tool_ids=["demo_search_tool"],
            output_schema_key=None,
        ),
    ]

    main = _main_module()
    connection, _ = make_connection()
    groups_loader.reset_cache()
    runtime_validation.reset_startup_agent_validation_report()
    try:
        with _startup_validation_subsystems(
            main,
            connection,
            agents,
            expected_system_keys={"demo_system_template"},
            package_required_tool_ids={"demo_search_tool"},
        ):
            with caplog.at_level(logging.DEBUG):
                async with main.lifespan(FastAPI()):
                    pass
        cached_report = runtime_validation.get_startup_agent_validation_report()
    finally:
        groups_loader.reset_cache()
        runtime_validation.reset_startup_agent_validation_report()

    assert cached_report is not None
    assert set(cached_report.keys()) == {
        "status",
        "strict_mode",
        "validated_at",
        "errors",
        "warnings",
        "agents",
        "summary",
    }
    for agent_row in cached_report["agents"]:
        assert set(agent_row.keys()) == {
            "agent_key",
            "name",
            "visibility",
            "template_source",
            "model_id",
            "tool_ids",
            "errors",
            "warnings",
            "disabled",
            "disable_reason",
            "missing_tool_backfill_candidate",
            "critical_missing_tool_backfill_candidate",
            "suggested_tool_ids",
        }

    finding_warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and record.getMessage().startswith("Agent runtime validation ")
    ]
    assert finding_warnings == [
        "Agent runtime validation warning (agent_key=ca_custom_missing_critical class=missing_critical_template_tools visibility=private)",
        "Agent runtime validation warning (agent_key=ca_custom_missing_template class=missing_template_source visibility=project)",
        "Agent runtime validation warning (agent_key=ca_custom_missing_finalizer class=extractor_finalize_tool_missing visibility=private)",
    ]

    summary_lines = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO
        and record.getMessage().startswith("Agent runtime validation passed ")
    ]
    assert summary_lines == [
        "Agent runtime validation passed (status=degraded strict_mode=False agents=4 errors=0 warnings=3)"
    ]
    assert prompt_sentinel not in caplog.text
    assert curator_sentinel not in caplog.text
    assert "SECRET_ENV_VALUE_DO_NOT_LOG" not in caplog.text


@pytest.mark.asyncio
async def test_lifespan_logs_system_error_and_custom_warning_before_fail_fast(
    monkeypatch,
    caplog,
):
    from src.lib.agent_studio import runtime_validation
    from src.lib.packages import tool_roles

    monkeypatch.delenv("AGENT_RUNTIME_STRICT_MODE", raising=False)
    monkeypatch.setattr(tool_roles, "builder_finalization_tool_names", lambda: frozenset({"finalize_demo"}))

    prompt_sentinel = "SYSTEM_AND_CUSTOM_PROMPT_SENTINEL"
    curator_sentinel = "Curator Jordan Example"
    env_model_sentinel = "ENV_SECRET_MODEL_SENTINEL_DO_NOT_LOG"
    env_reasoning_sentinel = "ENV_SECRET_REASONING_SENTINEL_DO_NOT_LOG"

    agents = [
        SimpleNamespace(
            agent_key="sys_extractor_missing_finalizer",
            name=f"{curator_sentinel} System Extractor",
            instructions=prompt_sentinel,
            category="Extraction",
            visibility="system",
            user_id=55,
            project_id=None,
            template_source=None,
            model_id=env_model_sentinel,
            model_reasoning=None,
            tool_ids=["demo_search_tool"],
            output_schema_key=None,
        ),
        SimpleNamespace(
            agent_key="ca_custom_missing_template",
            name=f"{curator_sentinel} Custom Agent",
            instructions=prompt_sentinel,
            category=None,
            visibility="private",
            user_id=101,
            project_id=None,
            template_source="retired_template",
            model_id="gpt-5.4-mini",
            model_reasoning=env_reasoning_sentinel,
            tool_ids=["demo_helper_tool"],
            output_schema_key=None,
        ),
    ]

    main = _main_module()
    connection, _ = make_connection()
    groups_loader.reset_cache()
    runtime_validation.reset_startup_agent_validation_report()
    try:
        with _startup_validation_subsystems(
            main,
            connection,
            agents,
            expected_system_keys={"sys_extractor_missing_finalizer"},
        ):
            with caplog.at_level(logging.INFO):
                with pytest.raises(RuntimeError, match="Agent runtime validation failed") as exc_info:
                    async with main.lifespan(FastAPI()):
                        pass
        cached_report = runtime_validation.get_startup_agent_validation_report()
    finally:
        groups_loader.reset_cache()
        runtime_validation.reset_startup_agent_validation_report()

    finding_warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and record.getMessage().startswith("Agent runtime validation ")
    ]
    assert finding_warnings == [
        "Agent runtime validation error (agent_key=sys_extractor_missing_finalizer class=unavailable_model visibility=system)",
        "Agent runtime validation error (agent_key=sys_extractor_missing_finalizer class=extractor_finalize_tool_missing visibility=system)",
        "Agent runtime validation warning (agent_key=sys_extractor_missing_finalizer class=system_visibility_unexpected_user_id visibility=system)",
        "Agent runtime validation warning (agent_key=ca_custom_missing_template class=invalid_model_reasoning visibility=private)",
        "Agent runtime validation warning (agent_key=ca_custom_missing_template class=missing_template_source visibility=private)",
    ]
    assert any(record.levelno >= logging.ERROR for record in caplog.records)
    assert env_model_sentinel not in str(exc_info.value)
    assert env_reasoning_sentinel not in str(exc_info.value)
    assert env_model_sentinel not in caplog.text
    assert env_reasoning_sentinel not in caplog.text
    assert prompt_sentinel not in caplog.text
    assert curator_sentinel not in caplog.text

    # Detailed error message remains available in the cached startup report (exact original shape).
    assert cached_report is not None
    assert set(cached_report.keys()) == {
        "status",
        "strict_mode",
        "validated_at",
        "errors",
        "warnings",
        "agents",
        "summary",
    }
    assert any(env_model_sentinel in err for err in cached_report["errors"])


@pytest.mark.asyncio
async def test_lifespan_sanitizes_exception_escaping_report_construction(
    monkeypatch,
    caplog,
):
    from src.lib.agent_studio import runtime_validation

    monkeypatch.delenv("AGENT_RUNTIME_STRICT_MODE", raising=False)
    db_secret_sentinel = "DB_URL_PASSWORD_SENTINEL_DO_NOT_LOG"

    main = _main_module()
    connection, _ = make_connection()
    groups_loader.reset_cache()
    runtime_validation.reset_startup_agent_validation_report()
    try:
        with _startup_validation_subsystems(
            main,
            connection,
            [],
            expected_system_keys=set(),
        ):
            with patch(
                "src.lib.agent_studio.runtime_validation._fetch_active_agents",
                side_effect=RuntimeError(f"connection failed: {db_secret_sentinel}"),
            ):
                with caplog.at_level(logging.DEBUG):
                    with pytest.raises(
                        RuntimeError,
                        match="Agent runtime validation failed: agent_key=<global> class=runtime_validation_failed visibility=<none>",
                    ) as exc_info:
                        async with main.lifespan(FastAPI()):
                            pass
    finally:
        groups_loader.reset_cache()
        runtime_validation.reset_startup_agent_validation_report()

    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True
    assert db_secret_sentinel not in str(exc_info.value)
    assert db_secret_sentinel not in caplog.text
    assert any(record.levelno >= logging.ERROR for record in caplog.records)
    finding_warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and record.getMessage().startswith("Agent runtime validation ")
    ]
    assert finding_warnings == [
        "Agent runtime validation error (agent_key=<global> class=runtime_validation_failed visibility=<none>)"
    ]


@pytest.mark.asyncio
async def test_lifespan_skips_workspace_review_worker_when_disabled(monkeypatch):
    import asyncio
    from src.lib.curation_workspace import review_operations, review_worker
    from src.lib.agent_studio import runtime_validation

    monkeypatch.setenv("WORKSPACE_REVIEW_WORKER_ENABLED", "false")
    monkeypatch.delenv("AGENT_RUNTIME_STRICT_MODE", raising=False)

    claim_calls = 0
    failure_calls = 0

    def fail_claim():
        nonlocal claim_calls
        claim_calls += 1
        raise AssertionError("workspace_review_operations must not be queried when disabled")

    def fail_report(_error):
        nonlocal failure_calls
        failure_calls += 1

    monkeypatch.setattr(review_operations, "claim", fail_claim)
    monkeypatch.setattr(review_worker, "report_operational_failure", fail_report)

    main = _main_module()
    connection, _ = make_connection()
    groups_loader.reset_cache()
    runtime_validation.reset_startup_agent_validation_report()
    try:
        with _startup_validation_subsystems(
            main,
            connection,
            [],
            expected_system_keys=set(),
        ):
            async with main.lifespan(FastAPI()):
                await asyncio.sleep(0.02)
                assert review_worker._tasks == []
    finally:
        await review_worker.stop()
        groups_loader.reset_cache()
        runtime_validation.reset_startup_agent_validation_report()

    assert claim_calls == 0
    assert failure_calls == 0


@pytest.mark.asyncio
async def test_lifespan_starts_workspace_review_worker_by_default_and_stops_cleanly(monkeypatch):
    import asyncio
    from src.lib.curation_workspace import review_operations, review_worker
    from src.lib.agent_studio import runtime_validation

    monkeypatch.delenv("WORKSPACE_REVIEW_WORKER_ENABLED", raising=False)
    monkeypatch.delenv("WORKSPACE_REVIEW_CONCURRENCY", raising=False)
    monkeypatch.delenv("AGENT_RUNTIME_STRICT_MODE", raising=False)

    claimed = False
    executed = asyncio.Event()
    claimed_ops: list[tuple[str, str]] = []

    def fake_claim():
        nonlocal claimed
        if not claimed:
            claimed = True
            return ("op-default", "lease-default")
        return None

    async def fake_run_claimed(operation):
        claimed_ops.append(operation)
        executed.set()

    monkeypatch.setattr(review_operations, "claim", fake_claim)
    monkeypatch.setattr(review_operations, "run_claimed", fake_run_claimed)

    main = _main_module()
    connection, _ = make_connection()
    groups_loader.reset_cache()
    runtime_validation.reset_startup_agent_validation_report()
    try:
        with _startup_validation_subsystems(
            main,
            connection,
            [],
            expected_system_keys=set(),
        ):
            async with main.lifespan(FastAPI()):
                assert len(review_worker._tasks) == 1
                await asyncio.wait_for(executed.wait(), timeout=2.0)
        assert review_worker._tasks == []
    finally:
        await review_worker.stop()
        groups_loader.reset_cache()
        runtime_validation.reset_startup_agent_validation_report()

    assert claimed_ops == [("op-default", "lease-default")]
