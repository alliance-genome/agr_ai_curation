import { ThemeProvider } from '@mui/material/styles'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { createAppTheme } from '@/theme'
import { TextFileView } from '../pdfViewer/TextFileView'
import type { ViewerSheetSummary } from '../pdfViewer/viewerFiles'
import {
  DOCUMENT_ID,
  TEXT_SUPPLEMENT_BLOCKS,
  TEXT_SUPPLEMENT_FILE_ID,
  textUrl,
} from '../pdfViewer/viewerFilesFixtures'
import { OmittedSheetsNote } from './OmittedSheetsNote'

const SINGLE_OMITTED: ViewerSheetSummary = {
  total_sheets: 5,
  kept_sheets: 4,
  omitted_sheets: [
    {
      index: 3,
      name: 'Raw_Counts',
      reason: 'table_row_too_wide',
      measured_value: 9200,
      limit_value: 7691,
    },
  ],
}

const THREE_OMITTED: ViewerSheetSummary = {
  total_sheets: 5,
  kept_sheets: 2,
  omitted_sheets: [
    { index: 2, name: 'Dump_A', reason: 'too_large', measured_value: 1_500_000, limit_value: 1_000_000 },
    { index: 3, name: 'Dump_B', reason: 'table_row_too_wide', measured_value: 8100, limit_value: 7691 },
    { index: 5, name: 'Dump_C', reason: 'table_stray_separator', measured_value: null, limit_value: null },
  ],
}

describe('OmittedSheetsNote', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('renders nothing when summary is absent or has zero omitted sheets', () => {
    const { container: emptyA } = render(<OmittedSheetsNote summary={null} />)
    expect(emptyA).toBeEmptyDOMElement()

    const { container: emptyB } = render(
      <OmittedSheetsNote summary={{ total_sheets: 3, kept_sheets: 3, omitted_sheets: [] }} />,
    )
    expect(emptyB).toBeEmptyDOMElement()
  })

  it.each(['dark', 'light'] as const)('renders inline omitted-sheet note cleanly in %s mode', (mode) => {
    render(
      <ThemeProvider theme={createAppTheme(mode)}>
        <OmittedSheetsNote summary={SINGLE_OMITTED} />
      </ThemeProvider>,
    )

    expect(screen.getByTestId('omitted-sheets-note')).toBeInTheDocument()
    expect(screen.getByText('1 of 5 sheets skipped (row too wide)')).toBeInTheDocument()
    expect(screen.getByText('Sheet 3 of 5 (Raw_Counts) not included: row too wide')).toBeInTheDocument()
  })

  it('provides a keyboard-operable disclosure for 3+ omitted sheets inline while banner shows every omitted sheet', async () => {
    const user = userEvent.setup()
    const { rerender } = render(
      <ThemeProvider theme={createAppTheme('dark')}>
        <OmittedSheetsNote summary={THREE_OMITTED} variant="inline" />
      </ThemeProvider>,
    )
    expect(screen.getByText('3 of 5 sheets skipped (too large, row too wide, unsupported table layout)')).toBeInTheDocument()
    expect(screen.getByText('Sheet 2 of 5 (Dump_A) not included: too large')).toBeInTheDocument()
    expect(screen.getByText('Sheet 3 of 5 (Dump_B) not included: row too wide')).toBeInTheDocument()
    expect(screen.queryByText('Sheet 5 of 5 (Dump_C) not included: unsupported table layout')).not.toBeInTheDocument()

    const toggleButton = screen.getByRole('button', { name: 'Show 1 more skipped sheet' })
    expect(toggleButton).toHaveAttribute('aria-expanded', 'false')
    await user.click(toggleButton)
    expect(toggleButton).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByText('Sheet 5 of 5 (Dump_C) not included: unsupported table layout')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Show fewer skipped sheets' }))
    expect(screen.queryByText('Sheet 5 of 5 (Dump_C) not included: unsupported table layout')).not.toBeInTheDocument()

    rerender(
      <ThemeProvider theme={createAppTheme('light')}>
        <OmittedSheetsNote summary={THREE_OMITTED} variant="banner" />
      </ThemeProvider>,
    )
    expect(screen.getByTestId('omitted-sheets-banner')).toBeInTheDocument()
    expect(
      screen.getByText('2 of 5 sheets included — 3 of 5 sheets skipped (too large, row too wide, unsupported table layout)'),
    ).toBeInTheDocument()
    expect(screen.getByText('Sheet 5 of 5 (Dump_C) not included: unsupported table layout')).toBeInTheDocument()
  })

  it('renders the omitted-sheets banner in TextFileView when viewing a partly-rescued workbook', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify(TEXT_SUPPLEMENT_BLOCKS), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })),
    )

    render(
      <ThemeProvider theme={createAppTheme('dark')}>
        <TextFileView
          documentId={DOCUMENT_ID}
          file={{
            file_id: TEXT_SUPPLEMENT_FILE_ID,
            role: 'supplement',
            display_name: 'Table_S1.xlsx',
            display_mode: 'text',
            status: 'ready',
            tab_order: 1,
            page_count: null,
            content_url: null,
            download_url: `/api/weaviate/documents/${DOCUMENT_ID}/files/${TEXT_SUPPLEMENT_FILE_ID}/download`,
            text_url: textUrl(DOCUMENT_ID, TEXT_SUPPLEMENT_FILE_ID),
            sheet_summary: SINGLE_OMITTED,
          }}
          navigation={null}
          onNavigationResult={vi.fn()}
        />
      </ThemeProvider>,
    )

    expect(await screen.findByTestId('omitted-sheets-banner')).toBeInTheDocument()
    expect(screen.getByText('4 of 5 sheets included — 1 of 5 sheets skipped (row too wide)')).toBeInTheDocument()
    expect(screen.getByText('Sheet 3 of 5 (Raw_Counts) not included: row too wide')).toBeInTheDocument()
  })
})
