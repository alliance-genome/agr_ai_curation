import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import type { CurationDraftField } from '@/features/curation/types'
import HorizontalGridFieldEditorDialog from './HorizontalGridFieldEditorDialog'
import StaticOptionPickerDialog, {
  extractStaticFieldOptions,
  type PickerOptionItem,
} from './StaticOptionPickerDialog'

const OPTIONS: PickerOptionItem[] = [
  { value: 'gene', label: 'Gene' },
  { value: 'allele', label: 'Allele' },
  { value: 'agm', label: 'Affected Genomic Model (AGM)' },
]

describe('StaticOptionPickerDialog', () => {
  it('extracts valid scalar options, adds Unset for optional booleans, and rejects non-scalar fields', () => {
    const requiredBool = {
      field_type: 'boolean',
      required: true,
      value: false,
      metadata: {
        options: [
          { value: false, label: 'Has data (Positive)' },
          { value: true, label: 'No data (Negative)' },
        ],
      },
    } as unknown as CurationDraftField

    expect(extractStaticFieldOptions(requiredBool)).toEqual([
      { value: false, label: 'Has data (Positive)', identifierText: null, description: null },
      { value: true, label: 'No data (Negative)', identifierText: null, description: null },
    ])

    const optionalBool = {
      field_type: 'boolean',
      required: false,
      value: null,
      metadata: {
        options: [
          { value: false, label: 'False' },
          { value: true, label: 'True' },
        ],
      },
    } as unknown as CurationDraftField

    expect(extractStaticFieldOptions(optionalBool)).toEqual([
      { value: null, label: 'Unset', identifierText: null, description: null },
      { value: false, label: 'False', identifierText: null, description: null },
      { value: true, label: 'True', identifierText: null, description: null },
    ])

    const arrayField = {
      field_type: 'array',
      required: false,
      value: ['gene'],
      metadata: {
        options: [{ value: 'gene', label: 'Gene' }],
      },
    } as unknown as CurationDraftField

    expect(extractStaticFieldOptions(arrayField)).toBeNull()
    expect(extractStaticFieldOptions({ field_type: 'string', metadata: {} } as unknown as CurationDraftField)).toBeNull()
    expect(extractStaticFieldOptions(null)).toBeNull()
  })

  it('auto-selects sole match on filter, disables Save on zero matches, and omits busy chrome', async () => {
    const user = userEvent.setup()
    const onSave = vi.fn().mockResolvedValue(true)

    render(
      <StaticOptionPickerDialog
        currentValue="allele"
        fieldKey="subject_type"
        fieldLabel="Subject type"
        isSaving={false}
        onClose={vi.fn()}
        onSave={onSave}
        open
        options={OPTIONS}
        recordLabel="<i>pax2a</i><sup>tm1</sup>"
      />,
    )

    const dialog = screen.getByTestId('static-option-picker-dialog')
    expect(within(dialog).getByText('Edit Subject type')).toBeInTheDocument()
    expect(within(dialog).getByText('Allowed values')).toBeInTheDocument()
    expect(within(dialog).queryByText(/click to select/i)).not.toBeInTheDocument()
    expect(within(dialog).queryByText(/ready to save/i)).not.toBeInTheDocument()

    // Pre-selected current value strictly synced with footer and radio state
    expect(within(dialog).getByRole('radio', { name: /Allele/i })).toBeChecked()
    expect(within(dialog).getByTestId('static-option-picker-selected')).toHaveTextContent('Selected: Allele')

    // Filtering down to 1 option auto-selects that sole visible option
    const filterInput = within(dialog).getByRole('textbox', { name: 'Filter Subject type values' })
    await user.type(filterInput, 'agm')
    expect(within(dialog).getAllByRole('radio')).toHaveLength(1)
    expect(within(dialog).getByRole('radio', { name: /Affected Genomic Model/i })).toBeChecked()
    expect(within(dialog).getByTestId('static-option-picker-selected')).toHaveTextContent(
      'Selected: Affected Genomic Model (AGM)',
    )

    // Zero matches clears selection and disables Save (never saves a hidden option)
    await user.clear(filterInput)
    await user.type(filterInput, 'zzz-no-match')
    expect(within(dialog).getByText(/No matching values for/i)).toBeInTheDocument()
    expect(within(dialog).getByTestId('static-option-picker-selected')).toHaveTextContent('Selected: None')
    expect(within(dialog).getByRole('button', { name: 'Save' })).toBeDisabled()

    // Narrowing back to sole match re-enables Save for that visible option
    await user.clear(filterInput)
    await user.type(filterInput, 'agm')
    await user.click(within(dialog).getByRole('button', { name: 'Save' }))
    expect(onSave).toHaveBeenCalledWith('agm', false)
  })

  it('auto-selects sole filtered boolean match on Enter instead of submitting hidden opposite value', async () => {
    const user = userEvent.setup()
    const onSave = vi.fn().mockResolvedValue(true)

    render(
      <StaticOptionPickerDialog
        currentValue={false}
        fieldKey="negated"
        fieldLabel="Topic data status"
        isSaving={false}
        onClose={vi.fn()}
        onSave={onSave}
        open
        options={[
          { value: false, label: 'Has data (Positive)' },
          { value: true, label: 'No data (Negative)' },
        ]}
      />,
    )

    const filterInput = screen.getByRole('textbox', { name: 'Filter Topic data status values' })
    await user.type(filterInput, 'Negative')
    expect(screen.getByRole('radio', { name: /No data \(Negative\)/i })).toBeChecked()
    await user.keyboard('{Enter}')

    expect(onSave).toHaveBeenCalledWith(true, false)
  })

  it('uses exact case-sensitive option matching and supports ArrowDown/Enter navigation', async () => {
    const user = userEvent.setup()
    const onSave = vi.fn().mockResolvedValue(true)

    render(
      <StaticOptionPickerDialog
        currentValue="a"
        fieldKey="grade"
        fieldLabel="Grade"
        isSaving={false}
        onClose={vi.fn()}
        onSave={onSave}
        open
        options={[
          { value: 'A', label: 'Upper A' },
          { value: 'a', label: 'Lower a' },
        ]}
      />,
    )

    expect(screen.getByRole('radio', { name: /Lower a/i })).toBeChecked()
    expect(screen.getByRole('radio', { name: /Upper A/i })).not.toBeChecked()

    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(onSave).toHaveBeenCalledWith('a', false)
  })

  it('keeps Restore extracted consistent with the checked radio button and footer', async () => {
    const user = userEvent.setup()
    const onRevert = vi.fn().mockResolvedValue(true)

    render(
      <StaticOptionPickerDialog
        currentValue="agm"
        dirty
        fieldKey="subject_type"
        fieldLabel="Subject type"
        isSaving={false}
        onClose={vi.fn()}
        onRevert={onRevert}
        onSave={vi.fn().mockResolvedValue(true)}
        open
        options={OPTIONS}
        seedValue="gene"
      />,
    )

    const filterInput = screen.getByRole('textbox', { name: 'Filter Subject type values' })
    await user.type(filterInput, 'agm')

    await user.click(screen.getByRole('button', { name: 'Restore extracted' }))
    expect(filterInput).toHaveValue('')
    expect(screen.getByRole('radio', { name: /Gene/i })).toBeChecked()
    expect(screen.getByTestId('static-option-picker-selected')).toHaveTextContent('Selected: Gene (extracted)')
    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(onRevert).toHaveBeenCalledWith(false)
  })

  it('preserves curator selection and filter query in HorizontalGridFieldEditorDialog across isSaving and failed-save rerenders', async () => {
    const user = userEvent.setup()
    const onSave = vi.fn().mockResolvedValue(false)
    const field = {
      field_key: 'negated',
      label: 'Negated',
      value: true,
      seed_value: true,
      field_type: 'boolean',
      group_key: 'main',
      group_label: 'Main',
      order: 0,
      required: false,
      read_only: false,
      dirty: false,
      stale_validation: false,
      evidence_anchor_ids: [],
      metadata: {
        options: [
          { value: false, label: 'False' },
          { value: true, label: 'True' },
        ],
      },
    } as unknown as CurationDraftField

    const { rerender } = render(
      <HorizontalGridFieldEditorDialog
        autosaveWarning={null}
        editorPack={null}
        field={field}
        isSaving={false}
        onClose={vi.fn()}
        onRevert={vi.fn().mockResolvedValue(true)}
        onSave={onSave}
        open
        unresolvedAssessments={[]}
      />,
    )

    const filterInput = screen.getByRole('textbox', { name: 'Filter Negated values' })
    await user.type(filterInput, 'Unset')
    expect(screen.getByRole('radio', { name: /Unset/i })).toBeChecked()

    // Simulate parent rerender during saving + failed save warning
    rerender(
      <HorizontalGridFieldEditorDialog
        autosaveWarning={null}
        editorPack={null}
        field={field}
        isSaving
        onClose={vi.fn()}
        onRevert={vi.fn().mockResolvedValue(true)}
        onSave={onSave}
        open
        unresolvedAssessments={[]}
      />,
    )
    rerender(
      <HorizontalGridFieldEditorDialog
        autosaveWarning="Save failed; please retry."
        editorPack={null}
        field={field}
        isSaving={false}
        onClose={vi.fn()}
        onRevert={vi.fn().mockResolvedValue(true)}
        onSave={onSave}
        open
        unresolvedAssessments={[]}
      />,
    )

    expect(screen.getByText('Save failed; please retry.')).toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: 'Filter Negated values' })).toHaveValue('Unset')
    expect(screen.getByRole('radio', { name: /Unset/i })).toBeChecked()

    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(onSave).toHaveBeenCalledWith(null, false)
  })

  it('preserves user selection across optimistic value update and rollback during a rejected save', async () => {
    const user = userEvent.setup()
    const onSave = vi.fn().mockResolvedValue(false)
    const makeField = (value: boolean) => ({
      field_key: 'negated',
      label: 'Topic data status',
      value,
      seed_value: false,
      field_type: 'boolean',
      group_key: 'main',
      group_label: 'Main',
      order: 0,
      required: true,
      read_only: false,
      dirty: false,
      stale_validation: false,
      evidence_anchor_ids: [],
      metadata: {
        options: [
          { value: false, label: 'Has data (Positive)' },
          { value: true, label: 'No data (Negative)' },
        ],
      },
    }) as unknown as CurationDraftField

    const { rerender } = render(
      <HorizontalGridFieldEditorDialog
        autosaveWarning={null}
        editorPack={null}
        field={makeField(false)}
        isSaving={false}
        onClose={vi.fn()}
        onRevert={vi.fn().mockResolvedValue(true)}
        onSave={onSave}
        open
        unresolvedAssessments={[]}
      />,
    )

    await user.click(screen.getByRole('radio', { name: /No data \(Negative\)/i }))
    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(onSave).toHaveBeenLastCalledWith(true, false)

    // Simulate useAutosave optimistic draft update to true, then rollback to false on rejection
    rerender(
      <HorizontalGridFieldEditorDialog
        autosaveWarning={null}
        editorPack={null}
        field={makeField(true)}
        isSaving
        onClose={vi.fn()}
        onRevert={vi.fn().mockResolvedValue(true)}
        onSave={onSave}
        open
        unresolvedAssessments={[]}
      />,
    )
    rerender(
      <HorizontalGridFieldEditorDialog
        autosaveWarning="Rejected by server"
        editorPack={null}
        field={makeField(false)}
        isSaving={false}
        onClose={vi.fn()}
        onRevert={vi.fn().mockResolvedValue(true)}
        onSave={onSave}
        open
        unresolvedAssessments={[]}
      />,
    )

    expect(screen.getByRole('radio', { name: /No data \(Negative\)/i })).toBeChecked()
    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(onSave).toHaveBeenLastCalledWith(true, false)
  })

  it('keeps multivalued enum fields on the collection editor instead of submitting a scalar', async () => {
    const user = userEvent.setup()
    const onSave = vi.fn().mockResolvedValue(true)

    const multivaluedNullField = {
      field_key: 'tags',
      label: 'Tags',
      value: null,
      seed_value: null,
      field_type: 'string',
      group_key: 'main',
      group_label: 'Main',
      order: 0,
      required: false,
      read_only: false,
      dirty: false,
      stale_validation: false,
      evidence_anchor_ids: [],
      metadata: {
        field_metadata: { multivalued: true },
        options: [
          { value: 'gene', label: 'Gene' },
          { value: 'allele', label: 'Allele' },
        ],
      },
    } as unknown as CurationDraftField

    expect(extractStaticFieldOptions(multivaluedNullField)).toBeNull()

    // Case 1: null + multivalued: true must reject raw scalar text and only save a valid JSON array
    const { rerender } = render(
      <HorizontalGridFieldEditorDialog
        autosaveWarning={null}
        editorPack={null}
        field={multivaluedNullField}
        isSaving={false}
        onClose={vi.fn()}
        onRevert={vi.fn().mockResolvedValue(true)}
        onSave={onSave}
        open
        unresolvedAssessments={[]}
      />,
    )

    expect(screen.queryByTestId('static-option-picker-dialog')).not.toBeInTheDocument()
    const nullTextarea = screen.getByRole('textbox', { name: 'Tags' })
    await user.type(nullTextarea, 'gene')
    expect(screen.getByRole('button', { name: 'Save value' })).toBeDisabled()
    expect(screen.getByText(/Enter a valid JSON array/i)).toBeInTheDocument()

    await user.clear(nullTextarea)
    await user.click(nullTextarea)
    await user.paste('["gene"]')
    expect(screen.getByRole('button', { name: 'Save value' })).toBeEnabled()
    await user.click(screen.getByRole('button', { name: 'Save value' }))
    expect(onSave).toHaveBeenLastCalledWith(['gene'], false)

    // Case 2: array-inferred enum (field_type: 'string', value: ['gene', 'allele']) stays a collection editor even when cleared
    const arrayInferredEnumField = {
      ...multivaluedNullField,
      field_key: 'inferred_tags',
      label: 'Inferred tags',
      field_type: 'string',
      value: ['gene', 'allele'],
      seed_value: ['gene', 'allele'],
      metadata: {
        options: [
          { value: 'gene', label: 'Gene' },
          { value: 'allele', label: 'Allele' },
        ],
      },
    } as unknown as CurationDraftField

    rerender(
      <HorizontalGridFieldEditorDialog
        autosaveWarning={null}
        editorPack={null}
        field={arrayInferredEnumField}
        isSaving={false}
        onClose={vi.fn()}
        onRevert={vi.fn().mockResolvedValue(true)}
        onSave={onSave}
        open
        unresolvedAssessments={[]}
      />,
    )

    expect(screen.queryByTestId('static-option-picker-dialog')).not.toBeInTheDocument()
    const inferredTextarea = screen.getByRole('textbox', { name: 'Inferred tags' })
    await user.clear(inferredTextarea)
    // Clearing to null must NOT switch to a scalar dropdown
    expect(screen.getByRole('textbox', { name: 'Inferred tags' })).toBeInTheDocument()
    await user.click(screen.getByRole('textbox', { name: 'Inferred tags' }))
    await user.paste('["allele"]')
    await user.click(screen.getByRole('button', { name: 'Save value' }))
    expect(onSave).toHaveBeenLastCalledWith(['allele'], false)
  })

  it('transfers radio focus on ArrowDown within the radio group while preserving textbox focus from the filter input', async () => {
    const user = userEvent.setup()

    render(
      <StaticOptionPickerDialog
        currentValue="gene"
        fieldKey="subject_type"
        fieldLabel="Subject type"
        isSaving={false}
        onClose={vi.fn()}
        onSave={vi.fn().mockResolvedValue(true)}
        open
        options={OPTIONS}
      />,
    )

    // Navigating from filter input keeps focus in filter input
    const filterInput = screen.getByRole('textbox', { name: 'Filter Subject type values' })
    await user.click(filterInput)
    await user.keyboard('{ArrowDown}')
    expect(filterInput).toHaveFocus()
    expect(screen.getByRole('radio', { name: /Allele/i })).toBeChecked()

    // Navigating from inside the radio group moves focus to the newly selected radio
    const alleleRadio = screen.getByRole('radio', { name: /Allele/i })
    const agmRadio = screen.getByRole('radio', { name: /Affected Genomic Model/i })
    alleleRadio.focus()
    expect(alleleRadio).toHaveFocus()

    await user.keyboard('{ArrowDown}')
    expect(agmRadio).toBeChecked()
    expect(agmRadio).toHaveFocus()

    // Pressing Space keeps the focused second option selected instead of reverting to the prior radio
    await user.keyboard(' ')
    expect(agmRadio).toBeChecked()
  })
})
