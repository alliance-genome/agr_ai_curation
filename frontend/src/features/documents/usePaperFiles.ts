import { useEffect, useMemo, useRef } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { getReadyViewerFiles } from '@/components/documents/FileReadingMenu'
import {
  onPDFDocumentChanged,
  onPaperFilesRefresh,
  showPaperFilesInViewer,
} from '@/components/pdfViewer/pdfEvents'
import type {
  PendingSupplement,
  ViewerFile,
  ViewerFilesPayload,
} from '@/components/pdfViewer/viewerFiles'
import {
  fetchPaperFilesForQuery,
  markPaperFilesRefreshSignal,
  paperFilesQueryKey,
} from '@/components/weaviate/DocumentFilesSection'
import { PAPER_FILES_PENDING_POLL_INTERVAL_MS } from '@/features/documents/documentIntakeConfig'

let paperFilesNetworkFetchCounter = 0
const paperFilesNetworkFetchSeqByDoc = new Map<string, number>()

function viewerFileListsMatch(
  existing: readonly ViewerFile[] | undefined,
  next: readonly ViewerFile[],
): boolean {
  if (!existing || existing.length !== next.length) {
    return false
  }
  for (let index = 0; index < existing.length; index += 1) {
    const a = existing[index]!
    const b = next[index]!
    if (
      a.file_id !== b.file_id
      || a.role !== b.role
      || a.display_name !== b.display_name
      || a.status !== b.status
      || a.tab_order !== b.tab_order
      || a.display_mode !== b.display_mode
    ) {
      return false
    }
  }
  return true
}

export interface UsePaperFilesOptions {
  /**
   * When the caller already received pending supplements from another authoritative
   * endpoint (such as workspace session load), force a fresh mount check so a stale
   * cached `pending_supplements: []` entry cannot suppress live warnings or polling.
   */
  hasKnownPendingSupplements?: boolean
}

export interface UsePaperFilesResult {
  files: ViewerFile[]
  readyFiles: ViewerFile[]
  pendingSupplements: PendingSupplement[]
  networkFetchSeq: number
  isLoading: boolean
  isFetching: boolean
  hasFreshData: boolean
  isError: boolean
  error: Error | null
  refetch: () => void
}

/**
 * Subscribe to a paper's files through the shared `paperFilesQueryKey(documentId)`
 * React Query cache plus same-tab and cross-tab viewer file refresh events.
 */
