"""Opt-in live curation DB contract checks for domain-pack lookup grounding."""

from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL


LIVE_DB_ENV = "ALLIANCE_LIVE_DB_CONTRACT_TESTS"


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _live_db_url() -> str | URL | None:
    explicit_url = os.getenv("CURATION_DB_URL", "").strip()
    if explicit_url:
        return explicit_url

    host = os.getenv("PERSISTENT_STORE_DB_HOST", "").strip()
    port = os.getenv("PERSISTENT_STORE_DB_PORT", "").strip()
    database = os.getenv("PERSISTENT_STORE_DB_NAME", "").strip()
    username = os.getenv("PERSISTENT_STORE_DB_USERNAME", "").strip()
    password = os.getenv("PERSISTENT_STORE_DB_PASSWORD", "")
    if not all((host, port, database, username, password)):
        return None
    return URL.create(
        drivername="postgresql+psycopg2",
        username=username,
        password=password,
        host=host,
        port=int(port),
        database=database,
    )


@pytest.fixture(scope="module")
def live_db_engine():
    if not _truthy(os.getenv(LIVE_DB_ENV)):
        pytest.skip(f"Set {LIVE_DB_ENV}=1 to run live curation DB contract tests")

    url = _live_db_url()
    if url is None:
        pytest.fail(
            f"{LIVE_DB_ENV}=1 but no live DB URL or PERSISTENT_STORE_DB_* tunnel "
            "environment is available."
        )

    engine = create_engine(url, pool_pre_ping=True)
    try:
        with engine.connect() as conn:
            conn.execute(text("select 1")).scalar_one()
    except Exception as exc:
        pytest.fail(
            "Live curation DB contract tests were explicitly requested, but the "
            f"read-only DB is unavailable: {type(exc).__name__}: {exc}"
        )
    try:
        yield engine
    finally:
        engine.dispose()


def test_live_db_representative_gene_and_allele_lookup_rows(live_db_engine):
    with live_db_engine.connect() as conn:
        gene_rows = conn.execute(
            text(
                """
                SELECT be.primaryexternalid, symbol.displaytext AS symbol, taxon.curie AS taxon
                FROM public.biologicalentity be
                JOIN public.gene g ON be.id = g.id
                LEFT JOIN public.slotannotation symbol
                  ON g.id = symbol.singlegene_id
                 AND symbol.slotannotationtype = 'GeneSymbolSlotAnnotation'
                 AND symbol.obsolete = false
                LEFT JOIN public.ontologyterm taxon ON be.taxon_id = taxon.id
                WHERE be.primaryexternalid IN (
                    'FB:FBgn0000117',
                    'SGD:S000004578',
                    'WB:WBGene00000298'
                )
                ORDER BY be.primaryexternalid
                """
            )
        ).mappings().all()
        allele_rows = conn.execute(
            text(
                """
                SELECT be.primaryexternalid, symbol.displaytext AS symbol, taxon.curie AS taxon
                FROM public.biologicalentity be
                JOIN public.allele a ON be.id = a.id
                LEFT JOIN public.slotannotation symbol
                  ON a.id = symbol.singleallele_id
                 AND symbol.slotannotationtype = 'AlleleSymbolSlotAnnotation'
                 AND symbol.obsolete = false
                LEFT JOIN public.ontologyterm taxon ON be.taxon_id = taxon.id
                WHERE be.primaryexternalid IN ('MGI:3689328', 'WB:WBVar00000001')
                ORDER BY be.primaryexternalid
                """
            )
        ).mappings().all()

    assert {row["primaryexternalid"] for row in gene_rows} == {
        "FB:FBgn0000117",
        "SGD:S000004578",
        "WB:WBGene00000298",
    }
    assert all(row["symbol"] and row["taxon"] for row in gene_rows)
    assert {row["primaryexternalid"] for row in allele_rows} == {
        "MGI:3689328",
        "WB:WBVar00000001",
    }
    assert all(row["symbol"] and row["taxon"] for row in allele_rows)


