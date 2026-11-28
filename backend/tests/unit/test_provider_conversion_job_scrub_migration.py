"""Regression tests for Alembic revision e1343a1b2c3d (ALL-1343).

Verifies that historical provider-conversion jobs carrying restricted filenames,
whitespace-only per-file errors, short-truncated copies, reference-wide pending
file counts, or another group's readiness hints across ``pdf_processing_jobs``
(``metadata_json``, ``progress_percentage``, ``message``, ``error_message``),
``pdf_documents.error_message``, and ``pdf_document_files.error_message`` are
scrubbed cleanly so no complete public response leaks other groups' files or
conversion progress.
"""

from __future__ import annotations

from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import sys
import types

import pytest
import sqlalchemy as sa

from src.api import documents
from src.schemas.pdf_jobs import PdfJobResponse


MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / "e1343a1b2c3d_scrub_provider_conversion_job_details.py"
)


class _BindOp:
    def __init__(self, connection: sa.Connection) -> None:
        self._connection = connection

    def get_bind(self) -> sa.Connection:
        return self._connection


def _load_migration(monkeypatch: pytest.MonkeyPatch):
    dummy_alembic = types.ModuleType("alembic")
    setattr(dummy_alembic, "op", object())
    monkeypatch.setitem(sys.modules, "alembic", dummy_alembic)
    spec = spec_from_file_location("scrub_provider_conversion_job_details", MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _create_tables(connection: sa.Connection) -> None:
    connection.execute(
        sa.text(
            """
            CREATE TABLE pdf_documents (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                error_message TEXT
            )
            """
        )
    )
    connection.execute(
        sa.text(
            """
            CREATE TABLE pdf_document_files (
                id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL,
                role TEXT NOT NULL,
                status TEXT NOT NULL,
                source_provider_converted_artifact_id TEXT,
                error_message TEXT
            )
            """
        )
    )
    connection.execute(
        sa.text(
            """
            CREATE TABLE pdf_processing_jobs (
                id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                filename TEXT,
                status TEXT NOT NULL,
                current_stage TEXT,
                progress_percentage INTEGER NOT NULL DEFAULT 0,
                message TEXT,
                cancel_requested BOOLEAN NOT NULL DEFAULT 0,
                error_message TEXT,
                metadata_json TEXT
            )
            """
        )
    )


def _to_public_job(row: dict) -> PdfJobResponse:
    now = datetime(2026, 11, 28, tzinfo=timezone.utc)
    return PdfJobResponse(
        job_id=row["id"],
        document_id=row["document_id"],
        user_id=row["user_id"],
        filename=row["filename"],
        status=row["status"],
        current_stage=row["current_stage"],
        progress_percentage=row["progress_percentage"],
        message=row["message"],
        cancel_requested=bool(row["cancel_requested"]),
        error_message=row["error_message"],
        metadata=json.loads(row["metadata_json"]) if row["metadata_json"] else None,
        created_at=now,
        started_at=now,
        updated_at=now,
        completed_at=now if row["status"] in {"completed", "failed", "cancelled"} else None,
    )


def test_upgrade_scrubs_restricted_filenames_short_truncations_counts_and_readiness_leaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_migration(monkeypatch)
    assert module.revision == "e1343a1b2c3d"
    assert module.down_revision == "c1460f9a0b1d"

    restricted_name = "GB_restricted_other_group_secret.pdf"
    long_raw_error = f"{restricted_name}: private parser trace " + ("x" * 60)
    interrupted_err = "GB_internal_supplement.pdf: conversion failed"
    short_raw_error = "GB.pdf: parser error"
    whitespace_err_name = "GB_whitespace_error_secret.pdf"
    whitespace_raw_error = f"{whitespace_err_name}:  "

    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        _create_tables(connection)

        # 1. Historical failed conversion job with restricted filename in metadata,
        #    job message/error_message, truncated paper error_message, and file error_message.
        connection.execute(
            sa.text("INSERT INTO pdf_documents VALUES (:id, 'failed', :err)"),
            {"id": "doc-failed", "err": long_raw_error[:48]},
        )
        connection.execute(
            sa.text("INSERT INTO pdf_document_files VALUES (:id, :doc_id, 'main', 'failed', NULL, :err)"),
            {"id": "file-failed-main", "doc_id": "doc-failed", "err": long_raw_error},
        )
        connection.execute(
            sa.text("INSERT INTO pdf_document_files VALUES (:id, :doc_id, 'supplement', 'failed', NULL, :err)"),
            {"id": "file-unrelated-err", "doc_id": "doc-failed", "err": "Unrelated supplement error"},
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_processing_jobs VALUES "
                "(:id, :doc_id, 42, 'paper.pdf', 'failed', 'failed', 100, :msg, 0, :err, :meta)"
            ),
            {
                "id": "job-failed",
                "doc_id": "doc-failed",
                "msg": long_raw_error,
                "err": long_raw_error,
                "meta": json.dumps(
                    {
                        "document_source": {
                            "conversion_status": "failed",
                            "conversion_job_id": "abc-job-77",
                            "converted_classes": ["converted_merged_supplement"],
                            "conversion_error_message": long_raw_error,
                            "per_mod_status": [{"mod": "GROUP_B", "main_converted": False}],
                            "per_file_progress": [
                                {
                                    "source": {"display_name": restricted_name, "file_class": "main"},
                                    "status": "failed",
                                    "error": "private parser trace",
                                }
                            ],
                        },
                        "supplements": [{"provider_file_id": "10", "state": "left_out"}],
                    }
                ),
            },
        )

        # 2. Interrupted failure: worker wrote provider error onto paper & file, then
        #    stale-job reconciliation gave the job its own stale-inactivity message.
        stale_msg = (
            "Job marked failed automatically after stale inactivity; "
            "likely interrupted before terminal state update"
        )
        connection.execute(
            sa.text("INSERT INTO pdf_documents VALUES ('doc-interrupted', 'failed', :err)"),
            {"err": interrupted_err},
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_document_files VALUES "
                "('file-interrupted', 'doc-interrupted', 'main', 'failed', NULL, :err)"
            ),
            {"err": interrupted_err},
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_processing_jobs VALUES "
                "('job-interrupted', 'doc-interrupted', 42, 'paper2.pdf', 'failed', "
                "'provider_conversion', 20, :stale, 0, :stale, :meta)"
            ),
            {
                "stale": stale_msg,
                "meta": json.dumps(
                    {
                        "document_source": {
                            "conversion_status": "failed",
                            "conversion_job_id": "abc-job-int",
                            "conversion_error_message": interrupted_err,
                            "per_file_progress": [
                                {
                                    "source": {"display_name": "GB_internal_supplement.pdf"},
                                    "status": "failed",
                                    "error": "conversion failed",
                                }
                            ],
                        }
                    }
                ),
            },
        )

        # 3. Completed job whose selected main artifact finished importing despite a
        #    reference-wide failed conversion payload: must keep "Processing completed".
        connection.execute(
            sa.text("INSERT INTO pdf_documents VALUES ('doc-completed-after-fail', 'completed', NULL)"),
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_document_files VALUES "
                "('file-completed-after-fail', 'doc-completed-after-fail', 'main', 'ready', 'md-1', NULL)"
            ),
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_processing_jobs VALUES "
                "('job-completed-after-fail', 'doc-completed-after-fail', 42, 'ok.pdf', 'completed', "
                "'completed', 100, 'Processing completed', 0, NULL, :meta)"
            ),
            {
                "meta": json.dumps(
                    {
                        "document_source": {
                            "conversion_status": "failed",
                            "conversion_job_id": "abc-job-comp",
                            "conversion_error_message": interrupted_err,
                            "per_file_progress": [
                                {
                                    "source": {"display_name": "GB_internal_supplement.pdf"},
                                    "status": "failed",
                                    "error": "conversion failed",
                                }
                            ],
                        }
                    }
                ),
            },
        )

        # 4. Short truncation limits (6 chars "GB.pdf" on paper, 1 char "G" on file)
        #    copied from a longer provider error beginning "GB.pdf: parser error".
        connection.execute(
            sa.text("INSERT INTO pdf_documents VALUES ('doc-short-trunc', 'failed', 'GB.pdf')"),
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_document_files VALUES "
                "('file-short-trunc', 'doc-short-trunc', 'main', 'failed', NULL, 'G')"
            ),
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_processing_jobs VALUES "
                "('job-short-trunc', 'doc-short-trunc', 42, 'short.pdf', 'failed', 'failed', 100, "
                ":err, 0, 'GB.pdf', :meta)"
            ),
            {
                "err": short_raw_error,
                "meta": json.dumps(
                    {
                        "document_source": {
                            "conversion_status": "failed",
                            "per_file_progress": [
                                {
                                    "source": {"display_name": "GB.pdf"},
                                    "status": "failed",
                                    "error": "parser error",
                                }
                            ],
                        }
                    }
                ),
            },
        )

        # 5. Whitespace-only per-file error (" "): historical formatter treated " " as
        #    truthy and wrote "<filename>:  " into job, paper, and file fields.
        connection.execute(
            sa.text("INSERT INTO pdf_documents VALUES ('doc-whitespace-err', 'failed', :err)"),
            {"err": whitespace_raw_error},
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_document_files VALUES "
                "('file-whitespace-err', 'doc-whitespace-err', 'main', 'failed', NULL, :err)"
            ),
            {"err": whitespace_raw_error},
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_processing_jobs VALUES "
                "('job-whitespace-err', 'doc-whitespace-err', 42, 'ws.pdf', 'failed', 'failed', 100, "
                ":err, 0, :err, :meta)"
            ),
            {
                "err": whitespace_raw_error,
                "meta": json.dumps(
                    {
                        "document_source": {
                            "conversion_status": "failed",
                            "conversion_job_id": "abc-job-ws",
                            "per_file_progress": [
                                {
                                    "source": {"display_name": whitespace_err_name},
                                    "status": "failed",
                                    "error": " ",
                                }
                            ],
                        }
                    }
                ),
            },
        )

        # 6. Historical running wait disclosing another group's readiness (35% + ready
        #    message) with no selected main artifact on pdf_document_files.
        connection.execute(
            sa.text("INSERT INTO pdf_documents VALUES ('doc-running-leak', 'processing', NULL)"),
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_document_files VALUES "
                "('file-running-leak', 'doc-running-leak', 'main', 'pending', NULL, NULL)"
            ),
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_processing_jobs VALUES "
                "('job-running-leak', 'doc-running-leak', 42, 'wait.pdf', 'running', "
                "'provider_conversion', 35, "
                "'ABC Literature main text is ready; importing converted Markdown', 0, NULL, :meta)"
            ),
            {
                "meta": json.dumps(
                    {
                        "document_source": {
                            "conversion_status": "running",
                            "conversion_job_id": "abc-job-wait",
                            "converted_classes": ["converted_merged_main"],
                            "per_file_progress": [],
                        }
                    }
                ),
            },
        )

        # 7. Legacy wait that reached 35% from another group's readiness then timed out
        #    (current_stage='failed') or was cancelled (current_stage='cancelled'), with
        #    no selected main artifact: 35% -> 20%, terminal messages preserved.
        timeout_msg = "ABC had not converted this paper 60 minutes after the import started, so the import stopped."
        cancel_msg = "Processing cancelled by user request"
        connection.execute(
            sa.text("INSERT INTO pdf_documents VALUES ('doc-timeout-35', 'failed', :err)"),
            {"err": timeout_msg},
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_document_files VALUES "
                "('file-timeout-35', 'doc-timeout-35', 'main', 'failed', NULL, :err)"
            ),
            {"err": timeout_msg},
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_processing_jobs VALUES "
                "('job-timeout-35', 'doc-timeout-35', 42, 't.pdf', 'failed', 'failed', 35, "
                ":msg, 0, :msg, :meta)"
            ),
            {
                "msg": timeout_msg,
                "meta": json.dumps(
                    {
                        "document_source": {
                            "conversion_status": "running",
                            "conversion_job_id": "abc-job-t35",
                            "converted_classes": ["converted_merged_main"],
                        }
                    }
                ),
            },
        )
        connection.execute(
            sa.text("INSERT INTO pdf_documents VALUES ('doc-cancel-35', 'failed', :err)"),
            {"err": cancel_msg},
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_document_files VALUES "
                "('file-cancel-35', 'doc-cancel-35', 'main', 'failed', NULL, :err)"
            ),
            {"err": cancel_msg},
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_processing_jobs VALUES "
                "('job-cancel-35', 'doc-cancel-35', 42, 'c.pdf', 'cancelled', 'cancelled', 35, "
                ":msg, 1, NULL, :meta)"
            ),
            {
                "msg": cancel_msg,
                "meta": json.dumps(
                    {
                        "document_source": {
                            "conversion_status": "running",
                            "conversion_job_id": "abc-job-c35",
                            "converted_classes": ["converted_merged_main"],
                        }
                    }
                ),
            },
        )

        # 8. Interrupted 'converted' poll with no selected main artifact: keeps legitimate
        #    aggregate 35% progress, but normalizes leaked ready message to aggregate wording.
        connection.execute(
            sa.text("INSERT INTO pdf_documents VALUES ('doc-conv-interrupted', 'processing', NULL)"),
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_document_files VALUES "
                "('file-conv-interrupted', 'doc-conv-interrupted', 'main', 'pending', NULL, NULL)"
            ),
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_processing_jobs VALUES "
                "('job-conv-interrupted', 'doc-conv-interrupted', 42, 'ci.pdf', 'running', "
                "'provider_conversion', 35, "
                "'ABC Literature main text is ready; importing converted Markdown', 0, NULL, :meta)"
            ),
            {
                "meta": json.dumps(
                    {
                        "document_source": {
                            "conversion_status": "converted",
                            "conversion_job_id": "abc-job-ci",
                            "converted_classes": ["converted_merged_main"],
                        }
                    }
                ),
            },
        )

        # 9. Pre-cc0ce06dd running messages carrying reference-wide pending file counts
        #    (both singular "1 file pending" and plural "2 files pending").
        for suffix, msg in (
            ("1", "ABC Literature conversion running (1 file pending)"),
            ("2", "ABC Literature conversion running (2 files pending)"),
        ):
            connection.execute(
                sa.text("INSERT INTO pdf_documents VALUES (:doc_id, 'processing', NULL)"),
                {"doc_id": f"doc-count-{suffix}"},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO pdf_document_files VALUES "
                    "(:fid, :doc_id, 'main', 'pending', NULL, NULL)"
                ),
                {"fid": f"file-count-{suffix}", "doc_id": f"doc-count-{suffix}"},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO pdf_processing_jobs VALUES "
                    "(:jid, :doc_id, 42, 'cnt.pdf', 'running', 'provider_conversion', 20, "
                    ":msg, 0, NULL, :meta)"
                ),
                {
                    "jid": f"job-count-{suffix}",
                    "doc_id": f"doc-count-{suffix}",
                    "msg": msg,
                    "meta": json.dumps(
                        {
                            "document_source": {
                                "conversion_status": "running",
                                "conversion_job_id": f"abc-job-cnt-{suffix}",
                                "per_file_progress": [{"status": "pending"}],
                            }
                        }
                    ),
                },
            )

        # 10. Historical running wait where authorized selection WAS recorded on the
        #     paper's main file: preserves 35% and ready message while stripping metadata.
        connection.execute(
            sa.text("INSERT INTO pdf_documents VALUES ('doc-running-selected', 'processing', NULL)"),
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_document_files VALUES "
                "('file-running-selected', 'doc-running-selected', 'main', 'pending', 'md-88', NULL)"
            ),
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_processing_jobs VALUES "
                "('job-running-selected', 'doc-running-selected', 42, 'sel.pdf', 'running', "
                "'provider_conversion', 35, "
                "'ABC Literature main text is ready; importing converted Markdown', 0, NULL, :meta)"
            ),
            {
                "meta": json.dumps(
                    {
                        "document_source": {
                            "conversion_status": "running",
                            "conversion_job_id": "abc-job-sel",
                            "converted_classes": ["converted_merged_main"],
                        }
                    }
                ),
            },
        )

        # 11. Prior 20% vs prior 35% waits receiving the exact same terminal provider
        #     answer (failed or no_sources): after migration both expose identical
        #     progress (20%) and preserve their terminal reasons.
        term_fail_raw = "GB_other_group_term.pdf: final parser crash"
        term_nosrc_msg = "ABC Literature conversion found no convertible source files"
        for pct in (20, 35):
            connection.execute(
                sa.text("INSERT INTO pdf_documents VALUES (:doc_id, 'failed', :err)"),
                {"doc_id": f"doc-term-fail-{pct}", "err": term_fail_raw},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO pdf_document_files VALUES "
                    "(:fid, :doc_id, 'main', 'failed', NULL, :err)"
                ),
                {
                    "fid": f"file-term-fail-{pct}",
                    "doc_id": f"doc-term-fail-{pct}",
                    "err": term_fail_raw,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO pdf_processing_jobs VALUES "
                    "(:jid, :doc_id, 42, 'tf.pdf', 'failed', 'failed', :pct, "
                    ":err, 0, :err, :meta)"
                ),
                {
                    "jid": f"job-term-fail-{pct}",
                    "doc_id": f"doc-term-fail-{pct}",
                    "pct": pct,
                    "err": term_fail_raw,
                    "meta": json.dumps(
                        {
                            "document_source": {
                                "conversion_status": "failed",
                                "conversion_job_id": "abc-job-term-fail",
                                "converted_classes": [],
                                "per_file_progress": [
                                    {
                                        "source": {"display_name": "GB_other_group_term.pdf"},
                                        "status": "failed",
                                        "error": "final parser crash",
                                    }
                                ],
                            }
                        }
                    ),
                },
            )

            connection.execute(
                sa.text("INSERT INTO pdf_documents VALUES (:doc_id, 'failed', :err)"),
                {"doc_id": f"doc-term-nosrc-{pct}", "err": term_nosrc_msg},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO pdf_document_files VALUES "
                    "(:fid, :doc_id, 'main', 'failed', NULL, :err)"
                ),
                {
                    "fid": f"file-term-nosrc-{pct}",
                    "doc_id": f"doc-term-nosrc-{pct}",
                    "err": term_nosrc_msg,
                },
            )
            connection.execute(
                sa.text(
                    "INSERT INTO pdf_processing_jobs VALUES "
                    "(:jid, :doc_id, 42, 'tn.pdf', 'failed', 'failed', :pct, "
                    ":msg, 0, :msg, :meta)"
                ),
                {
                    "jid": f"job-term-nosrc-{pct}",
                    "doc_id": f"doc-term-nosrc-{pct}",
                    "pct": pct,
                    "msg": term_nosrc_msg,
                    "meta": json.dumps(
                        {
                            "document_source": {
                                "conversion_status": "no_sources",
                                "conversion_job_id": "abc-job-term-nosrc",
                                "converted_classes": [],
                                "per_file_progress": [],
                            }
                        }
                    ),
                },
            )

        # 12. Prior 35% wait whose final failure wrote clean metadata (no disallowed
        #     keys) with conversion_status='failed': still normalized to 20%.
        connection.execute(
            sa.text("INSERT INTO pdf_documents VALUES ('doc-clean-meta-35', 'failed', :err)"),
            {"err": "Provider conversion failed"},
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_document_files VALUES "
                "('file-clean-meta-35', 'doc-clean-meta-35', 'main', 'failed', NULL, :err)"
            ),
            {"err": "Provider conversion failed"},
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_processing_jobs VALUES "
                "('job-clean-meta-35', 'doc-clean-meta-35', 42, 'cm.pdf', 'failed', 'failed', 35, "
                "'Provider conversion failed', 0, 'Provider conversion failed', :meta)"
            ),
            {
                "meta": json.dumps({"document_source": {"conversion_status": "failed"}}),
            },
        )

        # 13. Failed job where last_result was None (no disallowed legacy keys, 100%): untouched.
        connection.execute(
            sa.text("INSERT INTO pdf_documents VALUES ('doc-local-fail', 'failed', :err)"),
            {"err": "Provider conversion requires a request curator token"},
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_processing_jobs VALUES "
                "('job-local-fail', 'doc-local-fail', 42, 'local.pdf', 'failed', 'failed', 100, "
                ":err, 0, :err, :meta)"
            ),
            {
                "err": "Provider conversion requires a request curator token",
                "meta": json.dumps({"document_source": {"conversion_status": "failed"}}),
            },
        )

        # 14. Unrelated ordinary local upload job: untouched.
        connection.execute(
            sa.text("INSERT INTO pdf_documents VALUES ('doc-plain', 'failed', 'PDFX timeout')"),
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_processing_jobs VALUES "
                "('job-plain', 'doc-plain', 42, 'plain.pdf', 'failed', 'failed', 0, "
                "'PDFX timeout', 0, 'PDFX timeout', NULL)"
            ),
        )

        setattr(module, "op", _BindOp(connection))
        first_counts = module.scrub_provider_conversion_job_details(connection)
        second_counts = module.scrub_provider_conversion_job_details(connection)

        jobs = {
            row["id"]: dict(row)
            for row in connection.execute(sa.text("SELECT * FROM pdf_processing_jobs")).mappings()
        }
        docs = {
            row["id"]: dict(row)
            for row in connection.execute(sa.text("SELECT * FROM pdf_documents")).mappings()
        }
        files = {
            row["id"]: dict(row)
            for row in connection.execute(sa.text("SELECT * FROM pdf_document_files")).mappings()
        }

    assert first_counts == {"jobs_updated": 17, "documents_updated": 8, "files_updated": 8}
    assert second_counts == {"jobs_updated": 0, "documents_updated": 0, "files_updated": 0}

    # 1. Full failed job: restricted filename absent from every public surface and DB JSON.
    public_failed = _to_public_job(jobs["job-failed"])
    failed_snapshot = documents._status_snapshot_from_job(public_failed)
    failed_pipeline = documents._pipeline_payload_from_job(public_failed)
    assert failed_pipeline is not None
    expected_failed = "Provider conversion failed (job abc-job-77)"
    assert public_failed.message == expected_failed
    assert public_failed.error_message == expected_failed
    assert json.loads(jobs["job-failed"]["metadata_json"]) == {
        "document_source": {
            "conversion_status": "failed",
            "conversion_job_id": "abc-job-77",
        },
        "supplements": [{"provider_file_id": "10", "state": "left_out"}],
    }
    assert docs["doc-failed"]["error_message"] == expected_failed
    assert files["file-failed-main"]["error_message"] == expected_failed
    assert files["file-unrelated-err"]["error_message"] == "Unrelated supplement error"
    for serialized in (
        public_failed.model_dump_json(),
        json.dumps(failed_snapshot, default=str),
        json.dumps(failed_pipeline, default=str),
        json.dumps(docs["doc-failed"]),
        json.dumps(files["file-failed-main"]),
    ):
        assert restricted_name not in serialized
        assert "private parser trace" not in serialized

    # 2. Interrupted failure: stale message preserved on job; paper & file scrubbed.
    public_interrupted = _to_public_job(jobs["job-interrupted"])
    assert public_interrupted.message == stale_msg
    assert public_interrupted.error_message == stale_msg
    assert docs["doc-interrupted"]["error_message"] == "Provider conversion failed (job abc-job-int)"
    assert files["file-interrupted"]["error_message"] == "Provider conversion failed (job abc-job-int)"
    assert "GB_internal_supplement.pdf" not in json.dumps(
        [public_interrupted.model_dump(mode="json"), docs["doc-interrupted"], files["file-interrupted"]]
    )

    # 3. Completed job after reference-wide failed conversion keeps "Processing completed".
    public_completed = _to_public_job(jobs["job-completed-after-fail"])
    assert public_completed.message == "Processing completed"
    assert public_completed.error_message is None

    # 4. Short truncation (6 chars & 1 char) scrubbed on job, paper, and file.
    public_short = _to_public_job(jobs["job-short-trunc"])
    assert public_short.message == "Provider conversion failed"
    assert public_short.error_message == "Provider conversion failed"
    assert docs["doc-short-trunc"]["error_message"] == "Provider conversion failed"
    assert files["file-short-trunc"]["error_message"] == "Provider conversion failed"
    assert "GB.pdf" not in json.dumps(
        [public_short.model_dump(mode="json"), docs["doc-short-trunc"], files["file-short-trunc"]]
    )

    # 5. Whitespace-only per-file error scrubbed from job, paper, and file.
    public_ws = _to_public_job(jobs["job-whitespace-err"])
    assert public_ws.message == "Provider conversion failed (job abc-job-ws)"
    assert public_ws.error_message == "Provider conversion failed (job abc-job-ws)"
    assert docs["doc-whitespace-err"]["error_message"] == "Provider conversion failed (job abc-job-ws)"
    assert files["file-whitespace-err"]["error_message"] == "Provider conversion failed (job abc-job-ws)"
    assert whitespace_err_name not in json.dumps(
        [public_ws.model_dump(mode="json"), docs["doc-whitespace-err"], files["file-whitespace-err"]]
    )

    # 6. Historical running wait without selected artifact normalized to 20% + running.
    public_running = _to_public_job(jobs["job-running-leak"])
    running_snapshot = documents._status_snapshot_from_job(public_running)
    running_pipeline = documents._pipeline_payload_from_job(public_running)
    assert running_pipeline is not None
    assert public_running.progress_percentage == 20
    assert public_running.message == "Provider conversion running"
    assert running_snapshot["progress"] == 20
    assert running_snapshot["message"] == "Provider conversion running"
    assert running_pipeline["progress_percentage"] == 20
    assert running_pipeline["message"] == "Provider conversion running"

    # 7. Timed-out & cancelled waits that reached 35% from another group's readiness
    #    are normalized to 20% while keeping their terminal timeout/cancel messages.
    public_timeout = _to_public_job(jobs["job-timeout-35"])
    assert public_timeout.progress_percentage == 20
    assert public_timeout.message == timeout_msg
    assert public_timeout.error_message == timeout_msg
    assert documents._status_snapshot_from_job(public_timeout)["progress"] == 20
    public_cancel = _to_public_job(jobs["job-cancel-35"])
    assert public_cancel.progress_percentage == 20
    assert public_cancel.message == cancel_msg
    assert documents._status_snapshot_from_job(public_cancel)["progress"] == 20

    # 8. Interrupted 'converted' poll with no selected main artifact keeps 35% aggregate
    #    progress but replaces leaked ready message with aggregate converted wording.
    public_conv_int = _to_public_job(jobs["job-conv-interrupted"])
    assert public_conv_int.progress_percentage == 35
    assert public_conv_int.message == "Provider conversion completed; locating converted Markdown"
    assert documents._status_snapshot_from_job(public_conv_int)["progress"] == 35
    assert (
        documents._status_snapshot_from_job(public_conv_int)["message"]
        == "Provider conversion completed; locating converted Markdown"
    )

    # 9. Pre-cc0ce06dd pending file-count messages (singular & plural) normalized.
    for suffix in ("1", "2"):
        public_cnt = _to_public_job(jobs[f"job-count-{suffix}"])
        assert public_cnt.message == "Provider conversion running"
        assert "pending" not in (public_cnt.message or "")
        assert documents._status_snapshot_from_job(public_cnt)["message"] == "Provider conversion running"

    # 10. Historical running wait WITH selected artifact preserves 35% and converges
    #     recognized progress wording to canonical selected-main ready text.
    public_selected = _to_public_job(jobs["job-running-selected"])
    assert public_selected.progress_percentage == 35
    assert public_selected.message == "Provider main text is ready; importing converted Markdown"

    # 11. Prior 20% and prior 35% waits that received the same terminal answer
    #     ('failed' or 'no_sources') expose identical progress (20%) and preserve
    #     their terminal reasons.
    pub_fail_20 = _to_public_job(jobs["job-term-fail-20"])
    pub_fail_35 = _to_public_job(jobs["job-term-fail-35"])
    assert pub_fail_20.progress_percentage == 20
    assert pub_fail_35.progress_percentage == pub_fail_20.progress_percentage == 20
    assert pub_fail_35.message == pub_fail_20.message == "Provider conversion failed (job abc-job-term-fail)"
    assert pub_fail_35.error_message == pub_fail_20.error_message == "Provider conversion failed (job abc-job-term-fail)"
    assert pub_fail_35.metadata == pub_fail_20.metadata
    assert documents._status_snapshot_from_job(pub_fail_35) == documents._status_snapshot_from_job(pub_fail_20)
    fail_35_pipe = documents._pipeline_payload_from_job(pub_fail_35)
    fail_20_pipe = documents._pipeline_payload_from_job(pub_fail_20)
    assert fail_35_pipe is not None and fail_20_pipe is not None
    assert {k: v for k, v in fail_35_pipe.items() if k != "document_id"} == {
        k: v for k, v in fail_20_pipe.items() if k != "document_id"
    }
    assert docs["doc-term-fail-35"]["error_message"] == docs["doc-term-fail-20"]["error_message"] == "Provider conversion failed (job abc-job-term-fail)"
    assert files["file-term-fail-35"]["error_message"] == files["file-term-fail-20"]["error_message"] == "Provider conversion failed (job abc-job-term-fail)"

    pub_nosrc_20 = _to_public_job(jobs["job-term-nosrc-20"])
    pub_nosrc_35 = _to_public_job(jobs["job-term-nosrc-35"])
    expected_nosrc = "Provider conversion found no convertible source files"
    assert pub_nosrc_20.progress_percentage == 20
    assert pub_nosrc_35.progress_percentage == pub_nosrc_20.progress_percentage == 20
    assert pub_nosrc_35.message == pub_nosrc_20.message == expected_nosrc
    assert pub_nosrc_35.error_message == pub_nosrc_20.error_message == expected_nosrc
    assert pub_nosrc_35.metadata == pub_nosrc_20.metadata
    assert documents._status_snapshot_from_job(pub_nosrc_35) == documents._status_snapshot_from_job(pub_nosrc_20)
    nosrc_35_pipe = documents._pipeline_payload_from_job(pub_nosrc_35)
    nosrc_20_pipe = documents._pipeline_payload_from_job(pub_nosrc_20)
    assert nosrc_35_pipe is not None and nosrc_20_pipe is not None
    assert {k: v for k, v in nosrc_35_pipe.items() if k != "document_id"} == {
        k: v for k, v in nosrc_20_pipe.items() if k != "document_id"
    }
    assert docs["doc-term-nosrc-35"]["error_message"] == expected_nosrc
    assert files["file-term-nosrc-35"]["error_message"] == expected_nosrc

    # 12. Clean-metadata failed job that still carried 35% is normalized to 20%.
    pub_clean_35 = _to_public_job(jobs["job-clean-meta-35"])
    assert pub_clean_35.progress_percentage == 20
    assert pub_clean_35.message == "Provider conversion failed"
    assert pub_clean_35.error_message == "Provider conversion failed"

    # 13 & 14. Unrelated jobs untouched.
    assert jobs["job-local-fail"]["error_message"] == "Provider conversion requires a request curator token"
    assert docs["doc-local-fail"]["error_message"] == "Provider conversion requires a request curator token"
    assert jobs["job-plain"]["error_message"] == "PDFX timeout"
    assert docs["doc-plain"]["error_message"] == "PDFX timeout"


