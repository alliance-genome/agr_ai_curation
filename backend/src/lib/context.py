"""Context variables for request-scoped data.

This module provides context variables for tracking request-scoped data
across async boundaries. These are set by API endpoints and accessed by
tools during agent execution.

Usage:
    # In API endpoint (chat.py, executor.py):
    set_current_session_id(session_id)
    set_current_user_id(user_id)

    # In runner.py when trace is created:
    set_current_trace_id(trace_id)

    # In tools (file_output_tools.py):
    trace_id = get_current_trace_id()
    session_id = get_current_session_id()
    curator_id = get_current_user_id()

Note: These use contextvars which are properly isolated per async task.
Each request gets its own set of context variables.
"""

from contextvars import ContextVar, Token
from contextlib import contextmanager
from typing import Any, Optional

# Context variables set by API layer at start of each request
_current_trace_id: ContextVar[Optional[str]] = ContextVar('trace_id', default=None)
_current_session_id: ContextVar[Optional[str]] = ContextVar('session_id', default=None)
_current_user_id: ContextVar[Optional[str]] = ContextVar('user_id', default=None)
_current_active_groups: ContextVar[tuple[str, ...]] = ContextVar("active_groups", default=())
_current_output_filename_stem: ContextVar[Optional[str]] = ContextVar(
    'output_filename_stem',
    default=None,
)
_current_flow_output_attachment: ContextVar[Optional[dict[str, Any]]] = ContextVar(
    'flow_output_attachment',
    default=None,
)
# RunConfig for the current request (carries trace metadata and, on chat paths, the
# per-request warm websocket provider). Flow helpers may clone it onto step-owned
# providers so each step has an explicit transport lifecycle.
_current_run_config: ContextVar[Optional[Any]] = ContextVar('run_config', default=None)


def set_current_trace_id(trace_id: str) -> None:
    """Set the current Langfuse trace ID.

    Called by runner.py when the Langfuse trace is created.

    Args:
        trace_id: Langfuse trace ID for the current request
    """
    _current_trace_id.set(trace_id)


def get_current_trace_id() -> Optional[str]:
    """Get the current Langfuse trace ID.

    Returns:
        The trace ID if set, None otherwise
    """
    return _current_trace_id.get()


def set_current_session_id(session_id: str) -> None:
    """Set the current chat session ID.

    Called by chat.py and flows/executor.py at request start.

    Args:
        session_id: UUID session identifier
    """
    _current_session_id.set(session_id)


def get_current_session_id() -> Optional[str]:
    """Get the current chat session ID.

    Returns:
        The session ID if set, None otherwise
    """
    return _current_session_id.get()


def set_current_user_id(user_id: str) -> None:
    """Set the current user/curator ID.

    Called by chat.py and flows/executor.py at request start.
    This is typically the Cognito sub claim.

    Args:
        user_id: User identifier (Cognito sub claim)
    """
    _current_user_id.set(user_id)


def get_current_user_id() -> Optional[str]:
    """Get the current user/curator ID.

    Returns:
        The user ID if set, None otherwise
    """
    return _current_user_id.get()


def set_current_active_groups(groups: tuple[str, ...]) -> Token[tuple[str, ...]]:
    return _current_active_groups.set(groups)


def get_current_active_groups() -> tuple[str, ...]:
    """Canonical group IDs from the authenticated caller of this tool run."""
    return _current_active_groups.get()


def reset_current_active_groups(token: Token[tuple[str, ...]]) -> None:
    _current_active_groups.reset(token)


def set_current_output_filename_stem(
    filename_stem: Optional[str],
) -> Token[Optional[str]]:
    """Set the current flow-resolved filename stem override for file-output tools."""

    return _current_output_filename_stem.set(filename_stem)


def get_current_output_filename_stem() -> Optional[str]:
    """Get the current flow-resolved filename stem override for file-output tools."""

    return _current_output_filename_stem.get()


def reset_current_output_filename_stem(token: Token[Optional[str]]) -> None:
    """Reset the filename stem override using the token returned by set_current_output_filename_stem()."""

    _current_output_filename_stem.reset(token)


def set_current_flow_output_attachment(
    attachment: Optional[dict[str, Any]],
) -> Token[Optional[dict[str, Any]]]:
    """Set branch identity/provenance for the current flow formatter invocation."""

    return _current_flow_output_attachment.set(dict(attachment) if attachment else None)


def get_current_flow_output_attachment() -> Optional[dict[str, Any]]:
    """Return a copy of the current flow formatter branch metadata."""

    attachment = _current_flow_output_attachment.get()
    return dict(attachment) if attachment else None


def reset_current_flow_output_attachment(
    token: Token[Optional[dict[str, Any]]],
) -> None:
    """Reset flow formatter branch metadata using its ContextVar token."""

    _current_flow_output_attachment.reset(token)


def set_current_run_config(run_config: Any) -> Token[Optional[Any]]:
    """Set the current request's RunConfig.

    Returns a token for reset_current_run_config(). Deeply nested runs can use this
    config directly on chat paths or clone it onto their own provider on flow paths.
    """
    return _current_run_config.set(run_config)


def get_current_run_config() -> Optional[Any]:
    """Get the current request's RunConfig, if set."""
    return _current_run_config.get()


def reset_current_run_config(token: Token[Optional[Any]]) -> None:
    """Reset the RunConfig using the token returned by set_current_run_config()."""
    _current_run_config.reset(token)


def clear_context() -> None:
    """Clear all context variables.

    Useful for testing or cleanup. In production, context variables
    are automatically isolated per request/async task.
    """
    _current_trace_id.set(None)
    _current_session_id.set(None)
    _current_user_id.set(None)
    _current_active_groups.set(())
    _current_output_filename_stem.set(None)
    _current_flow_output_attachment.set(None)
    _current_run_config.set(None)


@contextmanager
def agent_request_scope(*, user_id: str, session_id: str, trace_id: str):
    """Bind an authenticated caller's identity for an SDK run and restore it.

    Inputs are supplied by runtime entrypoints after authentication, never tools.
    Tokens also isolate nested authoring runs from their caller's history scope.
    """
    user_token = _current_user_id.set(user_id)
    session_token = _current_session_id.set(session_id)
    trace_token = _current_trace_id.set(trace_id)
    try:
        yield
    finally:
        _current_trace_id.reset(trace_token)
        _current_session_id.reset(session_token)
        _current_user_id.reset(user_token)
