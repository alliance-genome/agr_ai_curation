import { useState } from 'react'
import { Alert, Box, Button, MenuItem } from '@mui/material'
import { fetchSubmissionPreview } from '@/features/curation/services/curationWorkspaceService'
import type { CurationCandidate } from '@/features/curation/types'
import { buildWorkspaceExpectedEnvelopeRevisions } from '@/features/curation/workspace/workspaceState'
import { downloadFile } from './downloadFile'

export interface WorkspaceDownloadButtonsProps {
  sessionId: string
  formats: Record<string, string>
  candidates: CurationCandidate[]
  disabled: boolean
  variant?: 'buttons' | 'menu-items'
  onDownloadStart?: () => void
  onErrorChange?: (error: string | null) => void
}

function formatExtensionHint(label: string): string | null {
  const normalized = label.trim().toLowerCase()
  if (normalized === 'json' || normalized === 'tsv' || normalized === 'csv') {
    return `.${normalized}`
  }
  return null
}

export default function WorkspaceDownloadButtons({
  sessionId,
  formats,
  candidates,
  disabled,
  variant = 'buttons',
  onDownloadStart,
  onErrorChange,
}: WorkspaceDownloadButtonsProps) {
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const accepted = candidates.filter(candidate => candidate.status === 'accepted' && !candidate.metadata.record_retired)

  function updateError(nextError: string | null) {
    setError(nextError)
    onErrorChange?.(nextError)
  }

  async function download(targetKey: string) {
    updateError(null)
    onDownloadStart?.()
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
        updateError(reasons.join(' ') || 'No accepted records are ready to download.')
        return
      }
      if (payload.payload_text == null || !payload.content_type || !payload.filename) {
        updateError('The export did not return a complete file.')
        return
      }
      downloadFile(payload.payload_text, payload.content_type, payload.filename)
    } catch (err) {
      updateError(err instanceof Error ? err.message : 'Download failed.')
    } finally {
      setLoading(false)
    }
  }

  const isActionDisabled = disabled || loading || accepted.length === 0

  if (variant === 'menu-items') {
    return (
      <>
        {Object.entries(formats).map(([key, label]) => {
          const ext = formatExtensionHint(label)
          return (
            <MenuItem
              key={key}
              disabled={isActionDisabled}
              onClick={() => void download(key)}
              sx={{
                display: 'flex',
                justifyContent: 'space-between',
                gap: 2,
                fontSize: '0.75rem',
                minHeight: 32,
              }}
            >
              <span>Download {label}</span>
              {ext ? (
                <Box
                  component="span"
                  sx={{
                    color: 'text.secondary',
                    fontFamily: '"Geist Mono", ui-monospace, SFMono-Regular, Menlo, monospace',
                    fontSize: '0.6875rem',
                  }}
                >
                  {ext}
                </Box>
              ) : null}
            </MenuItem>
          )
        })}
      </>
    )
  }

  return (
    <>
      {Object.entries(formats).map(([key, label]) => (
        <Button
          key={key}
          size="small"
          variant="outlined"
          disabled={isActionDisabled}
          onClick={() => void download(key)}
        >
          Download {label}
        </Button>
      ))}
      {error && !onErrorChange && <Alert severity="error">{error}</Alert>}
    </>
  )
}
