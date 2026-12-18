export type LogEvent = {
  timestamp: string
  request_id: string
  level: string
  event: string
  message: string
  model?: string
  model_source?: 'requested' | 'configured'
  entry?: 'chat' | 'manual'
  request_summary?: string
  role?: string
  stage?: string
  intent?: string
  status?: string
  tool?: string
  tool_name?: string
  tool_action?: string
  failure_reason?: string
  item_id?: string
  sandbox?: string
  authorized?: boolean
  elapsed_ms?: number
  exit_code?: number
  file_count?: number
  input_tokens?: number
  cached_input_tokens?: number
  output_tokens?: number
  reasoning_output_tokens?: number
  cache_write_input_tokens?: number
  role_count?: number
}

export type State = 'success' | 'running' | 'failed' | 'blocked' | 'unknown'

type Timeline = {
  id: string
  state: State
  events: LogEvent[]
  startedAt: string
  elapsedMs?: number
  inputTokens?: number
  outputTokens?: number
}

export type Step = Timeline & {
  kind: 'request' | 'intent' | 'agent' | 'tool' | 'result'
  role?: string
  parentId?: string
  calledAt?: string
  toolName?: string
  toolAction?: string
  toolType?: string
}

export type Trace = Timeline & {
  entry?: LogEvent['entry']
  idleSince?: string
  requestSummary?: string
  originalSummary?: string
  status?: string
  intent?: string
  // 全部出现过的角色仅用于检索，候选和调用分别以对应事件为准。
  roles: string[]
  candidateRoles: string[]
  calledRoles: string[]
  steps: Step[]
  toolCount: number
  failedTools: number
}

// 缺少终态时，长时间没有日志只能判定为未知，不推断成功、失败或一直运行。
const IDLE_MS = 5 * 60_000

function outcome(status?: string): State {
  switch (status) {
    case 'routed':
    case 'completed':
      return 'success'
    case 'error':
    case 'failed':
      return 'failed'
    case 'blocked':
    case 'unavailable':
    case 'unsupported':
    case 'clarify':
    case 'waiting_confirmation':
    case 'cancel_requested':
      return 'blocked'
    default:
      return 'unknown'
  }
}

function addUsage(target: Timeline, row: LogEvent) {
  // 缓存与推理 Token 已包含在输入、输出中。没有用量记录时保留缺失值。
  if (row.input_tokens !== undefined) target.inputTokens = (target.inputTokens ?? 0) + row.input_tokens
  if (row.output_tokens !== undefined) target.outputTokens = (target.outputTokens ?? 0) + row.output_tokens
}

function interval(start: string, end: number): number {
  return Math.max(0, end - Date.parse(start))
}

function stageKind(row: LogEvent): Step['kind'] {
  if (row.event === 'request.finished') return 'result'
  if (/^(request|router|config|log)\./.test(row.event)) return 'request'
  if (row.event.startsWith('tool.')) return 'tool'
  if (row.stage === 'intent' || row.event.startsWith('intent.')) return 'intent'
  if (/^(agent|execution)\./.test(row.event)) return 'agent'
  return row.role || row.stage === 'agent' ? 'agent' : 'intent'
}

