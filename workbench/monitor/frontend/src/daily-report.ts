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

type DesktopStatus = {
  skipped: number
  unavailable: boolean
}

type DesktopReport = DesktopStatus & {
  items: DesktopDelivery[]
  tasks?: DesktopTask[]
}

type DailyStatus = {
  skipped: number
  legacy_missing_dispatch?: number
  log_incomplete: boolean
}

export type DailyReport = DailyStatus & {
  items: DailyTask[]
  desktop?: DesktopReport
}

type ActivityStatus = keyof typeof taskStatuses | 'confirmed' | 'desktop-started' | 'desktop-delivered'
type ActivityFields = {
  id: string
  status: ActivityStatus
  summary: string | null
  started_at: string | null
  elapsed_ms: number | null
  commit_id: string | null
  usage: DailyUsage | null
}
export type DailyActivity = ActivityFields & (
  { source: 'workbench'; record: DailyTask } |
  { source: 'desktop'; record: DesktopTask | DesktopDelivery }
)
type DailyActivityReport = DailyStatus & {
  activity: DailyActivity[]
  desktop?: DesktopStatus
}
const dailyActivityType = 'application/vnd.jobpilot.daily+json'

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

function workbenchActivity(record: DailyTask): DailyActivity {
  return {
    source: 'workbench', id: record.request_id, record,
    status: record.evidence === 'confirmed' ? 'confirmed' : record.status,
    summary: record.summary, started_at: record.usage?.started ?? null,
    elapsed_ms: record.usage?.elapsed_ms ?? null, commit_id: record.commit_id, usage: record.usage,
  }
}

function desktopActivity(record: DesktopTask | DesktopDelivery): DailyActivity {
  if ('task_id' in record) {
    return {
      source: 'desktop', id: record.task_id, record,
      status: record.status === 'started' ? 'desktop-started'
        : record.status === 'completed' ? 'desktop-delivered' : record.status,
      summary: record.summary, started_at: record.started_at,
      elapsed_ms: record.elapsed_ms, commit_id: record.delivery?.commit_id ?? null, usage: null,
    }
  }
  return {
    source: 'desktop', id: record.commit_id, record, status: 'desktop-delivered',
    summary: record.summary, started_at: null, elapsed_ms: null, commit_id: record.commit_id, usage: null,
  }
}

function isDailyActivity(value: unknown): value is DailyActivity {
  if (!isObject(value) || Object.keys(value).length !== 9) return false
  const record = value.record
  const usage = value.usage
  const expected = value.source === 'workbench' && isDailyTask(record) ? workbenchActivity(record)
    : value.source === 'desktop' && (isDesktopTask(record) || isDesktopDelivery(record))
      ? desktopActivity(record) : undefined
  return !!expected && value.id === expected.id && value.status === expected.status
    && value.summary === expected.summary && value.started_at === expected.started_at
    && value.elapsed_ms === expected.elapsed_ms && value.commit_id === expected.commit_id
    && (expected.usage === null ? usage === null
      : isUsage(usage) && Object.entries(expected.usage).every(([key, metric]) =>
        usage[key as keyof DailyUsage] === metric))
}

export function activityKey(item: DailyActivity) {
  if (item.source === 'workbench') return item.id
  return 'task_id' in item.record ? 'desktop-task:' + item.id : 'desktop:' + item.id
}

function isDailyActivityReport(data: unknown, status: number): data is DailyActivityReport {
  if (status !== 200 || !isObject(data) || !Array.isArray(data.activity)
    || !data.activity.every(isDailyActivity) || !count(data.skipped)
    || typeof data.log_incomplete !== 'boolean') return false
  const hasDesktop = Object.hasOwn(data, 'desktop')
  const hasLegacy = Object.hasOwn(data, 'legacy_missing_dispatch')
  if (Object.keys(data).length !== 3 + Number(hasDesktop) + Number(hasLegacy)
    || (hasDesktop && (!isObject(data.desktop) || Object.keys(data.desktop).length !== 2
      || !count(data.desktop.skipped) || typeof data.desktop.unavailable !== 'boolean'))
    || (hasLegacy && (!isTaskId(data.legacy_missing_dispatch) || data.legacy_missing_dispatch > data.skipped))) return false
  return new Set(data.activity.map(activityKey)).size === data.activity.length
}

function isDailyResponse(value: unknown, status: number): value is DailyReport | DailyActivityReport {
  return isDailyActivityReport(value, status) || isDailyReport(value, status)
}

function activityTime(item: DailyActivity) {
  const timestamp = 'recorded_at' in item.record ? item.record.recorded_at : item.started_at
  return timestamp ? Date.parse(timestamp) : -Infinity
}

export function newestActivity(items: DailyActivity[]) {
  const first = items[0]
  if (!first || first.source === 'workbench') return first
  const workbench = items.find(item => item.source === 'workbench')
  return workbench && activityTime(workbench) > activityTime(first) ? workbench : first
}

export async function readDaily(signal: AbortSignal): Promise<DailyActivityReport> {
  const report = await request('/api/daily', isDailyResponse, signal, undefined, undefined, undefined, dailyActivityType)
  if ('activity' in report) return report
  // 旧服务不识别 Accept。沿用原记录与时间口径，仍从同一次响应读取。
  const { items, desktop, ...status } = report
  const desktopActivityRows = [
    ...(desktop?.tasks ?? []).map(desktopActivity),
    ...(desktop?.items ?? []).map(desktopActivity),
  ]
  desktopActivityRows.sort((a, b) => activityTime(b) - activityTime(a))
  return { ...status, activity: [...desktopActivityRows, ...items.map(workbenchActivity)], desktop }
}
