import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Box, MenuItem } from '@mui/material'
import { fetchSubmissionPreview } from '@/features/curation/services/curationWorkspaceService'
import type { CurationCandidate } from '@/features/curation/types'
import { buildWorkspaceExpectedEnvelopeRevisions } from '@/features/curation/workspace/workspaceState'
import { downloadFile } from './downloadFile'

export interface UseWorkspaceDownloadOptions {
  sessionId: string
  candidates: CurationCandidate[]
  onErrorChange?: (error: string | null) => void
}

export interface UseWorkspaceDownloadResult {
  canDownload: boolean
  isDownloading: boolean
  download: (targetKey: string) => Promise<void>
}

export function useWorkspaceDownload({
  sessionId,
  candidates,
  onErrorChange,
}: UseWorkspaceDownloadOptions): UseWorkspaceDownloadResult {
  const [isDownloading, setIsDownloading] = useState(false)
  const inFlightRef = useRef(false)
  const activeSessionIdRef = useRef<string | null>(sessionId)

  useEffect(() => {
    activeSessionIdRef.current = sessionId
    return () => {
      activeSessionIdRef.current = null
    }
  }, [sessionId])

  const accepted = useMemo(
    () => candidates.filter(
      (candidate) => candidate.status === 'accepted' && !candidate.metadata.record_retired,
    ),
    [candidates],
  )

  const download = useCallback(async (targetKey: string) => {
    if (inFlightRef.current || accepted.length === 0) {
      return
    }
    inFlightRef.current = true
    const requestSessionId = sessionId
    onErrorChange?.(null)
    setIsDownloading(true)
    try {
      const response = await fetchSubmissionPreview({
        session_id: requestSessionId,
        mode: 'export',
        target_key: targetKey,
        expected_envelope_revisions: buildWorkspaceExpectedEnvelopeRevisions(accepted),
        include_payload: true,
      })
      if (activeSessionIdRef.current !== requestSessionId) {
        return
      }
      const { payload, readiness } = response.submission
      if (!payload || readiness.length === 0 || readiness.some((item) => !item.ready)) {
        const reasons = [...new Set(readiness.flatMap((item) => item.blocking_reasons))]
        onErrorChange?.(reasons.join(' ') || 'No accepted records are ready to download.')
        return
      }
      if (payload.payload_text == null || !payload.content_type || !payload.filename) {
        onErrorChange?.('The export did not return a complete file.')
        return
      }
      downloadFile(payload.payload_text, payload.content_type, payload.filename)
    } catch (err) {
      if (activeSessionIdRef.current !== requestSessionId) {
        return
      }
      onErrorChange?.(err instanceof Error ? err.message : 'Download failed.')
    } finally {
      inFlightRef.current = false
      if (activeSessionIdRef.current === requestSessionId) {
        setIsDownloading(false)
      }
    }
  }, [accepted, onErrorChange, sessionId])

  return {
    canDownload: accepted.length > 0,
    isDownloading,
    download,
  }
}

export interface WorkspaceDownloadButtonsProps {
  formats: Record<string, string>
  disabled: boolean
  canDownload: boolean
  isDownloading: boolean
  onDownload: (targetKey: string) => void | Promise<void>
  onDownloadStart?: () => void
}

function formatExtensionHint(label: string): string | null {
  const normalized = label.trim().toLowerCase()
  if (normalized === 'json' || normalized === 'tsv' || normalized === 'csv') {
    return `.${normalized}`
  }
  return null
}

export default function WorkspaceDownloadButtons({
  formats,
  disabled,
  canDownload,
  isDownloading,
  onDownload,
  onDownloadStart,
}: WorkspaceDownloadButtonsProps) {
  const isActionDisabled = disabled || isDownloading || !canDownload

  return (
    <>
      {Object.entries(formats).map(([key, label]) => {
        const ext = formatExtensionHint(label)
        return (
          <MenuItem
            key={key}
            disabled={isActionDisabled}
            onClick={() => {
              onDownloadStart?.()
              void onDownload(key)
            }}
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
