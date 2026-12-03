/**
 * Server-Sent Events helper.
 *
 * We can't use the native EventSource because it only supports GET requests
 * and can't send Authorization headers. Instead we POST with fetch() and
 * parse the SSE stream manually from the response body.
 */
import { API_BASE_URL } from './api'
import { useAuthStore } from '@/stores/authStore'
import type { AgentEvent } from '@/types'

export interface StreamChatPayload {
  conversation_id?: string | null
  message: string
  /** null/omitted lists = all sources the user may use; [] = none. */
  sources?: { datasources: string[] | null; documents: string[] | null }
}

export interface StreamOptions {
  signal?: AbortSignal
  onEvent: (event: AgentEvent) => void
  onError?: (error: Error) => void
  onComplete?: () => void
}

/**
 * Open an SSE stream to /agents/chat/stream and dispatch each parsed event.
 * Returns a cleanup function that aborts the request.
 */
export async function streamChat(
  payload: StreamChatPayload,
  { signal, onEvent, onError, onComplete }: StreamOptions
) {
  const token = useAuthStore.getState().accessToken

  try {
    const response = await fetch(`${API_BASE_URL}/agents/chat/stream`, {
      method: 'POST',
      signal,
      headers: {
        'Content-Type': 'application/json',
        Authorization: token ? `Bearer ${token}` : '',
      },
      body: JSON.stringify(payload),
    })

    if (!response.ok || !response.body) {
      throw new Error(`Stream failed: HTTP ${response.status}`)
    }

    const reader = response.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''

    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })

      // Split on the SSE record delimiter (\n\n)
      const records = buffer.split('\n\n')
      buffer = records.pop() ?? ''

      for (const record of records) {
        if (!record.trim()) continue
        const parsed = parseSseRecord(record)
        if (parsed) onEvent(parsed)
      }
    }
    onComplete?.()
  } catch (err) {
    if ((err as any)?.name !== 'AbortError') {
      onError?.(err as Error)
    }
  }
}

function parseSseRecord(record: string): AgentEvent | null {
  let eventName: string | null = null
  const dataLines: string[] = []

  for (const line of record.split('\n')) {
    if (line.startsWith('event:')) eventName = line.slice(6).trim()
    else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim())
  }

  if (!dataLines.length) return null
  try {
    const data = JSON.parse(dataLines.join('\n'))
    return { type: (data.type ?? eventName ?? 'unknown'), ...data } as AgentEvent
  } catch {
    return null
  }
}
