/**
 * Sources panel — renders under an assistant message to show the
 * evidence the agent used (document chunks and/or SQL queries).
 *
 * Collapsed by default; a single click expands to show per-source details
 * including the exact excerpt or SQL that was consulted.
 */
import { useState } from 'react'
import { Tag, Button, Tooltip } from 'antd'
import {
  FileTextOutlined, DatabaseOutlined,
  UpOutlined, DownOutlined, CopyOutlined, CheckOutlined,
} from '@ant-design/icons'
import type { Source, DocumentSource, DatabaseSource } from '@/types'

interface Props {
  sources: Source[]
}

export function SourcesPanel({ sources }: Props) {
  const [expanded, setExpanded] = useState(false)
  if (!sources || sources.length === 0) return null

  const docCount = sources.filter(s => s.kind === 'document').length
  const dbCount = sources.filter(s => s.kind === 'database').length

  // Compact summary line like: "3 documents · 1 query"
  const summary = [
    docCount > 0 && `${docCount} document${docCount === 1 ? '' : 's'}`,
    dbCount > 0 && `${dbCount} ${dbCount === 1 ? 'query' : 'queries'}`,
  ].filter(Boolean).join(' · ')

  return (
    <div className="sources-panel">
      <button
        type="button"
        className="sources-toggle"
        onClick={() => setExpanded(v => !v)}
        aria-expanded={expanded}
      >
        <span className="sources-toggle-label">Sources</span>
        <span className="sources-toggle-count">{summary}</span>
        {expanded ? <UpOutlined /> : <DownOutlined />}
      </button>

      {expanded && (
        <div className="sources-list">
          {sources.map((s, i) => (
            <SourceItem key={i} source={s} index={i + 1} />
          ))}
        </div>
      )}
    </div>
  )
}

function SourceItem({ source, index }: { source: Source; index: number }) {
  if (source.kind === 'document') return <DocumentItem src={source} index={index} />
  return <DatabaseItem src={source} index={index} />
}

function DocumentItem({ src, index }: { src: DocumentSource; index: number }) {
  // "p.3" or "chunk 2" — whichever the extractor gave us
  const locator =
    src.page_number != null ? `p.${src.page_number}`
    : src.chunk_index != null ? `chunk ${src.chunk_index}`
    : null

  const pct = Math.round((src.similarity ?? 0) * 100)

  return (
    <div className="source-item">
      <div className="source-item-head">
        <span className="source-index">{index}</span>
        <FileTextOutlined className="source-icon" />
        <span className="source-title" title={src.title}>{src.title}</span>
        {locator && <Tag className="source-chip">{locator}</Tag>}
        {src.section && <Tag className="source-chip">{src.section}</Tag>}
        {pct > 0 && (
          <Tooltip title={`Cosine similarity ${src.similarity.toFixed(3)}`}>
            <Tag className="source-chip source-chip-sim">{pct}% match</Tag>
          </Tooltip>
        )}
      </div>
      {src.excerpt && <blockquote className="source-excerpt">{src.excerpt}</blockquote>}
    </div>
  )
}

function DatabaseItem({ src, index }: { src: DatabaseSource; index: number }) {
  const [copied, setCopied] = useState(false)
  const onCopy = async () => {
    if (!src.query) return
    try {
      await navigator.clipboard.writeText(src.query)
      setCopied(true)
      setTimeout(() => setCopied(false), 1400)
    } catch { /* silent */ }
  }

  return (
    <div className="source-item">
      <div className="source-item-head">
        <span className="source-index">{index}</span>
        <DatabaseOutlined className="source-icon" />
        <span className="source-title">{src.datasource_name}</span>
        {src.operation && (
          <Tag className="source-chip">{src.operation.toUpperCase()}</Tag>
        )}
        {src.tables?.map(t => (
          <Tag key={t} className="source-chip">{t}</Tag>
        ))}
        {src.rowcount != null && (
          <span className="source-rowcount">
            {src.rowcount.toLocaleString()} row{src.rowcount === 1 ? '' : 's'}
            {src.truncated && ' (truncated)'}
          </span>
        )}
      </div>
      {src.query && (
        <div className="source-sql-wrap">
          <pre className="source-sql"><code>{src.query}</code></pre>
          <Tooltip title={copied ? 'Copied' : 'Copy SQL'}>
            <Button
              size="small"
              type="text"
              className="source-sql-copy"
              icon={copied ? <CheckOutlined /> : <CopyOutlined />}
              onClick={onCopy}
              aria-label="Copy SQL"
            />
          </Tooltip>
        </div>
      )}
    </div>
  )
}
