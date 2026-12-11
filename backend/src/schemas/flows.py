"""Pydantic schemas for curation flows API.

Defines request/response schemas for Flow CRUD operations
and validation for FlowDefinition JSONB structure.
"""
from collections.abc import Iterable, Mapping, Sized
from datetime import datetime
from itertools import islice
import re
from typing import Any, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator
from src.schemas.agent_execution_revision import AgentExecutionReceipt

from src.lib.executable_flow_graph import project_executable_flow_graph
from src.lib.flow_contract_limits import (
    FLOW_CUSTOM_INSTRUCTIONS_MAX_CHARS,
    FLOW_DESCRIPTION_MAX_CHARS,
    FLOW_NAME_MAX_CHARS,
    FLOW_OUTPUT_FILENAME_TEMPLATE_MAX_CHARS,
    FLOW_STEP_GOAL_MAX_CHARS,
)
from src.lib.flow_edge_roles import (
    CONTROL_FLOW_EDGE_ROLE,
    FlowEdgeRole,
    VALIDATION_ATTACHMENT_EDGE_ROLE,
)


# =============================================================================
# FlowDefinition Schema (JSONB Validation)
# =============================================================================

DEFAULT_FLOW_EDGE_ROLE: FlowEdgeRole = CONTROL_FLOW_EDGE_ROLE
FLOW_OUTPUT_FILENAME_TEMPLATE_VARIABLES = frozenset(
    {"input_filename", "input_filename_stem", "trace_id", "timestamp"}
)
_FLOW_TEMPLATE_VARIABLE_PATTERN = re.compile(r"{{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*}}")


class FlowNodePosition(BaseModel):
    """Position of a node on the canvas."""
    x: float = Field(..., description="X coordinate")
    y: float = Field(..., description="Y coordinate")


class FlowValidationAttachmentSelection(BaseModel):
    """Persisted validation attachment choice for one extraction node."""

    attachment_id: str = Field(..., min_length=1, max_length=500)
    domain_pack_id: str = Field(..., min_length=1, max_length=255)
    domain_pack_version: Optional[str] = Field(None, max_length=100)
    validator_id: str = Field(..., min_length=1, max_length=255)
    validator_binding_id: Optional[str] = Field(None, max_length=255)
    validation_kind: Optional[str] = Field(None, max_length=255)
    tool_name: Optional[str] = Field(None, max_length=255)
    tool_method: Optional[str] = Field(None, max_length=255)
    validator_package_id: Optional[str] = Field(None, max_length=255)
    validator_agent_id: Optional[str] = Field(None, max_length=255)
    state: Literal["active", "under_development"]
    scope: Literal["pack", "object", "field"]
    object_type: Optional[str] = Field(None, max_length=255)
    object_role: Optional[str] = Field(None, max_length=255)
    field_path: Optional[str] = Field(None, max_length=255)
    field_type: Optional[str] = Field(None, max_length=100)
    label: Optional[str] = Field(None, max_length=500)
    curator_label: Optional[str] = None
    when_off: Optional[str] = None
    description: Optional[str] = Field(None, max_length=2000)
    definition_state: Optional[str] = Field(None, max_length=100)
    blocked_by: Optional[str] = Field(None, max_length=255)
    reason: Optional[str] = Field(None, max_length=1000)
    state_explanation: Optional[str] = Field(None, max_length=2000)
    affected_fields: Optional[List[str]] = None
    required: bool = False
    blocking: bool = False
    export_blocking: bool = False
    default_enabled: bool = False
    allow_opt_out: bool = False
    enabled: bool = False

    @model_validator(mode="after")
    def validate_attachment_policy(self) -> "FlowValidationAttachmentSelection":
        """Enforce explicit validator opt-out policy at persistence time."""

        if self.state == "under_development" and self.enabled:
            raise ValueError(
                "inactive validation attachments cannot be enabled"
            )

        if (
            self.state == "active"
            and not self.enabled
            and self.default_enabled
        ):
            if not self.allow_opt_out:
                raise ValueError(
                    "this validator cannot be disabled by flow configuration"
                )
        return self


