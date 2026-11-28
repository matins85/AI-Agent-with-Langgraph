import { MessageList } from '@/components/chat/MessageList'
import { ChatInput } from '@/components/chat/ChatInput'
import { useChatStream } from '@/hooks/useChatStream'

export function ChatPage() {
  const { sendMessage } = useChatStream()

  return (
    <div style={{
      display: 'flex',
      flexDirection: 'column',
      height: '100%',
      background: 'var(--bg-page)',
    }}>
      <MessageList />
      <ChatInput onSend={sendMessage} />
    </div>
  )
}
