import { describe, expect, it } from 'vitest'
import { readCurationApiError, readCurationApiErrorWithCode } from './api'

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
})
