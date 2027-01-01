import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import type {
  DomainEnvelopeReviewResolvedValue,
  ValidationCandidateMatch,
} from '@/features/curation/types'
import CandidateMatchList from './CandidateMatchList'
import HorizontalGridOverrideEditorDialog from './HorizontalGridOverrideEditorDialog'
import { normalizeCandidateMatches } from './candidateMatches'

function sampleAlleleCandidates(): ValidationCandidateMatch[] {
  return [
    {
      label: 'Nfatc3<sup>tm1</sup>',
      identifier: 'ENTITY:6502862',
      scientific_assessment: {
        disposition: 'excluded',
        explanation: 'Wrong gene (Nfatc3 instead of Nfatc1).',
      },
    },
    {
      label: 'Nfatc1<sup>tm1Rao</sup>',
      identifier: 'ENTITY:5295237',
      scientific_assessment: {
        disposition: 'plausible',
        explanation: 'Conditional-ready Nfatc1 allele consistent with fl/fl.',
      },
    },
    {
      label: 'Nfatc1<sup>tm3Glm</sup>',
      identifier: 'ENTITY:3831720',
      scientific_assessment: {
        disposition: 'plausible',
        explanation: 'Alternative conditional Nfatc1 allele.',
      },
    },
    // Duplicate of ENTITY:5295237 from a mirrored field finding
    {
      label: 'Nfatc1<sup>tm1Rao</sup>',
      identifier: 'ENTITY:5295237',
      scientific_assessment: {
        disposition: 'plausible',
        explanation: 'Conditional-ready Nfatc1 allele consistent with fl/fl.',
      },
    },
  ]
}

function unresolvedAlleleTarget(
  overrides: Partial<DomainEnvelopeReviewResolvedValue> = {},
): DomainEnvelopeReviewResolvedValue {
  return {
    value_path: '',
    display_text: 'UNRESOLVED',
    mention: 'Nfatc1fl/fl',
    resolution_state: 'unresolved',
    lookup_outcome: 'ambiguous',
    lookup_result: 'Several matches',
    validator_explanation: 'Multiple conditional Nfatc1 alleles fit the paper wording.',
    validator_curator_message: 'Review plausible conditional Nfatc1 candidates below.',
    override_disagreements: [],
    identity_field_paths: ['allele_identifier', 'allele_label', 'allele_taxon'],
    id_key: 'allele_identifier',
    label_key: 'allele_label',
    validated_keys: ['allele_taxon'],
    stored_identity: {},
    container_protected: false,
    overridable: true,
    ...overrides,
  }
}

describe('normalizeCandidateMatches', () => {
  it('deduplicates candidates and orders plausible ahead of unassessed and excluded', () => {
    const normalized = normalizeCandidateMatches([
      ...sampleAlleleCandidates(),
      { label: 'Unassessed<sup>1</sup>', identifier: 'ENTITY:1111111' },
      {
        label: 'Selected<sup>1</sup>',
        identifier: 'ENTITY:2222222',
        scientific_assessment: { disposition: 'selected', explanation: 'Strongest match.' },
      },
      {
        label: 'Nfatc1<sup>tm1Rao</sup>',
        identifier: 'ENTITY:5295237',
        scientific_assessment: {
          disposition: 'plausible',
          explanation: 'Second distinct supporting observation from gene-scoped search.',
        },
      },
    ])

    expect(normalized.map((item) => [item.identifier, item.disposition])).toEqual([
      ['ENTITY:2222222', 'selected'],
      ['ENTITY:5295237', 'plausible'],
      ['ENTITY:3831720', 'plausible'],
      ['ENTITY:1111111', 'unassessed'],
      ['ENTITY:6502862', 'excluded'],
    ])
    expect(normalized[0]?.reason).toBe('Strongest match.')
    expect(normalized[1]?.assessments.map((entry) => entry.explanation)).toEqual([
      'Conditional-ready Nfatc1 allele consistent with fl/fl.',
      'Second distinct supporting observation from gene-scoped search.',
    ])
  })
})

