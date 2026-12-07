import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { CurationWorkspaceRequestError } from '@/features/curation/services/curationWorkspaceService'
import type { CurationDocumentRef } from '@/features/curation/types'
import { ApiHttpError, type DocumentSourceProviderMetadata } from '@/services/weaviate'
import DocumentReferenceControl, {
  type DocumentReferenceActions,
  type DocumentReferenceTarget,
} from './DocumentReferenceControl'

const presentation: DocumentSourceProviderMetadata = {
  displayLabel: 'Fixture Source',
  shortLabel: 'FIX',
  referenceLabelPriority: null,
  identifierExamples: ['PMID:123'],
}

function document(
  overrides: Partial<CurationDocumentRef & DocumentReferenceTarget> = {},
): CurationDocumentRef & DocumentReferenceTarget {
  return { document_id: 'doc-1', title: 'My uploaded paper', filename: 'upload.pdf', ...overrides }
}

const mockActions = {
  find: vi.fn(),
  link: vi.fn(),
  unlink: vi.fn(),
}

function renderControl(
  overrides: Partial<CurationDocumentRef & DocumentReferenceTarget> = {},
  importEnabled = true,
  extraProps: {
    actions?: DocumentReferenceActions
    disabled?: boolean
    onRetrySource?: () => void
    presentation?: DocumentSourceProviderMetadata | null
    sourceCheckFailed?: boolean
    variant?: 'inline' | 'header-action'
  } = {},
) {
  const onChanged = vi.fn().mockResolvedValue(undefined)
  render(
    <DocumentReferenceControl
      actions={extraProps.actions ?? mockActions}
      disabled={extraProps.disabled}
      document={document(overrides)}
      importEnabled={importEnabled}
      onChanged={onChanged}
      onRetrySource={extraProps.onRetrySource}
      presentation={extraProps.presentation !== undefined ? extraProps.presentation : (importEnabled ? presentation : null)}
      sourceCheckFailed={extraProps.sourceCheckFailed}
      variant={extraProps.variant}
    />,
  )
  return { onChanged }
}

async function findPaper(identifier = 'PMID:1', triggerLabel = 'Link to Fixture Source') {
  fireEvent.click(screen.getByRole('button', { name: triggerLabel }))
  fireEvent.change(await screen.findByLabelText('Identifier'), { target: { value: identifier } })
  fireEvent.click(screen.getByRole('button', { name: 'Find' }))
}

