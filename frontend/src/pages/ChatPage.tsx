import { useEffect, useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { App } from 'antd'
import { MessageList } from '@/components/chat/MessageList'
import { ChatInput } from '@/components/chat/ChatInput'
import { useChatStream } from '@/hooks/useChatStream'
import { useChatStore } from '@/stores/chatStore'
import { api } from '@/lib/api'
import type { Message } from '@/types'

export function ChatPage() {
  const { sendMessage } = useChatStream()
  const { conversationId } = useParams()
  const navigate = useNavigate()
  const { message } = App.useApp()
  const [loading, setLoading] = useState(false)

  // The URL decides which conversation is open: /chat is a new one,
  // /chat/<id> is an existing one, loaded from the server.
  useEffect(() => {
    const id = conversationId ?? null
    const st = useChatStore.getState()
    // Already showing it (e.g. the URL was just updated after the first
    // message of a new chat created it): keep what's on screen.
    if (id === st.activeConversationId && (st.messages.length > 0 || st.streamingMessage || !id)) return
    if (st.streamingMessage) st.abortStreaming()
    st.setActiveConversation(id)
    if (!id) return

    let cancelled = false
    setLoading(true)
    api.get<Message[]>(`/conversations/${id}/messages`)
      .then((r) => {
        if (cancelled || useChatStore.getState().activeConversationId !== id) return
        const data: any = r.data
        useChatStore.getState().setMessages(Array.isArray(data) ? data : data?.results ?? [])
      })
      .catch(() => {
        if (cancelled) return
        message.error("That conversation couldn't be opened. It may have been deleted.")
        navigate('/chat', { replace: true })
      })
      .finally(() => { if (!cancelled) setLoading(false) })
    return () => { cancelled = true }
  }, [conversationId, navigate, message])

  return (
    <div style={{
      display: 'flex',
      flexDirection: 'column',
      height: '100%',
      background: 'var(--bg-page)',
    }}>
      {loading
        ? <div style={{ flex: 1, display: 'grid', placeItems: 'center', color: 'var(--text-tertiary)' }}>
            Opening conversation…
          </div>
        : <MessageList />}
      <ChatInput onSend={sendMessage} />
    </div>
  )
}
