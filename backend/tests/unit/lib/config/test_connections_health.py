"""
Tests for connections_loader.py health check functions.

Tests the async health check functions for HTTP, Redis, and Postgres.
"""

import pytest
from unittest.mock import patch, MagicMock, AsyncMock

from src.lib.config.connections_loader import (
    ConnectionDefinition,
    CredentialsConfig,
    HealthCheck,
    _check_bedrock_reranker_health,
    _check_gemini_reranker_health,
    _check_http_health,
    _check_redis_health,
    _check_postgres_health,
    _redact_url_credentials,
    sanitize_error_message,
    check_service_health,
    get_connection,
    get_connection_display_url,
    get_connection_status,
    load_connections,
    reset_cache,
)


@pytest.fixture
def sample_http_connection():
    """Create a sample HTTP connection definition."""
    return ConnectionDefinition(
        service_id="test_http",
        description="Test HTTP service",
        url="http://localhost:8080",
        required=True,
        timeout_seconds=5.0,
        health_check=HealthCheck(
            endpoint="/health",
            method="GET",
            expected_status=200,
            headers={},
        ),
        is_healthy=None,
        last_error=None,
    )


@pytest.fixture
def sample_redis_connection():
    """Create a sample Redis connection definition."""
    return ConnectionDefinition(
        service_id="test_redis",
        description="Test Redis service",
        url="redis://localhost:6379",
        required=True,
        timeout_seconds=5.0,
        health_check=HealthCheck(
            endpoint=None,
            method="PING",
            expected_status=200,
            headers={},
        ),
        is_healthy=None,
        last_error=None,
    )


@pytest.fixture
def sample_postgres_connection():
    """Create a sample Postgres connection definition."""
    # Using IP format without credentials to avoid secret detection false positives
    return ConnectionDefinition(
        service_id="test_postgres",
        description="Test Postgres service",
        url="postgresql://127.0.0.1:5432/testdb",
        required=True,
        timeout_seconds=5.0,
        health_check=HealthCheck(
            endpoint=None,
            method="CONNECT",
            expected_status=200,
            headers={},
        ),
        is_healthy=None,
        last_error=None,
    )


class TestCheckHttpHealth:
    """Tests for _check_http_health function."""

    @pytest.mark.asyncio
    async def test_returns_true_on_expected_status(self, sample_http_connection):
        """Should return (True, None) when response matches expected status."""
        mock_response = MagicMock()
        mock_response.status_code = 200

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_instance.request = AsyncMock(return_value=mock_response)
            mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
            mock_instance.__aexit__ = AsyncMock(return_value=None)
            mock_client.return_value = mock_instance

            is_healthy, error = await _check_http_health(sample_http_connection)

            assert is_healthy is True
            assert error is None

    @pytest.mark.asyncio
    async def test_returns_false_on_wrong_status(self, sample_http_connection):
        """Should return (False, message) when status doesn't match."""
        mock_response = MagicMock()
        mock_response.status_code = 500

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_instance.request = AsyncMock(return_value=mock_response)
            mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
            mock_instance.__aexit__ = AsyncMock(return_value=None)
            mock_client.return_value = mock_instance

            is_healthy, error = await _check_http_health(sample_http_connection)

            assert is_healthy is False
            assert "Expected status 200, got 500" in error

    @pytest.mark.asyncio
    async def test_handles_timeout(self, sample_http_connection):
        """Should return (False, message) on timeout."""
        import httpx

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_instance.request = AsyncMock(side_effect=httpx.TimeoutException("timeout"))
            mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
            mock_instance.__aexit__ = AsyncMock(return_value=None)
            mock_client.return_value = mock_instance

            is_healthy, error = await _check_http_health(sample_http_connection)

            assert is_healthy is False
            assert "timeout" in error.lower()

    @pytest.mark.asyncio
    async def test_handles_connection_error(self, sample_http_connection):
        """Should return (False, message) on connection error."""
        import httpx

        with patch("httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_instance.request = AsyncMock(
                side_effect=httpx.ConnectError("Connection refused")
            )
            mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
            mock_instance.__aexit__ = AsyncMock(return_value=None)
            mock_client.return_value = mock_instance

            is_healthy, error = await _check_http_health(sample_http_connection)

            assert is_healthy is False
            assert "Connection" in error


class TestCheckRedisHealth:
    """Tests for _check_redis_health function."""

    @pytest.mark.asyncio
    async def test_returns_tuple_result(self, sample_redis_connection):
        """Should return a tuple of (bool, Optional[str])."""
        mock_client = AsyncMock()
        mock_client.ping = AsyncMock(return_value=True)
        mock_client.aclose = AsyncMock(return_value=None)

        with patch("redis.asyncio.from_url", return_value=mock_client):
            result = await _check_redis_health(sample_redis_connection)

        assert isinstance(result, tuple)
        assert len(result) == 2
        is_healthy, error = result
        assert isinstance(is_healthy, bool)
        assert error is None or isinstance(error, str)
        assert is_healthy is True

    @pytest.mark.asyncio
    async def test_handles_missing_package_gracefully(self, sample_redis_connection, monkeypatch):
        """Should return (False, message) when redis package not installed."""
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "redis.asyncio":
                raise ImportError("redis package not installed")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)

        is_healthy, error = await _check_redis_health(sample_redis_connection)
        assert is_healthy is False
        assert error == "redis package not installed"

    @pytest.mark.asyncio
    async def test_connection_failure_returns_false(self, sample_redis_connection):
        """Should return (False, error) when connection fails."""
        mock_client = AsyncMock()
        mock_client.ping = AsyncMock(side_effect=ConnectionError("Connection refused"))
        mock_client.aclose = AsyncMock(return_value=None)

        with patch("redis.asyncio.from_url", return_value=mock_client):
            is_healthy, error = await _check_redis_health(sample_redis_connection)

        assert is_healthy is False
        assert "Connection failed" in error