describe('CandidateMatchList', () => {
  it('renders plausible candidates with safe superscript markup and collapses excluded behind a toggle', async () => {
    const user = userEvent.setup()
    const { container } = render(
      <CandidateMatchList
        candidates={[
          ...sampleAlleleCandidates(),
          {
            label: 'Bad<script>alert(1)</script><sup>x</sup>',
            identifier: 'ENTITY:7777777',
            scientific_assessment: { disposition: 'plausible', explanation: 'Sanitization check.' },
          },
        ]}
        variant="readonly"
      />,
    )

    expect(screen.getByText('Validator candidate matches (3)')).toBeInTheDocument()
    const firstItem = screen.getByTestId('candidate-match-item-ENTITY:5295237')
    expect(within(firstItem).getByText('ENTITY:5295237')).toBeInTheDocument()
    expect(within(firstItem).getByText('Plausible')).toBeInTheDocument()
    expect(firstItem.querySelector('sup')?.textContent).toBe('tm1Rao')

    // Disallowed <script> tags stay escaped text, never executable DOM elements.
    expect(container.querySelector('script')).toBeNull()
    expect(screen.getByTestId('candidate-match-item-ENTITY:7777777')).toHaveTextContent(
      'Bad<script>alert(1)</script>x',
    )

    // Excluded candidate is collapsed initially and expandable on click.
    expect(screen.queryByTestId('candidate-match-item-ENTITY:6502862')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Show 1 excluded' }))
    expect(screen.getByTestId('candidate-match-item-ENTITY:6502862')).toBeInTheDocument()
  })

  it('bounds long candidate lists with Show N more / Show fewer controls', async () => {
    const user = userEvent.setup()
    const many: ValidationCandidateMatch[] = Array.from({ length: 7 }, (_, index) => ({
      label: `Il1b<sup>tm${index + 1}</sup>`,
      identifier: `ENTITY:${1000 + index}`,
      scientific_assessment: { disposition: 'plausible' },
    }))

    render(<CandidateMatchList candidates={many} maxVisible={3} variant="readonly" />)

    expect(screen.getByTestId('candidate-match-item-ENTITY:1000')).toBeInTheDocument()
    expect(screen.getByTestId('candidate-match-item-ENTITY:1002')).toBeInTheDocument()
    expect(screen.queryByTestId('candidate-match-item-ENTITY:1003')).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Show 4 more' }))
    expect(screen.getByTestId('candidate-match-item-ENTITY:1006')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Show fewer' }))
    expect(screen.queryByTestId('candidate-match-item-ENTITY:1003')).not.toBeInTheDocument()
  })
})

describe('HorizontalGridOverrideEditorDialog candidate pre-fill', () => {
  it('shows validator curator_message and pre-fills identifier + label in one click', async () => {
    const user = userEvent.setup()
    const onSave = vi.fn()

    render(
      <HorizontalGridOverrideEditorDialog
        candidateMatches={sampleAlleleCandidates()}
        error={null}
        fieldLabel="Allele label"
        fieldPath="allele_label"
        isSaving={false}
        onClose={vi.fn()}
        onRemove={vi.fn()}
        onRemoveElement={vi.fn()}
        onSave={onSave}
        onSelectValue={vi.fn()}
        open
        targets={[unresolvedAlleleTarget()]}
      />,
    )

    expect(screen.getByText(/Review plausible conditional Nfatc1 candidates below\./)).toBeInTheDocument()

    const option = screen.getByTestId('candidate-match-option-ENTITY:5295237')
    expect(option.querySelector('sup')?.textContent).toBe('tm1Rao')
    await user.click(option)

    expect(screen.getByLabelText(/Identifier/i)).toHaveValue('ENTITY:5295237')
    expect(screen.getByLabelText(/Name/i)).toHaveValue('Nfatc1<sup>tm1Rao</sup>')
    expect(option).toHaveAttribute('aria-pressed', 'true')

    await user.click(screen.getByRole('button', { name: 'Save override' }))
    expect(onSave).toHaveBeenCalledWith(
      expect.objectContaining({ id_key: 'allele_identifier', label_key: 'allele_label' }),
      expect.objectContaining({
        allele_identifier: 'ENTITY:5295237',
        allele_label: 'Nfatc1<sup>tm1Rao</sup>',
        allele_taxon: '',
      }),
    )
  })

  it('clears the missing counterpart when switching from a complete candidate to an incomplete one', async () => {
    const user = userEvent.setup()
    const onSave = vi.fn()

    render(
      <HorizontalGridOverrideEditorDialog
        candidateMatches={[
          {
            label: 'Nfatc1<sup>tm1Rao</sup>',
            identifier: 'ENTITY:5295237',
            scientific_assessment: { disposition: 'plausible' },
          },
          {
            label: null,
            identifier: 'ENTITY:9999999',
            scientific_assessment: { disposition: 'plausible' },
          },
        ]}
        error={null}
        fieldLabel="Allele label"
        fieldPath="allele_label"
        isSaving={false}
        onClose={vi.fn()}
        onRemove={vi.fn()}
        onRemoveElement={vi.fn()}
        onSave={onSave}
        onSelectValue={vi.fn()}
        open
        targets={[unresolvedAlleleTarget()]}
      />,
    )

    await user.click(screen.getByTestId('candidate-match-option-ENTITY:5295237'))
    expect(screen.getByLabelText(/Identifier/i)).toHaveValue('ENTITY:5295237')
    expect(screen.getByLabelText(/Name/i)).toHaveValue('Nfatc1<sup>tm1Rao</sup>')

    await user.click(screen.getByTestId('candidate-match-option-ENTITY:9999999'))
    expect(screen.getByLabelText(/Identifier/i)).toHaveValue('ENTITY:9999999')
    expect(screen.getByLabelText(/Name/i)).toHaveValue('')

    await user.click(screen.getByRole('button', { name: 'Save override' }))
    expect(onSave).not.toHaveBeenCalled()
    expect(screen.getByTestId('horizontal-grid-override-error')).toHaveTextContent(
      'Enter both the identifier and the name for a curator override.',
    )
  })

  it('renders candidate matches read-only when the override dialog spans multiple targets', () => {
    render(
      <HorizontalGridOverrideEditorDialog
        candidateMatches={sampleAlleleCandidates()}
        error={null}
        fieldLabel="Alleles"
        fieldPath="alleles"
        isSaving={false}
        onClose={vi.fn()}
        onRemove={vi.fn()}
        onRemoveElement={vi.fn()}
        onSave={vi.fn()}
        onSelectValue={vi.fn()}
        open
        targets={[
          unresolvedAlleleTarget({ value_path: 'alleles[0]' }),
          unresolvedAlleleTarget({ value_path: 'alleles[1]', mention: 'Nfatc2-/-' }),
        ]}
      />,
    )

    expect(screen.getByTestId('candidate-match-item-ENTITY:5295237')).toBeInTheDocument()
    expect(screen.queryByTestId('candidate-match-option-ENTITY:5295237')).not.toBeInTheDocument()
  })
})
