import { describe, expect, it } from 'vitest'
import {
  readCurationApiError,
  readCurationApiErrorDetails,
  readCurationApiErrorWithCode,
} from './api'

describe('curation API errors', () => {
  it('reads the missing prepared record refusal', async () => {
    const message = "This record's prepared details are missing and cannot be opened or updated. Refresh the page; if this persists, please report it via Curator Feedback."
    const code = 'domain_envelope.not_found'
    const response = Response.json({ detail: { code, message, candidate_id: 'candidate-1' } }, { status: 409 })
    expect(await readCurationApiError(response.clone())).toBe(message)
    expect(await readCurationApiErrorWithCode(response)).toEqual({ code, message })
  })

  it('prefers the typed refusal message over an individual finding', async () => {
    const response = Response.json({ detail: {
      code: 'output_structure_conformance', message: 'Record does not conform to its saved output structure',
      findings: [{ severity: 'error', message: 'Field mismatch' }],
    } })
    expect(await readCurationApiError(response)).toBe('Record does not conform to its saved output structure')
  })

  it('preserves existing message selection for untyped details', async () => {
    const detail = { message: 'Unclassified detail' }
    expect(await readCurationApiError(Response.json({ detail }))).toBe('Request failed')
    expect(await readCurationApiError(Response.json({ detail: {
      ...detail, findings: [{ severity: 'error', message: 'Field mismatch' }],
    } }))).toBe('Field mismatch')
  })

  it('reads the message when the backend uses detail.error for the code', async () => {
    const message = 'Snapshot was not found'
    const response = Response.json({ detail: { error: 'snapshot_not_found', message } }, { status: 404 })
    expect(await readCurationApiError(response)).toBe(message)
  })

  it('extracts structured message and validation_errors from pre-flight 400 responses', async () => {
    const validationErrors = [
      'This paper is not yet in the ORG1 corpus in ABC. Add it to the ORG1 corpus before submitting.',
      'Topic entity tag note must be a string when provided.',
    ]
    const response = Response.json(
      {
        detail: {
          message: validationErrors[0],
          validation_errors: validationErrors,
        },
      },
      { status: 400 },
    )

    expect(await readCurationApiError(response.clone())).toBe(validationErrors[0])
    expect(await readCurationApiErrorDetails(response)).toEqual({
      code: null,
      message: validationErrors[0],
      validationErrors,
    })
  })

  it('falls back to the first validation_errors item when detail.message is omitted', async () => {
    const response = Response.json(
      {
        detail: {
          validation_errors: ['Reference must be linked before submission.'],
        },
      },
      { status: 400 },
    )

    expect(await readCurationApiErrorDetails(response)).toEqual({
      code: null,
      message: 'Reference must be linked before submission.',
      validationErrors: ['Reference must be linked before submission.'],
    })
  })

  it('extracts message and blocker details from domain-envelope blocker 400 responses', async () => {
    const response = Response.json(
      {
        detail: {
          message: 'Domain-envelope readiness blockers prevent direct submission',
          blockers: [
            {
              envelope_id: 'env-1',
              severity: 'blocker',
              status: 'open',
              message: 'Required blocking field is missing: topic.',
            },
            {
              envelope_id: 'env-1',
              severity: 'blocker',
              status: 'stale_revision',
              message: 'Domain envelope env-1 is at revision 4, not expected revision 3.',
            },
          ],
        },
      },
      { status: 400 },
    )

    expect(await readCurationApiError(response.clone())).toBe(
      'Domain-envelope readiness blockers prevent direct submission',
    )
    expect(await readCurationApiErrorDetails(response)).toEqual({
      code: null,
      message: 'Domain-envelope readiness blockers prevent direct submission',
      validationErrors: [
        'Required blocking field is missing: topic.',
        'Domain envelope env-1 is at revision 4, not expected revision 3.',
      ],
    })
  })
})
