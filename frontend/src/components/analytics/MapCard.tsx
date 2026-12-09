/**
 * Maps in every common style, chosen by the agent and checked on the server:
 *   points     dots at latitude/longitude (size = a number, colour = a group)
 *   cluster    the same, grouped when zoomed out (for thousands of points)
 *   heatmap    density of points (optionally weighted)
 *   flows      lines from one place to another (width = a number)
 *   shapes     polygons / lines / points from geometry in the data
 *   choropleth areas shaded by a number (sequential blue, 5 steps + no data)
 * Colours: validated categorical palette in fixed order for groups; the
 * one-hue blue ramp for amounts. Tiles fall back between providers.
 */
import { useEffect, useMemo, useRef, useState } from 'react'
import { MapContainer, TileLayer, CircleMarker, Tooltip, Polyline, GeoJSON, useMap } from 'react-leaflet'
import L from 'leaflet'
import 'leaflet.markercluster'
import 'leaflet.markercluster/dist/MarkerCluster.css'
import 'leaflet.markercluster/dist/MarkerCluster.Default.css'
import 'leaflet.heat'
import 'leaflet/dist/leaflet.css'
import type { ChartSpec } from './ChartCard'

const SERIES = ['#257de0', '#f47230', '#00b894', '#f2a600', '#ee7fac', '#008a17', '#6a4ce2', '#ec4647']
const OTHER = 'Other'
// Map backgrounds, tried in order: a custom one from VITE_MAP_TILE_URL (if
// set), OpenStreetMap, then CARTO's light basemap. If one fails to load we
// move to the next; if none load, the user is told instead of a blank map.
const OSM_ATTR = '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
const PROVIDERS = [
  ...((import.meta.env.VITE_MAP_TILE_URL as string | undefined)
    ? [{ url: import.meta.env.VITE_MAP_TILE_URL as string,
         attribution: (import.meta.env.VITE_MAP_TILE_ATTRIBUTION as string | undefined) || OSM_ATTR }]
    : []),
  { url: 'https://tile.openstreetmap.org/{z}/{x}/{y}.png', attribution: OSM_ATTR },
  { url: 'https://{s}.basemaps.cartocdn.com/light_all/{z}/{x}/{y}{r}.png',
    attribution: OSM_ATTR + ' &copy; <a href="https://carto.com/attributions">CARTO</a>' },
]
const FAILS_BEFORE_SWITCH = 4

/** Tile layer that falls back to the next provider when tiles won't load. */
function FallbackTiles({ onAllFailed }: { onAllFailed: () => void }) {
  const [idx, setIdx] = useState(0)
  const fails = useRef(0)
  const loaded = useRef(false)
  const p = PROVIDERS[idx]
  return (
    <TileLayer
      key={p.url}
      url={p.url}
      attribution={p.attribution}
      eventHandlers={{
        tileload: () => { loaded.current = true },
        tileerror: () => {
          if (loaded.current) return            // a few missing tiles is normal
          fails.current += 1
          if (fails.current >= FAILS_BEFORE_SWITCH) {
            fails.current = 0
            if (idx + 1 < PROVIDERS.length) setIdx(idx + 1)
            else onAllFailed()
          }
        },
      }}
    />
  )
}

// One-hue blue ramp (light -> dark) for amounts; grey = no data.
const RAMP = ['#cce3fd', '#84b9f3', '#338ced', '#1b64be', '#0e3d7e']
const NO_DATA = '#e3e1db'

function num(v: any): number | null {
  if (v === null || v === undefined || v === '') return null
  const n = typeof v === 'number' ? v : Number(String(v).replace(/,/g, ''))
  return Number.isFinite(n) ? n : null
}

function humanize(name: string): string {
  const t = name.replace(/([a-z0-9])([A-Z])/g, '$1 $2').split(/[^A-Za-z0-9]+/).filter(Boolean).join(' ').toLowerCase()
  return t.charAt(0).toUpperCase() + t.slice(1)
}

function fmt(v: number): string {
  const a = Math.abs(v)
  if (a >= 1e6) return (v / 1e6).toFixed(1).replace(/\.0$/, '') + 'M'
  if (a >= 1e4) return (v / 1e3).toFixed(1).replace(/\.0$/, '') + 'k'
  return Number.isInteger(v) ? v.toLocaleString() : v.toLocaleString(undefined, { maximumFractionDigits: 2 })
}

