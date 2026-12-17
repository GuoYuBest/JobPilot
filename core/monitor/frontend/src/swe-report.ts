import { request, validText } from './json-request.ts'
import { isObject } from './workflow.ts'

export type Outcome = {
  status: 'resolved' | 'unresolved' | 'error' | 'blocked'
  fixed: number | null; retained: number | null; elapsed_ms: number
  input_tokens: number | null; output_tokens: number | null
  reason: string; request_id: string | null
}
export type SweCase = {
  id: string; title: string; requirement: string; base: string; reference: string
  red: number; green: number; direct: Outcome | null; platform: Outcome | null
}
export type SweReport = { version: 1; id: string; created: string; model: string; cases: SweCase[] }

const isId = (value: unknown) => typeof value === 'string' && /^[A-Za-z0-9-]{1,80}$/.test(value)
const isSha = (value: unknown) => typeof value === 'string' && /^[a-f0-9]{40}$/.test(value)
const count = (value: unknown): value is number =>
  typeof value === 'number' && Number.isSafeInteger(value) && value >= 0

function validOutcome(value: unknown, red: number, green: number) {
  if (value === null) return true
  if (!isObject(value)) return false
  const { status, request_id, elapsed_ms, input_tokens, output_tokens, fixed, retained, reason } = value
  if (!count(elapsed_ms) || !validText(reason, 400)
    || (request_id !== null && !(typeof request_id === 'string' && /^[a-f0-9]{32}$/.test(request_id)))
    || (input_tokens !== null && !count(input_tokens)) || (output_tokens !== null && !count(output_tokens))
    || (fixed !== null && (!count(fixed) || fixed > red))
    || (retained !== null && (!count(retained) || retained > green))) return false
  if (status === 'blocked' || status === 'error') return true
  return (status === 'resolved' || status === 'unresolved') && fixed !== null && retained !== null
    && (status === 'resolved') === (fixed === red && retained === green)
}

export function validSnapshot(data: unknown): data is { report: SweReport | null } {
  if (!isObject(data)) return false
  const v = data.report
  if (v === null) return true
  if (!isObject(v) || v.version !== 1 || !isId(v.id) || !validText(v.model, 160)
    || typeof v.created !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)$/.test(v.created)) return false
  const date = new Date(v.created)
  if (!(date.getUTCFullYear() > 0) || date.toISOString().slice(0, 19) !== v.created.slice(0, 19)) return false
  const rows = v.cases
  return Array.isArray(rows) && rows.length > 0 && rows.length <= 100 && rows.every(row =>
    isObject(row) && isId(row.id) && validText(row.title, 120) && validText(row.requirement, 4000)
    && isSha(row.base) && isSha(row.reference) && count(row.red) && row.red > 0
    && count(row.green) && row.green > 0 && validOutcome(row.direct, row.red, row.green)
    && validOutcome(row.platform, row.red, row.green)) && new Set(rows.map(row => row.id)).size === rows.length
}

export const readSwe = (signal: AbortSignal) => request('/api/swe', validSnapshot, signal)

export function summarize(items: (Outcome | null)[]) {
  const results = items.filter((row): row is Outcome => row !== null)
  const resolved = results.filter(row => row.status === 'resolved').length
  const errors = results.filter(row => row.status === 'error').length
  const blocked = results.filter(row => row.status === 'blocked').length
  const judged = results.length - errors - blocked
  const elapsed = results.reduce((n, row) => n + row.elapsed_ms, 0)
  const tokens = results.reduce<number | null>((sum, row) => sum === null || row.input_tokens === null
    || row.output_tokens === null ? null : sum + row.input_tokens + row.output_tokens, 0)
  return { total: items.length, pending: items.length - results.length, judged, resolved, errors, blocked,
    elapsed: results.length ? elapsed : undefined, tokens: results.length ? tokens : null }
}
