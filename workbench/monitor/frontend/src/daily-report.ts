import { caseDate } from './case-api.ts'
import { request, validText } from './json-request.ts'
import { count } from './swe-cache.ts'
import { isTaskKey, taskPhases, taskStatuses, type TaskView } from './task-api.ts'
import { isObject, isTaskId } from './workflow.ts'

const evidenceKinds = ['plan', 'development', 'repair', 'testing', 'review', 'task', 'pending', 'confirmed'] as const

export type DailyUsage = {
  started: string
  elapsed_ms: number | null
  input_tokens: number | null
  cached_input_tokens: number | null
  output_tokens: number | null
  tool_failures: number
}

export type DailyTask = Pick<TaskView, 'request_id' | 'summary' | 'status' | 'phase' | 'revision' | 'repair_rounds'> & {
  evidence: typeof evidenceKinds[number]
  commit_id: string | null
  usage: DailyUsage | null
}

export type DailyReport = { items: DailyTask[]; skipped: number; log_incomplete: boolean }

function isUsage(value: unknown): value is DailyUsage {
  if (!isObject(value) || Object.keys(value).length !== 6) return false
  const { started, elapsed_ms, input_tokens, cached_input_tokens, output_tokens, tool_failures } = value
  return typeof started === 'string' && caseDate(started) && /(Z|[+-]\d\d:\d\d)$/.test(started)
    && (elapsed_ms === null || (typeof elapsed_ms === 'number' && Number.isFinite(elapsed_ms) && elapsed_ms >= 0))
    && (input_tokens === null || count(input_tokens))
    && (cached_input_tokens === null || (count(cached_input_tokens) && input_tokens !== null && cached_input_tokens <= input_tokens))
    && (output_tokens === null || count(output_tokens)) && count(tool_failures)
}

export function isDailyTask(value: unknown): value is DailyTask {
  if (!isObject(value) || Object.keys(value).length !== 9) return false
  const { request_id, summary, status, phase, revision, repair_rounds, evidence, commit_id, usage } = value
  if (!isTaskKey(request_id) || !(summary === null || validText(summary, 240))
    || typeof status !== 'string' || !Object.hasOwn(taskStatuses, status)
    || typeof phase !== 'string' || !Object.hasOwn(taskPhases, phase)
    || !isTaskId(revision) || !count(repair_rounds) || repair_rounds > 3
    || !evidenceKinds.some(kind => kind === evidence) || !(usage === null || isUsage(usage))) return false
  if ((evidence === 'confirmed' || evidence === 'pending') && (status !== 'completed' || phase !== 'delivery')) return false
  return evidence === 'confirmed' ? typeof commit_id === 'string' && /^[0-9a-f]{40}$/.test(commit_id) : commit_id === null
}

export function isDailyReport(data: unknown, status = 200): data is DailyReport {
  if (status !== 200 || !isObject(data) || Object.keys(data).length !== 3 || !Array.isArray(data.items)
    || !count(data.skipped) || typeof data.log_incomplete !== 'boolean') return false
  const ids = new Set<string>()
  for (const item of data.items) {
    if (!isDailyTask(item) || ids.has(item.request_id)) return false
    ids.add(item.request_id)
  }
  return true
}

export function readDaily(signal: AbortSignal): Promise<DailyReport> {
  return request('/api/daily', isDailyReport, signal)
}
