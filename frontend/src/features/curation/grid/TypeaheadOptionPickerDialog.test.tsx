import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { ThemeProvider } from '@mui/material/styles'

import theme from '@/theme'
import * as workspaceService from '@/features/curation/services/curationWorkspaceService'
import type { CurationTypeaheadResponse } from '@/features/curation/types'
import TypeaheadOptionPickerDialog from './TypeaheadOptionPickerDialog'

function renderDialog(
  overrides: Partial<React.ComponentProps<typeof TypeaheadOptionPickerDialog>> = {},
) {
  const onSave = vi.fn().mockResolvedValue(true)
  const onClose = vi.fn()
  const result = render(
    <ThemeProvider theme={theme}>
      <TypeaheadOptionPickerDialog
        debounceMs={10}
        envelopeId="env-1"
        envelopeRevision={3}
        fieldLabel="Disease term"
        fieldPath="disease_annotation_object"
        isSaving={false}
        objectId="dis-1"
        onClose={onClose}
        onSave={onSave}
        open
        pickerPaths={['disease_annotation_object']}
        recordLabel="Parkinson's disease"
        resolutionValues={[]}
        saveError={null}
        sessionId="sess-1"
        {...overrides}
      />
    </ThemeProvider>,
  )
  return { ...result, onSave, onClose }
}

