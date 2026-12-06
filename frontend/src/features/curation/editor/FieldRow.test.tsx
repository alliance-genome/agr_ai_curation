import { fireEvent, render, screen, within } from '@testing-library/react'
import { ThemeProvider } from '@mui/material/styles'
import { describe, expect, it, vi } from 'vitest'

import type { CurationDraftField } from '../types'
import theme from '@/theme'
import FieldRow, { type FieldRowProps } from './FieldRow'

function createField(
  overrides: Partial<CurationDraftField> = {},
): CurationDraftField {
  return {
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
    validation_result: null,
    metadata: {},
    ...overrides,
  }
}

function renderFieldRow(props: Partial<FieldRowProps> = {}) {
  const onChange = props.onChange ?? vi.fn()
  const field = props.field ?? createField()
  const resolvedProps: FieldRowProps = {
    field,
    onChange,
    value: props.value ?? field.value,
    validationSlot: props.validationSlot,
    evidenceSlot: props.evidenceSlot,
    revertSlot: props.revertSlot,
    renderInput: props.renderInput,
  }

  const renderResult = render(
    <ThemeProvider theme={theme}>
      <FieldRow {...resolvedProps} />
    </ThemeProvider>,
  )

  return {
    ...renderResult,
    onChange,
  }
}

describe('FieldRow', () => {
  it('renders the field label, default input, and slot content', () => {
    const { onChange } = renderFieldRow({
      validationSlot: <span>Validated</span>,
      evidenceSlot: <button type="button">p.3</button>,
      revertSlot: <button type="button">Revert</button>,
    })

    expect(screen.getByTestId('field-row-gene_symbol')).toHaveAttribute(
      'data-field-key',
      'gene_symbol',
    )
    expect(screen.getByTestId('field-row-gene_symbol')).toHaveAttribute(
      'data-field-path',
      'gene_symbol',
    )
    expect(screen.getByText('Gene symbol')).toBeInTheDocument()
    expect(screen.getByLabelText('Gene symbol')).toHaveValue('BRCA1')
    expect(screen.getByText('Validated')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'p.3' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Revert' })).toBeInTheDocument()

    fireEvent.change(screen.getByLabelText('Gene symbol'), {
      target: { value: 'BRCA2' },
    })

    expect(onChange).toHaveBeenCalledWith('BRCA2')
  })

  it('parses number fields to numeric values before notifying the parent', () => {
    const { onChange } = renderFieldRow({
      field: createField({
        field_key: 'confidence',
        label: 'Confidence',
        field_type: 'number',
        value: 0.8,
        seed_value: 0.8,
      }),
      value: 0.8,
    })

    fireEvent.change(screen.getByLabelText('Confidence'), {
      target: { value: '0.42' },
    })

    expect(onChange).toHaveBeenCalledWith(0.42)
  })

  it('parses integer fields to integer values before notifying the parent', () => {
    const { onChange } = renderFieldRow({
      field: createField({
        field_key: 'reference_id',
        label: 'Reference ID',
        field_type: 'integer',
        value: 101,
        seed_value: 101,
      }),
      value: 101,
    })

    fireEvent.change(screen.getByLabelText('Reference ID'), {
      target: { value: '202' },
    })

    expect(onChange).toHaveBeenCalledWith(202)
  })

  it('keeps invalid integer input as text for backend validation', () => {
    const { onChange } = renderFieldRow({
      field: createField({
        field_key: 'reference_id',
        label: 'Reference ID',
        field_type: 'integer',
        value: 101,
        seed_value: 101,
      }),
      value: 101,
    })

    fireEvent.change(screen.getByLabelText('Reference ID'), {
      target: { value: '202.5' },
    })

    expect(onChange).toHaveBeenCalledWith('202.5')
  })

  it('renders object and array fields as JSON editors', () => {
    renderFieldRow({
      field: createField({
        field_key: 'context',
        label: 'Context',
        field_type: 'array',
        value: [{ label: 'probe A' }],
        seed_value: [{ label: 'probe A' }],
      }),
      value: [{ label: 'probe A' }],
    })

    expect(screen.getByLabelText('Context')).toHaveValue(
      JSON.stringify([{ label: 'probe A' }], null, 2),
    )
  })

  it('renders render_as chip fields as chips instead of JSON editors', () => {
    renderFieldRow({
      field: createField({
        field_key: 'evidence_code_curies',
        label: 'Evidence code CURIEs',
        field_type: 'array',
        value: ['ECO:0000033', 'ECO:0000314'],
        seed_value: ['ECO:0000033', 'ECO:0000314'],
        read_only: true,
        metadata: {
          field_metadata: {
            render_as: 'chip',
          },
        },
      }),
      value: ['ECO:0000033', 'ECO:0000314'],
    })

    expect(screen.getByText('ECO:0000033')).toBeInTheDocument()
    expect(screen.getByText('ECO:0000314')).toBeInTheDocument()
    expect(screen.queryByLabelText('Evidence code CURIEs')).not.toBeInTheDocument()
  })

  it('renders read-only note arrays as readable note items', () => {
    renderFieldRow({
      field: createField({
        field_key: 'identity_resolution_notes',
        label: 'Identity resolution notes',
        field_type: 'array',
        value: [
          'Paper context is C. elegans.',
          'Figure 6 reports GFP::TLN-1 effects.',
        ],
        seed_value: [
          'Paper context is C. elegans.',
          'Figure 6 reports GFP::TLN-1 effects.',
        ],
        read_only: true,
        metadata: {
          field_metadata: {
            render_as: 'notes',
          },
        },
      }),
    })

    expect(screen.getByText('Paper context is C. elegans.')).toBeInTheDocument()
    expect(screen.getByText('Figure 6 reports GFP::TLN-1 effects.')).toBeInTheDocument()
    expect(screen.queryByText('[')).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Identity resolution notes')).not.toBeInTheDocument()
  })

  it('keeps render_as fields editable when read_only is false', () => {
    const { onChange } = renderFieldRow({
      field: createField({
        field_key: 'disease_annotation_object.curie',
        label: 'Disease term CURIE',
        value: 'DOID:0050200',
        seed_value: 'DOID:0050200',
        metadata: {
          field_metadata: {
            render_as: 'curie-chip',
          },
        },
      }),
      value: 'DOID:0050200',
    })

    fireEvent.change(screen.getByLabelText('Disease term CURIE'), {
      target: { value: 'DOID:1234567' },
    })

    expect(onChange).toHaveBeenCalledWith('DOID:1234567')
  })

  it.each([null, 1])('renders the served value of the read-only page field (%s)', (page) => {
    renderFieldRow({ field: createField({
      field_key: 'page', label: 'Page', field_type: 'integer', value: page, seed_value: page,
      read_only: true, metadata: { field_metadata: { render_as: 'evidence-locator' } },
    }) })

    expect(screen.queryByText('1') !== null).toBe(page === 1)
    expect(screen.queryByText('null')).not.toBeInTheDocument()
  })

  it('supports adapter-owned custom input renderers', () => {
    const onChange = vi.fn()

    renderFieldRow({
      onChange,
      renderInput: ({ onChange: handleChange }) => (
        <button onClick={() => handleChange('adapter-value')} type="button">
          Use adapter input
        </button>
      ),
    })

    fireEvent.click(screen.getByRole('button', { name: 'Use adapter input' }))

    expect(onChange).toHaveBeenCalledWith('adapter-value')
  })

  it('renders boolean fields with display.value_labels in declared order and emits exact booleans', () => {
    const { onChange } = renderFieldRow({
      field: createField({
        field_key: 'status_flag',
        label: 'Topic data status',
        field_type: 'boolean',
        required: true,
        value: false,
        seed_value: false,
        metadata: {
          field_metadata: {
            display: {
              value_labels: {
                false: 'Has data (Positive)',
                true: 'No data (Negative)',
              },
            },
          },
        },
      }),
      value: false,
    })

    const combobox = screen.getByRole('combobox')
    expect(combobox).toHaveTextContent('Has data (Positive)')

    fireEvent.mouseDown(combobox)
    const listbox = screen.getByRole('listbox')
    const optionTexts = within(listbox)
      .getAllByRole('option')
      .map((option) => option.textContent)
    expect(optionTexts).toEqual(['Has data (Positive)', 'No data (Negative)'])

    fireEvent.click(within(listbox).getByRole('option', { name: 'No data (Negative)' }))
    expect(onChange).toHaveBeenCalledWith(true)
  })

  it('renders read-only boolean fields using field_metadata.display.value_labels', () => {
    renderFieldRow({
      field: createField({
        field_key: 'status_flag',
        label: 'Topic data status',
        field_type: 'boolean',
        required: true,
        read_only: true,
        value: true,
        seed_value: true,
        metadata: {
          field_metadata: {
            display: {
              value_labels: {
                false: 'Has data (Positive)',
                true: 'No data (Negative)',
              },
            },
          },
        },
      }),
      value: true,
    })

    expect(screen.getByRole('combobox')).toHaveTextContent('No data (Negative)')
  })

  it('keeps default True/False labels for boolean fields without value_labels', () => {
    const { onChange } = renderFieldRow({
      field: createField({
        field_key: 'plain_flag',
        label: 'Plain flag',
        field_type: 'boolean',
        required: true,
        value: true,
        seed_value: true,
      }),
      value: true,
    })

    const combobox = screen.getByRole('combobox')
    expect(combobox).toHaveTextContent('True')

    fireEvent.mouseDown(combobox)
    const listbox = screen.getByRole('listbox')
    expect(
      within(listbox).getAllByRole('option').map((option) => option.textContent),
    ).toEqual(['True', 'False'])

    fireEvent.click(within(listbox).getByRole('option', { name: 'False' }))
    expect(onChange).toHaveBeenCalledWith(false)
  })
})
