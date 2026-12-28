// API Response types

export interface AnalyzeTraceResponse {
  status: string;
  trace_id: string;
  trace_id_short: string;
  message: string;
  cache_status: 'hit' | 'miss' | 'transient';
  cached_at?: string;
  available_views: string[];
}

export interface TraceViewResponse {
  view: string;
  trace_id: string;
  cached_at?: string;
  data: any;
}

// View data types

export interface SummaryData {
  trace_id: string;
  trace_id_short: string;
  trace_name: string;
  duration_seconds: number;
  total_cost: number;
  total_tokens: number;
  observation_count: number;
  score_count: number;
  timestamp: string;
  system_domain?: string;
  domain_envelope?: DomainEnvelopeTraceSummary;
}

export interface ConversationData {
  user_input: string;
  assistant_response: string;
  domain_envelope?: DomainEnvelopeTraceSummary;
  trace_id: string;
  trace_name: string;
  session_id?: string;
  timestamp?: string;
}

// A read_section result in either recorded shape. "joined_content" is the
// shape before the numbered-passage release; "numbered_passages" shows each
// passage's numbered lines as the model saw them. Results parsed from the
// oldest repr format carry no shape.
export interface SectionReadDisplay {
  shape?: 'joined_content' | 'numbered_passages';
  section_title: string;
  file?: string | null;
  matched_sections?: string[];
  page_numbers: number[];
  chunk_count: number;
  total_chunk_count?: number;
  content_preview: string;
  full_content?: string;
}

export interface ToolResultParsed {
  summary: string;
  parsed: {
    summary?: string;
    status?: string;
    count?: number;
    hits?: Array<{
      chunk_id: string;
      section_title: string;
      page_number: number;
      score: number;
      content: string;
    }>;
    data?: Array<Record<string, any>>;
    section?: SectionReadDisplay;
    json_data?: Record<string, any> | any[];
    warnings?: string[] | null;
    message?: null;
  } | null;
  raw: string;
  parse_status?: 'full' | 'partial' | 'unparsed';
}

export interface ToolCall {
  time: string;
  duration?: string;
  model?: string;
  id: string;
  name: string;
  url: string;
  method: string;
  thought: string;
  status: string;
  status_code: number | string;
  input?: any;
  output?: any;
  tool_result?: ToolResultParsed | null;
  tool_result_length?: number;
  domain_envelope?: DomainEnvelopeTraceSummary;
}

export type SectionAnswerCode = 'section_not_found' | 'section_ambiguous' | 'unknown_file';

export interface ToolCallsData {
  total_count: number;
  unique_tools: string[];
  tool_calls: ToolCall[];
  // Section reads answered with the paper's exact names instead of text (0.12.0).
  section_answers?: Record<SectionAnswerCode, number>;
}

export interface RoutingPlan {
  needs_pdf: boolean;
  ontologies_needed: string[];
  entities_to_lookup: string[];
  execution_order: string[];
}

export interface FinalSynthesis {
  final_response: string;
  sources_used: string[];
  confidence_level: number;
  model?: string;
}

export interface SubSupervisorRouting {
  observation_id: string;
  observation_name: string;
  observation_type: string;
  timestamp: string;
  actor: string;
  destination: string;
  reasoning?: string;
  confidence?: number;
  model?: string;
}

interface DirectChatObservation {
  observation_id: string | null;
  observation_name: string | null;
  phase_name: string;
  timestamp: string | null;
  model: string;
}

type DirectChatAction = 'continue_review' | 'new_extraction';

export interface SupervisorRoutingData {
  found: boolean;
  reasoning: string | null;
  model?: string;
  routing_plan: RoutingPlan | null;
  metadata: {
    destination: string;
    confidence: string;
    query_type: string;
  } | {
    destination: DirectChatAction;
    phase_name: string;
  } | null;
  immediate_response: string | null;
  final_synthesis?: FinalSynthesis;
  sub_supervisor_routing: SubSupervisorRouting[];
  direct_chat_actions: (DirectChatObservation & {
    action: DirectChatAction;
    explanation: string;
  })[];
  direct_continue_responses: (DirectChatObservation & {
    answer: string;
    selected_evidence_record_ids: string[];
    include_saved_values: boolean;
  })[];
}