describe('TypeaheadOptionPickerDialog', () => {
  it('shows obsolete warning on open, searches remotely by synonym without local filtering, and saves candidate_key', async () => {
    const searchSpy = vi.spyOn(workspaceService, 'searchCurationTypeahead')
      .mockResolvedValueOnce({
        status: 'query_too_short',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Disease Ontology (DOID)',
        current_status: 'obsolete',
        current_warning: 'Current term DOID:4052 is obsolete. Select a replacement.',
        options: [],
      } satisfies CurationTypeaheadResponse)
      .mockResolvedValueOnce({
        status: 'ok',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Disease Ontology (DOID)',
        options: [
          {
            candidate_key: 'ta1.hit1',
            label: "Parkinson's disease",
            identifier: 'DOID:14330',
            synonyms: ['paralysis agitans'],
            matched_synonym: 'paralysis agitans',
          },
        ],
      } satisfies CurationTypeaheadResponse)

    const { onSave } = renderDialog()

    await waitFor(() => {
      expect(screen.getByTestId('picker-current-warning')).toHaveTextContent('DOID:4052 is obsolete')
    })
    expect(screen.getByTestId('picker-scope-subtitle')).toHaveTextContent('Disease Ontology (DOID)')

    const input = screen.getByLabelText('Search Disease term')
    fireEvent.change(input, { target: { value: 'paralysis agitans' } })

    // Server returned "Parkinson's disease" for synonym query "paralysis agitans";
    // remoteSearch must NOT filter it out locally.
    const list = screen.getByTestId('static-option-picker-list')
    await waitFor(() => {
      expect(within(list).getByText("Parkinson's disease")).toBeInTheDocument()
    })
    expect(within(list).getByText('DOID:14330')).toBeInTheDocument()
    expect(within(list).getByText('Synonym: paralysis agitans')).toBeInTheDocument()

    fireEvent.click(within(list).getByText("Parkinson's disease"))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith('disease_annotation_object', 'ta1.hit1', 3)
    })
    searchSpy.mockRestore()
  })

  it('displays an explicit unsupported-lookup notice for post-composed phenotypes', async () => {
    const searchSpy = vi.spyOn(workspaceService, 'searchCurationTypeahead').mockResolvedValueOnce({
      status: 'unsupported',
      envelope_revision: 3,
      min_query_chars: 3,
      scope_label: 'Post-composed Phenotype (Entity-Quality)',
      unsupported_reason: 'Post-composed Entity-Quality phenotypes are not supported for live ontology lookup yet.',
      options: [],
    })

    renderDialog({
      fieldLabel: 'Phenotype term',
      fieldPath: 'phenotype_terms[0]',
      pickerPaths: ['phenotype_terms[0]'],
    })

    await waitFor(() => {
      expect(screen.getByTestId('picker-unsupported-state')).toHaveTextContent(
        'Post-composed Entity-Quality phenotypes are not supported',
      )
    })
    expect(screen.getByLabelText('Search Phenotype term')).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()
    searchSpy.mockRestore()
  })

  it('shows retryable error state on 503 outage without mutating values and cancels stale searches', async () => {
    const abortSignals: AbortSignal[] = []
    const searchSpy = vi.spyOn(workspaceService, 'searchCurationTypeahead')
      .mockImplementationOnce(async () => ({
        status: 'query_too_short',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Disease Ontology (DOID)',
        options: [],
      }))
      .mockImplementationOnce(async (_req, opts) => {
        if (opts?.signal) {
          abortSignals.push(opts.signal)
        }
        throw new Error('Live lookup service is temporarily unavailable.')
      })
      .mockImplementationOnce(async () => ({
        status: 'ok',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Disease Ontology (DOID)',
        options: [
          {
            candidate_key: 'ta1.hit2',
            label: 'Alzheimer disease',
            identifier: 'DOID:10652',
          },
        ],
      }))

    renderDialog()
    await waitFor(() => {
      expect(screen.getByTestId('picker-scope-subtitle')).toHaveTextContent('Disease Ontology (DOID)')
    })

    const input = screen.getByLabelText('Search Disease term')
    fireEvent.change(input, { target: { value: 'alzh' } })

    await waitFor(() => {
      expect(screen.getByTestId('picker-load-error')).toHaveTextContent('temporarily unavailable')
    })

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))

    await waitFor(() => {
      expect(screen.getByText('Alzheimer disease')).toBeInTheDocument()
    })
    expect(abortSignals.length).toBe(1)
    searchSpy.mockRestore()
  })

  it('aborts superseded searches, drops out-of-order responses, and settles spinner when query is cleared mid-flight', async () => {
    let resolveFirstSearch: ((value: CurationTypeaheadResponse) => void) | null = null
    let resolveSecondSearch: ((value: CurationTypeaheadResponse) => void) | null = null
    const signals: AbortSignal[] = []

    const searchSpy = vi.spyOn(workspaceService, 'searchCurationTypeahead')
      .mockResolvedValueOnce({
        status: 'query_too_short',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Disease Ontology (DOID)',
        options: [],
      })
      .mockImplementationOnce((_req, opts) => {
        if (opts?.signal) {
          signals.push(opts.signal)
        }
        return new Promise<CurationTypeaheadResponse>((resolve) => {
          resolveFirstSearch = resolve
        })
      })
      .mockImplementationOnce((_req, opts) => {
        if (opts?.signal) {
          signals.push(opts.signal)
        }
        return new Promise<CurationTypeaheadResponse>((resolve) => {
          resolveSecondSearch = resolve
        })
      })

    renderDialog({ debounceMs: 5 })
    await waitFor(() => {
      expect(screen.getByTestId('picker-scope-subtitle')).toHaveTextContent('Disease Ontology (DOID)')
    })

    const input = screen.getByLabelText('Search Disease term')
    fireEvent.change(input, { target: { value: 'park' } })

    await waitFor(() => {
      expect(signals.length).toBe(1)
    })
    expect(signals[0].aborted).toBe(false)

    // Supersede the in-flight search with a newer query.
    fireEvent.change(input, { target: { value: 'alzh' } })
    await waitFor(() => {
      expect(signals.length).toBe(2)
    })
    expect(signals[0].aborted).toBe(true)

    // Resolve the second search first, then resolve the stale first search late.
    resolveSecondSearch!({
      status: 'ok',
      envelope_revision: 3,
      min_query_chars: 3,
      scope_label: 'Disease Ontology (DOID)',
      options: [{ candidate_key: 'ta1.new', label: 'Alzheimer disease', identifier: 'DOID:10652' }],
    })
    const list = screen.getByTestId('static-option-picker-list')
    await waitFor(() => {
      expect(within(list).getByText('Alzheimer disease')).toBeInTheDocument()
    })

    resolveFirstSearch!({
      status: 'ok',
      envelope_revision: 3,
      min_query_chars: 3,
      scope_label: 'Disease Ontology (DOID)',
      options: [{ candidate_key: 'ta1.stale', label: "Parkinson's disease", identifier: 'DOID:14330' }],
    })
    // Stale result must never overwrite the newer result.
    await new Promise((r) => setTimeout(r, 20))
    expect(within(list).getByText('Alzheimer disease')).toBeInTheDocument()
    expect(within(list).queryByText("Parkinson's disease")).not.toBeInTheDocument()

    // Start a third search and clear the query before it settles: spinner must clear immediately.
    let resolveThirdSearch: ((value: CurationTypeaheadResponse) => void) | null = null
    searchSpy.mockImplementationOnce((_req, opts) => {
      if (opts?.signal) {
        signals.push(opts.signal)
      }
      return new Promise<CurationTypeaheadResponse>((resolve) => {
        resolveThirdSearch = resolve
      })
    })
    fireEvent.change(input, { target: { value: 'diab' } })
    await waitFor(() => {
      expect(signals.length).toBe(3)
    })
    fireEvent.change(input, { target: { value: '' } })
    await waitFor(() => {
      expect(screen.queryByTestId('picker-loading-state')).not.toBeInTheDocument()
    })
    expect(signals[2].aborted).toBe(true)
    expect(resolveThirdSearch).not.toBeNull()
    searchSpy.mockRestore()
  })

  it('preserves obsolete warning when user types quickly before initialization settles', async () => {
    let resolveInit: ((value: CurationTypeaheadResponse) => void) | null = null
    const searchSpy = vi.spyOn(workspaceService, 'searchCurationTypeahead')
      .mockImplementationOnce(
        () =>
          new Promise<CurationTypeaheadResponse>((resolve) => {
            resolveInit = resolve
          }),
      )
      .mockResolvedValueOnce({
        status: 'ok',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Disease Ontology (DOID)',
        options: [{ candidate_key: 'ta1.fast', label: "Parkinson's disease", identifier: 'DOID:14330' }],
      })

    renderDialog({ debounceMs: 5 })
    const input = screen.getByLabelText('Search Disease term')
    // Type a qualifying query before the init metadata request resolves.
    fireEvent.change(input, { target: { value: 'park' } })

    const list = screen.getByTestId('static-option-picker-list')
    await waitFor(() => {
      expect(within(list).getByText("Parkinson's disease")).toBeInTheDocument()
    })

    // Now resolve the initial metadata call carrying the obsolete warning.
    resolveInit!({
      status: 'query_too_short',
      envelope_revision: 3,
      min_query_chars: 3,
      scope_label: 'Disease Ontology (DOID)',
      current_status: 'obsolete',
      current_warning: 'Current term DOID:4052 is obsolete. Select a replacement.',
      options: [],
    })

    await waitFor(() => {
      expect(screen.getByTestId('picker-current-warning')).toHaveTextContent('DOID:4052 is obsolete')
    })
    searchSpy.mockRestore()
  })

  it('re-runs active search when envelopeRevision changes and refreshes tokens after a failed save', async () => {
    const searchSpy = vi.spyOn(workspaceService, 'searchCurationTypeahead')
      // rev 3 init
      .mockResolvedValueOnce({
        status: 'query_too_short',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Disease Ontology (DOID)',
        options: [],
      })
      // rev 3 search
      .mockResolvedValueOnce({
        status: 'ok',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Disease Ontology (DOID)',
        options: [{ candidate_key: 'ta1.rev3', label: "Parkinson's disease", identifier: 'DOID:14330' }],
      })
      // rev 4 init
      .mockResolvedValueOnce({
        status: 'query_too_short',
        envelope_revision: 4,
        min_query_chars: 3,
        scope_label: 'Disease Ontology (DOID)',
        options: [],
      })
      // rev 4 search (re-issued automatically!)
      .mockResolvedValueOnce({
        status: 'ok',
        envelope_revision: 4,
        min_query_chars: 3,
        scope_label: 'Disease Ontology (DOID)',
        options: [{ candidate_key: 'ta1.rev4', label: "Parkinson's disease", identifier: 'DOID:14330' }],
      })
      // post-failed-save refresh search
      .mockResolvedValueOnce({
        status: 'ok',
        envelope_revision: 4,
        min_query_chars: 3,
        scope_label: 'Disease Ontology (DOID)',
        options: [{ candidate_key: 'ta1.rev4b', label: "Parkinson's disease", identifier: 'DOID:14330' }],
      })

    const onSave = vi.fn().mockResolvedValueOnce(false).mockResolvedValueOnce(true)
    const { rerender } = renderDialog({ debounceMs: 5, envelopeRevision: 3, onSave })

    await waitFor(() => {
      expect(screen.getByTestId('picker-scope-subtitle')).toHaveTextContent('Disease Ontology (DOID)')
    })

    const input = screen.getByLabelText('Search Disease term')
    fireEvent.change(input, { target: { value: 'park' } })
    const list = screen.getByTestId('static-option-picker-list')
    await waitFor(() => {
      expect(within(list).getByText("Parkinson's disease")).toBeInTheDocument()
    })

    // Bump envelopeRevision from 3 -> 4 while query 'park' is still active.
    rerender(
      <ThemeProvider theme={theme}>
        <TypeaheadOptionPickerDialog
          debounceMs={5}
          envelopeId="env-1"
          envelopeRevision={4}
          fieldLabel="Disease term"
          fieldPath="disease_annotation_object"
          isSaving={false}
          objectId="dis-1"
          onClose={vi.fn()}
          onSave={onSave}
          open
          pickerPaths={['disease_annotation_object']}
          recordLabel="Parkinson's disease"
          resolutionValues={[]}
          saveError={null}
          sessionId="sess-1"
        />
      </ThemeProvider>,
    )

    await waitFor(() => {
      expect(searchSpy).toHaveBeenCalledTimes(4)
    })

    // First Save fails (returns false) -> triggers a token-refresh search automatically.
    fireEvent.click(within(list).getByText("Parkinson's disease"))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith('disease_annotation_object', 'ta1.rev4', 4)
    })
    await waitFor(() => {
      expect(searchSpy).toHaveBeenCalledTimes(5)
    })

    // Second Save submits the refreshed token.
    fireEvent.click(within(list).getByText("Parkinson's disease"))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith('disease_annotation_object', 'ta1.rev4b', 4)
    })
    searchSpy.mockRestore()
  })

  it('prevents delayed rev-3 initialization from overwriting rev-4 search revision or enabling Save', async () => {
    let resolveInit: ((value: CurationTypeaheadResponse) => void) | null = null
    const onRevisionMismatch = vi.fn()
    const searchSpy = vi.spyOn(workspaceService, 'searchCurationTypeahead')
      .mockImplementationOnce(
        () =>
          new Promise<CurationTypeaheadResponse>((resolve) => {
            resolveInit = resolve
          }),
      )
      .mockResolvedValueOnce({
        status: 'ok',
        envelope_revision: 4,
        min_query_chars: 3,
        scope_label: 'Disease Ontology (DOID)',
        options: [{ candidate_key: 'ta1.rev4', label: "Parkinson's disease", identifier: 'DOID:14330' }],
      })

    renderDialog({ debounceMs: 5, envelopeRevision: 3, onRevisionMismatch })
    const input = screen.getByLabelText('Search Disease term')
    fireEvent.change(input, { target: { value: 'park' } })

    const list = screen.getByTestId('static-option-picker-list')
    await waitFor(() => {
      expect(within(list).getByText("Parkinson's disease")).toBeInTheDocument()
    })

    // Delayed init resolves with older revision 3: must NOT clear revisionMismatch or enable Save!
    resolveInit!({
      status: 'query_too_short',
      envelope_revision: 3,
      min_query_chars: 3,
      scope_label: 'Stale scope',
      options: [],
    })

    await waitFor(() => {
      expect(onRevisionMismatch).toHaveBeenCalledTimes(1)
    })
    fireEvent.click(within(list).getByText("Parkinson's disease"))
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()
    expect(screen.getByTestId('picker-scope-subtitle')).toHaveTextContent('Disease Ontology (DOID)')
    searchSpy.mockRestore()
  })

  it('recovers from init failure when user types a qualifying query and reissues active query on Retry', async () => {
    const searchSpy = vi.spyOn(workspaceService, 'searchCurationTypeahead')
      // initial open fails with 503
      .mockRejectedValueOnce(new Error('Live lookup service is temporarily unavailable.'))
      // first search also fails with 503
      .mockRejectedValueOnce(new Error('Live lookup service is temporarily unavailable.'))
      // retry init succeeds
      .mockResolvedValueOnce({
        status: 'query_too_short',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Disease Ontology (DOID)',
        options: [],
      })
      // active query automatically re-runs after init retry and succeeds
      .mockResolvedValueOnce({
        status: 'ok',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Disease Ontology (DOID)',
        options: [{ candidate_key: 'ta1.hit3', label: 'Alzheimer disease', identifier: 'DOID:10652' }],
      })

    renderDialog({ debounceMs: 5 })
    await waitFor(() => {
      expect(screen.getByTestId('picker-load-error')).toHaveTextContent('temporarily unavailable')
    })

    const input = screen.getByLabelText('Search Disease term')
    fireEvent.change(input, { target: { value: 'alzh' } })
    await waitFor(() => {
      expect(searchSpy).toHaveBeenCalledTimes(2)
      expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument()
    })

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))

    const list = screen.getByTestId('static-option-picker-list')
    await waitFor(() => {
      expect(within(list).getByText('Alzheimer disease')).toBeInTheDocument()
    })
    expect(searchSpy).toHaveBeenCalledTimes(4)
    searchSpy.mockRestore()
  })

  it('clears transient init error automatically when a subsequent live search succeeds', async () => {
    const searchSpy = vi.spyOn(workspaceService, 'searchCurationTypeahead')
      .mockRejectedValueOnce(new Error('Live lookup service is temporarily unavailable.'))
      .mockResolvedValueOnce({
        status: 'ok',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Disease Ontology (DOID)',
        options: [{ candidate_key: 'ta1.hit4', label: 'Alzheimer disease', identifier: 'DOID:10652' }],
      })

    renderDialog({ debounceMs: 5 })
    await waitFor(() => {
      expect(screen.getByTestId('picker-load-error')).toHaveTextContent('temporarily unavailable')
    })

    const input = screen.getByLabelText('Search Disease term')
    fireEvent.change(input, { target: { value: 'alzh' } })

    const list = screen.getByTestId('static-option-picker-list')
    await waitFor(() => {
      expect(within(list).getByText('Alzheimer disease')).toBeInTheDocument()
    })
    expect(screen.queryByTestId('picker-load-error')).not.toBeInTheDocument()
    searchSpy.mockRestore()
  })

  it('switches target routes, toggles scope mode, renders scientific markup, and saves the active selection', async () => {
    const searchSpy = vi.spyOn(workspaceService, 'searchCurationTypeahead')
      // initial open: default route 'kind_a', narrowed scope
      .mockResolvedValueOnce({
        status: 'query_too_short',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Default scope Alpha',
        scope_toggle_label: 'All scopes',
        scope_toggle_active: false,
        scope_toggle_choice: 'all',
        available_routes: [
          { value: 'kind_a', label: 'Alpha' },
          { value: 'kind_b', label: 'Beta' },
        ],
        active_route: 'kind_a',
        options: [],
      })
      // search on route 'kind_a'
      .mockResolvedValueOnce({
        status: 'ok',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Default scope Alpha',
        scope_toggle_label: 'All scopes',
        scope_toggle_active: false,
        scope_toggle_choice: 'all',
        available_routes: [
          { value: 'kind_a', label: 'Alpha' },
          { value: 'kind_b', label: 'Beta' },
        ],
        active_route: 'kind_a',
        options: [
          {
            candidate_key: 'ta1.route1',
            label: 'alphaA',
            identifier: 'ENT:1',
            details: { subtitle: 'Default scope' },
          },
        ],
      })
      // switch route to 'kind_b' -> re-searches with routeChoice='kind_b'
      .mockResolvedValueOnce({
        status: 'ok',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Default scope Beta',
        scope_toggle_label: 'All scopes',
        scope_toggle_active: false,
        scope_toggle_choice: 'all',
        available_routes: [
          { value: 'kind_a', label: 'Alpha' },
          { value: 'kind_b', label: 'Beta' },
        ],
        active_route: 'kind_b',
        options: [
          {
            candidate_key: 'ta1.route2',
            label: 'sym<sup>4</sup>',
            identifier: 'ENT:2',
            details: { subtitle: 'Default scope' },
          },
        ],
      })
      // toggle 'All scopes' ON -> re-searches with routeChoice='kind_b', scopeChoice='all'
      .mockResolvedValueOnce({
        status: 'ok',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'All scopes Beta',
        scope_toggle_label: 'All scopes',
        scope_toggle_active: true,
        scope_toggle_choice: 'default',
        available_routes: [
          { value: 'kind_a', label: 'Alpha' },
          { value: 'kind_b', label: 'Beta' },
        ],
        active_route: 'kind_b',
        options: [
          {
            candidate_key: 'ta1.scope1',
            label: 'sym<sup>4</sup>',
            identifier: 'ENT:3',
            details: { subtitle: 'Wide scope' },
          },
        ],
      })

    const { onSave } = renderDialog({
      debounceMs: 5,
      fieldLabel: 'Subject',
      fieldPath: 'subject',
      pickerPaths: ['subject'],
    })

    await waitFor(() => {
      expect(screen.getByTestId('typeahead-route-selector')).toBeInTheDocument()
      expect(screen.getByTestId('typeahead-scope-toggle')).toBeInTheDocument()
    })
    expect(screen.getByTestId('picker-scope-subtitle')).toHaveTextContent('Default scope Alpha')

    const input = screen.getByLabelText('Search Subject')
    fireEvent.change(input, { target: { value: 'sym4' } })

    const list = screen.getByTestId('static-option-picker-list')
    await waitFor(() => {
      expect(within(list).getByText('alphaA')).toBeInTheDocument()
    })

    // Switch route from Alpha -> Beta
    fireEvent.click(within(screen.getByTestId('typeahead-route-selector')).getByRole('button', { name: 'Beta' }))
    await waitFor(() => {
      expect(screen.getByTestId('picker-scope-subtitle')).toHaveTextContent('Default scope Beta')
      expect(within(list).getByText('ENT:2')).toBeInTheDocument()
    })
    expect(searchSpy).toHaveBeenNthCalledWith(
      3,
      expect.objectContaining({ query: 'sym4', routeChoice: 'kind_b', scopeChoice: null }),
      expect.anything(),
    )

    // Toggle All scopes ON
    fireEvent.click(screen.getByLabelText('All scopes'))
    await waitFor(() => {
      expect(screen.getByTestId('picker-scope-subtitle')).toHaveTextContent('All scopes Beta')
      expect(within(list).getByText('ENT:3')).toBeInTheDocument()
      expect(within(list).getByText('Wide scope')).toBeInTheDocument()
    })
    expect(searchSpy).toHaveBeenNthCalledWith(
      4,
      expect.objectContaining({ query: 'sym4', routeChoice: 'kind_b', scopeChoice: 'all' }),
      expect.anything(),
    )

    // Scientific markup <sup>4</sup> renders as an actual <sup> element inside the option label.
    expect(list.querySelector('sup')?.textContent).toBe('4')

    fireEvent.click(within(list).getByText('ENT:3'))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith('subject', 'ta1.scope1', 3)
    })
    searchSpy.mockRestore()
  })

  it('prevents delayed same-revision init response from overwriting toggled scope controls while preserving warnings', async () => {
    let resolveDelayedInit: ((value: CurationTypeaheadResponse) => void) | null = null
    const searchSpy = vi.spyOn(workspaceService, 'searchCurationTypeahead')
      // Delayed initial open at rev 3 (narrowed default scope + obsolete warning)
      .mockImplementationOnce(
        () =>
          new Promise<CurationTypeaheadResponse>((resolve) => {
            resolveDelayedInit = resolve
          }),
      )
      // Fast search response arriving before init settles, exposing scope toggle
      .mockResolvedValueOnce({
        status: 'ok',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Default scope Alpha',
        scope_toggle_label: 'All scopes',
        scope_toggle_active: false,
        scope_toggle_choice: 'all',
        options: [{ candidate_key: 'ta1.narrow', label: 'alphaA', identifier: 'ENT:1' }],
      })
      // User toggles All scopes ON -> fast response with wide scope
      .mockResolvedValueOnce({
        status: 'ok',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'All scopes Alpha',
        scope_toggle_label: 'All scopes',
        scope_toggle_active: true,
        scope_toggle_choice: 'default',
        options: [{ candidate_key: 'ta1.wide', label: 'alphaWide', identifier: 'ENT:2' }],
      })

    renderDialog({ debounceMs: 5, fieldLabel: 'Subject', fieldPath: 'subject', pickerPaths: ['subject'] })
    const input = screen.getByLabelText('Search Subject')
    fireEvent.change(input, { target: { value: 'alph' } })

    const list = screen.getByTestId('static-option-picker-list')
    await waitFor(() => {
      expect(within(list).getByText('alphaA')).toBeInTheDocument()
    })

    // Toggle All scopes ON before init resolves: switch reflects checked immediately!
    const scopeSwitch = screen.getByLabelText('All scopes') as HTMLInputElement
    fireEvent.click(scopeSwitch)
    expect(scopeSwitch.checked).toBe(true)

    await waitFor(() => {
      expect(screen.getByTestId('picker-scope-subtitle')).toHaveTextContent('All scopes Alpha')
      expect(within(list).getByText('alphaWide')).toBeInTheDocument()
    })

    // Now the delayed rev-3 init settles with narrowed default scope + obsolete warning:
    // warning MUST surface, but toggled All scopes & wide scope_label MUST NOT be overwritten!
    resolveDelayedInit!({
      status: 'query_too_short',
      envelope_revision: 3,
      min_query_chars: 3,
      scope_label: 'Default scope Alpha',
      scope_toggle_label: 'All scopes',
      scope_toggle_active: false,
      scope_toggle_choice: 'all',
      current_status: 'obsolete',
      current_warning: 'Current record ENT:0 is obsolete.',
      options: [],
    })

    await waitFor(() => {
      expect(screen.getByTestId('picker-current-warning')).toHaveTextContent('ENT:0 is obsolete')
    })
    expect((screen.getByLabelText('All scopes') as HTMLInputElement).checked).toBe(true)
    expect(screen.getByTestId('picker-scope-subtitle')).toHaveTextContent('All scopes Alpha')
    searchSpy.mockRestore()
  })

  it('supports root-level empty picker path by falling back to the active cell fieldPath for search and save', async () => {
    const searchSpy = vi.spyOn(workspaceService, 'searchCurationTypeahead')
      .mockResolvedValueOnce({
        status: 'query_too_short',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Root records',
        options: [],
      })
      .mockResolvedValueOnce({
        status: 'ok',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Root records',
        options: [{ candidate_key: 'ta1.root1', label: 'recA', identifier: 'REC:1' }],
      })

    const { onSave } = renderDialog({
      debounceMs: 5,
      fieldLabel: 'Record ID',
      fieldPath: 'primary_external_id',
      pickerPaths: [''],
    })

    await waitFor(() => {
      expect(screen.getByTestId('picker-scope-subtitle')).toHaveTextContent('Root records')
    })
    expect(searchSpy).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({ fieldPath: 'primary_external_id' }),
      expect.anything(),
    )

    fireEvent.change(screen.getByLabelText('Search Record ID'), { target: { value: 'recA' } })
    const list = screen.getByTestId('static-option-picker-list')
    await waitFor(() => {
      expect(within(list).getByText('recA')).toBeInTheDocument()
    })
    fireEvent.click(within(list).getByText('recA'))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith('primary_external_id', 'ta1.root1', 3)
    })
    searchSpy.mockRestore()
  })

  it('preserves cross-species default/narrow toggle pair across rapid clicks before delayed response settles', async () => {
    const searchSpy = vi.spyOn(workspaceService, 'searchCurationTypeahead')
      .mockResolvedValueOnce({
        status: 'query_too_short',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'All scopes',
        scope_toggle_label: 'All scopes',
        scope_toggle_active: true,
        scope_toggle_choice: 'narrow',
        options: [],
      })
      .mockImplementation(
        () => new Promise<CurationTypeaheadResponse>(() => {
          // Keep responses pending to exercise rapid optimistic toggling.
        }),
      )

    renderDialog({ debounceMs: 5, fieldLabel: 'Cross-species gene', fieldPath: 'related_genes[0]', pickerPaths: ['related_genes[0]'] })
    await waitFor(() => {
      expect((screen.getByLabelText('All scopes') as HTMLInputElement).checked).toBe(true)
    })

    const toggle = screen.getByLabelText('All scopes') as HTMLInputElement
    // Click 1: ON -> OFF (sends 'narrow')
    fireEvent.click(toggle)
    expect(toggle.checked).toBe(false)
    // Click 2: OFF -> ON before response (sends 'default')
    fireEvent.click(toggle)
    expect(toggle.checked).toBe(true)
    // Click 3: ON -> OFF before response (MUST send 'narrow', NOT 'all'!)
    fireEvent.click(toggle)
    expect(toggle.checked).toBe(false)

    await waitFor(() => {
      expect(searchSpy).toHaveBeenLastCalledWith(
        expect.objectContaining({ scopeChoice: 'narrow' }),
        expect.anything(),
      )
    })
    searchSpy.mockRestore()
  })

  it('surfaces persisted validator candidates and curator message on root typeahead picker and populates signed live search on click', async () => {
    const onSave = vi.fn().mockResolvedValue(true)
    const searchSpy = vi.spyOn(workspaceService, 'searchCurationTypeahead')
      .mockResolvedValueOnce({
        status: 'query_too_short',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Mouse alleles',
        options: [],
      })
      .mockResolvedValueOnce({
        status: 'ok',
        envelope_revision: 3,
        min_query_chars: 3,
        scope_label: 'Mouse alleles',
        options: [
          {
            candidate_key: 'ta1.opt1',
            identifier: 'ENTITY:5750793',
            label: 'Gt(ROSA)26Sor<sup>tm47(CAG-EGFP*)Hze</sup>',
            details: { subtitle: 'Mouse (Mus musculus)' },
          },
        ],
      })

    renderDialog({
      debounceMs: 5,
      fieldLabel: 'Allele label',
      fieldPath: 'allele_label',
      pickerPaths: [''],
      onSave,
      resolutionValues: [
        {
          value_path: '',
          display_text: 'UNRESOLVED',
          mention: 'Ai47',
          resolution_state: 'unresolved',
          lookup_outcome: 'unresolved',
          lookup_result: 'Unresolved by validator',
          validator_explanation: 'Synonym match requires confirmation.',
          validator_curator_message: 'Review single plausible Ai47 candidate below.',
          override_disagreements: [],
          identity_field_paths: ['allele_identifier', 'allele_label', 'allele_taxon'],
          id_key: 'allele_identifier',
          label_key: 'allele_label',
          validated_keys: ['allele_taxon'],
          stored_identity: {},
          container_protected: false,
          overridable: true,
        },
      ],
      candidateMatches: [
        {
          label: 'Gt(ROSA)26Sor<sup>tm47(CAG-EGFP*)Hze</sup>',
          identifier: 'ENTITY:5750793',
          scientific_assessment: {
            disposition: 'plausible',
            explanation: 'Sole exact synonym hit for Ai47.',
          },
        },
        ...Array.from({ length: 4 }, (_, index) => ({
          label: `Gt(ROSA)26Sor<sup>tm${index + 1}</sup>`,
          identifier: `ENTITY:${6000 + index}`,
          scientific_assessment: {
            disposition: 'plausible',
            explanation: `Alternative ROSA26 reporter line #${index + 1}.`,
          },
        })),
      ],
    })

    const validatorPanel = screen.getByTestId('typeahead-validator-panel')
    expect(validatorPanel).toHaveStyle({ overflowY: 'auto' })
    expect(screen.getByTestId('typeahead-validator-context')).toHaveTextContent(
      'Review single plausible Ai47 candidate below.',
    )
    // Expands safely within the bounded scrollable panel without hiding live search results.
    fireEvent.click(within(validatorPanel).getByRole('button', { name: 'Show 2 more' }))
    expect(screen.getByTestId('candidate-match-option-ENTITY:6003')).toBeInTheDocument()

    const optionBtn = screen.getByTestId('candidate-match-option-ENTITY:5750793')
    expect(optionBtn.querySelector('sup')?.textContent).toBe('tm47(CAG-EGFP*)Hze')

    fireEvent.click(optionBtn)
    expect(within(optionBtn).getByText('Searching')).toBeInTheDocument()

    await waitFor(() => {
      expect(searchSpy).toHaveBeenLastCalledWith(
        expect.objectContaining({
          fieldPath: 'allele_label',
          query: 'ENTITY:5750793',
        }),
        expect.anything(),
      )
    })

    const list = screen.getByTestId('static-option-picker-list')
    await waitFor(() => {
      expect(within(list).getByText('ENTITY:5750793')).toBeInTheDocument()
    })
    fireEvent.click(within(list).getByText('ENTITY:5750793'))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith('allele_label', 'ta1.opt1', 3)
    })
    searchSpy.mockRestore()
  })
})
