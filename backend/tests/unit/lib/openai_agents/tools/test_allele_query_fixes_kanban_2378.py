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

    def _adapter(_contract, name, arguments, payload, **_kwargs):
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
    with pytest.raises(ValueError, match="provider-capped.*higher limit"):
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
    assert "discovery_limit" not in seeded_page["result_page"]["instructions"]
    assert "discovery_limit" not in wrapped.params_json_schema["properties"]["lookup_ref"]["description"]

    # 6) discovery_capped=True (even with display_capped=False) marks page incomplete & provider_capped
    discovery_capped_payload = {
        "returned_count": 2,
        "data": [{"curie": "MGI:10"}, {"curie": "MGI:11"}],
        "coverage": {
            "discovered_count": 2,
            "returned_count": 2,
            "display_limit": 20,
            "display_capped": False,
            "discovery_capped": True,
        },
    }
    seeded_disc = runtime.seed_prefetched_lookup(
        ["req-tlr4"],
        tool_name="lookup",
        arguments={"method": "search_alleles", "limit": 20},
        payload=discovery_capped_payload,
        call_id="prefetch-discovery-capped",
    )
    disc_page = json.loads(
        await wrapped.on_invoke_tool(
            tool_context("lookup", tool_call_id="call-disc-end"),
            json.dumps({"method": "search_alleles", "lookup_ref": seeded_disc["lookup_ref"], "result_offset": 2}),
        )
    )
    assert disc_page["result_page"]["complete"] is False
    assert disc_page["result_page"]["provider_capped"] is True
    assert "discovery_limit" not in disc_page["result_page"]["instructions"]


# ---------------------------------------------------------------------------
# 6. Round 1 review regression coverage
# ---------------------------------------------------------------------------


def test_gene_scoped_literal_normalization_triggers_when_initial_query_returns_gene_association_only(
    monkeypatch,
):
    gene_only = _allele_row(
        "MGI:90001",
        "Il1b<sup>tm1Other</sup>",
        "targeted mutation 1, Other Lab",
        match_type="gene_association",
    )
    literal_hit = _allele_row(
        "MGI:2157396",
        "Il1b<sup>tm1Yiw</sup>",
        "targeted mutation 1, Yoichiro Iwakura",
        synonyms=["IL-1b KO"],
        match_type="contains",
    )
    seen_symbols: list[str] = []

    class DB:
        def get_gene(self, identifier):
            if identifier == "MGI:96543":
                return SimpleNamespace(
                    primaryExternalId="MGI:96543",
                    taxon="NCBITaxon:10090",
                    obsolete=False,
                    internal=False,
                    geneSymbol=SimpleNamespace(displayText="Il1b"),
                )
            return None

        def search_allele_candidates(self, query_str, **kwargs):
            seen_symbols.append(query_str)
            assert kwargs.get("gene_identifier") == "MGI:96543"
            if query_str == "IL-1b":
                return _search_response([literal_hit, gene_only])
            return _search_response([gene_only])

    query = _install_context(monkeypatch, DB(), [])
    result = query(
        method="search_alleles",
        allele_symbol="IL-1\u03b2",
        gene_id="MGI:96543",
        data_provider="MGI",
    )
    assert result.status == "ok"
    assert seen_symbols[0] == "IL-1\u03b2"
    assert "IL-1b" in seen_symbols
    assert result.data[0]["curie"] == "MGI:2157396"
    assert result.coverage["matched_query_variant"] == "IL-1b"


