import { caseDate } from './case-api.ts'
import { request } from './json-request.ts'
import { count } from './swe-cache.ts'
import { isObject } from './workflow.ts'

const path = '/api/cases/dataset'
const statuses = ['idle', 'running', 'ready', 'empty', 'failed', 'unknown', 'stale'] as const
type Topic = { key: string; title: string; count: number; generated: number }
export type Dataset = {
  status: typeof statuses[number]; version: string | null; created_at: string | null; model: string | null
  total: number; incomplete: boolean; invalid: number; excluded: number
  sources: { desktop: number; workbench: number; evaluation: number; monitor: number }
  topics: Topic[]; samples: number; message: string
}

const versionId = (v: unknown): v is string => typeof v === 'string' && /^[0-9a-f]{64}$/.test(v)
const label = (v: unknown) => typeof v === 'string' && !!v.trim()

function isTopic(v: unknown): v is Topic {
  return isObject(v) && label(v.key) && label(v.title) && count(v.count) && count(v.generated)
}

function isDataset(v: unknown): v is Dataset {
  if (!isObject(v) || !statuses.some(s => v.status === s) || !isObject(v.sources)
    || !count(v.total) || !count(v.excluded) || v.excluded > v.total || !count(v.invalid)
    || !count(v.samples) || !label(v.message) || typeof v.incomplete !== 'boolean'
    || (v.model !== null && !label(v.model))
    || (v.created_at !== null && !caseDate(v.created_at))) return false
  if (v.status === 'idle' || v.status === 'stale') {
    if (v.version !== null || v.model !== null || v.created_at !== null || v.samples !== 0) return false
  } else if (!versionId(v.version)) return false
  const { desktop, workbench, evaluation, monitor } = v.sources
  const included = v.total - v.excluded
  return count(desktop) && count(workbench) && count(evaluation) && count(monitor)
    && desktop + workbench + evaluation + monitor === v.total
    && Array.isArray(v.topics) && v.topics.every(isTopic)
    && v.topics.every(t => t.count > 0 && t.count <= included && t.generated <= 1)
    && new Set(v.topics.map(t => t.key)).size === v.topics.length
    && v.topics.reduce((n, t) => n + t.generated, 0) === v.samples
    && (v.status === 'ready') === (v.samples > 0)
}

export function loadDataset(signal: AbortSignal) {
  return request(path, isDataset, signal)
}

export function generateDataset(signal: AbortSignal) {
  return request(path, isDataset, signal, { action: 'generate' })
}

export async function fetchDatasetFile(version: string, signal: AbortSignal) {
  if (!versionId(version)) throw new Error('训练集版本无效')
  const response = await fetch(path + '/download', {
    signal, mode: 'same-origin', cache: 'no-store', redirect: 'error', method: 'POST',
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ version }),
  })
  if (response.status !== 200 || response.headers.get('Content-Type')?.split(';')[0].trim().toLowerCase() !== 'application/x-ndjson') {
    throw new Error('训练集不可下载')
  }
  const file = await response.blob()
  if (!file.size) throw new Error('训练集文件为空')
  return file
}
