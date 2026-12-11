import { render, screen, waitFor, within } from '@/test/test-utils'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import CurationLayoutEditor, { EXACT_WORDING_RULE_NOTE } from './CurationLayoutEditor'
import type { FlowCurationLayout, FlowDefinition } from '../types'

const mocks = vi.hoisted(() => ({ validate: vi.fn() }))
vi.mock('@/services/agentStudioService', () => ({ validateFlowDraft: mocks.validate }))

const flowDefinition: FlowDefinition = {
  version: '1.1',
  entry_node_id: 'node_input',
  nodes: [
    {
      id: 'node_input',
      type: 'task_input',
      position: { x: 0, y: 0 },
      data: {
        agent_id: 'task_input',
        agent_display_name: 'Initial Instructions',
        task_instructions: 'Extract widgets from this paper.',
        output_key: 'task_input',
      },
    },
    {
      id: 'node_builtin',
      type: 'agent',
      position: { x: 0, y: 120 },
      data: {
        agent_id: 'builtin_extractor',
        agent_display_name: 'Built-in Extractor',
        output_key: 'builtin_out',
      },
    },
    {
      id: 'node_custom',
      type: 'agent',
      position: { x: 0, y: 240 },
      data: {
        agent_id: 'ca_widget_extractor',
        agent_display_name: 'Widget Extractor',
        output_key: 'widget_out',
      },
    },
    {
      id: 'node_handoff',
      type: 'agent',
      position: { x: 0, y: 360 },
      data: {
        agent_id: 'curation_handoff',
        agent_display_name: 'Curation Handoff',
        output_key: 'curation_handoff_output',
      },
    },
  ],
  edges: [
    { id: 'e1', source: 'node_input', target: 'node_builtin', role: 'control_flow' },
    { id: 'e2', source: 'node_builtin', target: 'node_custom', role: 'control_flow' },
    { id: 'e3', source: 'node_custom', target: 'node_handoff', role: 'control_flow' },
  ],
}

const catalogResponse = {
  projection_fields_by_node: {
    node_builtin: {
      execution_receipt: null,
      curation_layout_supported: false,
      curation_layout_unsupported_reason:
        'Not available for built-in agents yet. This step keeps its full view.',
      fields: [],
    },
    node_custom: {
      execution_receipt: null,
      schema_fingerprint: 'sha256:custom-schema',
      curation_layout_supported: true,
      fields: [
        {
          ref: 'object.attribute.widget_names',
          profile_path: 'attributes.widget_names',
          label: 'Widget names',
          value_type: 'string',
          schema_kind: 'string',
          array_depth: 0,
          required: true,
          nullable: false,
          enum_values: [],
          curation_column_eligible: true,
          curation_rule_eligible: true,
          curation_locked: true,
          curation_lock_reason: 'Required field',
        },
        {
          ref: 'object.attribute.source',
          profile_path: 'attributes.source',
          label: 'Source',
          value_type: 'string',
          schema_kind: 'string',
          array_depth: 0,
          required: false,
          nullable: false,
          enum_values: [],
          curation_column_eligible: true,
          curation_rule_eligible: true,
          curation_locked: false,
          curation_lock_reason: null,
        },
        {
          ref: 'object.attribute.associated_item',
          profile_path: 'attributes.associated_item',
          label: 'Associated item',
          value_type: 'string',
          schema_kind: 'string',
          array_depth: 0,
          required: true,
          nullable: true,
          enum_values: [],
          curation_column_eligible: true,
          curation_rule_eligible: true,
          curation_locked: false,
          curation_lock_reason: null,
        },
        {
          ref: 'object.attribute.widget_type',
          profile_path: 'attributes.widget_type',
          label: 'Widget type',
          value_type: 'string',
          schema_kind: 'enum',
          array_depth: 0,
          required: true,
          nullable: true,
          enum_values: ['Standard', 'Prototype', 'Archived', 'Experimental'],
          curation_column_eligible: true,
          curation_rule_eligible: true,
          curation_locked: false,
          curation_lock_reason: null,
        },
        {
          ref: 'object.attribute.copy_count',
          profile_path: 'attributes.copy_count',
          label: 'Copy count',
          value_type: 'integer',
          schema_kind: 'integer',
          array_depth: 0,
          required: false,
          nullable: true,
          enum_values: [],
          curation_column_eligible: true,
          curation_rule_eligible: false,
          curation_locked: false,
          curation_lock_reason: null,
        },
        {
          ref: 'object.label',
          label: 'Item label',
          value_type: 'string',
          schema_kind: 'string',
          array_depth: 0,
          required: false,
          nullable: true,
          enum_values: [],
          curation_column_eligible: false,
          curation_rule_eligible: false,
          curation_locked: false,
          curation_lock_reason: null,
        },
      ],
    },
  },
}

