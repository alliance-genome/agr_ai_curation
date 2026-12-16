"""Main FastAPI application for AI Curation Platform Backend."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import logging
import os
import urllib.error
import urllib.request

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

# Disable telemetry before any imports that might use it
os.environ['POSTHOG_DISABLED'] = 'true'  # Disable PostHog telemetry
os.environ['ANONYMIZED_TELEMETRY'] = 'False'  # Disable ChromaDB telemetry (capital F)

from src.api import documents, chunks, processing, settings, schema, health, chat, pdf_viewer, feedback, auth, users, agent_studio, agent_studio_custom, generic_profiles, logs, flows, flow_exports, files, maintenance, batch, pdf_jobs, curation_workspace, observability
from src.api.benchmark_sources import (
    install_benchmark_input_resolvers,
    router as benchmark_sources_router,
)
from src.api.benchmark_document_conversions import router as benchmark_document_conversions_router
from src.api.benchmark_jobs import router as benchmark_jobs_router
from src.api.benchmark_catalog import router as benchmark_catalog_router
from src.api.benchmark_flow_imports import router as benchmark_flow_imports_router
from src.api.benchmark_assistant import router as benchmark_assistant_router
from src.api.benchmark_onboarding import router as benchmark_onboarding_router
from src.schemas.benchmark_job_examples import install_openapi_examples as install_benchmark_openapi_examples
from src.api.admin import (
    connections_router as admin_connections_router,
    prompts_router as admin_prompts_router,
    public_connections_router,
)
from src.api.admin.costs import router as admin_costs_router
from auth_runtime.browser import install_session_refresh_middleware
from src.config import get_app_version, get_pdf_storage_path, get_secure_cookies
from src.lib.openai_agents.config import get_auth_session_cookie_max_age_seconds
from src.lib.logging_config import configure_logging, create_request_context_middleware
from src.lib.flow_transfer.config import validate_flow_transfer_config
from src.lib.database.postgres_connection_resolver import (
    get_postgres_connection_resolver,
)
from src.lib.observability.sentry import (
    SentryCorrelationScopeMiddleware,
    initialize_sentry_if_configured,
)
from src.lib.openai_agents.model_request_measurement import install_model_request_measurement
from src.lib.runtime_entrypoint import maybe_prepare_package_tool_environments_on_start
from src.lib.storage_permissions import ensure_writable_directory
from src.lib.weaviate_client.connection import WeaviateConnection, set_connection
from src.lib.weaviate_client.engine_version import (
    WeaviateEngineVersionMismatch,
    require_expected_engine_version,
)
from src.models.sql.database import SessionLocal

configure_logging()

logger = logging.getLogger(__name__)


def _document_chunk_vectorization_drift(collection_config, embedding_model: str):
    """Describe content-vector schema drift without mutating existing data."""

    vectorized_properties = []
    content_vectorizes_property_name = None
    for prop in getattr(collection_config, "properties", []) or []:
        vectorizer_config = getattr(prop, "vectorizer_config", None)
        if vectorizer_config is None:
            continue
        data_type = getattr(prop, "data_type", None)
        data_type_value = getattr(data_type, "value", data_type)
        if (
            data_type_value in {"text", "text[]"}
            and not getattr(vectorizer_config, "skip", False)
        ):
            vectorized_properties.append(prop.name)
        if prop.name == "content":
            content_vectorizes_property_name = bool(
                getattr(vectorizer_config, "vectorize_property_name", False)
            )

    configured_model = None
    collection_vectorizer = getattr(collection_config, "vectorizer_config", None)
    model_config = getattr(collection_vectorizer, "model", None)
    if isinstance(model_config, dict):
        configured_model = model_config.get("model")

    expected_properties = ["content"]
    drift = {
        "vectorized_properties": sorted(vectorized_properties),
        "expected_vectorized_properties": expected_properties,
        "content_vectorizes_property_name": content_vectorizes_property_name,
        "expected_content_vectorizes_property_name": False,
        "embedding_model": configured_model,
        "expected_embedding_model": embedding_model,
    }
    has_drift = (
        sorted(vectorized_properties) != expected_properties
        or content_vectorizes_property_name is not False
        or configured_model != embedding_model
    )
    return has_drift, drift


def _validate_pdf_extraction_timeout():
    """Validate PDF_EXTRACTION_TIMEOUT environment variable.

    PDF processing can take several minutes, so we require a minimum timeout
    of 300 seconds (5 minutes) to prevent premature failures.

    Raises:
        RuntimeError: If PDF_EXTRACTION_TIMEOUT is too low or invalid.
    """
    extraction_timeout = os.getenv('PDF_EXTRACTION_TIMEOUT', '30')
    try:
        timeout_int = int(extraction_timeout)
        min_timeout = 300  # 5 minutes minimum
        if timeout_int < min_timeout:
            error_msg = (
                f"PDF_EXTRACTION_TIMEOUT is set to {timeout_int} seconds, "
                f"but must be at least {min_timeout} seconds (5 minutes). "
                f"PDF processing can take several minutes, especially for complex documents. "
                f"Please update .env file: PDF_EXTRACTION_TIMEOUT=3600"
            )
            raise RuntimeError(error_msg)
        logger.info("PDF_EXTRACTION_TIMEOUT validated: %s seconds", timeout_int)
    except ValueError:
        raise RuntimeError(f"PDF_EXTRACTION_TIMEOUT must be an integer, got: {extraction_timeout}")


def _validate_embedding_env():
    """Validate required embedding/token preflight environment variables."""
    required_vars = [
        "EMBEDDING_MODEL",
        "EMBEDDING_TOKEN_PREFLIGHT_ENABLED",
        "EMBEDDING_MODEL_TOKEN_LIMIT",
        "EMBEDDING_TOKEN_SAFETY_MARGIN",
        "CONTENT_PREVIEW_CHARS",
    ]
    missing = [name for name in required_vars if not os.getenv(name)]
    if missing:
        raise RuntimeError(
            "Missing required embedding environment variables: "
            + ", ".join(sorted(missing))
        )

    preflight_raw = os.getenv("EMBEDDING_TOKEN_PREFLIGHT_ENABLED", "").lower()
    if preflight_raw not in {"1", "0", "true", "false", "yes", "no", "on", "off"}:
        raise RuntimeError(
            "EMBEDDING_TOKEN_PREFLIGHT_ENABLED must be true/false (or 1/0, yes/no, on/off)"
        )

    try:
        model_limit = int(os.getenv("EMBEDDING_MODEL_TOKEN_LIMIT", ""))
    except ValueError as exc:
        raise RuntimeError("EMBEDDING_MODEL_TOKEN_LIMIT must be an integer") from exc
    if model_limit <= 0:
        raise RuntimeError("EMBEDDING_MODEL_TOKEN_LIMIT must be > 0")

    try:
        safety_margin = int(os.getenv("EMBEDDING_TOKEN_SAFETY_MARGIN", ""))
    except ValueError as exc:
        raise RuntimeError("EMBEDDING_TOKEN_SAFETY_MARGIN must be an integer") from exc
    if safety_margin < 0:
        raise RuntimeError("EMBEDDING_TOKEN_SAFETY_MARGIN must be >= 0")
    if safety_margin >= model_limit:
        raise RuntimeError(
            "EMBEDDING_TOKEN_SAFETY_MARGIN must be less than EMBEDDING_MODEL_TOKEN_LIMIT"
        )

    try:
        preview_chars = int(os.getenv("CONTENT_PREVIEW_CHARS", ""))
    except ValueError as exc:
        raise RuntimeError("CONTENT_PREVIEW_CHARS must be an integer") from exc
    if preview_chars <= 0:
        raise RuntimeError("CONTENT_PREVIEW_CHARS must be > 0")

    logger.info("Embedding/token preflight environment variables validated")


async def initialize_weaviate_collections(connection: WeaviateConnection):
    """Create required Weaviate collections with multi-tenancy enabled.

    Idempotent initialization:
    - If collections don't exist: Create with multi-tenancy enabled
    - If collections exist without multi-tenancy: Fail and require explicit migration
    - If collections exist with multi-tenancy: Skip (preserve tenant data)
    """
    from src.lib.weaviate_client.collection_definitions import required_collection_definitions

    # Get the configured embedding model from settings (it's sync, not async)
    from src.lib.weaviate_client.settings import _current_config
    embedding_model = _current_config["embedding"]["modelName"]
    logger.info("Using embedding model from settings: %s", embedding_model)

    with connection.session() as client:
        # Get list of existing collections - list_all() returns strings in v4
        collections = client.collections.list_all()
        # In Weaviate v4, list_all() returns collection names as strings directly
        existing_names = collections if isinstance(collections, list) else [c for c in collections]

        required_collections = required_collection_definitions(embedding_model)

        # Check each collection and handle appropriately
        for collection_name, config in required_collections.items():
            if collection_name not in existing_names:
                # Collection doesn't exist - create with multi-tenancy
                logger.info("Creating collection with multi-tenancy: %s", collection_name)
                client.collections.create(name=collection_name, **config)
                logger.info("Collection %s created with multi-tenancy enabled", collection_name)
            else:
                # Collection exists - check if multi-tenancy is enabled
                collection = client.collections.get(collection_name)
                collection_config = collection.config.get()

                # Check if multi-tenancy is already enabled
                if collection_config.multi_tenancy_config and collection_config.multi_tenancy_config.enabled:
                    logger.info(
                        "Collection %s already has multi-tenancy enabled - skipping",
                        collection_name,
                    )
                    if collection_name == "DocumentChunk":
                        has_drift, drift = _document_chunk_vectorization_drift(
                            collection_config,
                            embedding_model,
                        )
                        if has_drift:
                            logger.warning(
                                "DocumentChunk vectorization schema drift detected; "
                                "preserving data and requiring an explicit reindex",
                                extra={
                                    "operation": "weaviate_schema_drift",
                                    "schema_drift": drift,
                                },
                            )
                else:
                    # ALL-819 removed the legacy startup drop/recreate migration;
                    # collection upgrades must run as an explicit backed-up migration.
                    raise RuntimeError(
                        f"Collection {collection_name} exists without multi-tenancy. "
                        "Automatic migration is disabled to protect existing data. "
                        "Back up and export the collection, delete it in an "
                        "operator-controlled maintenance window, restart the backend "
                        "to recreate it with multi-tenancy, then reimport and re-embed "
                        "the data with the correct tenant assignments. Follow "
                        "docs/developer/guides/WEAVIATE_BACKUPS.md#legacy-"
                        "non-multitenant-collection-migration."
                    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Handle application startup and shutdown events."""
    logger.info("Starting up Weaviate Control Panel API...")

    # Validate critical environment variables
    try:
        from src.lib.openai_agents.config import (
            get_model_retry_backoff,
            validate_document_main_converted_text_limit,
            validate_document_source_wait_settings,
            validate_validation_fast_path_settings,
            validate_validation_review_quick_check_settings,
        )

        get_model_retry_backoff()
        validate_validation_review_quick_check_settings()
        validate_validation_fast_path_settings()
        validate_document_source_wait_settings()
        validate_document_main_converted_text_limit()
        validate_flow_transfer_config()
        _validate_pdf_extraction_timeout()
        _validate_embedding_env()
    except RuntimeError as e:
        logger.error("FATAL: %s", e)
        raise

    # Validate LLM provider/model contracts before runtime initialization.
    # This catches model/provider config drift at startup with clear errors.
    try:
        from src.lib.config.provider_validation import (
            get_provider_validation_strict_mode,
            validate_and_cache_provider_runtime_contracts,
        )

        llm_strict_mode = get_provider_validation_strict_mode()
        llm_report = validate_and_cache_provider_runtime_contracts(
            strict_mode=llm_strict_mode,
        )
        logger.info(
            "LLM provider validation passed (status=%s strict_mode=%s providers=%s models=%s)",
            llm_report.get("status"),
            llm_report.get("strict_mode"),
            llm_report.get("summary", {}).get("provider_count"),
            llm_report.get("summary", {}).get("model_count"),
        )
    except RuntimeError as e:
        logger.error("FATAL: %s", e)
        logger.error(
            "Set LLM_PROVIDER_STRICT_MODE=false to downgrade missing-key checks to warnings"
        )
        raise
    except Exception as e:
        logger.error("FATAL: Unexpected provider validation error: %s", e)
        raise

    # Deployment model settings (.env) must name catalog models and levels,
    # like the unknown-model gate for active agents below.
    try:
        from src.lib.config.model_env_validation import validate_model_env

        validate_model_env()
        logger.info("Model environment settings validated against the model catalog")
    except RuntimeError as e:
        logger.error("FATAL: %s", e)
        raise

    # Validate hosted tool-search namespaces and loading policies (ALL-1280).
    try:
        from src.lib.openai_agents.tool_surface import validate_tool_surface_configuration

        tool_surface_report = validate_tool_surface_configuration()
        logger.info(
            "Tool surface configuration validated (namespaces=%s namespaced_tools=%s policies=%s)",
            tool_surface_report["namespace_count"],
            tool_surface_report["namespaced_tool_count"],
            tool_surface_report["policies"],
        )
    except Exception as e:
        logger.error("FATAL: %s", e)
        raise

    try:
        prewarmed = maybe_prepare_package_tool_environments_on_start()
        if prewarmed:
            logger.info("Package tool environments prepared during app startup")
    except Exception as e:
        logger.error("FATAL: Failed to prepare package tool environments: %s", e)
        raise

    try:
        # Get Weaviate connection details from environment
        weaviate_host = os.getenv("WEAVIATE_HOST", "localhost")
        weaviate_port = os.getenv("WEAVIATE_PORT", "8080")
        weaviate_scheme = os.getenv("WEAVIATE_SCHEME", "http")
        weaviate_api_key = os.getenv("WEAVIATE_API_KEY") or None
        weaviate_url = f"{weaviate_scheme}://{weaviate_host}:{weaviate_port}"

        logger.info("Connecting to Weaviate at %s...", weaviate_url)
        connection = WeaviateConnection(url=weaviate_url, api_key=weaviate_api_key)
        await connection.connect_to_weaviate()
        logger.info("Successfully connected to Weaviate")

        # Simple health check - try to list collections
        try:
            with connection.session() as client:
                collections = client.collections.list_all()
                logger.info("Weaviate health check passed - found %s collections", len(collections))
        except Exception as health_error:
            logger.error("WEAVIATE HEALTH CHECK FAILED: %s", health_error)
            logger.error("Cannot start without Weaviate connection!")
            raise RuntimeError("Weaviate is not accessible - check if container is running") from health_error

        # Refuse an engine version other than the pinned one (raises WeaviateEngineVersionMismatch).
        with connection.session() as client:
            engine_version = require_expected_engine_version(client)
        logger.info("Weaviate engine version %s matches WEAVIATE_EXPECTED_VERSION", engine_version)

        # Set the global connection for other modules to use
        set_connection(connection)

        # Initialize required collections
        await initialize_weaviate_collections(connection)
        logger.info("Successfully initialized Weaviate collections")

        # Sync prompts from YAML to database (YAML is source of truth)
        # This must run BEFORE cache initialization
        from src.lib.config.prompt_loader import load_prompts
        from src.lib.prompts.cache import initialize as init_prompt_cache
        db = SessionLocal()
        try:
            # Load prompts from YAML files into database
            counts = load_prompts(db=db)
            if counts.get("skipped"):
                logger.debug("Prompt loader already initialized")
            else:
                logger.info(
                    "Prompts synced from YAML: %s base, %s group rules",
                    counts["base_prompts"],
                    counts["group_rules"],
                )

            from src.lib.agent_studio.system_agent_sync import sync_system_agents
            agent_sync_counts = sync_system_agents(db=db)
            logger.info(
                "System agents synced from YAML: discovered=%s inserted=%s updated=%s reactivated=%s deactivated=%s",
                agent_sync_counts["discovered"],
                agent_sync_counts["inserted"],
                agent_sync_counts["updated"],
                agent_sync_counts["reactivated"],
                agent_sync_counts["deactivated"],
            )

            # Initialize prompt cache from database
            init_prompt_cache(db)
            logger.info("Prompt cache initialized")

            # Load group definitions from config/groups.yaml
            # This must run after prompts so group rules can be resolved
            from src.lib.config.groups_loader import load_groups
            groups = load_groups()
            logger.info("Group definitions loaded: %s groups", len(groups))

            # Fail fast if any active agent references an unknown structured-output schema.
            from src.lib.agent_studio.catalog_service import validate_active_agent_output_schemas
            validate_active_agent_output_schemas(db)
            logger.info("Agent output schema validation passed")

            # Validate unified agent runtime contracts (model/tool/template integrity).
            # Strict mode is opt-in by default for safe rollout during data backfill.
            from src.lib.agent_studio.runtime_validation import (
                get_agent_runtime_validation_strict_mode,
                validate_and_cache_agent_runtime_contracts,
            )

            agent_strict_mode = get_agent_runtime_validation_strict_mode()
            agent_report = validate_and_cache_agent_runtime_contracts(
                strict_mode=agent_strict_mode,
                log=logger,
                sanitize_error_message=True,
            )
            logger.info(
                "Agent runtime validation passed (status=%s strict_mode=%s agents=%s errors=%s warnings=%s)",
                agent_report.get("status"),
                agent_report.get("strict_mode"),
                agent_report.get("summary", {}).get("agent_count"),
                len(agent_report.get("errors", [])),
                len(agent_report.get("warnings", [])),
            )
        except Exception as e:
            logger.error("FATAL: Failed to initialize prompts/groups/agent runtime validation: %s", e)
            logger.error(
                "Set AGENT_RUNTIME_STRICT_MODE=false to downgrade critical template-tool drift checks to warnings"
            )
            db.rollback()  # Rollback any partial changes on failure
            raise  # Re-raise to prevent app startup
        finally:
            db.close()

        # Load connection definitions from config/connections.yaml
        # This enables health checking and connection status tracking
        #
        # HEALTH_CHECK_STRICT_MODE controls behavior:
        # - true (default): Config parse errors and unhealthy required services are fatal
        # - false: Config errors are warnings, health checks are advisory
        strict_mode = os.environ.get("HEALTH_CHECK_STRICT_MODE", "true").lower() != "false"

        try:
            from src.lib.config.connections_loader import (
                load_connections,
                check_required_services_healthy,
                get_required_connections,
                get_optional_connections,
            )
            connections = load_connections()
            logger.info("Connection definitions loaded: %s services", len(connections))

            # Check health of required services
            required_services = get_required_connections()
            optional_services = get_optional_connections()
            logger.info("Required services: %s", [s.service_id for s in required_services])
            logger.info("Optional services: %s", [s.service_id for s in optional_services])
            if any(service.service_id == "reranker" for service in required_services):
                logger.info("Reranker startup health check is enforced by current connection requirements")
            elif any(service.service_id == "reranker" for service in optional_services):
                logger.info("Reranker startup health check is advisory under current connection requirements")
            if any(service.service_id == "bedrock_reranker" for service in required_services):
                logger.info("Bedrock reranker startup health check is enforced by current connection requirements")
            elif any(service.service_id == "bedrock_reranker" for service in optional_services):
                logger.info("Bedrock reranker startup health check is advisory under current connection requirements")
            if any(service.service_id == "gemini_reranker" for service in required_services):
                logger.info("Gemini reranker startup health check is enforced by current connection requirements")
            elif any(service.service_id == "gemini_reranker" for service in optional_services):
                logger.info("Gemini reranker startup health check is advisory under current connection requirements")

            if strict_mode:
                from src.lib.bedrock_reranker import validate_rerank_provider_configuration

                validate_rerank_provider_configuration()
            if strict_mode and required_services:
                logger.info("Checking required service health (HEALTH_CHECK_STRICT_MODE=true)...")
                try:
                    all_healthy, failed_services = await check_required_services_healthy()

                    if not all_healthy:
                        error_msg = f"Required services are unhealthy: {failed_services}"
                        logger.error("FATAL: %s", error_msg)
                        logger.error("Set HEALTH_CHECK_STRICT_MODE=false to bypass (not recommended for production)")
                        raise RuntimeError(error_msg)

                    logger.info("All required services are healthy")
                except RuntimeError:
                    raise  # Re-raise health check failures
                except Exception as e:
                    # Unexpected errors during health check should also block startup
                    raise RuntimeError(f"Health check failed unexpectedly: {e}") from e
            elif required_services:
                logger.warning("HEALTH_CHECK_STRICT_MODE=false - skipping required service health enforcement")
                logger.warning("   This is not recommended for production deployments")

        except FileNotFoundError as e:
            # Config file not found - this is optional, always continue
            logger.warning("Connections config not found (optional): %s", e)
        except RuntimeError:
            raise  # Re-raise startup failures (health check failures, etc.)
        except Exception as e:
            # Config file exists but failed to load (parse error, etc.)
            if strict_mode:
                logger.error("FATAL: Failed to load connections config: %s", e)
                logger.error("Set HEALTH_CHECK_STRICT_MODE=false to bypass (not recommended for production)")
                raise RuntimeError(f"Connections config load failed: {e}") from e
            else:
                logger.warning("Failed to load connections config (non-fatal): %s", e)

        # Initialize Langfuse observability
        try:
            from src.lib.openai_agents.langfuse_client import initialize_langfuse, is_langfuse_configured
            if is_langfuse_configured():
                langfuse_client = initialize_langfuse()
                if langfuse_client:
                    logger.info("Langfuse observability initialized")
            else:
                logger.info("Langfuse not configured - running without observability")
        except ImportError as e:
            logger.warning("Langfuse package not available: %s", e)
        except Exception as e:
            logger.warning("Langfuse initialization failed (non-fatal): %s", e)

    except WeaviateEngineVersionMismatch as e:
        # One line, the named mismatch, so it is the last error an operator sees.
        logger.error("CRITICAL: %s", e)
        raise
    except Exception as e:
        logger.error("CRITICAL: Failed to initialize Weaviate: %s", e)
        logger.error("The application cannot start without Weaviate database connection!")
        raise  # Fail fast - don't start if DB isn't ready

    from src.lib.batch.processor import reopen_batch_paper_pool
    from src.lib.batch.recovery import schedule_startup_batch_recovery
    from src.lib.domain_packs.validator_dispatch import reopen_extraction_validator_pool

    reopen_batch_paper_pool()
    reopen_extraction_validator_pool()
    recovered_batch_count = schedule_startup_batch_recovery()
    logger.info("Batch recovery startup scan dispatched %d batch(es)", recovered_batch_count)

    from src.lib.benchmarks.document_conversions import reconcile_stale_conversions

    reconcile_stale_conversions()

    from src.lib.curation_workspace.submission_attempt_cleanup import (
        schedule_submission_attempt_cleanup,
        stop_submission_attempt_cleanup,
    )

    from src.lib.pdf_jobs.recovery import schedule_pdf_job_recovery, stop_pdf_job_recovery

    schedule_pdf_job_recovery()
    schedule_submission_attempt_cleanup()
    logger.info("Submission attempt retention cleanup scheduled")

    from src.lib.config.connections_monitor import ConnectionsHealthMonitor
    from src.lib.observability.loop_monitor import MainLoopLagMonitor

    from src.lib.curation_workspace import review_worker
    review_worker.start()

    from src.lib.agent_studio.suggestion_service import check_prompt_suggestion_sns_config_at_startup
    check_prompt_suggestion_sns_config_at_startup()

    app.state.connections_health_monitor = ConnectionsHealthMonitor()
    app.state.main_loop_lag_monitor = MainLoopLagMonitor()
    app.state.main_loop_lag_monitor.start()
    try:
        yield
    finally:
        from src.lib.agent_studio.catalog_service import close_package_tool_runner
        from src.lib.batch.processor import shutdown_batch_paper_pool
        from src.lib.domain_packs.validator_dispatch import shutdown_extraction_validator_pool

        try:
            await app.state.main_loop_lag_monitor.close()
            # Stop and join active parallel batches before tearing down shared
            # validator/tool pools or closing Weaviate.
            await asyncio.to_thread(shutdown_batch_paper_pool)
            await review_worker.stop()
            await app.state.connections_health_monitor.close()
            from src.lib.document_sources.supplement_wait import stop_supplement_stages

            # Supplement waits end with the process; their jobs stay active for the
            # stale sweep, and their papers (already completed) stay usable.
            await stop_supplement_stages()
            await stop_pdf_job_recovery()
            await stop_submission_attempt_cleanup()
            from src.lib.pipeline.text_cleanup import shutdown_text_cleanup

            # Waits for a running text clean-up without blocking the loop.
            await asyncio.to_thread(shutdown_text_cleanup)
        finally:
            await asyncio.to_thread(shutdown_batch_paper_pool)
            await asyncio.to_thread(shutdown_extraction_validator_pool)
            await asyncio.to_thread(close_package_tool_runner)
        logger.info("Shutting down Weaviate Control Panel API...")
        try:
            await connection.close()
        except Exception as e:
            logger.error("Error during shutdown: %s", e)