function updateStage(step: Step, row: LogEvent, trace: Trace) {
  if (step.kind === 'result') {
    step.state = trace.state
    if (trace.elapsedMs !== undefined) step.elapsedMs = trace.elapsedMs
  } else if (
    row.event === 'request.started' ||
    row.event === 'intent.matched' ||
    row.event === 'intent.routed'
  ) {
    step.state = 'success'
    if (row.event === 'intent.matched' && row.role && !trace.candidateRoles.includes(row.role)) {
      trace.candidateRoles.push(row.role)
    }
  } else if (row.event === 'agent.created' || row.event === 'agent.reused') {
    // 多角色请求先创建所有实例，再依次调用。仅有实例不代表开始执行。
    step.state = 'unknown'
  } else if (row.event === 'agent.started') {
    step.calledAt ??= row.timestamp
    if (row.role && !trace.calledRoles.includes(row.role)) trace.calledRoles.push(row.role)
    // 新一轮必须等自己的回执。不能沿用该角色先前的完成状态。
    step.state = trace.state === 'running' ? 'running' : 'unknown'
  } else if (row.event === 'execution.report') {
    step.state = outcome(row.status)
  } else if (row.event === 'chain.completed' || row.event === 'chain.failed') {
    // 链耗时已包含模型调用。执行请求要等到实际回执才能确认角色结果。
    if (row.elapsed_ms !== undefined) step.elapsedMs = (step.elapsedMs ?? 0) + row.elapsed_ms
    if (row.event === 'chain.failed') step.state = 'failed'
    else if (step.kind !== 'agent' || trace.intent !== 'execution') step.state = 'success'
  } else if (
    /^intent\.(unsupported|clarify|blocked|unavailable)$/.test(row.event) ||
    row.event === 'request.blocked'
  ) {
    step.state = 'blocked'
  } else if (
    row.event.endsWith('.failed') ||
    [
      'agent.conflict',
      'execution.invalid',
      'agent.empty',
      'codex.timeout',
      'codex.error',
      'log.unavailable',
    ].includes(row.event)
  ) {
    step.state = 'failed'
  }
}

function toolOwner(role?: string) {
  return role ? 'agent-' + role : 'intent'
}

function recordTool(trace: Trace, row: LogEvent, pending: Map<string, Step>, ids: Map<string, number>) {
  const key = row.item_id ?? 'unnamed-' + row.tool
  const isStart = row.event === 'tool.started'
  const previous = pending.get(key)
  let tool = isStart ? undefined : previous
  // 编号复用或同类工具交错时，不能将另一个工具的结果归给已知名称。
  if (
    tool &&
    ((tool.toolName && row.tool_name && tool.toolName !== row.tool_name) ||
      (tool.toolAction && row.tool_action && tool.toolAction !== row.tool_action) ||
      (tool.toolType && row.tool && tool.toolType !== row.tool))
  ) {
    tool.state = 'unknown'
    tool = undefined
  }
  if (!tool) {
    // 事件窗口滚动时，前面的调用会离开窗口。不能用可见序号绑定选中项和日志筛选。
    const identity = [row.role, row.timestamp, row.event, key].join('-')
    const occurrence = (ids.get(identity) ?? 0) + 1
    ids.set(identity, occurrence)
    trace.toolCount++
    tool = {
      kind: 'tool',
      id: 'tool-' + identity + '-' + occurrence,
      state: 'unknown',
      startedAt: row.timestamp,
      events: [],
    }
    if (row.role) tool.role = row.role
    trace.steps.push(tool)
  }
  tool.toolType ??= row.tool
  tool.toolName ??= row.tool_name
  tool.toolAction ??= row.tool_action
  tool.events.push(row)
  if (isStart) {
    if (previous) previous.state = 'unknown'
    if (trace.state === 'running') tool.state = 'running'
    pending.set(key, tool)
    return
  }
  pending.delete(key)
  if (tool === previous) tool.elapsedMs = interval(tool.startedAt, Date.parse(row.timestamp))
  if (row.event === 'tool.failed' || (row.exit_code ?? 0) !== 0) {
    tool.state = 'failed'
    trace.failedTools++
  } else {
    tool.state = row.event === 'tool.completed' ? 'success' : 'unknown'
  }
}