describe('CurationLayoutEditor', () => {
  beforeEach(() => {
    mocks.validate.mockReset()
    mocks.validate.mockResolvedValue(catalogResponse)
  })

  it('groups by source step, grey-outs built-in steps, enforces locked rows, reorders fields, and builds fixed-choice hide rules', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn()
    render(
      <CurationLayoutEditor
        nodeId="node_handoff"
        definition={flowDefinition}
        value={null}
        onChange={onChange}
      />,
    )

    expect(screen.getByRole('radio', { name: 'All records and fields' })).toBeChecked()
    expect(screen.queryByRole('button', { name: 'Choose fields and rows' })).not.toBeInTheDocument()

    await user.click(screen.getByRole('radio', { name: 'Selected records and fields' }))
    const dialog = await screen.findByRole('dialog', {
      name: 'Choose fields and rows for the Curation window',
    })

    // Built-in step is shown greyed out with plain-language note
    const builtinSection = within(dialog).getByTestId('curation-layout-unsupported-node_builtin')
    expect(within(builtinSection).getByText('Built-in Extractor')).toBeInTheDocument()
    expect(
      within(builtinSection).getByText('Not available for built-in agents yet. This step keeps its full view.'),
    ).toBeInTheDocument()

    // Custom step shows eligible columns only (not Item label) and locks required non-nullable field
    const table = within(dialog).getByRole('table', { name: 'Widget Extractor fields' })
    expect(within(table).queryByText('Item label')).not.toBeInTheDocument()

    const lockedCheckbox = within(table).getByRole('checkbox', {
      name: 'Show Widget Extractor: Widget names',
    })
    expect(lockedCheckbox).toBeChecked()
    expect(lockedCheckbox).toBeDisabled()
    expect(within(table).getByText('Required field')).toBeInTheDocument()

    // Uncheck nullable enum and integer fields
    await user.click(within(table).getByRole('checkbox', { name: 'Show Widget Extractor: Widget type' }))
    await user.click(within(table).getByRole('checkbox', { name: 'Show Widget Extractor: Copy count' }))

    // Move Associated item up twice so order is Associated item, Widget names, Source
    await user.click(within(table).getByRole('button', { name: 'Move Associated item up' }))
    await user.click(within(table).getByRole('button', { name: 'Move Associated item up' }))

    // Add a fixed-choice hide rule on Widget type
    await user.click(within(dialog).getByRole('button', { name: 'Add a rule' }))
    const ruleBox = within(dialog).getByTestId('curation-hide-rule-node_custom-0')

    // Check rule field dropdown excludes non-rule-eligible integer field (Copy count)
    await user.click(within(ruleBox).getByRole('combobox'))
    const listbox = await screen.findByRole('listbox')
    expect(within(listbox).queryByRole('option', { name: 'Copy count' })).not.toBeInTheDocument()
    await user.click(within(listbox).getByRole('option', { name: 'Widget type' }))

    // Fixed-choice checkboxes appear
    await user.click(within(ruleBox).getByRole('checkbox', { name: 'Archived' }))
    await user.click(within(ruleBox).getByRole('checkbox', { name: 'Experimental' }))

    expect(onChange).not.toHaveBeenCalled()
    await user.click(within(dialog).getByRole('button', { name: 'Use this layout' }))

    await waitFor(() => {
      expect(onChange).toHaveBeenCalledWith({
        sources: [
          {
            source_node_id: 'node_custom',
            visible_fields: [
              'object.attribute.associated_item',
              'object.attribute.widget_names',
              'object.attribute.source',
            ],
            hide_rules: [
              {
                field: 'object.attribute.widget_type',
                values: ['Archived', 'Experimental'],
              },
            ],
          },
        ],
      })
    })
  })

  it('supports typed text hide rules with chips and exact-wording note, commits pending input on save, and emits visible_fields null when only rules are added', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn()
    render(
      <CurationLayoutEditor
        nodeId="node_handoff"
        definition={flowDefinition}
        value={null}
        onChange={onChange}
      />,
    )

    await user.click(screen.getByRole('radio', { name: 'Selected records and fields' }))
    const dialog = await screen.findByRole('dialog')

    await user.click(within(dialog).getByRole('button', { name: 'Add a rule' }))
    const ruleBox = within(dialog).getByTestId('curation-hide-rule-node_custom-0')
    await user.click(within(ruleBox).getByRole('combobox'))
    await user.click(within(await screen.findByRole('listbox')).getByRole('option', { name: 'Source' }))

    expect(within(ruleBox).getByText(EXACT_WORDING_RULE_NOTE)).toBeInTheDocument()
    const input = within(ruleBox).getByRole('textbox', { name: 'Exact value to hide for Source' })
    await user.type(input, 'Supplier Alpha{enter}')
    expect(within(ruleBox).getByText('Supplier Alpha')).toBeInTheDocument()
    // Type a second value without pressing Enter to confirm it is committed on save
    await user.type(input, 'Supplier Beta')

    await user.click(within(dialog).getByRole('button', { name: 'Use this layout' }))
    await waitFor(() => {
      expect(onChange).toHaveBeenCalledWith({
        sources: [
          {
            source_node_id: 'node_custom',
            visible_fields: null,
            hide_rules: [
              {
                field: 'object.attribute.source',
                values: ['Supplier Alpha', 'Supplier Beta'],
              },
            ],
          },
        ],
      })
    })
  })

  it('blocks saving when canonical validation rejects a removed fixed-choice value, allows removing it, and switches back to all records and fields', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn()
    const staleLayout: FlowCurationLayout = {
      sources: [
        {
          source_node_id: 'node_custom',
          visible_fields: null,
          hide_rules: [
            {
              field: 'object.attribute.widget_type',
              values: ['Retired choice', 'Archived'],
            },
          ],
        },
      ],
    }
    mocks.validate
      .mockResolvedValueOnce(catalogResponse)
      .mockResolvedValueOnce({
        ...catalogResponse,
        valid: false,
        findings: [
          {
            code: 'curation_layout_choice_unavailable',
            severity: 'error',
            path: 'flow_definition.nodes.node_handoff.data.curation_layout',
            message: "The Curation window layout hides 'Retired choice', but Widget type no longer offers that choice.",
          },
        ],
      })
    render(
      <CurationLayoutEditor
        nodeId="node_handoff"
        definition={flowDefinition}
        value={staleLayout}
        onChange={onChange}
      />,
    )

    expect(screen.getByRole('radio', { name: 'Selected records and fields' })).toBeChecked()
    expect(screen.getByText(/Widget Extractor: all fields, 1 hide rule \(2 values\)/)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Choose fields and rows' }))
    const dialog = await screen.findByRole('dialog')

    expect(within(dialog).getByText(/no longer offers these saved choices/i)).toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: 'Use this layout' }))
    expect(
      await within(dialog).findByText(/Widget type no longer offers that choice/i),
    ).toBeInTheDocument()
    expect(onChange).not.toHaveBeenCalled()

    // Remove stale chip
    const staleChip = within(dialog).getByText('Retired choice').closest('.MuiChip-root')
    expect(staleChip).not.toBeNull()
    const deleteIcon = staleChip!.querySelector('svg[data-testid="CancelIcon"]')
    expect(deleteIcon).not.toBeNull()
    await user.click(deleteIcon!)

    await waitFor(() => {
      expect(within(dialog).queryByText(/no longer offers these saved choices/i)).not.toBeInTheDocument()
    })

    // Cancel does not call onChange
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    })
    expect(onChange).not.toHaveBeenCalled()

    // Switching radio to All records and fields clears layout to null
    await user.click(await screen.findByRole('radio', { name: 'All records and fields' }))
    expect(onChange).toHaveBeenCalledWith(null)
  })

  it('handles layouts with omitted visible_fields or hide_rules defensively without crashing', async () => {
    const user = userEvent.setup()
    const sparseLayout = {
      sources: [
        {
          source_node_id: 'node_custom',
        },
      ],
    } as unknown as FlowCurationLayout

    render(
      <CurationLayoutEditor
        nodeId="node_handoff"
        definition={flowDefinition}
        value={sparseLayout}
        onChange={vi.fn()}
      />,
    )

    expect(screen.getByText('Widget Extractor: all fields, no hide rules.')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Choose fields and rows' }))
    const dialog = await screen.findByRole('dialog')
    expect(
      within(dialog).getByRole('checkbox', { name: 'Show Widget Extractor: Source' }),
    ).toBeChecked()
  })

  it('preserves explicit full-list visible_fields when editing only a hide rule', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn()
    const allRefs = [
      'object.attribute.widget_names',
      'object.attribute.source',
      'object.attribute.associated_item',
      'object.attribute.widget_type',
      'object.attribute.copy_count',
    ]
    const explicitFullLayout: FlowCurationLayout = {
      sources: [
        {
          source_node_id: 'node_custom',
          visible_fields: allRefs,
          hide_rules: [],
        },
      ],
    }

    render(
      <CurationLayoutEditor
        nodeId="node_handoff"
        definition={flowDefinition}
        value={explicitFullLayout}
        onChange={onChange}
      />,
    )

    await user.click(screen.getByRole('button', { name: 'Choose fields and rows' }))
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: 'Add a rule' }))
    const ruleBox = within(dialog).getByTestId('curation-hide-rule-node_custom-0')
    await user.click(within(ruleBox).getByRole('combobox'))
    await user.click(within(await screen.findByRole('listbox')).getByRole('option', { name: 'Widget type' }))
    await user.click(within(ruleBox).getByRole('checkbox', { name: 'Archived' }))

    await user.click(within(dialog).getByRole('button', { name: 'Use this layout' }))
    await waitFor(() => {
      expect(onChange).toHaveBeenCalledWith({
        sources: [
          {
            source_node_id: 'node_custom',
            visible_fields: allRefs,
            hide_rules: [{ field: 'object.attribute.widget_type', values: ['Archived'] }],
          },
        ],
      })
    })
  })

  it('allows empty visible_fields when no fields are locked and surfaces canonical server layout errors', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn()
    const unlockedCatalog = {
      projection_fields_by_node: {
        node_custom: {
          execution_receipt: null,
          schema_fingerprint: 'sha256:unlocked',
          curation_layout_supported: true,
          fields: [
            {
              ref: 'object.attribute.source',
              profile_path: 'attributes.source',
              label: 'Source',
              value_type: 'string',
              schema_kind: 'string',
              array_depth: 0,
              required: false,
              nullable: true,
              enum_values: [],
              curation_column_eligible: true,
              curation_rule_eligible: true,
              curation_locked: false,
              curation_lock_reason: null,
            },
          ],
        },
      },
    }
    mocks.validate
      .mockResolvedValueOnce(unlockedCatalog)
      .mockResolvedValueOnce({
        ...unlockedCatalog,
        valid: false,
        findings: [
          {
            code: 'curation_layout_multiple_handoffs',
            severity: 'error',
            path: 'flow_definition.nodes.node_handoff.data.curation_layout',
            message: 'Only one Curation Handoff step in a flow can set a Curation window layout.',
          },
        ],
      })
      .mockResolvedValueOnce({ ...unlockedCatalog, valid: true, findings: [] })

    render(
      <CurationLayoutEditor
        nodeId="node_handoff"
        definition={flowDefinition}
        value={null}
        onChange={onChange}
      />,
    )

    await user.click(screen.getByRole('radio', { name: 'Selected records and fields' }))
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('checkbox', { name: 'Show Widget Extractor: Source' }))

    // Empty visible_fields is allowed (Object column only)
    const saveButton = within(dialog).getByRole('button', { name: 'Use this layout' })
    expect(saveButton).toBeEnabled()

    // First save click gets canonical server error and stays open without calling onChange
    await user.click(saveButton)
    expect(
      await within(dialog).findByText('Only one Curation Handoff step in a flow can set a Curation window layout.'),
    ).toBeInTheDocument()
    expect(onChange).not.toHaveBeenCalled()

    // Second save click succeeds and emits visible_fields: []
    await user.click(saveButton)
    await waitFor(() => {
      expect(onChange).toHaveBeenCalledWith({
        sources: [
          {
            source_node_id: 'node_custom',
            visible_fields: [],
            hide_rules: [],
          },
        ],
      })
    })
  })

  it('does not block Unicode casefold enum matches like STRASSE for Straße before canonical validation', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn()
    const unicodeCatalog = {
      projection_fields_by_node: {
        node_custom: {
          execution_receipt: null,
          schema_fingerprint: 'sha256:unicode',
          curation_layout_supported: true,
          fields: [
            {
              ref: 'object.attribute.street_kind',
              profile_path: 'attributes.street_kind',
              label: 'Street kind',
              value_type: 'string',
              schema_kind: 'enum',
              array_depth: 0,
              required: false,
              nullable: true,
              enum_values: ['Straße', 'Platz'],
              curation_column_eligible: true,
              curation_rule_eligible: true,
              curation_locked: false,
              curation_lock_reason: null,
            },
          ],
        },
      },
    }
    mocks.validate.mockResolvedValue(unicodeCatalog)

    const savedUnicodeLayout: FlowCurationLayout = {
      sources: [
        {
          source_node_id: 'node_custom',
          visible_fields: null,
          hide_rules: [{ field: 'object.attribute.street_kind', values: ['STRASSE'] }],
        },
      ],
    }

    render(
      <CurationLayoutEditor
        nodeId="node_handoff"
        definition={flowDefinition}
        value={savedUnicodeLayout}
        onChange={onChange}
      />,
    )

    await user.click(screen.getByRole('button', { name: 'Choose fields and rows' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByRole('checkbox', { name: 'Straße' })).toBeChecked()
    expect(within(dialog).queryByText(/no longer offers these saved choices/i)).not.toBeInTheDocument()
    const saveButton = within(dialog).getByRole('button', { name: 'Use this layout' })
    expect(saveButton).toBeEnabled()
    await user.click(saveButton)
    await waitFor(() => {
      expect(onChange).toHaveBeenCalledWith(savedUnicodeLayout)
    })
  })

  it('disables editing controls while canonical validation is pending so mid-flight edits cannot be lost', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn()
    let resolveValidation: ((value: unknown) => void) | null = null
    mocks.validate
      .mockResolvedValueOnce(catalogResponse)
      .mockImplementationOnce(
        () => new Promise((resolve) => { resolveValidation = resolve }),
      )

    render(
      <CurationLayoutEditor
        nodeId="node_handoff"
        definition={flowDefinition}
        value={null}
        onChange={onChange}
      />,
    )

    await user.click(screen.getByRole('radio', { name: 'Selected records and fields' }))
    const dialog = await screen.findByRole('dialog')
    const sourceCheckbox = within(dialog).getByRole('checkbox', { name: 'Show Widget Extractor: Source' })
    await user.click(sourceCheckbox)

    const saveButton = within(dialog).getByRole('button', { name: 'Use this layout' })
    await user.click(saveButton)

    // Controls are disabled while validation is pending
    expect(sourceCheckbox).toBeDisabled()
    expect(within(dialog).getByRole('button', { name: 'Add a rule' })).toBeDisabled()
    expect(saveButton).toBeDisabled()
    expect(onChange).not.toHaveBeenCalled()

    resolveValidation!({ ...catalogResponse, valid: true, findings: [] })
    await waitFor(() => {
      expect(onChange).toHaveBeenCalledTimes(1)
    })
  })

  it('supports built-in steps with supporting rows and boolean curation_choices hide rules in plain English', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn()
    const builtInCatalog = {
      ...catalogResponse,
      projection_fields_by_node: {
        node_builtin: {
          execution_receipt: null,
          schema_fingerprint: 'sha256:builtin',
          curation_layout_supported: true,
          curation_has_supporting_rows: true,
          fields: [
            {
              ref: 'object.pack.TopicEntityTag.negated',
              label: 'Topic data status',
              value_type: 'boolean',
              schema_kind: 'boolean',
              array_depth: 0,
              required: false,
              nullable: false,
              enum_values: [],
              curation_choices: ['Has data (Positive)', 'No data (Negative)'],
              curation_column_eligible: true,
              curation_rule_eligible: true,
              curation_locked: false,
              curation_lock_reason: null,
            },
            {
              ref: 'object.pack.TopicEntityTag.note',
              label: 'Curator note',
              value_type: 'string',
              schema_kind: 'string',
              array_depth: 0,
              required: false,
              nullable: true,
              enum_values: [],
              curation_column_eligible: true,
              curation_rule_eligible: true,
              curation_locked: false,
              curation_lock_reason: null,
            },
          ],
        },
        node_custom: catalogResponse.projection_fields_by_node!.node_custom,
      },
    }
    mocks.validate.mockResolvedValue(builtInCatalog)

    render(
      <CurationLayoutEditor
        nodeId="node_handoff"
        definition={flowDefinition}
        value={null}
        onChange={onChange}
      />,
    )

    await user.click(screen.getByRole('radio', { name: 'Selected records and fields' }))
    const dialog = await screen.findByRole('dialog')
    const builtInSection = within(dialog).getByTestId('curation-layout-source-node_builtin')

    expect(
      within(builtInSection).getByText(
        /Hide clean supporting reference rows in Hidden records/i,
      ),
    ).toBeInTheDocument()
    const supportingCheckbox = within(builtInSection).getByRole('checkbox', {
      name: /Hide clean supporting reference rows in Hidden records/i,
    })
    expect(supportingCheckbox).not.toBeChecked()
    // Clean column table omits Format header
    expect(within(builtInSection).queryByText('Format')).not.toBeInTheDocument()
    // Plain-English hide rules header
    expect(within(builtInSection).getByText('Hide rows when')).toBeInTheDocument()

    await user.click(within(builtInSection).getByRole('button', { name: 'Add a rule' }))
    const ruleBox = within(builtInSection).getByTestId('curation-hide-rule-node_builtin-0')
    expect(within(ruleBox).getByText('Hide row if')).toBeInTheDocument()
    expect(within(ruleBox).getByText('is:')).toBeInTheDocument()
    await user.click(within(ruleBox).getByRole('checkbox', { name: 'No data (Negative)' }))
    // Adding a rule automatically checks and locks supporting-row hiding for that step
    expect(supportingCheckbox).toBeChecked()
    expect(supportingCheckbox).toBeDisabled()

    await user.click(within(dialog).getByRole('button', { name: 'Use this layout' }))
    await waitFor(() => {
      expect(onChange).toHaveBeenCalledWith({
        sources: [
          {
            source_node_id: 'node_builtin',
            visible_fields: null,
            hide_rules: [
              {
                field: 'object.pack.TopicEntityTag.negated',
                values: ['No data (Negative)'],
              },
            ],
          },
        ],
      })
    })
  })

  it('never silently configures an untouched built-in supporting-row step, while allowing explicit opt-in', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn()
    const mixedCatalog = {
      ...catalogResponse,
      projection_fields_by_node: {
        node_builtin: {
          execution_receipt: null,
          schema_fingerprint: 'sha256:disease',
          curation_layout_supported: true,
          curation_has_supporting_rows: true,
          fields: [
            {
              ref: 'object.pack.DiseaseAnnotation.disease_annotation_object.curie',
              label: 'Disease term',
              value_type: 'string',
              schema_kind: 'string',
              array_depth: 0,
              required: false,
              nullable: false,
              enum_values: [],
              curation_column_eligible: true,
              curation_rule_eligible: true,
              curation_locked: false,
              curation_lock_reason: null,
            },
          ],
        },
        node_custom: catalogResponse.projection_fields_by_node!.node_custom,
      },
    }
    mocks.validate.mockResolvedValue(mixedCatalog)

    // 1) Editing ONLY node_custom must NOT add untouched node_builtin to sources
    const { unmount } = render(
      <CurationLayoutEditor
        nodeId="node_handoff"
        definition={flowDefinition}
        value={null}
        onChange={onChange}
      />,
    )
    await user.click(screen.getByRole('radio', { name: 'Selected records and fields' }))
    const dialog = await screen.findByRole('dialog')
    const customSection = within(dialog).getByTestId('curation-layout-source-node_custom')
    await user.click(within(customSection).getByRole('checkbox', { name: 'Show Widget Extractor: Source' }))
    await user.click(within(dialog).getByRole('button', { name: 'Use this layout' }))
    await waitFor(() => {
      expect(onChange).toHaveBeenCalledWith({
        sources: [
          {
            source_node_id: 'node_custom',
            visible_fields: [
              'object.attribute.widget_names',
              'object.attribute.associated_item',
              'object.attribute.widget_type',
              'object.attribute.copy_count',
            ],
            hide_rules: [],
          },
        ],
      })
    })
    unmount()

    // 2) Explicitly checking supporting-row hiding on node_builtin saves it with visible_fields: null
    const onChangeOptIn = vi.fn()
    render(
      <CurationLayoutEditor
        nodeId="node_handoff"
        definition={flowDefinition}
        value={null}
        onChange={onChangeOptIn}
      />,
    )
    await user.click(screen.getByRole('radio', { name: 'Selected records and fields' }))
    const dialog2 = await screen.findByRole('dialog')
    const builtInSection = within(dialog2).getByTestId('curation-layout-source-node_builtin')
    await user.click(
      within(builtInSection).getByRole('checkbox', {
        name: /Hide clean supporting reference rows in Hidden records/i,
      }),
    )
    await user.click(within(dialog2).getByRole('button', { name: 'Use this layout' }))
    await waitFor(() => {
      expect(onChangeOptIn).toHaveBeenCalledWith({
        sources: [
          {
            source_node_id: 'node_builtin',
            visible_fields: null,
            hide_rules: [],
          },
        ],
      })
    })
  })

  it('resets a single configured built-in step back to default while preserving sibling step layouts', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn()
    const mixedCatalog = {
      ...catalogResponse,
      projection_fields_by_node: {
        node_builtin: {
          execution_receipt: null,
          schema_fingerprint: 'sha256:disease',
          curation_layout_supported: true,
          curation_has_supporting_rows: true,
          fields: [
            {
              ref: 'object.pack.DiseaseAnnotation.disease_annotation_object.curie',
              label: 'Disease term',
              value_type: 'string',
              schema_kind: 'string',
              array_depth: 0,
              required: false,
              nullable: false,
              enum_values: [],
              curation_column_eligible: true,
              curation_rule_eligible: true,
              curation_locked: false,
              curation_lock_reason: null,
            },
          ],
        },
        node_custom: catalogResponse.projection_fields_by_node!.node_custom,
      },
    }
    mocks.validate.mockResolvedValue(mixedCatalog)

    const savedMultiStep: FlowCurationLayout = {
      sources: [
        {
          source_node_id: 'node_builtin',
          visible_fields: ['object.pack.DiseaseAnnotation.disease_annotation_object.curie'],
          hide_rules: [],
        },
        {
          source_node_id: 'node_custom',
          visible_fields: ['object.attribute.widget_names', 'object.attribute.associated_item', 'object.attribute.widget_type'],
          hide_rules: [],
        },
      ],
    }

    render(
      <CurationLayoutEditor
        nodeId="node_handoff"
        definition={flowDefinition}
        value={savedMultiStep}
        onChange={onChange}
      />,
    )

    await user.click(screen.getByRole('button', { name: 'Choose fields and rows' }))
    const dialog = await screen.findByRole('dialog')
    const builtInSection = within(dialog).getByTestId('curation-layout-source-node_builtin')
    await user.click(within(builtInSection).getByRole('button', { name: 'Reset to default' }))

    await user.click(within(dialog).getByRole('button', { name: 'Use this layout' }))
    await waitFor(() => {
      expect(onChange).toHaveBeenCalledWith({
        sources: [
          {
            source_node_id: 'node_custom',
            visible_fields: ['object.attribute.widget_names', 'object.attribute.associated_item', 'object.attribute.widget_type'],
            hide_rules: [],
          },
        ],
      })
    })
  })
})
