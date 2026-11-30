#!/usr/bin/env python3
"""Manual-only paid live smoke test for the v0.12.0 supplemental-files pipeline.

IMPORTANT:
    This script calls real LLM endpoints (chat, agent flow, and two-document
    batch) unless the corresponding --skip-* flags are passed, so it incurs
    OpenAI token spend. NEVER wire this script into automated CI workflows;
    only its fast mocked unit tests run in CI.

Stages covered:
    0. Preflight: GET /weaviate/health + GET /api/users/me
    1. Discovery, import with initial supplement (preferring PDF), and
       post-import attach of a second supplement (preferring non-PDF/Office)
    2. Viewer & chunk validation (/api/pdf-viewer/.../files, /content, /text,
       /weaviate/documents/{id}/chunks) + dynamic supplemental-only probe
       extraction
    3. Streaming chat grounded in a supplemental file (--skip-chat to skip)
    4. Agent flow grounded in a supplemental file + evidence/file verification
       (--skip-flow to skip)
    5. Two-document batch with supplements + ZIP payload verification
       (--skip-batch to skip)
    6. Supplemental removal check + DELETE removal + full resource cleanup
       (--skip-remove / --keep-artifacts)
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4

_SCRIPT_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_SCRIPT_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_REPO_ROOT))

from scripts.testing import abc_literature_live_smoke as live_smoke  # noqa: E402
from scripts.testing import dev_release_smoke as dev_smoke  # noqa: E402


DEFAULT_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_ENV_FILE = "~/.agr_ai_curation/.env"
DEFAULT_PRIMARY_IDENTIFIER = "PMID:42963348"
DEFAULT_SECONDARY_IDENTIFIER = "PMID:42420622"
DEFAULT_EVIDENCE_DIR = "file_outputs/temp"
DEFAULT_AUTH_MODE = "curator-cookie"
SUPPORTED_AUTH_MODES = ("curator-cookie", "dev-mode")

DEFAULT_IMPORT_TIMEOUT_SECONDS = 300.0
DEFAULT_CHAT_TIMEOUT_SECONDS = 300.0
DEFAULT_FLOW_TIMEOUT_SECONDS = 300.0
DEFAULT_BATCH_TIMEOUT_SECONDS = 600.0
DEFAULT_ZIP_TIMEOUT_SECONDS = 120.0
DEFAULT_POLL_INTERVAL_SECONDS = 2.0
DEFAULT_CLEANUP_DELETE_MAX_ATTEMPTS = 5
DEFAULT_CLEANUP_DELETE_RETRY_DELAY_SECONDS = 2.0
DEFAULT_CHUNK_PAGE_SIZE = 100
DEFAULT_MAX_CHUNK_PAGES = 50

_PDF_DISPLAY_MODES = frozenset({"local_pdf", "provider_pdf_proxy", "pdf"})
_DOCUMENT_TOOL_NAMES = frozenset(
    {
        "search_document",
        "read_section",
        "read_subsection",
        "read_chunk",
        "get_document_sections",
        "record_evidence",
        "ask_pdf_extraction_specialist",
    }
)
_IGNORED_PROBE_TOKENS = frozenset(
    {
        "http",
        "https",
        "www",
        "mailto",
        "supplement",
        "supplemental",
        "supplementary",
        "appendix",
        "supporting",
        "information",
        "material",
        "materials",
        "methods",
        "results",
        "discussion",
        "references",
        "abstract",
        "introduction",
        "conclusion",
        "conclusions",
        "figure",
        "figures",
        "table",
        "tables",
        "dataset",
        "datasets",
        "sheet",
        "column",
        "columns",
        "number",
        "values",
        "percent",
        "percentage",
        "average",
        "standard",
        "deviation",
        "significant",
        "analysis",
        "experiment",
        "experimental",
        "different",
        "between",
        "without",
        "through",
        "however",
        "therefore",
        "following",
        "indicated",
        "observed",
        "measured",
        "compared",
        "control",
        "controls",
        "samples",
        "treatment",
        "conditions",
        "parameters",
        "sequence",
        "sequences",
        "document",
        "copyright",
        "creative",
        "commons",
        "license",
        "utf-8",
    }
)
_URL_FRAGMENT_RE = re.compile(r"https?://\S+|www\.\S+|\S+\.(?:com|org|edu|gov|net|pdf|docx|xlsx|csv|tsv)\b", re.I)
_HEX_LIKE_RE = re.compile(r"^[0-9a-f]{12,}$", re.I)
_TIER1_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.-])([A-Za-z][A-Za-z0-9_.-]{5,39})(?![A-Za-z0-9_.-])")
_TIER2_WORD_RE = re.compile(r"\b([A-Za-z]{8,32})\b")
_PHRASE_WORD_RE = re.compile(r"[A-Za-z]{4,}")


@dataclass(frozen=True)
class SupplementProbe:
    """A concrete verbatim token verified to exist in a supplement and not in the main paper."""

    file_id: str
    display_name: str
    display_mode: str
    probe_term: str
    probe_excerpt: str
    section_title: str
    context_clue: str
    chunk_index: int
    tier: int


def print_step(message: str) -> None:
    print(f"[supplemental-files-live-smoke] {message}", flush=True)


def default_auth_mode_from_env() -> str:
    for env_name in ("SUPPLEMENTAL_FILES_SMOKE_AUTH_MODE", "DEV_RELEASE_SMOKE_AUTH_MODE"):
        value = os.getenv(env_name, "").strip()
        if not value:
            continue
        if value in SUPPORTED_AUTH_MODES:
            return value
        if env_name == "SUPPLEMENTAL_FILES_SMOKE_AUTH_MODE":
            raise dev_smoke.SmokeFailure(
                f"{env_name} must be one of {', '.join(SUPPORTED_AUTH_MODES)}; got {value!r}."
            )
    return DEFAULT_AUTH_MODE


def _redact_text(text: str, secrets: Iterable[str]) -> str:
    redacted = text
    for secret in secrets:
        cleaned = str(secret or "").strip()
        if cleaned and len(cleaned) >= 4:
            redacted = redacted.replace(cleaned, "[REDACTED]")
    return redacted


def redact_evidence(value: Any, secrets: Sequence[str]) -> Any:
    active_secrets = tuple(s for s in (str(item or "").strip() for item in secrets) if len(s) >= 4)
    if not active_secrets:
        return value
    if isinstance(value, str):
        return _redact_text(value, active_secrets)
    if isinstance(value, list):
        return [redact_evidence(item, active_secrets) for item in value]
    if isinstance(value, dict):
        return {str(k): redact_evidence(v, active_secrets) for k, v in value.items()}
    return value


def http_request_with_headers(
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 30.0,
) -> tuple[dev_smoke.Response, Dict[str, str]]:
    """Perform an HTTP request and return (Response, lowercased response headers)."""
    request = urllib.request.Request(url, headers=dict(headers or {}), method=method.upper())
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw_body = response.read()
            text = raw_body.decode("utf-8", errors="replace")
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
            return (
                dev_smoke.Response(
                    status_code=response.status,
                    body=raw_body,
                    text=text,
                    json_body=dev_smoke.decode_json(text),
                ),
                resp_headers,
            )
    except urllib.error.HTTPError as exc:
        raw_body = exc.read()
        text = raw_body.decode("utf-8", errors="replace")
        resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else ())}
        return (
            dev_smoke.Response(
                status_code=exc.code,
                body=raw_body,
                text=text,
                json_body=dev_smoke.decode_json(text),
            ),
            resp_headers,
        )
    except urllib.error.URLError as exc:
        raise dev_smoke.SmokeFailure(f"{method} {url} failed: {exc}") from exc


def is_ready_tickable_supplement(item: Mapping[str, Any]) -> bool:
    check = item.get("check")
    return (
        item.get("file_role") == "supplement"
        and item.get("status") == "ready"
        and item.get("tickable") is True
        and isinstance(check, Mapping)
        and check.get("status") == "passed"
        and bool(str(item.get("provider_file_id") or "").strip())
        and bool(str(item.get("converted_md5") or "").strip())
    )


def select_primary_supplements(
    listing: Mapping[str, Any],
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Select (initial_supplement, attach_supplement) from a file listing.

    Prefers a PDF supplement for initial import and a non-PDF (Office/text)
    supplement for post-import attach so both display and ingestion paths are
    exercised. Fails cleanly if main_status != 'ready' or < 2 ready supplements
    exist.
    """
    main_status = str(listing.get("main_status") or "").strip().lower()
    dev_smoke.require(
        main_status == "ready",
        f"Primary paper main_status is not ready: main_status={main_status!r}, listing={listing}",
    )
    files = listing.get("files")
    dev_smoke.require(isinstance(files, list), f"Source file listing missing 'files' list: {listing}")

    ready_supps = [
        dict(item)
        for item in files
        if isinstance(item, Mapping) and is_ready_tickable_supplement(item)
    ]
    dev_smoke.require(
        len(ready_supps) >= 2,
        (
            "Primary paper requires at least 2 ready, tickable, check-passed supplements; "
            f"found {len(ready_supps)} out of {len(files)} listed files."
        ),
    )

    initial_supp = next(
        (item for item in ready_supps if str(item.get("format") or "").strip().lower() == "pdf"),
        ready_supps[0],
    )
    remaining = [
        item
        for item in ready_supps
        if item["provider_file_id"] != initial_supp["provider_file_id"]
    ]
    attach_supp = next(
        (item for item in remaining if str(item.get("format") or "").strip().lower() != "pdf"),
        remaining[0],
    )
    return initial_supp, attach_supp


def select_secondary_supplement(listing: Mapping[str, Any]) -> Dict[str, Any]:
    """Select a ready, tickable, check-passed supplement for the secondary paper.

    Prefers a non-PDF (Office/text) supplement when available so `/files/{id}/text`
    provides exact display blocks for cross-checking chunks and probe selection.
    """
    main_status = str(listing.get("main_status") or "").strip().lower()
    dev_smoke.require(
        main_status == "ready",
        f"Secondary paper main_status is not ready: main_status={main_status!r}, listing={listing}",
    )
    files = listing.get("files")
    dev_smoke.require(isinstance(files, list), f"Secondary file listing missing 'files' list: {listing}")
    ready_supps = [
        dict(item)
        for item in files
        if isinstance(item, Mapping) and is_ready_tickable_supplement(item)
    ]
    dev_smoke.require(
        len(ready_supps) >= 1,
        (
            "Secondary paper requires at least 1 ready, tickable, check-passed supplement; "
            f"found 0 out of {len(files)} listed files."
        ),
    )
    return next(
        (item for item in ready_supps if str(item.get("format") or "").strip().lower() != "pdf"),
        ready_supps[0],
    )


def _normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _chunk_content(chunk: Mapping[str, Any]) -> str:
    return str(chunk.get("content") or chunk.get("text") or "").strip()


def _chunk_section_title(chunk: Mapping[str, Any]) -> str:
    metadata = chunk.get("metadata") if isinstance(chunk.get("metadata"), Mapping) else {}
    return str(
        chunk.get("sectionTitle")
        or chunk.get("section_title")
        or metadata.get("section_title")
        or metadata.get("sectionTitle")
        or ""
    ).strip()


def _chunk_index(chunk: Mapping[str, Any], fallback: int = 0) -> int:
    raw = chunk.get("chunk_index")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return fallback


def _chunk_explicit_file_id(chunk: Mapping[str, Any]) -> Optional[str]:
    direct = chunk.get("file_id") or chunk.get("source_file_id")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    metadata = chunk.get("metadata")
    if isinstance(metadata, Mapping):
        for key in ("file_id", "source_file_id"):
            val = metadata.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _normalize_for_corpus_match(text: str) -> str:
    cleaned = re.sub(r"[|*#`_~]+", " ", text or "")
    return _normalize_whitespace(cleaned).lower()


