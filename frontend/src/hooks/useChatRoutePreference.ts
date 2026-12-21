import { useIsMutating, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { useAuth } from '@/contexts/AuthContext'
import {
  clearChatRoutePreference,
  fetchChatRoutePreference,
  saveChatRoutePreference,
  type ChatRouteMode,
  type ChatRoutePreference,
  type ChatRoutePreferenceUpdate,
} from '@/services/chatRoutePreferenceService'

export const modeLabel: Record<ChatRouteMode, string> = {
  automatic: 'Automatic',
  agent: 'Agent',
  flow: 'Flow',
}

export function preferenceSummary(preference: ChatRoutePreference): string {
  if (preference.mode === 'automatic') return 'Automatic routing'
  const label = preference.target?.display_name ?? 'Unavailable selection'
  return `${modeLabel[preference.mode]} · ${label}`
}

export function useChatRoutePreference() {
  const { user } = useAuth()
  const client = useQueryClient()
  const queryKey = ['chat-route-preference', user?.uid]
  const preference = useQuery({
    queryKey,
    queryFn: fetchChatRoutePreference,
    enabled: Boolean(user?.uid),
    retry: false,
  })
  const isSaving = useIsMutating({ mutationKey: queryKey }) > 0
  const save = useMutation({
    mutationKey: queryKey,
    mutationFn: (update: ChatRoutePreferenceUpdate | 'automatic') =>
      update === 'automatic' ? clearChatRoutePreference() : saveChatRoutePreference(update),
    onSuccess: async (result) => {
      // A read started before the save must not overwrite the confirmed result.
      await client.cancelQueries({ queryKey })
      client.setQueryData(queryKey, result)
    },
  })
  return { preference, isSaving, save }
}
