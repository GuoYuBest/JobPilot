import { request } from './json-request.ts'
import { count } from './swe-cache.ts'
import { isObject } from './workflow.ts'

const queryCounts = ['queries', 'matched', 'provided', 'feedback', 'adopted', 'helpful', 'unhelpful', 'timed'] as const
const taskMetrics = ['first_pass', 'recurrence', 'repairs', 'elapsed_ms', 'tokens'] as const

type Queries = Record<typeof queryCounts[number], number> & {
  hit_rate: number | null; adoption_rate: number | null; latency_ms: number | null
}
export type Metric = { value: number | null; n: number }
type Tasks = Record<typeof taskMetrics[number], Metric> & { tasks: number }
export type Period = {
  days: number; desktop: Queries; workbench: Queries; total: Queries
  all: Tasks; provided: Tasks; not_provided: Tasks; unlinked: number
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

function validPeriod(row: unknown): row is Period {
  if (!isObject(row) || Object.keys(row).length !== 8 || !count(row.days) || !row.days || !count(row.unlinked)) return false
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
  return data.windows.every((row, i, rows) => validPeriod(row) && (!i || row.days < rows[i - 1].days))
}

export function loadEffects(signal: AbortSignal) {
  const message = 'RAG 效果统计读取失败，请检查本机服务后重试。'
  return request('/api/rag/effects', validReport, signal, undefined, message, () => new Error(message))
}
