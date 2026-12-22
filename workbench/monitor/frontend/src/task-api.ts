import { isDispatchPlan, isDispatchRun, type DispatchPlan, type DispatchRun } from './dispatch.ts'
import { hasValidDependencies, isObject, isPlannedTask, isTaskId, type PlannedTask } from './workflow.ts'

export const taskStatuses = {
  ready: '可继续',
  waiting_confirmation: '等待用户确认',
  unconfirmed: '当前步骤待核实',
  cancel_requested: '已取消后续步骤，当前结果待核实',
  cancelled: '任务已取消',
  blocked: '任务受阻',
  failed: '任务失败',
  completed: '分派完成，待交付核验',
}
export const taskPhases = {
  intent: '意图识别',
  document: '需求文档',
  breakdown: '任务拆分',
  task: '执行子任务',
  review: '代码审查',
  delivery: '交付核验',
}
export const actionNames = { confirm: '确认并继续', supplement: '补充说明', cancel: '取消任务' }
export const stopReasons = {
  agent_error: '角色调用异常',
  monitor_interrupted: '执行监测中断',
  invalid_receipt: '未收到合规的执行回执',
  unknown_result: '角色执行结果未确认',
  repair_limit: '已达到三轮修复上限',
  preflight_unsupported: '当前角色或工具通道无法签收开工测试，已停止后续执行',
  preflight_unverified: '宿主无法核实开工测试时序，独测回执已保留',
}
export type DecisionAction = keyof typeof actionNames
export const receiptKinds = {
  development: '开发回执',
  test: '测试回执',
  repair: '修复回执',
  review: '审查回执',
}
type TaskReceipt = {
  agent_call_id?: string
  task_id: number
  kind: keyof typeof receiptKinds
  round: number
  message: string
}
type DecisionRecord = {
  action: DecisionAction
  expected_revision: number
  timestamp: string
  authorized: boolean
}
export type DefectBatch = {
  test_id: number | null
  target_ids: number[]
  pending_ids: number[]
}
export type TaskView = {
  request_id: string
  repair_source_request_id?: string
  summary: string | null
  receipts: TaskReceipt[]
  dispatch: DispatchPlan | null
  dispatch_runs: DispatchRun[]
  preflight_checks?: { task_id: number; verified: boolean }[]
  revision: number
  status: keyof typeof taskStatuses
  phase: keyof typeof taskPhases
  task_id: number | null
  completed_ids: number[]
  delivery_commit: string | null
  repair_rounds: number
  defect_batches: DefectBatch[]
  stop_reason: keyof typeof stopReasons | null
  timeline: DecisionRecord[]
  question: string | null
  pending_clarification: string | null
  goal: string | null
  scope: string | null
  acceptance: string | null
  tasks: PlannedTask[]
  actions: DecisionAction[]
  requires_execution_authorization: boolean
  decision_token: string | null
  recent_call?: string | null
  execution_handoff?: {
    accepted_revision: number
    authorized: boolean
    accepted_at: string
    claimed_at: string | null
    deferred: boolean
  }
}

export function isTaskKey(id: unknown): id is string {
  return typeof id === 'string' && /^[0-9a-f]{32}$/.test(id)
}

function isAction(value: unknown): value is DecisionAction {
  return typeof value === 'string' && Object.hasOwn(actionNames, value)
}

function validHandoff(value: unknown, revision: number) {
  if (value === undefined) return true
  if (!isObject(value)) return false
  const { accepted_revision, authorized, accepted_at, claimed_at, deferred } = value
  return isTaskId(accepted_revision) && accepted_revision <= revision &&
    typeof deferred === 'boolean' &&
    typeof authorized === 'boolean' && typeof accepted_at === 'string' &&
    Number.isFinite(Date.parse(accepted_at)) &&
    (claimed_at === null || (typeof claimed_at === 'string' &&
      Date.parse(claimed_at) >= Date.parse(accepted_at)))
}

function isReceipt(value: unknown, ids: Set<number>): value is TaskReceipt {
  return (
    isObject(value) &&
    isTaskId(value.task_id) && ids.has(value.task_id) &&
    typeof value.kind === 'string' && Object.hasOwn(receiptKinds, value.kind) &&
    typeof value.round === 'number' && Number.isSafeInteger(value.round) &&
    value.round >= 0 && value.round <= 3 &&
    typeof value.message === 'string' && !!value.message.trim()
  )
}

