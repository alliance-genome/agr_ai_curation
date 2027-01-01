"""Unit tests for cited-reference allele lookup, reference-count hydration, and cited_references handoff (KANBAN-2377)."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace as dataclass_replace
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from agr_ai_curation_alliance.domain_packs import (
    load_alliance_domain_pack_registry,
)
from agr_ai_curation_alliance.domain_packs.allele import (
    ALLELE_DOMAIN_PACK_ID,
    get_allele_max_cited_references,
    materialize_allele_builder_state,
)
from agr_ai_curation_alliance.tools import agr_curation as tool
from agr_ai_curation_alliance.tools import agr_lookup
from agr_ai_curation_alliance.tools import allele_builder_tools
from src.lib.openai_agents.extraction_builder_workspace import ExtractionBuilderWorkspace
from src.lib.config import schema_discovery
from src.lib.domain_packs.input_selectors import build_domain_validation_request
from src.lib.domain_packs.validation_registry import DomainPackValidationRegistry
from src.lib.flows import export_fields
from src.lib.observability.tool_results import classify_tool_result
from src.lib.openai_agents.config import (
    get_allele_max_cited_references as config_get_allele_max_cited_references,
    get_allele_query_timeout_ms,
    get_allele_reference_default_limit,
    get_allele_reference_max_limit,
)
from src.lib.curation_workspace.domain_envelope_normalization import (
    domain_envelope_from_extraction_result,
)
from src.schemas.curation_workspace import (
    CurationExtractionResultRecord,
    CurationExtractionSourceKind,
)
from src.lib.domain_packs.registry import LoadedDomainPack
from src.schemas.domain_pack_metadata import DomainPackMetadata
from src.schemas.domain_validator import DomainValidationRequest
from tests.sdk_tool_context_support import tool_context
from tests.unit.lib.packages import find_repo_root


def _allele_detail(curie: str, symbol: str, name: str, *, gene_curie: str | None = None, gene_symbol: str | None = None):
    genes = (
        [{"curie": gene_curie, "symbol": gene_symbol, "relation": "is_allele_of"}]
        if gene_curie
        else []
    )
    return {
        "curie": curie,
        "symbol": symbol,
        "name": name,
        "taxon": "NCBITaxon:10090",
        "synonyms": [symbol.replace("<sup>", "").replace("</sup>", "")],
        "genes": genes,
        "functional_impacts": ["amorphic_(null/knockout)"],
        "mutation_types": [{"curie": "SO:0000159", "name": "deletion"}],
        "annotations_capped": [],
    }


class _FakeSession:
    """Minimal SQLAlchemy-like session recording executed SQL and parameters."""

    def __init__(self, *, ref_rows=None, allele_rows=None, count_rows=None, raise_on_sql=None):
        self.ref_rows = list(ref_rows or [])
        self.allele_rows = list(allele_rows or [])
        self.count_rows = list(count_rows or [])
        self.raise_on_sql = raise_on_sql
        self.executed: list[tuple[str, dict]] = []
        self.closed = False

    def execute(self, statement, params=None):
        sql_text = str(statement)
        self.executed.append((sql_text, dict(params or {})))
        if self.raise_on_sql and self.raise_on_sql in sql_text:
            raise TimeoutError(f"simulated failure on {self.raise_on_sql}")
        if "set_config" in sql_text:
            return SimpleNamespace(fetchall=lambda: [])
        if "FROM matched_refs" in sql_text:
            return SimpleNamespace(fetchall=lambda: list(self.ref_rows))
        if "COUNT(DISTINCT ar.references_id)" in sql_text:
            queried = set((params or {}).get("allele_curies") or ())
            return SimpleNamespace(
                fetchall=lambda: [
                    row for row in self.count_rows if row[0] in queried
                ]
            )
        if "FROM public.allele_reference ar" in sql_text:
            probe = int((params or {}).get("probe") or len(self.allele_rows))
            return SimpleNamespace(fetchall=lambda: list(self.allele_rows)[:probe])
        return SimpleNamespace(fetchall=lambda: [])

    def close(self):
        self.closed = True


def _install_tool_context(monkeypatch, db, sessions):
    sessions_iter = iter(sessions)
    monkeypatch.setattr(
        tool, "get_curation_resolver", lambda: SimpleNamespace(get_db_client=lambda: db)
    )
    monkeypatch.setattr(
        tool,
        "PROVIDER_TO_TAXON",
        {"MGI": "NCBITaxon:10090", "FB": "NCBITaxon:7227", "WB": "NCBITaxon:6239"},
    )
    monkeypatch.setattr(
        tool,
        "TAXON_TO_PROVIDER",
        {"NCBITaxon:10090": "MGI", "NCBITaxon:7227": "FB", "NCBITaxon:6239": "WB"},
    )
    monkeypatch.setattr(tool, "_GROUP_MAPPING_LOAD_ERROR", None)
    monkeypatch.setattr(tool, "is_valid_curie", lambda _: True)

    def _next_session(_db):
        return next(sessions_iter, None)

    monkeypatch.setattr(tool, "create_db_session", _next_session)
    monkeypatch.setattr(agr_lookup, "create_db_session", _next_session)
    return tool._unwrap_function_tool_callable(tool.agr_curation_query, "agr_curation_query")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("PMID:29532590", "PMID:29532590"),
        ("pmid:29532590", "PMID:29532590"),
        ("PMID 29532590", "PMID:29532590"),
        ("29532590", "PMID:29532590"),
        ("AGRKB:101000000314865", "AGRKB:101000000314865"),
        ("agrkb:101000000314865", "AGRKB:101000000314865"),
        ("MGI:6391234", "MGI:6391234"),
        ("mgi:6391234", "MGI:6391234"),
        ("DOI:10.1002/advs.202505491", "DOI:10.1002/advs.202505491"),
        ("https://doi.org/10.1002/advs.202505491", "DOI:10.1002/advs.202505491"),
        ("10.1002/advs.202505491", "DOI:10.1002/advs.202505491"),
        ("PMC12622419", "PMCID:PMC12622419"),
        ("pmcid:pmc12622419", "PMCID:PMC12622419"),
        ("fb:FBrf0123456", "FB:FBrf0123456"),
        ("wb:WBPaper00012345", "WB:WBPaper00012345"),
        ("", None),
        ("   ", None),
        ("Smith et al., 2018", None),
        (None, None),
    ],
)
def test_normalize_reference_curie(raw, expected):
    assert tool._normalize_reference_curie(raw) == expected


def test_get_alleles_by_reference_single_allele_and_hydration(monkeypatch):
    elf5 = _allele_detail(
        "MGI:7439765",
        "Elf5<sup>em1(cre)Jilu</sup>",
        "endonuclease-mediated mutation 1, Jinhua Lu",
        gene_curie="MGI:1335096",
        gene_symbol="Elf5",
    )

    class DB:
        def get_allele_candidate_details(self, curies):
            return [deepcopy(elf5)] if "MGI:7439765" in curies else []

    ref_session = _FakeSession(
        ref_rows=[(9001, "AGRKB:101000000314865", "Kong et al., 2018")],
        allele_rows=[("MGI:7439765", ["AGRKB:101000000314865"])],
    )
    count_session = _FakeSession(count_rows=[("MGI:7439765", 4)])
    query = _install_tool_context(monkeypatch, DB(), [ref_session, count_session])

    result = query(
        method="get_alleles_by_reference",
        reference_id="29532590",
        data_provider="MGI",
    )

    assert result.status == "ok"
    assert result.count == 1
    # Never auto-resolve from a cited reference alone.
    assert result.lookup_status == "ambiguous"
    assert result.result_projections[0]["projection_status"] == "candidate"
    assert "resolved_id" not in result.lookup_attempts[0]

    row = result.data[0]
    assert row["curie"] == "MGI:7439765"
    assert row["match_type"] == "cited_reference"
    assert row["matched_reference"] == "AGRKB:101000000314865"
    assert row["matched_references"] == ["AGRKB:101000000314865"]
    assert row["match_reasons"] == ["cited_reference_allele_link"]
    assert row["identity_status"] == "unconfirmed"
    assert row["reference_count"] == 4
    assert row["fullname_attribution"]["value"] == "Jinhua Lu"

    assert result.coverage["reference_found"] is True
    assert result.coverage["matched_references"] == [
        {"curie": "AGRKB:101000000314865", "short_citation": "Kong et al., 2018"}
    ]
    assert result.coverage["discovered_count"] == 1
    assert result.coverage["returned_count"] == 1
    assert result.coverage["display_capped"] is False
    assert result.coverage["complete"] is True
    assert ref_session.closed and count_session.closed
    # Verify normalized PMID and taxon parameter passed to SQL.
    ref_params = [params for sql, params in ref_session.executed if "FROM matched_refs" in sql][0]
    assert ref_params["ref_curie"] == "PMID:29532590"
    allele_params = [params for sql, params in ref_session.executed if "FROM public.allele_reference ar" in sql][0]
    assert allele_params["taxon_curie"] == "NCBITaxon:10090"
    assert allele_params["gene_curie"] is None


def test_get_alleles_by_reference_multi_allele_and_display_cap(monkeypatch):
    monkeypatch.setenv("AGR_ALLELE_REFERENCE_DEFAULT_LIMIT", "2")
    monkeypatch.setenv("AGR_ALLELE_REFERENCE_MAX_LIMIT", "2")

    alleles = {
        "MGI:3028853": _allele_detail("MGI:3028853", "Ripk3<sup>tm1Vmd</sup>", "targeted mutation 1, Vishva M Dixit"),
        "MGI:7258403": _allele_detail("MGI:7258403", "Casp8<sup>em1Jhan</sup>", "endonuclease-mediated mutation 1, Jiahuai Han"),
        "MGI:7258405": _allele_detail("MGI:7258405", "Casp1<sup>em1Jhan</sup>", "endonuclease-mediated mutation 1, Jiahuai Han"),
    }

    class DB:
        def get_allele_candidate_details(self, curies):
            return [deepcopy(alleles[c]) for c in curies if c in alleles]

    ref_session = _FakeSession(
        ref_rows=[(9002, "AGRKB:101000000359591", "Wang et al., 2021")],
        allele_rows=[
            ("MGI:3028853", ["AGRKB:101000000359591"]),
            ("MGI:7258403", ["AGRKB:101000000359591"]),
            ("MGI:7258405", ["AGRKB:101000000359591"]),
        ],
    )
    count_session = _FakeSession(
        count_rows=[("MGI:3028853", 120), ("MGI:7258403", 5)]
    )
    query = _install_tool_context(monkeypatch, DB(), [ref_session, count_session])

    result = query(
        method="get_alleles_by_reference",
        reference_id="PMID:34437534",
        data_provider="MGI",
        limit=10,
    )

    assert result.status == "ok"
    assert result.lookup_status == "ambiguous"
    assert result.count == 2
    assert [row["curie"] for row in result.data] == ["MGI:3028853", "MGI:7258403"]
    assert [row["reference_count"] for row in result.data] == [120, 5]
    assert result.coverage["display_capped"] is True
    assert result.coverage["result_capped"] is True
    assert result.coverage["complete"] is False
    assert "limit_capped_at:2" in (result.warnings or [])


def test_get_alleles_by_reference_empty_reference_not_found_vs_zero_alleles(monkeypatch):
    class DB:
        def get_allele_candidate_details(self, curies):
            return []

    # Case 1: Reference absent from DB
    missing_session = _FakeSession(ref_rows=[])
    query = _install_tool_context(monkeypatch, DB(), [missing_session])
    missing = query(method="get_alleles_by_reference", reference_id="PMID:31076724")
    assert missing.status == "ok"
    assert missing.lookup_status == "not_found"
    assert missing.count == 0
    assert missing.data == []
    assert missing.coverage["reference_found"] is False
    assert missing.coverage["matched_references"] == []
    assert "not found in the Alliance Curation Database" in missing.message

    # Case 2: Reference exists in DB but has 0 alleles in searched scope (with gene filter)
    empty_session = _FakeSession(
        ref_rows=[(9003, "AGRKB:101000000999999", "Breckenridge et al., 2007")],
        allele_rows=[],
    )

    class DBWithGene(DB):
        def get_gene(self, identifier):
            return SimpleNamespace(
                primaryExternalId="MGI:98702",
                taxon="NCBITaxon:10090",
                obsolete=False,
                internal=False,
            )

    query2 = _install_tool_context(monkeypatch, DBWithGene(), [empty_session])
    empty = query2(
        method="get_alleles_by_reference",
        reference_id="AGRKB:101000000999999",
        data_provider="MGI",
        gene_id="MGI:98702",
    )
    assert empty.status == "ok"
    assert empty.lookup_status == "not_found"
    assert empty.count == 0
    assert empty.coverage["reference_found"] is True
    assert empty.coverage["matched_references"] == [
        {"curie": "AGRKB:101000000999999", "short_citation": "Breckenridge et al., 2007"}
    ]
    assert "0 active alleles are linked" in empty.message
    assert "is_allele_of" in empty.message


def test_get_alleles_by_reference_gene_symbol_filter_and_validation_errors(monkeypatch):
    ets1 = _allele_detail(
        "MGI:7460359",
        "Ets1<sup>tm1Most</sup>",
        "targeted mutation 1, Michael C Ostrowski",
        gene_curie="MGI:95455",
        gene_symbol="Ets1",
    )

    class DB:
        def search_entities(self, **kwargs):
            return [{"entity_curie": "MGI:95455", "entity": "Ets1", "match_type": "exact", "is_obsolete": False}]

        def get_gene(self, identifier):
            return SimpleNamespace(
                primaryExternalId="MGI:95455",
                taxon="NCBITaxon:10090",
                obsolete=False,
                internal=False,
            )

        def get_allele_candidate_details(self, curies):
            return [deepcopy(ets1)] if "MGI:7460359" in curies else []

    ref_session = _FakeSession(
        ref_rows=[(9004, "AGRKB:101000000888888", "Wang et al., 2022")],
        allele_rows=[("MGI:7460359", ["AGRKB:101000000888888"])],
    )
    count_session = _FakeSession(count_rows=[])  # 0 active refs -> hydrated as 0!
    query = _install_tool_context(monkeypatch, DB(), [ref_session, count_session])

    result = query(
        method="get_alleles_by_reference",
        reference_id="MGI:8433243",
        data_provider="MGI",
        gene_symbol="Ets1",
        allele_attribution="Ostrowski",
    )
    assert result.status == "ok"
    assert result.count == 1
    assert result.data[0]["curie"] == "MGI:7460359"
    assert result.data[0]["reference_count"] == 0
    assert result.coverage["gene_scope"]["canonical_id"] == "MGI:95455"
    assert result.coverage["unsupported_hints"] == ["allele_attribution"]
    allele_params = [params for sql, params in ref_session.executed if "FROM public.allele_reference ar" in sql][0]
    assert allele_params["gene_curie"] == "MGI:95455"

    # Invalid reference_id, unknown provider, conflicting taxon, and dual gene filters
    assert query(method="get_alleles_by_reference", reference_id="not a curie").lookup_status == "blocked"
    assert query(method="get_alleles_by_reference", reference_id="PMID:123", data_provider="UNKNOWN").lookup_status == "blocked"
    assert query(
        method="get_alleles_by_reference",
        reference_id="PMID:123",
        data_provider="MGI",
        taxon_id="NCBITaxon:7227",
    ).lookup_status == "blocked"
    assert query(
        method="get_alleles_by_reference",
        reference_id="PMID:123",
        gene_id="MGI:1",
        gene_symbol="Ets1",
    ).lookup_status == "blocked"


def test_reference_count_hydration_on_search_detail_exact_and_stub_fallback(monkeypatch):
    five_xfad_6799 = _allele_detail(
        "MGI:3693208",
        "Tg(APPSwFlLon,PSEN1*M146L*L286V)6799Vas",
        "transgene insertion 6799, Robert Vassar",
    )
    five_xfad_7031 = _allele_detail(
        "MGI:8350160",
        "Tg(APPSwFlLon,PSEN1*M146L*L286V)7031Vas",
        "transgene insertion 7031, Robert Vassar",
    )

    class DB:
        def search_allele_candidates(self, symbol, **kwargs):
            return {
                "candidates": [deepcopy(five_xfad_6799), deepcopy(five_xfad_7031)],
                "coverage": {
                    "discovered_count": 2,
                    "returned_count": 2,
                    "discovery_limit": 200,
                    "display_limit": 20,
                    "discovery_capped": False,
                    "display_capped": False,
                    "database_total": None,
                    "detail_missing_count": 0,
                },
            }

        def get_allele_candidate_details(self, curies):
            all_rows = {"MGI:3693208": five_xfad_6799, "MGI:8350160": five_xfad_7031}
            return [deepcopy(all_rows[c]) for c in curies if c in all_rows]

        def map_entity_names_to_curies(self, **_kwargs):
            return [{"entity_curie": "MGI:3693208", "is_obsolete": False}]

    search_count_session = _FakeSession(
        count_rows=[("MGI:3693208", 1806), ("MGI:8350160", 7)]
    )
    detail_count_session = _FakeSession(count_rows=[("MGI:3693208", 1806)])
    exact_count_session = _FakeSession(count_rows=[("MGI:3693208", 1806)])
    failing_count_session = _FakeSession(raise_on_sql="COUNT(DISTINCT ar.references_id)")

    query = _install_tool_context(
        monkeypatch,
        DB(),
        [search_count_session, detail_count_session, exact_count_session, failing_count_session],
    )

    # 1) search_alleles batches counts in one SQL query
    search_res = query(method="search_alleles", allele_symbol="5XFAD", data_provider="MGI")
    assert [row["reference_count"] for row in search_res.data] == [1806, 7]
    count_queries = [sql for sql, _ in search_count_session.executed if "COUNT(DISTINCT ar.references_id)" in sql]
    assert len(count_queries) == 1

    # 2) get_allele_by_id hydrates reference_count
    detail_res = query(method="get_allele_by_id", allele_id="MGI:3693208")
    assert detail_res.data["reference_count"] == 1806

    # 3) get_allele_by_exact_symbol hydrates reference_count
    exact_res = query(
        method="get_allele_by_exact_symbol",
        allele_symbol="Tg(APPSwFlLon,PSEN1*M146L*L286V)6799Vas",
        data_provider="MGI",
    )
    assert exact_res.data[0]["reference_count"] == 1806

    # 4) Transient SQL failure in count hydration surfaces operational error while retaining rows without fabricating 0
    fallback_res = query(method="search_alleles", allele_symbol="5XFAD", data_provider="MGI")
    assert fallback_res.status == "error"
    assert fallback_res.lookup_status == "transient"
    assert fallback_res.coverage["reference_count_unavailable"] is True
    assert fallback_res.coverage["source_failed"] is True
    assert "reference_count_hydration_failed" in (fallback_res.warnings or [])
    assert len(fallback_res.data) == 2
    assert "reference_count" not in fallback_res.data[0]
    outcome = classify_tool_result(fallback_res)
    assert outcome.success is False
    assert outcome.operational_code == "lookup_dependency_failure"

    # 5) Stubbed DB with no SQL session (session=None) preserves backwards compatibility
    stub_res = query(method="get_allele_by_id", allele_id="MGI:3693208")
    assert stub_res.status == "ok"
    assert "reference_count" not in stub_res.data


def test_get_alleles_by_reference_preserves_per_allele_provenance_across_multiple_references(monkeypatch):
    a1 = _allele_detail("MGI:11", "GeneA<sup>tm1</sup>", "targeted mutation 1, Lab A")
    a2 = _allele_detail("MGI:12", "GeneB<sup>tm1</sup>", "targeted mutation 1, Lab B")

    class DB:
        def get_allele_candidate_details(self, curies):
            rows = {"MGI:11": a1, "MGI:12": a2}
            return [deepcopy(rows[c]) for c in curies if c in rows]

    ref_session = _FakeSession(
        ref_rows=[
            (101, "AGRKB:A", "Paper A, 2020"),
            (102, "AGRKB:B", "Paper B, 2020"),
        ],
        allele_rows=[
            ("MGI:11", ["AGRKB:A"]),
            ("MGI:12", ["AGRKB:B"]),
        ],
    )
    count_session = _FakeSession(count_rows=[("MGI:11", 3), ("MGI:12", 9)])
    query = _install_tool_context(monkeypatch, DB(), [ref_session, count_session])

    result = query(method="get_alleles_by_reference", reference_id="DOI:10.1000/shared", data_provider="MGI")
    assert result.status == "ok"
    assert result.count == 2
    by_curie = {row["curie"]: row for row in result.data}
    assert by_curie["MGI:11"]["matched_reference"] == "AGRKB:A"
    assert by_curie["MGI:11"]["matched_references"] == ["AGRKB:A"]
    assert by_curie["MGI:12"]["matched_reference"] == "AGRKB:B"
    assert by_curie["MGI:12"]["matched_references"] == ["AGRKB:B"]
    # Verify NULL CURIE guard and FILTER clause in allele_sql
    allele_sql = [sql for sql, _ in ref_session.executed if "FROM public.allele_reference ar" in sql][0]
    assert "NULLIF(be.primaryexternalid, '') IS NOT NULL OR NULLIF(be.curie, '') IS NOT NULL" in allele_sql
    assert "FILTER (WHERE NULLIF(r.curie, '') IS NOT NULL)" in allele_sql


def test_get_alleles_by_reference_does_not_substitute_missing_provenance(monkeypatch):
    a1 = _allele_detail("MGI:11", "GeneA<sup>tm1</sup>", "targeted mutation 1, Lab A")
    a2 = _allele_detail("MGI:12", "GeneB<sup>tm1</sup>", "targeted mutation 1, Lab B")

    class DB:
        def get_allele_candidate_details(self, curies):
            rows = {"MGI:11": a1, "MGI:12": a2}
            return [deepcopy(rows[c]) for c in curies if c in rows]

    ref_session = _FakeSession(
        ref_rows=[
            (101, "AGRKB:A", "Paper A, 2020"),
            (102, "AGRKB:B", "Paper B, 2020"),
        ],
        allele_rows=[
            ("MGI:11", [None]),
            ("MGI:12", ["AGRKB:B"]),
        ],
    )
    count_session = _FakeSession(count_rows=[("MGI:11", 3), ("MGI:12", 9)])
    query = _install_tool_context(monkeypatch, DB(), [ref_session, count_session])

    result = query(method="get_alleles_by_reference", reference_id="DOI:10.1000/shared", data_provider="MGI")
    assert result.status == "ok"
    by_curie = {row["curie"]: row for row in result.data}
    # Never borrow AGRKB:A or AGRKB:B when per-allele provenance is absent.
    assert by_curie["MGI:11"]["matched_references"] == []
    assert by_curie["MGI:11"]["matched_reference"] is None
    assert by_curie["MGI:12"]["matched_references"] == ["AGRKB:B"]
    assert by_curie["MGI:12"]["matched_reference"] == "AGRKB:B"
    assert result.coverage["provenance_missing_count"] == 1
    assert result.coverage["complete"] is False
    assert "cited_reference_provenance_missing:1" in (result.warnings or [])


def test_unscoped_exact_symbol_hydration_error_preserves_per_taxon_attempts(monkeypatch):
    mouse_row = _allele_detail("MGI:7439765", "Elf5<sup>em1(cre)Jilu</sup>", "endonuclease-mediated mutation 1")

    class DB:
        def map_entity_names_to_curies(self, entity_type, entity_names, taxon_curie=None):
            if taxon_curie == "NCBITaxon:10090":
                return [
                    {
                        "entity_curie": "MGI:7439765",
                        "entity": "Elf5<sup>em1(cre)Jilu</sup>",
                        "match_type": "exact_symbol",
                    }
                ]
            return []

        def get_allele_candidate_details(self, curies):
            return [deepcopy(mouse_row)] if "MGI:7439765" in curies else []

    failing_count_session = _FakeSession(raise_on_sql="COUNT(DISTINCT ar.references_id)")
    query = _install_tool_context(monkeypatch, DB(), [failing_count_session])

    result = query(method="get_allele_by_exact_symbol", allele_symbol="Elf5<sup>em1(cre)Jilu</sup>")
    assert result.status == "error"
    assert result.lookup_status == "transient"
    assert len(result.data) == 1
    assert result.data[0]["curie"] == "MGI:7439765"
    assert "reference_count" not in result.data[0]
    # Existing per-taxon attempts stay intact alongside a dedicated hydration-failure attempt.
    by_taxon = {
        a["attempted_query"].get("taxon_id"): a
        for a in result.lookup_attempts
        if a["attempted_query"].get("lookup_stage") != "hydrate_allele_reference_counts"
    }
    assert by_taxon["NCBITaxon:10090"]["lookup_status"] == "success"
    assert by_taxon["NCBITaxon:7227"]["lookup_status"] == "not_found"
    hydration_attempts = [
        a for a in result.lookup_attempts
        if a["attempted_query"].get("lookup_stage") == "hydrate_allele_reference_counts"
    ]
    assert len(hydration_attempts) == 1
    assert hydration_attempts[0]["lookup_status"] == "transient"
    assert hydration_attempts[0]["attempted_query"]["allele_curies"] == ["MGI:7439765"]


def test_get_alleles_by_reference_respects_global_agr_hard_max(monkeypatch):
    monkeypatch.setenv("AGR_HARD_MAX", "1")
    monkeypatch.setenv("AGR_ALLELE_REFERENCE_DEFAULT_LIMIT", "50")
    monkeypatch.setenv("AGR_ALLELE_REFERENCE_MAX_LIMIT", "200")

    a1 = _allele_detail("MGI:11", "GeneA<sup>tm1</sup>", "targeted mutation 1, Lab A")
    a2 = _allele_detail("MGI:12", "GeneB<sup>tm1</sup>", "targeted mutation 1, Lab B")

    class DB:
        def get_allele_candidate_details(self, curies):
            rows = {"MGI:11": a1, "MGI:12": a2}
            return [deepcopy(rows[c]) for c in curies if c in rows]

    for kwargs in (
        {"method": "get_alleles_by_reference", "reference_id": "PMID:29532590", "data_provider": "MGI"},
        {"method": "get_alleles_by_reference", "reference_id": "PMID:29532590", "data_provider": "MGI", "limit": 10},
    ):
        ref_session = _FakeSession(
            ref_rows=[(9001, "AGRKB:101000000314865", "Kong et al., 2018")],
            allele_rows=[("MGI:11", ["AGRKB:101000000314865"]), ("MGI:12", ["AGRKB:101000000314865"])],
        )
        count_session = _FakeSession(count_rows=[("MGI:11", 4)])
        query = _install_tool_context(monkeypatch, DB(), [ref_session, count_session])
        res = query(**kwargs)
        assert res.status == "ok"
        assert res.count == 1
        assert res.coverage["limit"] == 1
        assert res.coverage["display_capped"] is True
        assert "limit_capped_at:1" in (res.warnings or [])


def test_get_alleles_by_reference_transient_sql_and_partial_detail_failures(monkeypatch):
    a1 = _allele_detail("MGI:11", "GeneA<sup>tm1</sup>", "targeted mutation 1, Lab A")

    # 1) Session unavailable -> transient error
    query_no_sess = _install_tool_context(monkeypatch, SimpleNamespace(), [])
    no_sess = query_no_sess(method="get_alleles_by_reference", reference_id="PMID:29532590")
    assert no_sess.status == "error"
    assert no_sess.lookup_status == "transient"
    assert no_sess.coverage["source_failed"] is True
    assert classify_tool_result(no_sess).operational_code == "lookup_dependency_failure"

    # 2) SQL timeout -> transient error
    timeout_session = _FakeSession(raise_on_sql="FROM matched_refs")
    query_timeout = _install_tool_context(monkeypatch, SimpleNamespace(), [timeout_session])
    timed_out = query_timeout(method="get_alleles_by_reference", reference_id="PMID:29532590")
    assert timed_out.status == "error"
    assert timed_out.lookup_status == "transient"
    assert timed_out.coverage["source_failed"] is True
    assert timeout_session.closed

    # 3) Partial detail failure retains hydrated row and sets source_failed
    class PartialDB:
        def get_allele_candidate_details(self, curies):
            if curies == ["MGI:11"]:
                return [deepcopy(a1)]
            raise TimeoutError("chunk failed")

    monkeypatch.setattr(agr_lookup, "chunk_values", lambda vals: [[v] for v in vals])
    ref_session = _FakeSession(
        ref_rows=[(9001, "AGRKB:101000000314865", "Kong et al., 2018")],
        allele_rows=[("MGI:11", ["AGRKB:101000000314865"]), ("MGI:12", ["AGRKB:101000000314865"])],
    )
    count_session = _FakeSession(count_rows=[("MGI:11", 4)])
    query_partial = _install_tool_context(monkeypatch, PartialDB(), [ref_session, count_session])
    partial = query_partial(method="get_alleles_by_reference", reference_id="PMID:29532590", data_provider="MGI")
    assert partial.status == "error"
    assert partial.lookup_status == "transient"
    assert partial.count == 1
    assert partial.data[0]["curie"] == "MGI:11"
    assert partial.data[0]["reference_count"] == 4
    assert partial.coverage["source_failed"] is True
    assert partial.coverage["detail_missing_count"] == 1


def test_hydrate_allele_reference_counts_session_error_is_sanitized(monkeypatch, caplog):
    def _boom(_db):
        raise RuntimeError("secret-db-password-leak-should-not-appear")

    monkeypatch.setattr(agr_lookup, "create_db_session", _boom)
    rows = [{"curie": "MGI:7439765"}]
    with caplog.at_level("WARNING"):
        status = agr_lookup.hydrate_allele_reference_counts(object(), rows)
    assert status["status"] == "error"
    assert "reference_count" not in rows[0]
    assert "secret-db-password-leak-should-not-appear" not in caplog.text


def test_cited_references_builder_handoff_and_catalog_fingerprint_stability(monkeypatch):
    monkeypatch.setenv("ALLELE_MAX_CITED_REFERENCES", "2")
    assert get_allele_max_cited_references() == 2

    workspace = ExtractionBuilderWorkspace(run_id="run-cited-refs")
    monkeypatch.setattr(
        allele_builder_tools,
        "get_active_extraction_builder_workspace",
        lambda: workspace,
    )
    stage = tool._unwrap_function_tool_callable(
        allele_builder_tools.stage_allele_observation, "stage_allele_observation"
    )
    patch_fn = tool._unwrap_function_tool_callable(
        allele_builder_tools.patch_allele_observation, "patch_allele_observation"
    )
    # Exceeding ALLELE_MAX_CITED_REFERENCES is rejected cleanly
    over_cap = stage(
        pending_ref_id="allele-elf5",
        mention="Elf5-Cre",
        evidence_record_ids=["ev-1"],
        source_mentions=["Elf5-Cre"],
        rationale="Used in trophoblast deletion cross.",
        cited_references=[
            {"citation_label": "1", "pmid": "111"},
            {"citation_label": "2", "pmid": "222"},
            {"citation_label": "3", "pmid": "333"},
        ],
    )
    assert over_cap.status == "error"

    # Empty cited_references dict is rejected
    empty_ref = stage(
        pending_ref_id="allele-elf5",
        mention="Elf5-Cre",
        evidence_record_ids=["ev-1"],
        source_mentions=["Elf5-Cre"],
        rationale="Used in trophoblast deletion cross.",
        cited_references=[{}],
    )
    assert empty_ref.status == "error"

    # Valid stage with bare PMID/DOI normalization and deduplication
    staged = stage(
        pending_ref_id="allele-elf5",
        mention="Elf5-Cre",
        evidence_record_ids=["ev-1"],
        source_mentions=["Elf5-Cre"],
        rationale="Used in trophoblast deletion cross.",
        associated_gene="Elf5",
        taxon="NCBITaxon:10090",
        cited_references=[
            {
                "citation_label": "28",
                "author_year": "Kong et al., 2018",
                "pmid": "29532590",
                "doi": "https://doi.org/10.1002/advs.201800001",
            },
            {
                "citation_label": "28",
                "author_year": "Kong et al., 2018",
                "pmid": "PMID:29532590",
                "doi": "DOI:10.1002/advs.201800001",
            },
        ],
    )
    assert staged.status == "ok"
    cand_id = staged.data["candidate_id"]

    # Malformed patches on cited_references MUST fail and leave existing citations intact
    bad_missing = patch_fn(
        candidate_id=cand_id,
        pending_ref_id="allele-elf5",
        updates=[{"field_path": "cited_references"}],
    )
    assert bad_missing.status == "error"
    bad_wrong_field = patch_fn(
        candidate_id=cand_id,
        pending_ref_id="allele-elf5",
        updates=[{"field_path": "cited_references", "string_list_value": ["PMID:123"]}],
    )
    assert bad_wrong_field.status == "error"
    assert len(workspace.get_candidate(cand_id).staged_fields["cited_references"]) == 1

    # Harmless empty defaults in unused list slots must not cause false rejections
    harmless_empty_list = patch_fn(
        candidate_id=cand_id,
        pending_ref_id="allele-elf5",
        updates=[
            {
                "field_path": "cited_references",
                "cited_references_value": [{"citation_label": "28", "pmid": "29532590"}],
                "string_list_value": [],
            }
        ],
    )
    assert harmless_empty_list.status == "ok"
    harmless_non_cited_empty = patch_fn(
        candidate_id=cand_id,
        pending_ref_id="allele-elf5",
        updates=[
            {
                "field_path": "associated_gene",
                "string_value": "Elf5",
                "cited_references_value": [],
            }
        ],
    )
    assert harmless_non_cited_empty.status == "ok"

    # Populated cited_references_value on a non-cited_references field MUST be rejected
    # and MUST NOT silently clear associated_gene!
    bad_misplaced_citations = patch_fn(
        candidate_id=cand_id,
        pending_ref_id="allele-elf5",
        updates=[
            {
                "field_path": "associated_gene",
                "cited_references_value": [{"pmid": "29532590"}],
            }
        ],
    )
    assert bad_misplaced_citations.status == "error"
    assert workspace.get_candidate(cand_id).staged_fields["associated_gene"] == "Elf5"

    # Explicit empty list clears cited_references cleanly
    cleared = patch_fn(
        candidate_id=cand_id,
        pending_ref_id="allele-elf5",
        updates=[{"field_path": "cited_references", "cited_references_value": []}],
    )
    assert cleared.status == "ok"
    assert "cited_references" not in workspace.get_candidate(cand_id).staged_fields

    # Patch can set cited_references cleanly
    patched = patch_fn(
        candidate_id=cand_id,
        pending_ref_id="allele-elf5",
        updates=[
            {
                "field_path": "cited_references",
                "cited_references_value": [
                    {
                        "citation_label": "28",
                        "author_year": "Kong et al., 2018",
                        "pmid": "29532590",
                    },
                    {
                        "citation_label": "47",
                        "author_year": "Wang et al., 2021",
                        "pmid": "PMID:34437534",
                    },
                ],
            }
        ],
    )
    assert patched.status == "ok"

    evidence_records = [
        {
            "evidence_record_id": "ev-1",
            "entity": "Elf5-Cre",
            "verified_quote": "Elf5-Cre mice were provided by Dr. Haibin Wang [28].",
            "page": 8,
            "section": "Methods",
            "chunk_id": "chunk-44",
        }
    ]
    mat = materialize_allele_builder_state(
        workspace=workspace,
        candidate_ids=[cand_id],
        evidence_records=evidence_records,
    )
    assert mat.ok, mat.issues

    record = CurationExtractionResultRecord.model_validate(
        {
            "extraction_result_id": "allele-cited-refs-unit",
            "document_id": "doc-cited-refs",
            "adapter_key": "allele",
            "agent_key": "allele_extractor",
            "source_kind": CurationExtractionSourceKind.CHAT,
            "candidate_count": len(mat.payload["curatable_objects"]),
            "payload_json": dict(mat.payload),
            "created_at": datetime.now(timezone.utc),
            "metadata": {},
        }
    )
    envelope = domain_envelope_from_extraction_result(record, stored=False)
    mention_obj = next(
        obj for obj in envelope.extracted_objects if obj.object_type == "AlleleMention"
    )
    assert mention_obj.payload["cited_references"] == [
        {"citation_label": "28", "author_year": "Kong et al., 2018", "pmid": "PMID:29532590"},
        {"citation_label": "47", "author_year": "Wang et al., 2021", "pmid": "PMID:34437534"},
    ]

    # Match against live allele domain_pack.yaml and confirm validator request receives cited_references
    pack = load_alliance_domain_pack_registry().get_pack(ALLELE_DOMAIN_PACK_ID)
    assert pack is not None
    registry = DomainPackValidationRegistry.from_domain_pack(pack)
    matches = [
        m for m in registry.match_bindings(envelope)
        if m.binding.binding_id == "allele_mention_reference_validation"
    ]
    assert len(matches) == 1
    built = build_domain_validation_request(matches[0])
    assert built.request is not None
    assert built.request.selected_inputs["cited_references"] == [
        {"citation_label": "28", "author_year": "Kong et al., 2018", "pmid": "PMID:29532590"},
        {"citation_label": "47", "author_year": "Wang et al., 2021", "pmid": "PMID:34437534"},
    ]

    # catalog_fingerprint invariance: AlleleMention.cited_references has exported=false
    # so export fields and saved-flow fingerprint are unchanged.
    pack_fields = export_fields._pack_export_fields(pack)
    assert not any("cited_references" in field["ref"] for field in pack_fields)
    raw_without = pack.metadata.model_dump(mode="json")
    for obj_def in raw_without["object_definitions"]:
        if obj_def["object_type"] == "AlleleMention":
            obj_def["fields"] = [
                f for f in obj_def["fields"] if f["field_path"] != "cited_references"
            ]
    pack_without = dataclass_replace(
        pack,
        metadata=DomainPackMetadata.model_validate(raw_without),
    )
    fp_with = export_fields.source_catalog(export_fields._pack_export_fields(pack), {"r": 1})["schema_fingerprint"]
    fp_without = export_fields.source_catalog(export_fields._pack_export_fields(pack_without), {"r": 1})["schema_fingerprint"]
    assert fp_with == fp_without


@pytest.mark.asyncio
async def test_compact_validator_runtime_exposes_cited_ref_and_reference_count(monkeypatch):
    repo_root = find_repo_root(Path(__file__))
    packages = repo_root / "packages"
    monkeypatch.setenv("AGR_RUNTIME_PACKAGES_DIR", str(packages))
    monkeypatch.syspath_prepend(str(packages / "alliance" / "python" / "src"))
    schema_discovery.reset_cache()
    try:
        schemas = schema_discovery.discover_agent_schemas(force_reload=True)
        from agr_ai_curation_alliance.compact_adapter import build_compact_validator_runtime

        req = DomainValidationRequest(
            request_id="req-elf5",
            validator_binding_id="allele_mention_reference_validation",
            validator_agent={"package_id": "agr.alliance", "agent_id": "allele_validation"},
            target={"domain_pack_id": "agr.alliance.allele", "object_id": "mention-1"},
            selected_inputs={
                "mention": "Elf5-Cre",
                "cited_references": [
                    {"citation_label": "28", "author_year": "Kong et al., 2018", "pmid": "PMID:29532590"}
                ],
            },
            expected_result_fields={"curie": "allele.primary_external_id", "symbol": "allele.allele_symbol"},
        )
        runtime = build_compact_validator_runtime([req], result_schema=schemas["AlleleResultEnvelope"])
        contract = runtime.contracts["req-elf5"]

        # Base domain contract frames get_alleles_by_reference as corroboration, never blind auto-resolution
        assert "get_alleles_by_reference" in contract.domain_contract["identity"]
        assert "never blind auto-resolution" in contract.domain_contract["identity"]
        assert "get_alleles_by_reference" in contract.domain_contract["candidate_search"]
        assert "reference_count" in contract.domain_contract["candidate_search"]
        # Fast-path must NOT auto-resolve cited-reference lookups OR citation-bearing requests,
        # and must strip unframed reference_count from candidate views.
        assert "get_alleles_by_reference" not in contract.fast_path_rubric.eligible_lookup_methods
        sanitized = contract.fast_path_rubric.sanitize_candidate_record(
            {"curie": "MGI:7439765", "identity_status": "unconfirmed", "reference_count": 4}
        )
        assert "reference_count" not in sanitized
        assert "identity_status" not in sanitized
        from src.schemas.domain_validator import ValidatorLookupAttempt
        seeded_attempt = ValidatorLookupAttempt(
            provider="agr_curation_query",
            method="search_alleles",
            query={"method": "search_alleles", "allele_symbol": "Elf5-Cre"},
            result_count=1,
            outcome="ambiguous",
            coverage={"discovered_count": 1, "returned_count": 1, "discovery_capped": False, "display_capped": False},
        )
        assert (
            contract.fast_path_rubric.check_eligibility(req, [seeded_attempt], [], {})
            == "cited_references_require_full_validator"
        )

        # Captured get_alleles_by_reference response preserves reference_count into AlleleCandidateDetail
        lookup_payload = {
            "status": "ok",
            "lookup_status": "ambiguous",
            "count": 1,
            "data": [
                {
                    **_allele_detail(
                        "MGI:7439765",
                        "Elf5<sup>em1(cre)Jilu</sup>",
                        "endonuclease-mediated mutation 1, Jinhua Lu",
                    ),
                    "match_type": "cited_reference",
                    "matched_reference": "AGRKB:101000000314865",
                    "reference_count": 4,
                    "identity_status": "unconfirmed",
                }
            ],
            "coverage": {
                "retrieval_method": "cited_reference",
                "reference_found": True,
                "discovered_count": 1,
                "returned_count": 1,
                "display_capped": False,
                "complete": True,
                "detail_missing_count": 0,
            },
        }

        async def _invoke(_ctx, _args):
            return json.dumps(lookup_payload)

        wrapped = runtime.wrap_lookup_tool(
            SimpleNamespace(
                name="agr_curation_query",
                on_invoke_tool=_invoke,
                params_json_schema={"type": "object", "properties": {"method": {"type": "string"}}},
            )
        )
        raw_resp = await wrapped.on_invoke_tool(
            tool_context(wrapped.name, tool_call_id="call-ref-1"),
            json.dumps({"method": "get_alleles_by_reference", "reference_id": "PMID:29532590", "data_provider": "MGI"}),
        )
        parsed = json.loads(raw_resp)
        assert parsed["data"][0]["reference_count"] == 4
        records = runtime.workspace.records("req-elf5")
        assert len(records) == 1
        assert records[0].result_rows["allele_candidates"]["reference_count"] == 4
        assert records[0].result_rows["allele_candidates"]["match_type"] == "cited_reference"

        # Transient hydration failure in compact lookup AND prefetch reports to Sentry once
        # while still preserving returned partial allele rows in the workspace.
        reported: list[tuple[str, dict]] = []
        import src.lib.observability.runtime as runtime_obs_mod
        import src.lib.observability.tool_results as tool_results_mod

        monkeypatch.setattr(
            tool_results_mod,
            "report_runtime_exception",
            lambda exc, **kwargs: reported.append((str(exc), kwargs)),
        )
        monkeypatch.setattr(
            runtime_obs_mod,
            "report_runtime_exception",
            lambda exc, **kwargs: reported.append((str(exc), kwargs)),
        )
        transient_payload = {
            "status": "error",
            "lookup_status": "transient",
            "failure_classification": "transient",
            "count": 1,
            "warnings": ["reference_count_hydration_failed"],
            "data": [
                {
                    **_allele_detail(
                        "MGI:7439765",
                        "Elf5<sup>em1(cre)Jilu</sup>",
                        "endonuclease-mediated mutation 1, Jinhua Lu",
                    ),
                    "match_type": "cited_reference",
                    "identity_status": "unconfirmed",
                }
            ],
            "coverage": {
                "retrieval_method": "cited_reference",
                "reference_count_unavailable": True,
                "source_failed": True,
                "complete": False,
            },
        }

        async def _invoke_transient(_ctx, _args):
            return json.dumps(transient_payload)

        # Streaming compact wrapper (capture_operational_failures=False, the default)
        # MUST NOT double-capture, because streaming_tools.py owns streamed capture.
        wrapped_stream = runtime.wrap_lookup_tool(
            SimpleNamespace(
                name="agr_curation_query",
                on_invoke_tool=_invoke_transient,
                params_json_schema={"type": "object", "properties": {"method": {"type": "string"}}},
            )
        )
        raw_stream = await wrapped_stream.on_invoke_tool(
            tool_context(wrapped_stream.name, tool_call_id="call-ref-stream"),
            json.dumps({"method": "get_alleles_by_reference", "reference_id": "PMID:29532590", "data_provider": "MGI"}),
        )
        assert json.loads(raw_stream)["data"][0]["curie"] == "MGI:7439765"
        assert len(reported) == 0

        # Non-streaming validator_dispatch path opts in via prepare_compact_tools(..., capture_lookup_failures=True)
        # and reports operational failures ONCE while retaining partial rows.
        from src.lib.domain_packs.compact_runtime import prepare_compact_tools

        dispatch_agent = SimpleNamespace(
            tools=[
                SimpleNamespace(
                    name="agr_curation_query",
                    on_invoke_tool=_invoke_transient,
                    params_json_schema={"type": "object", "properties": {"method": {"type": "string"}}},
                )
            ],
            output_type=schemas["AlleleResultEnvelope"],
        )
        prepare_compact_tools(dispatch_agent, runtime, capture_lookup_failures=True)
        raw_dispatch = await dispatch_agent.tools[0].on_invoke_tool(
            tool_context("agr_curation_query", tool_call_id="call-ref-dispatch"),
            json.dumps({"method": "get_alleles_by_reference", "reference_id": "PMID:29532590", "data_provider": "MGI"}),
        )
        assert json.loads(raw_dispatch)["data"][0]["curie"] == "MGI:7439765"
        assert len(reported) == 1
        assert reported[0][0] == "lookup_dependency_failure"

        # Prefetch execution boundary rejects non-cacheable transient payloads, reports
        # each independent retry across ThreadPoolExecutor worker threads with hashed
        # trace/session correlation, and never leaks raw query arguments or IDs.
        from src.lib.context import (
            get_current_session_id,
            get_current_trace_id,
            set_current_session_id,
            set_current_trace_id,
        )
        from src.lib.domain_packs.validation_prefetch import (
            PrefetchCall,
            PrefetchStore,
            _execute_prefetch_call_batch,
        )
        from src.lib.observability.sentry import hash_sentry_identifier

        prev_trace = get_current_trace_id()
        prev_session = get_current_session_id()
        set_current_trace_id("trace-secret-prefetch-123")
        set_current_session_id("session-secret-prefetch-456")
        try:
            store = PrefetchStore()
            prefetch_runner = SimpleNamespace(
                execute_tool=lambda _tool_id, **_kwargs: SimpleNamespace(ok=True, result=transient_payload, error=None)
            )
            prefetch_call = PrefetchCall(
                tool_id="agr_curation_query",
                arguments={"method": "search_alleles", "allele_symbol": "SECRET-ALLELE-TOKEN-999"},
                package_id="agr.alliance",
                is_bulk=False,
            )
            # Two independent sequential failures against the same store and identical
            # query arguments MUST both report (no over-deduplication by query key).
            _execute_prefetch_call_batch(
                [prefetch_call],
                store=store,
                runner=prefetch_runner,
                max_workers=1,
                timeout_seconds=5.0,
                tool_policy_checker=lambda _tools: None,
            )
            _execute_prefetch_call_batch(
                [prefetch_call],
                store=store,
                runner=prefetch_runner,
                max_workers=1,
                timeout_seconds=5.0,
                tool_policy_checker=lambda _tools: None,
            )
        finally:
            set_current_trace_id(prev_trace)
            set_current_session_id(prev_session)

        assert store.get("agr_curation_query", prefetch_call.arguments) is None
        assert store.stats["skipped_transient"] == 2
        assert len(reported) == 3
        expected_trace_hash = hash_sentry_identifier("trace-secret-prefetch-123")
        expected_session_hash = hash_sentry_identifier("session-secret-prefetch-456")
        assert expected_trace_hash is not None
        assert expected_session_hash is not None
        for exc_msg, kwargs in reported[1:]:
            assert kwargs.get("context", {}).get("type") == "lookup_dependency_failure"
            assert kwargs.get("operation") == "prefetch_lookup_dependency_failure"
            tags = kwargs["tags"]
            assert tags["ai_curation.trace.id_hash"] == expected_trace_hash
            assert tags["ai_curation.chat.session_id_hash"] == expected_session_hash
            serialized = json.dumps({"msg": exc_msg, "kwargs": kwargs}, default=str)
            assert "SECRET-ALLELE-TOKEN-999" not in serialized
            assert "trace-secret-prefetch-123" not in serialized
            assert "session-secret-prefetch-456" not in serialized

        # Missing provenance marks coverage.complete=False, which MUST propagate to
        # search_summary.search_incomplete=True so downstream classification never
        # misclassifies an incomplete corroborating search as rejected_candidates.
        from agr_ai_curation_alliance.compact_contracts import _allele_search_summary
        from src.lib.domain_packs.validator_result_classification import validator_failure_classification
        from src.schemas.domain_validator import (
            CandidateSearchSummary,
            ValidatorCandidate,
        )

        incomplete_attempt = ValidatorLookupAttempt(
            provider="agr_curation_query",
            method="get_alleles_by_reference",
            query={"method": "get_alleles_by_reference", "reference_id": "DOI:10.1000/shared"},
            result_count=1,
            outcome="ambiguous",
            coverage={
                "retrieval_method": "cited_reference",
                "discovered_count": 1,
                "returned_count": 1,
                "display_capped": False,
                "detail_missing_count": 0,
                "provenance_missing_count": 1,
                "complete": False,
            },
        )
        excluded_candidate = ValidatorCandidate(
            value="MGI:11",
            label="GeneA<sup>tm1</sup>",
            details={"scientific_assessment": {"disposition": "excluded", "rationale": "Wrong gene"}},
        )
        summary = _allele_search_summary([incomplete_attempt], [excluded_candidate], "unresolved")
        assert summary["search_incomplete"] is True
        unresolved_result = schemas["AlleleResultEnvelope"](
            request_id="req-elf5",
            validator_binding_id="allele_mention_reference_validation",
            validator_agent={"package_id": "agr.alliance", "agent_id": "allele_validation"},
            target={"domain_pack_id": "agr.alliance.allele", "object_id": "mention-1"},
            status="unresolved",
            resolved_values={},
            resolved_objects=[],
            missing_expected_fields=["curie", "symbol"],
            explanation="Only candidate belonged to another gene while reference provenance was incomplete.",
            curator_message="Reference provenance was incomplete; cannot reject as complete.",
            lookup_attempts=[incomplete_attempt],
            candidates=[excluded_candidate],
            search_summary=CandidateSearchSummary.model_validate(summary),
        )
        assert validator_failure_classification(unresolved_result) == "unresolved"
    finally:
        schema_discovery.reset_cache()


def test_base_allele_prompt_and_bindings_expose_cited_reference_guidance():
    repo_root = find_repo_root(Path(__file__))
    allele_prompt = yaml.safe_load(
        (repo_root / "packages/alliance/agents/allele/prompt.yaml").read_text(encoding="utf-8")
    )["content"]
    extractor_prompt = yaml.safe_load(
        (repo_root / "packages/alliance/agents/allele_extractor/prompt.yaml").read_text(encoding="utf-8")
    )["content"]
    bindings_text = (repo_root / "packages/alliance/tools/bindings.yaml").read_text(encoding="utf-8")

    # Because ALL-1974 is held for v0.16.0, base allele/prompt.yaml MUST contain cited-ref guidance.
    assert "get_alleles_by_reference" in allele_prompt
    assert "selected_inputs.cited_references" in allele_prompt
    assert "reference_count" in allele_prompt
    assert "never blind auto-resolution" in allele_prompt
    assert "cited_references" in extractor_prompt
    assert "get_alleles_by_reference" in bindings_text


def test_operational_limit_config_getters(monkeypatch):
    monkeypatch.delenv("AGR_ALLELE_REFERENCE_DEFAULT_LIMIT", raising=False)
    monkeypatch.delenv("AGR_ALLELE_REFERENCE_MAX_LIMIT", raising=False)
    monkeypatch.delenv("ALLELE_MAX_CITED_REFERENCES", raising=False)
    monkeypatch.delenv("AGR_ALLELE_QUERY_TIMEOUT_MS", raising=False)
    assert get_allele_reference_default_limit() == 50
    assert get_allele_reference_max_limit() == 200
    assert config_get_allele_max_cited_references() == 10
    assert get_allele_query_timeout_ms() == 15000

    monkeypatch.setenv("AGR_ALLELE_REFERENCE_DEFAULT_LIMIT", "35")
    monkeypatch.setenv("AGR_ALLELE_REFERENCE_MAX_LIMIT", "150")
    monkeypatch.setenv("ALLELE_MAX_CITED_REFERENCES", "12")
    monkeypatch.setenv("AGR_ALLELE_QUERY_TIMEOUT_MS", "20000")
    assert get_allele_reference_default_limit() == 35
    assert get_allele_reference_max_limit() == 150
    assert config_get_allele_max_cited_references() == 12
    assert get_allele_query_timeout_ms() == 20000
