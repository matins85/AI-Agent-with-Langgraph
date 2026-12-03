import { useCallback } from 'react'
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
          onEvent: (event) => applyEvent(event),
          onError: (err) => console.error('[stream]', err),
          onComplete: () => finishStreaming(),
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
    ]
  )

  return { sendMessage }
}