export interface Citation {
  chunk_id?: string;
  section_title?: string;
  page_number: number;
  source?: string;
}

export type CitationMappingStatus =
  | 'mapped'
  | 'missing_bibliography'
  | 'missing_entries'
  | 'ambiguous'
  | 'no_markers';

export interface CitationNumberDiagnostics {
  markers_found: boolean;
  marker_numbers: number[];
  marker_count: number;
  marker_styles: string[];
  bibliography_found: boolean;
  bibliography_entry_numbers: number[];
  bibliography_entry_count: number;
  mapping_status: CitationMappingStatus;
  mapped_numbers: number[];
  missing_marker_numbers: number[];
  ambiguous_marker_numbers: number[];
  // Document reads left out of the analysis because their output could not be decoded.
  undecodable_reads?: UndecodableRead[];
}

export interface UndecodableRead {
  call_id: string;
  tool_name: string;
  reason: string;
}

export interface ToolCallMetadata {
  tool_name: string;
  query: string;
  citations_count: number;
  call_id: string;
}

export interface PDFCitationsData {
  found: boolean;
  total_citations: number;
  search_queries: string[];
  extracted_content: string;
  citations: Citation[];
  total_chunks_found: number;
  tool_calls: ToolCallMetadata[];
  citation_number_diagnostics?: CitationNumberDiagnostics;
}

// Token Analysis Types
export interface GenerationData {
  generation: number;
  model: string;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cost: number;
  duration_ms?: number;
  output_type: string;
  tool_name?: string;
  time_to_first_token?: number;
  latency?: number;
  observation_id: string;
  timestamp: string;
}

export interface ContextGrowth {
  generation: number;
  prompt_tokens: number;
  delta: number;
}

export interface ModelBreakdown {
  [model: string]: {
    count: number;
    prompt_tokens: number;
    completion_tokens: number;
    total_cost: number;
  };
}

export interface ProviderUsageRecord {
  requested_provider: string | null;
  requested_model: string | null;
  actual_provider: string | null;
  actual_model: string | null;
  routing_attempt: number | null;
  latency_ms: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  total_tokens: number | null;
  billed_cost: {
    amount: string | null;
    unit: string | null;
    source: string | null;
  } | null;
}

export interface TokenAnalysisData {
  found: boolean;
  total_cost: number;
  total_latency: number;
  total_generations: number;
  total_prompt_tokens: number;
  total_completion_tokens: number;
  generations: GenerationData[];
  context_growth: ContextGrowth[];
  model_breakdown: ModelBreakdown;
  provider_usage: ProviderUsageRecord[];
  context_overflow_detected: boolean;
  context_overflow_details?: {
    generation: number;
    prompt_tokens: number;
    model: string;
    timestamp: string;
  };
}

export interface PayloadSizeDetail {
  json_chars: number;
  json_bytes?: number;
  estimated_tokens: number;
  source?: string;
  kind?: string;
}

export interface PayloadSizeEvent {
  rank: number;
  direction: 'input' | 'output' | 'event';
  json_chars: number;
  json_bytes?: number;
  estimated_tokens: number;
  source?: string;
  timeline_index?: number;
  sequence?: number;
  event_trace_id?: string;
  event_type?: string;
  event_id?: string;
  tool_name?: string;
  agent?: string;
  domain_pack_id?: string;
}

export interface PayloadSizeSummary {
  input_json_chars: number;
  output_json_chars: number;
  event_json_chars: number;
  exchange_json_chars: number;
  estimated_exchange_tokens: number;
  estimated_event_tokens: number;
  largest_events: PayloadSizeEvent[];
  by_event_type: Record<string, {
    event_count: number;
    input_json_chars: number;
    output_json_chars: number;
    event_json_chars: number;
    exchange_json_chars: number;
    max_json_chars: number;
  }>;
  threshold_counts: Record<string, number>;
}

