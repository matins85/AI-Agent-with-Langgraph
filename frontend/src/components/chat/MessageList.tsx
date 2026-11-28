import { useEffect, useRef } from 'react'
import { MessageBubble } from './MessageBubble'
import { useChatStore } from '@/stores/chatStore'

export function MessageList() {
  const { messages, streamingMessage } = useChatStore()
  const endRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [messages, streamingMessage?.content, streamingMessage?.steps.length, streamingMessage?.pendingApprovals.length])

  const empty = messages.length === 0 && !streamingMessage

  return (
    <div style={{ flex: 1, overflowY: 'auto', padding: '0 20px' }}>
      <div style={{ maxWidth: 760, margin: '0 auto', padding: '32px 0 40px' }}>
        {empty && (
          <div style={{
            textAlign: 'center',
            padding: '80px 20px 20px',
          }}>
            <h1 style={{ marginBottom: 10 }}>What are we looking at today?</h1>
            <p style={{
              color: 'var(--text-secondary)',
              fontSize: 15,
              margin: 0,
            }}>
              Ask about your data, request an analysis, or make a change.<br />
              I'll show my reasoning as I work.
            </p>
          </div>
        )}

        {messages.map((m, i) => (
          <div
            key={m.id}
            style={{
              borderTop: i === 0 ? 'none' : '1px solid var(--border-hair)',
              paddingTop: i === 0 ? 0 : 8,
            }}
          >
            <MessageBubble message={m} />
          </div>
        ))}

        {streamingMessage && (
          <div style={{
            borderTop: messages.length > 0 ? '1px solid var(--border-hair)' : 'none',
            paddingTop: messages.length > 0 ? 8 : 0,
          }}>
            <MessageBubble
              message={{
                id: streamingMessage.id,
                conversation: '',
                role: 'assistant',
                content: streamingMessage.content,
                created_at: new Date().toISOString(),
              }}
              streaming
              streamingSteps={streamingMessage.steps}
              streamingAttachments={streamingMessage.attachments}
              streamingApprovals={streamingMessage.pendingApprovals}
            />
          </div>
        )}

        <div ref={endRef} />
      </div>
    </div>
  )
}