def test_upgrade_converges_clean_and_detail_bearing_rows_for_every_aggregate_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Paired clean vs detail-bearing rows must produce identical public state for every status."""
    module = _load_migration(monkeypatch)
    listing_err = "ABC Literature artifact listing failed"
    stale_msg = (
        "Job marked failed automatically after stale inactivity; "
        "likely interrupted before terminal state update"
    )

    # Each pair is (pair_name, expected_pct, expected_msg, clean_row, detail_row)
    pairs = (
        (
            "running",
            20,
            "Provider conversion running",
            {
                "status": "running",
                "stage": "provider_conversion",
                "pct": 20,
                "msg": "ABC Literature conversion running",
                "err": None,
                "doc_status": "processing",
                "meta": {
                    "document_source": {
                        "conversion_status": "running",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature main text is ready; importing converted Markdown",
                "err": None,
                "doc_status": "processing",
                "meta": {
                    "document_source": {
                        "conversion_status": "running",
                        "conversion_job_id": "same",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
        ),
        (
            "failed",
            20,
            "Provider conversion failed (job same)",
            {
                "status": "failed",
                "stage": "failed",
                "pct": 20,
                "msg": "ABC Literature conversion failed",
                "err": "ABC Literature conversion failed",
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "failed",
                "stage": "failed",
                "pct": 35,
                "msg": "GB_secret.pdf: parse error",
                "err": "GB_secret.pdf: parse error",
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [
                            {
                                "source": {"display_name": "GB_secret.pdf"},
                                "status": "failed",
                                "error": "parse error",
                            }
                        ],
                    }
                },
            },
        ),
        (
            "no_sources",
            20,
            "Provider conversion found no convertible source files",
            {
                "status": "failed",
                "stage": "failed",
                "pct": 20,
                "msg": "ABC Literature found no convertible source files",
                "err": "ABC Literature found no convertible source files",
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "no_sources",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "failed",
                "stage": "failed",
                "pct": 35,
                "msg": "Provider conversion found no convertible source files",
                "err": "Provider conversion found no convertible source files",
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "no_sources",
                        "conversion_job_id": "same",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
        ),
        (
            "converted_listing_failed",
            35,
            listing_err,
            {
                "status": "failed",
                "stage": "failed",
                "pct": 20,
                "msg": listing_err,
                "err": listing_err,
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "converted",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "failed",
                "stage": "failed",
                "pct": 35,
                "msg": listing_err,
                "err": listing_err,
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "converted",
                        "conversion_job_id": "same",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
        ),
        (
            "converted_running",
            35,
            "Provider conversion completed; locating converted Markdown",
            {
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature conversion completed; locating converted Markdown",
                "err": None,
                "doc_status": "processing",
                "meta": {
                    "document_source": {
                        "conversion_status": "converted",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature main text is ready; importing converted Markdown",
                "err": None,
                "doc_status": "processing",
                "meta": {
                    "document_source": {
                        "conversion_status": "converted",
                        "conversion_job_id": "same",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
        ),
        (
            "unknown_listing_failed",
            20,
            listing_err,
            {
                "status": "failed",
                "stage": "failed",
                "pct": 20,
                "msg": listing_err,
                "err": listing_err,
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "unknown",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "failed",
                "stage": "failed",
                "pct": 35,
                "msg": listing_err,
                "err": listing_err,
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "unknown",
                        "conversion_job_id": "same",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
        ),
        (
            "failed_truncated_6chars",
            20,
            "Provider conversion failed (job same)",
            {
                "status": "failed",
                "stage": "failed",
                "pct": 20,
                "msg": "ABC Literature conversion failed",
                "err": "ABC Literature conversion failed",
                "doc_err": "ABC Li",
                "file_err": "ABC Li",
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "failed",
                "stage": "failed",
                "pct": 35,
                "msg": "GB_secret.pdf: parse error",
                "err": "GB_secret.pdf: parse error",
                "doc_err": "GB_sec",
                "file_err": "GB_sec",
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [
                            {
                                "source": {"display_name": "GB_secret.pdf"},
                                "status": "failed",
                                "error": "parse error",
                            }
                        ],
                    }
                },
            },
        ),
        (
            "failed_truncated_job_and_paper_6chars",
            20,
            "Provider conversion failed (job same)",
            {
                "status": "failed",
                "stage": "failed",
                "pct": 20,
                "msg": "ABC Li",
                "err": "ABC Li",
                "doc_err": "ABC Li",
                "file_err": "ABC Li",
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "failed",
                "stage": "failed",
                "pct": 35,
                "msg": "GB_sec",
                "err": "GB_sec",
                "doc_err": "GB_sec",
                "file_err": "GB_sec",
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [
                            {
                                "source": {"display_name": "GB_secret.pdf"},
                                "status": "failed",
                                "error": "parse error",
                            }
                        ],
                    }
                },
            },
        ),
        (
            "failed_stale_job_truncated_paper_6chars",
            20,
            stale_msg,
            {
                "status": "failed",
                "stage": "provider_conversion",
                "pct": 20,
                "msg": stale_msg,
                "err": stale_msg,
                "doc_err": "ABC Li",
                "file_err": "ABC Li",
                "expected_doc_err": "Provider conversion failed (job same)",
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "failed",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": stale_msg,
                "err": stale_msg,
                "doc_err": "GB_sec",
                "file_err": "GB_sec",
                "expected_doc_err": "Provider conversion failed (job same)",
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [
                            {
                                "source": {"display_name": "GB_secret.pdf"},
                                "status": "failed",
                                "error": "parse error",
                            }
                        ],
                    }
                },
            },
        ),
        (
            "failed_stale_job_filename_prefix_collision_with_stale",
            20,
            stale_msg,
            {
                "status": "failed",
                "stage": "provider_conversion",
                "pct": 20,
                "msg": stale_msg,
                "err": stale_msg,
                "doc_err": "ABC Li",
                "file_err": "ABC Li",
                "expected_doc_err": "Provider conversion failed (job 7)",
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "7",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "failed",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": stale_msg,
                "err": stale_msg,
                "doc_err": "Job ma",
                "file_err": "Job ma",
                "expected_doc_err": "Provider conversion failed (job 7)",
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "7",
                        "converted_classes": [],
                        "per_file_progress": [
                            {
                                "source": {"display_name": "Job manifest.pdf"},
                                "status": "failed",
                                "error": "parse error",
                            }
                        ],
                    }
                },
            },
        ),
        (
            "failed_already_canonical_job_expands_truncated_paper_and_file",
            20,
            "Provider conversion failed",
            {
                "status": "failed",
                "stage": "failed",
                "pct": 20,
                "msg": "Provider conversion failed",
                "err": "Provider conversion failed",
                "doc_err": "Provid",
                "file_err": "Provid",
                "expected_doc_err": "Provider conversion failed",
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "failed",
                "stage": "failed",
                "pct": 20,
                "msg": "ABC Literature conversion failed",
                "err": "ABC Literature conversion failed",
                "doc_err": "ABC Li",
                "file_err": "ABC Li",
                "expected_doc_err": "Provider conversion failed",
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
        ),
        (
            "no_sources_truncated_with_conversion_error_message",
            20,
            "Provider conversion found no convertible source files",
            {
                "status": "failed",
                "stage": "failed",
                "pct": 20,
                "msg": "Provider conversion found no convertible source files",
                "err": "Provider conversion found no convertible source files",
                "doc_err": "Provid",
                "file_err": "Provid",
                "expected_doc_err": "Provider conversion found no convertible source files",
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "no_sources",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "failed",
                "stage": "failed",
                "pct": 35,
                "msg": "Provider found no source files",
                "err": "Provider found no source files",
                "doc_err": "Provid",
                "file_err": "Provid",
                "expected_doc_err": "Provider conversion found no convertible source files",
                "doc_status": "failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "no_sources",
                        "conversion_job_id": "same",
                        "conversion_error_message": "Provider found no source files",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
        ),
        (
            "selected_main_running_progress_convergence",
            35,
            "Provider main text is ready; importing converted Markdown",
            {
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature conversion running",
                "err": None,
                "converted_id": "md-88",
                "doc_status": "processing",
                "meta": {
                    "document_source": {
                        "conversion_status": "running",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature main text is ready; importing converted Markdown",
                "err": None,
                "converted_id": "md-88",
                "doc_status": "processing",
                "meta": {
                    "document_source": {
                        "conversion_status": "running",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
        ),
        (
            "selected_main_failed_status_progress_convergence",
            35,
            "Provider main text is ready; importing converted Markdown",
            {
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature conversion failed",
                "err": None,
                "converted_id": "md-88",
                "doc_status": "processing",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature main text is ready; importing converted Markdown",
                "err": None,
                "converted_id": "md-88",
                "doc_status": "processing",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
        ),
        (
            "selected_main_no_sources_status_progress_convergence",
            35,
            "Provider main text is ready; importing converted Markdown",
            {
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature found no convertible source files",
                "err": None,
                "converted_id": "md-88",
                "doc_status": "processing",
                "meta": {
                    "document_source": {
                        "conversion_status": "no_sources",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature main text is ready; importing converted Markdown",
                "err": None,
                "converted_id": "md-88",
                "doc_status": "processing",
                "meta": {
                    "document_source": {
                        "conversion_status": "no_sources",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
        ),
        (
            "converted_interrupted_before_terminal_msg",
            35,
            "Provider conversion completed; locating converted Markdown",
            {
                "status": "running",
                "stage": "provider_conversion",
                "pct": 20,
                "msg": "ABC Literature conversion running",
                "err": None,
                "doc_status": "processing",
                "meta": {
                    "document_source": {
                        "conversion_status": "converted",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature main text is ready; importing converted Markdown",
                "err": None,
                "doc_status": "processing",
                "meta": {
                    "document_source": {
                        "conversion_status": "converted",
                        "conversion_job_id": "same",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
        ),
        (
            "failed_interrupted_before_terminal_msg",
            20,
            "Provider conversion failed (job same)",
            {
                "status": "running",
                "stage": "provider_conversion",
                "pct": 20,
                "msg": "ABC Literature conversion running",
                "err": None,
                "doc_status": "processing",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature main text is ready; importing converted Markdown",
                "err": None,
                "doc_status": "processing",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "same",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
        ),
        (
            "unknown_running",
            15,
            "Waiting for provider conversion status",
            {
                "status": "running",
                "stage": "provider_conversion",
                "pct": 15,
                "msg": "Waiting for ABC Literature conversion status",
                "err": None,
                "doc_status": "processing",
                "meta": {
                    "document_source": {
                        "conversion_status": "unknown",
                        "conversion_job_id": "same",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "status": "running",
                "stage": "provider_conversion",
                "pct": 15,
                "msg": "ABC Literature main text is ready; importing converted Markdown",
                "err": None,
                "doc_status": "processing",
                "meta": {
                    "document_source": {
                        "conversion_status": "unknown",
                        "conversion_job_id": "same",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
        ),
    )

    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        _create_tables(connection)
        for pair_name, _exp_pct, _exp_msg, clean, detail in pairs:
            for variant, spec in (("clean", clean), ("detail", detail)):
                key = f"{pair_name}-{variant}"
                connection.execute(
                    sa.text("INSERT INTO pdf_documents VALUES (:id, :status, :err)"),
                    {
                        "id": f"doc-{key}",
                        "status": spec["doc_status"],
                        "err": spec.get("doc_err", spec["err"]),
                    },
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO pdf_document_files VALUES "
                        "(:fid, :doc_id, 'main', :status, :converted_id, :err)"
                    ),
                    {
                        "fid": f"file-{key}",
                        "doc_id": f"doc-{key}",
                        "status": spec["doc_status"],
                        "converted_id": spec.get("converted_id"),
                        "err": spec.get("file_err", spec["err"]),
                    },
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO pdf_processing_jobs VALUES "
                        "(:jid, :doc_id, 42, 'paper.pdf', :status, :stage, :pct, "
                        ":msg, 0, :err, :meta)"
                    ),
                    {
                        "jid": f"job-{key}",
                        "doc_id": f"doc-{key}",
                        "status": spec["status"],
                        "stage": spec["stage"],
                        "pct": spec["pct"],
                        "msg": spec["msg"],
                        "err": spec["err"],
                        "meta": json.dumps(spec["meta"]),
                    },
                )

        module.scrub_provider_conversion_job_details(connection)
        rerun_counts = module.scrub_provider_conversion_job_details(connection)

        jobs = {
            row["id"]: dict(row)
            for row in connection.execute(sa.text("SELECT * FROM pdf_processing_jobs")).mappings()
        }
        docs = {
            row["id"]: dict(row)
            for row in connection.execute(sa.text("SELECT * FROM pdf_documents")).mappings()
        }
        files = {
            row["id"]: dict(row)
            for row in connection.execute(sa.text("SELECT * FROM pdf_document_files")).mappings()
        }

    assert rerun_counts == {"jobs_updated": 0, "documents_updated": 0, "files_updated": 0}

    for pair_name, expected_pct, expected_msg, _clean, _detail in pairs:
        clean_job = _to_public_job(jobs[f"job-{pair_name}-clean"])
        detail_job = _to_public_job(jobs[f"job-{pair_name}-detail"])
        assert clean_job.progress_percentage == detail_job.progress_percentage == expected_pct, pair_name
        assert clean_job.message == detail_job.message == expected_msg, pair_name
        assert clean_job.error_message == detail_job.error_message, pair_name
        assert clean_job.metadata == detail_job.metadata, pair_name
        assert documents._status_snapshot_from_job(clean_job) == documents._status_snapshot_from_job(detail_job), pair_name
        clean_pipe = documents._pipeline_payload_from_job(clean_job)
        detail_pipe = documents._pipeline_payload_from_job(detail_job)
        assert clean_pipe is not None and detail_pipe is not None
        assert {k: v for k, v in clean_pipe.items() if k != "document_id"} == {
            k: v for k, v in detail_pipe.items() if k != "document_id"
        }, pair_name
        assert docs[f"doc-{pair_name}-clean"]["error_message"] == docs[f"doc-{pair_name}-detail"]["error_message"], pair_name
        assert files[f"file-{pair_name}-clean"]["error_message"] == files[f"file-{pair_name}-detail"]["error_message"], pair_name
        if "expected_doc_err" in _clean:
            assert docs[f"doc-{pair_name}-clean"]["error_message"] == _clean["expected_doc_err"], pair_name
            assert files[f"file-{pair_name}-clean"]["error_message"] == _clean["expected_doc_err"], pair_name


def test_upgrade_preserves_truncated_independent_job_error_disambiguated_by_paper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Truncated independent job error ('Provid') stays intact when paper/file holds full token error."""
    module = _load_migration(monkeypatch)
    token_err = "Provider conversion requires a request curator token"

    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        _create_tables(connection)
        connection.execute(
            sa.text("INSERT INTO pdf_documents VALUES ('doc-tok', 'failed', :err)"),
            {"err": token_err},
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_document_files VALUES "
                "('file-tok', 'doc-tok', 'main', 'failed', NULL, :err)"
            ),
            {"err": token_err},
        )
        connection.execute(
            sa.text(
                "INSERT INTO pdf_processing_jobs VALUES "
                "('job-tok', 'doc-tok', 42, 'tok.pdf', 'failed', 'failed', 100, "
                "'Provid', 0, 'Provid', :meta)"
            ),
            {"meta": json.dumps({"document_source": {"conversion_status": "failed"}})},
        )

        counts = module.scrub_provider_conversion_job_details(connection)
        job = dict(
            connection.execute(
                sa.text("SELECT * FROM pdf_processing_jobs WHERE id = 'job-tok'")
            ).mappings().one()
        )
        doc = dict(
            connection.execute(
                sa.text("SELECT * FROM pdf_documents WHERE id = 'doc-tok'")
            ).mappings().one()
        )
        file_row = dict(
            connection.execute(
                sa.text("SELECT * FROM pdf_document_files WHERE id = 'file-tok'")
            ).mappings().one()
        )

    assert counts == {"jobs_updated": 0, "documents_updated": 0, "files_updated": 0}
    assert job["message"] == "Provid"
    assert job["error_message"] == "Provid"
    assert doc["error_message"] == token_err
    assert file_row["error_message"] == token_err


def test_downgrade_is_forward_only(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration(monkeypatch)
    with pytest.raises(RuntimeError, match="forward-only"):
        module.downgrade()
