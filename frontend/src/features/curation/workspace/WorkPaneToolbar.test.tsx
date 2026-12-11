import userEvent from '@testing-library/user-event'
import { render, screen } from '@testing-library/react'
import { ThemeProvider } from '@mui/material/styles'
import { describe, expect, it, vi } from 'vitest'

import theme, { createAppTheme, type ThemeMode } from '@/theme'
import WorkPaneToolbar from './WorkPaneToolbar'

function renderToolbar(
  props: Partial<React.ComponentProps<typeof WorkPaneToolbar>> = {},
  mode?: ThemeMode,
) {
  const resolvedProps: React.ComponentProps<typeof WorkPaneToolbar> = {
    statusFilter: 'all',
    onStatusFilterChange: vi.fn(),
    statusCounts: {
      all: 5,
      pending: 2,
      needsAttention: 1,
      accepted: 2,
      rejected: 1,
    },
    searchQuery: '',
    onSearchQueryChange: vi.fn(),
    validatedPendingCount: 1,
    decisionPending: false,
    isPdfVisible: true,
    density: 'comfortable',
    onDensityChange: vi.fn(),
    pinnedColumnCount: 0,
    onClearPins: vi.fn(),
    onAcceptAllValidated: vi.fn(),
    onAddObject: vi.fn(),
    onTogglePdf: vi.fn(),
    ...props,
  }

  render(
    <ThemeProvider theme={mode ? createAppTheme(mode) : theme}>
      <WorkPaneToolbar {...resolvedProps} />
    </ThemeProvider>,
  )

  return resolvedProps
}

describe('WorkPaneToolbar', () => {
  it('renders underline status filter tabs with live counts and invokes filter changes', async () => {
    const user = userEvent.setup()
    const onStatusFilterChange = vi.fn()
    renderToolbar({ onStatusFilterChange })

    const allTab = screen.getByRole('tab', { name: /All 5/i })
    const pendingTab = screen.getByRole('tab', { name: /Pending 2/i })
    const needsAttentionTab = screen.getByRole('tab', { name: /Needs attention 1/i })
    const acceptedTab = screen.getByRole('tab', { name: /Accepted 2/i })
    const rejectedTab = screen.getByRole('tab', { name: /Rejected 1/i })

    expect(allTab).toHaveAttribute('aria-selected', 'true')
    expect(pendingTab).toHaveAttribute('aria-selected', 'false')
    expect(needsAttentionTab).toBeInTheDocument()
    expect(acceptedTab).toBeInTheDocument()
    expect(rejectedTab).toBeInTheDocument()

    await user.click(needsAttentionTab)
    expect(onStatusFilterChange).toHaveBeenCalledWith('needs_attention')
  })

  it('enables Accept all validated with count only when there are validated pending candidates', () => {
    renderToolbar({ validatedPendingCount: 3 })

    expect(screen.getByRole('button', { name: 'Accept all validated (3)' })).toBeEnabled()
  })

  it('disables Accept all validated when none are validated-pending', () => {
    renderToolbar({ validatedPendingCount: 0 })

    expect(screen.getByRole('button', { name: 'Accept all validated' })).toBeDisabled()
  })

  it('wires search input, primary CTA, Add button, and View menu actions', async () => {
    const user = userEvent.setup()
    const onAcceptAllValidated = vi.fn()
    const onAddObject = vi.fn()
    const onTogglePdf = vi.fn()
    const onDensityChange = vi.fn()
    const onClearPins = vi.fn()
    const onSearchQueryChange = vi.fn()

    renderToolbar({
      pinnedColumnCount: 2,
      onAcceptAllValidated,
      onAddObject,
      onTogglePdf,
      onDensityChange,
      onClearPins,
      onSearchQueryChange,
    })

    await user.type(screen.getByRole('textbox', { name: 'Filter records' }), 'alpha')
    expect(onSearchQueryChange).toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: /accept all validated/i }))
    await user.click(screen.getByRole('button', { name: 'Add object' }))

    expect(onAcceptAllValidated).toHaveBeenCalledTimes(1)
    expect(onAddObject).toHaveBeenCalledTimes(1)

    await user.click(screen.getByRole('button', { name: 'View options' }))
    await user.click(screen.getByRole('menuitem', { name: /Compact/i }))
    expect(onDensityChange).toHaveBeenCalledWith('compact')

    await user.click(screen.getByRole('button', { name: 'View options' }))
    await user.click(screen.getByRole('menuitem', { name: /Clear pinned columns/i }))
    expect(onClearPins).toHaveBeenCalledTimes(1)

    await user.click(screen.getByRole('button', { name: 'View options' }))
    await user.click(screen.getByRole('menuitem', { name: /Hide PDF viewer/i }))
    expect(onTogglePdf).toHaveBeenCalledTimes(1)
  })

  it('shows Show PDF viewer inside the View menu when the PDF pane is collapsed', async () => {
    const user = userEvent.setup()
    renderToolbar({ isPdfVisible: false })

    await user.click(screen.getByRole('button', { name: 'View options' }))
    expect(screen.getByRole('menuitem', { name: /Show PDF viewer/i })).toBeInTheDocument()
  })

  it('toggles Show ID badges from the View menu when wired', async () => {
    const user = userEvent.setup()
    const onShowIdentifiersChange = vi.fn()
    renderToolbar({
      showIdentifiers: true,
      onShowIdentifiersChange,
    })

    await user.click(screen.getByRole('button', { name: 'View options' }))
    const toggleItem = screen.getByRole('menuitemcheckbox', { name: /Show ID badges/i })
    expect(toggleItem).toHaveAttribute('aria-checked', 'true')

    await user.click(toggleItem)
    expect(onShowIdentifiersChange).toHaveBeenCalledWith(false)
  })

  it.each(['light', 'dark'] as const)('uses semantic workspace surfaces in %s mode', (mode) => {
    renderToolbar({}, mode)

    expect(screen.getByTestId('work-pane-toolbar')).toHaveAttribute('data-theme-mode', mode)
  })
})
