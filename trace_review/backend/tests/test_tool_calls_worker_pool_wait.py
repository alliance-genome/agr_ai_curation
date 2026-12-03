import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.analyzers.tool_calls import ToolCallAnalyzer
from src.api import auth, claude
from src.services.cache_manager import CacheManager


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_ms", [250.5, 0.0, None])
async def test_worker_pool_wait_in_tool_call_summary(wait_ms):
    metadata = {"tool_call_id": "call-1"}
    if wait_ms is not None:
        metadata["worker_pool_wait_ms"] = wait_ms
    observation = {
        "type": "TOOL",
        "id": "observation-1",
        "name": "package_tool",
        "startTime": "2026-12-01T00:00:00Z",
        "endTime": "2026-12-01T00:00:01Z",
        "metadata": metadata,
    }
    analyzed = ToolCallAnalyzer.extract_tool_calls([observation])
    (call,) = analyzed["tool_calls"]
    assert call.get("worker_pool_wait_ms") == wait_ms

    app = FastAPI()
    app.include_router(claude.router)
    app.dependency_overrides[auth._get_user_from_cookie_impl] = lambda: {"sub": "owner"}
    cache_manager = CacheManager(ttl_hours=1)
    cache_manager.set(
        "trace-1",
        {
            "source": "local",
            "raw_trace": {"userId": "owner"},
            "analyzer_schema_version": claude.EXTRACTION_TIMELINE_ANALYZER_SCHEMA_VERSION,
            "analysis": {"tool_calls": analyzed},
        },
        source="local",
    )
    app.state.cache_manager = cache_manager
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/trace-1/tool_calls/summary")
    assert response.status_code == 200
    (summary,) = response.json()["data"]["tool_calls"]
    assert summary["call_id"] == "call-1"
    assert summary["duration"] == "1.00s"
    assert summary.get("worker_pool_wait_ms") == wait_ms