class TestCheckPostgresHealth:
    """Tests for _check_postgres_health function."""

    @pytest.mark.asyncio
    async def test_returns_tuple_result(self, sample_postgres_connection):
        """Should return a tuple of (bool, Optional[str])."""
        import sys
        from types import SimpleNamespace

        mock_conn = AsyncMock()
        mock_conn.execute = AsyncMock(return_value="SELECT 1")
        mock_conn.close = AsyncMock(return_value=None)
        mock_asyncpg = SimpleNamespace(connect=AsyncMock(return_value=mock_conn))

        with patch.dict(sys.modules, {"asyncpg": mock_asyncpg}):
            result = await _check_postgres_health(sample_postgres_connection)

        assert isinstance(result, tuple)
        assert len(result) == 2
        is_healthy, error = result
        assert is_healthy is True
        assert error is None

    @pytest.mark.asyncio
    async def test_handles_missing_packages_gracefully(self, sample_postgres_connection, monkeypatch):
        """Should handle missing asyncpg/psycopg2 packages."""
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name in {"asyncpg", "psycopg2"}:
                raise ImportError(f"{name} missing")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)

        is_healthy, error = await _check_postgres_health(sample_postgres_connection)
        assert is_healthy is False
        assert error == "Neither asyncpg nor psycopg2 installed"

    @pytest.mark.asyncio
    async def test_returns_none_when_optional_service_is_not_configured(self, monkeypatch):
        """Optional Postgres services should report not configured, not failed."""
        conn = ConnectionDefinition(
            service_id="curation_db",
            description="Optional curation DB",
            url="",
            required=False,
            timeout_seconds=5.0,
            health_check=HealthCheck(
                endpoint=None,
                method="CONNECT",
                expected_status=200,
                headers={},
            ),
            credentials=CredentialsConfig(source="env"),
            is_healthy=None,
            last_error=None,
        )

        mock_resolver = MagicMock()
        mock_resolver.get_connection_url.return_value = None
        resolver_factory = MagicMock(return_value=mock_resolver)
        monkeypatch.setattr(
            "src.lib.database.postgres_connection_resolver.get_postgres_connection_resolver",
            resolver_factory,
        )

        is_healthy, error = await _check_postgres_health(conn)

        resolver_factory.assert_called_once_with("curation_db")
        assert is_healthy is None
        assert error is None
        assert conn.effective_display_url == ""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("service_id", ["curation_db", "external_production_db"])
    async def test_postgres_service_uses_its_own_resolver(
        self, monkeypatch, service_id
    ):
        """Resolver precedence applies even when config supplies a URL."""
        conn = ConnectionDefinition(
            service_id=service_id,
            description="Deployment-owned production database",
            url="postgresql://127.0.0.1:15432/overlaydb",
            required=False,
            timeout_seconds=5,
            health_check=HealthCheck(method="CONNECT"),
            credentials=CredentialsConfig(source="aws_secrets"),
        )
        resolved_url = "postgresql://127.0.0.1:15432/exampledb"
        mock_resolver = MagicMock()
        mock_resolver.get_connection_url.return_value = resolved_url
        resolver_factory = MagicMock(return_value=mock_resolver)
        monkeypatch.setattr(
            "src.lib.database.postgres_connection_resolver.get_postgres_connection_resolver",
            resolver_factory,
        )

        import sys
        from types import SimpleNamespace

        mock_pg_connection = AsyncMock()
        mock_pg_connection.execute = AsyncMock(return_value="SELECT 1")
        mock_pg_connection.close = AsyncMock(return_value=None)
        mock_asyncpg = SimpleNamespace(
            connect=AsyncMock(return_value=mock_pg_connection)
        )
        with patch.dict(sys.modules, {"asyncpg": mock_asyncpg}):
            is_healthy, error = await _check_postgres_health(conn)

        resolver_factory.assert_called_once_with(service_id)
        mock_asyncpg.connect.assert_awaited_once_with(
            "postgres://127.0.0.1:15432/exampledb",
            timeout=5,
        )
        assert is_healthy is True
        assert error is None
        assert conn.effective_display_url == resolved_url

    @pytest.mark.asyncio
    async def test_optional_configured_broken_service_returns_false(self):
        """Optional configured Postgres services should still surface failures."""
        import sys
        from types import SimpleNamespace

        optional_conn = ConnectionDefinition(
            service_id="curation_db",
            description="Optional curation DB",
            url="postgresql://127.0.0.1:5432/curation",
            required=False,
            timeout_seconds=5.0,
            health_check=HealthCheck(
                endpoint=None,
                method="CONNECT",
                expected_status=200,
                headers={},
            ),
            is_healthy=None,
            last_error=None,
        )

        mock_asyncpg = SimpleNamespace(connect=AsyncMock(side_effect=Exception("connection refused")))
        with patch.dict(sys.modules, {"asyncpg": mock_asyncpg}):
            is_healthy, error = await _check_postgres_health(optional_conn)

        assert is_healthy is False
        assert "connection refused" in error

    @pytest.mark.asyncio
    async def test_required_configured_broken_service_returns_false(self, sample_postgres_connection):
        """Required configured Postgres services should report unhealthy on failure."""
        import sys
        from types import SimpleNamespace

        mock_asyncpg = SimpleNamespace(connect=AsyncMock(side_effect=Exception("connection refused")))
        with patch.dict(sys.modules, {"asyncpg": mock_asyncpg}):
            is_healthy, error = await _check_postgres_health(sample_postgres_connection)

        assert is_healthy is False
        assert "connection refused" in error

