import type { LogEvent, State, Step, Trace } from './trace'
import { pilotEventName } from './pilot-progress.ts'
import { nativeStage } from './trace.ts'

export const roles: Record<string, string> = {
  backend_developer: '后端开发',
  frontend_developer: '前端开发',
  project_manager: '项目经理',
  test_engineer: '测试工程师',
  code_reviewer: '代码审查',
  pilot: '总控 Agent',
  pilot_manager: '项目经理',
}
const intents: Record<string, string> = {
  execution: '执行',
  draft: '草案',
  discussion: '讨论',
  clarify: '待澄清',
  unsupported: '未匹配',
}
const tools: Record<string, string> = {
  command_execution: '命令执行',
  file_change: '文件变更',
  mcp_tool_call: 'MCP 调用',
  web_search: '网页检索',
  collab_tool_call: '协作调用',
  dynamic_tool_call: '动态工具',
  tool_call: '工具调用',
}
export const stateText: Record<State, string> = {
  success: '已完成',
  failed: '失败',
  blocked: '受限',
  running: '运行中',
  unknown: '未确认',
}
const statuses: Record<string, string> = {
  routed: '分派完成',
  unavailable: '不可用',
  error: stateText.failed,
  clarify: intents.clarify,
  waiting_confirmation: '等待用户确认',
  cancel_requested: '已取消后续步骤',
  unsupported: intents.unsupported,
  blocked: stateText.blocked,
  failed: stateText.failed,
  completed: stateText.success,
}
export const roleName = (role?: string) => (role && roles[role]) || 'Agent'
export const roleList = (items: string[]) => items.map(roleName).join('、') || '未见记录'
export const intentName = (intent?: string) => (intent && intents[intent]) || '开发请求'
export const statusName = (status?: string) => (status && statuses[status]) || stateText.unknown
export const toolType = (tool?: string) => (tool && tools[tool]) || '工具调用'
export function sandboxName(sandbox: string) {
  switch (sandbox) {
    case 'danger-full-access': return '完全访问'
    case 'workspace-write': return '工作区读写'
    case 'read-only': return '只读'
    default: return '未知'
  }
}
export const entryName = (entry: LogEvent['entry']) =>
  entry === 'chat' ? 'Codex 对话' : entry === 'manual' ? '直接调用' : '未标注'
