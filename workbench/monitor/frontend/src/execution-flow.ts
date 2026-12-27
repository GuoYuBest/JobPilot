import type { XYPosition } from '@xyflow/react'
import { developmentProgress } from './development-progress.ts'
import type { TaskView } from './task-api.ts'
import { buildTraces, type AgentCall, type Step, type Trace } from './trace.ts'
import type { StageKey, Workflow } from './workflow.ts'

export type FlowStep = Step & { activity?: 'live' | 'stale' | 'observed'; run?: TaskView['dispatch_runs'][number] }
export type FlowColumn = { id: string; steps: FlowStep[] }
export const stride = 194
export type Positions = Record<string, XYPosition>

// 只在画布合并相邻编号调用。详情、回执、时间线和工具归属仍使用各自的编号。
export function stageColumns(stages: readonly FlowStep[]): FlowColumn[] {
  const columns: FlowColumn[] = []
  for (const step of stages) {
    const column = columns.at(-1)
    const first = column?.steps[0]
    if (column && first?.agentCallId && step.agentCallId
      && first.kind === 'agent' && step.kind === 'agent' && step.role && first.role === step.role) {
      column.steps.push(step)
    } else {
      columns.push({ id: step.id, steps: [step] })
    }
  }
  return columns
}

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
  steps: Step[]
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

export function recentTaskActivity(task: TaskView, trace?: Trace) {
  if (!trace || trace.id !== task.request_id || trace.status || trace.state !== 'running'
    || task.status !== 'unconfirmed' || (task.stop_reason && task.stop_reason !== 'unknown_result')) return
  return trace.calls.find(call => call.id === task.recent_call && call.state === 'running')
}