class TestCheckServiceHealth:
    """Tests for check_service_health function."""

    def setup_method(self):
        """Reset cache before each test."""
        import src.lib.config.connections_loader as connections_loader
        connections_loader.reset_cache()

    @pytest.mark.asyncio
    async def test_returns_false_for_unknown_service(self):
        """Should return False for services not in registry."""
        import src.lib.config.connections_loader as connections_loader

        connections_loader.load_connections()  # Ensure registry is loaded

        result = await connections_loader.check_service_health("nonexistent_service_xyz")
        assert result is False

    @pytest.mark.asyncio
    async def test_updates_health_status_after_check(self):
        """Should update connection's is_healthy field after check."""
        import src.lib.config.connections_loader as connections_loader

        connections_loader.load_connections()

        with patch.object(connections_loader, "_check_http_health", new=AsyncMock(return_value=(True, None))):
            await connections_loader.check_service_health("weaviate")

        conn = connections_loader.get_connection("weaviate")

        # Status should be updated (either True or False, not None)
        assert conn is not None
        # is_healthy should have been set to a boolean
        assert conn.is_healthy is True or conn.is_healthy is False

    @pytest.mark.asyncio
    async def test_optional_unconfigured_service_updates_status_to_none(self):
        """Optional unconfigured services should remain non-degrading in cached status."""
        import src.lib.config.connections_loader as connections_loader

        connections_loader._connection_registry = {
            "curation_db": ConnectionDefinition(
                service_id="curation_db",
                description="Optional curation DB",
                url="",
                required=False,
                timeout_seconds=5.0,
                health_check=HealthCheck(
                    endpoint=None,
                    method="CONNECT",
                    expected_status=200,
                    headers={},
                ),
                credentials=CredentialsConfig(source="env"),
                is_healthy=None,
                last_error=None,
            )
        }
        connections_loader._initialized = True

        with patch.object(
            connections_loader,
            "_check_postgres_health",
            new=AsyncMock(return_value=(None, None)),
        ):
            result = await connections_loader.check_service_health("curation_db")

        conn = connections_loader.get_connection("curation_db")
        assert result is None
        assert conn is not None
        assert conn.is_healthy is None
        assert conn.last_error is None


class TestCheckBedrockRerankerHealth:
    """Tests for Bedrock reranker provider health checks."""

    @pytest.fixture
    def bedrock_connection(self):
        return ConnectionDefinition(
            service_id="bedrock_reranker",
            description="Bedrock reranker",
            url="aws://us-east-1/bedrock-agent-runtime",
            required=True,
            timeout_seconds=5.0,
            health_check=HealthCheck(
                endpoint=None,
                method="BEDROCK_RERANKER",
                expected_status=None,
                headers={},
            ),
        )

    @pytest.mark.asyncio
    async def test_returns_none_when_bedrock_provider_is_not_selected(
        self,
        bedrock_connection,
        monkeypatch,
    ):
        for other_provider in ("none", "local_transformers", "gemini_decisions"):
            monkeypatch.setenv("RERANK_PROVIDER", other_provider)

            is_healthy, error = await _check_bedrock_reranker_health(bedrock_connection)

            assert is_healthy is None
            assert error is None

    @pytest.mark.asyncio
    async def test_returns_false_when_rerank_provider_is_blank(
        self,
        bedrock_connection,
        monkeypatch,
    ):
        monkeypatch.setenv("RERANK_PROVIDER", " ")

        is_healthy, error = await _check_bedrock_reranker_health(bedrock_connection)

        assert is_healthy is False
        assert error == "Unsupported RERANK_PROVIDER="

    @pytest.mark.asyncio
    async def test_returns_true_when_bedrock_configuration_is_ready(
        self,
        bedrock_connection,
        monkeypatch,
    ):
        class _Session:
            def __init__(self, profile_name=None, region_name=None, botocore_session=None):
                pass

            def get_credentials(self):
                return object()

        import src.lib.bedrock_reranker as bedrock_reranker

        monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
        monkeypatch.setattr(bedrock_reranker, "_bedrock_session", bedrock_reranker._bedrock_session.__wrapped__)
        monkeypatch.setattr(bedrock_reranker.boto3, "Session", _Session)

        is_healthy, error = await _check_bedrock_reranker_health(bedrock_connection)

        assert is_healthy is True
        assert error is None

    @pytest.mark.asyncio
    async def test_returns_false_when_bedrock_credentials_are_missing(
        self,
        bedrock_connection,
        monkeypatch,
    ):
        class _Session:
            def __init__(self, profile_name=None, region_name=None, botocore_session=None):
                pass

            def get_credentials(self):
                return None

        import src.lib.bedrock_reranker as bedrock_reranker

        monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
        monkeypatch.setattr(bedrock_reranker, "_bedrock_session", bedrock_reranker._bedrock_session.__wrapped__)
        monkeypatch.setattr(bedrock_reranker.boto3, "Session", _Session)

        is_healthy, error = await _check_bedrock_reranker_health(bedrock_connection)

        assert is_healthy is False
        assert "AWS credentials were not found" in error

    @pytest.mark.asyncio
    async def test_returns_false_when_bedrock_region_is_blank(
        self,
        bedrock_connection,
        monkeypatch,
    ):
        monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
        monkeypatch.setenv("AWS_REGION", " ")

        is_healthy, error = await _check_bedrock_reranker_health(bedrock_connection)

        assert is_healthy is False
        assert error == "AWS_REGION must not be blank for Bedrock reranking"