def test_preserve_literal_tier_does_not_reorder_sql_matches_and_preserves_client_tier_order():
    # 1) When SQL already matched attribution, preserve_literal_tier=True must NOT reorder rows
    exact_other = _allele_row(
        "MGI:1",
        "Ffar4<sup>tm1Other</sup>",
        "targeted mutation 1, Other Lab",
        match_type="exact",
        match_reasons=["exact_symbol"],
    )
    gene_assoc_sql_attr = _allele_row(
        "MGI:2",
        "Ffar4<sup>em2Jnu</sup>",
        "endonuclease-mediated mutation 2, Ji'nan University",
        match_type="gene_association",
        match_reasons=["gene_association", "full_name_attribution_text"],
    )
    kept = tool._apply_allele_attribution_ranking(
        [deepcopy(exact_other), deepcopy(gene_assoc_sql_attr)],
        "Ji'nan University",
        preserve_literal_tier=True,
    )
    assert [row["curie"] for row in kept] == ["MGI:1", "MGI:2"]

    # 2) When Python adds a NEW apostrophe-insensitive attribution match on a tier-3/4 row,
    #    exact (tier=1, clamped to 2) still ranks alongside tier=2, and hint count breaks ties
    #    per client allele_candidates.py:258-261: (min(rank, 2), -(attr+impact+gene), rank, idx).
    exact_no_hints = _allele_row(
        "MGI:10",
        "Ffar4<sup>em1Other</sup>",
        "mutation 1, Other Lab",
        match_type="exact",
        match_reasons=["exact_symbol"],
    )
    gene_assoc_new_attr = _allele_row(
        "MGI:11",
        "Ffar4<sup>em2Jnu</sup>",
        "endonuclease-mediated mutation 2, Ji'nan University",
        match_type="gene_association",
        match_reasons=["gene_association"],
    )
    contains_new_attr = _allele_row(
        "MGI:12",
        "Ffar4<sup>em3Jnu</sup>",
        "endonuclease-mediated mutation 3, Ji'nan University",
        match_type="contains",
        match_reasons=["contains_synonym"],
    )
    reranked = tool._apply_allele_attribution_ranking(
        [deepcopy(exact_no_hints), deepcopy(gene_assoc_new_attr), deepcopy(contains_new_attr)],
        "Jinan University",
        preserve_literal_tier=True,
    )
    # exact (min(1,2)=1 -> actually min(1,2)=1) stays BEFORE contains/gene_assoc (min(3,2)=2 / min(4,2)=2)
    assert [row["curie"] for row in reranked] == ["MGI:10", "MGI:12", "MGI:11"]
    assert "full_name_attribution_text" in reranked[1]["match_reasons"]
    assert "full_name_attribution_text" in reranked[2]["match_reasons"]


@pytest.mark.parametrize(
    ("query_attr", "db_name"),
    [
        ("Jinan University", "endonuclease-mediated mutation 2, Ji'nan University"),
        ("Ji'nan University", "endonuclease-mediated mutation 2, Jinan University"),
    ],
)
def test_apostrophe_attribution_reranks_before_display_cap_in_both_directions(
    monkeypatch, query_attr, db_name
):
    other1 = _allele_row("MGI:1", "Ffar4<sup>em1A</sup>", "mutation 1, Lab A", match_type="gene_association")
    other2 = _allele_row("MGI:2", "Ffar4<sup>em2B</sup>", "mutation 2, Lab B", match_type="gene_association")
    target = _allele_row("MGI:7256541", "Ffar4<sup>em2Jnu</sup>", db_name, match_type="gene_association")
    all_rows = [other1, other2, target]
    requested_limits: list[int] = []

    class DB:
        def search_allele_candidates(self, _symbol, **kwargs):
            lim = kwargs["limit"]
            requested_limits.append(lim)
            sliced = all_rows[:lim]
            return _search_response(
                sliced,
                discovered_count=len(all_rows),
                display_capped=len(sliced) < len(all_rows),
            )

    query = _install_context(monkeypatch, DB(), [])
    res = query(
        method="search_alleles",
        allele_symbol="Ffar4",
        data_provider="MGI",
        allele_attribution=query_attr,
        limit=1,
        discovery_limit=50,
    )
    assert res.status == "ok"
    assert requested_limits == [50]
    assert len(res.data) == 1
    assert res.data[0]["curie"] == "MGI:7256541"
    assert "full_name_attribution_text" in res.data[0]["match_reasons"]
    assert res.coverage["discovered_count"] == 3
    assert res.coverage["returned_count"] == 1
    assert res.coverage["display_limit"] == 1
    assert res.coverage["display_capped"] is True


