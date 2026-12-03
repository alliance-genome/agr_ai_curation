import { useState } from 'react'
import { Alert, Button } from '@mui/material'
import { fetchSubmissionPreview } from '@/features/curation/services/curationWorkspaceService'
import type { CurationCandidate } from '@/features/curation/types'
import { buildWorkspaceExpectedEnvelopeRevisions } from '@/features/curation/workspace/workspaceState'
import { downloadFile } from './downloadFile'

interface Props {
  sessionId: string
  formats: Record<string, string>
  candidates: CurationCandidate[]
  disabled: boolean
}

export default function WorkspaceDownloadButtons({ sessionId, formats, candidates, disabled }: Props) {
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const accepted = candidates.filter(candidate => candidate.status === 'accepted' && !candidate.metadata.record_retired)

  async function download(targetKey: string) {
    setError(null)
    setLoading(true)
    try {
      const response = await fetchSubmissionPreview({
        session_id: sessionId,
        mode: 'export',
        target_key: targetKey,
        expected_envelope_revisions: buildWorkspaceExpectedEnvelopeRevisions(accepted),
        include_payload: true,
      })
      const { payload, readiness } = response.submission
      if (!payload || readiness.length === 0 || readiness.some(item => !item.ready)) {
        const reasons = [...new Set(readiness.flatMap(item => item.blocking_reasons))]
        setError(reasons.join(' ') || 'No accepted records are ready to download.')
        return
      }
      if (payload.payload_text == null || !payload.content_type || !payload.filename) {
        setError('The export did not return a complete file.')
        return
      }
      downloadFile(payload.payload_text, payload.content_type, payload.filename)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Download failed.')
    } finally {
      setLoading(false)
    }
  }

  return (
    <>
      {Object.entries(formats).map(([key, label]) => (
        <Button
          key={key}
          size="small"
          variant="outlined"
          disabled={disabled || loading || accepted.length === 0}
          onClick={() => void download(key)}
        >
          Download {label}
        </Button>
      ))}
      {error && <Alert severity="error">{error}</Alert>}
    </>
  )
}
