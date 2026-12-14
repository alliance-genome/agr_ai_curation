import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  createCvOptionPresenter,
  deriveCvOptionSubtitle,
  presentCvOptionWithDescriptor,
} from '@/features/curation/adapters'
import type {
  CurationCVOptionPresentation,
  CurationCVOptionsResponse,
  DomainEnvelopeReviewResolvedValue,
} from '@/features/curation/types'
import CVOptionPickerDialog, {
  defaultMapCvOptionToPickerItem,
} from './CVOptionPickerDialog'

const serviceMocks = vi.hoisted(() => ({
  fetchCurationCVOptions: vi.fn(),
}))

vi.mock('@/features/curation/services/curationWorkspaceService', async () => {
  const actual = await vi.importActual<typeof import('@/features/curation/services/curationWorkspaceService')>(
    '@/features/curation/services/curationWorkspaceService',
  )
  return {
    ...actual,
    fetchCurationCVOptions: serviceMocks.fetchCurationCVOptions,
  }
})

function resolvedValue(overrides: Partial<DomainEnvelopeReviewResolvedValue> = {}): DomainEnvelopeReviewResolvedValue {
  return {
    value_path: 'disease_relation',
    mention: 'implicated in',
    display_text: 'is_implicated_in',
    primary_label: 'is_implicated_in',
    identifier_text: null,
    resolution_state: 'resolved',
    lookup_outcome: 'matched',
    lookup_result: 'Matched',
    override_disagreements: [],
    identity_field_paths: ['disease_relation.name'],
    id_key: 'id',
    label_key: 'name',
    validated_keys: ['vocabulary', 'id'],
    stored_identity: { name: 'is_implicated_in', vocabulary: 'Disease Relation', id: 101 },
    container_protected: false,
    overridable: false,
    ...overrides,
  }
}

const VOCABULARY_PRESENTATION: CurationCVOptionPresentation = {
  description_field: 'description',
  search_fields: ['term_name'],
  subtitle_field: 'vocabulary',
  subtitle_prefix: 'Allowed values',
}

const DATA_PROVIDER_PRESENTATION: CurationCVOptionPresentation = {
  primary_label_field: 'display_name',
  identifier_field: 'abbreviation',
  description_field: 'description',
  description_list_field: 'species',
  search_fields: ['display_name', 'abbreviation', 'species'],
}

const GENE_RELATIONS_RESPONSE: CurationCVOptionsResponse = {
  envelope_revision: 4,
  current_candidate_key: 'sha256-gene-implicated',
  scope_label: 'Allowed relations for gene rows',
  option_presentation: VOCABULARY_PRESENTATION,
  options: [
    {
      candidate_key: 'sha256-gene-implicated',
      label: 'is_implicated_in',
      details: { term_name: 'is_implicated_in', vocabulary: 'Disease Relation', internal_id: 101 },
    },
    {
      candidate_key: 'sha256-gene-orthology',
      label: 'is_marker_via_orthology',
      details: { term_name: 'is_marker_via_orthology', vocabulary: 'Disease Relation', internal_id: 102 },
    },
  ],
}

const ALLELE_RELATIONS_RESPONSE: CurationCVOptionsResponse = {
  envelope_revision: 5,
  current_candidate_key: 'sha256-allele-model',
  scope_label: 'Allowed relations for allele rows',
  option_presentation: VOCABULARY_PRESENTATION,
  options: [
    {
      candidate_key: 'sha256-allele-model',
      label: 'is_model_of',
      details: { term_name: 'is_model_of', vocabulary: 'Disease Relation', internal_id: 201 },
    },
    {
      candidate_key: 'sha256-allele-ameliorates',
      label: 'ameliorates',
      details: { term_name: 'ameliorates', vocabulary: 'Disease Relation', internal_id: 202 },
    },
  ],
}

