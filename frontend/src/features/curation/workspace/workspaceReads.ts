import { fetchCurationWorkspace } from '../services/curationWorkspaceService'
import type { CurationWorkspace } from '../types'

type WorkspaceUpdate = (workspace: CurationWorkspace) => CurationWorkspace

// Keep the contents of a snapshot and apply writes confirmed while it was pending.
const pendingSnapshots = new Set<{ sessionId: string; updates: WorkspaceUpdate[] }>()

export async function withConfirmedWorkspaceUpdates(
  sessionId: string,
  getSnapshot: () => Promise<CurationWorkspace>,
) {
  const updates: WorkspaceUpdate[] = []
  const pending = { sessionId, updates }
  pendingSnapshots.add(pending)
  try {
    const snapshot = await getSnapshot()
    return updates.reduce((workspace, apply) => apply(workspace), snapshot)
  } finally {
    pendingSnapshots.delete(pending)
  }
}

export function readWorkspace(...args: Parameters<typeof fetchCurationWorkspace>) {
  return withConfirmedWorkspaceUpdates(args[0], () => fetchCurationWorkspace(...args))
}

export function recordConfirmedWorkspaceUpdate(sessionId: string, apply: WorkspaceUpdate) {
  for (const snapshot of pendingSnapshots) {
    if (snapshot.sessionId === sessionId) snapshot.updates.push(apply)
  }
}
