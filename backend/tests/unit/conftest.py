"""Shared unit-test fixtures."""

import httpx
import pytest


@pytest.fixture
def nonhistorical_flow_papers(monkeypatch):
    """The synthetic papers in these formatter and flow tests have no historical pages."""
    monkeypatch.setattr(
        "src.lib.flows.output_projection.owned_historical_text_papers",
        lambda db, document_ids, user_id: set(),
    )


@pytest.fixture
def isolated_agent_history(monkeypatch, tmp_path):
    """Keep real history/projection behavior without an external unit-test DB."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from src.lib.openai_agents.run_history import HistoryStore
    from src.models.sql.agent_run_history import AgentHistoryEvent, AgentHistoryPayload

    engine = create_engine(f"sqlite:///{tmp_path / 'agent-history.sqlite'}")
    AgentHistoryPayload.__table__.create(engine)
    AgentHistoryEvent.__table__.create(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    original_init = HistoryStore.__init__

    def initialize_store(store):
        original_init(store, session_factory=session_factory)

    monkeypatch.setattr(HistoryStore, "__init__", initialize_store)
    try:
        yield session_factory
    finally:
        engine.dispose()


class _FakeAsyncClient:
    def __init__(self, *, response=None, exc=None, capture=None, timeout=None):
        self._response = response
        self._exc = exc
        self._capture = capture if capture is not None else {}
        self._capture["timeout"] = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url, params=None):
        self._capture["url"] = url
        self._capture["params"] = params
        if self._exc is not None:
            raise self._exc
        return self._response


@pytest.fixture
def loki_response():
    def _build(target_module, payload, *, status_code=200):
        request = httpx.Request(
            "GET",
            f"{target_module.DEFAULT_LOKI_URL}{target_module.LOKI_QUERY_RANGE_PATH}",
        )
        return httpx.Response(status_code, json=payload, request=request)

    return _build


@pytest.fixture
def patch_loki_async_client(monkeypatch):
    def _patch(target_module, *, response=None, exc=None, capture=None):
        monkeypatch.setattr(
            target_module.httpx,
            "AsyncClient",
            lambda timeout=None: _FakeAsyncClient(
                response=response,
                exc=exc,
                capture=capture,
                timeout=timeout,
            ),
        )

    return _patch


@pytest.fixture
def registered_policy_db(tmp_path, monkeypatch):
    """Seed the real binding policy-key lookup for tests that resolve SDK tools."""
    from types import SimpleNamespace
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    from src.lib.agent_studio import tool_policy_service
    from src.lib.config.tool_policy_defaults_loader import load_tool_policy_defaults

    engine = create_engine(f"sqlite:///{tmp_path / 'tool-policies.sqlite'}")
    sessions = sessionmaker(bind=engine)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE tool_policies (tool_key TEXT PRIMARY KEY)"))
        connection.execute(
            text("INSERT INTO tool_policies (tool_key) VALUES (:key)"),
            [{"key": key} for key in load_tool_policy_defaults()],
        )
    monkeypatch.setattr(tool_policy_service, "database", SimpleNamespace(SessionLocal=sessions))
    try:
        yield sessions
    finally:
        engine.dispose()
