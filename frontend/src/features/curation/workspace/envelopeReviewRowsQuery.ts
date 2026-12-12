import type { QueryClient } from '@tanstack/react-query'

import {
  buildCurationWorkspaceEnvelopeReviewRowsRequests,
  fetchCurationWorkspaceEnvelopeReviewRows,
} from '@/features/curation/services/curationWorkspaceService'
import type { CurationWorkspace } from '@/features/curation/types'
import { curationWorkspaceEnvelopeReviewRowsQueryKey } from './queryKeys'

export function curationWorkspaceEnvelopeReviewRowsQueryOptions(
  workspace: CurationWorkspace,
) {
  const requests = buildCurationWorkspaceEnvelopeReviewRowsRequests(workspace)

  return {
    queryKey: curationWorkspaceEnvelopeReviewRowsQueryKey(
      workspace.session.session_id,
      requests,
    ),
    queryFn: () => fetchCurationWorkspaceEnvelopeReviewRows(workspace),
    initialData: requests.every((request) =>
      workspace.review_rows.some((rows) => rows.envelope_id === request.envelope_id
        && rows.envelope_revision === request.envelope_revision))
      ? workspace.review_rows
      : undefined,
    requests,
  }
}

/** Seed a complete snapshot or return the query needed to fill missing coverage. */
export function seedWorkspaceReviewRows(
  queryClient: QueryClient,
  workspace: CurationWorkspace,
) {
  const { requests, queryKey, queryFn, initialData } = curationWorkspaceEnvelopeReviewRowsQueryOptions(workspace)
  if (!requests.length) return

  if (!initialData) return { queryKey, queryFn }

  // A late fetch for this same revision must not overwrite the snapshot.
  void queryClient.cancelQueries({ queryKey, exact: true })
  queryClient.setQueryData(queryKey, initialData)
}

export async function refreshCurationWorkspaceEnvelopeReviewRows(
  queryClient: QueryClient,
  workspace: CurationWorkspace,
): Promise<void> {
  const missingRowsQuery = seedWorkspaceReviewRows(queryClient, workspace)
  if (!missingRowsQuery) return

  // An explicit refresh must not join a read from before the workspace GET.
  void queryClient.cancelQueries({ queryKey: missingRowsQuery.queryKey, exact: true })
  try {
    await queryClient.fetchQuery({
      ...missingRowsQuery,
      staleTime: 0,
    })
  } catch {
    // CurationWorkspacePage's envelopeRowsQuery presents this query-owned error.
  }
}
