import { focusManager, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { ThemeProvider } from '@mui/material/styles'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type {
  CurationWorkspace,
  DomainEnvelopeReviewRowsResponse,
} from '@/features/curation/types'
import { dispatchPDFViewerEvidenceAnchorSelected } from '@/components/pdfViewer/pdfEvents'
import { curationWorkspaceEnvelopeReviewRowsQueryOptions } from '@/features/curation/workspace/envelopeReviewRowsQuery'
import { PDF_TO_FORM_HIGHLIGHT_CLASSNAME } from '@/features/curation/workspace/usePdfToFormLinking'
import theme from '@/theme'
import CurationWorkspacePage from './CurationWorkspacePage'
import {
  SUPPLEMENTS_ONLY_PAYLOAD,
  singleMainPdfFile,
  singleMainTextFile,
} from '@/components/pdfViewer/viewerFilesFixtures'
import type { ViewerFile } from '@/components/pdfViewer/viewerFiles'

const serviceMocks = vi.hoisted(() => ({
  autosaveCurationCandidateDraft: vi.fn(),
  createManualCurationCandidate: vi.fn(),
  createCurationBenchmarkSnapshot: vi.fn(),
  executeCurationSubmission: vi.fn(),
  retryCurationSubmission: vi.fn(),
  fetchCurationWorkspace: vi.fn(),
  fetchBenchmarkDestinations: vi.fn(),
  fetchCurationWorkspaceEnvelopeReviewRows: vi.fn(),
  fetchSubmissionPreview: vi.fn(),
  patchCurationEnvelopeField: vi.fn(),
  handoffCurationBenchmarkSnapshot: vi.fn(),
  showPaperFilesInViewer: vi.fn(),
  renderPdfViewer: vi.fn(),
  bulkAcceptCurationCandidates: vi.fn(),
  submitCurationCandidateDecision: vi.fn(),
  updateCurationSession: vi.fn(),
  waiveCurationValidationFinding: vi.fn(),
  findDocumentReference: vi.fn(),
  linkDocumentReference: vi.fn(),
  unlinkDocumentReference: vi.fn(),
  focusGrid: vi.fn(),
  showPdf: vi.fn(),
  retireRecord: vi.fn(),
}))

vi.mock('@/features/curation/services/validationHistoryService', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/features/curation/services/validationHistoryService')>(),
  retireRecord: serviceMocks.retireRecord,
}))

vi.mock('@/features/curation/services/curationWorkspaceService', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/features/curation/services/curationWorkspaceService')>()
  return {
    CurationWorkspaceRequestError: actual.CurationWorkspaceRequestError,
    autosaveCurationCandidateDraft: serviceMocks.autosaveCurationCandidateDraft,
    buildCurationWorkspaceEnvelopeReviewRowsRequests: actual.buildCurationWorkspaceEnvelopeReviewRowsRequests,
    createManualCurationCandidate: serviceMocks.createManualCurationCandidate,
    createCurationBenchmarkSnapshot: serviceMocks.createCurationBenchmarkSnapshot,
    executeCurationSubmission: serviceMocks.executeCurationSubmission,
    retryCurationSubmission: serviceMocks.retryCurationSubmission,
    fetchCurationWorkspace: serviceMocks.fetchCurationWorkspace,
    fetchBenchmarkDestinations: serviceMocks.fetchBenchmarkDestinations,
    fetchCurationWorkspaceEnvelopeReviewRows: serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows,
    fetchSubmissionPreview: serviceMocks.fetchSubmissionPreview,
    findDocumentReference: serviceMocks.findDocumentReference,
    linkDocumentReference: serviceMocks.linkDocumentReference,
    unlinkDocumentReference: serviceMocks.unlinkDocumentReference,
    patchCurationEnvelopeField: serviceMocks.patchCurationEnvelopeField,
    handoffCurationBenchmarkSnapshot: serviceMocks.handoffCurationBenchmarkSnapshot,
    bulkAcceptCurationCandidates: serviceMocks.bulkAcceptCurationCandidates,
    submitCurationCandidateDecision: serviceMocks.submitCurationCandidateDecision,
    updateCurationSession: serviceMocks.updateCurationSession,
    waiveCurationValidationFinding: serviceMocks.waiveCurationValidationFinding,
  }
})

const reviewCompletion = vi.hoisted(() => vi.fn((_sessionId: string, _refresh: (signal: AbortSignal) => Promise<void>) => null))
vi.mock('@/features/curation/workspace/useWorkspaceReviewCompletion', () => ({
  useWorkspaceReviewCompletion: reviewCompletion,
}))

const documentSourceMock = vi.hoisted(() => ({
  fetchDocumentSourceProviderConfiguration: vi.fn(),
}))

vi.mock('@/services/weaviate', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/services/weaviate')>(),
  fetchDocumentSourceProviderConfiguration: documentSourceMock.fetchDocumentSourceProviderConfiguration,
}))

vi.mock('@/components/pdfViewer/PersistentPdfWorkspaceLayout', () => ({
  usePersistentPdfWorkspaceLayout: () => ({
    focusGrid: serviceMocks.focusGrid,
    isPdfVisible: true,
    showPdf: serviceMocks.showPdf,
  }),
}))

vi.mock('@/components/pdfViewer/pdfEvents', async () => {
  const actual = await vi.importActual<typeof import('@/components/pdfViewer/pdfEvents')>(
    '@/components/pdfViewer/pdfEvents',
  )

  return {
    ...actual,
    showPaperFilesInViewer: serviceMocks.showPaperFilesInViewer,
  }
})

function createDeferredPromise<T>() {
  let resolve!: (value: T | PromiseLike<T>) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((nextResolve, nextReject) => {
    resolve = nextResolve
    reject = nextReject
  })

  return { promise, resolve, reject }
}

function buildWorkspace(): CurationWorkspace {
  return {
    entity_tags: [],
    review_rows: [],
    session: {
      session_id: 'session-1',
      status: 'in_progress',
      adapter: {
        adapter_key: 'entity_adapter',
        display_label: 'Entity',
        color_token: 'green',
        metadata: {},
      },
      document: {
        document_id: 'document-1',
        files: [singleMainPdfFile({ documentId: 'document-1' })],
        title: 'Workspace Document',
        pmid: '123456',
        pdf_url: '/api/documents/document-1.pdf',
        viewer_url: '/api/documents/document-1.pdf',
        page_count: 5,
      },
      progress: {
        total_candidates: 2,
        reviewed_candidates: 1,
        pending_candidates: 1,
        accepted_candidates: 1,
        rejected_candidates: 0,
        manual_candidates: 0,
      },
      current_candidate_id: 'candidate-accepted',
      prepared_at: '2026-03-20T12:00:00Z',
      warnings: [],
      tags: [],
      session_version: 1,
      extraction_results: [],
    },
    candidates: [
      {
        candidate_id: 'candidate-accepted',
        session_id: 'session-1',
        source: 'extracted',
        status: 'accepted',
        order: 0,
        adapter_key: 'entity_adapter',
        display_label: 'Accepted candidate',
        draft: {
          draft_id: 'draft-accepted',
          candidate_id: 'candidate-accepted',
          adapter_key: 'entity_adapter',
          version: 1,
          title: 'Accepted candidate draft',
          fields: [
            {
              field_key: 'gene_symbol',
              label: 'Gene symbol',
              value: 'BRCA1',
              seed_value: 'BRCA1',
              field_type: 'string',
              group_key: 'primary_data',
              group_label: 'Primary data',
              order: 0,
              required: true,
              read_only: false,
              dirty: false,
              stale_validation: false,
              evidence_anchor_ids: [],
              validation_result: {
                status: 'validated',
                resolver: 'agr_db',
                candidate_matches: [
                  {
                    label: 'BRCA1',
                    identifier: 'HGNC:1100',
                  },
                ],
                warnings: [],
              },
              metadata: {},
            },
          ],
          created_at: '2026-03-20T12:01:00Z',
          updated_at: '2026-03-20T12:02:00Z',
          metadata: {},
        },
        validation: {
          state: 'completed',
          counts: {
            validated: 1,
            ambiguous: 0,
            not_found: 0,
            invalid_format: 0,
            conflict: 0, unresolved: 0,
            skipped: 0,
            overridden: 0,
          },
          stale_field_keys: [],
          warnings: [],
        },
        evidence_anchors: [],
        created_at: '2026-03-20T12:01:00Z',
        updated_at: '2026-03-20T12:02:00Z',
        metadata: {},
      },
      {
        candidate_id: 'candidate-pending',
        session_id: 'session-1',
        source: 'manual',
        status: 'pending',
        order: 1,
        adapter_key: 'entity_adapter',
        display_label: 'Pending candidate',
        conversation_summary: 'Needs curator review',
        draft: {
          draft_id: 'draft-pending',
          candidate_id: 'candidate-pending',
          adapter_key: 'entity_adapter',
          version: 1,
          title: 'Pending candidate draft',
          fields: [
            {
              field_key: 'gene_symbol',
              label: 'Gene symbol',
              value: 'APOE',
              seed_value: 'APOE',
              field_type: 'string',
              group_key: 'primary',
              group_label: 'Primary',
              order: 0,
              required: true,
              read_only: false,
              dirty: false,
              stale_validation: false,
              evidence_anchor_ids: ['anchor-1'],
              validation_result: {
                status: 'ambiguous',
                resolver: 'agr_db',
                candidate_matches: [
                  {
                    label: 'APOE',
                    identifier: 'HGNC:613',
                  },
                ],
                warnings: ['Multiple matches'],
              },
              metadata: {},
            },
          ],
          created_at: '2026-03-20T12:03:00Z',
          updated_at: '2026-03-20T12:04:00Z',
          metadata: {},
        },
        validation: {
          state: 'completed',
          counts: {
            validated: 0,
            ambiguous: 1,
            not_found: 0,
            invalid_format: 0,
            conflict: 0, unresolved: 0,
            skipped: 0,
            overridden: 0,
          },
          stale_field_keys: [],
          warnings: [],
        },
        evidence_anchors: [
          {
            anchor_id: 'anchor-1',
            candidate_id: 'candidate-pending',
            source: 'manual',
            field_keys: ['gene_symbol'],
            field_group_keys: ['primary'],
            is_primary: true,
            anchor: {
              anchor_kind: 'snippet',
              locator_quality: 'exact_quote',
              supports_decision: 'supports',
              snippet_text: 'APOE evidence sentence',
              viewer_search_text: 'APOE evidence sentence',
              page_number: 3,
              section_title: 'Results',
              chunk_ids: ['chunk-1'],
            },
            created_at: '2026-03-20T12:03:00Z',
            updated_at: '2026-03-20T12:04:00Z',
            warnings: [],
          },
          {
            anchor_id: 'anchor-2',
            candidate_id: 'candidate-pending',
            source: 'manual',
            field_keys: ['gene_symbol'],
            field_group_keys: ['primary'],
            is_primary: false,
            anchor: {
              anchor_kind: 'snippet',
              locator_quality: 'exact_quote',
              supports_decision: 'supports',
              snippet_text: 'APOE follow-up evidence sentence',
              sentence_text: 'APOE follow-up evidence sentence',
              viewer_search_text: 'APOE follow-up evidence sentence',
              page_number: 5,
              section_title: 'Discussion',
              chunk_ids: ['chunk-2'],
            },
            created_at: '2026-03-20T12:03:30Z',
            updated_at: '2026-03-20T12:04:30Z',
            warnings: [],
          },
        ],
        created_at: '2026-03-20T12:03:00Z',
        updated_at: '2026-03-20T12:04:00Z',
        metadata: {},
      },
    ],
    active_candidate_id: 'candidate-accepted',
    queue_context: null,
    action_log: [],
    submission_history: [],
    saved_view_context: null,
  }
}

function buildEnvelopeWorkspace(): CurationWorkspace {
  const baseWorkspace = buildWorkspace()
  const evidenceProjection = {
    anchor_id: 'projection-anchor-1',
    evidence_record_id: 'evidence-record-1',
    envelope_id: 'tmem67-envelope',
    object_id: 'tmem67-gene-object',
    object_type: 'GeneAssertion',
    field_path: 'gene.symbol',
    envelope_revision: 4,
    document_id: 'document-1',
    quote: 'Projected evidence sentence for TMEM67.',
    page_number: 3,
    page_label: '3',
    chunk_id: 'chunk-1',
    chunk_ids: ['chunk-1'],
    section_title: 'Results',
    subsection_title: null,
    figure_reference: null,
    table_reference: null,
    source_id: null,
    source_title: null,
    source_url: null,
    anchor: {
      anchor_kind: 'snippet' as const,
      locator_quality: 'exact_quote' as const,
      supports_decision: 'supports' as const,
      snippet_text: 'Projected evidence sentence for TMEM67.',
      chunk_ids: ['chunk-1'],
    },
    metadata: {},
  }
  const validationSummaryProjection = {
    summary_id: 'validation-summary-1',
    envelope_id: 'tmem67-envelope',
    object_id: 'tmem67-gene-object',
    object_type: 'GeneAssertion',
    field_path: 'gene.symbol',
    envelope_revision: 4,
    status: 'unresolved' as const,
    highest_severity: 'warning' as const,
    finding_count: 1,
    open_finding_count: 1,
    finding_ids: ['finding-1'],
    codes: ['fixture.warning'],
    messages: ['Needs curator review'],
    findings: [],
  }
  const envelopeValidationSummaryProjection = {
    ...validationSummaryProjection,
    summary_id: 'validation-summary-envelope',
    object_id: null,
    object_type: null,
    field_path: null,
    status: 'blocked' as const,
    highest_severity: 'blocker' as const,
    finding_ids: ['finding-envelope'],
    codes: ['fixture.provider_unavailable'],
    messages: ['Required envelope validation was unavailable.'],
    findings: [
      {
        finding_id: 'finding-envelope',
        envelope_id: 'tmem67-envelope',
        object_id: null,
        object_type: null,
        field_path: null,
        envelope_revision: 4,
        severity: 'blocker',
        finding_status: 'open',
        summary_status: 'blocked' as const,
        code: 'fixture.provider_unavailable',
        message: 'Required envelope validation was unavailable.',
        details: {
          validation_metadata: {
            curator_override: { allowed: true },
          },
        },
      },
    ],
  }
  const candidate = {
    ...baseWorkspace.candidates[1],
    candidate_id: 'candidate-tmem67',
    source: 'extracted' as const,
    status: 'pending' as const,
    display_label: 'Legacy candidate label',
    projection_ref: {
      envelope_id: 'tmem67-envelope',
      object_id: 'tmem67-gene-object',
      envelope_revision: 4,
    },
    draft: {
      ...baseWorkspace.candidates[1].draft,
      draft_id: 'draft-tmem67',
      candidate_id: 'candidate-tmem67',
      fields: [
        {
          ...baseWorkspace.candidates[1].draft.fields[0],
          field_key: 'gene.symbol',
          label: 'Gene symbol',
          value: 'TMEM67',
          seed_value: 'TMEM67',
        },
      ],
    },
    evidence_anchors: [],
    evidence_anchor_projections: [evidenceProjection],
    validation_summary_projections: [validationSummaryProjection],
  }

  return {
    ...baseWorkspace,
    review_rows: [buildEnvelopeReviewRows()],
    candidates: [candidate],
    evidence_anchor_projections: [evidenceProjection],
    validation_summary_projections: [
      validationSummaryProjection,
      envelopeValidationSummaryProjection,
    ],
    active_candidate_id: 'candidate-tmem67',
    session: {
      ...baseWorkspace.session,
      current_candidate_id: 'candidate-tmem67',
      progress: {
        total_candidates: 1,
        reviewed_candidates: 0,
        pending_candidates: 1,
        accepted_candidates: 0,
        rejected_candidates: 0,
        manual_candidates: 0,
      },
    },
  }
}

function buildEnvelopeReviewRows(): DomainEnvelopeReviewRowsResponse {
  return {
    envelope_id: 'tmem67-envelope',
    envelope_revision: 4,
    row_count: 1,
    rows: [
      {
        envelope_id: 'tmem67-envelope',
        object_id: 'tmem67-gene-object',
        envelope_revision: 4,
        domain_pack_id: 'fixture.alliance.gene',
        domain_pack_version: '0.7.0',
        object_type: 'GeneAssertion',
        object_role: 'curatable_unit',
        status: 'draft',
        validation_state: 'unresolved',
        projection_type: 'workspace_review_row',
        projection_key: 'tmem67-gene-object',
        display_label: 'TMEM67',
        secondary_label: 'Gene assertion',
        summary_fields: [
          {
            field_path: 'gene.symbol',
            label: 'Symbol',
            value: 'TMEM67',
            field_type: 'string',
            metadata: {},
          },
          {
            field_path: 'evidence.count',
            label: 'Evidence count',
            value: 1,
            field_type: 'integer',
            metadata: {},
          },
        ],
        schema_provider: 'fixture-schema',
        schema_ref: {},
        object_model_ref: {},
        model_field_ref: {},
        metadata: {
          semantic_source: 'domain_envelope.extracted_objects',
        },
      },
    ],
  }
}

function threeEnvelopeWorkspace(): CurationWorkspace {
  const workspace = buildEnvelopeWorkspace()
  const [candidate] = workspace.candidates
  for (const order of [1, 2]) {
    const projection = { envelope_id: 'env-' + order, object_id: 'object-' + order, envelope_revision: order }
    const candidateId = 'candidate-' + order
    workspace.candidates.push({
      ...candidate, order, candidate_id: candidateId, projection_ref: projection,
      draft: { ...candidate.draft, draft_id: 'draft-' + order, candidate_id: candidateId },
    })
    const rows = buildEnvelopeReviewRows()
    workspace.review_rows.push({
      ...rows, envelope_id: projection.envelope_id, envelope_revision: order,
      rows: [{ ...rows.rows[0], ...projection, display_label: 'Record ' + order }],
    })
  }
  return workspace
}

function refreshReview() {
  return reviewCompletion.mock.lastCall![1](new AbortController().signal)
}

function mixedWorkspace() {
  const workspace = buildEnvelopeWorkspace()
  workspace.candidates.push(buildWorkspace().candidates[1])
  workspace.session.current_candidate_id = 'candidate-pending'
  workspace.active_candidate_id = 'candidate-pending'
  return workspace
}

async function editPendingCandidate() {
  const row = await screen.findByRole('row', { name: /Pending candidate/i })
  fireEvent.click(within(row).getByRole('button', { name: /^Edit Gene symbol:/ }))
  fireEvent.change(await screen.findByLabelText('Gene symbol'), { target: { value: 'APOE2' } })
  fireEvent.click(screen.getByRole('button', { name: 'Save value' }))
  await waitFor(() => expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalled())
}

async function fillManualObject() {
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Add object' }))
  const dialog = await screen.findByRole('dialog', { name: 'Add object' })
  await user.type(within(dialog).getByLabelText('Name'), 'manual gene')
  await user.click(within(dialog).getByRole('combobox', { name: 'Type' }))
  await user.click(screen.getByRole('option', { name: 'gene' }))
  return dialog
}

function LocationProbe() {
  const location = useLocation()
  return (
    <>
      <div data-testid="location">{location.pathname}</div>
      <div data-testid="location-state">{JSON.stringify(location.state)}</div>
    </>
  )
}

function createQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        gcTime: 0,
      },
    },
  })
}

function renderPage(initialEntry: string | { pathname: string; state?: unknown }, queryClient = createQueryClient()) {
  const view = render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[initialEntry]}>
          <Routes>
            <Route
              path="/curation/:sessionId"
              element={(
                <>
                  <CurationWorkspacePage />
                  <LocationProbe />
                </>
              )}
            />
            <Route
              path="/curation/:sessionId/:candidateId"
              element={(
                <>
                  <CurationWorkspacePage />
                  <LocationProbe />
                </>
              )}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  )
  return { ...view, queryClient }
}

describe('CurationWorkspacePage', () => {
  const originalScrollIntoView = HTMLElement.prototype.scrollIntoView

  beforeEach(() => {
    HTMLElement.prototype.scrollIntoView = vi.fn()
    serviceMocks.autosaveCurationCandidateDraft.mockReset()
    serviceMocks.createManualCurationCandidate.mockReset()
    serviceMocks.createCurationBenchmarkSnapshot.mockReset()
    serviceMocks.executeCurationSubmission.mockReset()
    serviceMocks.retryCurationSubmission.mockReset()
    serviceMocks.fetchCurationWorkspace.mockReset()
    documentSourceMock.fetchDocumentSourceProviderConfiguration.mockReset()
    documentSourceMock.fetchDocumentSourceProviderConfiguration.mockResolvedValue({
      provider: null,
      importEnabled: false,
      presentation: null,
    })
    serviceMocks.fetchBenchmarkDestinations.mockReset()
    serviceMocks.fetchBenchmarkDestinations.mockResolvedValue({
      destinations: [{ destination_id: 'portal', label: 'Alliance Benchmark' }],
    })
    serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows.mockReset()
    serviceMocks.fetchSubmissionPreview.mockReset()
    serviceMocks.patchCurationEnvelopeField.mockReset()
    serviceMocks.handoffCurationBenchmarkSnapshot.mockReset()
    serviceMocks.showPaperFilesInViewer.mockReset()
    serviceMocks.renderPdfViewer.mockReset()
    serviceMocks.bulkAcceptCurationCandidates.mockReset()
    serviceMocks.submitCurationCandidateDecision.mockReset()
    serviceMocks.updateCurationSession.mockReset()
    serviceMocks.waiveCurationValidationFinding.mockReset()
    serviceMocks.focusGrid.mockReset()
    serviceMocks.showPdf.mockReset()
  })

  afterEach(() => {
    HTMLElement.prototype.scrollIntoView = originalScrollIntoView
    vi.useRealTimers()
    vi.clearAllMocks()
  })

  it('renders workspace candidates on the production horizontal-grid review surface', async () => {
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(buildWorkspace())

    renderPage('/curation/session-1')

    await waitFor(() => {
      expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledWith('session-1', { signal: expect.any(AbortSignal) })
    })

    await waitFor(() => {
      expect(screen.getByTestId('workspace-shell')).toBeInTheDocument()
    })

    expect(screen.getByRole('region', { name: /review work pane/i })).toBeInTheDocument()
    expect(screen.queryByRole('region', { name: /envelope object table panel/i })).not.toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Horizontally scrollable curation grid' })).toBeInTheDocument()
    const workPaneContent = screen.getByTestId('workspace-shell-work-pane-content')
    const gridWorkPane = screen.getByTestId('curation-grid-work-pane')
    expect(workPaneContent).toHaveStyle({
      display: 'flex',
      flexDirection: 'column',
      minHeight: '0',
      overflow: 'hidden',
    })
    expect(gridWorkPane.parentElement).toBe(workPaneContent)
    expect(gridWorkPane).toHaveStyle({
      flex: '1 1 0%',
      minHeight: '0',
      minWidth: '0',
      overflow: 'hidden',
    })
    expect(within(screen.getByTestId('workspace-shell-header'))
      .queryByTestId('work-pane-toolbar')).not.toBeInTheDocument()
    expect(within(screen.getByTestId('curation-grid-work-pane'))
      .getByTestId('work-pane-toolbar')).toBeInTheDocument()
    expect(screen.queryByTestId('object-selector-strip')).not.toBeInTheDocument()
    expect(screen.queryByTestId('candidate-field-editor')).not.toBeInTheDocument()
    expect(screen.getByRole('tablist', { name: 'Filter records by status' })).toBeInTheDocument()
    expect(screen.getByLabelText('Authoritative validation summary')).toHaveTextContent('1 validated')
    expect(screen.getByLabelText('Authoritative validation summary')).toHaveTextContent('1 need attention')
    expect(screen.queryByRole('button', { name: /Validation summary/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^(Validate|Mark as not validated) / })).not.toBeInTheDocument()

    expect(screen.getAllByText('Accepted candidate').length).toBeGreaterThan(0)
    fireEvent.click(screen.getByRole('button', { name: 'View options' }))
    fireEvent.click(screen.getByRole('menuitem', { name: /Hide PDF viewer/i }))
    expect(serviceMocks.focusGrid).toHaveBeenCalledTimes(1)
  })

  it('uses persisted review-row projections in the horizontal grid', async () => {
    const workspace = buildEnvelopeWorkspace()
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows.mockResolvedValue([
      buildEnvelopeReviewRows(),
    ])
    serviceMocks.submitCurationCandidateDecision.mockResolvedValue({
      candidate: {
        ...workspace.candidates[0],
        status: 'accepted',
      },
      session: {
        ...workspace.session,
        current_candidate_id: 'candidate-tmem67',
      },
      next_candidate_id: null,
      action_log_entry: {
        action_id: 'action-envelope-accept',
        session_id: workspace.session.session_id,
        candidate_id: 'candidate-tmem67',
        action_type: 'candidate_accepted',
        actor_type: 'user',
        occurred_at: '2026-05-10T12:15:00Z',
        changed_field_keys: [],
        evidence_anchor_ids: [],
        metadata: {},
      },
    })

    renderPage('/curation/session-1')

    expect(await screen.findByRole('region', {
      name: 'Horizontally scrollable curation grid',
    })).toBeInTheDocument()

    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
    expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).not.toHaveBeenCalled()

    expect(screen.getAllByText('TMEM67').length).toBeGreaterThan(0)
    expect(screen.getByRole('img', { name: /Needs curator review/ })).toBeInTheDocument()
    expect(screen.getByText(
      /Required envelope validation was unavailable\. All objects from this envelope are affected\./,
    )).toBeInTheDocument()
    expect(screen.getByRole('button', {
      name: /Select Gene symbol for gene\.symbol/,
    })).toBeInTheDocument()
    expect(screen.getByRole('button', {
      name: /^Show evidence and validation details for Gene symbol:/,
    })).toBeInTheDocument()

    act(() => {
      dispatchPDFViewerEvidenceAnchorSelected(
        'projection-anchor-1',
        'document-1',
        'curation:session-1',
      )
    })
    await waitFor(() => {
      expect(screen.getByRole('button', {
        name: /Select Gene symbol for gene\.symbol/,
      })).toHaveFocus()
      expect(screen.getByTestId('horizontal-grid-field-gene.symbol')).toHaveClass(
        PDF_TO_FORM_HIGHLIGHT_CLASSNAME,
      )
    })

    expect(screen.getByRole('button', { name: 'Accept record' })).toBeDisabled()
    expect(serviceMocks.submitCurationCandidateDecision).not.toHaveBeenCalled()

    expect(screen.getByText('Validation details are read-only in this preview.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Waive finding' })).not.toBeInTheDocument()
    expect(serviceMocks.waiveCurationValidationFinding).not.toHaveBeenCalled()
  })

  it.each(['pending', 'failed'])('keeps a %s draft edit when a stale workspace regains focus', async (status) => {
    const workspace = buildWorkspace()
    workspace.session.workspace_download_formats = { bundle: 'JSON', table: 'TSV' }
    workspace.session.current_candidate_id = 'candidate-pending'
    workspace.active_candidate_id = 'candidate-pending'
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    const save = createDeferredPromise<unknown>()
    if (status === 'pending') {
      serviceMocks.autosaveCurationCandidateDraft.mockReturnValue(save.promise)
    } else {
      serviceMocks.autosaveCurationCandidateDraft.mockRejectedValue(new Error('offline'))
    }

    const { queryClient } = renderPage('/curation/session-1/candidate-pending')
    const row = await screen.findByRole('row', { name: /Pending candidate/i })
    fireEvent.click(within(row).getByRole('button', { name: /^Edit Gene symbol:/ }))
    fireEvent.change(await screen.findByLabelText('Gene symbol'), { target: { value: 'APOE2' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save value' }))
    await waitFor(() => expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalled())
    if (status === 'failed') {
      await screen.findAllByText(/Your draft changes remain local/)
    }
    fireEvent.click(screen.getByRole('button', { name: 'Export', hidden: true }))
    expect(screen.getByRole('menuitem', { name: /Download TSV/i })).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByRole('menuitem', { name: /Download JSON/i })).toHaveAttribute('aria-disabled', 'true')
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })

    const key = ['curation-workspace', 'session-1']
    const draftValue = () => queryClient.getQueryData<CurationWorkspace>(key)?.candidates[1].draft.fields[0].value
    expect(draftValue()).toBe('APOE2')
    const clock = vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 61_000)
    try {
      await act(async () => {
        focusManager.setFocused(false)
        focusManager.setFocused(true)
      })
      expect(draftValue()).toBe('APOE2')
      expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
    } finally {
      clock.mockRestore()
      focusManager.setFocused(undefined)
    }
  })

  it('refreshes three envelopes with only the workspace GET and displays same-revision edits on the selected row', async () => {
    const workspace = threeEnvelopeWorkspace()
    serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(workspace)
    renderPage('/curation/session-1/candidate-tmem67')
    const selected = () => screen.getByRole('row', { selected: true })
    await screen.findByRole('row', { name: /Record 2/ })
    expect(selected()).toHaveTextContent('TMEM67')

    const updated = threeEnvelopeWorkspace()
    updated.review_rows[0].rows[0].display_label = 'Edited label'
    updated.candidates[0].draft.fields[0].value = 'Edited value'
    const service = await vi.importActual<typeof import('@/features/curation/services/curationWorkspaceService')>(
      '@/features/curation/services/curationWorkspaceService',
    )
    serviceMocks.fetchCurationWorkspace.mockImplementation(service.fetchCurationWorkspace)
    serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows.mockImplementation(service.fetchCurationWorkspaceEnvelopeReviewRows)
    const fetch = vi.fn().mockResolvedValueOnce(Response.json({ workspace: updated }))
    vi.stubGlobal('fetch', fetch)
    try {
      await act(refreshReview)
      expect(fetch).toHaveBeenCalledTimes(1)
      expect(fetch).toHaveBeenCalledWith('/api/curation-workspace/sessions/session-1?include_workspace=true', expect.anything())
      expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).not.toHaveBeenCalled()
      await waitFor(() => expect(selected()).toHaveTextContent('Edited label'))
      expect(selected()).toHaveTextContent('Edited value')
      expect(selected()).toHaveAttribute('data-candidate-id', 'candidate-tmem67')
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it.each(['reopen', 'refresh'])('ignores a late %s after a newer workspace and its rows arrive', async (source) => {
    const workspace = buildEnvelopeWorkspace()
    const older = createDeferredPromise<CurationWorkspace>()
    const latest = buildEnvelopeWorkspace()
    latest.review_rows[0].rows[0].display_label = 'Latest row'
    const queryClient = createQueryClient()
    if (source === 'reopen') {
      queryClient.setQueryData(['curation-workspace', 'session-1'], workspace, { updatedAt: Date.now() - 61_000 })
    } else {
      serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(workspace)
    }
    serviceMocks.fetchCurationWorkspace.mockReturnValueOnce(older.promise).mockResolvedValueOnce(latest)
    renderPage('/curation/session-1', queryClient)
    await screen.findByRole('row', { name: /TMEM67/ })

    const first = source === 'refresh' ? refreshReview() : older.promise
    await waitFor(() => expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(source === 'refresh' ? 2 : 1))
    await act(refreshReview)
    await screen.findByRole('row', { name: /Latest row/ })
    await act(async () => { older.resolve(workspace); await first })
    expect(queryClient.getQueryData<CurationWorkspace>(['curation-workspace', 'session-1'])?.review_rows)
      .toEqual(latest.review_rows)
    expect(screen.getByRole('row', { selected: true })).toHaveTextContent('Latest row')
    expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).not.toHaveBeenCalled()
  })

  it('keeps a complete snapshot when an earlier partial refresh finishes fetching rows', async () => {
    const workspace = threeEnvelopeWorkspace()
    const partial = { ...workspace, review_rows: workspace.review_rows.slice(1) }
    const latest = threeEnvelopeWorkspace()
    latest.review_rows[0].rows[0].display_label = 'Latest row'
    const rows = createDeferredPromise<DomainEnvelopeReviewRowsResponse[]>()
    serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(workspace)
      .mockResolvedValueOnce(partial).mockResolvedValueOnce(latest)
    serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows.mockReturnValue(rows.promise)
    renderPage('/curation/session-1')
    await screen.findByRole('row', { selected: true })

    const first = refreshReview()
    await waitFor(() => expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).toHaveBeenCalledWith(partial))
    await act(refreshReview)
    await screen.findByRole('row', { name: /Latest row/ })
    await act(async () => { rows.resolve(workspace.review_rows); await first })
    expect(screen.getByRole('row', { selected: true })).toHaveTextContent('Latest row')
    expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).toHaveBeenCalledTimes(1)
  })

  it('shows a row fetch error for a missing revision and clears it on a complete refresh', async () => {
    const workspace = buildEnvelopeWorkspace()
    const incomplete = threeEnvelopeWorkspace()
    incomplete.review_rows[1].envelope_revision++
    serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(workspace)
      .mockResolvedValueOnce(incomplete).mockResolvedValueOnce(threeEnvelopeWorkspace())
    const rows = createDeferredPromise<DomainEnvelopeReviewRowsResponse[]>()
    serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows.mockReturnValue(rows.promise)
    const { queryClient } = renderPage('/curation/session-1')
    await screen.findByRole('row', { name: /TMEM67/ })

    const refresh = refreshReview()
    const { queryKey } = curationWorkspaceEnvelopeReviewRowsQueryOptions(incomplete)
    await waitFor(() => expect(queryClient.getQueryCache().find({ queryKey })?.isActive()).toBe(true))
    await act(async () => {
      rows.reject(new Error('Cannot load review rows'))
      await refresh
    })
    expect(await screen.findByText('Cannot load review rows')).toBeInTheDocument()
    await act(refreshReview)
    await screen.findByRole('row', { name: /Record 2/ })
    expect(screen.queryByText('Cannot load review rows')).not.toBeInTheDocument()
    expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).toHaveBeenCalledTimes(1)
  })

  it('allows a failed initial row request to recover on focus', async () => {
    const workspace = buildEnvelopeWorkspace()
    serviceMocks.fetchCurationWorkspace.mockResolvedValue({ ...workspace, review_rows: [] })
    serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows
      .mockRejectedValueOnce(new Error('Cannot load review rows'))
      .mockResolvedValueOnce(workspace.review_rows)
    renderPage('/curation/session-1')
    expect(await screen.findByText('Cannot load review rows')).toBeInTheDocument()
    try {
      await act(async () => {
        focusManager.setFocused(false)
        focusManager.setFocused(true)
      })
      await screen.findByRole('button', { name: 'Select and inspect TMEM67' })
      expect(screen.queryByText('Cannot load review rows')).not.toBeInTheDocument()
      expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).toHaveBeenCalledTimes(2)
    } finally {
      focusManager.setFocused(undefined)
    }
  })

  it('ignores a refresh that finishes after switching sessions with the same projection', async () => {
    const workspace = buildEnvelopeWorkspace()
    const next = buildEnvelopeWorkspace()
    next.session.session_id = 'session-2'
    next.candidates[0].session_id = 'session-2'
    next.review_rows[0].rows[0].display_label = 'Second session'
    const read = createDeferredPromise<CurationWorkspace>()
    serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(workspace)
      .mockReturnValueOnce(read.promise).mockResolvedValueOnce(next)
    const { queryClient, unmount } = renderPage('/curation/session-1')
    await screen.findByRole('row', { name: /TMEM67/ })
    const refresh = refreshReview()
    await waitFor(() => expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2))
    unmount()
    renderPage('/curation/session-2', queryClient)
    await screen.findByRole('row', { name: /Second session/ })
    await act(async () => { read.resolve(workspace); await refresh })
    expect(screen.getByRole('row', { selected: true })).toHaveTextContent('Second session')
    expect(screen.getByTestId('location')).toHaveTextContent('/curation/session-2')
    expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).not.toHaveBeenCalled()
  })

  it.each(['pending', 'failed', 'confirmed'])('keeps a %s edit made during review refresh', async (status) => {
    const workspace = mixedWorkspace()
    const candidate = workspace.candidates[1]
    const read = createDeferredPromise<CurationWorkspace>()
    serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(workspace).mockReturnValueOnce(read.promise)
    const save = createDeferredPromise<unknown>()
    if (status === 'failed') {
      serviceMocks.autosaveCurationCandidateDraft.mockRejectedValue(new Error('offline'))
    } else {
      serviceMocks.autosaveCurationCandidateDraft.mockReturnValue(save.promise)
    }
    const { queryClient } = renderPage('/curation/session-1/candidate-pending')
    await screen.findByRole('row', { name: /Pending candidate/i })
    const { signal } = new AbortController()
    const refresh = reviewCompletion.mock.lastCall![1](signal)
    await waitFor(() => expect(serviceMocks.fetchCurationWorkspace).toHaveBeenLastCalledWith('session-1', { signal }))
    await editPendingCandidate()
    const updated = buildEnvelopeWorkspace()
    updated.candidates.push(candidate)
    updated.review_rows[0].rows[0].display_label = 'Updated during review'
    if (status === 'confirmed') {
      const draft = { ...candidate.draft, version: 2, fields: [{ ...candidate.draft.fields[0], value: 'APOE2' }] }
      await act(async () => save.resolve({ candidate, draft, action_log_entry: { action_id: 'saved' } }))
      await act(async () => {
        read.resolve(updated)
        await refresh
      })
      await screen.findByRole('row', { name: /Updated during review/ })
    } else {
      if (status === 'failed') await screen.findAllByText(/Your draft changes remain local/)
      read.resolve(updated)
      await expect(refresh).rejects.toThrow('Save your current edits')
      if (status === 'failed') {
        await expect(reviewCompletion.mock.lastCall![1](signal)).rejects.toThrow('Save your current edits')
      }
      expect(screen.queryByText('Updated during review')).not.toBeInTheDocument()
    }
    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
    expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).not.toHaveBeenCalled()
    const cached = queryClient.getQueryData<CurationWorkspace>(['curation-workspace', 'session-1'])
    expect(cached?.candidates[1].draft.fields[0].value).toBe('APOE2')
  })

  it.each(['pending', 'failed'])('keeps a %s edit and its cached rows when a late reopen resolves', async (status) => {
    const workspace = mixedWorkspace()
    const client = createQueryClient()
    const key = ['curation-workspace', 'session-1']
    const { queryKey } = curationWorkspaceEnvelopeReviewRowsQueryOptions(workspace)
    client.setQueryData(key, workspace, { updatedAt: Date.now() - 61_000 })
    const read = createDeferredPromise<CurationWorkspace>()
    serviceMocks.fetchCurationWorkspace.mockReturnValue(read.promise)
    if (status === 'pending') {
      serviceMocks.autosaveCurationCandidateDraft.mockReturnValue(createDeferredPromise<unknown>().promise)
    } else {
      serviceMocks.autosaveCurationCandidateDraft.mockRejectedValue(new Error('offline'))
    }
    renderPage('/curation/session-1/candidate-pending', client)
    await editPendingCandidate()
    if (status === 'failed') await screen.findAllByText(/Your draft changes remain local/)
    const older = mixedWorkspace()
    older.review_rows[0].rows[0].display_label = 'Older row'
    await act(async () => read.resolve(older))
    expect(client.getQueryData<CurationWorkspace>(key)?.candidates[1].draft.fields[0].value).toBe('APOE2')
    expect(client.getQueryData(queryKey)).toEqual(workspace.review_rows)
    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
    expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).not.toHaveBeenCalled()
  })

  it('reopens a stale cached workspace with a single GET including its rows', async () => {
    const workspace = buildEnvelopeWorkspace()
    const client = createQueryClient()
    const stale = { updatedAt: Date.now() - 61_000 }
    client.setQueryData(['curation-workspace', 'session-1'], workspace, stale)
    const { queryKey } = curationWorkspaceEnvelopeReviewRowsQueryOptions(workspace)
    client.setQueryData(queryKey, workspace.review_rows, stale)
    const read = createDeferredPromise<CurationWorkspace>()
    serviceMocks.fetchCurationWorkspace.mockReturnValue(read.promise)

    renderPage('/curation/session-1', client)
    const reject = await screen.findByRole('button', { name: 'Reject record' })
    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
    expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).not.toHaveBeenCalled()
    const saved = { ...workspace.candidates[0], status: 'rejected' }
    const session = { ...workspace.session, session_version: workspace.session.session_version + 1 }
    const action = { action_id: 'rejected-on-reopen', action_type: 'candidate_rejected' }
    serviceMocks.submitCurationCandidateDecision.mockResolvedValue({ candidate: saved, session, action_log_entry: action })
    fireEvent.click(reject)
    const rejectDialog = await screen.findByRole('dialog', { name: 'Reject candidate?' })
    fireEvent.click(within(rejectDialog).getByRole('button', { name: 'Reject' }))
    const cachedStatus = () => client.getQueryData<CurationWorkspace>(['curation-workspace', 'session-1'])?.candidates[0].status
    await waitFor(() => expect(cachedStatus()).toBe('rejected'))
    await act(async () => read.resolve(workspace))
    expect(cachedStatus()).toBe('rejected')
    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
    expect(serviceMocks.submitCurationCandidateDecision).toHaveBeenCalledTimes(1)
    expect(serviceMocks.updateCurationSession).not.toHaveBeenCalled()
    expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).not.toHaveBeenCalled()
  })

  it.each(['decision first', 'refresh first'] as const)(
    'preserves background review and a confirmed decision regardless of reply order (%s)',
    async (order) => {
      const workspace = buildEnvelopeWorkspace()
      const candidate = workspace.candidates[0]
      const read = createDeferredPromise<CurationWorkspace>()
      const decision = createDeferredPromise<unknown>()
      serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(workspace).mockReturnValueOnce(read.promise)
      serviceMocks.submitCurationCandidateDecision.mockReturnValue(decision.promise)
      const { queryClient } = renderPage('/curation/session-1')
      const button = await screen.findByRole('button', { name: 'Reject record' })
      let refreshed: Promise<void>
      await act(async () => {
        refreshed = reviewCompletion.mock.lastCall![1](new AbortController().signal)
      })
      expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
      fireEvent.click(button)
      const rejectDialog = await screen.findByRole('dialog', { name: 'Reject candidate?' })
      fireEvent.click(within(rejectDialog).getByRole('button', { name: 'Reject' }))
      await waitFor(() => expect(serviceMocks.submitCurationCandidateDecision).toHaveBeenCalledTimes(1))

      const cached = () => queryClient.getQueryData<CurationWorkspace>(['curation-workspace', 'session-1'])
      const saved = { ...candidate, status: 'rejected' as const }
      const session = { ...workspace.session, session_version: 3 }
      const log = {
        action_id: 'confirmed-reject', session_id: session.session_id, candidate_id: candidate.candidate_id,
        action_type: 'candidate_rejected' as const, actor_type: 'user' as const, occurred_at: candidate.updated_at,
        changed_field_keys: [], evidence_anchor_ids: [], metadata: {},
      }
      const review = { ...workspace, validation_summary_projections: [], session: { ...session, session_version: 2 } }
      const reloaded = { ...review, candidates: [saved], session, action_log: [log] }
      const confirm = () => act(async () => decision.resolve({ candidate: saved, session, action_log_entry: log }))
      if (order === 'decision first') {
        await confirm()
        expect(cached()?.candidates[0].status).toBe('rejected')
        await act(async () => { read.resolve({ ...review, action_log: [log] }); await refreshed })
      } else {
        await act(async () => { read.resolve(reloaded); await refreshed })
        await confirm()
      }
      expect(cached()).toEqual(reloaded)
      expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
      expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).not.toHaveBeenCalled()
    },
  )

  it('shows a waived envelope blocker when its override policy does not allow waiver', async () => {
    const workspace = buildEnvelopeWorkspace()
    const envelopeSummary = (workspace.validation_summary_projections ?? []).find(
      (summary) => summary.object_id === null,
    )
    if (!envelopeSummary) {
      throw new Error('Expected the envelope validation summary fixture')
    }
    envelopeSummary.status = 'waived'
    envelopeSummary.open_finding_count = 0
    envelopeSummary.findings[0] = {
      ...envelopeSummary.findings[0],
      finding_status: 'waived',
      summary_status: 'waived',
      details: {
        validation_metadata: {
          blocking: true,
          required: true,
        },
      },
    }
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows.mockResolvedValue([
      buildEnvelopeReviewRows(),
    ])

    renderPage('/curation/session-1')

    expect(await screen.findByText(
      /Required envelope validation was unavailable\. All objects from this envelope are affected\./,
    )).toBeInTheDocument()
    expect(screen.getByText(
      'Validation details are read-only in this preview.',
    )).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Waive finding' })).not.toBeInTheDocument()
  })

  it('waits for a failed draft save to recover before creating and selecting one manual object', async () => {
    const workspace = mixedWorkspace()
    const refreshed = mixedWorkspace()
    const saved = refreshed.candidates[1]
    saved.draft.fields[0].value = 'APOE2'
    saved.draft.version = 2
    const manual = {
      ...saved, candidate_id: 'new-object', display_label: 'manual gene',
      draft: { ...saved.draft, candidate_id: 'new-object', draft_id: 'new-draft' },
    }
    refreshed.candidates.push(manual)
    serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(workspace).mockResolvedValue(refreshed)
    serviceMocks.createManualCurationCandidate.mockResolvedValue({ candidate: manual })
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: { ...refreshed.session, current_candidate_id: manual.candidate_id }, action_log_entry: null,
    })
    serviceMocks.autosaveCurationCandidateDraft.mockRejectedValue(new Error('offline'))
    const { queryClient } = renderPage('/curation/session-1/candidate-pending')
    await editPendingCandidate()
    await screen.findAllByText(/Your draft changes remain local/)
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    const dialog = await fillManualObject()
    const submit = within(dialog).getByRole('button', { name: 'Add object' })
    fireEvent.click(submit)
    await within(dialog).findByText(/Save your current edits/)
    expect(serviceMocks.createManualCurationCandidate).not.toHaveBeenCalled()
    const draftValue = () => queryClient.getQueryData<CurationWorkspace>(
      ['curation-workspace', 'session-1'],
    )?.candidates[1].draft.fields[0].value
    expect(draftValue()).toBe('APOE2')

    serviceMocks.autosaveCurationCandidateDraft.mockResolvedValue({ candidate: saved, draft: saved.draft })
    fireEvent.click(submit)
    await waitFor(() => expect(screen.getByTestId('location')).toHaveTextContent('/curation/session-1/new-object'))
    expect(await screen.findByRole('row', { selected: true })).toHaveTextContent('manual gene')
    expect(draftValue()).toBe('APOE2')
    expect(serviceMocks.createManualCurationCandidate).toHaveBeenCalledTimes(1)
    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
    expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).not.toHaveBeenCalled()
  })

  it('closes the manual object dialog after a confirmed creation even when the refresh fails', async () => {
    serviceMocks.fetchCurationWorkspace.mockResolvedValueOnce(buildEnvelopeWorkspace())
      .mockRejectedValueOnce(new Error('offline'))
    serviceMocks.createManualCurationCandidate.mockResolvedValue({ candidate: { candidate_id: 'new-object' } })
    renderPage('/curation/session-1')
    const dialog = await fillManualObject()
    const submit = within(dialog).getByRole('button', { name: 'Add object' })
    fireEvent.click(submit)
    await screen.findAllByText(/object was created.*offline/i)
    // A second click during the dialog's exit transition must not repeat the POST.
    fireEvent.click(submit)
    await waitFor(() => expect(dialog).not.toBeInTheDocument())
    expect(serviceMocks.createManualCurationCandidate).toHaveBeenCalledTimes(1)
  })

  it('creates a manual object from the envelope work pane toolbar', async () => {
    const user = userEvent.setup()
    const workspace = buildEnvelopeWorkspace()
    workspace.candidates[0].execution_receipt = {
      agent_id: 'agent-1', agent_key: 'ca_agent-1', agent_revision_id: 'saved-revision-1',
      revision: 2, fingerprint: 'sha256:fixture',
      output_contract: { output_state: 'structured_extraction', output_mode: 'domain', output_schema_key: 'gene' },
    }
    const templateField = workspace.candidates[0].draft.fields[0]
    workspace.candidates[0].draft.fields = [
      {
        ...templateField,
        field_key: 'expression_annotation_subject.gene_symbol',
        label: 'Gene symbol',
        value: 'TMEM67',
        seed_value: 'TMEM67',
      },
      {
        ...templateField,
        field_key: 'single_reference.reference_id',
        label: 'Reference',
        value: 'PMID:123456',
        seed_value: 'PMID:123456',
      },
    ]
    const manualCandidate = {
      ...workspace.candidates[0],
      candidate_id: 'candidate-manual-1',
      source: 'manual' as const,
      status: 'pending' as const,
      display_label: 'manual gene',
      projection_ref: null,
      draft: {
        ...workspace.candidates[0].draft,
        draft_id: 'draft-manual-1',
        candidate_id: 'candidate-manual-1',
      },
    }
    const refreshedWorkspace = {
      ...workspace,
      candidates: [...workspace.candidates, manualCandidate],
      active_candidate_id: 'candidate-manual-1',
      session: {
        ...workspace.session,
        current_candidate_id: 'candidate-manual-1',
      },
    }
    const refreshDeferred = createDeferredPromise<CurationWorkspace>()

    serviceMocks.fetchCurationWorkspace
      .mockResolvedValueOnce(workspace)
      .mockReturnValue(refreshDeferred.promise)
    serviceMocks.createManualCurationCandidate.mockResolvedValue({
      candidate: manualCandidate,
      session: refreshedWorkspace.session,
      action_log_entry: {
        action_id: 'action-manual-1',
        session_id: 'session-1',
        candidate_id: 'candidate-manual-1',
        draft_id: 'draft-manual-1',
        action_type: 'candidate_created',
        actor_type: 'user',
        occurred_at: '2026-05-10T12:20:00Z',
        changed_field_keys: ['entity_name', 'entity_type', 'species', 'topic'],
        evidence_anchor_ids: [],
        metadata: {},
      },
    })
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: refreshedWorkspace.session,
      action_log_entry: null,
    })

    renderPage('/curation/session-1')

    const dialog = await fillManualObject()
    await user.type(within(dialog).getByLabelText('Species'), 'NCBITaxon:7955')
    await user.type(within(dialog).getByLabelText('Topic'), 'gene expression')
    await user.click(within(dialog).getByRole('button', { name: 'Add object' }))

    await waitFor(() => {
      expect(serviceMocks.createManualCurationCandidate).toHaveBeenCalledWith({
        session_id: 'session-1',
        agent_revision_id: 'saved-revision-1',
        adapter_key: 'entity_adapter',
        source: 'manual',
        display_label: 'manual gene',
        draft: expect.objectContaining({
          candidate_id: expect.stringContaining('manual-candidate-'),
          metadata: expect.objectContaining({
            manual_object: {
              entity_name: 'manual gene',
              entity_type: 'ATP:0000005',
              species: 'NCBITaxon:7955',
              topic: 'gene expression',
            },
          }),
          fields: expect.arrayContaining([
            expect.objectContaining({
              field_key: 'expression_annotation_subject.gene_symbol',
              value: 'manual gene',
            }),
            expect.objectContaining({
              field_key: 'single_reference.reference_id',
              value: null,
            }),
          ]),
        }),
        evidence_anchors: [],
      })
    })
    await waitFor(() => {
      expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(2)
    })
    expect(serviceMocks.updateCurationSession).not.toHaveBeenCalledWith({
      session_id: 'session-1',
      current_candidate_id: 'candidate-manual-1',
    })

    await act(async () => {
      refreshDeferred.resolve(refreshedWorkspace)
      await refreshDeferred.promise
    })

    await waitFor(() => {
      expect(serviceMocks.fetchCurationWorkspace).toHaveBeenLastCalledWith('session-1', { signal: undefined })
    })
    await waitFor(() => {
      expect(serviceMocks.updateCurationSession).toHaveBeenCalledWith({
        session_id: 'session-1',
        expected_session_version: 1,
        intent_owner: expect.any(String),
        intent_generation: expect.any(Number),
        current_candidate_id: 'candidate-manual-1',
      }, { signal: expect.any(AbortSignal) })
    })
    await waitFor(() => {
      expect(screen.getByTestId('location')).toHaveTextContent(
        '/curation/session-1/candidate-manual-1',
      )
    })
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Add object' })).not.toBeInTheDocument()
    })
    expect(screen.getByTestId('horizontal-grid-context-candidate-manual-1')).toHaveTextContent(
      'manual gene',
    )
    expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).not.toHaveBeenCalled()
  })

  it('counts mixed candidate findings once and excludes stale envelope revisions', async () => {
    const workspace = buildEnvelopeWorkspace()
    const summary = workspace.validation_summary_projections![0]
    workspace.validation_summary_projections!.push({
      ...summary,
      summary_id: 'stale-summary',
      envelope_revision: 3,
      open_finding_count: 10,
    })
    workspace.candidates.push({
      ...buildWorkspace().candidates[0],
      projection_ref: null,
      validation_summary_projections: [{
        ...summary,
        summary_id: 'non-envelope-summary',
        open_finding_count: 2,
      }],
    })
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    renderPage('/curation/session-1')

    expect(await screen.findByTestId('horizontal-grid-context-candidate-tmem67')).toBeInTheDocument()
    expect(screen.getByLabelText('Authoritative validation summary')).toHaveTextContent('3 open findings')
  })

  it('reports missing live rows in a successful response without rendering decision fields', async () => {
    serviceMocks.fetchCurationWorkspace.mockResolvedValue({ ...buildEnvelopeWorkspace(), review_rows: [{ ...buildEnvelopeReviewRows(), row_count: 0, rows: [] }] })
    renderPage('/curation/session-1')

    expect(await screen.findByText('Review fields are unavailable for one or more objects.')).toBeInTheDocument()
    expect(screen.getByLabelText('Authoritative validation summary')).toHaveTextContent('1 open findings')
    expect(screen.queryByTestId('horizontal-grid-context-candidate-tmem67')).not.toBeInTheDocument()
  })

  it.each(['accept', 'reject'] as const)('merges one confirmed %s into the workspace without fetching', async (action) => {
    const workspace = buildEnvelopeWorkspace()
    const candidate = workspace.candidates[0]
    const tag = {
      tag_id: candidate.candidate_id, entity_name: 'Example', entity_type: 'example',
      decision: candidate.status, source: 'ai' as const, db_status: 'validated' as const,
      db_entity_id: null, evidence: null, notes: null, species: '', topic: '',
    }
    workspace.entity_tags = [tag]
    candidate.has_active_validators = false
    candidate.validation_summary_projections = []
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    const pending = createDeferredPromise<unknown>()
    serviceMocks.submitCurationCandidateDecision.mockReturnValue(pending.promise)
    const { queryClient } = renderPage('/curation/session-1')
    const button = await screen.findByRole('button', {
      name: action === 'accept' ? 'Accept record' : 'Reject record',
    })
    fireEvent.click(button)
    if (action === 'reject') {
      const rejectDialog = await screen.findByRole('dialog', { name: 'Reject candidate?' })
      fireEvent.click(within(rejectDialog).getByRole('button', { name: 'Reject' }))
    }
    await waitFor(() => expect(serviceMocks.submitCurationCandidateDecision).toHaveBeenCalledTimes(1))
    const cached = () => queryClient.getQueryData<CurationWorkspace>(['curation-workspace', 'session-1'])
    expect(button).toBeDisabled()
    expect(cached()?.candidates[0].status).toBe('pending')
    const saved = { ...candidate, status: action === 'accept' ? 'accepted' : 'rejected' }
    const log = { action_id: 'decision-1', action_type: `candidate_${saved.status}` }
    const session = { ...workspace.session, session_version: workspace.session.session_version + 1 }
    const savedTag = { ...tag, decision: saved.status }
    await act(async () => pending.resolve({ candidate: saved, session, entity_tag: savedTag, action_log_entry: log }))
    expect(cached()).toEqual({
      ...workspace, candidates: [saved], entity_tags: [savedTag], session, active_candidate_id: session.current_candidate_id,
      action_log: [...workspace.action_log, log],
    })
    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
    expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).not.toHaveBeenCalled()
    expect(serviceMocks.updateCurationSession).not.toHaveBeenCalled()
  })

  it('keeps the candidate pending and allows retry after a decision fails', async () => {
    const workspace = buildEnvelopeWorkspace()
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.submitCurationCandidateDecision.mockRejectedValue(new Error('Decision failed'))
    renderPage('/curation/session-1')
    const button = await screen.findByRole('button', { name: 'Reject record' })
    fireEvent.click(button)
    const rejectDialog = await screen.findByRole('dialog', { name: 'Reject candidate?' })
    fireEvent.click(within(rejectDialog).getByRole('button', { name: 'Reject' }))
    expect(await screen.findByText('Decision failed')).toBeInTheDocument()
    expect(button).toBeEnabled()
    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
    expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).not.toHaveBeenCalled()
  })

  it('renders the workspace header with document info', async () => {
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(buildWorkspace())

    renderPage('/curation/session-1')

    await waitFor(() => {
      expect(screen.getByRole('heading', { name: 'Workspace Document' })).toBeInTheDocument()
    })

    const metaLine = screen.getByTestId('workspace-metadata-line')
    expect(metaLine).toHaveTextContent('PMID:123456')
    expect(metaLine).toHaveTextContent('Entity')
    expect(
      screen.getByRole('link', { name: /back to inventory/i }),
    ).toHaveAttribute('href', '/curation')
  })

  it('offers benchmark snapshots for persisted pending envelopes regardless of validation state', async () => {
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(buildEnvelopeWorkspace())

    renderPage('/curation/session-1')

    const exportBtn = await screen.findByRole('button', { name: 'Export' })
    await userEvent.click(exportBtn)
    await userEvent.click(screen.getByRole('menuitem', { name: 'Send snapshot to Benchmark' }))

    expect(await screen.findByRole('dialog', { name: 'Send snapshot to Benchmark' })).toBeInTheDocument()
    expect(screen.getByRole('combobox', { name: 'Persisted envelope' })).toHaveTextContent(
      'tmem67-envelope · revision 4',
    )
    expect(screen.getByText(/Validation and approval status do not affect eligibility/)).toBeInTheDocument()
    expect(serviceMocks.fetchBenchmarkDestinations).toHaveBeenCalledTimes(1)
  })

  it('downloads the format advertised by the adapter and reports blocked reviews', async () => {
    const workspace = buildWorkspace()
    workspace.session.workspace_download_formats = { bundle: 'JSON', table: 'TSV' }
    // A saved manual edit keeps dirty=true when its value differs from its seed.
    const savedField = workspace.candidates[1].draft.fields[0]
    savedField.value = 'APOE2'
    savedField.dirty = true
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    const createObjectURL = vi.fn(() => 'blob:accepted-tags')
    const revokeObjectURL = vi.fn()
    const downloads: string[] = []
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      downloads.push(this.download)
    })
    vi.stubGlobal('URL', class extends URL {
      static createObjectURL = createObjectURL
      static revokeObjectURL = revokeObjectURL
    })
    try {
      serviceMocks.fetchSubmissionPreview.mockResolvedValueOnce({
        submission: {
          readiness: [{ ready: true, blocking_reasons: [] }],
          payload: { payload_text: 'accepted tag', filename: 'accepted.tsv', content_type: 'text/tab-separated-values' },
        },
      }).mockResolvedValueOnce({
        submission: { readiness: [{ ready: false, blocking_reasons: ['The selection changed.'] }], payload: null },
      })
      renderPage('/curation/session-1')
      const exportBtn = await screen.findByRole('button', { name: 'Export' })
      await userEvent.click(exportBtn)
      const tsvItem = screen.getByRole('menuitem', { name: /Download TSV/i })
      expect(tsvItem).not.toHaveAttribute('aria-disabled', 'true')
      await userEvent.click(tsvItem)
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledWith({
        session_id: 'session-1', mode: 'export', target_key: 'table', include_payload: true,
        expected_envelope_revisions: {},
      })
      expect(createObjectURL).toHaveBeenCalledWith(expect.objectContaining({ type: 'text/tab-separated-values' }))
      expect(downloads).toEqual(['accepted.tsv'])
      expect(revokeObjectURL).toHaveBeenCalledWith('blob:accepted-tags')

      await userEvent.click(screen.getByRole('button', { name: 'Export' }))
      await userEvent.click(screen.getByRole('menuitem', { name: /Download JSON/i }))
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenLastCalledWith(expect.objectContaining({ target_key: 'bundle' }))
      expect(await screen.findByText('The selection changed.')).toBeInTheDocument()
      expect(click).toHaveBeenCalledTimes(1)
      expect(serviceMocks.executeCurationSubmission).not.toHaveBeenCalled()
    } finally {
      click.mockRestore()
      vi.unstubAllGlobals()
    }
  })

  it('shows a work-in-progress message instead of loading submission preview', async () => {
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(buildWorkspace())

    renderPage('/curation/session-1')

    const moreBtn = await screen.findByRole('button', { name: 'Session actions' })
    fireEvent.click(moreBtn)
    fireEvent.click(screen.getByRole('menuitem', { name: 'Preview submission' }))

    expect(screen.getByRole('dialog', { name: 'Submission preview is in progress' })).toBeInTheDocument()
    expect(screen.getByText(/Submission preview and submission actions are a work in progress/)).toBeInTheDocument()
    expect(screen.getByText(/continue reviewing and editing objects here/)).toBeInTheDocument()
    expect(screen.queryByText(/continue reviewing and validating objects here/)).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Submit mode' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Refresh preview' })).not.toBeInTheDocument()
    expect(serviceMocks.fetchSubmissionPreview).not.toHaveBeenCalled()
    expect(serviceMocks.executeCurationSubmission).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: 'OK' }))

    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Submission preview is in progress' })).not.toBeInTheDocument()
    })
  })

  it('initializes the viewer with the paper\'s files after hydration', async () => {
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(buildWorkspace())

    renderPage('/curation/session-1/candidate-accepted')

    await waitFor(() => {
      expect(serviceMocks.showPaperFilesInViewer).toHaveBeenCalledWith(
        'document-1',
        [singleMainPdfFile({ documentId: 'document-1' })],
        { ownerToken: 'curation:session-1' },
      )
    })
  })

  function buildWorkspaceWithFiles(files: ViewerFile[]): CurationWorkspace {
    const workspace = buildWorkspace()
    return {
      ...workspace,
      session: {
        ...workspace.session,
        // What the session serializer sends for a text paper: no PDF and no pages.
        document: { ...workspace.session.document, pdf_url: null, viewer_url: null, page_count: null, files },
      },
    }
  }

  const textPaperFiles = [singleMainTextFile({ documentId: 'document-1' })]

  // #1089 and #1090: a text paper never leaves the previous paper in the shared viewer.
  // Since P9b the text paper is sent with its text file, which replaces what was shown.
  it('sends a text paper\'s text file to the shared viewer instead of skipping it', async () => {
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(buildWorkspaceWithFiles(textPaperFiles))

    renderPage('/curation/session-1/candidate-accepted')

    await waitFor(() => {
      expect(serviceMocks.showPaperFilesInViewer).toHaveBeenCalledWith(
        'document-1',
        textPaperFiles,
        { ownerToken: 'curation:session-1' },
      )
    })
  })

  // #1094: a paper that holds supplements only.
  it('sends a paper without a main file with its supplements', async () => {
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(
      buildWorkspaceWithFiles(SUPPLEMENTS_ONLY_PAYLOAD.files),
    )

    renderPage('/curation/session-1/candidate-accepted')

    await waitFor(() => {
      expect(serviceMocks.showPaperFilesInViewer).toHaveBeenCalledWith(
        'document-1',
        SUPPLEMENTS_ONLY_PAYLOAD.files,
        { ownerToken: 'curation:session-1' },
      )
    })
  })

  it('loads a PDF paper normally after a text paper session', async () => {
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(buildWorkspaceWithFiles(textPaperFiles))
    const textView = renderPage('/curation/session-1/candidate-accepted')
    await waitFor(() => expect(serviceMocks.showPaperFilesInViewer).toHaveBeenCalled())
    textView.unmount()

    serviceMocks.fetchCurationWorkspace.mockResolvedValue(buildWorkspace())
    renderPage('/curation/session-1/candidate-accepted')

    await waitFor(() => {
      expect(serviceMocks.showPaperFilesInViewer).toHaveBeenLastCalledWith(
        'document-1',
        [singleMainPdfFile({ documentId: 'document-1' })],
        { ownerToken: 'curation:session-1' },
      )
    })
  })

  it('restores the route-selected candidate into the horizontal grid', async () => {
    const workspace = buildWorkspace()
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: {
        ...workspace.session,
        current_candidate_id: 'candidate-pending',
      },
      action_log_entry: null,
    })

    renderPage('/curation/session-1/candidate-pending')

    await waitFor(() => expect(
      screen.getByTestId('horizontal-grid-context-candidate-pending'),
    ).toHaveAttribute('aria-pressed', 'true'))
    expect(screen.getAllByText('Pending candidate').length).toBeGreaterThan(0)
    expect(screen.getByTestId('location')).toHaveTextContent(
      '/curation/session-1/candidate-pending',
    )
  })

  it('links a scoped PDF highlight action to candidate selection, field scrolling, focus, and highlight', async () => {
    const workspace = buildWorkspace()
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: {
        ...workspace.session,
        current_candidate_id: 'candidate-pending',
      },
      action_log_entry: null,
    })

    renderPage('/curation/session-1/candidate-accepted')

    expect(await screen.findByTestId('horizontal-grid-context-candidate-accepted')).toHaveAttribute(
      'aria-pressed',
      'true',
    )

    act(() => {
      dispatchPDFViewerEvidenceAnchorSelected(
        'anchor-1',
        'document-1',
        'curation:session-1',
      )
    })

    const pendingField = document.querySelector<HTMLElement>(
      'tr[data-candidate-id="candidate-pending"] [data-field-key="gene_symbol"]',
    )
    expect(pendingField).not.toBeNull()
    await waitFor(() => {
      expect(pendingField).toHaveFocus()
      expect(pendingField).toHaveClass(PDF_TO_FORM_HIGHLIGHT_CLASSNAME)
      expect(HTMLElement.prototype.scrollIntoView).toHaveBeenCalledWith({
        behavior: 'smooth',
        block: 'center',
        inline: 'nearest',
      })
    })
    expect(screen.getByTestId('location')).toHaveTextContent(
      '/curation/session-1/candidate-pending',
    )
  })

  it('ignores stale workspace events and anchors without an authoritative field mapping', async () => {
    const workspace = buildWorkspace()
    workspace.candidates[1].evidence_anchors[0].field_keys = ['removed_field']
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)

    renderPage('/curation/session-1/candidate-accepted')

    expect(await screen.findByTestId('horizontal-grid-context-candidate-accepted')).toHaveAttribute(
      'aria-pressed',
      'true',
    )

    act(() => {
      dispatchPDFViewerEvidenceAnchorSelected(
        'anchor-2',
        'document-from-previous-session',
        'curation:previous-session',
      )
      dispatchPDFViewerEvidenceAnchorSelected(
        'anchor-1',
        'document-1',
        'curation:session-1',
      )
    })

    expect(screen.getByTestId('horizontal-grid-context-candidate-accepted')).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    expect(screen.getByTestId('location')).toHaveTextContent(
      '/curation/session-1/candidate-accepted',
    )
    expect(HTMLElement.prototype.scrollIntoView).not.toHaveBeenCalled()
  })

  it('keeps one evidence listener across candidate route changes and removes it on unmount', async () => {
    const workspace = buildWorkspace()
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: {
        ...workspace.session,
        current_candidate_id: 'candidate-pending',
      },
      action_log_entry: null,
    })
    const addEventListenerSpy = vi.spyOn(window, 'addEventListener')
    const removeEventListenerSpy = vi.spyOn(window, 'removeEventListener')
    const rendered = renderPage('/curation/session-1/candidate-accepted')

    expect(await screen.findByTestId('horizontal-grid-context-candidate-accepted')).toBeInTheDocument()
    const evidenceListenerAdds = () => addEventListenerSpy.mock.calls.filter(
      ([eventName]) => eventName === 'pdf-viewer-evidence-anchor-selected',
    )
    const evidenceListenerRemovals = () => removeEventListenerSpy.mock.calls.filter(
      ([eventName]) => eventName === 'pdf-viewer-evidence-anchor-selected',
    )
    expect(evidenceListenerAdds()).toHaveLength(1)

    act(() => {
      dispatchPDFViewerEvidenceAnchorSelected(
        'anchor-1',
        'document-1',
        'curation:session-1',
      )
    })
    await waitFor(() => {
      expect(screen.getByTestId('location')).toHaveTextContent(
        '/curation/session-1/candidate-pending',
      )
    })
    expect(evidenceListenerAdds()).toHaveLength(1)
    expect(evidenceListenerRemovals()).toHaveLength(0)
    expect(screen.getByTestId('horizontal-grid-context-candidate-pending')).toHaveAttribute(
      'aria-pressed',
      'true',
    )

    rendered.unmount()

    expect(evidenceListenerRemovals()).toHaveLength(1)
    expect(evidenceListenerRemovals()[0][1]).toBe(evidenceListenerAdds()[0][1])
  })

  it('patches active envelope fields from the horizontal grid editor with revision and before value', async () => {
    const workspace = buildWorkspace()
    const envelopeCandidate = {
      ...workspace.candidates[0],
      projection_ref: {
        envelope_id: 'envelope-1',
        object_id: 'object-1',
        envelope_revision: 5,
      },
      draft: {
        ...workspace.candidates[0].draft,
        fields: [
          {
            ...workspace.candidates[0].draft.fields[0],
            metadata: {
              source_field_path: 'gene.symbol',
            },
          },
        ],
      },
    }
    const patchedCandidate = {
      ...envelopeCandidate,
      projection_ref: {
        envelope_id: 'envelope-1',
        object_id: 'object-1',
        envelope_revision: 6,
      },
      draft: {
        ...envelopeCandidate.draft,
        version: 2,
        fields: [
          {
            ...envelopeCandidate.draft.fields[0],
            value: 'BRCA2',
            seed_value: 'BRCA2',
            dirty: false,
            stale_validation: true,
          },
        ],
      },
    }
    const envelopeWorkspace: CurationWorkspace = {
      ...workspace,
      candidates: [patchedCandidate, workspace.candidates[1]],
      active_candidate_id: 'candidate-accepted',
    }

    const reviewRows = buildEnvelopeReviewRows()
    const initialRows = [{
      ...reviewRows,
      envelope_id: 'envelope-1',
      envelope_revision: 5,
      rows: [{
        ...reviewRows.rows[0],
        envelope_id: 'envelope-1',
        envelope_revision: 5,
        object_id: 'object-1',
        display_label: 'Accepted candidate',
      }],
    }]
    serviceMocks.fetchCurationWorkspace.mockResolvedValue({
      ...workspace,
      review_rows: initialRows,
      candidates: [envelopeCandidate, workspace.candidates[1]],
      active_candidate_id: 'candidate-accepted',
    })
    serviceMocks.patchCurationEnvelopeField.mockResolvedValue({
      accepted: true,
      envelope_id: 'envelope-1',
      previous_revision: 5,
      envelope_revision: 6,
      object_id: 'object-1',
      object_type: 'gene',
      field_path: 'gene.symbol',
      operation: 'replace',
      before: 'BRCA1',
      value: 'BRCA2',
      projection_ref: patchedCandidate.projection_ref,
      candidates: [patchedCandidate],
      session: envelopeWorkspace.session,
      action_log_entry: null,
      history_event_ids: ['history-1'],
    })

    renderPage('/curation/session-1/candidate-accepted')

    const activeRow = await screen.findByRole('row', { name: /Accepted candidate/i })
    fireEvent.click(within(activeRow).getByRole('button', { name: /^Edit Gene symbol:/ }))
    expect(await screen.findByRole('dialog', { name: 'Edit Gene symbol' })).toBeInTheDocument()

    fireEvent.change(screen.getByLabelText('Gene symbol'), {
      target: { value: 'BRCA2' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save value' }))

    await waitFor(() => {
      expect(serviceMocks.patchCurationEnvelopeField).toHaveBeenCalledWith({
        session_id: 'session-1',
        envelope_id: 'envelope-1',
        expected_revision: 5,
        object_id: 'object-1',
        field_path: 'gene.symbol',
        operation: 'replace',
        before: 'BRCA1',
        value: 'BRCA2',
      }, {
        keepalive: undefined,
      })
    })
    expect(serviceMocks.autosaveCurationCandidateDraft).not.toHaveBeenCalled()
  })

  it('offers a link for a paper with no reference and leaves Accept unaffected', async () => {
    const workspace = buildWorkspace()
    workspace.candidates[1] = { ...workspace.candidates[1], has_active_validators: false }
    documentSourceMock.fetchDocumentSourceProviderConfiguration.mockResolvedValue({
      provider: 'fixture_source',
      importEnabled: true,
      presentation: { displayLabel: 'Fixture Source', referenceLabelPriority: null },
    })
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: workspace.session,
      action_log_entry: null,
    })

    renderPage('/curation/session-1/candidate-pending')

    expect(await screen.findByText('Not linked to Fixture Source')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Link to Fixture Source' })).toBeEnabled()
    const pendingRow = screen.getByRole('row', { name: /Pending candidate/i })
    expect(within(pendingRow).getByRole('button', { name: 'Accept record' })).toBeEnabled()
  })

  it('links a document reference from the Curation Review header via the shared control and refreshes workspace', async () => {
    const workspace = buildWorkspace()
    const linkedWorkspace = buildWorkspace()
    linkedWorkspace.session.document = {
      ...linkedWorkspace.session.document,
      reference_curie: 'AGRKB:101000000055784',
      reference_source: 'curator_link',
      pmid: '23970418',
    }
    documentSourceMock.fetchDocumentSourceProviderConfiguration.mockResolvedValue({
      provider: 'fixture_source',
      importEnabled: true,
      presentation: { displayLabel: 'Fixture Source', shortLabel: 'FIX', referenceLabelPriority: null },
    })
    serviceMocks.fetchCurationWorkspace
      .mockResolvedValueOnce(workspace)
      .mockResolvedValueOnce(linkedWorkspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: workspace.session,
      action_log_entry: null,
    })
    serviceMocks.findDocumentReference.mockResolvedValue({
      status: 'found',
      message: 'Found.',
      reference_curie: 'AGRKB:101000000055784',
      reference_title: 'Canonical Linked Paper',
      external_ids: { pmid: '23970418' },
    })
    serviceMocks.linkDocumentReference.mockResolvedValue({
      status: 'linked',
      message: 'Linked.',
      reference_curie: 'AGRKB:101000000055784',
    })

    renderPage('/curation/session-1/candidate-pending')

    fireEvent.click(await screen.findByRole('button', { name: 'Link to Fixture Source' }))
    fireEvent.change(await screen.findByLabelText('Identifier'), { target: { value: 'PMID:23970418' } })
    fireEvent.click(screen.getByRole('button', { name: 'Find' }))
    expect(await screen.findByText('Canonical Linked Paper')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Link this paper' }))

    await waitFor(() => {
      expect(serviceMocks.findDocumentReference).toHaveBeenCalledWith('session-1', 'PMID:23970418')
      expect(serviceMocks.linkDocumentReference).toHaveBeenCalledWith('session-1', 'PMID:23970418')
      expect(screen.getByText('Fixture Source: AGRKB:101000000055784')).toBeInTheDocument()
    })
  })

  it('merges only refreshed reference fields on cross-tab broadcast without overwriting current candidates or in-flight edits', async () => {
    const channels = new Set<FakeBroadcastChannel>()
    class FakeBroadcastChannel {
      readonly name: string
      private listeners = new Set<(event: MessageEvent<unknown>) => void>()

      constructor(name: string) {
        this.name = name
        channels.add(this)
      }

      addEventListener(type: string, listener: (event: MessageEvent<unknown>) => void) {
        if (type === 'message') {
          this.listeners.add(listener)
        }
      }

      removeEventListener(type: string, listener: (event: MessageEvent<unknown>) => void) {
        if (type === 'message') {
          this.listeners.delete(listener)
        }
      }

      postMessage(data: unknown) {
        for (const target of channels) {
          if (target !== this && target.name === this.name) {
            for (const listener of target.listeners) {
              listener({ data } as MessageEvent<unknown>)
            }
          }
        }
      }

      close() {
        channels.delete(this)
      }
    }

    vi.stubGlobal('BroadcastChannel', FakeBroadcastChannel)
    try {
      const workspace = buildWorkspace()
      const linkedWorkspace = buildWorkspace()
      linkedWorkspace.session = {
        ...linkedWorkspace.session,
        session_version: workspace.session.session_version + 1,
        document: {
          ...linkedWorkspace.session.document,
          reference_curie: 'AGRKB:101000000055784',
          reference_source: 'curator_link',
          pmid: '23970418',
        },
      }
      // Simulate stale/different candidate data on the server snapshot to prove candidate edits are preserved.
      linkedWorkspace.candidates = linkedWorkspace.candidates.map((candidate) => ({
        ...candidate,
        display_label: 'Server Overwrite Label That Must Not Replace Local Candidates',
      }))

      documentSourceMock.fetchDocumentSourceProviderConfiguration.mockResolvedValue({
        provider: 'fixture_source',
        importEnabled: true,
        presentation: { displayLabel: 'Fixture Source', shortLabel: 'FIX', referenceLabelPriority: null },
      })
      serviceMocks.fetchCurationWorkspace
        .mockResolvedValueOnce(workspace)
        .mockResolvedValueOnce(linkedWorkspace)
      serviceMocks.updateCurationSession.mockResolvedValue({
        session: workspace.session,
        action_log_entry: null,
      })

      renderPage('/curation/session-1/candidate-pending')
      expect(await screen.findByText('Not linked to Fixture Source')).toBeInTheDocument()

      const remoteChannel = new FakeBroadcastChannel('ai-curation:document-reference')
      remoteChannel.postMessage({
        type: 'document-reference-changed',
        documentId: workspace.session.document.document_id,
        senderId: 'other-tab-id',
      })
      remoteChannel.close()

      expect(await screen.findByText('Fixture Source: AGRKB:101000000055784')).toBeInTheDocument()
      expect(
        screen.queryByText('Server Overwrite Label That Must Not Replace Local Candidates'),
      ).not.toBeInTheDocument()
      const pendingRow = screen.getByRole('row', { name: /Pending candidate/i })
      expect(within(pendingRow).getByRole('button', { name: 'Accept record' })).toBeInTheDocument()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('dismisses unlink confirmation and updates the displayed reference if fresh workspace fetch shows a relink', async () => {
    const workspaceA = buildWorkspace()
    workspaceA.session = {
      ...workspaceA.session,
      document: {
        ...workspaceA.session.document,
        reference_curie: 'AGRKB:101000000000001',
        reference_source: 'curator_link',
        provider_supplement_count: 0,
      },
    }
    const workspaceB = buildWorkspace()
    workspaceB.session = {
      ...workspaceB.session,
      session_version: workspaceA.session.session_version + 1,
      document: {
        ...workspaceB.session.document,
        reference_curie: 'AGRKB:101000000000002',
        reference_source: 'curator_link',
        provider_supplement_count: 1,
      },
    }

    documentSourceMock.fetchDocumentSourceProviderConfiguration.mockResolvedValue({
      provider: 'fixture_source',
      importEnabled: true,
      presentation: { displayLabel: 'Fixture Source', shortLabel: 'FIX', referenceLabelPriority: null },
    })
    serviceMocks.fetchCurationWorkspace
      .mockResolvedValueOnce(workspaceA)
      .mockResolvedValueOnce(workspaceB)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: workspaceA.session,
      action_log_entry: null,
    })

    renderPage('/curation/session-1/candidate-pending')
    expect(await screen.findByText('Fixture Source: AGRKB:101000000000001')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Unlink' }))

    await waitFor(() => {
      expect(screen.getByText('Fixture Source: AGRKB:101000000000002')).toBeInTheDocument()
      expect(screen.queryByText('Unlink this paper?')).not.toBeInTheDocument()
    })
    expect(serviceMocks.unlinkDocumentReference).not.toHaveBeenCalled()
  })

  it('discards a late older-version unlink refresh after a newer cross-tab broadcast updates the reference', async () => {
    const channels = new Set<FakeBroadcastChannel>()
    class FakeBroadcastChannel {
      readonly name: string
      private listeners = new Set<(event: MessageEvent<unknown>) => void>()

      constructor(name: string) {
        this.name = name
        channels.add(this)
      }

      addEventListener(type: string, listener: (event: MessageEvent<unknown>) => void) {
        if (type === 'message') {
          this.listeners.add(listener)
        }
      }

      removeEventListener(type: string, listener: (event: MessageEvent<unknown>) => void) {
        if (type === 'message') {
          this.listeners.delete(listener)
        }
      }

      postMessage(data: unknown) {
        for (const target of channels) {
          if (target !== this && target.name === this.name) {
            for (const listener of target.listeners) {
              listener({ data } as MessageEvent<unknown>)
            }
          }
        }
      }

      close() {
        channels.delete(this)
      }
    }

    vi.stubGlobal('BroadcastChannel', FakeBroadcastChannel)
    try {
      const workspaceA = buildWorkspace()
      workspaceA.session = {
        ...workspaceA.session,
        session_version: 1,
        document: {
          ...workspaceA.session.document,
          reference_curie: 'AGRKB:101000000000001',
          reference_source: 'curator_link',
          provider_supplement_count: 0,
        },
      }
      const workspaceB = buildWorkspace()
      workspaceB.session = {
        ...workspaceB.session,
        session_version: 3,
        document: {
          ...workspaceB.session.document,
          reference_curie: 'AGRKB:101000000000002',
          reference_source: 'curator_link',
          provider_supplement_count: 1,
        },
      }

      let resolveOpeningFetch!: (value: typeof workspaceA) => void
      const openingFetchPromise = new Promise<typeof workspaceA>((resolve) => {
        resolveOpeningFetch = resolve
      })

      documentSourceMock.fetchDocumentSourceProviderConfiguration.mockResolvedValue({
        provider: 'fixture_source',
        importEnabled: true,
        presentation: { displayLabel: 'Fixture Source', shortLabel: 'FIX', referenceLabelPriority: null },
      })
      serviceMocks.fetchCurationWorkspace
        .mockResolvedValueOnce(workspaceA)
        .mockReturnValueOnce(openingFetchPromise)
        .mockResolvedValueOnce(workspaceB)
      serviceMocks.updateCurationSession.mockResolvedValue({
        session: workspaceA.session,
        action_log_entry: null,
      })

      renderPage('/curation/session-1/candidate-pending')
      expect(await screen.findByText('Fixture Source: AGRKB:101000000000001')).toBeInTheDocument()

      // Open unlink (starts opening GET which stays pending at version 1).
      fireEvent.click(screen.getByRole('button', { name: 'Unlink' }))
      await screen.findByText('Unlink this paper?')

      // Meanwhile a cross-tab broadcast triggers a newer GET resolving B at version 3.
      const remoteChannel = new FakeBroadcastChannel('ai-curation:document-reference')
      remoteChannel.postMessage({
        type: 'document-reference-changed',
        documentId: workspaceA.session.document.document_id,
        senderId: 'other-tab-id',
      })
      remoteChannel.close()

      await waitFor(() => {
        expect(screen.getByText('Fixture Source: AGRKB:101000000000002')).toBeInTheDocument()
        expect(screen.queryByText('Unlink this paper?')).not.toBeInTheDocument()
      })

      // Now the older opening GET resolves with A at version 1; it must NOT restore A.
      resolveOpeningFetch(workspaceA)
      await waitFor(() => {
        expect(screen.getByText('Fixture Source: AGRKB:101000000000002')).toBeInTheDocument()
      })
      expect(screen.queryByText('Fixture Source: AGRKB:101000000000001')).not.toBeInTheDocument()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('prefers a higher session_version over request order when broadcast and unlink refresh race', async () => {
    const channels = new Set<FakeBroadcastChannel>()
    class FakeBroadcastChannel {
      readonly name: string
      private listeners = new Set<(event: MessageEvent<unknown>) => void>()

      constructor(name: string) {
        this.name = name
        channels.add(this)
      }

      addEventListener(type: string, listener: (event: MessageEvent<unknown>) => void) {
        if (type === 'message') {
          this.listeners.add(listener)
        }
      }

      removeEventListener(type: string, listener: (event: MessageEvent<unknown>) => void) {
        if (type === 'message') {
          this.listeners.delete(listener)
        }
      }

      postMessage(data: unknown) {
        for (const target of channels) {
          if (target !== this && target.name === this.name) {
            for (const listener of target.listeners) {
              listener({ data } as MessageEvent<unknown>)
            }
          }
        }
      }

      close() {
        channels.delete(this)
      }
    }

    vi.stubGlobal('BroadcastChannel', FakeBroadcastChannel)
    try {
      const workspaceA = buildWorkspace()
      workspaceA.session = {
        ...workspaceA.session,
        session_version: 1,
        document: {
          ...workspaceA.session.document,
          reference_curie: 'AGRKB:101000000000001',
          reference_source: 'curator_link',
          provider_supplement_count: 0,
        },
      }
      const workspaceB = buildWorkspace()
      workspaceB.session = {
        ...workspaceB.session,
        session_version: 2,
        document: {
          ...workspaceB.session.document,
          reference_curie: 'AGRKB:101000000000002',
          reference_source: 'curator_link',
          provider_supplement_count: 1,
        },
      }

      let resolveBroadcastFetch!: (value: typeof workspaceB) => void
      const broadcastFetchPromise = new Promise<typeof workspaceB>((resolve) => {
        resolveBroadcastFetch = resolve
      })

      documentSourceMock.fetchDocumentSourceProviderConfiguration.mockResolvedValue({
        provider: 'fixture_source',
        importEnabled: true,
        presentation: { displayLabel: 'Fixture Source', shortLabel: 'FIX', referenceLabelPriority: null },
      })
      serviceMocks.fetchCurationWorkspace
        .mockResolvedValueOnce(workspaceA)
        .mockReturnValueOnce(broadcastFetchPromise)
        .mockResolvedValueOnce(workspaceA)
      serviceMocks.updateCurationSession.mockResolvedValue({
        session: workspaceA.session,
        action_log_entry: null,
      })

      renderPage('/curation/session-1/candidate-pending')
      expect(await screen.findByText('Fixture Source: AGRKB:101000000000001')).toBeInTheDocument()

      // Broadcast starts first (seq 1) and stays pending while carrying newer version 2 (B).
      const remoteChannel = new FakeBroadcastChannel('ai-curation:document-reference')
      remoteChannel.postMessage({
        type: 'document-reference-changed',
        documentId: workspaceA.session.document.document_id,
        senderId: 'other-tab-id',
      })
      remoteChannel.close()

      // Unlink starts second (seq 2) and resolves first with older version 1 (A).
      fireEvent.click(screen.getByRole('button', { name: 'Unlink' }))
      expect(await screen.findByText('Unlink this paper?')).toBeInTheDocument()
      await waitFor(() => expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(3))

      // Earlier-issued broadcast now resolves with newer version 2 (B); higher version MUST win and dismiss dialog.
      resolveBroadcastFetch(workspaceB)
      await waitFor(() => {
        expect(screen.getByText('Fixture Source: AGRKB:101000000000002')).toBeInTheDocument()
        expect(screen.queryByText('Unlink this paper?')).not.toBeInTheDocument()
      })
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('invalidates document details and clears source-file cache on cross-tab broadcast for any document', async () => {
    const channels = new Set<FakeBroadcastChannel>()
    class FakeBroadcastChannel {
      readonly name: string
      private listeners = new Set<(event: MessageEvent<unknown>) => void>()

      constructor(name: string) {
        this.name = name
        channels.add(this)
      }

      addEventListener(type: string, listener: (event: MessageEvent<unknown>) => void) {
        if (type === 'message') {
          this.listeners.add(listener)
        }
      }

      removeEventListener(type: string, listener: (event: MessageEvent<unknown>) => void) {
        if (type === 'message') {
          this.listeners.delete(listener)
        }
      }

      postMessage(data: unknown) {
        for (const target of channels) {
          if (target !== this && target.name === this.name) {
            for (const listener of target.listeners) {
              listener({ data } as MessageEvent<unknown>)
            }
          }
        }
      }

      close() {
        channels.delete(this)
      }
    }

    vi.stubGlobal('BroadcastChannel', FakeBroadcastChannel)
    try {
      const workspace = buildWorkspace()
      documentSourceMock.fetchDocumentSourceProviderConfiguration.mockResolvedValue({
        provider: 'fixture_source',
        importEnabled: true,
        presentation: { displayLabel: 'Fixture Source', shortLabel: 'FIX', referenceLabelPriority: null },
      })
      serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
      serviceMocks.updateCurationSession.mockResolvedValue({
        session: workspace.session,
        action_log_entry: null,
      })

      const queryClient = new QueryClient({
        defaultOptions: {
          queries: {
            retry: false,
            gcTime: Infinity,
          },
        },
      })
      const otherDocId = 'doc-viewed-in-library'
      queryClient.setQueryData(['document', otherDocId], { id: otherDocId })
      queryClient.setQueryData(['paper-source-files', otherDocId, 'Fixture Source', 'AGRKB:OLD'], {
        files: [{ provider_file_id: 'old-file' }],
      })
      queryClient.setQueryData(['paper-upload-options', otherDocId], { can_upload: true })

      renderPage('/curation/session-1/candidate-pending', queryClient)
      expect(await screen.findByText('Not linked to Fixture Source')).toBeInTheDocument()

      const remoteChannel = new FakeBroadcastChannel('ai-curation:document-reference')
      remoteChannel.postMessage({
        type: 'document-reference-changed',
        documentId: otherDocId,
        senderId: 'other-tab-id',
      })
      remoteChannel.close()

      await waitFor(() => {
        expect(
          queryClient.getQueryData(['paper-source-files', otherDocId, 'Fixture Source', 'AGRKB:OLD']),
        ).toBeUndefined()
      })
      expect(queryClient.getQueryState(['document', otherDocId])?.isInvalidated).toBe(true)
      expect(queryClient.getQueryState(['paper-upload-options', otherDocId])?.isInvalidated).toBe(true)
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('surfaces a warning when cross-tab reference sync fails and clears it on a subsequent successful sync', async () => {
    const channels = new Set<FakeBroadcastChannel>()
    class FakeBroadcastChannel {
      readonly name: string
      private listeners = new Set<(event: MessageEvent<unknown>) => void>()

      constructor(name: string) {
        this.name = name
        channels.add(this)
      }

      addEventListener(type: string, listener: (event: MessageEvent<unknown>) => void) {
        if (type === 'message') {
          this.listeners.add(listener)
        }
      }

      removeEventListener(type: string, listener: (event: MessageEvent<unknown>) => void) {
        if (type === 'message') {
          this.listeners.delete(listener)
        }
      }

      postMessage(data: unknown) {
        for (const target of channels) {
          if (target !== this && target.name === this.name) {
            for (const listener of target.listeners) {
              listener({ data } as MessageEvent<unknown>)
            }
          }
        }
      }

      close() {
        channels.delete(this)
      }
    }

    vi.stubGlobal('BroadcastChannel', FakeBroadcastChannel)
    try {
      const workspace = buildWorkspace()
      const linkedWorkspace = buildWorkspace()
      linkedWorkspace.session = {
        ...linkedWorkspace.session,
        session_version: workspace.session.session_version + 1,
        document: {
          ...linkedWorkspace.session.document,
          reference_curie: 'AGRKB:101000000055784',
          reference_source: 'curator_link',
        },
      }

      documentSourceMock.fetchDocumentSourceProviderConfiguration.mockResolvedValue({
        provider: 'fixture_source',
        importEnabled: true,
        presentation: { displayLabel: 'Fixture Source', shortLabel: 'FIX', referenceLabelPriority: null },
      })
      serviceMocks.fetchCurationWorkspace
        .mockResolvedValueOnce(workspace)
        .mockRejectedValueOnce(new Error('Network unavailable'))
        .mockResolvedValueOnce(linkedWorkspace)
      serviceMocks.updateCurationSession.mockResolvedValue({
        session: workspace.session,
        action_log_entry: null,
      })

      renderPage('/curation/session-1/candidate-pending')
      expect(await screen.findByText('Not linked to Fixture Source')).toBeInTheDocument()

      const remoteChannel = new FakeBroadcastChannel('ai-curation:document-reference')
      remoteChannel.postMessage({
        type: 'document-reference-changed',
        documentId: workspace.session.document.document_id,
        senderId: 'other-tab-id',
      })

      const warningText =
        "This paper's reference changed elsewhere, and the screen could not refresh. Reload this page."
      expect(await screen.findByText(warningText)).toBeInTheDocument()

      // Subsequent successful cross-tab sync clears the warning and updates the header.
      remoteChannel.postMessage({
        type: 'document-reference-changed',
        documentId: workspace.session.document.document_id,
        senderId: 'other-tab-id',
      })
      remoteChannel.close()

      expect(await screen.findByText('Fixture Source: AGRKB:101000000055784')).toBeInTheDocument()
      await waitFor(() => {
        expect(screen.queryByText(warningText)).not.toBeInTheDocument()
      })
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('enables Accept for a pending record that has no validators to wait for', async () => {
    const workspace = buildWorkspace()
    workspace.candidates[1] = {
      ...workspace.candidates[1],
      has_active_validators: false,
      validation: {
        state: 'completed',
        counts: {
          validated: 0,
          ambiguous: 0,
          not_found: 0,
          invalid_format: 0,
          conflict: 0, unresolved: 0,
          skipped: 2,
          overridden: 0,
        },
        stale_field_keys: [],
        warnings: ['No envelope validation findings targeted this field.'],
      },
    }
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: workspace.session,
      action_log_entry: null,
    })

    renderPage('/curation/session-1/candidate-pending')

    await waitFor(() => {
      const pendingRow = screen.getByRole('row', { name: /Pending candidate/i })
      expect(within(pendingRow).getByRole('button', { name: 'Accept record' })).toBeEnabled()
    })
    expect(screen.getByRole('button', { name: /Accept all validated/ })).toBeDisabled()
  })

  it('submits the row-level Accept action through the workspace decision service', async () => {
    const workspace = buildWorkspace()
    workspace.session.workspace_download_formats = { bundle: 'JSON', table: 'TSV' }
    workspace.candidates[1] = {
      ...workspace.candidates[1],
      validation: {
        state: 'completed',
        counts: {
          validated: 1,
          ambiguous: 0,
          not_found: 0,
          invalid_format: 0,
          conflict: 0, unresolved: 0,
          skipped: 0,
          overridden: 0,
        },
        stale_field_keys: [],
        warnings: [],
      },
    }
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: {
        ...workspace.session,
        current_candidate_id: 'candidate-pending',
      },
      action_log_entry: null,
    })
    const decision = {
      candidate: {
        ...workspace.candidates[1],
        status: 'accepted',
      },
      session: {
        ...workspace.session,
        current_candidate_id: 'candidate-pending',
      },
      next_candidate_id: null,
      action_log_entry: {
        action_id: 'action-1',
        session_id: workspace.session.session_id,
        candidate_id: 'candidate-pending',
        action_type: 'candidate_accepted',
        actor_type: 'user',
        occurred_at: '2026-03-30T12:00:00Z',
        changed_field_keys: [],
        evidence_anchor_ids: [],
        metadata: {},
      },
    }
    const pendingDecision = createDeferredPromise<typeof decision>()
    serviceMocks.submitCurationCandidateDecision.mockReturnValue(pendingDecision.promise)
    const savedPendingCandidate = {
      ...workspace.candidates[1],
      draft: {
        ...workspace.candidates[1].draft,
        version: 2,
        fields: workspace.candidates[1].draft.fields.map((field) => ({
          ...field,
          value: 'APOE2',
          dirty: true,
        })),
      },
    }
    const saveLog = { ...decision.action_log_entry, action_id: 'saved-draft', action_type: 'candidate_updated' }
    serviceMocks.autosaveCurationCandidateDraft.mockResolvedValue({
      candidate: savedPendingCandidate,
      draft: savedPendingCandidate.draft,
      validation_snapshot: null,
      action_log_entry: saveLog,
    })

    const { queryClient } = renderPage('/curation/session-1/candidate-pending')

    await waitFor(() => {
      const pendingRow = screen.getByRole('row', { name: /Pending candidate/i })
      expect(within(pendingRow).getByRole('button', { name: 'Accept record' })).toBeEnabled()
    })

    const pendingRow = screen.getByRole('row', { name: /Pending candidate/i })
    fireEvent.click(within(pendingRow).getByRole('button', { name: /^Edit Gene symbol:/ }))
    fireEvent.change(await screen.findByLabelText('Gene symbol'), {
      target: { value: 'APOE2' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save value' }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: /Edit/ })).not.toBeInTheDocument()
    })
    fireEvent.click(screen.getByRole('button', { name: 'Export' }))
    expect(screen.getByRole('menuitem', { name: /Download JSON/i })).not.toHaveAttribute('aria-disabled', 'true')
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })

    fireEvent.click(within(pendingRow).getByRole('button', { name: 'Accept record' }))

    await waitFor(() => {
      expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalled()
      expect(serviceMocks.submitCurationCandidateDecision).toHaveBeenCalledWith({
        session_id: 'session-1',
        candidate_id: 'candidate-pending',
        action: 'accept',
        advance_queue: false,
      })
      expect(screen.getByTestId('location')).toHaveTextContent(
        '/curation/session-1/candidate-pending',
      )
    })
    fireEvent.click(screen.getByRole('button', { name: 'Export' }))
    expect(screen.getByRole('menuitem', { name: /Download JSON/i })).toHaveAttribute('aria-disabled', 'true')
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })

    await act(async () => pendingDecision.resolve(decision))
    fireEvent.click(screen.getByRole('button', { name: 'Export' }))
    expect(screen.getByRole('menuitem', { name: /Download JSON/i })).not.toHaveAttribute('aria-disabled', 'true')
    expect(queryClient.getQueryData<CurationWorkspace>(['curation-workspace', 'session-1'])?.action_log)
      .toEqual([saveLog, decision.action_log_entry])
    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
    expect(serviceMocks.submitCurationCandidateDecision.mock.invocationCallOrder[0]).toBeGreaterThan(
      serviceMocks.autosaveCurationCandidateDraft.mock.invocationCallOrder[0],
    )
  })

  it('keeps validation authoritative and retires preview-only validation checkmarks', async () => {
    const workspace = buildWorkspace()
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: { ...workspace.session, current_candidate_id: 'candidate-pending' },
      action_log_entry: null,
    })

    renderPage('/curation/session-1/candidate-pending')

    const pendingRow = await screen.findByRole('row', { name: /Pending candidate/i })
    const acceptButton = within(pendingRow).getByRole('button', { name: 'Accept record' })
    expect(acceptButton).toBeDisabled()
    expect(screen.getByLabelText('Authoritative validation summary')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^Validate / })).not.toBeInTheDocument()
    expect(document.querySelector('[data-validation-preview]')).toBeNull()
    expect(screen.queryByRole('button', { name: /Validating/ })).not.toBeInTheDocument()
  })

  it.each(['eligible', 'no longer validated', 'concurrent sibling edit'] as const)(
    'rechecks the clicked batch after a pending draft save (%s)',
    async (outcome) => {
      const workspace = buildWorkspace()
      const candidate = workspace.candidates[1]
      const sibling = workspace.candidates[0]
      sibling.status = 'pending'
      workspace.session.current_candidate_id = candidate.candidate_id
      workspace.active_candidate_id = candidate.candidate_id
      candidate.validation = {
        state: 'completed', warnings: [], stale_field_keys: [],
        counts: { validated: 1, ambiguous: 0, not_found: 0, invalid_format: 0, conflict: 0, unresolved: 0, skipped: 0, overridden: 0 },
      }
      const save = createDeferredPromise<unknown>()
      serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
      serviceMocks.autosaveCurationCandidateDraft.mockReturnValue(save.promise)
      const saved = {
        ...candidate,
        updated_at: '2026-03-20T12:10:00Z',
        validation: outcome === 'no longer validated' ? null : candidate.validation,
      }
      serviceMocks.bulkAcceptCurationCandidates.mockResolvedValue({
        candidates: [saved, sibling].map((item) => ({ ...item, status: 'accepted' })),
        session: workspace.session,
        entity_tags: [],
        action_log: [saved, sibling].map((item) => ({ action_id: `accepted-${item.candidate_id}` })),
      })
      const { queryClient } = renderPage('/curation/session-1/candidate-pending')
      const bulkButton = await screen.findByRole('button', { name: /Accept all validated/i })
      const row = screen.getByRole('row', { name: /Pending candidate/i })
      fireEvent.click(within(row).getByRole('button', { name: /^Edit Gene symbol:/ }))
      fireEvent.change(await screen.findByLabelText('Gene symbol'), { target: { value: 'APOE2' } })
      fireEvent.click(screen.getByRole('button', { name: 'Save value' }))
      await waitFor(() => expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1))
      fireEvent.click(bulkButton)
      expect(serviceMocks.bulkAcceptCurationCandidates).not.toHaveBeenCalled()

      if (outcome === 'concurrent sibling edit') {
        act(() => {
          queryClient.setQueryData<CurationWorkspace>(['curation-workspace', 'session-1'], (current) =>
            current && {
              ...current,
              candidates: current.candidates.map((item) => item.candidate_id === sibling.candidate_id
                ? { ...item, updated_at: saved.updated_at }
                : item),
            },
          )
        })
        serviceMocks.bulkAcceptCurationCandidates.mockRejectedValue(new Error(`Conflict: ${sibling.candidate_id}`))
      }
      await act(async () => save.resolve({ candidate: saved, draft: saved.draft, action_log_entry: { action_id: 'saved-edit' } }))
      if (outcome !== 'no longer validated') {
        await waitFor(() => expect(serviceMocks.bulkAcceptCurationCandidates).toHaveBeenCalledWith(
          'session-1', { [candidate.candidate_id]: saved.updated_at, [sibling.candidate_id]: sibling.updated_at },
        ))
        if (outcome === 'concurrent sibling edit') {
          expect(await screen.findByText(`Conflict: ${sibling.candidate_id}`)).toBeInTheDocument()
        }
      } else {
        expect(await screen.findByText(/The selected record candidate-pending changed/)).toBeInTheDocument()
        expect(serviceMocks.bulkAcceptCurationCandidates).not.toHaveBeenCalled()
      }
      expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
    },
  )

  it('accepts all validated records in one request and waits for the batch to commit', async () => {
    const workspace = buildWorkspace()
    const workspaceWithValidatedPending: CurationWorkspace = {
      ...workspace,
      candidates: workspace.candidates.map((candidate) => ({
        ...candidate,
        status: 'pending',
        validation: {
          state: 'completed',
          counts: {
            validated: 1,
            ambiguous: 0,
            not_found: 0,
            invalid_format: 0,
            conflict: 0, unresolved: 0,
            skipped: 0,
            overridden: 0,
          },
          stale_field_keys: [],
          warnings: [],
        },
      })),
    }
    const refreshedWorkspace: CurationWorkspace = {
      ...workspaceWithValidatedPending,
      candidates: workspaceWithValidatedPending.candidates.map((candidate) => ({
        ...candidate,
        status: 'accepted',
      })),
    }
    const pending = createDeferredPromise<unknown>()
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspaceWithValidatedPending)
    serviceMocks.bulkAcceptCurationCandidates.mockReturnValue(pending.promise)

    const { queryClient } = renderPage('/curation/session-1')
    const button = await screen.findByRole('button', { name: /Accept all validated/i })
    fireEvent.click(button)
    await waitFor(() => expect(serviceMocks.bulkAcceptCurationCandidates).toHaveBeenCalledTimes(1))
    expect(serviceMocks.bulkAcceptCurationCandidates).toHaveBeenCalledWith('session-1', Object.fromEntries(
      workspaceWithValidatedPending.candidates.map((candidate) => [candidate.candidate_id, candidate.updated_at]),
    ))
    expect(button).toBeDisabled()
    const cached = () => queryClient.getQueryData<CurationWorkspace>(['curation-workspace', 'session-1'])
    expect(cached()?.candidates).toEqual(workspaceWithValidatedPending.candidates)
    await act(async () => pending.resolve({
      candidates: refreshedWorkspace.candidates, entity_tags: [], session: refreshedWorkspace.session,
      action_log: refreshedWorkspace.candidates.map((item) => ({
        action_id: `accepted-${item.candidate_id}`, candidate_id: item.candidate_id,
      })),
    }))
    expect(cached()?.candidates).toEqual(refreshedWorkspace.candidates)
    expect(serviceMocks.submitCurationCandidateDecision).not.toHaveBeenCalled()
    expect(serviceMocks.updateCurationSession).not.toHaveBeenCalled()
    expect(serviceMocks.fetchCurationWorkspace).toHaveBeenCalledTimes(1)
    expect(serviceMocks.fetchCurationWorkspaceEnvelopeReviewRows).not.toHaveBeenCalled()
  })

  it('shows loading state while workspace is being fetched', () => {
    serviceMocks.fetchCurationWorkspace.mockReturnValue(new Promise(() => {}))

    renderPage('/curation/session-1')

    expect(screen.getByText('Loading curation workspace...')).toBeInTheDocument()
  })

  it('shows error state when workspace fetch fails', async () => {
    serviceMocks.fetchCurationWorkspace.mockRejectedValue(
      new Error('Network timeout'),
    )

    renderPage('/curation/session-1')

    await waitFor(() => {
      expect(screen.getByText('Network timeout')).toBeInTheDocument()
    })

    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument()
  })

  it('preserves location state across route normalization', async () => {
    const workspace = buildWorkspace()
    workspace.active_candidate_id = null
    workspace.session.current_candidate_id = null

    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: {
        ...workspace.session,
        current_candidate_id: 'candidate-pending',
      },
      action_log_entry: null,
    })

    renderPage({
      pathname: '/curation/session-1',
      state: {
        launchedFromInventory: true,
        note: 'preserve-this-state',
      },
    })

    await waitFor(() => {
      expect(screen.getByTestId('location')).toHaveTextContent(
        '/curation/session-1/candidate-pending',
      )
    })

    expect(screen.getByTestId('location-state')).toHaveTextContent('"launchedFromInventory":true')
    expect(screen.getByTestId('location-state')).toHaveTextContent('"note":"preserve-this-state"')
  })

  it('falls back cleanly to a remaining candidate when the active candidate is retired', async () => {
    const initial = buildWorkspace()
    initial.active_candidate_id = 'candidate-pending'
    initial.session.current_candidate_id = 'candidate-pending'
    initial.candidates = initial.candidates.map((candidate) => (
      candidate.candidate_id === 'candidate-pending'
        ? {
            ...candidate,
            projection_ref: {
              envelope_id: 'env-1',
              object_id: 'obj-pending',
              envelope_revision: 1,
            },
          }
        : candidate
    ))
    initial.review_rows = [{
      envelope_id: 'env-1',
      envelope_revision: 1,
      row_count: 1,
      rows: [{
        envelope_id: 'env-1',
        envelope_revision: 1,
        object_id: 'obj-pending',
        domain_pack_id: 'generic',
        domain_pack_version: '1.0.0',
        object_type: 'annotation',
        object_role: 'curatable_unit',
        status: 'draft',
        validation_state: 'unresolved',
        projection_type: 'workspace_review_row',
        projection_key: 'obj-pending',
        display_label: 'Pending candidate',
        secondary_label: null,
        summary_fields: [],
        schema_provider: 'fixture-schema',
        schema_ref: {},
        object_model_ref: {},
        model_field_ref: {},
        metadata: {},
      }],
    }]
    initial.retirable_records = [{
      envelope_id: 'env-1',
      object_id: 'obj-pending',
      target_id: 'target-pending',
      version: 0,
      review: 'pending',
    }]

    const afterRetire: CurationWorkspace = {
      ...initial,
      active_candidate_id: null,
      session: {
        ...initial.session,
        current_candidate_id: null,
        progress: {
          ...initial.session.progress,
          total_candidates: 1,
          pending_candidates: 0,
        },
      },
      candidates: initial.candidates.filter((c) => c.candidate_id !== 'candidate-pending'),
      review_rows: [],
      retirable_records: [],
      retired_records: [{
        envelope_id: 'env-1',
        object_id: 'obj-pending',
        target_id: 'target-pending',
        version: 1,
        reason: 'Not from this study',
        retired_by: 'curator',
        actor: { type: 'curator', id: 'curator-1' },
        original: { fact_id: 'target-pending', sha256: 'a' },
        proposal: null,
        retirement: { fact_id: 'ret-1', sha256: 'b' },
      }],
    }

    serviceMocks.fetchCurationWorkspace
      .mockResolvedValueOnce(initial)
      .mockResolvedValueOnce(afterRetire)
    serviceMocks.retireRecord.mockResolvedValue({ decision: 'retire', retired: true, publication: { ready: true } })

    const { queryClient } = renderPage('/curation/session-1/candidate-pending')

    const pendingRow = await screen.findByRole('row', { name: /Pending candidate/i })
    const moreButton = within(pendingRow).getByRole('button', { name: 'Row actions' })
    fireEvent.click(moreButton)
    fireEvent.click(screen.getByRole('menuitem', { name: 'Remove record...' }))

    const dialog = screen.getByRole('dialog', { name: 'Remove record' })
    fireEvent.change(within(dialog).getByLabelText(/Reason for removing/i), {
      target: { value: 'Not from this study' },
    })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Remove record' }))

    await waitFor(() => {
      expect(screen.getByTestId('location')).toHaveTextContent('/curation/session-1/candidate-accepted')
    })
    const cached = queryClient.getQueryData<CurationWorkspace>(['curation-workspace', 'session-1'])
    expect(cached?.active_candidate_id).toBe('candidate-accepted')
    const retiredLink = screen.getByRole('button', { name: /1 retired/i })
    expect(retiredLink).toBeInTheDocument()
    fireEvent.click(retiredLink)
    expect(screen.getByRole('dialog', { name: 'Retired records (1)' })).toBeInTheDocument()
  })

  it('applies workspace_layout column order, surfaces returning Needs attention columns, renders HiddenRecordsPanel, and shows visible-only progress', async () => {
    const workspace = buildWorkspace()
    workspace.session.workspace_layout = {
      columns: ['attributes.associated_target', 'attributes.widget_names'],
    }
    workspace.session.progress = {
      total_candidates: 1,
      reviewed_candidates: 0,
      pending_candidates: 1,
      accepted_candidates: 0,
      rejected_candidates: 0,
      manual_candidates: 0,
      hidden_candidates: 2,
    }
    workspace.hidden_records = [
      {
        candidate_id: 'cand-hidden-1',
        display_label: 'Widget Archive 1',
        layout_hidden_by: { field_label: 'Widget type', value: 'Archived prototype' },
        envelope_id: 'env-hidden-only',
        envelope_revision: 2,
      },
      {
        candidate_id: 'cand-hidden-2',
        display_label: 'Widget Archive 2',
        layout_hidden_by: { field_label: 'Widget type', value: 'Placeholder kit' },
        envelope_id: 'env-hidden-only',
        envelope_revision: 2,
      },
    ]
    workspace.candidates = [
      {
        ...workspace.candidates[1]!,
        candidate_id: 'candidate-visible-1',
        status: 'pending',
        display_label: 'Visible Widget',
        draft: {
          ...workspace.candidates[1]!.draft,
          candidate_id: 'candidate-visible-1',
          fields: [
            {
              field_key: 'attributes.widget_names',
              label: 'Names used in paper',
              value: 'Widget-X',
              seed_value: 'Widget-X',
              field_type: 'string',
              order: 0,
              required: true,
              read_only: false,
              dirty: false,
              stale_validation: false,
              evidence_anchor_ids: [],
              validation_result: {
                status: 'validated',
                resolver: 'lookup',
                candidate_matches: [],
                warnings: [],
              },
              metadata: { source_field_path: 'attributes.widget_names' },
            },
            {
              field_key: 'attributes.associated_target',
              label: 'Associated target',
              value: 'Target-A',
              seed_value: 'Target-A',
              field_type: 'string',
              order: 1,
              required: false,
              read_only: false,
              dirty: false,
              stale_validation: false,
              evidence_anchor_ids: [],
              validation_result: {
                status: 'validated',
                resolver: 'lookup',
                candidate_matches: [],
                warnings: [],
              },
              metadata: { source_field_path: 'attributes.associated_target' },
            },
            {
              field_key: 'attributes.widget_type',
              label: 'Widget type',
              value: '',
              seed_value: '',
              field_type: 'string',
              order: 2,
              required: true,
              read_only: false,
              dirty: false,
              stale_validation: false,
              evidence_anchor_ids: [],
              validation_result: {
                status: 'invalid_format',
                resolver: null,
                candidate_matches: [],
                warnings: ['Value is empty'],
              },
              metadata: { source_field_path: 'attributes.widget_type' },
            },
          ],
        },
        validation: {
          state: 'completed',
          counts: {
            validated: 2,
            ambiguous: 0,
            not_found: 0,
            invalid_format: 1,
            conflict: 0,
            unresolved: 0,
            skipped: 0,
            overridden: 0,
          },
          stale_field_keys: [],
          warnings: ['Value is empty'],
        },
      },
    ]
    workspace.active_candidate_id = 'candidate-visible-1'
    workspace.session.current_candidate_id = 'candidate-visible-1'

    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    renderPage('/curation/session-1')

    const header = await screen.findByTestId('workspace-header')
    expect(within(header).getByTestId('workspace-review-progress')).toHaveTextContent('0 / 1 reviewed')

    // Grid column order follows workspace_layout, with returning column placed after chosen columns.
    const table = screen.getByTestId('horizontal-grid-table')
    const fieldHeaders = within(table)
      .getAllByRole('columnheader')
      .filter((col) => col.getAttribute('data-column-key')?.startsWith('field:'))
    expect(fieldHeaders.map((col) => col.getAttribute('data-column-key'))).toEqual([
      'field:attributes.associated_target',
      'field:attributes.widget_names',
      'field:attributes.widget_type',
    ])
    expect(fieldHeaders[2]).toHaveAttribute('data-needs-attention', 'true')
    expect(within(fieldHeaders[2]!).getByText('Needs attention')).toBeInTheDocument()

    // Hidden records are surfaced as a clean slim-footer link opening a dialog containing HiddenRecordsPanel.
    const workPane = screen.getByTestId('curation-grid-work-pane')
    const hiddenLink = within(workPane).getByRole('button', { name: /2 hidden/i })
    fireEvent.click(hiddenLink)
    const hiddenDialog = screen.getByRole('dialog', { name: 'Hidden records (2)' })
    expect(within(hiddenDialog).getByText('Widget Archive 1')).toBeInTheDocument()
    expect(within(hiddenDialog).getByText('Widget type: Archived prototype')).toBeInTheDocument()
    expect(within(hiddenDialog).getByText('Widget Archive 2')).toBeInTheDocument()
    expect(within(hiddenDialog).getByText('Widget type: Placeholder kit')).toBeInTheDocument()
    fireEvent.click(within(hiddenDialog).getByRole('button', { name: 'Close' }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Hidden records (2)' })).not.toBeInTheDocument()
    })

    // Benchmark snapshot dialog still offers envelopes that only have hidden records.
    fireEvent.click(screen.getByRole('button', { name: 'Export' }))
    fireEvent.click(screen.getByRole('menuitem', { name: 'Send snapshot to Benchmark' }))
    const benchmarkDialog = await screen.findByRole('dialog', { name: 'Send snapshot to Benchmark' })
    expect(within(benchmarkDialog).getByText(/env-hidden-only/i)).toBeInTheDocument()
  })

  it('surfaces chat-session supporting reference records and unresolved status without flow handoff copy', async () => {
    const workspace = buildWorkspace()
    workspace.session.flow_run_id = null
    workspace.session.workspace_layout = null
    workspace.session.progress = {
      total_candidates: 1,
      reviewed_candidates: 0,
      pending_candidates: 1,
      accepted_candidates: 0,
      rejected_candidates: 0,
      manual_candidates: 0,
      hidden_candidates: 2,
    }
    workspace.candidates = [workspace.candidates[1]!]
    workspace.active_candidate_id = workspace.candidates[0]!.candidate_id
    workspace.session.current_candidate_id = workspace.candidates[0]!.candidate_id
    workspace.hidden_records = [
      {
        candidate_id: 'cand-ref-1',
        display_label: 'paper-reference-1',
        layout_hidden_by: { field_label: 'Supporting reference', value: 'Reference' },
        envelope_id: 'env-allele-1',
        envelope_revision: 4,
        validation_state: 'error',
        validation_summary: 'Reference.reference_id is required by the domain pack.',
      },
      {
        candidate_id: 'cand-allele-1',
        display_label: 'crb[11A22]',
        layout_hidden_by: { field_label: 'Supporting reference', value: 'Allele' },
        envelope_id: 'env-allele-1',
        envelope_revision: 4,
        validation_state: 'clear',
        validation_summary: null,
      },
    ]

    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    renderPage('/curation/session-chat-allele')

    const header = await screen.findByTestId('workspace-header')
    expect(within(header).getByTestId('workspace-review-progress')).toHaveTextContent('0 / 1 reviewed')

    const workPane = screen.getByTestId('curation-grid-work-pane')
    fireEvent.click(within(workPane).getByRole('button', { name: /2 hidden/i }))

    const hiddenDialog = screen.getByRole('dialog', { name: 'Hidden records (2)' })
    expect(
      within(hiddenDialog).getByRole('button', { name: 'Supporting reference records (2)' }),
    ).toBeInTheDocument()
    expect(within(hiddenDialog).getByText('paper-reference-1')).toBeInTheDocument()
    expect(within(hiddenDialog).getByText('Unresolved')).toBeInTheDocument()
    expect(
      within(hiddenDialog).getByText('Reference.reference_id is required by the domain pack.'),
    ).toBeInTheDocument()
    expect(within(hiddenDialog).getByText('crb[11A22]')).toBeInTheDocument()
    expect(within(hiddenDialog).queryByText(/Curation Handoff step/i)).not.toBeInTheDocument()
  })

  it('surfaces flow-session supporting reference records cleanly without flow handoff layout copy', async () => {
    const workspace = buildWorkspace()
    workspace.session.flow_run_id = 'flow-run-allele-batch-1'
    workspace.session.workspace_layout = null
    workspace.session.progress = {
      total_candidates: 1,
      reviewed_candidates: 0,
      pending_candidates: 1,
      accepted_candidates: 0,
      rejected_candidates: 0,
      manual_candidates: 0,
      hidden_candidates: 2,
    }
    workspace.candidates = [workspace.candidates[1]!]
    workspace.active_candidate_id = workspace.candidates[0]!.candidate_id
    workspace.session.current_candidate_id = workspace.candidates[0]!.candidate_id
    workspace.hidden_records = [
      {
        candidate_id: 'cand-ref-1',
        display_label: 'paper-reference-1',
        layout_hidden_by: { field_label: 'Supporting reference', value: 'Reference' },
        envelope_id: 'env-allele-1',
        envelope_revision: 4,
        validation_state: 'clear',
        validation_summary: null,
      },
      {
        candidate_id: 'cand-allele-1',
        display_label: 'Ptprc[a]',
        layout_hidden_by: { field_label: 'Supporting reference', value: 'Allele' },
        envelope_id: 'env-allele-1',
        envelope_revision: 4,
        validation_state: 'clear',
        validation_summary: null,
      },
    ]

    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    renderPage('/curation/session-flow-allele')

    const header = await screen.findByTestId('workspace-header')
    expect(within(header).getByTestId('workspace-review-progress')).toHaveTextContent('0 / 1 reviewed')

    const workPane = screen.getByTestId('curation-grid-work-pane')
    fireEvent.click(within(workPane).getByRole('button', { name: /2 hidden/i }))

    const hiddenDialog = screen.getByRole('dialog', { name: 'Hidden records (2)' })
    expect(
      within(hiddenDialog).getByRole('button', { name: 'Supporting reference records (2)' }),
    ).toBeInTheDocument()
    expect(within(hiddenDialog).getByText('paper-reference-1')).toBeInTheDocument()
    expect(within(hiddenDialog).getByText('Ptprc[a]')).toBeInTheDocument()
    expect(within(hiddenDialog).queryByText(/Curation Handoff step/i)).not.toBeInTheDocument()
  })

  it('excludes hidden records from Accept all validated bulk-accept calls', async () => {
    const workspace = buildWorkspace()
    workspace.candidates = [
      {
        ...workspace.candidates[1]!,
        candidate_id: 'candidate-visible-validated',
        status: 'pending',
        display_label: 'Validated Visible Widget',
        validation: {
          state: 'completed',
          counts: {
            validated: 1,
            ambiguous: 0,
            not_found: 0,
            invalid_format: 0,
            conflict: 0,
            unresolved: 0,
            skipped: 0,
            overridden: 0,
          },
          stale_field_keys: [],
          warnings: [],
        },
      },
    ]
    workspace.session.progress = {
      total_candidates: 1,
      reviewed_candidates: 0,
      pending_candidates: 1,
      accepted_candidates: 0,
      rejected_candidates: 0,
      manual_candidates: 0,
      hidden_candidates: 3,
    }
    workspace.hidden_records = [
      {
        candidate_id: 'candidate-hidden-1',
        display_label: 'Hidden Widget',
        layout_hidden_by: { field_label: 'Widget type', value: 'Archived prototype' },
        envelope_id: 'env-1',
        envelope_revision: 1,
      },
    ]
    workspace.active_candidate_id = 'candidate-visible-validated'
    workspace.session.current_candidate_id = 'candidate-visible-validated'

    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.bulkAcceptCurationCandidates.mockResolvedValue({
      candidates: [{ ...workspace.candidates[0]!, status: 'accepted' }],
      entity_tags: [],
      session: {
        ...workspace.session,
        session_version: 2,
        progress: {
          ...workspace.session.progress,
          reviewed_candidates: 1,
          pending_candidates: 0,
          accepted_candidates: 1,
        },
      },
      action_log: [
        {
          action_id: 'action-bulk-1',
          session_id: 'session-1',
          candidate_id: 'candidate-visible-validated',
          action_type: 'candidate_accepted',
          actor_type: 'user',
          occurred_at: '2026-03-20T12:10:00Z',
          changed_field_keys: [],
          evidence_anchor_ids: [],
          metadata: {},
        },
      ],
    })

    renderPage('/curation/session-1')

    const acceptAllButton = await screen.findByRole('button', { name: /Accept all validated \(1\)/i })
    expect(acceptAllButton).toBeEnabled()
    fireEvent.click(acceptAllButton)

    await waitFor(() => {
      expect(serviceMocks.bulkAcceptCurationCandidates).toHaveBeenCalledTimes(1)
    })
    expect(serviceMocks.bulkAcceptCurationCandidates).toHaveBeenCalledWith(
      'session-1',
      { 'candidate-visible-validated': workspace.candidates[0]!.updated_at },
    )
    expect(screen.getByTestId('workspace-review-progress')).toHaveTextContent('1 / 1 reviewed')
    expect(screen.getByRole('button', { name: /3 hidden/i })).toBeInTheDocument()
  })

  it('filters records by status tab and search query with Clear filters recovery', async () => {
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(buildWorkspace())

    renderPage('/curation/session-1')
    expect(await screen.findByText('Accepted candidate')).toBeInTheDocument()
    expect(screen.getByText('Pending candidate')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('tab', { name: /Pending 1/i }))
    expect(screen.queryByText('Accepted candidate')).not.toBeInTheDocument()
    expect(screen.getByText('Pending candidate')).toBeInTheDocument()

    fireEvent.change(screen.getByRole('textbox', { name: 'Filter records' }), {
      target: { value: 'no-match-xyz' },
    })
    expect(screen.getByText('No records match the current filter.')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Clear filters' }))
    expect(screen.getByText('Accepted candidate')).toBeInTheDocument()
    expect(screen.getByText('Pending candidate')).toBeInTheDocument()
  })

  it('supports keyboard triage shortcuts for row navigation, PDF toggle, inspector, search focus, and shortcuts help', async () => {
    const workspace = buildWorkspace()
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: workspace.session,
      action_log_entry: null,
    })

    renderPage('/curation/session-1/candidate-accepted')
    expect(await screen.findByTestId('horizontal-grid-context-candidate-accepted')).toBeInTheDocument()

    fireEvent.keyDown(document, { key: 'j' })
    await waitFor(() => {
      expect(screen.getByTestId('location')).toHaveTextContent('/curation/session-1/candidate-pending')
    })

    fireEvent.keyDown(document, { key: 'k' })
    await waitFor(() => {
      expect(screen.getByTestId('location')).toHaveTextContent('/curation/session-1/candidate-accepted')
    })

    fireEvent.keyDown(document, { key: '[' })
    expect(serviceMocks.focusGrid).toHaveBeenCalledTimes(1)

    fireEvent.keyDown(document, { key: 'e' })
    expect(screen.getByTestId('horizontal-grid-evidence-popover')).toBeInTheDocument()
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByTestId('horizontal-grid-evidence-popover')).not.toBeInTheDocument()

    fireEvent.keyDown(document, { key: '/' })
    expect(screen.getByRole('textbox', { name: 'Filter records' })).toHaveFocus()
    ;(document.activeElement as HTMLElement)?.blur()

    fireEvent.keyDown(document, { key: '?' })
    expect(screen.getByRole('dialog', { name: 'Keyboard shortcuts' })).toBeInTheDocument()
  })

  it('prevents keyboard accept/reject on filtered-out rows and behind Paper details popover', async () => {
    const workspace = buildWorkspace()
    workspace.candidates[1] = {
      ...workspace.candidates[1],
      has_active_validators: false,
    }
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: workspace.session,
      action_log_entry: null,
    })

    renderPage('/curation/session-1/candidate-pending')
    expect(await screen.findByTestId('horizontal-grid-context-candidate-pending')).toBeInTheDocument()

    // Filter out candidate-pending by switching to Accepted tab
    fireEvent.click(screen.getByRole('tab', { name: /Accepted 1/i }))
    expect(screen.queryByTestId('horizontal-grid-context-candidate-pending')).not.toBeInTheDocument()

    // Pressing `a` or `r` must NOT act on the filtered-out active candidate
    fireEvent.keyDown(document, { key: 'a' })
    fireEvent.keyDown(document, { key: 'r' })
    expect(serviceMocks.submitCurationCandidateDecision).not.toHaveBeenCalled()
    expect(screen.queryByRole('dialog', { name: 'Reject candidate?' })).not.toBeInTheDocument()

    // Switch back to All, open Paper details popover, and verify shortcuts are blocked behind it
    fireEvent.click(screen.getByRole('tab', { name: /All 2/i }))
    fireEvent.click(screen.getByTestId('workspace-paper-title-button'))
    expect(screen.getByRole('dialog', { name: 'Paper details' })).toBeInTheDocument()
    fireEvent.keyDown(document, { key: 'a' })
    expect(serviceMocks.submitCurationCandidateDecision).not.toHaveBeenCalled()
  })

  it('blocks single-record accept when autosave flush invalidates the candidate', async () => {
    const workspace = buildWorkspace()
    workspace.candidates[1] = {
      ...workspace.candidates[1],
      validation: {
        state: 'completed',
        counts: {
          validated: 1,
          ambiguous: 0,
          not_found: 0,
          invalid_format: 0,
          conflict: 0,
          unresolved: 0,
          skipped: 0,
          overridden: 0,
        },
        stale_field_keys: [],
        warnings: [],
      },
    }
    const save = createDeferredPromise<unknown>()
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: { ...workspace.session, current_candidate_id: 'candidate-pending' },
      action_log_entry: null,
    })
    serviceMocks.autosaveCurationCandidateDraft.mockReturnValue(save.promise)

    renderPage('/curation/session-1/candidate-pending')
    const pendingRow = await screen.findByRole('row', { name: /Pending candidate/i })
    fireEvent.click(within(pendingRow).getByRole('button', { name: /^Edit Gene symbol:/ }))
    fireEvent.change(await screen.findByLabelText('Gene symbol'), { target: { value: 'EDITED' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save value' }))
    await waitFor(() => expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1))

    // Trigger Accept while draft save is still in flight; flush resolves with stale/unvalidated candidate
    fireEvent.click(within(pendingRow).getByRole('button', { name: 'Accept record', hidden: true }))
    const invalidatedCandidate = {
      ...workspace.candidates[1],
      validation: null,
    }
    await act(async () => save.resolve({
      candidate: invalidatedCandidate,
      draft: invalidatedCandidate.draft,
      action_log_entry: { action_id: 'saved-edit' },
    }))

    expect(
      await screen.findByText(/cannot be accepted until validation issues are resolved/i),
    ).toBeInTheDocument()
    expect(serviceMocks.submitCurationCandidateDecision).not.toHaveBeenCalled()
  })

  it('clears active filters when a PDF evidence jump targets an already-active filtered-out record', async () => {
    const workspace = buildWorkspace()
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: { ...workspace.session, current_candidate_id: 'candidate-pending' },
      action_log_entry: null,
    })

    renderPage('/curation/session-1/candidate-pending')
    expect(await screen.findByTestId('horizontal-grid-context-candidate-pending')).toBeInTheDocument()

    // Filter out the already-active candidate-pending row
    fireEvent.click(screen.getByRole('tab', { name: /Accepted 1/i }))
    expect(screen.queryByTestId('horizontal-grid-context-candidate-pending')).not.toBeInTheDocument()

    // Dispatch PDF evidence jump for anchor-1 belonging to the already-active candidate-pending
    act(() => {
      dispatchPDFViewerEvidenceAnchorSelected(
        'anchor-1',
        'document-1',
        'curation:session-1',
      )
    })

    const pendingField = await waitFor(() => {
      const element = document.querySelector<HTMLElement>(
        'tr[data-candidate-id="candidate-pending"] [data-field-key="gene_symbol"]',
      )
      expect(element).not.toBeNull()
      return element!
    })
    await waitFor(() => {
      expect(pendingField).toHaveFocus()
      expect(pendingField).toHaveClass(PDF_TO_FORM_HIGHLIGHT_CLASSNAME)
    })
  })

  it('syncs the active candidate to the first visible row when pressing e while the active candidate is filtered out', async () => {
    const workspace = buildWorkspace()
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: workspace.session,
      action_log_entry: null,
    })

    renderPage('/curation/session-1/candidate-pending')
    expect(await screen.findByTestId('horizontal-grid-context-candidate-pending')).toBeInTheDocument()

    // Filter out candidate-pending so only candidate-accepted is visible
    fireEvent.click(screen.getByRole('tab', { name: /Accepted 1/i }))
    expect(screen.queryByTestId('horizontal-grid-context-candidate-pending')).not.toBeInTheDocument()
    expect(screen.getByTestId('horizontal-grid-context-candidate-accepted')).toBeInTheDocument()

    fireEvent.keyDown(document, { key: 'e' })

    const inspector = await screen.findByTestId('horizontal-grid-evidence-popover')
    expect(within(inspector).getByText('Accepted candidate')).toBeInTheDocument()
    await waitFor(() => {
      expect(screen.getByTestId('location')).toHaveTextContent('/curation/session-1/candidate-accepted')
    })
  })

  it('surfaces an explicit error when overflow-menu Copy Session ID fails or clipboard is unavailable', async () => {
    const workspace = buildWorkspace()
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: { ...workspace.session, current_candidate_id: 'candidate-pending' },
      action_log_entry: null,
    })
    const originalClipboard = navigator.clipboard
    const writeText = vi.fn().mockRejectedValue(new Error('Clipboard permission denied'))
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    })

    try {
      renderPage('/curation/session-1/candidate-pending')
      expect(await screen.findByTestId('horizontal-grid-context-candidate-pending')).toBeInTheDocument()

      fireEvent.click(screen.getByRole('button', { name: 'Session actions' }))
      fireEvent.click(await screen.findByRole('menuitem', { name: /Copy Session ID/i }))

      expect(writeText).toHaveBeenCalledWith('session-1')
      expect(
        await screen.findByText(/Could not copy Session ID \(session-1\)/i),
      ).toBeInTheDocument()

      // Verify missing clipboard API also reports an explicit error
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: undefined,
      })
      fireEvent.click(screen.getByRole('button', { name: 'Session actions' }))
      fireEvent.click(await screen.findByRole('menuitem', { name: /Copy Session ID/i }))

      expect(
        await screen.findByText(/Clipboard access is unavailable/i),
      ).toBeInTheDocument()
    } finally {
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: originalClipboard,
      })
    }
  })

  it('does not render direct-submit controls for non-direct-submit adapters like gene', async () => {
    const workspace = buildWorkspace()
    workspace.session.workspace_download_formats = { bundle: 'JSON', table: 'TSV' }
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)

    renderPage('/curation/session-1')

    expect(await screen.findByRole('button', { name: 'Export' })).toBeInTheDocument()
    expect(screen.queryByTestId('workspace-direct-submit-button')).not.toBeInTheDocument()
    expect(screen.queryByTestId('workspace-submission-receipt')).not.toBeInTheDocument()
  })

  function setupDirectSubmit(reference = 'AGRKB:101000000055784') {
    const workspace = buildWorkspace()
    workspace.session.adapter = {
      adapter_key: 'topic_entity_tag',
      display_label: 'Topic Entity Tag',
      direct_submit_supported: true,
      metadata: {},
    }
    workspace.session.document = {
      ...workspace.session.document,
      reference_curie: reference,
    }
    workspace.session.workspace_download_formats = {
      review_export_bundle: 'JSON',
      topic_entity_tag_tsv: 'TSV',
    }
    workspace.candidates = [
      {
        ...workspace.candidates[0],
        adapter_key: 'topic_entity_tag',
        status: 'accepted',
      },
    ]

    const previewPayload = {
      schema_version: 1,
      bundle_type: 'alliance_topic_entity_tag_abc_validate',
      adapter_key: 'topic_entity_tag',
      target_key: 'abc_topic_entity_tag_validate',
      session_id: 'session-1',
      reference_curie: reference,
      tags: [
        {
          topic: 'ATP:0000005',
          mod_abbreviation: 'ORG1',
          negated: false,
          note: 'Confirmed expression tag.',
        },
      ],
    }

    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    const preview = {
      preview_proof: 'proof-1',
      confirmation_summary: {
        groups: [
          { fields: [{ label: 'Reference CURIE', value: previewPayload.reference_curie, appearance: 'identifier' }] },
          {
            fields: [
              { label: 'Topic', value: previewPayload.tags[0].topic, appearance: 'identifier' },
              { label: 'MOD', value: previewPayload.tags[0].mod_abbreviation, appearance: 'identifier' },
              { label: 'Verdict', value: 'Has data', appearance: 'success' },
              { label: 'Note', value: previewPayload.tags[0].note },
            ],
          },
        ],
        ready_context: 'In corpus',
      },
      submission: {
        submission_id: 'sub-preview-tet-1',
        session_id: 'session-1',
        adapter_key: 'topic_entity_tag',
        mode: 'direct_submit',
        target_key: 'abc_topic_entity_tag_validate',
        status: 'preview_ready',
        readiness: [
          {
            candidate_id: 'candidate-accepted',
            ready: true,
            blocking_reasons: [],
            warnings: [],
            blockers: [],
          },
        ],
        payload: {
          mode: 'direct_submit',
          target_key: 'abc_topic_entity_tag_validate',
          adapter_key: 'topic_entity_tag',
          candidate_ids: ['candidate-accepted'],
          payload_json: previewPayload,
          payload_text: JSON.stringify(previewPayload, null, 2),
          content_type: 'application/json',
          warnings: [],
        },
        requested_at: '2026-05-01T12:00:00Z',
        completed_at: '2026-05-01T12:00:01Z',
        response_message: 'Ready to submit.',
        validation_errors: [],
        warnings: [],
        submission_state: {
          preflight_ready: true,
          submission_enabled: true,
          reference_curie: reference,
          topic: 'ATP:0000005',
          mod_abbreviation: 'ORG1',
          in_corpus: true,
        },
        target_result_history: [],
      },
      session_validation: null,
    }
    serviceMocks.fetchSubmissionPreview.mockResolvedValue(preview)
    return { workspace, preview }
  }

  it('invalidates direct confirmation immediately on a second tab relink and reopens with a fresh preview', async () => {
    const user = userEvent.setup()
    const channel = new EventTarget()
    vi.stubGlobal('BroadcastChannel', class {
      addEventListener = channel.addEventListener.bind(channel)
      removeEventListener = channel.removeEventListener.bind(channel)
      close() {}
    })
    try {
      const { workspace } = setupDirectSubmit()
      renderPage('/curation/session-1')
      await user.click(await screen.findByRole('button', { name: 'Submit' }))
      const dialog = within(screen.getByRole('dialog'))
      expect(await dialog.findByTestId('direct-submit-summary-card')).toHaveTextContent('AGRKB:101000000055784')
      const refresh = createDeferredPromise<CurationWorkspace>()
      serviceMocks.fetchCurationWorkspace.mockReturnValueOnce(refresh.promise)
      act(() => {
        channel.dispatchEvent(new MessageEvent('message', { data: {
          type: 'document-reference-changed',
          documentId: workspace.session.document.document_id,
          senderId: 'other-tab',
        } }))
      })
      expect(dialog.queryByTestId('direct-submit-summary-card')).not.toBeInTheDocument()
      expect(dialog.getByRole('button', { name: 'Submit' })).toBeDisabled()
      const changed = structuredClone(workspace)
      changed.session.document.reference_curie = 'AGRKB:101000000055785'
      changed.session.session_version += 1
      await act(async () => refresh.resolve(changed))
      expect(dialog.getByTestId('submission-dialog-error-alert')).toHaveTextContent(/re-check/i)
      await user.click(dialog.getByRole('button', { name: 'Close' }))
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
      const next = createDeferredPromise<unknown>()
      serviceMocks.fetchSubmissionPreview.mockReturnValueOnce(next.promise)
      await user.click(screen.getByRole('button', { name: 'Submit' }))
      expect(screen.queryByTestId('direct-submit-summary-card')).not.toBeInTheDocument()
      expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledTimes(2)
      const { preview } = setupDirectSubmit(changed.session.document.reference_curie)
      preview.preview_proof = 'proof-2'
      preview.submission.submission_id = 'sub-preview-tet-2'
      await act(async () => next.resolve(preview))
      const reopened = within(screen.getByRole('dialog'))
      expect(reopened.getByTestId('direct-submit-summary-card')).toHaveTextContent('AGRKB:101000000055785')
      expect(serviceMocks.executeCurationSubmission).not.toHaveBeenCalled()

      serviceMocks.executeCurationSubmission.mockRejectedValueOnce(Object.assign(new Error('Conflict'), {
        status: 409, code: 'submission_preview_conflict',
      }))
      await user.click(reopened.getByRole('button', { name: 'Submit' }))
      expect(await reopened.findByTestId('submission-dialog-error-alert')).toHaveTextContent(/re-check/i)
      expect(reopened.queryByTestId('direct-submit-summary-card')).not.toBeInTheDocument()
      expect(reopened.getByRole('button', { name: 'Submit' })).toBeDisabled()
      expect(serviceMocks.executeCurationSubmission).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
        idempotency_key: 'sub-preview-tet-2', preview_proof: 'proof-2',
      }))
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('surfaces Submit for direct-submit-capable sessions, opens direct-submit dialog, and renders durable accepted receipt', async () => {
    const user = userEvent.setup()
    const { workspace } = setupDirectSubmit()
    const acceptedSubmission = {
      submission_id: 'sub-exec-tet-1',
      session_id: 'session-1',
      adapter_key: 'topic_entity_tag',
      mode: 'direct_submit' as const,
      target_key: 'abc_topic_entity_tag_validate',
      status: 'accepted' as const,
      idempotency_key: 'sub-preview-tet-1',
      attempt_state: 'succeeded' as const,
      readiness: [],
      payload: null,
      requested_at: '2026-05-01T12:00:02Z',
      completed_at: '2026-05-01T12:00:03Z',
      external_reference: '5234602',
      response_message: 'Created topic entity tag 5234602 in ABC.',
      validation_errors: [],
      warnings: [],
      submission_state: {
        outcome: 'created',
        topic_entity_tag_id: 5234602,
      },
      target_result_history: [],
    }
    serviceMocks.executeCurationSubmission.mockResolvedValue({
      submission: acceptedSubmission,
      session: {
        ...workspace.session,
        status: 'submitted',
        submitted_at: '2026-05-01T12:00:03Z',
        latest_submission: acceptedSubmission,
      },
      action_log_entry: {
        action_id: 'action-submit-tet-1',
        session_id: 'session-1',
        action_type: 'submission_executed',
        actor_type: 'user',
        occurred_at: '2026-05-01T12:00:03Z',
        changed_field_keys: [],
        evidence_anchor_ids: [],
        metadata: {},
      },
    })

    renderPage('/curation/session-1')

    const submitBtn = await screen.findByRole('button', { name: 'Submit' })
    expect(screen.getByRole('button', { name: 'Export' })).toBeInTheDocument()
    await user.click(submitBtn)

    expect(await screen.findByTestId('direct-submit-summary-card')).toHaveTextContent('ATP:0000005')
    expect(serviceMocks.fetchSubmissionPreview).toHaveBeenCalledWith(
      expect.objectContaining({
        session_id: 'session-1',
        mode: 'direct_submit',
        include_payload: true,
      }),
    )

    const dialog = screen.getByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: 'Submit' }))

    expect(await within(dialog).findByTestId('direct-submit-receipt-alert')).toHaveTextContent(
      '#5234602',
    )
    expect(serviceMocks.executeCurationSubmission).toHaveBeenCalledWith(
      expect.objectContaining({
        session_id: 'session-1',
        idempotency_key: 'sub-preview-tet-1',
        preview_proof: 'proof-1',
        target_key: 'abc_topic_entity_tag_validate',
        mode: 'direct_submit',
      }),
    )

    await user.click(within(dialog).getByRole('button', { name: 'Close' }))

    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    })

    const receipt = await screen.findByTestId('workspace-submission-receipt')
    expect(receipt).toHaveTextContent('Submitted')
    expect(receipt).toHaveTextContent('#5234602')
    expect(await screen.findByRole('button', { name: 'Update submission' })).toBeInTheDocument()
  })

  it('renders durable pending submission receipt on load and reconciles via retryCurationSubmission', async () => {
    const user = userEvent.setup()
    const workspace = buildWorkspace()
    workspace.session.adapter = {
      adapter_key: 'topic_entity_tag',
      display_label: 'Topic Entity Tag',
      direct_submit_supported: true,
      metadata: {},
    }
    const pendingSubmission = {
      submission_id: 'sub-pending-tet-1',
      session_id: 'session-1',
      adapter_key: 'topic_entity_tag',
      mode: 'direct_submit' as const,
      target_key: 'abc_topic_entity_tag_validate',
      status: 'pending' as const,
      idempotency_key: 'idem-pending-1',
      attempt_state: 'unknown' as const,
      readiness: [],
      payload: null,
      requested_at: '2026-05-01T12:00:00Z',
      completed_at: null,
      external_reference: null,
      response_message: 'Timed out waiting for ABC to confirm; retry to reconcile safely.',
      validation_errors: [],
      warnings: [],
      submission_state: { target_status: 'pending' },
      target_result_history: [],
    }
    workspace.session.latest_submission = pendingSubmission
    workspace.submission_history = [pendingSubmission]

    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.retryCurationSubmission.mockResolvedValue({
      submission: {
        ...pendingSubmission,
        status: 'accepted',
        attempt_state: 'succeeded',
        completed_at: '2026-05-01T12:01:00Z',
        external_reference: '778899',
        response_message: 'Topic entity tag 778899 is already up to date in ABC (unchanged).',
        submission_state: { outcome: 'unchanged', topic_entity_tag_id: 778899 },
      },
      action_log_entry: {
        action_id: 'action-retry-tet-1',
        session_id: 'session-1',
        action_type: 'submission_retried',
        actor_type: 'user',
        occurred_at: '2026-05-01T12:01:00Z',
        changed_field_keys: [],
        evidence_anchor_ids: [],
        metadata: {},
      },
    })

    renderPage('/curation/session-1')

    const pendingReceipt = await screen.findByTestId('workspace-submission-receipt')
    expect(pendingReceipt).toHaveTextContent('Submission pending confirmation')

    await user.click(screen.getByRole('button', { name: 'Retry submission' }))

    await waitFor(() => {
      expect(serviceMocks.retryCurationSubmission).toHaveBeenCalledWith(
        'session-1',
        { submission_id: 'sub-pending-tet-1' },
      )
    })

    const acceptedReceipt = await screen.findByTestId('workspace-submission-receipt')
    expect(acceptedReceipt).toHaveTextContent('Submitted')
    expect(acceptedReceipt).toHaveTextContent('#778899')
  })

  it('hydrates batch queue stepper and back link from ?flow_run_id after reload without location state', async () => {
    const workspace = buildWorkspace()
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    const originalFetch = global.fetch
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), 'http://localhost')
        if (url.pathname === '/api/curation-workspace/sessions/next') {
          expect(url.searchParams.get('flow_run_id')).toBe('batch-reload-5')
          const direction = url.searchParams.get('direction')
          return new Response(
            JSON.stringify({
              session: direction === 'next' ? { ...workspace.session, session_id: 'session-2' } : null,
              queue_context: {
                filters: { flow_run_id: 'batch-reload-5' },
                sort_by: 'prepared_at',
                sort_direction: 'desc',
                position: direction === 'next' ? 2 : 1,
                total_sessions: 3,
                previous_session_id: direction === 'next' ? 'session-1' : null,
                next_session_id: direction === 'next' ? 'session-3' : 'session-2',
              },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          )
        }
        return originalFetch(input)
      }),
    )

    try {
      renderPage('/curation/session-1?flow_run_id=batch-reload-5')

      expect(await screen.findByTestId('workspace-queue-stepper')).toHaveTextContent('1 / 3')
      expect(screen.getByRole('link', { name: 'Back to inventory' })).toHaveAttribute(
        'href',
        '/curation?flow_run_id=batch-reload-5',
      )
    } finally {
      vi.stubGlobal('fetch', originalFetch)
    }
  })

  it('blocks keyboard accept on column-filtered hidden records and matches stripped scientific markup in toolbar search', async () => {
    const base = buildWorkspace()
    const pendingCandidate = base.candidates.find((c) => c.candidate_id === 'candidate-pending')!
    const workspace: CurationWorkspace = {
      ...base,
      candidates: base.candidates.map((candidate) => (
        candidate.candidate_id === pendingCandidate.candidate_id
          ? {
            ...candidate,
            display_label: '<i>crb</i><sup>4</sup>',
            has_active_validators: false,
            validation: {
              ...candidate.validation!,
              state: 'completed',
              counts: {
                validated: 1,
                ambiguous: 0,
                not_found: 0,
                invalid_format: 0,
                conflict: 0,
                unresolved: 0,
                skipped: 0,
                overridden: 0,
              },
              stale_field_keys: [],
              warnings: [],
            },
          }
          : candidate
      )),
    }
    serviceMocks.fetchCurationWorkspace.mockResolvedValue(workspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: { ...workspace.session, current_candidate_id: 'candidate-pending' },
      action_log_entry: null,
    })

    renderPage('/curation/session-1/candidate-pending')

    await waitFor(() => {
      const pendingRow = screen.getByRole('row', { name: /crb4/i })
      expect(within(pendingRow).getByRole('button', { name: 'Accept record' })).toBeEnabled()
    })

    // Global toolbar search matches plain 'crb4' against rendered scientific markup '<i>crb</i><sup>4</sup>'
    const searchInput = screen.getByRole('textbox', { name: 'Filter records' })
    fireEvent.change(searchInput, { target: { value: 'crb4' } })
    expect(screen.getByRole('row', { name: /crb4/i })).toBeInTheDocument()
    fireEvent.change(searchInput, { target: { value: '' } })

    // Open column filter popover and filter out all records
    const filterButtons = screen.getAllByTestId(/^column-filter-btn-/)
    fireEvent.click(filterButtons[0]!)
    const popover = await screen.findByTestId('column-filter-popover')
    expect(popover).toHaveAttribute('role', 'dialog')
    const popoverInput = within(popover).getByRole('textbox')
    fireEvent.change(popoverInput, { target: { value: 'zzz-hide-everything' } })

    // Even while popover is open (button focus), pressing 'a' must NOT accept
    const doneButton = within(popover).getByRole('button', { name: 'Done' })
    doneButton.focus()
    fireEvent.keyDown(doneButton, { key: 'a' })
    expect(serviceMocks.submitCurationCandidateDecision).not.toHaveBeenCalled()

    // Close popover: zero visible rows remain; pressing 'a' must STILL NOT accept hidden active candidate
    fireEvent.click(doneButton)
    expect(screen.getByTestId('grid-filtered-count')).toHaveTextContent('Showing 0 of')
    fireEvent.keyDown(document, { key: 'a' })
    expect(serviceMocks.submitCurationCandidateDecision).not.toHaveBeenCalled()
  })

  it('blocks Submit after a 409 conflict without resending the conflicted edit, and resolves cleanly after reopen', async () => {
    const { workspace } = setupDirectSubmit()
    const serverUpdatedWorkspace: typeof workspace = {
      ...workspace,
      candidates: [
        {
          ...workspace.candidates[0],
          draft: {
            ...workspace.candidates[0].draft,
            version: 4,
            fields: workspace.candidates[0].draft.fields.map((field) => ({
              ...field,
              value: 'SERVER_GENE',
              seed_value: 'SERVER_GENE',
              dirty: false,
            })),
          },
        },
      ],
    }

    serviceMocks.fetchCurationWorkspace
      .mockReset()
      .mockResolvedValueOnce(workspace)
      .mockResolvedValueOnce(serverUpdatedWorkspace)
    serviceMocks.updateCurationSession.mockResolvedValue({
      session: { ...workspace.session, current_candidate_id: workspace.candidates[0].candidate_id },
      action_log_entry: null,
    })
    serviceMocks.autosaveCurationCandidateDraft.mockRejectedValueOnce({ status: 409 })

    renderPage(`/curation/session-1/${workspace.candidates[0].candidate_id}`)
    const row = await screen.findByRole('row', { name: /Accepted candidate/i })
    fireEvent.click(within(row).getByRole('button', { name: /^Edit Gene symbol:/ }))
    fireEvent.change(await screen.findByLabelText('Gene symbol'), { target: { value: 'LOCAL_GENE' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save value' }))

    // Conflict surfaces in open editor; Cancel closes without resending or discarding.
    expect(await screen.findByTestId('field-editor-conflict-alert')).toHaveTextContent('SERVER_GENE')
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)

    // Attempting Direct Submit while conflict is unresolved MUST NOT resend the conflicted edit!
    fireEvent.click(screen.getByRole('button', { name: /Submit/i }))
    expect(
      (await screen.findAllByText(/Resolve conflicting edits before submitting/i)).length,
    ).toBeGreaterThan(0)
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
    expect(serviceMocks.fetchSubmissionPreview).not.toHaveBeenCalled()

    // Attempting Preview submission from Session actions menu while conflict is unresolved MUST ALSO block!
    fireEvent.click(screen.getByRole('button', { name: 'Session actions' }))
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Preview submission' }))
    await waitFor(() => {
      expect(serviceMocks.fetchSubmissionPreview).not.toHaveBeenCalled()
    })
    expect(screen.queryByRole('dialog', { name: /Submission preview/i })).not.toBeInTheDocument()
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)

    // Reopening the field shows the preserved conflict; Discard reverts to SERVER_GENE with 0 extra PATCHes.
    fireEvent.click(within(row).getByRole('button', { name: /^Edit Gene symbol:/ }))
    expect(await screen.findByTestId('field-editor-conflict-alert')).toHaveTextContent('SERVER_GENE')
    fireEvent.click(screen.getByRole('button', { name: 'Discard my edit' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(serviceMocks.autosaveCurationCandidateDraft).toHaveBeenCalledTimes(1)
    expect(within(row).getByRole('button', { name: /^Edit Gene symbol: SERVER_GENE/ })).toBeInTheDocument()
  })
})
