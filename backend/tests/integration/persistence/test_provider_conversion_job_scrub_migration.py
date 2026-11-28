"""PostgreSQL persistence test for Alembic revision e1343a1b2c3d (ALL-1343).

Exercises the real JSONB migration path on PostgreSQL:
- upgrades to ``c1460f9a0b1d`` and seeds legacy conversion rows across
  ``pdf_processing_jobs``, ``pdf_documents``, and ``pdf_document_files``
  (failed job with restricted filename, interrupted stale-reconciled failure,
  completed job after failed conversion, short-truncated filename copy,
  whitespace-only per-file error, running readiness leak, timed-out 35% wait,
  prior-20% vs prior-35% waits receiving final ``failed``, ``no_sources``,
  ``converted``, or ``unknown`` answers, paired clean vs detail-bearing
  ``running`` / ``failed`` messages, interrupted converted poll, and legacy
  pending file-count message),
- upgrades to ``e1343a1b2c3d`` and asserts directly against persisted
  PostgreSQL JSONB (``pdf_processing_jobs.metadata_json``) as well as every
  public serialization surface (``pdf_job_service.get_job``,
  ``documents._status_snapshot_from_job``, ``documents._pipeline_payload_from_job``,
  and paper/file rows),
- verifies idempotent re-execution and forward-only downgrade refusal.
"""

from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from src.api import documents
from src.lib.pdf_jobs import service as pdf_job_service
from src.models.sql.database import SessionLocal
from tests.pdf_document_test_support import ensure_test_pdf_owner


BACKEND_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = (
    BACKEND_ROOT
    / "alembic"
    / "versions"
    / "e1343a1b2c3d_scrub_provider_conversion_job_details.py"
)
PREVIOUS_HEAD = "c1460f9a0b1d"
REVISION = "e1343a1b2c3d"


def _config() -> Config:
    return Config(str(BACKEND_ROOT / "alembic.ini"))


