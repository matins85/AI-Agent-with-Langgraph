// ===== Agent streaming event types =====
export type AgentEventType =
  | 'open'
  | 'conversation'
  | 'step'
  | 'tool_call'
  | 'token'
  | 'approval_required'
  | 'clarification'
  | 'attachments'
  | 'complete'
  | 'error'
  | 'close'

export type StepStatus = 'running' | 'complete' | 'failed' | 'skipped'

export interface AgentStepEvent {
  type: 'step'
  node: string
  status: StepStatus
  summary?: string
  timestamp: number
  [key: string]: any
}

export interface ToolCallEvent {
  type: 'tool_call'
  tool: string
  input: any
  output?: any
  timestamp: number
}

export interface TokenEvent {
  type: 'token'
  content: string
  timestamp: number
}

export interface CompleteEvent {
  type: 'complete'
  message_id: string
  conversation_id: string
}

export interface ApprovalRequiredEvent {
  type: 'approval_required'
  approval_id: string
  action_type: 'insert' | 'update' | 'delete' | 'api_call'
  target: string
  planned_query: string
  affected_rows_preview: any[]
  estimated_affected_count: number
}

export type AgentEvent =
  | AgentStepEvent
  | ToolCallEvent
  | TokenEvent
  | CompleteEvent
  | ApprovalRequiredEvent
  | { type: 'open' | 'close' | 'error' | 'conversation' | 'sources' | 'models_used' | 'clarification' | 'attachments'; [key: string]: any }

// ===== Domain models =====
export interface User {
  id: number
  email: string
  username: string
  show_agent_thinking: boolean
  preferred_llm_model?: number | null
}

export interface Conversation {
  id: string
  title: string
  summary: string
  is_archived: boolean
  is_pinned: boolean
  message_count: number
  last_message_at?: string
  created_at: string
  updated_at: string
}

export interface DocumentSource {
  kind: 'document'
  document_id?: string
  chunk_id?: string
  title: string
  page_number?: number | null
  chunk_index?: number | null
  section?: string | null
  similarity: number
  excerpt: string
}

export interface DatabaseSource {
  kind: 'database'
  datasource_id?: string
  datasource_name: string
  query?: string | null
  operation?: string
  tables?: string[]
  rowcount?: number | null
  truncated?: boolean
}

export type Source = DocumentSource | DatabaseSource

export interface ModelUsed {
  role: string
  name: string
  model_id: string
  provider: string
}

export interface Message {
  id: string
  conversation: string
  role: 'user' | 'assistant' | 'system' | 'tool'
  content: string
  original_query?: string
  reformulated_query?: string
  scores?: Record<string, number>
  attachments?: any[]
  approvals?: any[]
  sources?: Source[]
  models_used?: ModelUsed[]
  rating?: number | null
  steps?: AgentStep[]
  created_at: string
}

export interface AgentStep {
  id: string
  node_name: string
  status: StepStatus
  summary: string
  details: Record<string, any>
  tool_name?: string
  tool_input?: any
  tool_output?: any
  started_at: string
  completed_at?: string
  duration_ms?: number
}

export interface DataSource {
  id: string
  name: string
  description: string
  type: string
  access_level: string
  host: string
  port?: number
  database_name: string
  is_active: boolean
  last_connection_status: string
  last_schema_sync?: string
  table_count: number
  created_at: string
}

export interface LLMModel {
  id: number
  name: string
  provider: 'ollama' | 'openai' | 'anthropic' | 'google' | 'custom'
  model_id: string
  role: string
  priority: number
  is_active: boolean
  last_health_status: string
  last_latency_ms?: number
}

/** A database dump uploaded to be restored into its own database. */
export type ImportStatus =
  | 'uploading' | 'queued' | 'detecting' | 'preparing' | 'restoring'
  | 'finishing' | 'ready' | 'failed' | 'cancelled'

export interface DatabaseImport {
  id: string
  name: string
  description: string
  original_filename: string
  size_bytes: number
  received_bytes: number
  status: ImportStatus
  status_label: string
  stage: string
  progress: number
  detected_format: string
  engine: string
  warnings: string[]
  warning_count: number
  error: string
  datasource: string | null
  datasource_name: string | null
  chunk_size: number
  created_at: string
  started_at: string | null
  finished_at: string | null
  updated_at: string
}