export interface ExtractionTimelineData {
  schema_version: string;
  trace_id: string;
  event_count: number;
  durable_event_count: number;
  observation_event_count: number;
  event_type_counts: Record<string, number>;
  size_summary?: PayloadSizeSummary;
  timeline: Array<{
    index: number;
    timestamp?: string;
    sequence?: number;
    event_trace_id?: string;
    event_type?: string;
    tool_name?: string;
    agent?: string;
    domain_pack_id?: string;
    input_size?: PayloadSizeDetail;
    output_size?: PayloadSizeDetail;
    event_size?: PayloadSizeDetail;
    payload_size?: Record<string, number>;
  }>;
}

// Agent Context Types
export interface AgentConfig {
  agent_type: string;
  model: string;
  temperature?: number;
  tool_choice?: string;
  reasoning?: any;
  instructions_length: number;
  instructions_preview: string;
  full_instructions?: string;
  tools_available: string[];
  generation_count: number;
}

export interface ToolInfo {
  name: string;
  description: string;
  parameters: any;
  strict: boolean;
}

export interface AgentContextData {
  found: boolean;
  trace_metadata: {
    supervisor_agent?: string;
    supervisor_model?: string;
    has_document?: boolean;
    chat_route_mode?: 'automatic' | 'agent' | 'flow';
    chat_route_target_id?: string;
  };
  supervisor?: AgentConfig;
  specialists: AgentConfig[];
  all_tools: ToolInfo[];
  model_configs: {
    [model: string]: {
      temperature?: number;
      tool_choice?: string;
      reasoning?: any;
    };
  };
}

// Group Context Types (Organization groups - MODs, institutions, teams, etc.)
export interface GroupContextData {
  active_groups: string[];
  injection_active: boolean;
  group_count: number;
}

// Domain-envelope TraceReview diagnostics
export interface DomainEnvelopeTraceSummaryCounts {
  envelope_count: number;
  object_count: number;
  finding_count: number;
  field_path_count: number;
  definition_state_flag_count: number;
  blocker_count: number;
  curator_edit_count: number;
  projection_count: number;
  submission_state_count: number;
}

export interface DomainEnvelopeObjectSignal {
  envelope_id?: string;
  object_id?: string;
  pending_ref_id?: string;
  object_type?: string;
  object_role?: string;
  status?: string;
  validation_state?: string;
  definition_state?: string;
  model_ref?: string;
  source_path?: string;
}

export interface DomainEnvelopeFindingSignal {
  envelope_id?: string;
  finding_id?: string;
  severity?: string;
  status?: string;
  code?: string;
  message?: string;
  object_id?: string;
  pending_ref_id?: string;
  object_type?: string;
  field_path?: string;
  source_path?: string;
}

export interface DomainEnvelopeDefinitionStateFlag {
  source: string;
  definition_state: string;
  envelope_id?: string;
  object_id?: string;
  pending_ref_id?: string;
  object_type?: string;
  field_path?: string;
  message?: string;
  source_path?: string;
}

export interface DomainEnvelopeBlockerSignal {
  envelope_id?: string;
  object_id?: string;
  pending_ref_id?: string;
  object_type?: string;
  field_path?: string;
  severity?: string;
  status?: string;
  code?: string;
  message?: string;
  finding_id?: string;
  projection_ref?: Record<string, unknown>;
  details?: Record<string, unknown>;
  source_path?: string;
}

export interface DomainEnvelopeProjectionSignal {
  envelope_id?: string;
  object_id?: string;
  field_path?: string;
  envelope_revision?: string;
  projection_type?: string;
  projection_key?: string;
  projection_status?: string;
  candidate_id?: string;
  review_row_count?: string;
  source_path?: string;
}

