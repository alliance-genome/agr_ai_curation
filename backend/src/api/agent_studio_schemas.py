"""Request and response schemas for Agent Studio API endpoints."""

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.lib.agent_studio import ChatContext, ChatMessage, PromptCatalog
from src.lib.agent_studio.application_events import ApplicationEvent
from src.lib.observability.sentry import SENTRY_IDENTIFIER_HASH_PATTERN


class ChatRequest(BaseModel):
    """Request to send a message to Agent Studio AI Chat."""

    messages: List[ChatMessage]
    context: Optional[ChatContext] = None
    application_event: Optional[ApplicationEvent] = None

    @model_validator(mode="after")
    def validate_application_output_context(self):
        event = self.application_event
        if event is None or not event.output_mode_node_ids:
            return self
        if self.context is None or self.context.active_tab != "flows" or self.context.flow_definition is None:
            raise ValueError("Output-mode reminders require the applied flow context")
        outputs = {node.id for node in self.context.flow_definition.nodes if node.node_type == "output"}
        if not set(event.output_mode_node_ids).issubset(outputs):
            raise ValueError("Output-mode reminders must reference output nodes in the applied draft")
        return self


class StopAgentStudioRequest(BaseModel):
    """Stop exactly one owned Studio turn; stale requests cannot stop a later turn."""

    session_id: str = Field(min_length=1)
    turn_id: str = Field(min_length=1)


class StudioStreamProtocolReport(BaseModel):
    """Content-free diagnostics from the Studio SSE reader."""

    model_config = ConfigDict(extra="forbid")

    reason: Literal["malformed_json", "invalid_shape", "unknown_type", "correlation_mismatch", "missing_terminal"]
    session_id_hash: str | None = Field(default=None, pattern=SENTRY_IDENTIFIER_HASH_PATTERN.pattern)


class CatalogResponse(BaseModel):
    """Response for prompt catalog."""

    catalog: PromptCatalog


class CombinedPromptRequest(BaseModel):
    """Request for a combined prompt (base + group rules)."""

    model_config = ConfigDict(extra="forbid")

    agent_id: str
    group_id: str


class CombinedPromptResponse(BaseModel):
    """Response with combined prompt."""

    agent_id: str
    group_id: str
    combined_prompt: str
    effective_prompt_hash: str
    layer_manifest: Dict[str, Any]


class PromptPreviewResponse(BaseModel):
    """Response with resolved prompt text for preview/testing."""

    model_config = ConfigDict(populate_by_name=True)

    agent_id: str
    prompt: str
    group_id: Optional[str] = None
    source: str
    parent_agent_key: Optional[str] = None
    include_group_rules: Optional[bool] = None
    effective_prompt_hash: str
    layer_manifest: Dict[str, Any]


class AgentTestRequest(BaseModel):
    """Request for isolated agent test streaming."""

    model_config = ConfigDict(extra="forbid")

    input: str
    group_id: Optional[str] = None
    document_id: Optional[str] = None
    session_id: Optional[str] = None


class ManualSuggestionRequest(BaseModel):
    """Request to manually submit a prompt suggestion."""

    model_config = ConfigDict(extra="forbid")

    agent_id: Optional[str] = None
    suggestion_type: str
    summary: str
    detailed_reasoning: str
    proposed_change: Optional[str] = None
    group_id: Optional[str] = None
    trace_id: Optional[str] = None


class SuggestionResponse(BaseModel):
    """Response after submitting a suggestion."""

    status: str
    suggestion_id: Optional[str] = None
    message: str


class AgentMetadata(BaseModel):
    """Metadata for a single agent."""

    name: str
    icon: str
    category: str
    subcategory: Optional[str] = None
    supervisor_tool: Optional[str] = None
    output_schema_key: Optional[str] = None
    is_active: bool = True
    visible: bool = True
    show_in_palette: bool = True
    allowed_group_ids: List[str] = Field(default_factory=list)
    produces_flow_artifacts: bool = False
    validation_attachments: List[Dict[str, Any]] = Field(default_factory=list)
    domain_envelope: Optional[Dict[str, Any]] = None
    domain_extraction_ref: Optional[Dict[str, str]] = None
    output_formatter_format: Optional[str] = None
    default_export_execution_mode: str = "ai"
    execution_metadata_error: Optional[str] = None
    execution_receipt: Optional[Dict[str, Any]] = None


class RegistryMetadataResponse(BaseModel):
    """Response for registry metadata endpoint."""

    agents: Dict[str, AgentMetadata]
    validator_output_schema_keys: List[str] = Field(default_factory=list)


