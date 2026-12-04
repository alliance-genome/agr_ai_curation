import { useEffect, useMemo } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { getReadyViewerFiles } from '@/components/documents/FileReadingMenu'
import {
  onPDFDocumentChanged,
  onPaperFilesRefresh,
} from '@/components/pdfViewer/pdfEvents'
import type { ViewerFile, ViewerFilesPayload } from '@/components/pdfViewer/viewerFiles'
import {
  fetchPaperFilesForQuery,
  paperFilesQueryKey,
} from '@/components/weaviate/DocumentFilesSection'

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

export interface UsePaperFilesResult {
  files: ViewerFile[]
  readyFiles: ViewerFile[]
  isLoading: boolean
  isError: boolean
  error: Error | null
  refetch: () => void
}

/**
 * Subscribe to a paper's files through the shared `paperFilesQueryKey(documentId)`
 * React Query cache plus same-tab and cross-tab viewer file refresh events.
 */
export function usePaperFiles(documentId: string | null): UsePaperFilesResult {
  const queryClient = useQueryClient()
  const normalizedDocumentId = documentId?.trim() || null

  const filesQuery = useQuery({
    queryKey: paperFilesQueryKey(normalizedDocumentId ?? ''),
    queryFn: ({ signal }) => fetchPaperFilesForQuery(normalizedDocumentId!, signal),
    enabled: Boolean(normalizedDocumentId),
    retry: false,
    refetchOnWindowFocus: false,
  })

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
          if (existing && viewerFileListsMatch(existing.files, combined)) {
            return existing
          }
          return {
            document_id: normalizedDocumentId,
            files: combined,
          }
        },
      )
    })

    const unsubscribeCrossTabRefresh = onPaperFilesRefresh((signal) => {
      if (signal.documentId !== normalizedDocumentId) {
        return
      }
      void queryClient.invalidateQueries({
        queryKey: paperFilesQueryKey(normalizedDocumentId),
      })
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
  const error = filesQuery.error instanceof Error
    ? filesQuery.error
    : filesQuery.error
      ? new Error(String(filesQuery.error))
      : null

  return {
    files,
    readyFiles,
    isLoading: Boolean(normalizedDocumentId) && filesQuery.isPending,
    isError: Boolean(normalizedDocumentId) && filesQuery.isError,
    error,
    refetch: () => {
      if (normalizedDocumentId) {
        void filesQuery.refetch()
      }
    },
  }
}