def test_mixed_spelling_attribution_ranks_consistently_across_display_limits(monkeypatch):
    # MGI:1 matched SQL attribution ("Jinan University", no impact);
    # MGI:2 has apostrophe spelling ("Ji'nan University") PLUS functional_impact match.
    # Both limit=1 and limit=2 must rank MGI:2 first.
    mgi_1 = _allele_row(
        "MGI:1",
        "Ffar4<sup>em1Jnu</sup>",
        "endonuclease-mediated mutation 1, Jinan University",
        match_type="gene_association",
        match_reasons=["gene_association", "full_name_attribution_text"],
    )
    mgi_2 = _allele_row(
        "MGI:2",
        "Ffar4<sup>em2Jnu</sup>",
        "endonuclease-mediated mutation 2, Ji'nan University",
        match_type="gene_association",
        match_reasons=["gene_association", "structured_functional_impact"],
    )
    all_rows = [mgi_1, mgi_2]

    class DB:
        def search_allele_candidates(self, _symbol, **kwargs):
            lim = kwargs["limit"]
            sliced = all_rows[:lim]
            return _search_response(
                sliced,
                discovered_count=len(all_rows),
                display_capped=len(sliced) < len(all_rows),
            )

    query = _install_context(monkeypatch, DB(), [])
    res_lim1 = query(
        method="search_alleles",
        allele_symbol="Ffar4",
        data_provider="MGI",
        allele_attribution="Jinan University",
        allele_functional_impact="amorphic_(null/knockout)",
        limit=1,
        discovery_limit=50,
    )
    res_lim2 = query(
        method="search_alleles",
        allele_symbol="Ffar4",
        data_provider="MGI",
        allele_attribution="Jinan University",
        allele_functional_impact="amorphic_(null/knockout)",
        limit=2,
        discovery_limit=50,
    )
    assert res_lim1.data[0]["curie"] == "MGI:2"
    assert res_lim1.coverage["display_capped"] is True
    assert res_lim1.coverage["display_limit"] == 1
    assert [row["curie"] for row in res_lim2.data] == ["MGI:2", "MGI:1"]
    assert res_lim2.coverage["display_capped"] is False


def test_functional_impact_skipped_no_session_reports_unverified_not_invalid(monkeypatch):
    row = _allele_row("MGI:7288872", "Cd8a<sup>em3Smoc</sup>", "mutation 3, SMOC")

    class DB:
        def search_allele_candidates(self, *_args, **_kwargs):
            return _search_response([row])

    query = _install_context(monkeypatch, DB(), [])
    res = query(
        method="search_alleles",
        allele_symbol="Cd8a",
        data_provider="MGI",
        allele_functional_impact="custom_db_impact",
    )
    assert res.status == "ok"
    assert "functional_impact_verification_unavailable:custom_db_impact" in (res.warnings or [])
    assert not any(w.startswith("unrecognized_allele_functional_impact:") for w in (res.warnings or []))
    assert res.coverage["functional_impact_verification_unavailable"] is True
    assert "unrecognized_functional_impact" not in res.coverage


def test_get_allele_by_exact_symbol_multi_variant_does_not_poison_seen_curies(monkeypatch):
    curie = "MGI:6149339"
    html_symbol = "Il22<sup>tm1.1(icre)Stck</sup>"
    angle_symbol = "Il22<tm1.1(icre)Stck>"

    class DB:
        def map_entity_names_to_curies(self, entity_type, entity_names, taxon_curie):
            # Both raw angle-bracket and HTML variants resolve to the same CURIE via synonym/symbol mapping
            if entity_type == "allele" and taxon_curie == "NCBITaxon:10090":
                return [{"entity_curie": curie, "is_obsolete": False, "entity": entity_names[0]}]
            return []

        def get_allele_candidate_details(self, identifiers):
            if curie in identifiers:
                return [_allele_row(curie, html_symbol, "targeted mutation 1.1, Brigitta Stockinger")]
            return []

    query = _install_context(monkeypatch, DB(), [])
    res = query(method="get_allele_by_exact_symbol", allele_symbol=angle_symbol, data_provider="MGI")
    assert res.status == "ok"
    assert res.lookup_status == "success"
    assert res.count == 1
    assert res.data[0]["curie"] == curie
    assert res.data[0]["symbol"] == html_symbol
    assert res.data[0]["matched_variant"] == html_symbol
    assert res.coverage.get("excluded_inactive_count", 0) == 0


