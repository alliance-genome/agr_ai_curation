import { describe, expect, it } from 'vitest'

import type {
  CurationCandidate,
  CurationDraftField,
  DomainEnvelopeEvidenceAnchorProjection,
  DomainEnvelopeReviewFieldResolution,
  DomainEnvelopeReviewResolvedValue,
  DomainEnvelopeReviewRow,
  DomainEnvelopeValidationStatus,
  DomainEnvelopeValidationSummaryProjection,
} from '@/features/curation/types'
import {
  buildWorkspaceEnvelopeObjectReviewRows,
  type WorkspaceEnvelopeObjectReviewRow,
} from '@/features/curation/workspace/envelopeObjectReviewRows'
import {
  buildHorizontalGridModel,
  HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
} from './horizontalGridModel'

function draftField({
  fieldKey,
  fieldPath = fieldKey,
  label,
  order,
  value = null,
  required = false,
  readOnly = false,
  renderAs,
  groupKey = 'details',
  groupLabel = 'Details',
}: {
  fieldKey: string
  fieldPath?: string
  label: string
  order: number
  value?: unknown
  required?: boolean
  readOnly?: boolean
  renderAs?: string
  groupKey?: string
  groupLabel?: string
}): CurationDraftField {
  return {
    field_key: fieldKey,
    label,
    value,
    seed_value: value,
    field_type: 'string',
    group_key: groupKey,
    group_label: groupLabel,
    order,
    required,
    read_only: readOnly,
    dirty: false,
    stale_validation: false,
    evidence_anchor_ids: [],
    validation_result: null,
    metadata: {
      source_field_path: fieldPath,
      ...(renderAs ? { field_metadata: { render_as: renderAs } } : {}),
    },
  }
}

function candidate({
  id,
  objectId,
  order,
  fields,
  adapterKey = 'domain-pack',
  displayLabel = null,
}: {
  id: string
  objectId: string
  order: number
  fields: CurationDraftField[]
  adapterKey?: string
  displayLabel?: string | null
}): CurationCandidate {
  return {
    candidate_id: id,
    session_id: 'session-1',
    source: 'extracted',
    status: 'pending',
    order,
    adapter_key: adapterKey,
    display_label: displayLabel,
    projection_ref: {
      envelope_id: 'envelope-1',
      object_id: objectId,
      envelope_revision: 4,
    },
    draft: {
      draft_id: `draft-${id}`,
      candidate_id: id,
      adapter_key: adapterKey,
      version: 1,
      fields,
      created_at: '2026-08-11T12:00:00Z',
      updated_at: '2026-08-11T12:00:00Z',
      metadata: {},
    },
    evidence_anchors: [],
    created_at: '2026-08-11T12:00:00Z',
    updated_at: '2026-08-11T12:00:00Z',
    metadata: { source: id },
  }
}

function reviewRow(
  objectId: string,
  displayLabel: string,
  secondaryLabel: string | null = null,
): DomainEnvelopeReviewRow {
  return {
    envelope_id: 'envelope-1',
    object_id: objectId,
    envelope_revision: 4,
    domain_pack_id: 'fixture.horizontal_grid',
    domain_pack_version: '1.0.0',
    object_type: 'FixtureObject',
    object_role: 'curatable_unit',
    status: 'draft',
    validation_state: 'unresolved',
    projection_type: 'workspace_review_row',
    projection_key: objectId,
    display_label: displayLabel,
    secondary_label: secondaryLabel,
    summary_fields: [],
    schema_provider: null,
    schema_ref: {},
    object_model_ref: {},
    model_field_ref: {},
    metadata: { context_source: objectId },
  }
}

function workspaceRow({
  candidate: rowCandidate,
  row = reviewRow(
    rowCandidate.projection_ref!.object_id,
    `Review ${rowCandidate.projection_ref!.object_id}`,
  ),
  evidence = [],
  validation = [],
}: {
  candidate: CurationCandidate
  row?: DomainEnvelopeReviewRow | null
  evidence?: DomainEnvelopeEvidenceAnchorProjection[]
  validation?: DomainEnvelopeValidationSummaryProjection[]
}): WorkspaceEnvelopeObjectReviewRow {
  return {
    candidate: rowCandidate,
    projectionRef: rowCandidate.projection_ref!,
    reviewRow: row,
    evidenceAnchors: evidence,
    validationSummaries: validation,
  }
}

function modelForRows(rows: WorkspaceEnvelopeObjectReviewRow[]) {
  return buildHorizontalGridModel({
    candidates: rows.map((row) => row.candidate),
    envelopeReviewRows: rows,
  })
}

function evidenceProjection({
  id,
  fieldPath,
}: {
  id: string
  fieldPath: string | null
}): DomainEnvelopeEvidenceAnchorProjection {
  return {
    anchor_id: id,
    evidence_record_id: `record-${id}`,
    envelope_id: 'envelope-1',
    object_id: 'object-a',
    object_type: 'FixtureObject',
    field_path: fieldPath,
    envelope_revision: 4,
    document_id: 'document-1',
    quote: `Evidence ${id}`,
    page_number: 2,
    page_label: null,
    chunk_id: `chunk-${id}`,
    chunk_ids: [`chunk-${id}`],
    section_title: 'Results',
    subsection_title: null,
    figure_reference: null,
    table_reference: null,
    source_id: null,
    source_title: null,
    source_url: null,
    anchor: {
      anchor_kind: 'snippet',
      locator_quality: 'exact_quote',
      supports_decision: 'supports',
      snippet_text: `Evidence ${id}`,
      sentence_text: `Evidence ${id}`,
      viewer_search_text: `Evidence ${id}`,
      page_number: 2,
      section_title: 'Results',
      chunk_ids: [`chunk-${id}`],
    },
    metadata: {},
  }
}

function validationProjection({
  id,
  fieldPath,
  status,
  findings,
  openFindings,
}: {
  id: string
  fieldPath: string | null
  status: DomainEnvelopeValidationStatus
  findings: number
  openFindings: number
}): DomainEnvelopeValidationSummaryProjection {
  return {
    summary_id: id,
    envelope_id: 'envelope-1',
    object_id: 'object-a',
    object_type: 'FixtureObject',
    field_path: fieldPath,
    envelope_revision: 4,
    status,
    highest_severity: openFindings > 0 ? 'warning' : null,
    finding_count: findings,
    open_finding_count: openFindings,
    finding_ids: [],
    codes: [],
    messages: [],
    findings: [],
  }
}

function resolvedValue(
  overrides: Partial<DomainEnvelopeReviewResolvedValue> = {},
): DomainEnvelopeReviewResolvedValue {
  return {
    value_path: 'site',
    display_text: 'gut (ONT:0000101)',
    mention: 'structures near the gut',
    resolution_state: 'resolved',
    lookup_outcome: 'matched',
    lookup_result: 'Matched',
    validator_explanation: 'Exact synonym match.',
    validator_curator_message: null,
    override_disagreements: [],
    identity_field_paths: ['site.curie', 'site.name'],
    id_key: 'curie',
    label_key: 'name',
    validated_keys: [],
    stored_identity: {},
    container_protected: false,
    overridable: true,
    ...overrides,
  }
}

const UNRESOLVED_SITE: DomainEnvelopeReviewResolvedValue = resolvedValue({
  display_text: 'UNRESOLVED',
  mention: 'structures near the residual body',
  resolution_state: 'unresolved',
  lookup_outcome: 'not_found',
  lookup_result: 'Not found',
  validator_explanation: 'No term matched the wording.',
})

function reviewRowWithFields(
  objectId: string,
  fields: Array<{
    path: string
    resolution: DomainEnvelopeReviewFieldResolution | null
    primary_label?: string | null
    identifier_text?: string | null
  }>,
  { workspace = true }: { workspace?: boolean } = {},
): DomainEnvelopeReviewRow {
  const rowFields = fields.map(({ path, resolution, primary_label, identifier_text }, index) => ({
    field_path: path,
    label: path,
    value: null,
    field_type: 'string',
    metadata: { workspace_order: index },
    resolution,
    ...(primary_label !== undefined ? { primary_label } : {}),
    ...(identifier_text !== undefined ? { identifier_text } : {}),
  }))
  const row = reviewRow(objectId, `Review ${objectId}`)
  return workspace
    ? { ...row, metadata: { ...row.metadata, workspace_fields: rowFields } }
    : { ...row, summary_fields: rowFields }
}

