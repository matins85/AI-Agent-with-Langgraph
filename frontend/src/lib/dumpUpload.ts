/**
 * Uploading a database dump in pieces, so very large files work and an
 * interrupted upload can carry on where it stopped.
 *
 * Each piece is sent with its SHA-256 checksum; the server rejects a damaged
 * piece and it is sent again. A dropped connection is retried with growing
 * pauses. Choosing the same file again (same name, size and date) resumes
 * the earlier upload from the server's position.
 */
import { api } from './api'
import type { DatabaseImport } from '@/types'

export interface UploadProgress {
  sent: number
  total: number
  bytesPerSecond: number
}

export class UploadAborted extends Error {
  constructor() { super('Upload paused') }
}

export function fingerprintOf(file: File): string {
  return `${file.name}|${file.size}|${file.lastModified}`
}

async function sha256Hex(buf: ArrayBuffer): Promise<string | null> {
  // crypto.subtle only exists on https:// or localhost. Elsewhere the
  // server still checks the piece's length and position.
  if (!globalThis.crypto?.subtle) return null
  const digest = await crypto.subtle.digest('SHA-256', buf)
  return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, '0')).join('')
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))

export async function startOrResume(
  file: File, name: string, description: string,
): Promise<DatabaseImport> {
  const { data } = await api.post<DatabaseImport>('/datasources/imports/', {
    filename: file.name,
    size: file.size,
    fingerprint: fingerprintOf(file),
    name,
    description,
  })
  return data
}

/** Send the rest of the file, then ask the server to start the restore. */
export async function sendFile(
  imp: DatabaseImport,
  file: File,
  onProgress: (p: UploadProgress) => void,
  signal: AbortSignal,
): Promise<DatabaseImport> {
  const chunk = imp.chunk_size || 8 * 1024 * 1024
  let offset = imp.received_bytes
  let failures = 0
  const window: { t: number; bytes: number }[] = []

  while (offset < file.size) {
    if (signal.aborted) throw new UploadAborted()
    const end = Math.min(offset + chunk, file.size)
    const buf = await file.slice(offset, end).arrayBuffer()
    const hash = await sha256Hex(buf)
    try {
      const { data } = await api.put<{ received_bytes: number }>(
        `/datasources/imports/${imp.id}/chunk`, buf,
        {
          params: { offset },
          headers: {
            'Content-Type': 'application/octet-stream',
            ...(hash ? { 'X-Chunk-SHA256': hash } : {}),
          },
          signal,
          transformRequest: [(d) => d],
        },
      )
      offset = data.received_bytes
      failures = 0
      const now = performance.now()
      window.push({ t: now, bytes: offset })
      while (window.length > 1 && now - window[0].t > 8000) window.shift()
      const span = (now - window[0].t) / 1000
      onProgress({
        sent: offset,
        total: file.size,
        bytesPerSecond: span > 0 ? (offset - window[0].bytes) / span : 0,
      })
    } catch (err: any) {
      if (signal.aborted || err?.code === 'ERR_CANCELED') throw new UploadAborted()
      const status = err?.response?.status
      const body = err?.response?.data
      if (status === 409 && typeof body?.received_bytes === 'number') {
        offset = body.received_bytes          // server is elsewhere: continue from there
        continue
      }
      if (status === 409 || status === 400 || status === 404 || status === 507) {
        throw new Error(body?.detail ?? 'The server refused the upload.')
      }
      // Damaged piece (422) or a dropped connection: try again, waiting a bit longer each time.
      failures += 1
      if (failures > 8) {
        throw new Error('The connection keeps failing. Choose the same file again later to continue where it stopped.')
      }
      await sleep(Math.min(30000, 1000 * 2 ** (failures - 1)))
    }
  }
  const { data } = await api.post<DatabaseImport>(`/datasources/imports/${imp.id}/complete`)
  return data
}
