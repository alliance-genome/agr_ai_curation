import { describe, expect, it } from 'vitest'
import {
  extractFlowApiErrorMessage,
  extractFlowApiErrorMessages,
  formatValidationFieldPath,
} from './flowErrorMessages'

describe('flowErrorMessages', () => {
  describe('formatValidationFieldPath', () => {
    it('strips a leading body segment and formats indexed array segments', () => {
      expect(
        formatValidationFieldPath(['body', 'flow_definition', 'nodes', 1, 'data', 'hasError']),
      ).toBe('flow_definition.nodes[1].data.hasError')
      expect(
        formatValidationFieldPath(['documents', 0, 'selected_file_ids', 2]),
      ).toBe('documents[0].selected_file_ids[2]')
    })

    it('returns an empty string for missing, non-array, or body-only locations', () => {
      expect(formatValidationFieldPath(undefined)).toBe('')
      expect(formatValidationFieldPath('body.flow_id')).toBe('')
      expect(formatValidationFieldPath(['body'])).toBe('')
      expect(formatValidationFieldPath(['', null])).toBe('')
    })
  })

  describe('extractFlowApiErrorMessages (Batch multi-message presentation)', () => {
    it('formats indexed FastAPI validation arrays identically to Agent Studio', () => {
      const payload = {
        detail: [
          {
            type: 'extra_forbidden',
            loc: ['body', 'flow_definition', 'nodes', 1, 'data', 'hasError'],
            msg: 'Extra inputs are not permitted',
          },
          {
            type: 'missing',
            loc: ['body', 'documents', 0, 'document_id'],
            msg: 'Field required',
          },
          {
            type: 'value_error',
            msg: 'No location',
          },
        ],
      }

      expect(extractFlowApiErrorMessages(payload, 'Fallback')).toEqual([
        'flow_definition.nodes[1].data.hasError: Extra inputs are not permitted',
        'documents[0].document_id: Field required',
        'No location',
      ])
    })

    it('returns all error findings with repair hints while ignoring non-error and hint-only findings', () => {
      const payload = {
        detail: {
          code: 'flow_execution_contract_invalid',
          findings: [
            { severity: 'warning', message: 'Advisory warning.', fix_hint: 'Ignored hint.' },
            { severity: 'error', fix_hint: 'Hint without message should be ignored.' },
            { severity: 'error', message: '   ', fix_hint: 'Blank message should be ignored.' },
            {
              severity: 'error',
              message: 'First execution error.',
              fix_hint: 'Repair node 1.',
            },
            { severity: 'info', message: 'Informational note.' },
            { severity: 'error', message: 'Second execution error.' },
          ],
        },
      }

      expect(extractFlowApiErrorMessages(payload, 'Fallback')).toEqual([
        'First execution error. Repair node 1.',
        'Second execution error.',
      ])
    })

    it('falls back when findings contain only non-error or hint-only entries', () => {
      expect(
        extractFlowApiErrorMessages(
          {
            detail: {
              findings: [
                { severity: 'warning', message: 'Advisory warning.' },
                { severity: 'info', message: 'FYI.' },
                { severity: 'error', fix_hint: 'Hint only.' },
              ],
            },
          },
          'Failed to validate flow (HTTP 422)',
        ),
      ).toEqual(['Failed to validate flow (HTTP 422)'])
    })

    it('handles plain string details, structured detail.message, and invalid payloads', () => {
      expect(extractFlowApiErrorMessages({ detail: '  Access denied  ' }, 'Fallback')).toEqual([
        'Access denied',
      ])
      expect(extractFlowApiErrorMessages({ detail: { message: 'Structured detail' } }, 'Fallback')).toEqual([
        'Structured detail',
      ])
      expect(extractFlowApiErrorMessages(null, 'Fallback')).toEqual(['Fallback'])
      expect(extractFlowApiErrorMessages({ detail: [] }, 'Fallback')).toEqual(['Fallback'])
    })
  })

  describe('extractFlowApiErrorMessage (Agent Studio single-message presentation)', () => {
    it('joins multiple FastAPI validation errors with semicolons', () => {
      const payload = {
        detail: [
          { loc: ['body', 'flow_definition', 'nodes', 1, 'data', 'hasError'], msg: 'Extra inputs are not permitted' },
          { loc: ['body', 'node_id'], msg: 'Field required' },
        ],
      }

      expect(extractFlowApiErrorMessage(payload, 'Fallback')).toBe(
        'flow_definition.nodes[1].data.hasError: Extra inputs are not permitted; node_id: Field required',
      )
    })

    it('returns only the first error finding and skips warnings/info', () => {
      const payload = {
        detail: {
          findings: [
            { severity: 'warning', message: 'Advisory warning.' },
            { severity: 'error', message: 'First error.', fix_hint: 'Refresh checks.' },
            { severity: 'error', message: 'Second error.' },
          ],
        },
      }

      expect(extractFlowApiErrorMessage(payload, 'Fallback')).toBe('First error. Refresh checks.')
    })

    it('falls back when findings have no error entries with a message', () => {
      const payload = {
        detail: {
          findings: [
            { severity: 'warning', message: 'Advisory warning.' },
            { severity: 'error', fix_hint: 'Hint only.' },
          ],
        },
      }

      expect(extractFlowApiErrorMessage(payload, 'Fallback')).toBe('Fallback')
    })
  })
})