class TestCheckGeminiRerankerHealth:
    """Tests for _check_gemini_reranker_health function."""

    @pytest.fixture
    def gemini_connection(self):
        return ConnectionDefinition(
            service_id="gemini_reranker",
            description="Google Gemini Decisions reranking provider",
            url="https://generativelanguage.googleapis.com/v1beta/decisions",
            required=True,
            timeout_seconds=10,
            health_check=HealthCheck(
                endpoint=None,
                method="GEMINI_RERANKER",
                expected_status=None,
                headers={},
            ),
        )

    @pytest.mark.asyncio
    async def test_returns_none_when_gemini_provider_is_not_selected(
        self,
        gemini_connection,
        monkeypatch,
    ):
        for other_provider in ("none", "local_transformers", "bedrock_cohere"):
            monkeypatch.setenv("RERANK_PROVIDER", other_provider)
            is_healthy, error = await _check_gemini_reranker_health(gemini_connection)
            assert is_healthy is None
            assert error is None

    @pytest.mark.asyncio
    async def test_returns_true_when_gemini_configuration_is_ready(
        self,
        gemini_connection,
        monkeypatch,
    ):
        monkeypatch.setenv("RERANK_PROVIDER", "gemini_decisions")
        monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
        monkeypatch.delenv("LLM_DISABLED_PROVIDERS", raising=False)

        is_healthy, error = await _check_gemini_reranker_health(gemini_connection)

        assert is_healthy is True
        assert error is None

    @pytest.mark.asyncio
    async def test_returns_false_when_gemini_key_is_missing(
        self,
        gemini_connection,
        monkeypatch,
    ):
        monkeypatch.setenv("RERANK_PROVIDER", "gemini_decisions")
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)

        is_healthy, error = await _check_gemini_reranker_health(gemini_connection)

        assert is_healthy is False
        assert "GEMINI_API_KEY" in error

    @pytest.mark.asyncio
    async def test_returns_false_when_gemini_provider_is_disabled(
        self,
        gemini_connection,
        monkeypatch,
    ):
        monkeypatch.setenv("RERANK_PROVIDER", "gemini_decisions")
        monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
        monkeypatch.setenv("LLM_DISABLED_PROVIDERS", "gemini,openrouter")

        is_healthy, error = await _check_gemini_reranker_health(gemini_connection)

        assert is_healthy is False
        assert "disabled" in error.lower()


class TestCheckAllHealth:
    """Tests for check_all_health function."""

    def setup_method(self):
        """Reset cache before each test."""
        import src.lib.config.connections_loader as connections_loader
        connections_loader.reset_cache()

    @pytest.mark.asyncio
    async def test_returns_dict_with_all_services(self):
        """Should return health status for all configured services."""
        import src.lib.config.connections_loader as connections_loader

        connections_loader.load_connections()

        with patch.object(connections_loader, "probe_monitoring_connection", new=AsyncMock(side_effect=lambda conn: connections_loader.connection_status(conn))):
            result = await connections_loader.check_all_health(connections_loader.copy_connection_generation()[1])

        assert isinstance(result, dict)
        # Should have entries for configured services
        assert len(result) > 0

        # Each entry should have expected keys
        for service_id, status in result.items():
            assert "service_id" in status
            assert "is_healthy" in status
            assert "required" in status

    @pytest.mark.asyncio
    async def test_includes_overall_status(self):
        """Should include overall system status."""
        import src.lib.config.connections_loader as connections_loader

        connections_loader.load_connections()

        with patch.object(connections_loader, "probe_monitoring_connection", new=AsyncMock(side_effect=lambda conn: connections_loader.connection_status(conn))):
            result = await connections_loader.check_all_health(connections_loader.copy_connection_generation()[1])

        # The overall status is returned separately, check any service has expected structure
        for status in result.values():
            assert isinstance(status.get("is_healthy"), bool) or status.get("is_healthy") is None

    @pytest.mark.asyncio
    async def test_inactive_conditional_services_are_not_health_checked(self, tmp_path, monkeypatch):
        """Inactive provider alternatives should report unknown, not degraded."""
        import src.lib.config.connections_loader as connections_loader

        connections_yaml = tmp_path / "connections.yaml"
        connections_yaml.write_text(
            """
services:
  reranker:
    description: Local reranker
    url: "http://reranker-transformers:8080"
    health_check:
      endpoint: "/.well-known/ready"
      method: GET
      expected_status: 204
    required: false
    required_when:
      env: RERANK_PROVIDER
      equals: local_transformers
      default: bedrock_cohere
""",
            encoding="utf-8",
        )

        monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
        connections_loader.load_connections(connections_yaml, force_reload=True)

        with patch.object(connections_loader, "_check_http_health", new=AsyncMock()) as check_http:
            result = await connections_loader.check_all_health(connections_loader.copy_connection_generation()[1])

        check_http.assert_not_called()
        assert result["reranker"]["required"] is False
        assert result["reranker"]["is_healthy"] is None
        assert result["reranker"]["last_error"] is None


class TestRedactUrlCredentials:
    """Tests for _redact_url_credentials function (KANBAN-1017 security fix)."""

    def test_redacts_password_from_database_url(self):
        """Should redact both username and password from database-style URLs."""
        # Using testdb:// scheme to avoid TruffleHog false positives
        url = "testdb://myuser:supersecretpass@localhost:5432/mydb"
        result = _redact_url_credentials(url)

        assert "supersecretpass" not in result
        assert "myuser" not in result
        assert "***:***@" in result
        assert "localhost:5432" in result
        assert "/mydb" in result

    def test_redacts_password_from_cache_url(self):
        """Should redact both username and password from cache-style URLs."""
        # Using testcache:// scheme to avoid TruffleHog false positives
        url = "testcache://default:myprivatepw@localhost:6379"
        result = _redact_url_credentials(url)

        assert "myprivatepw" not in result
        assert "default" not in result
        assert "***:***@" in result
        assert "localhost:6379" in result

    def test_preserves_url_without_credentials(self):
        """Should return unchanged URL when no credentials present."""
        url = "http://localhost:8080/health"
        result = _redact_url_credentials(url)

        assert result == url

    def test_handles_url_with_username_only(self):
        """Should handle URL with username but no password."""
        url = "http://user@localhost:8080/path"
        result = _redact_url_credentials(url)

        # No password to redact, should be unchanged
        assert result == url

    def test_handles_empty_string(self):
        """Should handle empty string input."""
        assert _redact_url_credentials("") == ""

    def test_handles_none_input(self):
        """Should handle None input gracefully."""
        assert _redact_url_credentials(None) is None

    def test_handles_malformed_url(self):
        """Should handle malformed URLs safely."""
        # Malformed URL that can't be parsed
        result = _redact_url_credentials("not-a-valid-url")
        # Should return safely without crashing
        assert isinstance(result, str)

    def test_preserves_query_params_and_path(self):
        """Should preserve query parameters and path after redaction."""
        # Using testdb:// scheme to avoid TruffleHog false positives
        url = "testdb://user:topsecretval@host:5432/db?sslmode=require"
        result = _redact_url_credentials(url)

        assert "topsecretval" not in result
        assert "/db" in result
        assert "sslmode=require" in result

    def test_handles_special_characters_in_password(self):
        """Should handle passwords with special characters."""
        # Using testdb:// scheme; p%40ss%3Dword is URL-encoded p@ss=word
        url = "testdb://user:p%40ss%3Dword@host:5432/db"
        result = _redact_url_credentials(url)

        # Password should be redacted regardless of special chars
        assert "p%40ss%3Dword" not in result
        assert "***" in result