function validCallLinks(runs: DispatchRun[], receipts: TaskReceipt[]) {
  const calls = new Map<string, DispatchRun>()
  for (const run of runs) {
    if (!run.agent_call_id) continue
    if (calls.has(run.agent_call_id)) return false
    calls.set(run.agent_call_id, run)
  }
  return receipts.every(row => {
    if (row.agent_call_id === undefined) return true
    const run = calls.get(row.agent_call_id)
    if (!run) return false
    if (row.kind === 'review') return run.phase === 'review'
    if (run.task_id !== row.task_id) return false
    if (run.phase === 'task') return row.kind === (run.role === 'test_engineer' ? 'test' : 'development')
    return row.kind === run.phase
  })
}

function validBatches(
  value: unknown, tasks: PlannedTask[], rounds: number, current: unknown, completed: number[], limit: boolean,
): value is DefectBatch[] {
  if (!Array.isArray(value) || value.length < rounds || value.length > rounds + 1 ||
    limit !== (value.length === 4)) return false
  const roles = new Map(tasks.map(t => [t.id, t.role]))
  return value.every((batch, index) => {
    if (!isObject(batch)) return false
    const { test_id, target_ids, pending_ids } = batch
    if (test_id !== null && (!isTaskId(test_id) || roles.get(test_id) !== 'test_engineer')) return false
    if (!Array.isArray(target_ids) || !target_ids.length || new Set(target_ids).size !== target_ids.length ||
      !target_ids.every(id => roles.get(id) === 'backend_developer' || roles.get(id) === 'frontend_developer') ||
      !Array.isArray(pending_ids)) return false
    // 已修项按宿主调度顺序从批次头部移除，历史批次没有待修项。
    if (index < rounds) return pending_ids.length === 0
    const fixed = target_ids.length - pending_ids.length
    return fixed >= 0 && (!limit || fixed === 0) && pending_ids.length > 0 && pending_ids[0] === current &&
      pending_ids.every((id, i) => id === target_ids[fixed + i] && !completed.includes(id))
  })
}

function isDecisionRecord(value: unknown): value is DecisionRecord {
  return (
    isObject(value) &&
    isAction(value.action) &&
    isTaskId(value.expected_revision) &&
    typeof value.timestamp === 'string' &&
    Number.isFinite(Date.parse(value.timestamp)) &&
    typeof value.authorized === 'boolean' &&
    (!value.authorized || value.action === 'confirm')
  )
}

function validPreflightChecks(value: unknown, developerIds: Set<number>) {
  return value === undefined || (Array.isArray(value) && value.every((check) =>
    isObject(check) && Object.keys(check).length === 2 && isTaskId(check.task_id) &&
    developerIds.has(check.task_id) && typeof check.verified === 'boolean',
  ) && new Set(value.map(check => check.task_id)).size === value.length)
}

