import { coverageClaim, isCodexRepair, isContinuation, pilotProgress, type PilotProgress } from './pilot-progress.ts'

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
  agent_call_id?: string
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
  tool_count?: number
  failed_tool_count?: number
  native_complete?: boolean
  native_round?: number
  native_revision?: number
  native_attempt?: number
}

const nativeEvents = {
  'pilot.native.manager.metrics': 'manager',
  'pilot.native.developer.metrics': 'developer',
  'pilot.native.tester.metrics': 'tester',
} as const

export function nativeStage(event: string) {
  if (Object.hasOwn(nativeEvents, event)) return nativeEvents[event as keyof typeof nativeEvents]
}

type NativeStage = typeof nativeEvents[keyof typeof nativeEvents]
type NativeSlot = { stage: NativeStage; round: number; revision: number; attempt: number }
type PilotMetrics = {
  stages: (NativeSlot & { row?: LogEvent })[]
  nativeElapsedMs?: number
  toolCount?: number
  partial: boolean
}

export type State = 'success' | 'running' | 'failed' | 'blocked' | 'unknown'

type Timeline = {
  id: string
  state: State
  events: LogEvent[]
  startedAt: string
  elapsedMs?: number
  inputTokens?: number
  cachedInputTokens?: number
  outputTokens?: number
}

export type Step = Timeline & {
  kind: 'request' | 'intent' | 'agent' | 'tool' | 'result'
  role?: string
  parentId?: string
  agentCallId?: string
  call?: { label: string; result: string }
  calledAt?: string
  toolName?: string
  toolAction?: string
  toolType?: string
}

export type Trace = Timeline & {
  pilot?: PilotProgress
  pilotMetrics?: PilotMetrics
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
  calls: AgentCall[]
  toolCount: number
  failedTools: number
}

