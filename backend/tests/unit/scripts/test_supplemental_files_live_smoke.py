from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import sys
import zipfile

import pytest

from src.schemas.flows import FlowDefinition


def _load_smoke_module():
    repo_root = Path(__file__).resolve().parents[4]
    module_path = repo_root / "scripts" / "testing" / "supplemental_files_live_smoke.py"
    spec = importlib.util.spec_from_file_location("supplemental_files_live_smoke", module_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _make_zip_bytes(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buf.getvalue()


def _sse_payload(events: list[dict]) -> str:
    return "\n".join(f"data: {json.dumps(event)}" for event in events) + "\n"


def test_parse_args_defaults_and_flags(monkeypatch):
    monkeypatch.delenv("SUPPLEMENTAL_FILES_SMOKE_AUTH_MODE", raising=False)
    monkeypatch.delenv("DEV_RELEASE_SMOKE_AUTH_MODE", raising=False)
    smoke = _load_smoke_module()

    defaults = smoke.parse_args([])
    assert defaults.base_url == "http://127.0.0.1:8000"
    assert defaults.auth_mode == "curator-cookie"
    assert defaults.env_file == "~/.agr_ai_curation/.env"
    assert defaults.primary_identifier == "PMID:42963348"
    assert defaults.secondary_identifier == "PMID:42420622"
    assert not hasattr(defaults, "flow_model")
    assert defaults.import_timeout_seconds == 300.0
    assert defaults.chat_timeout_seconds == 300.0
    assert defaults.flow_timeout_seconds == 300.0
    assert defaults.batch_timeout_seconds == 600.0
    assert defaults.evidence_dir == "file_outputs/temp"
    assert defaults.delete_existing_documents is False
    assert defaults.skip_chat is False
    assert defaults.skip_flow is False
    assert defaults.skip_batch is False
    assert defaults.skip_remove is False
    assert defaults.keep_artifacts is False

    custom = smoke.parse_args(
        [
            "--base-url",
            "http://127.0.0.1:9000",
            "--auth-mode",
            "dev-mode",
            "--primary-identifier",
            "PMID:11111111",
            "--secondary-identifier",
            "PMID:22222222",
            "--delete-existing-documents",
            "--skip-chat",
            "--skip-flow",
            "--skip-batch",
            "--skip-remove",
            "--keep-artifacts",
        ]
    )
    assert custom.base_url == "http://127.0.0.1:9000"
    assert custom.auth_mode == "dev-mode"
    assert custom.primary_identifier == "PMID:11111111"
    assert custom.secondary_identifier == "PMID:22222222"
    assert custom.delete_existing_documents is True
    assert smoke.compute_scope_limitations(custom) == [
        "chat",
        "flow",
        "batch",
        "remove",
        "cleanup_keep_artifacts",
    ]


def test_parse_args_respects_env_auth_mode(monkeypatch):
    monkeypatch.setenv("SUPPLEMENTAL_FILES_SMOKE_AUTH_MODE", "dev-mode")
    smoke = _load_smoke_module()

    args = smoke.parse_args([])
    assert args.auth_mode == "dev-mode"


def test_flow_definitions_match_backend_pydantic_schema():
    smoke = _load_smoke_module()
    probe = smoke.SupplementProbe(
        file_id="11111111-1111-1111-1111-111111111111",
        display_name="Table S1.xlsx",
        display_mode="text",
        probe_term="FBgn0099123",
        probe_excerpt="Strains carrying FBgn0099123 showed elevated survival.",
        section_title="Table S1",
        context_clue='section \'Table S1\', passage context: "Strains carrying [TARGET_ITEM] showed elevated survival."',
        chunk_index=12,
        tier=1,
    )

    single_flow = FlowDefinition.model_validate(
        smoke.build_supplement_flow_definition(probe=probe)
    )
    batch_flow = FlowDefinition.model_validate(
        smoke.dev_smoke.build_batch_plumbing_flow_definition("json")
    )
    assert single_flow.entry_node_id == "task_input_1"
    assert [node.data.agent_id for node in single_flow.nodes] == [
        "task_input",
        "pdf_extraction",
        "json_formatter",
    ]
    assert [node.data.agent_id for node in batch_flow.nodes] == [
        "task_input",
        "pdf_extraction",
        "json_formatter",
    ]

    # Very long display_name and context_clue must still pass FlowDefinition (step_goal <= 500).
    long_probe = smoke.SupplementProbe(
        file_id="11111111-1111-1111-1111-111111111111",
        display_name="41467_2026_78410_MOESM2_ESM_" + ("very_long_supplement_title_" * 8) + ".docx",
        display_mode="text",
        probe_term="Na2HPO4",
        probe_excerpt="Buffer prepared with Na2HPO4 and potassium chloride.",
        section_title="Supplementary Methods " + ("Extended Protocol Details " * 12),
        context_clue="section 'Supplementary Methods', passage context: \"" + ("buffer protocol details " * 40) + '[TARGET_ITEM]"',
        chunk_index=130,
        tier=1,
    )
    long_flow = FlowDefinition.model_validate(
        smoke.build_supplement_flow_definition(probe=long_probe)
    )
    for node in long_flow.nodes:
        if node.data.step_goal is not None:
            assert len(node.data.step_goal) <= 450
    for node in batch_flow.nodes:
        if node.data.step_goal is not None:
            assert len(node.data.step_goal) <= 450


def test_select_primary_supplements_prefers_pdf_then_non_pdf():
    smoke = _load_smoke_module()
    listing = {
        "main_status": "ready",
        "files": [
            {
                "provider_file_id": "main-1",
                "file_role": "main",
                "status": "ready",
                "tickable": False,
                "format": "pdf",
                "converted_md5": "md5-main",
                "check": {"status": "passed"},
            },
            {
                "provider_file_id": "supp-refused",
                "file_role": "supplement",
                "status": "ready",
                "tickable": False,
                "format": "pdf",
                "converted_md5": "md5-ref",
                "check": {"status": "refused"},
            },
            {
                "provider_file_id": "supp-xlsx",
                "file_role": "supplement",
                "display_name": "Dataset S1.xlsx",
                "status": "ready",
                "tickable": True,
                "format": "xlsx",
                "md5": "orig-xlsx",
                "converted_md5": "conv-xlsx",
                "check": {"status": "passed"},
            },
            {
                "provider_file_id": "supp-pdf",
                "file_role": "supplement",
                "display_name": "Figure S1.pdf",
                "status": "ready",
                "tickable": True,
                "format": "pdf",
                "md5": "orig-pdf",
                "converted_md5": "conv-pdf",
                "check": {"status": "passed"},
            },
        ],
    }

    initial, attach = smoke.select_primary_supplements(listing)
    assert initial["provider_file_id"] == "supp-pdf"
    assert attach["provider_file_id"] == "supp-xlsx"


def test_select_primary_supplements_fails_cleanly_when_fewer_than_two_ready():
    smoke = _load_smoke_module()
    listing = {
        "main_status": "ready",
        "files": [
            {
                "provider_file_id": "supp-only",
                "file_role": "supplement",
                "status": "ready",
                "tickable": True,
                "format": "pdf",
                "converted_md5": "conv-1",
                "check": {"status": "passed"},
            },
            {
                "provider_file_id": "supp-unconverted",
                "file_role": "supplement",
                "status": "no_converted_text",
                "tickable": False,
                "format": "docx",
                "converted_md5": None,
                "check": {"status": "not_checked"},
            },
        ],
    }

    with pytest.raises(smoke.dev_smoke.SmokeFailure, match="at least 2 ready"):
        smoke.select_primary_supplements(listing)

    with pytest.raises(smoke.dev_smoke.SmokeFailure, match="main_status is not ready"):
        smoke.select_primary_supplements({"main_status": "no_converted_text", "files": []})


def test_select_supplement_only_probe_tiers_and_clue_redaction():
    smoke = _load_smoke_module()
    main_text = "The main paper analyzes Drosophila melanogaster gene crb and standard laboratory assays."
    supp_file = {
        "file_id": "22222222-2222-2222-2222-222222222222",
        "display_name": "Table S2.xlsx",
        "display_mode": "text",
    }

    # Tier 1: distinctive identifier/code absent from main text.
    probe = smoke.select_supplement_only_probe(
        supplement_file=supp_file,
        supplement_chunks=[
            {
                "chunk_index": 15,
                "sectionTitle": "Supplementary Primer Table",
                "content": (
                    "Primer pair pUAS-Crx42 amplified the targeted enhancer locus in all three "
                    "biological replicates using standard laboratory assays."
                ),
            }
        ],
        main_text=main_text,
    )
    assert probe is not None
    assert probe.tier == 1
    assert probe.probe_term == "pUAS-Crx42"
    assert probe.section_title == "Supplementary Primer Table"
    assert probe.probe_term.lower() not in probe.context_clue.lower()
    assert "[TARGET_ITEM]" in probe.context_clue

    # Tier 2: distinctive >=8-char alphabetic word when no Tier 1 token exists.
    probe_t2 = smoke.select_supplement_only_probe(
        supplement_file=supp_file,
        supplement_chunks=[
            {
                "chunk_index": 16,
                "sectionTitle": "Supplement Notes",
                "content": "Embryos displayed pronounced chrysophanol accumulation during larval staging.",
            }
        ],
        main_text=main_text,
    )
    assert probe_t2 is not None
    assert probe_t2.tier == 2
    assert probe_t2.probe_term.lower() not in main_text.lower()
    assert probe_t2.probe_term.lower() not in probe_t2.context_clue.lower()

    # Tier 3: distinctive phrase when individual words appear in main text or are short.
    probe_t3 = smoke.select_supplement_only_probe(
        supplement_file=supp_file,
        supplement_chunks=[
            {
                "chunk_index": 17,
                "sectionTitle": "Extra Notes",
                "content": "gene assays main paper standard crb gene main assays paper.",
            }
        ],
        main_text=main_text,
    )
    assert probe_t3 is not None
    assert probe_t3.tier == 3
    assert probe_t3.probe_term.lower() not in main_text.lower()

    # Identical or empty chunks return None cleanly.
    assert (
        smoke.select_supplement_only_probe(
            supplement_file=supp_file,
            supplement_chunks=[{"chunk_index": 18, "content": main_text}],
            main_text=main_text,
        )
        is None
    )
    assert (
        smoke.select_supplement_only_probe(
            supplement_file=supp_file,
            supplement_chunks=[],
            main_text=main_text,
        )
        is None
    )


def test_partition_chunks_by_file_handles_boundary_and_markdown():
    smoke = _load_smoke_module()
    chunks = [
        {
            "id": "c-0",
            "chunk_index": 0,
            "content": "Introduction: This main manuscript investigates embryonic polarity.",
            "metadata": {"character_count": 67, "word_count": 8},
        },
        {
            "id": "c-1",
            "chunk_index": 1,
            "content": "Results: We measured wild-type phenotypes across five replicates.",
            "metadata": {"character_count": 65, "word_count": 9},
        },
        {
            "id": "c-2",
            "chunk_index": 2,
            "content": "Supplementary Figure S1 shows strain ZYX-9012 confocal imaging.",
            "metadata": {"character_count": 63, "word_count": 9},
        },
        {
            "id": "c-3",
            "chunk_index": 3,
            "content": "Supplementary Table S1 details reagent KLM-5501 concentrations.",
            "metadata": {"character_count": 63, "word_count": 8},
        },
        {
            # Tail boilerplate echoing main manuscript must NOT swallow the supplement!
            "id": "c-4",
            "chunk_index": 4,
            "content": "This main manuscript investigates embryonic polarity.",
            "metadata": {"character_count": 53, "word_count": 7},
        },
        {
            "id": "c-5",
            "chunk_index": 5,
            "content": "| Primer | Sequence |\n| QRT-4481 | ACGTACGTACGT |",
            "metadata": {"character_count": 49, "word_count": 9},
        },
    ]
    main_md = (
        "# Introduction\nThis main manuscript investigates embryonic polarity.\n\n"
        "## Results\nWe measured wild-type phenotypes across five replicates.\n"
    )
    grouped = smoke.partition_chunks_by_file(
        chunks,
        main_file_id="main-fid",
        initial_supplement_file_id="init-fid",
        attach_supplement_file_id="attach-fid",
        before_chunk_ids={"c-0", "c-1", "c-2", "c-3", "c-4"},
        main_source_markdown=main_md,
    )
    assert [c["chunk_index"] for c in grouped["main-fid"]] == [0, 1]
    assert [c["chunk_index"] for c in grouped["init-fid"]] == [2, 3, 4]
    assert [c["chunk_index"] for c in grouped["attach-fid"]] == [5]


def test_select_secondary_supplement_prefers_non_pdf_office():
    smoke = _load_smoke_module()
    listing = {
        "main_status": "ready",
        "files": [
            {
                "provider_file_id": "s2-pdf",
                "display_name": "MOESM2.pdf",
                "file_role": "supplement",
                "format": "pdf",
                "status": "ready",
                "tickable": True,
                "converted_md5": "c-pdf",
                "check": {"status": "passed"},
            },
            {
                "provider_file_id": "s2-xlsx",
                "display_name": "MOESM3.xlsx",
                "file_role": "supplement",
                "format": "xlsx",
                "status": "ready",
                "tickable": True,
                "converted_md5": "c-xlsx",
                "check": {"status": "passed"},
            },
        ],
    }
    chosen = smoke.select_secondary_supplement(listing)
    assert chosen["provider_file_id"] == "s2-xlsx"


def test_probe_viewer_text_fallback_verifies_presence_in_chunks():
    smoke = _load_smoke_module()
    supp_file = {"file_id": "fid-attach", "display_name": "MOESM2.docx", "display_mode": "text"}
    probe = smoke._select_probe_with_viewer_text_fallback(
        supplement_file=supp_file,
        supplement_chunks=[{"chunk_index": 10, "content": "Short."}],
        main_text="Main paper discusses standard fruit fly wing assays.",
        viewer_blocks=[
            {
                "section_title": "Supplementary Table 1",
                "text": "Reagent VEX-9942 was validated across triplicate larval cohorts.",
            }
        ],
        all_document_chunks=[
            {"chunk_index": 0, "content": "Main paper discusses standard fruit fly wing assays."},
            {"chunk_index": 10, "content": "Reagent VEX-9942 was validated across triplicate larval cohorts."},
        ],
    )
    assert probe is not None
    assert probe.probe_term == "VEX-9942"


def _install_full_mock_backend(monkeypatch, smoke, *, fail_cleanup_doc_id: str | None = None):
    doc1_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    doc2_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    old_doc1_id = "99999999-9999-9999-9999-999999999999"
    main1_fid = "10000000-0000-0000-0000-000000000001"
    supp1_pdf_fid = "10000000-0000-0000-0000-000000000002"
    supp1_xlsx_fid = "10000000-0000-0000-0000-000000000003"
    main2_fid = "20000000-0000-0000-0000-000000000001"
    supp2_docx_fid = "20000000-0000-0000-0000-000000000002"
    job1_import = "30000000-0000-0000-0000-000000000001"
    job1_supp_child = "30000000-0000-0000-0000-000000000011"
    job1_attach = "30000000-0000-0000-0000-000000000002"
    job2_import = "30000000-0000-0000-0000-000000000003"
    job2_supp_child = "30000000-0000-0000-0000-000000000013"
    flow_id = "40000000-0000-0000-0000-000000000001"
    batch_flow_id = "40000000-0000-0000-0000-000000000002"
    batch_id = "50000000-0000-0000-0000-000000000001"

    state = {
        "old_doc1_deleted": False,
        "doc1_child_polls": 0,
        "doc2_child_polls": 0,
        "doc1_attached": False,
        "doc1_supp_removed": False,
        "deleted_flows": [],
        "deleted_sessions": [],
        "deleted_docs": [],
        "unloaded_chat_doc": False,
        "requests": [],
    }

    def resp(status_code: int, body_obj=None, *, raw_bytes: bytes | None = None, raw_text: str | None = None):
        if raw_bytes is not None:
            text = raw_bytes.decode("utf-8", errors="replace")
            return smoke.dev_smoke.Response(
                status_code=status_code,
                body=raw_bytes,
                text=text,
                json_body=smoke.dev_smoke.decode_json(text),
            )
        if raw_text is not None:
            raw = raw_text.encode("utf-8")
            return smoke.dev_smoke.Response(
                status_code=status_code,
                body=raw,
                text=raw_text,
                json_body=smoke.dev_smoke.decode_json(raw_text),
            )
        text = json.dumps(body_obj) if body_obj is not None else ""
        return smoke.dev_smoke.Response(
            status_code=status_code,
            body=text.encode("utf-8"),
            text=text,
            json_body=body_obj,
        )

    def fake_http_request(method, url, *, headers=None, json_body=None, data=None, timeout=30.0):
        state["requests"].append((method.upper(), url, json_body))

        if method == "GET" and url.endswith("/weaviate/health"):
            return resp(
                200,
                {
                    "status": "healthy",
                    "checks": {"api": "healthy", "weaviate": "healthy", "document_source": "healthy"},
                },
            )
        if method == "GET" and url.endswith("/api/users/me"):
            return resp(
                200,
                {
                    "auth_sub": "dev-user-123",
                    "email": "dev@localhost",
                    "provider_groups": ["GROUP_A"],
                    "active_groups": ["GROUP_A"],
                },
            )
        if method == "GET" and "/weaviate/document-sources/files" in url:
            if "PMID%3A42963348" in url:
                return resp(
                    200,
                    {
                        "provider": "abc_literature",
                        "reference_curie": "AGRKB:101000001316345",
                        "main_status": "ready",
                        "existing_document_id": None if state["old_doc1_deleted"] else old_doc1_id,
                        "files": [
                            {
                                "provider_file_id": "p1-xlsx",
                                "display_name": "Dataset S1.docx",
                                "file_role": "supplement",
                                "format": "docx",
                                "status": "ready",
                                "tickable": True,
                                "in_this_paper": False,
                                "md5": "m1-xlsx",
                                "converted_md5": "c1-xlsx",
                                "check": {"status": "passed"},
                            },
                            {
                                "provider_file_id": "p1-pdf",
                                "display_name": "Supplement S1.pdf",
                                "file_role": "supplement",
                                "format": "pdf",
                                "status": "ready",
                                "tickable": True,
                                "in_this_paper": False,
                                "md5": "m1-pdf",
                                "converted_md5": "c1-pdf",
                                "check": {"status": "passed"},
                            },
                        ],
                    },
                )
            if "PMID%3A42420622" in url:
                return resp(
                    200,
                    {
                        "provider": "abc_literature",
                        "reference_curie": "AGRKB:101000001304288",
                        "main_status": "ready",
                        "existing_document_id": None,
                        "files": [
                            {
                                "provider_file_id": "p2-docx",
                                "display_name": "Table S1.xlsx",
                                "file_role": "supplement",
                                "format": "xlsx",
                                "status": "ready",
                                "tickable": True,
                                "in_this_paper": False,
                                "md5": "m2-docx",
                                "converted_md5": "c2-docx",
                                "check": {"status": "passed"},
                            }
                        ],
                    },
                )
        if method == "DELETE" and url.endswith(f"/weaviate/documents/{old_doc1_id}"):
            state["old_doc1_deleted"] = True
            return resp(200, {"success": True})

        if method == "POST" and url.endswith("/weaviate/documents/import/source-identifiers"):
            ident = json_body["identifiers"]
            if ident == "PMID:42963348":
                return resp(
                    200,
                    {
                        "results": [
                            {
                                "identifier": ident,
                                "status": "imported",
                                "document_id": doc1_id,
                                "job_id": job1_import,
                            }
                        ]
                    },
                )
            return resp(
                200,
                {
                    "results": [
                        {
                            "identifier": ident,
                            "status": "imported",
                            "document_id": doc2_id,
                            "job_id": job2_import,
                        }
                    ]
                },
            )

        # Simulate real complete_import_and_start_supplement_wait handoff:
        # completed import jobs have metadata.supplements stripped and transferred to child jobs.
        if method == "GET" and url.endswith(f"/weaviate/pdf-jobs/{job1_import}"):
            return resp(
                200,
                {
                    "job_id": job1_import,
                    "status": "completed",
                    "current_stage": "completed",
                    "metadata": {},
                },
            )
        if method == "GET" and url.endswith(f"/weaviate/pdf-jobs/{job1_attach}"):
            state["doc1_attached"] = True
            return resp(
                200,
                {
                    "job_id": job1_attach,
                    "status": "completed",
                    "current_stage": "completed",
                    "metadata": {
                        "supplements": [
                            {"provider_file_id": "p1-xlsx", "state": "added", "file_id": supp1_xlsx_fid}
                        ]
                    },
                },
            )
        if method == "GET" and url.endswith(f"/weaviate/pdf-jobs/{job2_import}"):
            return resp(
                200,
                {
                    "job_id": job2_import,
                    "status": "completed",
                    "current_stage": "completed",
                    "metadata": {},
                },
            )
        if method == "GET" and "/weaviate/pdf-jobs?" in url:
            if doc1_id in url:
                state["doc1_child_polls"] += 1
                child_done = state["doc1_child_polls"] >= 2
                child_job = {
                    "job_id": job1_supp_child,
                    "document_id": doc1_id,
                    "status": "completed" if child_done else "running",
                    "current_stage": "completed" if child_done else "adding_supplements",
                    "metadata": {
                        "job_kind": "supplement_wait",
                        "supplements": [
                            {
                                "provider_file_id": "p1-pdf",
                                "state": "added" if child_done else "queued",
                                "file_id": supp1_pdf_fid if child_done else None,
                            }
                        ],
                    },
                }
                return resp(
                    200,
                    {
                        "jobs": [
                            child_job,
                            {"job_id": job1_import, "document_id": doc1_id, "status": "completed", "metadata": {}},
                        ],
                        "total": 2,
                    },
                )
            if doc2_id in url:
                state["doc2_child_polls"] += 1
                child_job = {
                    "job_id": job2_supp_child,
                    "document_id": doc2_id,
                    "status": "completed",
                    "current_stage": "completed",
                    "metadata": {
                        "job_kind": "supplement_wait",
                        "supplements": [
                            {"provider_file_id": "p2-docx", "state": "added", "file_id": supp2_docx_fid}
                        ],
                    },
                }
                return resp(
                    200,
                    {
                        "jobs": [
                            child_job,
                            {"job_id": job2_import, "document_id": doc2_id, "status": "completed", "metadata": {}},
                        ],
                        "total": 2,
                    },
                )

        if method == "GET" and url.endswith(f"/weaviate/documents/{doc2_id}/source-files"):
            return resp(
                200,
                {
                    "files": [
                        {
                            "provider_file_id": "p2-docx",
                            "display_name": "Table S1.xlsx",
                            "in_this_paper": True,
                            "tickable": False,
                            "md5": "m2-docx",
                            "converted_md5": "c2-docx",
                        }
                    ]
                },
            )

        if method == "GET" and url.endswith(f"/weaviate/documents/{doc1_id}/status"):
            return resp(200, {"document_id": doc1_id, "processing_status": "completed", "chunk_count": 3 if state["doc1_attached"] else 2})

        if method == "GET" and url.endswith(f"/weaviate/documents/{doc1_id}/source-files"):
            return resp(
                200,
                {
                    "files": [
                        {
                            "provider_file_id": "p1-pdf",
                            "display_name": "Supplement S1.pdf",
                            "in_this_paper": True,
                            "tickable": False,
                            "md5": "m1-pdf",
                            "converted_md5": "c1-pdf",
                        },
                        {
                            "provider_file_id": "p1-xlsx",
                            "display_name": "Dataset S1.xlsx",
                            "in_this_paper": state["doc1_attached"],
                            "tickable": not state["doc1_attached"],
                            "md5": "m1-xlsx",
                            "converted_md5": "c1-xlsx",
                        },
                    ]
                },
            )

        if method == "POST" and url.endswith(f"/weaviate/documents/{doc1_id}/files"):
            return resp(202, {"job_id": job1_attach, "status": "pending"})

        if method == "GET" and url.endswith(f"/api/pdf-viewer/documents/{doc1_id}/files"):
            files = [
                {
                    "file_id": main1_fid,
                    "role": "main",
                    "display_name": "Main Paper.pdf",
                    "display_mode": "local_pdf",
                    "status": "ready",
                },
                {
                    "file_id": supp1_pdf_fid,
                    "role": "supplement",
                    "display_name": "Supplement S1.pdf",
                    "display_mode": "local_pdf",
                    "status": "ready",
                },
            ]
            if state["doc1_attached"] and not state["doc1_supp_removed"]:
                files.append(
                    {
                        "file_id": supp1_xlsx_fid,
                        "role": "supplement",
                        "display_name": "Dataset S1.xlsx",
                        "display_mode": "text",
                        "status": "ready",
                    }
                )
            return resp(200, {"document_id": doc1_id, "files": files})

        if method == "GET" and url.endswith(f"/api/pdf-viewer/documents/{doc2_id}/files"):
            return resp(
                200,
                {
                    "document_id": doc2_id,
                    "files": [
                        {
                            "file_id": main2_fid,
                            "role": "main",
                            "display_name": "Paper Two.pdf",
                            "display_mode": "local_pdf",
                            "status": "ready",
                        },
                        {
                            "file_id": supp2_docx_fid,
                            "role": "supplement",
                            "display_name": "Table S1.docx",
                            "display_mode": "text",
                            "status": "ready",
                        },
                    ],
                },
            )

        if method == "GET" and url.endswith(f"/api/pdf-viewer/documents/{doc1_id}/files/{supp1_xlsx_fid}/text"):
            return resp(
                200,
                {
                    "document_id": doc1_id,
                    "file_id": supp1_xlsx_fid,
                    "display_name": "Dataset S1.xlsx",
                    "blocks": [
                        {"kind": "paragraph", "text": "Dataset S1 reports probe XYL-7741 in mutant larvae."}
                    ],
                },
            )
        if method == "GET" and url.endswith(f"/api/pdf-viewer/documents/{doc2_id}/files/{supp2_docx_fid}/text"):
            return resp(
                200,
                {
                    "document_id": doc2_id,
                    "file_id": supp2_docx_fid,
                    "display_name": "Table S1.docx",
                    "blocks": [
                        {"kind": "paragraph", "text": "Table S1 lists reagent ZEB-8810 for RNAi validation."}
                    ],
                },
            )

        if method == "GET" and url.endswith(f"/weaviate/documents/{doc1_id}/download/source_markdown"):
            return resp(200, raw_text="# Main Paper\nMain manuscript discusses wild-type fruit fly wings.")
        if method == "GET" and url.endswith(f"/weaviate/documents/{doc2_id}/download/source_markdown"):
            return resp(200, raw_text="# Paper Two\nSecond manuscript describes zebrafish heart valves.")

        if method == "GET" and f"/weaviate/documents/{doc1_id}/chunks" in url:
            base_chunks = [
                {
                    "id": "doc1-chunk-0",
                    "chunk_index": 0,
                    "sectionTitle": "Main Paper",
                    "content": "Main manuscript discusses wild-type fruit fly wings.",
                    "metadata": {"character_count": 52, "word_count": 7},
                },
                {
                    "id": "doc1-chunk-1",
                    "chunk_index": 1,
                    "sectionTitle": "Supplement S1 Methods",
                    "content": "Supplement S1 PDF details allele PDF-3391 lethality assays.",
                    "metadata": {"character_count": 59, "word_count": 8},
                },
            ]
            if state["doc1_attached"]:
                base_chunks.append(
                    {
                        "id": "doc1-chunk-2",
                        "chunk_index": 2,
                        "sectionTitle": "Dataset S1 Table",
                        "content": "Dataset S1 reports probe XYL-7741 in mutant larvae.",
                        "metadata": {"character_count": 51, "word_count": 8},
                    }
                )
            return resp(
                200,
                {
                    "document_id": doc1_id,
                    "chunks": base_chunks,
                    "pagination": {
                        "current_page": 1,
                        "total_pages": 1,
                        "total_items": len(base_chunks),
                        "page_size": 100,
                    },
                },
            )

        if method == "GET" and f"/weaviate/documents/{doc2_id}/chunks" in url:
            sec_chunks = [
                {
                    "id": "doc2-chunk-0",
                    "chunk_index": 0,
                    "sectionTitle": "Paper Two",
                    "content": "Second manuscript describes zebrafish heart valves.",
                    "metadata": {"character_count": 51, "word_count": 6},
                },
                {
                    "id": "doc2-chunk-1",
                    "chunk_index": 1,
                    "sectionTitle": "Table S1",
                    "content": "Table S1 lists reagent ZEB-8810 for RNAi validation.",
                    "metadata": {"character_count": 52, "word_count": 8},
                },
            ]
            return resp(
                200,
                {
                    "document_id": doc2_id,
                    "chunks": sec_chunks,
                    "pagination": {
                        "current_page": 1,
                        "total_pages": 1,
                        "total_items": len(sec_chunks),
                        "page_size": 100,
                    },
                },
            )

        if method == "POST" and url.endswith("/api/chat/document/load"):
            return resp(200, {"active": True, "document_id": doc1_id})
        if method == "POST" and url.endswith("/api/chat/session"):
            return resp(200, {"session_id": "chat-sess-1"})
        if method == "POST" and url.endswith("/api/chat/stream"):
            sse = _sse_payload(
                [
                    {"type": "RUN_STARTED", "trace_id": "trace-supp-1", "model": "gpt-6.2-sol"},
                    {"type": "TOOL_START", "tool_name": "search_document"},
                    {"type": "CHUNK_PROVENANCE", "chunk_id": "chunk-2"},
                    {
                        "type": "evidence_summary",
                        "evidence_records": [
                            {
                                "evidence_record_id": "ev-chat-1",
                                "verified_quote": "Dataset S1 reports probe XYL-7741 in mutant larvae.",
                                "file_id": supp1_xlsx_fid,
                                "chunk_id": "chunk-2",
                            }
                        ],
                    },
                    {
                        "type": "RUN_FINISHED",
                        "response": (
                            "According to supplemental file Dataset S1.xlsx, the exact verbatim "
                            "probe token is XYL-7741 in mutant larvae."
                        ),
                    },
                ]
            )
            return resp(200, raw_text=sse)

        if method == "POST" and url.endswith("/api/flows"):
            is_batch = "Batch" in str((json_body or {}).get("name") or "")
            return resp(201, {"id": batch_flow_id if is_batch else flow_id})

        if method == "POST" and url.endswith("/api/chat/execute-flow"):
            sse = _sse_payload(
                [
                    {"type": "FLOW_STARTED", "flow_id": flow_id},
                    {"type": "RUN_STARTED", "trace_id": "trace-flow-1", "model": "gpt-6.2-sol"},
                    {
                        "type": "FLOW_STEP_EVIDENCE",
                        "evidence_count": 1,
                        "evidence_records": [
                            {
                                "evidence_record_id": "ev-flow-1",
                                "file_id": supp1_xlsx_fid,
                                "verified_quote": "Dataset S1 reports probe XYL-7741 in mutant larvae.",
                            }
                        ],
                    },
                    {
                        "type": "FILE_READY",
                        "details": {
                            "file_id": "file-out-1",
                            "filename": "supplemental_flow_smoke_result.json",
                            "download_url": "/api/files/file-out-1/download",
                        },
                    },
                    {"type": "TEXT_MESSAGE_CONTENT", "content": "Extracted XYL-7741 from Dataset S1.docx."},
                    {
                        "type": "FLOW_FINISHED",
                        "data": {
                            "status": "completed",
                            "flow_run_id": "flow-run-1",
                            "total_evidence_records": 1,
                        },
                    },
                ]
            )
            return resp(200, raw_text=sse)

        if method == "GET" and url.endswith("/api/files/file-out-1/download"):
            return resp(200, [{"item": "XYL-7741", "evidence_record_ids": ["ev-flow-1"]}])

        if method == "GET" and "/api/flows/runs/flow-run-1/evidence/export" in url:
            return resp(
                200,
                {
                    "flow_run_id": "flow-run-1",
                    "total_evidence_records": 1,
                    "steps": [
                        {
                            "step": 1,
                            "evidence_count": 1,
                            "evidence_records": [
                                {
                                    "evidence_record_id": "ev-flow-1",
                                    "file_id": supp1_xlsx_fid,
                                    "verified_quote": "Dataset S1 reports probe XYL-7741 in mutant larvae.",
                                }
                            ],
                        }
                    ],
                },
            )
        if method == "GET" and "/api/flows/runs/batch-run-1/evidence/export" in url:
            return resp(
                200,
                {
                    "flow_run_id": "batch-run-1",
                    "total_evidence_records": 1,
                    "steps": [
                        {
                            "step": 1,
                            "evidence_count": 1,
                            "evidence_records": [
                                {
                                    "evidence_record_id": "ev-b1",
                                    "file_id": main1_fid,
                                    "verified_quote": "Main manuscript discusses wild-type fruit fly wings.",
                                }
                            ],
                        }
                    ],
                },
            )
        if method == "GET" and "/api/flows/runs/batch-run-2/evidence/export" in url:
            return resp(
                200,
                {
                    "flow_run_id": "batch-run-2",
                    "total_evidence_records": 1,
                    "steps": [
                        {
                            "step": 1,
                            "evidence_count": 1,
                            "evidence_records": [
                                {
                                    "evidence_record_id": "ev-b2",
                                    "file_id": main2_fid,
                                    "verified_quote": "Second manuscript describes zebrafish heart valves.",
                                }
                            ],
                        }
                    ],
                },
            )

        if method == "GET" and url.endswith(f"/api/flows/{batch_flow_id}/validate-batch"):
            return resp(200, {"valid": True})
        if method == "POST" and url.endswith("/api/batches"):
            assert "document_ids" not in (json_body or {})
            docs_payload = (json_body or {}).get("documents")
            assert isinstance(docs_payload, list) and len(docs_payload) == 2
            assert docs_payload[0]["document_id"] == doc1_id
            assert docs_payload[0]["selected_file_ids"]
            assert docs_payload[1]["document_id"] == doc2_id
            assert docs_payload[1]["selected_file_ids"]
            return resp(201, {"id": batch_id})
        if method == "GET" and url.endswith(f"/api/batches/{batch_id}"):
            return resp(
                200,
                {
                    "id": batch_id,
                    "status": "completed",
                    "total_documents": 2,
                    "completed_documents": 2,
                    "failed_documents": 0,
                    "review_pending_documents": 0,
                    "documents": [
                        {
                            "document_id": doc1_id,
                            "status": "completed",
                            "flow_run_id": "batch-run-1",
                            "result_files": [
                                {
                                    "file_id": "bf-1",
                                    "filename": "batch_release_smoke_result_json_json_1_a1b2_" + ("1" * 64) + "_" + ("a" * 32) + ".json",
                                    "download_url": "/api/files/bf-1/download",
                                }
                            ],
                        },
                        {
                            "document_id": doc2_id,
                            "status": "completed",
                            "flow_run_id": "batch-run-2",
                            "result_files": [
                                {
                                    "file_id": "bf-2",
                                    "filename": "batch_release_smoke_result_json_json_1_c3d4_" + ("2" * 64) + "_" + ("b" * 32) + ".json",
                                    "download_url": "/api/files/bf-2/download",
                                }
                            ],
                        },
                    ],
                },
            )
        if method == "GET" and url.endswith(f"/api/batches/{batch_id}/download-zip"):
            archive = _make_zip_bytes(
                {
                    f"batch_release_smoke_result_json_json_1_a1b2_{'1' * 64}_{'a' * 32}.json": json.dumps(
                        [{"item": "fruit fly wings", "evidence_record_ids": ["ev-b1"]}]
                    ),
                    f"batch_release_smoke_result_json_json_1_c3d4_{'2' * 64}_{'b' * 32}.json": json.dumps(
                        [{"item": "zebrafish heart valves", "evidence_record_ids": ["ev-b2"]}]
                    ),
                }
            )
            return resp(200, raw_bytes=archive)

        if method == "GET" and url.endswith(f"/weaviate/documents/{doc1_id}/files/{supp1_xlsx_fid}/removal-check"):
            return resp(200, {"document_id": doc1_id, "file_id": supp1_xlsx_fid, "removable": True, "error": None})
        if method == "DELETE" and url.endswith(f"/weaviate/documents/{doc1_id}/files/{supp1_xlsx_fid}"):
            state["doc1_supp_removed"] = True
            return resp(
                200,
                {
                    "document_id": doc1_id,
                    "file_id": supp1_xlsx_fid,
                    "removed": True,
                    "cleanup_finished": True,
                    "ready_file_count": 2,
                },
            )

        if method == "DELETE" and "/api/flows/" in url:
            state["deleted_flows"].append(url.rsplit("/", 1)[-1])
            return resp(200, {"success": True})
        if method == "DELETE" and "/api/chat/session/" in url:
            state["deleted_sessions"].append(url.rsplit("/", 1)[-1])
            return resp(204, raw_text="")
        if method == "DELETE" and url.endswith("/api/chat/document"):
            state["unloaded_chat_doc"] = True
            return resp(200, {"active": False})
        if method == "DELETE" and "/weaviate/documents/" in url:
            did = url.rsplit("/", 1)[-1]
            state["deleted_docs"].append(did)
            if fail_cleanup_doc_id and did == fail_cleanup_doc_id:
                return resp(500, {"detail": "cleanup boom"})
            return resp(200, {"success": True})

        raise AssertionError(f"Unhandled mock HTTP call: {method} {url}")

    def fake_http_request_with_headers(method, url, *, headers=None, timeout=30.0):
        state["requests"].append((method.upper(), url, None))
        assert "/content" in url
        return (
            resp(200, raw_bytes=b"%PDF-1.7\n%mock pdf bytes\n%%EOF\n"),
            {"content-type": "application/pdf"},
        )

    monkeypatch.setattr(smoke.dev_smoke, "http_request", fake_http_request)
    monkeypatch.setattr(smoke, "http_request_with_headers", fake_http_request_with_headers)
    return state, {
        "doc1_id": doc1_id,
        "doc2_id": doc2_id,
        "main1_fid": main1_fid,
        "main2_fid": main2_fid,
        "flow_id": flow_id,
        "batch_flow_id": batch_flow_id,
        "supp1_pdf_fid": supp1_pdf_fid,
        "supp1_xlsx_fid": supp1_xlsx_fid,
        "supp2_docx_fid": supp2_docx_fid,
    }


def test_end_to_end_mocked_run_covers_all_stages_and_cleanup(monkeypatch, tmp_path):
    smoke = _load_smoke_module()
    state, ids = _install_full_mock_backend(monkeypatch, smoke)

    args = smoke.parse_args(
        [
            "--auth-mode",
            "dev-mode",
            "--delete-existing-documents",
            "--evidence-dir",
            str(tmp_path),
            "--poll-interval-seconds",
            "0.0",
        ]
    )
    evidence = smoke.run(args)

    assert evidence["overall_status"] == "pass", evidence.get("error")
    assert evidence["run_scope"] == "full"
    assert state["old_doc1_deleted"] is True
    assert state["doc1_attached"] is True
    assert state["doc1_supp_removed"] is True

    # Stage 2 probes verified
    s2 = evidence["stages"]["stage2_viewer_chunks_and_probes"]
    assert s2["chunk_counts"] == {
        "total": 3,
        "pre_attach": 2,
        "main": 1,
        "initial_supplement": 1,
        "initial_supplement_heuristic_used": True,
        "attach_supplement": 1,
    }
    assert s2["initial_supplement_probe"]["probe_term"] == "PDF-3391"
    assert s2["attach_supplement_probe"]["probe_term"] == "XYL-7741"

    # Stage 3 chat verified against attached Office/text supplement
    assert evidence["stages"]["stage3_chat"]["probe_term"] == "XYL-7741"
    assert evidence["stages"]["stage3_chat"]["trace_id"] == "trace-supp-1"

    # Stage 4 flow verified against guaranteed attached-supplement probe
    assert evidence["stages"]["stage4_flow"]["probe_term"] == "XYL-7741"
    assert ids["supp1_xlsx_fid"] in evidence["stages"]["stage4_flow"]["quoted_supplement_file_ids"]

    # Stage 5 batch verified for both multi-file papers with explicit selected_file_ids
    s5 = evidence["stages"]["stage5_batch"]
    assert s5["batch_reading_scope"] == "selected_files"
    assert s5["selected_file_ids_by_document"] == {
        ids["doc1_id"]: [ids["main1_fid"], ids["supp1_pdf_fid"], ids["supp1_xlsx_fid"]],
        ids["doc2_id"]: [ids["main2_fid"], ids["supp2_docx_fid"]],
    }
    assert s5["completed_documents"] == 2
    assert s5["failed_documents"] == 0
    assert s5["review_pending_documents"] == 0
    assert s5["secondary_probe"]["probe_term"] == "ZEB-8810"
    assert s5["quoted_file_ids_by_document"][ids["doc1_id"]] == [ids["main1_fid"]]
    assert s5["quoted_file_ids_by_document"][ids["doc2_id"]] == [ids["main2_fid"]]

    # Stage 6 removal verified
    assert evidence["stages"]["stage6_remove"]["removed_file_id"] == ids["supp1_xlsx_fid"]
    assert evidence["stages"]["stage6_remove"]["remaining_ready_file_count"] == 2

    # Full cleanup ran in reverse order
    assert state["deleted_flows"] == [ids["batch_flow_id"], ids["flow_id"]]
    assert state["unloaded_chat_doc"] is True
    assert len(state["deleted_sessions"]) == 2
    assert state["deleted_docs"] == [ids["doc2_id"], ids["doc1_id"]]


def test_cleanup_failure_marks_overall_status_fail(monkeypatch, tmp_path):
    smoke = _load_smoke_module()
    _state, ids = _install_full_mock_backend(
        monkeypatch,
        smoke,
        fail_cleanup_doc_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
    )

    args = smoke.parse_args(
        [
            "--auth-mode",
            "dev-mode",
            "--delete-existing-documents",
            "--evidence-dir",
            str(tmp_path),
            "--poll-interval-seconds",
            "0.0",
        ]
    )
    evidence = smoke.run(args)

    assert evidence["overall_status"] == "fail"
    assert "cleanup_failures" in evidence
    assert any(ids["doc2_id"] in f["step"] for f in evidence["cleanup_failures"])


def test_no_secret_values_leak_into_evidence_json(monkeypatch, tmp_path):
    smoke = _load_smoke_module()
    secret_token = "eyJhbGciOiJSUzI1NiJ9.SUPER_SECRET_ID_TOKEN_VALUE_999"
    secret_password = "SuperSecretCuratorPassword!888"
    secret_client = "SuperSecretClientSecret!777"

    def failing_http(method, url, *, headers=None, json_body=None, data=None, timeout=30.0):
        raise smoke.dev_smoke.SmokeFailure(
            f"Simulated failure leaking {secret_token} and {secret_password} and {secret_client}"
        )

    monkeypatch.setattr(smoke.dev_smoke, "http_request", failing_http)

    exit_code = smoke.main(
        [
            "--auth-mode",
            "curator-cookie",
            "--env-file",
            str(tmp_path / "nonexistent.env"),
            "--curator-id-token",
            secret_token,
            "--curator-password",
            secret_password,
            "--client-secret",
            secret_client,
            "--evidence-dir",
            str(tmp_path),
        ]
    )

    assert exit_code == 1
    evidence_files = list(tmp_path.glob("supplemental_files_live_smoke_*.json"))
    assert len(evidence_files) == 1
    raw_json = evidence_files[0].read_text(encoding="utf-8")
    assert secret_token not in raw_json
    assert secret_password not in raw_json
    assert secret_client not in raw_json
    assert "[REDACTED]" in raw_json


def test_env_file_secrets_are_redacted_on_auth_failure(monkeypatch, tmp_path, capsys):
    smoke = _load_smoke_module()
    env_password = "DotEnvCuratorPassword!4321"
    env_client_secret = "DotEnvClientSecret!9876"
    env_file = tmp_path / "smoke.env"
    env_file.write_text(
        f"ABC_LITERATURE_READY_UPLOAD_SMOKE_CURATOR_PASSWORD={env_password}\n"
        f"ABC_LITERATURE_READY_UPLOAD_SMOKE_CLIENT_SECRET={env_client_secret}\n",
        encoding="utf-8",
    )

    def failing_auth(args, resolved_env_file):
        raise smoke.dev_smoke.SmokeFailure(
            f"Cognito auth failed with password={env_password} secret={env_client_secret}"
        )

    monkeypatch.setattr(smoke.dev_smoke, "resolve_auth_context", failing_auth)

    exit_code = smoke.main(
        [
            "--auth-mode",
            "curator-cookie",
            "--env-file",
            str(env_file),
            "--evidence-dir",
            str(tmp_path),
        ]
    )

    assert exit_code == 1
    captured = capsys.readouterr()
    combined_io = captured.out + captured.err
    assert env_password not in combined_io
    assert env_client_secret not in combined_io
    assert "[REDACTED]" in combined_io

    evidence_files = list(tmp_path.glob("supplemental_files_live_smoke_*.json"))
    assert len(evidence_files) == 1
    raw_json = evidence_files[0].read_text(encoding="utf-8")
    assert env_password not in raw_json
    assert env_client_secret not in raw_json
    assert "[REDACTED]" in raw_json


def test_wait_for_import_and_initial_supplements_fails_fast_on_child_job_failure(monkeypatch):
    smoke = _load_smoke_module()
    doc_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    import_job_id = "30000000-0000-0000-0000-000000000001"
    child_job_id = "30000000-0000-0000-0000-000000000099"

    def make_resp(obj):
        text = json.dumps(obj)
        return smoke.dev_smoke.Response(200, text.encode(), text, obj)

    # Case 1: child job failed
    def fake_child_failed(method, url, **kwargs):
        if url.endswith(f"/weaviate/pdf-jobs/{import_job_id}"):
            return make_resp({"job_id": import_job_id, "status": "completed", "metadata": {}})
        if "/weaviate/pdf-jobs?" in url:
            return make_resp(
                {
                    "jobs": [
                        {
                            "job_id": child_job_id,
                            "document_id": doc_id,
                            "status": "failed",
                            "error_message": "provider outage",
                        }
                    ]
                }
            )
        raise AssertionError(f"Unexpected call: {method} {url}")

    monkeypatch.setattr(smoke.dev_smoke, "http_request", fake_child_failed)
    with pytest.raises(smoke.dev_smoke.SmokeFailure, match="ended with status='failed'"):
        smoke.wait_for_import_and_initial_supplements(
            base_url="http://127.0.0.1:8000",
            document_id=doc_id,
            import_job_id=import_job_id,
            expected_provider_file_ids=["p1-pdf"],
            headers={},
            timeout_seconds=10.0,
            poll_interval_seconds=0.0,
            checks=[],
            step_prefix="test",
        )

    # Case 2: child job completed with left_out supplement entry
    def fake_child_left_out(method, url, **kwargs):
        if url.endswith(f"/weaviate/pdf-jobs/{import_job_id}"):
            return make_resp({"job_id": import_job_id, "status": "completed", "metadata": {}})
        if "/weaviate/pdf-jobs?" in url:
            return make_resp(
                {
                    "jobs": [
                        {
                            "job_id": child_job_id,
                            "document_id": doc_id,
                            "status": "completed",
                            "metadata": {
                                "supplements": [
                                    {
                                        "provider_file_id": "p1-pdf",
                                        "state": "left_out",
                                        "reason_code": "file_changed_since_listed",
                                    }
                                ]
                            },
                        }
                    ]
                }
            )
        raise AssertionError(f"Unexpected call: {method} {url}")

    monkeypatch.setattr(smoke.dev_smoke, "http_request", fake_child_left_out)
    with pytest.raises(smoke.dev_smoke.SmokeFailure, match="failed/left_out supplement"):
        smoke.wait_for_import_and_initial_supplements(
            base_url="http://127.0.0.1:8000",
            document_id=doc_id,
            import_job_id=import_job_id,
            expected_provider_file_ids=["p1-pdf"],
            headers={},
            timeout_seconds=10.0,
            poll_interval_seconds=0.0,
            checks=[],
            step_prefix="test",
        )


def test_cleanup_document_with_retry_cancels_active_jobs_and_retries_409(monkeypatch):
    smoke = _load_smoke_module()
    doc_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    active_job_id = "30000000-0000-0000-0000-000000000077"
    delete_attempts = {"count": 0}
    cancelled_jobs: list[str] = []

    def make_resp(code, obj):
        text = json.dumps(obj)
        return smoke.dev_smoke.Response(code, text.encode(), text, obj)

    def fake_http(method, url, **kwargs):
        if method == "DELETE" and url.endswith(f"/weaviate/documents/{doc_id}"):
            delete_attempts["count"] += 1
            if delete_attempts["count"] < 3:
                return make_resp(409, {"detail": "paper lock held"})
            return make_resp(200, {"success": True})
        if method == "GET" and "/weaviate/pdf-jobs?" in url:
            return make_resp(
                200,
                {
                    "jobs": [
                        {"job_id": active_job_id, "status": "running"},
                    ]
                },
            )
        if method == "POST" and url.endswith(f"/weaviate/pdf-jobs/{active_job_id}/cancel"):
            cancelled_jobs.append(active_job_id)
            return make_resp(200, {"success": True})
        raise AssertionError(f"Unexpected call: {method} {url}")

    monkeypatch.setattr(smoke.dev_smoke, "http_request", fake_http)
    checks: list[dict] = []
    resp = smoke.cleanup_document_with_retry(
        base_url="http://127.0.0.1:8000",
        document_id=doc_id,
        headers={},
        checks=checks,
        max_attempts=5,
        retry_delay_seconds=0.0,
    )

    assert resp.status_code == 200
    assert delete_attempts["count"] == 3
    assert active_job_id in cancelled_jobs
    assert len(checks) == 1
    assert checks[0]["ok"] is True
    assert checks[0]["payload"]["attempts"] == 3
    assert checks[0]["payload"]["cancelled_jobs"] == [active_job_id]


def test_stage2_allows_one_chunk_pdf_initial_supplement_with_title_overlap(monkeypatch, tmp_path):
    """A 1-chunk PDF initial supplement whose text overlaps main_source_markdown
    (e.g. repeated paper title) must not fail Stage 2 when GET /chunks omits
    per-chunk file_id and the exact before/after attached-supplement delta > 0."""
    smoke = _load_smoke_module()
    _state, ids = _install_full_mock_backend(monkeypatch, smoke)
    orig_http = smoke.dev_smoke.http_request

    def wrapped_http(method, url, *, headers=None, json_body=None, data=None, timeout=30.0):
        response = orig_http(method, url, headers=headers, json_body=json_body, data=data, timeout=timeout)
        if method == "GET" and f"/weaviate/documents/{ids['doc1_id']}/chunks" in url:
            payload = dict(response.json_body)
            updated_chunks = []
            for chunk in payload["chunks"]:
                item = dict(chunk)
                if item.get("id") == "doc1-chunk-1":
                    # Single-chunk PDF supplement whose header overlaps main paper markdown.
                    item["content"] = "Main manuscript discusses wild-type fruit fly wings. Supplementary Figure."
                updated_chunks.append(item)
            payload["chunks"] = updated_chunks
            text = json.dumps(payload)
            return smoke.dev_smoke.Response(200, text.encode(), text, payload)
        return response

    monkeypatch.setattr(smoke.dev_smoke, "http_request", wrapped_http)
    args = smoke.parse_args(
        [
            "--auth-mode",
            "dev-mode",
            "--delete-existing-documents",
            "--skip-chat",
            "--skip-flow",
            "--skip-batch",
            "--skip-remove",
            "--evidence-dir",
            str(tmp_path),
            "--poll-interval-seconds",
            "0.0",
        ]
    )
    evidence = smoke.run(args)

    assert evidence["overall_status"] == "pass", evidence.get("error")
    s2 = evidence["stages"]["stage2_viewer_chunks_and_probes"]
    assert s2["chunk_counts"]["pre_attach"] == 2
    assert s2["chunk_counts"]["initial_supplement"] == 0
    assert s2["chunk_counts"]["initial_supplement_heuristic_used"] is True
    assert s2["chunk_counts"]["attach_supplement"] == 1
    assert s2["attach_supplement_probe"]["probe_term"] == "XYL-7741"


def test_stage4_flow_session_is_cleaned_up_on_execute_failure(monkeypatch, tmp_path):
    smoke = _load_smoke_module()
    state, _ids = _install_full_mock_backend(monkeypatch, smoke)
    orig_http = smoke.dev_smoke.http_request

    def wrapped_http(method, url, *, headers=None, json_body=None, data=None, timeout=30.0):
        if method == "POST" and url.endswith("/api/chat/execute-flow"):
            return smoke.dev_smoke.Response(500, b"boom", "boom", None)
        return orig_http(method, url, headers=headers, json_body=json_body, data=data, timeout=timeout)

    monkeypatch.setattr(smoke.dev_smoke, "http_request", wrapped_http)
    args = smoke.parse_args(
        [
            "--auth-mode",
            "dev-mode",
            "--env-file",
            str(tmp_path / "nonexistent.env"),
            "--delete-existing-documents",
            "--skip-chat",
            "--skip-batch",
            "--skip-remove",
            "--evidence-dir",
            str(tmp_path),
            "--poll-interval-seconds",
            "0.0",
        ]
    )
    evidence = smoke.run(args)

    assert evidence["overall_status"] == "fail"
    assert any(sid.startswith("supplemental-smoke-flow-") for sid in state["deleted_sessions"])