def test_functional_impact_db_check_error_surfaces_dependency_failure_and_rollback_abort(
    monkeypatch, caplog
):
    row = _allele_row("MGI:7288872", "Cd8a<sup>em3Smoc</sup>", "mutation 3, SMOC")

    class DB:
        def search_allele_candidates(self, *_args, **_kwargs):
            return _search_response([row])

    failing_impact_sess = _FakeSqlSession(
        ref_counts=[("MGI:7288872", 2)],
        note_rows=[("MGI:7288872", 1, "Exon 3 deleted.")],
        raise_on_sql="slotannotation_vocabularyterm",
    )
    query = _install_context(monkeypatch, DB(), [failing_impact_sess])
    with caplog.at_level("WARNING"):
        err_res = query(
            method="search_alleles",
            allele_symbol="Cd8a",
            data_provider="MGI",
            allele_functional_impact="custom_unknown_term",
        )
    assert err_res.status == "error"
    assert err_res.lookup_status == "transient"
    assert err_res.coverage["functional_impact_check_unavailable"] is True
    assert err_res.coverage["source_failed"] is True
    assert err_res.coverage["complete"] is False
    assert "functional_impact_check_failed" in (err_res.warnings or [])
    assert "token-999" not in caplog.text
    assert "token-999" not in json.dumps(err_res.model_dump(mode="json"))
    assert classify_tool_result(err_res).operational_code == "lookup_dependency_failure"

    # Rollback/timeout-restore failure aborts subsequent queries instead of running without timeout
    class _BrokenRollbackSession(_FakeSqlSession):
        def rollback(self):
            raise RuntimeError("connection dropped secret=rollback-999")

    broken_sess = _BrokenRollbackSession(raise_on_sql="COUNT(DISTINCT ar.references_id)")
    monkeypatch.setattr(agr_lookup, "create_db_session", lambda _db: broken_sess)
    outcome = agr_lookup.hydrate_allele_supplementary_facts(
        object(),
        [deepcopy(row)],
        check_functional_impact="custom_unknown_term",
    )
    assert outcome["reference_count"]["status"] == "error"
    assert outcome["mutation_description"]["status"] == "error"
    assert outcome["functional_impact_check"]["status"] == "error"
    # Neither mutation_description nor functional_impact SQL should have executed after failed rollback
    executed_sql = "\n".join(sql for sql, _ in broken_sess.executed)
    assert "biologicalentity_note" not in executed_sql
    assert "slotannotation_vocabularyterm" not in executed_sql


def test_allele_fast_path_rejects_list_annotations_capped_and_allows_empty():
    from agr_ai_curation_alliance.compact_contracts import _check_allele_eligibility

    req = DomainValidationRequest(
        request_id="req-fp",
        validator_binding_id="allele_identity",
        validator_agent={"package_id": "agr.alliance", "agent_id": "allele_validation"},
        target={"domain_pack_id": "agr.alliance.allele", "object_id": "m-1"},
        selected_inputs={"mention": "Saa1 KO"},
        expected_result_fields={"curie": "allele.primary_external_id"},
    )
    attempt = ValidatorLookupAttempt(
        provider="agr_curation_query",
        method="search_alleles",
        query={"method": "search_alleles", "allele_symbol": "Saa1"},
        result_count=1,
        outcome="ambiguous",
        coverage={"discovered_count": 1, "returned_count": 1, "display_capped": False, "discovery_capped": False},
    )

    capped_rec = CanonicalValidatorRecord(
        candidate=ValidatorCandidate(
            value="MGI:7586351",
            details={"source_record": {"annotations_capped": ["mutation_description"], "match_type": "exact"}},
        ),
        values={"curie": "MGI:7586351", "annotations_capped": ["mutation_description"]},
        source_path="/data/0",
    )
    assert _check_allele_eligibility(req, [attempt], [("rec-1", capped_rec)], {}) == "allele_annotations_capped"

    uncapped_rec = CanonicalValidatorRecord(
        candidate=ValidatorCandidate(
            value="MGI:7586351",
            details={"source_record": {"annotations_capped": [], "match_type": "exact"}},
        ),
        values={"curie": "MGI:7586351", "annotations_capped": []},
        source_path="/data/0",
    )
    assert _check_allele_eligibility(req, [attempt], [("rec-1", uncapped_rec)], {}) is None


