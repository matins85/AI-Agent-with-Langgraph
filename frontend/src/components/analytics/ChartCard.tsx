/**
 * Draws whatever chart the agent chose (the type comes from the backend,
 * which follows the user's request). One component, many forms.
 *
 * Design rules applied (dataviz method): validated categorical palette in
 * fixed order (never cycled — extra series fold into "Other"), one value
 * axis, thin marks with rounded data-ends, 2px surface gaps between fills,
 * recessive grid, legend only for 2+ series, hover tooltip on every form,
 * readable labels instead of raw column names. The data table beside the
 * chart is the accessible view.
 */
import { useMemo } from 'react'
import {
  ResponsiveContainer, Tooltip, Legend, CartesianGrid, XAxis, YAxis,
  BarChart, Bar, LineChart, Line, AreaChart, Area, PieChart, Pie, Cell,
  ScatterChart, Scatter, ZAxis, RadarChart, Radar, PolarGrid, PolarAngleAxis,
  PolarRadiusAxis, FunnelChart, Funnel, LabelList, Treemap,
} from 'recharts'
import { MapCard } from './MapCard'

export interface ChartSpec {
  type: string
  x: string
  y: string[]
  series?: string | null
  title?: string
  labels?: Record<string, string>
  top_n?: number | null
  note?: string
  data: Record<string, any>[]
  truncated?: boolean
  lat?: string
  lon?: string
  to_lat?: string | null
  to_lon?: string | null
  map_style?: string
  features?: any
}

// Validated categorical palette (light surface): passes lightness, chroma,
// adjacent colour-blind separation and normal-vision checks. Fixed order.
const SERIES = ['#257de0', '#f47230', '#00b894', '#f2a600', '#ee7fac', '#008a17', '#6a4ce2', '#ec4647']
const MAX_SERIES = SERIES.length
const OTHER = 'Other'

const AXIS_TICK = { fontSize: 11, fill: 'var(--text-secondary)' }
const TOOLTIP_STYLE = {
  background: 'var(--bg-surface)',
  border: '1px solid var(--border-hair)',
  borderRadius: 6,
  fontSize: 12,
  color: 'var(--text-primary)',
}

/** "some_field" / "someField" -> "Some field" when no label was supplied. */
function humanize(name: string): string {
  const words = name
    .replace(/([a-z0-9])([A-Z])/g, '$1 $2')
    .split(/[^A-Za-z0-9]+/)
    .filter(Boolean)
    .map((w) => w.toLowerCase())
  const text = words.join(' ')
  return text.charAt(0).toUpperCase() + text.slice(1)
}

function toNumber(v: any): number | null {
  if (v === null || v === undefined || v === '' || typeof v === 'boolean') return null
  const n = typeof v === 'number' ? v : Number(String(v).replace(/,/g, ''))
  return Number.isFinite(n) ? n : null
}

function formatNumber(n: any): string {
  const v = toNumber(n)
  if (v === null) return String(n ?? '')
  const abs = Math.abs(v)
  if (abs >= 1e9) return (v / 1e9).toFixed(1).replace(/\.0$/, '') + 'B'
  if (abs >= 1e6) return (v / 1e6).toFixed(1).replace(/\.0$/, '') + 'M'
  if (abs >= 1e4) return (v / 1e3).toFixed(1).replace(/\.0$/, '') + 'k'
  return Number.isInteger(v) ? v.toLocaleString() : v.toLocaleString(undefined, { maximumFractionDigits: 2 })
}

function shortLabel(v: any, max = 18): string {
  const s = String(v ?? '')
  return s.length > max ? s.slice(0, max - 1) + '…' : s
}

interface Prepared {
  rows: Record<string, any>[]
  keys: string[]          // value series drawn
  names: Record<string, string>
}

/** Coerce numbers, pivot a "series" column into one key per series,
 *  and fold extra categories / series into "Other" (never invent hues). */