class FlowValidationAttachmentGroup(BaseModel):
    """Resolved validation group state for one extraction node."""

    group_id: str = Field(..., min_length=1, max_length=500)
    state: Literal["automatic", "skipped", "replaced", "supplemental"]
    binding_id: Optional[str] = Field(None, max_length=255)
    attachment_id: Optional[str] = Field(None, max_length=500)
    edge_id: Optional[str] = Field(None, max_length=50)
    validator_node_id: Optional[str] = Field(None, max_length=50)
    replaces_attachment_id: Optional[str] = Field(None, max_length=500)
    label: Optional[str] = Field(None, max_length=500)
    required: bool = False
    blocking: bool = False
    allow_opt_out: bool = False


class CurationLayoutHideRule(BaseModel):
    """Exact-match rule hiding records from the Curation window for one source field."""

    model_config = ConfigDict(extra="forbid")

    field: str = Field(
        ...,
        description="Catalog ref of the single-valued text, choice, or boolean field to match",
    )
    values: List[str] = Field(
        default_factory=list,
        description="Exact values (case- and outer-whitespace-insensitive) to hide",
    )

    @field_validator("field")
    @classmethod
    def normalize_field_ref(cls, value: str) -> str:
        return value.strip()


class CurationLayoutSource(BaseModel):
    """Curation window visibility and column-order configuration for one source step."""

    model_config = ConfigDict(extra="forbid")

    source_node_id: str = Field(
        ...,
        description="Flow node ID of an earlier supported extraction step (custom-profile or built-in domain)",
    )
    visible_fields: Optional[List[str]] = Field(
        None,
        description=(
            "Ordered catalog refs to display after the pinned Object column, "
            "or null to show all fields for this step"
        ),
    )
    hide_rules: List[CurationLayoutHideRule] = Field(
        default_factory=list,
        description="Row hide rules applied to records produced by this step",
    )

    @field_validator("source_node_id")
    @classmethod
    def normalize_source_node_id(cls, value: str) -> str:
        return value.strip()

    @field_validator("visible_fields")
    @classmethod
    def normalize_visible_fields(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        if value is None:
            return None
        return [item.strip() for item in value]


class FlowCurationLayout(BaseModel):
    """Saved Curation window layout attached to a Curation Handoff flow step."""

    model_config = ConfigDict(extra="forbid")

    sources: List[CurationLayoutSource] = Field(
        default_factory=list,
        description="Per-source column selection and row hide rules",
    )


class FlowNodeData(BaseModel):
    """Configuration data for a flow node."""

    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(
        ...,
        min_length=1,
        max_length=50,
        description="Agent ID from catalog (e.g., 'pdf_extraction', 'gene_validation') or 'task_input' for initial instructions"
    )
    agent_display_name: str = Field(
        ...,
        min_length=1,
        max_length=100,
        description="Human-readable agent name"
    )
    agent_description: Optional[str] = Field(
        None,
        max_length=500,
        description="Agent description for display"
    )

    # Task input configuration (for task_input nodes only)
    task_instructions: Optional[str] = Field(
        None,
        max_length=5000,
        description="Curator's task/request that initiates the flow (required for task_input nodes)"
    )
    # Step configuration (for agent nodes)
    step_goal: Optional[str] = Field(
        None,
        max_length=FLOW_STEP_GOAL_MAX_CHARS,
        description="Goal description for this step"
    )
    custom_instructions: Optional[str] = Field(
        None,
        max_length=FLOW_CUSTOM_INSTRUCTIONS_MAX_CHARS,
        description="Custom instructions prepended to agent prompt with highest priority"
    )
    prompt_version: Optional[int] = Field(
        None,
        ge=1,
        description="Legacy prompt audit metadata; not an executable revision pin"
    )
    agent_revision_id: UUID | None = Field(
        None, description="Exact immutable custom-agent revision; system nodes remain ID-based"
    )
    execution_receipt: AgentExecutionReceipt | None = Field(
        None, description="Verified execution identity including the revision's own output contract"
    )

    @model_validator(mode="after")
    def validate_execution_identity(self) -> "FlowNodeData":
        """Check supplied identity without inventing a pin for a legacy draft.

        Missing pins remain parseable for inspection/repair. The authorized flow
        service must reject them before saving an executable custom node or running
        it; schema parsing itself never consults a mutable agent head.
        """
        receipt = self.execution_receipt
        if not self.agent_id.startswith("ca_"):
            if self.agent_revision_id is not None or receipt is not None:
                raise ValueError("System flow nodes cannot carry custom execution pins")
        elif receipt is not None:
            if receipt.agent_key != self.agent_id:
                raise ValueError("Flow execution receipt agent does not match the node")
            if receipt.agent_revision_id != self.agent_revision_id:
                raise ValueError("Flow execution receipt revision does not match the node")
        return self

    # Missing mode preserves existing model-driven execution.
    export_execution_mode: Literal["ai", "direct"] = "ai"

    # Output configuration
    include_evidence: Optional[bool] = Field(
        None,
        description=(
            "For output/formatter nodes only. When true, include supporting evidence in "
            "formatted output. When false, omit supporting evidence. Defaults to true "
            "for output/formatter agents and is ignored for other step types."
        ),
    )
    output_filename_template: Optional[str] = Field(
        None,
        max_length=FLOW_OUTPUT_FILENAME_TEMPLATE_MAX_CHARS,
        description=(
            "For output/formatter nodes only. Template for the human-readable filename "
            "descriptor. Supported placeholders are {{input_filename}}, "
            "{{input_filename_stem}}, {{trace_id}}, and {{timestamp}}."
        ),
    )
    projection_plan: Optional[dict[str, Any]] = Field(
        None,
        description=(
            "For flow terminal formatter nodes only. Runtime-validated output "
            "projection plan controlling row source, columns, filters, sorting, "
            "grouping, JSON shape, or chat layout."
        ),
    )
    curation_layout: Optional[FlowCurationLayout] = Field(
        None,
        description=(
            "For Curation Handoff steps only. Controls visible field order and "
            "exact-match row hide rules for supported extraction steps (custom-profile "
            "and built-in domain extractors, including custom domain clones)."
        ),
    )

    @model_validator(mode="after")
    def validate_curation_layout_agent(self) -> "FlowNodeData":
        """Restrict curation_layout to Curation Handoff flow steps."""

        if self.curation_layout is not None and self.agent_id != "curation_handoff":
            raise ValueError("curation_layout is only supported on Curation Handoff steps.")
        return self
    # IMPORTANT: output_key pattern ensures valid Python identifier
    output_key: str = Field(
        ...,
        min_length=1,
        max_length=50,
        pattern=r"^[a-zA-Z_][a-zA-Z0-9_]*$",
        description="Stable step artifact identifier for display, persistence, and export"
    )
    validation_attachments: List[FlowValidationAttachmentSelection] = Field(
        default_factory=list,
        description=(
            "Validation attachment selections inherited from domain-pack metadata "
            "for extraction nodes."
        ),
    )
    validation_groups: List[FlowValidationAttachmentGroup] = Field(
        default_factory=list,
        description="Resolved validator group state for extraction nodes.",
    )

    @model_validator(mode="after")
    def validate_output_filename_template_variables(self) -> "FlowNodeData":
        """Limit formatter filename templates to bounded built-in variables."""

        if not isinstance(self.output_filename_template, str):
            return self

        normalized_template = self.output_filename_template.strip()
        if not normalized_template:
            self.output_filename_template = None
            return self

        referenced_variables = set(
            _FLOW_TEMPLATE_VARIABLE_PATTERN.findall(normalized_template)
        )
        unsupported = sorted(
            referenced_variables - FLOW_OUTPUT_FILENAME_TEMPLATE_VARIABLES
        )
        if unsupported:
            allowed = ", ".join(sorted(FLOW_OUTPUT_FILENAME_TEMPLATE_VARIABLES))
            raise ValueError(
                "output_filename_template only supports built-in variables "
                f"({allowed}); unsupported: {', '.join(unsupported)}"
            )

        self.output_filename_template = normalized_template
        return self


class FlowNode(BaseModel):
    """A node in the flow graph."""

    id: str = Field(..., min_length=1, max_length=50)
    type: Literal["agent", "decision", "output", "task_input"] = Field(
        "agent",
        description="Node type: 'agent' for processing, 'task_input' for initial instructions"
    )
    position: FlowNodePosition
    data: FlowNodeData

    @model_validator(mode="after")
    def validate_task_input_requirements(self) -> "FlowNode":
        """Ensure task_input nodes have required task_instructions."""
        if self.type == "task_input":
            if not self.data.task_instructions or not self.data.task_instructions.strip():
                raise ValueError("task_input nodes must have non-empty task_instructions")
            if self.data.agent_id != "task_input":
                raise ValueError("task_input nodes must have agent_id='task_input'")
        if self.data.export_execution_mode == "direct" and self.type != "output":
            raise ValueError("Direct export is only supported on file output steps.")
        return self


class FlowEdgeCondition(BaseModel):
    """Conditional edge (V2 forward-compatibility)."""

    type: Literal["contains", "not_empty", "matches_pattern"]
    value: Optional[str] = None


class FlowEdge(BaseModel):
    """An edge connecting two nodes."""

    id: str = Field(..., min_length=1, max_length=50)
    source: str = Field(..., description="Source node ID")
    target: str = Field(..., description="Target node ID")
    role: FlowEdgeRole = Field(
        DEFAULT_FLOW_EDGE_ROLE,
        description=(
            "Edge role: ordinary control flow, formatter output attachment, "
            "or validator sidecar attachment"
        ),
    )
    satisfies_binding_id: Optional[str] = Field(
        None,
        max_length=255,
        description="Validator binding ID satisfied by a validation attachment edge",
    )
    replaces_attachment_id: Optional[str] = Field(
        None,
        max_length=500,
        description="Validation attachment option replaced by a sidecar validator edge",
    )
    condition: Optional[FlowEdgeCondition] = Field(
        None,
        description="V2: Conditional execution (ignored in V1)"
    )

    @model_validator(mode="after")
    def validate_validation_attachment_identity(self) -> "FlowEdge":
        """Require validation sidecar edges to name exactly one target binding."""

        if isinstance(self.satisfies_binding_id, str):
            self.satisfies_binding_id = self.satisfies_binding_id.strip() or None
        if isinstance(self.replaces_attachment_id, str):
            self.replaces_attachment_id = self.replaces_attachment_id.strip() or None

        identity_count = sum(
            1
            for value in (self.satisfies_binding_id, self.replaces_attachment_id)
            if value
        )
        if self.role == VALIDATION_ATTACHMENT_EDGE_ROLE and identity_count != 1:
            raise ValueError(
                "validation_attachment edges must name exactly one "
                "satisfies_binding_id or replaces_attachment_id"
            )
        if self.role != VALIDATION_ATTACHMENT_EDGE_ROLE and identity_count:
            raise ValueError(
                f"{self.role} edges cannot include validation attachment metadata"
            )
        return self


class FlowDefinition(BaseModel):
    """Complete flow definition stored in JSONB."""

    version: Literal["1.1"] = "1.1"
    task_instructions_default_only: bool = Field(
        False,
        description=(
            "Compatibility marker for migrated flows: use the generated Task Input "
            "only when the run does not supply a user query."
        ),
    )
    nodes: List[FlowNode] = Field(
        ...,
        min_length=1,
    )
    edges: List[FlowEdge] = Field(default_factory=list)
    entry_node_id: str = Field(..., description="Starting node ID")

    @field_validator("nodes", mode="before")
    @classmethod
    def validate_raw_node_count(cls, nodes: Any) -> Any:
        """Reject oversized node iterables before parsing their children."""

        from src.lib.openai_agents.config import get_flow_definition_max_nodes

        max_nodes = get_flow_definition_max_nodes()
        if isinstance(nodes, Sized) and not isinstance(
            nodes,
            (str, bytes, Mapping),
        ):
            if len(nodes) > max_nodes:
                raise ValueError(
                    f"Flow has {len(nodes)} nodes; maximum is {max_nodes}"
                )
            return nodes
        if isinstance(nodes, Iterable) and not isinstance(
            nodes,
            (str, bytes, Mapping),
        ):
            materialized_nodes = list(islice(nodes, max_nodes + 1))
            if len(materialized_nodes) > max_nodes:
                raise ValueError(
                    f"Flow has more than {max_nodes} nodes; maximum is {max_nodes}"
                )
            return materialized_nodes
        return nodes

    # VALIDATOR 1: Unique node IDs
    @field_validator("nodes")
    @classmethod
    def validate_unique_node_ids(cls, nodes: List[FlowNode]) -> List[FlowNode]:
        """Ensure all node IDs are unique."""
        ids = [n.id for n in nodes]
        if len(ids) != len(set(ids)):
            raise ValueError("Node IDs must be unique")
        return nodes

    # VALIDATOR 2: Unique output keys
    @field_validator("nodes")
    @classmethod
    def validate_unique_output_keys(cls, nodes: List[FlowNode]) -> List[FlowNode]:
        """Ensure all output_key values are unique."""
        keys = [n.data.output_key for n in nodes]
        if len(keys) != len(set(keys)):
            raise ValueError("Output keys must be unique across all nodes")
        return nodes

    # VALIDATOR 3: Entry node exists (model_validator runs after field validators)
    @model_validator(mode="after")
    def validate_entry_node_exists(self) -> "FlowDefinition":
        """Ensure entry_node_id references a valid node."""
        node_ids = {n.id for n in self.nodes}
        if self.entry_node_id not in node_ids:
            raise ValueError(f"entry_node_id '{self.entry_node_id}' not found in nodes")
        return self

    # VALIDATOR 4: Edge references valid nodes
    @model_validator(mode="after")
    def validate_edges_reference_valid_nodes(self) -> "FlowDefinition":
        """Ensure all edge source/target reference valid nodes."""
        node_ids = {n.id for n in self.nodes}
        for edge in self.edges:
            if edge.source not in node_ids:
                raise ValueError(f"Edge source '{edge.source}' not found in nodes")
            if edge.target not in node_ids:
                raise ValueError(f"Edge target '{edge.target}' not found in nodes")
        return self

    # VALIDATOR 5: Exactly one task_input node required
    @model_validator(mode="after")
    def validate_single_task_input(self) -> "FlowDefinition":
        """Ensure flow has exactly one task_input node with instructions."""
        task_input_nodes = [n for n in self.nodes if n.type == "task_input"]
        if len(task_input_nodes) == 0:
            raise ValueError(
                "Flow must have a 'Task Input' node with instructions. "
                "Use Restore Initial Instructions in Flow Builder to define what the flow should do."
            )
        if len(task_input_nodes) > 1:
            raise ValueError("Flow can only have one task_input node")
        return self

    # Reject non-executable agents (e.g., supervisor)
    _BLOCKED_AGENT_IDS = frozenset({"supervisor"})

    @model_validator(mode="after")
    def validate_no_blocked_agents(self) -> "FlowDefinition":
        """Ensure flows don't contain system-only agents like supervisor."""
        for node in self.nodes:
            if node.data.agent_id in self._BLOCKED_AGENT_IDS:
                raise ValueError(
                    f"Agent '{node.data.agent_id}' cannot be used in flows. "
                    "It is an internal system agent."
                )
        return self

    @model_validator(mode="after")
    def validate_executable_topology(self, info: ValidationInfo) -> "FlowDefinition":
        """Enforce the canonical sequential control-flow contract at save time."""

        # Internal authoring recovery checks topology separately while retaining
        # schema, exact-revision and policy validation. Never set by Save/Run.
        if not (info.context or {}).get("instruction_restoration"):
            project_executable_flow_graph(self)
        return self


# =============================================================================
# Request Schemas
# =============================================================================

class ExecuteFlowRequest(BaseModel):
    """Request to execute a curation flow."""

    flow_id: UUID = Field(..., description="ID of the flow to execute")
    session_id: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="Session ID for tracing (Langfuse)"
    )
    document_id: Optional[UUID] = Field(
        None,
        description="Document ID for PDF-aware agents (required if flow uses pdf_extraction/gene_expression)"
    )
    turn_id: Optional[str] = Field(
        None,
        max_length=255,
        description="Optional idempotency key for durable execute-flow replay"
    )
    user_query: Optional[str] = Field(
        None,
        max_length=2000,
        description="Optional user-provided context or query"
    )

    @field_validator("turn_id")
    @classmethod
    def validate_turn_id_not_whitespace(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("turn_id cannot be blank")
        return normalized


class CreateFlowRequest(BaseModel):
    """Request to create a new flow."""

    name: str = Field(
        ...,
        min_length=1,
        max_length=FLOW_NAME_MAX_CHARS,
        description="Flow name (must be unique per user)"
    )
    description: Optional[str] = Field(
        None,
        max_length=FLOW_DESCRIPTION_MAX_CHARS,
        description="Optional flow description"
    )
    flow_definition: FlowDefinition

    @field_validator("name")
    @classmethod
    def validate_name_not_whitespace(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Name cannot be empty or whitespace only")
        return v.strip()


class UpdateFlowRequest(BaseModel):
    """Request to update an existing flow (partial update)."""

    name: Optional[str] = Field(
        None,
        min_length=1,
        max_length=FLOW_NAME_MAX_CHARS,
        description="New flow name"
    )
    description: Optional[str] = Field(
        None,
        max_length=FLOW_DESCRIPTION_MAX_CHARS,
        description="New description (use empty string to clear)"
    )
    flow_definition: Optional[FlowDefinition] = None

    @field_validator("name")
    @classmethod
    def validate_name_not_whitespace(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not v.strip():
            raise ValueError("Name cannot be empty or whitespace only")
        return v.strip() if v else v


# =============================================================================
# Response Schemas
# =============================================================================

class FlowValidationWarning(BaseModel):
    """Validation issue surfaced when a stored flow loads with repairable problems."""

    type: Literal["CRITICAL", "WARNING"]
    message: str
    code: str | None = None
    node_id: str | None = None
    path: str | None = None


class ShareFlowRequest(BaseModel):
    visibility: Literal["private", "project"]


class CloneFlowRequest(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=FLOW_NAME_MAX_CHARS)

    @field_validator("name")
    @classmethod
    def validate_clone_name(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and not value.strip():
            raise ValueError("Name cannot be empty or whitespace only")
        return value.strip() if value is not None else None


class FlowSharingMetadata(BaseModel):
    visibility: Literal["private", "project"]
    project_id: Optional[UUID]
    shared_at: Optional[datetime]
    is_owner: bool


class FlowSummaryResponse(FlowSharingMetadata):
    """Summary of a flow (for list view - excludes full flow_definition)."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    user_id: int = Field(..., description="Owner user ID")
    name: str
    description: Optional[str]
    step_count: int = Field(..., description="Number of nodes in the flow")
    execution_count: int
    last_executed_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime


class FlowResponse(FlowSharingMetadata):
    """Full flow response with definition."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    user_id: int = Field(..., description="Owner user ID")
    name: str
    description: Optional[str]
    flow_definition: FlowDefinition
    execution_count: int
    last_executed_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime
    validation_warnings: List[FlowValidationWarning] = Field(default_factory=list)
    has_critical_issues: bool = False


class FlowListResponse(BaseModel):
    """Paginated list of flows."""

    flows: List[FlowSummaryResponse]
    total: int = Field(..., description="Total number of flows matching filters")
    page: int = Field(..., ge=1)
    page_size: int = Field(..., ge=1, le=100)


# NOTE: For delete/simple responses, use existing OperationResult from src.models.api_schemas
