/**
 * Lets the user limit which databases and documents the agent may use.
 * "All" (the default) sends null, meaning every source the user may use.
 * Spreadsheet uploads live in the data list (they become tables), so only
 * text documents appear under Documents.
 */
import { useMemo } from 'react'
import { Popover, Checkbox } from 'antd'
import { DownOutlined } from '@ant-design/icons'
import { useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { useChatStore } from '@/stores/chatStore'

interface Item { id: string; name: string }

const TABLE_FILE = /\.(xlsx|xlsm|xls|csv|tsv|parquet)$/i

function useSources() {
  const ds = useQuery<Item[]>({
    queryKey: ['datasources', 'picker'],
    queryFn: async () => {
      const r = await api.get('/datasources/')
      const list = (r.data?.results ?? r.data ?? []) as any[]
      return list.filter((d) => d.is_active !== false).map((d) => ({ id: String(d.id), name: d.name }))
    },
    staleTime: 60_000,
  })
  const docs = useQuery<Item[]>({
    queryKey: ['documents', 'picker'],
    queryFn: async () => {
      const r = await api.get('/documents/')
      const list = (r.data?.results ?? r.data ?? []) as any[]
      return list
        .filter((d) => d.status === 'ready' && !TABLE_FILE.test(d.title ?? ''))
        .map((d) => ({ id: String(d.id), name: d.title }))
    },
    staleTime: 60_000,
  })
  return { datasources: ds.data ?? [], documents: docs.data ?? [] }
}

function Section({ title, items, selected, onChange }: {
  title: string
  items: Item[]
  selected: string[] | null
  onChange: (next: string[] | null) => void
}) {
  if (!items.length) return null
  const chosen = selected ?? items.map((i) => i.id)
  const all = selected === null
  return (
    <div className="source-section">
      <div className="source-section-head">
        <span>{title}</span>
        <Checkbox
          checked={all}
          indeterminate={!all && chosen.length > 0}
          onChange={(e) => onChange(e.target.checked ? null : [])}
        >
          All
        </Checkbox>
      </div>
      <div className="source-section-list">
        {items.map((it) => (
          <Checkbox
            key={it.id}
            checked={chosen.includes(it.id)}
            onChange={(e) => {
              const next = e.target.checked
                ? [...chosen, it.id]
                : chosen.filter((x) => x !== it.id)
              onChange(next.length === items.length ? null : next)
            }}
          >
            {it.name}
          </Checkbox>
        ))}
      </div>
    </div>
  )
}

export function SourcePicker() {
  const { datasources, documents } = useSources()
  const sel = useChatStore((s) => s.selectedSources)
  const setSel = useChatStore((s) => s.setSelectedSources)

  const label = useMemo(() => {
    if (sel.datasources === null && sel.documents === null) return 'All sources'
    const n = (sel.datasources ?? datasources.map((d) => d.id)).length
      + (sel.documents ?? documents.map((d) => d.id)).length
    return n === 0 ? 'No sources' : `${n} source${n === 1 ? '' : 's'}`
  }, [sel, datasources, documents])

  if (!datasources.length && !documents.length) return null

  return (
    <Popover
      trigger="click"
      placement="topLeft"
      content={
        <div className="source-picker">
          <Section title="Data" items={datasources} selected={sel.datasources}
                   onChange={(v) => setSel({ ...sel, datasources: v })} />
          <Section title="Documents" items={documents} selected={sel.documents}
                   onChange={(v) => setSel({ ...sel, documents: v })} />
        </div>
      }
    >
      <button type="button" className="source-picker-trigger" aria-label="Choose sources">
        {label} <DownOutlined style={{ fontSize: 9 }} />
      </button>
    </Popover>
  )
}
