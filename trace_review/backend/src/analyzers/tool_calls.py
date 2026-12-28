"""
Tool Call Analyzer
Extracts and organizes tool calls from trace observations

Supports two trace formats:
1. Old format (CrewAI): TOOL type observations
2. New format (OpenAI Agents SDK): GENERATION observations where output.type == "function_call"
   - Tool calls appear in output field with type="function_call"
   - Flow step TOOL spans carry tool_call_id, including the terminal result.
   - Subsequent generations also carry function_call_output items with matching call_id.
"""
import ast
import hashlib
import io
import json
import re
import tokenize
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional

from .document_read_results import SECTION_ANSWER_CODES, SECTION_READ_RESULT_KEYS, section_read_display
from .domain_envelopes import DomainEnvelopeTraceAnalyzer
from .compact_validators import annotate_compact_validator_calls, extract_fast_path_decisions


def _load_rollup_config():
    """Load trace_review config lazily so standalone `analyzers.*` imports stay package-agnostic."""
    if __package__ and "." in __package__:
        from .. import config as trace_review_config
        return trace_review_config
    import config as trace_review_config  # type: ignore[import-not-found]
    return trace_review_config


class ToolResultParser:
    """
    Parse Python repr format tool results into structured JSON.

    Handles formats like:
    - summary='Found 5 chunks' hits=[ChunkHit(...), ...]
    - status='ok' data=[{...}] count=0 warnings=None
    """

    @classmethod
    def parse(cls, raw_result: str, tool_name: Optional[str] = None) -> Dict[str, Any]:
        """
        Parse a Python repr string into a structured dict.

        ``tool_name`` lets a section or subsection read be shown with its
        section fields, in the shape it was recorded in.

        Returns:
            {
                "parsed": {...},  # Parsed structure or None if parsing failed
                "summary": "...",  # Human-readable summary
                "raw": "...",  # Original raw string
                "parse_status": "full" | "partial" | "unparsed"  # Parsing success indicator
            }
        """
        if not raw_result:
            return {"parsed": None, "summary": "No result", "raw": "", "parse_status": "unparsed"}

        result = {
            "parsed": None,
            "summary": "",
            "raw": raw_result,
            "parse_status": "unparsed"
        }

        try:
            # Dict/list results can be JSON or the SDK's str(output) Python literal.
            if raw_result.strip().startswith("{") or raw_result.strip().startswith("["):
                try:
                    json_data = json.loads(raw_result)
                except json.JSONDecodeError:
                    json_data = ast.literal_eval(raw_result.strip())
                result["parsed"] = {"json_data": json_data}
                # Lookup and builder results (AgrQueryResult) arrive as compact JSON;
                # keep their warnings visible as the literal format does.
                warnings = cls._text_warnings(json_data)
                if warnings:
                    result["parsed"]["warnings"] = warnings
                result["summary"] = cls._generate_json_summary(json_data)
                section_reads = cls._section_reads(tool_name, json_data)
                answer = cls._section_answer(tool_name, json_data)
                if answer:
                    # The read asked for a name the paper does not have (or in several files);
                    # the model got the exact names back and the run went on.
                    result["parsed"]["section_answer"] = answer
                    result["summary"] = f"Answer: {answer['error_code']}. {answer['summary']}"
                if section_reads:
                    result["parsed"].update(section_reads)
                    result["summary"] = cls._generate_summary(
                        {"summary": json_data["summary"], **section_reads}
                        if isinstance(json_data.get("summary"), str) else section_reads,
                        raw_result,
                    )
                result["parse_status"] = "full"
                return result

            # Validator tool receipts arrive as a status header line followed by JSON.
            validator_receipt = cls._parse_validator_receipt(raw_result)
            if validator_receipt is not None:
                header_line, json_data = validator_receipt
                result["parsed"] = {
                    "header": header_line,
                    "json_data": json_data,
                }
                warnings = cls._text_warnings(json_data)
                if warnings:
                    result["parsed"]["warnings"] = warnings
                coverage = json_data.get("saved_artifact_input_coverage")
                if isinstance(coverage, Mapping):
                    result["parsed"]["saved_artifact_input_coverage"] = dict(coverage)
                result["summary"] = cls._generate_validator_receipt_summary(
                    header_line,
                    json_data,
                )
                result["parse_status"] = "full"
                return result

            # AgrQueryResult is a Pydantic model whose SDK string has literal
            # field values separated by whitespace. Parse every field exactly.
            if re.match(r"\s*status=", raw_result):
                parsed = cls._parse_literal_fields(raw_result)
                result["parsed"] = parsed
                result["summary"] = cls._generate_summary(parsed, raw_result)
                result["parse_status"] = "full"
                return result

            # Try to parse the Python repr structure
            parsed = cls._parse_repr(raw_result)
            result["parsed"] = parsed
            result["summary"] = cls._generate_summary(parsed, raw_result)

            # Determine parse status based on what was extracted
            result["parse_status"] = cls._determine_parse_status(parsed, raw_result)
        except Exception:
            # If parsing fails, just use the raw string
            result["summary"] = raw_result[:100] + "..." if len(raw_result) > 100 else raw_result
            result["parse_status"] = "unparsed"

        return result

    _VALIDATOR_RECEIPT_HEADER_RE = re.compile(
        r"^(?P<schema>[A-Za-z_][A-Za-z0-9_]*)\s+validator result:\s+status=(?P<status>[^\s.]+)\.?\s*$"
    )

    @classmethod
    def _parse_validator_receipt(cls, raw_result: str) -> Optional[tuple[str, Dict[str, Any]]]:
        """Parse '<Schema> validator result: status=...\\n{...json...}' receipts."""
        head, sep, tail = raw_result.strip().partition("\n")
        if not sep:
            return None
        header_line = head.strip()
        if not cls._VALIDATOR_RECEIPT_HEADER_RE.match(header_line):
            return None
        body = tail.strip()
        if not body.startswith("{"):
            return None
        json_data = json.loads(body)
        if not isinstance(json_data, dict):
            return None
        return header_line, json_data

    @classmethod
    def _generate_validator_receipt_summary(
        cls,
        header_line: str,
        json_data: Mapping[str, Any],
    ) -> str:
        parts = [header_line]
        coverage = json_data.get("saved_artifact_input_coverage")
        if isinstance(coverage, Mapping):
            returned = coverage.get("returned_candidate_count")
            total = coverage.get("total_candidate_count")
            withheld_reason = coverage.get("candidates_withheld_reason")
            if withheld_reason:
                parts.append(f"Input coverage: {returned}/{total} ({withheld_reason})")
            elif coverage.get("candidates_truncated"):
                parts.append(f"Input coverage: {returned}/{total} (truncated)")
        parts.extend(cls._warning_summaries(cls._text_warnings(json_data)))
        return " | ".join(parts)

    @classmethod
    def _section_answer(cls, tool_name: Optional[str], json_data: Any) -> Optional[Dict[str, Any]]:
        """A section read answered with section_not_found, section_ambiguous or unknown_file (0.12.0)."""
        if tool_name not in SECTION_READ_RESULT_KEYS or not isinstance(json_data, dict):
            return None
        code = json_data.get("error_code")
        if code not in SECTION_ANSWER_CODES:
            return None
        return {"error_code": code, "summary": json_data.get("summary") or ""}

    @classmethod
    def _section_reads(cls, tool_name: Optional[str], json_data: Any) -> Dict[str, Any]:
        """Section fields of a read_section/read_subsection result, either shape."""
        result_key = SECTION_READ_RESULT_KEYS.get(tool_name or "")
        if result_key is None or not isinstance(json_data, dict):
            return {}
        display = section_read_display(result_key, json_data.get(result_key))
        return {result_key: display} if display else {}

    @classmethod
    def _parse_literal_fields(cls, text: str) -> Dict[str, Any]:
        """Read top-level name=literal fields without evaluating traced code.

        Token boundaries preserve escaped quotes, Unicode, nested containers,
        and field-looking text inside strings. Nonliteral values fail closed.
        """
        tokens = [
            (token.type, token.string)
            for token in tokenize.generate_tokens(io.StringIO(text.strip()).readline)
            if token.type not in (tokenize.NEWLINE, tokenize.NL, tokenize.ENDMARKER)
        ]
        starts = []
        depth = 0
        for index, (kind, value) in enumerate(tokens):
            if (
                depth == 0
                and kind == tokenize.NAME
                and tokens[index + 1:index + 2] == [(tokenize.OP, "=")]
            ):
                starts.append(index)
            if kind == tokenize.OP:
                if value in ("[", "{", "("):
                    depth += 1
                elif value in ("]", "}", ")"):
                    depth -= 1
        if not starts or starts[0] != 0:
            raise ValueError("Expected literal result fields")
        result = {}
        for start, end in zip(starts, starts[1:] + [len(tokens)]):
            name = tokens[start][1]
            if name in result:
                raise ValueError("Duplicate result field")
            result[name] = ast.literal_eval(tokenize.untokenize(tokens[start + 2:end]))
        return result

    @classmethod
    def _determine_parse_status(cls, parsed: Dict, raw: str) -> str:
        """
        Determine how well the parsing succeeded.

        Returns:
            - "full": Successfully extracted meaningful structured data
            - "partial": Got some data but might be missing pieces
            - "unparsed": Couldn't extract any structured data
        """
        if not parsed:
            return "unparsed"

        # Check if we have any meaningful parsed content
        has_hits = bool(parsed.get("hits"))
        has_data = bool(parsed.get("data"))
        has_section = bool(parsed.get("section"))
        has_subsection = bool(parsed.get("subsection"))
        has_json = bool(parsed.get("json_data"))
        has_summary = bool(parsed.get("summary"))
        has_status = bool(parsed.get("status"))
        has_count = "count" in parsed

        # If we have structured data (hits, data, section, subsection, json), it's full
        if has_hits or has_data or has_section or has_subsection or has_json:
            return "full"

        # Check for empty result case: status='ok' with data=[] and count=0
        # This is a fully parsed empty result, not a partial parse
        if has_status and has_count and "data=[]" in raw:
            return "full"

        # If we have summary (from search_document), it's full even without hits
        # e.g., "Found 0 chunks" is a valid complete result
        if has_summary and ("hits=[]" in raw or "Found 0" in parsed.get("summary", "")):
            return "full"

        # If we have at least summary or status, it's partial
        if has_summary or has_status or has_count:
            return "partial"

        # Check if raw has patterns we should have caught
        unparsed_patterns = [
            "ChunkHit(",  # Should have extracted hits
            "SectionContent(",  # Should have extracted section
            "SubsectionContent(",  # Should have extracted subsection
            "data=[{",  # Should have extracted data array (non-empty)
        ]
        for pattern in unparsed_patterns:
            if pattern in raw:
                return "partial"  # We missed something

        # Nothing meaningful extracted
        return "unparsed"

    @classmethod
    def _generate_json_summary(cls, json_data: Any) -> str:
        """Generate a summary for JSON data."""
        if isinstance(json_data, dict):
            # Handle common patterns
            if "assistant" in json_data:
                return f"Handoff to: {json_data['assistant']}"
            if "error" in json_data:
                return f"Error: {json_data['error']}"
            if "status" in json_data:
                parts = [f"Status: {json_data['status']}"]
                if "count" in json_data:
                    parts.append(f"Count: {json_data['count']}")
                if json_data.get("partial_source_failure") is True:
                    parts.append("Partial source failure")
                if isinstance(json_data.get("lookup_failure_code"), str):
                    parts.append(f"Lookup failure: {json_data['lookup_failure_code']}")
                parts.extend(cls._warning_summaries(cls._text_warnings(json_data)))
                return " | ".join(parts)
            # Generic dict summary
            keys = list(json_data.keys())[:3]
            return f"JSON object with keys: {', '.join(keys)}"
        elif isinstance(json_data, list):
            return f"JSON array with {len(json_data)} items"
        else:
            return str(json_data)[:100]

    @classmethod
    def _parse_repr(cls, text: str) -> Dict[str, Any]:
        """
        Parse Python repr format into dict.

        Handles: field='value' field2=123 field3=[...] field4=ClassName(...)
        """
        result = {}

        # Pattern to match top-level field=value pairs
        # This handles: name='value', name=123, name=None, name=[...], name=ClassName(...)

        # First, extract simple key=value pairs at the top level
        # Match: word= followed by a value (string, number, None, list, or ClassName(...))

        # Extract summary if present
        summary_match = re.search(r"summary='([^']*)'", text)
        if summary_match:
            result["summary"] = summary_match.group(1)

        # Parse hits array for search_document
        if "hits=[" in text:
            result["hits"] = cls._parse_chunk_hits(text)

        # Parse SectionContent for read_section
        if "SectionContent(" in text:
            section_data = cls._parse_section_content(text)
            if section_data:
                result["section"] = section_data

        # Parse SubsectionContent for read_subsection
        if "SubsectionContent(" in text:
            subsection_data = cls._parse_subsection_content(text)
            if subsection_data:
                result["subsection"] = subsection_data

        return result

    @classmethod
    def _parse_section_content(cls, text: str) -> Optional[Dict]:
        """Parse SectionContent from read_section results."""
        try:
            # Extract section_title
            title_match = re.search(r"section_title='([^']*)'", text)
            section_title = title_match.group(1) if title_match else None

            # Extract page_numbers array
            pages_match = re.search(r"page_numbers=\[([^\]]*)\]", text)
            page_numbers = []
            if pages_match:
                pages_str = pages_match.group(1)
                page_numbers = [int(p.strip()) for p in pages_str.split(",") if p.strip().isdigit()]

            # Extract chunk_count
            chunk_match = re.search(r"chunk_count=(\d+)", text)
            chunk_count = int(chunk_match.group(1)) if chunk_match else None

            # Extract full content
            content_start = text.find("content=\"")
            if content_start == -1:
                content_start = text.find("content='")
            full_content = ""
            content_preview = ""
            if content_start != -1:
                quote_char = text[content_start + 8]  # " or '
                content_start += 9
                # Find the end of content (before ", chunk_count or closing paren)
                remaining = text[content_start:]
                # Look for ending pattern
                end_patterns = [f"{quote_char}, chunk_count", f"{quote_char})"]
                content_end = len(remaining)
                for pattern in end_patterns:
                    idx = remaining.find(pattern)
                    if idx != -1 and idx < content_end:
                        content_end = idx
                full_content = remaining[:content_end].replace("\\n", "\n")
                content_preview = full_content[:500]

            if section_title or page_numbers or chunk_count:
                return {
                    "section_title": section_title,
                    "page_numbers": page_numbers,
                    "chunk_count": chunk_count,
                    "content_preview": content_preview,
                    "full_content": full_content
                }
        except Exception:
            pass
        return None

    @classmethod
    def _parse_subsection_content(cls, text: str) -> Optional[Dict]:
        """Parse SubsectionContent from read_subsection results."""
        try:
            # Extract parent_section
            parent_match = re.search(r"parent_section='([^']*)'", text)
            parent_section = parent_match.group(1) if parent_match else None

            # Extract subsection
            subsection_match = re.search(r"subsection='([^']*)'", text)
            subsection = subsection_match.group(1) if subsection_match else None

            # Extract page_numbers array
            pages_match = re.search(r"page_numbers=\[([^\]]*)\]", text)
            page_numbers = []
            if pages_match:
                pages_str = pages_match.group(1)
                page_numbers = [int(p.strip()) for p in pages_str.split(",") if p.strip().isdigit()]

            # Extract chunk_count
            chunk_match = re.search(r"chunk_count=(\d+)", text)
            chunk_count = int(chunk_match.group(1)) if chunk_match else None

            # Extract full content (same logic as SectionContent)
            content_start = text.find("content=\"")
            if content_start == -1:
                content_start = text.find("content='")
            full_content = ""
            content_preview = ""
            if content_start != -1:
                quote_char = text[content_start + 8]  # " or '
                content_start += 9
                remaining = text[content_start:]
                end_patterns = [f"{quote_char}, chunk_count", f"{quote_char})"]
                content_end = len(remaining)
                for pattern in end_patterns:
                    idx = remaining.find(pattern)
                    if idx != -1 and idx < content_end:
                        content_end = idx
                full_content = remaining[:content_end].replace("\\n", "\n")
                content_preview = full_content[:500]

            if parent_section or subsection or page_numbers or chunk_count:
                return {
                    "parent_section": parent_section,
                    "subsection": subsection,
                    "page_numbers": page_numbers,
                    "chunk_count": chunk_count,
                    "content_preview": content_preview,
                    "full_content": full_content
                }
        except Exception:
            pass
        return None

    @classmethod
    def _parse_chunk_hits(cls, text: str) -> List[Dict]:
        """Parse ChunkHit objects from hits=[...]"""
        hits = []

        # Find all ChunkHit(...) blocks
        # The content field can contain newlines (\n) and other escaped chars
        # Format: ChunkHit(chunk_id='...', section_title='...', page_number=N, score=F, content='...')
        # Match content by finding the end pattern: '), ChunkHit or ')]

        # First, find all ChunkHit blocks by splitting on 'ChunkHit('
        chunks = text.split('ChunkHit(')

        for chunk in chunks[1:]:  # Skip first empty/header part
            try:
                # Find chunk_id
                chunk_id_match = re.search(r"chunk_id='([^']*)'", chunk)
                section_match = re.search(r"section_title='([^']*)'", chunk)
                page_match = re.search(r"page_number=(\d+)", chunk)
                score_match = re.search(r"score=([\d.]+)", chunk)

                # Content is trickier - it starts after "content='" or 'content="' and ends before closing
                # Try both single and double quotes
                content = ""
                content_start = chunk.find("content='")
                quote_char = "'"
                if content_start == -1:
                    content_start = chunk.find('content="')
                    quote_char = '"'

                if content_start != -1:
                    content_start += len("content='")  # Same length for both quote types
                    remaining = chunk[content_start:]

                    # Find the closing quote by looking for quote + ), which marks end of content
                    # Handle: '), or ')]  for single quotes, or "), or ")]  for double quotes
                    content_end = -1
                    end_patterns = [
                        f"{quote_char}), ",  # End before next field or ChunkHit
                        f"{quote_char})]",   # End of hits array
                        f"{quote_char})",    # End of ChunkHit
                        f"{quote_char}, doc_items=",  # End before doc_items field
                    ]
                    for end_pattern in end_patterns:
                        idx = remaining.find(end_pattern)
                        if idx != -1 and (content_end == -1 or idx < content_end):
                            content_end = idx

                    if content_end != -1:
                        content = remaining[:content_end]
                    else:
                        content = remaining[:200]  # Fallback: first 200 chars

                if chunk_id_match and section_match and page_match and score_match:
                    hit = {
                        "chunk_id": chunk_id_match.group(1),
                        "section_title": section_match.group(1),
                        "page_number": int(page_match.group(1)),
                        "score": float(score_match.group(1)),
                        "content": content.replace("\\n", "\n")[:500]  # Limit content length
                    }
                    hits.append(hit)
            except Exception:
                continue  # Skip malformed entries

        return hits

    @classmethod
    def _generate_summary(cls, parsed: Dict, raw: str) -> str:
        """Generate a human-readable summary from parsed data."""
        parts = []

        # For search_document results
        if "summary" in parsed:
            parts.append(parsed["summary"])

        if "hits" in parsed and parsed["hits"]:
            pages = sorted(set(h.get("page_number", 0) for h in parsed["hits"]))
            if pages:
                parts.append(f"Pages: {', '.join(map(str, pages))}")

        # For read_section results with SectionContent
        if "section" in parsed and parsed["section"]:
            section = parsed["section"]
            if section.get("section_title"):
                parts.append(f"Section: {section['section_title']}")
            if section.get("chunk_count"):
                parts.append(f"{section['chunk_count']} chunks")
            if section.get("page_numbers"):
                parts.append(f"Pages: {', '.join(map(str, section['page_numbers']))}")

        # For read_subsection results with SubsectionContent
        if "subsection" in parsed and parsed["subsection"]:
            subsection = parsed["subsection"]
            if subsection.get("parent_section") and subsection.get("subsection"):
                parts.append(f"Subsection: {subsection['parent_section']} > {subsection['subsection']}")
            elif subsection.get("subsection"):
                parts.append(f"Subsection: {subsection['subsection']}")
            if subsection.get("chunk_count"):
                parts.append(f"{subsection['chunk_count']} chunks")
            if subsection.get("page_numbers"):
                parts.append(f"Pages: {', '.join(map(str, subsection['page_numbers']))}")

        # For agr_curation_query results
        if "status" in parsed:
            parts.append(f"Status: {parsed['status']}")

        if "count" in parsed:
            parts.append(f"Count: {parsed['count']}")

        if (
            isinstance(parsed.get("data"), list)
            and parsed["data"]
            and isinstance(parsed["data"][0], dict)
        ):
            # Show first item's key info
            first = parsed["data"][0]
            if "symbol" in first:
                parts.append(f"Symbol: {first['symbol']}")
            elif "curie" in first:
                parts.append(f"Curie: {first['curie']}")

        parts.extend(cls._warning_summaries(parsed.get("warnings") or []))

        return " | ".join(parts) if parts else raw[:100]

    @staticmethod
    def _text_warnings(json_data: Any) -> List[str]:
        """Warnings of a result mapping, when they are a list of text."""
        warnings = json_data.get("warnings") if isinstance(json_data, dict) else None
        if isinstance(warnings, list) and all(isinstance(warning, str) for warning in warnings):
            return warnings
        return []

    @staticmethod
    def _warning_summaries(warnings: List[str]) -> List[str]:
        parts = []
        for warning in warnings:
            warning_parts = warning.split(":", 2)
            if (
                len(warning_parts) == 3
                and warning_parts[0] == "bulk_symbol_cap_applied"
            ):
                parts.append(
                    "Bulk symbols truncated: "
                    f"processed first {warning_parts[1]} of {warning_parts[2]}"
                )
            else:
                parts.append(f"Warning: {warning}")
        return parts


