"""
Supervisor Routing Analyzer
Extracts and visualizes supervisor routing decisions from traces
"""
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


DIRECT_INTENT_PHASE = "Direct Chat Supervisor Intent"


class SupervisorRoutingAnalyzer:
    """Analyzes supervisor routing decisions in traces"""

    @staticmethod
    def parse_supervisor_json(raw_output: str) -> Optional[Dict]:
        """
        Parse JSON from supervisor output, handling markdown code blocks

        Args:
            raw_output: Raw output string from supervisor observation

        Returns:
            Parsed JSON dict or None if parsing fails
        """
        if not raw_output or not isinstance(raw_output, str):
            return None

        # Find JSON content (may be in markdown code block or raw JSON)
        json_start = raw_output.find('{')
        json_end = raw_output.rfind('}') + 1

        if json_start == -1 or json_end <= json_start:
            return None

        json_str = raw_output[json_start:json_end]

        try:
            return json.loads(json_str)
        except json.JSONDecodeError:
            return None

    @staticmethod
    def is_direct_chat_action(decision: Dict) -> bool:
        """Identify an intent decision, distinct from conventional actor/destination routing."""
        return (
            isinstance(decision, dict)
            and "actor" not in decision
            and "destination" not in decision
            and decision.get("action") in ("continue_review", "new_extraction")
            and isinstance(decision.get("explanation"), str)
        )

    @staticmethod
    def is_direct_continue_response(decision: Dict) -> bool:
        """Return True when parsed JSON matches DirectContinueResponse schema."""
        if not isinstance(decision, dict):
            return False
        selected_ids = decision.get("selected_evidence_record_ids")
        return (
            isinstance(decision.get("answer"), str)
            and isinstance(selected_ids, list)
            and all(isinstance(item, str) for item in selected_ids)
            and isinstance(decision.get("include_saved_values"), bool)
        )

    @staticmethod
    def is_routing_decision(decision: Dict) -> bool:
        """Return True when parsed JSON matches a supervisor routing decision shape."""
        if not isinstance(decision, dict):
            return False
        if "actor" in decision and not isinstance(decision["actor"], str):
            return False
        if "destination" in decision and not isinstance(decision["destination"], str):
            return False
        if "routing_plan" in decision and not isinstance(decision["routing_plan"], dict):
            return False
        actor = decision.get("actor")
        destination = decision.get("destination")
        has_str_actor = isinstance(actor, str) and bool(actor.strip())
        has_str_destination = isinstance(destination, str) and bool(destination.strip())
        if not (has_str_actor or has_str_destination):
            return False
        for optional_str_field in ("reasoning", "final_response"):
            value = decision.get(optional_str_field)
            if value is not None and not isinstance(value, str):
                return False
        return True

    @staticmethod
    def _find_phase_name(obs: Dict, obs_by_id: Dict[str, Dict]) -> str:
        """Walk parent observations to locate the enclosing direct-chat phase name."""
        current = obs
        visited = set()
        while isinstance(current, dict):
            name = str(current.get("name") or "")
            if DIRECT_INTENT_PHASE in name or "Direct Chat Supervisor Review Response" in name:
                return name
            parent_id = current.get("parentObservationId")
            if not parent_id or parent_id in visited:
                break
            visited.add(parent_id)
            current = obs_by_id.get(parent_id)
        return str(obs.get("name") or "")

    @staticmethod
    def _extract_text_from_message_items(items: List) -> str:
        """Extract assistant text parts from an OpenAI Responses message item list."""
        text_parts: List[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") in {"output_text", "text"} and isinstance(
                    part.get("text"), str
                ):
                    text_parts.append(part["text"])
        return "\n".join(text_parts)

    @classmethod
    def extract_raw_from_output(cls, output: Any) -> Optional[str]:
        """Extract raw or structured text payload from observation output."""
        if not output:
            return None

        try:
            if isinstance(output, str):
                output_data = json.loads(output)
            elif isinstance(output, (dict, list)):
                output_data = output
            else:
                return None

            if isinstance(output_data, list):
                return cls._extract_text_from_message_items(output_data)

            if not isinstance(output_data, dict):
                return None

            raw = output_data.get("raw")
            if isinstance(raw, str) and raw:
                return raw

            if cls.is_direct_chat_action(output_data) or cls.is_direct_continue_response(output_data):
                return json.dumps(output_data)

            # OpenAI Responses API output payload (list of assistant message items)
            response_items = output_data.get("output")
            if isinstance(response_items, list):
                return cls._extract_text_from_message_items(response_items)

            return ""
        except (json.JSONDecodeError, TypeError, AttributeError):
            return output if isinstance(output, str) else None

    @classmethod
    def find_all_supervisor_decisions(cls, observations: List[Dict]) -> List[Dict]:
        """
        Find ALL supervisor routing decisions in trace (initial + intermediate + synthesis)

        Args:
            observations: List of all observations

        Returns:
            List of dictionaries containing supervisor decisions with metadata
        """
        decisions = []

        # Pre-process to map parents to children (for model extraction) and id lookup
        children_by_parent = {}
        obs_by_id = {}
        for obs in observations:
            obs_id = obs.get("id")
            if obs_id:
                obs_by_id[obs_id] = obs
            p_id = obs.get("parentObservationId")
            if p_id:
                if p_id not in children_by_parent:
                    children_by_parent[p_id] = []
                children_by_parent[p_id].append(obs)

        for obs in observations:
            # Check GENERATION, CHAIN, and AGENT observations
            if obs.get("type") not in ["GENERATION", "CHAIN", "AGENT"]:
                continue

            # Extract raw output
            raw = cls.extract_raw_from_output(obs.get("output"))
            if not raw:
                continue

            # Parse JSON from raw output
            decision = cls.parse_supervisor_json(raw)
            if not isinstance(decision, dict):
                continue

            is_intent = cls.is_direct_chat_action(decision)
            is_direct_continue = cls.is_direct_continue_response(decision)
            phase_name = None
            if is_intent or is_direct_continue:
                phase_name = cls._find_phase_name(obs, obs_by_id)
                if is_intent and (
                    decision.keys() != {"action", "explanation"} or DIRECT_INTENT_PHASE not in phase_name
                ):
                    continue
            elif not cls.is_routing_decision(decision):
                continue

            # Extract model
            model = "N/A"
            # 1. Try direct on observation
            if obs.get("model"):
                 model = obs.get("model")
            elif obs.get("modelParameters") and isinstance(obs.get("modelParameters"), dict):
                 model = obs["modelParameters"].get("model", "N/A")
            elif obs.get("metadata", {}).get("model"):
                 model = obs["metadata"]["model"]
            elif obs.get("metadata", {}).get("attributes", {}).get("llm.model_name"):
                 model = obs["metadata"]["attributes"]["llm.model_name"]

            # 2. If not found, look at children (if this is an AGENT/CHAIN)
            if model == "N/A" and obs.get("id") in children_by_parent:
                for child in children_by_parent[obs.get("id")]:
                    if child.get("type") == "GENERATION":
                        child_model = child.get("model") or \
                                      (child.get("modelParameters") or {}).get("model") or \
                                      (child.get("metadata") or {}).get("model") or \
                                      ((child.get("metadata") or {}).get("attributes") or {}).get("llm.model_name")
                        if child_model:
                            model = child_model
                            break # Found one, good enough

            # Add metadata from observation
            decision_with_meta = {
                "observation_id": obs.get("id"),
                "observation_name": obs.get("name"),
                "observation_type": obs.get("type"),
                "timestamp": obs.get("startTime"),
                "model": model,
                **decision,  # Merge decision data
            }
            if phase_name is not None:
                decision_with_meta["phase_name"] = phase_name
            if is_direct_continue:
                decision_with_meta.setdefault(
                    "actor", "direct_chat_supervisor_review_response"
                )
                decision_with_meta.setdefault("destination", "continue_review")
                decision_with_meta["selected_evidence_record_ids"] = list(
                    decision["selected_evidence_record_ids"]
                )
                decision_with_meta["include_saved_values"] = bool(
                    decision["include_saved_values"]
                )

            decisions.append(decision_with_meta)

        return decisions

    @classmethod
    def deduplicate_decisions(cls, decisions: List[Dict]) -> List[Dict]:
        """
        Remove duplicate decisions (same content from different observations)

        CrewAI creates multiple observations for the same decision:
        - Crew_<uuid>.kickoff (CHAIN)
        - TaskName._execute_core (GENERATION/AGENT)

        Direct-chat actions and answers use their own structured fields for identity.
        Prefer decisions with valid models and _execute_core observations.

        Args:
            decisions: List of all decisions

        Returns:
            Deduplicated list of decisions
        """
        seen = {}

        for decision in decisions:
            # Create a unique key based on decision content (NOT timestamp, NOT model)
            actor = decision.get("actor") if isinstance(decision.get("actor"), str) else ""
            destination = decision.get("destination") if isinstance(decision.get("destination"), str) else ""
            reasoning = decision["reasoning"] if isinstance(decision.get("reasoning"), str) else ""
            final_response = decision["final_response"] if isinstance(decision.get("final_response"), str) else ""
            
            # Key uses content only
            if cls.is_direct_chat_action(decision):
                key = ("direct_chat_action", decision["action"], decision["explanation"])
            elif cls.is_direct_continue_response(decision):
                key = (
                    actor,
                    destination,
                    decision.get("answer", "")[:200],
                    tuple(decision.get("selected_evidence_record_ids") or ()),
                    bool(decision.get("include_saved_values", False)),
                )
            else:
                key = (actor, destination, reasoning[:200], final_response[:200])

            if key not in seen:
                seen[key] = decision
            else:
                existing = seen[key]
                should_replace = False
                
                # 1. Prefer having a model
                if decision.get("model") != "N/A" and existing.get("model") == "N/A":
                    should_replace = True
                # 2. If model status equivalent, prefer _execute_core over kickoff
                elif (decision.get("model") != "N/A") == (existing.get("model") != "N/A"):
                     obs_name = decision.get("observation_name", "")
                     existing_name = existing.get("observation_name", "")
                     if "_execute_core" in obs_name and "kickoff" in existing_name:
                         should_replace = True
                
                if should_replace:
                    seen[key] = decision
                # If not replacing, but current has model and existing doesn't, backfill it
                elif existing.get("model") == "N/A" and decision.get("model") != "N/A":
                    existing["model"] = decision["model"]

        return list(seen.values())

    @staticmethod
    def _parse_timestamp(value: Any) -> Optional[datetime]:
        """Normalize datetime or ISO-8601 string timestamps to UTC for comparison."""
        if isinstance(value, datetime):
            return (
                value.replace(tzinfo=timezone.utc)
                if value.tzinfo is None
                else value.astimezone(timezone.utc)
            )
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return None
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            try:
                parsed = datetime.fromisoformat(raw)
            except ValueError:
                return None
            return (
                parsed.replace(tzinfo=timezone.utc)
                if parsed.tzinfo is None
                else parsed.astimezone(timezone.utc)
            )
        return None

    @classmethod
    def categorize_decisions(cls, decisions: List[Dict]) -> Dict:
        """
        Categorize decisions into initial routing, sub-supervisor routing, and final synthesis

        Args:
            decisions: List of all supervisor decisions

        Returns:
            Dictionary with categorized decisions
        """
        # Deduplicate first to remove CrewAI observation duplicates
        decisions = cls.deduplicate_decisions(decisions)

        initial_routing = None
        final_synthesis = None
        sub_supervisor_routing = []
        direct_chat = []

        for decision in decisions:
            if cls.is_direct_chat_action(decision) or cls.is_direct_continue_response(decision):
                direct_chat.append(decision)
                continue

            actor = decision["actor"] if isinstance(decision.get("actor"), str) else ""
            destination = decision.get("destination") if isinstance(decision.get("destination"), str) else ""
            cand_ts = cls._parse_timestamp(decision.get("timestamp"))

            # Initial routing: supervisor actor (earliest valid timestamp wins)
            if "supervisor" in actor.lower():
                if initial_routing is None:
                    initial_routing = decision
                else:
                    curr_ts = cls._parse_timestamp(initial_routing.get("timestamp"))
                    if cand_ts is not None and (curr_ts is None or cand_ts < curr_ts):
                        initial_routing = decision

            # Final synthesis: synthesis_agent with direct_response destination (latest valid timestamp wins)
            elif actor == "synthesis_agent" and destination == "direct_response":
                if final_synthesis is None:
                    final_synthesis = decision
                else:
                    curr_ts = cls._parse_timestamp(final_synthesis.get("timestamp"))
                    if cand_ts is not None and (curr_ts is None or cand_ts > curr_ts):
                        final_synthesis = decision

            # Sub-supervisor routing: pdf_specialist, internal_db, external_db, etc.
            else:
                sub_supervisor_routing.append(decision)

        # Keep undated observations in input order before dated ones so they
        # cannot displace the latest timestamped decision in the summary.
        def direct_chat_order(item: Dict) -> tuple:
            timestamp = cls._parse_timestamp(item["timestamp"])
            return (timestamp is not None, timestamp)

        direct_chat.sort(key=direct_chat_order)
        return {
            "initial_routing": initial_routing,
            "final_synthesis": final_synthesis,
            "sub_supervisor_routing": sub_supervisor_routing,
            "direct_chat": direct_chat,
        }

    @classmethod
    def analyze(cls, observations: List[Dict]) -> Dict:
        """
        Complete analysis of supervisor routing

        Args:
            observations: List of all observations from trace

        Returns:
            Complete routing analysis with all decisions
        """
        # Find all supervisor decisions
        all_decisions = cls.find_all_supervisor_decisions(observations)

        # Categorize decisions
        categorized = cls.categorize_decisions(all_decisions)
        initial = categorized["initial_routing"]
        final = categorized["final_synthesis"]
        sub_supervisors = categorized["sub_supervisor_routing"]
        direct_chat = categorized["direct_chat"]
        actions = []
        responses = []
        for item in direct_chat:
            observation = {
                key: item[key]
                for key in ("observation_id", "observation_name", "phase_name", "timestamp", "model")
            }
            if cls.is_direct_chat_action(item):
                actions.append({
                    **observation,
                    "action": item["action"],
                    "explanation": item["explanation"],
                })
            else:
                responses.append({
                    **observation,
                    "answer": item["answer"],
                    "selected_evidence_record_ids": item["selected_evidence_record_ids"],
                    "include_saved_values": item["include_saved_values"],
                })

        # If we have initial routing, extract its fields
        if initial:
            raw_routing_plan = initial.get("routing_plan")
            routing_plan = raw_routing_plan if isinstance(raw_routing_plan, dict) else {}

            result = {
                "found": True,
                "reasoning": initial.get("reasoning", "N/A"),
                "model": initial.get("model", "N/A"),
                "routing_plan": {
                    "needs_pdf": routing_plan.get("needs_pdf", False),
                    "ontologies_needed": routing_plan.get("ontologies_needed", []),
                    "genes_to_lookup": routing_plan.get("genes_to_lookup", []),
                    "execution_order": routing_plan.get("execution_order", [])
                },
                "metadata": {
                    "destination": initial.get("destination", "N/A"),
                    "confidence": initial.get("confidence", "N/A"),
                    "query_type": initial.get("query_type", "N/A")
                },
                "immediate_response": initial.get("immediate_response"),
                "sub_supervisor_routing": sub_supervisors,  # NEW: Add sub-supervisor routing
                "direct_chat_actions": actions,
                "direct_continue_responses": responses,
            }

            # Add final synthesis if available
            if final:
                result["final_synthesis"] = {
                    "final_response": final.get("final_response"),
                    "sources_used": final.get("sources_used", []),
                    "confidence_level": final.get("confidence_level", "N/A"),
                    "model": final.get("model", "N/A")
                }

            return result

        if direct_chat:
            latest = direct_chat[-1]
            return {
                "found": True,
                "reasoning": None,
                "model": latest["model"],
                "routing_plan": None,
                "metadata": {
                    "destination": latest["action"] if cls.is_direct_chat_action(latest) else "continue_review",
                    "phase_name": latest["phase_name"],
                },
                "immediate_response": latest.get("answer"),
                "sub_supervisor_routing": sub_supervisors,
                "direct_chat_actions": actions,
                "direct_continue_responses": responses,
            }

        # No initial routing or direct-chat observation.
        return {
            "found": False,
            "reasoning": None,
            "routing_plan": None,
            "metadata": None,
            "immediate_response": None,
            "sub_supervisor_routing": [],
            "direct_chat_actions": [],
            "direct_continue_responses": [],
        }