/** Category colours: biggest groups first, 8 max, the rest "Other". */
function groupColours(values: string[]) {
  const counts = new Map<string, number>()
  values.forEach((g) => counts.set(g, (counts.get(g) ?? 0) + 1))
  const ordered = [...counts.keys()].sort((a, b) => counts.get(b)! - counts.get(a)!)
  const kept = ordered.length > SERIES.length ? ordered.slice(0, SERIES.length - 1) : ordered
  const legend = ordered.length > SERIES.length ? [...kept, OTHER] : kept
  const colour = (g: string) => SERIES[Math.max(0, legend.indexOf(kept.includes(g) ? g : OTHER))]
  return { colour, legend, rank: (g: string) => (kept.includes(g) ? kept.indexOf(g) : kept.length) }
}

/** Quantile steps for shading amounts (up to 5, no empty duplicates). */
function steps(values: number[]) {
  const v = [...values].sort((a, b) => a - b)
  if (!v.length) return { breaks: [] as number[], colour: (_: number | null) => NO_DATA }
  const q = (p: number) => v[Math.min(v.length - 1, Math.floor(p * (v.length - 1)))]
  const breaks = [...new Set([q(0.2), q(0.4), q(0.6), q(0.8)])].filter((b) => b < v[v.length - 1])
  const colour = (x: number | null) => {
    if (x === null) return NO_DATA
    let i = 0
    while (i < breaks.length && x > breaks[i]) i++
    return RAMP[Math.round((i / Math.max(1, breaks.length)) * (RAMP.length - 1))]
  }
  return { breaks, colour, min: v[0], max: v[v.length - 1] }
}

function ClusterLayer({ points }: { points: { la: number; lo: number; colour: string; radius: number; tip: string }[] }) {
  const map = useMap()
  useEffect(() => {
    // Neutral cluster bubbles sized by count: colour stays reserved for groups.
    const group = (L as any).markerClusterGroup({
      chunkedLoading: true, showCoverageOnHover: false, maxClusterRadius: 50,
      iconCreateFunction: (cluster: any) => {
        const n = cluster.getChildCount()
        const size = n < 10 ? 28 : n < 100 ? 34 : n < 1000 ? 42 : 50
        return L.divIcon({
          html: `<span>${n.toLocaleString()}</span>`,
          className: 'map-cluster',
          iconSize: L.point(size, size),
        })
      },
    })
    points.forEach((p) => {
      group.addLayer(L.circleMarker([p.la, p.lo], { radius: p.radius, color: '#ffffff', weight: 1.5,
        fillColor: p.colour, fillOpacity: 0.85 }).bindTooltip(p.tip))
    })
    map.addLayer(group)
    return () => { map.removeLayer(group) }
  }, [map, points])
  return null
}

function HeatLayer({ points }: { points: [number, number, number][] }) {
  const map = useMap()
  useEffect(() => {
    const layer = (L as any).heatLayer(points, {
      radius: 18, blur: 15, maxZoom: 12, minOpacity: 0.35,
      gradient: { 0.2: RAMP[0], 0.4: RAMP[1], 0.6: RAMP[2], 0.8: RAMP[3], 1.0: RAMP[4] },
    })
    map.addLayer(layer)
    return () => { map.removeLayer(layer) }
  }, [map, points])
  return null
}

function tipHtml(lines: (string | null | undefined)[]) {
  return lines.filter(Boolean).map((l, i) => (i === 0 ? `<strong>${l}</strong>` : l)).join('<br/>')
}

