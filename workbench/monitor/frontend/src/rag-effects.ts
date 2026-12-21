import { request } from './json-request.ts'
import { stageKeys } from './model-settings.ts'
import { count } from './swe-cache.ts'
import { isObject } from './workflow.ts'

const queryCounts = ['queries', 'matched', 'provided', 'feedback', 'adopted', 'helpful', 'unhelpful', 'timed'] as const
const taskMetrics = ['first_pass', 'recurrence', 'repairs', 'elapsed_ms', 'tokens'] as const
const gemmaStages = [...stageKeys.slice(0, 5), 'de', ...stageKeys.slice(5), 'desktop_b'] as const

type Queries = Record<typeof queryCounts[number], number> & {
  hit_rate: number | null; adoption_rate: number | null; latency_ms: number | null
}
export type Metric = { value: number | null; n: number }
type Tasks = Record<typeof taskMetrics[number], Metric> & { tasks: number }
export type CorrectionGroup = {
  calls: number; reviewed: number; corrected: number; correction_rate: number | null
}
type GemmaRow = Pick<Queries, 'queries' | 'matched' | 'provided' | 'feedback' | 'adopted' | 'hit_rate' | 'adoption_rate'> & {
  stage: typeof gemmaStages[number]; legacy: number; skipped: number; errors: number; failed: number
  with_hint: CorrectionGroup; without_hint: CorrectionGroup
}
type GemmaStats = { unavailable: boolean; invalid: number; rows: GemmaRow[] }
export type Period = {
  days: number; desktop: Queries; workbench: Queries; total: Queries
  all: Tasks; provided: Tasks; not_provided: Tasks; unlinked: number; gemma?: GemmaStats
}
type Report = { generated_at: string; windows: Period[]; invalid: number; history_unavailable: boolean }

function rate(v: unknown, n: number, denominator: number) {
  return denominator === 0 ? v === null
    : typeof v === 'number' && v >= 0 && v <= 1 && Math.abs(v - n / denominator) < 0.000001
}

function measured(v: unknown, n: number) {
  return n === 0 ? v === null : typeof v === 'number' && Number.isFinite(v) && v >= 0
}

function validQueries(row: unknown): row is Queries {
  if (!isObject(row) || Object.keys(row).length !== 11) return false
  const { queries, matched, provided, feedback, adopted, helpful, unhelpful, timed } = row
  return count(queries) && count(matched) && count(provided) && count(feedback) && count(adopted)
    && count(helpful) && count(unhelpful) && count(timed)
    && matched <= queries && provided <= matched && feedback <= provided
    && adopted <= feedback && helpful + unhelpful === adopted && timed <= queries
    && rate(row.hit_rate, matched, queries) && rate(row.adoption_rate, adopted, feedback)
    && measured(row.latency_ms, timed)
}

function validTasks(row: unknown): row is Tasks {
  if (!isObject(row) || Object.keys(row).length !== 6) return false
  const size = row.tasks
  return count(size) && taskMetrics.every(key => {
    const metric = row[key]
    if (!isObject(metric) || Object.keys(metric).length !== 2) return false
    const { n, value } = metric
    return count(n) && n <= size && measured(value, n)
      && (key !== 'first_pass' && key !== 'recurrence' || value === null || (typeof value === 'number' && value <= 1))
  })
}

function validGroup(group: unknown, calls: number): group is CorrectionGroup {
  if (!isObject(group) || Object.keys(group).length !== 4 || group.calls !== calls) return false
  const { reviewed, corrected, correction_rate } = group
  return count(reviewed) && reviewed <= calls && count(corrected) && corrected <= reviewed
    && rate(correction_rate, corrected, reviewed ? calls : 0)
}

function validGemma(data: unknown): data is GemmaStats {
  if (!isObject(data) || Object.keys(data).length !== 3 || typeof data.unavailable !== 'boolean'
    || !count(data.invalid) || !Array.isArray(data.rows)) return false
  if (data.unavailable) return data.invalid === 0 && data.rows.length === 0
  return data.rows.length === gemmaStages.length && data.rows.every((row, index) => {
    if (!isObject(row) || Object.keys(row).length !== 14 || row.stage !== gemmaStages[index]) return false
    const { queries, matched, provided, failed, feedback, adopted } = row
    return count(row.legacy) && count(row.skipped) && count(row.errors)
      && count(queries) && count(matched) && matched <= queries && count(provided) && provided <= matched
      && count(failed) && failed <= queries && count(feedback) && feedback <= Math.min(provided, queries - failed)
      && (row.stage !== 'desktop_b' || feedback === 0) && count(adopted) && adopted <= feedback
      && rate(row.hit_rate, matched, queries) && rate(row.adoption_rate, adopted, feedback)
      && validGroup(row.with_hint, provided) && validGroup(row.without_hint, queries - matched)
  })
}

function validPeriod(row: unknown, hasGemma: boolean): row is Period {
  if (!isObject(row) || !count(row.days) || !row.days || !count(row.unlinked)) return false
  if (Object.hasOwn(row, 'gemma') !== hasGemma || Object.keys(row).length !== (hasGemma ? 9 : 8)
    || (hasGemma && !validGemma(row.gemma))) return false
  const { desktop, workbench, total, all, provided, not_provided } = row
  return validQueries(desktop) && validQueries(workbench) && validQueries(total) && !workbench.feedback
    && queryCounts.every(key => desktop[key] + workbench[key] === total[key])
    && row.unlinked <= workbench.queries && validTasks(all) && validTasks(provided) && validTasks(not_provided)
    && all.tasks === provided.tasks + not_provided.tasks && all.tasks <= workbench.queries
    && taskMetrics.every(key => all[key].n === provided[key].n + not_provided[key].n)
}

function validReport(data: unknown, status: number): data is Report {
  if (status !== 200 || !isObject(data) || Object.keys(data).length !== 4
    || !count(data.invalid) || typeof data.history_unavailable !== 'boolean'
    || typeof data.generated_at !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)$/.test(data.generated_at)
    || !Number.isFinite(Date.parse(data.generated_at)) || !Array.isArray(data.windows) || !data.windows.length) return false
  const hasGemma = isObject(data.windows[0]) && Object.hasOwn(data.windows[0], 'gemma')
  return data.windows.every((row, i, rows) => validPeriod(row, hasGemma) && (!i || row.days < rows[i - 1].days))
}

export function loadEffects(signal: AbortSignal) {
  const message = 'RAG 效果统计读取失败，请检查本机服务后重试。'
  return request('/api/rag/effects', validReport, signal, undefined, message, () => new Error(message))
}
