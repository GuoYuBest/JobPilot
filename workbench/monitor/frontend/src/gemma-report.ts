import { validSkips, type SkipCounts } from './gemma-skips.ts'
import { validEvidence, type Evidence } from './gemma-evidence.ts'
import { validAssist, type AssistRun } from './gemma-assist.ts'
import { validCompare, type CompareRun } from './gemma-compare.ts'
import { request, validText } from './json-request.ts'
import { roles } from './labels.ts'
import { isGemmaModel } from './model-settings.ts'
import { isRequestId } from './request-link.ts'
import { count } from './swe-cache.ts'
import { isObject } from './workflow.ts'

const stageNames = ['keywords', 'locate', 'filter'] as const
const eventName = /^retrieval\.(keywords|locate|filter|code_(selected|failed|empty)|search_(selected|kept|failed|unavailable)|delivered|reread)$/
const scoreFields = ['cases', 'required', 'hits', 'selected', 'exact', 'model_calls', 'model_failures',
  'unknown_usage', 'known_tokens'] as const
const stageFields = ['calls', 'failures', 'known_tokens', 'usage_reports'] as const
const runtimeFields = ['requests', 'participated', 'skipped', 'legacy_selected', 'legacy_failed',
  'legacy_empty', 'static_events', 'selected', 'kept', 'failed', 'unavailable', 'measured',
  'before_tokens', 'after_tokens', 'rereads', 'reread_tokens', 'gemma_requests'] as const
const deliveryFields = ['cases', 'filtered', 'retained', 'before_tokens', 'after_tokens',
  'reread_tokens', 'known_tokens', 'usage_reports'] as const

type Counts<T extends readonly string[]> = Record<T[number], number>
type Archive = { id: string; timestamp: string }
type Score = Counts<typeof scoreFields> & {
  mean_ms: number; precision: number | null; recall: number | null; f1: number | null
  recall_at_5?: number | null; rerank_recall_at_5?: number | null; mrr?: number | null
  ranking_cases?: number | null; initial_replayed?: boolean
}
export type Retrieval = Archive & {
  model: string; head: string; dirty: boolean | null; bank_sha256: string; static: Score; gemma: Score
  codex?: (Score & { model: string; effort: 'low' }) | null
}
export type Delivery = Archive & Counts<typeof deliveryFields> & { mean_ms: number; p95_ms: number }
type Stage = Counts<typeof stageFields> & {
  stage: typeof stageNames[number]; mean_ms: number | null; p95_ms: number | null
}
type Recent = {
  timestamp: string; request_id: string; event: string; message: string
  role: string | null; elapsed_ms: number | null; tokens: number | null
}
export type Runtime = Counts<typeof runtimeFields> & { stages: Stage[]; recent: Recent[]; skips?: SkipCounts }
export type GemmaReport = {
  generated_at: string; enabled: boolean; model: string | null; runtime: Runtime
  offline: {
    retrieval: Retrieval[]; delivery: Delivery[]; evidence?: Evidence[]; assist?: AssistRun[]
    compare?: CompareRun[]; skipped: number; limited: boolean; unavailable: boolean
  }
}

function counts<T extends readonly string[]>(row: unknown, fields: T): row is Counts<T> & Record<string, unknown> {
  return isObject(row) && fields.every(key => count(row[key]))
}

const timestamp = (value: unknown) => typeof value === 'string'
  && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$/.test(value)
  && Number.isFinite(Date.parse(value))
const time = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v) && v >= 0

function validScore(row: unknown, method: 'static' | 'gemma' | 'codex'): row is Score {
  return counts(row, scoreFields) && row.cases > 0 && row.exact <= row.cases
    && (row.ranking_cases == null || (count(row.ranking_cases) && row.ranking_cases > 0
      && row.ranking_cases <= Math.min(row.cases, row.required)))
    && (row.initial_replayed === undefined || typeof row.initial_replayed === 'boolean')
    && (!row.initial_replayed || row.recall_at_5 != null)
    && (method === 'gemma' || row.rerank_recall_at_5 == null)
    && (method !== 'codex' || row.recall_at_5 == null)
    && [row.recall_at_5, row.rerank_recall_at_5, row.mrr].every(v =>
      v == null || (row.ranking_cases != null && time(v) && v <= 1))
    && row.hits <= Math.min(row.selected, row.required) && row.model_failures <= row.model_calls
    && row.unknown_usage <= row.model_calls && time(row.mean_ms)
    && (row.model_calls > row.unknown_usage || !row.known_tokens)
    && row.precision === (row.selected ? row.hits / row.selected : null)
    && row.recall === (row.required ? row.hits / row.required : null)
    && row.f1 === (row.selected + row.required ? 2 * row.hits / (row.selected + row.required) : null)
}