def _chunk_matches_text_corpus(chunk_text: str, normalized_corpus_lower: str) -> bool:
    """Return True if a representative snippet of chunk_text appears in normalized_corpus_lower."""
    norm = _normalize_for_corpus_match(chunk_text)
    if not norm or not normalized_corpus_lower:
        return False
    if len(norm) <= 45:
        return norm in normalized_corpus_lower
    # Check several windows so markdown formatting differences at boundaries don't miss a match.
    step = max(1, (len(norm) - 36) // 3)
    for start in (0, step, max(0, len(norm) - 36)):
        snippet = norm[start : start + 36].strip()
        if len(snippet) >= 18 and snippet in normalized_corpus_lower:
            return True
    return False


def partition_chunks_by_file(
    chunks: Sequence[Mapping[str, Any]],
    *,
    main_file_id: str,
    initial_supplement_file_id: str,
    attach_supplement_file_id: Optional[str] = None,
    chunk_count_before_attach: Optional[int] = None,
    before_chunk_ids: Optional[Iterable[str]] = None,
    main_source_markdown: str = "",
    text_by_file_id: Optional[Mapping[str, str]] = None,
) -> Dict[str, list[Dict[str, Any]]]:
    """Partition document chunks into per-file lists.

    Uses explicit file_id metadata if present; otherwise uses exact pre-attach
    chunk IDs (or chunk_index boundary) for the attached supplement and finds
    the optimal contiguous split separating main paper chunks from initial
    supplement chunks against main_source_markdown / viewer text blocks.
    """
    ordered = sorted(
        (dict(chunk) for chunk in chunks),
        key=lambda c: _chunk_index(c, 0),
    )
    grouped: Dict[str, list[Dict[str, Any]]] = {
        main_file_id: [],
        initial_supplement_file_id: [],
    }
    if attach_supplement_file_id:
        grouped[attach_supplement_file_id] = []

    if not ordered:
        return grouped

    # Fast path if chunks carry explicit file_id metadata.
    explicit_ids = [_chunk_explicit_file_id(chunk) for chunk in ordered]
    if all(fid is not None for fid in explicit_ids):
        for chunk, fid in zip(ordered, explicit_ids):
            assert fid is not None
            grouped.setdefault(fid, []).append(chunk)
        return grouped

    pre_attach_chunks: list[Dict[str, Any]] = []
    before_id_set = {str(cid).strip() for cid in (before_chunk_ids or ()) if str(cid).strip()}
    if attach_supplement_file_id and before_id_set:
        for chunk in ordered:
            cid = str(chunk.get("id") or "").strip()
            if cid and cid in before_id_set:
                pre_attach_chunks.append(chunk)
            elif not cid and chunk_count_before_attach is not None and _chunk_index(chunk, 0) < chunk_count_before_attach:
                pre_attach_chunks.append(chunk)
            else:
                grouped[attach_supplement_file_id].append(chunk)
    elif attach_supplement_file_id and chunk_count_before_attach is not None:
        for chunk in ordered:
            if _chunk_index(chunk, 0) >= chunk_count_before_attach:
                grouped[attach_supplement_file_id].append(chunk)
            else:
                pre_attach_chunks.append(chunk)
    else:
        pre_attach_chunks = list(ordered)

    if not pre_attach_chunks:
        return grouped

    normalized_main = _normalize_for_corpus_match(main_source_markdown)
    initial_text = _normalize_for_corpus_match((text_by_file_id or {}).get(initial_supplement_file_id, ""))

    # Find the optimal contiguous split point `split_idx` separating main paper
    # chunks [0:split_idx] from initial_supplement chunks [split_idx:n].
    # Scoring every candidate boundary prevents a single boilerplate/license line
    # at the end of a supplement that overlaps main_source_markdown from pulling
    # the entire supplement into the main bucket.
    n = len(pre_attach_chunks)
    if normalized_main or initial_text:
        in_main = [
            _chunk_matches_text_corpus(_chunk_content(chunk), normalized_main) if normalized_main else False
            for chunk in pre_attach_chunks
        ]
        in_init = [
            _chunk_matches_text_corpus(_chunk_content(chunk), initial_text) if initial_text else False
            for chunk in pre_attach_chunks
        ]

        # Prefix sums for O(n) boundary scoring.
        prefix_main_only = [0] * (n + 1)
        prefix_not_init = [0] * (n + 1)
        suffix_supp_score = [0] * (n + 1)
        for i in range(n):
            prefix_main_only[i + 1] = prefix_main_only[i] + (1 if (in_main[i] and not in_init[i]) else 0)
            prefix_not_init[i + 1] = prefix_not_init[i] + (1 if not in_init[i] else 0)
        for i in range(n - 1, -1, -1):
            if normalized_main and initial_text:
                gain = 2 if in_init[i] else (1 if not in_main[i] else 0)
            elif normalized_main:
                gain = 1 if not in_main[i] else 0
            else:
                gain = 1 if in_init[i] else 0
            suffix_supp_score[i] = suffix_supp_score[i + 1] + gain

        best_split = n
        best_score = -1
        for candidate in range(1, n + 1):
            left_score = prefix_main_only[candidate] if normalized_main else prefix_not_init[candidate]
            score = left_score + suffix_supp_score[candidate]
            # Prefer a split with strictly better score; on exact ties prefer keeping
            # the main boundary as far right as needed for main chunks.
            if score > best_score or (score == best_score and candidate < n and best_split == n):
                best_score = score
                best_split = candidate
        split_idx = best_split
    else:
        split_idx = n

    grouped[main_file_id] = pre_attach_chunks[:split_idx]
    grouped[initial_supplement_file_id] = pre_attach_chunks[split_idx:]
    return grouped


def _select_probe_with_viewer_text_fallback(
    *,
    supplement_file: Mapping[str, Any],
    supplement_chunks: Sequence[Mapping[str, Any]],
    main_text: str,
    other_files_text: str = "",
    viewer_blocks: Optional[Sequence[Mapping[str, Any]]] = None,
    all_document_chunks: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Optional[SupplementProbe]:
    """Extract a supplemental-only probe from chunks, falling back to viewer /text blocks."""
    probe = select_supplement_only_probe(
        supplement_file=supplement_file,
        supplement_chunks=supplement_chunks,
        main_text=main_text,
        other_files_text=other_files_text,
    )
    if probe is not None or not viewer_blocks:
        return probe

    synthetic_chunks = [
        {
            "chunk_index": idx,
            "sectionTitle": str(block.get("section_title") or block.get("parent_section") or "").strip(),
            "content": str(block.get("text") or "").strip(),
        }
        for idx, block in enumerate(viewer_blocks)
        if isinstance(block, Mapping) and str(block.get("text") or "").strip()
    ]
    fallback_probe = select_supplement_only_probe(
        supplement_file=supplement_file,
        supplement_chunks=synthetic_chunks,
        main_text=main_text,
        other_files_text=other_files_text,
    )
    if fallback_probe is None:
        return None
    if all_document_chunks is not None:
        chunks_blob = "\n".join(_chunk_content(c) for c in all_document_chunks).lower()
        if fallback_probe.probe_term.lower() not in chunks_blob:
            return None
    return fallback_probe


def _clean_candidate_token(raw: str) -> str:
    return raw.strip(".,;:()[]{}'\"`<>|/\\")


def _is_valid_tier1_token(token: str) -> bool:
    if len(token) < 6 or len(token) > 40:
        return False
    lowered = token.lower()
    if lowered in _IGNORED_PROBE_TOKENS:
        return False
    if _HEX_LIKE_RE.match(token):
        return False
    alpha_count = sum(ch.isalpha() for ch in token)
    if alpha_count < 2:
        return False
    has_digit = any(ch.isdigit() for ch in token)
    has_separator = "-" in token or "_" in token
    has_internal_upper = any(ch.isupper() for ch in token[1:]) and any(ch.islower() for ch in token)
    return has_digit or has_separator or has_internal_upper


def _build_context_clue(content: str, probe_term: str, section_title: str) -> tuple[str, str]:
    """Build (probe_excerpt, context_clue) where context_clue does NOT contain probe_term."""
    norm = _normalize_whitespace(content)
    pos = norm.lower().find(probe_term.lower())
    if pos < 0:
        excerpt = norm[:180]
    else:
        start = max(0, pos - 70)
        end = min(len(norm), pos + len(probe_term) + 90)
        excerpt = norm[start:end].strip()

    # Redact every case-insensitive occurrence of probe_term from the clue so the LLM
    # cannot simply echo the answer from the prompt.
    masked = re.sub(re.escape(probe_term), "[TARGET_ITEM]", excerpt, flags=re.IGNORECASE)
    masked = _normalize_whitespace(masked)
    if len(masked) > 160:
        masked = masked[:157].rstrip() + "..."

    safe_section = section_title
    if probe_term.lower() in safe_section.lower():
        safe_section = re.sub(re.escape(probe_term), "[TARGET_ITEM]", safe_section, flags=re.IGNORECASE)

    if safe_section and safe_section.lower() != masked.lower():
        clue = f"section '{safe_section}', passage context: \"{masked}\""
    else:
        clue = f"passage context: \"{masked}\""
    return excerpt, clue


def select_supplement_only_probe(
    *,
    supplement_file: Mapping[str, Any],
    supplement_chunks: Sequence[Mapping[str, Any]],
    main_text: str,
    other_files_text: str = "",
) -> Optional[SupplementProbe]:
    """Find a concrete verbatim token present in supplement_chunks and absent from main_text.

    Searches in three tiers (preferring chunks with non-empty section titles):
      Tier 1: distinctive identifier/code/compound token (>=6 chars with digit/hyphen/underscore/camelCase)
      Tier 2: distinctive alphabetic word (>=8 chars, non-stopword)
      Tier 3: distinctive verbatim 2-3 word phrase
    Returns None if no supplement-only anchor can be found.
    """
    file_id = str(supplement_file.get("file_id") or "").strip()
    display_name = str(supplement_file.get("display_name") or "Supplement").strip()
    display_mode = str(supplement_file.get("display_mode") or "text").strip()
    comparison_lower = f"{main_text or ''}\n{other_files_text or ''}".lower()

    usable_chunks = [
        dict(chunk)
        for chunk in supplement_chunks
        if len(_normalize_whitespace(_chunk_content(chunk))) >= 20
    ]
    if not usable_chunks:
        return None

    # Prefer chunks with informative section titles, keeping deterministic order.
    ranked_chunks = sorted(
        usable_chunks,
        key=lambda c: (
            0 if _chunk_section_title(c) and _chunk_section_title(c).lower() != "unknown" else 1,
            _chunk_index(c, 0),
        ),
    )

    # Tier 1: distinctive identifiers/codes/hyphenated tokens.
    for chunk in ranked_chunks:
        raw_content = _chunk_content(chunk)
        scrubbed = _URL_FRAGMENT_RE.sub(" ", raw_content)
        for match in _TIER1_TOKEN_RE.finditer(scrubbed):
            token = _clean_candidate_token(match.group(1))
            if not _is_valid_tier1_token(token):
                continue
            if token.lower() in comparison_lower:
                continue
            if token.lower() in display_name.lower():
                continue
            section_title = _chunk_section_title(chunk) or display_name
            excerpt, clue = _build_context_clue(raw_content, token, section_title)
            return SupplementProbe(
                file_id=file_id,
                display_name=display_name,
                display_mode=display_mode,
                probe_term=token,
                probe_excerpt=excerpt,
                section_title=section_title,
                context_clue=clue,
                chunk_index=_chunk_index(chunk, 0),
                tier=1,
            )

    # Tier 2: distinctive longer alphabetic word.
    for chunk in ranked_chunks:
        raw_content = _chunk_content(chunk)
        scrubbed = _URL_FRAGMENT_RE.sub(" ", raw_content)
        for match in _TIER2_WORD_RE.finditer(scrubbed):
            word = match.group(1)
            lowered = word.lower()
            if lowered in _IGNORED_PROBE_TOKENS or lowered in comparison_lower or lowered in display_name.lower():
                continue
            section_title = _chunk_section_title(chunk) or display_name
            excerpt, clue = _build_context_clue(raw_content, word, section_title)
            return SupplementProbe(
                file_id=file_id,
                display_name=display_name,
                display_mode=display_mode,
                probe_term=word,
                probe_excerpt=excerpt,
                section_title=section_title,
                context_clue=clue,
                chunk_index=_chunk_index(chunk, 0),
                tier=2,
            )

    # Tier 3: distinctive verbatim 2-3 word phrase.
    for chunk in ranked_chunks:
        raw_content = _chunk_content(chunk)
        norm = _normalize_whitespace(_URL_FRAGMENT_RE.sub(" ", raw_content))
        words = norm.split()
        for span_len in (3, 2):
            for idx in range(0, max(0, len(words) - span_len + 1)):
                raw_parts = [_clean_candidate_token(w) for w in words[idx : idx + span_len]]
                if not all(_PHRASE_WORD_RE.fullmatch(part) for part in raw_parts):
                    continue
                phrase = " ".join(raw_parts)
                if len(phrase) < 12 or len(phrase) > 45:
                    continue
                lowered = phrase.lower()
                if lowered in comparison_lower or lowered in display_name.lower():
                    continue
                if lowered not in norm.lower():
                    continue
                section_title = _chunk_section_title(chunk) or display_name
                excerpt, clue = _build_context_clue(raw_content, phrase, section_title)
                return SupplementProbe(
                    file_id=file_id,
                    display_name=display_name,
                    display_mode=display_mode,
                    probe_term=phrase,
                    probe_excerpt=excerpt,
                    section_title=section_title,
                    context_clue=clue,
                    chunk_index=_chunk_index(chunk, 0),
                    tier=3,
                )

    return None


def check_weaviate_health(
    *,
    base_url: str,
    headers: Dict[str, str],
    checks: list[Dict[str, Any]],
) -> Dict[str, Any]:
    response = dev_smoke.http_request("GET", f"{base_url}/weaviate/health", headers=headers, timeout=20.0)
    dev_smoke.require(
        response.status_code == 200 and isinstance(response.json_body, dict),
        f"Unexpected /weaviate/health response: {response.status_code} {response.text}",
    )
    payload = response.json_body
    status = str(payload.get("status") or "").strip().lower()
    subchecks = payload.get("checks") if isinstance(payload.get("checks"), dict) else {}
    dev_smoke.require(
        status != "unhealthy",
        f"/weaviate/health reported unhealthy: {payload}",
    )
    dev_smoke.require(
        str(subchecks.get("weaviate") or "").strip().lower() == "healthy",
        f"Weaviate subcheck is not healthy: {payload}",
    )
    dev_smoke.require(
        str(subchecks.get("document_source") or "").strip().lower() == "healthy",
        f"Document-source subcheck is not healthy: {payload}",
    )
    dev_smoke.append_check(
        checks,
        step="weaviate_health",
        ok=True,
        status_code=response.status_code,
        payload=payload,
    )
    return payload


def list_source_files_by_identifier(
    *,
    base_url: str,
    identifier: str,
    headers: Dict[str, str],
    delete_existing: bool,
    checks: list[Dict[str, Any]],
    step_prefix: str,
) -> Dict[str, Any]:
    encoded = urllib.parse.urlencode({"identifier": identifier})
    url = f"{base_url}/weaviate/document-sources/files?{encoded}"
    response = dev_smoke.http_request("GET", url, headers=headers, timeout=45.0)
    dev_smoke.require(
        response.status_code == 200 and isinstance(response.json_body, dict),
        f"Unexpected source file listing for {identifier!r}: {response.status_code} {response.text}",
    )
    listing = response.json_body
    existing_doc_id = str(listing.get("existing_document_id") or "").strip()
    if existing_doc_id:
        if not delete_existing:
            raise dev_smoke.SmokeFailure(
                f"Document for {identifier!r} already exists ({existing_doc_id}). "
                "Re-run with --delete-existing-documents to start clean."
            )
        print_step(f"Deleting existing document {existing_doc_id} for {identifier}")
        del_resp = cleanup_document_with_retry(
            base_url=base_url,
            document_id=existing_doc_id,
            headers=headers,
            checks=checks,
            step_name=f"{step_prefix}_delete_existing:{existing_doc_id}",
        )
        dev_smoke.require(
            del_resp.status_code in {200, 404},
            f"Failed deleting existing document {existing_doc_id} for {identifier}: "
            f"{del_resp.status_code} {del_resp.text}",
        )
        response = dev_smoke.http_request("GET", url, headers=headers, timeout=45.0)
        dev_smoke.require(
            response.status_code == 200 and isinstance(response.json_body, dict),
            f"Unexpected source file re-listing for {identifier!r}: {response.status_code} {response.text}",
        )
        listing = response.json_body
        dev_smoke.require(
            not str(listing.get("existing_document_id") or "").strip(),
            f"existing_document_id still set after deletion for {identifier!r}: {listing}",
        )

    dev_smoke.append_check(
        checks,
        step=f"{step_prefix}_list_source_files",
        ok=True,
        status_code=response.status_code,
        payload={
            "identifier": identifier,
            "reference_curie": listing.get("reference_curie"),
            "main_status": listing.get("main_status"),
            "file_count": len(listing.get("files") or []),
            "ready_supplement_count": sum(
                1
                for item in (listing.get("files") or [])
                if isinstance(item, Mapping) and is_ready_tickable_supplement(item)
            ),
        },
    )
    return listing


def import_paper_with_supplement(
    *,
    base_url: str,
    identifier: str,
    supplement: Mapping[str, Any],
    headers: Dict[str, str],
    checks: list[Dict[str, Any]],
    step_name: str,
) -> tuple[str, str, Dict[str, Any]]:
    supplement_choice: Dict[str, Any] = {
        "identifier": identifier,
        "provider_file_id": str(supplement["provider_file_id"]),
        "md5": supplement.get("md5"),
        "converted_md5": supplement.get("converted_md5"),
    }
    if supplement.get("display_name"):
        supplement_choice["display_name"] = str(supplement["display_name"])

    request_body = {
        "identifiers": identifier,
        "supplements": [supplement_choice],
    }
    response = dev_smoke.http_request(
        "POST",
        f"{base_url}/weaviate/documents/import/source-identifiers",
        headers=headers,
        json_body=request_body,
        timeout=90.0,
    )
    dev_smoke.require(
        response.status_code == 200 and isinstance(response.json_body, dict),
        f"Source identifier import failed for {identifier!r}: {response.status_code} {response.text}",
    )
    payload = response.json_body
    results = payload.get("results")
    dev_smoke.require(
        isinstance(results, list) and len(results) == 1 and isinstance(results[0], dict),
        f"Unexpected source import results for {identifier!r}: {payload}",
    )
    item = results[0]
    dev_smoke.require(
        item.get("status") == "imported",
        f"Source identifier import did not queue for {identifier!r}: {payload}",
    )
    document_id = str(item.get("document_id") or "").strip()
    job_id = str(item.get("job_id") or "").strip()
    dev_smoke.require(bool(document_id), f"Import response missing document_id: {payload}")
    dev_smoke.require(bool(job_id), f"Import response missing job_id: {payload}")

    dev_smoke.append_check(
        checks,
        step=step_name,
        ok=True,
        status_code=response.status_code,
        payload={
            "identifier": identifier,
            "document_id": document_id,
            "job_id": job_id,
            "initial_supplement_provider_file_id": supplement_choice["provider_file_id"],
            "initial_supplement_display_name": supplement.get("display_name"),
        },
    )
    return document_id, job_id, payload


def wait_for_pdf_job_terminal(
    *,
    base_url: str,
    job_id: str,
    headers: Dict[str, str],
    timeout_seconds: float,
    poll_interval_seconds: float,
    expected_added_provider_file_ids: Sequence[str],
    checks: list[Dict[str, Any]],
    step_name: str,
) -> Dict[str, Any]:
    url = f"{base_url}/weaviate/pdf-jobs/{urllib.parse.quote(job_id)}"
    deadline = time.monotonic() + timeout_seconds
    last_payload: Optional[Dict[str, Any]] = None

    while time.monotonic() < deadline:
        response = dev_smoke.http_request("GET", url, headers=headers, timeout=30.0)
        dev_smoke.require(
            response.status_code == 200 and isinstance(response.json_body, dict),
            f"Unexpected pdf-job poll response for {job_id}: {response.status_code} {response.text}",
        )
        payload = response.json_body
        last_payload = payload
        job_status = str(payload.get("status") or "").strip().lower()
        if job_status in {"completed", "failed", "cancelled"}:
            dev_smoke.require(
                job_status == "completed",
                f"PDF job {job_id} ended with status={job_status!r}: {json.dumps(payload, sort_keys=True)}",
            )
            metadata = payload.get("metadata") if isinstance(payload.get("metadata"), Mapping) else {}
            supp_entries = metadata.get("supplements")
            if expected_added_provider_file_ids:
                dev_smoke.require(
                    isinstance(supp_entries, list) and len(supp_entries) >= len(expected_added_provider_file_ids),
                    f"Completed job {job_id} missing metadata.supplements entries: {payload}",
                )
                by_provider_id = {
                    str(entry.get("provider_file_id") or ""): entry
                    for entry in supp_entries
                    if isinstance(entry, Mapping)
                }
                for entry in supp_entries:
                    if not isinstance(entry, Mapping):
                        continue
                    state = str(entry.get("state") or "").strip().lower()
                    dev_smoke.require(
                        state == "added",
                        f"Job {job_id} had non-added supplement entry: {entry}",
                    )
                for expected_id in expected_added_provider_file_ids:
                    matched = by_provider_id.get(expected_id)
                    dev_smoke.require(
                        matched is not None and str(matched.get("state") or "").lower() == "added",
                        f"Job {job_id} did not record provider_file_id={expected_id!r} as added: {supp_entries}",
                    )
                    dev_smoke.require(
                        bool(str(matched.get("file_id") or "").strip()),
                        f"Job {job_id} added supplement {expected_id!r} without file_id: {matched}",
                    )

            dev_smoke.append_check(
                checks,
                step=step_name,
                ok=True,
                status_code=response.status_code,
                payload={
                    "job_id": job_id,
                    "status": job_status,
                    "current_stage": payload.get("current_stage"),
                    "supplements": supp_entries,
                },
            )
            return payload
        time.sleep(poll_interval_seconds)

    raise dev_smoke.SmokeFailure(
        f"Timed out waiting for pdf job {job_id}; last payload: {json.dumps(last_payload or {}, sort_keys=True)}"
    )


_ACTIVE_JOB_STATUSES = frozenset({"pending", "running", "cancel_requested"})
_NON_TERMINAL_SUPPLEMENT_STATES = frozenset(
    {"queued", "waiting", "converting", "adding", "pending", "running"}
)


def wait_for_import_and_initial_supplements(
    *,
    base_url: str,
    document_id: str,
    import_job_id: str,
    expected_provider_file_ids: Sequence[str],
    headers: Dict[str, str],
    timeout_seconds: float,
    poll_interval_seconds: float,
    checks: list[Dict[str, Any]],
    step_prefix: str,
) -> tuple[Dict[str, Any], Optional[str], Dict[str, str]]:
    """Wait for an identifier import job and its handed-off supplement_wait child job.

    In `complete_import_and_start_supplement_wait`, once the main paper finishes,
    the backend atomically marks the import job `completed`, strips
    `metadata.supplements` from it, and creates a new `supplement_wait` child job
    for the same `document_id`. This helper follows that handoff and confirms
    every expected supplement is added, `in_this_paper=True`, and `ready` in the
    viewer before returning `(import_job, child_job_id, file_id_by_provider_id)`.
    """
    deadline = time.monotonic() + timeout_seconds
    import_job = wait_for_pdf_job_terminal(
        base_url=base_url,
        job_id=import_job_id,
        headers=headers,
        timeout_seconds=max(1.0, deadline - time.monotonic()),
        poll_interval_seconds=poll_interval_seconds,
        expected_added_provider_file_ids=[],
        checks=checks,
        step_name=f"{step_prefix}_import_job_completed",
    )

    expected_set = {str(pid).strip() for pid in expected_provider_file_ids if str(pid).strip()}
    file_id_by_provider_id: Dict[str, str] = {}
    child_job_id: Optional[str] = None

    # If the import job kept metadata.supplements (e.g. paper_busy_when_ready,
    # import_cancelled, or direct completion), inspect them immediately.
    import_meta = import_job.get("metadata") if isinstance(import_job.get("metadata"), Mapping) else {}
    import_supps = import_meta.get("supplements")
    if isinstance(import_supps, list) and import_supps:
        for entry in import_supps:
            if not isinstance(entry, Mapping):
                continue
            pid = str(entry.get("provider_file_id") or "").strip()
            state = str(entry.get("state") or "").strip().lower()
            if state == "added":
                fid = str(entry.get("file_id") or "").strip()
                if pid and fid:
                    file_id_by_provider_id[pid] = fid
            elif state not in _NON_TERMINAL_SUPPLEMENT_STATES:
                raise dev_smoke.SmokeFailure(
                    f"Import job {import_job_id} closed supplement {pid!r} with non-added state "
                    f"{state!r}: {json.dumps(import_job, sort_keys=True)}"
                )

    jobs_url = f"{base_url}/weaviate/pdf-jobs?{urllib.parse.urlencode({'document_id': document_id, 'limit': 50})}"
    source_files_url = f"{base_url}/weaviate/documents/{urllib.parse.quote(document_id)}/source-files"
    viewer_files_url = f"{base_url}/api/pdf-viewer/documents/{urllib.parse.quote(document_id)}/files"

    last_snapshot: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        jobs_resp = dev_smoke.http_request("GET", jobs_url, headers=headers, timeout=30.0)
        dev_smoke.require(
            jobs_resp.status_code == 200 and isinstance(jobs_resp.json_body, dict),
            f"Unexpected /weaviate/pdf-jobs poll response for {document_id}: "
            f"{jobs_resp.status_code} {jobs_resp.text}",
        )
        all_jobs = jobs_resp.json_body.get("jobs") or []
        child_jobs = [
            job
            for job in all_jobs
            if isinstance(job, Mapping) and str(job.get("job_id") or "").strip() != import_job_id
        ]

        active_children: list[Mapping[str, Any]] = []
        for child in child_jobs:
            cid = str(child.get("job_id") or "").strip()
            cstatus = str(child.get("status") or "").strip().lower()
            cmeta = child.get("metadata") if isinstance(child.get("metadata"), Mapping) else {}
            csupps = cmeta.get("supplements")

            if cstatus in {"failed", "cancelled"}:
                raise dev_smoke.SmokeFailure(
                    f"Supplement child job {cid} for document {document_id} ended with "
                    f"status={cstatus!r}: {json.dumps(dict(child), sort_keys=True)}"
                )

            if isinstance(csupps, list) and csupps:
                if child_job_id is None and cid:
                    child_job_id = cid
                for entry in csupps:
                    if not isinstance(entry, Mapping):
                        continue
                    pid = str(entry.get("provider_file_id") or "").strip()
                    state = str(entry.get("state") or "").strip().lower()
                    if state == "added":
                        fid = str(entry.get("file_id") or "").strip()
                        if pid and fid:
                            file_id_by_provider_id[pid] = fid
                    elif state not in _NON_TERMINAL_SUPPLEMENT_STATES:
                        raise dev_smoke.SmokeFailure(
                            f"Supplement child job {cid} reported failed/left_out supplement "
                            f"{pid!r} (state={state!r}): {json.dumps(dict(child), sort_keys=True)}"
                        )
                    elif cstatus == "completed":
                        raise dev_smoke.SmokeFailure(
                            f"Completed supplement child job {cid} did not mark supplement "
                            f"{pid!r} as added (state={state!r}): {json.dumps(dict(child), sort_keys=True)}"
                        )
            elif cid and child_job_id is None:
                child_job_id = cid

            if cstatus in _ACTIVE_JOB_STATUSES:
                active_children.append(child)

        last_snapshot = {
            "child_jobs": [
                {
                    "job_id": j.get("job_id"),
                    "status": j.get("status"),
                    "current_stage": j.get("current_stage"),
                    "supplements": (j.get("metadata") or {}).get("supplements")
                    if isinstance(j.get("metadata"), Mapping)
                    else None,
                }
                for j in child_jobs
            ],
        }

        if not active_children:
            sf_resp = dev_smoke.http_request("GET", source_files_url, headers=headers, timeout=45.0)
            dev_smoke.require(
                sf_resp.status_code == 200 and isinstance(sf_resp.json_body, dict),
                f"Unexpected /source-files poll for {document_id}: {sf_resp.status_code} {sf_resp.text}",
            )
            sf_by_pid = {
                str(item.get("provider_file_id") or "").strip(): item
                for item in (sf_resp.json_body.get("files") or [])
                if isinstance(item, Mapping)
            }
            all_in_paper = all(
                (sf_by_pid.get(pid) or {}).get("in_this_paper") is True for pid in expected_set
            )

            vf_resp = dev_smoke.http_request("GET", viewer_files_url, headers=headers, timeout=30.0)
            dev_smoke.require(
                vf_resp.status_code == 200 and isinstance(vf_resp.json_body, dict),
                f"Unexpected viewer /files poll for {document_id}: {vf_resp.status_code} {vf_resp.text}",
            )
            ready_viewer = [
                f
                for f in (vf_resp.json_body.get("files") or [])
                if isinstance(f, Mapping) and str(f.get("status") or "").strip().lower() == "ready"
            ]
            ready_supp_ids = [
                _viewer_file_id(f)
                for f in ready_viewer
                if _viewer_file_role(f) == "supplement" and _viewer_file_id(f)
            ]
            # If child job didn't expose file_id but exactly 1 supplement was expected & ready, bind it.
            if (
                len(expected_set) == 1
                and not file_id_by_provider_id
                and len(ready_supp_ids) == 1
            ):
                only_pid = next(iter(expected_set))
                file_id_by_provider_id[only_pid] = ready_supp_ids[0]

            all_viewer_ready = (
                expected_set.issubset(file_id_by_provider_id.keys())
                and all(file_id_by_provider_id[pid] in set(ready_supp_ids) for pid in expected_set)
            )
            last_snapshot["all_in_paper"] = all_in_paper
            last_snapshot["ready_supplement_ids"] = ready_supp_ids
            last_snapshot["file_id_by_provider_id"] = dict(file_id_by_provider_id)

            if all_in_paper and all_viewer_ready:
                dev_smoke.append_check(
                    checks,
                    step=f"{step_prefix}_supplement_stage_completed",
                    ok=True,
                    status_code=200,
                    payload={
                        "document_id": document_id,
                        "import_job_id": import_job_id,
                        "supplement_child_job_id": child_job_id,
                        "file_id_by_provider_id": file_id_by_provider_id,
                    },
                )
                return import_job, child_job_id, file_id_by_provider_id

            # If a child supplement job already reached completed without adding the expected file, fail fast.
            completed_supp_children = [
                j
                for j in child_jobs
                if str(j.get("status") or "").strip().lower() == "completed"
                and isinstance((j.get("metadata") or {}).get("supplements"), list)
            ]
            if completed_supp_children and not all_in_paper:
                raise dev_smoke.SmokeFailure(
                    f"Supplement child job completed for {document_id}, but expected supplements "
                    f"{sorted(expected_set)!r} are not in_this_paper: {json.dumps(last_snapshot, sort_keys=True)}"
                )

        time.sleep(poll_interval_seconds)

    raise dev_smoke.SmokeFailure(
        f"Timed out waiting for supplement stage on document {document_id}; "
        f"last snapshot: {json.dumps(last_snapshot, sort_keys=True)}"
    )


def fetch_paper_source_files(
    *,
    base_url: str,
    document_id: str,
    headers: Dict[str, str],
    checks: list[Dict[str, Any]],
    step_name: str,
) -> Dict[str, Any]:
    response = dev_smoke.http_request(
        "GET",
        f"{base_url}/weaviate/documents/{urllib.parse.quote(document_id)}/source-files",
        headers=headers,
        timeout=45.0,
    )
    dev_smoke.require(
        response.status_code == 200 and isinstance(response.json_body, dict),
        f"Unexpected /source-files response for {document_id}: {response.status_code} {response.text}",
    )
    payload = response.json_body
    dev_smoke.require(isinstance(payload.get("files"), list), f"Malformed /source-files payload: {payload}")
    dev_smoke.append_check(
        checks,
        step=step_name,
        ok=True,
        status_code=response.status_code,
        payload={
            "document_id": document_id,
            "file_count": len(payload["files"]),
            "in_this_paper_ids": [
                item.get("provider_file_id")
                for item in payload["files"]
                if isinstance(item, Mapping) and item.get("in_this_paper") is True
            ],
        },
    )
    return payload


def attach_supplement_to_paper(
    *,
    base_url: str,
    document_id: str,
    supplement: Mapping[str, Any],
    headers: Dict[str, str],
    checks: list[Dict[str, Any]],
    step_name: str,
) -> str:
    request_body = {
        "files": [
            {
                "provider_file_id": str(supplement["provider_file_id"]),
                "md5": supplement.get("md5"),
                "converted_md5": str(supplement["converted_md5"]),
            }
        ]
    }
    response = dev_smoke.http_request(
        "POST",
        f"{base_url}/weaviate/documents/{urllib.parse.quote(document_id)}/files",
        headers=headers,
        json_body=request_body,
        timeout=60.0,
    )
    dev_smoke.require(
        response.status_code == 202 and isinstance(response.json_body, dict),
        f"Unexpected POST /documents/{document_id}/files response: {response.status_code} {response.text}",
    )
    job_id = str(response.json_body.get("job_id") or "").strip()
    dev_smoke.require(bool(job_id), f"Attach supplement response missing job_id: {response.text}")
    dev_smoke.append_check(
        checks,
        step=step_name,
        ok=True,
        status_code=response.status_code,
        payload={
            "document_id": document_id,
            "job_id": job_id,
            "provider_file_id": supplement["provider_file_id"],
            "display_name": supplement.get("display_name"),
        },
    )
    return job_id


def fetch_viewer_files(
    *,
    base_url: str,
    document_id: str,
    headers: Dict[str, str],
    checks: list[Dict[str, Any]],
    step_name: str,
) -> list[Dict[str, Any]]:
    response = dev_smoke.http_request(
        "GET",
        f"{base_url}/api/pdf-viewer/documents/{urllib.parse.quote(document_id)}/files",
        headers=headers,
        timeout=30.0,
    )
    dev_smoke.require(
        response.status_code == 200 and isinstance(response.json_body, dict),
        f"Unexpected viewer files response for {document_id}: {response.status_code} {response.text}",
    )
    files = response.json_body.get("files")
    dev_smoke.require(isinstance(files, list), f"Viewer files response missing 'files' list: {response.text}")
    normalized = [dict(item) for item in files if isinstance(item, Mapping)]
    dev_smoke.append_check(
        checks,
        step=step_name,
        ok=True,
        status_code=response.status_code,
        payload={
            "document_id": document_id,
            "files": [
                {
                    "file_id": str(f.get("file_id") or f.get("id") or ""),
                    "role": f.get("role") or f.get("file_role"),
                    "display_mode": f.get("display_mode"),
                    "display_name": f.get("display_name"),
                    "status": f.get("status"),
                }
                for f in normalized
            ],
        },
    )
    return normalized


def _viewer_file_id(file_ref: Mapping[str, Any]) -> str:
    return str(file_ref.get("file_id") or file_ref.get("id") or "").strip()


def _viewer_file_role(file_ref: Mapping[str, Any]) -> str:
    return str(file_ref.get("role") or file_ref.get("file_role") or "").strip().lower()


def validate_viewer_file_endpoints(
    *,
    base_url: str,
    document_id: str,
    viewer_files: Sequence[Mapping[str, Any]],
    headers: Dict[str, str],
    checks: list[Dict[str, Any]],
    step_prefix: str,
) -> tuple[Dict[str, str], Dict[str, list[Dict[str, Any]]]]:
    """Validate /content for PDF files and /text for text files.

    Returns `(text_by_file_id, blocks_by_file_id)`.
    """
    text_by_file_id: Dict[str, str] = {}
    blocks_by_file_id: Dict[str, list[Dict[str, Any]]] = {}
    for file_ref in viewer_files:
        if str(file_ref.get("status") or "").strip().lower() != "ready":
            continue
        file_id = _viewer_file_id(file_ref)
        display_mode = str(file_ref.get("display_mode") or "").strip().lower()
        display_name = str(file_ref.get("display_name") or file_id)
        if display_mode in _PDF_DISPLAY_MODES:
            url = f"{base_url}/api/pdf-viewer/documents/{urllib.parse.quote(document_id)}/files/{urllib.parse.quote(file_id)}/content"
            pdf_headers = dict(headers)
            pdf_headers["Accept"] = "application/pdf"
            response, resp_headers = http_request_with_headers("GET", url, headers=pdf_headers, timeout=60.0)
            content_type = resp_headers.get("content-type", "")
            dev_smoke.require(
                response.status_code == 200,
                f"PDF viewer /content failed for {file_id} ({display_name}): {response.status_code}",
            )
            dev_smoke.require(
                "pdf" in content_type.lower(),
                f"PDF viewer /content returned non-PDF content-type {content_type!r} for {file_id}",
            )
            dev_smoke.require(
                len(response.body) > 0 and response.body.startswith(b"%PDF"),
                f"PDF viewer /content for {file_id} did not start with %PDF (size={len(response.body)})",
            )
            dev_smoke.append_check(
                checks,
                step=f"{step_prefix}_viewer_pdf_content:{file_id}",
                ok=True,
                status_code=response.status_code,
                payload={
                    "file_id": file_id,
                    "display_name": display_name,
                    "display_mode": display_mode,
                    "content_type": content_type,
                    "byte_count": len(response.body),
                },
            )
        elif display_mode == "text":
            url = f"{base_url}/api/pdf-viewer/documents/{urllib.parse.quote(document_id)}/files/{urllib.parse.quote(file_id)}/text"
            response = dev_smoke.http_request("GET", url, headers=headers, timeout=60.0)
            dev_smoke.require(
                response.status_code == 200 and isinstance(response.json_body, dict),
                f"Text viewer /text failed for {file_id} ({display_name}): {response.status_code} {response.text}",
            )
            blocks = response.json_body.get("blocks")
            dev_smoke.require(
                isinstance(blocks, list) and len(blocks) > 0,
                f"Text viewer /text returned empty blocks for {file_id} ({display_name}): {response.json_body}",
            )
            combined_text = "\n".join(
                str(block.get("text") or "")
                for block in blocks
                if isinstance(block, Mapping) and block.get("text")
            )
            text_by_file_id[file_id] = combined_text
            blocks_by_file_id[file_id] = [dict(b) for b in blocks if isinstance(b, Mapping)]
            dev_smoke.append_check(
                checks,
                step=f"{step_prefix}_viewer_text:{file_id}",
                ok=True,
                status_code=response.status_code,
                payload={
                    "file_id": file_id,
                    "display_name": display_name,
                    "display_mode": display_mode,
                    "block_count": len(blocks),
                    "text_chars": len(combined_text),
                },
            )
    return text_by_file_id, blocks_by_file_id


def fetch_all_document_chunks(
    *,
    base_url: str,
    document_id: str,
    headers: Dict[str, str],
    checks: list[Dict[str, Any]],
    step_name: str,
    page_size: int = DEFAULT_CHUNK_PAGE_SIZE,
    max_pages: int = DEFAULT_MAX_CHUNK_PAGES,
) -> tuple[list[Dict[str, Any]], int]:
    """Paginate GET /weaviate/documents/{id}/chunks and return (chunks, total_items)."""
    all_chunks: list[Dict[str, Any]] = []
    seen_indexes: set[int] = set()

    def _fetch_page(page_num: int) -> Dict[str, Any]:
        url = (
            f"{base_url}/weaviate/documents/{urllib.parse.quote(document_id)}/chunks"
            f"?page={page_num}&page_size={page_size}&include_metadata=true"
        )
        resp = dev_smoke.http_request("GET", url, headers=headers, timeout=45.0)
        dev_smoke.require(
            resp.status_code == 200 and isinstance(resp.json_body, dict),
            f"Unexpected chunks response (page {page_num}) for {document_id}: {resp.status_code} {resp.text}",
        )
        return resp.json_body

    first = _fetch_page(1)
    pagination = first.get("pagination") if isinstance(first.get("pagination"), Mapping) else {}
    total_items = int(pagination.get("total_items") or 0)
    total_pages = max(1, int(pagination.get("total_pages") or 1))
    dev_smoke.require(total_items > 0, f"Document {document_id} has total_items == 0 chunks")

    def _collect(page_payload: Mapping[str, Any]) -> None:
        for chunk in page_payload.get("chunks") or []:
            if not isinstance(chunk, Mapping):
                continue
            idx = _chunk_index(chunk, len(all_chunks))
            if idx in seen_indexes:
                continue
            seen_indexes.add(idx)
            all_chunks.append(dict(chunk))

    _collect(first)

    if total_pages <= max_pages:
        pages_to_fetch = list(range(2, total_pages + 1))
    else:
        # Fetch head pages AND tail pages so high chunk_index supplement chunks are always included.
        head_end = max(2, max_pages // 2)
        tail_start = max(head_end + 1, total_pages - (max_pages - head_end) + 1)
        pages_to_fetch = list(range(2, head_end + 1)) + list(range(tail_start, total_pages + 1))

    for page_num in pages_to_fetch:
        _collect(_fetch_page(page_num))

    all_chunks.sort(key=lambda c: _chunk_index(c, 0))
    dev_smoke.append_check(
        checks,
        step=step_name,
        ok=True,
        status_code=200,
        payload={
            "document_id": document_id,
            "total_items": total_items,
            "total_pages": total_pages,
            "fetched_chunks": len(all_chunks),
        },
    )
    return all_chunks, total_items


def fetch_main_source_markdown_best_effort(
    *,
    base_url: str,
    document_id: str,
    headers: Dict[str, str],
) -> str:
    response = dev_smoke.http_request(
        "GET",
        f"{base_url}/weaviate/documents/{urllib.parse.quote(document_id)}/download/source_markdown",
        headers=headers,
        timeout=60.0,
    )
    if response.status_code == 200 and response.text.strip():
        return response.text
    return ""


def _extract_document_tool_names(events: Iterable[Mapping[str, Any]]) -> list[str]:
    tool_names: list[str] = []
    seen: set[str] = set()
    for event in events:
        event_type = str(event.get("type") or "").strip().upper()
        candidates: list[Any] = [
            dev_smoke.event_field(dict(event), "tool_name", ""),
            dev_smoke.event_field(dict(event), "toolName", ""),
            dev_smoke.event_field(dict(event), "name", ""),
        ]
        details = event.get("details")
        if isinstance(details, Mapping):
            candidates.extend(
                [
                    details.get("tool_name"),
                    details.get("toolName"),
                    details.get("name"),
                ]
            )
        if event_type in {"TOOL_START", "TOOL_COMPLETE", "TOOL_CALL", "TOOL_RESULT"} or any(
            str(c or "").strip() in _DOCUMENT_TOOL_NAMES for c in candidates
        ):
            for candidate in candidates:
                name = str(candidate or "").strip()
                if name and name in _DOCUMENT_TOOL_NAMES and name not in seen:
                    seen.add(name)
                    tool_names.append(name)
    return tool_names


def _extract_quoted_file_ids_from_events(events: Iterable[Mapping[str, Any]]) -> list[str]:
    file_ids: list[str] = []
    seen: set[str] = set()
    for event in events:
        records = event.get("evidence_records")
        if not records and isinstance(event.get("details"), Mapping):
            records = event["details"].get("evidence_records")
        if not isinstance(records, list):
            continue
        for rec in records:
            if not isinstance(rec, Mapping):
                continue
            fid = str(rec.get("file_id") or "").strip()
            if fid and fid not in seen:
                seen.add(fid)
                file_ids.append(fid)
    return file_ids


def ask_streaming_chat_about_supplement(
    *,
    base_url: str,
    headers: Dict[str, str],
    session_id: str,
    probe: SupplementProbe,
    chat_timeout_seconds: float,
    checks: list[Dict[str, Any]],
) -> Dict[str, Any]:
    message = (
        f"Search and read the attached supplemental file '{probe.display_name}' "
        f"(around {probe.context_clue}). "
        "Find the exact verbatim token or item that belongs in place of [TARGET_ITEM] in that "
        "supplemental passage, quote that exact verbatim token in your response, and confirm "
        "which supplemental file you read it from."
    )
    request_headers = dict(headers)
    request_headers["Accept"] = "text/event-stream"
    response = dev_smoke.http_request(
        "POST",
        f"{base_url}/api/chat/stream",
        headers=request_headers,
        json_body={"message": message, "session_id": session_id},
        timeout=chat_timeout_seconds,
    )
    dev_smoke.require(
        response.status_code == 200,
        f"Unexpected chat stream response: {response.status_code} {response.text}",
    )
    events = dev_smoke.parse_sse_events(response.text)
    dev_smoke.require(bool(events), "Streaming chat returned no SSE events")
    event_types = [str(event.get("type", "")) for event in events]
    dev_smoke.require("RUN_STARTED" in event_types, f"Missing RUN_STARTED in chat stream: {event_types}")
    dev_smoke.require(
        "RUN_FINISHED" in event_types or "turn_completed" in event_types,
        f"Missing terminal event in chat stream: {event_types}",
    )

    fatal_errors = dev_smoke.collect_fatal_error_events(events)
    dev_smoke.require(not fatal_errors, f"Streaming chat emitted fatal errors: {fatal_errors}")

    has_grounding = dev_smoke.has_grounding_evidence_event(events)
    doc_tools_used = _extract_document_tool_names(events)
    dev_smoke.require(
        has_grounding or bool(doc_tools_used),
        f"Streaming chat showed neither grounding evidence nor document tool usage: {event_types}",
    )

    run_started = next(event for event in events if event.get("type") == "RUN_STARTED")
    trace_id = str(dev_smoke.event_field(run_started, "trace_id")).strip()
    dev_smoke.require(bool(trace_id), f"Streaming chat RUN_STARTED missing trace_id: {run_started}")

    run_finished = next((event for event in events if event.get("type") == "RUN_FINISHED"), None)
    answer = str(dev_smoke.event_field(run_finished, "response")).strip() if run_finished else ""
    if not answer:
        answer = dev_smoke.collect_text_message_content(events)

    dev_smoke.require_chat_answer_ok(
        answer,
        context="Supplemental streaming chat response",
        raw_details=run_finished or {"event_types": event_types},
    )
    dev_smoke.require(
        probe.probe_term.lower() in answer.lower(),
        (
            f"Streaming chat answer did not contain supplemental-only probe {probe.probe_term!r} "
            f"from {probe.display_name!r}. Answer preview: {answer[:600]!r}"
        ),
    )

    quoted_file_ids = _extract_quoted_file_ids_from_events(events)
    summary = {
        "session_id": session_id,
        "trace_id": trace_id,
        "model": str(dev_smoke.event_field(run_started, "model")).strip(),
        "probe_file_id": probe.file_id,
        "probe_display_name": probe.display_name,
        "probe_term": probe.probe_term,
        "has_grounding_evidence_event": has_grounding,
        "document_tools_used": doc_tools_used,
        "quoted_file_ids": quoted_file_ids,
        "event_types_count": len(event_types),
        "response_preview": answer[:500],
    }
    dev_smoke.append_check(
        checks,
        step="stage3_chat_supplement_stream",
        ok=True,
        status_code=response.status_code,
        payload=summary,
    )
    return summary


_FLOW_STEP_GOAL_SAFE_MAX_CHARS = 450
_FLOW_TASK_INSTRUCTIONS_SAFE_MAX_CHARS = 4500


def _truncate_for_limit(text: str, max_chars: int) -> str:
    cleaned = _normalize_whitespace(text)
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(1, max_chars - 3)].rstrip() + "..."


def build_supplement_flow_definition(
    *,
    probe: Optional[SupplementProbe] = None,
    filename_stem: str = "supplemental_smoke_result",
) -> Dict[str, Any]:
    """Build a pdf_extraction -> json_formatter flow definition targeting supplemental files.

    When `probe` is provided (Stage 4 single-document flow), targets that specific
    supplement file and context clue. When `probe` is None (Stage 5 multi-document
    batch flow), instructs the extractor to read each paper's attached supplemental
    file and extract one evidence-backed item from it.
    """
    if probe is not None:
        short_name = _truncate_for_limit(probe.display_name, 80)
        short_clue = _truncate_for_limit(probe.context_clue, 140)
        task_instructions = _truncate_for_limit(
            (
                f"Read the attached supplemental file '{probe.display_name}' "
                f"(around {probe.context_clue}). "
                "Identify the exact verbatim token or item belonging at [TARGET_ITEM] in that "
                "supplemental passage. Call record_evidence on the sentence in that supplemental "
                "file containing that exact item, stage exactly ONE generic object whose label "
                "includes that exact verbatim token and references the returned evidence_record_id, "
                "and save the canonical JSON output file."
            ),
            _FLOW_TASK_INSTRUCTIONS_SAFE_MAX_CHARS,
        )
        step_goal = _truncate_for_limit(
            (
                f"Read supplemental file '{short_name}' ({short_clue}). "
                "Record verified evidence from that supplemental file for [TARGET_ITEM], "
                "stage one object whose label includes that verbatim token, and finalize."
            ),
            _FLOW_STEP_GOAL_SAFE_MAX_CHARS,
        )
    else:
        task_instructions = (
            "For this supplemental-files batch smoke, inspect the paper's attached supplemental "
            "file (NOT only the main manuscript). Read a passage from the attached supplemental "
            "file, call record_evidence for one verbatim supporting quote directly from that "
            "supplemental file, stage exactly ONE canonical object whose label names the "
            "supplemental file or a concrete item/heading found inside that supplemental file "
            "and retains the returned evidence_record_id, then save one JSON file."
        )
        step_goal = _truncate_for_limit(
            (
                "Read the paper's attached supplemental file from the paper outline (not only "
                "the main manuscript), call record_evidence for one verbatim quote from that "
                "supplemental file, stage one canonical object from that supplement with its "
                "evidence_record_id, and finalize."
            ),
            _FLOW_STEP_GOAL_SAFE_MAX_CHARS,
        )

    json_step_goal = _truncate_for_limit(
        (
            f"Save exactly one JSON downloadable file named {filename_stem} built "
            "from the canonical extraction object rows. Include each retained "
            "object's label and its evidence_record_ids."
        ),
        _FLOW_STEP_GOAL_SAFE_MAX_CHARS,
    )

    return {
        "version": "1.1",
        "entry_node_id": "task_input_1",
        "nodes": [
            {
                "id": "task_input_1",
                "type": "task_input",
                "position": {"x": 0, "y": 0},
                "data": {
                    "agent_id": "task_input",
                    "agent_display_name": "Initial Instructions",
                    "task_instructions": task_instructions,
                    "output_key": "task_input_text",
                },
            },
            {
                "id": "pdf_1",
                "type": "agent",
                "position": {"x": 280, "y": 0},
                "data": {
                    "agent_id": "pdf_extraction",
                    "agent_display_name": "PDF Specialist",
                    "output_key": "pdf_findings",
                    "step_goal": step_goal,
                },
            },
            {
                "id": "json_1",
                "type": "output",
                "position": {"x": 560, "y": 0},
                "data": {
                    "agent_id": "json_formatter",
                    "agent_display_name": "JSON Formatter",
                    "output_key": "final_output",
                    "custom_instructions": (
                        "Use the JSON save-file tool path. Create exactly one downloadable JSON "
                        "file from the runtime projection plan over the canonical extraction "
                        "objects, do not ask the previous specialist to rewrite data, and do "
                        "not include extra prose or alternate rows."
                    ),
                    "step_goal": json_step_goal,
                    "projection_plan": {
                        "format": "json",
                        "row_source": "object",
                        "json_shape": "rows",
                        "filters": [
                            {
                                "field_ref": "object.evidence_record_ids",
                                "op": "is_not_empty",
                            }
                        ],
                        "columns": [
                            {
                                "key": "item",
                                "header": "Item",
                                "field_ref": "object.label",
                            },
                            {
                                "key": "evidence_record_ids",
                                "header": "Evidence Record IDs",
                                "field_ref": "object.evidence_record_ids",
                            },
                        ],
                    },
                },
            },
        ],
        "edges": [
            {"id": "edge_1", "source": "task_input_1", "target": "pdf_1"},
            {
                "id": "edge_2",
                "source": "pdf_1",
                "target": "json_1",
                "role": "output_attachment",
            },
        ],
    }


def _collect_exported_evidence_details(
    evidence_export: Mapping[str, Any],
) -> tuple[list[str], list[str]]:
    """Extract unique (file_ids, verified_quotes) from a flow evidence JSON export."""
    file_ids: list[str] = []
    seen_fids: set[str] = set()
    quotes: list[str] = []
    for step in evidence_export.get("steps") or []:
        if not isinstance(step, Mapping):
            continue
        for rec in step.get("evidence_records") or []:
            if not isinstance(rec, Mapping):
                continue
            fid = str(rec.get("file_id") or "").strip()
            if fid and fid not in seen_fids:
                seen_fids.add(fid)
                file_ids.append(fid)
            quote = str(rec.get("verified_quote") or rec.get("quote") or "").strip()
            if quote:
                quotes.append(quote)
    return file_ids, quotes


def execute_supplement_flow(
    *,
    base_url: str,
    headers: Dict[str, str],
    flow_id: str,
    document_id: str,
    probe: SupplementProbe,
    supplement_file_ids: Sequence[str],
    flow_timeout_seconds: float,
    checks: list[Dict[str, Any]],
) -> Dict[str, Any]:
    user_query = (
        f"Read the attached supplemental file '{probe.display_name}' around "
        f"{probe.context_clue}, extract the exact verbatim item at [TARGET_ITEM] with verified "
        "evidence from that supplemental file, and save it to JSON."
    )
    session_id = f"supplemental-smoke-flow-{uuid4().hex[:8]}"
    response = dev_smoke.http_request(
        "POST",
        f"{base_url}/api/chat/execute-flow",
        headers=headers,
        json_body={
            "flow_id": flow_id,
            "session_id": session_id,
            "document_id": document_id,
            "user_query": user_query,
        },
        timeout=flow_timeout_seconds,
    )
    dev_smoke.require(
        response.status_code == 200,
        f"Unexpected execute-flow response: {response.status_code} {response.text}",
    )

    events = dev_smoke.parse_sse_events(response.text)
    dev_smoke.require(bool(events), "Flow execution returned no SSE events")
    event_types = [str(event.get("type", "")) for event in events]
    dev_smoke.require("FLOW_STARTED" in event_types, f"Missing FLOW_STARTED in flow events: {event_types}")
    dev_smoke.require("RUN_STARTED" in event_types, f"Missing RUN_STARTED in flow events: {event_types}")
    dev_smoke.require("FLOW_FINISHED" in event_types, f"Missing FLOW_FINISHED in flow events: {event_types}")

    fatal_errors = dev_smoke.collect_fatal_error_events(events)
    dev_smoke.require(not fatal_errors, f"Flow execution emitted fatal errors: {fatal_errors}")

    flow_finished = next(event for event in events if event.get("type") == "FLOW_FINISHED")
    finished_data = flow_finished.get("data") if isinstance(flow_finished.get("data"), Mapping) else flow_finished
    dev_smoke.require(
        isinstance(finished_data, Mapping) and finished_data.get("status") == "completed",
        f"Flow did not complete successfully: {flow_finished}",
    )
    flow_run_id = str(finished_data.get("flow_run_id") or "").strip()
    dev_smoke.require(bool(flow_run_id), f"Flow completion missing flow_run_id: {flow_finished}")
    total_evidence_records = int(finished_data.get("total_evidence_records") or 0)
    dev_smoke.require(total_evidence_records > 0, f"Flow completed with 0 evidence records: {flow_finished}")

    visible_output = dev_smoke.collect_text_message_content(events)

    # Download any JSON output announced via FILE_READY.
    downloaded_json_payloads: list[Any] = []
    file_ready_events = [event for event in events if event.get("type") == "FILE_READY"]
    for file_event in file_ready_events:
        details = file_event.get("details") if isinstance(file_event.get("details"), Mapping) else file_event
        download_url = str(details.get("download_url") or "").strip()
        if not download_url:
            file_output_id = str(details.get("file_id") or "").strip()
            if file_output_id:
                download_url = f"/api/files/{file_output_id}/download"
        if not download_url:
            continue
        full_url = download_url if download_url.startswith("http") else f"{base_url}{download_url}"
        dl_resp = dev_smoke.http_request("GET", full_url, headers=headers, timeout=60.0)
        dev_smoke.require(
            dl_resp.status_code == 200 and dl_resp.json_body is not None,
            f"Failed downloading flow JSON output {full_url}: {dl_resp.status_code} {dl_resp.text[:300]}",
        )
        downloaded_json_payloads.append(dl_resp.json_body)

    # Export persisted flow evidence JSON to verify supplemental file_id & quotes.
    evidence_export = dev_smoke.export_flow_evidence_json(
        base_url=base_url,
        headers=headers,
        flow_run_id=flow_run_id,
        checks=checks,
    )
    exported_file_ids, exported_quotes = _collect_exported_evidence_details(evidence_export)
    sse_file_ids = _extract_quoted_file_ids_from_events(events)
    all_quoted_file_ids = list(dict.fromkeys([*exported_file_ids, *sse_file_ids]))

    supp_id_set = {fid for fid in supplement_file_ids if fid}
    quoted_supplement_ids = [fid for fid in all_quoted_file_ids if fid in supp_id_set]
    dev_smoke.require(
        bool(quoted_supplement_ids),
        (
            f"Flow evidence did not record any supplemental file_id as quoted/read. "
            f"Expected one of {sorted(supp_id_set)!r}, got {all_quoted_file_ids!r}."
        ),
    )

    combined_output_blob = "\n".join(
        [
            visible_output,
            json.dumps(downloaded_json_payloads, sort_keys=True),
            *exported_quotes,
        ]
    ).lower()
    dev_smoke.require(
        probe.probe_term.lower() in combined_output_blob,
        (
            f"Flow output/JSON/evidence did not contain supplemental-only probe "
            f"{probe.probe_term!r} from {probe.display_name!r}."
        ),
    )

    summary = {
        "session_id": session_id,
        "flow_id": flow_id,
        "flow_run_id": flow_run_id,
        "probe_file_id": probe.file_id,
        "probe_display_name": probe.display_name,
        "probe_term": probe.probe_term,
        "total_evidence_records": total_evidence_records,
        "file_ready_count": len(file_ready_events),
        "downloaded_json_count": len(downloaded_json_payloads),
        "quoted_file_ids": all_quoted_file_ids,
        "quoted_supplement_file_ids": quoted_supplement_ids,
        "visible_output_preview": visible_output[:500],
    }
    dev_smoke.append_check(
        checks,
        step="stage4_execute_supplement_flow",
        ok=True,
        status_code=response.status_code,
        payload=summary,
    )
    return summary


def _cancel_active_pdf_jobs_best_effort(
    *,
    base_url: str,
    document_id: str,
    headers: Dict[str, str],
) -> list[str]:
    cancelled: list[str] = []
    jobs_url = f"{base_url}/weaviate/pdf-jobs?{urllib.parse.urlencode({'document_id': document_id, 'limit': 20})}"
    try:
        resp = dev_smoke.http_request("GET", jobs_url, headers=headers, timeout=20.0)
        if resp.status_code != 200 or not isinstance(resp.json_body, dict):
            return cancelled
        for job in resp.json_body.get("jobs") or []:
            if not isinstance(job, Mapping):
                continue
            jid = str(job.get("job_id") or "").strip()
            status = str(job.get("status") or "").strip().lower()
            if jid and status in {"pending", "running"}:
                cancel_resp = dev_smoke.http_request(
                    "POST",
                    f"{base_url}/weaviate/pdf-jobs/{urllib.parse.quote(jid)}/cancel",
                    headers=headers,
                    timeout=20.0,
                )
                if cancel_resp.status_code in {200, 202}:
                    cancelled.append(jid)
    except Exception:
        return cancelled
    return cancelled


def cleanup_document_with_retry(
    *,
    base_url: str,
    document_id: str,
    headers: Dict[str, str],
    checks: list[Dict[str, Any]],
    max_attempts: int = DEFAULT_CLEANUP_DELETE_MAX_ATTEMPTS,
    retry_delay_seconds: float = DEFAULT_CLEANUP_DELETE_RETRY_DELAY_SECONDS,
    step_name: Optional[str] = None,
) -> dev_smoke.Response:
    """DELETE /weaviate/documents/{document_id}, retrying briefly on 409 Conflict."""
    attempts = max(1, int(max_attempts))
    cancelled_jobs: list[str] = []
    last_response: Optional[dev_smoke.Response] = None

    for attempt in range(1, attempts + 1):
        response = dev_smoke.http_request(
            "DELETE",
            f"{base_url}/weaviate/documents/{urllib.parse.quote(document_id)}",
            headers=headers,
            timeout=45.0,
        )
        last_response = response
        if response.status_code != 409 or attempt == attempts:
            break
        cancelled_jobs.extend(
            _cancel_active_pdf_jobs_best_effort(
                base_url=base_url,
                document_id=document_id,
                headers=headers,
            )
        )
        if retry_delay_seconds > 0:
            time.sleep(retry_delay_seconds)

    assert last_response is not None
    dev_smoke.append_check(
        checks,
        step=step_name or f"cleanup_document:{document_id}",
        ok=last_response.status_code in {200, 404},
        status_code=last_response.status_code,
        payload={
            "document_id": document_id,
            "attempts": attempt,
            "cancelled_jobs": list(dict.fromkeys(cancelled_jobs)),
            "response": (
                last_response.json_body
                if last_response.json_body is not None
                else last_response.text
            ),
        },
    )
    return last_response


def cleanup_chat_session(
    *,
    base_url: str,
    session_id: str,
    headers: Dict[str, str],
    checks: list[Dict[str, Any]],
) -> None:
    response = dev_smoke.http_request(
        "DELETE",
        f"{base_url}/api/chat/session/{urllib.parse.quote(session_id)}",
        headers=headers,
        timeout=30.0,
    )
    dev_smoke.append_check(
        checks,
        step=f"cleanup_chat_session:{session_id}",
        ok=response.status_code in {200, 204, 404},
        status_code=response.status_code,
        payload=response.json_body if response.json_body is not None else response.text,
    )


def compute_scope_limitations(args: argparse.Namespace) -> list[str]:
    limitations: list[str] = []
    for name, skipped in (
        ("chat", args.skip_chat),
        ("flow", args.skip_flow),
        ("batch", args.skip_batch),
        ("remove", args.skip_remove),
        ("cleanup_keep_artifacts", args.keep_artifacts),
    ):
        if skipped:
            limitations.append(name)
    return limitations


def _collect_secrets_to_redact(args: argparse.Namespace, auth_context: Optional[dev_smoke.AuthContext]) -> list[str]:
    secrets: list[str] = []
    for attr in ("curator_password", "curator_id_token", "client_secret"):
        val = str(getattr(args, attr, "") or "").strip()
        if val:
            secrets.append(val)
    if auth_context is not None:
        cookie = str(auth_context.headers.get("Cookie") or "").strip()
        if cookie:
            secrets.append(cookie)
            if "=" in cookie:
                secrets.append(cookie.split("=", 1)[1].strip())
        api_key = str(auth_context.headers.get("X-API-Key") or "").strip()
        if api_key:
            secrets.append(api_key)
    return secrets


def run(args: argparse.Namespace) -> Dict[str, Any]:
    base_url = args.base_url.rstrip("/")
    env_file = Path(args.env_file).expanduser()

    # Ensure dev_release_smoke.resolve_auth_context sees the expected Namespace attributes.
    if not hasattr(args, "api_key"):
        args.api_key = None
    if not hasattr(args, "allow_dev_mode_fallback"):
        args.allow_dev_mode_fallback = False

    auth_context = dev_smoke.resolve_auth_context(args, env_file)
    secrets_to_redact = _collect_secrets_to_redact(args, auth_context)
    scope_limitations = compute_scope_limitations(args)

    evidence: Dict[str, Any] = {
        "timestamp_utc": dev_smoke._now_iso(),  # noqa: SLF001
        "smoke_name": "supplemental_files_live_smoke",
        "manual_only_paid_smoke": True,
        "base_url": base_url,
        "env_file": str(env_file),
        "primary_identifier": args.primary_identifier,
        "secondary_identifier": args.secondary_identifier,
        "flow_model": args.flow_model,
        "auth": auth_context.evidence,
        "run_scope": "full" if not scope_limitations else "partial",
        "skipped_stages": scope_limitations,
        "checks": [],
        "resources": {
            "primary_document_id": None,
            "secondary_document_id": None,
            "primary_import_job_id": None,
            "primary_supplement_child_job_id": None,
            "primary_attach_job_id": None,
            "secondary_import_job_id": None,
            "secondary_supplement_child_job_id": None,
            "initial_supplement": None,
            "attach_supplement": None,
            "secondary_supplement": None,
            "chat_session_id": None,
            "flow_id": None,
            "flow_run_id": None,
            "batch_flow_id": None,
            "batch_id": None,
            "custom_agent_id": None,
        },
        "stages": {
            "stage0_preflight": {},
            "stage1_import_and_attach": {},
            "stage2_viewer_chunks_and_probes": {},
            "stage3_chat": {"skipped": bool(args.skip_chat)},
            "stage4_flow": {"skipped": bool(args.skip_flow)},
            "stage5_batch": {"skipped": bool(args.skip_batch)},
            "stage6_remove": {"skipped": bool(args.skip_remove)},
        },
        "cleanup": {
            "keep_artifacts": bool(args.keep_artifacts),
        },
    }

    checks: list[Dict[str, Any]] = evidence["checks"]
    headers = auth_context.headers

    created_documents: list[str] = []
    created_chat_sessions: list[str] = []
    loaded_document = False
    flow_id: Optional[str] = None
    batch_flow_id: Optional[str] = None
    custom_agent_id: Optional[str] = None
    batch_id: Optional[str] = None

    try:
        # ------------------------------------------------------------------
        # Stage 0: Preflight (health + auth)
        # ------------------------------------------------------------------
        print_step("Stage 0: Checking /weaviate/health and /api/users/me")
        health_payload = check_weaviate_health(base_url=base_url, headers=headers, checks=checks)
        current_user = dev_smoke.check_current_user(
            base_url=base_url,
            headers=headers,
            checks=checks,
            expected_auth_sub=auth_context.expected_auth_sub,
            expected_email=auth_context.expected_email,
            expected_auth_mode=auth_context.mode,
            expected_provider_groups=auth_context.expected_provider_groups,
        )
        evidence["stages"]["stage0_preflight"] = {
            "weaviate_health": health_payload.get("checks"),
            "current_user_auth_sub": current_user.get("auth_sub"),
            "current_user_email": current_user.get("email"),
        }

        # ------------------------------------------------------------------
        # Stage 1: Discovery, Import with Initial Supplement, Post-Import Attach
        # ------------------------------------------------------------------
        print_step(f"Stage 1: Discovering source files for {args.primary_identifier}")
        primary_listing = list_source_files_by_identifier(
            base_url=base_url,
            identifier=args.primary_identifier,
            headers=headers,
            delete_existing=args.delete_existing_documents,
            checks=checks,
            step_prefix="stage1_primary",
        )
        initial_supp, attach_supp = select_primary_supplements(primary_listing)
        evidence["resources"]["initial_supplement"] = {
            "provider_file_id": initial_supp["provider_file_id"],
            "display_name": initial_supp.get("display_name"),
            "format": initial_supp.get("format"),
        }
        evidence["resources"]["attach_supplement"] = {
            "provider_file_id": attach_supp["provider_file_id"],
            "display_name": attach_supp.get("display_name"),
            "format": attach_supp.get("format"),
        }

        print_step(
            f"Stage 1: Importing {args.primary_identifier} with initial supplement "
            f"{initial_supp.get('display_name')} ({initial_supp.get('format')})"
        )
        primary_doc_id, import_job_id, _ = import_paper_with_supplement(
            base_url=base_url,
            identifier=args.primary_identifier,
            supplement=initial_supp,
            headers=headers,
            checks=checks,
            step_name="stage1_primary_import_queued",
        )
        created_documents.append(primary_doc_id)
        evidence["resources"]["primary_document_id"] = primary_doc_id
        evidence["resources"]["primary_import_job_id"] = import_job_id

        print_step(
            f"Stage 1: Polling import job {import_job_id} and handed-off supplement stage until finished"
        )
        _, primary_supp_child_job_id, primary_supp_file_ids = wait_for_import_and_initial_supplements(
            base_url=base_url,
            document_id=primary_doc_id,
            import_job_id=import_job_id,
            expected_provider_file_ids=[str(initial_supp["provider_file_id"])],
            headers=headers,
            timeout_seconds=args.import_timeout_seconds,
            poll_interval_seconds=args.poll_interval_seconds,
            checks=checks,
            step_prefix="stage1_primary",
        )
        evidence["resources"]["primary_supplement_child_job_id"] = primary_supp_child_job_id
        initial_supp_file_id = primary_supp_file_ids[str(initial_supp["provider_file_id"])]

        primary_status_after_import = dev_smoke.wait_for_processing_complete(
            base_url=base_url,
            document_id=primary_doc_id,
            headers=headers,
            processing_timeout_seconds=args.import_timeout_seconds,
            poll_interval_seconds=args.poll_interval_seconds,
            checks=checks,
            step_name="stage1_primary_status_completed",
        )
        chunk_count_before_attach = int(primary_status_after_import.get("chunk_count") or 0)
        dev_smoke.require(
            chunk_count_before_attach > 0,
            f"Primary document reported chunk_count <= 0 after import: {primary_status_after_import}",
        )

        # Verify source-files marks initial_supp in_this_paper=True and attach_supp in_this_paper=False.
        source_files_before = fetch_paper_source_files(
            base_url=base_url,
            document_id=primary_doc_id,
            headers=headers,
            checks=checks,
            step_name="stage1_source_files_before_attach",
        )
        by_pid_before = {
            str(f.get("provider_file_id") or ""): f
            for f in source_files_before.get("files") or []
            if isinstance(f, Mapping)
        }
        dev_smoke.require(
            (by_pid_before.get(str(initial_supp["provider_file_id"])) or {}).get("in_this_paper") is True,
            f"Initial supplement not marked in_this_paper=True before attach: {by_pid_before}",
        )
        attach_before = by_pid_before.get(str(attach_supp["provider_file_id"])) or {}
        dev_smoke.require(
            attach_before.get("in_this_paper") is False and attach_before.get("tickable") is True,
            f"Attach supplement expected in_this_paper=False and tickable=True before attach: {attach_before}",
        )

        # Also capture exact high-water chunk_index before attaching so partitioning is exact.
        pre_attach_chunks, pre_attach_total = fetch_all_document_chunks(
            base_url=base_url,
            document_id=primary_doc_id,
            headers=headers,
            checks=checks,
            step_name="stage1_chunks_before_attach",
        )
        chunk_boundary_before_attach = (
            max(_chunk_index(c, 0) for c in pre_attach_chunks) + 1
            if pre_attach_chunks
            else pre_attach_total
        )

        print_step(
            f"Stage 1: Attaching post-import supplement "
            f"{attach_supp.get('display_name')} ({attach_supp.get('format')})"
        )
        attach_job_id = attach_supplement_to_paper(
            base_url=base_url,
            document_id=primary_doc_id,
            supplement=attach_before,
            headers=headers,
            checks=checks,
            step_name="stage1_attach_supplement_queued",
        )
        evidence["resources"]["primary_attach_job_id"] = attach_job_id

        attach_job = wait_for_pdf_job_terminal(
            base_url=base_url,
            job_id=attach_job_id,
            headers=headers,
            timeout_seconds=args.import_timeout_seconds,
            poll_interval_seconds=args.poll_interval_seconds,
            expected_added_provider_file_ids=[str(attach_supp["provider_file_id"])],
            checks=checks,
            step_name="stage1_attach_supplement_job_completed",
        )
        attach_supp_entry = next(
            entry
            for entry in (attach_job.get("metadata") or {}).get("supplements") or []
            if isinstance(entry, Mapping)
            and str(entry.get("provider_file_id") or "") == str(attach_supp["provider_file_id"])
        )
        attach_supp_file_id = str(attach_supp_entry["file_id"]).strip()

        source_files_after = fetch_paper_source_files(
            base_url=base_url,
            document_id=primary_doc_id,
            headers=headers,
            checks=checks,
            step_name="stage1_source_files_after_attach",
        )
        by_pid_after = {
            str(f.get("provider_file_id") or ""): f
            for f in source_files_after.get("files") or []
            if isinstance(f, Mapping)
        }
        dev_smoke.require(
            (by_pid_after.get(str(attach_supp["provider_file_id"])) or {}).get("in_this_paper") is True,
            f"Attach supplement not marked in_this_paper=True after attach: {by_pid_after}",
        )

        evidence["stages"]["stage1_import_and_attach"] = {
            "primary_document_id": primary_doc_id,
            "initial_supplement_file_id": initial_supp_file_id,
            "attach_supplement_file_id": attach_supp_file_id,
            "chunk_boundary_before_attach": chunk_boundary_before_attach,
        }

        # ------------------------------------------------------------------
        # Stage 2: Viewer & Chunk Validation + Dynamic Supplemental-Only Probes
        # ------------------------------------------------------------------
        print_step("Stage 2: Validating viewer files (/files, /content, /text) and chunks")
        viewer_files = fetch_viewer_files(
            base_url=base_url,
            document_id=primary_doc_id,
            headers=headers,
            checks=checks,
            step_name="stage2_viewer_files",
        )
        ready_viewer_files = [
            f for f in viewer_files if str(f.get("status") or "").strip().lower() == "ready"
        ]
        main_viewer_files = [f for f in ready_viewer_files if _viewer_file_role(f) == "main"]
        supp_viewer_files = [f for f in ready_viewer_files if _viewer_file_role(f) == "supplement"]
        dev_smoke.require(
            len(ready_viewer_files) >= 3 and len(main_viewer_files) == 1 and len(supp_viewer_files) >= 2,
            (
                "Expected >= 3 ready viewer files (1 main + >= 2 supplements), "
                f"got {len(ready_viewer_files)} ready ({len(main_viewer_files)} main, "
                f"{len(supp_viewer_files)} supplements): {ready_viewer_files}"
            ),
        )

        viewer_by_id = {_viewer_file_id(f): f for f in ready_viewer_files}
        main_file_id = _viewer_file_id(main_viewer_files[0])
        dev_smoke.require(
            initial_supp_file_id in viewer_by_id and attach_supp_file_id in viewer_by_id,
            (
                f"Expected both initial ({initial_supp_file_id}) and attach ({attach_supp_file_id}) "
                f"supplements in ready viewer files: {sorted(viewer_by_id)}"
            ),
        )

        text_by_file_id, blocks_by_file_id = validate_viewer_file_endpoints(
            base_url=base_url,
            document_id=primary_doc_id,
            viewer_files=ready_viewer_files,
            headers=headers,
            checks=checks,
            step_prefix="stage2_primary",
        )

        primary_main_markdown = fetch_main_source_markdown_best_effort(
            base_url=base_url,
            document_id=primary_doc_id,
            headers=headers,
        )
        primary_chunks, primary_total_chunks = fetch_all_document_chunks(
            base_url=base_url,
            document_id=primary_doc_id,
            headers=headers,
            checks=checks,
            step_name="stage2_primary_chunks_after_attach",
        )
        dev_smoke.require(
            primary_total_chunks > pre_attach_total,
            (
                f"Expected total chunk count to increase after attaching second supplement: "
                f"before={pre_attach_total}, after={primary_total_chunks}"
            ),
        )

        before_chunk_ids = {
            str(c.get("id") or "").strip() for c in pre_attach_chunks if str(c.get("id") or "").strip()
        }
        grouped_primary_chunks = partition_chunks_by_file(
            primary_chunks,
            main_file_id=main_file_id,
            initial_supplement_file_id=initial_supp_file_id,
            attach_supplement_file_id=attach_supp_file_id,
            chunk_count_before_attach=chunk_boundary_before_attach,
            before_chunk_ids=before_chunk_ids,
            main_source_markdown=primary_main_markdown,
            text_by_file_id=text_by_file_id,
        )
        main_chunks = grouped_primary_chunks[main_file_id]
        initial_supp_chunks = grouped_primary_chunks[initial_supp_file_id]
        attach_supp_chunks = grouped_primary_chunks[attach_supp_file_id]
        chunks_have_explicit_file_ids = bool(primary_chunks) and all(
            _chunk_explicit_file_id(chunk) is not None for chunk in primary_chunks
        )

        dev_smoke.require(
            len(pre_attach_chunks) > 0 and len(main_chunks) > 0,
            "Expected main paper chunks > 0",
        )
        dev_smoke.require(
            len(attach_supp_chunks) > 0,
            f"Expected attach supplement ({attach_supp_file_id}) chunks > 0",
        )
        if chunks_have_explicit_file_ids or initial_supp_file_id in text_by_file_id:
            dev_smoke.require(
                len(initial_supp_chunks) > 0,
                f"Expected initial supplement ({initial_supp_file_id}) chunks > 0",
            )

        # Primary probe: compare attached supplement chunks against ALL pre-attach
        # chunks + main source markdown so the probe is 100% guaranteed to exist
        # ONLY in the attached supplement (nowhere in main paper or initial supplement).
        pre_attach_all_text = "\n".join(
            [primary_main_markdown, *(_chunk_content(c) for c in pre_attach_chunks)]
        )
        attach_probe = _select_probe_with_viewer_text_fallback(
            supplement_file=viewer_by_id[attach_supp_file_id],
            supplement_chunks=attach_supp_chunks,
            main_text=pre_attach_all_text,
            viewer_blocks=blocks_by_file_id.get(attach_supp_file_id),
            all_document_chunks=primary_chunks,
        )

        combined_main_text = "\n".join(
            [primary_main_markdown, *(_chunk_content(c) for c in main_chunks)]
        )
        attach_supp_text = "\n".join(_chunk_content(c) for c in attach_supp_chunks)
        initial_probe = _select_probe_with_viewer_text_fallback(
            supplement_file=viewer_by_id[initial_supp_file_id],
            supplement_chunks=initial_supp_chunks,
            main_text=combined_main_text,
            other_files_text=attach_supp_text,
            viewer_blocks=blocks_by_file_id.get(initial_supp_file_id),
            all_document_chunks=primary_chunks,
        )
        dev_smoke.require(
            attach_probe is not None or initial_probe is not None,
            "Could not extract a supplemental-only probe term from either primary supplement",
        )

        # Prefer the 100%-guaranteed attached-supplement probe for Stages 3 & 4
        # (falling back to initial_probe only if attach_probe could not be extracted).
        chat_probe = attach_probe or initial_probe
        flow_probe = attach_probe or initial_probe
        assert chat_probe is not None and flow_probe is not None

        evidence["stages"]["stage2_viewer_chunks_and_probes"] = {
            "ready_file_count": len(ready_viewer_files),
            "chunk_counts": {
                "total": primary_total_chunks,
                "pre_attach": len(pre_attach_chunks),
                "main": len(main_chunks),
                "initial_supplement": len(initial_supp_chunks),
                "initial_supplement_chunk_count_heuristic": len(initial_supp_chunks),
                "attach_supplement": len(attach_supp_chunks),
            },
            "initial_supplement_probe": asdict(initial_probe) if initial_probe else None,
            "attach_supplement_probe": asdict(attach_probe) if attach_probe else None,
        }

        # ------------------------------------------------------------------
        # Stage 3: Streaming Chat Grounded in Supplemental File
        # ------------------------------------------------------------------
        if not args.skip_chat:
            print_step(
                f"Stage 3: Running streaming chat against supplemental '{chat_probe.display_name}' "
                f"(probe={chat_probe.probe_term!r})"
            )
            dev_smoke.load_document_into_chat(
                base_url=base_url,
                document_id=primary_doc_id,
                headers=headers,
                checks=checks,
                step_name="stage3_chat_document_load",
            )
            loaded_document = True

            chat_session_id = dev_smoke.create_chat_session(
                base_url=base_url,
                headers=headers,
                checks=checks,
            )
            created_chat_sessions.append(chat_session_id)
            evidence["resources"]["chat_session_id"] = chat_session_id

            chat_summary = ask_streaming_chat_about_supplement(
                base_url=base_url,
                headers=headers,
                session_id=chat_session_id,
                probe=chat_probe,
                chat_timeout_seconds=args.chat_timeout_seconds,
                checks=checks,
            )
            evidence["stages"]["stage3_chat"] = {
                "skipped": False,
                **chat_summary,
            }

        # ------------------------------------------------------------------
        # Stage 4: Agent Flow Grounded in Supplemental File
        # ------------------------------------------------------------------
        if not args.skip_flow:
            print_step(
                f"Stage 4: Creating and running agent flow against supplemental "
                f"'{flow_probe.display_name}' (probe={flow_probe.probe_term!r})"
            )
            flow_id = dev_smoke.create_flow(
                base_url=base_url,
                headers=headers,
                name=f"Supplemental Smoke Flow {uuid4().hex[:8]}",
                description="Temporary live smoke flow verifying supplemental file reading",
                flow_definition=build_supplement_flow_definition(
                    probe=flow_probe,
                    filename_stem="supplemental_flow_smoke_result",
                ),
                checks=checks,
                step_name="stage4_create_flow",
            )
            evidence["resources"]["flow_id"] = flow_id

            flow_summary = execute_supplement_flow(
                base_url=base_url,
                headers=headers,
                flow_id=flow_id,
                document_id=primary_doc_id,
                probe=flow_probe,
                supplement_file_ids=[initial_supp_file_id, attach_supp_file_id],
                flow_timeout_seconds=args.flow_timeout_seconds,
                checks=checks,
            )
            created_chat_sessions.append(flow_summary["session_id"])
            evidence["resources"]["flow_run_id"] = flow_summary["flow_run_id"]
            evidence["stages"]["stage4_flow"] = {
                "skipped": False,
                **flow_summary,
            }

        # ------------------------------------------------------------------
        # Stage 5: Two-Document Batch Using Papers with Supplementals
        # ------------------------------------------------------------------
        if not args.skip_batch:
            print_step(f"Stage 5: Discovering and importing secondary paper {args.secondary_identifier}")
            secondary_listing = list_source_files_by_identifier(
                base_url=base_url,
                identifier=args.secondary_identifier,
                headers=headers,
                delete_existing=args.delete_existing_documents,
                checks=checks,
                step_prefix="stage5_secondary",
            )
            sec_supp = select_secondary_supplement(secondary_listing)
            evidence["resources"]["secondary_supplement"] = {
                "provider_file_id": sec_supp["provider_file_id"],
                "display_name": sec_supp.get("display_name"),
                "format": sec_supp.get("format"),
            }

            secondary_doc_id, sec_import_job_id, _ = import_paper_with_supplement(
                base_url=base_url,
                identifier=args.secondary_identifier,
                supplement=sec_supp,
                headers=headers,
                checks=checks,
                step_name="stage5_secondary_import_queued",
            )
            created_documents.append(secondary_doc_id)
            evidence["resources"]["secondary_document_id"] = secondary_doc_id
            evidence["resources"]["secondary_import_job_id"] = sec_import_job_id

            _, sec_supp_child_job_id, sec_supp_file_ids = wait_for_import_and_initial_supplements(
                base_url=base_url,
                document_id=secondary_doc_id,
                import_job_id=sec_import_job_id,
                expected_provider_file_ids=[str(sec_supp["provider_file_id"])],
                headers=headers,
                timeout_seconds=args.import_timeout_seconds,
                poll_interval_seconds=args.poll_interval_seconds,
                checks=checks,
                step_prefix="stage5_secondary",
            )
            evidence["resources"]["secondary_supplement_child_job_id"] = sec_supp_child_job_id
            sec_supp_file_id = sec_supp_file_ids[str(sec_supp["provider_file_id"])]

            sec_viewer_files = fetch_viewer_files(
                base_url=base_url,
                document_id=secondary_doc_id,
                headers=headers,
                checks=checks,
                step_name="stage5_secondary_viewer_files",
            )
            sec_ready_files = [
                f for f in sec_viewer_files if str(f.get("status") or "").strip().lower() == "ready"
            ]
            sec_main_files = [f for f in sec_ready_files if _viewer_file_role(f) == "main"]
            dev_smoke.require(
                len(sec_ready_files) >= 2 and len(sec_main_files) == 1,
                f"Expected secondary paper to have >= 2 ready files (1 main + >= 1 supplement): {sec_ready_files}",
            )
            sec_viewer_by_id = {_viewer_file_id(f): f for f in sec_ready_files}
            sec_main_file_id = _viewer_file_id(sec_main_files[0])
            dev_smoke.require(
                sec_supp_file_id in sec_viewer_by_id,
                f"Secondary supplement {sec_supp_file_id} not in ready viewer files: {sorted(sec_viewer_by_id)}",
            )

            sec_text_by_file_id, sec_blocks_by_file_id = validate_viewer_file_endpoints(
                base_url=base_url,
                document_id=secondary_doc_id,
                viewer_files=sec_ready_files,
                headers=headers,
                checks=checks,
                step_prefix="stage5_secondary",
            )
            sec_main_markdown = fetch_main_source_markdown_best_effort(
                base_url=base_url,
                document_id=secondary_doc_id,
                headers=headers,
            )
            sec_chunks, sec_total_chunks = fetch_all_document_chunks(
                base_url=base_url,
                document_id=secondary_doc_id,
                headers=headers,
                checks=checks,
                step_name="stage5_secondary_chunks",
            )
            grouped_sec_chunks = partition_chunks_by_file(
                sec_chunks,
                main_file_id=sec_main_file_id,
                initial_supplement_file_id=sec_supp_file_id,
                main_source_markdown=sec_main_markdown,
                text_by_file_id=sec_text_by_file_id,
            )
            dev_smoke.require(
                len(grouped_sec_chunks[sec_main_file_id]) > 0
                and len(grouped_sec_chunks[sec_supp_file_id]) > 0,
                (
                    f"Expected non-empty chunks for both secondary main and supplement: "
                    f"main={len(grouped_sec_chunks[sec_main_file_id])}, "
                    f"supp={len(grouped_sec_chunks[sec_supp_file_id])}"
                ),
            )
            sec_main_comparison = "\n".join(
                [sec_main_markdown, *(_chunk_content(c) for c in grouped_sec_chunks[sec_main_file_id])]
            )
            sec_probe = _select_probe_with_viewer_text_fallback(
                supplement_file=sec_viewer_by_id[sec_supp_file_id],
                supplement_chunks=grouped_sec_chunks[sec_supp_file_id],
                main_text=sec_main_comparison,
                viewer_blocks=sec_blocks_by_file_id.get(sec_supp_file_id),
                all_document_chunks=sec_chunks,
            )
            dev_smoke.require(
                sec_probe is not None,
                f"Could not extract a supplemental-only probe term for secondary paper {secondary_doc_id}",
            )
            if sec_main_markdown:
                dev_smoke.require(
                    sec_probe.probe_term.lower() not in sec_main_markdown.lower(),
                    f"Secondary probe {sec_probe.probe_term!r} unexpectedly appeared in main source_markdown",
                )

            print_step("Stage 5: Creating, validating, and running two-document supplemental batch")
            batch_flow_id = dev_smoke.create_flow(
                base_url=base_url,
                headers=headers,
                name=f"Supplemental Smoke Batch {uuid4().hex[:8]}",
                description="Temporary live smoke batch flow reading supplemental files",
                flow_definition=build_supplement_flow_definition(
                    probe=None,
                    filename_stem="supplemental_batch_smoke_result",
                ),
                checks=checks,
                step_name="stage5_create_batch_flow",
            )
            evidence["resources"]["batch_flow_id"] = batch_flow_id

            dev_smoke.validate_batch_flow(
                base_url=base_url,
                headers=headers,
                flow_id=batch_flow_id,
                checks=checks,
            )

            batch_id = dev_smoke.create_batch(
                base_url=base_url,
                headers=headers,
                flow_id=batch_flow_id,
                document_ids=[primary_doc_id, secondary_doc_id],
                checks=checks,
            )
            evidence["resources"]["batch_id"] = batch_id

            terminal_batch = dev_smoke.wait_for_batch_terminal(
                base_url=base_url,
                headers=headers,
                batch_id=batch_id,
                batch_timeout_seconds=args.batch_timeout_seconds,
                poll_interval_seconds=args.poll_interval_seconds,
                checks=checks,
            )
            dev_smoke.require(
                int(terminal_batch.get("completed_documents") or 0) == 2
                and int(terminal_batch.get("failed_documents") or 0) == 0,
                f"Batch did not complete 2/2 documents cleanly: {terminal_batch}",
            )
            batch_docs = terminal_batch.get("documents") or []
            dev_smoke.require(len(batch_docs) == 2, f"Expected 2 batch document entries: {terminal_batch}")

            expected_supp_ids_by_doc = {
                primary_doc_id: {initial_supp_file_id, attach_supp_file_id},
                secondary_doc_id: {sec_supp_file_id},
            }
            batch_quoted_supp_by_doc: Dict[str, list[str]] = {}
            for doc_entry in batch_docs:
                dev_smoke.require(
                    str(doc_entry.get("status") or "").lower() == "completed",
                    f"Batch document failed: {doc_entry}",
                )
                result_files = doc_entry.get("result_files") or []
                dev_smoke.require(bool(result_files), f"Batch document missing result_files: {doc_entry}")
                doc_flow_run_id = str(doc_entry.get("flow_run_id") or "").strip()
                doc_uuid = str(doc_entry.get("document_id") or "").strip()
                if doc_flow_run_id and doc_uuid in expected_supp_ids_by_doc:
                    doc_export = dev_smoke.export_flow_evidence_json(
                        base_url=base_url,
                        headers=headers,
                        flow_run_id=doc_flow_run_id,
                        checks=checks,
                    )
                    doc_fids, _ = _collect_exported_evidence_details(doc_export)
                    matched_supps = [
                        fid for fid in doc_fids if fid in expected_supp_ids_by_doc[doc_uuid]
                    ]
                    batch_quoted_supp_by_doc[doc_uuid] = matched_supps
                    dev_smoke.require(
                        bool(matched_supps),
                        (
                            f"Batch document {doc_uuid} flow run {doc_flow_run_id} did not quote "
                            f"any supplemental file_id. Expected one of "
                            f"{sorted(expected_supp_ids_by_doc[doc_uuid])!r}, got {doc_fids!r}."
                        ),
                    )

            batch_zip = dev_smoke.download_batch_zip_payloads(
                base_url=base_url,
                headers=headers,
                batch_id=batch_id,
                timeout_seconds=args.zip_timeout_seconds,
                checks=checks,
                step_name="stage5_batch_download_zip",
            )
            json_members = [
                (name, payload)
                for name, payload in batch_zip["payloads"].items()
                if name.lower().endswith(".json") and isinstance(payload, list) and len(payload) > 0
            ]
            dev_smoke.require(
                len(json_members) >= 2,
                f"Expected at least 2 valid non-empty JSON payloads in batch ZIP: {batch_zip}",
            )
            for name, rows in json_members:
                dev_smoke.require(
                    dev_smoke._has_evidence_record_reference(rows),  # noqa: SLF001
                    f"Batch ZIP member {name!r} lacked an evidence record reference: {rows}",
                )

            evidence["stages"]["stage5_batch"] = {
                "skipped": False,
                "secondary_document_id": secondary_doc_id,
                "secondary_supplement_file_id": sec_supp_file_id,
                "secondary_total_chunks": sec_total_chunks,
                "secondary_probe": asdict(sec_probe) if sec_probe else None,
                "batch_id": batch_id,
                "completed_documents": terminal_batch.get("completed_documents"),
                "failed_documents": terminal_batch.get("failed_documents"),
                "zip_members": batch_zip["members"],
                "quoted_supplement_file_ids_by_document": batch_quoted_supp_by_doc,
            }

        # ------------------------------------------------------------------
        # Stage 6: Supplemental Removal Check & Delete
        # ------------------------------------------------------------------
        if not args.skip_remove:
            print_step(
                f"Stage 6: Checking removal and deleting attached supplement {attach_supp_file_id}"
            )
            check_url = (
                f"{base_url}/weaviate/documents/{urllib.parse.quote(primary_doc_id)}"
                f"/files/{urllib.parse.quote(attach_supp_file_id)}/removal-check"
            )
            removal_check_resp = dev_smoke.http_request("GET", check_url, headers=headers, timeout=30.0)
            dev_smoke.require(
                removal_check_resp.status_code == 200 and isinstance(removal_check_resp.json_body, dict),
                f"Unexpected removal-check response: {removal_check_resp.status_code} {removal_check_resp.text}",
            )
            removal_check_payload = removal_check_resp.json_body
            dev_smoke.require(
                "removable" in removal_check_payload,
                f"removal-check payload missing 'removable' key: {removal_check_payload}",
            )
            dev_smoke.require(
                removal_check_payload.get("removable") is True,
                f"Attached supplement was not removable: {removal_check_payload}",
            )
            dev_smoke.append_check(
                checks,
                step="stage6_removal_check",
                ok=True,
                status_code=removal_check_resp.status_code,
                payload=removal_check_payload,
            )

            ready_count_before_remove = len(ready_viewer_files)
            delete_file_url = (
                f"{base_url}/weaviate/documents/{urllib.parse.quote(primary_doc_id)}"
                f"/files/{urllib.parse.quote(attach_supp_file_id)}"
            )
            delete_file_resp = dev_smoke.http_request("DELETE", delete_file_url, headers=headers, timeout=45.0)
            dev_smoke.require(
                delete_file_resp.status_code == 200 and isinstance(delete_file_resp.json_body, dict),
                f"Unexpected DELETE supplement response: {delete_file_resp.status_code} {delete_file_resp.text}",
            )
            delete_file_payload = delete_file_resp.json_body
            dev_smoke.require(
                delete_file_payload.get("removed") is True,
                f"DELETE supplement did not report removed=True: {delete_file_payload}",
            )
            dev_smoke.require(
                int(delete_file_payload.get("ready_file_count") or -1) == ready_count_before_remove - 1,
                (
                    f"Expected ready_file_count == {ready_count_before_remove - 1} after removal, "
                    f"got {delete_file_payload}"
                ),
            )
            dev_smoke.append_check(
                checks,
                step="stage6_delete_supplement",
                ok=True,
                status_code=delete_file_resp.status_code,
                payload=delete_file_payload,
            )

            viewer_files_after_remove = fetch_viewer_files(
                base_url=base_url,
                document_id=primary_doc_id,
                headers=headers,
                checks=checks,
                step_name="stage6_viewer_files_after_remove",
            )
            remaining_ready_ids = {
                _viewer_file_id(f)
                for f in viewer_files_after_remove
                if str(f.get("status") or "").strip().lower() == "ready"
            }
            dev_smoke.require(
                attach_supp_file_id not in remaining_ready_ids,
                f"Removed supplement {attach_supp_file_id} still listed as ready: {viewer_files_after_remove}",
            )

            evidence["stages"]["stage6_remove"] = {
                "skipped": False,
                "removed_file_id": attach_supp_file_id,
                "removal_check": removal_check_payload,
                "delete_response": delete_file_payload,
                "remaining_ready_file_count": len(remaining_ready_ids),
            }

        evidence["overall_status"] = "pass"
    except Exception as exc:
        evidence["overall_status"] = "fail"
        evidence["error"] = _redact_text(str(exc), secrets_to_redact)
    finally:
        if args.keep_artifacts:
            evidence["cleanup"]["skipped_reason"] = "--keep-artifacts"
        else:
            if batch_id:
                # DELETE /api/batches/{batch_id} currently returns 501 Not Implemented.
                evidence["cleanup"]["batch_delete_note"] = (
                    "DELETE /api/batches/{batch_id} is not implemented (HTTP 501); batch record retained."
                )
            if batch_flow_id:
                dev_smoke.attempt_cleanup(
                    step=f"cleanup_flow_exception:{batch_flow_id}",
                    checks=checks,
                    cleanup_fn=dev_smoke.cleanup_flow,
                    base_url=base_url,
                    flow_id=batch_flow_id,
                    headers=headers,
                )
            if flow_id:
                dev_smoke.attempt_cleanup(
                    step=f"cleanup_flow_exception:{flow_id}",
                    checks=checks,
                    cleanup_fn=dev_smoke.cleanup_flow,
                    base_url=base_url,
                    flow_id=flow_id,
                    headers=headers,
                )
            if custom_agent_id:
                dev_smoke.attempt_cleanup(
                    step=f"cleanup_custom_agent_exception:{custom_agent_id}",
                    checks=checks,
                    cleanup_fn=dev_smoke.cleanup_custom_agent,
                    base_url=base_url,
                    custom_agent_id=custom_agent_id,
                    headers=headers,
                )
            for session_id in reversed(created_chat_sessions):
                dev_smoke.attempt_cleanup(
                    step=f"cleanup_chat_session_exception:{session_id}",
                    checks=checks,
                    cleanup_fn=cleanup_chat_session,
                    base_url=base_url,
                    session_id=session_id,
                    headers=headers,
                )
            if loaded_document:
                dev_smoke.attempt_cleanup(
                    step="cleanup_loaded_document_exception",
                    checks=checks,
                    cleanup_fn=dev_smoke.cleanup_loaded_document,
                    base_url=base_url,
                    headers=headers,
                )
            cleanup_retry_delay = min(
                DEFAULT_CLEANUP_DELETE_RETRY_DELAY_SECONDS,
                max(0.0, float(args.poll_interval_seconds)),
            )
            for doc_id in reversed(created_documents):
                dev_smoke.attempt_cleanup(
                    step=f"cleanup_document_exception:{doc_id}",
                    checks=checks,
                    cleanup_fn=cleanup_document_with_retry,
                    base_url=base_url,
                    document_id=doc_id,
                    headers=headers,
                    max_attempts=DEFAULT_CLEANUP_DELETE_MAX_ATTEMPTS,
                    retry_delay_seconds=cleanup_retry_delay,
                )

    dev_smoke.apply_cleanup_failures_to_evidence(evidence)
    return redact_evidence(evidence, secrets_to_redact)


def write_evidence(evidence_dir: Path, payload: Dict[str, Any]) -> Path:
    candidate_dirs = [
        evidence_dir.expanduser(),
        Path("/tmp/agr_ai_curation_supplemental_files_live_smoke"),
    ]
    errors: list[str] = []
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for candidate_dir in candidate_dirs:
        try:
            candidate_dir.mkdir(parents=True, exist_ok=True)
            path = candidate_dir / f"supplemental_files_live_smoke_{stamp}.json"
            path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            return path
        except OSError as exc:
            errors.append(f"{candidate_dir}: {exc}")
    raise dev_smoke.SmokeFailure("Could not write evidence JSON. Tried: " + " | ".join(errors))


def parse_args(argv: Optional[Iterable[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Manual-only paid live smoke test for the v0.12.0 supplemental-files pipeline "
            "(discovery, import, post-import attach, viewer/chunks, chat, flow, batch, removal)."
        )
    )
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="Backend base URL")
    parser.add_argument(
        "--auth-mode",
        choices=SUPPORTED_AUTH_MODES,
        default=default_auth_mode_from_env(),
        help="Authentication mode (curator-cookie or loopback dev-mode)",
    )
    parser.add_argument(
        "--env-file",
        default=DEFAULT_ENV_FILE,
        help=(
            "Env file used to load DEV_RELEASE_SMOKE_CURATOR_* or "
            "ABC_LITERATURE_READY_UPLOAD_SMOKE_CURATOR_* credentials for curator-cookie mode."
        ),
    )
    parser.add_argument(
        "--primary-identifier",
        default=DEFAULT_PRIMARY_IDENTIFIER,
        help="Primary ABC paper identifier with >= 2 ready supplements (default: PMID:42963348)",
    )
    parser.add_argument(
        "--secondary-identifier",
        default=DEFAULT_SECONDARY_IDENTIFIER,
        help="Secondary ABC paper identifier for Stage 5 batch with >= 1 ready supplement (default: PMID:42420622)",
    )
    parser.add_argument(
        "--flow-model",
        default=dev_smoke.DEFAULT_FLOW_MODEL,
        help=f"Configured flow model reference (default: {dev_smoke.DEFAULT_FLOW_MODEL})",
    )
    parser.add_argument("--import-timeout-seconds", type=float, default=DEFAULT_IMPORT_TIMEOUT_SECONDS)
    parser.add_argument("--chat-timeout-seconds", type=float, default=DEFAULT_CHAT_TIMEOUT_SECONDS)
    parser.add_argument("--flow-timeout-seconds", type=float, default=DEFAULT_FLOW_TIMEOUT_SECONDS)
    parser.add_argument("--batch-timeout-seconds", type=float, default=DEFAULT_BATCH_TIMEOUT_SECONDS)
    parser.add_argument("--zip-timeout-seconds", type=float, default=DEFAULT_ZIP_TIMEOUT_SECONDS)
    parser.add_argument("--poll-interval-seconds", type=float, default=DEFAULT_POLL_INTERVAL_SECONDS)
    parser.add_argument(
        "--evidence-dir",
        default=DEFAULT_EVIDENCE_DIR,
        help="Directory for structured evidence JSON output",
    )
    parser.add_argument(
        "--delete-existing-documents",
        action="store_true",
        help="If primary/secondary paper already exists for this user, delete it first to start clean",
    )
    parser.add_argument("--skip-chat", action="store_true", help="Skip Stage 3 streaming chat")
    parser.add_argument("--skip-flow", action="store_true", help="Skip Stage 4 agent flow")
    parser.add_argument("--skip-batch", action="store_true", help="Skip Stage 5 two-document batch")
    parser.add_argument("--skip-remove", action="store_true", help="Skip Stage 6 supplement removal")
    parser.add_argument(
        "--keep-artifacts",
        action="store_true",
        help="Do not clean up imported documents, sessions, or temporary flows after the run",
    )

    # Curator-cookie Cognito pass-through options (reusing dev_release_smoke.resolve_auth_context).
    parser.add_argument("--curator-id-token", default="", help="Existing Cognito IdToken (never logged)")
    parser.add_argument("--curator-username", default="", help="Existing test curator username")
    parser.add_argument("--curator-password", default="", help="Existing test curator password (never logged)")
    parser.add_argument("--aws-profile", default="", help="AWS profile for Cognito auth")
    parser.add_argument("--aws-region", default=live_smoke.DEFAULT_AWS_REGION)
    parser.add_argument("--aws-api-timeout-seconds", type=float, default=live_smoke.DEFAULT_AWS_API_TIMEOUT_SECONDS)
    parser.add_argument("--user-pool-id", default=live_smoke.DEFAULT_USER_POOL_ID)
    parser.add_argument("--client-id", default="")
    parser.add_argument("--client-secret", default="", help="Optional Cognito client secret (never logged)")
    parser.add_argument(
        "--authorized-groups",
        default=",".join(live_smoke.DEFAULT_AUTHORIZED_GROUPS),
        help="Comma-separated provider groups expected for curator-cookie mode",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)
    args.api_key = None
    args.allow_dev_mode_fallback = False
    return args


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = parse_args(argv)
    evidence_dir = Path(args.evidence_dir)
    secrets_to_redact = _collect_secrets_to_redact(args, None)

    try:
        payload = run(args)
    except Exception as exc:
        payload = redact_evidence(
            {
                "timestamp_utc": dev_smoke._now_iso(),  # noqa: SLF001
                "smoke_name": "supplemental_files_live_smoke",
                "overall_status": "fail",
                "error": str(exc),
            },
            secrets_to_redact,
        )
        evidence_path = write_evidence(evidence_dir, payload)
        print_step(f"FAILED: {payload['error']}")
        print_step(f"Evidence file: {evidence_path}")
        return 1

    evidence_path = write_evidence(evidence_dir, payload)
    if payload.get("overall_status") != "pass":
        print_step(f"FAILED: {payload.get('error', 'Unknown error')}")
        print_step(f"Evidence file: {evidence_path}")
        return 1

    if payload.get("run_scope") == "partial":
        skipped = ", ".join(payload.get("skipped_stages") or [])
        print_step(f"PASS (partial run; skipped: {skipped})")
    else:
        print_step("PASS")
    print_step(f"Evidence file: {evidence_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