function buildSteps(trace: Trace, now: number) {
  const stages = new Map<string, Step>()
  const toolIds = new Map<string, number>()
  // 两个角色的 CLI 可能同时使用相同 item_id，且每轮都可能重新编号。
  const pending = new Map<string, Map<string, Step>>()
  const unfinished = trace.state === 'running' ? 'running' : 'unknown'
  for (const row of trace.events) {
    const kind = stageKind(row)
    if (kind === 'tool') {
      const owner = toolOwner(row.role)
      const tools = pending.get(owner) ?? new Map<string, Step>()
      pending.set(owner, tools)
      recordTool(trace, row, tools, toolIds)
      continue
    }

    const id = kind === 'agent' ? 'agent-' + (row.role ?? 'unknown') : kind
    let step = stages.get(id)
    if (!step) {
      step = { kind, id, state: unfinished, startedAt: row.timestamp, events: [] }
      if (kind === 'agent' && row.role) step.role = row.role
      stages.set(id, step)
      trace.steps.push(step)
    }
    step.events.push(row)
    if (row.event.startsWith('turn.') || row.event.startsWith('chain.') || row.event === 'codex.started') {
      // 上一轮缺少结束记录的调用留作未确认，避免拿下一轮的结束事件计算伪耗时。
      pending.get(id)?.forEach((tool) => {
        tool.state = 'unknown'
      })
      pending.delete(id)
    }
    if (row.event === 'turn.completed') {
      addUsage(step, row)
      addUsage(trace, row)
    }
    updateStage(step, row, trace)
  }
  for (const step of trace.steps) {
    // 截断的窗口里，父阶段的首条可见记录可能比工具调用晚。
    if (step.kind === 'tool') {
      const parent = stages.get(toolOwner(step.role))
      if (parent) step.parentId = parent.id
      if (step.state === 'running' && parent && parent.state !== 'running') step.state = 'unknown'
    }
    if (step.state !== 'running') continue
    step.elapsedMs ??= interval(step.calledAt ?? step.startedAt, now)
  }
}

function summarize(id: string, events: LogEvent[], now: number): Trace {
  const start = events.find((row) => row.event === 'request.started')
  // 暂停和恢复共用编号。只有最近一次调用的结束事件能说明当前分派结果。
  let active = start
  let end: LogEvent | undefined
  let status: string | undefined
  let intent: string | undefined
  // 静默告警是监测记录，不会让没有新进展的角色重新变成运行中。
  let last = events[0]!
  for (const row of events) {
    if (row.event !== 'execution.silent') last = row
    if (row.intent) intent = row.intent
    switch (row.event) {
      case 'request.paused':
      case 'request.supplemented':
        status = 'waiting_confirmation'
        break
      case 'request.cancelled':
        status = 'cancel_requested'
        break
      case 'request.confirmed':
      case 'request.resumed':
        status = undefined
        end = undefined
        active = row.event === 'request.resumed' ? row : undefined
        if (intent === 'clarify') intent = undefined
        break
      case 'request.finished':
        end = row
        status = row.status
        break
    }
  }
  const age = now - Date.parse(last.timestamp)
  const isLive = active && !status && age >= 0 && age < IDLE_MS
  const trace: Trace = {
    id,
    events,
    startedAt: (start ?? events[0]!).timestamp,
    state: status || end ? outcome(status) : isLive ? 'running' : 'unknown',
    roles: [...new Set(events.flatMap((row) => (row.role ? [row.role] : [])))],
    candidateRoles: [],
    calledRoles: [],
    steps: [],
    toolCount: 0,
    failedTools: 0,
  }
  if (!status && !end && age >= IDLE_MS) trace.idleSince = last.timestamp
  if (start?.entry) trace.entry = start.entry
  if (start?.request_summary) trace.requestSummary = start.request_summary
  if (intent) trace.intent = intent
  if (status) trace.status = status
  if (end?.elapsed_ms !== undefined) trace.elapsedMs = end.elapsed_ms
  else if (active && (end || isLive))
    trace.elapsedMs = interval(active.timestamp, end ? Date.parse(end.timestamp) : now)
  buildSteps(trace, now)
  return trace
}

/** 保留原始事件对象和同一毫秒内的写入顺序，最近有活动的请求排在最前。 */
export function buildTraces(events: LogEvent[], now = Date.now()): Trace[] {
  const groups = new Map<string, LogEvent[]>()
  const sorted = events.map((row) => ({ row, time: Date.parse(row.timestamp) }))
  sorted.sort((left, right) => left.time - right.time)
  sorted.forEach(({ row }, index) => {
    // 独立调用没有请求上下文，不能把所有短横线记录合并成一个虚构任务。
    const id = row.request_id === '-' ? 'fragment:' + row.timestamp + ':' + index : row.request_id
    const group = groups.get(id) ?? []
    group.push(row)
    groups.delete(id)
    groups.set(id, group)
  })
  return [...groups].reverse().map(([id, rows]) => summarize(id, rows, now))
}
