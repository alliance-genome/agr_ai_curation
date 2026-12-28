import json
import unittest

from src.analyzers.agent_context import AgentContextAnalyzer
from src.analyzers.conversation import ConversationAnalyzer
from src.analyzers.domain_envelopes import DomainEnvelopeTraceAnalyzer
from src.analyzers.pdf_citations import PDFCitationsAnalyzer
from src.analyzers.tool_calls import ToolCallAnalyzer, ToolResultParser
from src.analyzers.trace_summary import TraceSummaryAnalyzer
from src.utils.trace_output import extract_trace_response_text, is_trace_output_cacheable


class TraceReviewAnalyzerTests(unittest.TestCase):
    def test_unissued_evidence_selection_preserves_rejection_and_read_guidance(self):
        rejected = {
            "status": "needs_source_read", "error_code": "unissued_document_selection",
            "saved": False, "selection": {"chunk_index": 31, "span_index": 0},
            "message": "Nothing was saved. Call read_chunk, then explicitly resubmit.",
        }
        for serialized in (json.dumps(rejected), str(rejected)):
            result = ToolResultParser.parse(serialized)
            self.assertEqual(result["parse_status"], "full")
            self.assertEqual(result["parsed"]["json_data"], rejected)
            self.assertEqual(result["summary"], "Status: needs_source_read")
            self.assertNotIn("evidence_record_id", result["parsed"]["json_data"])

    def test_summary_group_context_uses_only_canonical_opaque_ids(self):
        for metadata, expected_groups in (
            ({"active_groups": ["group-alpha", "WB"]}, ["group-alpha", "WB"]),
            ({"active_groups": ["group-alpha"], "active_mods": ["MGI"]}, ["group-alpha"]),
            ({"active_groups": [], "active_mods": ["MGI"]}, []),
            ({"active_groups": None, "active_mods": ["MGI"]}, []),
            ({"active_mods": ["MGI"]}, []),
            ({}, []),
        ):
            with self.subTest(metadata=metadata):
                trace = self._make_trace({})
                trace["metadata"] = metadata

                result = TraceSummaryAnalyzer.analyze(trace, [])

                self.assertEqual(result["group_context"], {
                    "active_groups": expected_groups,
                    "injection_active": bool(expected_groups),
                    "group_count": len(expected_groups),
                })

    def test_summary_marks_has_errors_for_paper_run_cost_budget_stop_after_completed_generation(self):
        trace = self._make_trace({})
        observations = [
            {
                "id": "root-span-1",
                "type": "SPAN",
                "name": "supervisor_turn",
                "level": "ERROR",
                "statusMessage": (
                    "This paper run stopped because it reached the $15.00 USD safety cost limit "
                    "(estimated $15.40 USD spent). Any results already saved earlier in the run were preserved."
                ),
                "output": {
                    "status": "error",
                    "error": (
                        "This paper run stopped because it reached the $15.00 USD safety cost limit "
                        "(estimated $15.40 USD spent). Any results already saved earlier in the run were preserved."
                    ),
                    "error_type": "PaperRunBudgetExceededError",
                    "limit_type": "cost_usd",
                    "limit": 15.0,
                    "observed": 15.4,
                },
                "metadata": {
                    "paper_run_budget_exceeded": True,
                    "failure_category": "paper_run_budget_exceeded",
                    "budget_limit_type": "cost_usd",
                    "budget_limit": 15.0,
                    "budget_observed": 15.4,
                },
            },
            {
                "id": "gen-final-ok",
                "type": "GENERATION",
                "model": "gpt-test",
                "promptTokens": 5000,
                "completionTokens": 400,
                "metadata": {"status": "completed"},
            },
        ]

        result = TraceSummaryAnalyzer.analyze(trace, observations)

        self.assertTrue(result["has_errors"])
        budget_errors = [
            err for err in result["errors"] if err.get("type") == "paper_run_budget_exceeded"
        ]
        self.assertEqual(len(budget_errors), 1)
        self.assertEqual(budget_errors[0]["error_type"], "PaperRunBudgetExceededError")
        self.assertEqual(budget_errors[0]["limit_type"], "cost_usd")
        self.assertEqual(budget_errors[0]["limit"], 15.0)
        self.assertEqual(budget_errors[0]["observed"], 15.4)
        self.assertIn("$15.00 USD", budget_errors[0]["message"])

    def test_agent_context_surfaces_explicit_chat_route_metadata(self):
        trace = self._make_trace({})
        trace["metadata"] = {
            "chat_route_mode": "agent",
            "chat_route_target_id": "gene_validation",
        }

        result = AgentContextAnalyzer.analyze(trace, self._make_observations())

        self.assertEqual(result["trace_metadata"]["chat_route_mode"], "agent")
        self.assertEqual(
            result["trace_metadata"]["chat_route_target_id"], "gene_validation"
        )

    def test_agent_context_keeps_flow_route_metadata_without_generations(self):
        trace = self._make_trace({})
        trace["metadata"] = {
            "chat_route_mode": "flow",
            "chat_route_target_id": "flow-123",
        }

        result = AgentContextAnalyzer.analyze(trace, [])

        self.assertTrue(result["found"])
        self.assertEqual(result["trace_metadata"]["chat_route_mode"], "flow")
        self.assertEqual(result["trace_metadata"]["chat_route_target_id"], "flow-123")

    def test_rgd_go_paper_curator_precedes_generic_document_classification(self):
        instructions = (
            "You are the RGD GO Paper Curator. Read the active document and call "
            "stage_go_recommendation for evidence-backed GO candidates."
        )

        self.assertEqual(
            AgentContextAnalyzer._identify_agent_type(instructions, []),
            "rgd_go_paper_curator",
        )

    def test_rgd_go_paper_curator_is_identified_from_tools_without_instructions(self):
        tools = [{"name": "search_document"}, {"name": "stage_go_recommendation"}]

        self.assertEqual(
            AgentContextAnalyzer._identify_agent_type("", tools),
            "rgd_go_paper_curator",
        )

    def test_topic_tag_agent_precedes_generic_gene_expression_classification(self):
        instructions = (
            "You decide whether the document has gene expression data. Call "
            "stage_topic_entity_tag once."
        )

        self.assertEqual(
            AgentContextAnalyzer._identify_agent_type(instructions, []),
            "gene_expression_topic_tag",
        )

    def test_review_phase_embedding_an_extractor_prompt_stays_supervisor(self):
        instructions = (
            "<validation_review_protocol>Review the records.</validation_review_protocol> "
            "The extractor was told to call stage_topic_entity_tag once."
        )

        self.assertEqual(
            AgentContextAnalyzer._identify_agent_type(instructions, []),
            "supervisor",
        )

    def test_topic_tag_agent_is_identified_from_tools_without_instructions(self):
        tools = [{"name": "search_document"}, {"name": "stage_topic_entity_tag"}]

        self.assertEqual(
            AgentContextAnalyzer._identify_agent_type("", tools),
            "gene_expression_topic_tag",
        )

    def test_agent_context_surfaces_layout_u_developer_context_and_keeps_static_instructions(self):
        trace = self._make_trace({})
        observations = [
            {
                "id": "gen-sup",
                "type": "GENERATION",
                "startTime": "2026-12-04T00:00:01Z",
                "model": "gpt-6.2-sol",
                "metadata": {
                    "instructions": "You are the supervisor routing flow steps.",
                    "tools": [{"name": "ask_gene_specialist"}],
                },
                "input": [
                    {"role": "user", "content": "Run flow."},
                    {"role": "developer", "content": 'Loaded document name: "PaperA.pdf"'},
                ],
            },
            {
                "id": "gen-spec-1",
                "type": "GENERATION",
                "startTime": "2026-12-04T00:00:02Z",
                "model": "gpt-6.2-sol",
                "metadata": {
                    "instructions": "Static PDF document extractor instructions.",
                    "tools": [{"name": "search_document"}],
                },
                "input": [
                    {"role": "user", "content": "Extract genes."},
                    {
                        "role": "developer",
                        "content": [
                            {
                                "type": "input_text",
                                "text": 'You are helping the user with the document: "PaperA.pdf"',
                            }
                        ],
                    },
                ],
            },
            {
                "id": "gen-legacy",
                "type": "GENERATION",
                "startTime": "2026-12-04T00:00:03Z",
                "model": "gpt-6.1-sol",
                "metadata": {
                    "instructions": "Legacy allele validator instructions.",
                    "tools": [{"name": "agr_curation_query"}],
                },
                "input": [{"role": "user", "content": "Validate allele."}],
            },
        ]

        result = AgentContextAnalyzer.analyze(trace, observations)

        self.assertEqual(
            result["supervisor"]["full_instructions"],
            "You are the supervisor routing flow steps.",
        )
        self.assertEqual(
            result["supervisor"]["developer_context"],
            'Loaded document name: "PaperA.pdf"',
        )
        self.assertGreater(result["supervisor"]["developer_context_length"], 0)

        by_type = {spec["agent_type"]: spec for spec in result["specialists"]}
        self.assertEqual(
            by_type["pdf_specialist"]["full_instructions"],
            "Static PDF document extractor instructions.",
        )
        self.assertEqual(
            by_type["pdf_specialist"]["developer_context"],
            'You are helping the user with the document: "PaperA.pdf"',
        )
        self.assertIsNone(by_type["allele_specialist"]["developer_context"])
        self.assertEqual(by_type["allele_specialist"]["developer_context_length"], 0)

    def test_agent_context_surfaces_layout_u_developer_context_from_json_string_inputs(self):
        trace = self._make_trace({})
        observations = [
            {
                "id": "gen-sup-json",
                "type": "GENERATION",
                "startTime": "2026-12-05T00:00:01Z",
                "model": "gpt-6.2-sol",
                "metadata": {
                    "instructions": "You are the supervisor routing flow steps.",
                    "tools": [{"name": "ask_gene_specialist"}],
                },
                "input": json.dumps(
                    {
                        "messages": [
                            {"role": "user", "content": "Run flow."},
                            {"role": "developer", "content": 'Loaded document name: "PaperB.pdf"'},
                        ]
                    }
                ),
            },
            {
                "id": "gen-spec-json-input-key",
                "type": "GENERATION",
                "startTime": "2026-12-05T00:00:02Z",
                "model": "gpt-6.2-sol",
                "metadata": {
                    "instructions": "Static PDF document extractor instructions.",
                    "tools": [{"name": "search_document"}],
                },
                "input": json.dumps(
                    {
                        "input": [
                            {"role": "user", "content": "Extract genes."},
                            {
                                "role": "developer",
                                "content": [
                                    {
                                        "type": "input_text",
                                        "text": 'You are helping the user with the document: "PaperB.pdf"',
                                    }
                                ],
                            },
                        ]
                    }
                ),
            },
            {
                "id": "gen-spec-json-list",
                "type": "GENERATION",
                "startTime": "2026-12-05T00:00:03Z",
                "model": "gpt-6.2-sol",
                "metadata": {
                    "instructions": "Disease specialist instructions.",
                    "tools": [{"name": "agr_curation_query"}],
                },
                "input": json.dumps(
                    [
                        {"role": "user", "content": "Check disease."},
                        {"role": "developer", "content": "Disease ontology scope: DOID"},
                    ]
                ),
            },
            {
                "id": "gen-malformed-json",
                "type": "GENERATION",
                "startTime": "2026-12-05T00:00:04Z",
                "model": "gpt-6.1-sol",
                "metadata": {
                    "instructions": "Legacy allele validator instructions.",
                    "tools": [{"name": "agr_curation_query"}],
                },
                "input": "not-valid-json{",
            },
        ]

        result = AgentContextAnalyzer.analyze(trace, observations)

        self.assertEqual(
            result["supervisor"]["developer_context"],
            'Loaded document name: "PaperB.pdf"',
        )
        self.assertGreater(result["supervisor"]["developer_context_length"], 0)

        by_type = {spec["agent_type"]: spec for spec in result["specialists"]}
        self.assertEqual(
            by_type["pdf_specialist"]["developer_context"],
            'You are helping the user with the document: "PaperB.pdf"',
        )
        self.assertEqual(
            by_type["disease_specialist"]["developer_context"],
            "Disease ontology scope: DOID",
        )
        self.assertIsNone(by_type["allele_specialist"]["developer_context"])
        self.assertEqual(by_type["allele_specialist"]["developer_context_length"], 0)

    def _make_trace(self, output):
        return {
            "id": "trace-1234",
            "name": "chat: Example",
            "timestamp": "2026-03-26T00:00:00Z",
            "latency": 12.5,
            "input": {"message": "What genes are mentioned?"},
            "output": output,
            "metadata": {},
        }

    def _make_observations(self):
        return [
            {
                "id": "gen-1",
                "type": "GENERATION",
                "name": "OpenAI-generation",
                "startTime": "2026-03-26T00:00:01Z",
                "model": "gpt-4o",
                "input": [
                    {"role": "user", "content": "What genes are mentioned?"},
                    {
                        "type": "function_call",
                        "call_id": "call-search",
                        "name": "search_document",
                        "arguments": "{\"query\":\"gene symbols\"}",
                        "status": "completed",
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "call-search",
                        "output": "{'summary':'Found 1 chunks','hits':[]}",
                    },
                ],
                "output": {},
            },
            {
                "id": "gen-2",
                "type": "GENERATION",
                "name": "OpenAI-generation",
                "startTime": "2026-03-26T00:00:02Z",
                "model": "gpt-4o",
                "input": [
                    {"role": "user", "content": "What genes are mentioned?"},
                    {
                        "type": "function_call",
                        "call_id": "call-search",
                        "name": "search_document",
                        "arguments": "{\"query\":\"gene symbols\"}",
                        "status": "completed",
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "call-search",
                        "output": "{'summary':'Found 1 chunks','hits':[]}",
                    },
                    {
                        "type": "function_call",
                        "call_id": "call-read",
                        "name": "read_section",
                        "arguments": "{\"section_name\":\"Methods\"}",
                        "status": "completed",
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "call-read",
                        "output": "{'section': {'section_title': 'Methods'}}",
                    },
                ],
                "output": {},
            },
        ]

    def _make_pdf_observation(self, payload):
        return [
            {
                "id": "gen-pdf",
                "type": "GENERATION",
                "name": "OpenAI-generation",
                "startTime": "2026-03-26T00:00:03Z",
                "model": "gpt-4o",
                "input": [
                    {
                        "type": "function_call",
                        "call_id": "call-pdf",
                        "name": "ask_pdf_extraction_specialist",
                        "arguments": "{\"query\":\"methods citations\"}",
                        "status": "completed",
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "call-pdf",
                        "output": json.dumps(payload),
                    },
                ],
                "output": {},
            }
        ]

    def _make_domain_envelope(self):
        return {
            "envelope_id": "env-domain-1",
            "domain_pack_id": "agr.test.gene",
            "domain_pack_version": "0.7.0",
            "status": "validating",
            "schema_ref": {
                "schema_id": "gene-expression",
                "definition_state": "stable",
            },
            "objects": [
                {
                    "object_id": "gene-expression-object-1",
                    "object_type": "gene_expression",
                    "status": "needs_review",
                    "definition_state": "in_development",
                    "payload": {
                        "gene": {"symbol": "tmem67"},
                        "evidence": [{"snippet": "tmem67 expression"}],
                    },
                    "metadata": {"validation_state": "pending_reference_resolution"},
                }
            ],
            "validation_findings": [
                {
                    "finding_id": "finding-required-symbol",
                    "severity": "blocker",
                    "status": "open",
                    "code": "domain_envelope.required_field_missing",
                    "message": "Required export field is missing: gene.symbol.",
                    "field_ref": {
                        "object_ref": {
                            "object_id": "gene-expression-object-1",
                            "object_type": "gene_expression",
                        },
                        "field_path": "gene.symbol",
                    },
                }
            ],
            "history": [
                {
                    "event_id": "curator-edit-1",
                    "event_type": "curator_field_patch_accepted",
                    "actor_type": "human",
                    "actor_id": "curator@example.org",
                    "message": "Curator accepted field patch.",
                    "field_ref": {
                        "object_ref": {
                            "object_id": "gene-expression-object-1",
                            "object_type": "gene_expression",
                        },
                        "field_path": "gene.symbol",
                    },
                },
            ],
        }

    def _make_domain_envelope_tool_observations(self):
        return [
            {
                "id": "gen-domain",
                "type": "GENERATION",
                "name": "OpenAI-generation",
                "startTime": "2026-03-26T00:00:03Z",
                "model": "gpt-4o",
                "input": [
                    {"role": "user", "content": "Prepare these for curation."},
                    {
                        "type": "function_call",
                        "call_id": "call-domain-prep",
                        "name": "curation_prep",
                        "arguments": json.dumps({
                            "envelope_id": "env-domain-1",
                            "expected_revision": 1,
                        }),
                        "status": "completed",
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "call-domain-prep",
                        "output": json.dumps({
                            "envelope_refs": [
                                {
                                    "envelope_id": "env-domain-1",
                                    "envelope_revision": 2,
                                    "domain_pack_id": "agr.test.gene",
                                    "review_row_count": 1,
                                }
                            ],
                            "readiness_blockers": [
                                {
                                    "envelope_id": "env-domain-1",
                                    "object_id": "gene-expression-object-1",
                                    "field_path": "gene.symbol",
                                    "severity": "blocker",
                                    "status": "open",
                                    "code": "domain_envelope.required_field_missing",
                                    "message": "Required export field is missing: gene.symbol.",
                                }
                            ],
                            "submission_state": {
                                "target": "preview",
                                "status": "blocked",
                            },
                        }),
                    },
                ],
                "output": {},
            }
        ]

    def test_tool_calls_extract_from_generation_inputs_and_dedupe_repeated_calls(self):
        data = ToolCallAnalyzer.extract_tool_calls(self._make_observations())

        self.assertEqual(data["total_count"], 2)
        self.assertCountEqual(data["unique_tools"], ["search_document", "read_section"])

        by_call_id = {entry["call_id"]: entry for entry in data["tool_calls"]}
        self.assertEqual(by_call_id["call-search"]["name"], "search_document")
        self.assertEqual(by_call_id["call-read"]["name"], "read_section")
        self.assertIsNotNone(by_call_id["call-search"]["tool_result"])
        self.assertGreater(by_call_id["call-read"]["tool_result_length"], 0)

    def test_tool_result_parser_surfaces_bulk_symbol_truncation_warning(self):
        result = ToolResultParser.parse(
            "status='ok' data={'requested_count': 2, 'items': [{'symbol': 'wg'}]} "
            "count=1 warnings=['anatomy_lookup:no match for [x]', "
            "'bulk_symbol_cap_applied:2:3'] message=None"
        )

        self.assertEqual(
            result["parsed"]["warnings"],
            [
                "anatomy_lookup:no match for [x]",
                "bulk_symbol_cap_applied:2:3",
            ],
        )
        self.assertIn(
            "Bulk symbols truncated: processed first 2 of 3",
            result["summary"],
        )
        self.assertEqual(result["parse_status"], "full")

    def test_compact_json_lookup_result_keeps_count_and_warnings_visible(self):
        # AgrQueryResult model text: compact JSON with unset fields left out.
        fields = {"status": "ok", "data": {"items": [{"symbol": "wg"}]}, "count": 1,
                  "warnings": ["anatomy_lookup:no match for [x]", "bulk_symbol_cap_applied:2:3"],
                  "lookup_status": "success"}
        result = ToolResultParser.parse(json.dumps(fields, separators=(",", ":")))

        self.assertEqual(result["parse_status"], "full")
        self.assertEqual(result["parsed"]["json_data"], fields)
        self.assertEqual(result["parsed"]["warnings"], fields["warnings"])
        self.assertEqual(
            result["summary"],
            "Status: ok | Count: 1 | Warning: anatomy_lookup:no match for [x] | "
            "Bulk symbols truncated: processed first 2 of 3",
        )

    def test_partial_source_failure_survives_tool_and_sdk_output_extraction(self):
        payload = {"status": "ok", "lookup_status": "success", "count": 1,
                   "partial_source_failure": True, "partial_source_failure_handled": True}
        tool = {"type": "TOOL", "name": "lookup", "id": "tool-1",
                "metadata": {"tool_call_id": "lookup-1"}, "output": payload}
        generation = {"type": "GENERATION", "name": "OpenAI-generation", "id": "gen-1",
                      "input": [
                          {"type": "function_call", "name": "lookup", "call_id": "lookup-1",
                           "arguments": "{}", "status": "completed"},
                          {"type": "function_call_output", "call_id": "lookup-1",
                           "output": str(payload)},
                      ]}
        for observation in (tool, generation):
            with self.subTest(source=observation["type"]):
                data = ToolCallAnalyzer.extract_tool_calls([observation])
                call, = data["tool_calls"]
                self.assertEqual(call["call_id"], "lookup-1")
                self.assertEqual(call["tool_result"]["parsed"]["json_data"], payload)
                self.assertIn("Partial source failure", call["tool_result"]["summary"])

    def test_blocked_lookup_summary_identifies_configuration_failure(self):
        for code in ("lookup_provider_mapping_failed", "lookup_client_initialization_failed"):
            payload = {"status": "error", "lookup_status": "blocked", "failure_classification": "blocked",
                       "lookup_failure_code": code, "lookup_failure_handled": True}
            for serialized in (json.dumps(payload), str(payload)):
                result = ToolResultParser.parse(serialized)
                self.assertEqual(result["parsed"]["json_data"], payload)
                self.assertEqual(result["summary"], f"Status: error | Lookup failure: {code}")

    def test_structured_warnings_stay_in_json_data_only(self):
        fields = {"status": "ok", "warnings": [{"code": "partial"}]}
        result = ToolResultParser.parse(json.dumps(fields))

        self.assertEqual(result["parse_status"], "full")
        self.assertEqual(result["parsed"], {"json_data": fields})
        self.assertEqual(result["summary"], "Status: ok")

    def test_document_local_references_remain_exact_in_tool_diagnostics(self):
        selections = [{"chunk_index": 42, "span_index": 3}]
        payload = {"status": "verified", "selections": selections,
                   "verified_quote": "No β signal was observed."}
        arguments = {"entity": "example", "selections": selections}
        observations = [{"id": "local-reference-generation", "type": "GENERATION",
            "name": "OpenAI-generation", "startTime": "2026-10-16T12:00:00Z",
            "input": [
                {"type": "function_call", "name": "record_evidence", "call_id": "call-local",
                 "arguments": json.dumps(arguments), "status": "completed"},
                {"type": "function_call_output", "call_id": "call-local", "output": json.dumps(payload)},
            ], "output": {}}]
        result = ToolCallAnalyzer.extract_tool_calls(observations)
        self.assertEqual(result["total_count"], 1)
        self.assertIn("42", json.dumps(result["tool_calls"][0]))
        parsed = ToolResultParser.parse(json.dumps(payload))
        self.assertEqual(parsed["parse_status"], "full")
        self.assertEqual(parsed["parsed"]["json_data"], payload)

    def test_tool_calls_keep_repeated_no_id_calls_from_separate_generations(self):
        observations = [
            {
                "id": "gen-1",
                "type": "GENERATION",
                "name": "OpenAI-generation",
                "startTime": "2026-03-26T00:00:01Z",
                "input": [
                    {
                        "type": "function_call",
                        "name": "search_document",
                        "arguments": "{\"query\":\"gene symbols\"}",
                        "status": "completed",
                    }
                ],
                "output": {},
            },
            {
                "id": "gen-2",
                "type": "GENERATION",
                "name": "OpenAI-generation",
                "startTime": "2026-03-26T00:00:02Z",
                "input": [
                    {
                        "type": "function_call",
                        "name": "search_document",
                        "arguments": "{\"query\":\"gene symbols\"}",
                        "status": "completed",
                    }
                ],
                "output": {},
            },
        ]

        data = ToolCallAnalyzer.extract_tool_calls(observations)

        self.assertEqual(data["total_count"], 2)
        self.assertTrue(data["duplicates"]["has_duplicates"])
        self.assertEqual(data["duplicates"]["total_duplicate_groups"], 1)

    def test_tool_call_accepts_string_input_from_historic_observation(self):
        observations = [
            {
                "id": "tool-legacy",
                "type": "TOOL",
                "name": "fetch_url",
                "startTime": "2026-03-26T00:00:01Z",
                "endTime": "2026-03-26T00:00:02Z",
                "input": "calling={'url': 'https://example.org', 'method': 'POST'}",
                "output": "completed",
            }
        ]

        data = ToolCallAnalyzer.extract_tool_calls(observations)

        self.assertEqual(data["total_count"], 1)
        self.assertEqual(data["tool_calls"][0]["url"], "https://example.org")
        self.assertEqual(data["tool_calls"][0]["method"], "POST")
        self.assertEqual(data["tool_calls"][0]["input"], observations[0]["input"])

    def test_conversation_prefers_trace_response_text(self):
        conversation = ConversationAnalyzer.extract_conversation(
            self._make_trace({"response": "Final grounded answer", "response_length": 22}),
            self._make_observations(),
        )

        self.assertEqual(conversation["user_input"], "What genes are mentioned?")
        self.assertEqual(conversation["assistant_response"], "Final grounded answer")

    def test_conversation_prefers_trace_response_over_partial_generation_retry_text(self):
        observations = self._make_observations() + [
            {
                "id": "gen-3",
                "type": "GENERATION",
                "name": "OpenAI-generation",
                "startTime": "2026-03-26T00:00:03Z",
                "model": "gpt-4o",
                "input": [
                    {"role": "user", "content": "What genes are mentioned?"},
                    {
                        "role": "assistant",
                        "content": "It seems there was an issue retrieving the gene information.",
                    },
                ],
                "output": {},
            }
        ]

        conversation = ConversationAnalyzer.extract_conversation(
            self._make_trace(
                {
                    "response": "It seems there was an issue retrieving the gene information. Final grounded answer.",
                    "response_length": 86,
                }
            ),
            observations,
        )

        self.assertEqual(
            conversation["assistant_response"],
            "It seems there was an issue retrieving the gene information. Final grounded answer.",
        )

    def test_conversation_ignores_summary_only_trace_output(self):
        conversation = ConversationAnalyzer.extract_conversation(
            self._make_trace({"response_length": 22, "tool_calls": 2}),
            self._make_observations(),
        )

        self.assertEqual(conversation["assistant_response"], "N/A")

    def test_conversation_uses_chat_output_observation_after_placeholder_trace_output(self):
        observations = self._make_observations() + [
            {
                "id": "span-chat-output",
                "type": "SPAN",
                "name": "Chat Output",
                "startTime": "2026-03-26T00:00:03Z",
                "output": {"answer": "Final Chat Output answer"},
            }
        ]

        conversation = ConversationAnalyzer.extract_conversation(
            self._make_trace({"assistant_response": "N/A", "response_length": 24}),
            observations,
        )

        self.assertEqual(conversation["assistant_response"], "Final Chat Output answer")

        summary = TraceSummaryAnalyzer.analyze(
            {"raw_trace": self._make_trace({"assistant_response": "N/A", "response_length": 24})},
            observations,
        )

        self.assertEqual(summary["response_preview"], "Final Chat Output answer")
        self.assertEqual(summary["response_length"], len("Final Chat Output answer"))

    def test_conversation_ignores_unlabeled_observation_answer_as_final_output(self):
        observations = self._make_observations() + [
            {
                "id": "tool-pdf-answer",
                "type": "TOOL",
                "name": "PDF citation extraction",
                "startTime": "2026-03-26T00:00:03Z",
                "output": {"answer": "Internal specialist answer"},
            }
        ]

        conversation = ConversationAnalyzer.extract_conversation(
            self._make_trace({"response_length": 26}),
            observations,
        )

        self.assertEqual(conversation["assistant_response"], "N/A")

    def test_conversation_prefers_generation_output_over_partial_input_without_trace_output(self):
        observations = [
            {
                "id": "gen-1",
                "type": "GENERATION",
                "name": "OpenAI-generation",
                "startTime": "2026-03-26T00:00:03Z",
                "model": "gpt-4o",
                "input": [
                    {"role": "user", "content": "What genes are mentioned?"},
                    {"role": "assistant", "content": "Partial retry sentence"},
                ],
                "output": {"response": "Full final answer"},
            }
        ]

        conversation = ConversationAnalyzer.extract_conversation(
            self._make_trace({"response_length": 18}),
            observations,
        )

        self.assertEqual(conversation["assistant_response"], "Full final answer")

    def test_trace_summary_uses_v4_tool_call_extraction(self):
        summary = TraceSummaryAnalyzer.analyze(
            {"raw_trace": self._make_trace({"response": "Final grounded answer"})},
            self._make_observations(),
        )

        self.assertEqual(summary["tool_summary"]["total_tool_calls"], 2)
        self.assertCountEqual(
            summary["tool_summary"]["unique_tools"],
            ["search_document", "read_section"],
        )

    def test_trace_summary_reports_domain_envelope_identifiers_and_validation_findings(self):
        envelope = self._make_domain_envelope()
        summary = TraceSummaryAnalyzer.analyze(
            {"raw_trace": self._make_trace({"domain_envelopes": [envelope]})},
            self._make_domain_envelope_tool_observations(),
        )
        domain = summary["domain_envelope"]

        self.assertTrue(domain["found"])
        self.assertEqual(domain["envelope_ids"], ["env-domain-1"])
        self.assertIn("gene-expression-object-1", domain["object_ids"])
        self.assertIn("finding-required-symbol", domain["finding_ids"])
        self.assertIn("gene.symbol", domain["field_paths"])
        self.assertEqual(domain["summary"]["blocker_count"], 2)
        self.assertEqual(domain["validation_state_counts"]["pending_reference_resolution"], 1)
        self.assertEqual(domain["definition_state_counts"]["in_development"], 1)
        self.assertEqual(domain["definition_state_flags"][0]["object_id"], "gene-expression-object-1")
        self.assertEqual(domain["curator_edits"][0]["field_path"], "gene.symbol")
        self.assertEqual(summary["tool_summary"]["domain_envelope_tool_call_count"], 1)

    def test_domain_envelope_retains_selected_publication_and_pending_answer_state(self):
        envelope = self._make_domain_envelope()
        reference = {"artifact_id": "artifact", "fact_id": "publication", "manifest_sha256": "exact"}
        envelope["metadata"] = {"selected_projection": reference, "review_episode_id": "episode", "curator_revalidation_intent": {"fact_ids": ["intent"], "episode_id": "episode"}}
        envelope["validation_findings"][0]["details"] = {"machine_review": "pending", "selected_value": False}
        domain = DomainEnvelopeTraceAnalyzer.analyze_payload(envelope)
        self.assertEqual(domain["envelopes"][0]["selected_projection"], reference)
        self.assertEqual(domain["envelopes"][0]["review_episode_id"], "episode")
        self.assertEqual(domain["envelopes"][0]["curator_revalidation_intent"], {"fact_ids": ["intent"], "episode_id": "episode"})
        self.assertEqual(domain["validation_findings"][0]["machine_review"], "pending")
        self.assertIs(domain["validation_findings"][0]["selected_value"], False)

    def test_domain_envelope_reports_retained_curator_edits(self):
        edits = [
            {"record_object_id": "record-1", "object_id": "reference-1", "value_path": "name"},
            {"record_object_id": None, "object_id": "reference-2", "value_path": ""},
        ]
        envelope = {
            "envelope_id": "env-retired",
            "objects": [],
            "metadata": {"curator_edits_not_applied": edits},
        }

        domain = DomainEnvelopeTraceAnalyzer.analyze_payload([envelope, self._make_domain_envelope()])

        expected = [
            {**edit, "envelope_id": "env-retired", "source_path": "payload[0]"} for edit in edits
        ]
        for view in (domain, DomainEnvelopeTraceAnalyzer.compact(domain)):
            self.assertEqual(view["curator_edits_not_applied"], expected)
            self.assertEqual(view["summary"]["curator_edit_count"], 1)
        self.assertEqual([edit["event_id"] for edit in domain["curator_edits"]], ["curator-edit-1"])

    def test_domain_envelope_analyzer_surfaces_group_scoped_validator_audit(self):
        envelope = self._make_domain_envelope()
        envelope["metadata"] = {
            "validator_binding_audit": [
                {
                    "binding_id": "zfin_genotype_validation",
                    "target": {
                        "object_type": "gene_expression",
                        "field_path": "specimen_genomic_model",
                    },
                    "group_scope": {"required_any_active_group": ["ZFIN"]},
                    "authenticated_groups": ["ZFIN"],
                    "eligible": True,
                    "eligibility_reason": "group_scope_satisfied",
                    "group_context_identity": '["ZFIN"]',
                }
            ]
        }
        envelope["validation_findings"][0]["details"] = {
            "validation_metadata": {
                "validator_binding_id": "zfin_genotype_validation",
                "group_scope": {"required_any_active_group": ["ZFIN"]},
                "dispatch_context": {
                    "authenticated_groups": ["ZFIN"],
                    "group_context_identity": '["ZFIN"]',
                },
            }
        }

        domain = DomainEnvelopeTraceAnalyzer.analyze_payload(envelope)
        compact = DomainEnvelopeTraceAnalyzer.compact(domain)

        self.assertEqual(domain["summary"]["validator_group_scope_audit_count"], 2)
        self.assertIn(
            "group_scope_satisfied",
            {
                audit["eligibility_reason"]
                for audit in domain["validator_group_scope_audits"]
            },
        )
        self.assertIn(
            "finding-required-symbol",
            {
                audit["finding_id"]
                for audit in domain["validator_group_scope_audits"]
            },
        )
        self.assertTrue(
            all(
                audit["group_context_identity"] == '["ZFIN"]'
                for audit in compact["validator_group_scope_audits"]
            )
        )

    def test_trace_summary_includes_score_domain_envelope_signals(self):
        summary = TraceSummaryAnalyzer.analyze(
            {
                "raw_trace": self._make_trace({}),
                "scores": [
                    {
                        "id": "score-submission-state",
                        "metadata": {
                            "envelope_id": "env-score-1",
                            "object_id": "object-score-1",
                            "submission_state": {
                                "target": "production",
                                "status": "blocked",
                            },
                        },
                    }
                ],
            },
            [],
        )

        domain = summary["domain_envelope"]
        self.assertTrue(domain["found"])
        self.assertEqual(domain["envelope_ids"], ["env-score-1"])
        self.assertEqual(domain["object_ids"], ["object-score-1"])
        self.assertGreaterEqual(domain["summary"]["submission_state_count"], 1)

    def test_domain_envelope_analyzer_reports_top_level_curatable_objects(self):
        domain = DomainEnvelopeTraceAnalyzer.analyze_payload({
            "curatable_objects": [
                {
                    "pending_ref_id": "pending-gene-expression-1",
                    "object_type": "gene_expression",
                    "payload": {"gene": {"symbol": "tmem67"}},
                    "field_refs": [
                        {
                            "object_ref": {
                                "pending_ref_id": "pending-gene-expression-1",
                                "object_type": "gene_expression",
                            },
                            "field_path": "gene.symbol",
                        }
                    ],
                }
            ]
        })

        self.assertTrue(domain["found"])
        self.assertEqual(domain["summary"]["object_count"], 1)
        self.assertEqual(domain["object_ids"], [])
        self.assertEqual(domain["pending_ref_ids"], ["pending-gene-expression-1"])
        self.assertIn("gene.symbol", domain["field_paths"])
        self.assertEqual(domain["objects"][0]["pending_ref_id"], "pending-gene-expression-1")
        self.assertEqual(domain["objects"][0]["source_path"], "payload.curatable_objects[0]")

    def test_domain_envelope_analyzer_reads_materializer_completed_observation(self):
        observations = [
            {
                "id": "obs-materializer-completed",
                "type": "EVENT",
                "name": "gene_expression_materializer.completed",
                "output_summary": {
                    "preview": {
                        "materialized_envelope": {
                            "curatable_objects": [
                                {
                                    "pending_ref_id": "gene-expression-annotation-pef-1",
                                    "object_type": "GeneExpressionAnnotation",
                                    "payload": {
                                        "relation": {"name": "is_expressed_in"},
                                    },
                                    "evidence_record_ids": ["evidence-1"],
                                }
                            ]
                        }
                    }
                },
            }
        ]

        domain = DomainEnvelopeTraceAnalyzer.analyze(
            {"raw_trace": self._make_trace({"response": "Finalized."})},
            observations,
        )

        self.assertTrue(domain["found"])
        self.assertEqual(domain["summary"]["object_count"], 1)
        self.assertEqual(domain["pending_ref_ids"], ["gene-expression-annotation-pef-1"])
        self.assertEqual(domain["objects"][0]["object_type"], "GeneExpressionAnnotation")

    def test_tool_calls_report_domain_envelope_projection_blocker_and_submission_state(self):
        data = ToolCallAnalyzer.extract_tool_calls(self._make_domain_envelope_tool_observations())

        self.assertEqual(data["total_count"], 1)
        call = data["tool_calls"][0]
        domain = call["domain_envelope"]

        self.assertTrue(domain["found"])
        self.assertEqual(domain["envelope_ids"], ["env-domain-1"])
        self.assertEqual(domain["object_ids"], ["gene-expression-object-1"])
        self.assertIn("gene.symbol", domain["field_paths"])
        self.assertEqual(domain["summary"]["projection_count"], 1)
        self.assertEqual(domain["summary"]["blocker_count"], 1)
        self.assertEqual(domain["summary"]["submission_state_count"], 1)

    def test_domain_envelope_analyzer_uses_authoritative_paged_readiness_summary(self):
        summary = {
            "success": True,
            "session_id": "session-large",
            "section": "summary",
            "candidate_count": 6,
            "ready_count": 0,
            "blocker_count": 18,
            "domain_envelope_count": 2,
            "revision_set_sha256": "a" * 64,
            "readiness_token": f"v1.*.{'b' * 64}",
            "readiness_status": "blocked",
            "section_counts": {"candidates": 6, "blockers": 18},
        }
        blocker_page = {
            **summary,
            "section": "blockers",
            "items": [
                {
                    "candidate_id": f"candidate-{index}",
                    "envelope_id": "env-1" if index % 2 == 0 else "env-2",
                    "object_id": f"object-{index}",
                    "field_path": "symbol",
                    "code": f"fixture.blocker_{index}",
                    "message": f"Resolve blocker {index}.",
                }
                for index in range(4)
            ],
        }

        domain = DomainEnvelopeTraceAnalyzer.analyze_payload([summary, blocker_page])
        compact = DomainEnvelopeTraceAnalyzer.compact(domain)

        self.assertTrue(domain["found"])
        self.assertEqual(domain["envelope_ids"], ["env-1", "env-2"])
        self.assertEqual(domain["readiness_statuses"], ["blocked"])
        self.assertEqual(domain["summary"]["blocker_count"], 18)
        self.assertEqual(len(domain["blockers"]), 4)
        self.assertTrue(compact["has_blockers"])
        self.assertEqual(compact["readiness_statuses"], ["blocked"])

    def test_domain_envelope_analyzer_reads_definition_state_from_bounded_manifests(self):
        payload = {
            "success": True,
            "envelopes": [
                {
                    "envelope_id": "env-bounded",
                    "domain_pack_id": "fixture.pack",
                    "schema_ref": {
                        "type": "dict",
                        "sha256": "a" * 64,
                        "definition_state": "in_development",
                    },
                }
            ],
            "items": [
                {
                    "envelope_id": "env-bounded",
                    "object_id": "obj-bounded",
                    "object_type": "gene",
                    "schema_ref": {
                        "type": "dict",
                        "sha256": "b" * 64,
                        "definition_state": "deprecated",
                    },
                }
            ],
        }

        domain = DomainEnvelopeTraceAnalyzer.analyze_payload(payload)

        self.assertGreaterEqual(domain["definition_state_counts"]["in_development"], 1)
        self.assertGreaterEqual(domain["definition_state_counts"]["deprecated"], 1)
        self.assertTrue(
            {"domain_envelope.schema_ref", "domain_envelope.object.schema_ref"}.issubset(
                {flag["source"] for flag in domain["definition_state_flags"]}
            )
        )

    def test_domain_envelope_analyzer_uses_authoritative_envelope_state_summary(self):
        summary = {
            "success": True,
            "semantic_source": "domain_envelope.extracted_objects",
            "section": "summary",
            "envelope": {
                "envelope_id": "env-state",
                "envelope_revision": 9,
            },
            "readiness_status": "blocked",
            "blocker_count": 11,
            "section_counts": {
                "objects": 3,
                "validation_findings": 11,
                "history": 20,
            },
        }

        domain = DomainEnvelopeTraceAnalyzer.analyze_payload(summary)
        compact = DomainEnvelopeTraceAnalyzer.compact(domain)

        self.assertTrue(domain["found"])
        self.assertEqual(domain["envelope_ids"], ["env-state"])
        self.assertEqual(domain["readiness_statuses"], ["blocked"])
        self.assertEqual(domain["summary"]["blocker_count"], 11)
        self.assertTrue(compact["has_blockers"])

    def test_cache_policy_only_caches_finished_trace_outputs(self):
        self.assertTrue(is_trace_output_cacheable({"response": "final answer"}))
        self.assertTrue(is_trace_output_cacheable({"error": "boom"}))
        self.assertFalse(is_trace_output_cacheable({"response_length": 100, "tool_calls": 1}))
        self.assertFalse(is_trace_output_cacheable({"assistant_response": "N/A", "response_length": 3}))
        self.assertFalse(is_trace_output_cacheable({"response": "No final user-visible output was emitted."}))

    def test_trace_output_parses_stringified_json_payloads(self):
        payload = '{"response":"Final grounded answer","response_length":22}'

        self.assertEqual(extract_trace_response_text(payload), "Final grounded answer")

    def test_trace_output_unwraps_structured_response_values(self):
        payload = {
            "response": [
                {
                    "type": "message",
                    "content": [
                        {"type": "output_text", "text": "Final grounded answer"},
                    ],
                }
            ]
        }

        self.assertEqual(extract_trace_response_text(payload), "Final grounded answer")

    def test_trace_output_extracts_answer_and_nested_final_output_values(self):
        payload = {
            "output": {
                "final_output": {
                    "answer": "Nested final Chat Output answer",
                    "citations": [],
                    "sources": [],
                }
            },
            "assistant_response": "N/A",
        }

        self.assertEqual(extract_trace_response_text(payload), "Nested final Chat Output answer")

    def test_conversation_does_not_treat_history_assistant_turn_as_final_output(self):
        observations = [
            {
                "id": "gen-1",
                "type": "GENERATION",
                "name": "OpenAI-generation",
                "startTime": "2026-03-26T00:00:03Z",
                "model": "gpt-4o",
                "input": [
                    {"role": "user", "content": "Earlier question"},
                    {"role": "assistant", "content": "Earlier answer"},
                    {"role": "user", "content": "Current question"},
                ],
                "output": {},
            }
        ]

        conversation = ConversationAnalyzer.extract_conversation(
            {
                "id": "trace-1234",
                "name": "chat: Example",
                "timestamp": "2026-03-26T00:00:00Z",
                "latency": 12.5,
                "input": {"message": "Current question"},
                "output": {"response_length": 12},
                "metadata": {},
            },
            observations,
        )

        self.assertEqual(conversation["assistant_response"], "N/A")

    def test_pdf_citations_detects_numeric_and_superscript_markers_with_mapped_bibliography(self):
        observations = self._make_pdf_observation(
            {
                "answer": "The methods cite prior protocols¹ and antibody prep [2,3].",
                "citations": [
                    {
                        "chunk_id": "methods-1",
                        "section_title": "Methods",
                        "page_number": 4,
                        "source": "pdf",
                        "text": "Larvae were staged as described<sup>1</sup> and stained [2,3].",
                    },
                    {
                        "chunk_id": "refs-1",
                        "section_title": "References",
                        "page_number": 9,
                        "source": "pdf",
                        "text": (
                            "References\n"
                            "1. Brand AH and Perrimon N. Targeted gene expression.\n"
                            "2. Smith J. Antibody preparation.\n"
                            "3. Jones K. Imaging protocol."
                        ),
                    },
                ],
            }
        )

        data = PDFCitationsAnalyzer.analyze(observations)
        diagnostics = data["citation_number_diagnostics"]

        self.assertTrue(data["found"])
        self.assertEqual(diagnostics["marker_numbers"], [1, 2, 3])
        self.assertEqual(diagnostics["bibliography_entry_numbers"], [1, 2, 3])
        self.assertEqual(diagnostics["mapping_status"], "mapped")
        self.assertCountEqual(
            diagnostics["marker_styles"],
            ["bracketed", "html_superscript", "unicode_superscript"],
        )

    def test_pdf_citations_reports_missing_bibliography_for_numeric_markers(self):
        observations = self._make_pdf_observation(
            {
                "answer": "The methods cite a previous protocol [4].",
                "citations": [
                    {
                        "chunk_id": "methods-1",
                        "section_title": "Methods",
                        "page_number": 4,
                        "source": "pdf",
                        "text": "The protocol follows a published staining method [4].",
                    }
                ],
            }
        )

        diagnostics = PDFCitationsAnalyzer.analyze(observations)["citation_number_diagnostics"]

        self.assertTrue(diagnostics["markers_found"])
        self.assertFalse(diagnostics["bibliography_found"])
        self.assertEqual(diagnostics["marker_numbers"], [4])
        self.assertEqual(diagnostics["missing_marker_numbers"], [4])
        self.assertEqual(diagnostics["mapping_status"], "missing_bibliography")

    def test_pdf_citations_rejects_malformed_citations_payload(self):
        observations = self._make_pdf_observation(
            {
                "answer": "The PDF specialist returned malformed citation data [1].",
                "citations": "not-a-list",
            }
        )

        with self.assertRaisesRegex(TypeError, "citations.*list"):
            PDFCitationsAnalyzer.analyze(observations)

    def test_pdf_citations_ignores_parenthetical_years(self):
        observations = self._make_pdf_observation(
            {
                "answer": "The strain was curated in 2024 (2024) using protocol (12).",
                "citations": [
                    {
                        "chunk_id": "methods-1",
                        "section_title": "Methods",
                        "page_number": 4,
                        "source": "pdf",
                        "text": "The revised workflow was published in 2024 (2024) and reused protocol (12).",
                    },
                    {
                        "chunk_id": "refs-1",
                        "section_title": "References",
                        "page_number": 9,
                        "source": "pdf",
                        "text": "References\n12. Smith J. Protocol details.",
                    },
                ],
            }
        )

        diagnostics = PDFCitationsAnalyzer.analyze(observations)["citation_number_diagnostics"]

        self.assertEqual(diagnostics["marker_numbers"], [12])
        self.assertEqual(diagnostics["mapping_status"], "mapped")

    def test_pdf_citations_rejects_invalid_marker_ranges(self):
        observations = self._make_pdf_observation(
            {
                "answer": "The methods include an invalid marker range [5-3] and valid range [6-7].",
                "citations": [
                    {
                        "chunk_id": "methods-1",
                        "section_title": "Methods",
                        "page_number": 4,
                        "source": "pdf",
                        "text": "The invalid marker [5-3] should not map, but [6-7] should.",
                    },
                    {
                        "chunk_id": "refs-1",
                        "section_title": "References",
                        "page_number": 9,
                        "source": "pdf",
                        "text": (
                            "References\n"
                            "6. Chen L. Valid protocol.\n"
                            "7. Patel R. Valid imaging."
                        ),
                    },
                ],
            }
        )

        diagnostics = PDFCitationsAnalyzer.analyze(observations)["citation_number_diagnostics"]

        self.assertEqual(diagnostics["marker_numbers"], [6, 7])
        self.assertEqual(diagnostics["mapping_status"], "mapped")

    def test_pdf_citations_reports_ambiguous_bibliography_status(self):
        observations = self._make_pdf_observation(
            {
                "answer": "The methods cite prior work [2].",
                "citations": [
                    {
                        "chunk_id": "methods-1",
                        "section_title": "Methods",
                        "page_number": 3,
                        "source": "pdf",
                        "text": "The strain construction followed prior work [2].",
                    },
                    {
                        "chunk_id": "refs-1",
                        "section_title": "References",
                        "page_number": 8,
                        "source": "pdf",
                        "text": (
                            "References\n"
                            "2. Smith J. Strain construction.\n"
                            "2. Smyth J. Similar numbered entry."
                        ),
                    },
                ],
            }
        )

        diagnostics = PDFCitationsAnalyzer.analyze(observations)["citation_number_diagnostics"]

        self.assertTrue(diagnostics["bibliography_found"])
        self.assertEqual(diagnostics["marker_numbers"], [2])
        self.assertEqual(diagnostics["ambiguous_marker_numbers"], [2])
        self.assertEqual(diagnostics["mapping_status"], "ambiguous")

    def test_pdf_citations_keeps_empty_diagnostics_for_traces_without_citation_data(self):
        data = PDFCitationsAnalyzer.analyze([])

        self.assertFalse(data["found"])
        self.assertEqual(data["total_citations"], 0)
        self.assertEqual(
            data["citation_number_diagnostics"]["mapping_status"],
            "no_markers",
        )

    def test_pdf_citations_does_not_count_bibliography_entries_as_markers(self):
        observations = self._make_pdf_observation(
            {
                "answer": "The PDF specialist found the reference list.",
                "citations": [
                    {
                        "chunk_id": "refs-1",
                        "section_title": "References",
                        "page_number": 8,
                        "source": "pdf",
                        "text": "References\n[1] Smith J. A numbered bibliography entry.",
                    }
                ],
            }
        )

        diagnostics = PDFCitationsAnalyzer.analyze(observations)["citation_number_diagnostics"]

        self.assertFalse(diagnostics["markers_found"])
        self.assertTrue(diagnostics["bibliography_found"])
        self.assertEqual(diagnostics["bibliography_entry_numbers"], [1])
        self.assertEqual(diagnostics["mapping_status"], "no_markers")


