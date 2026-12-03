import { render, screen, waitFor, within } from '@/test/test-utils'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import OutputFieldEditor from './OutputFieldEditor'
import type { FlowDefinition } from '../types'

const mocks = vi.hoisted(() => ({ validate: vi.fn() }))
vi.mock('@/services/agentStudioService', () => ({ validateFlowDraft: mocks.validate }))
const definition = { version: '1.1', nodes: [], edges: [], entry_node_id: 'input' } as FlowDefinition
const binding = { status: 'bound' as const, sources: [{ sourceNodeId: 'stocks', sourceLabel: 'Stocks' }] }
const catalog = {
  stocks: {
    schema_fingerprint: 'saved-schema',
    fields: [
      { ref: 'object.attribute.name', label: 'Stock name', value_type: 'string' },
      { ref: 'object.attribute.source', label: 'Supplier', value_type: 'object' },
      { ref: 'object.attribute.notes', label: 'Curator notes', group: 'Review', value_type: 'string' },
    ],
  },
}

const multiSourceBinding = {
  status: 'bound' as const,
  sources: [
    { sourceNodeId: 'stocks', sourceLabel: 'Stocks' },
    { sourceNodeId: 'meta', sourceLabel: 'Paper metadata' },
  ],
}

const multiSourceCatalog = {
  ...catalog,
  meta: {
    schema_fingerprint: 'meta-schema',
    fields: [
      { ref: 'meta.pmid', label: 'PubMed ID', value_type: 'identifier' },
      { ref: 'meta.title', label: 'Document title', value_type: 'string' },
    ],
  },
}

function getEmotionRulesForElement(element: Element): string {
  const classNames = Array.from(element.classList).filter((name) => name.startsWith('css-'))
  const rules: string[] = []
  for (const sheet of Array.from(document.styleSheets)) {
    let cssRules: CSSRuleList
    try {
      cssRules = sheet.cssRules
    } catch {
      continue
    }
    for (const rule of Array.from(cssRules)) {
      const text = rule.cssText
      if (classNames.some((className) => text.includes(`.${className}`))) {
        rules.push(text)
      }
    }
  }
  return rules.join('\n')
}

