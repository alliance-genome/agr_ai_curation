import { QueryClient } from '@tanstack/react-query'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { singleMainPdfFile } from '@/components/pdfViewer/viewerFilesFixtures'
import type { CurationWorkspace } from '@/features/curation/types'
import {
  curationWorkspaceEnvelopeReviewRowsQueryOptions,
  refreshCurationWorkspaceEnvelopeReviewRows,
} from './envelopeReviewRowsQuery'

function workspaceFor(envelopeIds: string[]): CurationWorkspace {
  const timestamp = '2026-05-10T12:00:00Z'
  return {
    session: {
      session_id: 'session', session_version: 1, status: 'in_progress', prepared_at: timestamp,
      adapter: { adapter_key: 'fixture', display_label: 'Fixture', metadata: {} },
      document: { document_id: 'doc', title: 'Fixture', files: [singleMainPdfFile({ documentId: 'doc' })] },
      progress: {
        total_candidates: envelopeIds.length, pending_candidates: envelopeIds.length,
        reviewed_candidates: 0, accepted_candidates: 0, rejected_candidates: 0, manual_candidates: 0,
      },
      warnings: [], tags: [], extraction_results: [],
    },
    candidates: envelopeIds.map((envelope_id, index) => ({
      candidate_id: String(index), session_id: 'session', source: 'extracted', status: 'pending',
      order: index, adapter_key: 'fixture', created_at: timestamp, updated_at: timestamp, metadata: {},
      projection_ref: { envelope_id, envelope_revision: 2, object_id: String(index) },
      draft: {
        draft_id: String(index), candidate_id: String(index), adapter_key: 'fixture', version: 1,
        fields: [], created_at: timestamp, updated_at: timestamp, metadata: {},
      },
      evidence_anchors: [],
    })),
    review_rows: [], entity_tags: [], action_log: [], submission_history: [],
  }
}

function rows(envelope_id: string, envelope_revision = 2) {
  return { envelope_id, envelope_revision, rows: [], row_count: 0 }
}

describe('workspace review row refresh', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('does no work for a workspace without projected candidates', async () => {
    const client = new QueryClient()
    const fetch = vi.fn()
    vi.stubGlobal('fetch', fetch)
    await refreshCurationWorkspaceEnvelopeReviewRows(client, workspaceFor([]))
    expect(fetch).not.toHaveBeenCalled()
    expect(client.getQueryCache().getAll()).toHaveLength(0)
  })

  it.each(['missing', 'wrong revision'])('fetches each distinct pair once for %s coverage, even with cached data', async (coverage) => {
    const client = new QueryClient()
    const workspace = workspaceFor(['a', 'a', 'b'])
    workspace.review_rows = coverage === 'missing' ? [rows('a')] : [rows('a'), rows('b', 1)]
    const { queryKey } = curationWorkspaceEnvelopeReviewRowsQueryOptions(workspace)
    client.setQueryData(queryKey, [])
    const fetch = vi.fn().mockResolvedValueOnce(Response.json(rows('a'))).mockResolvedValueOnce(Response.json(rows('b')))
    vi.stubGlobal('fetch', fetch)

    await refreshCurationWorkspaceEnvelopeReviewRows(client, workspace)
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      '/api/curation-workspace/domain-envelopes/a/review-rows?revision=2',
      '/api/curation-workspace/domain-envelopes/b/review-rows?revision=2',
    ])
    expect(client.getQueryData(queryKey)).toEqual([rows('a'), rows('b')])
  })

  it('supersedes an in-flight fetch only for the matching session and revision set', async () => {
    const client = new QueryClient()
    const workspace = workspaceFor(['a', 'a'])
    const other = workspaceFor(['a'])
    other.session.session_id = 'other'
    const { queryKey } = curationWorkspaceEnvelopeReviewRowsQueryOptions(workspace)
    const otherKey = curationWorkspaceEnvelopeReviewRowsQueryOptions(other).queryKey
    let resolve!: (response: Response) => void
    const pending = new Promise<Response>((done) => { resolve = done })
    const fetch = vi.fn().mockImplementation(() => pending.then(response => response.clone()))
    vi.stubGlobal('fetch', fetch)
    const first = refreshCurationWorkspaceEnvelopeReviewRows(client, workspace)
    const second = refreshCurationWorkspaceEnvelopeReviewRows(client, other)

    const complete = { ...workspace, review_rows: [rows('a')] }
    await refreshCurationWorkspaceEnvelopeReviewRows(client, complete)
    expect(client.getQueryData(queryKey)).toEqual(complete.review_rows)
    expect(client.getQueryState(otherKey)?.fetchStatus).toBe('fetching')
    resolve(Response.json({ ...rows('a'), metadata: { source: 'earlier read' } }))
    await Promise.all([first, second])
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(client.getQueryData(queryKey)).toEqual(complete.review_rows)
    expect(client.getQueryData(otherKey)).toMatchObject([{ metadata: { source: 'earlier read' } }])
  })
})