describe('DocumentReferenceControl', () => {
  beforeEach(() => {
    mockActions.find.mockReset()
    mockActions.link.mockReset()
    mockActions.unlink.mockReset()
  })

  it('offers linking when a document has no reference', () => {
    renderControl()

    expect(screen.getByText('Not linked to Fixture Source')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Link to Fixture Source' })).toBeEnabled()
  })

  it('shows nothing when import is off and there is no reference', () => {
    renderControl({}, false)

    expect(screen.queryByText(/Not linked/)).not.toBeInTheDocument()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })

  it('shows an imported reference with no actions', () => {
    renderControl({ reference_curie: 'SOURCE:1', reference_source: 'imported' })

    expect(screen.getByText('Fixture Source: SOURCE:1')).toBeInTheDocument()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })

  it('keeps showing a curator link with no actions when import is off', () => {
    renderControl({ reference_curie: 'SOURCE:2', reference_source: 'curator_link' }, false)

    expect(screen.getByText('Reference: SOURCE:2')).toBeInTheDocument()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })

  it('shows the found paper beside this document and saves only after confirming', async () => {
    mockActions.find.mockResolvedValue({
      status: 'found',
      message: 'Found.',
      reference_curie: 'SOURCE:9',
      reference_title: 'The found paper',
      external_ids: { pmid: '23970418', doi: '10.1234/example' },
    })
    mockActions.link.mockResolvedValue({
      status: 'linked',
      message: 'Linked.',
      reference_curie: 'SOURCE:9',
      reference_title: 'The found paper',
    })
    const { onChanged } = renderControl()

    await findPaper()

    expect(await screen.findByText('The found paper')).toBeInTheDocument()
    expect(screen.getByText('SOURCE:9')).toBeInTheDocument()
    expect(screen.getByText('PMID: 23970418 · DOI: 10.1234/example')).toBeInTheDocument()
    expect(screen.getByText('My uploaded paper')).toBeInTheDocument()
    expect(screen.getByText('upload.pdf')).toBeInTheDocument()
    expect(mockActions.find).toHaveBeenCalledWith('PMID:1')
    expect(mockActions.link).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: 'Link this paper' }))

    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))
    expect(mockActions.link).toHaveBeenCalledWith('PMID:1')
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('shows the server message and offers no confirmation when the paper is not found', async () => {
    mockActions.find.mockResolvedValue({
      status: 'not_found',
      message: 'We could not find this paper in the literature source.',
    })
    const { onChanged } = renderControl()

    await findPaper()

    expect(await screen.findByText('We could not find this paper in the literature source.'))
      .toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Link this paper' })).not.toBeInTheDocument()
    expect(onChanged).not.toHaveBeenCalled()
  })

  it('drops the found paper when the identifier changes', async () => {
    mockActions.find.mockResolvedValue({
      status: 'found',
      message: 'Found.',
      reference_curie: 'SOURCE:9',
      reference_title: 'The found paper',
    })
    renderControl()

    await findPaper()
    await screen.findByText('The found paper')
    fireEvent.change(screen.getByLabelText('Identifier'), { target: { value: 'PMID:2' } })

    expect(screen.queryByText('The found paper')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Link this paper' })).not.toBeInTheDocument()
  })

  it('stays open and saves nothing when linking fails after finding', async () => {
    mockActions.find.mockResolvedValue({
      status: 'found',
      message: 'Found.',
      reference_curie: 'SOURCE:9',
      reference_title: 'The found paper',
    })
    mockActions.link.mockResolvedValue({
      status: 'source_unavailable',
      message: 'The literature source is unavailable.',
    })
    const { onChanged } = renderControl()

    await findPaper()
    await screen.findByText('The found paper')
    fireEvent.click(screen.getByRole('button', { name: 'Link this paper' }))

    expect(await screen.findByText('The literature source is unavailable.')).toBeInTheDocument()
    expect(onChanged).not.toHaveBeenCalled()
    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })

  it('closes without saving on cancel', async () => {
    const { onChanged } = renderControl()

    fireEvent.click(screen.getByRole('button', { name: 'Link to Fixture Source' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Cancel' }))

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(mockActions.find).not.toHaveBeenCalled()
    expect(onChanged).not.toHaveBeenCalled()
  })

  it('unlinks a curator link after confirming', async () => {
    mockActions.unlink.mockResolvedValue({ status: 'unlinked', message: 'Unlinked.' })
    const { onChanged } = renderControl({
      reference_curie: 'SOURCE:2',
      reference_source: 'curator_link',
    })

    fireEvent.click(screen.getByRole('button', { name: 'Unlink' }))
    expect(mockActions.unlink).not.toHaveBeenCalled()
    expect(screen.queryByTestId('unlink-provider-supplements-warning')).not.toBeInTheDocument()
    fireEvent.click(await screen.findByRole('button', { name: 'Unlink this paper' }))

    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))
    expect(mockActions.unlink).toHaveBeenCalledTimes(1)
  })

  it('shows a warning and still allows unlinking when provider supplements are attached', async () => {
    mockActions.unlink.mockResolvedValue({ status: 'unlinked', message: 'Unlinked.' })
    const { onChanged } = renderControl({
      reference_curie: 'SOURCE:2',
      reference_source: 'curator_link',
      provider_supplement_count: 1,
    })

    fireEvent.click(screen.getByRole('button', { name: 'Unlink' }))
    const warning = await screen.findByTestId('unlink-provider-supplements-warning')
    expect(warning).toHaveTextContent(
      '1 supplemental file from Fixture Source is attached to this paper. It will stay on this paper after unlinking unless you remove it manually.',
    )

    const confirmButton = screen.getByRole('button', { name: 'Unlink this paper' })
    expect(confirmButton).toBeEnabled()
    fireEvent.click(confirmButton)

    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))
    expect(mockActions.unlink).toHaveBeenCalledTimes(1)
  })

  it('pluralizes the unlink warning when multiple provider supplements are attached', async () => {
    renderControl({
      reference_curie: 'SOURCE:2',
      reference_source: 'curator_link',
      provider_supplement_count: 3,
    })

    fireEvent.click(screen.getByRole('button', { name: 'Unlink' }))
    const warning = await screen.findByTestId('unlink-provider-supplements-warning')
    expect(warning).toHaveTextContent(
      '3 supplemental files from Fixture Source are attached to this paper. They will stay on this paper after unlinking unless you remove them manually.',
    )
  })

  it('refreshes provider supplement count on opening the unlink dialog so stale 0 still shows the warning', async () => {
    let resolveRefresh!: (count: number) => void
    const refreshProviderSupplementCount = vi.fn(
      () => new Promise<number>((resolve) => { resolveRefresh = resolve }),
    )
    mockActions.unlink.mockResolvedValue({ status: 'unlinked', message: 'Unlinked.' })
    const { onChanged } = renderControl(
      {
        reference_curie: 'SOURCE:2',
        reference_source: 'curator_link',
        provider_supplement_count: 0,
      },
      true,
      {
        actions: {
          ...mockActions,
          refreshProviderSupplementCount,
        },
      },
    )

    fireEvent.click(screen.getByRole('button', { name: 'Unlink' }))
    expect(await screen.findByText('Checking attached supplemental files...')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Unlink this paper' })).toBeDisabled()

    resolveRefresh(2)

    const warning = await screen.findByTestId('unlink-provider-supplements-warning')
    expect(warning).toHaveTextContent(
      '2 supplemental files from Fixture Source are attached to this paper. They will stay on this paper after unlinking unless you remove them manually.',
    )
    const confirmButton = screen.getByRole('button', { name: 'Unlink this paper' })
    expect(confirmButton).toBeEnabled()
    fireEvent.click(confirmButton)

    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))
    expect(refreshProviderSupplementCount).toHaveBeenCalledTimes(1)
  })

  it('shows a non-blocking fallback warning if checking attached supplements fails when opening unlink', async () => {
    const refreshProviderSupplementCount = vi.fn().mockRejectedValue(new Error('network blip'))
    mockActions.unlink.mockResolvedValue({ status: 'unlinked', message: 'Unlinked.' })
    const { onChanged } = renderControl(
      {
        reference_curie: 'SOURCE:2',
        reference_source: 'curator_link',
        provider_supplement_count: 0,
      },
      true,
      {
        actions: {
          ...mockActions,
          refreshProviderSupplementCount,
        },
      },
    )

    fireEvent.click(screen.getByRole('button', { name: 'Unlink' }))
    const warning = await screen.findByTestId('unlink-provider-supplements-warning')
    expect(warning).toHaveTextContent(
      'Could not verify whether supplemental files from Fixture Source are attached. Any attached supplemental files will stay on this paper after unlinking unless you remove them manually.',
    )
    const confirmButton = screen.getByRole('button', { name: 'Unlink this paper' })
    expect(confirmButton).toBeEnabled()
    fireEvent.click(confirmButton)

    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))
  })

  it('locks the identifier during Find and links the identifier that was found', async () => {
    let finishFind: (value: unknown) => void = () => {}
    mockActions.find.mockReturnValue(new Promise((resolve) => { finishFind = resolve }))
    mockActions.link.mockResolvedValue({
      status: 'linked',
      message: 'Linked.',
      reference_curie: 'SOURCE:1',
    })
    renderControl()

    await findPaper('PMID:1')
    expect(screen.getByLabelText('Identifier')).toBeDisabled()
    finishFind({
      status: 'found',
      message: 'Found.',
      reference_curie: 'SOURCE:1',
      reference_title: 'Paper one',
    })
    await screen.findByText('Paper one')
    fireEvent.click(screen.getByRole('button', { name: 'Link this paper' }))

    await waitFor(() => expect(mockActions.link).toHaveBeenCalledWith('PMID:1'))
  })

  it('reports a saved link when only the screen refresh fails', async () => {
    mockActions.find.mockResolvedValue({
      status: 'found',
      message: 'Found.',
      reference_curie: 'SOURCE:9',
      reference_title: 'The found paper',
    })
    mockActions.link.mockResolvedValue({
      status: 'linked',
      message: 'Linked.',
      reference_curie: 'SOURCE:9',
    })
    const { onChanged } = renderControl()
    onChanged.mockRejectedValue(new Error('Save your current edits first.'))

    await findPaper()
    await screen.findByText('The found paper')
    fireEvent.click(screen.getByRole('button', { name: 'Link this paper' }))

    expect(await screen.findByText('Saved, but the screen did not refresh. Reload this page.'))
      .toBeInTheDocument()
    expect(screen.queryByText('Save your current edits first.')).not.toBeInTheDocument()
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('reports a saved unlink when only the screen refresh fails', async () => {
    mockActions.unlink.mockResolvedValue({ status: 'unlinked', message: 'Unlinked.' })
    const { onChanged } = renderControl({
      reference_curie: 'SOURCE:2',
      reference_source: 'curator_link',
    })
    onChanged.mockRejectedValue(new Error('Refresh failed.'))

    fireEvent.click(screen.getByRole('button', { name: 'Unlink' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Unlink this paper' }))

    expect(await screen.findByText('Saved, but the screen did not refresh. Reload this page.'))
      .toBeInTheDocument()
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('refreshes the header when the server says the screen is out of date', async () => {
    mockActions.find.mockRejectedValue(
      new CurationWorkspaceRequestError(409, 'This paper is already linked.', null),
    )
    const { onChanged } = renderControl()

    await findPaper()

    expect(await screen.findByText('This paper is already linked.')).toBeInTheDocument()
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))
  })

  it('shows conflict-refresh warning (never Saved) when refresh fails after a 409 conflict', async () => {
    mockActions.find.mockRejectedValue(
      new CurationWorkspaceRequestError(409, 'This paper is already linked.', null),
    )
    const { onChanged } = renderControl()
    onChanged.mockRejectedValue(new Error('Refresh failed.'))

    await findPaper()

    expect(await screen.findByText('This paper is already linked.')).toBeInTheDocument()
    expect(
      await screen.findByText(
        'This paper changed elsewhere, and the screen could not refresh. Reload this page.',
      ),
    ).toBeInTheDocument()
    expect(
      screen.queryByText('Saved, but the screen did not refresh. Reload this page.'),
    ).not.toBeInTheDocument()
  })

  it('clears stale Link dialog state after a post-409 state flip so it does not reopen later', async () => {
    mockActions.find.mockRejectedValue(
      new CurationWorkspaceRequestError(409, 'This paper is already linked.', null),
    )
    const onChanged = vi.fn().mockResolvedValue(undefined)
    const view = render(
      <DocumentReferenceControl
        actions={mockActions}
        document={document()}
        importEnabled
        onChanged={onChanged}
        presentation={presentation}
      />,
    )

    await findPaper()
    expect(await screen.findByText('This paper is already linked.')).toBeInTheDocument()
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))

    // Parent refreshes document to linked state -> effect clears dialog state.
    view.rerender(
      <DocumentReferenceControl
        actions={mockActions}
        document={document({ reference_curie: 'SOURCE:9', reference_source: 'curator_link' })}
        importEnabled
        onChanged={onChanged}
        presentation={presentation}
      />,
    )
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

    // If document later becomes unlinked again, the stale Link dialog must NOT pop back open.
    view.rerender(
      <DocumentReferenceControl
        actions={mockActions}
        document={document({ reference_curie: null, reference_source: null })}
        importEnabled
        onChanged={onChanged}
        presentation={presentation}
      />,
    )
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('still invokes onChanged when unmounted while Link or Unlink mutation is in flight', async () => {
    let finishLink!: (value: unknown) => void
    mockActions.find.mockResolvedValue({
      status: 'found',
      message: 'Found.',
      reference_curie: 'SOURCE:9',
      reference_title: 'The found paper',
    })
    mockActions.link.mockReturnValue(new Promise((resolve) => { finishLink = resolve }))
    const onLinkChanged = vi.fn().mockResolvedValue(undefined)

    const linkView = render(
      <DocumentReferenceControl
        actions={mockActions}
        document={document()}
        importEnabled
        onChanged={onLinkChanged}
        presentation={presentation}
      />,
    )

    await findPaper()
    await screen.findByText('The found paper')
    fireEvent.click(screen.getByRole('button', { name: 'Link this paper' }))
    linkView.unmount()

    finishLink({ status: 'linked', message: 'Linked.', reference_curie: 'SOURCE:9' })
    await waitFor(() => expect(onLinkChanged).toHaveBeenCalledTimes(1))

    let finishUnlink!: (value: unknown) => void
    mockActions.unlink.mockReturnValue(new Promise((resolve) => { finishUnlink = resolve }))
    const onUnlinkChanged = vi.fn().mockResolvedValue(undefined)

    const unlinkView = render(
      <DocumentReferenceControl
        actions={mockActions}
        document={document({ reference_curie: 'SOURCE:9', reference_source: 'curator_link' })}
        importEnabled
        onChanged={onUnlinkChanged}
        presentation={presentation}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Unlink' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Unlink this paper' }))
    unlinkView.unmount()

    finishUnlink({ status: 'unlinked', message: 'Unlinked.' })
    await waitFor(() => expect(onUnlinkChanged).toHaveBeenCalledTimes(1))
  })

  it('refreshes when a documents API 409 ApiHttpError reports stale state', async () => {
    mockActions.find.mockRejectedValue(
      new ApiHttpError('This paper is already linked.', 409),
    )
    const { onChanged } = renderControl({}, true, { variant: 'header-action' })

    await findPaper('PMID:1', 'Link to FIX')

    expect(await screen.findByText('This paper is already linked.')).toBeInTheDocument()
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))
  })

  it('does not refresh the header on other request failures', async () => {
    mockActions.find.mockRejectedValue(
      new CurationWorkspaceRequestError(500, 'Server error.', null),
    )
    const { onChanged } = renderControl()

    await findPaper()

    expect(await screen.findByText('Server error.')).toBeInTheDocument()
    expect(onChanged).not.toHaveBeenCalled()
  })

  it('says so and offers a retry when the source settings could not be read', () => {
    const onRetrySource = vi.fn()
    renderControl({}, false, { onRetrySource, sourceCheckFailed: true })

    expect(screen.getByText('Could not check the literature source.')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(onRetrySource).toHaveBeenCalledTimes(1)
  })

  it('keeps showing a reference when the source settings could not be read', () => {
    renderControl(
      { reference_curie: 'SOURCE:2', reference_source: 'curator_link' },
      false,
      { onRetrySource: vi.fn(), sourceCheckFailed: true },
    )

    expect(screen.getByText('Reference: SOURCE:2')).toBeInTheDocument()
    expect(screen.getByText('Could not check the literature source.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Unlink' })).not.toBeInTheDocument()
  })

  describe('header-action variant (Documents Details Source header)', () => {
    it('renders non-wrapping Link button and completes two-step link flow', async () => {
      mockActions.find.mockResolvedValue({
        status: 'found',
        message: 'Found.',
        reference_curie: 'SOURCE:42',
        reference_title: 'Matched Paper Title',
      })
      mockActions.link.mockResolvedValue({
        status: 'linked',
        message: 'Linked.',
        reference_curie: 'SOURCE:42',
      })
      const { onChanged } = renderControl({}, true, { variant: 'header-action' })

      const linkButton = screen.getByRole('button', { name: 'Link to FIX' })
      expect(linkButton).toHaveStyle({ whiteSpace: 'nowrap', flexShrink: '0' })

      await findPaper('PMID:42', 'Link to FIX')
      expect(await screen.findByText('Matched Paper Title')).toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: 'Link this paper' }))

      await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))
      expect(mockActions.link).toHaveBeenCalledWith('PMID:42')
    })

    it('renders non-wrapping Unlink button for curator-linked uploads', async () => {
      mockActions.unlink.mockResolvedValue({ status: 'unlinked', message: 'Unlinked.' })
      const { onChanged } = renderControl(
        { reference_curie: 'SOURCE:42', reference_source: 'curator_link' },
        true,
        { variant: 'header-action' },
      )

      const unlinkButton = screen.getByRole('button', { name: 'Unlink' })
      expect(unlinkButton).toHaveStyle({ whiteSpace: 'nowrap', flexShrink: '0' })
      fireEvent.click(unlinkButton)
      fireEvent.click(await screen.findByRole('button', { name: 'Unlink this paper' }))

      await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))
      expect(mockActions.unlink).toHaveBeenCalledTimes(1)
    })

    it('renders Imported badge with no Link or Unlink button for imported papers', () => {
      renderControl(
        { reference_curie: 'SOURCE:1', reference_source: 'imported' },
        true,
        { variant: 'header-action' },
      )

      expect(screen.getByText('Imported from FIX')).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Unlink' })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: /Link/ })).not.toBeInTheDocument()
    })
  })

  it('updates an open unlink dialog warning when a newer supplement count arrives from the parent', async () => {
    const refreshProviderSupplementCount = vi.fn().mockResolvedValue(0)
    const { rerender } = render(
      <DocumentReferenceControl
        document={{
          title: 'Example Paper',
          reference_curie: 'SOURCE:42',
          reference_source: 'curator_link',
          provider_supplement_count: 0,
        }}
        importEnabled={true}
        presentation={presentation}
        actions={{ ...mockActions, refreshProviderSupplementCount }}
        onChanged={vi.fn()}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Unlink' }))
    await screen.findByText('Unlink this paper?')
    await waitFor(() => expect(refreshProviderSupplementCount).toHaveBeenCalledTimes(1))
    expect(screen.queryByTestId('unlink-provider-supplements-warning')).not.toBeInTheDocument()

    // While the confirmation stays open, a background supplement add finishes and updates the parent count.
    rerender(
      <DocumentReferenceControl
        document={{
          title: 'Example Paper',
          reference_curie: 'SOURCE:42',
          reference_source: 'curator_link',
          provider_supplement_count: 1,
        }}
        importEnabled={true}
        presentation={presentation}
        actions={{ ...mockActions, refreshProviderSupplementCount }}
        onChanged={vi.fn()}
      />,
    )

    const warning = await screen.findByTestId('unlink-provider-supplements-warning')
    expect(warning).toHaveTextContent(/1 supplemental file from Fixture Source is attached/i)
    expect(screen.getByRole('button', { name: 'Unlink this paper' })).toBeEnabled()
  })

  it('discards a late 0 count check after a newer parent count arrives while unlink dialog is open', async () => {
    let resolveOpeningCheck!: (value: number) => void
    const refreshProviderSupplementCount = vi.fn(
      () => new Promise<number>((resolve) => { resolveOpeningCheck = resolve }),
    )
    const { rerender } = render(
      <DocumentReferenceControl
        document={{
          title: 'Example Paper',
          reference_curie: 'SOURCE:42',
          reference_source: 'curator_link',
          provider_supplement_count: 0,
        }}
        importEnabled={true}
        presentation={presentation}
        actions={{ ...mockActions, refreshProviderSupplementCount }}
        onChanged={vi.fn()}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Unlink' }))
    await screen.findByText('Unlink this paper?')
    expect(refreshProviderSupplementCount).toHaveBeenCalledTimes(1)

    // Before the opening GET resolves, a background supplement add finishes and parent passes count 1.
    rerender(
      <DocumentReferenceControl
        document={{
          title: 'Example Paper',
          reference_curie: 'SOURCE:42',
          reference_source: 'curator_link',
          provider_supplement_count: 1,
        }}
        importEnabled={true}
        presentation={presentation}
        actions={{ ...mockActions, refreshProviderSupplementCount }}
        onChanged={vi.fn()}
      />,
    )

    expect(await screen.findByTestId('unlink-provider-supplements-warning')).toHaveTextContent(
      /1 supplemental file from Fixture Source is attached/i,
    )

    // Now the stale opening GET resolves with 0; it must NOT hide the warning.
    resolveOpeningCheck(0)
    await waitFor(() => {
      expect(screen.getByTestId('unlink-provider-supplements-warning')).toHaveTextContent(
        /1 supplemental file from Fixture Source is attached/i,
      )
    })
    expect(screen.getByRole('button', { name: 'Unlink this paper' })).toBeEnabled()
  })

  it('shows the non-blocking warning and keeps unlink enabled when the opening count check is discarded (undefined)', async () => {
    const refreshProviderSupplementCount = vi.fn().mockResolvedValue(undefined)
    render(
      <DocumentReferenceControl
        document={{
          title: 'Example Paper',
          reference_curie: 'SOURCE:42',
          reference_source: 'curator_link',
          provider_supplement_count: 0,
        }}
        importEnabled={true}
        presentation={presentation}
        actions={{ ...mockActions, refreshProviderSupplementCount }}
        onChanged={vi.fn()}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Unlink' }))
    await screen.findByText('Unlink this paper?')

    const warning = await screen.findByTestId('unlink-provider-supplements-warning')
    expect(warning).toHaveTextContent(
      /Could not verify whether supplemental files from Fixture Source are attached/i,
    )
    expect(screen.getByRole('button', { name: 'Unlink this paper' })).toBeEnabled()
  })

  it('dismisses an open unlink confirmation if the document is relinked to another reference', async () => {
    const { rerender } = render(
      <DocumentReferenceControl
        document={{
          title: 'Example Paper',
          reference_curie: 'SOURCE:A',
          reference_source: 'curator_link',
          provider_supplement_count: 0,
        }}
        importEnabled={true}
        presentation={presentation}
        actions={mockActions}
        onChanged={vi.fn()}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Unlink' }))
    expect(await screen.findByText('Unlink this paper?')).toBeInTheDocument()

    // Another tab or opening refresh reports the document is now linked to SOURCE:B.
    rerender(
      <DocumentReferenceControl
        document={{
          title: 'Example Paper',
          reference_curie: 'SOURCE:B',
          reference_source: 'curator_link',
          provider_supplement_count: 0,
        }}
        importEnabled={true}
        presentation={presentation}
        actions={mockActions}
        onChanged={vi.fn()}
      />,
    )

    await waitFor(() => {
      expect(screen.queryByText('Unlink this paper?')).not.toBeInTheDocument()
    })
    expect(screen.getByText('Fixture Source: SOURCE:B')).toBeInTheDocument()
    expect(mockActions.unlink).not.toHaveBeenCalled()
  })
})
