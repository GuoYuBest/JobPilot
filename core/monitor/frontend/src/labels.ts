import type { LogEvent, State, Step, Trace } from './trace'

const roles: Record<string, string> = {
  backend_developer: '后端开发',
  frontend_developer: '前端开发',
  project_manager: '项目经理',
  test_engineer: '测试工程师',
  code_reviewer: '代码审查',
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
}
export const stateText: Record<State, string> = {
  success: '已完成',
  failed: '失败',
  blocked: '受限',
  running: '运行中',
  unknown: '未确认',
}
export const roleName = (role?: string) => (role && roles[role]) || 'Agent'
export const intentName = (intent?: string) => (intent && intents[intent]) || '开发请求'
export const toolName = (tool?: string) => (tool && tools[tool]) || '工具调用'
export const entryName = (entry: LogEvent['entry']) =>
  entry === 'chat' ? 'Codex 对话' : entry === 'manual' ? '直接调用' : '未标注'
export const formatCount = (v?: number) => (v == null ? '—' : v.toLocaleString('en-US'))
export const clockTime = (timestamp: string) => timestamp.slice(11, timestamp[19] === '.' ? 23 : 19)
export function cliStatus(step: Step) {
  const flags: Record<string, string> = {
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
export function tokens(item: Step | Trace) {
  return item.inputTokens == null && item.outputTokens == null
    ? undefined
    : (item.inputTokens ?? 0) + (item.outputTokens ?? 0)
}
export function title(t: Trace) {
  if (!t.roles.length) return t.intent === 'unsupported' ? '未匹配角色' : intentName(t.intent)
  const name = t.roles.length > 1 ? '多角色' : roleName(t.roles[0])
  return name + ' · ' + intentName(t.intent)
}
export function resultTitle(t: Trace) {
  if (t.status === 'clarify' || t.status === 'unsupported') return intentName(t.status)
  if (t.status === 'unavailable') return '不可用'
  return stateText[t.state]
}
export function stepTitle(step: Step) {
  switch (step.kind) {
    case 'request':
      return '接收请求'
    case 'intent':
      return '意图识别'
    case 'agent':
      return roleName(step.role)
    case 'tool':
      return toolName(step.events[0]?.tool)
    case 'result':
      return '返回结果'
  }
}
export function logSource(e: LogEvent) {
  if (e.event === 'request.started') return entryName(e.entry)
  if (e.event.startsWith('tool.')) return '工具'
  if (e.event.startsWith('codex.') || e.event.startsWith('turn.')) return 'Codex CLI'
  if (e.event.startsWith('model.') || e.event.startsWith('chain.')) return 'LangChain'
  if (e.event.startsWith('intent.')) return '意图识别'
  if (e.role) return roleName(e.role)
  return '系统'
}
export function logFacts(e: LogEvent) {
  return [
    e.role,
    e.intent,
    e.sandbox,
    e.item_id,
    e.tool,
    e.status,
    e.exit_code != null && 'exit_code=' + e.exit_code,
    e.file_count != null && e.file_count + ' 个文件',
    e.elapsed_ms != null && duration(e.elapsed_ms),
    e.input_tokens != null && '输入 ' + formatCount(e.input_tokens),
    e.output_tokens != null && '输出 ' + formatCount(e.output_tokens),
  ]
    .filter(Boolean)
    .join(' · ')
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
