import { useCallback } from 'react'
import { useNavigate } from 'react-router-dom'
import { useQueryClient, type InfiniteData, type QueryClient } from '@tanstack/react-query'
import { CONVERSATIONS_KEY } from '@/components/layout/ConversationList'
import { streamChat } from '@/lib/sse'
import { useChatStore } from '@/stores/chatStore'
import type { Conversation, Message } from '@/types'

/** When a new conversation's summary title is written in the background
 *  (a few seconds after the answer), refresh the list until it shows,
 *  then stop. Gives up quietly: the first question stays the title. */
const TITLE_CHECKS_MS = [2000, 4000, 7000, 11000, 16000, 24000, 35000]

function watchForTitle(qc: QueryClient, id: string, placeholder: string) {
  let i = 0
  const check = async () => {
    await qc.refetchQueries({ queryKey: CONVERSATIONS_KEY })
    const data = qc.getQueryData<InfiniteData<{ results: Conversation[] }>>(CONVERSATIONS_KEY)
    const conv = data?.pages.flatMap((p) => p.results).find((c) => c.id === id)
    if (!conv || conv.title !== placeholder) return   // renamed, or deleted
    if (++i < TITLE_CHECKS_MS.length) setTimeout(check, TITLE_CHECKS_MS[i] - TITLE_CHECKS_MS[i - 1])
  }
  setTimeout(check, TITLE_CHECKS_MS[0])
}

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
      let pendingTitle: { id: string; title: string } | null = null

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
              if (id && (event as any).title_pending) pendingTitle = { id, title: (event as any).title }
              queryClient.invalidateQueries({ queryKey: CONVERSATIONS_KEY })
            }
          },
          onError: (err) => console.error('[stream]', err),
          onComplete: () => {
            finishStreaming()
            queryClient.invalidateQueries({ queryKey: CONVERSATIONS_KEY })
            if (pendingTitle) watchForTitle(queryClient, pendingTitle.id, pendingTitle.title)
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