async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """Convert Pydantic 422 validation errors to 400 with ErrorResponse shape.

    This ensures the feedback API contract matches the specification, which expects
    400 with status/error/details fields, not FastAPI's default 422 response.

    Only applies to /api/feedback endpoints - other endpoints still get 422.
    """
    # Only apply custom error format to feedback endpoints
    if request.url.path.startswith("/api/feedback"):
        # Extract validation errors from Pydantic
        details = []
        for error in exc.errors():
            field = ".".join(str(loc) for loc in error["loc"] if loc != "body")
            message = error["msg"]
            details.append({"field": field, "message": message})

        # Return 400 with contract-compliant ErrorResponse shape
        return JSONResponse(
            status_code=400,
            content={
                "status": "error",
                "error": "Validation error",
                "details": details,
            },
        )

    # For other endpoints, use FastAPI's default 422 response
    # Sanitize errors to ensure JSON serialization (ctx may contain ValueError objects)
    sanitized_errors = []
    for error in exc.errors():
        sanitized_error = {
            "type": error.get("type"),
            "loc": error.get("loc"),
            "msg": error.get("msg"),
        }
        # Convert ctx.error to string if present (avoid ValueError serialization issues)
        if "ctx" in error and error["ctx"]:
            ctx = error["ctx"]
            if "error" in ctx and isinstance(ctx["error"], Exception):
                sanitized_error["ctx"] = {"error": str(ctx["error"])}
            else:
                sanitized_error["ctx"] = ctx
        sanitized_errors.append(sanitized_error)

    return JSONResponse(
        status_code=422,
        content={"detail": sanitized_errors},
    )