class LiteralToolResultTests(unittest.TestCase):
    def test_literal_result_fields_preserve_nested_values_and_escapes(self):
        fields = {
            'status': 'ok',
            'data': {'detail': {'content': 'Ω 😀 O\'Brien "quoted" \\ \n count=99 data={}',
                                'next_cursor': 100, 'complete': False}},
            'count': 1, 'warnings': ['brackets [x] and message=None'],
            'message': 'exact message', 'lookup_status': 'success',
            'coverage': {'missing': None, 'rows': [{'values': [1, True, False]}]},
        }
        raw = ' '.join(f'{key}={value!r}' for key, value in fields.items())
        result = ToolResultParser.parse(raw)
        self.assertEqual(result['parse_status'], 'full')
        self.assertEqual(result['parsed'], fields)
        self.assertEqual(result['raw'], raw)

    def test_list_and_empty_mapping_model_data_are_exact(self):
        for data in ({}, [], [{'nested': {'notes': ['Ω', None, False]}}]):
            with self.subTest(data=data):
                raw = f"status='ok' data={data!r} count=0 warnings=None message=None"
                result = ToolResultParser.parse(raw)
                self.assertEqual(result['parse_status'], 'full')
                self.assertEqual(result['parsed']['data'], data)

    def test_literal_dictionary_and_json_share_the_structured_contract(self):
        data = {'status': 'ok', 'result_ref': 'ref', 'data': [{'Ω': None}],
                'page': {'next_cursor': 5, 'complete': False}}
        for raw in (repr(data), json.dumps(data)):
            with self.subTest(raw=raw):
                result = ToolResultParser.parse(raw)
                self.assertEqual(result['parse_status'], 'full')
                self.assertEqual(result['parsed'], {'json_data': data})
                self.assertEqual(result['raw'], raw)

    def test_malformed_or_executable_values_remain_raw_without_execution(self):
        from unittest.mock import patch

        for raw in (
            "{'data': __import__('os').getcwd()}",
            "status='ok' data=__import__('os').getcwd() count=1",
            "status='ok' data={'broken': [1}",
            "status='ok' data={} data={'duplicate': True}",
        ):
            with self.subTest(raw=raw), patch('os.getcwd') as getcwd:
                result = ToolResultParser.parse(raw)
                getcwd.assert_not_called()
                self.assertEqual(result['parse_status'], 'unparsed')
                self.assertIsNone(result['parsed'])
                self.assertEqual(result['raw'], raw)