class ModelOption(BaseModel):
    """Curator-selectable model option."""

    model_id: str
    name: str
    provider: str
    description: str = ""
    guidance: str = ""
    default: bool = False
    supports_reasoning: bool = True
    supports_temperature: bool = True
    reasoning_options: List[str] = Field(default_factory=list)
    default_reasoning: Optional[str] = None
    reasoning_descriptions: Dict[str, str] = Field(default_factory=dict)
    recommended_for: List[str] = Field(default_factory=list)
    avoid_for: List[str] = Field(default_factory=list)
    # Model ids this option replaces; a saved agent naming one shows and saves this option.
    replaces: List[str] = Field(default_factory=list)


class ModelsResponse(BaseModel):
    """Response for available model options."""

    models: List[ModelOption]


class ToolLibraryConfig(BaseModel):
    """Per-tool policy config plus the flags the platform derives for the Workshop."""

    model_config = ConfigDict(extra="allow")

    requires_document: bool = Field(
        description="True when the tool only works against an uploaded document.",
    )
    identity_lookup: bool = Field(
        description=(
            "True when the tool searches a database or service for an identity. Extraction "
            "agents cannot use it; validators and lookup agents can."
        ),
    )


class ToolLibraryItem(BaseModel):
    """Single tool entry from tool library policy table."""

    tool_key: str
    display_name: str
    description: str
    category: str
    curator_visible: bool
    allow_attach: bool
    allow_execute: bool
    config: ToolLibraryConfig


class ToolLibraryResponse(BaseModel):
    """Response for tool library."""

    tools: List[ToolLibraryItem]


class AgentTemplateItem(BaseModel):
    """System agent template option for Agent Workshop."""

    agent_id: str
    name: str
    description: Optional[str] = None
    icon: str
    category: Optional[str] = None
    model_id: str
    model_reasoning: Optional[str] = None
    tool_ids: List[str]
    allowed_group_ids: List[str] = Field(default_factory=list)
    output_schema_key: Optional[str] = None
    output_contract: Optional[Dict[str, Any]] = None


class GroupOption(BaseModel):
    """Canonical curator group option for Agent Workshop access controls."""

    group_id: str
    name: str


class AgentTemplatesResponse(BaseModel):
    """Response for available system templates and canonical group options."""

    templates: List[AgentTemplateItem]
    group_options: List[GroupOption]


class CloneAgentRequest(BaseModel):
    """Optional clone parameters."""

    name: Optional[str] = Field(None, min_length=1, max_length=100)
    allowed_group_ids: Optional[List[str]] = None


class ShareAgentRequest(BaseModel):
    """Visibility update payload for sharing toggle."""

    visibility: Literal["private", "project"]


class ToolIdeaConversationEntry(BaseModel):
    """Single AI Chat ideation conversation turn."""

    role: Literal["user", "assistant", "system"]
    content: str = Field(..., min_length=1)
    timestamp: Optional[str] = None


class ToolIdeaCreateRequest(BaseModel):
    """Payload for submitting a new tool idea request."""

    title: str = Field(..., min_length=1, max_length=255)
    description: str = Field(..., min_length=1)
    opus_conversation: Optional[List[ToolIdeaConversationEntry]] = None

    model_config = ConfigDict(extra="forbid")


class ToolIdeaSummaryItem(BaseModel):
    """Project-visible request metadata, excluding embedded chat history."""

    id: str
    user_id: int
    project_id: Optional[str] = None
    title: str
    description: str
    status: Literal["submitted", "reviewed", "in_progress", "completed", "declined"]
    created_at: datetime
    updated_at: datetime


class ToolIdeaResponseItem(ToolIdeaSummaryItem):
    """Full request returned only to its owner."""

    opus_conversation: List[Dict[str, Any]]
    developer_notes: Optional[str] = None
    resulting_tool_key: Optional[str] = None


class ToolIdeaListResponse(BaseModel):
    """Owned requests and project-visible teammate summaries."""

    tool_ideas: List[ToolIdeaResponseItem | ToolIdeaSummaryItem]
    total: int


class DirectSubmissionRequest(BaseModel):
    """Request to directly trigger AI Chat suggestion submission (bypassing chat UI)."""

    context: Optional[ChatContext] = None
    messages: Optional[List[ChatMessage]] = None


class DirectSubmissionResponse(BaseModel):
    """Response from direct suggestion submission."""

    success: bool
    suggestion_id: Optional[str] = None
    message: str
    error: Optional[str] = None
