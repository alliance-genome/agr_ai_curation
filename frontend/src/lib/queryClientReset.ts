import type { QueryClient } from '@tanstack/react-query'

type QueryClientResetHandler = (queryClient: QueryClient) => void

const resetHandlers = new Set<QueryClientResetHandler>()

export function registerQueryClientResetHandler(
  handler: QueryClientResetHandler,
): () => void {
  resetHandlers.add(handler)
  return () => {
    resetHandlers.delete(handler)
  }
}

export function notifyQueryClientReset(queryClient: QueryClient): void {
  for (const handler of resetHandlers) {
    handler(queryClient)
  }
}