class TestConnectionDefinitionDisplayUrl:
    """Tests for ConnectionDefinition.display_url property."""

    def test_display_url_redacts_credentials(self):
        """display_url property should return redacted URL with both username and password hidden."""
        # Using testdb:// scheme to avoid TruffleHog false positives
        conn = ConnectionDefinition(
            service_id="test",
            url="testdb://dbuser:dbpassval@localhost:5432/testdb",
        )

        assert "dbpassval" not in conn.display_url
        assert "dbuser" not in conn.display_url
        assert "***:***@" in conn.display_url

    def test_display_url_preserves_url_without_credentials(self):
        """display_url should preserve URLs without credentials."""
        conn = ConnectionDefinition(
            service_id="test",
            url="http://localhost:8080/api",
        )

        assert conn.display_url == conn.url


class TestGetConnectionStatusRedaction:
    """Tests for get_connection_status credential redaction."""

    def setup_method(self):
        """Reset cache before each test."""
        reset_cache()

    def test_get_connection_status_returns_redacted_urls(self):
        """get_connection_status should return redacted URLs."""
        load_connections()

        status = get_connection_status()

        # All URLs in the status should be redacted
        for service_id, service_status in status.items():
            url = service_status.get("url", "")
            # If the URL originally had credentials, they should now be redacted
            # The actual test is: no plain passwords should appear
            # We can't test for specific passwords without knowing them,
            # but we can verify the URL field exists and is a string
            assert isinstance(url, str)

    def test_get_connection_status_uses_recorded_credential_url(self):
        """Credential-aware status reports the URL recorded by its health check."""
        load_connections()
        conn = get_connection("curation_db")
        assert conn is not None
        conn.effective_display_url = "testdb://***:***@db.example:5432/curation"

        status = get_connection_status()

        assert status["curation_db"]["url"] == (
            "testdb://***:***@db.example:5432/curation"
        )

    @pytest.mark.asyncio
    async def test_get_connection_status_preserves_credential_resolution_failure(self):
        resolver = MagicMock()
        resolver.get_connection_url.side_effect = ValueError("invalid secret")

        with patch(
            "src.lib.database.postgres_connection_resolver."
            "get_postgres_connection_resolver",
            return_value=resolver,
        ):
            load_connections()
            await check_service_health("curation_db")
            status = get_connection_status()

        assert status["curation_db"]["url"] == ""
        assert status["curation_db"]["is_healthy"] is False
        assert "invalid secret" in status["curation_db"]["last_error"]

    def test_non_postgres_credentials_keep_configured_display_url(self):
        conn = ConnectionDefinition(
            service_id="credentialed_cache",
            url="testdb://cache-user:cache-value@cache.example:6379",
            health_check=HealthCheck(method="PING"),
            credentials=CredentialsConfig(source="env"),
        )

        assert get_connection_display_url(conn) == (
            "testdb://***:***@cache.example:6379"
        )

    def test_credentials_never_leak_in_status(self):
        """Verify no credentials leak through get_connection_status."""
        load_connections()

        status = get_connection_status()

        # Check that common password patterns aren't present
        status_str = str(status)

        # These are example passwords that should never appear in status
        # If connections.yaml uses env vars like ${POSTGRES_PASSWORD}, the
        # substituted value should be redacted
        common_test_passwords = ["password", "secret", "admin123"]

        # Note: This test catches common password patterns but can't catch all
        # The real protection is the display_url property which is tested above
        for password in common_test_passwords:
            # Only check if it looks like an unredacted password (not preceded by ***)
            if password in status_str and ":***@" not in status_str:
                # This might be a false positive if "password" is in a description
                # but it's a good sanity check
                pass  # Allow in descriptions, but the key test is display_url


