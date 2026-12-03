import { useState, KeyboardEvent } from 'react'
import { Input, Button } from 'antd'
import { ArrowUpOutlined, PauseOutlined } from '@ant-design/icons'
import { useChatStore } from '@/stores/chatStore'
import { SourcePicker } from './SourcePicker'

const { TextArea } = Input

interface Props {
  onSend: (text: string) => void
}

export function ChatInput({ onSend }: Props) {
  const [text, setText] = useState('')
  const { streamingMessage, abortStreaming } = useChatStore()
  const isStreaming = !!streamingMessage

  const handleSend = () => {
    if (!text.trim() || isStreaming) return
    onSend(text)
    setText('')
  }

  const handleKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      handleSend()
    }
  }

  return (
    <div style={{
      borderTop: '1px solid var(--border-hair)',
      background: 'var(--bg-page)',
      padding: '16px 20px 20px',
    }}>
      <div style={{ maxWidth: 760, margin: '0 auto' }}>
        <div style={{
          position: 'relative',
          border: '1px solid var(--border-hair)',
          borderRadius: 'var(--radius-lg)',
          background: 'var(--bg-surface)',
          padding: '10px 14px 10px 14px',
          transition: 'border-color 0.15s var(--ease)',
        }}
          onFocus={(e) => (e.currentTarget.style.borderColor = 'var(--border-strong)')}
          onBlur={(e) => (e.currentTarget.style.borderColor = 'var(--border-hair)')}
        >
          <TextArea
            value={text}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={handleKey}
            placeholder="Ask about your data, request a change, or explore a document"
            variant="borderless"
            autoSize={{ minRows: 1, maxRows: 6 }}
            style={{
              padding: 0,
              fontSize: 15,
              lineHeight: 1.5,
              background: 'transparent',
              resize: 'none',
              paddingRight: 44,
            }}
          />
          <div style={{ marginTop: 6 }}>
            <SourcePicker />
          </div>
          <div style={{
            position: 'absolute',
            right: 10,
            bottom: 10,
          }}>
            {isStreaming ? (
              <Button
                shape="circle"
                type="primary"
                danger
                icon={<PauseOutlined />}
                onClick={abortStreaming}
                size="small"
              />
            ) : (
              <Button
                shape="circle"
                type="primary"
                icon={<ArrowUpOutlined />}
                onClick={handleSend}
                disabled={!text.trim()}
                size="small"
              />
            )}
          </div>
        </div>
        <div style={{
          textAlign: 'center',
          marginTop: 10,
          fontSize: 12,
          color: 'var(--text-tertiary)',
        }}>
          Answers are generated — verify important facts.
        </div>
      </div>
    </div>
  )
}