def test_live_db_allele_reference_and_evidence_association_targets(live_db_engine):
    with live_db_engine.connect() as conn:
        constraints = conn.execute(
            text(
                """
                SELECT conrelid::regclass::text AS table_name,
                       conname,
                       pg_get_constraintdef(oid) AS definition
                FROM pg_constraint
                WHERE conrelid IN (
                    'public.allele_reference'::regclass,
                    'public.allelegeneassociation'::regclass,
                    'public.allelegeneassociation_reference'::regclass
                )
                ORDER BY table_name, conname
                """
            )
        ).mappings().all()
        allele_reference_rows = conn.execute(
            text(
                """
                SELECT ar.allele_id,
                       be.primaryexternalid AS allele_primary_external_id,
                       ar.references_id,
                       r.curie AS reference_curie
                FROM public.allele_reference ar
                JOIN public.allele a ON a.id = ar.allele_id
                JOIN public.genomicentity ge ON ge.id = a.id
                JOIN public.biologicalentity be ON be.id = ge.id
                JOIN public.reference r ON r.id = ar.references_id
                LIMIT 5
                """
            )
        ).mappings().all()
        evidence_rows = conn.execute(
            text(
                """
                SELECT agar.association_id,
                       agar.evidence_id,
                       r.curie AS evidence_curie
                FROM public.allelegeneassociation_reference agar
                JOIN public.reference r ON r.id = agar.evidence_id
                LIMIT 5
                """
            )
        ).mappings().all()

    constraint_defs = {row["definition"] for row in constraints}
    assert "FOREIGN KEY (allele_id) REFERENCES allele(id)" in constraint_defs
    assert "FOREIGN KEY (references_id) REFERENCES reference(id)" in constraint_defs
    assert (
        "FOREIGN KEY (association_id) REFERENCES allelegeneassociation(id)"
        in constraint_defs
    )
    assert (
        "FOREIGN KEY (evidence_id) REFERENCES reference(id)"
        in constraint_defs
    )
    assert allele_reference_rows
    assert evidence_rows
    assert all(row["allele_primary_external_id"] for row in allele_reference_rows)
    assert all(row["reference_curie"] for row in allele_reference_rows)
    assert all(row["evidence_curie"] for row in evidence_rows)


def test_live_db_representative_disease_chemical_and_phenotype_projection_rows(live_db_engine):
    with live_db_engine.connect() as conn:
        ontology_terms = conn.execute(
            text(
                """
                SELECT curie, name, ontologytermtype
                FROM public.ontologyterm
                WHERE curie IN (
                    'CHEBI:16113',
                    'DOID:0050434',
                    'MP:0001569',
                    'WBPhenotype:0000180'
                )
                ORDER BY curie
                """
            )
        ).mappings().all()
        disease_rows = conn.execute(
            text(
                """
                SELECT da.id, ot.curie AS disease_curie, ot.name AS disease_name,
                       vt.name AS relation_name, org.abbreviation AS data_provider
                FROM public.diseaseannotation da
                LEFT JOIN public.ontologyterm ot ON da.diseaseannotationobject_id = ot.id
                LEFT JOIN public.vocabularyterm vt ON da.relation_id = vt.id
                LEFT JOIN public.organization org ON da.dataprovider_id = org.id
                WHERE da.id IN (209127250, 209127267, 209127402)
                ORDER BY da.id
                """
            )
        ).mappings().all()
        condition_relation = conn.execute(
            text(
                """
                SELECT cr.id, vt.name AS condition_relation_type, count(ce.conditions_id) AS condition_count
                FROM public.conditionrelation cr
                LEFT JOIN public.vocabularyterm vt ON cr.conditionrelationtype_id = vt.id
                LEFT JOIN public.conditionrelation_experimentalcondition ce
                  ON cr.id = ce.conditionrelation_id
                WHERE cr.id = 200019015
                GROUP BY cr.id, vt.name
                """
            )
        ).mappings().one()
        phenotype_projection = conn.execute(
            text(
                """
                SELECT pa.id AS phenotypeannotation_id, pot.phenotypeterms_id,
                       ot.curie, ot.name, ot.ontologytermtype
                FROM public.phenotypeannotation pa
                JOIN public.phenotypeannotation_ontologyterm pot
                  ON pa.id = pot.phenotypeannotation_id
                JOIN public.ontologyterm ot ON pot.phenotypeterms_id = ot.id
                WHERE pa.id = 210270365
                """
            )
        ).mappings().one()

    terms_by_curie = {row["curie"]: row for row in ontology_terms}
    assert terms_by_curie["DOID:0050434"]["ontologytermtype"] == "DOTerm"
    assert terms_by_curie["CHEBI:16113"]["ontologytermtype"] == "CHEBITerm"
    assert terms_by_curie["MP:0001569"]["ontologytermtype"] == "MPTerm"
    assert terms_by_curie["WBPhenotype:0000180"]["ontologytermtype"] == "WBPhenotypeTerm"

    assert {row["id"] for row in disease_rows} == {209127250, 209127267, 209127402}
    assert all(row["disease_curie"] and row["relation_name"] for row in disease_rows)
    assert condition_relation["condition_relation_type"] == "has_condition"
    assert condition_relation["condition_count"] >= 1
    assert phenotype_projection["curie"] == "MP:0003733"
    assert phenotype_projection["ontologytermtype"] == "MPTerm"