function prepare(spec: ChartSpec): Prepared {
  const label = (c: string) => spec.labels?.[c] || humanize(c)
  const x = spec.x
  let rows: Record<string, any>[]
  let keys: string[]
  const names: Record<string, string> = {}

  if (spec.series && spec.y.length) {
    const val = spec.y[0]
    const totals = new Map<string, number>()
    for (const r of spec.data) {
      const k = String(r[spec.series] ?? '—')
      totals.set(k, (totals.get(k) ?? 0) + (toNumber(r[val]) ?? 0))
    }
    let seriesKeys = [...totals.keys()]
    let folded = new Set<string>()
    if (seriesKeys.length > MAX_SERIES) {
      const byTotal = [...seriesKeys].sort((a, b) => (totals.get(b)! - totals.get(a)!))
      const keep = new Set(byTotal.slice(0, MAX_SERIES - 1))
      folded = new Set(seriesKeys.filter((k) => !keep.has(k)))
      seriesKeys = seriesKeys.filter((k) => keep.has(k)).concat(OTHER)
    }
    const byX = new Map<string, Record<string, any>>()
    for (const r of spec.data) {
      const xv = String(r[x] ?? '—')
      const sk = folded.has(String(r[spec.series] ?? '—')) ? OTHER : String(r[spec.series] ?? '—')
      const row = byX.get(xv) ?? { [x]: r[x] }
      row[sk] = (row[sk] ?? 0) + (toNumber(r[val]) ?? 0)
      byX.set(xv, row)
    }
    rows = [...byX.values()]
    keys = seriesKeys
    keys.forEach((k) => (names[k] = k))
  } else {
    keys = spec.y.slice(0, MAX_SERIES)
    keys.forEach((k) => (names[k] = label(k)))
    rows = spec.data.map((r) => {
      const out: Record<string, any> = { [x]: r[x] }
      keys.forEach((k) => (out[k] = toNumber(r[k])))
      return out
    })
  }

  // Keep categories readable: top N by the first measure, the rest as Other.
  const topN = spec.top_n ?? (['pie', 'donut', 'funnel', 'treemap'].includes(spec.type) ? 8 : null)
  if (topN && rows.length > topN && keys.length) {
    const k0 = keys[0]
    const sorted = [...rows].sort((a, b) => (toNumber(b[k0]) ?? 0) - (toNumber(a[k0]) ?? 0))
    const head = sorted.slice(0, topN - 1)
    const rest = sorted.slice(topN - 1)
    const other: Record<string, any> = { [x]: OTHER }
    keys.forEach((k) => (other[k] = rest.reduce((s, r) => s + (toNumber(r[k]) ?? 0), 0)))
    rows = [...head, other]
  }
  return { rows, keys, names }
}

const legendText = (value: any) => (
  <span style={{ color: 'var(--text-secondary)' }}>{value}</span>
)

function TreemapTile(props: any) {
  const { x, y, width, height, name, fill } = props
  if (width <= 0 || height <= 0) return null
  const fits = width > 56 && height > 24
  return (
    <g>
      <rect x={x} y={y} width={width} height={height} fill={fill}
            stroke="var(--bg-surface)" strokeWidth={2} rx={4} />
      {fits && (
        <text x={x + 8} y={y + 18} fill="#191919" stroke="none" fontSize={12} fontWeight={600}>
          {shortLabel(name, Math.max(4, Math.floor(width / 8)))}
        </text>
      )}
    </g>
  )
}

export function ChartCard({ spec }: { spec: ChartSpec }) {
  if (spec.type === 'map') return <MapCard spec={spec} />
  return <PlotCard spec={spec} />
}