// 决策只绑定完整编号与本次快照。日志里的角色、状态和摘要均不参与授权。
function isTaskView(value: unknown, id: string): value is TaskView {
  if (!isObject(value) || value.request_id !== id) return false
  const { revision, status, phase, actions, tasks, timeline, question, completed_ids, task_id } = value
  if (
    (value.repair_source_request_id !== undefined &&
      (!isTaskKey(value.repair_source_request_id) || value.repair_source_request_id === id)) ||
    !isTaskId(revision) ||
    typeof status !== 'string' ||
    !Object.hasOwn(taskStatuses, status) ||
    (value.stop_reason !== null &&
      (typeof value.stop_reason !== 'string' || !Object.hasOwn(stopReasons, value.stop_reason))) ||
    typeof phase !== 'string' ||
    !Object.hasOwn(taskPhases, phase) ||
    (value.delivery_commit !== null &&
      (status !== 'completed' || phase !== 'delivery' || typeof value.delivery_commit !== 'string'
       || !/^[0-9a-f]{40}$/.test(value.delivery_commit))) ||
    ![question, value.pending_clarification, value.goal, value.scope, value.acceptance].every(
      (text) => text === null || typeof text === 'string',
    ) ||
    (status === 'waiting_confirmation'
      ? typeof question !== 'string' || !question.trim()
      : question !== null) ||
    !Array.isArray(tasks) ||
    !tasks.every(isPlannedTask) ||
    !hasValidDependencies(tasks) ||
    !Array.isArray(completed_ids) ||
    !completed_ids.every(isTaskId) ||
    !Array.isArray(actions) ||
    !actions.every(isAction) ||
    !Array.isArray(timeline) ||
    !timeline.every(isDecisionRecord) ||
    typeof value.repair_rounds !== 'number' ||
    !Number.isSafeInteger(value.repair_rounds) ||
    value.repair_rounds < 0 ||
    value.repair_rounds > 3
  )
    return false
  const ids = new Set(tasks.map((task) => task.id))
  const developerIds = new Set(tasks.filter(task =>
    task.role === 'frontend_developer' || task.role === 'backend_developer').map(task => task.id))
  return (
    (value.summary === null || typeof value.summary === 'string') &&
    (tasks.length === 0
      ? value.dispatch === null
      : isDispatchPlan(value.dispatch, ids, developerIds.size > 0)) &&
    validPreflightChecks(value.preflight_checks, developerIds) &&
    Array.isArray(value.dispatch_runs) && value.dispatch_runs.every(run => isDispatchRun(run, ids)) &&
    validHandoff(value.execution_handoff, revision) &&
    (value.recent_call === undefined || value.recent_call === null ||
      (status === 'unconfirmed' && isTaskKey(value.recent_call) &&
        value.dispatch_runs.every(run => run.agent_call_id !== value.recent_call))) &&
    Array.isArray(value.receipts) && value.receipts.every(row => isReceipt(row, ids)) &&
    validCallLinks(value.dispatch_runs, value.receipts) &&
    validBatches(value.defect_batches, tasks, value.repair_rounds, task_id, completed_ids,
      value.stop_reason === 'repair_limit') &&
    (value.defect_batches.length === value.repair_rounds || phase === 'task') &&
    (value.stop_reason !== 'repair_limit' ||
      (['waiting_confirmation', 'cancelled'].includes(status) && actions.every(action => action === 'cancel'))) &&
    completed_ids.every((number) => ids.has(number)) &&
    new Set(completed_ids).size === completed_ids.length &&
    (task_id === null
      ? completed_ids.length === ids.size
      : isTaskId(task_id) && ids.has(task_id) && !completed_ids.includes(task_id)) &&
    timeline.every(
      (entry, i) =>
        entry.expected_revision < revision &&
        (!i || entry.expected_revision > timeline[i - 1].expected_revision),
    ) &&
    new Set(actions).size === actions.length &&
    (!actions.includes('confirm') || status === 'waiting_confirmation' || status === 'ready') &&
    (!actions.includes('supplement') || (status === 'waiting_confirmation' && !tasks.length)) &&
    (!actions.includes('cancel') || ['waiting_confirmation', 'ready', 'unconfirmed'].includes(status)) &&
    (value.pending_clarification === null || actions.includes('supplement')) &&
    value.requires_execution_authorization === (actions.includes('confirm') && tasks.length > 0) &&
    (!tasks.length ||
      [value.goal, value.scope, value.acceptance].every((s) => typeof s === 'string' && s.trim())) &&
    (actions.length
      ? typeof value.decision_token === 'string' && !!value.decision_token.trim()
      : value.decision_token === null)
  )
}

const readOptions = { mode: 'same-origin', cache: 'no-store', redirect: 'error' } as const

export async function readTaskIds(signal: AbortSignal) {
  const response = await fetch('/api/tasks', { ...readOptions, signal })
  if (response.status !== 200) throw Error()
  const ids: unknown = await response.json()
  if (!Array.isArray(ids) || !ids.every(isTaskKey)) throw Error()
  return new Set(ids)
}

export async function readTaskSummaries(signal: AbortSignal): Promise<Map<string, string>> {
  const response = await fetch('/api/tasks/summaries', { ...readOptions, signal })
  if (response.status !== 200) throw Error()
  const data: unknown = await response.json()
  return summaryMap(data)
}

function summaryMap(data: unknown) {
  if (!isObject(data)) throw Error()
  const summaries = new Map<string, string>()
  for (const [id, text] of Object.entries(data)) {
    if (!isTaskKey(id) || typeof text !== 'string' || !text.trim()) throw Error()
    summaries.set(id, text)
  }
  return summaries
}

export type TaskHistoryStatus = {
  revision: number
  status: keyof typeof taskStatuses
  delivered: boolean
}

