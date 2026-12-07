import { describe, expect, it, vi } from 'vitest'
import { screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import type { ViewerFile } from '@/components/pdfViewer/viewerFiles'
import { render } from '@/test/test-utils'

import FileReadingMenu, {
  formatReadingLabel,
  formatReadingTooltip,
} from './FileReadingMenu'

function makeFile(overrides: Partial<ViewerFile> & Pick<ViewerFile, 'file_id' | 'role' | 'display_name' | 'tab_order'>): ViewerFile {
  const isPdf = overrides.display_mode !== 'text'
  const isReady = (overrides.status ?? 'ready') === 'ready'
  return {
    display_mode: isPdf ? 'local_pdf' : 'text',
    status: 'ready',
    page_count: isPdf && isReady ? 8 : null,
    content_url: isPdf && isReady ? `/api/pdf-viewer/documents/doc-1/files/${overrides.file_id}/content` : null,
    download_url: isReady ? `/api/weaviate/documents/doc-1/files/${overrides.file_id}/download` : null,
    text_url: !isPdf && isReady ? `/api/pdf-viewer/documents/doc-1/files/${overrides.file_id}/text` : null,
    ...overrides,
  }
}

const MAIN_FILE = makeFile({
  file_id: 'file-main',
  role: 'main',
  display_name: 'smith_2026_main_manuscript.pdf',
  tab_order: 0,
})

const SHORT_SUPP = makeFile({
  file_id: 'file-supp-1',
  role: 'supplement',
  display_name: 'Table_S1.csv',
  display_mode: 'text',
  tab_order: 1,
})

const LONG_SUPP = makeFile({
  file_id: 'file-supp-2',
  role: 'supplement',
  display_name: 'PMC12345678_Supplemental_Table_S2_Long_Gene_Expression_Dataset.tsv',
  display_mode: 'text',
  tab_order: 2,
})

const PENDING_SUPP = makeFile({
  file_id: 'file-supp-pending',
  role: 'supplement',
  display_name: 'Pending_Supplement.csv',
  display_mode: 'text',
  status: 'pending',
  tab_order: 3,
})

describe('formatReadingLabel', () => {
  it('formats all compact label forms cleanly', () => {
    const threeFiles = [MAIN_FILE, SHORT_SUPP, LONG_SUPP]
    const twoFiles = [MAIN_FILE, SHORT_SUPP]

    expect(formatReadingLabel(threeFiles, ['file-main', 'file-supp-1', 'file-supp-2'])).toBe('All 3 files')
    expect(formatReadingLabel(twoFiles, ['file-main', 'file-supp-1'])).toBe('Both files')
    expect(formatReadingLabel(threeFiles, ['file-main'])).toBe('Main paper')
    expect(formatReadingLabel([MAIN_FILE], ['file-main'])).toBe('Main paper')
    expect(formatReadingLabel(threeFiles, ['file-supp-1'])).toBe('Table_S1.csv')
    expect(formatReadingLabel(threeFiles, ['file-main', 'file-supp-1'])).toBe('2 of 3 files')
    expect(formatReadingLabel(threeFiles, [])).toBe('Nothing selected')
  })

  it('truncates long single supplement filenames while preserving full filenames in tooltip', () => {
    const files = [MAIN_FILE, LONG_SUPP]
    const label = formatReadingLabel(files, ['file-supp-2'])
    expect(label.endsWith('…')).toBe(true)
    expect(label.length).toBeLessThanOrEqual(28)
    expect(label).toBe('PMC12345678_Supplemental_Ta…')

    const customLabel = formatReadingLabel(files, ['file-supp-2'], { maxFilenameLength: 16 })
    expect(customLabel).toBe('PMC12345678_Sup…')

    const tooltip = formatReadingTooltip(files, ['file-supp-2'])
    expect(tooltip).toBe('PMC12345678_Supplemental_Table_S2_Long_Gene_Expression_Dataset.tsv')
  })

  it('ignores non-ready files and unknown file IDs', () => {
    const mixedFiles = [MAIN_FILE, SHORT_SUPP, PENDING_SUPP]
    expect(
      formatReadingLabel(mixedFiles, ['file-main', 'file-supp-1', 'file-supp-pending', 'stale-id']),
    ).toBe('Both files')
    expect(formatReadingLabel(mixedFiles, ['file-supp-pending', 'stale-id'])).toBe('Nothing selected')
  })
})

describe('FileReadingMenu', () => {
  it('shows full filenames in the dropdown and allows unticking all the way to 0', async () => {
    const user = userEvent.setup()
    const files = [MAIN_FILE, LONG_SUPP, PENDING_SUPP]
    let currentSelected = ['file-main', 'file-supp-2']
    const handleChange = vi.fn((nextIds: string[]) => {
      currentSelected = nextIds
    })

    const view = render(
      <FileReadingMenu
        files={files}
        selectedFileIds={currentSelected}
        onChange={handleChange}
      />,
    )

    const trigger = screen.getByRole('button', { name: /Reading: Both files/i })
    expect(trigger).toHaveAttribute('data-reading-empty', 'false')

    await user.click(trigger)
    const menu = screen.getByRole('menu', { name: 'Reading files' })

    // Non-ready pending supplement is excluded; full filenames appear in dropdown.
    expect(within(menu).getByText('smith_2026_main_manuscript.pdf')).toBeInTheDocument()
    expect(
      within(menu).getByText('PMC12345678_Supplemental_Table_S2_Long_Gene_Expression_Dataset.tsv'),
    ).toBeInTheDocument()
    expect(within(menu).queryByText('Pending_Supplement.csv')).not.toBeInTheDocument()

    // Untick main paper -> only long supplement remains (truncated on button).
    await user.click(within(menu).getByText('smith_2026_main_manuscript.pdf'))
    expect(handleChange).toHaveBeenLastCalledWith(['file-supp-2'])

    view.rerender(
      <FileReadingMenu
        files={files}
        selectedFileIds={currentSelected}
        onChange={handleChange}
      />,
    )
    expect(
      screen.getByRole('button', { name: /Reading: PMC12345678_Supplemental_Ta…/i, hidden: true }),
    ).toBeInTheDocument()

    // Untick the last remaining file -> never locked, drops cleanly to 0 ("Nothing selected").
    await user.click(
      within(screen.getByRole('menu', { name: 'Reading files' })).getByText(
        'PMC12345678_Supplemental_Table_S2_Long_Gene_Expression_Dataset.tsv',
      ),
    )
    expect(handleChange).toHaveBeenLastCalledWith([])
    await user.keyboard('{Escape}')

    view.rerender(
      <FileReadingMenu
        files={files}
        selectedFileIds={currentSelected}
        onChange={handleChange}
      />,
    )
    const emptyTrigger = screen.getByRole('button', { name: /Reading: Nothing selected/i })
    expect(emptyTrigger).toHaveAttribute('data-reading-empty', 'true')
    expect(emptyTrigger).toBeEnabled()
  })

  it('emits canonical tab-ordered file IDs when ticking files back on', async () => {
    const user = userEvent.setup()
    const files = [MAIN_FILE, SHORT_SUPP, LONG_SUPP]
    const handleChange = vi.fn()

    render(
      <FileReadingMenu
        files={files}
        selectedFileIds={['file-supp-2']}
        onChange={handleChange}
      />,
    )

    await user.click(screen.getByRole('button', { name: /Reading:/i }))
    await user.click(screen.getByText('smith_2026_main_manuscript.pdf'))
    expect(handleChange).toHaveBeenCalledWith(['file-main', 'file-supp-2'])
  })

  it('locks the button and closes an open menu when disabled', async () => {
    const user = userEvent.setup()
    const files = [MAIN_FILE, SHORT_SUPP]
    const handleChange = vi.fn()

    const view = render(
      <FileReadingMenu
        files={files}
        selectedFileIds={['file-main', 'file-supp-1']}
        onChange={handleChange}
        disabled={false}
      />,
    )

    await user.click(screen.getByRole('button', { name: /Reading: Both files/i }))
    expect(screen.getByRole('menu', { name: 'Reading files' })).toBeInTheDocument()

    view.rerender(
      <FileReadingMenu
        files={files}
        selectedFileIds={['file-main', 'file-supp-1']}
        onChange={handleChange}
        disabled
        disabledReason="Reading cannot be changed while a response is streaming."
      />,
    )

    expect(screen.queryByRole('menu', { name: 'Reading files' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Reading: Both files/i })).toBeDisabled()
  })

  it('surfaces pending supplements in the trigger and non-interactive menu section', async () => {
    const user = userEvent.setup()

    render(
      <FileReadingMenu
        files={[MAIN_FILE]}
        pendingSupplements={[
          { pending_key: 'k-s1', display_name: 'Table_S1.xlsx', state: 'waiting', pause_reason: null },
          { pending_key: 'k-s2', display_name: 'Dataset_S2.pdf', state: 'paused', pause_reason: 'auth_expired' },
        ]}
        selectedFileIds={['file-main']}
        onChange={vi.fn()}
      />,
    )

    const trigger = screen.getByRole('button', { name: 'Reading: Main paper, 2 pending' })
    expect(trigger).toHaveAttribute('data-reading-pending-count', '2')
    expect(trigger).toHaveTextContent('Main paper')
    expect(trigger).toHaveTextContent('2 pending')

    await user.click(trigger)
    const pendingSection = screen.getByTestId('reading-menu-pending-section')
    expect(pendingSection).toHaveTextContent('Not ready yet (not read by AI)')
    expect(pendingSection).toHaveTextContent('Table_S1.xlsx')
    expect(pendingSection).toHaveTextContent('Converting')
    expect(pendingSection).toHaveTextContent('Dataset_S2.pdf')
    expect(pendingSection).toHaveTextContent('Paused — sign in and open AI Curation to continue')
  })
})
