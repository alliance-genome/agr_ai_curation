import { useCallback } from 'react'
import { useNavigate } from 'react-router-dom'

import { startDocumentLoad } from '@/features/documents/documentLoadEvents'

export interface ChatDocumentTarget {
  id: string
  filename?: string | null
}

export interface LoadDocumentForChatOptions {
  replace?: boolean
}

/**
 * Opens chat with a document loaded. HomePage consumes the
 * `loadForChatDocument` route state; every "Load for chat" entry point uses
 * this hook so they behave identically.
 */
export function useLoadDocumentForChat(): (
  document: ChatDocumentTarget,
  options?: LoadDocumentForChatOptions,
) => void {
  const navigate = useNavigate()

  return useCallback((document: ChatDocumentTarget, options?: LoadDocumentForChatOptions) => {
    startDocumentLoad({
      documentId: document.id,
      filename: document.filename,
      message: `Loading ${document.filename || 'document'} for chat...`,
    })

    navigate('/', {
      replace: options?.replace,
      state: {
        loadForChatDocument: {
          id: document.id,
          filename: document.filename,
        },
      },
    })
  }, [navigate])
}