def _load_migration_module():
    spec = spec_from_file_location("pg_scrub_provider_conversion_job_details", MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_scrubs_postgresql_jsonb_jobs_documents_and_files(
    historical_migration_database,
) -> None:
    command.upgrade(_config(), PREVIOUS_HEAD)

    restricted = "GB_pg_restricted_secret.pdf"
    raw_err = f"{restricted}: pg parser trace"
    interrupted_err = "GB_pg_interrupted.pdf: conversion failed"
    whitespace_name = "GB_pg_ws_secret.pdf"
    whitespace_err = f"{whitespace_name}:  "
    stale_msg = "Job marked failed automatically after stale inactivity"
    timeout_msg = "ABC had not converted this paper 60 minutes after the import started, so the import stopped."
    listing_err = "ABC Literature artifact listing failed"
    term_fail_raw = "GB_pg_term_secret.pdf: final parser crash"
    term_nosrc_abc_msg = "ABC Literature found no convertible source files"
    term_nosrc_expected = "Provider conversion found no convertible source files"

    doc_failed, job_failed = uuid4(), uuid4()
    doc_interrupted, job_interrupted = uuid4(), uuid4()
    doc_completed, job_completed = uuid4(), uuid4()
    doc_short, job_short = uuid4(), uuid4()
    doc_ws, job_ws = uuid4(), uuid4()
    doc_running_clean, job_running_clean = uuid4(), uuid4()
    doc_running, job_running = uuid4(), uuid4()
    doc_timeout, job_timeout = uuid4(), uuid4()
    doc_term_fail_20, job_term_fail_20 = uuid4(), uuid4()
    doc_term_fail_35, job_term_fail_35 = uuid4(), uuid4()
    doc_term_fail_trunc_20, job_term_fail_trunc_20 = uuid4(), uuid4()
    doc_term_fail_trunc_35, job_term_fail_trunc_35 = uuid4(), uuid4()
    doc_trunc_job_20, job_trunc_job_20 = uuid4(), uuid4()
    doc_trunc_job_35, job_trunc_job_35 = uuid4(), uuid4()
    doc_stale_trunc_20, job_stale_trunc_20 = uuid4(), uuid4()
    doc_stale_trunc_35, job_stale_trunc_35 = uuid4(), uuid4()
    doc_stale_collide, job_stale_collide = uuid4(), uuid4()
    doc_canon_trunc, job_canon_trunc = uuid4(), uuid4()
    doc_indep_trunc, job_indep_trunc = uuid4(), uuid4()
    doc_term_nosrc_20, job_term_nosrc_20 = uuid4(), uuid4()
    doc_term_nosrc_35, job_term_nosrc_35 = uuid4(), uuid4()
    doc_nosrc_err, job_nosrc_err = uuid4(), uuid4()
    doc_sel_clean, job_sel_clean = uuid4(), uuid4()
    doc_sel_detail, job_sel_detail = uuid4(), uuid4()
    doc_sel_fail_clean, job_sel_fail_clean = uuid4(), uuid4()
    doc_sel_fail_detail, job_sel_fail_detail = uuid4(), uuid4()
    doc_sel_nosrc_clean, job_sel_nosrc_clean = uuid4(), uuid4()
    doc_sel_nosrc_detail, job_sel_nosrc_detail = uuid4(), uuid4()
    doc_conv_list_20, job_conv_list_20 = uuid4(), uuid4()
    doc_conv_list_35, job_conv_list_35 = uuid4(), uuid4()
    doc_conv_split_20, job_conv_split_20 = uuid4(), uuid4()
    doc_conv_split_35, job_conv_split_35 = uuid4(), uuid4()
    doc_fail_split_20, job_fail_split_20 = uuid4(), uuid4()
    doc_fail_split_35, job_fail_split_35 = uuid4(), uuid4()
    doc_unk_list_20, job_unk_list_20 = uuid4(), uuid4()
    doc_unk_list_35, job_unk_list_35 = uuid4(), uuid4()
    doc_conv_int, job_conv_int = uuid4(), uuid4()
    doc_count, job_count = uuid4(), uuid4()

    insert_job = sa.text(
        "INSERT INTO pdf_processing_jobs "
        "(id, document_id, user_id, filename, status, current_stage, progress_percentage, "
        "message, cancel_requested, error_message, metadata_json) "
        "VALUES (:id, :doc_id, :uid, :filename, :status, :stage, :pct, :msg, false, :err, :meta)"
    ).bindparams(sa.bindparam("meta", type_=postgresql.JSONB()))

    with SessionLocal.begin() as db:
        uid = ensure_test_pdf_owner(db, auth_sub=f"all1343-pg-{uuid4()}")

        for doc_id, status, fstatus, converted_id, err in (
            (doc_failed, "failed", "failed", None, raw_err),
            (doc_interrupted, "failed", "failed", None, interrupted_err),
            (doc_completed, "completed", "ready", "md-1", None),
            (doc_short, "failed", "failed", None, "GB.pdf"),
            (doc_ws, "failed", "failed", None, whitespace_err),
            (doc_running_clean, "processing", "pending", None, None),
            (doc_running, "processing", "pending", None, None),
            (doc_timeout, "failed", "failed", None, timeout_msg),
            (doc_term_fail_20, "failed", "failed", None, "ABC Literature conversion failed"),
            (doc_term_fail_35, "failed", "failed", None, term_fail_raw),
            (doc_term_fail_trunc_20, "failed", "failed", None, "ABC Li"),
            (doc_term_fail_trunc_35, "failed", "failed", None, "GB_pg_"),
            (doc_trunc_job_20, "failed", "failed", None, "ABC Li"),
            (doc_trunc_job_35, "failed", "failed", None, "GB_pg_"),
            (doc_stale_trunc_20, "failed", "failed", None, "ABC Li"),
            (doc_stale_trunc_35, "failed", "failed", None, "GB_pg_"),
            (doc_stale_collide, "failed", "failed", None, "Job ma"),
            (doc_canon_trunc, "failed", "failed", None, "Provid"),
            (doc_indep_trunc, "failed", "failed", None, "Provider conversion requires a request curator token"),
            (doc_term_nosrc_20, "failed", "failed", None, term_nosrc_abc_msg),
            (doc_term_nosrc_35, "failed", "failed", None, term_nosrc_expected),
            (doc_nosrc_err, "failed", "failed", None, "Provid"),
            (doc_sel_clean, "processing", "pending", "md-88", None),
            (doc_sel_detail, "processing", "pending", "md-88", None),
            (doc_sel_fail_clean, "processing", "pending", "md-88", None),
            (doc_sel_fail_detail, "processing", "pending", "md-88", None),
            (doc_sel_nosrc_clean, "processing", "pending", "md-88", None),
            (doc_sel_nosrc_detail, "processing", "pending", "md-88", None),
            (doc_conv_list_20, "failed", "failed", None, listing_err),
            (doc_conv_list_35, "failed", "failed", None, listing_err),
            (doc_conv_split_20, "processing", "pending", None, None),
            (doc_conv_split_35, "processing", "pending", None, None),
            (doc_fail_split_20, "processing", "pending", None, None),
            (doc_fail_split_35, "processing", "pending", None, None),
            (doc_unk_list_20, "failed", "failed", None, listing_err),
            (doc_unk_list_35, "failed", "failed", None, listing_err),
            (doc_conv_int, "processing", "pending", None, None),
            (doc_count, "processing", "pending", None, None),
        ):
            db.execute(
                sa.text(
                    "INSERT INTO pdf_documents "
                    "(id, filename, user_id, status, error_message, document_kind, next_chunk_index) "
                    "VALUES (:id, 'paper.pdf', :uid, :status, :err, 'library', 0)"
                ),
                {"id": doc_id, "uid": uid, "status": status, "err": err},
            )
            db.execute(
                sa.text(
                    "INSERT INTO pdf_document_files "
                    "(id, document_id, role, display_name, status, tab_order, display_mode, "
                    "file_path, file_hash, file_size, page_count, "
                    "source_provider_converted_artifact_id, error_message) "
                    "VALUES (:fid, :doc_id, 'main', 'paper.pdf', :fstatus, 0, 'local_pdf', "
                    ":fpath, :fhash, 100, 1, :converted_id, :err)"
                ),
                {
                    "fid": uuid4(),
                    "doc_id": doc_id,
                    "fstatus": fstatus,
                    "fpath": f"u/{doc_id}/paper.pdf",
                    "fhash": doc_id.hex * 2,
                    "converted_id": converted_id,
                    "err": err,
                },
            )

        seeded_jobs = (
            {
                "id": job_failed,
                "doc_id": doc_failed,
                "status": "failed",
                "stage": "failed",
                "pct": 100,
                "msg": raw_err,
                "err": raw_err,
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "pg-job-1",
                        "converted_classes": ["converted_merged_main"],
                        "conversion_error_message": raw_err,
                        "per_mod_status": [{"mod": "GROUP_B", "main_converted": False}],
                        "per_file_progress": [
                            {
                                "source": {"display_name": restricted},
                                "status": "failed",
                                "error": "pg parser trace",
                            }
                        ],
                    }
                },
            },
            {
                "id": job_interrupted,
                "doc_id": doc_interrupted,
                "status": "failed",
                "stage": "provider_conversion",
                "pct": 20,
                "msg": stale_msg,
                "err": stale_msg,
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "pg-job-2",
                        "conversion_error_message": interrupted_err,
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_completed,
                "doc_id": doc_completed,
                "status": "completed",
                "stage": "completed",
                "pct": 100,
                "msg": "Processing completed",
                "err": None,
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "pg-job-comp",
                        "conversion_error_message": interrupted_err,
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_short,
                "doc_id": doc_short,
                "status": "failed",
                "stage": "failed",
                "pct": 100,
                "msg": "GB.pdf: parser error",
                "err": "GB.pdf",
                "meta": {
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
                },
            },
            {
                "id": job_ws,
                "doc_id": doc_ws,
                "status": "failed",
                "stage": "failed",
                "pct": 100,
                "msg": whitespace_err,
                "err": whitespace_err,
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "pg-job-ws",
                        "per_file_progress": [
                            {
                                "source": {"display_name": whitespace_name},
                                "status": "failed",
                                "error": " ",
                            }
                        ],
                    }
                },
            },
            {
                "id": job_running_clean,
                "doc_id": doc_running_clean,
                "status": "running",
                "stage": "provider_conversion",
                "pct": 20,
                "msg": "ABC Literature conversion running",
                "err": None,
                "meta": {
                    "document_source": {
                        "conversion_status": "running",
                        "conversion_job_id": "pg-job-run",
                        "converted_classes": [],
                    }
                },
            },
            {
                "id": job_running,
                "doc_id": doc_running,
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature main text is ready; importing converted Markdown",
                "err": None,
                "meta": {
                    "document_source": {
                        "conversion_status": "running",
                        "conversion_job_id": "pg-job-run",
                        "converted_classes": ["converted_merged_main"],
                    }
                },
            },
            {
                "id": job_timeout,
                "doc_id": doc_timeout,
                "status": "failed",
                "stage": "failed",
                "pct": 35,
                "msg": timeout_msg,
                "err": timeout_msg,
                "meta": {
                    "document_source": {
                        "conversion_status": "running",
                        "conversion_job_id": "pg-job-t35",
                        "converted_classes": ["converted_merged_main"],
                    }
                },
            },
            {
                "id": job_term_fail_20,
                "doc_id": doc_term_fail_20,
                "status": "failed",
                "stage": "failed",
                "pct": 20,
                "msg": "ABC Literature conversion failed",
                "err": "ABC Literature conversion failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "pg-job-tf",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_term_fail_35,
                "doc_id": doc_term_fail_35,
                "status": "failed",
                "stage": "failed",
                "pct": 35,
                "msg": term_fail_raw,
                "err": term_fail_raw,
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "pg-job-tf",
                        "converted_classes": [],
                        "per_file_progress": [
                            {
                                "source": {"display_name": "GB_pg_term_secret.pdf"},
                                "status": "failed",
                                "error": "final parser crash",
                            }
                        ],
                    }
                },
            },
            {
                "id": job_term_nosrc_20,
                "doc_id": doc_term_nosrc_20,
                "status": "failed",
                "stage": "failed",
                "pct": 20,
                "msg": term_nosrc_abc_msg,
                "err": term_nosrc_abc_msg,
                "meta": {
                    "document_source": {
                        "conversion_status": "no_sources",
                        "conversion_job_id": "pg-job-tn",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_term_nosrc_35,
                "doc_id": doc_term_nosrc_35,
                "status": "failed",
                "stage": "failed",
                "pct": 35,
                "msg": term_nosrc_expected,
                "err": term_nosrc_expected,
                "meta": {
                    "document_source": {
                        "conversion_status": "no_sources",
                        "conversion_job_id": "pg-job-tn",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_nosrc_err,
                "doc_id": doc_nosrc_err,
                "status": "failed",
                "stage": "failed",
                "pct": 35,
                "msg": "Provider found no source files",
                "err": "Provider found no source files",
                "meta": {
                    "document_source": {
                        "conversion_status": "no_sources",
                        "conversion_job_id": "pg-job-tn",
                        "conversion_error_message": "Provider found no source files",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_sel_clean,
                "doc_id": doc_sel_clean,
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature conversion running",
                "err": None,
                "meta": {
                    "document_source": {
                        "conversion_status": "running",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_sel_detail,
                "doc_id": doc_sel_detail,
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature main text is ready; importing converted Markdown",
                "err": None,
                "meta": {
                    "document_source": {
                        "conversion_status": "running",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_sel_fail_clean,
                "doc_id": doc_sel_fail_clean,
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature conversion failed",
                "err": None,
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_sel_fail_detail,
                "doc_id": doc_sel_fail_detail,
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature main text is ready; importing converted Markdown",
                "err": None,
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_sel_nosrc_clean,
                "doc_id": doc_sel_nosrc_clean,
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature found no convertible source files",
                "err": None,
                "meta": {
                    "document_source": {
                        "conversion_status": "no_sources",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_sel_nosrc_detail,
                "doc_id": doc_sel_nosrc_detail,
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature main text is ready; importing converted Markdown",
                "err": None,
                "meta": {
                    "document_source": {
                        "conversion_status": "no_sources",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_conv_list_20,
                "doc_id": doc_conv_list_20,
                "status": "failed",
                "stage": "failed",
                "pct": 20,
                "msg": listing_err,
                "err": listing_err,
                "meta": {
                    "document_source": {
                        "conversion_status": "converted",
                        "conversion_job_id": "pg-job-cl",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_conv_list_35,
                "doc_id": doc_conv_list_35,
                "status": "failed",
                "stage": "failed",
                "pct": 35,
                "msg": listing_err,
                "err": listing_err,
                "meta": {
                    "document_source": {
                        "conversion_status": "converted",
                        "conversion_job_id": "pg-job-cl",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_term_fail_trunc_20,
                "doc_id": doc_term_fail_trunc_20,
                "status": "failed",
                "stage": "failed",
                "pct": 20,
                "msg": "ABC Literature conversion failed",
                "err": "ABC Literature conversion failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "pg-job-tft",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_term_fail_trunc_35,
                "doc_id": doc_term_fail_trunc_35,
                "status": "failed",
                "stage": "failed",
                "pct": 35,
                "msg": term_fail_raw,
                "err": term_fail_raw,
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "pg-job-tft",
                        "converted_classes": [],
                        "per_file_progress": [
                            {
                                "source": {"display_name": "GB_pg_term_secret.pdf"},
                                "status": "failed",
                                "error": "final parser crash",
                            }
                        ],
                    }
                },
            },
            {
                "id": job_conv_split_20,
                "doc_id": doc_conv_split_20,
                "status": "running",
                "stage": "provider_conversion",
                "pct": 20,
                "msg": "ABC Literature conversion running",
                "err": None,
                "meta": {
                    "document_source": {
                        "conversion_status": "converted",
                        "conversion_job_id": "pg-job-cs",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_conv_split_35,
                "doc_id": doc_conv_split_35,
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature main text is ready; importing converted Markdown",
                "err": None,
                "meta": {
                    "document_source": {
                        "conversion_status": "converted",
                        "conversion_job_id": "pg-job-cs",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_trunc_job_20,
                "doc_id": doc_trunc_job_20,
                "status": "failed",
                "stage": "failed",
                "pct": 20,
                "msg": "ABC Li",
                "err": "ABC Li",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "pg-job-tj",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_trunc_job_35,
                "doc_id": doc_trunc_job_35,
                "status": "failed",
                "stage": "failed",
                "pct": 35,
                "msg": "GB_pg_",
                "err": "GB_pg_",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "pg-job-tj",
                        "converted_classes": [],
                        "per_file_progress": [
                            {
                                "source": {"display_name": "GB_pg_term_secret.pdf"},
                                "status": "failed",
                                "error": "final parser crash",
                            }
                        ],
                    }
                },
            },
            {
                "id": job_stale_trunc_20,
                "doc_id": doc_stale_trunc_20,
                "status": "failed",
                "stage": "provider_conversion",
                "pct": 20,
                "msg": stale_msg,
                "err": stale_msg,
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "pg-job-st",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_stale_trunc_35,
                "doc_id": doc_stale_trunc_35,
                "status": "failed",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": stale_msg,
                "err": stale_msg,
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "pg-job-st",
                        "converted_classes": [],
                        "per_file_progress": [
                            {
                                "source": {"display_name": "GB_pg_term_secret.pdf"},
                                "status": "failed",
                                "error": "final parser crash",
                            }
                        ],
                    }
                },
            },
            {
                "id": job_stale_collide,
                "doc_id": doc_stale_collide,
                "status": "failed",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": stale_msg,
                "err": stale_msg,
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "pg-job-st",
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
            {
                "id": job_canon_trunc,
                "doc_id": doc_canon_trunc,
                "status": "failed",
                "stage": "failed",
                "pct": 20,
                "msg": "Provider conversion failed",
                "err": "Provider conversion failed",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_indep_trunc,
                "doc_id": doc_indep_trunc,
                "status": "failed",
                "stage": "failed",
                "pct": 100,
                "msg": "Provid",
                "err": "Provid",
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                    }
                },
            },
            {
                "id": job_fail_split_20,
                "doc_id": doc_fail_split_20,
                "status": "running",
                "stage": "provider_conversion",
                "pct": 20,
                "msg": "ABC Literature conversion running",
                "err": None,
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "pg-job-fs",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_fail_split_35,
                "doc_id": doc_fail_split_35,
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature main text is ready; importing converted Markdown",
                "err": None,
                "meta": {
                    "document_source": {
                        "conversion_status": "failed",
                        "conversion_job_id": "pg-job-fs",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_unk_list_20,
                "doc_id": doc_unk_list_20,
                "status": "failed",
                "stage": "failed",
                "pct": 20,
                "msg": listing_err,
                "err": listing_err,
                "meta": {
                    "document_source": {
                        "conversion_status": "unknown",
                        "conversion_job_id": "pg-job-ul",
                        "converted_classes": [],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_unk_list_35,
                "doc_id": doc_unk_list_35,
                "status": "failed",
                "stage": "failed",
                "pct": 35,
                "msg": listing_err,
                "err": listing_err,
                "meta": {
                    "document_source": {
                        "conversion_status": "unknown",
                        "conversion_job_id": "pg-job-ul",
                        "converted_classes": ["converted_merged_main"],
                        "per_file_progress": [],
                    }
                },
            },
            {
                "id": job_conv_int,
                "doc_id": doc_conv_int,
                "status": "running",
                "stage": "provider_conversion",
                "pct": 35,
                "msg": "ABC Literature main text is ready; importing converted Markdown",
                "err": None,
                "meta": {
                    "document_source": {
                        "conversion_status": "converted",
                        "conversion_job_id": "pg-job-ci",
                        "converted_classes": ["converted_merged_main"],
                    }
                },
            },
            {
                "id": job_count,
                "doc_id": doc_count,
                "status": "running",
                "stage": "provider_conversion",
                "pct": 20,
                "msg": "ABC Literature conversion running (2 files pending)",
                "err": None,
                "meta": {
                    "document_source": {
                        "conversion_status": "running",
                        "conversion_job_id": "pg-job-cnt",
                        "per_file_progress": [{"status": "pending"}],
                    }
                },
            },
        )
        for item in seeded_jobs:
            db.execute(insert_job, {**item, "uid": uid, "filename": "paper.pdf"})

    command.upgrade(_config(), REVISION)

    # Assert directly on persisted PostgreSQL JSONB (independent of PdfJobResponse filtering).
    with SessionLocal() as db:
        raw_jobs = {
            row["id"]: dict(row)
            for row in db.execute(
                sa.text(
                    "SELECT id, progress_percentage, message, error_message, metadata_json "
                    "FROM pdf_processing_jobs"
                )
            ).mappings()
        }
        doc_errors = dict(
            db.execute(sa.text("SELECT id, error_message FROM pdf_documents")).all()
        )
        file_errors = dict(
            db.execute(sa.text("SELECT document_id, error_message FROM pdf_document_files")).all()
        )

    assert raw_jobs[job_failed]["metadata_json"] == {
        "document_source": {"conversion_status": "failed", "conversion_job_id": "pg-job-1"}
    }
    assert raw_jobs[job_interrupted]["metadata_json"] == {
        "document_source": {"conversion_status": "failed", "conversion_job_id": "pg-job-2"}
    }
    assert raw_jobs[job_completed]["metadata_json"] == {
        "document_source": {"conversion_status": "failed", "conversion_job_id": "pg-job-comp"}
    }
    assert raw_jobs[job_short]["metadata_json"] == {
        "document_source": {"conversion_status": "failed"}
    }
    assert raw_jobs[job_ws]["metadata_json"] == {
        "document_source": {"conversion_status": "failed", "conversion_job_id": "pg-job-ws"}
    }
    assert raw_jobs[job_running_clean]["metadata_json"] == {
        "document_source": {"conversion_status": "running", "conversion_job_id": "pg-job-run"}
    }
    assert raw_jobs[job_running]["metadata_json"] == {
        "document_source": {"conversion_status": "running", "conversion_job_id": "pg-job-run"}
    }
    assert raw_jobs[job_timeout]["metadata_json"] == {
        "document_source": {"conversion_status": "running", "conversion_job_id": "pg-job-t35"}
    }
    assert raw_jobs[job_term_fail_20]["metadata_json"] == {
        "document_source": {"conversion_status": "failed", "conversion_job_id": "pg-job-tf"}
    }
    assert raw_jobs[job_term_fail_35]["metadata_json"] == {
        "document_source": {"conversion_status": "failed", "conversion_job_id": "pg-job-tf"}
    }
    assert raw_jobs[job_term_nosrc_20]["metadata_json"] == {
        "document_source": {"conversion_status": "no_sources", "conversion_job_id": "pg-job-tn"}
    }
    assert raw_jobs[job_term_nosrc_35]["metadata_json"] == {
        "document_source": {"conversion_status": "no_sources", "conversion_job_id": "pg-job-tn"}
    }
    assert raw_jobs[job_conv_list_20]["metadata_json"] == {
        "document_source": {"conversion_status": "converted", "conversion_job_id": "pg-job-cl"}
    }
    assert raw_jobs[job_conv_list_35]["metadata_json"] == {
        "document_source": {"conversion_status": "converted", "conversion_job_id": "pg-job-cl"}
    }
    assert raw_jobs[job_unk_list_20]["metadata_json"] == {
        "document_source": {"conversion_status": "unknown", "conversion_job_id": "pg-job-ul"}
    }
    assert raw_jobs[job_unk_list_35]["metadata_json"] == {
        "document_source": {"conversion_status": "unknown", "conversion_job_id": "pg-job-ul"}
    }
    assert raw_jobs[job_conv_int]["metadata_json"] == {
        "document_source": {"conversion_status": "converted", "conversion_job_id": "pg-job-ci"}
    }
    assert raw_jobs[job_count]["metadata_json"] == {
        "document_source": {"conversion_status": "running", "conversion_job_id": "pg-job-cnt"}
    }

    # Verify idempotent re-execution directly against PostgreSQL.
    migration_module = _load_migration_module()
    with SessionLocal.begin() as db:
        rerun_counts = migration_module.scrub_provider_conversion_job_details(db.connection())
    assert rerun_counts == {"jobs_updated": 0, "documents_updated": 0, "files_updated": 0}

    # Verify public serialization surfaces.
    public_by_id = {
        jid: pdf_job_service.get_job(job_id=jid, user_id=uid, reconcile_stale=False)
        for jid in (
            job_failed,
            job_interrupted,
            job_completed,
            job_short,
            job_ws,
            job_running_clean,
            job_running,
            job_timeout,
            job_term_fail_20,
            job_term_fail_35,
            job_term_fail_trunc_20,
            job_term_fail_trunc_35,
            job_trunc_job_20,
            job_trunc_job_35,
            job_stale_trunc_20,
            job_stale_trunc_35,
            job_stale_collide,
            job_canon_trunc,
            job_indep_trunc,
            job_term_nosrc_20,
            job_term_nosrc_35,
            job_nosrc_err,
            job_sel_clean,
            job_sel_detail,
            job_sel_fail_clean,
            job_sel_fail_detail,
            job_sel_nosrc_clean,
            job_sel_nosrc_detail,
            job_conv_list_20,
            job_conv_list_35,
            job_conv_split_20,
            job_conv_split_35,
            job_fail_split_20,
            job_fail_split_35,
            job_unk_list_20,
            job_unk_list_35,
            job_conv_int,
            job_count,
        )
    }
    assert all(job is not None for job in public_by_id.values())

    assert public_by_id[job_failed].message == "Provider conversion failed (job pg-job-1)"
    assert public_by_id[job_failed].error_message == "Provider conversion failed (job pg-job-1)"
    assert public_by_id[job_interrupted].message == stale_msg
    assert public_by_id[job_interrupted].error_message == stale_msg
    assert public_by_id[job_completed].message == "Processing completed"
    assert public_by_id[job_short].message == "Provider conversion failed"
    assert public_by_id[job_short].error_message == "Provider conversion failed"
    assert public_by_id[job_ws].message == "Provider conversion failed (job pg-job-ws)"
    assert public_by_id[job_ws].error_message == "Provider conversion failed (job pg-job-ws)"

    running_clean_snapshot = documents._status_snapshot_from_job(public_by_id[job_running_clean])
    running_snapshot = documents._status_snapshot_from_job(public_by_id[job_running])
    running_pipeline = documents._pipeline_payload_from_job(public_by_id[job_running])
    assert running_pipeline is not None
    assert public_by_id[job_running_clean].progress_percentage == 20
    assert public_by_id[job_running_clean].message == "Provider conversion running"
    assert public_by_id[job_running].progress_percentage == 20
    assert public_by_id[job_running].message == "Provider conversion running"
    assert running_clean_snapshot["progress"] == running_snapshot["progress"] == 20
    assert running_clean_snapshot["message"] == running_snapshot["message"] == "Provider conversion running"
    assert running_pipeline["progress_percentage"] == 20
    assert running_pipeline["message"] == "Provider conversion running"

    assert public_by_id[job_timeout].progress_percentage == 20
    assert public_by_id[job_timeout].message == timeout_msg

    # Prior 20% vs prior 35% waits receiving the same final failed / no_sources /
    # converted / unknown answer expose identical progress and wording.
    assert public_by_id[job_term_fail_20].progress_percentage == 20
    assert public_by_id[job_term_fail_35].progress_percentage == 20
    assert public_by_id[job_term_fail_35].message == public_by_id[job_term_fail_20].message == "Provider conversion failed (job pg-job-tf)"
    assert public_by_id[job_term_fail_35].error_message == public_by_id[job_term_fail_20].error_message == "Provider conversion failed (job pg-job-tf)"
    assert documents._status_snapshot_from_job(public_by_id[job_term_fail_35])["progress"] == 20
    assert documents._pipeline_payload_from_job(public_by_id[job_term_fail_35])["progress_percentage"] == 20
    assert doc_errors[doc_term_fail_20] == doc_errors[doc_term_fail_35] == "Provider conversion failed (job pg-job-tf)"
    assert file_errors[doc_term_fail_20] == file_errors[doc_term_fail_35] == "Provider conversion failed (job pg-job-tf)"

    # 6-char truncated paper & file errors on clean vs detail-bearing failures converge.
    assert public_by_id[job_term_fail_trunc_20].progress_percentage == 20
    assert public_by_id[job_term_fail_trunc_35].progress_percentage == 20
    assert doc_errors[doc_term_fail_trunc_20] == doc_errors[doc_term_fail_trunc_35] == "Provider conversion failed (job pg-job-tft)"
    assert file_errors[doc_term_fail_trunc_20] == file_errors[doc_term_fail_trunc_35] == "Provider conversion failed (job pg-job-tft)"

    # Job message/error ALSO truncated to 6 chars converges on job, paper, and file.
    assert public_by_id[job_trunc_job_20].progress_percentage == 20
    assert public_by_id[job_trunc_job_35].progress_percentage == 20
    assert public_by_id[job_trunc_job_20].message == public_by_id[job_trunc_job_35].message == "Provider conversion failed (job pg-job-tj)"
    assert public_by_id[job_trunc_job_20].error_message == public_by_id[job_trunc_job_35].error_message == "Provider conversion failed (job pg-job-tj)"
    assert doc_errors[doc_trunc_job_20] == doc_errors[doc_trunc_job_35] == "Provider conversion failed (job pg-job-tj)"
    assert file_errors[doc_trunc_job_20] == file_errors[doc_trunc_job_35] == "Provider conversion failed (job pg-job-tj)"

    # Stale reconciliation replaced job message after 6-char paper/file writes:
    # job preserves stale reason while paper/file converge to canonical failure text.
    assert public_by_id[job_stale_trunc_20].progress_percentage == 20
    assert public_by_id[job_stale_trunc_35].progress_percentage == 20
    assert public_by_id[job_stale_trunc_20].message == public_by_id[job_stale_trunc_35].message == stale_msg
    assert public_by_id[job_stale_trunc_20].error_message == public_by_id[job_stale_trunc_35].error_message == stale_msg
    assert doc_errors[doc_stale_trunc_20] == doc_errors[doc_stale_trunc_35] == doc_errors[doc_stale_collide] == "Provider conversion failed (job pg-job-st)"
    assert file_errors[doc_stale_trunc_20] == file_errors[doc_stale_trunc_35] == file_errors[doc_stale_collide] == "Provider conversion failed (job pg-job-st)"
    assert public_by_id[job_stale_collide].message == stale_msg
    assert public_by_id[job_stale_collide].error_message == stale_msg

    # Already-canonical job expands truncated paper/file copies; truncated
    # independent job error ('Provid') is preserved when paper/file has full token error.
    assert doc_errors[doc_canon_trunc] == "Provider conversion failed"
    assert file_errors[doc_canon_trunc] == "Provider conversion failed"
    assert public_by_id[job_indep_trunc].message == "Provid"
    assert public_by_id[job_indep_trunc].error_message == "Provid"
    assert doc_errors[doc_indep_trunc] == "Provider conversion requires a request curator token"
    assert file_errors[doc_indep_trunc] == "Provider conversion requires a request curator token"

    # Interrupted waits between metadata commit ('converted' or 'failed') and terminal message converge.
    assert public_by_id[job_conv_split_20].progress_percentage == 35
    assert public_by_id[job_conv_split_35].progress_percentage == 35
    assert (
        public_by_id[job_conv_split_20].message
        == public_by_id[job_conv_split_35].message
        == "Provider conversion completed; locating converted Markdown"
    )
    assert documents._status_snapshot_from_job(public_by_id[job_conv_split_20])["message"] == "Provider conversion completed; locating converted Markdown"
    assert documents._status_snapshot_from_job(public_by_id[job_conv_split_35])["message"] == "Provider conversion completed; locating converted Markdown"

    assert public_by_id[job_fail_split_20].progress_percentage == 20
    assert public_by_id[job_fail_split_35].progress_percentage == 20
    assert (
        public_by_id[job_fail_split_20].message
        == public_by_id[job_fail_split_35].message
        == "Provider conversion failed (job pg-job-fs)"
    )
    assert documents._status_snapshot_from_job(public_by_id[job_fail_split_20])["message"] == "Provider conversion failed (job pg-job-fs)"
    assert documents._status_snapshot_from_job(public_by_id[job_fail_split_35])["message"] == "Provider conversion failed (job pg-job-fs)"

    assert public_by_id[job_term_nosrc_20].progress_percentage == 20
    assert public_by_id[job_term_nosrc_35].progress_percentage == 20
    assert public_by_id[job_term_nosrc_35].message == public_by_id[job_term_nosrc_20].message == term_nosrc_expected
    assert public_by_id[job_term_nosrc_35].error_message == public_by_id[job_term_nosrc_20].error_message == term_nosrc_expected
    assert documents._status_snapshot_from_job(public_by_id[job_term_nosrc_35])["progress"] == 20
    assert documents._pipeline_payload_from_job(public_by_id[job_term_nosrc_35])["progress_percentage"] == 20
    assert doc_errors[doc_term_nosrc_20] == doc_errors[doc_term_nosrc_35] == doc_errors[doc_nosrc_err] == term_nosrc_expected
    assert file_errors[doc_term_nosrc_20] == file_errors[doc_term_nosrc_35] == file_errors[doc_nosrc_err] == term_nosrc_expected
    assert public_by_id[job_nosrc_err].progress_percentage == 20
    assert public_by_id[job_nosrc_err].message == term_nosrc_expected
    assert public_by_id[job_nosrc_err].error_message == term_nosrc_expected

    # Selected-main running jobs converge clean vs detail-bearing progress text
    # across running, failed, and no_sources provider statuses.
    for clean_jid, detail_jid in (
        (job_sel_clean, job_sel_detail),
        (job_sel_fail_clean, job_sel_fail_detail),
        (job_sel_nosrc_clean, job_sel_nosrc_detail),
    ):
        assert public_by_id[clean_jid].progress_percentage == public_by_id[detail_jid].progress_percentage == 35
        assert (
            public_by_id[clean_jid].message
            == public_by_id[detail_jid].message
            == "Provider main text is ready; importing converted Markdown"
        )

    assert public_by_id[job_conv_list_20].progress_percentage == 35
    assert public_by_id[job_conv_list_35].progress_percentage == 35
    assert public_by_id[job_conv_list_35].message == public_by_id[job_conv_list_20].message == listing_err
    assert documents._status_snapshot_from_job(public_by_id[job_conv_list_20])["progress"] == 35
    assert documents._status_snapshot_from_job(public_by_id[job_conv_list_35])["progress"] == 35
    assert documents._pipeline_payload_from_job(public_by_id[job_conv_list_20])["progress_percentage"] == 35
    assert documents._pipeline_payload_from_job(public_by_id[job_conv_list_35])["progress_percentage"] == 35

    assert public_by_id[job_unk_list_20].progress_percentage == 20
    assert public_by_id[job_unk_list_35].progress_percentage == 20
    assert public_by_id[job_unk_list_35].message == public_by_id[job_unk_list_20].message == listing_err
    assert documents._status_snapshot_from_job(public_by_id[job_unk_list_20])["progress"] == 20
    assert documents._status_snapshot_from_job(public_by_id[job_unk_list_35])["progress"] == 20
    assert documents._pipeline_payload_from_job(public_by_id[job_unk_list_20])["progress_percentage"] == 20
    assert documents._pipeline_payload_from_job(public_by_id[job_unk_list_35])["progress_percentage"] == 20

    assert public_by_id[job_conv_int].progress_percentage == 35
    assert (
        public_by_id[job_conv_int].message
        == "Provider conversion completed; locating converted Markdown"
    )
    assert public_by_id[job_count].message == "Provider conversion running"

    assert doc_errors[doc_failed] == "Provider conversion failed (job pg-job-1)"
    assert file_errors[doc_failed] == "Provider conversion failed (job pg-job-1)"
    assert doc_errors[doc_interrupted] == "Provider conversion failed (job pg-job-2)"
    assert file_errors[doc_interrupted] == "Provider conversion failed (job pg-job-2)"
    assert doc_errors[doc_short] == "Provider conversion failed"
    assert file_errors[doc_short] == "Provider conversion failed"
    assert doc_errors[doc_ws] == "Provider conversion failed (job pg-job-ws)"
    assert file_errors[doc_ws] == "Provider conversion failed (job pg-job-ws)"
    assert doc_errors[doc_timeout] == timeout_msg

    serialized = json.dumps(
        [
            {str(k): v for k, v in raw_jobs.items()},
            [job.model_dump(mode="json") for job in public_by_id.values() if job is not None],
            running_snapshot,
            running_pipeline,
            {str(k): v for k, v in doc_errors.items()},
            {str(k): v for k, v in file_errors.items()},
        ],
        default=str,
    )
    for leaked in (
        restricted,
        "pg parser trace",
        "GB_pg_interrupted.pdf",
        "GB_pg_term_secret.pdf",
        "final parser crash",
        "GB.pdf",
        whitespace_name,
        "2 files pending",
        "per_file_progress",
        "converted_classes",
        "conversion_error_message",
        "per_mod_status",
    ):
        assert leaked not in serialized

    with pytest.raises(RuntimeError, match="forward-only"):
        command.downgrade(_config(), PREVIOUS_HEAD)