describe('CVOptionPickerDialog', () => {
  beforeEach(() => {
    serviceMocks.fetchCurationCVOptions.mockReset()
  })

  it('formats options from generic server presentation descriptors and preserves raw labels when none is declared', () => {
    const rawProviderOption = {
      candidate_key: 'opaque-key-1',
      label: 'ORG_A',
      details: {
        abbreviation: 'ORG_A',
        display_name: 'Model Organism Database A',
        species: ['Species alpha (NCBITaxon:1)', 'Species beta (NCBITaxon:2)', 'Species gamma (NCBITaxon:3)'],
        internal_id: 999,
      },
    }

    // Core fallback uses only option.label and never inspects provider-specific details
    expect(defaultMapCvOptionToPickerItem(rawProviderOption)).toEqual({
      value: 'opaque-key-1',
      label: 'ORG_A',
      identifierText: null,
      description: null,
      searchText: 'ORG_A',
    })

    expect(createCvOptionPresenter(null)).toBeNull()
    expect(createCvOptionPresenter(undefined)).toBeNull()

    const providerItem = presentCvOptionWithDescriptor(rawProviderOption, DATA_PROVIDER_PRESENTATION)
    expect(providerItem).toEqual({
      value: 'opaque-key-1',
      label: 'Model Organism Database A',
      identifierText: 'ORG_A',
      description: 'Species alpha (NCBITaxon:1), Species beta (NCBITaxon:2) +1',
      searchText: 'ORG_A Model Organism Database A ORG_A Species alpha (NCBITaxon:1) Species beta (NCBITaxon:2) Species gamma (NCBITaxon:3)',
    })

    // Preserves multi-word "<abbr> <species>" search queries across ordered search parts
    const orgBItem = presentCvOptionWithDescriptor(
      {
        candidate_key: 'opaque-org-b',
        label: 'ORG_B',
        details: {
          abbreviation: 'ORG_B',
          display_name: 'Model Organism Database B',
          species: ['Species delta (NCBITaxon:4)', 42, null, '   '],
        },
      },
      DATA_PROVIDER_PRESENTATION,
    )
    expect(orgBItem.description).toBe('Species delta (NCBITaxon:4)')
    expect((orgBItem.searchText ?? '').toLowerCase()).toContain('org_b species')

    // Honors distinct identifier_field when primary_label_field overrides option.label
    expect(
      presentCvOptionWithDescriptor(
        {
          candidate_key: 'opaque-distinct',
          label: 'legacy_slug',
          details: { full_name: 'Human Name', code: 'CAT-001' },
        },
        { primary_label_field: 'full_name', identifier_field: 'code' },
      ),
    ).toEqual({
      value: 'opaque-distinct',
      label: 'Human Name',
      identifierText: 'CAT-001',
      description: null,
      searchText: 'legacy_slug',
    })

    // Whitespace-padded or whitespace-only option.label never creates duplicate or blank identifierText
    expect(
      presentCvOptionWithDescriptor(
        {
          candidate_key: 'opaque-padded',
          label: ' Catalogue Alpha ',
          details: { display_name: 'Catalogue Alpha' },
        },
        { primary_label_field: 'display_name' },
      ),
    ).toEqual({
      value: 'opaque-padded',
      label: ' Catalogue Alpha ',
      identifierText: null,
      description: null,
      searchText: 'Catalogue Alpha',
    })
    expect(
      presentCvOptionWithDescriptor(
        {
          candidate_key: 'opaque-blank',
          label: '   ',
          details: { display_name: 'Catalogue Alpha' },
        },
        { primary_label_field: 'display_name' },
      ),
    ).toEqual({
      value: 'opaque-blank',
      label: 'Catalogue Alpha',
      identifierText: null,
      description: null,
      searchText: '   ',
    })

    // Defense-in-depth: forbidden opaque keys and inherited prototype string properties are ignored
    const detailsWithInherited = Object.assign(
      Object.create({ inherited_label: 'Leaked Prototype Value' }) as Record<string, unknown>,
      rawProviderOption.details,
    )
    const unsafePresentation: CurationCVOptionPresentation = {
      primary_label_field: 'internal_id',
      identifier_field: 'candidate_key',
      description_field: 'inherited_label',
      search_fields: ['internal_id', 'candidate_key', 'inherited_label', 'toString'],
      subtitle_field: 'inherited_label',
      subtitle_prefix: 'Ignored',
    }
    expect(
      presentCvOptionWithDescriptor({ ...rawProviderOption, details: detailsWithInherited }, unsafePresentation),
    ).toEqual({
      value: 'opaque-key-1',
      label: 'ORG_A',
      identifierText: null,
      description: null,
      searchText: 'ORG_A',
    })
    expect(
      deriveCvOptionSubtitle([{ ...rawProviderOption, details: detailsWithInherited }], unsafePresentation),
    ).toBeNull()

    expect(deriveCvOptionSubtitle(GENE_RELATIONS_RESPONSE.options, VOCABULARY_PRESENTATION)).toBe(
      'Allowed values · Disease Relation',
    )
  })

  it('leaves radios unselected when server current_candidate_key is null or absent from options', async () => {
    serviceMocks.fetchCurationCVOptions.mockResolvedValue({
      envelope_revision: 4,
      current_candidate_key: null,
      option_presentation: VOCABULARY_PRESENTATION,
      options: GENE_RELATIONS_RESPONSE.options,
    })

    render(
      <CVOptionPickerDialog
        envelopeId="env-1"
        envelopeRevision={4}
        fieldLabel="Disease relation"
        fieldPath="disease_relation.name"
        isSaving={false}
        objectId="obj-1"
        onClose={vi.fn()}
        onSave={vi.fn().mockResolvedValue(true)}
        open
        pickerPaths={['disease_relation']}
        resolutionValues={[resolvedValue()]}
        saveError={null}
        sessionId="session-1"
      />,
    )

    await waitFor(() => {
      expect(screen.getByRole('radio', { name: /is_implicated_in/i })).toBeInTheDocument()
    })
    expect(screen.getByRole('radio', { name: /is_implicated_in/i })).not.toBeChecked()
    expect(screen.getByRole('radio', { name: /is_marker_via_orthology/i })).not.toBeChecked()
    expect(screen.getByTestId('picker-scope-subtitle')).toHaveTextContent(
      'Allowed values · Disease Relation',
    )
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()
  })

  it('loads scoped CV options, keeps candidate keys out of DOM attributes, and submits candidate_key with loaded revision', async () => {
    const user = userEvent.setup()
    const onSave = vi.fn().mockResolvedValue(true)
    serviceMocks.fetchCurationCVOptions.mockResolvedValue(GENE_RELATIONS_RESPONSE)

    render(
      <CVOptionPickerDialog
        envelopeId="env-1"
        envelopeRevision={4}
        fieldLabel="Disease relation"
        fieldPath="disease_relation.name"
        isSaving={false}
        objectId="obj-1"
        onClose={vi.fn()}
        onSave={onSave}
        open
        pickerPaths={['disease_relation']}
        recordLabel="<i>pax2a</i><sup>tm1</sup>"
        resolutionValues={[resolvedValue()]}
        saveError={null}
        sessionId="session-1"
      />,
    )

    await waitFor(() => {
      expect(screen.getByRole('radio', { name: /is_implicated_in/i })).toBeChecked()
    })

    const dialog = screen.getByTestId('cv-option-picker-dialog')
    expect(within(dialog).getByTestId('picker-scope-subtitle')).toHaveTextContent(
      'Allowed relations for gene rows',
    )
    // Opaque candidate_key never leaks into visible text or DOM radio value attributes
    expect(within(dialog).queryByText(/sha256-gene-/)).not.toBeInTheDocument()
    for (const radio of within(dialog).getAllByRole('radio')) {
      expect(radio.getAttribute('value')).not.toContain('sha256-gene')
    }

    const filterInput = within(dialog).getByRole('textbox', { name: 'Filter Disease relation values' })
    expect(filterInput).toHaveFocus()

    await user.type(filterInput, 'sha256-gene')
    expect(within(dialog).getByText(/No matching values/i)).toBeInTheDocument()
    expect(within(dialog).getByRole('button', { name: 'Save' })).toBeDisabled()

    await user.clear(filterInput)
    await user.type(filterInput, 'orthology')
    expect(within(dialog).getByRole('radio', { name: /is_marker_via_orthology/i })).toBeChecked()
    await user.click(within(dialog).getByRole('button', { name: 'Save' }))

    expect(onSave).toHaveBeenCalledWith('disease_relation', 'sha256-gene-orthology', 4)
  })

  it('refreshes options when revision changes, blocks Save on revision mismatch, and reloads on rejected 422 save', async () => {
    const user = userEvent.setup()
    const onRevisionMismatch = vi.fn()
    const onSave = vi.fn().mockResolvedValueOnce(false).mockResolvedValueOnce(true)
    serviceMocks.fetchCurationCVOptions
      // Initial fetch returns revision 5 while displayed row is still at revision 4
      .mockResolvedValueOnce(ALLELE_RELATIONS_RESPONSE)
      // Workspace catches up to revision 5 -> fresh fetch at revision 5
      .mockResolvedValueOnce(ALLELE_RELATIONS_RESPONSE)
      // Same-revision 422 rejection -> automatic reload with updated catalogue
      .mockResolvedValueOnce({
        envelope_revision: 5,
        options: [
          {
            candidate_key: 'sha256-allele-ameliorates-fresh',
            label: 'ameliorates',
            details: { term_name: 'ameliorates', vocabulary: 'Disease Relation', internal_id: 202 },
          },
        ],
      })

    const { rerender } = render(
      <CVOptionPickerDialog
        envelopeId="env-1"
        envelopeRevision={4}
        fieldLabel="Disease relation"
        fieldPath="disease_relation.name"
        isSaving={false}
        objectId="obj-1"
        onClose={vi.fn()}
        onRevisionMismatch={onRevisionMismatch}
        onSave={onSave}
        open
        pickerPaths={['disease_relation']}
        resolutionValues={[resolvedValue()]}
        saveError={null}
        sessionId="session-1"
      />,
    )

    // Lookup revision (5) !== displayed revision (4): triggers workspace refresh & blocks Save
    await waitFor(() => {
      expect(onRevisionMismatch).toHaveBeenCalledTimes(1)
      expect(screen.getByText(/Waiting for the latest row state before saving/i)).toBeInTheDocument()
    })
    await user.click(screen.getByRole('radio', { name: /is_model_of/i }))
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()

    // Workspace refreshes to revision 5 and scopeKey updates to allele
    rerender(
      <CVOptionPickerDialog
        envelopeId="env-1"
        envelopeRevision={5}
        fieldLabel="Disease relation"
        fieldPath="disease_relation.name"
        isSaving={false}
        objectId="obj-1"
        onClose={vi.fn()}
        onRevisionMismatch={onRevisionMismatch}
        onSave={onSave}
        open
        pickerPaths={['disease_relation']}
        resolutionValues={[resolvedValue({ stored_identity: { name: 'is_model_of', vocabulary: 'Disease Relation', id: 201 } })]}
        saveError={null}
        sessionId="session-1"
      />,
    )

    await waitFor(() => {
      expect(screen.getByRole('radio', { name: /is_model_of/i })).toBeChecked()
      expect(screen.getByTestId('picker-scope-subtitle')).toHaveTextContent(
        'Allowed relations for allele rows',
      )
      expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled()
    })

    // First save is rejected (same-revision 422) -> automatically reloads fresh catalogue
    await user.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => {
      expect(serviceMocks.fetchCurationCVOptions).toHaveBeenCalledTimes(3)
      expect(screen.queryByRole('radio', { name: /is_model_of/i })).not.toBeInTheDocument()
      expect(screen.getByRole('radio', { name: /ameliorates/i })).toBeInTheDocument()
    })
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()
  })

  it('protects item-selector keyboard navigation, disables selector while saving, and binds removal confirmation to item identity', async () => {
    const user = userEvent.setup()
    const onSave = vi.fn().mockResolvedValue(true)
    const onRemoveElement = vi.fn()
    const alphaValue = resolvedValue({
      value_path: 'qualifiers[0]',
      display_text: 'Alpha',
      primary_label: 'Alpha',
      stored_identity: { name: 'Alpha' },
      stored_value: { name: 'Alpha' },
      id_key: null,
      label_key: 'name',
      validated_keys: [],
      identity_field_paths: ['qualifiers[0].name'],
    })
    const betaValue = resolvedValue({
      value_path: 'qualifiers[1]',
      display_text: 'Beta',
      primary_label: 'Beta',
      stored_identity: { name: 'Beta' },
      stored_value: { name: 'Beta' },
      id_key: null,
      label_key: 'name',
      validated_keys: [],
      identity_field_paths: ['qualifiers[1].name'],
    })

    serviceMocks.fetchCurationCVOptions.mockResolvedValue({
      envelope_revision: 4,
      current_candidate_key: 'k-alpha',
      options: [
        { candidate_key: 'k-alpha', label: 'Alpha', details: { term_name: 'Alpha', vocabulary: 'Disease Qualifier' } },
        { candidate_key: 'k-beta', label: 'Beta', details: { term_name: 'Beta', vocabulary: 'Disease Qualifier' } },
      ],
    })

    const { rerender } = render(
      <CVOptionPickerDialog
        envelopeId="env-1"
        envelopeRevision={4}
        fieldLabel="Qualifiers"
        fieldPath="qualifiers"
        isSaving={false}
        objectId="obj-1"
        onClose={vi.fn()}
        onRemoveElement={onRemoveElement}
        onSave={onSave}
        open
        pickerPaths={['qualifiers[0]', 'qualifiers[1]']}
        resolutionValues={[alphaValue, betaValue]}
        saveError={null}
        sessionId="session-1"
      />,
    )

    await waitFor(() => {
      expect(screen.getByRole('radio', { name: /Alpha/i })).toBeChecked()
    })

    // Pressing Enter or ArrowDown on the Item to edit combobox opens the selector without submitting or hijacking radios
    const combobox = screen.getByRole('combobox', { name: 'Item to edit' })
    combobox.focus()
    fireEvent.keyDown(combobox, { key: 'ArrowDown' })
    expect(screen.getByRole('listbox')).toBeInTheDocument()
    expect(onSave).not.toHaveBeenCalled()
    await user.keyboard('{Escape}')
    expect(screen.getByRole('radio', { name: /Alpha/i })).toBeChecked()

    // Arm removal confirmation for Alpha at index 0
    await user.click(screen.getByRole('button', { name: 'Remove item' }))
    expect(screen.getByRole('button', { name: 'Confirm remove' })).toBeInTheDocument()

    // Row refreshes so Beta now occupies qualifiers[0]: confirmation MUST disarm!
    const betaAtZero = { ...betaValue, value_path: 'qualifiers[0]' }
    rerender(
      <CVOptionPickerDialog
        envelopeId="env-1"
        envelopeRevision={4}
        fieldLabel="Qualifiers"
        fieldPath="qualifiers"
        isSaving={false}
        objectId="obj-1"
        onClose={vi.fn()}
        onRemoveElement={onRemoveElement}
        onSave={onSave}
        open
        pickerPaths={['qualifiers[0]']}
        resolutionValues={[betaAtZero]}
        saveError={null}
        sessionId="session-1"
      />,
    )
    expect(screen.queryByRole('button', { name: 'Confirm remove' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove item' })).toBeInTheDocument()

    // Explicit 2-step removal on Beta passes the exact observed revision (4)
    await user.click(screen.getByRole('button', { name: 'Remove item' }))
    await user.click(screen.getByRole('button', { name: 'Confirm remove' }))
    expect(onRemoveElement).toHaveBeenCalledWith(betaAtZero, 4)

    // Item selector is disabled during isSaving
    rerender(
      <CVOptionPickerDialog
        envelopeId="env-1"
        envelopeRevision={4}
        fieldLabel="Qualifiers"
        fieldPath="qualifiers"
        isSaving
        objectId="obj-1"
        onClose={vi.fn()}
        onRemoveElement={onRemoveElement}
        onSave={onSave}
        open
        pickerPaths={['qualifiers[0]', 'qualifiers[1]']}
        resolutionValues={[alphaValue, betaValue]}
        saveError={null}
        sessionId="session-1"
      />,
    )
    expect(screen.getByRole('combobox', { name: 'Item to edit' })).toHaveAttribute('aria-disabled', 'true')
  })

  it('renders clean error state with Retry on fetch failure', async () => {
    const user = userEvent.setup()
    serviceMocks.fetchCurationCVOptions
      .mockRejectedValueOnce(new Error('Vocabulary lookup timed out'))
      .mockResolvedValueOnce(GENE_RELATIONS_RESPONSE)

    render(
      <CVOptionPickerDialog
        envelopeId="env-1"
        envelopeRevision={4}
        fieldLabel="Disease relation"
        fieldPath="disease_relation.name"
        isSaving={false}
        objectId="obj-1"
        onClose={vi.fn()}
        onSave={vi.fn().mockResolvedValue(true)}
        open
        pickerPaths={['disease_relation']}
        resolutionValues={[resolvedValue()]}
        saveError={null}
        sessionId="session-1"
      />,
    )

    await waitFor(() => {
      expect(screen.getByTestId('picker-load-error')).toHaveTextContent('Vocabulary lookup timed out')
    })
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()

    await user.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() => {
      expect(screen.getByRole('radio', { name: /is_implicated_in/i })).toBeChecked()
    })
  })

  it('catches revision-mismatch refresh failures cleanly with Retry instead of stranding the picker disabled', async () => {
    const user = userEvent.setup()
    const onRevisionMismatch = vi.fn()
      .mockRejectedValueOnce(new Error('Save pending edits before refreshing'))
      .mockResolvedValueOnce(undefined)
    serviceMocks.fetchCurationCVOptions
      .mockResolvedValueOnce(ALLELE_RELATIONS_RESPONSE)
      .mockResolvedValueOnce(GENE_RELATIONS_RESPONSE)

    render(
      <CVOptionPickerDialog
        envelopeId="env-1"
        envelopeRevision={4}
        fieldLabel="Disease relation"
        fieldPath="disease_relation.name"
        isSaving={false}
        objectId="obj-1"
        onClose={vi.fn()}
        onRevisionMismatch={onRevisionMismatch}
        onSave={vi.fn().mockResolvedValue(true)}
        open
        pickerPaths={['disease_relation']}
        resolutionValues={[resolvedValue()]}
        saveError={null}
        sessionId="session-1"
      />,
    )

    await waitFor(() => {
      expect(screen.getByTestId('picker-load-error')).toHaveTextContent(
        'Save pending edits before refreshing',
      )
    })
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() => {
      expect(screen.getByRole('radio', { name: /is_implicated_in/i })).toBeChecked()
    })
    expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled()
  })

  it('preserves supplier label when a provider omits option_presentation and resets presentation across picker paths', async () => {
    const user = userEvent.setup()
    serviceMocks.fetchCurationCVOptions
      .mockResolvedValueOnce({
        envelope_revision: 4,
        current_candidate_key: null,
        option_presentation: DATA_PROVIDER_PRESENTATION,
        options: [
          {
            candidate_key: 'sha256-provider-1',
            label: 'ORG_A',
            details: {
              abbreviation: 'ORG_A',
              display_name: 'Model Organism Database A',
              species: ['Species alpha (NCBITaxon:1)'],
              vocabulary: 'Ignored Vocabulary',
            },
          },
        ],
      })
      .mockResolvedValueOnce({
        envelope_revision: 4,
        current_candidate_key: null,
        option_presentation: null,
        options: [
          {
            candidate_key: 'sha256-third-party-1',
            label: 'Third-Party Label',
            details: {
              display_name: 'Must Not Override Third-Party Label',
              vocabulary: 'Must Not Invent Subtitle',
            },
          },
        ],
      })

    render(
      <CVOptionPickerDialog
        envelopeId="env-1"
        envelopeRevision={4}
        fieldLabel="Provider or tag"
        fieldPath="items"
        isSaving={false}
        objectId="obj-1"
        onClose={vi.fn()}
        onSave={vi.fn().mockResolvedValue(true)}
        open
        pickerPaths={['items[0]', 'items[1]']}
        resolutionValues={[
          resolvedValue({ value_path: 'items[0]', display_text: 'ORG_A', primary_label: 'ORG_A' }),
          resolvedValue({ value_path: 'items[1]', display_text: 'Third-Party Label', primary_label: 'Third-Party Label' }),
        ]}
        saveError={null}
        sessionId="session-1"
      />,
    )

    await waitFor(() => {
      expect(screen.getByText('Model Organism Database A')).toBeInTheDocument()
    })
    expect(screen.getByText('ORG_A')).toBeInTheDocument()
    expect(screen.getByText('Species alpha (NCBITaxon:1)')).toBeInTheDocument()

    // Switch to the second picker path whose backend provider returns option_presentation: null
    fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Item to edit' }))
    await user.click(screen.getByRole('option', { name: /Third-Party Label/i }))

    await waitFor(() => {
      expect(screen.getByRole('radio', { name: /Third-Party Label/i })).toBeInTheDocument()
    })
    expect(screen.queryByText('Must Not Override Third-Party Label')).not.toBeInTheDocument()
    expect(screen.getByTestId('picker-scope-subtitle')).toHaveTextContent(/^Allowed values$/)
  })

  it('ignores out-of-order stale responses so an older path presentation and scope_label never overwrite the active path', async () => {
    const user = userEvent.setup()
    let resolveFirst!: (value: CurationCVOptionsResponse) => void
    const firstPromise = new Promise<CurationCVOptionsResponse>((resolve) => {
      resolveFirst = resolve
    })
    serviceMocks.fetchCurationCVOptions
      .mockReturnValueOnce(firstPromise)
      .mockResolvedValueOnce({
        envelope_revision: 4,
        current_candidate_key: null,
        scope_label: null,
        option_presentation: null,
        options: [
          {
            candidate_key: 'sha256-second',
            label: 'Second Path Label',
            details: { display_name: 'Must Not Override Second Path' },
          },
        ],
      })

    render(
      <CVOptionPickerDialog
        envelopeId="env-1"
        envelopeRevision={4}
        fieldLabel="Item"
        fieldPath="items"
        isSaving={false}
        objectId="obj-1"
        onClose={vi.fn()}
        onSave={vi.fn().mockResolvedValue(true)}
        open
        pickerPaths={['items[0]', 'items[1]']}
        resolutionValues={[
          resolvedValue({ value_path: 'items[0]', display_text: 'First', primary_label: 'First' }),
          resolvedValue({ value_path: 'items[1]', display_text: 'Second', primary_label: 'Second' }),
        ]}
        saveError={null}
        sessionId="session-1"
      />,
    )

    fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Item to edit' }))
    await user.click(screen.getByRole('option', { name: /Second/i }))

    await waitFor(() => {
      expect(screen.getByRole('radio', { name: /Second Path Label/i })).toBeInTheDocument()
    })

    await act(async () => {
      resolveFirst({
        envelope_revision: 4,
        current_candidate_key: null,
        scope_label: 'Stale Package Scope Subtitle',
        option_presentation: DATA_PROVIDER_PRESENTATION,
        options: [
          {
            candidate_key: 'sha256-stale',
            label: 'STALE',
            details: { display_name: 'Stale Display Name' },
          },
        ],
      })
      await firstPromise
    })

    expect(screen.getByRole('radio', { name: /Second Path Label/i })).toBeInTheDocument()
    expect(screen.queryByText('Stale Display Name')).not.toBeInTheDocument()
    expect(screen.getByTestId('picker-scope-subtitle')).toHaveTextContent(/^Allowed values$/)
  })
})