function PlotCard({ spec }: { spec: ChartSpec }) {
  const prepared = useMemo(() => prepare(spec), [spec])
  const { rows, keys, names } = prepared
  if (!rows.length || !keys.length) return null

  const xName = spec.labels?.[spec.x] || humanize(spec.x)
  const many = rows.length > 8
  const showLegend = keys.length >= 2
  const t = spec.type

  let chart: JSX.Element
  if (t === 'pie' || t === 'donut') {
    const k = keys[0]
    chart = (
      <PieChart>
        <Tooltip contentStyle={TOOLTIP_STYLE} formatter={(v: any) => formatNumber(v)} />
        <Legend wrapperStyle={{ fontSize: 12 }} formatter={legendText} />
        <Pie data={rows} dataKey={k} nameKey={spec.x} innerRadius={t === 'donut' ? '55%' : 0}
             outerRadius="80%" stroke="var(--bg-surface)" strokeWidth={2} isAnimationActive={false}
             labelLine={rows.length <= 6 ? { stroke: 'var(--border-strong)' } : false}
             label={rows.length <= 6 ? (e: any) => (
               <text x={e.x} y={e.y} fill="var(--text-secondary)" fontSize={11}
                     textAnchor={e.x > e.cx ? 'start' : 'end'} dominantBaseline="central">
                 {shortLabel(e[spec.x], 16)}
               </text>
             ) : false}>
          {rows.map((_, i) => <Cell key={i} fill={SERIES[i % MAX_SERIES]} />)}
        </Pie>
      </PieChart>
    )
  } else if (t === 'scatter') {
    const yk = keys[0]
    chart = (
      <ScatterChart margin={{ top: 10, right: 20, bottom: 28, left: 8 }}>
        <CartesianGrid stroke="var(--border-hair)" strokeDasharray="3 3" />
        <XAxis dataKey={spec.x} name={xName} type="number" tick={AXIS_TICK} tickFormatter={formatNumber}
               label={{ value: xName, position: 'insideBottom', offset: -16, fontSize: 11, fill: 'var(--text-secondary)' }} />
        <YAxis dataKey={yk} name={names[yk]} tick={AXIS_TICK} tickFormatter={formatNumber} />
        <ZAxis range={[64, 64]} />
        <Tooltip contentStyle={TOOLTIP_STYLE} formatter={(v: any) => formatNumber(v)} />
        <Scatter data={rows.map((r) => ({ ...r, [spec.x]: toNumber(r[spec.x]) }))}
                 fill={SERIES[0]} stroke="var(--bg-surface)" strokeWidth={2} isAnimationActive={false} />
      </ScatterChart>
    )
  } else if (t === 'radar') {
    chart = (
      <RadarChart data={rows} outerRadius="75%">
        <PolarGrid stroke="var(--border-hair)" />
        <PolarAngleAxis dataKey={spec.x} tick={AXIS_TICK} tickFormatter={(v) => shortLabel(v, 14)} />
        <PolarRadiusAxis tick={AXIS_TICK} tickFormatter={formatNumber} />
        <Tooltip contentStyle={TOOLTIP_STYLE} formatter={(v: any) => formatNumber(v)} />
        {showLegend && <Legend wrapperStyle={{ fontSize: 12 }} formatter={legendText} />}
        {keys.map((k, i) => (
          <Radar key={k} name={names[k]} dataKey={k} stroke={SERIES[i]} fill={SERIES[i]}
                 fillOpacity={0.15} strokeWidth={2} isAnimationActive={false} />
        ))}
      </RadarChart>
    )
  } else if (t === 'funnel') {
    const k = keys[0]
    chart = (
      <FunnelChart>
        <Tooltip contentStyle={TOOLTIP_STYLE} formatter={(v: any) => formatNumber(v)} />
        <Funnel dataKey={k} nameKey={spec.x} data={rows} stroke="var(--bg-surface)" strokeWidth={2}
                isAnimationActive={false}>
          {rows.map((_, i) => <Cell key={i} fill={SERIES[i % MAX_SERIES]} />)}
          <LabelList position="right" dataKey={spec.x} fill="var(--text-primary)" stroke="none" fontSize={11} />
        </Funnel>
      </FunnelChart>
    )
  } else if (t === 'treemap') {
    const k = keys[0]
    chart = (
      <Treemap data={rows.map((r, i) => ({ name: String(r[spec.x]), size: toNumber(r[k]) ?? 0, fill: SERIES[i % MAX_SERIES] }))}
               dataKey="size" nameKey="name" stroke="var(--bg-surface)" isAnimationActive={false}
               content={<TreemapTile />}>
        <Tooltip contentStyle={TOOLTIP_STYLE} formatter={(v: any) => formatNumber(v)} />
      </Treemap>
    )
  } else if (t === 'line' || t === 'area' || t === 'stacked_area') {
    const Chart: any = t === 'line' ? LineChart : AreaChart
    chart = (
      <Chart data={rows} margin={{ top: 10, right: 20, bottom: many ? 40 : 24, left: 8 }}>
        <CartesianGrid stroke="var(--border-hair)" strokeDasharray="3 3" vertical={false} />
        <XAxis dataKey={spec.x} tick={AXIS_TICK} tickFormatter={(v) => shortLabel(v, 12)}
               angle={many ? -35 : 0} textAnchor={many ? 'end' : 'middle'} interval="preserveStartEnd" />
        <YAxis tick={AXIS_TICK} tickFormatter={formatNumber} />
        <Tooltip contentStyle={TOOLTIP_STYLE} formatter={(v: any) => formatNumber(v)} cursor={{ stroke: 'var(--border-strong)' }} />
        {showLegend && <Legend wrapperStyle={{ fontSize: 12 }} formatter={legendText} />}
        {keys.map((k, i) =>
          t === 'line' ? (
            <Line key={k} name={names[k]} dataKey={k} type="monotone" stroke={SERIES[i]} strokeWidth={2}
                  dot={rows.length <= 30 ? { r: 4, strokeWidth: 2, stroke: 'var(--bg-surface)' } : false}
                  isAnimationActive={false} />
          ) : (
            <Area key={k} name={names[k]} dataKey={k} type="monotone" stroke={SERIES[i]} fill={SERIES[i]}
                  fillOpacity={t === 'stacked_area' ? 0.35 : keys.length > 1 ? 0.06 : 0.2} strokeWidth={2}
                  stackId={t === 'stacked_area' ? 's' : undefined}
                  isAnimationActive={false} />
          ),
        )}
      </Chart>
    )
  } else {
    // bar, horizontal_bar, stacked_bar (and anything unrecognised)
    const horizontal = t === 'horizontal_bar'
    const stacked = t === 'stacked_bar'
    chart = (
      <BarChart data={rows} layout={horizontal ? 'vertical' : 'horizontal'} barCategoryGap="20%"
                margin={{ top: 10, right: 20, bottom: !horizontal && many ? 40 : 24, left: horizontal ? 8 : 0 }}>
        <CartesianGrid stroke="var(--border-hair)" strokeDasharray="3 3"
                       vertical={horizontal} horizontal={!horizontal} />
        {horizontal ? (
          <>
            <XAxis type="number" tick={AXIS_TICK} tickFormatter={formatNumber} />
            <YAxis type="category" dataKey={spec.x} tick={AXIS_TICK} width={130}
                   tickFormatter={(v) => shortLabel(v, 20)} />
          </>
        ) : (
          <>
            <XAxis dataKey={spec.x} tick={AXIS_TICK} tickFormatter={(v) => shortLabel(v, 12)}
                   angle={many ? -35 : 0} textAnchor={many ? 'end' : 'middle'} interval={0} />
            <YAxis tick={AXIS_TICK} tickFormatter={formatNumber} />
          </>
        )}
        <Tooltip contentStyle={TOOLTIP_STYLE} formatter={(v: any) => formatNumber(v)}
                 cursor={{ fill: 'var(--bg-sunken)' }} />
        {showLegend && <Legend wrapperStyle={{ fontSize: 12 }} formatter={legendText} />}
        {keys.map((k, i) => (
          <Bar key={k} name={names[k]} dataKey={k} fill={SERIES[i]} stackId={stacked ? 's' : undefined}
               stroke="var(--bg-surface)" strokeWidth={stacked ? 2 : 0}
               radius={stacked ? (i === keys.length - 1 ? (horizontal ? [0, 4, 4, 0] : [4, 4, 0, 0]) : 0)
                               : (horizontal ? [0, 4, 4, 0] : [4, 4, 0, 0])}
               isAnimationActive={false} />
        ))}
      </BarChart>
    )
  }

  const height = t === 'horizontal_bar' ? Math.max(240, rows.length * 30 + 40) : 300

  return (
    <figure className="box chart-card" style={{ padding: 14, margin: 0 }}>
      {spec.title && <figcaption className="chart-title">{spec.title}</figcaption>}
      <div role="img" aria-label={spec.title || `${t.replace('_', ' ')} chart`}>
        <ResponsiveContainer width="100%" height={height}>
          {chart}
        </ResponsiveContainer>
      </div>
      {(spec.note || spec.truncated) && (
        <p className="chart-note">
          {spec.note}
          {spec.truncated ? ' Showing the first 1,000 rows.' : ''}
        </p>
      )}
    </figure>
  )
}