export function MapCard({ spec }: { spec: ChartSpec }) {
  const [noTiles, setNoTiles] = useState(false)
  const style = (spec.map_style as string) || 'points'
  const lat = spec.lat as string
  const lon = spec.lon as string
  const valueKey = spec.y?.[0]
  const group = spec.series || null
  const label = (c: string) => spec.labels?.[c] || humanize(c)
  const valueName = valueKey ? label(valueKey) : ''

  const model = useMemo(() => {
    // ---- shapes / choropleth: features from the server
    if (style === 'shapes' || style === 'choropleth') {
      const fc = (spec.features ?? { type: 'FeatureCollection', features: [] }) as any
      const vals = fc.features.map((f: any) => num(f.properties?.value)).filter((v: any) => v !== null) as number[]
      const st = steps(vals)
      const groups = groupColours(fc.features.map((f: any) => String(f.properties?.group ?? '—')))
      const useGroups = style === 'shapes' && fc.features.some((f: any) => f.properties?.group)
      const useValues = style === 'choropleth' || (!useGroups && vals.length > 0)
      const fillOf = (f: any) => useGroups ? groups.colour(String(f.properties?.group ?? '—'))
        : useValues ? st.colour(num(f.properties?.value)) : SERIES[0]
      let bounds: [number, number][] = []
      try {
        const b = L.geoJSON(fc).getBounds()
        if (b.isValid()) bounds = [[b.getSouth(), b.getWest()], [b.getNorth(), b.getEast()]]
      } catch { /* empty */ }
      return { kind: 'features' as const, fc, st, groups, useGroups, useValues, fillOf, bounds, count: fc.features.length }
    }
    // ---- point styles
    const pts = spec.data
      .map((r) => ({ r, la: num(r[lat]), lo: num(r[lon]) }))
      .filter((p) => p.la !== null && p.lo !== null) as { r: any; la: number; lo: number }[]
    const groups = groupColours(group ? pts.map((p) => String(p.r[group] ?? '—')) : [])
    if (group) pts.sort((a, b) => groups.rank(String(a.r[group] ?? '—')) - groups.rank(String(b.r[group] ?? '—')))
    const vals = valueKey ? pts.map((p) => Math.abs(num(p.r[valueKey]) ?? 0)) : []
    const max = vals.length ? Math.max(...vals, 1e-9) : 1
    const colourOf = (r: any) => (group ? groups.colour(String(r[group] ?? '—')) : SERIES[0])
    const radiusOf = (r: any) => (valueKey ? 3 + 6 * Math.sqrt(Math.abs(num(r[valueKey]) ?? 0) / max) : 4)
    const widthOf = (r: any) => (valueKey ? 1.5 + 4.5 * (Math.abs(num(r[valueKey]) ?? 0) / max) : 2)
    const tipOf = (r: any) => tipHtml([
      spec.x ? String(r[spec.x] ?? '') : null,
      group ? `${label(group)}: ${r[group] ?? '—'}` : null,
      valueKey ? `${valueName}: ${r[valueKey] ?? '—'}` : null,
    ])
    const bounds: [number, number][] = pts.map((p) => [p.la, p.lo])
    if (style === 'flows' && spec.to_lat && spec.to_lon) {
      pts.forEach((p) => {
        const a = num(p.r[spec.to_lat as string]), b = num(p.r[spec.to_lon as string])
        if (a !== null && b !== null) bounds.push([a, b])
      })
    }
    return { kind: 'points' as const, pts, groups, colourOf, radiusOf, widthOf, tipOf, bounds, count: pts.length, max }
  }, [spec, style, lat, lon, group, valueKey])

  if (!model.count || !model.bounds.length) return null
  const bounds = model.bounds

  const layer = (() => {
    if (model.kind === 'features') {
      return (
        <GeoJSON
          key={`${style}-${model.count}-${spec.title}`}
          data={model.fc}
          style={(f: any) => ({
            color: '#ffffff', weight: 1.5, fillColor: model.fillOf(f),
            fillOpacity: 0.8, opacity: 1,
            ...(f?.geometry?.type?.includes('LineString') ? { color: model.fillOf(f), weight: 3 } : {}),
          })}
          pointToLayer={(f: any, latlng) => L.circleMarker(latlng, { radius: 6, color: '#ffffff', weight: 1.5,
            fillColor: model.fillOf(f), fillOpacity: 0.85 })}
          onEachFeature={(f: any, l) => l.bindTooltip(tipHtml([
            f.properties?.label,
            f.properties?.group ? `${spec.series ? label(spec.series) : 'Group'}: ${f.properties.group}` : null,
            f.properties?.value !== null && f.properties?.value !== undefined
              ? `${valueName || 'Value'}: ${fmt(Number(f.properties.value))}` : null,
          ]), { sticky: true })}
        />
      )
    }
    const m = model
    if (style === 'heatmap') {
      return <HeatLayer points={m.pts.map((p) => [p.la, p.lo, valueKey ? Math.max(0.05, Math.abs(num(p.r[valueKey]) ?? 0) / m.max) : 0.6])} />
    }
    if (style === 'cluster') {
      return <ClusterLayer points={m.pts.map((p) => ({ la: p.la, lo: p.lo, colour: m.colourOf(p.r),
        radius: m.radiusOf(p.r), tip: m.tipOf(p.r) }))} />
    }
    if (style === 'flows') {
      const tl = spec.to_lat as string, tn = spec.to_lon as string
      return (
        <>
          {m.pts.map((p, i) => {
            const a = num(p.r[tl]), b = num(p.r[tn])
            if (a === null || b === null) return null
            return (
              <Polyline key={i} positions={[[p.la, p.lo], [a, b]]}
                        pathOptions={{ color: m.colourOf(p.r), weight: m.widthOf(p.r), opacity: 0.75 }}>
                <Tooltip sticky><span dangerouslySetInnerHTML={{ __html: m.tipOf(p.r) }} /></Tooltip>
              </Polyline>
            )
          })}
          {m.pts.map((p, i) => (
            <CircleMarker key={`o${i}`} center={[p.la, p.lo]} radius={3}
                          pathOptions={{ color: '#ffffff', weight: 1, fillColor: m.colourOf(p.r), fillOpacity: 1 }} />
          ))}
        </>
      )
    }
    return (
      <>
        {m.pts.map((p, i) => (
          <CircleMarker key={i} center={[p.la, p.lo]} radius={m.radiusOf(p.r)}
                        pathOptions={{ color: '#ffffff', weight: 1.5, fillColor: m.colourOf(p.r), fillOpacity: 0.8 }}>
            <Tooltip><span dangerouslySetInnerHTML={{ __html: m.tipOf(p.r) }} /></Tooltip>
          </CircleMarker>
        ))}
      </>
    )
  })()

  // Legend: groups (categories), steps (amounts), or the heat scale.
  let legend: JSX.Element | null = null
  if (model.kind === 'features' && model.useValues && !model.useGroups && model.st.breaks !== undefined) {
    const st = model.st as any
    const edges = [st.min, ...st.breaks, st.max]
    legend = (
      <div className="map-legend" aria-label={`${valueName} scale`}>
        {valueName && <span className="map-legend-title">{valueName}</span>}
        {edges.slice(0, -1).map((e: number, i: number) => (
          <span key={i} className="map-legend-item">
            <span className="map-legend-swatch square" style={{ background: st.colour(edges[i + 1]) }} />
            {fmt(e)}–{fmt(edges[i + 1])}
          </span>
        ))}
        <span className="map-legend-item">
          <span className="map-legend-swatch square" style={{ background: NO_DATA }} />no data
        </span>
      </div>
    )
  } else if (style === 'heatmap') {
    legend = (
      <div className="map-legend">
        <span className="map-legend-title">{valueName ? `Weighted by ${valueName.toLowerCase()}` : 'Density'}</span>
        <span className="heat-scale">low<span className="heat-bar" style={{ background: `linear-gradient(90deg, ${RAMP.join(',')})` }} />high</span>
      </div>
    )
  } else if (model.groups.legend.length > 1 && (group || (model.kind === 'features' && model.useGroups))) {
    legend = (
      <div className="map-legend">
        {model.groups.legend.map((g, i) => (
          <span key={g} className="map-legend-item">
            <span className="map-legend-swatch" style={{ background: SERIES[i] }} />{g}
          </span>
        ))}
      </div>
    )
  }

  const unit = model.kind === 'features' ? 'area' : style === 'flows' ? 'route' : 'location'
  return (
    <figure className="box chart-card" style={{ padding: 14, margin: 0 }}>
      {spec.title && <figcaption className="chart-title">{spec.title}</figcaption>}
      <div className="map-frame" role="img" aria-label={spec.title || `${style} map`}>
        <MapContainer
          {...(bounds.length > 1
            ? { bounds: bounds as any, boundsOptions: { padding: [24, 24], maxZoom: 14 } }
            : { center: bounds[0], zoom: 12 })}
          zoomSnap={0.25} preferCanvas scrollWheelZoom={false} style={{ height: 400, width: '100%' }}>
          <FallbackTiles onAllFailed={() => setNoTiles(true)} />
          {layer}
        </MapContainer>
      </div>
      {noTiles && (
        <p className="chart-note" role="status">
          The map background couldn't be loaded (no internet access to map tiles from this
          browser), so the data is shown on a plain background.
        </p>
      )}
      {legend}
      <p className="chart-note">
        {model.count.toLocaleString()} {unit}{model.count === 1 ? '' : 's'}
        {model.kind === 'points' && valueKey && style === 'points' ? ` · dot size shows ${valueName.toLowerCase()}` : ''}
        {model.kind === 'points' && valueKey && style === 'flows' ? ` · line width shows ${valueName.toLowerCase()}` : ''}
        {spec.truncated ? ' · showing the first part of the data' : ''}
        {spec.note ? ` · ${spec.note}` : ''}
      </p>
    </figure>
  )
}
