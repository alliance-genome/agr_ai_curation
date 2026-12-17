import { useState } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ThemeProvider } from '@mui/material/styles'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { onPDFViewerNavigateEvidence } from '@/components/pdfViewer/pdfEvents'
import type {
  CurationCandidate,
  CurationWorkspace,
  DomainEnvelopeEvidenceAnchorProjection,
  DomainEnvelopeReviewResolvedValue,
  DomainEnvelopeValidationSummaryProjection,
} from '@/features/curation/types'
import {
  CurationWorkspaceProvider,
  type CurationWorkspaceContextValue,
} from '@/features/curation/workspace/CurationWorkspaceContext'
import type { UseAutosaveReturn } from '@/features/curation/workspace/useAutosave'
import theme, { createAppTheme, type ThemeMode } from '@/theme'
import InteractiveHorizontalCurationGrid from './InteractiveHorizontalCurationGrid'
import {
  buildHorizontalGridModel,
  HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
  type HorizontalGridModel,
  type HorizontalGridValidationProjection,
} from './horizontalGridModel'
import { singleMainPdfFile } from '@/components/pdfViewer/viewerFilesFixtures'

const serviceMocks = vi.hoisted(() => ({
  fetchCurationWorkspace: vi.fn(),
  fetchCurationWorkspaceEnvelopeReviewRows: vi.fn(),
  patchCurationEnvelopeField: vi.fn(),
  retireRecord: vi.fn(),
}))

vi.mock('@/features/curation/services/curationWorkspaceService', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/features/curation/services/curationWorkspaceService')>(),
  fetchCurationWorkspace: serviceMocks.fetchCurationWorkspace,
  fetchCurationWorkspaceEnvelopeReviewRows:
    serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows,
  patchCurationEnvelopeField: serviceMocks.patchCurationEnvelopeField,
}))

vi.mock('@/features/curation/services/validationHistoryService', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/features/curation/services/validationHistoryService')>(),
  retireRecord: serviceMocks.retireRecord,
}))

const emptyValidation: HorizontalGridValidationProjection = {
  summaries: [],
  statuses: [],
  summaryCount: 0,
  findingCount: 0,
  openFindingCount: 0,
}

function evidenceProjection(
  anchorId: string,
  fieldPath: string | null,
  envelopeRevision = 3,
): DomainEnvelopeEvidenceAnchorProjection {
  return {
    anchor_id: anchorId,
    evidence_record_id: `record-${anchorId}`,
    envelope_id: 'envelope-1',
    object_id: 'object-1',
    object_type: 'Reference',
    field_path: fieldPath,
    envelope_revision: envelopeRevision,
    document_id: 'document-1',
    quote: `Evidence for ${fieldPath ?? 'object'}`,
    page_number: 7,
    page_label: null,
    chunk_id: `chunk-${anchorId}`,
    chunk_ids: [`chunk-${anchorId}`],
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
      snippet_text: `Evidence for ${fieldPath ?? 'object'}`,
      sentence_text: `Evidence for ${fieldPath ?? 'object'}`,
      viewer_search_text: `Evidence for ${fieldPath ?? 'object'}`,
      page_number: 7,
      section_title: 'Results',
      chunk_ids: [`chunk-${anchorId}`],
    },
    metadata: {},
  }
}

function unresolvedEvidenceProjection(
  anchorId: string,
  fieldPath: string | null,
): DomainEnvelopeEvidenceAnchorProjection {
  const projection = evidenceProjection(anchorId, fieldPath)

  return {
    ...projection,
    quote: null,
    page_number: null,
    page_label: null,
    chunk_id: null,
    chunk_ids: [],
    section_title: null,
    subsection_title: null,
    figure_reference: null,
    table_reference: null,
    anchor: {
      anchor_kind: 'snippet',
      locator_quality: 'unresolved',
      supports_decision: 'neutral',
      chunk_ids: [],
    },
  }
}

function resolvedSummary(envelopeRevision = 3): DomainEnvelopeValidationSummaryProjection {
  return {
    summary_id: 'summary-authors',
    envelope_id: 'envelope-1',
    object_id: 'object-1',
    object_type: 'Reference',
    field_path: 'citation.authors',
    envelope_revision: envelopeRevision,
    status: 'resolved',
    highest_severity: null,
    finding_count: 1,
    open_finding_count: 0,
    finding_ids: ['finding-authors'],
    codes: ['authors.valid'],
    messages: ['Authors were validated by the server.'],
    findings: [],
  }
}

function validationProjection(
  summaries: DomainEnvelopeValidationSummaryProjection[],
): HorizontalGridValidationProjection {
  return {
    summaries,
    statuses: summaries.map((summary) => summary.status),
    summaryCount: summaries.length,
    findingCount: summaries.reduce((count, summary) => count + summary.finding_count, 0),
    openFindingCount: summaries.reduce(
      (count, summary) => count + summary.open_finding_count,
      0,
    ),
  }
}

function buildCandidate(overrides: Partial<CurationCandidate> = {}): CurationCandidate {
  return {
    candidate_id: 'candidate-1',
    session_id: 'session-1',
    source: 'extracted',
    status: 'pending',
    order: 0,
    adapter_key: 'reference',
    display_label: 'Reference one',
    projection_ref: {
      envelope_id: 'envelope-1',
      object_id: 'object-1',
      envelope_revision: 3,
    },
    draft: {
      draft_id: 'draft-1',
      candidate_id: 'candidate-1',
      adapter_key: 'reference',
      version: 2,
      fields: [
        {
          field_key: 'authors',
          label: 'Authors',
          value: ['Ada Lovelace', 'Grace Hopper'],
          seed_value: ['Ada Lovelace'],
          field_type: 'json',
          group_key: 'citation_details',
          group_label: 'Citation details',
          order: 0,
          required: true,
          read_only: false,
          dirty: true,
          stale_validation: false,
          evidence_anchor_ids: ['field-evidence'],
          validation_result: null,
          metadata: {
            source_field_path: 'citation.authors',
            widget: 'reference_author_list',
            helper_text: 'One author per line.',
          },
        },
        {
          field_key: 'locked',
          label: 'Locked identifier',
          value: 'PMID:1',
          seed_value: 'PMID:1',
          field_type: 'string',
          group_key: 'identifiers',
          group_label: 'Identifiers',
          order: 1,
          required: false,
          read_only: true,
          dirty: false,
          stale_validation: false,
          evidence_anchor_ids: [],
          validation_result: null,
          metadata: { source_field_path: 'identifiers.pmid' },
        },
      ],
      notes: null,
      created_at: '2026-08-01T00:00:00Z',
      updated_at: '2026-08-01T00:00:00Z',
      metadata: {},
    },
    evidence_anchors: [],
    evidence_anchor_projections: [],
    validation_summary_projections: [],
    validation: null,
    evidence_summary: null,
    created_at: '2026-08-01T00:00:00Z',
    updated_at: '2026-08-01T00:00:00Z',
    metadata: {},
    ...overrides,
  }
}

function buildWorkspace(candidate = buildCandidate()): CurationWorkspace {
  return {
    entity_tags: [],
    review_rows: [],
    session: {
      session_id: 'session-1',
      status: 'in_progress',
      adapter: { adapter_key: 'reference', display_label: 'Reference', metadata: {} },
      document: { document_id: 'document-1', title: 'Reference paper', files: [singleMainPdfFile({ documentId: 'document-1' })] },
      progress: {
        total_candidates: 1,
        reviewed_candidates: 0,
        pending_candidates: 1,
        accepted_candidates: 0,
        rejected_candidates: 0,
        manual_candidates: 0,
      },
      current_candidate_id: null,
      prepared_at: '2026-08-01T00:00:00Z',
      warnings: [],
      tags: [],
      session_version: 1,
      extraction_results: [],
    },
    candidates: [candidate],
    active_candidate_id: null,
    queue_context: null,
    action_log: [],
    submission_history: [],
    saved_view_context: null,
  }
}

function buildModel({
  authorsEvidence = [evidenceProjection('field-evidence', 'citation.authors')],
  authorsValidation = emptyValidation,
  objectEvidence = [evidenceProjection('object-evidence', null)],
}: {
  authorsEvidence?: DomainEnvelopeEvidenceAnchorProjection[]
  authorsValidation?: HorizontalGridValidationProjection
  objectEvidence?: DomainEnvelopeEvidenceAnchorProjection[]
} = {}): HorizontalGridModel {
  return {
    columns: [
      {
        key: HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
        kind: 'context',
        fieldPath: null,
        label: 'Object',
        order: -1,
        required: false,
        readOnly: true,
        groupKey: null,
        groupLabel: null,
      },
      {
        key: 'field:authors',
        kind: 'field',
        fieldPath: 'citation.authors',
        label: 'Authors',
        order: 0,
        required: true,
        readOnly: false,
        groupKey: 'citation_details',
        groupLabel: 'Citation details',
      },
      {
        key: 'field:locked',
        kind: 'field',
        fieldPath: 'identifiers.pmid',
        label: 'Locked identifier',
        order: 1,
        required: false,
        readOnly: true,
        groupKey: 'identifiers',
        groupLabel: 'Identifiers',
      },
      {
        key: 'field:missing',
        kind: 'field',
        fieldPath: 'citation.title',
        label: 'Missing field',
        order: 2,
        required: false,
        readOnly: false,
        groupKey: 'citation_details',
        groupLabel: 'Citation details',
      },
    ],
    rows: [
      {
        candidateId: 'candidate-1',
        contextCell: {
          columnKey: HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
          value: {
            candidateId: 'candidate-1',
            objectId: 'object-1',
            envelopeId: 'envelope-1',
            envelopeRevision: 3,
            objectType: 'Reference',
            objectRole: 'curatable_unit',
            identityLabel: 'Reference one',
            secondaryLabel: 'Paper citation',
            candidateStatus: 'pending',
            candidateSource: 'extracted',
            candidateMetadata: {},
            summaryFields: [],
            reviewRowMetadata: {},
            rationale: null,
          },
          evidence: objectEvidence,
          validation: emptyValidation,
        },
        cells: [
          {
            columnKey: 'field:authors',
            fieldKey: 'authors',
            fieldPath: 'citation.authors',
            hasField: true,
            value: ['Ada Lovelace', 'Grace Hopper'],
            displayText: 'Ada Lovelace, Grace Hopper',
            resolution: null,
            resolutionDetails: [],
            resolutionLinesId: null,
            resolutionDescribedBy: [],
            required: true,
            readOnly: false,
            curatorOverride: false,
            overrideDisagreements: [],
            overrideTargets: [],
            staleValidation: false,
            state: authorsValidation.statuses.length > 0
              && authorsValidation.statuses.every((status) => status === 'resolved' || status === 'waived')
              ? 'resolved'
              : 'ai-unconfirmed',
            fieldValidation: null,
            evidence: authorsEvidence,
            validation: authorsValidation,
            extractorComparison: null,
          },
          {
            columnKey: 'field:locked',
            fieldKey: 'locked',
            fieldPath: 'identifiers.pmid',
            hasField: true,
            value: 'PMID:1',
            displayText: 'PMID:1',
            resolution: null,
            resolutionDetails: [],
            resolutionLinesId: null,
            resolutionDescribedBy: [],
            required: false,
            readOnly: true,
            curatorOverride: false,
            overrideDisagreements: [],
            overrideTargets: [],
            staleValidation: false,
            state: 'ai-unconfirmed',
            fieldValidation: null,
            evidence: [],
            validation: emptyValidation,
            extractorComparison: null,
          },
          {
            columnKey: 'field:missing',
            fieldKey: null,
            fieldPath: 'citation.title',
            hasField: false,
            value: null,
            displayText: null,
            resolution: null,
            resolutionDetails: [],
            resolutionLinesId: null,
            resolutionDescribedBy: [],
            required: null,
            readOnly: null,
            curatorOverride: false,
            overrideDisagreements: [],
            overrideTargets: [],
            staleValidation: null,
            state: null,
            fieldValidation: null,
            evidence: [],
            validation: emptyValidation,
            extractorComparison: null,
          },
        ],
        evidence: [...objectEvidence, ...authorsEvidence],
        validation: authorsValidation,
        unmappedEvidence: [],
        unmappedValidation: emptyValidation,
      },
    ],
  }
}

function createAutosave(overrides: Partial<UseAutosaveReturn> = {}): UseAutosaveReturn {
  return {
    debounceMs: 10,
    dirtyFieldKeys: [],
    isDirty: false,
    hasPendingEdits: false,
    hasConflicts: false,
    fieldConflicts: [],
    isSaving: false,
    warning: null,
    queueFieldChange: vi.fn(),
    queueFieldChanges: vi.fn(),
    flush: vi.fn().mockResolvedValue(true),
    refreshFieldConflict: vi.fn().mockResolvedValue(false),
    confirmFieldConflict: vi.fn().mockResolvedValue(true),
    discardFieldConflict: vi.fn().mockResolvedValue(true),
    getFieldConflict: vi.fn().mockReturnValue(null),
    hasConflictsNow: vi.fn().mockReturnValue(false),
    isFieldPendingOrConflicted: vi.fn().mockReturnValue(false),
    wasFieldRejected: vi.fn().mockReturnValue(false),
    submitEnvelopeEdit: vi.fn().mockResolvedValue(undefined),
    clearWarning: vi.fn(),
    ...overrides,
  }
}

function renderGrid({
  autosave = createAutosave(),
  canAcceptCandidate,
  decisionPending = false,
  model = buildModel(),
  mode,
  onAcceptCandidate,
  onRejectCandidate,
  onReviewChanged,
  workspace: initialWorkspace = buildWorkspace(),
}: {
  autosave?: UseAutosaveReturn
  canAcceptCandidate?: (candidateId: string) => boolean
  decisionPending?: boolean
  model?: HorizontalGridModel | ((workspace: CurationWorkspace) => HorizontalGridModel)
  mode?: ThemeMode
  onAcceptCandidate?: (candidateId: string) => void | Promise<void>
  onRejectCandidate?: (candidateId: string, reason?: string | null) => void | Promise<void>
  onReviewChanged?: () => void | Promise<void>
  workspace?: CurationWorkspace
} = {}) {
  const setActiveCandidate = vi.fn()
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })

  function Harness() {
    const [workspace, setWorkspace] = useState(initialWorkspace)
    const [activeCandidateId, setActiveCandidateId] = useState<string | null>(null)
    const activeCandidate = workspace.candidates.find(
      (candidate) => candidate.candidate_id === activeCandidateId,
    ) ?? null
    const contextValue: CurationWorkspaceContextValue = {
      workspace,
      setWorkspace,
      session: workspace.session,
      candidates: workspace.candidates,
      activeCandidateId,
      activeCandidate,
      setActiveCandidate: (candidateId) => {
        setActiveCandidate(candidateId)
        setActiveCandidateId(candidateId)
      },
      autosave,
    }
    const renderedModel = typeof model === 'function' ? model(workspace) : model

    return (
      <CurationWorkspaceProvider value={contextValue}>
        <InteractiveHorizontalCurationGrid
          canAcceptCandidate={canAcceptCandidate}
          decisionPending={decisionPending}
          model={renderedModel}
          onAcceptCandidate={onAcceptCandidate}
          onRejectCandidate={onRejectCandidate}
          onReviewChanged={onReviewChanged}
        />
      </CurationWorkspaceProvider>
    )
  }

  render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={mode ? createAppTheme(mode) : theme}>
        <Harness />
      </ThemeProvider>
    </QueryClientProvider>,
  )

  return { autosave, queryClient, setActiveCandidate }
}

