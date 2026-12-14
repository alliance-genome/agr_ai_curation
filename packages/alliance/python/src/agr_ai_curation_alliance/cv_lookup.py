"""Alliance catalogue reads on short-lived connections independent of validator pools."""

from contextlib import closing
from typing import Any, Mapping

import psycopg2
from psycopg2.extras import RealDictCursor


def _read(sql: str, params: Mapping[str, Any], timeout: int) -> list[dict[str, Any]]:
    from agr_ai_curation_runtime import get_curation_resolver

    url = get_curation_resolver().get_connection_url()
    if not url:
        raise RuntimeError("Curation database is not configured for vocabulary lookup")
    with closing(psycopg2.connect(url, connect_timeout=timeout,
                                  options=f"-c statement_timeout={timeout * 1000}")) as connection:
        connection.set_session(readonly=True)
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(sql, params)
            return [dict(row) for row in cursor.fetchall()]


def vocabulary_terms(scope: Mapping[str, Any], timeout: int) -> list[dict[str, Any]]:
    subset = scope.get("subset")
    return _read("""
        SELECT t.name AS label, t.name AS term_name, v.name AS vocabulary, t.id AS internal_id
        FROM public.vocabularyterm t JOIN public.vocabulary v ON v.id = t.vocabulary_id
        WHERE v.name = %(vocabulary)s AND NOT v.obsolete AND NOT t.obsolete
          AND (%(term)s IS NULL OR t.name = %(term)s)
          AND (%(sets)s IS NULL OR EXISTS (
              SELECT 1 FROM public.vocabularytermset_vocabularyterm m
              JOIN public.vocabularytermset s ON s.id = m.vocabularytermsets_id
              WHERE m.memberterms_id = t.id AND NOT s.obsolete AND s.name = ANY(%(sets)s)
          ))
        ORDER BY t.name, t.id
    """, {"vocabulary": scope["vocabulary"], "term": scope.get("term_name"),
          "sets": [subset] if isinstance(subset, str) else subset}, timeout)


def data_providers(scope: Mapping[str, Any], timeout: int) -> list[dict[str, Any]]:
    """Keep one selectable abbreviation even when multiple species share a provider."""
    return _read("""
        SELECT o.abbreviation AS label, o.abbreviation, o.fullname AS display_name,
               ARRAY(SELECT s.fullname || ' (' || t.curie || ')'
                     FROM public.species s JOIN public.ontologyterm t ON t.id = s.taxon_id
                     WHERE s.dataprovider_id = o.id AND NOT s.obsolete ORDER BY s.fullname) AS species
        FROM public.organization o WHERE NOT o.obsolete ORDER BY o.abbreviation
    """, {}, timeout)


_DISEASE_RELATION_SCOPE_LABELS: dict[tuple[str, ...], str] = {
    ("Gene Disease Relation", "Via Orthology Disease Relation"): "Allowed relations for gene rows",
    ("Allele Disease Relation",): "Allowed relations for allele rows",
    ("AGM Disease Relation",): "Allowed relations for AGM rows",
}


def vocabulary_scope_label(scope: Mapping[str, Any]) -> str | None:
    """Return Alliance's plain-English scope subtitle for subject-scoped disease relations."""
    if scope.get("vocabulary") != "Disease Relation":
        return None
    subset = scope.get("subset")
    if isinstance(subset, str):
        sets: tuple[str, ...] = (subset,)
    elif isinstance(subset, (list, tuple)):
        sets = tuple(str(item) for item in subset)
    else:
        return None
    return _DISEASE_RELATION_SCOPE_LABELS.get(sets)
