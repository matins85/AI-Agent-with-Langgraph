import { useQuery } from '@tanstack/react-query'
import { Tag, Empty, Spin, Button } from 'antd'
import { ThunderboltOutlined } from '@ant-design/icons'
import { api } from '@/lib/api'
import type { LLMModel } from '@/types'

export function LLMModelsPage() {
  const { data = [], isLoading } = useQuery<LLMModel[]>({
    queryKey: ['llm-models'],
    queryFn: async () => {
      const r = await api.get('/llm-models/')
      return r.data?.results ?? r.data
    },
  })

  return (
    <div style={{ overflow: 'auto', height: '100%' }}>
      <div style={{ maxWidth: 920, margin: '0 auto', padding: '40px 32px' }}>
        <div style={{ marginBottom: 28 }}>
          <h1>Models</h1>
          <div style={{ marginTop: 6, color: 'var(--text-secondary)' }}>
            Ollama runs first by priority — cloud models pick up when local goes quiet or fails.
          </div>
        </div>

        {isLoading && <Spin />}

        {!isLoading && data.length === 0 && (
          <div className="box" style={{ padding: 40, textAlign: 'center' }}>
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={
                <div>
                  <div style={{ color: 'var(--text-secondary)', marginBottom: 8 }}>
                    No models registered yet.
                  </div>
                  <div style={{ fontSize: 12, color: 'var(--text-tertiary)' }}>
                    Add one via the Django admin at <code>/admin/llm_models/llmmodel/</code>.
                  </div>
                </div>
              }
            />
          </div>
        )}

        <div style={{ display: 'grid', gap: 12 }}>
          {data.map((m) => (
            <div key={m.id} className="box" style={{ padding: 16 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
                <div style={{
                  width: 32,
                  height: 32,
                  borderRadius: 'var(--radius-sm)',
                  background: 'var(--bg-muted)',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                }}>
                  <ThunderboltOutlined style={{ color: 'var(--text-secondary)' }} />
                </div>
                <div style={{ flex: 1 }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                    <span style={{ fontWeight: 500 }}>{m.name}</span>
                    <Tag style={{ borderRadius: 4, margin: 0, fontSize: 11 }}>{m.provider}</Tag>
                    <Tag style={{ borderRadius: 4, margin: 0, fontSize: 11 }}>{m.role}</Tag>
                    <HealthTag status={m.last_health_status} />
                  </div>
                  <div style={{
                    fontSize: 12,
                    color: 'var(--text-tertiary)',
                    marginTop: 4,
                    fontFamily: 'var(--font-mono)',
                  }}>
                    {m.model_id} · priority {m.priority}
                    {m.last_latency_ms != null && ` · ${m.last_latency_ms}ms`}
                  </div>
                </div>
              </div>
            </div>
          ))}
        </div>
      </div>
    </div>
  )
}

function HealthTag({ status }: { status: string }) {
  const common = { borderRadius: 4, margin: 0, fontSize: 11 }
  if (status === 'healthy') return <Tag color="success" style={common}>healthy</Tag>
  if (status.startsWith('error')) return <Tag color="error" style={common}>error</Tag>
  return <Tag style={common}>{status}</Tag>
}
