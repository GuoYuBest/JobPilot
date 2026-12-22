import { intentName, roleName, stateText } from './labels.ts'
import { stopReasons, type TaskView } from './task-api.ts'
import type { LogEvent, State, Trace } from './trace.ts'
import { stageNames, statusLabels, statusTone, type StageKey, type Workflow } from './workflow.ts'

type Progress = { state: State; label: string; detail: string }
const absent: Progress = { state: 'unknown', label: '未记录', detail: '当前请求没有可核对的阶段记录。' }

// 标题、依赖及完成回执只取自同一版原任务。日志仅用于核对当前项是否仍在运行。
export function planRows(task: TaskView, live?: Workflow | null): NonNullable<Workflow['tasks']> {
  const active = live?.request_id === task.request_id
    ? live.tasks?.find(row => row.id === task.task_id && row.status === 'running')
    : undefined
  return task.tasks.map(item => {
    if (task.completed_ids.includes(item.id))
      return { ...item, status: 'completed', summary: '已保存完成回执' }
    if (item.id === task.task_id) {
      if (task.stop_reason && task.stop_reason !== 'unknown_result')
        return { ...item, status: 'unknown', summary: stopReasons[task.stop_reason] }
      if (task.status === 'unconfirmed') {
        const running = task.recent_call === undefined && active?.role === item.role &&
          active.priority === item.priority && active.dependsOn.join() === item.dependsOn.join()
        return running
          ? { ...item, status: 'running', summary: '等待本轮完成回执' }
          : { ...item, status: 'unknown', summary: '尚无本轮完成回执' }
      }
      if (task.status === 'failed' || task.status === 'blocked') return { ...item, status: task.status }
    }
    if (task.status === 'cancelled' || task.status === 'cancel_requested')
      return { ...item, status: 'unknown', summary: '已取消后续步骤' }
    return { ...item, status: 'pending' }
  })
}

function intentProgress(trace: Trace, invocation: LogEvent[]): Progress {
  const step = trace.steps.find((s) => s.kind === 'intent')
  const stop = invocation.find((e) => /^intent\.(clarify|blocked|unavailable|unsupported)$/.test(e.event))
  if (stop)
    return {
      state: 'blocked',
      label: stop.event === 'intent.clarify' ? '待澄清' : '受阻',
      detail: stop.message,
    }
  if (step?.state === 'failed')
    return { state: 'failed', label: '失败', detail: '意图识别失败，请查看事件日志。' }
  if (trace.intent) {
    const label = intentName(trace.intent)
    const blocked = trace.intent === 'clarify' || trace.intent === 'unsupported'
    return { state: blocked ? 'blocked' : 'success', label, detail: '识别结果为' + label + '。' }
  }
  if (!step) return absent
  if (step.state === 'running')
    return { state: 'running', label: '运行中', detail: '正在识别本次请求的意图。' }
  return { state: 'unknown', label: '未确认', detail: '暂未收到有效的意图识别结果。' }
}

// 没有流程快照时，角色事件仅证明角色活动。只读答复、角色回执和交付验收分开显示。
function roleProgress(trace: Trace, invocation: LogEvent[], roles: string[], review = false): Progress {
  if (review ? !['discussion', 'draft'].includes(trace.intent ?? '') : trace.intent !== 'execution')
    return absent
  const authorized = invocation.find(
    (e) => e.event === 'request.started' || e.event === 'request.resumed',
  )?.authorized
  const states: State[] = []
  const details: string[] = []
  for (const role of roles) {
    const step = trace.steps.find((s) => s.kind === 'agent' && s.role === role)
    if (!step && !trace.candidateRoles.includes(role)) continue
    let state = step?.state ?? 'unknown'
    const reports = invocation.filter((e) => e.role === role && e.event === 'execution.report')
    const called = invocation.some((e) => e.role === role && e.event === 'agent.started')
    if (state !== 'failed' && state !== 'blocked') {
      if (!called || (!review && authorized !== true)) state = 'unknown'
      else if (state === 'success' && review && trace.status !== 'routed') state = 'unknown'
      else if (
        state === 'success' &&
        !review &&
        (reports.length !== 1 || reports[0].status !== 'completed')
      ) {
        state = 'unknown'
      }
    }
    const label = state === 'success' ? (review ? '已答复' : '回执为完成') : stateText[state]
    const reason = step?.events.find((e) => e.event.endsWith('.failed') || e.event === 'execution.invalid')
    const info = state === 'failed' && reason ? reason.message : !called ? '未见调用记录' : label
    details.push(roleName(role) + ' · ' + info)
    states.push(state)
  }
  if (!states.length) return absent
  const state =
    (['failed', 'blocked', 'running', 'unknown'] as const).find((s) => states.includes(s)) ?? 'success'
  const label = state === 'success' ? (review ? '已答复' : '已回执') : stateText[state]
  return { state, label, detail: details.join('，') }
}

// 阶段与子任务共用同一展示规则，不改写后端快照。
export function visibleResult(status: keyof typeof statusLabels, summary?: string, idleSince?: string) {
  if (idleSince && status === 'running') return {
    state: 'unknown' as const, label: '待核实', stale: true,
    detail: '超过 5 分钟未收到新进展，当前结果待核实。',
  }
  return { state: statusTone(status), label: statusLabels[status], stale: false, detail: summary ?? '' }
}

export function developmentProgress(trace: Trace, workflow?: Workflow | null) {
  // 旧授权、答复和回执只保留在历史事件中，不用于判断恢复后的这次调用。
  const resumed = trace.events.map((e) => e.event).lastIndexOf('request.resumed')
  const invocation = resumed < 0 ? trace.events : trace.events.slice(resumed)
  const observed: Partial<Record<StageKey, Progress>> = {
    intent: intentProgress(trace, invocation),
    development: roleProgress(trace, invocation, ['backend_developer', 'frontend_developer']),
    testing: roleProgress(trace, invocation, ['test_engineer']),
    review: roleProgress(trace, invocation, ['code_reviewer'], true),
  }
  return (Object.keys(stageNames) as StageKey[]).map((key) => {
    const result = workflow?.request_id === trace.id && workflow.stages.find((item) => item.stage === key)
    const progress = result
      ? visibleResult(result.status, result.summary || statusLabels[result.status], trace.idleSince)
      : { stale: false, ...(observed[key] ?? absent) }
    return { key, name: stageNames[key], ...progress }
  })
}
