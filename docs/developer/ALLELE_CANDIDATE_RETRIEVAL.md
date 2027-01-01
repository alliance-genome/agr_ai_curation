# Bounded allele candidate retrieval

`agr-curation-api-client==0.16.0` owns the rich database search and detail queries.
The Alliance tool uses the same retrieval path for single and bulk allele searches,
and the rich detail API for `get_allele_by_id`. Existing exact-symbol lookup remains
available. A search candidate is not a confirmed paper identity, even when unique.

Keep `allele_symbol` literal. Pass an explicit paper-supported gene separately as
`gene_id` or `gene_symbol`, supplier/source text as `allele_attribution`, and a
structured impact such as `conditional_ready` as `allele_functional_impact`.
Gene relationships and taxon constrain eligibility; attribution and impact rank
eligible candidates before the discovery cutoff. No source-specific identifier is
special-cased. Missing facts remain unknown. If literal discovery returns nothing without a gene scope, the
bounded trigram search reports both its retrieval method and any unsupported
attribution or impact hints in coverage and the lookup message. An exact synonym
or record ID alone cannot identify the line used in a paper. When source clues
remain unexplained, a validator can continue with a verified gene alone, or
combine it with source-backed literal design text and ranking hints.

The default discovery budget is 200, while the default display is 20. Both can be
tuned separately (see `AGR_ALLELE_*` settings in `.env.example`). Discovery bounds
detail hydration, while SQL selection may scan more rows. Candidates carry
names, synonyms, verified gene associations, functional impacts, mutation types,
ranking reasons and annotation-cap flags. Rich facts appear once in tool `data`;
canonical tracking projections retain only compact identity/match metadata.

`coverage` describes discovered and displayed counts, their respective caps, and
missing detail rows. A capped count is never an exact database total. Bulk response
caps update each affected input's coverage. When the input cap skips symbols,
`coverage.input_cap_skipped` lists them separately from the searches performed.
Each validator request receives the counts, outcomes, records and skipped symbols
for its own inputs. A detail-source outage is reported as transient even when
some candidate rows were retrieved. The allele result includes a request-level
`search_summary`.
Discovered and displayed counts track distinct allele identifiers returned across
allele lookup attempts (excluding auxiliary non-allele calls such as `search_genes`),
plus conservative undisplayed counts for unsuperseded capped scopes. Re-running a
display-capped query with a larger `limit` for the same scope supersedes the earlier
display cap. Assessed, retained, and resolved counts track distinct allele identifiers.
A cap, a failed search or an unassessed row leaves the search incomplete even when
independent evidence resolves the identity. All assessed candidates keep their
dispositions and explanations, including exclusions. Only selected or plausible
records enter `allele_candidates`.

The result schema change requires a new authenticated validation and review
round to replay an older allele recipe. Previously published snapshots remain
readable under the validation history contract.

Regression coverage includes literal FlyBase notation, single/bulk parity, explicit
scope and separate clues, candidate uncertainty, compact projections, source outage
versus no-match, bulk limits, and durable coverage. Package SQL tests plus separate
read-only live database checks cover discovery beyond the old display cutoff.

## Gene scope resolution

Before allele discovery, the application resolves `gene_id`/`gene_symbol` to one
active canonical gene using the pinned client's existing gene APIs. Symbols and
stored aliases require the supplied taxon/provider; no MOD or species is assumed.
Only exact, case-insensitive database matches qualify. Partial matches are not
identity evidence. An explicit gene ID can establish taxon from its record, but
conflicting supplied scope is rejected. Obsolete/internal genes are excluded.

Gene discovery uses the existing `discovery_limit` budget plus one sentinel row.
The client returns exact matches before partial matches, so filling the remaining
budget with partial matches does not imply incomplete exact discovery. Capped
exact discovery, missing details, ambiguous matches, and unresolved scope prevent
allele discovery; they are not reported as an allele no-match. Source failures
remain transient. `coverage.gene_scope` records the original clue, canonical ID
when resolved, taxon, and outcome. On scope failure, `allele_search_performed` is
false. Once resolved, the literal allele query and all existing relationship,
taxon and candidate-coverage checks are preserved for single and bulk searches.
This does not establish the paper-specific allele identity or generate synonyms.
