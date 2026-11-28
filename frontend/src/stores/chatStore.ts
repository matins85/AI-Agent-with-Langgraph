/**
 * Chat store — manages the active conversation, messages, the live
 * "thinking panel" of agent steps, and any pending approval requests.
 */
import { create } from 'zustand'
import type { AgentEvent, AgentStep, Message, StepStatus } from '@/types'
import type { ApprovalEvent } from '@/components/approval/ApprovalCard'

export interface StreamingMessage {
  id: string
  role: 'assistant'
  content: string
  steps: AgentStep[]
  attachments: any[]
  pendingApprovals: ApprovalEvent[]
  scores?: Record<string, number>
  isStreaming: boolean
  finalMessageId?: string
}

interface ChatState {
  activeConversationId: string | null
  messages: Message[]
  streamingMessage: StreamingMessage | null
  abortController: AbortController | null
  showThinkingPanel: boolean

  setActiveConversation: (id: string | null) => void
  setMessages: (messages: Message[]) => void
  appendMessage: (message: Message) => void

  startStreaming: () => void
  applyEvent: (event: AgentEvent) => void
  finishStreaming: () => void
  abortStreaming: () => void
  setAbortController: (controller: AbortController) => void

  toggleThinkingPanel: () => void
}

const EMPTY_STREAMING: StreamingMessage = {
  id: 'streaming',
  role: 'assistant',
  content: '',
  steps: [],
  attachments: [],
  pendingApprovals: [],
  isStreaming: true,
}

export const useChatStore = create<ChatState>((set, get) => ({
  activeConversationId: null,
  messages: [],
  streamingMessage: null,
  abortController: null,
  showThinkingPanel: true,

  setActiveConversation: (id) => set({ activeConversationId: id, messages: [] }),
  setMessages: (messages) => set({ messages }),
  appendMessage: (message) =>
    set((state) => ({ messages: [...state.messages, message] })),

  startStreaming: () => set({ streamingMessage: { ...EMPTY_STREAMING, steps: [], attachments: [], pendingApprovals: [] } }),

  applyEvent: (event) => {
    const state = get()
    if (!state.streamingMessage) return
    const sm = { ...state.streamingMessage }

    switch (event.type) {
      case 'conversation':
        if (!state.activeConversationId) {
          set({ activeConversationId: (event as any).conversation_id })
        }
        break

      case 'step': {
        const ev = event as any
        if (ev.status === 'running') {
          sm.steps = [...sm.steps, {
            id: `${ev.node}-${Date.now()}-${Math.random()}`,
            node_name: ev.node,
            status: 'running' as StepStatus,
            summary: ev.summary ?? '',
            details: {},
            started_at: new Date().toISOString(),
          }]
        } else {
          // Match the latest running step with the same node name
          const idx = [...sm.steps].reverse().findIndex(
            (s) => s.node_name === ev.node && s.status === 'running'
          )
          if (idx >= 0) {
            const realIdx = sm.steps.length - 1 - idx
            sm.steps = sm.steps.map((s, i) =>
              i === realIdx
                ? { ...s, status: ev.status, summary: ev.summary ?? s.summary,
                    completed_at: new Date().toISOString() }
                : s
            )
          }
        }
        break
      }

      case 'tool_call': {
        const ev = event as any
        sm.steps = [...sm.steps, {
          id: `tool-${Date.now()}-${Math.random()}`,
          node_name: 'tool_call',
          status: 'complete',
          summary: ev.tool,
          details: {},
          tool_name: ev.tool,
          tool_input: ev.input,
          tool_output: ev.output,
          started_at: new Date().toISOString(),
          completed_at: new Date().toISOString(),
        }]
        break
      }

      case 'token':
        sm.content += (event as any).content ?? ''
        break

      case 'approval_required':
        sm.pendingApprovals = [...sm.pendingApprovals, event as ApprovalEvent]
        break

      case 'complete':
        sm.finalMessageId = (event as any).message_id
        sm.isStreaming = false
        break

      case 'error':
        sm.isStreaming = false
        sm.content += `\n\n⚠ Error: ${(event as any).message ?? 'unknown'}`
        break
    }

    set({ streamingMessage: sm })
  },

  finishStreaming: () => {
    const sm = get().streamingMessage
    if (!sm) return
    const finalMessage: Message = {
      id: sm.finalMessageId ?? sm.id,
      conversation: get().activeConversationId ?? '',
      role: 'assistant',
      content: sm.content,
      steps: sm.steps,
      attachments: sm.attachments,
      scores: sm.scores,
      created_at: new Date().toISOString(),
    }
    set({
      messages: [...get().messages, finalMessage],
      streamingMessage: null,
      abortController: null,
    })
  },

  abortStreaming: () => {
    get().abortController?.abort()
    set({ streamingMessage: null, abortController: null })
  },

  setAbortController: (controller) => set({ abortController: controller }),

  toggleThinkingPanel: () =>
    set((s) => ({ showThinkingPanel: !s.showThinkingPanel })),
}))
