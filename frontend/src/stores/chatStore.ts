/**
 * Chat store — manages the active conversation, messages, the live
 * "thinking panel" of agent steps, and any pending approval requests.
 */
import { create } from 'zustand'
import type { AgentEvent, AgentStep, Message, ModelUsed, Source, StepStatus } from '@/types'
import type { ApprovalEvent } from '@/components/approval/ApprovalCard'

export interface StreamingMessage {
  id: string
  role: 'assistant'
  content: string
  steps: AgentStep[]
  attachments: any[]
  sources: Source[]
  modelsUsed: ModelUsed[]
  pendingApprovals: ApprovalEvent[]
  scores?: Record<string, number>
  isStreaming: boolean
  finalMessageId?: string
}

export interface SelectedSources {
  datasources: string[] | null
  documents: string[] | null
}

interface ChatState {
  activeConversationId: string | null
  messages: Message[]
  streamingMessage: StreamingMessage | null
  abortController: AbortController | null
  showThinkingPanel: boolean
  /** Sources the user limited the agent to. null = everything they may use. */
  selectedSources: SelectedSources

  setSelectedSources: (sel: SelectedSources) => void
  setActiveConversation: (id: string | null) => void
  setMessages: (messages: Message[]) => void
  appendMessage: (message: Message) => void

  startStreaming: () => void
  applyEvent: (event: AgentEvent) => void
  finishStreaming: () => void
  abortStreaming: () => void
  setAbortController: (controller: AbortController) => void

  toggleThinkingPanel: () => void
  setApprovalStatus: (approvalId: string, status: string) => void
}

// Token-batching buffer. Tokens arrive 50–200 times per second from the
// LLM; flushing each through React.setState would re-render the whole
// chat view that many times. We instead coalesce tokens into a single
// per-frame flush via requestAnimationFrame, which caps renders at ~60Hz
// regardless of token rate. This is the single biggest perceived-speed
// improvement — the stream feels instant because the main thread stays
// free to actually paint.
let _tokenBuffer = ''
let _rafScheduled = false

const EMPTY_STREAMING: StreamingMessage = {
  id: 'streaming',
  role: 'assistant',
  content: '',
  steps: [],
  attachments: [],
  sources: [],
  modelsUsed: [],
  pendingApprovals: [],
  isStreaming: true,
}

export const useChatStore = create<ChatState>((set, get) => ({
  activeConversationId: null,
  messages: [],
  streamingMessage: null,
  abortController: null,
  showThinkingPanel: true,
  selectedSources: { datasources: null, documents: null },
  setSelectedSources: (sel) => set({ selectedSources: sel }),
  setApprovalStatus: (approvalId, status) => set({
    messages: get().messages.map((m) => m.approvals?.some((a: any) => a.approval_id === approvalId)
      ? { ...m, approvals: m.approvals!.map((a: any) => a.approval_id === approvalId ? { ...a, status } : a) }
      : m),
  }),

  setActiveConversation: (id) => set({ activeConversationId: id, messages: [] }),
  setMessages: (messages) => set({ messages }),
  appendMessage: (message) =>
    set((state) => ({ messages: [...state.messages, message] })),

  startStreaming: () => {
    // Clear any carried-over token buffer when a new stream starts.
    _tokenBuffer = ''
    _rafScheduled = false
    set({ streamingMessage: {
      ...EMPTY_STREAMING,
      steps: [],
      attachments: [],
      sources: [],
      modelsUsed: [],
      pendingApprovals: [],
    } })
  },

  applyEvent: (event) => {
    // Tokens are the hot path — batch them at ~60fps via rAF.
    // Everything else (steps, tool_calls, approvals) flows through the
    // normal set() path because those arrive at most a handful of times
    // per response and need to render immediately.
    if (event.type === 'token') {
      _tokenBuffer += (event as any).content ?? ''
      if (!_rafScheduled) {
        _rafScheduled = true
        const raf = typeof requestAnimationFrame !== 'undefined'
          ? requestAnimationFrame
          : (cb: () => void) => setTimeout(cb, 16)
        raf(() => {
          _rafScheduled = false
          if (!_tokenBuffer) return
          const chunk = _tokenBuffer
          _tokenBuffer = ''
          set((state) => {
            if (!state.streamingMessage) return {}
            return {
              streamingMessage: {
                ...state.streamingMessage,
                content: state.streamingMessage.content + chunk,
              },
            }
          })
        })
      }
      return
    }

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

      case 'sources':
        sm.sources = ((event as any).items ?? []) as Source[]
        break

      case 'models_used':
        sm.modelsUsed = ((event as any).items ?? []) as ModelUsed[]
        break

      case 'attachments': {
        // Charts and tables for this answer arrive before the text streams.
        const items = ((event as any).items ?? []) as any[]
        const kept = sm.attachments.filter((x: any) => x?.type === 'clarification')
        sm.attachments = [...items, ...kept]
        break
      }

      case 'clarification': {
        // The agent needs the user to say what a word means. Options are
        // real values from the data; the bubble renders them as buttons.
        const ev = event as any
        sm.attachments = [...sm.attachments, {
          type: 'clarification', resolved: false,
          term: ev.term, options: ev.options ?? [],
        }]
        break
      }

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
    // Flush any tokens still sitting in the rAF buffer so the final
    // message content is complete (the last batch of tokens may not
    // have been painted yet when the stream closes).
    const pending = _tokenBuffer
    _tokenBuffer = ''
    _rafScheduled = false
    const sm = get().streamingMessage
    if (!sm) return
    const finalContent = sm.content + pending
    const finalMessage: Message = {
      id: sm.finalMessageId ?? sm.id,
      conversation: get().activeConversationId ?? '',
      role: 'assistant',
      content: finalContent,
      steps: sm.steps,
      attachments: sm.attachments,
      sources: sm.sources,
      models_used: sm.modelsUsed,
      scores: sm.scores,
      approvals: sm.pendingApprovals,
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
