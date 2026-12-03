"""
Response models for Claude-specific API endpoints.

These models standardize responses with token metadata for budget-aware
interactions with Claude/Opus in the workflow analysis feature.
"""

from pydantic import BaseModel, Field
from typing import Any, Optional, List, Dict, Literal


class TokenInfo(BaseModel):
    """Advisory response-size information; no per-tool context quota."""
    estimated_tokens: int = Field(
        ...,
        description="Estimated token count for this response (4 chars ≈ 1 token)"
    )
    serialized_chars: int = Field(
        ...,
        description="Serialized JSON characters in the response data",
    )


class PaginationInfo(BaseModel):
    """Pagination metadata for paginated responses."""
    page: int = Field(..., description="Current page number (1-indexed)")
    page_size: int = Field(..., description="Items per page")
    total_items: int = Field(..., description="Total number of items")
    total_pages: int = Field(..., description="Total number of pages")
    has_next: bool = Field(..., description="Whether there is a next page")
    has_prev: bool = Field(..., description="Whether there is a previous page")


class ClaudeTraceResponse(BaseModel):
    """Standard response wrapper for Claude trace endpoints."""
    status: str = Field(default="success", description="Response status")
    data: Any = Field(..., description="Response data")
    token_info: TokenInfo = Field(..., description="Token budget information")


class TraceSummaryData(BaseModel):
    """Lightweight trace summary data."""
    trace_id: str
    trace_id_short: str
    trace_name: Optional[str] = None
    duration_seconds: Optional[float] = None
    total_cost: Optional[float] = None
    total_tokens: Optional[int] = None
    tool_call_count: int = 0
    unique_tools: Dict[str, Any] = Field(
        default_factory=dict,
        description="Bounded unique-tool inventory with exact aggregate continuation",
    )
    has_errors: bool = False
    context_overflow_detected: bool = False
    timestamp: Optional[str] = None
    domain_envelope: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Compact domain-envelope signal summary when present",
    )
    tool_calls_rollup: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Whole-trace tool call counts by agent/tool and bounded failed/rejected calls",
    )


class ToolCallSummaryItem(BaseModel):
    """Lightweight summary of a single tool call."""
    index: int = Field(..., description="Index in the tool calls list")
    call_id: str = Field(..., description="Unique call identifier")
    name: str = Field(..., description="Tool name")
    agent: Optional[str] = Field(default=None, description="Owning agent or validator name")
    time: Optional[str] = Field(default=None, description="Timestamp")
    duration: str = Field(default="N/A", description="Duration string")
    status: str = Field(default="N/A", description="Call status")
    input_summary: str = Field(default="", description="Brief summary of input parameters")
    result_summary: str = Field(default="N/A", description="Brief summary of result")
    domain_envelope: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Compact domain-envelope signal summary for this call when present",
    )


class ToolCallsSummaryData(BaseModel):
    """One bounded page of tool-call summaries without full results."""
    total_count: int = Field(..., description="Total number of tool calls")
    unique_tools: Dict[str, Any] = Field(
        ...,
        description="Bounded unique-tool inventory with exact aggregate continuation",
    )
    tool_calls: List[ToolCallSummaryItem] = Field(..., description="Lightweight call summaries")
    pagination: PaginationInfo
    next_call: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Deterministic next summary-page tool arguments",
    )
    has_duplicates: bool = Field(default=False, description="Whether duplicate calls were detected")
    duplicate_count: int = Field(default=0, description="Number of duplicate call groups")
    filters_applied: Optional[Dict[str, str]] = Field(
        default=None,
        description="Optional tool_name/agent/status filters applied to this page",
    )


class ToolCallsSummaryResponse(BaseModel):
    """Response for tool calls summary endpoint."""
    status: str = Field(default="success")
    data: ToolCallsSummaryData
    token_info: TokenInfo


class PaginatedToolCallsResponse(BaseModel):
    """Response for paginated tool calls endpoint."""
    status: str = Field(default="success")
    tool_calls: List[Dict] = Field(..., description="Tool-call metadata and exact-field references")
    pagination: PaginationInfo
    next_call: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Deterministic next metadata-page tool arguments",
    )
    token_info: TokenInfo
    filter_applied: Optional[str] = Field(
        default=None,
        description="Tool name filter if applied"
    )


class SingleToolCallResponse(BaseModel):
    """Response for one exact field chunk from a single tool call."""
    status: str = Field(default="success")
    tool_call: Dict = Field(..., description="Tool call metadata without exact field values")
    chunk: Dict = Field(..., description="Exact selected input or result field chunk")
    token_info: TokenInfo


class ConversationData(BaseModel):
    """One exact selected trace-conversation field chunk."""
    field: Literal["user_query", "assistant_response"]
    chunk: Dict = Field(..., description="Exact selected conversation field chunk")
    domain_envelope: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Compact domain-envelope signal summary when present",
    )


class ConversationResponse(BaseModel):
    """Response for conversation endpoint."""
    status: str = Field(default="success")
    data: ConversationData
    token_info: TokenInfo


class SessionTraceError(BaseModel):
    """Per-trace failure captured during session export."""
    trace_id: Optional[str] = Field(default=None, description="Langfuse trace ID when known")
    trace_id_short: Optional[str] = Field(default=None, description="Short trace ID when known")
    trace_name: Optional[str] = Field(default=None, description="Trace name from the session listing")
    timestamp: Optional[str] = Field(default=None, description="Trace timestamp from the session listing")
    source: str = Field(..., description="Trace source used for the session export")
    message: str = Field(..., description="Non-secret error summary")


class SessionTraceBundleItem(BaseModel):
    """One trace entry in a session-level export bundle."""
    status: Literal["success", "error"]
    trace_id: str
    trace_id_short: Optional[str] = None
    listed_trace: Optional[Dict[str, Any]] = None
    summary: Optional[Dict[str, Any]] = None
    conversation: Optional[Dict[str, Any]] = None
    tool_summary: Optional[Dict[str, Any]] = None
    analyzer_outputs: Optional[Dict[str, Any]] = None
    error: Optional[SessionTraceError] = None


class SessionTraceExportResponse(BaseModel):
    """Compact session export with discovery completeness in session metadata."""
    status: str = Field(default="success")
    session: Dict[str, Any]
    traces: List[SessionTraceBundleItem]
    errors: List[SessionTraceError] = Field(default_factory=list)