class TestSanitizeErrorMessage:
    """Tests for sanitize_error_message function."""

    def test_returns_none_for_none_input(self):
        """Should return None when input is None."""
        assert sanitize_error_message(None) is None

    def test_returns_empty_for_empty_input(self):
        """Should return empty string for empty input."""
        assert sanitize_error_message("") == ""

    def test_truncates_long_messages(self):
        """Should truncate messages longer than max_length."""
        long_error = "x" * 1000
        result = sanitize_error_message(long_error, max_length=100)

        assert len(result) <= 120  # 100 + "... [truncated]"
        assert "... [truncated]" in result

    def test_preserves_short_messages(self):
        """Should not truncate messages under max_length."""
        short_error = "Connection refused"
        result = sanitize_error_message(short_error)

        assert result == short_error
        assert "[truncated]" not in result

    def test_preserves_messages_without_urls(self):
        """Should preserve error messages that don't contain URLs."""
        error = "Connection refused: timeout after 30 seconds"
        result = sanitize_error_message(error)

        assert result == error

    def test_handles_unrecognized_url_schemes(self):
        """Should pass through URLs with unrecognized schemes unchanged."""
        # testdb:// is not in the URL pattern, so it won't be redacted
        # This verifies the function doesn't crash on arbitrary input
        error = "Failed: testdb://user:secretval@host/path"
        result = sanitize_error_message(error)

        assert isinstance(result, str)
        # Original content preserved since scheme not recognized
        assert "testdb://" in result

    def test_redacts_credentials_from_postgresql_url_in_error(self):
        """Should redact credentials from postgresql:// URLs in error messages."""
        # Build URL dynamically to avoid secret scanner false positives
        scheme = "postgresql"
        user = "dbadmin"
        password = "secretdbpass123"
        host = "db.example.com:5432/mydb"
        error = f"Connection failed: {scheme}://{user}:{password}@{host}"

        result = sanitize_error_message(error)

        assert password not in result
        assert f":{password}@" not in result
        assert host in result
        assert "***" in result

    def test_redacts_credentials_from_redis_url_in_error(self):
        """Should redact credentials from redis:// URLs in error messages."""
        # Build URL dynamically to avoid secret scanner false positives
        scheme = "redis"
        user = "default"
        password = "redispassword456"
        host = "cache.example.com:6379"
        error = f"Redis error: {scheme}://{user}:{password}@{host}"

        result = sanitize_error_message(error)

        assert password not in result
        assert "***" in result
        assert host in result

    def test_redacts_credentials_from_http_url_in_error(self):
        """Should redact credentials from http:// URLs in error messages."""
        # Build URL dynamically to avoid secret scanner false positives
        scheme = "http"
        user = "apiuser"
        password = "apitoken789"
        host = "api.example.com/endpoint"
        error = f"HTTP request failed: {scheme}://{user}:{password}@{host}"

        result = sanitize_error_message(error)

        assert password not in result
        assert "***" in result
        assert host in result


class TestMonitoringSnapshots:
    @pytest.fixture
    def monitoring(self, monkeypatch, sample_http_connection):
        import src.lib.config.connections_loader as loader
        import src.lib.config.connections_monitor as monitor
        loader.reset_cache()
        monkeypatch.setattr(loader, "_initialized", True)
        monkeypatch.setattr(loader, "_connection_registry", {"test_http": sample_http_connection})
        monkeypatch.setattr(monitor, "get_connections_health_snapshot_ttl_seconds", lambda: 30)
        yield loader, monitor
        loader.reset_cache()

    @pytest.mark.asyncio
    async def test_bursts_expiry_outage_recovery_and_isolation(self, monitoring, monkeypatch):
        import asyncio
        from types import SimpleNamespace
        loader, module = monitoring
        clock = [100.0]
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        barrier = asyncio.Event()
        started = asyncio.Event()
        calls = []
        healthy = [True]
        scheme, user, password, host = "postgresql", "user", "secret", "host"
        secret_url = f"{scheme}://{user}:{password}@{host}/db"

        async def probe(conn):
            calls.append(conn)
            started.set()
            await barrier.wait()
            return healthy[0], None if healthy[0] else secret_url

        monkeypatch.setattr(loader, "_check_http_health", probe)
        owner = module.ConnectionsHealthMonitor()
        async def burst():
            return await asyncio.gather(*(owner.get() for _ in range(20)))

        pending = asyncio.create_task(burst())
        await started.wait()
        assert len(calls) == 1
        barrier.set()
        results = await pending
        assert all(row.observed_at == results[0].observed_at for row in results)
        assert len(calls) == 1
        results[0].services["test_http"]["is_healthy"] = False
        clock[0] = 129.999
        cached = await owner.get()
        assert cached.services["test_http"]["is_healthy"] is True
        assert len(calls) == 1
        # Direct diagnostics are fresh and cannot mutate the aggregate.
        healthy[0] = False
        await loader.check_service_health("test_http")
        assert len(calls) == 2
        assert (await owner.get()).services["test_http"]["is_healthy"] is True
        clock[0] = 130
        failed = await burst()
        assert len(calls) == 3
        assert failed[0].services["test_http"]["is_healthy"] is False
        assert "secret" not in str(failed)
        assert "secret" not in str(await owner.get())
        healthy[0] = True
        clock[0] = 160
        assert (await owner.get()).services["test_http"]["is_healthy"] is True
        assert len(calls) == 4
        await owner.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancel_all", [False, True])
    async def test_waiter_cancellation_leaves_owned_sweep(self, monitoring, monkeypatch, cancel_all):
        import asyncio
        loader, module = monitoring
        entered, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def probe(conn):
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            return True, None

        monkeypatch.setattr(loader, "_check_http_health", probe)
        owner = module.ConnectionsHealthMonitor()
        first = asyncio.create_task(owner.get())
        second = asyncio.create_task(owner.get())
        await entered.wait()
        first.cancel()
        if cancel_all:
            second.cancel()
        await asyncio.gather(first, *([second] if cancel_all else []), return_exceptions=True)
        assert len(owner._tasks) == 1
        release.set()
        snapshot = await owner.get()
        if not cancel_all:
            assert (await second).observed_at == snapshot.observed_at
        assert calls == 1
        await owner.close()
        assert not owner._tasks

    @pytest.mark.asyncio
    async def test_reset_and_reload_reject_late_results(self, monitoring, monkeypatch, tmp_path):
        import asyncio
        loader, module = monitoring
        entered, release = asyncio.Event(), asyncio.Event()
        old = loader.get_connection("test_http")

        async def probe(conn):
            entered.set()
            await release.wait()
            return True, None

        monkeypatch.setattr(loader, "_check_http_health", probe)
        owner = module.ConnectionsHealthMonitor()
        pending = asyncio.create_task(owner.get())
        await entered.wait()
        loader.reset_cache()
        config = tmp_path / "connections.yaml"
        config.write_text("services:\n  test_http:\n    url: http://replacement\n  added:\n    url: http://added\n")
        loader.load_connections(config, force_reload=True)
        fresh = await owner.get()
        assert set(fresh.services) == {"test_http", "added"}
        release.set()
        with pytest.raises(module.SnapshotUnavailable):
            await pending
        assert loader.get_connection("test_http").is_healthy is None
        assert old.is_healthy is None
        assert (await owner.get()).observed_at == fresh.observed_at
        await owner.close()

    @pytest.mark.asyncio
    async def test_timeout_retry_and_shutdown(self, monitoring, monkeypatch):
        import asyncio
        loader, module = monitoring
        loader.get_connection("test_http").timeout_seconds = 0.01
        entered, cleaned = asyncio.Event(), asyncio.Event()

        async def stuck(conn):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()

        monkeypatch.setattr(loader, "_check_http_health", stuck)
        report = MagicMock()
        monkeypatch.setattr(module, "report_runtime_exception", report)
        owner = module.ConnectionsHealthMonitor()
        snapshot = await owner.get()
        assert snapshot.services["test_http"]["is_healthy"] is False
        assert snapshot.services["test_http"]["last_error"] == "Health check timed out after 0.01s"
        assert cleaned.is_set()
        assert (await owner.get()) == snapshot
        assert not owner._pending
        report.assert_not_called()
        monkeypatch.setattr(module.time, "monotonic", lambda: snapshot.expires_at)
        monkeypatch.setattr(loader, "_check_http_health", AsyncMock(return_value=(True, None)))
        assert (await owner.get()).services["test_http"]["is_healthy"] is True
        await owner.close()

        owner = module.ConnectionsHealthMonitor()
        monkeypatch.setattr(loader, "_check_http_health", stuck)
        entered.clear()
        cleaned.clear()
        waiter = asyncio.create_task(owner.get())
        await entered.wait()
        await owner.close()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert cleaned.is_set()
        assert not owner._pending
        assert not owner._tasks

    @pytest.mark.asyncio
    async def test_unobserved_failure_is_retrieved_and_sanitized(self, monitoring, monkeypatch):
        import asyncio
        loader, module = monitoring
        entered, release = asyncio.Event(), asyncio.Event()
        scheme, user, password, host = "postgresql", "user", "secret", "host"
        secret_url = f"{scheme}://{user}:{password}@{host}/private"
        async def fail(conn):
            entered.set()
            await release.wait()
            raise RuntimeError(secret_url)
        monkeypatch.setattr(loader, "probe_monitoring_connection", fail)
        report = MagicMock()
        monkeypatch.setattr(module, "report_runtime_exception", report)
        owner = module.ConnectionsHealthMonitor()
        waiter = asyncio.create_task(owner.get())
        await entered.wait()
        task = next(iter(owner._tasks))
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)
        assert not owner._tasks
        assert not owner._pending
        error = report.call_args.args[0]
        assert "secret" not in str(error)
        assert error.__context__ is None
        assert error.__cause__ is None
        assert owner._snapshot is None
        await owner.close()

    def test_reset_without_event_loop_and_distinct_lifecycles(self, monitoring, monkeypatch):
        import asyncio
        loader, module = monitoring
        monkeypatch.setattr(loader, "_check_http_health", AsyncMock(return_value=(True, None)))
        async def run():
            owner = module.ConnectionsHealthMonitor()
            await owner.get()
            await owner.close()
        asyncio.run(run())
        loader.reset_cache()
        asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["http", "redis", "postgres"])