describe('buildHorizontalGridModel', () => {
  it.each([undefined, { mode: 'all' }])('uses live policy instead of a stale candidate snapshot: %j', (snapshotPolicy) => {
    const geneCandidate = candidate({
      id: 'candidate-gene',
      objectId: 'object-gene',
      order: 0,
      adapterKey: 'gene',
      fields: [
        draftField({
          fieldKey: 'gene-symbol',
          fieldPath: 'gene_symbol',
          label: 'Gene symbol',
          order: 0,
          value: 'abc',
          groupKey: 'identity',
          groupLabel: 'Gene identity',
        }),
        draftField({
          fieldKey: 'species',
          label: 'Species',
          order: 1,
          value: 'Example organism',
          readOnly: true,
          groupKey: 'identity',
          groupLabel: 'Gene identity',
        }),
        draftField({
          fieldKey: 'proposed-symbol',
          fieldPath: 'proposed_gene_symbol',
          label: 'Proposed gene symbol',
          order: 2,
          value: 'abc',
          readOnly: true,
          renderAs: 'divergence',
          groupKey: 'ai_proposal',
          groupLabel: 'AI proposal',
        }),
        draftField({
          fieldKey: 'section',
          label: 'Section',
          order: 3,
          value: 'Results',
          readOnly: true,
          groupKey: 'evidence_location',
          groupLabel: 'Evidence location',
        }),
        draftField({
          fieldKey: 'confidence',
          label: 'Confidence',
          order: 4,
          value: 'high',
          readOnly: true,
          groupKey: 'provenance',
          groupLabel: 'Provenance & notes',
        }),
      ],
    })
    geneCandidate.metadata = {
      ...geneCandidate.metadata,
      domain_pack_id: 'gene',
      object_type: 'gene_mention_evidence',
      review_row_metadata: {
        workspace_display: { review_policy: snapshotPolicy },
      },
    }

    const liveRow = reviewRow('object-gene', 'Live record')
    liveRow.metadata = {
      workspace_display: { review_policy: { mode: 'groups', decision_groups: ['identity'] } },
    }
    const model = modelForRows([workspaceRow({ candidate: geneCandidate, row: liveRow })])

    expect(model.columns.map((column) => column.fieldPath)).toEqual([
      null,
      'gene_symbol',
      'species',
    ])
    // An unvalidated value reads UNRESOLVED; the extractor's proposal stays in
    // the comparison and never takes the validated value's place.
    expect(model.rows[0]!.cells[0]).toMatchObject({
      extractorComparison: { outcome: 'unresolved', value: 'abc' },
      value: 'abc',
      displayText: 'UNRESOLVED',
    })

    // Another row can expose a shared column without making it a decision here.
    const unrestricted = candidate({
      id: 'candidate-other', objectId: 'object-other', order: 1,
      fields: [draftField({ fieldKey: 'confidence', label: 'Confidence', order: 0, value: 'low' })],
    })
    const mixed = modelForRows([
      workspaceRow({ candidate: geneCandidate, row: liveRow }),
      workspaceRow({ candidate: unrestricted }),
    ])
    expect(mixed.rows[0]!.cells.find((cell) => cell.fieldPath === 'confidence')).toMatchObject({
      hasField: false, fieldKey: null, value: null,
    })
    expect(mixed.rows[1]!.cells.find((cell) => cell.fieldPath === 'confidence')).toMatchObject({
      hasField: true, value: 'low',
    })
  })

  it.each([null, reviewRow('object-custom', 'Custom record')])(
    'shows every field without a live policy despite a restrictive snapshot: %j',
    (liveRow) => {
      const custom = candidate({
        id: 'candidate-custom', objectId: 'object-custom', order: 0,
        fields: [
          draftField({ fieldKey: 'label', label: 'Label', order: 0, value: 'Record' }),
          draftField({ fieldKey: 'notes', label: 'Notes', order: 1, value: 'Context' }),
        ],
      })
      custom.metadata.review_row_metadata = {
        workspace_display: { review_policy: { mode: 'fields', decision_fields: ['label'] } },
      }
      if (liveRow === null) {
        expect(() => modelForRows([workspaceRow({ candidate: custom, row: null })]))
          .toThrow('unresolved envelope review row')
        custom.projection_ref = null
      }
      const model = buildHorizontalGridModel({
        candidates: [custom],
        envelopeReviewRows: liveRow ? [workspaceRow({ candidate: custom, row: liveRow })] : [],
      })
      expect(model.columns.map((column) => column.fieldPath)).toEqual([null, 'label', 'notes'])
      expect(model.rows[0]!.cells.map((cell) => cell.value)).toEqual(['Record', 'Context'])
    },
  )

  it('shows the stored rationale on the row context instead of a decision column', () => {
    const fields = (value: unknown) => [
      draftField({ fieldKey: 'term', label: 'Term', order: 0, value: 'Term one' }),
      draftField({
        fieldKey: 'rationale',
        label: 'Rationale',
        order: 1,
        value,
        readOnly: true,
        groupKey: 'rationale',
        groupLabel: 'Rationale',
      }),
    ]
    const recorded = candidate({
      id: 'candidate-recorded',
      objectId: 'object-recorded',
      order: 0,
      fields: fields('  Knockdown removed the phenotype that the rescue restored.  '),
    })
    const notRecorded = candidate({
      id: 'candidate-not-recorded',
      objectId: 'object-not-recorded',
      order: 1,
      fields: fields(null),
    })
    const undeclared = candidate({
      id: 'candidate-undeclared',
      objectId: 'object-undeclared',
      order: 2,
      fields: [draftField({ fieldKey: 'term', label: 'Term', order: 0, value: 'Term two' })],
    })

    const model = modelForRows([
      workspaceRow({ candidate: recorded }),
      workspaceRow({ candidate: notRecorded }),
      workspaceRow({ candidate: undeclared }),
    ])

    expect(model.columns.map((column) => column.fieldPath)).toEqual([null, 'term'])
    expect(model.rows.map((row) => row.contextCell.value.rationale)).toEqual([
      { value: 'Knockdown removed the phenotype that the rescue restored.' },
      { value: null },
      null,
    ])
  })

  it('projects extractor proposals into their canonical field instead of peer columns', () => {
    const confirmedCandidate = candidate({
      id: 'candidate-confirmed',
      objectId: 'object-confirmed',
      order: 0,
      fields: [
        draftField({
          fieldKey: 'canonical-symbol',
          fieldPath: 'symbol',
          label: 'Symbol',
          order: 0,
          value: 'abc',
        }),
        draftField({
          fieldKey: 'extractor-symbol',
          fieldPath: 'proposed_symbol',
          label: 'Proposed symbol',
          order: 1,
          value: 'abc',
          readOnly: true,
          renderAs: 'divergence',
        }),
      ],
    })
    const differentCandidate = candidate({
      id: 'candidate-different',
      objectId: 'object-different',
      order: 1,
      fields: [
        draftField({
          fieldKey: 'canonical-symbol',
          fieldPath: 'symbol',
          label: 'Symbol',
          order: 0,
          value: 'abc',
        }),
        draftField({
          fieldKey: 'extractor-symbol',
          fieldPath: 'proposed_symbol',
          label: 'Proposed symbol',
          order: 1,
          value: 'abcd',
          readOnly: true,
          renderAs: 'divergence',
        }),
      ],
    })
    const unresolvedCandidate = candidate({
      id: 'candidate-unresolved',
      objectId: 'object-unresolved',
      order: 2,
      fields: [
        draftField({
          fieldKey: 'canonical-symbol',
          fieldPath: 'symbol',
          label: 'Symbol',
          order: 0,
          value: null,
        }),
        draftField({
          fieldKey: 'extractor-symbol',
          fieldPath: 'proposed_symbol',
          label: 'Proposed symbol',
          order: 1,
          value: 'abcd',
          readOnly: true,
          renderAs: 'divergence',
        }),
      ],
    })
    const overriddenCandidate = candidate({
      id: 'candidate-overridden',
      objectId: 'object-overridden',
      order: 3,
      fields: [
        draftField({
          fieldKey: 'canonical-symbol',
          fieldPath: 'symbol',
          label: 'Symbol',
          order: 0,
          value: 'curator-symbol',
        }),
        draftField({
          fieldKey: 'extractor-symbol',
          fieldPath: 'proposed_symbol',
          label: 'Proposed symbol',
          order: 1,
          value: 'extracted-symbol',
          readOnly: true,
          renderAs: 'divergence',
        }),
      ],
    })
    const emptyOverrideCandidate = candidate({
      id: 'candidate-empty-override',
      objectId: 'object-empty-override',
      order: 4,
      fields: [
        draftField({
          fieldKey: 'canonical-symbol',
          fieldPath: 'symbol',
          label: 'Symbol',
          order: 0,
          value: null,
        }),
        draftField({
          fieldKey: 'extractor-symbol',
          fieldPath: 'proposed_symbol',
          label: 'Proposed symbol',
          order: 1,
          value: 'extracted-symbol',
          readOnly: true,
          renderAs: 'divergence',
        }),
      ],
    })
    const staleCandidate = candidate({
      id: 'candidate-stale',
      objectId: 'object-stale',
      order: 5,
      fields: [
        {
          ...draftField({
            fieldKey: 'canonical-symbol',
            fieldPath: 'symbol',
            label: 'Symbol',
            order: 0,
            value: 'edited-symbol',
          }),
          stale_validation: true,
        },
        draftField({
          fieldKey: 'extractor-symbol',
          fieldPath: 'proposed_symbol',
          label: 'Proposed symbol',
          order: 1,
          value: 'extracted-symbol',
          readOnly: true,
          renderAs: 'divergence',
        }),
      ],
    })

    const model = modelForRows([
      workspaceRow({
        candidate: confirmedCandidate,
        validation: [validationProjection({
          id: 'confirmed-symbol',
          fieldPath: 'symbol',
          status: 'resolved',
          findings: 0,
          openFindings: 0,
        })],
      }),
      workspaceRow({
        candidate: differentCandidate,
        validation: [validationProjection({
          id: 'different-symbol',
          fieldPath: 'symbol',
          status: 'resolved',
          findings: 0,
          openFindings: 0,
        })],
      }),
      workspaceRow({ candidate: unresolvedCandidate }),
      workspaceRow({
        candidate: overriddenCandidate,
        validation: [validationProjection({
          id: 'overridden-symbol',
          fieldPath: 'symbol',
          status: 'waived',
          findings: 1,
          openFindings: 0,
        })],
      }),
      workspaceRow({
        candidate: emptyOverrideCandidate,
        validation: [validationProjection({
          id: 'empty-overridden-symbol',
          fieldPath: 'symbol',
          status: 'waived',
          findings: 1,
          openFindings: 0,
        })],
      }),
      workspaceRow({
        candidate: staleCandidate,
        validation: [validationProjection({
          id: 'stale-symbol',
          fieldPath: 'symbol',
          status: 'resolved',
          findings: 0,
          openFindings: 0,
        })],
      }),
    ])

    expect(model.columns.map((column) => column.fieldPath)).toEqual([null, 'symbol'])
    expect(model.rows[0]!.cells[0]).toMatchObject({
      value: 'abc',
      displayText: 'abc',
      extractorComparison: { outcome: 'confirmed', value: 'abc' },
    })
    expect(model.rows[1]!.cells[0]).toMatchObject({
      state: 'needs-review',
      value: 'abc',
      displayText: 'abc',
      extractorComparison: { outcome: 'different', value: 'abcd' },
    })
    // The canonical slot keeps the canonical value; an unresolved one reads
    // UNRESOLVED and the extractor's proposal stays in the comparison.
    expect(model.rows[2]!.cells[0]).toMatchObject({
      state: 'ai-unconfirmed',
      value: null,
      displayText: 'UNRESOLVED',
      extractorComparison: { outcome: 'unresolved', value: 'abcd' },
    })
    expect(model.rows[3]!.cells[0]).toMatchObject({
      state: 'resolved',
      value: 'curator-symbol',
      displayText: 'curator-symbol',
      extractorComparison: { outcome: 'overridden', value: 'extracted-symbol' },
    })
    expect(model.rows[4]!.cells[0]).toMatchObject({
      state: 'ai-unconfirmed',
      value: null,
      displayText: 'UNRESOLVED',
      extractorComparison: { outcome: 'unresolved', value: 'extracted-symbol' },
    })
    expect(model.rows[5]!.cells[0]).toMatchObject({
      state: 'needs-review',
      value: 'edited-symbol',
      displayText: 'UNRESOLVED',
      staleValidation: true,
      extractorComparison: { outcome: 'unresolved', value: 'extracted-symbol' },
    })
    for (const row of model.rows) {
      expect(row.cells[0]!.displayText).not.toBe('extracted-symbol')
      expect(row.cells[0]!.displayText).not.toBe('abcd')
    }
  })

  it('orders canonical-path columns and heterogeneous rows deterministically', () => {
    const firstCandidate = candidate({
      id: 'candidate-a',
      objectId: 'object-a',
      order: 20,
      fields: [
        draftField({
          fieldKey: 'disease_name',
          fieldPath: 'disease.name',
          label: 'Name',
          order: 20,
          value: 'Example disease',
        }),
        draftField({
          fieldKey: 'gene_name',
          fieldPath: 'gene.name',
          label: 'Name',
          order: 10,
          value: 'Example gene',
          required: true,
        }),
      ],
    })
    const secondCandidate = candidate({
      id: 'candidate-b',
      objectId: 'object-b',
      order: 10,
      fields: [
        draftField({
          fieldKey: 'phenotype_term',
          fieldPath: 'phenotype.term',
          label: 'Term',
          order: 10,
          value: 'Example phenotype',
          readOnly: true,
        }),
      ],
    })

    const model = modelForRows([
      workspaceRow({ candidate: firstCandidate }),
      workspaceRow({ candidate: secondCandidate }),
    ])

    expect(model.columns.map(({ key, label, fieldPath }) => ({ key, label, fieldPath }))).toEqual([
      { key: HORIZONTAL_GRID_CONTEXT_COLUMN_KEY, label: 'Object', fieldPath: null },
      { key: 'field:gene.name', label: 'Name', fieldPath: 'gene.name' },
      { key: 'field:phenotype.term', label: 'Term', fieldPath: 'phenotype.term' },
      { key: 'field:disease.name', label: 'Name', fieldPath: 'disease.name' },
    ])
    expect(model.rows.map((row) => row.candidateId)).toEqual(['candidate-b', 'candidate-a'])
    expect(model.columns.filter((column) => column.label === 'Name')).toHaveLength(2)

    const missingGeneCell = model.rows[0]!.cells.find(
      (cell) => cell.fieldPath === 'gene.name',
    )
    expect(missingGeneCell).toMatchObject({
      fieldKey: null,
      hasField: false,
      required: null,
      readOnly: null,
      staleValidation: null,
    })
    expect(missingGeneCell?.value).toBeNull()
  })

  it('uses adapter field metadata for labels and ordering without changing canonical identity', () => {
    const referenceCandidate = candidate({
      id: 'candidate-reference',
      objectId: 'reference-object',
      order: 0,
      adapterKey: 'reference',
      fields: [
        draftField({
          fieldKey: 'raw-doi',
          fieldPath: 'identifiers.doi',
          label: 'Raw identifier',
          order: -10,
        }),
        draftField({
          fieldKey: 'raw-title',
          fieldPath: 'citation.title',
          label: 'Raw heading',
          order: 999,
        }),
      ],
    })

    const model = modelForRows([workspaceRow({ candidate: referenceCandidate })])

    expect(model.columns.slice(1).map(({ fieldPath, label, order }) => ({
      fieldPath,
      label,
      order,
    }))).toEqual([
      { fieldPath: 'citation.title', label: 'Title', order: 0 },
      { fieldPath: 'identifiers.doi', label: 'DOI', order: 100 },
    ])
    expect(model.rows[0]!.cells.map((cell) => cell.fieldKey)).toEqual([
      'raw-title',
      'raw-doi',
    ])
  })

  it('keeps identity context separate from fields and preserves explicit context metadata', () => {
    const rowCandidate = candidate({
      id: 'candidate-context',
      objectId: 'object-context',
      order: 0,
      displayLabel: 'Candidate label',
      fields: [
        draftField({ fieldKey: 'arbitrary', label: 'Arbitrary', order: 0 }),
      ],
    })
    const model = modelForRows([
      workspaceRow({
        candidate: rowCandidate,
        row: {
          ...reviewRow('object-context', 'Canonical identity', 'Secondary context'),
          summary_fields: [
            {
              field_path: 'relation.stage',
              label: 'Stage',
              value: 'adult',
              field_type: 'ontology_term',
              metadata: { display_order: 20 },
            },
            {
              field_path: 'relation.assay',
              label: 'Assay',
              value: 'RNA-seq',
              field_type: 'string',
              metadata: { display_order: 30 },
            },
          ],
        },
      }),
    ])

    expect(model.rows[0]).toMatchObject({
      candidateId: 'candidate-context',
      contextCell: {
        columnKey: HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
        value: {
          objectId: 'object-context',
          objectType: 'FixtureObject',
          objectRole: 'curatable_unit',
          identityLabel: 'Canonical identity',
          secondaryLabel: 'Secondary context',
          candidateMetadata: { source: 'candidate-context' },
          summaryFields: [
            {
              field_path: 'relation.stage',
              label: 'Stage',
              value: 'adult',
              field_type: 'ontology_term',
              metadata: { display_order: 20 },
            },
            {
              field_path: 'relation.assay',
              label: 'Assay',
              value: 'RNA-seq',
              field_type: 'string',
              metadata: { display_order: 30 },
            },
          ],
          reviewRowMetadata: { context_source: 'object-context' },
        },
      },
    })
    expect(model.rows[0]!.cells).toHaveLength(1)
    expect(model.rows[0]!.cells[0]!.fieldPath).toBe('arbitrary')
  })

  it('associates exact field evidence and keeps otherwise unreachable evidence on context', () => {
    const rowCandidate = candidate({
      id: 'candidate-a',
      objectId: 'object-a',
      order: 0,
      fields: [
        draftField({
          fieldKey: 'gene-symbol-input',
          fieldPath: 'gene.symbol',
          label: 'Symbol',
          order: 0,
        }),
        draftField({
          fieldKey: 'gene-name-input',
          fieldPath: 'gene.name',
          label: 'Name',
          order: 1,
        }),
      ],
    })
    const model = modelForRows([
      workspaceRow({
        candidate: rowCandidate,
        evidence: [
          evidenceProjection({ id: 'name', fieldPath: 'gene.name' }),
          evidenceProjection({ id: 'object', fieldPath: '  ' }),
          evidenceProjection({ id: 'symbol', fieldPath: 'gene.symbol' }),
          evidenceProjection({ id: 'unrepresented', fieldPath: 'other.path' }),
        ],
      }),
    ])

    expect(model.rows[0]!.contextCell.evidence.map((item) => item.anchor_id)).toEqual([
      'object',
      'unrepresented',
    ])
    expect(model.rows[0]!.cells.map((cell) => [
      cell.fieldPath,
      cell.evidence.map((item) => item.anchor_id),
    ])).toEqual([
      ['gene.symbol', ['symbol']],
      ['gene.name', ['name']],
    ])
    expect(model.rows[0]!.evidence.map((item) => item.anchor_id)).toEqual([
      'object',
      'name',
      'symbol',
      'unrepresented',
    ])
    expect(model.rows[0]!.unmappedEvidence.map((item) => item.anchor_id)).toEqual([
      'unrepresented',
    ])
  })

  it('associates path projections with a column when the row lacks its draft field', () => {
    const candidateWithField = candidate({
      id: 'candidate-with-field',
      objectId: 'object-with-field',
      order: 0,
      fields: [
        draftField({
          fieldKey: 'gene-name-input',
          fieldPath: 'gene.name',
          label: 'Name',
          order: 0,
        }),
      ],
    })
    const candidateWithoutField = candidate({
      id: 'candidate-without-field',
      objectId: 'object-without-field',
      order: 1,
      fields: [],
    })
    const model = modelForRows([
      workspaceRow({ candidate: candidateWithField }),
      workspaceRow({
        candidate: candidateWithoutField,
        evidence: [
          evidenceProjection({ id: 'missing-field', fieldPath: 'gene.name' }),
          evidenceProjection({ id: 'unmapped', fieldPath: 'other.path' }),
        ],
        validation: [
          validationProjection({
            id: 'missing-field',
            fieldPath: 'gene.name',
            status: 'blocked',
            findings: 1,
            openFindings: 1,
          }),
          validationProjection({
            id: 'unmapped',
            fieldPath: 'other.path',
            status: 'unresolved',
            findings: 2,
            openFindings: 1,
          }),
        ],
      }),
    ])

    const row = model.rows[1]!
    expect(row.cells[0]).toMatchObject({
      fieldKey: null,
      fieldPath: 'gene.name',
      hasField: false,
      value: null,
      evidence: [{ anchor_id: 'missing-field' }],
      validation: {
        statuses: ['blocked'],
        summaryCount: 1,
        findingCount: 1,
        openFindingCount: 1,
      },
    })
    expect(row.unmappedEvidence.map((item) => item.anchor_id)).toEqual(['unmapped'])
    expect(row.contextCell.evidence.map((item) => item.anchor_id)).toEqual([
      'missing-field',
      'unmapped',
    ])
    expect(row.unmappedValidation).toMatchObject({
      statuses: ['unresolved'],
      summaryCount: 1,
      findingCount: 2,
      openFindingCount: 1,
    })
  })

  it('aggregates existing validation counts and statuses at cell and row scope', () => {
    const rowCandidate = candidate({
      id: 'candidate-a',
      objectId: 'object-a',
      order: 0,
      fields: [
        draftField({
          fieldKey: 'gene-symbol-input',
          fieldPath: 'gene.symbol',
          label: 'Symbol',
          order: 0,
        }),
      ],
    })
    const model = modelForRows([
      workspaceRow({
        candidate: rowCandidate,
        validation: [
          validationProjection({
            id: 'field-resolved',
            fieldPath: 'gene.symbol',
            status: 'resolved',
            findings: 2,
            openFindings: 0,
          }),
          validationProjection({
            id: 'object-unresolved',
            fieldPath: ' ',
            status: 'unresolved',
            findings: 3,
            openFindings: 2,
          }),
          validationProjection({
            id: 'field-blocked',
            fieldPath: 'gene.symbol',
            status: 'blocked',
            findings: 1,
            openFindings: 1,
          }),
        ],
      }),
    ])

    expect(model.rows[0]!.cells[0]!.validation).toMatchObject({
      statuses: ['blocked', 'resolved'],
      summaryCount: 2,
      findingCount: 3,
      openFindingCount: 1,
    })
    expect(model.rows[0]!.contextCell.validation).toMatchObject({
      statuses: ['unresolved'],
      summaryCount: 1,
      findingCount: 3,
      openFindingCount: 2,
    })
    expect(model.rows[0]!.validation).toMatchObject({
      statuses: ['unresolved', 'blocked', 'resolved'],
      summaryCount: 3,
      findingCount: 6,
      openFindingCount: 3,
    })
  })

  it('shows each validated field as validated, with its paper wording kept apart', () => {
    const siteCandidate = candidate({
      id: 'candidate-site',
      objectId: 'object-site',
      order: 0,
      fields: [
        draftField({ fieldKey: 'site-id', fieldPath: 'site.curie', label: 'Site ID', order: 0, value: 'ONT:0000101' }),
        draftField({ fieldKey: 'site-name', fieldPath: 'site.name', label: 'Site', order: 1, value: 'gut' }),
        draftField({ fieldKey: 'note', label: 'Note', order: 2, value: 'plain' }),
      ],
    })
    const otherCandidate = candidate({
      id: 'candidate-other',
      objectId: 'object-other',
      order: 1,
      fields: [
        draftField({ fieldKey: 'site-id', fieldPath: 'site.curie', label: 'Site ID', order: 0, value: null }),
        draftField({ fieldKey: 'site-name', fieldPath: 'site.name', label: 'Site', order: 1, value: null }),
        draftField({ fieldKey: 'note', label: 'Note', order: 2, value: null }),
      ],
    })
    const resolvedRow = reviewRowWithFields('object-site', [
      { path: 'site.curie', resolution: { display_text: 'ONT:0000101', values: [resolvedValue()] } },
      { path: 'site.name', resolution: { display_text: 'gut', values: [resolvedValue()] } },
      { path: 'note', resolution: null },
    ])
    const unresolvedRow = reviewRowWithFields('object-other', [
      { path: 'site.curie', resolution: { display_text: 'UNRESOLVED', values: [UNRESOLVED_SITE] } },
      { path: 'site.name', resolution: { display_text: 'UNRESOLVED', values: [UNRESOLVED_SITE] } },
      { path: 'note', resolution: null },
    ])

    const model = modelForRows([
      workspaceRow({ candidate: siteCandidate, row: resolvedRow }),
      workspaceRow({ candidate: otherCandidate, row: unresolvedRow }),
    ])

    expect(model.rows[0]!.cells.map((cell) => cell.displayText)).toEqual(['ONT:0000101', 'gut', 'plain'])
    expect(model.rows[0]!.cells[0]!.resolution?.values[0]).toMatchObject({
      mention: 'structures near the gut',
      lookup_result: 'Matched',
    })
    expect(model.rows[0]!.cells[2]!.resolution).toBeNull()
    expect(model.rows[1]!.cells.map((cell) => cell.displayText)).toEqual(['UNRESOLVED', 'UNRESOLVED', null])
    expect(model.rows[1]!.cells[1]!.resolution?.values[0]).toMatchObject({
      mention: 'structures near the residual body',
      lookup_result: 'Not found',
      validator_explanation: 'No term matched the wording.',
    })
  })

  it('reads resolutions from summary fields when the pack declares no workspace fields', () => {
    const siteCandidate = candidate({
      id: 'candidate-site',
      objectId: 'object-site',
      order: 0,
      fields: [draftField({ fieldKey: 'site', label: 'Site', order: 0, value: { mention: 'gut lining' } })],
    })
    const row = reviewRowWithFields(
      'object-site',
      [{ path: 'site', resolution: { display_text: 'UNRESOLVED', values: [UNRESOLVED_SITE] } }],
      { workspace: false },
    )

    const model = modelForRows([workspaceRow({ candidate: siteCandidate, row })])

    expect(model.rows[0]!.cells[0]).toMatchObject({ displayText: 'UNRESOLVED', value: { mention: 'gut lining' } })
  })

  it('reads a legacy, unverified stored value as unresolved, even against an extractor proposal', () => {
    const legacyValue = resolvedValue({
      display_text: 'UNRESOLVED',
      mention: 'abc-1 (legacy, unverified)',
      resolution_state: 'unresolved',
      lookup_outcome: 'legacy_unverified',
      lookup_result: 'Legacy, unverified',
      validator_explanation: 'Recorded before validation tracking; not verified.',
    })
    const legacyCandidate = candidate({
      id: 'candidate-legacy',
      objectId: 'object-legacy',
      order: 0,
      fields: [
        draftField({ fieldKey: 'symbol', fieldPath: 'symbol', label: 'Symbol', order: 0, value: 'abc-1' }),
        draftField({
          fieldKey: 'proposed-symbol',
          fieldPath: 'proposed_symbol',
          label: 'Proposed symbol',
          order: 1,
          value: 'abc-1',
          readOnly: true,
          renderAs: 'divergence',
        }),
      ],
    })
    const row = reviewRowWithFields('object-legacy', [
      { path: 'symbol', resolution: { display_text: 'UNRESOLVED', values: [legacyValue] } },
    ])

    const model = modelForRows([workspaceRow({
      candidate: legacyCandidate,
      row,
      validation: [validationProjection({
        id: 'legacy-symbol',
        fieldPath: 'symbol',
        status: 'resolved',
        findings: 0,
        openFindings: 0,
      })],
    })])

    expect(model.rows[0]!.cells[0]).toMatchObject({
      value: 'abc-1',
      displayText: 'UNRESOLVED',
      extractorComparison: { outcome: 'unresolved', value: 'abc-1' },
    })
    expect(model.rows[0]!.cells[0]!.resolution?.values[0]?.mention).toBe('abc-1 (legacy, unverified)')
  })

  it('reads a legacy id seeded as null (the read-time value) as UNRESOLVED with its paper wording', () => {
    // The review row's value is the read-time value, so an unverified legacy
    // id is seeded as null; stored_identity keeps the raw id for an override.
    const legacyValue = resolvedValue({
      display_text: 'UNRESOLVED',
      mention: 'gut (ONT:0000101) (legacy, unverified)',
      resolution_state: 'unresolved',
      lookup_outcome: 'legacy_unverified',
      lookup_result: 'Legacy, unverified',
      validator_explanation: 'Recorded before validation tracking; not verified.',
      stored_identity: { curie: 'ONT:0000101', name: 'gut' },
    })
    const legacyCandidate = candidate({
      id: 'candidate-legacy-null',
      objectId: 'object-legacy-null',
      order: 0,
      fields: [draftField({ fieldKey: 'site-id', fieldPath: 'site.curie', label: 'Site ID', order: 0, value: null })],
    })
    const row = reviewRowWithFields('object-legacy-null', [
      { path: 'site.curie', resolution: { display_text: 'UNRESOLVED', values: [legacyValue] } },
    ])

    const model = modelForRows([workspaceRow({ candidate: legacyCandidate, row })])

    const [cell] = model.rows[0]!.cells
    expect(cell).toMatchObject({ value: null, displayText: 'UNRESOLVED', overrideTargets: [legacyValue] })
    expect(cell!.resolutionDetails[0]?.mention).toBe('gut (ONT:0000101) (legacy, unverified)')
  })

  it('reads a saved curator edit from the regenerated review row, as a curator override', () => {
    const overridden = resolvedValue({
      display_text: 'midgut (ONT:0000555)',
      mention: 'gut lining',
      lookup_outcome: 'curator_override',
      lookup_result: 'Curator override',
      curator_override: { actor_id: 'curator-1', at: '2026-09-23T20:00:00+00:00' },
    })
    const fields = [
      { ...draftField({ fieldKey: 'site-id', fieldPath: 'site.curie', label: 'Site ID', order: 0, value: 'ONT:0000555' }), dirty: true },
      { ...draftField({ fieldKey: 'site-name', fieldPath: 'site.name', label: 'Site', order: 1, value: 'midgut' }), dirty: true },
      draftField({
        fieldKey: 'site-lookup',
        fieldPath: 'site.lookup_outcome',
        label: 'Site lookup',
        order: 2,
        value: 'curator_override',
      }),
    ]
    const row = reviewRowWithFields('object-override', [
      { path: 'site.curie', resolution: { display_text: 'ONT:0000555', values: [overridden] } },
      { path: 'site.name', resolution: { display_text: 'midgut', values: [overridden] } },
      {
        path: 'site.lookup_outcome',
        resolution: { display_text: 'Curator override', values: [overridden], leaf_key: 'lookup_outcome' },
      },
    ])

    const model = modelForRows([workspaceRow({
      candidate: candidate({ id: 'candidate-override', objectId: 'object-override', order: 0, fields }),
      row,
    })])

    const [idCell, nameCell] = model.rows[0]!.cells
    expect(model.columns.map((column) => column.fieldPath)).toEqual([null, 'site.curie', 'site.name'])
    expect(idCell).toMatchObject({
      displayText: 'ONT:0000555',
      state: 'resolved',
      curatorOverride: true,
      overrideDisagreements: [],
      readOnly: false,
      overrideTargets: [overridden],
    })
    expect(idCell!.resolutionDetails).toEqual([overridden])
    expect(nameCell).toMatchObject({ curatorOverride: true, resolutionDetails: [] })
  })

  it('shows needs review with an open validator disagreement, and a proposal as overridden', () => {
    const message = "Validator disagrees with the curator override: it resolved symbol 'abc-9'."
    const overridden = resolvedValue({
      value_path: '',
      display_text: 'abc-2 (GENE:2)',
      lookup_outcome: 'curator_override',
      lookup_result: 'Curator override',
      curator_override: { actor_id: 'curator-1', at: '2026-09-23T20:00:00+00:00' },
      override_disagreements: [message],
      identity_field_paths: ['symbol', 'identifier'],
      id_key: 'identifier',
      label_key: 'symbol',
      validated_keys: [],
      stored_identity: {},
      container_protected: false,
      // The backend marks it not overridable: its identifier is not editable.
      overridable: false,
    })
    const fields = [
      draftField({ fieldKey: 'symbol', label: 'Symbol', order: 0, value: 'abc-2' }),
      draftField({ fieldKey: 'identifier', label: 'Gene ID', order: 1, value: 'GENE:2', readOnly: true }),
      draftField({
        fieldKey: 'proposed-symbol',
        fieldPath: 'proposed_symbol',
        label: 'Proposed symbol',
        order: 2,
        value: 'abc-1',
        readOnly: true,
        renderAs: 'divergence',
      }),
    ]
    const row = reviewRowWithFields('object-disagree', [
      { path: 'symbol', resolution: { display_text: 'abc-2', values: [overridden] } },
      { path: 'identifier', resolution: { display_text: 'GENE:2', values: [overridden] } },
    ])

    const model = modelForRows([workspaceRow({
      candidate: candidate({ id: 'candidate-disagree', objectId: 'object-disagree', order: 0, fields }),
      row,
    })])

    expect(model.rows[0]!.cells[0]).toMatchObject({
      displayText: 'abc-2',
      state: 'needs-review',
      curatorOverride: true,
      overrideDisagreements: [message],
      extractorComparison: { outcome: 'overridden', value: 'abc-1' },
      // A value that takes no override offers none, and a cell with validated
      // values but nothing to override is read-only.
      overrideTargets: [],
      readOnly: true,
    })
    expect(model.rows[0]!.cells[1]).toMatchObject({ readOnly: true, overrideTargets: [] })
  })

  it('offers an override on a value that is the object itself when its identity fields are editable', () => {
    const rootValue = resolvedValue({
      value_path: '',
      display_text: 'UNRESOLVED',
      resolution_state: 'unresolved',
      lookup_outcome: 'not_found',
      lookup_result: 'Not found',
      identity_field_paths: ['identifier', 'symbol'],
      id_key: 'identifier',
      label_key: 'symbol',
    })
    const fields = [
      draftField({ fieldKey: 'symbol', label: 'Symbol', order: 0, value: null }),
      draftField({ fieldKey: 'identifier', label: 'Gene ID', order: 1, value: null }),
    ]
    const row = reviewRowWithFields('object-root', [
      { path: 'symbol', resolution: { display_text: 'UNRESOLVED', values: [rootValue] } },
      { path: 'identifier', resolution: { display_text: 'UNRESOLVED', values: [rootValue] } },
    ])

    const model = modelForRows([workspaceRow({
      candidate: candidate({ id: 'candidate-root', objectId: 'object-root', order: 0, fields }),
      row,
    })])

    expect(model.rows[0]!.cells.map((cell) => cell.overrideTargets)).toEqual([[rootValue], [rootValue]])
  })

  it('gives each element of a list cell its own override target', () => {
    const codes = ['IMP', 'IGI'].map((mention, index) => resolvedValue({
      value_path: `evidence_codes[${index}]`,
      display_text: 'UNRESOLVED',
      mention,
      resolution_state: 'unresolved',
      lookup_outcome: 'not_found',
      lookup_result: 'Not found',
      identity_field_paths: [`evidence_codes[${index}].curie`],
      id_key: 'curie',
      label_key: null,
    }))
    const nested = resolvedValue({ value_path: 'conditions[0].component' })
    const fields = [
      draftField({ fieldKey: 'codes', fieldPath: 'evidence_codes', label: 'Evidence codes', order: 0, value: [] }),
      draftField({ fieldKey: 'conditions', label: 'Conditions', order: 1, value: [] }),
    ]
    const row = reviewRowWithFields('object-list', [
      { path: 'evidence_codes', resolution: { display_text: 'UNRESOLVED | UNRESOLVED', values: codes } },
      { path: 'conditions', resolution: { display_text: 'component: gut (ONT:0000101)', values: [nested] } },
    ])

    const model = modelForRows([workspaceRow({
      candidate: candidate({ id: 'candidate-list', objectId: 'object-list', order: 0, fields }),
      row,
    })])

    const [codesCell, conditionsCell] = model.rows[0]!.cells
    expect(codesCell).toMatchObject({ readOnly: false, overrideTargets: codes })
    // A value nested deeper (a condition's component) is a target too.
    expect(conditionsCell).toMatchObject({ readOnly: false, overrideTargets: [nested] })
  })

  it.each([
    ['disease', ['condition_class', 'condition_chemical']],
    ['phenotype', ['condition_class', 'condition_taxon']],
    ['gene expression', ['condition_class', 'condition_id']],
  ])('lets a curator override %s condition parts and the relation type from the condition cell', (_domain, parts) => {
    const conditionValues = [
      resolvedValue({
        value_path: 'condition_relations[0].condition_relation_type',
        identity_field_paths: ['condition_relations[0].condition_relation_type.name'],
        id_key: null,
        label_key: 'name',
        validated_keys: ['vocabulary', 'id'],
      }),
      ...parts.map((part, index) => resolvedValue({
        value_path: `condition_relations[0].conditions[${index}].${part}`,
        identity_field_paths: [`condition_relations[0].conditions[${index}].${part}.curie`],
        display_text: 'UNRESOLVED',
        resolution_state: 'unresolved',
        lookup_outcome: 'not_found',
        lookup_result: 'Not found',
      })),
    ]
    const fields = [draftField({ fieldKey: 'conditions', fieldPath: 'condition_relations', label: 'Conditions', order: 0, value: [] })]
    const row = reviewRowWithFields('object-conditions', [
      { path: 'condition_relations', resolution: { display_text: 'UNRESOLVED', values: conditionValues } },
    ])

    const model = modelForRows([workspaceRow({
      candidate: candidate({ id: 'candidate-conditions', objectId: 'object-conditions', order: 0, fields }),
      row,
    })])

    expect(model.rows[0]!.cells[0]).toMatchObject({ readOnly: false, overrideTargets: conditionValues })
  })

  it('closes a cell whose value takes no override (e.g. a protected value field)', () => {
    const protectedValue = resolvedValue({ container_protected: true, overridable: false })
    const fields = [draftField({ fieldKey: 'site-id', fieldPath: 'site.curie', label: 'Site ID', order: 0, value: null })]
    const row = reviewRowWithFields('object-protected', [
      { path: 'site.curie', resolution: { display_text: 'UNRESOLVED', values: [protectedValue] } },
    ])

    const model = modelForRows([workspaceRow({
      candidate: candidate({ id: 'candidate-protected', objectId: 'object-protected', order: 0, fields }),
      row,
    })])

    // A value the backend marks not overridable closes the cell: no override, no plain edit.
    expect(model.rows[0]!.cells[0]).toMatchObject({ readOnly: true, overrideTargets: [] })
  })

  it('shows each value\'s details once, on its first cell, and hides leaves that cell covers', () => {
    const geneValue = resolvedValue({
      value_path: '',
      display_text: 'UNRESOLVED',
      mention: 'abc-1',
      resolution_state: 'unresolved',
      lookup_outcome: 'not_found',
      lookup_result: 'Not found',
    })
    const fields = [
      draftField({ fieldKey: 'symbol', label: 'Symbol', order: 0, value: null }),
      draftField({ fieldKey: 'identifier', label: 'Gene ID', order: 1, value: null }),
      draftField({ fieldKey: 'mention', label: 'Paper mention', order: 2, value: 'abc-1' }),
      draftField({ fieldKey: 'lookup_outcome', label: 'Lookup result', order: 3, value: 'not_found' }),
    ]
    const covered = candidate({ id: 'candidate-covered', objectId: 'object-covered', order: 0, fields })
    const row = reviewRowWithFields('object-covered', [
      { path: 'symbol', resolution: { display_text: 'UNRESOLVED', values: [geneValue] } },
      { path: 'identifier', resolution: { display_text: 'UNRESOLVED', values: [geneValue] } },
      { path: 'mention', resolution: { display_text: 'abc-1', values: [geneValue], leaf_key: 'mention' } },
      {
        path: 'lookup_outcome',
        resolution: { display_text: 'Not found', values: [geneValue], leaf_key: 'lookup_outcome' },
      },
    ])

    const model = modelForRows([workspaceRow({ candidate: covered, row })])

    expect(model.columns.map((column) => column.fieldPath)).toEqual([null, 'symbol', 'identifier'])
    const [symbolCell, identifierCell] = model.rows[0]!.cells
    expect(model.rows[0]!.cells.map((cell) => cell.resolutionDetails.length)).toEqual([1, 0])
    expect(symbolCell!.resolutionLinesId).not.toBeNull()
    expect(identifierCell!.resolutionLinesId).toBeNull()
    // The second identity cell is described by the first cell's lines.
    expect(symbolCell!.resolutionDescribedBy).toEqual([symbolCell!.resolutionLinesId])
    expect(identifierCell!.resolutionDescribedBy).toEqual([symbolCell!.resolutionLinesId])
  })

  it('puts a value\'s details on its first cell, edited or not', () => {
    const geneValue = resolvedValue({ value_path: '', display_text: 'abc-1 (GENE:1)', mention: 'abc-1' })
    const covered = candidate({
      id: 'candidate-edited-owner',
      objectId: 'object-edited-owner',
      order: 0,
      fields: [
        { ...draftField({ fieldKey: 'symbol', label: 'Symbol', order: 0, value: 'abc-2' }), dirty: true },
        draftField({ fieldKey: 'identifier', label: 'Gene ID', order: 1, value: 'GENE:1' }),
      ],
    })
    const row = reviewRowWithFields('object-edited-owner', [
      { path: 'symbol', resolution: { display_text: 'abc-1', values: [geneValue] } },
      { path: 'identifier', resolution: { display_text: 'GENE:1', values: [geneValue] } },
    ])

    const model = modelForRows([workspaceRow({ candidate: covered, row })])

    const [symbolCell, identifierCell] = model.rows[0]!.cells
    expect(symbolCell!.resolutionDetails).toEqual([geneValue])
    expect(identifierCell!.resolutionDetails).toEqual([])
    expect(identifierCell!.resolutionDescribedBy).toEqual([symbolCell!.resolutionLinesId])
  })

  it('shows a covered leaf in its row when another row needs the leaf column', () => {
    const geneValue = resolvedValue({
      value_path: '',
      display_text: 'UNRESOLVED',
      mention: 'abc-1',
      resolution_state: 'unresolved',
      lookup_outcome: 'not_found',
      lookup_result: 'Not found',
    })
    const projected = candidate({
      id: 'candidate-projected',
      objectId: 'object-projected',
      order: 0,
      fields: [
        draftField({ fieldKey: 'symbol', label: 'Symbol', order: 0, value: null }),
        draftField({ fieldKey: 'lookup_outcome', label: 'Lookup result', order: 1, value: 'not_found' }),
      ],
    })
    const manual = candidate({
      id: 'candidate-manual',
      objectId: 'object-manual',
      order: 1,
      fields: [
        draftField({ fieldKey: 'symbol', label: 'Symbol', order: 0, value: 'abc-3' }),
        draftField({ fieldKey: 'lookup_outcome', label: 'Lookup result', order: 1, value: 'matched' }),
      ],
    })
    manual.projection_ref = null
    const row = reviewRowWithFields('object-projected', [
      { path: 'symbol', resolution: { display_text: 'UNRESOLVED', values: [geneValue] } },
      {
        path: 'lookup_outcome',
        resolution: { display_text: 'Not found', values: [geneValue], leaf_key: 'lookup_outcome' },
      },
    ])

    const model = buildHorizontalGridModel({
      candidates: [projected, manual],
      envelopeReviewRows: [workspaceRow({ candidate: projected, row })],
    })

    expect(model.columns.map((column) => column.fieldPath)).toEqual([null, 'symbol', 'lookup_outcome'])
    expect(model.rows[0]!.cells[1]).toMatchObject({ hasField: true, displayText: 'Not found' })
    expect(model.rows[1]!.cells[1]).toMatchObject({ hasField: true, displayText: 'matched' })
  })

  it('shows a value\'s own leaf in plain words when no cell of its value is in the grid', () => {
    const leafOnly = candidate({
      id: 'candidate-leaf',
      objectId: 'object-leaf',
      order: 0,
      fields: [
        draftField({ fieldKey: 'lookup_outcome', label: 'Lookup result', order: 0, value: 'not_found' }),
      ],
    })
    const row = reviewRowWithFields('object-leaf', [
      {
        path: 'lookup_outcome',
        resolution: { display_text: 'Not found', values: [UNRESOLVED_SITE], leaf_key: 'lookup_outcome' },
      },
    ])

    const model = modelForRows([workspaceRow({ candidate: leafOnly, row })])

    expect(model.rows[0]!.cells[0]).toMatchObject({ displayText: 'Not found', resolutionDetails: [] })
  })

  it('never presents an unresolved value as validated', () => {
    const waived = candidate({
      id: 'candidate-waived',
      objectId: 'object-waived',
      order: 0,
      fields: [draftField({ fieldKey: 'site', label: 'Site', order: 0, value: null })],
    })
    const row = reviewRowWithFields('object-waived', [
      { path: 'site', resolution: { display_text: 'UNRESOLVED', values: [UNRESOLVED_SITE] } },
    ])

    const model = modelForRows([workspaceRow({
      candidate: waived,
      row,
      validation: [validationProjection({
        id: 'waived-site',
        fieldPath: 'site',
        status: 'waived',
        findings: 1,
        openFindings: 0,
      })],
    })])

    expect(model.rows[0]!.cells[0]).toMatchObject({ displayText: 'UNRESOLVED', state: 'needs-review' })
  })

  it('never renders an object value as JSON', () => {
    const objectCandidate = candidate({
      id: 'candidate-object',
      objectId: 'object-object',
      order: 0,
      fields: [
        draftField({ fieldKey: 'term', label: 'Term', order: 0, value: { curie: 'ONT:1', name: 'term one' } }),
        draftField({
          fieldKey: 'staged',
          label: 'Staged',
          order: 1,
          value: { mention: 'a wording', curie: null, resolution_state: 'unresolved', lookup_outcome: 'not_validated' },
        }),
        draftField({
          fieldKey: 'provider',
          label: 'Provider',
          order: 2,
          value: [{ abbreviation: 'XB', tags: ['a', 'b'] }, { abbreviation: 'YB' }],
        }),
        draftField({ fieldKey: 'aliases', label: 'Aliases', order: 3, value: ['one', 'two'] }),
        draftField({
          fieldKey: 'demoted',
          label: 'Demoted',
          order: 5,
          value: {
            mention: 'gut lining',
            curie: null,
            overruled_curie: 'ONT:1',
            proposed_curie: 'ONT:2',
            resolution_state: 'unresolved',
            lookup_outcome: 'rejected_candidates',
          },
        }),
        draftField({
          fieldKey: 'reresolved',
          label: 'Re-resolved',
          order: 6,
          value: {
            abbreviation: 'XB',
            proposed_abbreviation: 'YB',
            overruled_abbreviation: 'ZB',
            mention: 'Xenbase',
            resolution_state: 'resolved',
            lookup_outcome: 'matched',
          },
        }),
        draftField({
          fieldKey: 'record',
          label: 'Record',
          order: 7,
          value: { relation: 'has_condition', overruled_curie: 'ONT:3' },
        }),
        draftField({
          fieldKey: 'provider_ref',
          label: 'Provider reference',
          order: 4,
          value: {
            abbreviation: 'XB',
            mention: 'Xenbase',
            resolution_state: 'resolved',
            lookup_outcome: 'matched',
          },
        }),
      ],
    })

    const model = modelForRows([workspaceRow({ candidate: objectCandidate })])

    // The same readings as backend exports (value_display.py).
    expect(model.rows[0]!.cells.map((cell) => cell.displayText)).toEqual([
      'term one (ONT:1)',
      'UNRESOLVED',
      'abbreviation: XB; tags: a, b | abbreviation: YB',
      'one; two',
      'abbreviation: XB',
      // Neither a validator's overruled identity nor the extractor's proposal
      // ever reads as the value.
      'UNRESOLVED',
      'abbreviation: XB',
      'relation: has_condition',
    ])
  })

  it('rejects multiple draft fields with the same canonical path', () => {
    const collidingCandidate = candidate({
      id: 'candidate-collision',
      objectId: 'object-collision',
      order: 0,
      fields: [
        draftField({
          fieldKey: 'first-input',
          fieldPath: 'canonical.path',
          label: 'First',
          order: 0,
        }),
        draftField({
          fieldKey: 'second-input',
          fieldPath: 'canonical.path',
          label: 'Second',
          order: 1,
        }),
      ],
    })

    expect(() => modelForRows([
      workspaceRow({ candidate: collidingCandidate }),
    ])).toThrow(
      "Candidate 'candidate-collision' has multiple draft fields for canonical path "
      + "'canonical.path': 'first-input' and 'second-input'",
    )
  })

  it('includes current candidates without envelope object identity', () => {
    const genericCandidate = candidate({
      id: 'candidate-generic',
      objectId: 'unused-object-id',
      order: 0,
      displayLabel: 'Generic candidate',
      fields: [
        draftField({
          fieldKey: 'generic.value',
          label: 'Generic value',
          order: 0,
          value: 'Current value',
        }),
      ],
    })
    genericCandidate.projection_ref = null

    const model = buildHorizontalGridModel({
      candidates: [genericCandidate],
      envelopeReviewRows: [],
    })

    expect(model.rows[0]).toMatchObject({
      candidateId: 'candidate-generic',
      contextCell: {
        value: {
          objectId: null,
          identityLabel: 'Generic candidate',
          envelopeId: null,
          envelopeRevision: null,
          objectType: null,
          objectRole: null,
          summaryFields: null,
        },
      },
    })
    expect(model.rows[0]!.cells[0]).toMatchObject({
      fieldPath: 'generic.value',
      hasField: true,
      value: 'Current value',
    })
  })

  it('rejects envelope candidates without their canonical review row', () => {
    const envelopeCandidate = candidate({
      id: 'candidate-envelope',
      objectId: 'object-envelope',
      order: 0,
      fields: [],
    })

    expect(() => buildHorizontalGridModel({
      candidates: [envelopeCandidate],
      envelopeReviewRows: [],
    })).toThrow(
      "Candidate 'candidate-envelope' has an envelope projection but no envelope review row",
    )
  })

  it('rejects review rows for candidates without an envelope projection', () => {
    const genericCandidate = candidate({
      id: 'candidate-generic',
      objectId: 'object-generic',
      order: 0,
      fields: [],
    })
    const orphanReviewRow = workspaceRow({ candidate: genericCandidate })
    genericCandidate.projection_ref = null

    expect(() => buildHorizontalGridModel({
      candidates: [genericCandidate],
      envelopeReviewRows: [orphanReviewRow],
    })).toThrow(
      "Envelope review row references candidate 'candidate-generic' without an envelope projection",
    )
  })

  describe('workspace_layout column ordering and returning Needs attention columns', () => {
    function widgetCandidate({
      id,
      objectId,
      order,
      typeFieldOverrides = {},
      candidateValidation = null,
    }: {
      id: string
      objectId: string
      order: number
      typeFieldOverrides?: Partial<CurationDraftField>
      candidateValidation?: CurationCandidate['validation']
    }): CurationCandidate {
      const built = candidate({
        id,
        objectId,
        order,
        adapterKey: 'generic',
        displayLabel: `Sample ${id}`,
        fields: [
          draftField({
            fieldKey: 'attributes.widget_names',
            label: 'Names used in paper',
            order: 0,
            value: `Name ${id}`,
          }),
          draftField({
            fieldKey: 'attributes.source',
            label: 'Source',
            order: 1,
            value: 'Lab stock',
          }),
          draftField({
            fieldKey: 'attributes.associated_target',
            label: 'Associated target',
            order: 2,
            value: 'Target-1',
          }),
          {
            ...draftField({
              fieldKey: 'attributes.widget_type',
              label: 'Widget type',
              order: 3,
              value: 'Standard kit',
            }),
            validation_result: {
              status: 'skipped',
              resolver: null,
              candidate_matches: [],
              warnings: [],
            },
            ...typeFieldOverrides,
          },
        ],
      })
      built.validation = candidateValidation
      return built
    }

    it('applies configured column order after Object, omits unlisted columns, and preserves default behavior when layout is null', () => {
      const visible = widgetCandidate({ id: 'cand-1', objectId: 'obj-1', order: 0 })
      const row = workspaceRow({ candidate: visible })

      const defaultModel = buildHorizontalGridModel({
        candidates: [visible],
        envelopeReviewRows: [row],
        workspaceLayout: null,
      })
      expect(defaultModel.columns.map((column) => column.fieldPath)).toEqual([
        null,
        'attributes.widget_names',
        'attributes.source',
        'attributes.associated_target',
        'attributes.widget_type',
      ])
      expect(defaultModel.columns.every((column) => column.needsAttention === undefined)).toBe(true)

      const configuredModel = buildHorizontalGridModel({
        candidates: [visible],
        envelopeReviewRows: [row],
        workspaceLayout: {
          columns: [
            'attributes.associated_target',
            'attributes.widget_names',
            'attributes.source',
          ],
        },
      })
      expect(configuredModel.columns.map((column) => column.fieldPath)).toEqual([
        null,
        'attributes.associated_target',
        'attributes.widget_names',
        'attributes.source',
      ])
      expect(configuredModel.rows[0]!.cells.map((cell) => cell.fieldPath)).toEqual([
        'attributes.associated_target',
        'attributes.widget_names',
        'attributes.source',
      ])
    })

    it('keeps evidence for omitted columns reachable on row contextCell.evidence', () => {
      const visible = widgetCandidate({ id: 'cand-1', objectId: 'obj-1', order: 0 })
      const omittedEvidence = evidenceProjection({
        id: 'anchor-omitted-type',
        fieldPath: 'attributes.widget_type',
      })
      const visibleEvidence = evidenceProjection({
        id: 'anchor-visible-source',
        fieldPath: 'attributes.source',
      })
      const row = workspaceRow({
        candidate: visible,
        evidence: [omittedEvidence, visibleEvidence],
      })

      const model = buildHorizontalGridModel({
        candidates: [visible],
        envelopeReviewRows: [row],
        workspaceLayout: {
          columns: ['attributes.associated_target', 'attributes.widget_names', 'attributes.source'],
        },
      })

      expect(model.rows[0]!.contextCell.evidence.map((anchor) => anchor.anchor_id)).toEqual([
        'anchor-omitted-type',
      ])
      expect(model.rows[0]!.unmappedEvidence.map((anchor) => anchor.anchor_id)).toEqual([
        'anchor-omitted-type',
      ])
    })

    it.each([
      {
        label: 'blocking validation_result.status (invalid_format)',
        typeFieldOverrides: {
          value: '',
          validation_result: {
            status: 'invalid_format' as const,
            resolver: null,
            candidate_matches: [],
            warnings: ['Value is empty'],
          },
        },
      },
      {
        label: 'blocking validation_result.status (ambiguous)',
        typeFieldOverrides: {
          validation_result: {
            status: 'ambiguous' as const,
            resolver: 'lookup',
            candidate_matches: [],
            warnings: [],
          },
        },
      },
      {
        label: 'actionable validation_result warning on a validated field',
        typeFieldOverrides: {
          validation_result: {
            status: 'validated' as const,
            resolver: 'lookup',
            candidate_matches: [],
            warnings: ['Synonym match requires verification'],
          },
        },
      },
      {
        label: 'stale_validation flag on the field',
        typeFieldOverrides: {
          stale_validation: true,
        },
      },
      {
        label: 'candidate validation stale_field_keys',
        typeFieldOverrides: {},
        candidateValidation: {
          state: 'stale' as const,
          counts: {
            validated: 0,
            ambiguous: 0,
            not_found: 0,
            invalid_format: 0,
            conflict: 0,
            unresolved: 0,
            skipped: 4,
            overridden: 0,
          },
          stale_field_keys: ['attributes.widget_type'],
          warnings: [],
        },
      },
    ])(
      'surfaces a removed column after chosen columns with needsAttention when a visible record has $label, and removes it once fixed',
      ({ typeFieldOverrides, candidateValidation }) => {
        const layout = {
          columns: ['attributes.associated_target', 'attributes.widget_names', 'attributes.source'],
        }
        const problemCandidate = widgetCandidate({
          id: 'cand-1',
          objectId: 'obj-1',
          order: 0,
          typeFieldOverrides,
          candidateValidation: candidateValidation ?? null,
        })

        const withProblem = buildHorizontalGridModel({
          candidates: [problemCandidate],
          envelopeReviewRows: [workspaceRow({ candidate: problemCandidate })],
          workspaceLayout: layout,
        })

        expect(withProblem.columns.map((column) => column.fieldPath)).toEqual([
          null,
          'attributes.associated_target',
          'attributes.widget_names',
          'attributes.source',
          'attributes.widget_type',
        ])
        expect(withProblem.columns.at(-1)).toMatchObject({
          fieldPath: 'attributes.widget_type',
          label: 'Widget type',
          needsAttention: true,
        })
        expect(withProblem.columns[1]!.needsAttention).toBeUndefined()
        // Returning column cell behaves as a normal editable cell.
        expect(withProblem.rows[0]!.cells.at(-1)).toMatchObject({
          fieldPath: 'attributes.widget_type',
          hasField: true,
          readOnly: false,
        })

        const fixedCandidate = widgetCandidate({
          id: 'cand-1',
          objectId: 'obj-1',
          order: 0,
          typeFieldOverrides: {
            value: 'Standard kit',
            stale_validation: false,
            validation_result: {
              status: 'validated',
              resolver: 'lookup',
              candidate_matches: [],
              warnings: [],
            },
          },
        })
        const afterFix = buildHorizontalGridModel({
          candidates: [fixedCandidate],
          envelopeReviewRows: [workspaceRow({ candidate: fixedCandidate })],
          workspaceLayout: layout,
        })
        expect(afterFix.columns.map((column) => column.fieldPath)).toEqual([
          null,
          'attributes.associated_target',
          'attributes.widget_names',
          'attributes.source',
        ])
      },
    )

    it('keeps omitted columns hidden when skipped or overridden fields carry informational or waived warnings', () => {
      const layout = {
        columns: ['attributes.associated_target', 'attributes.widget_names', 'attributes.source'],
      }
      const skippedWithWarning = widgetCandidate({
        id: 'cand-skipped',
        objectId: 'obj-skipped',
        order: 0,
        typeFieldOverrides: {
          validation_result: {
            status: 'skipped',
            resolver: 'domain_envelope_validation_findings',
            candidate_matches: [],
            warnings: [
              'No envelope validation findings targeted this field; '
              + 'validation status was not inferred from the populated draft value.',
            ],
          },
        },
      })
      const overriddenWithWaivedWarning = widgetCandidate({
        id: 'cand-overridden',
        objectId: 'obj-overridden',
        order: 1,
        typeFieldOverrides: {
          validation_result: {
            status: 'overridden',
            resolver: 'domain_envelope_validation_findings',
            candidate_matches: [],
            warnings: ['Original finding message retained after curator waiver'],
          },
        },
      })

      const model = buildHorizontalGridModel({
        candidates: [skippedWithWarning, overriddenWithWaivedWarning],
        envelopeReviewRows: [
          workspaceRow({ candidate: skippedWithWarning }),
          workspaceRow({ candidate: overriddenWithWaivedWarning }),
        ],
        workspaceLayout: layout,
      })

      expect(model.columns.map((column) => column.fieldPath)).toEqual([
        null,
        'attributes.associated_target',
        'attributes.widget_names',
        'attributes.source',
      ])
    })

    it('surfaces a removed column for exact and nested open findings and attaches descendant summaries to that cell', () => {
      const layout = {
        columns: ['attributes.associated_target', 'attributes.widget_names', 'attributes.source'],
      }
      const visible = widgetCandidate({ id: 'cand-1', objectId: 'obj-1', order: 0 })
      const nestedOpenSummary: DomainEnvelopeValidationSummaryProjection = {
        ...validationProjection({
          id: 'summary-nested-open',
          fieldPath: 'attributes.widget_type[0].symbol',
          status: 'unresolved',
          findings: 1,
          openFindings: 1,
        }),
        messages: ['Widget type item 1 symbol could not be matched'],
        findings: [
          {
            finding_id: 'finding-nested-1',
            envelope_id: 'envelope-1',
            object_id: 'obj-1',
            object_type: 'FixtureObject',
            field_path: 'attributes.widget_type[0].symbol',
            envelope_revision: 4,
            severity: 'warning',
            finding_status: 'open',
            summary_status: 'unresolved',
            code: 'lookup_not_found',
            message: 'Widget type item 1 symbol could not be matched',
            details: {},
          },
        ],
      }

      const withNestedOpenFinding = buildHorizontalGridModel({
        candidates: [visible],
        envelopeReviewRows: [workspaceRow({ candidate: visible, validation: [nestedOpenSummary] })],
        workspaceLayout: layout,
      })
      expect(withNestedOpenFinding.columns.at(-1)).toMatchObject({
        fieldPath: 'attributes.widget_type',
        needsAttention: true,
      })
      const returningCell = withNestedOpenFinding.rows[0]!.cells.at(-1)!
      expect(returningCell).toMatchObject({
        fieldPath: 'attributes.widget_type',
        state: 'needs-review',
        validation: {
          summaryCount: 1,
          findingCount: 1,
          openFindingCount: 1,
          statuses: ['unresolved'],
        },
      })
      expect(returningCell.validation.summaries.flatMap((summary) => summary.messages)).toEqual([
        'Widget type item 1 symbol could not be matched',
      ])
      expect(withNestedOpenFinding.rows[0]!.unmappedValidation.summaryCount).toBe(0)

      const waivedSummary = validationProjection({
        id: 'summary-waived',
        fieldPath: 'attributes.widget_type[0].symbol',
        status: 'waived',
        findings: 1,
        openFindings: 0,
      })
      const afterWaived = buildHorizontalGridModel({
        candidates: [visible],
        envelopeReviewRows: [workspaceRow({ candidate: visible, validation: [waivedSummary] })],
        workspaceLayout: layout,
      })
      expect(afterWaived.columns.map((column) => column.fieldPath)).toEqual([
        null,
        'attributes.associated_target',
        'attributes.widget_names',
        'attributes.source',
      ])
    })

    it('drops a hidden candidate envelope review row without breaking buildHorizontalGridModel or triggering a returning column', () => {
      const visible = widgetCandidate({ id: 'cand-visible', objectId: 'obj-visible', order: 0 })
      const hiddenReviewRow = reviewRow('obj-hidden', 'Hidden Widget')
      const visibleReviewRow = reviewRow('obj-visible', 'Visible Widget')

      const hiddenOpenFinding: DomainEnvelopeValidationSummaryProjection = {
        summary_id: 'summary-hidden-open',
        envelope_id: 'envelope-1',
        object_id: 'obj-hidden',
        object_type: 'FixtureObject',
        field_path: 'attributes.widget_type',
        envelope_revision: 4,
        status: 'unresolved',
        highest_severity: 'blocker',
        finding_count: 1,
        open_finding_count: 1,
        finding_ids: ['finding-hidden-1'],
        codes: ['invalid_format'],
        messages: ['Widget type is empty'],
        findings: [],
      }

      const envelopeReviewRows = buildWorkspaceEnvelopeObjectReviewRows({
        candidates: [visible],
        reviewRowResponses: [
          {
            envelope_id: 'envelope-1',
            envelope_revision: 4,
            row_count: 2,
            rows: [visibleReviewRow, hiddenReviewRow],
          },
        ],
        validationSummaryProjections: [hiddenOpenFinding],
      })

      const model = buildHorizontalGridModel({
        candidates: [visible],
        envelopeReviewRows,
        workspaceLayout: {
          columns: ['attributes.associated_target', 'attributes.widget_names', 'attributes.source'],
        },
      })

      expect(model.rows).toHaveLength(1)
      expect(model.rows[0]!.candidateId).toBe('cand-visible')
      expect(model.columns.map((column) => column.fieldPath)).toEqual([
        null,
        'attributes.associated_target',
        'attributes.widget_names',
        'attributes.source',
      ])
    })

    it('resolves nested finding ownership per row so a sibling row child column never suppresses an ancestor column', () => {
      const rowA = candidate({
        id: 'cand-a',
        objectId: 'obj-a',
        order: 0,
        adapterKey: 'generic',
        displayLabel: 'Row A',
        fields: [
          draftField({
            fieldKey: 'attributes.label',
            label: 'Label',
            order: 0,
            value: 'Alpha',
          }),
          draftField({
            fieldKey: 'attributes.items',
            label: 'Items',
            order: 1,
            value: [{ name: 'Item 1' }],
          }),
        ],
      })
      const rowB = candidate({
        id: 'cand-b',
        objectId: 'obj-b',
        order: 1,
        adapterKey: 'generic',
        displayLabel: 'Row B',
        fields: [
          draftField({
            fieldKey: 'attributes.label',
            label: 'Label',
            order: 0,
            value: 'Beta',
          }),
          draftField({
            fieldKey: 'attributes.items[0].name',
            label: 'First item name',
            order: 2,
            value: 'Item 1',
          }),
        ],
      })
      const rowAOpenNestedFinding: DomainEnvelopeValidationSummaryProjection = {
        ...validationProjection({
          id: 'summary-row-a-item',
          fieldPath: 'attributes.items[0].name',
          status: 'unresolved',
          findings: 1,
          openFindings: 1,
        }),
        object_id: 'obj-a',
        messages: ['Item 1 name could not be matched'],
        findings: [
          {
            finding_id: 'finding-row-a-item',
            envelope_id: 'envelope-1',
            object_id: 'obj-a',
            object_type: 'FixtureObject',
            field_path: 'attributes.items[0].name',
            envelope_revision: 4,
            severity: 'warning',
            finding_status: 'open',
            summary_status: 'unresolved',
            code: 'lookup_not_found',
            message: 'Item 1 name could not be matched',
            details: {},
          },
        ],
      }

      const model = buildHorizontalGridModel({
        candidates: [rowA, rowB],
        envelopeReviewRows: [
          workspaceRow({ candidate: rowA, validation: [rowAOpenNestedFinding] }),
          workspaceRow({ candidate: rowB }),
        ],
        workspaceLayout: {
          columns: ['attributes.label', 'attributes.items[0].name'],
        },
      })

      expect(model.columns.map((column) => column.fieldPath)).toEqual([
        null,
        'attributes.label',
        'attributes.items[0].name',
        'attributes.items',
      ])
      expect(model.columns.at(-1)).toMatchObject({
        fieldPath: 'attributes.items',
        needsAttention: true,
      })

      const projectedRowA = model.rows[0]!
      const rowAChildCell = projectedRowA.cells.find(
        (cell) => cell.fieldPath === 'attributes.items[0].name',
      )!
      const rowAAncestorCell = projectedRowA.cells.find(
        (cell) => cell.fieldPath === 'attributes.items',
      )!

      expect(rowAChildCell).toMatchObject({
        hasField: false,
        validation: { summaryCount: 0, openFindingCount: 0 },
      })
      expect(rowAAncestorCell).toMatchObject({
        hasField: true,
        state: 'needs-review',
        validation: { summaryCount: 1, openFindingCount: 1 },
      })
      expect(rowAAncestorCell.validation.summaries.flatMap((summary) => summary.messages)).toEqual([
        'Item 1 name could not be matched',
      ])
      expect(projectedRowA.unmappedValidation.summaryCount).toBe(0)
    })

    it('does not let a resolved descendant summary falsely confirm the whole parent field', () => {
      const rowCandidate = candidate({
        id: 'cand-authors',
        objectId: 'obj-authors',
        order: 0,
        adapterKey: 'generic',
        displayLabel: 'Citation one',
        fields: [
          draftField({
            fieldKey: 'citation.authors',
            label: 'Authors',
            order: 0,
            value: ['Ada Lovelace', 'Grace Hopper'],
          }),
        ],
      })
      const resolvedChildSummary = validationProjection({
        id: 'summary-child-resolved',
        fieldPath: 'citation.authors[0].name',
        status: 'resolved',
        findings: 1,
        openFindings: 0,
      })

      const model = buildHorizontalGridModel({
        candidates: [rowCandidate],
        envelopeReviewRows: [
          workspaceRow({ candidate: rowCandidate, validation: [resolvedChildSummary] }),
        ],
      })

      const authorsCell = model.rows[0]!.cells[0]!
      expect(authorsCell).toMatchObject({
        fieldPath: 'citation.authors',
        state: 'ai-unconfirmed',
        validation: { summaryCount: 0, openFindingCount: 0 },
      })
    })

    it('keeps a parent or list cell in needs-review when an owned open descendant finding coexists with a curator override', () => {
      const rowCandidate = candidate({
        id: 'cand-override-nested',
        objectId: 'obj-override-nested',
        order: 0,
        adapterKey: 'generic',
        displayLabel: 'Citation with override',
        fields: [
          draftField({
            fieldKey: 'citation.authors',
            label: 'Authors',
            order: 0,
            value: ['Ada Lovelace', 'Unknown Author'],
          }),
        ],
      })
      const resolution: DomainEnvelopeReviewFieldResolution = {
        display_text: 'Ada Lovelace (ORCID:1) | Unknown Author',
        values: [
          resolvedValue({
            value_path: 'citation.authors[0]',
            display_text: 'Ada Lovelace (ORCID:1)',
            resolution_state: 'resolved',
            lookup_outcome: 'curator_override',
            lookup_result: 'Curator override',
            curator_override: {
              actor_id: 'curator-1',
              actor_display_name: 'Curator One',
              at: '2026-09-23T20:00:00Z',
            },
            override_disagreements: [],
          }),
        ],
      }
      const openSiblingFinding: DomainEnvelopeValidationSummaryProjection = {
        ...validationProjection({
          id: 'summary-author-2-open',
          fieldPath: 'citation.authors[1].name',
          status: 'unresolved',
          findings: 1,
          openFindings: 1,
        }),
        messages: ['Second author could not be verified'],
        findings: [
          {
            finding_id: 'finding-author-2',
            envelope_id: 'envelope-1',
            object_id: 'obj-override-nested',
            object_type: 'FixtureObject',
            field_path: 'citation.authors[1].name',
            envelope_revision: 4,
            severity: 'warning',
            finding_status: 'open',
            summary_status: 'unresolved',
            code: 'lookup_not_found',
            message: 'Second author could not be verified',
            details: {},
          },
        ],
      }

      const overriddenRow = reviewRowWithFields('obj-override-nested', [
        {
          path: 'citation.authors',
          resolution,
        },
      ])

      const withoutOpenFinding = buildHorizontalGridModel({
        candidates: [rowCandidate],
        envelopeReviewRows: [
          workspaceRow({
            candidate: rowCandidate,
            row: overriddenRow,
            validation: [],
          }),
        ],
      })
      expect(withoutOpenFinding.rows[0]!.cells[0]).toMatchObject({
        fieldPath: 'citation.authors',
        curatorOverride: true,
        state: 'resolved',
      })

      const model = buildHorizontalGridModel({
        candidates: [rowCandidate],
        envelopeReviewRows: [
          workspaceRow({
            candidate: rowCandidate,
            row: overriddenRow,
            validation: [openSiblingFinding],
          }),
        ],
      })

      const authorsCell = model.rows[0]!.cells[0]!
      expect(authorsCell).toMatchObject({
        fieldPath: 'citation.authors',
        curatorOverride: true,
        state: 'needs-review',
        validation: { summaryCount: 1, openFindingCount: 1 },
      })
      expect(authorsCell.validation.summaries.flatMap((summary) => summary.messages)).toEqual([
        'Second author could not be verified',
      ])
    })

    it('renders boolean grid cells using metadata.display.value_labels while preserving raw boolean values', () => {
      const valueLabels = {
        false: 'Has data (Positive)',
        true: 'No data (Negative)',
      }
      const positiveCandidate = candidate({
        id: 'cand-pos',
        objectId: 'obj-pos',
        order: 0,
        fields: [
          {
            ...draftField({
              fieldKey: 'status_flag',
              label: 'Topic data status',
              order: 0,
              value: false,
            }),
            field_type: 'boolean',
            metadata: {
              source_field_path: 'status_flag',
              field_metadata: {
                display: { value_labels: valueLabels },
              },
            },
          },
        ],
      })
      const negativeCandidate = candidate({
        id: 'cand-neg',
        objectId: 'obj-neg',
        order: 1,
        fields: [
          {
            ...draftField({
              fieldKey: 'status_flag',
              label: 'Topic data status',
              order: 0,
              value: true,
            }),
            field_type: 'boolean',
            metadata: {
              source_field_path: 'status_flag',
              field_metadata: {
                display: { value_labels: valueLabels },
              },
            },
          },
        ],
      })

      const positiveRow = reviewRowWithFields('obj-pos', [{ path: 'status_flag', resolution: null }])
      const negativeRow = reviewRowWithFields('obj-neg', [{ path: 'status_flag', resolution: null }])

      const model = buildHorizontalGridModel({
        candidates: [positiveCandidate, negativeCandidate],
        envelopeReviewRows: [
          workspaceRow({ candidate: positiveCandidate, row: positiveRow }),
          workspaceRow({ candidate: negativeCandidate, row: negativeRow }),
        ],
      })

      expect(model.rows[0]!.cells[0]).toMatchObject({
        value: false,
        displayText: 'Has data (Positive)',
      })
      expect(model.rows[1]!.cells[0]).toMatchObject({
        value: true,
        displayText: 'No data (Negative)',
      })
    })

    it('projects ALL-1915 displayPairs accurately across sibling identity leaves, direct lists, composites, and emptied lists', () => {
      const parentAllele = resolvedValue({
        value_path: '',
        id_key: 'allele_curie',
        label_key: 'allele_symbol',
        display_text: 'crb<sup>4</sup> (ENT:1)',
        primary_label: 'crb<sup>4</sup>',
        identifier_text: 'ENT:1',
      })
      const ecoResolved = resolvedValue({
        value_path: 'evidence_code_curies[0]',
        id_key: 'curie',
        label_key: 'name',
        display_text: 'IDA (ECO:0000314)',
        primary_label: 'IDA',
        identifier_text: 'ECO:0000314',
      })
      const ecoUnresolved = resolvedValue({
        value_path: 'evidence_code_curies[1]',
        resolution_state: 'unresolved',
        display_text: 'weird_code',
        mention: 'weird_code',
        primary_label: null,
        identifier_text: null,
      })
      const nestedCondition = resolvedValue({
        value_path: 'condition_relations[0].condition_class',
        id_key: 'curie',
        label_key: 'name',
        display_text: 'heat (ZECO:1)',
        primary_label: 'heat',
        identifier_text: 'ZECO:1',
      })

      const rowCandidate = candidate({
        id: 'cand-pairs',
        objectId: 'obj-pairs',
        order: 0,
        fields: [
          draftField({ fieldKey: 'allele_curie', fieldPath: 'allele_curie', label: 'Allele ID', order: 0, value: 'ENT:1' }),
          draftField({ fieldKey: 'allele_taxon', fieldPath: 'allele_taxon', label: 'Taxon', order: 1, value: 'NCBITaxon:7227' }),
          draftField({ fieldKey: 'reference_curie.pmid', fieldPath: 'reference_curie.pmid', label: 'PMID', order: 2, value: '123456' }),
          draftField({ fieldKey: 'evidence_code_curies', fieldPath: 'evidence_code_curies', label: 'Evidence', order: 3, value: ['ECO:0000314', 'weird_code'] }),
          draftField({ fieldKey: 'condition_relations', fieldPath: 'condition_relations', label: 'Conditions', order: 4, value: [{ condition_class: 'ZECO:1', free_text: '24 hours' }] }),
          {
            ...draftField({ fieldKey: 'with_gene_identifiers', fieldPath: 'with_gene_identifiers', label: 'With genes', order: 5, value: [] }),
            metadata: {
              source_field_path: 'with_gene_identifiers',
              primary_label: 'stale-removed-gene',
              identifier_text: 'CURIE:GENE-000999',
            },
          },
        ],
      })

      const row = reviewRowWithFields('obj-pairs', [
        {
          path: 'allele_curie',
          primary_label: 'crb<sup>4</sup>',
          identifier_text: 'ENT:1',
          resolution: { display_text: 'ENT:1', values: [parentAllele] },
        },
        {
          path: 'allele_taxon',
          primary_label: 'Drosophila melanogaster',
          identifier_text: 'NCBITaxon:7227',
          // Backend intentionally returns the parent allele reading with leaf_key=null
          resolution: { display_text: 'NCBITaxon:7227', values: [parentAllele] },
        },
        {
          path: 'reference_curie.pmid',
          primary_label: null,
          identifier_text: null,
          resolution: { display_text: '123456', values: [parentAllele] },
        },
        {
          path: 'evidence_code_curies',
          primary_label: null,
          identifier_text: null,
          resolution: { display_text: 'IDA (ECO:0000314); weird_code', values: [ecoResolved, ecoUnresolved] },
        },
        {
          path: 'condition_relations',
          primary_label: null,
          identifier_text: null,
          resolution: { display_text: 'exposed to: heat (ZECO:1); 24 hours', values: [nestedCondition] },
        },
        // Note: with_gene_identifiers intentionally omitted (hide_when_empty after final element removal)
      ])

      const model = modelForRows([workspaceRow({ candidate: rowCandidate, row })])
      const cellsByPath = new Map(model.rows[0]!.cells.map((cell) => [cell.fieldPath, cell]))

      expect(cellsByPath.get('allele_curie')?.displayPairs).toEqual([
        { primaryLabel: 'crb<sup>4</sup>', identifierText: 'ENT:1' },
      ])
      // Taxon renders species pair, NEVER parent allele
      expect(cellsByPath.get('allele_taxon')?.displayPairs).toEqual([
        { primaryLabel: 'Drosophila melanogaster', identifierText: 'NCBITaxon:7227' },
      ])
      // Non-pair sibling leaf keeps scalar displayText without parent pair
      expect(cellsByPath.get('reference_curie.pmid')?.displayPairs).toEqual([])
      // Direct multi-value list preserves both resolved pair and unresolved item
      expect(cellsByPath.get('evidence_code_curies')?.displayPairs).toEqual([
        { primaryLabel: 'IDA', identifierText: 'ECO:0000314' },
        { primaryLabel: 'weird_code', identifierText: null },
      ])
      // Nested composite preserves full composed displayText (never drops '24 hours')
      expect(cellsByPath.get('condition_relations')?.displayPairs).toEqual([])
      expect(cellsByPath.get('condition_relations')?.displayText).toBe('exposed to: heat (ZECO:1); 24 hours')
      // Emptied list never resurrects stale draft metadata
      expect(cellsByPath.get('with_gene_identifiers')?.displayPairs).toEqual([])
    })

    it('projects server-declared cv_picker_paths onto cells, preserves mixed read-only composite targets, and blocks protected metadata leaves', () => {
      const protectedRelation = resolvedValue({
        value_path: 'disease_relation',
        id_key: 'id',
        label_key: 'name',
        identity_field_paths: ['disease_relation.name', 'disease_relation.id', 'disease_relation.vocabulary'],
        display_text: 'is_implicated_in',
        primary_label: 'is_implicated_in',
        identifier_text: null,
        overridable: false,
      })
      const protectedProvider = resolvedValue({
        value_path: 'data_provider',
        id_key: 'abbreviation',
        label_key: 'abbreviation',
        identity_field_paths: ['data_provider.abbreviation'],
        display_text: 'ORG_A',
        primary_label: 'Model Organism DB A',
        identifier_text: 'ORG_A',
        overridable: false,
      })
      const conditionClass = resolvedValue({
        value_path: 'condition_relations[0].conditions[0].condition_class',
        id_key: 'curie',
        label_key: 'name',
        identity_field_paths: ['condition_relations[0].conditions[0].condition_class.curie'],
        display_text: 'heat (ZECO:1)',
        container_protected: false,
        overridable: true,
      })
      const conditionRelType = resolvedValue({
        value_path: 'condition_relations[0].condition_relation_type',
        id_key: 'id',
        label_key: 'name',
        identity_field_paths: ['condition_relations[0].condition_relation_type.name'],
        display_text: 'exposed to',
        overridable: false,
      })

      const rowCandidate = candidate({
        id: 'cand-cv',
        objectId: 'obj-cv',
        order: 0,
        fields: [
          draftField({ fieldKey: 'disease_relation.name', fieldPath: 'disease_relation.name', label: 'Disease relation', order: 0, value: 'is_implicated_in' }),
          draftField({ fieldKey: 'disease_relation.notes', fieldPath: 'disease_relation.notes', label: 'Relation notes', order: 1, value: 'internal note', readOnly: true }),
          draftField({ fieldKey: 'data_provider.abbreviation', fieldPath: 'data_provider.abbreviation', label: 'Data provider', order: 2, value: 'ORG_A', readOnly: true }),
          // Real condition_relations container is read-only (lacks editable: true) while holding both CV and overridable ontology children
          draftField({ fieldKey: 'condition_relations', fieldPath: 'condition_relations', label: 'Condition relations', order: 3, value: [{ conditions: [{ condition_class: 'ZECO:1' }], condition_relation_type: 'exposed to' }], readOnly: true }),
          // Empty optional CV field (genetic_sex has no resolution reading yet)
          draftField({ fieldKey: 'genetic_sex.name', fieldPath: 'genetic_sex.name', label: 'Genetic sex', order: 4, value: null, readOnly: false }),
          draftField({ fieldKey: 'genetic_sex.mention', fieldPath: 'genetic_sex.mention', label: 'Genetic sex mention', order: 5, value: null, readOnly: true }),
          draftField({ fieldKey: 'genetic_sex.resolution_state', fieldPath: 'genetic_sex.resolution_state', label: 'Genetic sex state', order: 6, value: null, readOnly: true }),
          // Empty protected data_provider with explicit validator binding metadata
          {
            ...draftField({ fieldKey: 'empty_provider.abbreviation', fieldPath: 'empty_provider.abbreviation', label: 'Empty provider', order: 7, value: null, readOnly: true }),
            metadata: { source_field_path: 'empty_provider.abbreviation', field_metadata: { validatable: true, validator_binding_id: 'provider_lookup' } },
          },
          draftField({ fieldKey: 'empty_provider.mention', fieldPath: 'empty_provider.mention', label: 'Empty provider mention', order: 8, value: null, readOnly: true }),
          // Emptied hide_when_empty qualifier list omitted from review_row after final element removal
          {
            ...draftField({ fieldKey: 'disease_qualifier_names', fieldPath: 'disease_qualifier_names', label: 'Disease qualifiers', order: 9, value: [], readOnly: false }),
            field_type: 'array',
            metadata: { source_field_path: 'disease_qualifier_names', field_metadata: { hide_when_empty: true, multivalued: true } },
          },
        ],
      })

      const baseRow = reviewRowWithFields('obj-cv', [
        {
          path: 'disease_relation.name',
          resolution: { display_text: 'is_implicated_in', values: [protectedRelation] },
        },
        {
          path: 'disease_relation.notes',
          resolution: null,
        },
        {
          path: 'data_provider.abbreviation',
          resolution: { display_text: 'ORG_A', values: [protectedProvider] },
        },
        {
          path: 'condition_relations',
          resolution: { display_text: 'exposed to: heat (ZECO:1)', values: [conditionClass, conditionRelType] },
        },
        { path: 'genetic_sex.name', resolution: null },
        { path: 'genetic_sex.mention', resolution: null },
        { path: 'genetic_sex.resolution_state', resolution: null },
        { path: 'empty_provider.abbreviation', resolution: null },
        { path: 'empty_provider.mention', resolution: null },
      ])
      const rowWithCvPaths = {
        ...baseRow,
        metadata: {
          ...baseRow.metadata,
          cv_picker_paths: [
            'disease_relation',
            'data_provider',
            'condition_relations[0].condition_relation_type',
            'genetic_sex',
            'empty_provider',
          ],
        },
      }

      const model = modelForRows([workspaceRow({ candidate: rowCandidate, row: rowWithCvPaths })])
      const cellsByPath = new Map(model.rows[0]!.cells.map((cell) => [cell.fieldPath, cell]))

      // Protected CV field becomes editable via CV picker with zero manual overrideTargets
      expect(cellsByPath.get('disease_relation.name')?.cvPickerPaths).toEqual(['disease_relation'])
      expect(cellsByPath.get('disease_relation.name')?.overrideTargets).toEqual([])
      expect(cellsByPath.get('disease_relation.name')?.readOnly).toBe(false)

      // Non-identity sibling leaf of a populated CV field never gets a CV picker or unlocks
      expect(cellsByPath.get('disease_relation.notes')?.cvPickerPaths).toEqual([])
      expect(cellsByPath.get('disease_relation.notes')?.readOnly).toBe(true)

      // Protected read_only data_provider.abbreviation is editable via CV picker
      expect(cellsByPath.get('data_provider.abbreviation')?.cvPickerPaths).toEqual(['data_provider'])
      expect(cellsByPath.get('data_provider.abbreviation')?.readOnly).toBe(false)

      // Real read-only condition_relations container keeps BOTH its CV picker child AND its overridable ontology descendant
      expect(cellsByPath.get('condition_relations')?.cvPickerPaths).toEqual([
        'condition_relations[0].condition_relation_type',
      ])
      expect(cellsByPath.get('condition_relations')?.overrideTargets.map((t) => t.value_path)).toEqual([
        'condition_relations[0].conditions[0].condition_class',
      ])
      expect(cellsByPath.get('condition_relations')?.readOnly).toBe(false)

      // Empty optional CV field unlocks identity leaf only; protected metadata leaves stay read-only
      expect(cellsByPath.get('genetic_sex.name')?.cvPickerPaths).toEqual(['genetic_sex'])
      expect(cellsByPath.get('genetic_sex.name')?.readOnly).toBe(false)
      expect(cellsByPath.get('genetic_sex.mention')?.cvPickerPaths).toEqual([])
      expect(cellsByPath.get('genetic_sex.mention')?.readOnly).toBe(true)
      expect(cellsByPath.get('genetic_sex.resolution_state')?.cvPickerPaths).toEqual([])
      expect(cellsByPath.get('genetic_sex.resolution_state')?.readOnly).toBe(true)

      // Empty protected validator-bound leaf unlocks; its mention leaf remains read-only
      expect(cellsByPath.get('empty_provider.abbreviation')?.cvPickerPaths).toEqual(['empty_provider'])
      expect(cellsByPath.get('empty_provider.abbreviation')?.readOnly).toBe(false)
      expect(cellsByPath.get('empty_provider.mention')?.cvPickerPaths).toEqual([])
      expect(cellsByPath.get('empty_provider.mention')?.readOnly).toBe(true)

      // Emptied hide_when_empty collection field omitted by backend stays read-only (no unusable raw editor)
      expect(cellsByPath.get('disease_qualifier_names')?.cvPickerPaths).toEqual([])
      expect(cellsByPath.get('disease_qualifier_names')?.overrideTargets).toEqual([])
      expect(cellsByPath.get('disease_qualifier_names')?.readOnly).toBe(true)
    })

    it('projects root-level empty-string typeahead_picker_paths onto root identity leaves only', () => {
      const rootIdentity = resolvedValue({
        value_path: '',
        id_key: 'primary_external_id',
        label_key: 'record_symbol',
        identity_field_paths: ['primary_external_id', 'record_symbol'],
        display_text: 'recA (REC:1)',
        primary_label: 'recA',
        identifier_text: 'REC:1',
        overridable: false,
      })

      const rowCandidate = candidate({
        id: 'cand-root-ta',
        objectId: 'obj-root-ta',
        order: 0,
        fields: [
          draftField({ fieldKey: 'primary_external_id', fieldPath: 'primary_external_id', label: 'Record ID', order: 0, value: 'REC:1', readOnly: true }),
          draftField({ fieldKey: 'record_symbol', fieldPath: 'record_symbol', label: 'Record Symbol', order: 1, value: 'recA', readOnly: true }),
          draftField({ fieldKey: 'notes', fieldPath: 'notes', label: 'Notes', order: 2, value: 'Extracted note', readOnly: true }),
        ],
      })

      const baseRow = reviewRowWithFields('obj-root-ta', [
        { path: 'primary_external_id', resolution: { display_text: 'recA (REC:1)', values: [rootIdentity] } },
        { path: 'record_symbol', resolution: { display_text: 'recA (REC:1)', values: [rootIdentity] } },
        { path: 'notes', resolution: null },
      ])
      const rowWithRootTa = {
        ...baseRow,
        metadata: {
          ...baseRow.metadata,
          typeahead_picker_paths: [''],
        },
      }

      const model = modelForRows([workspaceRow({ candidate: rowCandidate, row: rowWithRootTa })])
      const cellsByPath = new Map(model.rows[0]!.cells.map((cell) => [cell.fieldPath, cell]))

      expect(cellsByPath.get('primary_external_id')?.typeaheadPickerPaths).toEqual([''])
      expect(cellsByPath.get('primary_external_id')?.readOnly).toBe(false)
      expect(cellsByPath.get('record_symbol')?.typeaheadPickerPaths).toEqual([''])
      expect(cellsByPath.get('record_symbol')?.readOnly).toBe(false)
      expect(cellsByPath.get('notes')?.typeaheadPickerPaths).toEqual([])
      expect(cellsByPath.get('notes')?.readOnly).toBe(true)
    })
  })
})