class ToolCallAnalyzer:
    """Analyzes tool calls in trace observations"""

    _AGENT_METADATA_KEYS = (
        "agent_name",
        "agent_id",
        "agent_key",
        "agent",
        "current_agent",
        "handoff_agent",
        "tool_agent_name",
        "validator_id",
        "validator_name",
    )
    _FAILED_OR_REJECTED_STATUSES = frozenset({
        "error",
        "upstream_error",
        "failed",
        "failure",
        "rejected",
        "refused",
        "denied",
        "forbidden",
        "blocked",
        "timeout",
        "timed_out",
        "invalid",
        "invalid_input",
        "invalid_request",
        "invalid_arguments",
        "unsupported_identifier",
        "cannot_complete",
        "unavailable",
        "service_unavailable",
        "cancelled",
        "canceled",
        "incomplete",
    })
    _REJECTED_STATUSES = frozenset({
        "rejected",
        "refused",
        "denied",
        "forbidden",
        "blocked",
        "invalid",
        "invalid_input",
        "invalid_request",
        "invalid_arguments",
        "unsupported_identifier",
    })
    _OK_STATUSES = frozenset({
        "ok",
        "success",
        "succeeded",
        "completed",
        "accepted",
        "verified",
    })

    @staticmethod
    def tool_call_selectors(
        tool_calls: List[Mapping[str, Any]],
        *,
        max_chars: Optional[int] = None,
    ) -> List[str]:
        """Return collision-free detail selectors aligned with every call's 0-based index.

        Generated ``index:`` and ``sha256:`` prefixes are reserved so literal IDs
        carrying those prefixes can never collide with generated fallback selectors.
        """
        final_candidates: List[Optional[str]] = []
        for tc in tool_calls:
            candidate: Optional[str] = None
            for key in ("call_id", "id"):
                value = str(tc.get(key) or "").strip()
                if value and value.upper() != "N/A":
                    if value.startswith(("index:", "sha256:")):
                        candidate = None
                    elif max_chars is not None and len(value) > max_chars:
                        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
                        candidate = f"sha256:{digest}"
                    else:
                        candidate = value
                    break
            final_candidates.append(candidate)

        counts = Counter(candidate for candidate in final_candidates if candidate is not None)
        return [
            candidate
            if candidate is not None and counts[candidate] == 1
            else f"index:{index}"
            for index, candidate in enumerate(final_candidates)
        ]

    @staticmethod
    def _obs_id(obs: Mapping[str, Any]) -> Optional[str]:
        for key in ("id", "observationId", "observation_id"):
            value = obs.get(key)
            if value is not None and str(value).strip():
                return str(value)
        return None

    @staticmethod
    def _parent_obs_id(obs: Mapping[str, Any]) -> Optional[str]:
        for key in ("parentObservationId", "parent_observation_id", "parentId", "parent_id"):
            value = obs.get(key)
            if value is not None and str(value).strip():
                return str(value)
        return None

    @staticmethod
    def _structured_contexts(obs: Mapping[str, Any]) -> List[Mapping[str, Any]]:
        """Extract structured metadata dicts from an observation without guessing."""
        metadata = obs.get("metadata")
        if not isinstance(metadata, Mapping):
            return []
        contexts: List[Mapping[str, Any]] = []
        cost_context = metadata.get("cost_context")
        if isinstance(cost_context, Mapping):
            contexts.append(cost_context)
        exported = metadata.get("attributes.metadata")
        if isinstance(exported, str):
            try:
                exported = json.loads(exported)
            except (ValueError, TypeError):
                exported = None
        if isinstance(exported, Mapping):
            exported_cost_context = exported.get("cost_context")
            if isinstance(exported_cost_context, Mapping):
                contexts.append(exported_cost_context)
            contexts.append(exported)
        attributes = metadata.get("attributes")
        if isinstance(attributes, Mapping):
            contexts.append(attributes)
        contexts.append(metadata)
        return contexts

    @classmethod
    def _agent_from_contexts(cls, contexts: List[Mapping[str, Any]]) -> Optional[str]:
        for context in contexts:
            for key in cls._AGENT_METADATA_KEYS:
                value = context.get(key)
                if isinstance(value, str):
                    cleaned = value.strip()
                    if cleaned and cleaned.lower() not in {"unknown", "n/a"}:
                        return cleaned
        return None

    @classmethod
    def _resolve_agent(
        cls,
        obs: Mapping[str, Any],
        observations_by_id: Mapping[str, Mapping[str, Any]],
    ) -> str:
        """Attribute a tool call observation to its owning agent/validator via structured metadata or enclosing spans."""
        chain: List[Mapping[str, Any]] = []
        current: Optional[Mapping[str, Any]] = obs
        visited: set[str] = set()
        while current is not None:
            current_id = cls._obs_id(current)
            if current_id is not None:
                if current_id in visited:
                    break
                visited.add(current_id)
            chain.append(current)
            parent_id = cls._parent_obs_id(current)
            current = observations_by_id.get(parent_id) if parent_id else None

        # 1. Direct structured metadata on the observation itself.
        direct_agent = cls._agent_from_contexts(cls._structured_contexts(chain[0]))
        if direct_agent:
            return direct_agent

        # 2. Nearest enclosing AGENT span (structured metadata or span name).
        for ancestor in chain[1:]:
            if str(ancestor.get("type") or "").upper() == "AGENT":
                ancestor_agent = cls._agent_from_contexts(cls._structured_contexts(ancestor))
                if ancestor_agent:
                    return ancestor_agent
                span_name = ancestor.get("name")
                if isinstance(span_name, str) and span_name.strip():
                    return span_name.strip()

        # 3. Nearest ancestor span carrying explicit structured agent metadata.
        for ancestor in chain[1:]:
            ancestor_agent = cls._agent_from_contexts(cls._structured_contexts(ancestor))
            if ancestor_agent:
                return ancestor_agent

        return "unknown"

    @staticmethod
    def _has_nonempty_value(value: Any) -> bool:
        if value is None or value is False:
            return False
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, (dict, list, tuple, set)):
            return len(value) > 0
        return True

    @staticmethod
    def _stringify_structured_field(value: Any) -> str:
        if isinstance(value, str):
            return value
        if isinstance(value, (dict, list)):
            try:
                return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                return str(value)
        return str(value)

    @staticmethod
    def _truncate_snippet(text: str, max_chars: int) -> str:
        cleaned = " ".join(str(text or "").split())
        if len(cleaned) <= max_chars:
            return cleaned
        if max_chars <= 3:
            return cleaned[:max_chars]
        return cleaned[: max_chars - 3] + "..."

    @staticmethod
    def _structured_result_mapping(tool_call: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
        tool_result = tool_call.get("tool_result")
        if isinstance(tool_result, Mapping):
            parsed = tool_result.get("parsed")
            if isinstance(parsed, Mapping):
                json_data = parsed.get("json_data")
                if isinstance(json_data, Mapping):
                    return json_data
                return parsed
        output = tool_call.get("output")
        if isinstance(output, Mapping) and output.get("type") != "function_call":
            return output
        return None

    @classmethod
    def classify_call_outcome(
        cls,
        tool_call: Mapping[str, Any],
        *,
        snippet_max_chars: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Classify a tool call using structured status and error fields only."""
        max_chars = (
            _load_rollup_config().get_trace_review_tool_rollup_error_snippet_max_chars()
            if snippet_max_chars is None
            else max(1, snippet_max_chars)
        )
        call_status = str(tool_call.get("status") or "").strip().lower()
        result_mapping = cls._structured_result_mapping(tool_call)
        result_status = (
            str(result_mapping.get("status") or "").strip().lower()
            if isinstance(result_mapping, Mapping)
            else ""
        )
        obs_level = str(tool_call.get("observation_level") or "").strip().upper()
        status_code = tool_call.get("status_code")

        has_failed_result_status = result_status in cls._FAILED_OR_REJECTED_STATUSES
        has_failed_call_status = call_status in cls._FAILED_OR_REJECTED_STATUSES
        has_false_flag = isinstance(result_mapping, Mapping) and (
            result_mapping.get("ok") is False
            or result_mapping.get("success") is False
            or result_mapping.get("accepted") is False
        )
        has_error_field = isinstance(result_mapping, Mapping) and (
            cls._has_nonempty_value(result_mapping.get("error"))
            or (
                isinstance(result_mapping.get("errors"), list)
                and len(result_mapping["errors"]) > 0
            )
        )
        has_error_code = isinstance(result_mapping, Mapping) and cls._has_nonempty_value(
            result_mapping.get("error_code")
        )
        has_rejection_reason = isinstance(result_mapping, Mapping) and (
            cls._has_nonempty_value(result_mapping.get("rejection_reason"))
            or cls._has_nonempty_value(result_mapping.get("refusal_reason"))
        )
        has_obs_error = obs_level == "ERROR"
        has_http_error = (
            isinstance(status_code, int)
            and not isinstance(status_code, bool)
            and status_code >= 400
        )

        is_rejected = (
            result_status in cls._REJECTED_STATUSES
            or call_status in cls._REJECTED_STATUSES
            or (isinstance(result_mapping, Mapping) and result_mapping.get("accepted") is False)
            or has_rejection_reason
        )
        failed_or_rejected = any((
            has_failed_result_status,
            has_failed_call_status,
            has_false_flag,
            has_error_field,
            has_error_code,
            has_rejection_reason,
            has_obs_error,
            has_http_error,
        ))

        if failed_or_rejected:
            if has_failed_result_status:
                effective_status = result_status
            elif result_status and result_status not in cls._OK_STATUSES:
                effective_status = result_status
            elif has_failed_call_status:
                effective_status = call_status
            elif is_rejected:
                effective_status = "rejected"
            else:
                effective_status = "error"
        elif result_status:
            effective_status = result_status
        elif call_status and call_status != "n/a":
            effective_status = call_status
        else:
            effective_status = "N/A"

        error_snippet = ""
        if failed_or_rejected:
            raw_snippet = ""
            if isinstance(result_mapping, Mapping):
                for key in ("error", "error_message", "rejection_reason", "refusal_reason"):
                    val = result_mapping.get(key)
                    if cls._has_nonempty_value(val):
                        raw_snippet = cls._stringify_structured_field(val)
                        break
                if (
                    not raw_snippet
                    and isinstance(result_mapping.get("errors"), list)
                    and result_mapping["errors"]
                ):
                    raw_snippet = cls._stringify_structured_field(result_mapping["errors"][0])
                if not raw_snippet and cls._has_nonempty_value(result_mapping.get("error_code")):
                    code = cls._stringify_structured_field(result_mapping.get("error_code"))
                    detail = next(
                        (
                            cls._stringify_structured_field(result_mapping.get(k))
                            for k in ("message", "detail", "summary")
                            if cls._has_nonempty_value(result_mapping.get(k))
                        ),
                        "",
                    )
                    raw_snippet = f"{code}: {detail}" if detail else code
                if not raw_snippet:
                    for key in ("message", "detail", "summary"):
                        val = result_mapping.get(key)
                        if cls._has_nonempty_value(val):
                            raw_snippet = cls._stringify_structured_field(val)
                            break
            if not raw_snippet and cls._has_nonempty_value(tool_call.get("observation_status_message")):
                raw_snippet = cls._stringify_structured_field(tool_call.get("observation_status_message"))
            if not raw_snippet and has_http_error:
                raw_snippet = f"HTTP {status_code}"
            if not raw_snippet:
                raw_snippet = f"status={effective_status}"
            error_snippet = cls._truncate_snippet(raw_snippet, max_chars)

        return {
            "failed_or_rejected": failed_or_rejected,
            "is_rejected": is_rejected,
            "status": effective_status,
            "error_snippet": error_snippet,
        }

    @classmethod
    def matches_status_filter(cls, tool_call: Mapping[str, Any], status_filter: str) -> bool:
        """Match a tool call against its canonical structured effective outcome."""
        normalized = status_filter.strip().lower()
        if not normalized:
            return True
        outcome = cls.classify_call_outcome(tool_call)
        effective_status = str(outcome["status"] or "").strip().lower()

        if normalized in {"failed_or_rejected", "failed"}:
            return bool(outcome["failed_or_rejected"])
        if normalized == "rejected":
            return bool(outcome["is_rejected"])
        if normalized in {"ok", "success", "succeeded"}:
            return (
                not outcome["failed_or_rejected"]
                and effective_status in cls._OK_STATUSES
            )
        return effective_status == normalized

    @classmethod
    def build_rollup(
        cls,
        tool_calls: List[Mapping[str, Any]],
        *,
        failed_limit: Optional[int] = None,
        snippet_max_chars: Optional[int] = None,
        group_limit: Optional[int] = None,
        selector_max_chars: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Build a compact, bounded whole-trace rollup using structured status and error fields only."""
        rollup_config = (
            _load_rollup_config()
            if failed_limit is None or snippet_max_chars is None or group_limit is None
            else None
        )
        effective_failed_limit = (
            rollup_config.get_trace_review_tool_rollup_failed_limit()
            if failed_limit is None
            else max(1, failed_limit)
        )
        effective_snippet_max_chars = (
            rollup_config.get_trace_review_tool_rollup_error_snippet_max_chars()
            if snippet_max_chars is None
            else max(1, snippet_max_chars)
        )
        effective_group_limit = (
            rollup_config.get_trace_review_tool_rollup_group_limit()
            if group_limit is None
            else max(1, group_limit)
        )

        selectors = cls.tool_call_selectors(tool_calls, max_chars=selector_max_chars)
        counts_by_tool: Dict[str, Dict[str, int]] = {}
        counts_by_agent_and_tool: Dict[tuple[str, str], Dict[str, int]] = {}
        failed_calls: List[Dict[str, Any]] = []
        failed_total = 0

        for index, tc in enumerate(tool_calls):
            tool_name = str(tc.get("name") or "unknown")
            agent = str(tc.get("agent") or "unknown")
            outcome = cls.classify_call_outcome(
                tc,
                snippet_max_chars=effective_snippet_max_chars,
            )
            is_failed = bool(outcome["failed_or_rejected"])

            tool_bucket = counts_by_tool.setdefault(
                tool_name,
                {"total": 0, "failed_or_rejected": 0},
            )
            tool_bucket["total"] += 1
            if is_failed:
                tool_bucket["failed_or_rejected"] += 1

            agent_tool_bucket = counts_by_agent_and_tool.setdefault(
                (agent, tool_name),
                {"total": 0, "failed_or_rejected": 0},
            )
            agent_tool_bucket["total"] += 1
            if is_failed:
                agent_tool_bucket["failed_or_rejected"] += 1

            if is_failed:
                failed_total += 1
                if len(failed_calls) < effective_failed_limit:
                    failed_calls.append({
                        "call_id": selectors[index],
                        "index": index,
                        "agent": agent,
                        "tool_name": tool_name,
                        "status": outcome["status"],
                        "error_snippet": outcome["error_snippet"],
                    })

        sorted_tool_groups = [
            {
                "tool_name": tool_name,
                "total": counts["total"],
                "failed_or_rejected": counts["failed_or_rejected"],
            }
            for tool_name, counts in sorted(
                counts_by_tool.items(),
                key=lambda item: (-item[1]["failed_or_rejected"], -item[1]["total"], item[0]),
            )
        ]
        sorted_agent_tool_groups = [
            {
                "agent": agent,
                "tool_name": tool_name,
                "total": counts["total"],
                "failed_or_rejected": counts["failed_or_rejected"],
            }
            for (agent, tool_name), counts in sorted(
                counts_by_agent_and_tool.items(),
                key=lambda item: (
                    -item[1]["failed_or_rejected"],
                    -item[1]["total"],
                    item[0][0],
                    item[0][1],
                ),
            )
        ]

        bounded_tool_groups = sorted_tool_groups[:effective_group_limit]
        bounded_agent_tool_groups = sorted_agent_tool_groups[:effective_group_limit]

        return {
            "total_calls": len(tool_calls),
            "failed_or_rejected_total": failed_total,
            "tool_group_total": len(sorted_tool_groups),
            "agent_tool_group_total": len(sorted_agent_tool_groups),
            "counts_by_tool": bounded_tool_groups,
            "counts_by_tool_truncated": len(sorted_tool_groups) > len(bounded_tool_groups),
            "counts_by_agent_and_tool": bounded_agent_tool_groups,
            "counts_by_agent_and_tool_truncated": (
                len(sorted_agent_tool_groups) > len(bounded_agent_tool_groups)
            ),
            "failed_or_rejected_calls": failed_calls,
            "failed_or_rejected_truncated": failed_total > len(failed_calls),
        }

    @staticmethod
    def _parse_time(time_val: Any) -> Optional[datetime]:
        """Parse timestamp string or return datetime object"""
        if not time_val:
            return None

        if isinstance(time_val, datetime):
            return time_val

        try:
            time_str = str(time_val)
            # Handle Z suffix for UTC
            if time_str.endswith('Z'):
                time_str = time_str[:-1] + '+00:00'
            return datetime.fromisoformat(time_str)
        except Exception:
            # Time parsing errors are expected for malformed trace data - silently return None
            return None

    @staticmethod
    def _calculate_duration(start: Any, end: Any) -> str:
        """Calculate duration string between two timestamps"""
        start_dt = ToolCallAnalyzer._parse_time(start)
        end_dt = ToolCallAnalyzer._parse_time(end)

        if not start_dt or not end_dt:
            return "N/A"

        duration = (end_dt - start_dt).total_seconds()
        if duration < 1:
            return f"{duration*1000:.0f}ms"
        return f"{duration:.2f}s"

    @staticmethod
    def _extract_tool_outputs(observations: List[Dict]) -> Dict[str, str]:
        """
        Extract tool outputs by call_id from all function_call_output entries.

        In OpenAI Agents SDK format, tool results appear in subsequent observation's
        input arrays as type="function_call_output" with a matching call_id.
        """
        outputs = {}
        step_outputs = {}
        for obs in observations:
            # A terminal flow step has a TOOL observation but no subsequent
            # supervisor generation carrying its function_call_output.
            if obs.get("type") == "TOOL":
                call_id = (obs.get("metadata") or {}).get("tool_call_id")
                result = obs.get("output")
                if call_id and result is not None:
                    step_outputs[call_id] = result if isinstance(result, str) else json.dumps(result)
            input_data = obs.get("input", [])
            if isinstance(input_data, list):
                for msg in input_data:
                    if not isinstance(msg, dict):
                        continue
                    if msg.get("type") == "function_call_output":
                        call_id = msg.get("call_id")
                        output = msg.get("output", "")
                        if call_id and call_id not in outputs:
                            outputs[call_id] = output
        return step_outputs | outputs

    @staticmethod
    def _extract_function_calls_from_generation(
        observation: Dict[str, Any], linked_step_ids: set[str],
    ) -> List[Dict[str, Any]]:
        """Return function calls recorded on a GENERATION observation.

        Older traces recorded function calls in ``output`` while Langfuse v4
        traces embed them in the ``input`` array alongside prior tool outputs.
        """
        function_calls: List[Dict[str, Any]] = []
        seen_keys: set[str] = set()

        def _append_candidates(candidate_data: Any, *, linked_only: bool = False) -> None:
            if isinstance(candidate_data, dict):
                candidates = [candidate_data]
            elif isinstance(candidate_data, list):
                candidates = [item for item in candidate_data if isinstance(item, dict)]
            else:
                return

            for candidate in candidates:
                if candidate.get("type") != "function_call":
                    continue
                if linked_only and candidate.get("call_id") not in linked_step_ids:
                    continue
                call_key = str(
                    candidate.get("call_id")
                    or candidate.get("id")
                    or f"{candidate.get('name')}:{candidate.get('arguments')}"
                )
                if call_key in seen_keys:
                    continue
                seen_keys.add(call_key)
                function_calls.append(candidate)

        output = observation.get("output")
        if isinstance(output, dict) and output.get("object") == "response":
            # Only ordered steps link a wrapped model request to its execution.
            _append_candidates(output.get("output"), linked_only=True)
        else:
            _append_candidates(output)
        _append_candidates(observation.get("input"))
        return function_calls

    @staticmethod
    def _detect_duplicates(tool_calls: List[Dict]) -> Dict:
        """
        Detect duplicate tool calls (same tool + same arguments).

        Returns summary of duplicates with counts and call details.
        """
        grouped = defaultdict(list)
        for tc in tool_calls:
            name = tc.get("name", "unknown")
            # Serialize input for comparison
            input_str = json.dumps(tc.get("input", {}), sort_keys=True)
            key = f"{name}:{input_str}"
            grouped[key].append(tc)

        duplicates = []
        for key, calls in grouped.items():
            if len(calls) > 1:
                name = calls[0].get("name", "unknown")
                input_args = calls[0].get("input", {})
                duplicates.append({
                    "tool_name": name,
                    "arguments": input_args,
                    "count": len(calls),
                    "call_ids": [c.get("call_id", "N/A") for c in calls],
                    "timestamps": [c.get("time", "N/A") for c in calls]
                })

        return {
            "has_duplicates": len(duplicates) > 0,
            "total_duplicate_groups": len(duplicates),
            "total_wasted_calls": sum(d["count"] - 1 for d in duplicates),
            "duplicates": sorted(duplicates, key=lambda x: -x["count"])
        }

    @staticmethod
    def extract_tool_calls(observations: List[Dict]) -> Dict:
        """
        Extract all tool calls with reasoning, URLs, methods, and status

        Supports two formats:
        1. Old format: TOOL type observations
        2. New format (OpenTelemetry/Langfuse): GENERATION observations where output.type == "function_call"

        Args:
            observations: List of all observations from trace

        Returns:
            Dictionary with total_count, unique_tools, and tool_calls list
        """
        tool_calls = []

        # Helper to get start time safely for sorting
        def get_start_time(obs):
            val = obs.get("startTime") or obs.get("start_time")
            if val:
                return str(val)
            return ""

        # Sort observations by time to ensure we process GENERATION before TOOL
        sorted_obs = sorted(observations, key=get_start_time)
        observations_by_id = {
            obs_key: obs
            for obs in observations
            if (obs_key := ToolCallAnalyzer._obs_id(obs)) is not None
        }

        # Keep track of generations for context
        # Key: observation_id, Value: Generation Observation
        generations_by_id = {}
        seen_function_call_keys = set()
        linked_step_ids = {
            call_id for obs in observations if obs.get("type") == "TOOL"
            if (call_id := (obs.get("metadata") or {}).get("tool_call_id"))
        }
        step_requests = {}

        # Key: parentObservationId, Value: Generation Observation (most recent sibling)
        last_sibling_generation = {}

        for obs in sorted_obs:
            obs_type = obs.get("type")
            obs_id = obs.get("id") or obs.get("observationId") or obs.get("observation_id")
            parent_id = (
                obs.get("parentObservationId")
                or obs.get("parent_observation_id")
                or obs.get("parentId")
                or obs.get("parent_id")
            )

            if obs_type == "GENERATION":
                # Store this generation by ID (for parent-child relationship)
                generations_by_id[obs_id] = obs
                # Store as potential sibling (for sibling relationship)
                if parent_id:
                    last_sibling_generation[parent_id] = obs
                gen_agent = ToolCallAnalyzer._resolve_agent(obs, observations_by_id)

                for fc_data in ToolCallAnalyzer._extract_function_calls_from_generation(obs, linked_step_ids):
                    # Extract tool call from GENERATION with function_call output
                    start_time = obs.get("startTime") or obs.get("start_time")
                    end_time = obs.get("endTime") or obs.get("end_time")

                    tool_name = fc_data.get("name", "unknown")
                    arguments_str = fc_data.get("arguments", "{}")

                    # Parse arguments JSON string
                    try:
                        arguments = (
                            json.loads(arguments_str)
                            if isinstance(arguments_str, str)
                            else arguments_str
                        )
                    except Exception:
                        arguments = {"raw": arguments_str}

                    call_key = str(
                        fc_data.get("call_id")
                        or fc_data.get("id")
                        or f"{obs_id}:{tool_name}:{json.dumps(arguments, sort_keys=True, default=str)}"
                    )
                    if call_key in seen_function_call_keys:
                        continue
                    seen_function_call_keys.add(call_key)

                    # Extract URL and method from arguments if present
                    url = arguments.get("url", "N/A")
                    method = arguments.get("method", "N/A")

                    # Get model from the generation
                    model = obs.get("model", "N/A")

                    call_id = fc_data.get("call_id")
                    if call_id in linked_step_ids:
                        step_requests[call_id] = {
                            "model": model, "name": tool_name, "input": arguments,
                            "url": url, "method": method, "agent": gen_agent,
                        }
                        continue

                    # Calculate duration
                    duration = ToolCallAnalyzer._calculate_duration(start_time, end_time)
                    resolved_call_id = fc_data.get("call_id") or fc_data.get("id") or "N/A"

                    tool_call = {
                        "time": start_time,
                        "duration": duration,
                        "model": model,
                        "agent": gen_agent,
                        "id": obs_id,
                        "name": tool_name,
                        "url": url,
                        "method": method,
                        "thought": "N/A",  # Function calls don't have explicit reasoning
                        "status": fc_data.get("status", "N/A"),
                        "status_code": "N/A",
                        "input": arguments,  # Use parsed arguments as input
                        "output": fc_data,
                        "call_id": resolved_call_id,
                    }
                    tool_calls.append(tool_call)

            elif obs_type == "TOOL":
                # Extract key information
                input_data = obs.get("input", {})
                output_data = obs.get("output", {})
                input_mapping = input_data if isinstance(input_data, dict) else {}
                
                # Get timestamps (try camelCase then snake_case)
                start_time = obs.get("startTime") or obs.get("start_time")
                end_time = obs.get("endTime") or obs.get("end_time")

                # Parse URL and method from calling string
                calling = input_mapping.get("calling", input_data if isinstance(input_data, str) else "")
                url = "N/A"
                method = "GET"

                if "url" in str(calling):
                    # Extract URL from arguments string
                    url_match = re.search(r"'url':\s*'([^']+)'", str(calling))
                    if url_match:
                        url = url_match.group(1)
                    method_match = re.search(r"'method':\s*'([^']+)'", str(calling))
                    if method_match:
                        method = method_match.group(1)

                # 1. Try to get reasoning and MODEL from related GENERATION (LLM thought)
                thought = "N/A"
                model = "N/A"
                gen_obs = None
                
                # Strategy A: Check if parent is the generation (Parent-Child)
                if parent_id and parent_id in generations_by_id:
                    gen_obs = generations_by_id[parent_id]
                # Strategy B: Check if there is a sibling generation (Sibling)
                elif parent_id and parent_id in last_sibling_generation:
                    gen_obs = last_sibling_generation[parent_id]
                
                if gen_obs:
                    gen_output = gen_obs.get("output")
                    # Extract thought from generation output if it contains "Action:"
                    if gen_output and isinstance(gen_output, dict) and "value" in gen_output:
                        text = gen_output["value"]
                        if "Action:" in text:
                            thought = text.split("Action:")[0].strip()
                    elif gen_output and isinstance(gen_output, str):
                        if "Action:" in gen_output:
                            thought = gen_output.split("Action:")[0].strip()
                            
                    # Extract Model
                    if gen_obs.get("model"):
                         model = gen_obs.get("model")
                    elif gen_obs.get("modelParameters") and isinstance(gen_obs.get("modelParameters"), dict):
                         model = gen_obs["modelParameters"].get("model", "N/A")
                    elif gen_obs.get("metadata", {}).get("model"):
                         model = gen_obs["metadata"]["model"]
                    elif gen_obs.get("metadata", {}).get("attributes", {}).get("llm.model_name"):
                         model = gen_obs["metadata"]["attributes"]["llm.model_name"]

                # 2. Fallback: Extract reasoning from tool_string in input (CrewAI specific)
                if thought == "N/A":
                    tool_string = input_mapping.get("tool_string", "")
                    if tool_string:
                        # Parse out the Thought line
                        lines = tool_string.split('\n')
                        for line in lines:
                            if line.strip().startswith('Thought:'):
                                thought = line.replace('Thought:', '').strip()
                                break
                        # If no explicit "Thought:" line, try taking text before Action
                        if thought == "N/A" and "Action:" in tool_string:
                            thought = tool_string.split("Action:")[0].strip()

                # Calculate duration
                duration = ToolCallAnalyzer._calculate_duration(start_time, end_time)
                tool_agent = ToolCallAnalyzer._resolve_agent(obs, observations_by_id)
                if tool_agent == "unknown" and gen_obs is not None:
                    tool_agent = ToolCallAnalyzer._resolve_agent(gen_obs, observations_by_id)

                tool_call = {
                    "time": start_time,
                    "duration": duration,
                    "model": model,
                    "agent": tool_agent,
                    "id": obs.get("id") or obs.get("observationId") or obs.get("observation_id"),
                    "name": obs.get("name"),
                    "url": url,
                    "method": method,
                    "thought": thought,
                    "status": output_data.get("status") if isinstance(output_data, dict) else "N/A",
                    "status_code": output_data.get("status_code") if isinstance(output_data, dict) else "N/A",
                    "input": input_data,
                    "output": output_data
                }
                if obs.get("level"):
                    tool_call["observation_level"] = str(obs.get("level"))
                status_message = obs.get("statusMessage") or obs.get("status_message")
                if status_message:
                    tool_call["observation_status_message"] = str(status_message)
                metadata = obs.get("metadata") or {}
                wait_ms = metadata.get("worker_pool_wait_ms")
                if type(wait_ms) in (float, int):
                    tool_call["worker_pool_wait_ms"] = wait_ms
                call_id = metadata.get("tool_call_id")
                if call_id:
                    tool_call["call_id"] = call_id
                tool_calls.append(tool_call)

        # Sort by time
        tool_calls.sort(key=lambda x: str(x["time"] or ""))

        # Extract tool outputs from function_call_output entries
        tool_outputs = ToolCallAnalyzer._extract_tool_outputs(observations)

        # Add tool_result to each call by matching call_id
        for tc in tool_calls:
            call_id = tc.get("call_id")
            if call_id in step_requests:
                step_request = dict(step_requests[call_id])
                step_agent = step_request.pop("agent", None)
                tc.update(step_request)
                if (not tc.get("agent") or tc.get("agent") == "unknown") and step_agent and step_agent != "unknown":
                    tc["agent"] = step_agent
            if call_id and call_id in tool_outputs:
                output_text = tool_outputs[call_id]

                # Parse the result into structured format
                parsed_result = ToolResultParser.parse(output_text, tool_name=tc.get("name"))

                tc["tool_result"] = {
                    "summary": parsed_result["summary"],
                    "parsed": parsed_result["parsed"],
                    "raw": parsed_result["raw"],
                    "parse_status": parsed_result["parse_status"]
                }
                tc["tool_result_length"] = len(output_text)
            else:
                tc["tool_result"] = None
                tc["tool_result_length"] = 0

            tool_result_for_domain = tc.get("tool_result")
            if isinstance(tool_result_for_domain, dict):
                parsed = tool_result_for_domain.get("parsed")
                if isinstance(parsed, dict) and "json_data" in parsed:
                    tool_result_for_domain = {
                        "summary": tool_result_for_domain.get("summary"),
                        "parsed": {"json_data": parsed["json_data"]},
                        "parse_status": tool_result_for_domain.get("parse_status"),
                    }

            domain_payload = {
                "input": tc.get("input"),
                "output": tc.get("output"),
                "tool_result": tool_result_for_domain,
            }
            domain_summary = DomainEnvelopeTraceAnalyzer.analyze_payload(
                domain_payload,
                source_name=f"tool_calls[{tc.get('call_id') or tc.get('id') or tc.get('name')}]",
            )
            tc["domain_envelope"] = DomainEnvelopeTraceAnalyzer.compact(domain_summary)

        from .extraction_followup import annotate
        annotate(tool_calls)
        from .review_assessments import annotate_review_assessments
        annotate_review_assessments(tool_calls)
        annotate_compact_validator_calls(tool_calls, observations=observations)
        fast_path_decisions = extract_fast_path_decisions(observations, tool_calls=tool_calls)

        # Detect duplicates
        duplicates_info = ToolCallAnalyzer._detect_duplicates(tool_calls)
        unique_tools = sorted(set(call["name"] for call in tool_calls if call["name"]))

        section_answers = {code: 0 for code in SECTION_ANSWER_CODES}
        for call in tool_calls:
            answer = ((call.get("tool_result") or {}).get("parsed") or {}).get("section_answer")
            if answer:
                section_answers[answer["error_code"]] += 1

        rollup = ToolCallAnalyzer.build_rollup(tool_calls)

        return {
            "total_count": len(tool_calls),
            "unique_tools": unique_tools,
            "tool_calls": tool_calls,
            "duplicates": duplicates_info,
            "section_answers": section_answers,
            "rollup": rollup,
            **({"fast_path_decisions": fast_path_decisions} if fast_path_decisions else {}),
        }

    @staticmethod
    def group_by_tool_name(tool_calls: List[Dict]) -> Dict[str, List[Dict]]:
        """Group tool calls by tool name"""
        grouped = {}
        for call in tool_calls:
            name = call.get("name", "unknown")
            if name not in grouped:
                grouped[name] = []
            grouped[name].append(call)
        return grouped

    @staticmethod
    def filter_by_status(tool_calls: List[Dict], status: str) -> List[Dict]:
        """Filter tool calls by status (ok, error, etc.)"""
        return [call for call in tool_calls if call.get("status") == status]
