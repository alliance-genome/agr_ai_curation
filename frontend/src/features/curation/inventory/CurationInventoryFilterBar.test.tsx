import { ThemeProvider } from '@mui/material/styles'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ComponentProps } from 'react'
import { describe, expect, it, vi } from 'vitest'

import { createAppTheme, type ThemeMode } from '@/theme'
import type { CurationSessionStats } from '../types'
import CurationInventoryFilterBar from './CurationInventoryFilterBar'

const baseStats: CurationSessionStats = {
  total_sessions: 14,
  adapter_count: 2,
  new_sessions: 4,
  in_progress_sessions: 3,
  ready_for_submission_sessions: 2,
  paused_sessions: 0,
  submitted_sessions: 4,
  rejected_sessions: 1,
  submitted_last_7_days: 3,
}

function renderFilterBar(
  props: Partial<ComponentProps<typeof CurationInventoryFilterBar>> = {},
  mode: ThemeMode = 'dark',
) {
  const onToggleStatus = vi.fn()
  const onClearStatuses = vi.fn()
  const onSelectAdapterKey = vi.fn()
  const onSearchChange = vi.fn()
  const onClearAllFilters = vi.fn()

  const result = render(
    <ThemeProvider theme={createAppTheme(mode)}>
      <CurationInventoryFilterBar
        adapterKeys={[]}
        adapterOptions={[
          { key: 'gene', label: 'Gene Adapter', colorToken: 'teal' },
          { key: 'allele', label: 'Allele Adapter', colorToken: 'purple' },
        ]}
        hasActiveFilters={false}
        isRefreshing={false}
        onClearAllFilters={onClearAllFilters}
        onClearStatuses={onClearStatuses}
        onSearchChange={onSearchChange}
        onSelectAdapterKey={onSelectAdapterKey}
        onToggleStatus={onToggleStatus}
        searchInput=""
        stats={baseStats}
        statuses={[]}
        {...props}
      />
    </ThemeProvider>,
  )

  return {
    ...result,
    onToggleStatus,
    onClearStatuses,
    onSelectAdapterKey,
    onSearchChange,
    onClearAllFilters,
  }
}

describe('CurationInventoryFilterBar', () => {
  it('renders underlined status filter tabs with live counts and hides Paused when count is zero', async () => {
    const user = userEvent.setup()
    const { onToggleStatus, onClearStatuses } = renderFilterBar()

    const allTab = screen.getByRole('button', { name: /All\s*14/i })
    expect(allTab).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: /New\s*4/i })).toHaveAttribute('aria-pressed', 'false')
    expect(screen.getByRole('button', { name: /In Progress\s*3/i })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Ready\s*2/i })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Submitted\s*4/i })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Rejected\s*1/i })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Paused/i })).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /New\s*4/i }))
    expect(onToggleStatus).toHaveBeenCalledWith('new')

    await user.click(allTab)
    expect(onClearStatuses).toHaveBeenCalled()
  })

  it('supports multi-status active states and surfaces Paused when sessions exist', () => {
    renderFilterBar({
      statuses: ['new', 'in_progress'],
      stats: { ...baseStats, paused_sessions: 2 },
    })

    expect(screen.getByRole('button', { name: /All\s*14/i })).toHaveAttribute('aria-pressed', 'false')
    expect(screen.getByRole('button', { name: /New\s*4/i })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: /In Progress\s*3/i })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: /Paused\s*2/i })).toBeInTheDocument()
  })

  it('handles adapter selection, search input, clear filters, and refresh spinner', async () => {
    const user = userEvent.setup()
    const { onSelectAdapterKey, onSearchChange, onClearAllFilters } = renderFilterBar(
      {
        hasActiveFilters: true,
        isRefreshing: true,
        searchInput: 'PMID:123',
      },
      'light',
    )

    expect(screen.getByLabelText('Refreshing queue')).toBeInTheDocument()

    const adapterSelect = screen.getByLabelText('Filter by adapter')
    await user.selectOptions(adapterSelect, 'gene')
    expect(onSelectAdapterKey).toHaveBeenCalledWith('gene')

    await user.selectOptions(adapterSelect, '')
    expect(onSelectAdapterKey).toHaveBeenCalledWith(null)

    await user.click(screen.getByRole('button', { name: 'Clear search' }))
    expect(onSearchChange).toHaveBeenCalledWith('')

    await user.click(screen.getByRole('button', { name: 'Clear filters' }))
    expect(onClearAllFilters).toHaveBeenCalled()
  })

  it('displays multi-adapter count cleanly when a saved view selects multiple adapters', () => {
    renderFilterBar({
      adapterKeys: ['gene', 'allele'],
      hasActiveFilters: true,
    })

    const adapterSelect = screen.getByLabelText('Filter by adapter') as HTMLSelectElement
    expect(adapterSelect.selectedOptions[0]?.textContent).toBe('2 adapters')
  })

  it('uses neutral search placeholder copy matching supported session and paper filters', () => {
    renderFilterBar()

    const searchInput = screen.getByLabelText('Search sessions')
    expect(searchInput).toHaveAttribute('placeholder', 'Search papers or sessions')
    expect(searchInput.getAttribute('placeholder')).not.toMatch(/PMID|AGRKB/i)
  })

  it('renders an active batch filter chip and clears it when dismissed', async () => {
    const user = userEvent.setup()
    const onClearFlowRun = vi.fn()

    renderFilterBar({
      flowRunId: 'batch-42',
      flowRunLabel: 'Gene Flow · Dec 8, 2026',
      onClearFlowRun,
      hasActiveFilters: true,
    })

    expect(screen.getByTestId('active-batch-filter-chip')).toHaveTextContent(
      'Batch: Gene Flow · Dec 8, 2026',
    )
    await user.click(screen.getByRole('button', { name: 'Clear batch filter' }))
    expect(onClearFlowRun).toHaveBeenCalledTimes(1)
  })
})