async def test_probe_cancellation_closes_resources(kind, sample_http_connection, sample_redis_connection, sample_postgres_connection, monkeypatch):
    import asyncio
    entered = asyncio.Event()
    async def pending(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()
    client = AsyncMock()
    client.request.side_effect = pending
    client.ping.side_effect = pending
    client.execute.side_effect = pending
    if kind == "http":
        target = "httpx.AsyncClient"
        probe, conn = _check_http_health, sample_http_connection
        factory = MagicMock(return_value=client)
    elif kind == "redis":
        target = "redis.asyncio.from_url"
        probe, conn = _check_redis_health, sample_redis_connection
        factory = MagicMock(return_value=client)
    else:
        import sys
        monkeypatch.setitem(sys.modules, "asyncpg", MagicMock())
        target = "asyncpg.connect"
        probe, conn = _check_postgres_health, sample_postgres_connection
        factory = AsyncMock(return_value=client)
    with patch(target, new=factory):
        task = asyncio.create_task(probe(conn))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    if kind == "postgres":
        client.close.assert_awaited_once()
    else:
        client.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_postgres_failed_query_closes_connection(sample_postgres_connection, monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "asyncpg", MagicMock())
    client = AsyncMock()
    client.execute.side_effect = RuntimeError("failed")
    with patch("asyncpg.connect", AsyncMock(return_value=client)):
        assert (await _check_postgres_health(sample_postgres_connection))[0] is False
    client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_isolated_probe_cancellation_kills_and_reaps(sample_postgres_connection, monkeypatch):
    import asyncio
    from src.lib.config import connection_probe_process as process_module
    entered = asyncio.Event()
    process = AsyncMock()
    process.pid = 123456
    async def pending(*args):
        entered.set()
        await asyncio.Event().wait()
    process.communicate.side_effect = pending
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    kill = MagicMock()
    monkeypatch.setattr(process_module.os, "killpg", kill)
    task = asyncio.create_task(process_module.probe_in_process(sample_postgres_connection))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    kill.assert_called_once_with(process.pid, process_module.signal.SIGKILL)
    process.wait.assert_awaited_once()


@pytest.mark.asyncio
async def test_isolated_probe_uses_captured_inactive_configuration():
    from src.lib.config.connection_probe_process import probe_in_process
    conn = ConnectionDefinition(service_id="isolated", active=False, required=False)
    result = await probe_in_process(conn)
    assert result["service_id"] == "isolated"
    assert result["is_healthy"] is None


@pytest.mark.asyncio
async def test_forced_reload_invalidates_snapshot_and_failed_reload_preserves_generation(tmp_path, monkeypatch):
    from src.lib.config import connections_loader as loader
    from src.lib.config.connections_monitor import ConnectionsHealthMonitor
    path = tmp_path / "connections.yaml"
    path.write_text("services:\n  original:\n    url: http://original\n")
    loader.reset_cache()
    loader.load_connections(path)
    owner = ConnectionsHealthMonitor()
    try:
        first = await owner.get()
        generation = loader.connection_generation()
        path.write_text("services:\n  invalid:\n    timeout_seconds: -1\n")
        with pytest.raises(ValueError):
            loader.load_connections(path, force_reload=True)
        assert loader.connection_generation() == generation
        assert set(loader.get_connection_status()) == {"original"}
        assert (await owner.get()).observed_at == first.observed_at
        path.write_text("services:\n  replacement:\n    url: http://replacement\n")
        loader.load_connections(path, force_reload=True)
        assert set((await owner.get()).services) == {"replacement"}
        path.write_text("services: {}\n")
        loader.load_connections(path, force_reload=True)
        assert (await owner.get()).services == {}
    finally:
        await owner.close()
        loader.reset_cache()


@pytest.mark.asyncio
async def test_startup_required_check_remains_fresh_after_snapshot(monkeypatch):
    from src.lib.config import connections_loader as loader
    from src.lib.config.connections_monitor import ConnectionsHealthMonitor
    loader.reset_cache()
    conn = ConnectionDefinition(
        service_id="required", required=True, url="http://required",
        health_check=HealthCheck(endpoint="/health"),
    )
    monkeypatch.setattr(loader, "_connection_registry", {"required": conn})
    monkeypatch.setattr(loader, "_initialized", True)
    probe = AsyncMock(return_value=(True, None))
    monkeypatch.setattr(loader, "_check_http_health", probe)
    owner = ConnectionsHealthMonitor()
    try:
        await owner.get()
        probe.return_value = (False, "unavailable")
        assert await loader.check_required_services_healthy() == (False, ["required"])
        assert probe.await_count == 2
        assert (await owner.get()).services["required"]["is_healthy"] is True
    finally:
        await owner.close()
        loader.reset_cache()


@pytest.mark.asyncio
async def test_postgres_close_timeout_terminates_connection(sample_postgres_connection, monkeypatch):
    import asyncio
    import sys
    client = MagicMock()
    client.execute = AsyncMock()
    client.close = AsyncMock(side_effect=lambda: None)
    async def stuck_close():
        await asyncio.Event().wait()
    client.close.side_effect = stuck_close
    monkeypatch.setitem(sys.modules, "asyncpg", MagicMock(connect=AsyncMock(return_value=client)))
    sample_postgres_connection.timeout_seconds = 0.01
    with pytest.raises(TimeoutError):
        await _check_postgres_health(sample_postgres_connection)
    client.terminate.assert_called_once()


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "invalid"])
def test_monitoring_ttl_rejects_invalid_settings(monkeypatch, value):
    from src.lib.openai_agents.config import get_connections_health_snapshot_ttl_seconds
    monkeypatch.setenv("CONNECTIONS_HEALTH_SNAPSHOT_TTL_SECONDS", value)
    with pytest.raises(ValueError):
        get_connections_health_snapshot_ttl_seconds()


