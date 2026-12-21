import { validText } from './json-request.ts'
import { count } from './swe-cache.ts'
import { isObject } from './workflow.ts'

export type RagEntry = {
  role: 'backend_developer' | 'frontend_developer'
  phase: 'task' | 'repair'
  outcome: 'hit' | 'miss' | 'error'
  elapsed_ms: number
  lesson: string | null; title: string | null
  tokens: number | null; adoption: 'used' | 'unused' | null
}
export type RagAssist = {
  status: 'off' | 'recorded' | 'unavailable'
  version: string | null
  entries: RagEntry[]
}

function validEntry(v: unknown): v is RagEntry {
  if (!isObject(v) || Object.keys(v).length !== 8
    || (v.role !== 'backend_developer' && v.role !== 'frontend_developer')
    || (v.phase !== 'task' && v.phase !== 'repair')
    || typeof v.elapsed_ms !== 'number' || !(v.elapsed_ms >= 0 && v.elapsed_ms <= Number.MAX_SAFE_INTEGER)) return false
  if (v.outcome !== 'hit') {
    return (v.outcome === 'miss' || v.outcome === 'error')
      && v.lesson === null && v.title === null && v.tokens === null && v.adoption === null
  }
  return typeof v.lesson === 'string' && /^K[0-9]{2}$/.test(v.lesson)
    && validText(v.title, 80) && !/[\r\n]/.test(v.title)
    && (v.tokens === null ? v.adoption === null : count(v.tokens) && v.tokens > 0
      && (v.adoption === null || v.adoption === 'used' || v.adoption === 'unused'))
}

export function validRag(v: unknown): v is RagAssist {
  if (!isObject(v) || Object.keys(v).length !== 3 || !Array.isArray(v.entries)) return false
  if (v.status === 'off') return v.version === null && !v.entries.length
  if (typeof v.version !== 'string' || !/^[a-f0-9]{64}$/.test(v.version)) return false
  if (v.status === 'unavailable') return !v.entries.length
  return v.status === 'recorded' && v.entries.length <= 64 && v.entries.every(validEntry)
}

export function ragTotals(entries: RagEntry[]) {
  let hits = 0, errors = 0, delivered = 0, used = 0, unknown = 0, elapsed = 0, tokens = 0
  for (const row of entries) {
    elapsed += row.elapsed_ms
    if (row.outcome === 'error') errors++
    if (row.outcome !== 'hit') continue
    hits++
    if (row.tokens === null) continue
    delivered++
    tokens += row.tokens
    if (row.adoption === 'used') used++
    if (row.adoption === null) unknown++
  }
  return {
    calls: entries.length, hits, errors, delivered, used, unknown,
    elapsed: elapsed <= Number.MAX_SAFE_INTEGER ? elapsed : undefined,
    tokens: (hits && !delivered) || !Number.isSafeInteger(tokens) ? undefined : tokens,
  }
}
