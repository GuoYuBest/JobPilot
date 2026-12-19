import type { XYPosition } from '@xyflow/react'
import { developmentProgress } from './development-progress.ts'
import type { TaskView } from './task-api.ts'
import type { AgentCall, Step, Trace } from './trace.ts'
import type { StageKey, Workflow } from './workflow.ts'

export type FlowStep = Step & { activity?: 'live' | 'stale' }
export const stride = 194
export type Positions = Record<string, XYPosition>

// 拖动位置不决定业务顺序。给相邻列的卡片、箭头和工具分支留出最小间距。
export function spaceColumns(ids: string[], positions: Positions, anchor?: string): Positions {
  const result: Positions = {}
  const pivot = Math.max(0, ids.indexOf(anchor ?? ''))
  for (let i = 0; i < ids.length; i++) {
    const id = ids[i]
    const point = positions[id] ?? { x: i * stride, y: 0 }
    result[id] = { ...point }
  }
  for (let i = pivot - 1; i >= 0; i--) {
    const point = result[ids[i]]
    point.x = Math.min(point.x, result[ids[i + 1]].x - stride)
  }
  for (let i = pivot + 1; i < ids.length; i++) {
    const point = result[ids[i]]
    point.x = Math.max(point.x, result[ids[i - 1]].x + stride)
  }
  return result
}

export type ExecutionFlow = {
  stages: FlowStep[]
  calls: {
    id: string
    role: string
    activity?: AgentCall
    run?: TaskView['dispatch_runs'][number]
    receipts: TaskView['receipts']
  }[]
  current?: FlowStep
  returns: { source: string; target: string }[]
}

// 日志窗口和任务快照可以分别缺失。仅用当前请求内的宿主编号关联，不按角色顺序补配。
function linkCalls(trace: Trace, task?: TaskView) {
  const calls = new Map<string, ExecutionFlow['calls'][number]>()
  for (const run of task?.dispatch_runs ?? []) {
    const id = run.agent_call_id
    if (id) calls.set(id, { id, role: run.role, run, receipts: [] })
  }
  for (const receipt of task?.receipts ?? []) {
    if (receipt.agent_call_id) calls.get(receipt.agent_call_id)?.receipts.push(receipt)
  }
  for (const activity of trace.calls) {
    const { id, role } = activity
    const saved = calls.get(id)
    if (!saved) calls.set(id, { id, role, activity, receipts: [] })
    else if (saved.role === role) saved.activity = activity
  }
  return [...calls.values()]
}
const managerStages: StageKey[] = ['enhancement', 'validation', 'document', 'breakdown', 'prioritization']

function stageKeys(step: Step): StageKey[] {
  if (step.kind === 'intent') return ['intent']
  if (step.kind === 'result') return ['delivery']
  if (step.kind !== 'agent') return []
  if (step.role === 'project_manager') return managerStages
  if (step.role === 'test_engineer') return ['testing']
  if (step.role === 'code_reviewer') return ['review']
  return ['development']
}

// 阶段依据跟随选中的角色，不另画一条流程，也不据此授予执行权限。
export function stepEvidence(step: Step, trace: Trace, workflow?: Workflow | null) {
  const keys = stageKeys(step)
  if (!keys.length) return []
  return developmentProgress(trace, workflow).filter(s => keys.includes(s.key) && s.label !== '未记录')
}