describe('Output field editor', () => {
  beforeEach(() => {
    mocks.validate.mockReset()
    mocks.validate.mockResolvedValue({ projection_fields_by_node: catalog })
  })

  it('shows empty tables, selects and orders fields, and writes a fixed plan only on Use these fields', async () => {
    const user = userEvent.setup()
    const change = vi.fn()
    render(<OutputFieldEditor format="json" definition={definition} binding={binding} value={null} onChange={change} />)
    await user.click(screen.getByRole('button', { name: 'Choose output fields' }))
    expect(await screen.findByRole('table', { name: 'Available output fields' })).toBeInTheDocument()
    const [, phase, expected, current] = mocks.validate.mock.calls[0]
    expect(phase).toBe('pre_apply')
    expect(expected).toMatch(/^sha256:[0-9a-f]{64}$/)
    expect(current).toBe(expected)

    expect(screen.getByRole('button', { name: 'Use these fields' })).toBeDisabled()
    expect(
      within(screen.getByRole('table', { name: 'Selected output fields' })).getByText('Select fields from Available fields to build your output.'),
    ).toBeInTheDocument()

    await user.click(screen.getByRole('checkbox', { name: 'Include Stocks: Stock name' }))
    await user.click(screen.getByRole('checkbox', { name: 'Include Stocks: Supplier' }))
    expect(screen.getByText('Your output · 2 fields')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Move column 2 up' }))
    expect(change).not.toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: 'Use these fields' }))
    expect(change).toHaveBeenCalledWith(expect.objectContaining({
      selection_mode: 'selected_fields',
      missing_value: null,
      selected_sources: [{ node_id: 'stocks', schema_fingerprint: 'saved-schema' }],
      columns: [
        expect.objectContaining({ field_ref: 'object.attribute.source', source_node_id: 'stocks' }),
        expect.objectContaining({ field_ref: 'object.attribute.name' }),
      ],
    }))
  })

  it('explains CSV cells as label (ID) or unresolved, with the paper wording as its own field', async () => {
    const user = userEvent.setup()
    render(<OutputFieldEditor format="csv" definition={definition} binding={binding} value={null} onChange={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: 'Choose output fields' }))
    await screen.findByRole('table', { name: 'Available output fields' })
    const guidance = screen.getByText(/Cells show terms and entities as "label \(ID\)"/)
    expect(guidance).toHaveTextContent('marked unresolved when validation did not resolve the value')
    expect(guidance).toHaveTextContent('also choose its paper-wording field')
    expect(screen.queryByText(/JSON inside a cell/)).not.toBeInTheDocument()
  })

  it('does not apply on Escape or Cancel, and prevents edits after the flow changes', async () => {
    const user = userEvent.setup()
    const change = vi.fn()
    const props = { format: 'csv' as const, definition, binding, value: null, onChange: change }
    const view = render(<OutputFieldEditor {...props} />)
    await user.click(screen.getByRole('button', { name: 'Choose output fields' }))
    await user.click(await screen.findByRole('checkbox', { name: 'Include Stocks: Stock name' }))
    await user.keyboard('{Escape}')
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    view.rerender(<OutputFieldEditor {...props} definition={{ ...definition, entry_node_id: 'changed' }} />)
    expect(screen.getByRole('button', { name: 'Use these fields' })).toBeDisabled()
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(change).not.toHaveBeenCalled()
  })

  it('opens an AI-authored plan whose optional header is omitted', async () => {
    const user = userEvent.setup()
    render(
      <OutputFieldEditor
        format="csv"
        definition={definition}
        binding={binding}
        onChange={vi.fn()}
        value={{ selection_mode: 'selected_fields', columns: [{ key: 'Reported stock', field_ref: 'object.attribute.name', source_node_id: 'stocks' }] }}
      />,
    )
    await user.click(screen.getByRole('button', { name: 'Choose output fields' }))
    expect(await screen.findByRole('textbox', { name: 'Column 1 name' })).toHaveValue('Reported stock')
  })

  // Style contract: jsdom computes no layout, so this verifies the responsive two-pane grid,
  // independent pane scroll containers, and zero outer scroll rules at the md (>=900px) breakpoint.
  it('uses a side-by-side two-pane layout with independent pane scrolling on desktop and single-column fallback below md', async () => {
    const user = userEvent.setup()
    render(<OutputFieldEditor format="tsv" definition={definition} binding={binding} value={null} onChange={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: 'Choose output fields' }))
    await screen.findByRole('table', { name: 'Available output fields' })

    const content = screen.getByTestId('output-fields-dialog-content')
    const twoPane = screen.getByTestId('output-fields-two-pane')
    const availablePane = screen.getByTestId('available-fields-pane')
    const selectedPane = screen.getByTestId('selected-fields-pane')
    const availableScroll = screen.getByTestId('available-fields-scroll')
    const selectedScroll = screen.getByTestId('selected-fields-scroll')

    expect(within(availablePane).getByText('Available fields')).toBeInTheDocument()
    expect(within(availablePane).getByLabelText('Find a field')).toBeInTheDocument()
    expect(within(selectedPane).getByText('Your output · 0 fields')).toBeInTheDocument()

    // Non-responsive base container styles
    expect(twoPane).toHaveStyle({ display: 'grid' })
    expect(content).toHaveStyle({ display: 'flex', flexDirection: 'column' })
    expect(availableScroll).toHaveStyle({ overflowY: 'auto', minHeight: '160px' })
    expect(selectedScroll).toHaveStyle({ overflowY: 'auto', minHeight: '160px' })

    // Responsive rules: single-column stack with outer scroll below md (<900px),
    // side-by-side two-column grid with zero outer dialog scroll at md (>=900px),
    // and outer scroll fallback on short desktop viewports (<=680px height)
    const twoPaneCss = getEmotionRulesForElement(twoPane)
    expect(twoPaneCss).toMatch(/@media\s*\(min-width:\s*0px\)[^{]*\{[^}]*grid-template-columns:\s*1fr/)
    expect(twoPaneCss).toMatch(/@media\s*\(min-width:\s*900px\)[^{]*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)\s+minmax\(0,\s*1fr\)/)
    expect(twoPaneCss).toMatch(/@media\s*\(min-width:\s*900px\)[^{]*\{[^}]*overflow:\s*hidden/)
    expect(twoPaneCss).toMatch(/@media\s*\(max-height:\s*680px\)[^{]*\{[^}]*overflow:\s*visible/)

    const contentCss = getEmotionRulesForElement(content)
    expect(contentCss).toMatch(/@media\s*\(min-width:\s*0px\)[^{]*\{[^}]*overflow-y:\s*auto/)
    expect(contentCss).toMatch(/@media\s*\(min-width:\s*900px\)[^{]*\{[^}]*overflow-y:\s*hidden/)
    expect(contentCss).toMatch(/@media\s*\(max-height:\s*680px\)[^{]*\{[^}]*overflow-y:\s*auto/)

    const availableScrollCss = getEmotionRulesForElement(availableScroll)
    const selectedScrollCss = getEmotionRulesForElement(selectedScroll)
    expect(availableScrollCss).toMatch(/@media\s*\(min-width:\s*900px\)[^{]*\{[^}]*max-height:\s*none/)
    expect(selectedScrollCss).toMatch(/@media\s*\(min-width:\s*900px\)[^{]*\{[^}]*max-height:\s*none/)

    // Unique DOM IDs and clean accessible dialog name (excluding the selected-count chip)
    const dialog = screen.getByRole('dialog', { name: 'Choose output fields · TSV' })
    expect(dialog).toBeInTheDocument()
    const ids = Array.from(document.querySelectorAll('[id]')).map((el) => el.id)
    expect(new Set(ids).size).toBe(ids.length)
  })

  it('keeps selected rows and validation alerts reachable with safe scroll minimums on short viewports', async () => {
    const user = userEvent.setup()
    render(
      <OutputFieldEditor
        format="tsv"
        definition={definition}
        binding={binding}
        onChange={vi.fn()}
        value={{
          selection_mode: 'selected_fields',
          columns: [
            { key: 'Legacy field', header: 'Duplicate', field_ref: 'object.attribute.removed', source_node_id: 'stocks' },
            { key: 'Stock name', header: 'Duplicate', field_ref: 'object.attribute.name', source_node_id: 'stocks' },
          ],
        }}
      />,
    )
    await user.click(screen.getByRole('button', { name: 'Choose output fields' }))
    expect(await screen.findByText('Give each output column a different, nonempty name.')).toBeInTheDocument()
    expect(screen.getByText(/Some saved fields are no longer available/)).toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: 'Column 1 name' })).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByRole('textbox', { name: 'Column 2 name' })).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByTestId('selected-fields-scroll')).toHaveStyle({ minHeight: '160px', overflowY: 'auto' })
    expect(getEmotionRulesForElement(screen.getByTestId('output-fields-dialog-content'))).toMatch(/@media\s*\(max-height:\s*680px\)[^{]*\{[^}]*overflow-y:\s*auto/)
  })

  it('filters fields live across sources and immediately syncs checks and unchecks with the output pane', async () => {
    mocks.validate.mockResolvedValue({ projection_fields_by_node: multiSourceCatalog })
    const user = userEvent.setup()
    render(<OutputFieldEditor format="tsv" definition={definition} binding={multiSourceBinding} value={null} onChange={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: 'Choose output fields' }))

    const availableTable = await screen.findByRole('table', { name: 'Available output fields' })
    const selectedPane = screen.getByTestId('selected-fields-pane')
    const searchInput = screen.getByLabelText('Find a field')

    await user.type(searchInput, 'PubMed')
    expect(within(availableTable).getByRole('checkbox', { name: 'Include Paper metadata: PubMed ID' })).toBeInTheDocument()
    expect(within(availableTable).queryByRole('checkbox', { name: 'Include Stocks: Stock name' })).not.toBeInTheDocument()
    expect(within(availableTable).queryByText(/Stocks \(/)).not.toBeInTheDocument()

    // Check from filtered list -> immediately reflected in right-hand Your output pane
    await user.click(within(availableTable).getByRole('checkbox', { name: 'Include Paper metadata: PubMed ID' }))
    expect(within(selectedPane).getByText('Your output · 1 fields')).toBeInTheDocument()
    expect(within(selectedPane).getByRole('textbox', { name: 'Column 1 name' })).toHaveValue('Paper metadata — PubMed ID')
    expect(screen.getByText('1 selected')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Use these fields' })).toBeEnabled()

    // Uncheck -> immediately removed from right-hand pane and disables Use these fields
    await user.click(within(availableTable).getByRole('checkbox', { name: 'Include Paper metadata: PubMed ID' }))
    expect(within(selectedPane).getByText('Your output · 0 fields')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Use these fields' })).toBeDisabled()

    // Non-matching search displays an empty-search state
    await user.clear(searchInput)
    await user.type(searchInput, 'no-such-field-xyz')
    expect(within(availableTable).getByText(/No fields match/)).toBeInTheDocument()
  })

  it('supports inline column rename, Up/Down reorder, Remove, and validates duplicate or blank names', async () => {
    const user = userEvent.setup()
    const change = vi.fn()
    render(<OutputFieldEditor format="tsv" definition={definition} binding={binding} value={null} onChange={change} />)
    await user.click(screen.getByRole('button', { name: 'Choose output fields' }))
    await screen.findByRole('table', { name: 'Available output fields' })

    await user.click(screen.getByRole('checkbox', { name: 'Include Stocks: Stock name' }))
    await user.click(screen.getByRole('checkbox', { name: 'Include Stocks: Supplier' }))
    await user.click(screen.getByRole('checkbox', { name: 'Include Stocks: Curator notes' }))

    // Boundary disable state for reorder controls
    expect(screen.getByRole('button', { name: 'Move column 1 up' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Move column 3 down' })).toBeDisabled()

    // Move column 1 down -> Supplier becomes column 1, Stock name becomes column 2
    await user.click(screen.getByRole('button', { name: 'Move column 1 down' }))
    expect(screen.getByRole('textbox', { name: 'Column 1 name' })).toHaveValue('Supplier')
    expect(screen.getByRole('textbox', { name: 'Column 2 name' })).toHaveValue('Stock name')

    // Inline rename
    const col1Input = screen.getByRole('textbox', { name: 'Column 1 name' })
    const col2Input = screen.getByRole('textbox', { name: 'Column 2 name' })
    await user.clear(col1Input)
    expect(col1Input).toHaveAttribute('aria-invalid', 'true')
    expect(col2Input).toHaveAttribute('aria-invalid', 'false')
    expect(screen.getByText('Give each output column a different, nonempty name.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Use these fields' })).toBeDisabled()

    // Duplicate name also blocks apply and marks both offending inputs invalid
    await user.type(col1Input, 'Stock name')
    expect(col1Input).toHaveAttribute('aria-invalid', 'true')
    expect(col2Input).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByText('Give each output column a different, nonempty name.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Use these fields' })).toBeDisabled()

    // Unique name restores apply and clears invalid state
    await user.clear(col1Input)
    await user.type(col1Input, 'Vendor')
    expect(col1Input).toHaveAttribute('aria-invalid', 'false')
    expect(col2Input).toHaveAttribute('aria-invalid', 'false')
    expect(screen.queryByText('Give each output column a different, nonempty name.')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Use these fields' })).toBeEnabled()

    // Remove column 3 (Curator notes)
    await user.click(screen.getByRole('button', { name: 'Remove column 3' }))
    expect(screen.getByText('Your output · 2 fields')).toBeInTheDocument()
    expect(screen.getByRole('checkbox', { name: 'Include Stocks: Curator notes' })).not.toBeChecked()

    await user.click(screen.getByRole('button', { name: 'Use these fields' }))
    expect(change).toHaveBeenCalledWith(expect.objectContaining({
      columns: [
        expect.objectContaining({ key: 'Vendor', header: 'Vendor', field_ref: 'object.attribute.source' }),
        expect.objectContaining({ key: 'Stock name', header: 'Stock name', field_ref: 'object.attribute.name' }),
      ],
    }))
  })

  it('supports keyboard Type -> Tab -> Space selection from Find a field', async () => {
    const user = userEvent.setup()
    render(<OutputFieldEditor format="csv" definition={definition} binding={binding} value={null} onChange={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: 'Choose output fields' }))
    await screen.findByRole('table', { name: 'Available output fields' })

    const searchInput = screen.getByLabelText('Find a field')
    await user.click(searchInput)
    await user.keyboard('Supplier')
    await user.tab()

    const supplierCheckbox = screen.getByRole('checkbox', { name: 'Include Stocks: Supplier' })
    expect(supplierCheckbox).toHaveFocus()

    await user.keyboard(' ')
    expect(supplierCheckbox).toBeChecked()
    expect(screen.getByRole('textbox', { name: 'Column 1 name' })).toHaveValue('Supplier')
    expect(screen.getByRole('button', { name: 'Move column 1 up' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Move column 1 down' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Remove column 1' })).toBeEnabled()
  })

  it('shows loading and unavailable source feedback without enabling Apply', async () => {
    let resolve!: (value: unknown) => void
    mocks.validate.mockImplementation(() => new Promise((r) => { resolve = r }))
    const user = userEvent.setup()
    render(<OutputFieldEditor format="tsv" definition={definition} binding={binding} value={null} onChange={vi.fn()} />)
    await user.click(screen.getByRole('button', { name: 'Choose output fields' }))
    expect(screen.getByRole('status')).toHaveTextContent('Loading saved source fields')
    resolve({ projection_fields_by_node: {} })
    await waitFor(() => expect(screen.getByText(/No declared fields available/)).toBeInTheDocument())
    expect(screen.getByRole('button', { name: 'Use these fields' })).toBeDisabled()
  })

  it('flags unavailable saved columns and allows recovering by removing them', async () => {
    const user = userEvent.setup()
    render(
      <OutputFieldEditor
        format="tsv"
        definition={definition}
        binding={binding}
        onChange={vi.fn()}
        value={{
          selection_mode: 'selected_fields',
          columns: [
            { key: 'Legacy field', header: 'Legacy field', field_ref: 'object.attribute.removed', source_node_id: 'stocks' },
            { key: 'Stock name', header: 'Stock name', field_ref: 'object.attribute.name', source_node_id: 'stocks' },
          ],
        }}
      />,
    )
    await user.click(screen.getByRole('button', { name: 'Choose output fields' }))
    expect(await screen.findByText(/Some saved fields are no longer available/)).toBeInTheDocument()
    expect(screen.getByText('Stocks · Unavailable field')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Use these fields' })).toBeDisabled()

    await user.click(screen.getByRole('button', { name: 'Remove column 1' }))
    expect(screen.queryByText(/Some saved fields are no longer available/)).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Use these fields' })).toBeEnabled()
  })
})