beforeEach(() => {
  serviceMocks.fetchCurationWorkspace.mockResolvedValue(buildWorkspace())
  serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows.mockResolvedValue([])
})

afterEach(() => {
  delete window.__pdfViewerEvidenceDebug
  vi.restoreAllMocks()
  vi.clearAllMocks()
})

describe('InteractiveHorizontalCurationGrid', () => {
  it('shows the rationale read-only inside the selectable row context', () => {
    const model = buildModel()
    model.rows[0]!.contextCell.value.rationale = { value: null }
    renderGrid({ model })

    const context = screen.getByTestId('horizontal-grid-context-candidate-1')
    expect(within(context).getByText('Not recorded')).toBeInTheDocument()
    expect(context.querySelector('input, textarea, [contenteditable="true"]')).toBeNull()
    expect(screen.queryByRole('button', { name: /edit.*rationale/i })).toBeNull()
  })

  it('selects canonical candidates and dispatches exact field and context evidence commands', async () => {
    const user = userEvent.setup()
    const navigateEvidence = vi.fn()
    const unsubscribe = onPDFViewerNavigateEvidence(navigateEvidence)
    const { setActiveCandidate } = renderGrid()

    expect(screen.getByRole('group', {
      name: 'Actions for Authors: Ada Lovelace, Grace Hopper in Reference one',
    })).toBeInTheDocument()

    await user.click(screen.getByRole('button', {
      name: /Select Authors for citation\.authors/,
    }))
    expect(setActiveCandidate).toHaveBeenCalledWith('candidate-1')

    await user.click(screen.getByRole('button', { name: 'Select and inspect Reference one' }))
    expect(setActiveCandidate).toHaveBeenCalledWith('candidate-1')
    expect(screen.getByRole('dialog', { name: 'Reference one' })).toBeInTheDocument()

    await user.click(screen.getByRole('button', {
      name: /^Show evidence and validation details for Authors:/,
    }))
    expect(navigateEvidence).toHaveBeenLastCalledWith(expect.objectContaining({
      detail: {
        command: expect.objectContaining({
          anchorId: 'field-evidence',
          searchText: 'Evidence for citation.authors',
          pageNumber: 7,
          mode: 'select',
        }),
      },
    }))

    await user.click(screen.getByRole('button', {
      name: 'Show object evidence 1 for Reference one',
    }))
    expect(navigateEvidence).toHaveBeenLastCalledWith(expect.objectContaining({
      detail: {
        command: expect.objectContaining({ anchorId: 'object-evidence' }),
      },
    }))
    unsubscribe()
  })

  it('opens the record inspector with full rationale and all row-level evidence on Object/Rationale click, row menu Inspect record, and keyboard e', async () => {
    const user = userEvent.setup()
    const navigateEvidence = vi.fn()
    const unsubscribe = onPDFViewerNavigateEvidence(navigateEvidence)
    const fullRationale = [
      'Extracted from Figure 3 and Table 2: this reference reports the primary rescue experiment.',
      'Second sentence confirming why the curator should verify the identifier and associated mention.',
    ].join(' ')
    const lockedEvidence = evidenceProjection('locked-field-evidence', 'identifiers.pmid')
    const objectEvidence = evidenceProjection('object-anchor-evidence', null)

    const model = buildModel({
      authorsEvidence: [],
      objectEvidence: [objectEvidence],
    })
    model.rows[0]!.contextCell.value.rationale = { value: fullRationale }
    model.rows[0]!.cells[1]!.evidence = [lockedEvidence]
    model.rows[0]!.evidence = [objectEvidence, lockedEvidence]

    const setActiveCandidateSpy = vi.fn()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    const initialWorkspace = buildWorkspace()
    const autosave = createAutosave()

    function ToggleHarness() {
      const [workspace, setWorkspace] = useState(initialWorkspace)
      const [activeCandidateId, setActiveCandidateId] = useState<string | null>(null)
      const [toggleInspectorSignal, setToggleInspectorSignal] = useState(0)
      const contextValue: CurationWorkspaceContextValue = {
        workspace,
        setWorkspace,
        session: workspace.session,
        candidates: workspace.candidates,
        activeCandidateId,
        activeCandidate: workspace.candidates.find((c) => c.candidate_id === activeCandidateId) ?? null,
        setActiveCandidate: (candidateId) => {
          setActiveCandidateSpy(candidateId)
          setActiveCandidateId(candidateId)
        },
        autosave,
      }
      return (
        <CurationWorkspaceProvider value={contextValue}>
          <button
            type="button"
            onClick={() => setToggleInspectorSignal((current) => current + 1)}
          >
            Trigger e shortcut
          </button>
          <InteractiveHorizontalCurationGrid
            model={model}
            toggleInspectorSignal={toggleInspectorSignal}
          />
        </CurationWorkspaceProvider>
      )
    }

    render(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={theme}>
          <ToggleHarness />
        </ThemeProvider>
      </QueryClientProvider>,
    )

    try {
      // 1. Clicking Object / Rationale selects the row and opens record-level inspect
      const contextButton = screen.getByRole('button', { name: 'Select and inspect Reference one' })
      await user.click(contextButton)
      expect(setActiveCandidateSpy).toHaveBeenCalledWith('candidate-1')
      expect(navigateEvidence).not.toHaveBeenCalled()

      const recordDialog = screen.getByRole('dialog', { name: 'Reference one' })
      expect(within(recordDialog).getByTestId('inspector-record-rationale')).toHaveTextContent(fullRationale)
      expect(within(recordDialog).getByText('Evidence for object')).toBeInTheDocument()
      expect(within(recordDialog).getByText('Evidence for identifiers.pmid')).toBeInTheDocument()
      expect(within(recordDialog).getByRole('button', { name: 'Record' })).toHaveAttribute('aria-pressed', 'true')

      // Focus in paper works for non-first-column evidence exposed at record level
      await user.click(
        within(recordDialog).getByRole('button', { name: 'Focus evidence 2 for Locked identifier in paper' }),
      )
      expect(navigateEvidence).toHaveBeenLastCalledWith(expect.objectContaining({
        detail: {
          command: expect.objectContaining({
            anchorId: 'locked-field-evidence',
            searchText: 'Evidence for identifiers.pmid',
          }),
        },
      }))

      // Switching to first field chip focuses only that field (no evidence on Authors)
      await user.click(within(recordDialog).getByRole('button', { name: 'Authors' }))
      const authorsDialog = screen.getByRole('dialog', { name: /Authors:/ })
      expect(within(authorsDialog).getByText('No field-specific evidence was recorded for this field.')).toBeInTheDocument()
      expect(within(authorsDialog).queryByText('Evidence for identifiers.pmid')).not.toBeInTheDocument()

      // Switching to Locked identifier chip focuses only its evidence
      await user.click(within(authorsDialog).getByRole('button', { name: 'Locked identifier' }))
      const lockedDialog = screen.getByRole('dialog', { name: /Locked identifier:/ })
      expect(within(lockedDialog).getByText('Evidence for identifiers.pmid')).toBeInTheDocument()
      expect(within(lockedDialog).queryByText('Evidence for object')).not.toBeInTheDocument()

      // Clicking Record chip returns to all row-level evidence
      await user.click(within(lockedDialog).getByRole('button', { name: 'Record' }))
      const restoredRecordDialog = screen.getByRole('dialog', { name: 'Reference one' })
      expect(within(restoredRecordDialog).getByText('Evidence for object')).toBeInTheDocument()
      expect(within(restoredRecordDialog).getByText('Evidence for identifiers.pmid')).toBeInTheDocument()

      // Escape closes the inspector and restores focus to the Object / Rationale button
      await user.keyboard('{Escape}')
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      expect(contextButton).toHaveFocus()

      // 2. Row menu ... -> Inspect record opens the same record-level view
      await user.click(screen.getByRole('button', { name: 'Row actions' }))
      await user.click(screen.getByRole('menuitem', { name: 'Inspect record' }))
      const menuRecordDialog = screen.getByRole('dialog', { name: 'Reference one' })
      expect(within(menuRecordDialog).getByTestId('inspector-record-rationale')).toHaveTextContent(fullRationale)
      expect(within(menuRecordDialog).getByText('Evidence for object')).toBeInTheDocument()
      expect(within(menuRecordDialog).getByText('Evidence for identifiers.pmid')).toBeInTheDocument()

      // Inline field edit still closes the inspector and opens the field editor cleanly
      await user.click(screen.getByRole('button', { name: /^Edit Authors:/ }))
      expect(screen.queryByTestId('horizontal-grid-evidence-popover')).not.toBeInTheDocument()
      expect(screen.getByRole('dialog', { name: 'Edit Authors' })).toBeInTheDocument()
      await user.click(within(screen.getByRole('dialog', { name: 'Edit Authors' })).getByRole('button', { name: 'Cancel' }))
      await waitFor(() => {
        expect(screen.queryByRole('dialog', { name: 'Edit Authors' })).not.toBeInTheDocument()
      })

      // 3. Keyboard shortcut `e` opens record-level inspect and toggles it closed
      await user.click(await screen.findByRole('button', { name: 'Trigger e shortcut' }))
      const shortcutDialog = screen.getByRole('dialog', { name: 'Reference one' })
      expect(within(shortcutDialog).getByTestId('inspector-record-rationale')).toHaveTextContent(fullRationale)
      expect(within(shortcutDialog).getByText('Evidence for object')).toBeInTheDocument()
      expect(within(shortcutDialog).getByText('Evidence for identifiers.pmid')).toBeInTheDocument()

      await user.click(screen.getByRole('button', { name: 'Trigger e shortcut' }))
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    } finally {
      unsubscribe()
    }
  })

  it('keeps record-level inspection synced when activeCandidateId changes across rows', async () => {
    const user = userEvent.setup()
    const firstCandidate = buildCandidate({ candidate_id: 'candidate-1', display_label: 'Reference one' })
    const secondCandidate = buildCandidate({ candidate_id: 'candidate-2', display_label: 'Reference two' })
    const baseModel = buildModel()
    const firstRow = baseModel.rows[0]!
    firstRow.contextCell.value.rationale = { value: 'Rationale for first record.' }
    const secondEvidence = evidenceProjection('second-row-pmid', 'identifiers.pmid')
    const secondRow: typeof firstRow = {
      ...firstRow,
      candidateId: 'candidate-2',
      contextCell: {
        ...firstRow.contextCell,
        value: {
          ...firstRow.contextCell.value,
          candidateId: 'candidate-2',
          identityLabel: 'Reference two',
          rationale: { value: 'Rationale for second record.' },
        },
        evidence: [],
      },
      cells: [
        { ...firstRow.cells[0]!, evidence: [] },
        { ...firstRow.cells[1]!, evidence: [secondEvidence] },
        firstRow.cells[2]!,
      ],
      evidence: [secondEvidence],
    }
    const twoRowModel: HorizontalGridModel = {
      columns: baseModel.columns,
      rows: [firstRow, secondRow],
    }
    const initialWorkspace: CurationWorkspace = {
      ...buildWorkspace(firstCandidate),
      candidates: [firstCandidate, secondCandidate],
    }
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const autosave = createAutosave()

    function NavHarness() {
      const [workspace, setWorkspace] = useState(initialWorkspace)
      const [activeCandidateId, setActiveCandidateId] = useState<string | null>('candidate-1')
      const contextValue: CurationWorkspaceContextValue = {
        workspace,
        setWorkspace,
        session: workspace.session,
        candidates: workspace.candidates,
        activeCandidateId,
        activeCandidate: workspace.candidates.find((c) => c.candidate_id === activeCandidateId) ?? null,
        setActiveCandidate: setActiveCandidateId,
        autosave,
      }
      return (
        <CurationWorkspaceProvider value={contextValue}>
          <button type="button" onClick={() => setActiveCandidateId('candidate-2')}>
            Select second row via keyboard
          </button>
          <InteractiveHorizontalCurationGrid model={twoRowModel} />
        </CurationWorkspaceProvider>
      )
    }

    render(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={theme}>
          <NavHarness />
        </ThemeProvider>
      </QueryClientProvider>,
    )

    const firstContextButton = screen.getByRole('button', { name: 'Select and inspect Reference one' })
    await user.click(firstContextButton)
    expect(screen.getByRole('dialog', { name: 'Reference one' })).toHaveTextContent('Rationale for first record.')

    await user.click(screen.getByRole('button', { name: 'Select second row via keyboard' }))
    const nextDialog = screen.getByRole('dialog', { name: 'Reference two' })
    expect(within(nextDialog).getByTestId('inspector-record-rationale')).toHaveTextContent(
      'Rationale for second record.',
    )
    expect(within(nextDialog).getByText('Evidence for identifiers.pmid')).toBeInTheDocument()

    // Clearing stale anchorEl across rows ensures Escape does not jump focus back to Row 1
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(firstContextButton).not.toHaveFocus()
  })

  it('deduplicates multi-field evidence_record_id projections in Record scope and preserves field metadata on Focus in paper', async () => {
    const user = userEvent.setup()
    const navigateEvidence = vi.fn()
    const consoleInfo = vi.spyOn(console, 'info').mockImplementation(() => undefined)
    window.__pdfViewerEvidenceDebug = {
      enabled: true,
      storageKey: 'test-evidence-debug',
      setEnabled: vi.fn((enabled: boolean) => enabled),
      getEntries: vi.fn(() => []),
      clearEntries: vi.fn(),
      getLastResult: vi.fn(() => null),
    }
    const unsubscribe = onPDFViewerNavigateEvidence(navigateEvidence)

    const sharedQuote = 'Shared passage supporting both Authors and Locked identifier.'
    const authorsShared: DomainEnvelopeEvidenceAnchorProjection = {
      ...evidenceProjection('shared-anchor-authors', 'citation.authors'),
      evidence_record_id: 'shared-evidence-record-1',
      quote: sharedQuote,
      anchor: {
        ...evidenceProjection('shared-anchor-authors', 'citation.authors').anchor,
        snippet_text: sharedQuote,
        sentence_text: sharedQuote,
        viewer_search_text: sharedQuote,
      },
    }
    const lockedShared: DomainEnvelopeEvidenceAnchorProjection = {
      ...evidenceProjection('shared-anchor-locked', 'identifiers.pmid'),
      evidence_record_id: 'shared-evidence-record-1',
      quote: sharedQuote,
      anchor: {
        ...evidenceProjection('shared-anchor-locked', 'identifiers.pmid').anchor,
        snippet_text: sharedQuote,
        sentence_text: sharedQuote,
        viewer_search_text: sharedQuote,
      },
    }

    const model = buildModel({
      authorsEvidence: [authorsShared],
      objectEvidence: [],
    })
    model.rows[0]!.cells[1]!.evidence = [lockedShared]
    model.rows[0]!.evidence = [authorsShared, lockedShared]

    renderGrid({ model })

    try {
      await user.click(screen.getByRole('button', { name: 'Select and inspect Reference one' }))
      const dialog = screen.getByRole('dialog', { name: 'Reference one' })

      expect(within(dialog).getAllByText(sharedQuote)).toHaveLength(1)
      expect(within(dialog).getAllByTestId('evidence-projection-source').map((el) => el.textContent)).toEqual([
        'Authors, Locked identifier',
      ])

      await user.click(
        within(dialog).getByRole('button', {
          name: 'Focus evidence 1 for Authors, Locked identifier in paper',
        }),
      )
      expect(navigateEvidence).toHaveBeenCalledTimes(1)
      expect(consoleInfo).toHaveBeenCalledWith(
        '[PDF EVIDENCE DEBUG] Dispatching shared evidence navigation',
        expect.objectContaining({
          source: 'horizontal-curation-grid',
          candidateId: 'candidate-1',
          objectId: 'object-1',
          fieldKey: 'authors',
          fieldPath: 'citation.authors',
        }),
      )
    } finally {
      unsubscribe()
    }
  })

  it('does not falsely report Agent Validated at record level for mixed resolved and ai-unconfirmed fields', async () => {
    const user = userEvent.setup()
    const mixedModel = buildModel({
      authorsValidation: validationProjection([resolvedSummary()]),
    })
    renderGrid({ model: mixedModel })
    await user.click(screen.getByRole('button', { name: 'Row actions' }))
    await user.click(screen.getByRole('menuitem', { name: 'Revalidate record' }))
    const mixedDialog = screen.getByRole('dialog', { name: 'Reference one' })
    expect(within(mixedDialog).getByTestId('horizontal-grid-current-status')).toHaveTextContent(
      'Not validated',
    )
  })

  it('reports Needs review at record level for waived summaries with disallowed findings', async () => {
    const user = userEvent.setup()
    const waivedSummary: DomainEnvelopeValidationSummaryProjection = {
      ...resolvedSummary(),
      status: 'waived',
      findings: [
        {
          finding_id: 'finding-waived',
          envelope_id: 'envelope-1',
          object_id: 'object-1',
          object_type: 'Reference',
          field_path: 'citation.authors',
          envelope_revision: 3,
          code: 'validation_review.assessment_unresolved',
          severity: 'warning',
          finding_status: 'waived',
          summary_status: 'waived',
          message: 'Waived without curator override permission.',
          details: {},
        },
      ],
    }
    const waivedModel = buildModel({
      authorsValidation: validationProjection([waivedSummary]),
    })
    waivedModel.rows[0]!.cells[0]!.state = 'resolved'
    waivedModel.rows[0]!.cells[1]!.state = 'resolved'
    renderGrid({ model: waivedModel })
    await user.click(screen.getByRole('button', { name: 'Row actions' }))
    await user.click(screen.getByRole('menuitem', { name: 'Revalidate record' }))
    const waivedDialog = screen.getByRole('dialog', { name: 'Reference one' })
    expect(within(waivedDialog).getByTestId('horizontal-grid-current-status')).toHaveTextContent(
      'Needs review',
    )
  })

  it('opens the slide-over inspector drawer with Evidence and Validation & Edit tabs while focusing the PDF', async () => {
    const user = userEvent.setup()
    const navigateEvidence = vi.fn()
    const unsubscribe = onPDFViewerNavigateEvidence(navigateEvidence)
    renderGrid()

    await user.click(screen.getByRole('button', {
      name: /^Show evidence and validation details for Authors:/,
    }))

    const details = screen.getByRole('dialog', { name: /Authors:/ })
    expect(details).toHaveStyle({
      display: 'flex',
      overflow: 'hidden',
    })
    expect(within(details).getByTestId('horizontal-grid-evidence-scroll-region')).toHaveStyle({
      minHeight: '0',
      overflowY: 'auto',
      overscrollBehavior: 'contain',
    })
    expect(within(details).getByText('Highlighted passage from the paper')).toBeInTheDocument()
    expect(within(details).getByText('Evidence for citation.authors')).toBeInTheDocument()
    expect(navigateEvidence).toHaveBeenCalledTimes(1)
    expect(within(details).getByRole('button', { name: 'Close evidence details' })).toHaveFocus()

    await user.click(within(details).getByRole('tab', { name: 'Validation & Edit' }))
    expect(within(details).getByLabelText('Current status: Not validated')).toBeInTheDocument()
    expect(within(details).queryByText(/^Authors resolved to /)).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', {
      name: 'Show object evidence 1 for Reference one',
    }))
    expect(screen.getByRole('dialog', { name: /Object evidence:/ })).toBeInTheDocument()

    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.getByRole('button', {
      name: 'Show object evidence 1 for Reference one',
    })).toHaveFocus()

    unsubscribe()
  })

  it('shows the historical quote and section and dispatches no page hint', async () => {
    const user = userEvent.setup()
    const projection = evidenceProjection('old-quote', 'citation.authors')
    projection.page_number = null
    projection.anchor.page_number = null
    renderGrid({ model: buildModel({ authorsEvidence: [projection] }) })
    const navigate = vi.fn()
    const unsubscribe = onPDFViewerNavigateEvidence(navigate)
    try {
      await user.click(screen.getByRole('button', { name: /^Show evidence and validation details for Authors:/ }))
      const details = screen.getByRole('dialog', { name: /Authors:/ })
      expect(within(details).getByText('Results')).toBeInTheDocument()
      expect(within(details).queryByText(/Page 1/)).not.toBeInTheDocument()
      expect(navigate.mock.lastCall?.[0].detail.command.pageNumber).toBeNull()
    } finally {
      unsubscribe()
    }
  })

  it('keeps every field evidence anchor independently focusable from one details popup', async () => {
    const user = userEvent.setup()
    const navigateEvidence = vi.fn()
    const unsubscribe = onPDFViewerNavigateEvidence(navigateEvidence)
    renderGrid({
      model: buildModel({
        authorsEvidence: [
          evidenceProjection('field-evidence-1', 'citation.authors'),
          evidenceProjection('field-evidence-2', 'citation.authors'),
        ],
      }),
    })

    await user.click(screen.getByRole('button', {
      name: /^Show evidence and validation details for Authors:/,
    }))
    expect(navigateEvidence).toHaveBeenLastCalledWith(expect.objectContaining({
      detail: { command: expect.objectContaining({ anchorId: 'field-evidence-1' }) },
    }))

    await user.click(screen.getByRole('button', {
      name: 'Focus evidence 2 for Authors in paper',
    }))
    expect(navigateEvidence).toHaveBeenLastCalledWith(expect.objectContaining({
      detail: { command: expect.objectContaining({ anchorId: 'field-evidence-2' }) },
    }))
    unsubscribe()
  })

  it('preserves unmatched field provenance on the context evidence trigger and popup', async () => {
    const user = userEvent.setup()
    const navigateEvidence = vi.fn()
    const consoleInfo = vi.spyOn(console, 'info').mockImplementation(() => undefined)
    window.__pdfViewerEvidenceDebug = {
      enabled: true,
      storageKey: 'test-evidence-debug',
      setEnabled: vi.fn((enabled: boolean) => enabled),
      getEntries: vi.fn(() => []),
      clearEntries: vi.fn(),
      getLastResult: vi.fn(() => null),
    }
    const unsubscribe = onPDFViewerNavigateEvidence(navigateEvidence)
    renderGrid({
      model: buildModel({
        objectEvidence: [evidenceProjection('mention-evidence', 'Gene.Symbol')],
      }),
    })

    await user.click(screen.getByRole('button', {
      name: 'Show field evidence (Gene.Symbol) 1 for Reference one',
    }))

    expect(screen.getByRole('dialog', {
      name: 'Field evidence (Gene.Symbol): Reference one',
    })).toBeInTheDocument()
    expect(consoleInfo).toHaveBeenCalledWith(
      '[PDF EVIDENCE DEBUG] Dispatching shared evidence navigation',
      expect.objectContaining({ fieldPath: 'Gene.Symbol' }),
    )
    expect(navigateEvidence).toHaveBeenCalledTimes(1)

    unsubscribe()
  })

  it('opens unresolved field details without dispatching PDF navigation', async () => {
    const user = userEvent.setup()
    const navigateEvidence = vi.fn()
    const unsubscribe = onPDFViewerNavigateEvidence(navigateEvidence)
    const { setActiveCandidate } = renderGrid({
      model: buildModel({
        authorsEvidence: [unresolvedEvidenceProjection('field-unresolved', 'citation.authors')],
        objectEvidence: [unresolvedEvidenceProjection('object-unresolved', null)],
      }),
    })

    const fieldDetails = screen.getByRole('button', {
      name: /^Show evidence and validation details for Authors:/,
    })
    const objectEvidence = screen.getByRole('button', {
      name: 'Object evidence 1 for Reference one has no evidence location',
    })
    expect(objectEvidence).toBeDisabled()

    await user.click(fieldDetails)
    fireEvent.click(objectEvidence)

    expect(screen.getByRole('dialog', { name: /Authors:/ })).toHaveTextContent(
      'No quoted passage is available for this evidence anchor.',
    )
    expect(navigateEvidence).not.toHaveBeenCalled()
    expect(setActiveCandidate).toHaveBeenCalledWith('candidate-1')
    unsubscribe()
  })

  it('explicitly confirms an unchanged uncertain field without confirming on open', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave()
    const summary = resolvedSummary()
    summary.status = 'unresolved'
    summary.open_finding_count = 1
    summary.findings = [{ finding_id: 'assessment', envelope_id: 'envelope-1',
      object_id: 'object-1', field_path: 'citation.authors[1]', envelope_revision: 3,
      severity: 'warning', finding_status: 'open', summary_status: 'unresolved',
      code: 'validation_review.assessment_unresolved', message: 'Attribution uncertain', details: {} }]
    const candidate = buildCandidate({ validation_summary_projections: [summary] })
    renderGrid({ autosave, workspace: buildWorkspace(candidate) })
    await user.click(screen.getByRole('button', { name: /^Edit Authors:/ }))
    expect(autosave.queueFieldChange).not.toHaveBeenCalled()
    expect(screen.getByText('citation.authors[1]: Attribution uncertain')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Save and confirm' }))
    expect(autosave.queueFieldChange).toHaveBeenCalledWith({ field_key: 'authors',
      value: ['Ada Lovelace', 'Grace Hopper'], confirm_unresolved: true })
    expect(autosave.flush).toHaveBeenCalledTimes(1)
  })

  it('preserves confirm_unresolved when restoring the extracted value on a dirty uncertain collection', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave()
    const summary = resolvedSummary()
    summary.status = 'unresolved'
    summary.open_finding_count = 1
    summary.findings = [{
      finding_id: 'assessment',
      envelope_id: 'envelope-1',
      object_id: 'object-1',
      field_path: 'citation.authors[0]',
      envelope_revision: 3,
      severity: 'warning',
      finding_status: 'open',
      summary_status: 'unresolved',
      code: 'validation_review.assessment_unresolved',
      message: 'Attribution uncertain',
      details: {},
    }]
    const candidate = buildCandidate({ validation_summary_projections: [summary] })
    renderGrid({ autosave, workspace: buildWorkspace(candidate) })

    await user.click(screen.getByRole('button', { name: /^Edit Authors:/ }))
    expect(screen.getByText('citation.authors[0]: Attribution uncertain')).toBeInTheDocument()
    const authors = screen.getByLabelText('Authors')
    expect(authors).toHaveValue('Ada Lovelace\nGrace Hopper')

    await user.click(screen.getByRole('button', { name: 'Restore extracted value' }))
    expect(autosave.queueFieldChange).not.toHaveBeenCalled()
    expect(authors).toHaveValue('Ada Lovelace')
    const saveAndConfirm = screen.getByRole('button', { name: 'Save and confirm' })
    expect(saveAndConfirm).toBeInTheDocument()

    await user.click(saveAndConfirm)
    expect(autosave.queueFieldChange).toHaveBeenCalledWith({
      field_key: 'authors',
      revert_to_seed: true,
      confirm_unresolved: true,
    })
    expect(autosave.flush).toHaveBeenCalledTimes(1)
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('uses the adapter FieldRow renderer and saves or restores only after confirmation', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave({ warning: 'Draft version conflict; edits remain local.' })
    renderGrid({ autosave })

    await user.click(screen.getByRole('button', { name: /^Edit Authors:/ }))

    expect(screen.getByRole('dialog', { name: 'Edit Authors' })).toBeInTheDocument()
    expect(screen.getByText('Draft version conflict; edits remain local.')).toBeInTheDocument()
    const authors = screen.getByLabelText('Authors')
    expect(authors).toHaveValue('Ada Lovelace\nGrace Hopper')

    fireEvent.change(authors, { target: { value: 'Ada Lovelace\n\nKatherine Johnson' } })
    expect(autosave.queueFieldChange).not.toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: 'Save value' }))
    expect(autosave.queueFieldChange).toHaveBeenCalledWith({
      field_key: 'authors',
      value: ['Ada Lovelace', '', 'Katherine Johnson'],
    })
    expect(autosave.flush).toHaveBeenCalledTimes(1)
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

    await user.click(screen.getByRole('button', { name: /^Edit Authors:/ }))
    await user.click(screen.getByRole('button', { name: 'Restore extracted value' }))
    await user.click(screen.getByRole('button', { name: 'Save value' }))
    expect(autosave.queueFieldChange).toHaveBeenLastCalledWith({
      field_key: 'authors',
      revert_to_seed: true,
    })
    expect(autosave.flush).toHaveBeenCalledTimes(2)
  })

  it('keeps details available for read-only fields, hides actions on unavailable cells, and renders no preview-only checkmarks', () => {
    renderGrid()

    expect(screen.getByRole('button', {
      name: /^Edit unavailable for Locked identifier:/,
    })).toBeDisabled()
    expect(screen.getByRole('button', {
      name: /^Show evidence and validation details for Locked identifier:/,
    })).toBeEnabled()
    expect(screen.getByText('Not available')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^Edit Missing field:/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^Validate / })).not.toBeInTheDocument()
    expect(document.querySelector('[data-validation-preview]')).toBeNull()
  })

  it('wires real row-level Accept, Reject with reason dialog, and Row actions menu in the Decision column', async () => {
    const user = userEvent.setup()
    const onAcceptCandidate = vi.fn().mockResolvedValue(undefined)
    const onRejectCandidate = vi.fn().mockResolvedValue(undefined)
    renderGrid({
      canAcceptCandidate: () => true,
      onAcceptCandidate,
      onRejectCandidate,
    })

    expect(screen.getByRole('columnheader', { name: 'Decision' })).toHaveAttribute(
      'data-sticky',
      'right',
    )

    const acceptBtn = screen.getByRole('button', { name: 'Accept record' })
    expect(acceptBtn).toBeEnabled()
    await user.click(acceptBtn)
    expect(onAcceptCandidate).toHaveBeenCalledWith('candidate-1')

    const rejectBtn = screen.getByRole('button', { name: 'Reject record' })
    await user.click(rejectBtn)
    const rejectDialog = screen.getByRole('dialog', { name: 'Reject candidate?' })
    await user.type(within(rejectDialog).getByLabelText(/Reason \(optional\)/i), 'Out of scope for study')
    await user.click(within(rejectDialog).getByRole('button', { name: 'Reject' }))
    expect(onRejectCandidate).toHaveBeenCalledWith('candidate-1', 'Out of scope for study')
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Reject candidate?' })).not.toBeInTheDocument()
    })

    await user.click(screen.getByRole('button', { name: 'Row actions' }))
    expect(screen.getByRole('menuitem', { name: 'Inspect record' })).toBeInTheDocument()
    expect(screen.getByRole('menuitem', { name: 'Focus in paper' })).toBeInTheDocument()
    expect(screen.getByRole('menuitem', { name: 'Revalidate record' })).toBeInTheDocument()
    expect(screen.queryByRole('menuitem', { name: 'Remove record...' })).not.toBeInTheDocument()
  })

  it('disables row Accept when validation blocks acceptance while keeping Reject enabled', () => {
    renderGrid({
      canAcceptCandidate: () => false,
      onAcceptCandidate: vi.fn(),
      onRejectCandidate: vi.fn(),
    })

    expect(screen.getByRole('button', { name: 'Accept record' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Reject record' })).toBeEnabled()
  })

  it('keeps resolved messages in details without showing a false error marker', async () => {
    const user = userEvent.setup()
    const summary = {
      ...resolvedSummary(),
      messages: [
        'Authors were validated by the server.',
        'A second authoritative validation detail.',
      ],
    }
    renderGrid({ model: buildModel({ authorsValidation: validationProjection([summary]) }) })

    const authorsCell = screen.getByTestId('horizontal-grid-field-authors')
    expect(authorsCell).toHaveAccessibleName(/Agent Validated/)
    expect(screen.queryByRole('img', {
      name: /Authors were validated by the server/,
    })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', {
      name: /^Show evidence and validation details for Authors:/,
    }))
    const details = screen.getByRole('dialog', { name: /Authors:/ })
    await user.click(within(details).getByRole('tab', { name: 'Validation & Edit' }))
    expect(details).toHaveTextContent('Authors were validated by the server.')
    expect(details).toHaveTextContent('A second authoritative validation detail.')
    expect(within(details).getByText('Resolution')).toBeInTheDocument()
    expect(within(details).getByText(/^Authors resolved to /)).toBeInTheDocument()
    expect(within(details).getByText('Validator context')).toBeInTheDocument()
    expect(within(details).getByText('Current status')).toBeInTheDocument()
    expect(within(details).getByText('Agent Validated')).toBeInTheDocument()
  })

  it('distinguishes a field-specific taxon result from shared gene-validator context', async () => {
    const user = userEvent.setup()
    const candidate = buildCandidate()
    const taxonField = candidate.draft.fields[0]
    taxonField.label = 'Taxon'
    taxonField.value = 'NCBITaxon:7227'
    taxonField.metadata = { source_field_path: 'taxon' }

    const summary = {
      ...resolvedSummary(),
      field_path: 'taxon',
      messages: [
        'Resolved Example organism sample (sym) as ExampleDB gene MOD:GENE-123.',
      ],
    }
    const model = buildModel({
      authorsEvidence: [],
      authorsValidation: validationProjection([summary]),
    })
    const taxonColumn = model.columns[1]
    taxonColumn.fieldPath = 'taxon'
    taxonColumn.label = 'Taxon'
    const taxonCell = model.rows[0].cells[0]
    taxonCell.fieldPath = 'taxon'
    taxonCell.value = 'NCBITaxon:7227'
    taxonCell.displayText = 'NCBITaxon:7227'
    taxonCell.extractorComparison = {
      fieldKey: 'proposed_taxon',
      fieldPath: 'proposed_taxon',
      label: 'Proposed taxon',
      value: 'NCBITaxon:7227',
      outcome: 'confirmed',
    }

    renderGrid({ model, workspace: buildWorkspace(candidate) })
    await user.click(screen.getByRole('button', {
      name: /^Show evidence and validation details for Taxon:/,
    }))

    const details = screen.getByRole('dialog', { name: /Taxon:/ })
    await user.click(within(details).getByRole('tab', { name: 'Validation & Edit' }))
    expect(within(details).getByText(
      'Taxon resolved to NCBITaxon:7227.',
    )).toBeInTheDocument()
    expect(within(details).getByText('Validator context')).toBeInTheDocument()
    expect(within(details).getByLabelText('Extractor result confirmed')).toBeInTheDocument()
    expect(within(details).getByText('Extractor result')).toBeInTheDocument()
    expect(within(details).getByText('Validator result')).toBeInTheDocument()
    expect(within(details).getByText('The validator confirmed the extractor result.')).toBeInTheDocument()
    expect(within(details).getByText(
      'Resolved Example organism sample (sym) as ExampleDB gene MOD:GENE-123.',
    )).toBeInTheDocument()
  })

  it('flags extractor and validator disagreement for curator review without a proposal column', async () => {
    const user = userEvent.setup()
    const candidate = buildCandidate()
    const symbolField = candidate.draft.fields[0]
    symbolField.label = 'Symbol'
    symbolField.value = 'abc'
    symbolField.metadata = { source_field_path: 'symbol' }

    const model = buildModel({ authorsEvidence: [] })
    model.columns[1].fieldPath = 'symbol'
    model.columns[1].label = 'Symbol'
    const symbolCell = model.rows[0].cells[0]
    symbolCell.fieldPath = 'symbol'
    symbolCell.value = 'abc'
    symbolCell.displayText = 'abc'
    symbolCell.state = 'needs-review'
    symbolCell.extractorComparison = {
      fieldKey: 'proposed_symbol',
      fieldPath: 'proposed_symbol',
      label: 'Proposed symbol',
      value: 'abcd',
      outcome: 'different',
    }

    renderGrid({ model, workspace: buildWorkspace(candidate) })
    expect(model.columns.map((column) => column.fieldPath)).not.toContain('proposed_symbol')
    expect(screen.getByRole('img', {
      name: /Extractor proposed abcd; validator resolved abc\. Curator review is needed/,
    })).toBeInTheDocument()

    await user.click(screen.getByRole('button', {
      name: /^Show evidence and validation details for Symbol:/,
    }))

    const details = screen.getByRole('dialog', { name: /Symbol:/ })
    await user.click(within(details).getByRole('tab', { name: 'Validation & Edit' }))
    const comparison = within(details).getByTestId('horizontal-grid-extractor-comparison')
    expect(within(comparison).getByText(
      'Extractor and validator differ — curator review needed',
    )).toBeInTheDocument()
    expect(within(comparison).getByText('abcd')).toBeInTheDocument()
    expect(within(comparison).getByText('abc')).toBeInTheDocument()
    expect(within(details).getByLabelText('Current status: Needs review')).toBeInTheDocument()
  })

  it('shows UNRESOLVED, never the extractor proposal, in the validated slot', async () => {
    const user = userEvent.setup()
    const candidate = buildCandidate()
    const symbolField = candidate.draft.fields[0]
    symbolField.label = 'Symbol'
    symbolField.value = 'draft-seed'
    symbolField.metadata = { source_field_path: 'symbol' }

    const model = buildModel({ authorsEvidence: [] })
    model.columns[1].fieldPath = 'symbol'
    model.columns[1].label = 'Symbol'
    const symbolCell = model.rows[0].cells[0]
    symbolCell.fieldPath = 'symbol'
    symbolCell.value = null
    symbolCell.displayText = 'UNRESOLVED'
    symbolCell.state = 'needs-review'
    symbolCell.extractorComparison = {
      fieldKey: 'proposed_symbol',
      fieldPath: 'proposed_symbol',
      label: 'Proposed symbol',
      value: 'extracted-symbol',
      outcome: 'unresolved',
    }

    renderGrid({ model, workspace: buildWorkspace(candidate) })
    const symbolValue = within(screen.getByTestId(`horizontal-grid-field-${symbolField.field_key}`))
      .getByText('UNRESOLVED')
    expect(symbolValue).toHaveAttribute('data-slot', 'field-value')
    expect(screen.queryByText(/Extractor value/)).not.toBeInTheDocument()
    expect(screen.getByRole('img', {
      name: /Extractor proposed extracted-symbol, but the validator did not resolve a canonical value/,
    })).toBeInTheDocument()
    await user.click(screen.getByRole('button', {
      name: /^Show evidence and validation details for Symbol:/,
    }))

    const details = screen.getByRole('dialog', { name: /Symbol:/ })
    await user.click(within(details).getByRole('tab', { name: 'Validation & Edit' }))
    const comparison = within(details).getByTestId('horizontal-grid-extractor-comparison')
    expect(within(comparison).getByText('Not resolved')).toBeInTheDocument()
    expect(within(comparison).queryByText('draft-seed')).not.toBeInTheDocument()
  })

  it('shows paper wording and the lookup result apart from the validated value', async () => {
    const user = userEvent.setup()
    const candidate = buildCandidate()
    const symbolField = candidate.draft.fields[0]
    symbolField.label = 'Symbol'
    symbolField.value = null
    symbolField.metadata = { source_field_path: 'symbol' }

    const model = buildModel({ authorsEvidence: [] })
    model.columns[1].fieldPath = 'symbol'
    model.columns[1].label = 'Symbol'
    const symbolCell = model.rows[0].cells[0]
    symbolCell.fieldPath = 'symbol'
    symbolCell.value = null
    symbolCell.displayText = 'UNRESOLVED'
    symbolCell.resolution = {
      display_text: 'UNRESOLVED',
      values: [{
        value_path: '',
        display_text: 'UNRESOLVED',
        mention: 'abc-1',
        resolution_state: 'unresolved',
        lookup_outcome: 'rejected_candidates',
        lookup_result: 'Candidates rejected',
        validator_explanation: 'Every candidate was a different species.',
        validator_curator_message: null,
        override_disagreements: [],
        identity_field_paths: ['symbol'],
        id_key: 'curie',
        label_key: 'name',
        validated_keys: [],
        stored_identity: {},
        container_protected: false,
        overridable: true,
      }],
    }
    symbolCell.resolutionDetails = symbolCell.resolution.values
    symbolCell.resolutionLinesId = 'lines-symbol'
    symbolCell.resolutionDescribedBy = ['lines-symbol']

    renderGrid({ model, workspace: buildWorkspace(candidate) })
    const button = screen.getByTestId(`horizontal-grid-field-${symbolField.field_key}`)
    const cell = button.parentElement!
    expect(within(cell).getByText('UNRESOLVED')).toHaveAttribute('data-slot', 'field-value')
    expect(button).toHaveAccessibleName(/^Select Symbol for symbol: UNRESOLVED\./)
    expect(button).toHaveAccessibleDescription(
      /^Paper wording:\s*abc-1\s+Lookup result:\s*Candidates rejected\. Validator explanation: Every candidate was a different species\.$/,
    )
    expect(cell.querySelector('[data-slot="field-paper-wording"]')).toHaveTextContent('Paper wording: abc-1')
    expect(cell.querySelector('[data-slot="field-lookup-result"]')).not.toHaveAttribute('tabindex')

    await user.click(screen.getByRole('button', {
      name: /^Show evidence and validation details for Symbol: UNRESOLVED/,
    }))
    const details = screen.getByRole('dialog', { name: /Symbol:/ })
    expect(within(details).getByText('Symbol: UNRESOLVED')).toBeInTheDocument()
    await user.click(within(details).getByRole('tab', { name: 'Validation & Edit' }))
    const resolution = within(details).getByTestId('horizontal-grid-resolution-details')
    expect([...resolution.querySelectorAll('p')].map((line) => line.textContent)).toEqual([
      'Value: UNRESOLVED',
      'Paper wording: abc-1',
      'Lookup result: Candidates rejected',
      'Validator explanation: Every candidate was a different species.',
    ])
  })

  function overrideModel(
    candidate: CurationCandidate,
    values: DomainEnvelopeReviewResolvedValue[],
    displayText: string,
    fieldPath = 'subject.curie',
  ): HorizontalGridModel {
    const symbolField = candidate.draft.fields[0]
    symbolField.label = 'Subject ID'
    symbolField.value = null
    symbolField.metadata = { source_field_path: fieldPath }
    const model = buildModel({ authorsEvidence: [] })
    model.columns[1].fieldPath = fieldPath
    model.columns[1].label = 'Subject ID'
    const cell = model.rows[0].cells[0]
    cell.fieldPath = fieldPath
    cell.value = null
    cell.displayText = displayText
    cell.state = values.every((value) => value.curator_override) ? 'resolved' : 'ai-unconfirmed'
    cell.curatorOverride = values.some((value) => value.curator_override)
    cell.resolution = { display_text: displayText, values }
    cell.resolutionDetails = values
    cell.resolutionLinesId = 'lines-subject'
    cell.resolutionDescribedBy = ['lines-subject']
    cell.overrideTargets = values
    return model
  }

  const UNRESOLVED_SUBJECT: DomainEnvelopeReviewResolvedValue = {
    value_path: 'subject',
    display_text: 'UNRESOLVED',
    mention: 'abc-1',
    resolution_state: 'unresolved',
    lookup_outcome: 'not_found',
    lookup_result: 'Not found',
    validator_explanation: 'No gene matched the wording.',
    validator_curator_message: null,
    override_disagreements: [],
    identity_field_paths: ['subject.curie', 'subject.name', 'subject.taxon'],
    id_key: 'curie',
    label_key: 'name',
    validated_keys: ['taxon'],
    stored_identity: { curie: null, name: null, taxon: 'NCBITaxon:6239' },
    container_protected: false,
    overridable: true,
  }

  const OVERRIDDEN_SUBJECT: DomainEnvelopeReviewResolvedValue = {
    ...UNRESOLVED_SUBJECT,
    display_text: 'abc-2 (GENE:2)',
    resolution_state: 'resolved',
    lookup_outcome: 'curator_override',
    lookup_result: 'Curator override',
    curator_override: {
      actor_id: '6b1f0c2e-sub',
      actor_display_name: 'Pat Curator',
      at: '2026-09-23T20:00:00+00:00',
    },
    stored_identity: { curie: 'GENE:2', name: 'abc-2', taxon: 'NCBITaxon:6239' },
  }

  it('sets a first override with every identity key in one replace_identity edit', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave()
    const candidate = buildCandidate()
    const model = overrideModel(candidate, [UNRESOLVED_SUBJECT], 'UNRESOLVED')

    renderGrid({ autosave, model, workspace: buildWorkspace(candidate) })
    await user.click(screen.getByRole('button', { name: /^Edit Subject ID: UNRESOLVED/ }))
    const editor = screen.getByRole('dialog', { name: 'Set Subject ID by curator override' })
    expect(within(editor).getByText('abc-1')).toBeInTheDocument()
    // The validated key is prefilled from the stored value and editable.
    expect(within(editor).getByRole('textbox', { name: /^Taxon/ })).toHaveValue('NCBITaxon:6239')

    // An unresolved value can be accepted as it stands, but an empty
    // identifier and name are refused before anything is sent, in the
    // backend's words, and the editor stays open.
    await user.click(within(editor).getByRole('button', { name: 'Accept this identity' }))
    expect(within(editor).getByTestId('horizontal-grid-override-error')).toHaveTextContent(
      'Enter both the identifier and the name for a curator override.',
    )
    await user.type(within(editor).getByRole('textbox', { name: /^Identifier/ }), 'GENE:2')
    await user.click(within(editor).getByRole('button', { name: 'Save override' }))
    expect(within(editor).getByTestId('horizontal-grid-override-error')).toHaveTextContent(
      'Enter both the identifier and the name for a curator override.',
    )
    expect(autosave.submitEnvelopeEdit).not.toHaveBeenCalled()
    await user.type(within(editor).getByRole('textbox', { name: /^Name/ }), 'abc-2')
    await user.clear(within(editor).getByRole('textbox', { name: /^Taxon/ }))
    await user.type(within(editor).getByRole('textbox', { name: /^Taxon/ }), 'NCBITaxon:7227')
    await user.click(within(editor).getByRole('button', { name: 'Save override' }))

    // Autosave sends it at the envelope's latest revision.
    expect(autosave.submitEnvelopeEdit).toHaveBeenCalledWith(candidate.candidate_id, {
      fieldPath: 'subject.curie',
      operation: 'replace_identity',
      // Only identity keys are sent: paper wording, state and the proposal stay as they are.
      before: { curie: null, name: null, taxon: 'NCBITaxon:6239' },
      value: { curie: 'GENE:2', name: 'abc-2', taxon: 'NCBITaxon:7227' },
    })
    await waitFor(() => expect(screen.queryByRole('dialog', { name: /curator override/ })).not.toBeInTheDocument())
  })

  it('vouches for an unresolved legacy identity as it stands', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave()
    const candidate = buildCandidate()
    const legacy: DomainEnvelopeReviewResolvedValue = {
      ...UNRESOLVED_SUBJECT,
      mention: 'abc-1 (GENE:1) (legacy, unverified)',
      lookup_outcome: 'legacy_unverified',
      lookup_result: 'Legacy, unverified',
      stored_identity: { curie: 'GENE:1', name: 'abc-1', taxon: null },
    }
    const model = overrideModel(candidate, [legacy], 'UNRESOLVED')

    renderGrid({ autosave, model, workspace: buildWorkspace(candidate) })
    await user.click(screen.getByRole('button', { name: /^Edit Subject ID: UNRESOLVED/ }))
    const editor = screen.getByRole('dialog', { name: 'Set Subject ID by curator override' })
    expect(within(editor).queryByRole('button', { name: 'Save override' })).not.toBeInTheDocument()
    await user.click(within(editor).getByRole('button', { name: 'Accept this identity' }))

    expect(autosave.submitEnvelopeEdit).toHaveBeenCalledWith(candidate.candidate_id, {
      fieldPath: 'subject.curie',
      operation: 'replace_identity',
      before: { curie: 'GENE:1', name: 'abc-1', taxon: null },
      value: { curie: 'GENE:1', name: 'abc-1', taxon: null },
    })
  })

  it('has nothing to save for a resolved value left as it is', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave()
    const candidate = buildCandidate()
    const matched: DomainEnvelopeReviewResolvedValue = {
      ...UNRESOLVED_SUBJECT,
      display_text: 'abc-1 (GENE:1)',
      resolution_state: 'resolved',
      lookup_outcome: 'matched',
      lookup_result: 'Matched',
      stored_identity: { curie: 'GENE:1', name: 'abc-1', taxon: 'NCBITaxon:6239' },
    }
    const model = overrideModel(candidate, [matched], 'GENE:1')

    renderGrid({ autosave, model, workspace: buildWorkspace(candidate) })
    await user.click(screen.getByRole('button', { name: /^Edit Subject ID: GENE:1/ }))
    const editor = screen.getByRole('dialog', { name: 'Set Subject ID by curator override' })
    expect(within(editor).getByRole('button', { name: 'Save override' })).toBeDisabled()
    expect(within(editor).queryByRole('button', { name: 'Accept this identity' })).not.toBeInTheDocument()

    await user.clear(within(editor).getByRole('textbox', { name: /^Name/ }))
    await user.type(within(editor).getByRole('textbox', { name: /^Name/ }), 'abc-2')
    expect(within(editor).getByRole('button', { name: 'Save override' })).toBeEnabled()
  })

  it('keeps the editor open with the backend\'s words when it refuses the override', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave({
      submitEnvelopeEdit: vi.fn().mockRejectedValue(new Error('Enter the name for a curator override.')),
    })
    const candidate = buildCandidate()
    const model = overrideModel(candidate, [UNRESOLVED_SUBJECT], 'UNRESOLVED')

    renderGrid({ autosave, model, workspace: buildWorkspace(candidate) })
    await user.click(screen.getByRole('button', { name: /^Edit Subject ID: UNRESOLVED/ }))
    const editor = screen.getByRole('dialog', { name: 'Set Subject ID by curator override' })
    await user.type(within(editor).getByRole('textbox', { name: /^Identifier/ }), 'GENE:2')
    await user.type(within(editor).getByRole('textbox', { name: /^Name/ }), 'abc-2')
    await user.click(within(editor).getByRole('button', { name: 'Save override' }))

    expect(await within(editor).findByTestId('horizontal-grid-override-error')).toHaveTextContent(
      'Enter the name for a curator override.',
    )
    expect(within(editor).getByRole('textbox', { name: /^Identifier/ })).toHaveValue('GENE:2')
    expect(within(editor).getByRole('textbox', { name: /^Name/ })).toHaveValue('abc-2')
  })

  it('overrides one element of a list cell, picked in the editor', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave()
    const candidate = buildCandidate()
    const codes = ['IMP', 'IGI'].map((mention, index): DomainEnvelopeReviewResolvedValue => ({
      ...UNRESOLVED_SUBJECT,
      value_path: `evidence_codes[${index}]`,
      mention,
      identity_field_paths: [`evidence_codes[${index}].curie`],
      id_key: 'curie',
      label_key: null,
      validated_keys: [],
      stored_identity: { curie: null },
    }))
    const model = overrideModel(candidate, codes, 'UNRESOLVED | UNRESOLVED', 'evidence_codes')

    renderGrid({ autosave, model, workspace: buildWorkspace(candidate) })
    await user.click(screen.getByRole('button', { name: /^Edit Subject ID: UNRESOLVED/ }))
    const editor = screen.getByRole('dialog', { name: 'Set Subject ID by curator override' })
    await user.click(within(editor).getByRole('combobox', { name: 'Value to override' }))
    // Each element is named by its own list position and labels its paper wording.
    expect(screen.getByRole('option', { name: 'Evidence code 1: "IMP" (paper wording), Not found' }))
      .toBeInTheDocument()
    await user.click(screen.getByRole('option', { name: 'Evidence code 2: "IGI" (paper wording), Not found' }))
    await user.type(within(editor).getByRole('textbox', { name: /^Identifier/ }), 'ECO:0000316')
    await user.click(within(editor).getByRole('button', { name: 'Save override' }))

    expect(autosave.submitEnvelopeEdit).toHaveBeenCalledWith(candidate.candidate_id, {
      fieldPath: 'evidence_codes[1].curie',
      operation: 'replace_identity',
      before: { curie: null },
      value: { curie: 'ECO:0000316' },
    })
  })

  it('removes one element of a list after the curator confirms it', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave()
    const candidate = buildCandidate()
    const stored = { mention: 'IGI', curie: null, resolution_state: 'unresolved', lookup_outcome: 'not_found' }
    const element: DomainEnvelopeReviewResolvedValue = {
      ...UNRESOLVED_SUBJECT,
      value_path: 'evidence_codes[0]',
      mention: 'IGI',
      identity_field_paths: ['evidence_codes[0].curie'],
      label_key: null,
      validated_keys: [],
      stored_identity: { curie: null },
      stored_value: stored,
    }
    const model = overrideModel(candidate, [element], 'UNRESOLVED', 'evidence_codes')

    renderGrid({ autosave, model, workspace: buildWorkspace(candidate) })
    await user.click(screen.getByRole('button', { name: /^Edit Subject ID: UNRESOLVED/ }))
    const editor = screen.getByRole('dialog', { name: 'Set Subject ID by curator override' })
    await user.click(within(editor).getByRole('button', { name: 'Remove from the list' }))
    expect(autosave.submitEnvelopeEdit).not.toHaveBeenCalled()
    await user.click(within(editor).getByRole('button', { name: 'Confirm removal from the list' }))

    expect(autosave.submitEnvelopeEdit).toHaveBeenCalledWith(candidate.candidate_id, {
      fieldPath: 'evidence_codes[0]',
      operation: 'remove',
      before: stored,
      value: null,
    })
  })

  it('shows who made an override by name, and removes it with one clearing edit', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave()
    const candidate = buildCandidate()
    const model = overrideModel(candidate, [OVERRIDDEN_SUBJECT], 'GENE:2')

    renderGrid({ autosave, model, workspace: buildWorkspace(candidate) })
    const button = screen.getByTestId(`horizontal-grid-field-${candidate.draft.fields[0].field_key}`)
    expect(within(button.parentElement!).getByText('Curator override', { selector: '[data-slot="field-override-badge"]' }))
      .toBeInTheDocument()
    expect(button).toHaveAccessibleName(/^Select Subject ID for subject\.curie: GENE:2, curator override\. Curator validated\.$/)
    expect(button).toHaveAccessibleDescription(/Curator override by Pat Curator on 2026-09-23 20:00 UTC/)
    expect(screen.queryByText(/6b1f0c2e-sub/)).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', {
      name: /^Show evidence and validation details for Subject ID: GENE:2/,
    }))
    const details = screen.getByRole('dialog', { name: /Subject ID:/ })
    await user.click(within(details).getByRole('tab', { name: 'Validation & Edit' }))
    expect(within(details).getByTestId('horizontal-grid-resolution-details')).toHaveTextContent(
      'Curator override by Pat Curator on 2026-09-23 20:00 UTC',
    )
    expect(within(details).getByTestId('horizontal-grid-current-status')).toHaveTextContent(
      'Curator validated',
    )

    await user.click(screen.getByRole('button', {
      name: /^Remove curator override for Subject ID: GENE:2 .*The value returns to unresolved\.$/,
    }))
    expect(autosave.submitEnvelopeEdit).toHaveBeenCalledWith(candidate.candidate_id, {
      fieldPath: 'subject.curie',
      operation: 'replace_identity',
      before: { curie: 'GENE:2', name: 'abc-2', taxon: 'NCBITaxon:6239' },
      // Every identity key cleared in one edit, validated keys included.
      value: { curie: null, name: null, taxon: null },
    })
  })

  it('overrides a saved profile attribute value with one whole-value replace', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave({
      submitEnvelopeEdit: vi.fn().mockRejectedValue(new Error("field_path 'attributes.gene' is protected")),
    })
    const candidate = buildCandidate()
    const stored = { mention: 'abc-1', curie: null, name: null, resolution_state: 'unresolved', lookup_outcome: 'not_found' }
    const profileValue: DomainEnvelopeReviewResolvedValue = {
      ...UNRESOLVED_SUBJECT,
      value_path: 'attributes.gene',
      identity_field_paths: ['attributes.gene.curie', 'attributes.gene.name'],
      validated_keys: [],
      stored_identity: { curie: null, name: null },
      stored_value: stored,
    }
    const model = overrideModel(candidate, [profileValue], 'UNRESOLVED', 'attributes.gene.curie')

    renderGrid({ autosave, model, workspace: buildWorkspace(candidate) })
    await user.click(screen.getByRole('button', { name: /^Edit Subject ID: UNRESOLVED/ }))
    const editor = screen.getByRole('dialog', { name: 'Set Subject ID by curator override' })
    await user.type(within(editor).getByRole('textbox', { name: /^Identifier/ }), 'GENE:2')
    await user.type(within(editor).getByRole('textbox', { name: /^Name/ }), 'abc-2')
    await user.click(within(editor).getByRole('button', { name: 'Save override' }))

    expect(autosave.submitEnvelopeEdit).toHaveBeenCalledWith(candidate.candidate_id, {
      fieldPath: 'attributes.gene',
      operation: 'replace',
      before: stored,
      value: { ...stored, curie: 'GENE:2', name: 'abc-2' },
    })
    // A protected value field's rejection shows inline like the others.
    expect(await within(editor).findByTestId('horizontal-grid-override-error')).toHaveTextContent(
      "field_path 'attributes.gene' is protected",
    )
  })

  it('overrides a value that is the object itself with its bare identity field', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave()
    const candidate = buildCandidate()
    const rootValue: DomainEnvelopeReviewResolvedValue = {
      ...UNRESOLVED_SUBJECT,
      value_path: '',
      identity_field_paths: ['primary_external_id', 'gene_symbol', 'taxon'],
      id_key: 'primary_external_id',
      label_key: 'gene_symbol',
      stored_identity: { primary_external_id: null, gene_symbol: null, taxon: 'NCBITaxon:6239' },
    }
    const model = overrideModel(candidate, [rootValue], 'UNRESOLVED', 'gene_symbol')

    renderGrid({ autosave, model, workspace: buildWorkspace(candidate) })
    await user.click(screen.getByRole('button', { name: /^Edit Subject ID: UNRESOLVED/ }))
    const editor = screen.getByRole('dialog', { name: 'Set Subject ID by curator override' })
    await user.type(within(editor).getByRole('textbox', { name: /^Identifier/ }), 'GENE:2')
    await user.type(within(editor).getByRole('textbox', { name: /^Name/ }), 'abc-2')
    await user.click(within(editor).getByRole('button', { name: 'Save override' }))

    expect(autosave.submitEnvelopeEdit).toHaveBeenCalledWith(candidate.candidate_id, {
      fieldPath: 'primary_external_id',
      operation: 'replace_identity',
      before: { primary_external_id: null, gene_symbol: null, taxon: 'NCBITaxon:6239' },
      value: { primary_external_id: 'GENE:2', gene_symbol: 'abc-2', taxon: 'NCBITaxon:6239' },
    })
  })

  it('keeps a value\'s own leaves read-only in the grid', () => {
    const candidate = buildCandidate()
    const leafField = candidate.draft.fields[0]
    leafField.label = 'Lookup result'
    leafField.read_only = false
    leafField.metadata = { source_field_path: 'site.lookup_outcome' }

    const model = buildModel({ authorsEvidence: [] })
    model.columns[1].fieldPath = 'site.lookup_outcome'
    model.columns[1].label = 'Lookup result'
    const leafCell = model.rows[0].cells[0]
    leafCell.fieldPath = 'site.lookup_outcome'
    leafCell.readOnly = true

    renderGrid({ model, workspace: buildWorkspace(candidate) })
    expect(screen.getByRole('button', { name: /^Edit unavailable for Lookup result: .*Read-only field\.$/ }))
      .toBeDisabled()
  })

  it('attributes a waived comparison to curator override rather than validator resolution', async () => {
    const user = userEvent.setup()
    const candidate = buildCandidate()
    const symbolField = candidate.draft.fields[0]
    symbolField.label = 'Symbol'
    symbolField.value = 'curator-symbol'
    symbolField.metadata = { source_field_path: 'symbol' }

    const waivedSummary = {
      ...resolvedSummary(),
      field_path: 'symbol',
      status: 'waived' as const,
      messages: ['Accepted by curator override.'],
    }
    const model = buildModel({
      authorsEvidence: [],
      authorsValidation: validationProjection([waivedSummary]),
    })
    model.columns[1].fieldPath = 'symbol'
    model.columns[1].label = 'Symbol'
    const symbolCell = model.rows[0].cells[0]
    symbolCell.fieldPath = 'symbol'
    symbolCell.value = 'curator-symbol'
    symbolCell.displayText = 'curator-symbol'
    symbolCell.state = 'resolved'
    symbolCell.extractorComparison = {
      fieldKey: 'proposed_symbol',
      fieldPath: 'proposed_symbol',
      label: 'Proposed symbol',
      value: 'extracted-symbol',
      outcome: 'overridden',
    }

    renderGrid({ model, workspace: buildWorkspace(candidate) })
    expect(screen.getByRole('button', { name: /^Select Symbol for symbol:/ })).toHaveAccessibleName(
      /Curator validated\.$/,
    )
    await user.click(screen.getByRole('button', {
      name: /^Show evidence and validation details for Symbol:/,
    }))

    const details = screen.getByRole('dialog', { name: /Symbol:/ })
    await user.click(within(details).getByRole('tab', { name: 'Validation & Edit' }))
    expect(within(details).getByTestId('horizontal-grid-current-status')).toHaveTextContent(
      'Curator validated',
    )
    const comparison = within(details).getByTestId('horizontal-grid-extractor-comparison')
    expect(within(comparison).getAllByText('Curator override')).toHaveLength(2)
    expect(within(comparison).getByText('extracted-symbol')).toBeInTheDocument()
    expect(within(comparison).getByText('curator-symbol')).toBeInTheDocument()
    expect(within(comparison).getByText(
      'The canonical value was accepted by curator override; it was not resolved by the validator.',
    )).toBeInTheDocument()
    expect(within(details).queryByText('Symbol resolved to curator-symbol.')).not.toBeInTheDocument()
  })

  it('does not attribute a stale resolved projection to the validator', async () => {
    const user = userEvent.setup()
    const candidate = buildCandidate()
    const symbolField = candidate.draft.fields[0]
    symbolField.label = 'Symbol'
    symbolField.value = 'edited-symbol'
    symbolField.stale_validation = true
    symbolField.metadata = { source_field_path: 'symbol' }

    const resolved = {
      ...resolvedSummary(),
      field_path: 'symbol',
    }
    const model = buildModel({
      authorsEvidence: [],
      authorsValidation: validationProjection([resolved]),
    })
    model.columns[1].fieldPath = 'symbol'
    model.columns[1].label = 'Symbol'
    const symbolCell = model.rows[0].cells[0]
    symbolCell.fieldPath = 'symbol'
    symbolCell.value = 'edited-symbol'
    symbolCell.displayText = 'UNRESOLVED'
    symbolCell.staleValidation = true
    symbolCell.state = 'ai-unconfirmed'
    symbolCell.extractorComparison = {
      fieldKey: 'proposed_symbol',
      fieldPath: 'proposed_symbol',
      label: 'Proposed symbol',
      value: 'extracted-symbol',
      outcome: 'unresolved',
    }

    renderGrid({ model, workspace: buildWorkspace(candidate) })
    await user.click(screen.getByRole('button', {
      name: /^Show evidence and validation details for Symbol:/,
    }))

    const details = screen.getByRole('dialog', { name: /Symbol:/ })
    await user.click(within(details).getByRole('tab', { name: 'Validation & Edit' }))
    expect(within(details).getByLabelText('Canonical value not resolved')).toBeInTheDocument()
    expect(within(details).queryByText('Symbol resolved to edited-symbol.')).not.toBeInTheDocument()
    expect(within(details).getByText('Not resolved')).toBeInTheDocument()
  })

  it('shows validation-only details and reserves warning/error symbols for field state', async () => {
    const user = userEvent.setup()
    const model = buildModel({ authorsEvidence: [] })
    model.rows[0].cells[0].state = 'needs-review'
    renderGrid({ mode: 'light', model })

    expect(screen.getByRole('img', { name: 'Needs review' })).toHaveTextContent('!')
    expect(screen.getByRole('img', { name: 'Not validated' })).toHaveTextContent('×')

    await user.click(screen.getByRole('button', {
      name: /^Show evidence and validation details for Authors:/,
    }))
    const details = screen.getByRole('dialog', { name: /Authors:/ })
    expect(within(details).getByText('Field-specific evidence')).toBeInTheDocument()
    expect(within(details).getByText(
      'No field-specific evidence was recorded for this field.',
    )).toBeInTheDocument()
    await user.click(within(details).getByRole('tab', { name: 'Validation & Edit' }))
    expect(within(details).getByLabelText('Current status: Needs review')).toBeInTheDocument()
    expect(within(details).getByTestId('horizontal-grid-current-status')).toHaveStyle({
      color: '#8a5b0d',
    })
  })

  it('opens the Inspector Drawer on Validation & Edit when Revalidate record is clicked from Row actions', async () => {
    const user = userEvent.setup()
    const model = buildModel({
      authorsValidation: validationProjection([resolvedSummary()]),
    })
    model.rows[0]!.cells[1]!.state = 'resolved'
    renderGrid({ model })

    await user.click(screen.getByRole('button', { name: 'Row actions' }))
    await user.click(screen.getByRole('menuitem', { name: 'Revalidate record' }))

    const details = screen.getByRole('dialog', { name: 'Reference one' })
    expect(within(details).getByRole('tab', { name: 'Validation & Edit' })).toHaveAttribute(
      'aria-selected',
      'true',
    )
    expect(within(details).getByTestId('horizontal-grid-current-status')).toHaveTextContent(
      'Agent Validated',
    )

    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('opens the row overflow menu and removes a retirable record with a required reason', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave()
    const onReviewChanged = vi.fn().mockResolvedValue(undefined)
    serviceMocks.retireRecord.mockResolvedValue({ retired: true, publication: { ready: true } })

    const workspace: CurationWorkspace = {
      ...buildWorkspace(),
      retirable_records: [{
        envelope_id: 'envelope-1',
        object_id: 'object-1',
        target_id: 'target-1',
        version: 4,
        review: 'pending',
      }],
    }
    renderGrid({ autosave, onReviewChanged, workspace })

    await user.click(screen.getByRole('button', { name: 'Row actions' }))
    await user.click(screen.getByRole('menuitem', { name: 'Remove record...' }))

    const dialog = screen.getByRole('dialog', { name: 'Remove record' })
    const confirmButton = within(dialog).getByRole('button', { name: 'Remove record' })
    expect(confirmButton).toBeDisabled()

    await user.type(
      within(dialog).getByLabelText(/Reason for removing/i),
      'Background allele mentioned in discussion',
    )
    expect(confirmButton).toBeEnabled()
    await user.click(confirmButton)

    await waitFor(() => expect(onReviewChanged).toHaveBeenCalledOnce())
    expect(autosave.flush).toHaveBeenCalledOnce()
    expect(serviceMocks.retireRecord).toHaveBeenCalledWith(
      'envelope-1',
      'target-1',
      4,
      'Background allele mentioned in discussion',
      expect.any(String),
    )
  })

  it('omits Remove record from the row menu when a record has no retirable history entry', async () => {
    const user = userEvent.setup()
    renderGrid({ workspace: buildWorkspace() })
    await user.click(screen.getByRole('button', { name: 'Row actions' }))
    expect(screen.queryByRole('menuitem', { name: 'Remove record...' })).not.toBeInTheDocument()
  })

  it('disambiguates retirable records whose envelope_id and object_id collide when joined with colons', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave()
    const onReviewChanged = vi.fn().mockResolvedValue(undefined)
    serviceMocks.retireRecord.mockResolvedValue({ retired: true, publication: { ready: true } })

    const firstCandidate = buildCandidate()
    firstCandidate.candidate_id = 'candidate-1'
    firstCandidate.projection_ref = { envelope_id: 'a:b', object_id: 'c', envelope_revision: 1 }

    const secondCandidate = buildCandidate()
    secondCandidate.candidate_id = 'candidate-2'
    secondCandidate.display_label = 'Reference two'
    secondCandidate.projection_ref = { envelope_id: 'a', object_id: 'b:c', envelope_revision: 1 }

    const baseModel = buildModel()
    const rowOne = {
      ...baseModel.rows[0],
      candidateId: 'candidate-1',
      contextCell: {
        ...baseModel.rows[0].contextCell,
        value: {
          ...baseModel.rows[0].contextCell.value,
          candidateId: 'candidate-1',
          envelopeId: 'a:b',
          objectId: 'c',
          identityLabel: 'Record Alpha',
        },
      },
    }
    const rowTwo = {
      ...baseModel.rows[0],
      candidateId: 'candidate-2',
      contextCell: {
        ...baseModel.rows[0].contextCell,
        value: {
          ...baseModel.rows[0].contextCell.value,
          candidateId: 'candidate-2',
          envelopeId: 'a',
          objectId: 'b:c',
          identityLabel: 'Record Beta',
        },
      },
    }
    const twoRowModel: HorizontalGridModel = {
      columns: baseModel.columns,
      rows: [rowOne, rowTwo],
    }

    const baseWorkspace = buildWorkspace(firstCandidate)
    const workspace: CurationWorkspace = {
      ...baseWorkspace,
      candidates: [firstCandidate, secondCandidate],
      retirable_records: [
        { envelope_id: 'a:b', object_id: 'c', target_id: 'target-alpha', version: 2, review: 'pending' },
        { envelope_id: 'a', object_id: 'b:c', target_id: 'target-beta', version: 7, review: 'pending' },
      ],
    }

    renderGrid({ autosave, model: twoRowModel, onReviewChanged, workspace })

    const betaRow = screen.getByRole('row', { name: /Record Beta/i })
    const betaMenuButton = within(betaRow).getByRole('button', { name: 'Row actions' })
    expect(betaMenuButton).not.toHaveAttribute('aria-expanded', 'true')
    await user.click(betaMenuButton)
    expect(betaMenuButton).toHaveAttribute('aria-expanded', 'true')
    await user.click(screen.getByRole('menuitem', { name: 'Remove record...' }))

    const dialog = screen.getByRole('dialog', { name: 'Remove record' })
    expect(within(dialog).getByText('Record Beta')).toBeInTheDocument()
    await user.type(within(dialog).getByLabelText(/Reason for removing/i), 'Exclude beta')
    await user.click(within(dialog).getByRole('button', { name: 'Remove record' }))

    await waitFor(() => expect(onReviewChanged).toHaveBeenCalledOnce())
    expect(serviceMocks.retireRecord).toHaveBeenCalledWith(
      'a',
      'target-beta',
      7,
      'Exclude beta',
      expect.any(String),
    )
  })

  it('auto-closes RemoveRecordDialog when the target disappears from retirable_records after refresh', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave()
    serviceMocks.retireRecord.mockRejectedValueOnce(new Error('Record version changed'))

    const workspace: CurationWorkspace = {
      ...buildWorkspace(),
      retirable_records: [{
        envelope_id: 'envelope-1',
        object_id: 'object-1',
        target_id: 'target-1',
        version: 4,
        review: 'pending',
      }],
    }

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const model = buildModel()

    function Harness() {
      const [currentWorkspace, setCurrentWorkspace] = useState(workspace)
      return (
        <QueryClientProvider client={queryClient}>
          <ThemeProvider theme={theme}>
            <CurationWorkspaceProvider
              value={{
                workspace: currentWorkspace,
                setWorkspace: setCurrentWorkspace,
                session: currentWorkspace.session,
                candidates: currentWorkspace.candidates,
                activeCandidateId: null,
                activeCandidate: null,
                setActiveCandidate: vi.fn(),
                autosave,
              }}
            >
              <InteractiveHorizontalCurationGrid
                model={model}
                onReviewChanged={async () => {
                  setCurrentWorkspace((prev) => ({ ...prev, retirable_records: [] }))
                }}
              />
            </CurationWorkspaceProvider>
          </ThemeProvider>
        </QueryClientProvider>
      )
    }

    render(<Harness />)

    await user.click(screen.getByRole('button', { name: 'Row actions' }))
    await user.click(screen.getByRole('menuitem', { name: 'Remove record...' }))

    const dialog = screen.getByRole('dialog', { name: 'Remove record' })
    await user.type(within(dialog).getByLabelText(/Reason for removing/i), 'Out of scope')
    await user.click(within(dialog).getByRole('button', { name: 'Remove record' }))

    expect(await screen.findByText('Record version changed')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Refresh' }))

    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Remove record' })).not.toBeInTheDocument()
    })
  })

  it('opens details for an omitted-field evidence anchor without a PDF locator without dispatching navigation', async () => {
    const user = userEvent.setup()
    const navigateEvidence = vi.fn()
    const unsubscribe = onPDFViewerNavigateEvidence(navigateEvidence)
    const omittedAnchor = unresolvedEvidenceProjection('omitted-field-anchor', 'attributes.widget_type')
    const model = buildModel({
      objectEvidence: [omittedAnchor],
    })

    renderGrid({ model })

    const trigger = screen.getByRole('button', {
      name: 'Show field evidence (attributes.widget_type) 1 for Reference one',
    })
    expect(trigger).toBeEnabled()

    await user.click(trigger)

    expect(screen.getByRole('dialog')).toHaveTextContent(
      'No quoted passage is available for this evidence anchor.',
    )
    expect(navigateEvidence).not.toHaveBeenCalled()
    unsubscribe()
  })

  it('shows nested finding messages in the cell details popover for a returning Needs attention column', async () => {
    const user = userEvent.setup()
    const nestedSummary: DomainEnvelopeValidationSummaryProjection = {
      ...resolvedSummary(),
      summary_id: 'summary-nested-1',
      field_path: 'citation.authors[0].name',
      status: 'unresolved',
      highest_severity: 'warning',
      finding_count: 1,
      open_finding_count: 1,
      messages: ['Author entry 1 could not be verified'],
      findings: [
        {
          finding_id: 'finding-nested-author',
          envelope_id: 'envelope-1',
          object_id: 'object-1',
          object_type: 'Reference',
          field_path: 'citation.authors[0].name',
          envelope_revision: 3,
          severity: 'warning',
          finding_status: 'open',
          summary_status: 'unresolved',
          code: 'lookup_not_found',
          message: 'Author entry 1 could not be verified',
          details: {},
        },
      ],
    }
    const candidate = buildCandidate({ validation_summary_projections: [nestedSummary] })
    const model = buildHorizontalGridModel({
      candidates: [candidate],
      envelopeReviewRows: [
        {
          candidate,
          projectionRef: candidate.projection_ref!,
          reviewRow: {
            envelope_id: 'envelope-1',
            object_id: 'object-1',
            envelope_revision: 3,
            domain_pack_id: 'fixture.pack',
            domain_pack_version: '1.0.0',
            object_type: 'Reference',
            object_role: 'curatable_unit',
            status: 'draft',
            validation_state: 'unresolved',
            projection_type: 'workspace_review_row',
            projection_key: 'object-1',
            display_label: 'Reference one',
            secondary_label: null,
            summary_fields: [],
            schema_provider: null,
            schema_ref: {},
            object_model_ref: {},
            model_field_ref: {},
            metadata: {},
          },
          evidenceAnchors: [],
          validationSummaries: [nestedSummary],
        },
      ],
      workspaceLayout: { columns: ['identifiers.pmid'] },
    })

    renderGrid({ model, workspace: buildWorkspace(candidate) })

    const authorsHeader = screen
      .getAllByRole('columnheader')
      .find((header) => header.getAttribute('data-column-key') === 'field:citation.authors')
    expect(authorsHeader).toHaveAttribute('data-needs-attention', 'true')
    expect(within(authorsHeader!).getByText('Needs attention')).toBeInTheDocument()

    await user.click(
      screen.getByRole('button', { name: /^Show evidence and validation details for Authors:/ }),
    )
    const details = screen.getByRole('dialog', { name: /Authors:/ })
    await user.click(within(details).getByRole('tab', { name: 'Validation & Edit' }))
    expect(details).toHaveTextContent('Author entry 1 could not be verified')
  })

  it('keeps RejectReasonDialog open with typed reason intact when rejection fails', async () => {
    const user = userEvent.setup()
    const onRejectCandidate = vi.fn().mockResolvedValue(false)
    renderGrid({
      canAcceptCandidate: () => true,
      onAcceptCandidate: vi.fn(),
      onRejectCandidate,
    })

    await user.click(screen.getByRole('button', { name: 'Reject record' }))
    const dialog = screen.getByRole('dialog', { name: 'Reject candidate?' })
    const reasonField = within(dialog).getByLabelText(/Reason \(optional\)/i)
    await user.type(reasonField, 'Important curator audit reason')
    await user.click(within(dialog).getByRole('button', { name: 'Reject' }))

    expect(onRejectCandidate).toHaveBeenCalledWith('candidate-1', 'Important curator audit reason')
    expect(screen.getByRole('dialog', { name: 'Reject candidate?' })).toBeInTheDocument()
    expect(within(dialog).getByLabelText(/Reason \(optional\)/i)).toHaveValue('Important curator audit reason')
    expect(within(dialog).getByRole('alert')).toBeInTheDocument()
  })

  it('opens CVOptionPickerDialog for server-declared CV picker cells and submits candidate_key replace_identity', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave()
    const candidate = buildCandidate()
    const relationResolved: DomainEnvelopeReviewResolvedValue = {
      ...UNRESOLVED_SUBJECT,
      value_path: 'disease_relation',
      mention: 'implicated in',
      display_text: 'UNRESOLVED',
      primary_label: null,
      identifier_text: null,
      resolution_state: 'unresolved',
      lookup_outcome: 'not_found',
      lookup_result: 'Not found',
      identity_field_paths: ['disease_relation.name'],
      id_key: 'id',
      label_key: 'name',
      validated_keys: ['vocabulary', 'id'],
      stored_identity: { name: null, vocabulary: null, id: null },
      overridable: false,
    }
    const relationCandidate: CurationCandidate = {
      ...candidate,
      adapter_key: 'disease',
      projection_ref: {
        envelope_id: 'env-1',
        envelope_revision: 3,
        object_id: 'obj-1',
      },
      draft: {
        ...candidate.draft,
        fields: [
          {
            ...candidate.draft.fields[0]!,
            field_key: 'disease_relation.name',
            label: 'Disease relation',
            value: null,
            metadata: { source_field_path: 'disease_relation.name' },
          },
          {
            ...candidate.draft.fields[0]!,
            field_key: 'disease_annotation_subject.subject_type',
            label: 'Subject type',
            value: 'gene',
            metadata: { source_field_path: 'disease_annotation_subject.subject_type' },
          },
        ],
      },
    }
    const model: HorizontalGridModel = {
      columns: [
        { key: HORIZONTAL_GRID_CONTEXT_COLUMN_KEY, fieldPath: null, label: 'Record', kind: 'context', order: 0, required: false, readOnly: true, groupKey: null, groupLabel: null },
        { key: 'field:disease_relation.name', fieldPath: 'disease_relation.name', label: 'Disease relation', kind: 'field', order: 1, required: true, readOnly: false, groupKey: 'disease', groupLabel: 'Disease' },
      ],
      rows: [
        {
          candidateId: relationCandidate.candidate_id,
          contextCell: {
            columnKey: HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
            value: {
              candidateId: relationCandidate.candidate_id,
              objectId: 'obj-1',
              envelopeId: 'env-1',
              envelopeRevision: 3,
              objectType: 'DiseaseAnnotation',
              objectRole: 'curatable_unit',
              identityLabel: 'pax2a',
              secondaryLabel: null,
              candidateStatus: 'pending',
              candidateSource: 'extracted',
              candidateMetadata: {},
              summaryFields: null,
              reviewRowMetadata: null,
              rationale: null,
            },
            evidence: [],
            validation: { summaries: [], statuses: [], summaryCount: 0, findingCount: 0, openFindingCount: 0 },
          },
          cells: [
            {
              columnKey: 'field:disease_relation.name',
              fieldKey: 'disease_relation.name',
              fieldPath: 'disease_relation.name',
              hasField: true,
              value: null,
              displayText: 'UNRESOLVED',
              displayPairs: [],
              resolution: { display_text: 'UNRESOLVED', values: [relationResolved] },
              resolutionDetails: [relationResolved],
              resolutionLinesId: null,
              resolutionDescribedBy: [],
              curatorOverride: false,
              overrideDisagreements: [],
              overrideTargets: [],
              cvPickerPaths: ['disease_relation'],
              required: true,
              readOnly: false,
              staleValidation: false,
              state: 'needs-review',
              fieldValidation: null,
              evidence: [],
              validation: { summaries: [], statuses: [], summaryCount: 0, findingCount: 0, openFindingCount: 0 },
              extractorComparison: null,
            },
          ],
          evidence: [],
          validation: { summaries: [], statuses: [], summaryCount: 0, findingCount: 0, openFindingCount: 0 },
          unmappedEvidence: [],
          unmappedValidation: { summaries: [], statuses: [], summaryCount: 0, findingCount: 0, openFindingCount: 0 },
        },
      ],
    }

    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          envelope_revision: 3,
          scope_label: 'Allowed relations for gene rows',
          option_presentation: {
            description_field: 'description',
            search_fields: ['term_name'],
            subtitle_field: 'vocabulary',
            subtitle_prefix: 'Allowed values',
          },
          options: [
            {
              candidate_key: 'cand-key-implicated',
              label: 'is_implicated_in',
              details: { term_name: 'is_implicated_in', vocabulary: 'Disease Relation', internal_id: 42 },
            },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    )
    vi.stubGlobal('fetch', fetchMock)

    try {
      renderGrid({ autosave, model, workspace: buildWorkspace(relationCandidate) })

      await user.click(screen.getByRole('button', { name: /^Edit Disease relation: UNRESOLVED/ }))
      const picker = await screen.findByTestId('cv-option-picker-dialog')
      await waitFor(() => {
        expect(within(picker).getByTestId('picker-scope-subtitle')).toHaveTextContent(
          'Allowed relations for gene rows',
        )
      })
      await user.click(within(picker).getByRole('radio', { name: /is_implicated_in/i }))
      await user.click(within(picker).getByRole('button', { name: 'Save' }))

      expect(autosave.submitEnvelopeEdit).toHaveBeenCalledWith(relationCandidate.candidate_id, {
        fieldPath: 'disease_relation',
        operation: 'replace_identity',
        candidateKey: 'cand-key-implicated',
        expectedRevision: 3,
      })
      await waitFor(() => {
        expect(screen.queryByTestId('cv-option-picker-dialog')).not.toBeInTheDocument()
      })

      // Opening from the Inspector Drawer ("Validation & Edit" -> "Edit / override field") also routes to CVOptionPickerDialog
      await user.click(
        screen.getByRole('button', { name: /^Show evidence and validation details for Disease relation:/ }),
      )
      const inspector = screen.getByRole('dialog', { name: /Disease relation:/ })
      await user.click(within(inspector).getByRole('tab', { name: 'Validation & Edit' }))
      await user.click(within(inspector).getByRole('button', { name: 'Edit / override field' }))
      expect(await screen.findByTestId('cv-option-picker-dialog')).toBeInTheDocument()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('does not infer Alliance CV presentation or disease scope subtitle from adapter_key when the response omits them', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave()
    const baseCandidate = buildCandidate()
    const thirdPartyDiseaseCandidate: CurationCandidate = {
      ...baseCandidate,
      adapter_key: 'disease',
      projection_ref: {
        envelope_id: 'env-third-party-disease',
        envelope_revision: 2,
        object_id: 'obj-disease-1',
      },
      draft: {
        ...baseCandidate.draft,
        fields: [
          {
            ...baseCandidate.draft.fields[0]!,
            field_key: 'disease_relation.name',
            label: 'Disease relation',
            value: null,
            metadata: { source_field_path: 'disease_relation.name' },
          },
          {
            ...baseCandidate.draft.fields[0]!,
            field_key: 'disease_annotation_subject.subject_type',
            label: 'Subject type',
            value: 'gene',
            metadata: { source_field_path: 'disease_annotation_subject.subject_type' },
          },
        ],
      },
    }
    const resolved: DomainEnvelopeReviewResolvedValue = {
      ...UNRESOLVED_SUBJECT,
      value_path: 'disease_relation',
      mention: 'supplier',
      display_text: 'UNRESOLVED',
      primary_label: null,
      identifier_text: null,
      resolution_state: 'unresolved',
      lookup_outcome: 'not_found',
      lookup_result: 'Not found',
      identity_field_paths: ['disease_relation.name'],
      id_key: 'id',
      label_key: 'name',
      validated_keys: ['id'],
      stored_identity: { name: null, id: null },
      overridable: false,
    }
    const model: HorizontalGridModel = {
      columns: [
        { key: HORIZONTAL_GRID_CONTEXT_COLUMN_KEY, fieldPath: null, label: 'Record', kind: 'context', order: 0, required: false, readOnly: true, groupKey: null, groupLabel: null },
        { key: 'field:disease_relation.name', fieldPath: 'disease_relation.name', label: 'Disease relation', kind: 'field', order: 1, required: true, readOnly: false, groupKey: 'disease', groupLabel: 'Disease' },
      ],
      rows: [
        {
          candidateId: thirdPartyDiseaseCandidate.candidate_id,
          contextCell: {
            columnKey: HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
            value: {
              candidateId: thirdPartyDiseaseCandidate.candidate_id,
              objectId: 'obj-disease-1',
              envelopeId: 'env-third-party-disease',
              envelopeRevision: 2,
              objectType: 'DiseaseAnnotation',
              objectRole: 'curatable_unit',
              identityLabel: 'abc-1',
              secondaryLabel: null,
              candidateStatus: 'pending',
              candidateSource: 'extracted',
              candidateMetadata: {},
              summaryFields: null,
              reviewRowMetadata: null,
              rationale: null,
            },
            evidence: [],
            validation: { summaries: [], statuses: [], summaryCount: 0, findingCount: 0, openFindingCount: 0 },
          },
          cells: [
            {
              columnKey: 'field:disease_relation.name',
              fieldKey: 'disease_relation.name',
              fieldPath: 'disease_relation.name',
              hasField: true,
              value: null,
              displayText: 'UNRESOLVED',
              displayPairs: [],
              resolution: { display_text: 'UNRESOLVED', values: [resolved] },
              resolutionDetails: [resolved],
              resolutionLinesId: null,
              resolutionDescribedBy: [],
              curatorOverride: false,
              overrideDisagreements: [],
              overrideTargets: [],
              cvPickerPaths: ['disease_relation'],
              required: true,
              readOnly: false,
              staleValidation: false,
              state: 'needs-review',
              fieldValidation: null,
              evidence: [],
              validation: { summaries: [], statuses: [], summaryCount: 0, findingCount: 0, openFindingCount: 0 },
              extractorComparison: null,
            },
          ],
          evidence: [],
          validation: { summaries: [], statuses: [], summaryCount: 0, findingCount: 0, openFindingCount: 0 },
          unmappedEvidence: [],
          unmappedValidation: { summaries: [], statuses: [], summaryCount: 0, findingCount: 0, openFindingCount: 0 },
        },
      ],
    }

    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          envelope_revision: 2,
          scope_label: null,
          option_presentation: null,
          options: [
            {
              candidate_key: 'third-party-key-1',
              label: 'Supplier Canonical Label',
              details: {
                display_name: 'Internal Alliance-Shaped Display Name',
                vocabulary: 'Should Not Render As Subtitle',
              },
            },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    )
    vi.stubGlobal('fetch', fetchMock)

    try {
      renderGrid({ autosave, model, workspace: buildWorkspace(thirdPartyDiseaseCandidate) })

      await user.click(screen.getByRole('button', { name: /^Edit Disease relation: UNRESOLVED/ }))
      const picker = await screen.findByTestId('cv-option-picker-dialog')
      await waitFor(() => {
        expect(within(picker).getByRole('radio', { name: /Supplier Canonical Label/i })).toBeInTheDocument()
      })
      expect(within(picker).queryByText('Internal Alliance-Shaped Display Name')).not.toBeInTheDocument()
      expect(within(picker).getByTestId('picker-scope-subtitle')).toHaveTextContent(/^Allowed values$/)
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('hands off mixed composite CV targets from HorizontalGridOverrideEditorDialog into CVOptionPickerDialog', async () => {
    const user = userEvent.setup()
    const autosave = createAutosave()
    const candidate = buildCandidate()
    const condClass: DomainEnvelopeReviewResolvedValue = {
      ...UNRESOLVED_SUBJECT,
      value_path: 'condition_relations[0].conditions[0].condition_class',
      display_text: 'heat (ZECO:1)',
      resolution_state: 'resolved',
      lookup_outcome: 'matched',
      lookup_result: 'Matched',
      identity_field_paths: ['condition_relations[0].conditions[0].condition_class.curie'],
      stored_identity: { curie: 'ZECO:1', name: 'heat' },
      id_key: 'curie',
      label_key: 'name',
      validated_keys: [],
      overridable: true,
    }
    const condRelType: DomainEnvelopeReviewResolvedValue = {
      ...UNRESOLVED_SUBJECT,
      value_path: 'condition_relations[0].condition_relation_type',
      display_text: 'exposed to',
      resolution_state: 'resolved',
      lookup_outcome: 'matched',
      lookup_result: 'Matched',
      identity_field_paths: ['condition_relations[0].condition_relation_type.name'],
      stored_identity: { name: 'exposed to', vocabulary: 'Condition Relation Type', id: 7 },
      id_key: 'id',
      label_key: 'name',
      validated_keys: ['vocabulary', 'id'],
      overridable: false,
    }
    const mixedCandidate: CurationCandidate = {
      ...candidate,
      projection_ref: {
        envelope_id: 'env-1',
        envelope_revision: 6,
        object_id: 'obj-1',
      },
      draft: {
        ...candidate.draft,
        fields: [
          {
            ...candidate.draft.fields[0]!,
            field_key: 'condition_relations',
            label: 'Condition relations',
            value: [{ condition_relation_type: 'exposed to', conditions: [{ condition_class: 'ZECO:1' }] }],
            read_only: true,
            metadata: { source_field_path: 'condition_relations' },
          },
        ],
      },
    }
    const model: HorizontalGridModel = {
      columns: [
        { key: HORIZONTAL_GRID_CONTEXT_COLUMN_KEY, fieldPath: null, label: 'Record', kind: 'context', order: 0, required: false, readOnly: true, groupKey: null, groupLabel: null },
        { key: 'field:condition_relations', fieldPath: 'condition_relations', label: 'Condition relations', kind: 'field', order: 1, required: false, readOnly: false, groupKey: 'conditions', groupLabel: 'Conditions' },
      ],
      rows: [
        {
          candidateId: mixedCandidate.candidate_id,
          contextCell: {
            columnKey: HORIZONTAL_GRID_CONTEXT_COLUMN_KEY,
            value: {
              candidateId: mixedCandidate.candidate_id,
              objectId: 'obj-1',
              envelopeId: 'env-1',
              envelopeRevision: 6,
              objectType: 'DiseaseAnnotation',
              objectRole: 'curatable_unit',
              identityLabel: 'pax2a',
              secondaryLabel: null,
              candidateStatus: 'pending',
              candidateSource: 'extracted',
              candidateMetadata: {},
              summaryFields: null,
              reviewRowMetadata: null,
              rationale: null,
            },
            evidence: [],
            validation: { summaries: [], statuses: [], summaryCount: 0, findingCount: 0, openFindingCount: 0 },
          },
          cells: [
            {
              columnKey: 'field:condition_relations',
              fieldKey: 'condition_relations',
              fieldPath: 'condition_relations',
              hasField: true,
              value: [{ condition_relation_type: 'exposed to' }],
              displayText: 'exposed to: heat (ZECO:1)',
              displayPairs: [],
              resolution: { display_text: 'exposed to: heat (ZECO:1)', values: [condClass, condRelType] },
              resolutionDetails: [condClass, condRelType],
              resolutionLinesId: null,
              resolutionDescribedBy: [],
              curatorOverride: false,
              overrideDisagreements: [],
              overrideTargets: [condClass],
              cvPickerPaths: ['condition_relations[0].condition_relation_type'],
              required: false,
              readOnly: false,
              staleValidation: false,
              state: 'resolved',
              fieldValidation: null,
              evidence: [],
              validation: { summaries: [], statuses: [], summaryCount: 0, findingCount: 0, openFindingCount: 0 },
              extractorComparison: null,
            },
          ],
          evidence: [],
          validation: { summaries: [], statuses: [], summaryCount: 0, findingCount: 0, openFindingCount: 0 },
          unmappedEvidence: [],
          unmappedValidation: { summaries: [], statuses: [], summaryCount: 0, findingCount: 0, openFindingCount: 0 },
        },
      ],
    }

    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          envelope_revision: 6,
          options: [
            {
              candidate_key: 'cand-rel-induced',
              label: 'induced by',
              details: { term_name: 'induced by', vocabulary: 'Condition Relation Type', internal_id: 8 },
            },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    ))

    try {
      renderGrid({ autosave, model, workspace: buildWorkspace(mixedCandidate) })

      await user.click(screen.getByRole('button', { name: /^Edit Condition relations:/ }))
      const overrideDialog = screen.getByRole('dialog', { name: 'Set Condition relations by curator override' })
      await user.click(within(overrideDialog).getByRole('combobox', { name: 'Value to override' }))
      await user.click(screen.getByRole('option', { name: /\(vocabulary\)/i }))
      await user.click(within(overrideDialog).getByRole('button', { name: 'Choose from allowed vocabulary…' }))

      const picker = await screen.findByTestId('cv-option-picker-dialog')
      await waitFor(() => {
        expect(within(picker).getByRole('radio', { name: /induced by/i })).toBeInTheDocument()
      })
      await user.click(within(picker).getByRole('radio', { name: /induced by/i }))
      await user.click(within(picker).getByRole('button', { name: 'Save' }))

      expect(autosave.submitEnvelopeEdit).toHaveBeenCalledWith(mixedCandidate.candidate_id, {
        fieldPath: 'condition_relations[0].condition_relation_type',
        operation: 'replace_identity',
        candidateKey: 'cand-rel-induced',
        expectedRevision: 6,
      })
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('disarms manual removal confirmation if the fallback target changes and disables mixed switching while saving', async () => {
    const user = userEvent.setup()
    const onRemoveElement = vi.fn()
    const alpha: DomainEnvelopeReviewResolvedValue = {
      ...UNRESOLVED_SUBJECT,
      value_path: 'items[0]',
      display_text: 'Alpha',
      resolution_state: 'resolved',
      lookup_outcome: 'matched',
      lookup_result: 'Matched',
      stored_identity: { curie: 'ONT:1', name: 'Alpha' },
      stored_value: { curie: 'ONT:1', name: 'Alpha' },
      overridable: true,
    }
    const beta: DomainEnvelopeReviewResolvedValue = {
      ...alpha,
      value_path: 'items[1]',
      display_text: 'Beta',
      stored_identity: { curie: 'ONT:2', name: 'Beta' },
      stored_value: { curie: 'ONT:2', name: 'Beta' },
    }
    const { default: OverrideDialog } = await import('./HorizontalGridOverrideEditorDialog')

    const { rerender } = render(
      <OverrideDialog
        cvPickerPaths={['items[2]']}
        error={null}
        fieldLabel="Items"
        fieldPath="items"
        isSaving={false}
        onClose={vi.fn()}
        onOpenCvPicker={vi.fn()}
        onRemove={vi.fn()}
        onRemoveElement={onRemoveElement}
        onSave={vi.fn()}
        onSelectValue={vi.fn()}
        open
        targets={[alpha, beta]}
      />,
    )

    // Select Beta and arm removal confirmation
    await user.click(screen.getByRole('combobox', { name: 'Value to override' }))
    await user.click(screen.getByRole('option', { name: /Item 2/i }))
    await user.click(screen.getByRole('button', { name: 'Remove from the list' }))
    expect(screen.getByRole('button', { name: 'Confirm removal from the list' })).toBeInTheDocument()

    // Refresh removes Beta so effectiveSelectedPath falls back to Alpha: confirmation MUST disarm
    rerender(
      <OverrideDialog
        cvPickerPaths={['items[2]']}
        error={null}
        fieldLabel="Items"
        fieldPath="items"
        isSaving={false}
        onClose={vi.fn()}
        onOpenCvPicker={vi.fn()}
        onRemove={vi.fn()}
        onRemoveElement={onRemoveElement}
        onSave={vi.fn()}
        onSelectValue={vi.fn()}
        open
        targets={[alpha]}
      />,
    )
    expect(screen.queryByRole('button', { name: 'Confirm removal from the list' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove from the list' })).toBeInTheDocument()
    expect(onRemoveElement).not.toHaveBeenCalled()

    // While isSaving is true, mixed target selector and CV handoff button are disabled
    rerender(
      <OverrideDialog
        cvPickerPaths={['items[2]']}
        error={null}
        fieldLabel="Items"
        fieldPath="items"
        isSaving
        onClose={vi.fn()}
        onOpenCvPicker={vi.fn()}
        onRemove={vi.fn()}
        onRemoveElement={onRemoveElement}
        onSave={vi.fn()}
        onSelectValue={vi.fn()}
        open
        targets={[alpha]}
      />,
    )
    expect(screen.getByRole('combobox', { name: 'Value to override' })).toHaveAttribute('aria-disabled', 'true')
  })

  it('preserves conflicted edits on Cancel and keeps the dialog open on a repeated Keep conflict', async () => {
    const user = userEvent.setup()
    const conflict = {
      candidateId: 'candidate-1',
      fieldKey: 'authors',
      fieldPath: 'citation.authors',
      persistenceKind: 'envelope' as const,
      localValue: ['Ada Lovelace', 'Grace Hopper'],
      serverValue: ['Ada Lovelace', 'Margaret Hamilton'],
      needsRefresh: false,
    }
    const confirmFieldConflict = vi.fn().mockResolvedValueOnce(false)
    const discardFieldConflict = vi.fn().mockResolvedValue(true)
    const autosave = createAutosave({
      hasConflicts: true,
      hasPendingEdits: true,
      fieldConflicts: [conflict],
      getFieldConflict: vi.fn((cid, fkey) =>
        cid === 'candidate-1' && fkey === 'authors' ? conflict : null,
      ),
      confirmFieldConflict,
      discardFieldConflict,
      flush: vi.fn().mockResolvedValue(false),
      isFieldPendingOrConflicted: vi.fn((cid, fkey) =>
        cid === 'candidate-1' && fkey === 'authors',
      ),
    })

    renderGrid({ autosave })

    // Open conflicted field: shows server value alert, Keep my value, Discard my edit, and Cancel.
    await user.click(screen.getByRole('button', { name: /^Edit Authors:/ }))
    expect(screen.getByTestId('field-editor-conflict-alert')).toHaveTextContent('Margaret Hamilton')

    // Cancel closes without confirming, discarding, or flushing.
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(confirmFieldConflict).not.toHaveBeenCalled()
    expect(discardFieldConflict).not.toHaveBeenCalled()
    expect(autosave.flush).not.toHaveBeenCalled()

    // Reopen: conflict is STILL present; Keep returning false (repeated conflict) keeps dialog open.
    await user.click(screen.getByRole('button', { name: /^Edit Authors:/ }))
    expect(screen.getByTestId('field-editor-conflict-alert')).toHaveTextContent('Margaret Hamilton')
    await user.click(screen.getByRole('button', { name: 'Keep my value' }))
    expect(confirmFieldConflict).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })

  it('closes the conflicted field editor after Discard my edit or a confirmed Keep my value', async () => {
    const user = userEvent.setup()
    const conflict = {
      candidateId: 'candidate-1',
      fieldKey: 'authors',
      fieldPath: 'citation.authors',
      persistenceKind: 'envelope' as const,
      localValue: ['Ada Lovelace', 'Grace Hopper'],
      serverValue: ['Ada Lovelace', 'Margaret Hamilton'],
      needsRefresh: false,
    }
    const confirmFieldConflict = vi.fn().mockResolvedValue(true)
    const discardFieldConflict = vi.fn().mockResolvedValue(true)
    const autosave = createAutosave({
      hasConflicts: true,
      hasPendingEdits: true,
      fieldConflicts: [conflict],
      getFieldConflict: vi.fn((cid, fkey) =>
        cid === 'candidate-1' && fkey === 'authors' ? conflict : null,
      ),
      confirmFieldConflict,
      discardFieldConflict,
      flush: vi.fn().mockResolvedValue(false),
      isFieldPendingOrConflicted: vi.fn((cid, fkey) =>
        cid === 'candidate-1' && fkey === 'authors',
      ),
    })

    renderGrid({ autosave })

    // Discard my edit calls discardFieldConflict and closes dialog.
    await user.click(screen.getByRole('button', { name: /^Edit Authors:/ }))
    await user.click(screen.getByRole('button', { name: 'Discard my edit' }))
    expect(discardFieldConflict).toHaveBeenCalledWith('candidate-1', 'authors')
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

    // Keep my value calls confirmFieldConflict and closes dialog on success.
    await user.click(screen.getByRole('button', { name: /^Edit Authors:/ }))
    await user.click(screen.getByRole('button', { name: 'Keep my value' }))
    expect(confirmFieldConflict).toHaveBeenCalledWith('candidate-1', 'authors', {
      field_key: 'authors',
      value: ['Ada Lovelace', 'Grace Hopper'],
    })
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('routes Retry refresh to refreshFieldConflict while showing rejection warnings alongside conflict alerts', async () => {
    const user = userEvent.setup()
    const refreshFieldConflict = vi.fn().mockResolvedValue(false)
    const confirmFieldConflict = vi.fn().mockResolvedValue(false)
    const needsRefreshConflict = {
      candidateId: 'candidate-1',
      fieldKey: 'authors',
      fieldPath: 'citation.authors',
      persistenceKind: 'envelope' as const,
      localValue: ['Ada Lovelace'],
      serverValue: null,
      needsRefresh: true,
    }
    const conflictAutosave = createAutosave({
      hasConflicts: true,
      hasPendingEdits: true,
      fieldConflicts: [needsRefreshConflict],
      warning: 'This change was not saved: value is not allowed',
      getFieldConflict: vi.fn((cid, fkey) =>
        cid === 'candidate-1' && fkey === 'authors' ? needsRefreshConflict : null,
      ),
      refreshFieldConflict,
      confirmFieldConflict,
      flush: vi.fn().mockResolvedValue(false),
      isFieldPendingOrConflicted: vi.fn().mockReturnValue(false),
    })

    renderGrid({ autosave: conflictAutosave })

    await user.click(screen.getByRole('button', { name: /^Edit Authors:/ }))
    expect(screen.getByTestId('field-editor-conflict-alert')).toHaveTextContent(/Retry refresh/i)
    expect(screen.getByText('This change was not saved: value is not allowed')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Retry refresh' }))
    expect(refreshFieldConflict).toHaveBeenCalledTimes(1)
    expect(confirmFieldConflict).not.toHaveBeenCalled()
    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })

  it('keeps the field editor open on a rejected 422 edit even when isFieldPendingOrConflicted is false', async () => {
    const user = userEvent.setup()
    const rejectedAutosave = createAutosave({
      warning: 'This change was not saved: value is not allowed',
      flush: vi.fn().mockResolvedValue(false),
      isFieldPendingOrConflicted: vi.fn().mockReturnValue(false),
      wasFieldRejected: vi.fn((cid, fkey) => cid === 'candidate-1' && fkey === 'authors'),
    })
    renderGrid({ autosave: rejectedAutosave })
    await user.click(screen.getByRole('button', { name: /^Edit Authors:/ }))
    await user.click(screen.getByRole('button', { name: 'Save value' }))
    expect(rejectedAutosave.flush).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(screen.getByText('This change was not saved: value is not allowed')).toBeInTheDocument()
  })

  it('shows Curator validated in grid cell and inspector once a validator-resolved record is accepted', async () => {
    const user = userEvent.setup()
    const acceptedModel = buildModel({
      authorsValidation: validationProjection([resolvedSummary()]),
    })
    acceptedModel.rows[0]!.contextCell.value.candidateStatus = 'accepted'
    acceptedModel.rows[0]!.cells[1]!.state = 'resolved'

    renderGrid({ model: acceptedModel })

    expect(screen.getByTestId('horizontal-grid-field-authors')).toHaveAccessibleName(
      /Curator validated/,
    )
    await user.click(screen.getByRole('button', {
      name: /^Show evidence and validation details for Authors:/,
    }))
    const fieldDetails = screen.getByRole('dialog', { name: /Authors:/ })
    await user.click(within(fieldDetails).getByRole('tab', { name: 'Validation & Edit' }))
    expect(within(fieldDetails).getByTestId('horizontal-grid-current-status')).toHaveTextContent(
      'Curator validated',
    )

    // Record scope on an accepted row also reports Curator validated
    await user.click(within(fieldDetails).getByRole('button', { name: 'Record' }))
    expect(within(fieldDetails).getByTestId('horizontal-grid-current-status')).toHaveTextContent(
      'Curator validated',
    )
  })
})