export function usePaperFiles(
  documentId: string | null,
  options?: UsePaperFilesOptions,
): UsePaperFilesResult {
  const queryClient = useQueryClient()
  const normalizedDocumentId = documentId?.trim() || null
  const hasKnownPending = Boolean(options?.hasKnownPendingSupplements)
  const mountNetworkFetchSeqRef = useRef<{ docId: string | null; seq: number }>({
    docId: normalizedDocumentId,
    seq: normalizedDocumentId ? (paperFilesNetworkFetchSeqByDoc.get(normalizedDocumentId) ?? 0) : 0,
  })
  const refreshSignalStateRef = useRef<{
    docId: string | null
    latestSignalSeq: number
    confirmedSignalSeq: number
  }>({
    docId: normalizedDocumentId,
    latestSignalSeq: 0,
    confirmedSignalSeq: 0,
  })
  if (mountNetworkFetchSeqRef.current.docId !== normalizedDocumentId) {
    mountNetworkFetchSeqRef.current = {
      docId: normalizedDocumentId,
      seq: normalizedDocumentId ? (paperFilesNetworkFetchSeqByDoc.get(normalizedDocumentId) ?? 0) : 0,
    }
  }
  if (refreshSignalStateRef.current.docId !== normalizedDocumentId) {
    refreshSignalStateRef.current = {
      docId: normalizedDocumentId,
      latestSignalSeq: 0,
      confirmedSignalSeq: 0,
    }
  }

  const filesQuery = useQuery({
    queryKey: paperFilesQueryKey(normalizedDocumentId ?? ''),
    queryFn: async ({ signal }) => {
      const requestSignalSeq = refreshSignalStateRef.current.docId === normalizedDocumentId
        ? refreshSignalStateRef.current.latestSignalSeq
        : 0
      const bypassInFlightRecovery = Boolean(
        refreshSignalStateRef.current.docId === normalizedDocumentId
        && requestSignalSeq > refreshSignalStateRef.current.confirmedSignalSeq,
      )
      const payload = await fetchPaperFilesForQuery(normalizedDocumentId!, signal, {
        bypassInFlightRecovery,
      })
      paperFilesNetworkFetchCounter += 1
      paperFilesNetworkFetchSeqByDoc.set(normalizedDocumentId!, paperFilesNetworkFetchCounter)
      if (refreshSignalStateRef.current.docId === normalizedDocumentId) {
        refreshSignalStateRef.current.confirmedSignalSeq = Math.max(
          refreshSignalStateRef.current.confirmedSignalSeq,
          requestSignalSeq,
        )
      }
      return payload
    },
    enabled: Boolean(normalizedDocumentId),
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnMount: hasKnownPending ? 'always' : undefined,
    staleTime: hasKnownPending ? 0 : undefined,
    refetchInterval: (query) => {
      if ((query.state.data?.pending_supplements?.length ?? 0) > 0) {
        return PAPER_FILES_PENDING_POLL_INTERVAL_MS
      }
      if (
        hasKnownPending
        && normalizedDocumentId
        && (paperFilesNetworkFetchSeqByDoc.get(normalizedDocumentId) ?? 0)
          <= mountNetworkFetchSeqRef.current.seq
      ) {
        return PAPER_FILES_PENDING_POLL_INTERVAL_MS
      }
      if (
        normalizedDocumentId
        && refreshSignalStateRef.current.docId === normalizedDocumentId
        && refreshSignalStateRef.current.latestSignalSeq
          > refreshSignalStateRef.current.confirmedSignalSeq
      ) {
        return PAPER_FILES_PENDING_POLL_INTERVAL_MS
      }
      return false
    },
  })

  const lastPublishedFilesRef = useRef<{ documentId: string; files: ViewerFile[] } | null>(null)
  useEffect(() => {
    if (!normalizedDocumentId || !filesQuery.data) {
      lastPublishedFilesRef.current = null
      return
    }
    const previous = lastPublishedFilesRef.current
    const nextFiles = filesQuery.data.files
    lastPublishedFilesRef.current = { documentId: normalizedDocumentId, files: nextFiles }
    if (
      previous
      && previous.documentId === normalizedDocumentId
      && !viewerFileListsMatch(previous.files, nextFiles)
    ) {
      showPaperFilesInViewer(normalizedDocumentId, nextFiles, {
        refreshOnlyIfOpen: true,
        broadcast: false,
      })
    }
  }, [filesQuery.data, normalizedDocumentId])

  useEffect(() => {
    if (!normalizedDocumentId) {
      return
    }

    const unsubscribeDocumentChanged = onPDFDocumentChanged((event) => {
      if (event.detail.documentId !== normalizedDocumentId) {
        return
      }
      const combined = [...event.detail.files, ...event.detail.unavailableFiles]
        .sort((a, b) => a.tab_order - b.tab_order)
      queryClient.setQueryData<ViewerFilesPayload>(
        paperFilesQueryKey(normalizedDocumentId),
        (existing) => {
          // Never fabricate a cache entry with `pending_supplements: []` when the
          // full `/files` payload has not been fetched yet — let `filesQuery` load it.
          if (!existing) {
            return existing
          }
          if (viewerFileListsMatch(existing.files, combined)) {
            return existing
          }
          return {
            ...existing,
            files: combined,
          }
        },
      )
    })

    const unsubscribeCrossTabRefresh = onPaperFilesRefresh((signal) => {
      if (signal.documentId !== normalizedDocumentId) {
        return
      }
      if (refreshSignalStateRef.current.docId === normalizedDocumentId) {
        refreshSignalStateRef.current.latestSignalSeq += 1
      }
      markPaperFilesRefreshSignal(normalizedDocumentId)
      void queryClient.invalidateQueries(
        { queryKey: paperFilesQueryKey(normalizedDocumentId) },
        { cancelRefetch: true },
      )
    })

    return () => {
      unsubscribeDocumentChanged()
      unsubscribeCrossTabRefresh()
    }
  }, [normalizedDocumentId, queryClient])

  const files = useMemo(
    () => (normalizedDocumentId ? filesQuery.data?.files ?? [] : []),
    [filesQuery.data?.files, normalizedDocumentId],
  )
  const readyFiles = useMemo(() => getReadyViewerFiles(files), [files])
  const pendingSupplements = useMemo(
    () => (normalizedDocumentId ? filesQuery.data?.pending_supplements ?? [] : []),
    [filesQuery.data?.pending_supplements, normalizedDocumentId],
  )
  const error = filesQuery.error instanceof Error
    ? filesQuery.error
    : filesQuery.error
      ? new Error(String(filesQuery.error))
      : null

  const networkFetchSeq = normalizedDocumentId && filesQuery.data
    ? (paperFilesNetworkFetchSeqByDoc.get(normalizedDocumentId) ?? 0)
    : 0

  const hasFreshData = Boolean(
    normalizedDocumentId
    && filesQuery.data !== undefined
    && networkFetchSeq > mountNetworkFetchSeqRef.current.seq,
  )

  return {
    files,
    readyFiles,
    pendingSupplements,
    networkFetchSeq,
    isLoading: Boolean(normalizedDocumentId) && filesQuery.isPending,
    isFetching: Boolean(normalizedDocumentId) && filesQuery.isFetching,
    hasFreshData,
    isError: Boolean(normalizedDocumentId) && filesQuery.isError,
    error,
    refetch: () => {
      if (normalizedDocumentId) {
        void filesQuery.refetch()
      }
    },
  }
}