function validRetrieval(row: Record<string, unknown>) {
  const direct = row.codex
  return typeof row.id === 'string' && /^retrieval-[a-f0-9]{32}$/.test(row.id)
    && isGemmaModel(row.model) && typeof row.head === 'string' && /^[a-f0-9]{40}$/.test(row.head)
    && (row.dirty === null || typeof row.dirty === 'boolean')
    && typeof row.bank_sha256 === 'string' && /^[a-f0-9]{64}$/.test(row.bank_sha256)
    && validScore(row.static, 'static') && validScore(row.gemma, 'gemma') && row.static.cases === row.gemma.cases
    && row.static.required === row.gemma.required && row.static.model_calls === 0
    && (direct == null || (isObject(direct) && validText(direct.model, 160) && direct.effort === 'low'
      && validScore(direct, 'codex') && direct.cases === row.static.cases && direct.required === row.static.required
      && direct.model_calls === direct.cases && direct.model_failures === 0))
}

function validDelivery(row: Record<string, unknown>) {
  return typeof row.id === 'string' && /^search-delivery-[a-f0-9]{32}$/.test(row.id)
    && counts(row, deliveryFields) && row.cases > 0 && row.before_tokens >= row.after_tokens
    && (row.usage_reports > 0 || !row.known_tokens)
    && Math.max(row.filtered, row.retained, row.usage_reports) <= row.cases
    && time(row.mean_ms) && time(row.p95_ms)
}

function validArchives(rows: unknown, valid: (row: Record<string, unknown>) => boolean) {
  return Array.isArray(rows) && rows.every(row => isObject(row) && validText(row.id, 256)
    && timestamp(row.timestamp) && valid(row)) && new Set(rows.map(row => row.id)).size === rows.length
}

function validRuntime(row: unknown) {
  return counts(row, runtimeFields) && row.participated <= row.requests
    && (!Object.hasOwn(row, 'skips') || validSkips(row.skips))
    && row.rereads <= row.measured && row.measured <= row.selected && (row.rereads > 0 || !row.reread_tokens)
    && (row.measured ? row.before_tokens > row.after_tokens : !row.before_tokens && !row.after_tokens)
    && Array.isArray(row.stages) && row.stages.length === stageNames.length
    && row.stages.every((s, i) => counts(s, stageFields) && s.stage === stageNames[i]
      && s.failures <= s.calls && s.usage_reports <= s.calls
      && (s.usage_reports > 0 || !s.known_tokens)
      && [s.mean_ms, s.p95_ms].every(n => s.calls ? time(n) : n === null))
    && Array.isArray(row.recent) && row.recent.length <= 30
    && row.recent.every(e => isObject(e) && timestamp(e.timestamp)
      && typeof e.request_id === 'string' && isRequestId(e.request_id)
      && typeof e.event === 'string' && eventName.test(e.event) && validText(e.message, 256)
      && (e.role === null || (typeof e.role === 'string' && Object.hasOwn(roles, e.role)))
      && (e.elapsed_ms === null || time(e.elapsed_ms)) && (e.tokens === null || count(e.tokens)))
}

export function isGemmaReport(data: unknown, status: number): data is GemmaReport {
  if (status !== 200 || !isObject(data) || !timestamp(data.generated_at) || typeof data.enabled !== 'boolean'
    || !(data.model === null || validText(data.model, 256)) || !validRuntime(data.runtime)) return false
  const offline = data.offline
  return isObject(offline) && count(offline.skipped)
    && typeof offline.limited === 'boolean' && typeof offline.unavailable === 'boolean'
    && (!Object.hasOwn(offline, 'evidence') || validArchives(offline.evidence, validEvidence))
    && (!Object.hasOwn(offline, 'assist') || validArchives(offline.assist, validAssist))
    && (!Object.hasOwn(offline, 'compare') || validArchives(offline.compare, validCompare))
    && validArchives(offline.retrieval, validRetrieval) && validArchives(offline.delivery, validDelivery)
}

export function readGemma(signal: AbortSignal) {
  return request('/api/gemma', isGemmaReport, signal)
}