export async function readTaskHistory(signal: AbortSignal): Promise<{
  summaries: ReadonlyMap<string, string>
  states?: ReadonlyMap<string, TaskHistoryStatus>
}> {
  const response = await fetch('/api/tasks/summaries', {
    ...readOptions, signal, headers: { Accept: 'application/vnd.jobpilot.task-history+json' },
  })
  if (response.status !== 200) throw Error()
  const data: unknown = await response.json()
  if (!isObject(data) || !Object.hasOwn(data, 'states')) return { summaries: summaryMap(data) }
  if (Object.keys(data).length !== 2 || !isObject(data.states)) throw Error()
  const states = new Map<string, TaskHistoryStatus>()
  for (const [id, record] of Object.entries(data.states)) {
    if (!isTaskKey(id) || !isObject(record) || Object.keys(record).length !== 3
      || !isTaskId(record.revision) || typeof record.status !== 'string'
      || !Object.hasOwn(taskStatuses, record.status) || typeof record.delivered !== 'boolean'
      || (record.delivered && record.status !== 'completed')) throw Error()
    states.set(id, {
      revision: record.revision, status: record.status as TaskHistoryStatus['status'], delivered: record.delivered,
    })
  }
  return { summaries: summaryMap(data.summaries), states }
}

export class TaskReadError extends Error {
  readonly status: number
  readonly missingHistory: boolean

  constructor(status: number, missingHistory = false) {
    super()
    this.status = status
    this.missingHistory = missingHistory
  }
}

export async function readTask(id: string, signal: AbortSignal) {
  if (!isTaskKey(id)) throw Error()
  const response = await fetch('/api/tasks/' + id, { ...readOptions, signal })
  if (response.status !== 200) throw new TaskReadError(response.status,
    response.status === 503 && response.headers.get('X-JobPilot-Snapshot') === 'missing-dispatch-history')
  const view: unknown = await response.json()
  if (!isTaskView(view, id)) throw Error()
  return view
}

export function clarificationLength(task: TaskView, draft: string) {
  return Array.from([task.pending_clarification, draft.trim()].filter(Boolean).join('\n')).length
}

export function makeDecision(task: TaskView, action: DecisionAction, draft: string, authorized: boolean) {
  if (!task.actions.includes(action) || !task.decision_token) return
  const base = { action, expected_revision: task.revision }
  if (action === 'cancel') return base
  const clarification = draft.trim()
  if (clarificationLength(task, draft) > 4096) return
  if (action === 'supplement') return clarification ? { ...base, clarification } : undefined
  if (task.requires_execution_authorization) {
    return authorized && !clarification ? { ...base, authorize_execution: true } : undefined
  }
  // 已有补充时，新增文字须先追加保存。不能忽略草稿或把两份答复同时提交。
  if (clarification && (task.pending_clarification || !task.question)) return
  if (task.question && !task.pending_clarification && !clarification) return
  return { ...base, authorize_execution: false, ...(clarification && { clarification }) }
}

const rejected: Record<number, string> = {
  400: '请求格式错误',
  403: '来源、版本令牌或权限不允许此次操作',
  404: '未找到原任务',
  409: '版本、答复或任务状态已冲突',
  415: '请求格式不支持',
  422: '请核对操作与必填内容',
}

export async function sendDecision(
  task: TaskView,
  action: DecisionAction,
  draft: string,
  authorized: boolean,
) {
  const body = makeDecision(task, action, draft, authorized)
  if (!isTaskKey(task.request_id) || !body || !task.decision_token) throw Error()
  const response = await fetch('/api/tasks/' + task.request_id + '/decisions', {
    ...readOptions,
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-JobPilot-Decision': task.decision_token },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(15000),
  })
  // 不回显后端错误正文。超时、存储异常或回执不符都不能判为操作未发生。
  if (rejected[response.status])
    return { error: true, text: '操作失败，' + rejected[response.status] + '。请核对原任务。' }
  if (response.status !== (action === 'confirm' ? 202 : 200)) throw Error()
  const receipt: unknown = await response.json()
  if (
    !isObject(receipt) ||
    receipt.request_id !== task.request_id ||
    receipt.action !== action ||
    receipt.revision !== task.revision + 1 ||
    !(action === 'confirm'
      ? receipt.status === 'ready'
      : action === 'supplement'
        ? receipt.status === 'waiting_confirmation'
        : receipt.status === 'cancelled' || receipt.status === 'cancel_requested')
  )
    throw Error()
  const text = {
    confirm: '确认已受理，请以原任务后续进度为准。',
    supplement: '补充已保存，仍需确认才能继续。',
    cancel: '已取消后续步骤，已执行的操作不会回滚。',
  }
  return { error: false, text: text[action] }
}
