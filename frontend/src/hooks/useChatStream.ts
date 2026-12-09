import { useCallback } from 'react'
import { useNavigate } from 'react-router-dom'
import { useQueryClient } from '@tanstack/react-query'
import { CONVERSATIONS_KEY } from '@/components/layout/ConversationList'
import { streamChat } from '@/lib/sse'
import { useChatStore } from '@/stores/chatStore'
import type { Message } from '@/types'

export function useChatStream() {
  const {
    activeConversationId,
    appendMessage,
    startStreaming,
    applyEvent,
    finishStreaming,
    setAbortController,
  } = useChatStore()
  const navigate = useNavigate()
  const queryClient = useQueryClient()

  const sendMessage = useCallback(
    async (text: string) => {
      if (!text.trim()) return

      // Optimistically add user message
      const userMessage: Message = {
        id: `local-${Date.now()}`,
        conversation: activeConversationId ?? '',
        role: 'user',
        content: text,
        created_at: new Date().toISOString(),
      }
      appendMessage(userMessage)

      // Start the stream
      startStreaming()
      const controller = new AbortController()
      setAbortController(controller)

      await streamChat(
        {
          conversation_id: activeConversationId,
          message: text,
          sources: useChatStore.getState().selectedSources,
        },
        {
          signal: controller.signal,
          onEvent: (event) => {
            applyEvent(event)
            if (event.type === 'conversation') {
              // A new chat now exists: show it in the address bar and list.
              const id = (event as any).conversation_id
              if (id && !activeConversationId) navigate(`/chat/${id}`, { replace: true })
              queryClient.invalidateQueries({ queryKey: CONVERSATIONS_KEY })
            }
          },
          onError: (err) => console.error('[stream]', err),
          onComplete: () => {
            finishStreaming()
            queryClient.invalidateQueries({ queryKey: CONVERSATIONS_KEY })
          },
        }
      )
    },
    [
      activeConversationId,
      appendMessage,
      startStreaming,
      applyEvent,
      finishStreaming,
      setAbortController,
      navigate,
      queryClient,
    ]
  )

  return { sendMessage }
}