export type AgentCall = Step & { role: string; tools: Step[] }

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
  if (row.cached_input_tokens !== undefined)
    target.cachedInputTokens = (target.cachedInputTokens ?? 0) + row.cached_input_tokens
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
    else if (step.kind !== 'agent' || trace.intent === 'discussion' || trace.intent === 'draft')
      step.state = 'success'
    // 窗口可能已丢失本次意图。链结束本身不能确认执行结果。
    else if (step.state !== 'failed' && step.state !== 'blocked') step.state = 'unknown'
  } else if (
    /^intent\.(unsupported|clarify|blocked|unavailable)$/.test(row.event) ||
    row.event === 'request.blocked' || row.event === 'request.repair.blocked'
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
    const identity = [row.role, row.timestamp, row.event, key].join('-') +
      (row.agent_call_id ? '-' + row.agent_call_id : '')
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
    if (row.agent_call_id) tool.agentCallId = row.agent_call_id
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
  const isPilot = !!trace.pilot || trace.events.some(row => nativeStage(row.event))
  const stages = new Map<string, Step>()
  const calls = new Map<string, AgentCall>()
  const conflicts = new Set<string>()
  const toolIds = new Map<string, number>()
  // 两个角色的 CLI 可能同时使用相同 item_id，且每轮都可能重新编号。
  const pending = new Map<string, Map<string, Step>>()
  const unfinished = trace.state === 'running' ? 'running' : 'unknown'
  for (const row of trace.events) {
    // 开发知识检索降级仍显示在请求日志中，流程节点只反映自身执行状态。
    if (row.event === 'knowledge.failed' || nativeStage(row.event)) continue
    const kind = stageKind(row)
    const callId = row.agent_call_id
    const owner = toolOwner(row.role)
    const scope = callId ? owner + ':' + callId : owner
    if (row.event === 'request.resumed') {
      for (const call of calls.values()) if (call.state === 'running') call.state = 'unknown'
      for (const tools of pending.values()) for (const tool of tools.values()) tool.state = 'unknown'
      pending.clear()
    }
    if (callId && row.role && (kind === 'agent' || kind === 'tool')) {
      let call = calls.get(callId)
      if (!call) {
        call = { id: callId, role: row.role, kind: 'agent', state: 'unknown',
          startedAt: row.timestamp, events: [], tools: [] }
        calls.set(callId, call)
      }
      if (call.role !== row.role || (row.event === 'agent.started' && call.calledAt))
        conflicts.add(callId)
      call.events.push(row)
      if (kind === 'agent') {
        updateStage(call, row, trace)
        if (row.event === 'agent.defects' || row.event === 'agent.review.blocked') call.state = 'blocked'
        if (row.event === 'agent.review.invalid') call.state = 'failed'
      }
      if (row.event === 'turn.completed') addUsage(call, row)
    }
    if (kind === 'tool') {
      const tools = pending.get(scope) ?? new Map<string, Step>()
      pending.set(scope, tools)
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
    if (row.event.startsWith('turn.') || row.event.startsWith('chain.') ||
      row.event === 'codex.started' || row.event === 'agent.started') {
      // 上一轮缺少结束记录的调用留作未确认，避免拿下一轮的结束事件计算伪耗时。
      pending.get(scope)?.forEach((tool) => {
        tool.state = 'unknown'
      })
      pending.delete(scope)
    }
    if (row.event === 'turn.completed') {
      addUsage(step, row)
      if (!isPilot || !row.role || row.role === 'pilot') addUsage(trace, row)
    }
    updateStage(step, row, trace)
  }
  for (const id of conflicts) calls.delete(id)
  trace.calls = [...calls.values()]
  for (const step of trace.steps) {
    // 截断的窗口里，父阶段的首条可见记录可能比工具调用晚。
    if (step.kind === 'tool') {
      const parent = stages.get(toolOwner(step.role))
      const call = step.agentCallId ? calls.get(step.agentCallId) : undefined
      call?.tools.push(step)
      if (parent) step.parentId = parent.id
      if (step.state === 'running' && (step.agentCallId
        ? call?.state !== 'running' : parent && parent.state !== 'running')) step.state = 'unknown'
    }
    if (step.state !== 'running') continue
    step.elapsedMs ??= interval(step.calledAt ?? step.startedAt, now)
  }
}

const counters = ['input_tokens', 'cached_input_tokens', 'output_tokens', 'elapsed_ms',
  'tool_count', 'failed_tool_count'] as const
const validCount = (value?: number): value is number =>
  typeof value === 'number' && Number.isSafeInteger(value) && value >= 0

function combineMeasurements(rows: LogEvent[]): LogEvent | undefined {
  const first = rows[0]
  if (!first) return
  // 旧版没有调用归属。冲突时无法分辨多次执行或同次改报，沿用整项未知。
  if (rows.every(row => row.native_revision === undefined) && rows.some(row =>
    first.native_complete !== row.native_complete || counters.some(key => first[key] !== row[key]))) return
  const result = { ...first, native_complete: rows.every(row => row.native_complete === true) }
  for (const key of counters) {
    const values = new Set(rows.map(row => row[key]).filter(validCount))
    if (values.size === 1) result[key] = [...values][0]
    else delete result[key]
    if (values.size !== 1 || rows.some(row => !validCount(row[key]))) result.native_complete = false
  }
  if (result.cached_input_tokens != null && (result.input_tokens == null ||
    result.cached_input_tokens > result.input_tokens)) {
    delete result.cached_input_tokens
    result.native_complete = false
  }
  if (result.failed_tool_count != null && (result.tool_count == null ||
    result.failed_tool_count > result.tool_count)) {
    delete result.failed_tool_count
    result.native_complete = false
  }
  return result
}

function addPilotMetrics(trace: Trace) {
  const expected = new Map<string, NativeSlot & { rows: LogEvent[] }>()
  const explicit: LogEvent[] = []
  const accepted = trace.pilot?.events ?? []
  let nextAccepted = 0
  const hasCodexStage = trace.pilot?.stages.some(item => item.key === 'codex')
  let round = 0
  let revision = 0
  let attempt = 0
  let uncertainClaim = false
  let invalidMeasurement = false
  function expect(stage: NativeStage, number = round, version = revision, test = 0) {
    const id = `${number}:${version}:${stage}:${test}`
    const slot = expected.get(id) ?? { stage, round: number, revision: version, attempt: test, rows: [] }
    expected.set(id, slot)
    return slot
  }
  for (const row of trace.events) {
    // 投影按原顺序保留有效事件。重复出现同一对象时，只消费实际接受的次数。
    const observed = accepted[nextAccepted] === row
    if (observed) nextAccepted++
    if (row.event === coverageClaim && observed) {
      revision++
      attempt = 0
      expect('developer')
      continue
    }
    if (observed && isContinuation(row.event)) attempt = 1
    if (isCodexRepair(row.event) && observed) {
      // Codex 返修只切换轮次，不产生原生开发计量。
      round++
      revision = attempt = 0
      uncertainClaim = false
      continue
    }
    const claim = /^pilot\.repair\.([123])\.claimed$/.exec(row.event)
    if (claim) {
      // 只有流程投影已经接受的认领证据才能把后续同名阶段归入新轮次。
      const claimedRound = Number(claim[1])
      if (claimedRound === round + 1 && observed) {
        round = claimedRound
        revision = attempt = 0
        uncertainClaim = false
        expect('developer')
      } else if (claimedRound > round) {
        uncertainClaim = true
        invalidMeasurement = true
      }
      continue
    }
    if ((!round && !uncertainClaim) || observed) {
      if (!round && (row.event === 'pilot.plan.dispatched' || row.event.startsWith('pilot.manager.')))
        expect('manager', 0, 0)
      if (!hasCodexStage && row.event.startsWith('pilot.developer.')) expect('developer')
      if (row.event.startsWith('pilot.tester.')) expect('tester', round, revision, attempt)
    }
    const stage = nativeStage(row.event)
    if (!stage) continue
    if (hasCodexStage && stage === 'developer') {
      invalidMeasurement = true
      continue
    }
    if (row.native_revision !== undefined || row.native_attempt !== undefined) {
      explicit.push(row)
      continue
    }
    const measuredRound = row.native_round === undefined ? 0 : row.native_round
    // 经理只在首轮调用，宿主仅绑定轮号，迟到或重播不受当前返修位置影响。
    const matchesStage = stage === 'manager' ? measuredRound === 0 :
      !uncertainClaim && measuredRound === round && (!round || expected.has(`${round}:0:${stage}:0`))
    if (!validCount(measuredRound) || !matchesStage || !counters.some(key => validCount(row[key]))) {
      invalidMeasurement = true
      continue
    }
    expect(stage, measuredRound, 0).rows.push(row)
  }
  // 新指标可乱序到达，归属来自宿主绑定。只有已接受的认领可以开启返修轮。
  // 缺项占位不能成为下一条指标的阶段凭据。
  const confirmed = new Set(expected.keys())
  for (const row of explicit) {
    const stage = nativeStage(row.event)!
    const { native_round: number, native_revision: version, native_attempt: test } = row
    if (!validCount(number) || number > round || !validCount(version) || stage === 'manager' ||
      (stage === 'tester' ? test !== 0 && test !== 1 : test !== undefined) ||
      (number && !confirmed.has(`${number}:0:${stage}:0`))) {
      invalidMeasurement = true
      continue
    }
    expect(stage, number, version, test).rows.push(row)
    if (test) expect('tester', number, version)
    if (version) {
      // 补测前已完成上一候选的独测。只标记相邻缺口，不能按外部序号创建任意多项。
      if (!hasCodexStage) {
        expect('developer', number, version)
        expect('developer', number, version - 1)
      }
      expect('tester', number, version - 1)
    }
  }
  if (!trace.pilot && !expected.size && !invalidMeasurement) return
  const order = { manager: 0, developer: 1, tester: 2 }
  const stages = [...expected.values()].sort((a, b) => a.round - b.round || a.revision - b.revision ||
    order[a.stage] - order[b.stage] || a.attempt - b.attempt)
    .map(({ rows, ...slot }) => ({ ...slot, row: combineMeasurements(rows) }))
  const hasRequestStart = trace.events.some(row => row.event === 'request.started')
  const hasUnmeasuredDirectRun = trace.events.some(row => row.event.startsWith('pilot.codex.'))
  // Pilot 自身禁用执行工具。只有受监测的原生阶段全部齐全、且无旧直连分支时，
  // 才依据请求终态确认没有记录到的总控工具确实为零。
  const hasMeasuredZero = hasRequestStart && trace.toolCount === 0 && stages.length > 0 &&
    trace.events.some(row => row.event === 'request.finished') &&
    !hasUnmeasuredDirectRun &&
    stages.every(({ row }) => row?.native_complete === true)
  const metrics: PilotMetrics = {
    stages,
    toolCount: trace.toolCount || (hasMeasuredZero ? 0 : undefined),
    partial: invalidMeasurement || trace.inputTokens === undefined || trace.outputTokens === undefined ||
      (!trace.toolCount && !hasMeasuredZero) || !hasRequestStart || hasUnmeasuredDirectRun,
  }
  for (const { row } of stages) {
    if (row?.native_complete !== true) metrics.partial = true
    if (!row) continue
    addUsage(trace, row)
    if (row.tool_count !== undefined) metrics.toolCount = (metrics.toolCount ?? 0) + row.tool_count
    if (row.elapsed_ms !== undefined) metrics.nativeElapsedMs = (metrics.nativeElapsedMs ?? 0) + row.elapsed_ms
  }
  if (metrics.partial && metrics.toolCount === 0) metrics.toolCount = undefined
  trace.pilotMetrics = metrics
}

// 仅剩任务快照时提供空事件窗口。不能把已保存的调用合成为日志或当前进度。
export function emptyTrace(id: string): Trace {
  return {
    id, events: [], startedAt: '', state: 'unknown', roles: [], candidateRoles: [],
    calledRoles: [], steps: [], calls: [], toolCount: 0, failedTools: 0,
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
    ...emptyTrace(id),
    events,
    startedAt: (start ?? events[0]!).timestamp,
    state: status || end ? outcome(status) : isLive ? 'running' : 'unknown',
    roles: [...new Set(events.flatMap((row) => (row.role ? [row.role] : [])))],
    pilot: pilotProgress(events, now, IDLE_MS),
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
  addPilotMetrics(trace)
  return trace
}

/** 保留原始事件对象和同一毫秒内的写入顺序，最近有活动的请求排在最前。 */
export function buildTraces(events: LogEvent[], now = Date.now()): Trace[] {
  const groups = new Map<string, LogEvent[]>()
  const sorted = events.filter(row => row.request_id !== '-')
    .map((row) => ({ row, time: Date.parse(row.timestamp) }))
  sorted.sort((left, right) => left.time - right.time)
  sorted.forEach(({ row }) => {
    const id = row.request_id
    const group = groups.get(id) ?? []
    group.push(row)
    groups.delete(id)
    groups.set(id, group)
  })
  return [...groups].reverse().map(([id, rows]) => summarize(id, rows, now))
}