export const formatCount = (v?: number) => (v == null ? '—' : v.toLocaleString('en-US'))
export const clockTime = (timestamp: string) => timestamp.slice(11, timestamp[19] === '.' ? 23 : 19)
// 只从模型请求事件读型号。turn.* 是共享的计量事件，旧记录可能缺少来源。
export function modelRequest(events: LogEvent[]) {
  let fallback: LogEvent | undefined
  for (let i = events.length - 1; i >= 0; i--) {
    const row = events[i]
    if (row.event === 'codex.requested' || row.event === 'gemma.requested') return row
    if (row.event === 'request.resumed' || row.event === 'request.started') break
    if (row.event.startsWith('codex.')) fallback = row
    if (row.event.startsWith('turn.')) fallback ??= row
  }
  return fallback
}
export function modelName(row?: LogEvent) {
  if (!row || typeof row.model !== 'string' || !/^[a-z0-9][a-z0-9._:-]{0,159}$/i.test(row.model)) return
  if (row.event === 'gemma.requested' && row.model_source === 'requested') return row.model
  if (row.event === 'codex.requested' && (row.model_source === 'requested' || row.model_source === 'configured')) {
    return row.model
  }
}
export function cliStatus(step: Step) {
  const flags: Record<string, string> = {
    'gemma.requested': '已请求',
    'codex.requested': '已请求',
    'codex.started': '已启动',
    'turn.started': '已开始处理',
    'turn.completed': '本轮完成',
    'turn.failed': '本轮失败',
    'codex.error': '报告错误',
    'codex.timeout': '已超时',
    'codex.failed': '异常退出',
  }
  for (let i = step.events.length - 1; i >= 0; i--) {
    const state = flags[step.events[i].event]
    if (state) return state
  }
}
export function duration(ms?: number) {
  if (ms == null) return '—'
  if (ms < 1000) return (ms >= 100 ? Math.round(ms) : Number(ms.toFixed(2))) + ' ms'
  return (ms / 1000).toFixed(2) + ' s'
}
export function nativeStageName(stage: NonNullable<ReturnType<typeof nativeStage>>) {
  return { manager: '原生项目经理', developer: '原生开发', tester: '原生独测' }[stage]
}
export function tokens(item: Step | Trace) {
  return item.inputTokens == null && item.outputTokens == null
    ? undefined
    : (item.inputTokens ?? 0) + (item.outputTokens ?? 0)
}
export function title(t: Trace) {
  if (t.originalSummary) return t.originalSummary
  if (t.requestSummary) return t.requestSummary
  if (t.calledRoles.length) return roleList(t.calledRoles) + ' · ' + intentName(t.intent)
  if (t.candidateRoles.length) return '候选 ' + roleList(t.candidateRoles) + ' · ' + intentName(t.intent)
  return t.intent === 'unsupported' ? '未匹配角色' : intentName(t.intent)
}
export function resultTitle(t: Trace) {
  if (t.pilot) return t.pilot.label
  if (t.state === 'blocked') return statusName(t.status)
  return stateText[t.state]
}
const shells = new Set(['pwsh', 'powershell', 'cmd', 'bash', 'sh', 'zsh'])
function toolLabel(name?: string, action?: string) {
  if (action) return action
  if (name && shells.has(name)) return name + '（操作未记录）'
  return name
}
export function failureReason(event: LogEvent) {
  return event.failure_reason ?? '原因未记录'
}
export function stepTitle(step: Step) {
  switch (step.kind) {
    case 'request':
      return '接收请求'
    case 'intent':
      return '意图识别'
    case 'agent':
      return [roleName(step.role), step.call?.label].filter(Boolean).join(' · ')
    case 'tool':
      return toolLabel(step.toolName, step.toolAction) ?? toolType(step.toolType)
    case 'result':
      return '返回结果'
  }
}
export function toolList(steps: Step[]) {
  const actions = steps.filter((s) => s.kind === 'tool').flatMap((s) => stepTitle(s).split('、'))
  return [...new Set(actions)].join('、')
}
export function toolParent(step: Step, trace?: Trace) {
  if (step.agentCallId && step.parentId) {
    const parent = trace?.steps.find(node => node.id === step.parentId)
    if (parent?.call && parent.agentCallId === step.agentCallId && parent.role === step.role)
      return parent
  }
}
export function toolCaller(step: Step, trace?: Trace) {
  const parent = toolParent(step, trace)
  if (parent) return stepTitle(parent)
  if (step.role) return roleName(step.role)
  return step.parentId === 'intent' || step.events.some(event => event.stage === 'intent')
    ? '意图识别' : '调用方未记录'
}
export function matchesRequest(t: Trace, search: string) {
  if (!search) return true
  const fields = [
    t.id, title(t), t.intent, intentName(t.intent), t.startedAt, t.entry, entryName(t.entry), resultTitle(t),
    ...t.roles, ...t.roles.map(roleName), ...(t.pilot?.stages.flatMap(stage => stage.event ? [stage.name, stage.label] : []) ?? []),
  ]
  if (fields.join(' ').toLowerCase().includes(search)) return true
  return t.steps.some((step) => {
    if (step.kind !== 'tool') return false
    const fields = [step.toolName, stepTitle(step), step.toolType, toolType(step.toolType)]
    if (step.state === 'failed') fields.push(failureReason(step.events.at(-1)!))
    return fields.join(' ').toLowerCase().includes(search)
  })
}
export function instanceLabel(step: Step) {
  for (const e of step.events) {
    if (e.event === 'agent.created') return '已创建'
    if (e.event === 'agent.reused') return '已复用'
    if (e.event === 'agent.failed') return '创建失败'
  }
}
export function callLabel(step: Step) {
  if (step.calledAt) return '已调用'
  return step.call ? '已记录，缺少开始时间' : '未见调用记录'
}
export function stepCaption(step: Step, trace: Trace) {
  switch (step.kind) {
    case 'request':
      return trace.originalSummary ?? trace.requestSummary ?? '未记录摘要'
    case 'intent':
      return (trace.intent ? intentName(trace.intent) : '意图未记录') + ' · 候选 ' + roleList(trace.candidateRoles)
    case 'agent': {
      if (step.call) return step.call.result
      const call = callLabel(step)
      const instance = instanceLabel(step)
      if (!step.calledAt && instance && step.state === 'unknown') return instance + ' · ' + call
      return call + ' · ' + stateText[step.state]
    }
    case 'tool': {
      const last = step.events.at(-1)!
      const result = step.state === 'failed' ? '失败 · ' + failureReason(last) : stateText[step.state]
      if (last.exit_code != null) return result + ' · 退出码 ' + last.exit_code
      if (last.file_count != null) return result + ' · ' + last.file_count + ' 个文件'
      return result
    }
    case 'result':
      return resultTitle(trace) + ' · 实际调用 ' + roleList(trace.calledRoles)
  }
}
export function logSource(e: LogEvent) {
  const stage = nativeStage(e.event)
  if (stage) return nativeStageName(stage)
  if (pilotEventName(e.event)) return roleName('pilot')
  if (e.event === 'request.started') return entryName(e.entry)
  if (e.event.startsWith('tool.')) return '工具'
  if (e.event.startsWith('codex.')) return 'Codex CLI'
  if (e.event === 'gemma.requested') return '本机 Gemma'
  if (e.event.startsWith('turn.')) return '模型调用'
  if (e.event.startsWith('model.') || e.event.startsWith('chain.')) return 'LangChain'
  if (e.event.startsWith('intent.')) return '意图识别'
  if (e.role) return roleName(e.role)
  return '系统'
}
export function logMessage(e: LogEvent, trace?: Trace, owner?: Step) {
  const pilotLabel = pilotEventName(e.event)
  if (pilotLabel) return pilotLabel
  const role = e.role ? roleName(e.role) : '角色未记录'
  const intent = e.intent ? intentName(e.intent) : '意图未记录'
  switch (e.event) {
    case 'request.started':
      if (trace?.originalSummary) return '请求开始 · 请求摘要 ' + trace.originalSummary
      return '请求开始 · ' + (e.request_summary ? '脱敏摘要 ' + e.request_summary : '未记录摘要')
    case 'intent.matched':
      return intent + ' · 候选角色 ' + role
    case 'intent.routed':
      return intent + ' · 分派完成 · 实际调用 ' + roleList(trace?.calledRoles ?? [])
    case 'request.finished': {
      const request = trace?.pilot ? '总控调用' : e.intent && e.intent !== e.status ? intent + '请求' : '请求'
      return request + '结束 · ' + statusName(e.status) + ' · 实际调用 ' + roleList(trace?.calledRoles ?? [])
    }
    case 'agent.created':
      return '已创建实例 · ' + role
    case 'agent.reused':
      return '已复用实例 · ' + role
    case 'agent.started':
      return '实际调用 ' + role + ' · 开始处理'
    case 'execution.report':
      return role + ' · 执行回执 · ' + statusName(e.status)
  }
  if (owner?.kind === 'tool') {
    const started = e.event === 'tool.started'
    const result = started ? '开始调用' : stateText[owner.state]
    const reason = !started && owner.state === 'failed' ? failureReason(e) : undefined
    const name = toolLabel(
      e.tool_name ?? (e.item_id ? owner.toolName : undefined),
      e.tool_action ?? (e.item_id ? owner.toolAction : undefined),
    )
    return [toolCaller(owner), toolType(owner.toolType), name, result, reason].filter(Boolean).join(' · ')
  }
  const stage = e.role ? role : owner?.kind === 'intent' && !e.event.startsWith('intent.') ? '意图识别' : ''
  return stage ? stage + ' · ' + e.message : e.message
}
export function logFacts(e: LogEvent) {
  return [
    e.native_round && nativeStage(e.event) && `第 ${e.native_round} 轮返修`,
    e.native_revision && nativeStage(e.event) && `补测 ${e.native_revision}`,
    e.native_attempt === 1 && '技术续测',
    e.native_complete != null && (e.native_complete ? '计量已记' : '部分计量'),
    e.authorized != null && (e.authorized ? '已授权执行' : '未授权执行'),
    modelName(e) && (e.model_source === 'configured' ? '配置 ' : '模型 ') + e.model,
    e.sandbox && sandboxName(e.sandbox),
    e.exit_code != null && '退出码 ' + e.exit_code,
    e.file_count != null && e.file_count + ' 个文件',
    e.item_id,
    e.elapsed_ms != null && duration(e.elapsed_ms),
    e.input_tokens != null && '输入 ' + formatCount(e.input_tokens),
    e.cached_input_tokens != null && nativeStage(e.event) && '缓存输入 ' + formatCount(e.cached_input_tokens),
    e.output_tokens != null && '输出 ' + formatCount(e.output_tokens),
    e.tool_count != null && '工具 ' + formatCount(e.tool_count),
    e.failed_tool_count != null && '工具失败 ' + formatCount(e.failed_tool_count),
  ]
    .filter(Boolean)
    .join(' · ')
}
export function matchesLog(e: LogEvent, message: string, facts: string, search: string) {
  if (!search) return true
  // 中文展示和原有结构化字段都可搜索，展开与导出仍使用接口事件。
  return [
    message, facts, logSource(e), e.event, e.message, e.level, e.timestamp, e.role, e.intent,
    e.stage, e.sandbox, e.tool, e.tool_name, e.tool_action, e.failure_reason, e.status,
    e.exit_code != null ? 'exit_code=' + e.exit_code : '',
  ].join(' ').toLowerCase().includes(search)
}
export function exportLog(t: Trace) {
  const href = URL.createObjectURL(
    new Blob(
      t.events.map((e) => JSON.stringify(e) + '\n'),
      { type: 'application/x-ndjson' },
    ),
  )
  const anchor = document.createElement('a')
  anchor.href = href
  anchor.download = 'jobpilot-' + t.id.slice(0, 12) + '.jsonl'
  anchor.click()
  setTimeout(() => URL.revokeObjectURL(href), 1000)
}