export function persistedTrace(trace: Trace, task?: TaskView): Trace {
  const status = task?.status
  const state = status === 'completed' ? 'success'
    : status === 'failed' ? 'failed'
    : status && ['blocked', 'waiting_confirmation', 'cancel_requested', 'cancelled'].includes(status) ? 'blocked'
    : 'unknown'
  return { ...trace, status, state,
    steps: trace.steps.map(step => step.kind === 'result' ? { ...step, state } : step) }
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
export function stepEvidence(step: Step, trace: Trace, workflow?: Workflow | null, task?: TaskView) {
  // 流程快照只有最近一轮，不能用它覆盖历史调用的独立结果。
  if (step.call) return []
  const keys = stageKeys(step)
  if (!keys.length) return []
  return developmentProgress(trace, workflow).filter(s => keys.includes(s.key) && s.label !== '未记录')
    .map(stage => {
      if (task?.recent_call === undefined) return stage
      if (stage.key === 'delivery') {
        return task.delivery_commit ? { ...stage, state: 'success' as const, label: '已核验交付', detail: '' }
          : { ...stage, state: 'unknown' as const,
            label: task.status === 'completed' ? '待交付核验' : '未确认', detail: '' }
      }
      return stage.state === 'running'
        ? { ...stage, state: 'unknown' as const, label: '待核实', detail: '尚无当前步骤的可核实活动。' }
        : stage
    })
}

function currentId(trace: Trace, calls: LinkedCall[], workflow?: Workflow, task?: TaskView) {
  if (task?.recent_call !== undefined) {
    const activity = recentTaskActivity(task, trace)
    return activity && 'call-' + activity.id
  }
  if (trace.status || (trace.state !== 'running' && !trace.idleSince)) return
  if (task && task.status !== 'unconfirmed' && task.status !== 'ready') return
  if (task?.stop_reason && task.stop_reason !== 'unknown_result') return
  if (trace.events.at(-1)?.event === 'request.resumed') return 'request'
  // 流程快照可能晚于事件。已落盘、已结束或前一轮的调用不能被角色级进度重新点亮。
  if (calls.length) {
    for (let i = trace.events.length - 1; i >= 0; i--) {
      const row = trace.events[i]
      if (row.event === 'request.resumed' || row.event === 'request.confirmed') return
      if (row.event !== 'agent.started') continue
      if (!row.agent_call_id) return
      const call = calls.find(c => c.id === row.agent_call_id)
      if (!call?.activity || call.run || call.activity.events.some(e =>
        e.event.startsWith('chain.') || e.event === 'execution.report' || e.event === 'agent.defects' ||
        e.event === 'execution.invalid')) return
      return 'call-' + call.id
    }
    return
  }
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

type LinkedCall = ExecutionFlow['calls'][number]

function callLabel(call: LinkedCall, task?: TaskView) {
  const { run, receipts, activity } = call
  if (!run || !task) return activity?.calledAt ? '实际调用' : '调用片段'
  const prefix = run.task_id ? 'T' + run.task_id + ' · ' : ''
  const round = receipts[0]?.round
  const batch = round && round > 0 ? '第' + round + '轮' : ''
  // 一批中可有多个开发和测试项。首次审查也可能在多次测试退回之后。
  const prior = task.dispatch_runs.slice(0, task.dispatch_runs.indexOf(run))
  switch (run.phase) {
    case 'document': return '需求文档'
    case 'breakdown': return '任务拆分'
    case 'repair': return prefix + batch + '修复'
    case 'review': {
      const reviews = prior.filter(item => item.phase === 'review').length
      return reviews ? '第' + reviews + '次复审' : '首次审查'
    }
    case 'task':
      if (run.role !== 'test_engineer') return prefix + '首次开发'
      return prefix + '独立测试'
    case 'test':
      return prefix + (prior.some(item => item.phase === 'test' && item.task_id === run.task_id)
        ? batch + '复测' : '首测')
  }
}

function callResult({ id, run, receipts, activity }: LinkedCall, trace: Trace, task?: TaskView): {
  state: Step['state']; result: string
} {
  if (activity?.state === 'failed') return { state: 'failed', result: '失败' }
  if (receipts.some(row => row.kind === 'review') || activity?.events.some(e => e.event === 'agent.defects'))
    return { state: 'blocked', result: '发现缺陷' }
  if (activity?.state === 'blocked') return { state: 'blocked', result: '受阻' }
  if (task && run && (run.phase === 'document' || run.phase === 'breakdown')) {
    // 快照只保留最新规划成果。无编号的后续调用也会使前一轮失去归属依据。
    const latest = task.dispatch_runs.filter(row => row.phase === run.phase).at(-1)
    const unknown = { state: 'unknown', result: '未确认' } as const
    if (latest !== run || run.role !== 'project_manager') return unknown
    // 有同号日志却未能关联，可能是角色冲突或重复启动，不能按纯快照处理。
    if (!activity && trace.events.some(e => e.agent_call_id === id)) return unknown
    if (task.phase === 'document' && run.phase === 'document') {
      if (task.status === 'waiting_confirmation') return { state: 'blocked', result: '待澄清' }
      if (task.status === 'blocked') return { state: 'blocked', result: '受阻' }
    }
    // TaskState.phase 由已校验的文档和计划计算。规划不产生 execution.report。
    if (task.phase === 'intent' || task.phase === 'document' ||
      !task.goal?.trim() || !task.scope?.trim() || !task.acceptance?.trim()) return unknown
    if (run.phase === 'document') return { state: 'success', result: '文档已保存' }
    if (task.phase !== 'breakdown' && task.dispatch && task.tasks.length)
      return { state: 'success', result: '计划已保存' }
    return unknown
  }
  const reported = activity?.events.some(e => e.event === 'execution.report' && e.status === 'completed')
  if (reported && !receipts.length) {
    if (run?.phase === 'review' && task?.status === 'completed' && task.phase === 'delivery')
      return { state: 'success', result: '审查通过' }
    return { state: 'unknown', result: '角色报告完成' }
  }
  if (activity?.state === 'success')
    return { state: 'success', result: reported ? '已签收' : '已答复' }
  // 任务接口的回执正文没有状态字段，不能从文字、后续阶段或整个请求结果推断通过。
  return { state: 'unknown', result: receipts.length ? '已存回执' : '未确认' }
}

function callStages(calls: LinkedCall[], trace: Trace, roles: Step[], task?: TaskView): FlowStep[] {
  const byRole = new Set(calls.map(call => call.role))
  const numbered: FlowStep[] = calls.map(call => {
    const { state, result } = callResult(call, trace, task)
    const activity = call.activity
    return {
      ...activity, kind: 'agent', id: 'call-' + call.id, role: call.role, run: call.run,
      agentCallId: call.id, call: { label: callLabel(call, task), result },
      state, startedAt: activity?.startedAt ?? '', events: activity?.events ?? [],
    }
  })
  // 同一请求可能从旧版本恢复。只聚合未编号的旧事件，不把准备、调度事件算作额外调用。
  const legacyRoles = new Set(task?.dispatch_runs.filter(r => !r.agent_call_id).map(r => r.role))
  for (const row of trace.events) {
    if (row.agent_call_id || !row.role || row.stage === 'intent') continue
    // 滚动窗口可能从旧调用中间开始，工具、用量和回执仍需独立的日志入口。
    if (/^(turn|chain|model|tool|codex|gemma|stream)\./.test(row.event) ||
      ['agent.started', 'agent.empty', 'agent.defects', 'execution.report', 'execution.invalid']
        .includes(row.event)) legacyRoles.add(row.role)
  }
  const prior: FlowStep[] = []
  if (legacyRoles.size) {
    const legacy = buildTraces(trace.events.filter(row => !row.agent_call_id))[0]
    for (const role of legacyRoles) {
      const step = legacy?.steps.find(s => s.role === role && s.kind === 'agent')
      prior.push({
        kind: 'agent', role, id: 'agent-' + role, events: [], startedAt: '', ...step,
        state: step?.state === 'running' ? 'unknown' : step?.state ?? 'unknown',
        call: { label: '未分轮', result: '旧记录' },
      })
    }
  }
  const planned = roles.filter(s => s.role && !byRole.has(s.role) && !legacyRoles.has(s.role))
  return [...prior, ...numbered, ...planned]
}

// 无编号请求沿用角色聚合和回向箭头；有编号时按实际调用拆分，未执行的角色保留计划位置。
export function executionFlow(
  observed: Trace, snapshot?: Workflow | null, saved?: TaskView, connected = true,
): ExecutionFlow {
  const workflow = snapshot?.request_id === observed.id ? snapshot : undefined
  const task = saved?.request_id === observed.id ? saved : undefined
  const trace = task?.recent_call === undefined ? observed : persistedTrace(observed, task)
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
  const calls = linkCalls(trace, task)
  const orderedSteps = [
    ...steps.filter(s => s.kind === 'request'),
    ...(calls.length ? callStages(calls, trace, orderedAgents, task) : orderedAgents),
    ...steps.filter(s => (s.kind === 'agent' && !s.role) || s.kind === 'result'),
  ]
  const id = connected ? currentId(observed, calls, workflow, task) : undefined
  const stages: FlowStep[] = orderedSteps.map(step => {
    if (step.id === id && !['failed', 'blocked'].includes(step.state)) {
      if (task?.recent_call !== undefined) return { ...step, activity: 'observed', state: 'unknown' }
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
    if (event.agent_call_id && calls.length) {
      previous = undefined
      continue
    }
    const target = 'agent-' + event.role
    if (previous && (rank.get(previous) ?? -1) > (rank.get(target) ?? Infinity))
      links.set(previous + ':' + target, { source: previous, target })
    previous = target
  }
  const owners = new Map(calls.flatMap(c => c.activity?.tools.map(t => [t.id, 'call-' + c.id] as const) ?? []))
  const tools = trace.steps.filter(step => step.kind === 'tool').map(step => {
    if (!calls.length) {
      const parentId = step.parentId === 'intent' ? undefined : step.parentId
      const state = task?.recent_call !== undefined && step.state === 'running' ? 'unknown' : step.state
      return { ...step, parentId, state }
    }
    const previous = step.parentId ?? (step.role ? 'agent-' + step.role : undefined)
    const parentId = owners.get(step.id) ?? (!step.agentCallId && previous && rank.has(previous)
      ? previous : undefined)
    return { ...step, parentId, state: step.state === 'running' && (parentId !== id || task?.recent_call !== undefined)
      ? 'unknown' as const : step.state }
  })
  return { stages, steps: [...stages, ...tools], calls, current: stages.find(s => s.activity), returns: [...links.values()] }
}
