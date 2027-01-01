"""Unit and contract tests for KANBAN-2378 / ALL-2032 allele lookup & compact runtime fixes."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from agr_ai_curation_alliance.compact_adapter import build_compact_validator_runtime
from agr_ai_curation_alliance.compact_contracts import _allele_search_summary
from agr_ai_curation_alliance.tools import agr_curation as tool
from agr_ai_curation_alliance.tools import agr_lookup
from src.lib.config import schema_discovery
from src.lib.domain_packs.compact_decisions import CanonicalValidatorRecord, DecisionContract
from src.lib.domain_packs.compact_runtime import CapturedValidatorLookup, CompactValidatorRuntime
from src.lib.domain_packs.validator_result_classification import validator_failure_classification
from src.lib.observability.tool_results import classify_tool_result
from src.lib.openai_agents.config import (
    get_allele_mutation_description_max_chars,
    get_allele_mutation_description_max_notes,
)
from src.schemas.domain_validator import (
    DomainValidationRequest,
    ValidatorCandidate,
    ValidatorLookupAttempt,
)
from tests.sdk_tool_context_support import tool_context
from tests.unit.lib.packages import find_repo_root


def _allele_row(
    curie: str,
    symbol: str,
    name: str,
    *,
    synonyms: list[str] | None = None,
    genes: list[dict] | None = None,
    functional_impacts: list[str] | None = None,
    match_type: str = "exact",
    match_reasons: list[str] | None = None,
) -> dict:
    return {
        "curie": curie,
        "symbol": symbol,
        "name": name,
        "taxon": "NCBITaxon:10090",
        "synonyms": list(synonyms or []),
        "genes": list(genes or []),
        "functional_impacts": list(functional_impacts or []),
        "mutation_types": [{"curie": "SO:0000159", "name": "deletion"}],
        "annotations_capped": [],
        "match_reasons": list(match_reasons or []),
        "match_type": match_type,
        "identity_status": "unconfirmed",
    }


def _search_response(rows: list[dict], *, discovered_count: int | None = None, display_capped: bool = False) -> dict:
    disc = len(rows) if discovered_count is None else discovered_count
    return {
        "candidates": deepcopy(rows),
        "coverage": {
            "discovered_count": disc,
            "returned_count": len(rows),
            "discovery_limit": 200,
            "display_limit": 20,
            "discovery_capped": False,
            "display_capped": display_capped,
            "database_total": None,
            "detail_missing_count": 0,
        },
    }


class _FakeSqlSession:
    """Read-only SQLAlchemy-like fake session for batched hydration and impact checks."""

    def __init__(
        self,
        *,
        ref_counts: list[tuple[str, int]] | None = None,
        note_rows: list[tuple[str, int, str]] | None = None,
        valid_impacts: set[str] | None = None,
        ref_lookup_rows: list[tuple[int, str, str]] | None = None,
        ref_allele_rows: list[tuple[str, list[str]]] | None = None,
        raise_on_sql: str | None = None,
    ):
        self.ref_counts = list(ref_counts or [])
        self.note_rows = list(note_rows or [])
        self.valid_impacts = {v.casefold() for v in (valid_impacts or ())}
        self.ref_lookup_rows = list(ref_lookup_rows or [])
        self.ref_allele_rows = list(ref_allele_rows or [])
        self.raise_on_sql = raise_on_sql
        self.executed: list[tuple[str, dict]] = []
        self.rolled_back = False
        self.closed = False

    def execute(self, statement, params=None):
        sql = str(statement)
        bound = dict(params or {})
        self.executed.append((sql, bound))
        if self.raise_on_sql and self.raise_on_sql in sql:
            raise TimeoutError(f"simulated failure on {self.raise_on_sql} secret=token-999")
        if "set_config" in sql:
            return SimpleNamespace(fetchall=lambda: [])
        if "FROM matched_refs" in sql:
            return SimpleNamespace(fetchall=lambda: list(self.ref_lookup_rows))
        if "COUNT(DISTINCT ar.references_id)" in sql:
            queried = set(bound.get("allele_curies") or ())
            return SimpleNamespace(
                fetchall=lambda: [r for r in self.ref_counts if r[0] in queried]
            )
        if "public.biologicalentity_note" in sql:
            queried = set(bound.get("allele_curies") or ())
            return SimpleNamespace(
                fetchall=lambda: [r for r in self.note_rows if r[0] in queried]
            )
        if "public.slotannotation_vocabularyterm" in sql:
            impact = str(bound.get("impact") or "").casefold()
            rows = [(impact,)] if impact in self.valid_impacts else []
            return SimpleNamespace(fetchall=lambda: rows)
        if "FROM public.allele_reference ar" in sql:
            probe = int(bound.get("probe") or len(self.ref_allele_rows))
            return SimpleNamespace(fetchall=lambda: list(self.ref_allele_rows)[:probe])
        return SimpleNamespace(fetchall=lambda: [])

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


def _install_context(monkeypatch, db, sessions=()):
    session_iter = iter(sessions)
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
        return next(session_iter, None)

    monkeypatch.setattr(tool, "create_db_session", _next_session)
    monkeypatch.setattr(agr_lookup, "create_db_session", _next_session)
    return tool._unwrap_function_tool_callable(tool.agr_curation_query, "agr_curation_query")


# ---------------------------------------------------------------------------
# 1. biologicalentity_note (mutation_description) hydration
# ---------------------------------------------------------------------------


def test_mutation_description_hydrated_across_search_detail_exact_and_reference(monkeypatch):
    rorc_egfp = _allele_row(
        "MGI:3026635",
        "Rorc<sup>tm2Litt</sup>",
        "targeted mutation 2, Dan R Littman",
        synonyms=["Rorc(gammat)-EGFP"],
        functional_impacts=["amorphic_(null/knockout)", "reporter"],
    )
    rorc_lacz = _allele_row(
        "MGI:4435797",
        "Rorc<sup>tm1a(EUCOMM)Wtsi</sup>",
        "targeted mutation 1a, Wellcome Trust Sanger Institute",
        functional_impacts=["amorphic_(null/knockout)", "reporter"],
    )
    mki67_crexer = _allele_row(
        "MGI:7451128",
        "Mki67<sup>em1(cre/ERT2)Bzsh</sup>",
        "endonuclease-mediated mutation 1, Bin Zhou",
        synonyms=["Ki67-CrexER"],
        functional_impacts=["inducible", "recombinase"],
    )

    class DB:
        def search_allele_candidates(self, symbol, **_kwargs):
            return _search_response([rorc_egfp, rorc_lacz])

        def get_allele_candidate_details(self, curies):
            all_rows = {
                "MGI:3026635": rorc_egfp,
                "MGI:4435797": rorc_lacz,
                "MGI:7451128": mki67_crexer,
            }
            return [deepcopy(all_rows[c]) for c in curies if c in all_rows]

        def map_entity_names_to_curies(self, entity_type, entity_names, taxon_curie):
            if entity_type == "allele" and entity_names == ["Mki67<sup>em1(cre/ERT2)Bzsh</sup>"]:
                return [{"entity_curie": "MGI:7451128", "is_obsolete": False}]
            return []

    note_rows = [
        ("MGI:3026635", 101, "An eGFP cassette was knocked into exon 1gammat of Rorc."),
        ("MGI:4435797", 102, "A promoter-driven lacZ/neo cassette was inserted into Rorc."),
        ("MGI:7451128", 103, "CrexER (Cre-rox-ER-rox) with two rox sites flanking ERT2."),
    ]
    ref_counts = [("MGI:3026635", 217), ("MGI:4435797", 12), ("MGI:7451128", 3)]

    search_sess = _FakeSqlSession(ref_counts=ref_counts, note_rows=note_rows)
    detail_sess = _FakeSqlSession(ref_counts=ref_counts, note_rows=note_rows)
    exact_sess = _FakeSqlSession(ref_counts=ref_counts, note_rows=note_rows)
    ref_lookup_sess = _FakeSqlSession(
        ref_lookup_rows=[(9001, "AGRKB:101000001234567", "He et al., 2021")],
        ref_allele_rows=[("MGI:7451128", ["AGRKB:101000001234567"])],
    )
    ref_hydrate_sess = _FakeSqlSession(ref_counts=ref_counts, note_rows=note_rows)

    query = _install_context(
        monkeypatch,
        DB(),
        [search_sess, detail_sess, exact_sess, ref_lookup_sess, ref_hydrate_sess],
    )

    # 1) search_alleles batches both reference_count and mutation_description in ONE session
    search_res = query(method="search_alleles", allele_symbol="Rorc", data_provider="MGI")
    assert search_res.status == "ok"
    assert search_res.data[0]["mutation_description"] == "An eGFP cassette was knocked into exon 1gammat of Rorc."
    assert search_res.data[0]["reference_count"] == 217
    assert search_res.data[1]["mutation_description"] == "A promoter-driven lacZ/neo cassette was inserted into Rorc."
    assert search_res.data[1]["reference_count"] == 12
    assert search_sess.closed
    note_sqls = [sql for sql, _ in search_sess.executed if "biologicalentity_note" in sql]
    assert len(note_sqls) == 1
    assert "lower(nt.name) = 'mutation_description'" in note_sqls[0]
    assert "NOT n.obsolete" in note_sqls[0]
    assert "NOT n.internal" in note_sqls[0]

    # 2) get_allele_by_id hydrates mutation_description
    detail_res = query(method="get_allele_by_id", allele_id="MGI:7451128")
    assert detail_res.status == "ok"
    assert "Cre-rox-ER-rox" in detail_res.data["mutation_description"]
    assert detail_res.data["reference_count"] == 3

    # 3) get_allele_by_exact_symbol hydrates mutation_description
    exact_res = query(
        method="get_allele_by_exact_symbol",
        allele_symbol="Mki67<em1(cre/ERT2)Bzsh>",
        data_provider="MGI",
    )
    assert exact_res.status == "ok"
    assert exact_res.lookup_status == "success"
    assert "Cre-rox-ER-rox" in exact_res.data[0]["mutation_description"]

    # 4) get_alleles_by_reference hydrates mutation_description
    ref_res = query(method="get_alleles_by_reference", reference_id="PMID:33632818", data_provider="MGI")
    assert ref_res.status == "ok"
    assert "Cre-rox-ER-rox" in ref_res.data[0]["mutation_description"]

    # 5) Stubbed DB (session=None) leaves mutation_description unset cleanly
    stub_res = query(method="get_allele_by_id", allele_id="MGI:7451128")
    assert stub_res.status == "ok"
    assert "mutation_description" not in stub_res.data


def test_mutation_description_respects_env_limits_and_surfaces_sql_errors(monkeypatch, caplog):
    monkeypatch.setenv("AGR_ALLELE_MUTATION_DESCRIPTION_MAX_NOTES", "2")
    monkeypatch.setenv("AGR_ALLELE_MUTATION_DESCRIPTION_MAX_CHARS", "30")
    assert get_allele_mutation_description_max_notes() == 2
    assert get_allele_mutation_description_max_chars() == 30
    assert agr_lookup.allele_mutation_description_max_notes() == 2
    assert agr_lookup.allele_mutation_description_max_chars() == 30

    saa1 = _allele_row("MGI:7586351", "Saa1<sup>em1Cya</sup>", "endonuclease-mediated mutation 1, Cyagen Biosciences")
    saa1_no_note = _allele_row("MGI:9990001", "Saa1<sup>em9Cya</sup>", "endonuclease-mediated mutation 9, Cyagen Biosciences")

    class DB:
        def search_allele_candidates(self, symbol, **_kwargs):
            return _search_response([saa1, saa1_no_note])

    trunc_sess = _FakeSqlSession(
        ref_counts=[("MGI:7586351", 1), ("MGI:9990001", 0)],
        note_rows=[
            ("MGI:7586351", 1, "Exon 1~4 will be selected as target site."),
            ("MGI:7586351", 2, "Exon 1~4 will be selected as target site."),  # duplicate deduped
            ("MGI:7586351", 3, "Second distinct note."),
            ("MGI:7586351", 4, "Third note beyond max_notes."),
        ],
    )
    failing_note_sess = _FakeSqlSession(
        ref_counts=[("MGI:7586351", 1), ("MGI:9990001", 0)],
        raise_on_sql="biologicalentity_note",
    )
    query = _install_context(monkeypatch, DB(), [trunc_sess, failing_note_sess])

    res = query(method="search_alleles", allele_symbol="Saa1", data_provider="MGI")
    assert res.status == "ok"
    desc = res.data[0]["mutation_description"]
    assert len(desc) <= 30
    assert desc.endswith("...")
    assert "mutation_description" in res.data[0]["annotations_capped"]
    assert "mutation_description" not in res.data[1]

    # SQL failure on mutation_description surfaces sanitized error without fabricating notes
    with caplog.at_level("WARNING"):
        err_res = query(method="search_alleles", allele_symbol="Saa1", data_provider="MGI")
    assert err_res.status == "error"
    assert err_res.lookup_status == "transient"
    assert err_res.coverage["mutation_description_unavailable"] is True
    assert err_res.coverage["source_failed"] is True
    assert err_res.coverage["complete"] is False
    assert "mutation_description_hydration_failed" in (err_res.warnings or [])
    assert len(err_res.data) == 2
    assert err_res.data[0]["reference_count"] == 1
    assert "mutation_description" not in err_res.data[0]
    assert "token-999" not in caplog.text
    assert "token-999" not in json.dumps(err_res.model_dump(mode="json"))
    assert classify_tool_result(err_res).operational_code == "lookup_dependency_failure"


def test_mutation_description_preserved_in_allele_candidate_detail_and_prompt(monkeypatch):
    repo_root = find_repo_root(Path(__file__))
    monkeypatch.setenv("AGR_RUNTIME_PACKAGES_DIR", str(repo_root / "packages"))
    schema_discovery.reset_cache()
    try:
        schemas = schema_discovery.discover_agent_schemas(force_reload=True)
        req = DomainValidationRequest(
            request_id="req-rorc",
            validator_binding_id="allele_identity",
            validator_agent={"package_id": "agr.alliance", "agent_id": "allele_validation"},
            target={"domain_pack_id": "agr.alliance.allele", "object_id": "m-1"},
            selected_inputs={"mention": "Rorc(γt)-EGFP"},
            expected_result_fields={"curie": "allele.primary_external_id"},
        )
        runtime = build_compact_validator_runtime([req], result_schema=schemas["AlleleResultEnvelope"])
        payload = {
            "status": "ok",
            "lookup_status": "ambiguous",
            "count": 1,
            "data": [
                {
                    **_allele_row("MGI:3026635", "Rorc<sup>tm2Litt</sup>", "targeted mutation 2, Dan R Littman"),
                    "mutation_description": "An eGFP cassette was knocked into exon 1gammat.",
                    "reference_count": 217,
                }
            ],
            "coverage": {"discovered_count": 1, "returned_count": 1, "display_capped": False, "discovery_capped": False},
        }
        captured = runtime.adapter(
            runtime.contracts["req-rorc"],
            "agr_curation_query",
            {"method": "search_alleles", "allele_symbol": "Rorc(γt)-EGFP"},
            payload,
        )
        assert captured.records[0].result_rows["allele_candidates"]["mutation_description"] == (
            "An eGFP cassette was knocked into exon 1gammat."
        )
        prompt = yaml.safe_load(
            (repo_root / "packages/alliance/agents/allele/prompt.yaml").read_text(encoding="utf-8")
        )["content"]
        assert "mutation_description" in prompt
    finally:
        schema_discovery.reset_cache()


# ---------------------------------------------------------------------------
# 2. Punctuation, scientific glyphs, Greek letters, trailing attribution punct, apostrophes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_query", "expected_hit_variant", "curie", "symbol"),
    [
        ("Myh6\u2010Cre", "Myh6-Cre", "MGI:2386742", "Tg(Myh6-cre)2182Mds"),
        ("Lyz2\u2212Cre", "Lyz2-Cre", "MGI:6729910", "Lyz2<sup>em1(icre)Gpt</sup>"),
        ("5\u00d7FAD", "5xFAD", "MGI:3693208", "Tg(APPSwFlLon,PSEN1*M146L*L286V)6799Vas"),
        ("\u03bcMT", "muMT", "MGI:1857187", "Ighm<sup>tm1Cgn</sup>"),
        ("\u00b5MT", "muMT", "MGI:1857187", "Ighm<sup>tm1Cgn</sup>"),
        ("IL-1\u03b2", "IL-1beta", "MGI:2157396", "Il1b<sup>tm1Yiw</sup>"),
        ("IL-1\u03b2", "IL-1b", "MGI:2157396", "Il1b<sup>tm1Yiw</sup>"),
        ("TNF-\u03b1", "TNF-alpha", "MGI:1857452", "Tnf<sup>tm1Gkl</sup>"),
        ("Rorc(\u03b3t)-EGFP", "Rorc(gammat)-EGFP", "MGI:3026635", "Rorc<sup>tm2Litt</sup>"),
        ("Tcr\u03b4", "Tcrd", "MGI:1857257", "Tcrd<sup>tm1Mom</sup>"),
        ("Ji\u2019nan-1", "Jinan-1", "MGI:7256541", "Ffar4<sup>em2Jnu</sup>"),
    ],
)
def test_literal_allele_query_normalizes_punctuation_glyphs_and_greek_letters(
    monkeypatch, raw_query, expected_hit_variant, curie, symbol
):
    calls: list[str] = []

    class DB:
        def search_allele_candidates(self, query_str, **_kwargs):
            calls.append(query_str)
            if query_str == expected_hit_variant:
                return _search_response([_allele_row(curie, symbol, "mutation, Lab")])
            return _search_response([])

    query = _install_context(monkeypatch, DB(), [])
    monkeypatch.setattr(
        tool,
        "_search_alleles_fuzzy_via_db",
        lambda *_a, **_kw: pytest.fail("Should match normalized literal variant without fuzzy scan"),
    )

    result = query(method="search_alleles", allele_symbol=raw_query, data_provider="MGI")
    assert calls[0] == raw_query
    assert expected_hit_variant in calls
    assert result.status == "ok"
    assert result.count == 1
    assert result.data[0]["curie"] == curie
    assert result.coverage["retrieval_method"] == "literal"
    assert result.coverage["matched_query_variant"] == expected_hit_variant


def test_exact_official_greek_symbol_tried_first_without_rewriting(monkeypatch):
    calls: list[str] = []

    class DB:
        def search_allele_candidates(self, query_str, **_kwargs):
            calls.append(query_str)
            if query_str == "upd3\u2206":
                return _search_response([_allele_row("FB:FBal0241234", "upd3\u2206", "deletion")])
            return _search_response([])

    query = _install_context(monkeypatch, DB(), [])
    result = query(method="search_alleles", allele_symbol="upd3\u2206", data_provider="FB")
    assert calls == ["upd3\u2206"]
    assert result.count == 1
    assert "matched_query_variant" not in result.coverage


def test_attribution_normalizes_trailing_punctuation_and_apostrophes(monkeypatch):
    recorded_attrs: list[str | None] = []
    other = _allele_row("MGI:1", "Ffar4<sup>em1Smoc</sup>", "endonuclease-mediated mutation 1, Shanghai Model Organisms Center", match_type="gene_association")
    jinan = _allele_row("MGI:7256541", "Ffar4<sup>em2Jnu</sup>", "endonuclease-mediated mutation 2, Ji'nan University", match_type="gene_association")

    class DB:
        def search_allele_candidates(self, _symbol, **kwargs):
            recorded_attrs.append(kwargs.get("attribution_hint"))
            return _search_response([other, jinan])

    query = _install_context(monkeypatch, DB(), [])

    # 1) Trailing punctuation stripped before SQL call
    res1 = query(
        method="search_alleles",
        allele_symbol="Lyz2",
        data_provider="MGI",
        allele_attribution="GemPharmatech Co., Ltd.",
    )
    assert res1.status == "ok"
    assert recorded_attrs[-1] == "GemPharmatech Co., Ltd"

    # 2) "Jinan University" matches DB "Ji'nan University" apostrophe-insensitively and boosts rank
    res2 = query(
        method="search_alleles",
        allele_symbol="Ffar4",
        data_provider="MGI",
        allele_attribution="Jinan University.",
    )
    assert recorded_attrs[-1] == "Jinan University"
    assert res2.data[0]["curie"] == "MGI:7256541"
    assert "full_name_attribution_text" in res2.data[0]["match_reasons"]

    # 3) Curly apostrophe "Ji’nan" normalized to ASCII "Ji'nan"
    res3 = query(
        method="search_alleles",
        allele_symbol="Ffar4",
        data_provider="MGI",
        allele_attribution="Ji\u2019nan University",
    )
    assert recorded_attrs[-1] == "Ji'nan University"
    assert res3.data[0]["curie"] == "MGI:7256541"


# ---------------------------------------------------------------------------
# 3. Angle-bracket superscripts in get_allele_by_exact_symbol
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query_symbol", "expected_html", "curie"),
    [
        ("Il22<tm1.1(icre)Stck>", "Il22<sup>tm1.1(icre)Stck</sup>", "MGI:6149339"),
        ("Cd8a<em3Smoc>", "Cd8a<sup>em3Smoc</sup>", "MGI:7288872"),
        ("Ptprc<a>", "Ptprc<sup>a</sup>", "MGI:4819849"),
        ("Il22<tm1\u20101(icre)Stck>", "Il22<sup>tm1-1(icre)Stck</sup>", "MGI:6149339"),
    ],
)
def test_get_allele_by_exact_symbol_supports_angle_bracket_superscripts(
    monkeypatch, query_symbol, expected_html, curie
):
    queried_names: list[str] = []

    class DB:
        def map_entity_names_to_curies(self, entity_type, entity_names, taxon_curie):
            queried_names.extend(entity_names)
            if entity_type == "allele" and taxon_curie == "NCBITaxon:10090" and entity_names == [expected_html]:
                return [{"entity_curie": curie, "is_obsolete": False, "entity": expected_html}]
            return []

        def get_allele_candidate_details(self, identifiers):
            if curie in identifiers:
                return [_allele_row(curie, expected_html, "targeted mutation, Lab")]
            return []

    query = _install_context(monkeypatch, DB(), [])
    result = query(method="get_allele_by_exact_symbol", allele_symbol=query_symbol, data_provider="MGI")
    assert result.status == "ok"
    assert result.lookup_status == "success"
    assert result.count == 1
    assert result.data[0]["curie"] == curie
    assert result.data[0]["symbol"] == expected_html
    assert result.data[0]["matched_variant"] == expected_html
    assert queried_names[0] == query_symbol
    assert expected_html in queried_names


# ---------------------------------------------------------------------------
# 4. gene_symbol="Sst" collision fix + fuzzy/unscoped transgene attribution ranking
# ---------------------------------------------------------------------------


def test_gene_scope_prefers_exact_official_symbol_over_synonym_collision(monkeypatch):
    sst_gene = SimpleNamespace(
        primaryExternalId="MGI:98326",
        taxon="NCBITaxon:10090",
        obsolete=False,
        internal=False,
        geneSymbol=SimpleNamespace(displayText="Sst"),
    )
    lmx1a_gene = SimpleNamespace(
        primaryExternalId="MGI:1888519",
        taxon="NCBITaxon:10090",
        obsolete=False,
        internal=False,
        geneSymbol=SimpleNamespace(displayText="Lmx1a"),
    )
    syn_a = SimpleNamespace(
        primaryExternalId="MGI:111",
        taxon="NCBITaxon:10090",
        obsolete=False,
        internal=False,
        geneSymbol=SimpleNamespace(displayText="GeneA"),
    )
    syn_b = SimpleNamespace(
        primaryExternalId="MGI:222",
        taxon="NCBITaxon:10090",
        obsolete=False,
        internal=False,
        geneSymbol=SimpleNamespace(displayText="GeneB"),
    )
    search_calls = []

    class DB:
        def search_entities(self, **kwargs):
            if kwargs["search_pattern"] == "Sst":
                return [
                    {"entity_curie": "MGI:98326", "entity": "Sst", "match_type": "exact", "is_obsolete": False},
                    {"entity_curie": "MGI:1888519", "entity": "sst", "match_type": "exact", "is_obsolete": False},
                ]
            return [
                {"entity_curie": "MGI:111", "entity": "SharedAlias", "match_type": "exact", "is_obsolete": False},
                {"entity_curie": "MGI:222", "entity": "SharedAlias", "match_type": "exact", "is_obsolete": False},
            ]

        def get_gene(self, identifier):
            return {
                "MGI:98326": sst_gene,
                "MGI:1888519": lmx1a_gene,
                "MGI:111": syn_a,
                "MGI:222": syn_b,
            }.get(identifier)

        def search_allele_candidates(self, symbol, **kwargs):
            search_calls.append((symbol, kwargs))
            return _search_response([_allele_row("MGI:4838416", "Sst<sup>tm2.1(cre)Zjh</sup>", "targeted mutation 2.1, Z Josh Huang")])

    query = _install_context(monkeypatch, DB(), [])

    # Sst resolves cleanly to MGI:98326 despite Lmx1a synonym "sst"
    res = query(method="search_alleles", gene_symbol="Sst", data_provider="MGI")
    assert res.status == "ok"
    assert res.coverage["gene_scope"]["status"] == "resolved"
    assert res.coverage["gene_scope"]["canonical_id"] == "MGI:98326"
    assert search_calls[-1][1]["gene_identifier"] == "MGI:98326"

    # Genuine 2-synonym collision (0 official symbol matches) remains ambiguous
    amb = query(method="search_alleles", gene_symbol="SharedAlias", data_provider="MGI")
    assert amb.coverage["gene_scope"]["status"] == "ambiguous"
    assert amb.coverage["allele_search_performed"] is False


def test_fuzzy_unscoped_transgene_query_ranks_by_attribution_before_display_cap(monkeypatch):
    # Simulate 25 fuzzy matches where rank-22 transgene Tg(Lyz2-icre)1Gpt has genes=[]
    # and GemPharmatech attribution; limit=5 must surface it at rank #1!
    fuzzy_matches = [
        {"entity_curie": f"MGI:900{i:02d}", "entity": f"Lyz2-other-{i}", "match_type": "fuzzy_symbol"}
        for i in range(21)
    ] + [
        {"entity_curie": "MGI:8376903", "entity": "Tg(Lyz2-icre)1Gpt", "match_type": "fuzzy_symbol"},
        {"entity_curie": "MGI:7300667", "entity": "Igs2<sup>em54(Myh6-icre)Gpt</sup>", "match_type": "fuzzy_symbol"},
    ]
    details = {
        f"MGI:900{i:02d}": _allele_row(f"MGI:900{i:02d}", f"Lyz2<sup>tm{i}Other</sup>", f"mutation {i}, Other Lab", genes=[])
        for i in range(21)
    }
    details["MGI:8376903"] = _allele_row(
        "MGI:8376903",
        "Tg(Lyz2-icre)1Gpt",
        "transgene insertion 1, GemPharmatech Co., Ltd",
        genes=[],
    )
    details["MGI:7300667"] = _allele_row(
        "MGI:7300667",
        "Igs2<sup>em54(Myh6-icre)Gpt</sup>",
        "endonuclease-mediated mutation 54, GemPharmatech Co., Ltd",
        genes=[{"curie": "MGI:5461148", "symbol": "Igs2", "relation": "is_allele_of"}],
    )

    class DB:
        def search_allele_candidates(self, *_args, **_kwargs):
            return _search_response([])

    query = _install_context(monkeypatch, DB(), [])
    monkeypatch.setattr(tool, "_search_alleles_fuzzy_via_db", lambda *_a, **_kw: fuzzy_matches)
    monkeypatch.setattr(tool, "_fetch_allele_details_bulk", lambda *_a, **_kw: (details, {}))

    res = query(
        method="search_alleles",
        allele_symbol="Lyz2\u2010Cre",
        data_provider="MGI",
        allele_attribution="GemPharmatech Co., Ltd.",
        limit=5,
        discovery_limit=50,
    )
    assert res.status == "ok"
    assert res.coverage["retrieval_method"] == "fuzzy_trigram"
    assert res.coverage["display_capped"] is True
    assert res.coverage["unsupported_hints"] == []
    assert [row["curie"] for row in res.data[:2]] == ["MGI:8376903", "MGI:7300667"]
    assert "full_name_attribution_text" in res.data[0]["match_reasons"]
    assert res.data[0]["genes"] == []


# ---------------------------------------------------------------------------
# 5a. Warning on unrecognized allele_functional_impact
# ---------------------------------------------------------------------------


def test_unrecognized_allele_functional_impact_emits_clear_warning_and_suggestion(monkeypatch):
    row = _allele_row("MGI:7288872", "Cd8a<sup>em3Smoc</sup>", "endonuclease-mediated mutation 3, SMOC", functional_impacts=["amorphic_(null/knockout)"])

    class DB:
        def search_allele_candidates(self, *_args, **_kwargs):
            return _search_response([row])

    # 1) Typo "amorphic_(null/knout)" emits warning + suggestion + unsupported_hints
    sess_invalid = _FakeSqlSession(ref_counts=[("MGI:7288872", 1)], valid_impacts={"amorphic_(null/knockout)"})
    # 2) Live-DB-only future term "custom_db_impact" is accepted when DB confirms it
    sess_db_valid = _FakeSqlSession(ref_counts=[("MGI:7288872", 1)], valid_impacts={"custom_db_impact"})
    # 3) Known built-in term "conditional_ready" needs no DB check and emits no warning
    sess_known = _FakeSqlSession(ref_counts=[("MGI:7288872", 1)])
    query = _install_context(monkeypatch, DB(), [sess_invalid, sess_db_valid, sess_known])

    typo_res = query(
        method="search_alleles",
        allele_symbol="Cd8a",
        data_provider="MGI",
        allele_functional_impact="amorphic_(null/knout)",
    )
    assert typo_res.status == "ok"
    assert "unrecognized_allele_functional_impact:amorphic_(null/knout)" in (typo_res.warnings or [])
    assert "allele_functional_impact" in typo_res.coverage["unsupported_hints"]
    assert typo_res.coverage["unrecognized_functional_impact"] == "amorphic_(null/knout)"
    assert "amorphic_(null/knockout)" in typo_res.message
    assert "unrecognized allele_functional_impact" in typo_res.lookup_attempts[0]["explanation"]

    db_valid_res = query(
        method="search_alleles",
        allele_symbol="Cd8a",
        data_provider="MGI",
        allele_functional_impact="custom_db_impact",
    )
    assert db_valid_res.warnings is None
    assert db_valid_res.coverage["unsupported_hints"] == []

    known_res = query(
        method="search_alleles",
        allele_symbol="Cd8a",
        data_provider="MGI",
        allele_functional_impact="conditional_ready",
    )
    assert known_res.warnings is None
    assert known_res.coverage["unsupported_hints"] == []
    assert not any("slotannotation_vocabularyterm" in sql for sql, _ in sess_known.executed)


# ---------------------------------------------------------------------------
# 5b. _allele_search_summary: no gene-call conflation, no duplicate-CURIE double-counting
# ---------------------------------------------------------------------------


def test_allele_search_summary_excludes_gene_calls_and_deduplicates_repeated_alleles(monkeypatch):
    repo_root = find_repo_root(Path(__file__))
    monkeypatch.setenv("AGR_RUNTIME_PACKAGES_DIR", str(repo_root / "packages"))
    schema_discovery.reset_cache()
    try:
        schemas = schema_discovery.discover_agent_schemas(force_reload=True)
        req = DomainValidationRequest(
            request_id="req-ai47",
            validator_binding_id="allele_identity",
            validator_agent={"package_id": "agr.alliance", "agent_id": "allele_validation"},
            target={"domain_pack_id": "agr.alliance.allele", "object_id": "m-ai47"},
            selected_inputs={"mention": "Ai47"},
            expected_result_fields={"curie": "allele.primary_external_id"},
        )
        runtime = build_compact_validator_runtime([req], result_schema=schemas["AlleleResultEnvelope"])
        contract = runtime.contracts["req-ai47"]

        # 1) Non-allele search_genes (3 gene rows) MUST NOT inflate allele counts or search_incomplete
        gene_payload = {
            "status": "ok",
            "lookup_status": "ambiguous",
            "count": 3,
            "data": [
                {"curie": "MGI:96543", "symbol": "Il1b"},
                {"curie": "MGI:96544", "symbol": "Il1b-ps1"},
                {"curie": "MGI:96545", "symbol": "Il1b-ps2"},
            ],
            "coverage": {"returned_count": 3, "complete": True, "result_capped": False},
        }
        gene_capture = runtime.adapter(
            contract, "agr_curation_query", {"method": "search_genes", "gene_symbol": "Il1b"}, gene_payload
        )
        runtime.workspace.record_lookup(
            "req-ai47", call_id="gene-call", attempt=gene_capture.attempt, records=gene_capture.records
        )

        # 2) Prefetch search_alleles_bulk + follow-up search_alleles BOTH return MGI:5750793
        ai47_row = _allele_row("MGI:5750793", "Gt(ROSA)26Sor<sup>tm47(CAG-EGFP*)Hze</sup>", "targeted mutation 47, Hongkui Zeng")
        bulk_payload = {
            "status": "ok",
            "lookup_status": "ambiguous",
            "data": {
                "items": [
                    {
                        "input": "Ai47",
                        "lookup_status": "ambiguous",
                        "results": [ai47_row],
                        "coverage": {"discovered_count": 1, "returned_count": 1, "display_capped": False, "discovery_capped": False},
                    }
                ]
            },
        }
        bulk_capture = runtime.adapter(
            contract, "agr_curation_query", {"method": "search_alleles_bulk", "allele_symbols": ["Ai47"]}, bulk_payload
        )
        refs1 = runtime.workspace.record_lookup(
            "req-ai47", call_id="bulk-call", attempt=bulk_capture.attempt, records=bulk_capture.records
        )

        single_payload = {
            "status": "ok",
            "lookup_status": "ambiguous",
            "count": 1,
            "data": [ai47_row],
            "coverage": {"discovered_count": 1, "returned_count": 1, "display_capped": False, "discovery_capped": False},
        }
        single_capture = runtime.adapter(
            contract, "agr_curation_query", {"method": "search_alleles", "allele_symbol": "Ai47"}, single_payload
        )
        runtime.workspace.record_lookup(
            "req-ai47", call_id="single-call", attempt=single_capture.attempt, records=single_capture.records
        )

        assembled = runtime.assemble({
            "request_id": "req-ai47",
            "status": "unresolved",
            "explanation": "Single Ai47 synonym candidate retained pending confirmation.",
            "candidates": [
                {"record_ref": refs1[0], "disposition": "plausible", "explanation": "Exact synonym Ai47."}
            ],
        })
        assert assembled.search_summary.model_dump() == {
            "discovered_count": 1,
            "displayed_count": 1,
            "assessed_count": 1,
            "retained_count": 1,
            "resolved_count": 0,
            "search_incomplete": False,
        }
        assert validator_failure_classification(assembled) == "unresolved"

        # Direct helper call with only non-allele attempt reports search_incomplete=True and 0 discovered
        direct = _allele_search_summary([gene_capture.attempt], [], "unresolved")
        assert direct == {
            "discovered_count": 0,
            "displayed_count": 0,
            "assessed_count": 0,
            "retained_count": 0,
            "resolved_count": 0,
            "search_incomplete": True,
        }
    finally:
        schema_discovery.reset_cache()


# ---------------------------------------------------------------------------
# 5c. compact_runtime.py result_offset paging past display-capped buffers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_compact_runtime_result_offset_on_display_capped_buffer_never_claims_complete():
    contract = DecisionContract(
        DomainValidationRequest(
            request_id="req-tlr4",
            validator_binding_id="identity",
            validator_agent={"package_id": "fixture", "agent_id": "identity"},
            target={"domain_pack_id": "fixture", "object_id": "tlr4"},
            expected_result_fields={"identifier": "identity.id"},
        ),
        profile_mapped=True,
    )

    def _adapter(_contract, name, arguments, payload):
        return CapturedValidatorLookup(
            attempt=ValidatorLookupAttempt(
                provider=name,
                method=arguments["method"],
                query=arguments,
                result_count=len(payload["data"]),
                outcome="ambiguous",
                coverage=payload.get("coverage"),
            ),
            records=[
                CanonicalValidatorRecord(
                    candidate=ValidatorCandidate(value=row["curie"]),
                    values={"identifier": row["curie"]},
                    source_path=f"/data/{idx}",
                )
                for idx, row in enumerate(payload["data"])
            ],
        )

    capped_payload = {
        "returned_count": 3,
        "data": [{"curie": f"MGI:{i}"} for i in range(3)],
        "coverage": {
            "discovered_count": 8,
            "returned_count": 3,
            "display_limit": 3,
            "display_capped": True,
            "discovery_capped": False,
        },
    }
    uncapped_payload = {
        "returned_count": 3,
        "data": [{"curie": f"MGI:{i}"} for i in range(3)],
        "coverage": {
            "discovered_count": 3,
            "returned_count": 3,
            "display_limit": 20,
            "display_capped": False,
            "discovery_capped": False,
        },
    }

    async def _invoke(_ctx, arguments):
        parsed = json.loads(arguments)
        return json.dumps(capped_payload if parsed.get("limit") == 3 else uncapped_payload)

    tool_obj = SimpleNamespace(
        name="lookup",
        params_json_schema={"type": "object", "properties": {"method": {"type": "string"}}},
        on_invoke_tool=_invoke,
    )
    runtime = CompactValidatorRuntime([contract], _adapter)
    wrapped = runtime.wrap_lookup_tool(tool_obj)

    # Schema clearly warns that lookup_ref/result_offset cannot read past display_capped
    assert "display_capped" in wrapped.params_json_schema["properties"]["lookup_ref"]["description"]
    assert "display_capped" in wrapped.params_json_schema["properties"]["result_offset"]["description"]

    first = json.loads(
        await wrapped.on_invoke_tool(
            tool_context("lookup", tool_call_id="call-capped"),
            json.dumps({"method": "search_alleles", "limit": 3}),
        )
    )
    lookup_ref = first["validator_lookup_refs"][0]["lookup_ref"]

    # 1) Paging inside buffered rows (offset=1 of 3 buffered of 8 discovered) returns rows 1..2 with complete=False
    mid_page = json.loads(
        await wrapped.on_invoke_tool(
            tool_context("lookup", tool_call_id="call-mid"),
            json.dumps({"method": "search_alleles", "lookup_ref": lookup_ref, "result_offset": 1}),
        )
    )
    assert [row["curie"] for row in mid_page["data"]] == ["MGI:1", "MGI:2"]
    assert [ref["value"] for ref in mid_page["validator_record_refs"]] == ["MGI:1", "MGI:2"]
    assert mid_page["result_page"]["complete"] is False
    assert mid_page["result_page"]["provider_capped"] is True
    assert mid_page["result_page"]["discovered_count"] == 8
    assert "higher limit" in mid_page["result_page"]["instructions"]

    # 2) Paging at buffer end (offset=3 on 3/8 capped lookup) MUST NOT report complete=True
    end_page = json.loads(
        await wrapped.on_invoke_tool(
            tool_context("lookup", tool_call_id="call-end"),
            json.dumps({"method": "search_alleles", "lookup_ref": lookup_ref, "result_offset": 3}),
        )
    )
    assert end_page["data"] == []
    assert end_page["result_page"]["returned_items"] == 0
    assert end_page["result_page"]["complete"] is False
    assert end_page["result_page"]["provider_capped"] is True
    assert end_page["result_page"]["discovered_count"] == 8
    assert "without lookup_ref" in end_page["result_page"]["instructions"]

    # 3) Paging strictly past buffer end (offset=5 on 3/8 capped lookup) raises clear recovery guidance
    with pytest.raises(ValueError, match="display-capped.*higher limit"):
        await wrapped.on_invoke_tool(
            tool_context("lookup", tool_call_id="call-past"),
            json.dumps({"method": "search_alleles", "lookup_ref": lookup_ref, "result_offset": 5}),
        )

    # 4) Uncapped lookup paging still reports complete=True
    second = json.loads(
        await wrapped.on_invoke_tool(
            tool_context("lookup", tool_call_id="call-uncapped"),
            json.dumps({"method": "search_alleles", "limit": 20}),
        )
    )
    uncapped_ref = second["validator_lookup_refs"][0]["lookup_ref"]
    uncapped_page = json.loads(
        await wrapped.on_invoke_tool(
            tool_context("lookup", tool_call_id="call-uncapped-page"),
            json.dumps({"method": "search_alleles", "lookup_ref": uncapped_ref, "result_offset": 3}),
        )
    )
    assert uncapped_page["result_page"]["complete"] is True
    assert "provider_capped" not in uncapped_page["result_page"]

    # 5) Prefetched display-capped lookup also tracks cap_info
    seeded = runtime.seed_prefetched_lookup(
        ["req-tlr4"],
        tool_name="lookup",
        arguments={"method": "search_alleles", "limit": 3},
        payload=capped_payload,
        call_id="prefetch-capped",
    )
    seeded_page = json.loads(
        await wrapped.on_invoke_tool(
            tool_context("lookup", tool_call_id="call-prefetch-end"),
            json.dumps({"method": "search_alleles", "lookup_ref": seeded["lookup_ref"], "result_offset": 3}),
        )
    )
    assert seeded_page["result_page"]["complete"] is False
    assert seeded_page["result_page"]["provider_capped"] is True