async def root():
    """Root endpoint."""
    return {
        "service": "AI Curation Platform API",
        "version": get_app_version(),
        "docs": "/docs",
        "health": "/health",
        "deep_health": "/health/deep",
    }


def _build_liveness_health_status() -> dict[str, object]:
    """Return a cheap liveness payload safe for high-frequency probing."""
    return {
        "status": "healthy",
        "service": "AI Curation Platform API",
        "version": get_app_version(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "checks": {
            "app": "running",
        },
        "openai_key_configured": bool(os.getenv("OPENAI_API_KEY")),
    }


async def health_check():
    """Cheap liveness endpoint for Docker and load-balancer probes."""
    return _build_liveness_health_status()


def _env_flag_enabled(name: str, default: str = "false") -> bool:
    """Return true when an environment flag is enabled."""
    return os.getenv(name, default).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _check_database_connection(
    label: str,
    url: str | None,
    *,
    required: bool,
) -> dict[str, object]:
    """Check a configured SQLAlchemy database URL without exposing the URL."""
    if not url:
        return {
            "status": "missing" if required else "not_configured",
            "required": required,
        }

    try:
        from sqlalchemy import create_engine, text
        from sqlalchemy.pool import NullPool

        engine = create_engine(
            url,
            pool_pre_ping=True,
            connect_args={"connect_timeout": 3},
            poolclass=NullPool,
        )
        try:
            with engine.connect() as connection:
                connection.execute(text("select 1"))
        finally:
            engine.dispose()
        return {
            "status": "connected",
            "required": required,
        }
    except Exception as e:
        logger.warning("%s readiness check failed: %s", label, type(e).__name__)
        return {
            "status": "disconnected",
            "required": required,
            "error_type": type(e).__name__,
        }


def _check_database_url(label: str, env_name: str, *, required: bool) -> dict[str, object]:
    """Resolve an environment URL and check its database connection."""
    return _check_database_connection(
        label,
        os.getenv(env_name),
        required=required,
    )


def _check_curation_database(*, required: bool) -> dict[str, object]:
    """Check curation readiness through the canonical PostgreSQL resolver."""
    try:
        url = get_postgres_connection_resolver(
            "curation_db"
        ).get_connection_url()
    except Exception as exc:
        logger.warning(
            "Curation database readiness resolution failed: %s",
            type(exc).__name__,
        )
        return {
            "status": "invalid_config",
            "required": required,
            "error_type": type(exc).__name__,
        }

    return _check_database_connection(
        "Curation database",
        url,
        required=required,
    )


def _check_elasticsearch(*, required: bool) -> dict[str, object]:
    """Check that the configured literature search index accepts a real query."""
    host = os.getenv("ELASTICSEARCH_HOST")
    if not host:
        return {
            "status": "missing" if required else "not_configured",
            "required": required,
        }

    scheme = os.getenv("ELASTICSEARCH_SCHEME")
    index = os.getenv("ELASTICSEARCH_INDEX")
    if scheme not in {"http", "https"}:
        return {
            "status": "invalid_config",
            "required": required,
            "error_type": "InvalidScheme",
        }
    if not index:
        return {
            "status": "invalid_config",
            "required": required,
            "error_type": "MissingIndex",
        }

    port_raw = os.getenv("ELASTICSEARCH_PORT", "443")
    try:
        port = int(port_raw)
    except ValueError:
        return {
            "status": "invalid_config",
            "required": required,
            "error_type": "InvalidPort",
        }

    try:
        query = json.dumps({"query": {"match_all": {}}, "size": 0}).encode("utf-8")
        request = urllib.request.Request(
            f"{scheme}://{host}:{port}/{index}/_search",
            data=query,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            response.read(1)
        return {
            "status": "connected",
            "required": required,
        }
    except (OSError, urllib.error.URLError, urllib.error.HTTPError) as e:
        logger.warning("Literature search readiness check failed: %s", type(e).__name__)
        return {
            "status": "disconnected",
            "required": required,
            "error_type": type(e).__name__,
        }


def _service_ready(service_status: dict[str, object]) -> bool:
    """Return whether an individual readiness service is acceptable."""
    status = service_status.get("status")
    if status == "connected":
        return True
    if status == "not_configured" and not service_status.get("required"):
        return True
    return False


def readiness_check():
    """Strict readiness endpoint for Docker validation stacks."""
    require_external_validation_deps = _env_flag_enabled(
        "HEALTH_CHECK_REQUIRE_EXTERNAL_VALIDATION_DEPS",
    )
    require_literature_db = _env_flag_enabled("HEALTH_CHECK_REQUIRE_LITERATURE_DB")
    services = {
        "app": {"status": "running", "required": True},
        "curation_db": _check_curation_database(
            required=require_external_validation_deps,
        ),
        "literature_db": _check_database_url(
            "Literature database",
            "LITERATURE_DB_URL",
            required=require_literature_db,
        ),
        "literature_search": _check_elasticsearch(
            required=require_external_validation_deps,
        ),
    }
    ready = all(
        service == "app" or _service_ready(status)
        for service, status in services.items()
    )
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "status": "healthy" if ready else "unhealthy",
            "ready": ready,
            "service": "AI Curation Platform API",
            "version": get_app_version(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "checks": {
                "app": "running",
                "external_validation_dependencies_required": require_external_validation_deps,
                "literature_db_required": require_literature_db,
            },
            "services": services,
        },
    )


async def deep_health_check():
    """Comprehensive dependency health check endpoint."""
    health_status = {
        "status": "healthy",
        "services": {
            "app": "running",
            "openai_key_configured": bool(os.getenv("OPENAI_API_KEY")),
        }
    }

    # Check Weaviate connectivity
    try:
        from src.lib.weaviate_client.connection import get_connection
        connection = get_connection()
        # Actually test the connection
        with connection.session() as client:
            client.collections.list_all()
            health_status["services"]["weaviate"] = "connected"
    except Exception:
        health_status["services"]["weaviate"] = "disconnected"
        health_status["status"] = "degraded"

    # Check curation database connectivity via resolver
    try:
        from src.lib.database.curation_resolver import get_curation_resolver
        curation_health = get_curation_resolver().get_health_status()
        health_status["services"]["curation_db"] = curation_health["status"]
        if curation_health["status"] not in ("connected", "not_configured"):
            health_status["status"] = "degraded"
    except Exception as e:
        logger.error("Curation database health check failed: %s", e)
        health_status["services"]["curation_db"] = "disconnected"
        health_status["status"] = "degraded"

    # Check Redis connectivity (used for cross-worker stream cancellation)
    try:
        from src.lib.redis_client import get_redis
        redis_client = await get_redis()
        await redis_client.ping()
        health_status["services"]["redis"] = "connected"
    except Exception as e:
        logger.error("Redis health check failed: %s", e)
        health_status["services"]["redis"] = "disconnected"
        health_status["status"] = "degraded"

    return health_status


def create_app() -> FastAPI:
    """Create a FastAPI application instance."""
    # Every model request in this process is measured and checked against
    # known provider field limits, independent of router import order (ALL-1279).
    install_model_request_measurement()
    initialize_sentry_if_configured()

    application = FastAPI(
        title="AI Curation Platform API",
        description="Unified API for AI Chat (OpenAI Agents SDK) and Weaviate Control Panel",
        version="2.0.0",
        lifespan=lifespan,
    )

    application.add_exception_handler(
        RequestValidationError,
        validation_exception_handler,  # pyright: ignore[reportArgumentType]
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=os.getenv(
            "CORS_ALLOWED_ORIGINS",
            "http://localhost:3000,http://localhost:5173",
        ).split(","),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    create_request_context_middleware(application)
    application.add_middleware(SentryCorrelationScopeMiddleware)
    install_session_refresh_middleware(
        application,
        get_secure_cookies_fn=get_secure_cookies,
        get_session_max_age_fn=get_auth_session_cookie_max_age_seconds,
    )
    install_benchmark_input_resolvers(application)

    application.include_router(auth.router, tags=["Authentication"])
    application.include_router(users.router, tags=["Users"])
    application.include_router(chat.router, tags=["Chat"])
    application.include_router(feedback.router, tags=["Feedback"])
    application.include_router(maintenance.router, tags=["Maintenance"])
    application.include_router(observability.router, tags=["Observability"])
    application.include_router(agent_studio.router, tags=["Agent Studio"])
    application.include_router(agent_studio_custom.router, tags=["Agent Studio"])
    application.include_router(generic_profiles.router, tags=["Agent Studio"])
    application.include_router(flows.router, tags=["Flows"])
    application.include_router(flow_exports.router)
    application.include_router(batch.router, tags=["Batches"])
    application.include_router(batch.flow_validation_router, tags=["Batches"])
    application.include_router(files.router, tags=["Files"])
    application.include_router(curation_workspace.router, tags=["Curation Workspace"])
    application.include_router(documents.router, tags=["Documents"])
    application.include_router(pdf_jobs.router, tags=["PDF Jobs"])
    application.include_router(chunks.router, tags=["Chunks"])
    application.include_router(processing.router, tags=["Processing"])
    application.include_router(settings.router, tags=["Settings"])
    application.include_router(schema.router, tags=["Schema"])
    application.include_router(health.router, tags=["Health"])
    application.include_router(public_connections_router)
    application.include_router(pdf_viewer.router, tags=["PDF Viewer"])
    application.include_router(logs.router, prefix="/api", tags=["Logs"])
    application.include_router(admin_prompts_router, tags=["Admin - Prompts"])
    application.include_router(admin_connections_router, tags=["Admin - Health"])
    application.include_router(admin_costs_router)
    application.include_router(benchmark_sources_router)
    application.include_router(benchmark_document_conversions_router)
    application.include_router(benchmark_jobs_router)
    application.include_router(benchmark_catalog_router)
    application.include_router(benchmark_flow_imports_router)
    application.include_router(benchmark_assistant_router)
    application.include_router(benchmark_onboarding_router)
    install_benchmark_openapi_examples(application)

    ensure_writable_directory(get_pdf_storage_path())

    application.add_api_route("/", root, methods=["GET"])
    application.add_api_route("/health", health_check, methods=["GET"])
    application.add_api_route("/health/live", health_check, methods=["GET"])
    application.add_api_route("/health/ready", readiness_check, methods=["GET"])
    application.add_api_route("/health/deep", deep_health_check, methods=["GET"])
    return application


app = create_app()