function currentId(trace: Trace, workflow?: Workflow, task?: TaskView) {
  if (trace.status || (trace.state !== 'running' && !trace.idleSince)) return
  if (task && task.status !== 'unconfirmed' && task.status !== 'ready') return
  if (task?.stop_reason && task.stop_reason !== 'unknown_result') return
  if (trace.events.at(-1)?.event === 'request.resumed') return 'request'
  const running = workflow?.stages.find(s => s.status === 'running')
  const active = workflow?.tasks?.find(t => t.status === 'running')
  const next = task?.tasks.find(t => t.id === task.task_id)
  if (active && (!task || (next?.id === active.id && next.role === active.role)))
    return 'agent-' + active.role
  if (running && managerStages.includes(running.stage)) return 'agent-project_manager'
  if (running?.stage === 'review') return 'agent-code_reviewer'
  if (running?.stage === 'intent') return 'intent'
  if (task?.status === 'unconfirmed' && next && trace.idleSince) return 'agent-' + next.role
  // 没有流程快照时只跟随本轮最近的启动，不沿用前一轮角色状态。
  for (let i = trace.events.length - 1; i >= 0; i--) {
    const row = trace.events[i]
    if (row.event === 'agent.started' && row.role) return 'agent-' + row.role
    if (row.event === 'request.started' || row.event === 'request.resumed') return 'request'
    if (row.event === 'execution.report' || row.event === 'chain.completed'
      || row.event === 'chain.failed' || row.event === 'request.confirmed') return
    if (row.stage === 'intent' || row.event.startsWith('intent.')) return 'intent'
  }
}

// 角色节点按首次调用排列，同一角色重入时保留回向箭头。未调用的计划项不伪造事件和时间。
export function executionFlow(
  trace: Trace, snapshot?: Workflow | null, saved?: TaskView, connected = true,
): ExecutionFlow {
  const workflow = snapshot?.request_id === trace.id ? snapshot : undefined
  const task = saved?.request_id === trace.id ? saved : undefined
  const steps = trace.steps.filter(s => s.kind !== 'tool')
  const agents = new Map(steps.filter(s => s.kind === 'agent').map(s => [s.id, s]))
  const roles = new Set<string>()
  const hasStage = (keys: StageKey[]) => workflow?.stages.some(s => keys.includes(s.stage) && s.status !== 'skipped')
  if (agents.has('agent-project_manager') || hasStage(managerStages)) roles.add('project_manager')
  for (const role of trace.calledRoles) roles.add(role)
  const plan = task?.tasks ?? workflow?.tasks ?? []
  // 流程给出调度顺序，原任务按编号排列。只在编号及角色一致时使用流程顺序。
  const ordered = workflow?.tasks?.length === plan.length
    && workflow.tasks.every(row => plan.some(t => t.id === row.id && t.role === row.role))
    ? workflow.tasks : plan
  for (const row of ordered) roles.add(row.role)
  for (const step of agents.values()) if (step.role && step.role !== 'code_reviewer') roles.add(step.role)
  if (agents.has('agent-code_reviewer') || hasStage(['review'])) roles.add('code_reviewer')
  const orderedAgents: Step[] = [...roles].map(role => {
    const id = 'agent-' + role
    return agents.get(id) ?? { kind: 'agent', id, role, state: 'unknown', events: [], startedAt: '' }
  })
  const orderedSteps = [
    ...steps.filter(s => s.kind === 'request' || s.kind === 'intent'),
    ...orderedAgents,
    ...steps.filter(s => (s.kind === 'agent' && !s.role) || s.kind === 'result'),
  ]
  const id = connected ? currentId(trace, workflow, task) : undefined
  const stages: FlowStep[] = orderedSteps.map(step => {
    if (step.id === id && !['failed', 'blocked'].includes(step.state)) {
      return trace.idleSince
        ? { ...step, activity: 'stale', state: 'unknown' }
        : { ...step, activity: 'live', state: 'running' }
    }
    return step.state === 'running' ? { ...step, state: 'unknown' } : step
  })
  const links = new Map<string, { source: string; target: string }>()
  const rank = new Map(stages.map((step, i) => [step.id, i]))
  let previous: string | undefined
  for (const event of trace.events) {
    if (event.event !== 'agent.started' || !event.role) continue
    const target = 'agent-' + event.role
    if (previous && (rank.get(previous) ?? -1) > (rank.get(target) ?? Infinity))
      links.set(previous + ':' + target, { source: previous, target })
    previous = target
  }
  return { stages, calls: linkCalls(trace, task), current: stages.find(s => s.activity), returns: [...links.values()] }
}