export interface DomainEnvelopeTraceSummary {
  found: boolean;
  summary: Partial<DomainEnvelopeTraceSummaryCounts>;
  envelope_ids: string[];
  object_ids: string[];
  pending_ref_ids?: string[];
  finding_ids: string[];
  field_paths: string[];
  validation_states?: string[];
  validation_state_counts?: Record<string, number>;
  definition_state_counts?: Record<string, number>;
  envelopes?: Array<Record<string, unknown>>;
  objects?: DomainEnvelopeObjectSignal[];
  validation_findings?: DomainEnvelopeFindingSignal[];
  definition_state_flags?: DomainEnvelopeDefinitionStateFlag[];
  blockers?: DomainEnvelopeBlockerSignal[];
  curator_edits?: Array<Record<string, unknown>>;
  projections?: DomainEnvelopeProjectionSignal[];
  submission_states?: Array<Record<string, unknown>>;
  has_blockers?: boolean;
  has_definition_state_flags?: boolean;
}

// Trace Summary Types
export interface TraceSummaryData {
  trace_info: {
    trace_id: string;
    name: string;
    session_id?: string;
    user_id?: string;
    timestamp: string;
    tags: string[];
    environment?: string;
    bookmarked: boolean;
  };
  query: string;
  document?: {
    id: string;
    name: string;
  };
  response_preview?: string;
  response_length?: number;
  timing: {
    total_latency_seconds: number;
    created_at: string;
    updated_at: string;
  };
  cost: {
    total_cost: number;
    currency: string;
  };
  generation_stats: {
    total_generations: number;
    total_prompt_tokens: number;
    total_completion_tokens: number;
    total_tokens: number;
    models_used: { [model: string]: number };
  };
  tool_summary: {
    total_tool_calls: number;
    tool_counts: { [tool: string]: number };
    unique_tools: string[];
    domain_envelope_tool_call_count?: number;
  };
  domain_envelope?: DomainEnvelopeTraceSummary;
  errors: Array<{
    type: string;
    message: string;
    generation_id?: string;
    model?: string;
    status_message?: string;
  }>;
  has_errors: boolean;
  context_overflow_detected: boolean;
  agent_info: {
    supervisor_agent?: string;
    supervisor_model?: string;
    has_document?: boolean;
    sdk_info?: any;
  };
  group_context?: GroupContextData;
  links: {
    langfuse_trace?: string;
  };
}

// Document Hierarchy Types
export interface HierarchySection {
  name: string;
  page_range: string;
  chunk_count: number;
  subsections: HierarchySubsection[];
}

export interface HierarchySubsection {
  name: string;
  page_range: string;
  chunk_count: number;
}

export interface HierarchyFile {
  number: number;
  name: string | null;
  role: string | null;
  kind: string | null;
  chunk_count: number | null;
  chunk_index_start: number | null;
  chunk_index_end: number | null;
  sections: HierarchySection[];
}

export interface DocumentHierarchyData {
  found: boolean;
  document_name: string | null;
  structure_type: 'hierarchy' | 'flat' | 'unresolved' | 'unknown';
  top_level_sections: string[];
  sections: HierarchySection[];
  // Each file of the paper with its own sections (0.12.0); one unnamed file for older traces.
  files?: HierarchyFile[];
  files_being_added?: boolean;
  raw_hierarchy_text: string | null;
  chunk_count_total: number;
  error?: string;
  resolution_failed?: boolean;
}

// Agent Configs Types
export interface AgentInstructionStats {
  char_count: number;
  word_count: number;
  line_count: number;
  has_markdown_headings: boolean;
  has_code_blocks: boolean;
  has_bullet_points: boolean;
}

export interface AgentConfigEntry {
  agent_name: string;
  event_name: string;
  model: string;
  tools: string[];
  model_settings: {
    temperature?: number;
    reasoning?: string;
    tool_choice?: string;
    prompt_version?: number;
    // Formatter agent may have separate versions
    base_prompt_version?: number;
    format_prompt_version?: number;
  };
  metadata?: Record<string, any>;
  instructions: string;
  instruction_stats: AgentInstructionStats;
  observation_id?: string;
  timestamp?: string;
}

export interface PromptVersionSummary {
  version: number;
  agent_count: number;
  agents: string[];
}

export interface AgentConfigsData {
  agents: AgentConfigEntry[];
  agent_count: number;
  models_used: string[];
  tools_available: string[];
  // Optional prompt version summary (computed on frontend if not provided)
  prompt_versions?: PromptVersionSummary[];
}