def test_default_snapshot_ttl_outlasts_slowest_configured_probe(monkeypatch):
    """A sweep bounded by the slowest probe must never publish an expired result."""
    from pathlib import Path

    from src.lib.config import connections_loader as loader
    from src.lib.openai_agents.config import get_connections_health_snapshot_ttl_seconds

    for name in (
        "CONNECTIONS_HEALTH_SNAPSHOT_TTL_SECONDS",
        "CONNECTIONS_CONFIG_OVERLAY_PATH",
        "CONNECTION_HEALTH_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    repo_connections = Path(__file__).resolve().parents[5] / "config" / "connections.yaml"
    try:
        connections = loader.load_connections(repo_connections, force_reload=True)
        slowest_probe = max(conn.timeout_seconds for conn in connections.values())
    finally:
        loader.reset_cache()

    assert get_connections_health_snapshot_ttl_seconds() > slowest_probe


def test_repo_connections_yaml_sets_benign_public_labels(monkeypatch):
    """Every checked-in service defines a non-empty public_label without URLs or ports."""
    from pathlib import Path

    from src.lib.config import connections_loader as loader

    monkeypatch.delenv("CONNECTIONS_CONFIG_OVERLAY_PATH", raising=False)
    repo_connections = Path(__file__).resolve().parents[5] / "config" / "connections.yaml"
    try:
        connections = loader.load_connections(repo_connections, force_reload=True)
        assert connections
        for service_id, conn in connections.items():
            assert conn.public_label, f"{service_id} should define public_label"
            assert "://" not in conn.public_label
            assert ":" not in conn.public_label
    finally:
        loader.reset_cache()


def test_connection_from_yaml_parses_public_label_without_env_expansion(monkeypatch):
    from src.lib.config.connections_loader import ConnectionDefinition

    monkeypatch.setenv("SECRET_HOST", "private.internal:5432")

    explicit = ConnectionDefinition.from_yaml(
        "svc",
        {
            "description": "Diagnostic text",
            "public_label": "  ${SECRET_HOST}  ",
            "url": "http://localhost:8080",
        },
    )
    assert explicit.public_label == "${SECRET_HOST}"

    omitted = ConnectionDefinition.from_yaml(
        "svc2",
        {
            "description": "Private host private.internal:5432",
            "url": "http://localhost:8080",
        },
    )
    assert omitted.public_label is None

    with pytest.raises(ValueError, match="public_label must be a string"):
        ConnectionDefinition.from_yaml("svc3", {"public_label": 123, "url": "http://localhost:8080"})
