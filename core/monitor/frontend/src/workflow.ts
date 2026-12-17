import { roles, stateText } from './labels.ts'
import { isRequestId } from './request-link.ts'
import type { LogEvent, State } from './trace.ts'

export const stageNames = {
  intent: '意图识别',
  enhancement: '需求增强',
  validation: '合理性验证',
  document: '需求文档',
  breakdown: '任务拆分',
  prioritization: '优先级与依赖',
  development: '开发',
  testing: '测试',
  review: '审查',
  delivery: '交付',
}
export type StageKey = keyof typeof stageNames
export const documentFields = {
  goal: '具体目标',
  scope: '范围与限制',
  acceptance: '验收标准',
  questions: '待澄清',
  reverse: '反向验证',
  counterexample: '反例',
  conflict: '冲突检查',
  feasibility: '可行性',
}
export const statusLabels = {
  pending: '待处理',
  running: stateText.running,
  completed: stateText.success,
  blocked: '受阻',
  failed: stateText.failed,
  skipped: '已跳过',
  unknown: stateText.unknown,
}
type Result = { status: keyof typeof statusLabels; summary?: string }
type Document = Partial<Record<keyof typeof documentFields, string>>
export type PlannedTask = {
  id: number
  title: string
  role: string
  priority: 'P0' | 'P1' | 'P2'
  dependsOn: number[]
  acceptance: string
}
export type Workflow = {
  request_id: string
  stages: (Result & { stage: StageKey })[]
  document?: Document
  tasks?: (PlannedTask & Result)[]
}
export type Workflows = ReadonlyMap<string, Workflow | null>

export function statusTone(status: Result['status']): State {
  if (status === 'completed') return 'success'
  return status === 'pending' || status === 'skipped' ? 'unknown' : status
}

export function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isResult(item: unknown, fields: string[]): item is Result & Record<string, unknown> {
  return (
    isObject(item) &&
    Object.keys(item).every((field) => field === 'status' || field === 'summary' || fields.includes(field)) &&
    typeof item.status === 'string' &&
    Object.hasOwn(statusLabels, item.status) &&
    (item.summary === undefined || typeof item.summary === 'string')
  )
}

export function isTaskId(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0
}

const taskFields = ['id', 'title', 'role', 'priority', 'dependsOn', 'acceptance']

export function isPlannedTask(value: unknown): value is PlannedTask {
  if (!isObject(value)) return false
  const { id, title, role, priority, dependsOn, acceptance } = value
  return (
    isTaskId(id) &&
    typeof title === 'string' &&
    !!title.trim() &&
    typeof role === 'string' &&
    Object.hasOwn(roles, role) &&
    (priority === 'P0' || priority === 'P1' || priority === 'P2') &&
    typeof acceptance === 'string' &&
    !!acceptance.trim() &&
    Array.isArray(dependsOn) &&
    dependsOn.every(isTaskId)
  )
}

export function hasValidDependencies(tasks: PlannedTask[]) {
  const ids = new Set(tasks.map((task) => task.id))
  return (
    ids.size === tasks.length &&
    tasks.every(
      ({ id, dependsOn }) =>
        new Set(dependsOn).size === dependsOn.length && dependsOn.every((ref) => ref !== id && ids.has(ref)),
    )
  )
}

// 只核对用于展示的数据结构和引用，不在浏览器计算调度次序或判定可执行性。
function isWorkflow(value: Record<string, unknown>): value is Workflow {
  const { stages, document, tasks } = value
  if (!Object.keys(value).every((key) => ['request_id', 'stages', 'document', 'tasks'].includes(key)))
    return false
  if (
    !Array.isArray(stages) ||
    !stages.every(
      (item) =>
        isResult(item, ['stage']) && typeof item.stage === 'string' && Object.hasOwn(stageNames, item.stage),
    ) ||
    new Set(stages.map((item) => item.stage)).size !== stages.length
  )
    return false
  if (
    document !== undefined &&
    (!isObject(document) ||
      !Object.entries(document).every(
        ([key, text]) => Object.hasOwn(documentFields, key) && typeof text === 'string',
      ))
  )
    return false
  return (
    tasks === undefined ||
    (Array.isArray(tasks) &&
      tasks.every((task) => isResult(task, taskFields) && isPlannedTask(task)) &&
      hasValidDependencies(tasks))
  )
}

// 流程随同一条 SSE 推送，独立于可导出的日志。增量按完整请求编号替换，不拼接两版计划。
export function readWorkflows(rows: unknown, events: LogEvent[], previous?: Workflows): Workflows {
  if (rows === undefined && !previous?.size) return new Map()
  const visible = new Set(events.map((event) => event.request_id).filter(isRequestId))
  const next = new Map<string, Workflow | null>()
  if (rows !== undefined && !Array.isArray(rows)) {
    for (const id of visible) next.set(id, null)
    return next
  }
  for (const row of rows ?? []) {
    if (!isObject(row) || typeof row.request_id !== 'string' || !visible.has(row.request_id)) continue
    const id = row.request_id
    next.set(id, !next.has(id) && isWorkflow(row) ? row : null)
  }
  previous?.forEach((value, id) => {
    if (!next.has(id) && visible.has(id)) next.set(id, value)
  })
  return next
}
