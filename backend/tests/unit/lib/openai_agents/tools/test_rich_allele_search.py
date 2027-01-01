"""Rich allele client integration; candidates are never paper identity confirmations."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from agr_ai_curation_alliance.tools import agr_curation as tool


def response(count=1, match_type="starts_with"):
    rows = [
        {
            "curie": f"MGI:{i}",
            "symbol": f"H2-Ab1 allele {i}",
            "name": "mutation, Cyagen Biosciences",
            "taxon": "NCBITaxon:10090",
            "synonyms": ["em1flox"],
            "genes": [{"curie": "MGI:103070", "relation": "is_allele_of"}],
            "functional_impacts": ["conditional_ready"],
            "mutation_types": [{"curie": "SO:0000667", "name": "insertion"}],
            "annotations_capped": [],
            "match_reasons": [
                "full_name_attribution_text",
                "structured_functional_impact",
            ],
            "match_type": match_type,
            "identity_status": "unconfirmed",
        }
        for i in range(count)
    ]
    return {
        "candidates": rows,
        "coverage": {
            "discovered_count": count,
            "returned_count": count,
            "discovery_limit": 200,
            "display_limit": count,
            "discovery_capped": False,
            "display_capped": False,
            "database_total": None,
            "detail_missing_count": 0,
        },
    }


@pytest.fixture
def context(monkeypatch):
    calls = []

    class DB:
        result = response()

        def search_allele_candidates(self, symbol, **kwargs):
            calls.append((symbol, kwargs))
            if symbol == "failed":
                raise TimeoutError("fixture source outage")
            return deepcopy(self.result)

        def get_gene(self, identifier):
            return SimpleNamespace(primaryExternalId=identifier, taxon="NCBITaxon:10090",
                                   obsolete=False, internal=False)

        def get_allele_candidate_details(self, identifiers):
            return [r for r in self.result["candidates"] if r["curie"] in identifiers]

    db = DB()
    monkeypatch.setattr(
        tool, "get_curation_resolver", lambda: SimpleNamespace(get_db_client=lambda: db)
    )
    monkeypatch.setattr(tool, "PROVIDER_TO_TAXON", {"MGI": "NCBITaxon:10090"})
    monkeypatch.setattr(tool, "TAXON_TO_PROVIDER", {"NCBITaxon:10090": "MGI"})
    monkeypatch.setattr(tool, "_GROUP_MAPPING_LOAD_ERROR", None)
    monkeypatch.setattr(tool, "is_valid_curie", lambda _: True)
    return (
        tool._unwrap_function_tool_callable(
            tool.agr_curation_query, "agr_curation_query"
        ),
        db,
        calls,
    )


@pytest.mark.parametrize(
    "symbol", ["H2-Ab1 f/f", "N fa-g", "Nfa-g", "upd3∆", "crb 11A22", "MGI:7584221"]
)
@pytest.mark.parametrize("method", ["search_alleles", "search_alleles_bulk"])
def test_literal_inputs_separate_clues_and_compact_candidates(context, method, symbol):
    query, db, calls = context
    db.result["coverage"].update(discovered_count=31, display_capped=True)
    args = (
        {"allele_symbol": symbol}
        if method == "search_alleles"
        else {"allele_symbols": [symbol]}
    )
    result = query(
        method=method,
        data_provider="MGI",
        gene_id="MGI:103070",
        allele_attribution="Cyagen",
        allele_functional_impact="conditional_ready",
        discovery_limit=200,
        limit=20,
        **args,
    )
    assert result.status == "ok"
    assert calls[0][0] == symbol
    assert calls[0][1]["gene_identifier"] == "MGI:103070"
    assert calls[0][1]["attribution_hint"] == "Cyagen"
    assert calls[0][1]["functional_impact_hint"] == "conditional_ready"
    item = (
        result.model_dump() if method == "search_alleles" else result.data["items"][0]
    )
    row = item["data"][0] if method == "search_alleles" else item["results"][0]
    assert row["functional_impacts"] == ["conditional_ready"]
    assert row["synonyms"] == ["em1flox"]
    assert item["coverage"]["discovered_count"] == 31
    assert item["lookup_attempts"][0]["coverage"]["display_capped"] is True
    assert item["lookup_status"] == "ambiguous"
    assert item["result_projections"][0]["projection_status"] == "candidate"
    assert "synonyms" not in item["result_projections"][0].get("provider_data", {})
    assert "not an exact database total" in item["explanation"]


def test_detail_on_demand_exposes_distinguishing_facts(context):
    query, _, _ = context
    result = query(method="get_allele_by_id", allele_id="MGI:0")
    assert result.data["genes"][0]["relation"] == "is_allele_of"
    assert result.data["functional_impacts"] == ["conditional_ready"]
    assert (
        query(method="get_allele_by_id", allele_id="MGI:absent").lookup_status
        == "not_found"
    )


@pytest.mark.parametrize("method", ["search_alleles", "search_alleles_bulk"])
def test_search_supplies_detail_facts_without_requiring_confirmation(context, method):
    query, db, _ = context
    args = {"allele_symbol": "H2-Ab1"} if method == "search_alleles" else {"allele_symbols": ["H2-Ab1"]}
    search = query(method=method, **args)
    item = search.model_dump() if method == "search_alleles" else search.data["items"][0]
    rows = item["data"] if method == "search_alleles" else item["results"]
    detail = query(method="get_allele_by_id", allele_id=rows[0]["curie"])
    for field in ("curie", "symbol", "name", "taxon", "synonyms", "genes", "functional_impacts", "mutation_types"):
        assert rows[0][field] == detail.data[field]
    assert "Do not reread an already returned record" in item["explanation"]
    assert "missing required facts" in item["explanation"]
    assert "conflicting records" in item["explanation"]
    assert item["lookup_status"] == "ambiguous"
    assert rows[0]["identity_status"] == "unconfirmed"


def test_missing_search_details_do_not_claim_complete_identity(context):
    query, db, _ = context
    db.result["coverage"]["detail_missing_count"] = 1
    db.result["candidates"][0]["annotations_capped"] = ["synonyms"]
    result = query(method="search_alleles", allele_symbol="H2-Ab1")
    assert result.coverage["detail_missing_count"] == 1
    assert result.data[0]["annotations_capped"] == ["synonyms"]
    assert "capped annotations are not complete evidence" in result.explanation
    assert result.lookup_status == "ambiguous"


def test_identifier_collision_preserves_all_candidates(context, monkeypatch):
    query, db, _ = context
    monkeypatch.setattr(
        db, "get_allele_candidate_details", lambda _: response(2)["candidates"]
    )
    result = query(method="get_allele_by_id", allele_id="MGI:overlap")
    assert result.lookup_status == "ambiguous"
    assert result.count == 2
    assert len(result.data) == 2
    assert all(row["identity_status"] == "unconfirmed" for row in result.data)
    assert all(p["projection_status"] == "candidate" for p in result.result_projections)
    assert result.lookup_attempts[0]["lookup_status"] == "ambiguous"
    assert "resolved_id" not in result.lookup_attempts[0]


def test_source_failure_is_not_no_match_and_bulk_retains_other_candidates(context):
    query, _, _ = context
    assert (
        query(method="search_alleles", allele_symbol="failed").lookup_status
        == "transient"
    )
    result = query(method="search_alleles_bulk", allele_symbols=["H2-Ab1", "failed"])
    assert [i["status"] for i in result.data["items"]] == [
        "ambiguous",
        "transient_failure",
    ]
    assert result.data["resolution_status"] == "transient_failure"
    assert result.data["total_matches"] == 1


def test_bulk_candidates_are_ambiguous_not_resolved_or_empty(context):
    query, _, _ = context
    result = query(method="search_alleles_bulk", allele_symbols=["one", "two"])
    assert result.lookup_status == "ambiguous"
    assert result.data["resolution_status"] == "ambiguous"
    assert result.data["resolved_count"] == 0
    assert result.data["total_matches"] == 2
    assert "unconfirmed candidates" in result.explanation
    assert all(attempt["lookup_status"] == "ambiguous" for attempt in result.lookup_attempts)
    assert len(result.lookup_attempts) == 2
    assert all(a["coverage"]["returned_count"] == 1 for a in result.lookup_attempts)


def test_all_failed_bulk_is_transient_with_original_attempts(context):
    query, _, _ = context
    result = query(method="search_alleles_bulk", allele_symbols=["failed"])
    assert result.lookup_status == "transient"
    assert result.data["resolution_status"] == "transient_failure"
    assert result.lookup_attempts[0]["lookup_status"] == "transient"
    assert result.lookup_attempts[0]["error"]["type"] == "TimeoutError"


def test_fuzzy_session_has_transaction_local_timeout(monkeypatch):
    from unittest.mock import MagicMock

    session = MagicMock()
    session.execute.return_value.fetchall.return_value = []
    monkeypatch.setattr(tool, "create_db_session", lambda _: session)
    monkeypatch.setenv("AGR_ALLELE_QUERY_TIMEOUT_MS", "1234")
    tool._search_alleles_fuzzy_via_db(
        object(),
        search_pattern="missing",
        taxon_curie=None,
        include_synonyms=True,
        limit=20,
    )
    statement, params = session.execute.call_args_list[0].args
    assert "set_config('statement_timeout', :timeout, true)" in str(statement)
    assert params == {"timeout": "1234"}
    fuzzy_sql = str(session.execute.call_args_list[2].args[0])
    assert "be.obsolete = false" in fuzzy_sql
    assert "be.internal = false" in fuzzy_sql
    assert "sa.obsolete = false" in fuzzy_sql
    assert "sa.internal = false" in fuzzy_sql
    assert "UNION ALL" not in fuzzy_sql
    assert "matched_text ASC" in fuzzy_sql
    assert "entity_curie ASC" in fuzzy_sql
    assert "CASE WHEN match_type = 'fuzzy_symbol' THEN 0 ELSE 1 END ASC" in fuzzy_sql
    session.close.assert_called_once()


@pytest.mark.parametrize(
    ("query_symbol", "expected_html_variant"),
    [
        ("vg 1", "vg<sup>1</sup>"),
        ("vg[1]", "vg<sup>1</sup>"),
        ("Arx<tm1Gldn>", "Arx<sup>tm1Gldn</sup>"),
    ],
)
def test_superscript_literal_retry_matches_html_allele_without_fuzzy_scan(
    monkeypatch, query_symbol, expected_html_variant
):
    calls = []
    fuzzy_called = False

    class DB:
        def search_allele_candidates(self, symbol, **kwargs):
            calls.append((symbol, kwargs))
            if symbol == expected_html_variant:
                hit = response(1, match_type="exact")
                hit["candidates"][0].update(
                    curie="FB:FBti0014740",
                    symbol="412{}vg<sup>1</sup>",
                    taxon="NCBITaxon:7227",
                    synonyms=["vg<sup>1</sup>"],
                    matched_text="vg<sup>1</sup>",
                )
                return hit
            return response(0)

    def fail_if_fuzzy(*_args, **_kwargs):
        nonlocal fuzzy_called
        fuzzy_called = True
        raise AssertionError("fuzzy trigram fallback should not run when HTML superscript matches")

    monkeypatch.setattr(tool, "get_curation_resolver", lambda: SimpleNamespace(get_db_client=lambda: DB()))
    monkeypatch.setattr(tool, "PROVIDER_TO_TAXON", {"FB": "NCBITaxon:7227"})
    monkeypatch.setattr(tool, "TAXON_TO_PROVIDER", {"NCBITaxon:7227": "FB"})
    monkeypatch.setattr(tool, "_GROUP_MAPPING_LOAD_ERROR", None)
    monkeypatch.setattr(tool, "is_valid_curie", lambda _: True)
    monkeypatch.setattr(tool, "_search_alleles_fuzzy_via_db", fail_if_fuzzy)

    query = tool._unwrap_function_tool_callable(tool.agr_curation_query, "agr_curation_query")
    result = query(method="search_alleles", allele_symbol=query_symbol, data_provider="FB")

    assert [symbol for symbol, _ in calls] == [query_symbol, expected_html_variant]
    assert fuzzy_called is False
    assert result.status == "ok"
    assert result.lookup_status == "ambiguous"
    assert result.count == 1
    assert result.data[0]["curie"] == "FB:FBti0014740"
    assert result.data[0]["matched_text"] == "vg<sup>1</sup>"
    assert result.coverage["retrieval_method"] == "literal"
    assert result.coverage["matched_query_variant"] == expected_html_variant


@pytest.mark.parametrize(
    ("query_symbol", "expected_calls"),
    [
        ("zz 1", ["zz 1", "zz<sup>1</sup>"]),
        ("zz[1]", ["zz[1]", "zz<sup>1</sup>"]),
        ("zz<sup>1</sup>", ["zz<sup>1</sup>"]),
    ],
)
def test_short_spaced_and_superscript_tag_queries_skip_unselective_fuzzy_trigram_scan(
    context, monkeypatch, query_symbol, expected_calls
):
    query, db, calls = context
    db.result = response(0)
    real_fuzzy = tool._search_alleles_fuzzy_via_db
    fuzzy_calls = []

    def record_fuzzy(*_args, **kwargs):
        fuzzy_calls.append(kwargs)
        return []

    monkeypatch.setattr(tool, "_search_alleles_fuzzy_via_db", record_fuzzy)

    result = query(method="search_alleles", allele_symbol=query_symbol, data_provider="MGI")
    assert result.status == "ok"
    assert result.lookup_status == "not_found"
    assert result.count == 0
    assert result.coverage["retrieval_method"] == "literal"
    assert result.coverage["fuzzy_skipped_reason"] == "query_too_short_for_trigram"
    assert [symbol for symbol, _ in calls] == expected_calls
    assert fuzzy_calls == []

    # Direct helper guard also avoids opening a DB session on short-token queries.
    session_opened = False

    def fail_session(_db):
        nonlocal session_opened
        session_opened = True
        raise AssertionError("DB session should not open for ineligible short-token fuzzy queries")

    monkeypatch.setattr(tool, "create_db_session", fail_session)
    assert (
        real_fuzzy(
            object(),
            search_pattern=query_symbol,
            taxon_curie="NCBITaxon:7227",
            include_synonyms=True,
            limit=20,
        )
        == []
    )
    assert session_opened is False

    # Env override AGR_ALLELE_FUZZY_MIN_TOKEN_LENGTH=2 allows 2-char tokens.
    monkeypatch.setenv("AGR_ALLELE_FUZZY_MIN_TOKEN_LENGTH", "2")
    query(method="search_alleles", allele_symbol=query_symbol, data_provider="MGI")
    assert len(fuzzy_calls) == 1


def test_fuzzy_query_timeout_is_logged_and_redacts_driver_details(context, monkeypatch, caplog):
    from unittest.mock import MagicMock

    query, db, _ = context
    db.result = response(0)

    class QueryCanceled(Exception):
        pgcode = "57014"

    class FakeOperationalError(Exception):
        def __init__(self, message, orig):
            super().__init__(message)
            self.orig = orig

    raw_detail = "host=prod-db.internal bound_val=synthetic_fuzzy_private_marker"
    orig = QueryCanceled(
        f"canceling statement due to statement timeout\nDETAIL: {raw_detail}\nCONTEXT: bound_param_leak"
    )
    db_exc = FakeOperationalError(
        f"(psycopg2.errors.QueryCanceled) canceling statement due to statement timeout\n"
        f"[SQL: SELECT secret_sql FROM slotannotation]\n[parameters: {{'detail': '{raw_detail}'}}]",
        orig=orig,
    )

    session = MagicMock()
    session.execute.side_effect = [None, None, db_exc]
    monkeypatch.setattr(tool, "create_db_session", lambda _: session)

    with caplog.at_level("WARNING", logger=tool.logger.name):
        result = query(method="search_alleles", allele_symbol="missing", data_provider="MGI")

    assert result.status == "error"
    assert result.lookup_status == "transient"
    assert result.message == "Fuzzy allele search timed out"
    assert result.coverage["retrieval_method"] == "fuzzy_trigram"
    assert result.coverage["source_failed"] is True
    assert result.coverage["error_category"] == "query_timeout"
    assert result.coverage["sqlstate"] == "57014"
    err = result.lookup_attempts[0]["error"]
    assert err == {
        "type": "RuntimeError",
        "message": "Database query exceeded statement timeout",
        "cause_type": "QueryCanceled",
        "sqlstate": "57014",
        "category": "query_timeout",
    }
    serialized = str(result.model_dump())
    for leaked in ("secret_sql", raw_detail, "synthetic_fuzzy_private_marker", "bound_param_leak"):
        assert leaked not in serialized
        assert all(leaked not in rec.getMessage() for rec in caplog.records)
    assert any("57014" in rec.getMessage() and "query_timeout" in rec.getMessage() for rec in caplog.records)
    session.close.assert_called_once()


def test_primary_literal_search_exception_is_redacted_and_preserves_timeout_category(
    monkeypatch, caplog
):
    class QueryCanceled(Exception):
        pgcode = "57014"

    class FakeOperationalError(Exception):
        def __init__(self, message, orig):
            super().__init__(message)
            self.orig = orig

    raw_detail = "host=prod-db.internal bound_val=synthetic_primary_private_marker"

    class DB:
        def search_allele_candidates(self, _symbol, **_kwargs):
            raise FakeOperationalError(
                f"statement timeout [SQL: SELECT * FROM secret_primary] {raw_detail}",
                orig=QueryCanceled(
                    f"canceling statement due to statement timeout DETAIL: {raw_detail}"
                ),
            )

    monkeypatch.setattr(
        tool, "get_curation_resolver", lambda: SimpleNamespace(get_db_client=lambda: DB())
    )
    monkeypatch.setattr(tool, "PROVIDER_TO_TAXON", {"FB": "NCBITaxon:7227"})
    monkeypatch.setattr(tool, "TAXON_TO_PROVIDER", {"NCBITaxon:7227": "FB"})
    monkeypatch.setattr(tool, "_GROUP_MAPPING_LOAD_ERROR", None)
    monkeypatch.setattr(tool, "is_valid_curie", lambda _: True)

    query = tool._unwrap_function_tool_callable(tool.agr_curation_query, "agr_curation_query")
    with caplog.at_level("WARNING", logger=tool.logger.name):
        result = query(method="search_alleles", allele_symbol="vg 1", data_provider="FB")

    assert result.status == "error"
    assert result.lookup_status == "transient"
    assert result.message == "Allele search timed out"
    assert result.coverage["retrieval_method"] == "literal"
    assert result.coverage["source_failed"] is True
    assert result.coverage["error_category"] == "query_timeout"
    assert result.coverage["sqlstate"] == "57014"
    assert result.lookup_attempts[0]["error"] == {
        "type": "FakeOperationalError",
        "message": "Database query exceeded statement timeout",
        "cause_type": "QueryCanceled",
        "sqlstate": "57014",
        "category": "query_timeout",
    }
    serialized = str(result.model_dump())
    for leaked in ("secret_primary", raw_detail, "synthetic_primary_private_marker"):
        assert leaked not in serialized
        assert all(leaked not in rec.getMessage() for rec in caplog.records)


def test_superscript_retry_exception_is_redacted_and_preserves_timeout_category(monkeypatch, caplog):
    class QueryCanceled(Exception):
        pgcode = "57014"

    class FakeOperationalError(Exception):
        def __init__(self, message, orig):
            super().__init__(message)
            self.orig = orig

    raw_detail = "host=prod-db.internal bound_val=synthetic_retry_private_marker"

    class DB:
        def search_allele_candidates(self, symbol, **_kwargs):
            if symbol == "vg<sup>1</sup>":
                raise FakeOperationalError(
                    f"statement timeout [SQL: SELECT * FROM secret_retry] {raw_detail}",
                    orig=QueryCanceled(f"canceling statement due to statement timeout DETAIL: {raw_detail}"),
                )
            return response(0)

    monkeypatch.setattr(tool, "get_curation_resolver", lambda: SimpleNamespace(get_db_client=lambda: DB()))
    monkeypatch.setattr(tool, "PROVIDER_TO_TAXON", {"FB": "NCBITaxon:7227"})
    monkeypatch.setattr(tool, "TAXON_TO_PROVIDER", {"NCBITaxon:7227": "FB"})
    monkeypatch.setattr(tool, "_GROUP_MAPPING_LOAD_ERROR", None)
    monkeypatch.setattr(tool, "is_valid_curie", lambda _: True)

    query = tool._unwrap_function_tool_callable(tool.agr_curation_query, "agr_curation_query")
    with caplog.at_level("WARNING", logger=tool.logger.name):
        result = query(method="search_alleles", allele_symbol="vg 1", data_provider="FB")

    assert result.status == "error"
    assert result.lookup_status == "transient"
    assert result.message == "Allele search timed out"
    assert result.coverage["error_category"] == "query_timeout"
    assert result.coverage["sqlstate"] == "57014"
    assert result.lookup_attempts[0]["error"] == {
        "type": "FakeOperationalError",
        "message": "Database query exceeded statement timeout",
        "cause_type": "QueryCanceled",
        "sqlstate": "57014",
        "category": "query_timeout",
    }
    serialized = str(result.model_dump())
    for leaked in ("secret_retry", raw_detail, "synthetic_retry_private_marker"):
        assert leaked not in serialized
        assert all(leaked not in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize("partial", [False, True])
def test_fuzzy_detail_fetch_timeout_preserves_sanitized_metadata_and_retained_rows(
    context, monkeypatch, caplog, partial
):
    from agr_ai_curation_alliance.tools import agr_lookup as alliance_lookup

    query, db, _ = context
    db.result = response(0)

    class QueryCanceled(Exception):
        pgcode = "57014"

    raw_detail = "host=prod-db.internal bound_val=synthetic_detail_private_marker"
    timeout_exc = QueryCanceled(
        f"canceling statement due to statement timeout DETAIL: {raw_detail}"
    )

    monkeypatch.setattr(
        tool,
        "_search_alleles_fuzzy_via_db",
        lambda *_a, **_kw: [
            {"entity_curie": "MGI:1", "entity": "fixture-1", "match_type": "fuzzy_symbol"},
            {"entity_curie": "MGI:2", "entity": "fixture-2", "match_type": "fuzzy_symbol"},
        ],
    )
    # Chunk size 1 forces two batches so we can simulate both complete and partial timeouts.
    monkeypatch.setattr(alliance_lookup, "chunk_values", lambda vals: [[v] for v in vals])

    def fake_details(chunk):
        if partial and chunk == ["MGI:1"]:
            return [{"curie": "MGI:1", "symbol": "fixture-1", "taxon": "NCBITaxon:10090"}]
        raise timeout_exc

    monkeypatch.setattr(db, "get_allele_candidate_details", fake_details)

    with caplog.at_level("WARNING", logger=alliance_lookup.logger.name):
        result = query(method="search_alleles", allele_symbol="fixture", data_provider="MGI")

    assert result.status == "error"
    assert result.lookup_status == "transient"
    assert result.coverage["source_failed"] is True
    assert result.coverage["error_category"] == "query_timeout"
    assert result.coverage["sqlstate"] == "57014"
    assert "Detail retrieval timed out" in result.message
    assert result.lookup_attempts[0]["error"] == {
        "type": "QueryCanceled",
        "message": "Database query exceeded statement timeout",
        "sqlstate": "57014",
        "category": "query_timeout",
    }
    if partial:
        assert [row["curie"] for row in result.data] == ["MGI:1"]
        assert result.coverage["detail_missing_count"] == 1
    else:
        assert result.data == []
        assert result.coverage["detail_missing_count"] == 2
    serialized = str(result.model_dump())
    assert raw_detail not in serialized
    assert "synthetic_detail_private_marker" not in serialized
    assert all(raw_detail not in rec.getMessage() for rec in caplog.records)
    assert any("57014" in rec.getMessage() and "query_timeout" in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize("provider", [None, "MGI"])
def test_fuzzy_discovery_retains_synonym_and_never_confirms_identity(
    context, monkeypatch, provider
):
    query, db, _ = context
    db.result = response(0)
    fuzzy_calls = []

    def fuzzy(_db, **kwargs):
        fuzzy_calls.append(kwargs)
        return [
            {
                "entity_curie": "MGI:1",
                "entity": "NFAT-GFP",
                "taxon_curie": "NCBITaxon:10090",
                "match_type": "fuzzy_synonym",
            }
        ]

    monkeypatch.setattr(tool, "_search_alleles_fuzzy_via_db", fuzzy)
    monkeypatch.setattr(
        tool,
        "_fetch_allele_details_bulk",
        lambda *_: ({"MGI:1": {"curie": "MGI:1", "symbol": "NFAT insertion"}}, {}),
    )
    result = query(
        method="search_alleles", allele_symbol="Nfa-g", data_provider=provider
    )
    assert len(fuzzy_calls) == 1
    assert fuzzy_calls[0]["taxon_curie"] == ("NCBITaxon:10090" if provider else None)
    assert result.data[0]["matched_on"] == "NFAT-GFP"
    assert result.data[0]["identity_status"] == "unconfirmed"
    assert result.lookup_status == "ambiguous"
    assert (
        result.lookup_attempts[0]["target_projection"]["projection_status"]
        == "candidate"
    )
    assert "resolved_id" not in result.lookup_attempts[0]


def test_no_match_and_fuzzy_failure_distinct(context, monkeypatch):
    query, db, _ = context
    db.result = response(0)
    monkeypatch.setattr(tool, "_search_alleles_fuzzy_via_db", lambda *_a, **_kw: [])
    assert (
        query(method="search_alleles", allele_symbol="absent").lookup_status
        == "not_found"
    )

    def failure(*_a, **_kw):
        raise TimeoutError("fixture")

    monkeypatch.setattr(tool, "_search_alleles_fuzzy_via_db", failure)
    failed = query(method="search_alleles", allele_symbol="absent", allele_attribution="fixture lab")
    assert failed.lookup_status == "transient"
    assert failed.coverage["unsupported_hints"] == ["allele_attribution"]
    assert failed.coverage["retrieval_method"] == "fuzzy_trigram"
    assert (
        query(
            method="search_alleles", allele_symbol="absent", gene_id="MGI:103070"
        ).lookup_status
        == "not_found"
    )


def test_provider_scope_and_limits_are_checked_before_query(context):
    query, _, calls = context
    for extra in (
        {"data_provider": "BAD"},
        {"data_provider": "MGI", "taxon_id": "NCBITaxon:6239"},
        {"discovery_limit": 1001},
        {"gene_id": "MGI:1", "gene_symbol": "Gene"},
    ):
        assert (
            query(method="search_alleles", allele_symbol="Gene", **extra).lookup_status
            == "blocked"
        )
    assert calls == []


def test_bulk_display_cap_preserves_coverage(context):
    query, db, _ = context
    db.result = response(250)
    result = query(
        method="search_alleles_bulk", allele_symbols=["one", "two", "three"], limit=250
    )
    assert result.data["bulk_match_totals"]["total_count"] == 750
    assert result.data["bulk_match_totals"]["truncated"] is True
    item = result.data["items"][-1]
    assert item["coverage"]["returned_count"] == item["count"]
    assert item["coverage"]["bulk_display_capped"] is True
    assert all(a["coverage"] == item["coverage"] for a in item["lookup_attempts"])


def test_bulk_empty_results_and_symbol_soft_cap(context, monkeypatch):
    query, db, calls = context
    db.result = response(0)
    fuzzy_calls = []

    def fuzzy(*_a, **kwargs):
        fuzzy_calls.append(kwargs["search_pattern"])
        return []

    monkeypatch.setattr(tool, "_search_alleles_fuzzy_via_db", fuzzy)
    monkeypatch.setenv("AGR_BULK_SYMBOL_SOFT_CAP", "2")
    result = query(
        method="search_alleles_bulk", allele_symbols=["alpha", "beta", "gamma"]
    )
    assert [c[0] for c in calls] == fuzzy_calls == ["alpha", "beta"]
    assert "bulk_symbol_cap_applied:2:3" in result.warnings
    assert result.lookup_status == result.data["resolution_status"] == "blocked"
    assert result.coverage["input_cap_skipped"] == ["gamma"]
    assert result.data["requested_count"] == result.data["unresolved_input_count"] == 3
    assert result.data["status_counts"] == {"no_matches": 2, "skipped_input_cap": 1}
    assert result.data["resolved_count"] == 0


def test_detail_batch_preserves_rich_facts_and_reports_failures():
    from agr_ai_curation_alliance.tools.agr_lookup import fetch_allele_details_bulk

    calls = []

    class DB:
        def get_allele_candidate_details(self, identifiers):
            calls.append(identifiers)
            return response()["candidates"]

    details, failures = fetch_allele_details_bulk(
        DB(), ["MGI:0", "MGI:0", "MGI:missing"]
    )
    assert calls == [["MGI:0", "MGI:missing"]]
    assert details["MGI:0"]["functional_impacts"] == ["conditional_ready"]
    assert failures["MGI:missing"][0]["lookup_status"] == "not_found"

    class FailedDB:
        def get_allele_candidate_details(self, _):
            raise TimeoutError("fixture")

    details, failures = fetch_allele_details_bulk(FailedDB(), ["MGI:0"])
    assert details == {}
    assert failures["MGI:0"][0]["lookup_status"] == "transient"


@pytest.mark.parametrize("method", ["search_alleles", "search_alleles_bulk"])
def test_client_rank_order_and_capped_hint_evidence_survive_wrapper(context, method):
    query, db, calls = context
    db.result = response(2)
    preferred, other = db.result["candidates"]
    preferred["curie"] = "MGI:7584221"
    other["curie"] = "MGI:1"
    preferred["functional_impacts"] = ["other_impact"]
    preferred["annotations_capped"] = ["functional_impacts"]
    db.result["coverage"].update(
        discovered_count=25, returned_count=2, discovery_limit=25,
        display_limit=2, discovery_capped=True, display_capped=True,
    )
    args = {"allele_symbol": "H2-Ab1"} if method == "search_alleles" else {"allele_symbols": ["H2-Ab1"]}
    result = query(
        method=method, data_provider="MGI", allele_attribution="Cyagen",
        allele_functional_impact="conditional_ready", discovery_limit=25, limit=2, **args,
    )
    item = result.model_dump() if method == "search_alleles" else result.data["items"][0]
    rows = item["data"] if method == "search_alleles" else item["results"]
    assert [row["curie"] for row in rows] == ["MGI:7584221", "MGI:1"]
    assert rows[0]["annotations_capped"] == ["functional_impacts"]
    assert "structured_functional_impact" in rows[0]["match_reasons"]
    assert item["coverage"] == {**db.result["coverage"], "retrieval_method": "literal", "unsupported_hints": []}
    assert item["lookup_attempts"][0]["coverage"] == item["coverage"]
    assert item["lookup_status"] == "ambiguous"
    assert calls[0][1]["discovery_limit"] == 25


def test_synonym_hit_and_gene_only_continuation_retain_distinct_plausible_alleles(context, monkeypatch):
    from agr_ai_curation_alliance.compact_adapter import build_compact_validator_runtime
    from src.lib.config.schema_discovery import resolve_output_schema

    query, db, calls = context
    db.result = response(0)
    identifiers = ["MGI:3772576", "MGI:7450805", *(f"MGI:fixture{i}" for i in range(89))]
    fuzzy = [{"entity_curie": identifier, "entity": "Rosa26 LSL", "match_type": "fuzzy_synonym"}
             for identifier in identifiers]
    details: dict[str, dict] = {identifier: {"curie": identifier, "symbol": f"fixture-{i}"}
                                for i, identifier in enumerate(identifiers)}
    fuzzy[0]["entity"] = "Rosa26-LSL-DTR"
    details[identifiers[0]].update(synonyms=["Rosa26-LSL-DTR"], name="targeted mutation 1, Ari Waisman")
    details[identifiers[1]].update(symbol="fixture-Dusp7", name="fixture mutation, Shanghai Model Organisms Center")
    monkeypatch.setattr(tool, "_search_alleles_fuzzy_via_db", lambda *args, **kwargs: fuzzy)
    monkeypatch.setattr(tool, "_fetch_allele_details_bulk", lambda *_: (details, {}))
    runtime = build_compact_validator_runtime(None, result_schema=resolve_output_schema("AlleleResultEnvelope"))
    request_id, contract = next(iter(runtime.contracts.items()))

    def search(call_id, **clues):
        args = dict(method="search_alleles", data_provider="MGI", allele_attribution="Shanghai Model Organisms Center",
                    allele_functional_impact="conditional_ready", discovery_limit=100, limit=20, **clues)
        result = query(**args)
        assert result.lookup_status == "ambiguous"
        assert all(row["identity_status"] == "unconfirmed" for row in result.data)
        assert all(row["projection_status"] == "candidate" for row in result.result_projections)
        payload = result.model_dump(mode="json")
        lookup = runtime.adapter(contract, "agr_curation_query", args, payload)
        refs = runtime.workspace.record_lookup(request_id, call_id=call_id, attempt=lookup.attempt,
                                               records=lookup.records, source_payload=payload)
        return result, refs

    first, refs = search("literal-miss", allele_symbol="Rosa26 LSL-DTR")
    assert first.coverage["retrieval_method"] == "fuzzy_trigram"
    # KANBAN-2378 applies allele_attribution ranking on hydrated fuzzy candidates;
    # only allele_functional_impact remains unsupported on fuzzy_trigram.
    assert first.coverage["unsupported_hints"] == ["allele_functional_impact"]
    assert all(key in first.message for key in first.coverage["unsupported_hints"])
    assert first.coverage["display_capped"]
    assert first.coverage["discovered_count"] == 91 and len(refs) == 20
    # Attribution-matched Shanghai Model Organisms Center allele is boosted ahead of Ari Waisman.
    assert first.data[0]["curie"] == "MGI:7450805"
    assert "full_name_attribution_text" in first.data[0]["match_reasons"]
    assert first.data[1]["curie"] == "MGI:3772576"
    refs_by_curie = {row["curie"]: ref for row, ref in zip(first.data, refs)}

    assessments = [{"record_ref": refs_by_curie["MGI:3772576"], "disposition": "plausible",
                    "explanation": "The synonym fits. Distribution by the paper's supplier is unknown."}]

    def assemble():
        return runtime.assemble({"request_id": request_id, "status": "unresolved", "candidates": assessments,
                                 "explanation": "No stock or catalog link distinguishes the line used."})

    assert assemble().search_summary.model_dump() == {
        "discovered_count": 91, "displayed_count": 20, "assessed_count": 1,
        "retained_count": 1, "resolved_count": 0, "search_incomplete": True,
    }
    db.result = response()
    db.result["candidates"][0].update(
        curie="MGI:7623921", symbol="fixture-scoped-allele", synonyms=["SA-LSL-DTR-IRES-tdTomato"],
        name="fixture mutation, Shanghai Model Organisms Center",
        genes=[{"curie": "MGI:104735", "relation": "is_allele_of"}],
    )
    follow_up, scoped_refs = search("gene-continuation", gene_id="MGI:104735")
    assert calls[-1][0] == ""
    assert calls[-1][1]["gene_identifier"] == "MGI:104735"
    assert calls[-1][1]["attribution_hint"] == "Shanghai Model Organisms Center"
    assert calls[-1][1]["functional_impact_hint"] == "conditional_ready"
    assert follow_up.coverage["retrieval_method"] == "gene_scoped"
    assert follow_up.coverage["unsupported_hints"] == []
    assessments.extend([
        {"record_ref": refs_by_curie["MGI:7450805"], "disposition": "excluded", "explanation": "Different construct."},
        {"record_ref": scoped_refs[0], "disposition": "plausible",
         "explanation": "The design and attribution fit. Distribution remains unknown."},
    ])
    result = assemble()
    assert result.status == "unresolved"
    assert result.search_summary.model_dump() == {
        "discovered_count": 92, "displayed_count": 21, "assessed_count": 3,
        "retained_count": 2, "resolved_count": 0, "search_incomplete": True,
    }
    assert [row.allele_id for row in result.allele_candidates] == ["MGI:3772576", "MGI:7623921"]
    assert [row.details["scientific_assessment"]["explanation"] for row in result.candidates] == [
        a["explanation"] for a in assessments
    ]
    assert result.lookup_attempts[0].coverage == first.coverage
    assert result.lookup_attempts[1].coverage == follow_up.coverage

    from src.lib.validation_history.result_schema import capture_result_schema, restore_result_schema

    replay = restore_result_schema(result.model_dump(mode="json"), capture_result_schema(result), request=contract.request)
    assert replay == result


@pytest.mark.parametrize("method", ["search_alleles", "search_alleles_bulk"])
def test_partial_fuzzy_detail_failure_preserves_registered_rows(context, monkeypatch, method):
    from agr_ai_curation_alliance.compact_adapter import build_compact_validator_runtime
    from src.lib.config.schema_discovery import resolve_output_schema

    query, db, _ = context
    db.result = response(0)
    monkeypatch.setattr(tool, "_search_alleles_fuzzy_via_db", lambda *args, **kwargs: [
        {"entity_curie": curie, "entity": "fixture", "match_type": "fuzzy_synonym"} for curie in ("MGI:1", "MGI:2")
    ])
    monkeypatch.setattr(tool, "_fetch_allele_details_bulk", lambda *_: (
        {"MGI:1": {"curie": "MGI:1", "symbol": "fixture"}}, {"MGI:2": [{"lookup_status": "transient"}]},
    ))
    symbols = {"allele_symbol": "fixture"} if method == "search_alleles" else {"allele_symbols": ["fixture"]}
    args = {"method": method, "allele_functional_impact": "conditional_ready", **symbols}
    result = query(**args)
    assert result.lookup_status == "transient"
    assert result.status == "error"
    from src.lib.observability.tool_results import classify_tool_result

    assert classify_tool_result(result).operational_code == "lookup_dependency_failure"
    if method == "search_alleles_bulk":
        item, = result.data["items"]
        assert item["status"] == "transient_failure"
        assert result.data["resolved_count"] == result.data["resolved_input_count"] == 0
        assert result.data["total_matches"] == 1
        assert item["results"][0]["identity_status"] == "unconfirmed"
        coverage = item["coverage"]
    else:
        coverage = result.coverage
    assert coverage["discovered_count"] == 2 and coverage["detail_missing_count"] == 1
    assert coverage["unsupported_hints"] == ["allele_functional_impact"]
    runtime = build_compact_validator_runtime(None, input_text="fixture", result_schema=resolve_output_schema("AlleleResultEnvelope"))
    contract = next(iter(runtime.contracts.values()))
    capture = runtime.adapter(contract, "agr_curation_query", args, result.model_dump(mode="json"))
    assert capture.attempt.outcome == "error"
    assert [record.candidate.value for record in capture.records] == ["MGI:1"]


def _capture_bulk_requests(query, symbols, requests):
    from agr_ai_curation_alliance.compact_adapter import build_compact_validator_runtime
    from src.lib.config.schema_discovery import resolve_output_schema
    from src.schemas.domain_validator import DomainValidationRequest

    arguments = {"method": "search_alleles_bulk", "allele_symbols": symbols}
    payload = query(**arguments).model_dump(mode="json")
    runtime = build_compact_validator_runtime([
        DomainValidationRequest(
            request_id=key, validator_binding_id="allele_validation",
            validator_agent={"package_id": "agr.alliance", "agent_id": "allele_validation"},
            target={"domain_pack_id": "fixture"}, selected_inputs={"aliases": aliases},
        )
        for key, aliases in requests.items()
    ], result_schema=resolve_output_schema("AlleleResultEnvelope"))
    results = {}
    for key, contract in runtime.contracts.items():
        capture = runtime.adapter(contract, "agr_curation_query", arguments, payload)
        refs = runtime.workspace.record_lookup(key, call_id="batch", attempt=capture.attempt, records=capture.records,
                                               source_payload=payload)
        results[key] = runtime.assemble({
            "request_id": key, "status": "unresolved", "explanation": "Identity remains uncertain.",
            "candidates": [{"record_ref": ref, "disposition": "plausible", "explanation": "Compatible record."}
                           for ref in refs],
        })
    return results


def test_mixed_bulk_requests_keep_their_own_outcomes_and_references(context):
    from src.lib.domain_packs.validator_result_classification import validator_failure_classification

    query, _, _ = context
    results = _capture_bulk_requests(query, ["one", "failed"], {"hit": ["one"], "outage": ["failed"]})
    hit, outage = results["hit"], results["outage"]
    assert [(r.lookup_attempts[0].outcome, r.lookup_attempts[0].result_count) for r in (hit, outage)] == [
        ("ambiguous", 1), ("error", 0),
    ]
    assert [c.value for c in hit.candidates] == ["MGI:0"]
    assert outage.candidates == []
    assert validator_failure_classification(hit) == "unresolved"
    assert validator_failure_classification(outage) == "transient"
    assert not hit.search_summary.search_incomplete and outage.search_summary.search_incomplete


def test_bulk_input_cap_tracks_partly_and_wholly_skipped_requests(context, monkeypatch):
    from src.lib.domain_packs.validator_result_classification import validator_failure_classification

    query, db, calls = context
    db.result = response(0)
    monkeypatch.setenv("AGR_BULK_SYMBOL_SOFT_CAP", "1")
    monkeypatch.setattr(tool, "_search_alleles_fuzzy_via_db", lambda *_a, **_kw: [])
    results = _capture_bulk_requests(query, ["one", "two", "three"], {
        "searched": ["one"], "partial": ["one", "two"], "omitted": ["three"],
    })
    assert [symbol for symbol, _ in calls] == ["one"]
    for key, skipped, searched in [("searched", [], ["one"]), ("partial", ["two"], ["one"]), ("omitted", ["three"], [])]:
        result = results[key]
        attempt, = result.lookup_attempts
        assert attempt.coverage.get("input_cap_skipped", []) == skipped
        assert [item["input"] for item in attempt.coverage["items"]] == searched
        assert attempt.result_count == 0
        assert validator_failure_classification(result) == ("blocked" if skipped else "not_found")
        assert result.search_summary.model_dump() == {
            "discovered_count": 0, "displayed_count": 0, "assessed_count": 0,
            "retained_count": 0, "resolved_count": 0, "search_incomplete": bool(skipped),
        }