def test_live_db_representative_gene_expression_projection_rows(live_db_engine):
    with live_db_engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT gea.id AS annotation_id,
                       gea.uniqueid,
                       org.abbreviation AS data_provider,
                       be.primaryexternalid AS gene_primary_external_id,
                       symbol.displaytext AS gene_symbol,
                       relation.name AS relation_name,
                       gea.evidenceitem_id AS reference_id,
                       exp.uniqueid AS experiment_unique_id,
                       assay.curie AS assay_curie,
                       gea.whenexpressedstagename,
                       gea.whereexpressedstatement,
                       anatomy.curie AS anatomical_structure_curie,
                       cell.curie AS cellular_component_curie
                FROM public.geneexpressionannotation gea
                LEFT JOIN public.organization org ON org.id = gea.dataprovider_id
                LEFT JOIN public.biologicalentity be
                  ON be.id = gea.expressionannotationsubject_id
                LEFT JOIN public.slotannotation symbol
                  ON symbol.singlegene_id = be.id
                 AND symbol.slotannotationtype = 'GeneSymbolSlotAnnotation'
                 AND symbol.obsolete = false
                LEFT JOIN public.vocabularyterm relation ON relation.id = gea.relation_id
                LEFT JOIN public.geneexpressionexperiment exp
                  ON exp.id = gea.expressionexperiment_id
                LEFT JOIN public.ontologyterm assay ON assay.id = gea.expressionassayused_id
                LEFT JOIN public.expressionpattern pattern
                  ON pattern.id = gea.expressionpattern_id
                LEFT JOIN public.anatomicalsite site
                  ON site.id = pattern.whereexpressed_id
                LEFT JOIN public.ontologyterm anatomy
                  ON anatomy.id = site.anatomicalstructure_id
                LEFT JOIN public.ontologyterm cell
                  ON cell.id = site.cellularcomponentterm_id
                WHERE gea.id IN (206552169, 205864243)
                ORDER BY gea.id
                """
            )
        ).mappings().all()
        uberon_rows = conn.execute(
            text(
                """
                SELECT gea.id AS annotation_id, ot.curie, ot.name
                FROM public.geneexpressionannotation gea
                JOIN public.expressionpattern pattern
                  ON pattern.id = gea.expressionpattern_id
                JOIN public.anatomicalsite_anatomicalstructureuberonterms rel
                  ON rel.anatomicalsite_id = pattern.whereexpressed_id
                JOIN public.ontologyterm ot
                  ON ot.id = rel.anatomicalstructureuberonterms_id
                WHERE gea.id = 206552169
                """
            )
        ).mappings().all()

    rows_by_id = {row["annotation_id"]: row for row in rows}
    assert set(rows_by_id) == {206552169, 205864243}
    assert rows_by_id[206552169]["gene_symbol"] == "Tmem67"
    assert rows_by_id[206552169]["anatomical_structure_curie"] == "EMAPA:17373"
    assert rows_by_id[205864243]["gene_symbol"] == "Lta"
    assert rows_by_id[205864243]["cellular_component_curie"] == "GO:0005615"
    assert rows_by_id[205864243]["reference_id"] == 419039
    assert {row["curie"] for row in uberon_rows} == {"UBERON:0001008"}


def test_live_db_cited_reference_allele_lookup_and_reference_counts(live_db_engine):
    """Verify the exact shipped cited-reference lookup and reference-count SQL against live Postgres."""
    from pathlib import Path
    import sys

    from sqlalchemy import bindparam

    repo_root = Path(__file__).resolve().parents[5]
    alliance_src = str(repo_root / "packages" / "alliance" / "python" / "src")
    if alliance_src not in sys.path:
        sys.path.insert(0, alliance_src)

    from agr_ai_curation_alliance.tools.agr_curation import (
        _ALLELE_BY_REFERENCE_SQL_TEXT,
        _ALLELE_REFERENCE_LOOKUP_SQL_TEXT,
    )
    from agr_ai_curation_alliance.tools.agr_lookup import (
        ALLELE_REFERENCE_COUNT_SQL_TEXT,
    )

    ref_sql = text(_ALLELE_REFERENCE_LOOKUP_SQL_TEXT)
    allele_sql = text(_ALLELE_BY_REFERENCE_SQL_TEXT).bindparams(
        bindparam("ref_ids", expanding=True)
    )
    count_sql = text(ALLELE_REFERENCE_COUNT_SQL_TEXT).bindparams(
        bindparam("allele_curies", expanding=True)
    )

    with live_db_engine.connect() as conn:
        # 1) Unscoped PMID lookup: PMID:29532590 -> Elf5<em1(cre)Jilu> (MGI:7439765)
        refs = conn.execute(ref_sql, {"ref_curie": "PMID:29532590"}).fetchall()
        assert refs
        ref_ids = [int(row[0]) for row in refs]
        alleles = conn.execute(
            allele_sql,
            {
                "ref_ids": ref_ids,
                "taxon_curie": "NCBITaxon:10090",
                "gene_curie": None,
                "probe": 51,
            },
        ).fetchall()
        allele_curies = {row[0] for row in alleles}
        assert "MGI:7439765" in allele_curies
        assert all(row[1] for row in alleles)

        # 2) Gene-scoped PMID lookup: PMID:35894043 + Ets1 (MGI:95455) -> Ets1<tm2.1Rga> (MGI:7460359)
        ets1_refs = conn.execute(ref_sql, {"ref_curie": "PMID:35894043"}).fetchall()
        assert ets1_refs
        ets1_ref_ids = [int(row[0]) for row in ets1_refs]
        ets1_alleles = conn.execute(
            allele_sql,
            {
                "ref_ids": ets1_ref_ids,
                "taxon_curie": "NCBITaxon:10090",
                "gene_curie": "MGI:95455",
                "probe": 51,
            },
        ).fetchall()
        assert "MGI:7460359" in {row[0] for row in ets1_alleles}

        # 3) Crossreference DOI resolution via the shipped reference lookup SQL
        doi_row = conn.execute(
            text(
                """
                SELECT rc.reference_id, cr.referencedcurie
                FROM public.crossreference cr
                JOIN public.reference_crossreference rc ON rc.crossreferences_id = cr.id
                JOIN public.reference r ON r.id = rc.reference_id
                WHERE cr.referencedcurie LIKE 'DOI:%'
                  AND NULLIF(r.curie, '') IS NOT NULL
                  AND NOT cr.obsolete
                  AND NOT cr.internal
                  AND NOT r.obsolete
                  AND NOT r.internal
                ORDER BY (rc.reference_id = :rid) DESC, cr.referencedcurie ASC
                LIMIT 1
                """
            ),
            {"rid": ref_ids[0]},
        ).fetchone()
        assert doi_row and doi_row[0] and doi_row[1]
        doi_refs = conn.execute(ref_sql, {"ref_curie": str(doi_row[1])}).fetchall()
        assert int(doi_row[0]) in {int(row[0]) for row in doi_refs}

        # 4) Reference counts separate 5XFAD 6799Vas (MGI:3693208) from 7031Vas (MGI:8350160)
        counts = dict(
            conn.execute(
                count_sql, {"allele_curies": ["MGI:3693208", "MGI:8350160"]}
            ).fetchall()
        )
        assert counts["MGI:3693208"] > counts["MGI:8350160"] >= 1

        # 5) Verify indexed execution plans on the real shipped reference-lookup and count queries
        explain_allele_sql = text(f"EXPLAIN {_ALLELE_BY_REFERENCE_SQL_TEXT}").bindparams(
            bindparam("ref_ids", expanding=True)
        )
        allele_plan = [
            row[0]
            for row in conn.execute(
                explain_allele_sql,
                {
                    "ref_ids": ref_ids,
                    "taxon_curie": "NCBITaxon:10090",
                    "gene_curie": None,
                    "probe": 51,
                },
            ).fetchall()
        ]
        assert any("Index" in line for line in allele_plan), allele_plan
        assert not any(
            "Seq Scan on allele_reference" in line or "Seq Scan on biologicalentity" in line
            for line in allele_plan
        ), allele_plan

        explain_count_sql = text(f"EXPLAIN {ALLELE_REFERENCE_COUNT_SQL_TEXT}").bindparams(
            bindparam("allele_curies", expanding=True)
        )
        count_plan = [
            row[0]
            for row in conn.execute(
                explain_count_sql,
                {"allele_curies": ["MGI:3693208", "MGI:8350160"]},
            ).fetchall()
        ]
        assert any("Index" in line for line in count_plan), count_plan
        assert not any(
            "Seq Scan on allele_reference" in line or "Seq Scan on biologicalentity" in line
            for line in count_plan
        ), count_plan


def test_live_db_mutation_description_and_functional_impact_sql(live_db_engine):
    """Verify shipped mutation_description and functional-impact SQL against live Postgres."""
    from pathlib import Path
    import sys

    from sqlalchemy import bindparam

    repo_root = Path(__file__).resolve().parents[5]
    alliance_src = str(repo_root / "packages" / "alliance" / "python" / "src")
    if alliance_src not in sys.path:
        sys.path.insert(0, alliance_src)

    from agr_ai_curation_alliance.tools.agr_curation import _KNOWN_ALLELE_FUNCTIONAL_IMPACT_TERMS
    from agr_ai_curation_alliance.tools.agr_lookup import (
        ALLELE_FUNCTIONAL_IMPACT_CHECK_SQL_TEXT,
        ALLELE_MUTATION_DESCRIPTION_SQL_TEXT,
    )

    note_sql = text(ALLELE_MUTATION_DESCRIPTION_SQL_TEXT).bindparams(
        bindparam("allele_curies", expanding=True)
    )
    impact_sql = text(ALLELE_FUNCTIONAL_IMPACT_CHECK_SQL_TEXT)

    with live_db_engine.connect() as conn:
        # 1) Public non-obsolete mutation_description notes exist for known MGI alleles
        note_rows = conn.execute(
            note_sql,
            {"allele_curies": ["MGI:3026635", "MGI:7451128", "MGI:7586351"]},
        ).fetchall()
        curies_with_notes = {str(row[0]) for row in note_rows}
        assert {"MGI:3026635", "MGI:7451128", "MGI:7586351"}.issubset(curies_with_notes)
        assert all(isinstance(row[2], str) and row[2].strip() for row in note_rows)

        # 2) Verify indexed execution plan for ALLELE_MUTATION_DESCRIPTION_SQL_TEXT
        explain_note_sql = text(f"EXPLAIN {ALLELE_MUTATION_DESCRIPTION_SQL_TEXT}").bindparams(
            bindparam("allele_curies", expanding=True)
        )
        note_plan = [
            row[0]
            for row in conn.execute(
                explain_note_sql,
                {"allele_curies": ["MGI:3026635", "MGI:7451128", "MGI:7586351"]},
            ).fetchall()
        ]
        assert any("Index" in line for line in note_plan), note_plan
        assert not any(
            "Seq Scan on biologicalentity" in line or "Seq Scan on note" in line
            for line in note_plan
        ), note_plan

        # 3) Functional-impact vocabulary check accepts real terms and rejects typos
        assert conn.execute(impact_sql, {"impact": "reporter"}).fetchall()
        assert not conn.execute(impact_sql, {"impact": "amorphic_(null/knout)"}).fetchall()

        # 4) Every term in _KNOWN_ALLELE_FUNCTIONAL_IMPACT_TERMS matches live DB vocabulary
        for term in sorted(_KNOWN_ALLELE_FUNCTIONAL_IMPACT_TERMS):
            assert conn.execute(impact_sql, {"impact": term}).fetchall(), f"Missing live impact term: {term}"