class TraceSummaryFilesReadTests(unittest.TestCase):
    """ALL-1460: the run's files read are in the trace metadata; older traces have none."""

    def _trace(self, metadata):
        return {"id": "trace-1", "name": "chat", "input": {"query": "Q", "document_id": "doc-1"},
                "metadata": metadata, "output": None}

    def test_files_read_are_shown(self):
        files_read = [{"file_id": "file-1", "file_name": "Table_S1.xlsx"}]

        summary = TraceSummaryAnalyzer.analyze(
            self._trace(
                {
                    "files_read": files_read,
                    "reading_scope": "selected_files",
                    "selected_file_ids": ["file-1"],
                }
            ),
            [],
        )

        self.assertEqual(summary["files_read"], files_read)
        self.assertEqual(summary["reading_scope"], "selected_files")
        self.assertEqual(summary["selected_file_ids"], ["file-1"])

    def test_an_older_trace_without_files_read_still_parses(self):
        summary = TraceSummaryAnalyzer.analyze(self._trace({"supervisor_agent": "supervisor"}), [])

        self.assertIsNone(summary["files_read"])
        self.assertIsNone(summary["reading_scope"])
        self.assertIsNone(summary["selected_file_ids"])


class ValidatorReceiptToolResultTests(unittest.TestCase):
    """Validator receipt header+JSON outputs parse cleanly with input-coverage metadata."""

    def test_truncated_go_validator_receipt_parses_structured_coverage(self):
        receipt_body = {
            "unit": "validator_decision",
            "status": "resolved",
            "output_complete": True,
            "result_ref": "validator-result:go-1",
            "candidate_count": 2,
            "lookup_attempt_count": 2,
            "saved_artifact_input_coverage": {
                "total_candidate_count": 4,
                "returned_candidate_count": 2,
                "candidates_truncated": True,
            },
        }
        raw = (
            "GOTermResultEnvelope validator result: status=resolved.\n"
            + json.dumps(receipt_body)
        )
        result = ToolResultParser.parse(raw, tool_name="ask_gene_ontology_specialist")
        self.assertEqual(result["parse_status"], "full")
        self.assertEqual(result["raw"], raw)
        self.assertEqual(
            result["parsed"]["header"],
            "GOTermResultEnvelope validator result: status=resolved.",
        )
        self.assertEqual(result["parsed"]["json_data"], receipt_body)
        self.assertEqual(
            result["parsed"]["saved_artifact_input_coverage"],
            receipt_body["saved_artifact_input_coverage"],
        )
        self.assertIn("2/4 (truncated)", result["summary"])

    def test_withheld_ortholog_validator_receipt_parses_structured_coverage(self):
        receipt_body = {
            "unit": "validator_decision",
            "status": "unresolved",
            "output_complete": True,
            "result_ref": "validator-result:orth-1",
            "candidate_count": 0,
            "lookup_attempt_count": 0,
            "saved_artifact_input_coverage": {
                "total_candidate_count": 3,
                "returned_candidate_count": 0,
                "candidates_truncated": True,
                "candidates_withheld_reason": "single_target_step_multiple_candidates",
            },
        }
        raw = (
            "OrthologsResult validator result: status=unresolved.\n"
            + json.dumps(receipt_body)
        )
        result = ToolResultParser.parse(raw, tool_name="ask_orthologs_specialist")
        self.assertEqual(result["parse_status"], "full")
        self.assertEqual(result["parsed"]["json_data"], receipt_body)
        self.assertEqual(
            result["parsed"]["saved_artifact_input_coverage"],
            receipt_body["saved_artifact_input_coverage"],
        )
        self.assertIn("0/3 (single_target_step_multiple_candidates)", result["summary"])


if __name__ == "__main__":
    unittest.main()
