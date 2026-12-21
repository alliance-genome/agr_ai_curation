"""Build the analyzer views shared by the TraceReview API routes."""

from typing import Any, Dict

from ..analyzers.agent_config import AgentConfigAnalyzer
from ..analyzers.agent_context import AgentContextAnalyzer
from ..analyzers.conversation import ConversationAnalyzer
from ..analyzers.document_hierarchy import DocumentHierarchyAnalyzer
from ..analyzers.domain_envelopes import DomainEnvelopeTraceAnalyzer
from ..analyzers.extraction_timeline import ANALYZER_SCHEMA_VERSION, ExtractionTimelineAnalyzer
from ..analyzers.pdf_citations import PDFCitationsAnalyzer
from ..analyzers.supervisor_routing import SupervisorRoutingAnalyzer
from ..analyzers.token_analysis import TokenAnalysisAnalyzer
from ..analyzers.tool_calls import ToolCallAnalyzer
from ..analyzers.trace_summary import TraceSummaryAnalyzer
from ..utils.group_context import group_context_from_metadata


def build_trace_cache_entry(
    trace_id: str,
    trace_data: Dict[str, Any],
    effective_source: str,
) -> Dict[str, Any]:
    """Build the versioned analyzer views from one complete trace extraction."""
    raw_trace = trace_data["raw_trace"]
    observations = trace_data["observations"]
    scores = trace_data["scores"]

    # extract_complete_trace owns domain_envelope_analysis and computes it once.
    domain_envelope_analysis = trace_data["domain_envelope_analysis"]
    if not isinstance(domain_envelope_analysis, dict):
        raise ValueError("domain_envelope_analysis must be an object")

    conversation = ConversationAnalyzer.extract_conversation(
        raw_trace,
        observations,
        domain_envelope=domain_envelope_analysis,
    )
    tool_calls = ToolCallAnalyzer.extract_tool_calls(observations)
    pdf_citations = PDFCitationsAnalyzer.analyze(observations)
    token_analysis = TokenAnalysisAnalyzer.analyze(trace_data, observations)
    agent_context = AgentContextAnalyzer.analyze(
        trace_data,
        observations,
        domain_envelope=domain_envelope_analysis,
    )
    trace_summary = TraceSummaryAnalyzer.analyze(
        trace_data,
        observations,
        tool_calls_analysis=tool_calls,
        conversation=conversation,
        domain_envelope=domain_envelope_analysis,
    )
    domain_envelope = trace_summary["domain_envelope"]
    document_hierarchy = DocumentHierarchyAnalyzer.analyze(trace_data, observations)
    agent_configs = AgentConfigAnalyzer.extract_agent_configs(observations)
    supervisor_routing = SupervisorRoutingAnalyzer.analyze(observations)
    extraction_timeline = ExtractionTimelineAnalyzer.analyze(
        trace_id=trace_id,
        raw_trace=raw_trace,
        observations=observations,
        tool_calls_analysis=tool_calls,
    )

    raw_metadata = raw_trace.get("metadata") or {}
    metadata = trace_data["metadata"]
    summary = {
        "trace_id": trace_id,
        "trace_id_short": trace_data["trace_id_short"],
        "trace_name": metadata["trace_name"],
        "duration_seconds": metadata["duration_seconds"],
        "total_cost": metadata["total_cost"],
        "total_tokens": metadata["total_tokens"],
        "observation_count": metadata["observation_count"],
        "score_count": metadata["score_count"],
        "timestamp": metadata["timestamp"],
        "system_domain": raw_metadata.get("destination", "unknown"),
        "domain_envelope": DomainEnvelopeTraceAnalyzer.compact(domain_envelope),
    }

    return {
        "analyzer_schema_version": ANALYZER_SCHEMA_VERSION,
        "source": effective_source,
        "raw_trace": raw_trace,
        "observations": observations,
        "scores": scores,
        "trace_id_short": trace_data["trace_id_short"],
        "metadata": metadata,
        "analysis": {
            "summary": summary,
            "conversation": conversation,
            "tool_calls": tool_calls,
            "pdf_citations": pdf_citations,
            "token_analysis": token_analysis,
            "agent_context": agent_context,
            "trace_summary": trace_summary,
            "domain_envelope": domain_envelope,
            "document_hierarchy": document_hierarchy,
            "agent_configs": agent_configs,
            "supervisor_routing": supervisor_routing,
            "extraction_timeline": extraction_timeline,
            "group_context": group_context_from_metadata(raw_metadata),
        },
    }
