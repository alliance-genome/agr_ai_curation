"""
Trace Summary Analyzer
Provides a comprehensive overview of a trace including all key metrics.

This analyzer combines data from multiple sources to give a complete
picture of what happened during an agent run.
"""
from typing import Dict, List, Any, Optional
from collections import defaultdict

from .conversation import ConversationAnalyzer
from .domain_envelopes import DomainEnvelopeTraceAnalyzer
from .tool_calls import ToolCallAnalyzer
from ..utils.group_context import group_context_from_metadata


class TraceSummaryAnalyzer:
    """Provides comprehensive trace summaries"""

    @classmethod
    def analyze(
        cls,
        trace: Dict,
        observations: List[Dict],
        *,
        tool_calls_analysis: Optional[Dict[str, Any]] = None,
        conversation: Optional[Dict[str, Any]] = None,
        domain_envelope: Optional[Dict[str, Any]] = None,
    ) -> Dict:
        """
        Generate a comprehensive trace summary.

        Args:
            trace: Complete trace data from Langfuse (raw_trace)
            observations: List of all observations

        Returns:
            Dictionary with complete trace summary including:
            - trace_info: Basic trace metadata
            - timing: Latency and duration info
            - cost: Cost breakdown
            - generations: Generation stats
            - tool_calls: Tool call summary
            - errors: Any errors detected
            - links: Useful links (Langfuse UI)
        """
        # Extract raw_trace if wrapped
        raw_trace = trace.get("raw_trace", trace)
        trace_metadata = raw_trace.get("metadata", {})

        # Basic trace info
        trace_info = {
            "trace_id": raw_trace.get("id"),
            "name": raw_trace.get("name"),
            "session_id": raw_trace.get("sessionId"),
            "user_id": raw_trace.get("userId"),
            "timestamp": raw_trace.get("timestamp"),
            "tags": raw_trace.get("tags", []),
            "environment": raw_trace.get("environment"),
            "bookmarked": raw_trace.get("bookmarked", False)
        }

        # Input/Output
        trace_input = raw_trace.get("input", {})
        trace_output = raw_trace.get("output")

        # Extract query from various possible locations
        if isinstance(trace_input, dict):
            query = trace_input.get("query") or trace_input.get("message") or "N/A"
            document_id = trace_input.get("document_id")
            document_name = trace_input.get("document_name")
        else:
            query = str(trace_input) if trace_input else "N/A"
            document_id = None
            document_name = None

        # Timing info
        timing = {
            "total_latency_seconds": raw_trace.get("latency", 0),
            "created_at": raw_trace.get("createdAt"),
            "updated_at": raw_trace.get("updatedAt")
        }

        # Cost info
        cost = {
            "total_cost": raw_trace.get("totalCost", 0),
            "currency": "USD"
        }

        # Generation stats
        generations = [o for o in observations if o.get("type") == "GENERATION"]
        generations.sort(key=lambda x: x.get("startTime", ""))

        total_prompt_tokens = 0
        total_completion_tokens = 0
        total_gen_cost = 0
        models_used = defaultdict(int)

        for gen in generations:
            total_prompt_tokens += gen.get("promptTokens", 0) or 0
            total_completion_tokens += gen.get("completionTokens", 0) or 0
            total_gen_cost += gen.get("calculatedTotalCost", 0) or 0
            models_used[gen.get("model", "unknown")] += 1

        generation_stats = {
            "total_generations": len(generations),
            "total_prompt_tokens": total_prompt_tokens,
            "total_completion_tokens": total_completion_tokens,
            "total_tokens": total_prompt_tokens + total_completion_tokens,
            "models_used": dict(models_used)
        }

        # Tool call summary
        if tool_calls_analysis is None:
            tool_calls_analysis = ToolCallAnalyzer.extract_tool_calls(observations)
        tool_counts = {
            tool_name: sum(
                1 for call in tool_calls_analysis.get("tool_calls", [])
                if call.get("name") == tool_name
            )
            for tool_name in tool_calls_analysis.get("unique_tools", [])
        }
        tool_summary = {
            "total_tool_calls": tool_calls_analysis.get("total_count", 0),
            "tool_counts": tool_counts,
            "unique_tools": tool_calls_analysis.get("unique_tools", []),
            "domain_envelope_tool_call_count": sum(
                1 for call in tool_calls_analysis.get("tool_calls", [])
                if call["domain_envelope"].get("found")
            ),
        }

        if domain_envelope is None:
            trace_scores = trace.get("scores")
            raw_scores = trace_scores if isinstance(trace_scores, list) else None
            domain_envelope = DomainEnvelopeTraceAnalyzer.analyze(
                raw_trace,
                observations,
                scores=raw_scores,
            )

        # Error detection
        errors = []
        context_overflow = False

        for gen in generations:
            # Check for context overflow (0 completion tokens with high prompt)
            if (gen.get("completionTokens", 0) or 0) == 0:
                prompt = gen.get("promptTokens", 0) or 0
                if prompt > 100000:
                    context_overflow = True
                    errors.append({
                        "type": "context_overflow",
                        "message": f"Context overflow detected: {prompt:,} tokens with 0 completion",
                        "generation_id": gen.get("id"),
                        "model": gen.get("model")
                    })

            # Check for error status
            status = gen.get("metadata", {}).get("status")
            if status and status != "completed":
                errors.append({
                    "type": "generation_error",
                    "message": f"Generation status: {status}",
                    "generation_id": gen.get("id"),
                    "status_message": gen.get("statusMessage")
                })

        # Detect paper-run safety budget stops recorded on root span or trace output
        # (even when the final model generation itself completed before crossing the USD limit).
        budget_error_recorded = False
        candidate_nodes: list[tuple[Optional[str], Dict[str, Any], Any, Optional[str]]] = []
        for obs in observations:
            if not isinstance(obs, dict):
                continue
            obs_meta = obs.get("metadata") if isinstance(obs.get("metadata"), dict) else {}
            obs_out = obs.get("output")
            if (
                obs_meta.get("paper_run_budget_exceeded") is True
                or obs_meta.get("failure_category") == "paper_run_budget_exceeded"
                or (
                    isinstance(obs_out, dict)
                    and obs_out.get("error_type") == "PaperRunBudgetExceededError"
                )
            ):
                candidate_nodes.append(
                    (obs.get("id"), obs_meta, obs_out, obs.get("statusMessage"))
                )
        trace_output = raw_trace.get("output")
        if (
            not candidate_nodes
            and (
                trace_metadata.get("paper_run_budget_exceeded") is True
                or trace_metadata.get("failure_category") == "paper_run_budget_exceeded"
                or (
                    isinstance(trace_output, dict)
                    and trace_output.get("error_type") == "PaperRunBudgetExceededError"
                )
            )
        ):
            candidate_nodes.append((None, trace_metadata, trace_output, None))

        for obs_id, node_meta, node_out, status_message in candidate_nodes:
            if budget_error_recorded:
                break
            out_dict = node_out if isinstance(node_out, dict) else {}
            limit_type = (
                out_dict.get("limit_type")
                or node_meta.get("budget_limit_type")
            )
            limit_val = out_dict.get("limit")
            if limit_val is None:
                limit_val = node_meta.get("budget_limit")
            observed_val = out_dict.get("observed")
            if observed_val is None:
                observed_val = node_meta.get("budget_observed")
            message = (
                out_dict.get("error")
                or status_message
                or f"Paper run safety budget exceeded ({limit_type or 'unknown'})"
            )
            error_entry: Dict[str, Any] = {
                "type": "paper_run_budget_exceeded",
                "error_type": "PaperRunBudgetExceededError",
                "message": message,
            }
            if limit_type is not None:
                error_entry["limit_type"] = limit_type
            if limit_val is not None:
                error_entry["limit"] = limit_val
            if observed_val is not None:
                error_entry["observed"] = observed_val
            if obs_id is not None:
                error_entry["observation_id"] = obs_id
            errors.append(error_entry)
            budget_error_recorded = True

        # Useful links
        html_path = raw_trace.get("htmlPath", "")
        langfuse_host = "http://localhost:3000"  # Default, could be configurable
        links = {
            "langfuse_trace": f"{langfuse_host}{html_path}" if html_path else None
        }

        # Agent metadata from trace
        agent_info = {
            "supervisor_agent": trace_metadata.get("supervisor_agent"),
            "supervisor_model": trace_metadata.get("supervisor_model"),
            "has_document": trace_metadata.get("has_document"),
            "sdk_info": trace_metadata.get("resourceAttributes", {})
        }

        # Extract clean response using ConversationAnalyzer
        if conversation is None:
            conversation = ConversationAnalyzer.extract_conversation(
                raw_trace,
                observations,
                domain_envelope=domain_envelope,
            )
        response_text = conversation.get("assistant_response", "")

        # Create response preview (first 500 chars)
        response_preview = response_text[:500] if response_text else None
        if response_preview and len(response_text) > 500:
            response_preview += "..."

        return {
            "trace_info": trace_info,
            "query": query,
            "document": {
                "id": document_id,
                "name": document_name
            } if document_id else None,
            # The paper files whose text the model was shown in this run (ids and names);
            # None for traces recorded before files were recorded.
            "files_read": trace_metadata.get("files_read"),
            # Configured reading scope and selected PDFDocumentFile IDs for this run;
            # None for traces recorded before per-session reading selection metadata.
            "reading_scope": trace_metadata.get("reading_scope"),
            "selected_file_ids": trace_metadata.get("selected_file_ids"),
            "response_preview": response_preview,
            "response_length": len(response_text) if response_text else 0,
            "timing": timing,
            "cost": cost,
            "generation_stats": generation_stats,
            "tool_summary": tool_summary,
            "domain_envelope": domain_envelope,
            "errors": errors,
            "has_errors": len(errors) > 0,
            "context_overflow_detected": context_overflow,
            "agent_info": agent_info,
            "group_context": group_context_from_metadata(trace_metadata),
            "links": links
        }

    @classmethod
    def get_quick_summary(cls, trace: Dict, observations: List[Dict]) -> str:
        """
        Generate a one-line summary of the trace.

        Args:
            trace: Complete trace data
            observations: List of all observations

        Returns:
            Human-readable one-line summary
        """
        analysis = cls.analyze(trace, observations)

        parts = [
            f"Trace {analysis['trace_info']['trace_id'][:8]}...",
            f"{analysis['generation_stats']['total_generations']} gens",
            f"{analysis['tool_summary']['total_tool_calls']} tools",
            f"${analysis['cost']['total_cost']:.4f}",
            f"{analysis['timing']['total_latency_seconds']:.1f}s"
        ]

        if analysis["has_errors"]:
            parts.append("ERRORS")

        if analysis["context_overflow_detected"]:
            parts.append("OVERFLOW")

        return " | ".join(parts)