def test_allele_search_summary_gene_exclusion_and_capped_dedup_and_supersession(monkeypatch):
    repo_root = find_repo_root(Path(__file__))
    monkeypatch.setenv("AGR_RUNTIME_PACKAGES_DIR", str(repo_root / "packages"))
    schema_discovery.reset_cache()
    try:
        schemas = schema_discovery.discover_agent_schemas(force_reload=True)
        req = DomainValidationRequest(
            request_id="req-summary",
            validator_binding_id="allele_identity",
            validator_agent={"package_id": "agr.alliance", "agent_id": "allele_validation"},
            target={"domain_pack_id": "agr.alliance.allele", "object_id": "m-summary"},
            selected_inputs={"mention": "Tlr4 KO"},
            expected_result_fields={"curie": "allele.primary_external_id"},
        )

        # (a) 1 allele + 1 gene, only the gene candidate assessed as excluded -> allele NOT assessed!
        rt_a = build_compact_validator_runtime([req], result_schema=schemas["AlleleResultEnvelope"])
        contract_a = rt_a.contracts["req-summary"]
        gene_cap = rt_a.adapter(
            contract_a,
            "agr_curation_query",
            {"method": "search_genes", "gene_symbol": "Tlr4"},
            {
                "status": "ok",
                "lookup_status": "ambiguous",
                "count": 1,
                "data": [{"curie": "MGI:98765", "symbol": "Tlr4"}],
                "coverage": {"returned_count": 1, "complete": True, "result_capped": False},
            },
        )
        gene_refs = rt_a.workspace.record_lookup(
            "req-summary", call_id="call-gene", attempt=gene_cap.attempt, records=gene_cap.records
        )
        allele_cap = rt_a.adapter(
            contract_a,
            "agr_curation_query",
            {"method": "search_alleles", "allele_symbol": "Tlr4"},
            {
                "status": "ok",
                "lookup_status": "ambiguous",
                "count": 1,
                "data": [_allele_row("MGI:2386742", "Tlr4<sup>tm1Aki</sup>", "mutation 1, Akira")],
                "coverage": {"discovered_count": 1, "returned_count": 1, "display_capped": False, "discovery_capped": False},
            },
        )
        rt_a.workspace.record_lookup(
            "req-summary", call_id="call-allele", attempt=allele_cap.attempt, records=allele_cap.records
        )
        assembled_a = rt_a.assemble({
            "request_id": "req-summary",
            "status": "unresolved",
            "explanation": "Gene record excluded; allele not yet assessed.",
            "candidates": [
                {"record_ref": gene_refs[0], "disposition": "excluded", "explanation": "Gene record, not allele."}
            ],
        })
        assert assembled_a.search_summary.model_dump() == {
            "discovered_count": 1,
            "displayed_count": 1,
            "assessed_count": 0,
            "retained_count": 0,
            "resolved_count": 0,
            "search_incomplete": True,
        }
        assert validator_failure_classification(assembled_a) == "unresolved"

        # (b) Repeated identical capped search (discover 4, display 2 twice) does NOT double-count unreturned
        rt_b = build_compact_validator_runtime([req], result_schema=schemas["AlleleResultEnvelope"])
        contract_b = rt_b.contracts["req-summary"]
        rows_2 = [
            _allele_row("MGI:101", "Tlr4<sup>tm1A</sup>", "m1"),
            _allele_row("MGI:102", "Tlr4<sup>tm2B</sup>", "m2"),
        ]
        capped_payload = {
            "status": "ok",
            "lookup_status": "ambiguous",
            "count": 2,
            "data": rows_2,
            "coverage": {"discovered_count": 4, "returned_count": 2, "display_capped": True, "discovery_capped": False},
        }
        cap1 = rt_b.adapter(contract_b, "agr_curation_query", {"method": "search_alleles", "allele_symbol": "Tlr4", "limit": 2}, capped_payload)
        refs_b1 = rt_b.workspace.record_lookup("req-summary", call_id="c1", attempt=cap1.attempt, records=cap1.records)
        cap2 = rt_b.adapter(contract_b, "agr_curation_query", {"method": "search_alleles", "allele_symbol": "Tlr4", "limit": 2}, capped_payload)
        rt_b.workspace.record_lookup("req-summary", call_id="c2", attempt=cap2.attempt, records=cap2.records)
        assembled_b = rt_b.assemble({
            "request_id": "req-summary",
            "status": "unresolved",
            "explanation": "Display capped at 2 of 4.",
            "candidates": [
                {"record_ref": refs_b1[0], "disposition": "excluded", "explanation": "Wrong lab."},
                {"record_ref": refs_b1[1], "disposition": "excluded", "explanation": "Wrong lab."},
            ],
        })
        assert assembled_b.search_summary.model_dump() == {
            "discovered_count": 4,
            "displayed_count": 2,
            "assessed_count": 2,
            "retained_count": 0,
            "resolved_count": 0,
            "search_incomplete": True,
        }

        # (c) Display-capped search (discover 4, display 2) superseded by wider-limit uncapped search (discover 4, display 4)
        rt_c = build_compact_validator_runtime([req], result_schema=schemas["AlleleResultEnvelope"])
        contract_c = rt_c.contracts["req-summary"]
        rows_4 = rows_2 + [
            _allele_row("MGI:103", "Tlr4<sup>tm3C</sup>", "m3"),
            _allele_row("MGI:104", "Tlr4<sup>tm4D</sup>", "m4"),
        ]
        uncapped_payload = {
            "status": "ok",
            "lookup_status": "ambiguous",
            "count": 4,
            "data": rows_4,
            "coverage": {"discovered_count": 4, "returned_count": 4, "display_capped": False, "discovery_capped": False},
        }
        c_small = rt_c.adapter(contract_c, "agr_curation_query", {"method": "search_alleles", "allele_symbol": "Tlr4", "limit": 2}, capped_payload)
        rt_c.workspace.record_lookup("req-summary", call_id="c-small", attempt=c_small.attempt, records=c_small.records)
        c_wide = rt_c.adapter(contract_c, "agr_curation_query", {"method": "search_alleles", "allele_symbol": "Tlr4", "limit": 10}, uncapped_payload)
        refs_wide = rt_c.workspace.record_lookup("req-summary", call_id="c-wide", attempt=c_wide.attempt, records=c_wide.records)
        assembled_c = rt_c.assemble({
            "request_id": "req-summary",
            "status": "unresolved",
            "explanation": "All 4 alleles inspected after raising limit; none match.",
            "candidates": [
                {"record_ref": ref, "disposition": "excluded", "explanation": "Different construct."}
                for ref in refs_wide
            ],
        })
        assert assembled_c.search_summary.model_dump() == {
            "discovered_count": 4,
            "displayed_count": 4,
            "assessed_count": 4,
            "retained_count": 0,
            "resolved_count": 0,
            "search_incomplete": False,
        }
        assert validator_failure_classification(assembled_c) == "rejected_candidates"

        # (d) Wider retry that remains capped (display 2 of 4, then 3 of 4) MUST NOT inflate discovered to 5
        rt_d = build_compact_validator_runtime([req], result_schema=schemas["AlleleResultEnvelope"])
        contract_d = rt_d.contracts["req-summary"]
        rows_3 = rows_4[:3]
        capped_3_payload = {
            "status": "ok",
            "lookup_status": "ambiguous",
            "count": 3,
            "data": rows_3,
            "coverage": {"discovered_count": 4, "returned_count": 3, "display_capped": True, "discovery_capped": False},
        }
        d1 = rt_d.adapter(contract_d, "agr_curation_query", {"method": "search_alleles", "allele_symbol": "Tlr4", "limit": 2}, capped_payload)
        rt_d.workspace.record_lookup("req-summary", call_id="d1", attempt=d1.attempt, records=d1.records)
        d2 = rt_d.adapter(contract_d, "agr_curation_query", {"method": "search_alleles", "allele_symbol": "Tlr4", "limit": 3}, capped_3_payload)
        refs_d2 = rt_d.workspace.record_lookup("req-summary", call_id="d2", attempt=d2.attempt, records=d2.records)
        assembled_d = rt_d.assemble({
            "request_id": "req-summary",
            "status": "unresolved",
            "explanation": "Still capped at 3 of 4.",
            "candidates": [
                {"record_ref": ref, "disposition": "excluded", "explanation": "Wrong lab."}
                for ref in refs_d2
            ],
        })
        assert assembled_d.search_summary.model_dump() == {
            "discovered_count": 4,
            "displayed_count": 3,
            "assessed_count": 3,
            "retained_count": 0,
            "resolved_count": 0,
            "search_incomplete": True,
        }

        # (e) Bulk prefetch (omits include_synonyms) + single uncapped retry with explicit include_synonyms=True
        rt_e = build_compact_validator_runtime([req], result_schema=schemas["AlleleResultEnvelope"])
        contract_e = rt_e.contracts["req-summary"]
        bulk_capped = {
            "status": "ok",
            "lookup_status": "ambiguous",
            "data": {
                "items": [
                    {
                        "input": "Tlr4 KO",
                        "lookup_status": "ambiguous",
                        "results": rows_2,
                        "coverage": {"discovered_count": 4, "returned_count": 2, "display_capped": True, "discovery_capped": False},
                    }
                ]
            },
        }
        e1 = rt_e.adapter(
            contract_e,
            "agr_curation_query",
            {"method": "search_alleles_bulk", "allele_symbols": ["Tlr4 KO"], "data_provider": "MGI"},
            bulk_capped,
        )
        rt_e.workspace.record_lookup("req-summary", call_id="e1", attempt=e1.attempt, records=e1.records)
        e2 = rt_e.adapter(
            contract_e,
            "agr_curation_query",
            {"method": "search_alleles", "allele_symbol": "Tlr4 KO", "data_provider": "MGI", "include_synonyms": True, "limit": 20},
            uncapped_payload,
        )
        refs_e2 = rt_e.workspace.record_lookup("req-summary", call_id="e2", attempt=e2.attempt, records=e2.records)
        assembled_e = rt_e.assemble({
            "request_id": "req-summary",
            "status": "unresolved",
            "explanation": "All 4 alleles inspected after uncapped retry.",
            "candidates": [
                {"record_ref": ref, "disposition": "excluded", "explanation": "Wrong construct."}
                for ref in refs_e2
            ],
        })
        assert assembled_e.search_summary.model_dump() == {
            "discovered_count": 4,
            "displayed_count": 4,
            "assessed_count": 4,
            "retained_count": 0,
            "resolved_count": 0,
            "search_incomplete": False,
        }

        # (f) Auxiliary gene record marked plausible MUST NOT enter allele_candidates; selecting it raises ValueError
        rt_f = build_compact_validator_runtime([req], result_schema=schemas["AlleleResultEnvelope"])
        contract_f = rt_f.contracts["req-summary"]
        g_cap = rt_f.adapter(
            contract_f,
            "agr_curation_query",
            {"method": "search_genes", "gene_symbol": "Tlr4"},
            {
                "status": "ok",
                "lookup_status": "ambiguous",
                "count": 1,
                "data": [{"curie": "MGI:98765", "symbol": "Tlr4"}],
                "coverage": {"returned_count": 1, "complete": True, "result_capped": False},
            },
        )
        g_refs = rt_f.workspace.record_lookup("req-summary", call_id="fg", attempt=g_cap.attempt, records=g_cap.records)
        a_cap = rt_f.adapter(
            contract_f,
            "agr_curation_query",
            {"method": "search_alleles", "allele_symbol": "Tlr4"},
            {
                "status": "ok",
                "lookup_status": "ambiguous",
                "count": 1,
                "data": [rows_2[0]],
                "coverage": {"discovered_count": 1, "returned_count": 1, "display_capped": False, "discovery_capped": False},
            },
        )
        a_refs = rt_f.workspace.record_lookup("req-summary", call_id="fa", attempt=a_cap.attempt, records=a_cap.records)
        assembled_f = rt_f.assemble({
            "request_id": "req-summary",
            "status": "unresolved",
            "explanation": "Gene plausible as scope, allele excluded.",
            "candidates": [
                {"record_ref": g_refs[0], "disposition": "plausible", "explanation": "Gene match."},
                {"record_ref": a_refs[0], "disposition": "excluded", "explanation": "Wrong allele."},
            ],
        })
        assert assembled_f.search_summary.model_dump() == {
            "discovered_count": 1,
            "displayed_count": 1,
            "assessed_count": 1,
            "retained_count": 0,
            "resolved_count": 0,
            "search_incomplete": False,
        }
        assert assembled_f.allele_candidates == []
        assert len(assembled_f.candidates) == 2
        gene_cand = next(c for c in assembled_f.candidates if c.value == "MGI:98765")
        assert gene_cand.object_type is None
        assert gene_cand.details["record_role"] == "auxiliary_context"

        # End-to-end materialization & CSV export must also exclude auxiliary gene records
        from src.lib.domain_packs.materialization import _candidate_matches
        from src.lib.flows.output_projection import _format_candidate_matches_for_export

        materialized_matches = _candidate_matches(assembled_f)
        assert [m["value"] for m in materialized_matches] == ["MGI:101"]
        assert _format_candidate_matches_for_export(materialized_matches, max_items=5) is None
        assert validator_failure_classification(assembled_f) == "rejected_candidates"

        # When an actual allele is plausible alongside an auxiliary gene, only the allele exports
        assembled_f_plausible = rt_f.assemble({
            "request_id": "req-summary",
            "status": "unresolved",
            "explanation": "Gene scope plausible and allele plausible.",
            "candidates": [
                {"record_ref": g_refs[0], "disposition": "plausible", "explanation": "Gene match."},
                {"record_ref": a_refs[0], "disposition": "plausible", "explanation": "Candidate allele."},
            ],
        })
        assert [row.allele_id for row in assembled_f_plausible.allele_candidates] == ["MGI:101"]
        plausible_matches = _candidate_matches(assembled_f_plausible)
        assert [m["value"] for m in plausible_matches] == ["MGI:101"]
        assert _format_candidate_matches_for_export(plausible_matches, max_items=5) == (
            "Tlr4<sup>tm1A</sup> (MGI:101)"
        )

        with pytest.raises(ValueError, match="authoritative allele lookup"):
            rt_f.assemble({
                "request_id": "req-summary",
                "status": "resolved",
                "explanation": "Invalid attempt to select gene as allele.",
                "candidates": [
                    {"record_ref": g_refs[0], "disposition": "selected", "explanation": "Wrongly selected gene."},
                ],
            })

        # (g) Auxiliary gene success (or ambiguity) + complete empty allele search classifies as not_found
        for gene_outcome in ("success", "ambiguous"):
            rt_g = build_compact_validator_runtime([req], result_schema=schemas["AlleleResultEnvelope"])
            contract_g = rt_g.contracts["req-summary"]
            gene_ok = rt_g.adapter(
                contract_g,
                "agr_curation_query",
                {"method": "get_gene_by_symbol", "gene_symbol": "Tlr4"},
                {
                    "status": "ok",
                    "lookup_status": gene_outcome,
                    "count": 1,
                    "data": [{"curie": "MGI:98765", "symbol": "Tlr4"}],
                    "coverage": {"returned_count": 1, "complete": True, "result_capped": False},
                },
            )
            rt_g.workspace.record_lookup("req-summary", call_id="g-ok", attempt=gene_ok.attempt, records=gene_ok.records)
            allele_empty = rt_g.adapter(
                contract_g,
                "agr_curation_query",
                {"method": "search_alleles", "allele_symbol": "Tlr4-nonexistent", "gene_id": "MGI:98765"},
                {
                    "status": "ok",
                    "lookup_status": "not_found",
                    "count": 0,
                    "data": [],
                    "coverage": {"discovered_count": 0, "returned_count": 0, "display_capped": False, "discovery_capped": False},
                },
            )
            rt_g.workspace.record_lookup("req-summary", call_id="a-empty", attempt=allele_empty.attempt, records=allele_empty.records)
            assembled_g = rt_g.assemble({
                "request_id": "req-summary",
                "status": "unresolved",
                "explanation": "Gene resolved, but no matching allele exists in database.",
                "candidates": [],
            })
            assert assembled_g.search_summary.model_dump() == {
                "discovered_count": 0,
                "displayed_count": 0,
                "assessed_count": 0,
                "retained_count": 0,
                "resolved_count": 0,
                "search_incomplete": False,
            }
            assert validator_failure_classification(assembled_g) == "not_found"
    finally:
        schema_discovery.reset_cache()
