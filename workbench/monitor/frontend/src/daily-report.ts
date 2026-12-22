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

export type DesktopDelivery = {
  commit_id: string
  summary: string
  recorded_at: string
  python_tests: number | null
  frontend_tests: number | null
  browser_verified: true | null
  review_passed: true
}

export const desktopTaskStatuses = {
  started: '已建档，未记录结束',
  completed: '桌面交付已登记',
  failed: taskStatuses.failed,
  cancelled: taskStatuses.cancelled,
  unconfirmed: '结果待核实',
}

export type DesktopTask = {
  task_id: string
  summary: string
  status: keyof typeof desktopTaskStatuses
  started_at: string
  finished_at: string | null
  elapsed_ms: number | null
  delivery: DesktopDelivery | null
}

type DesktopReport = {
  items: DesktopDelivery[]
  tasks?: DesktopTask[]
  skipped: number
  unavailable: boolean
}

export type DailyReport = {
  items: DailyTask[]
  skipped: number
  legacy_missing_dispatch?: number
  log_incomplete: boolean
  desktop?: DesktopReport
}

const isTimestamp = (value: unknown): value is string =>
  typeof value === 'string' && caseDate(value) && /(Z|[+-]\d\d:\d\d)$/.test(value)
const isElapsed = (value: unknown): value is number | null =>
  value === null || (typeof value === 'number' && Number.isFinite(value) && value >= 0)
const isDesktopSummary = (value: unknown): value is string =>
  validText(value, 240) && !/[\x00-\x1f\x7f]/.test(value)

function isUsage(value: unknown): value is DailyUsage {
  if (!isObject(value) || Object.keys(value).length !== 6) return false
  const { started, elapsed_ms, input_tokens, cached_input_tokens, output_tokens, tool_failures } = value
  return isTimestamp(started) && isElapsed(elapsed_ms)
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

function isDesktopDelivery(value: unknown): value is DesktopDelivery {
  if (!isObject(value) || Object.keys(value).length !== 7) return false
  const { commit_id, summary, recorded_at, python_tests, frontend_tests, browser_verified, review_passed } = value
  const knownTests = (tests: unknown) => tests === null || (count(tests) && tests > 0)
  return typeof commit_id === 'string' && /^[0-9a-f]{40}$/.test(commit_id)
    && isDesktopSummary(summary) && isTimestamp(recorded_at)
    && knownTests(python_tests) && knownTests(frontend_tests)
    && (browser_verified === null || browser_verified === true) && review_passed === true
    && (python_tests !== null || frontend_tests !== null || browser_verified === true)
}

function isDesktopTask(value: unknown): value is DesktopTask {
  if (!isObject(value) || Object.keys(value).length !== 7) return false
  const { task_id, summary, status, started_at, finished_at, elapsed_ms, delivery } = value
  if (!isTaskKey(task_id) || !isDesktopSummary(summary) || !isTimestamp(started_at)
    || (elapsed_ms !== null && !count(elapsed_ms))
    || typeof status !== 'string' || !Object.hasOwn(desktopTaskStatuses, status)) return false
  if (status === 'started') return finished_at === null && elapsed_ms === null && delivery === null
  return isTimestamp(finished_at)
    && (status === 'completed' ? isDesktopDelivery(delivery) && delivery.recorded_at === finished_at : delivery === null)
}

function isDesktopReport(value: unknown): value is DesktopReport {
  if (!isObject(value) || !count(value.skipped) || typeof value.unavailable !== 'boolean'
    || !Array.isArray(value.items) || !value.items.every(isDesktopDelivery)
    || new Set(value.items.map(item => item.commit_id)).size !== value.items.length) return false
  const hasTasks = Object.hasOwn(value, 'tasks')
  return Object.keys(value).length === 3 + Number(hasTasks)
    && (!hasTasks || (Array.isArray(value.tasks) && value.tasks.every(isDesktopTask)
      && new Set(value.tasks.map(task => task.task_id)).size === value.tasks.length))
}

export function isDailyReport(data: unknown, status = 200): data is DailyReport {
  if (status !== 200 || !isObject(data) || !Array.isArray(data.items)
    || !count(data.skipped) || typeof data.log_incomplete !== 'boolean') return false
  const hasDesktop = Object.hasOwn(data, 'desktop')
  const hasLegacy = Object.hasOwn(data, 'legacy_missing_dispatch')
  if (Object.keys(data).length !== 3 + Number(hasDesktop) + Number(hasLegacy)
    || (hasDesktop && !isDesktopReport(data.desktop))
    || (hasLegacy && (!isTaskId(data.legacy_missing_dispatch) || data.legacy_missing_dispatch > data.skipped))) return false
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
