import type { Step } from './trace.ts'

// 单次调用只汇总每条记录都有的字段。链、模型可有小数毫秒，Token 必须是安全整数。
function sum(values: (number | undefined)[], fractional = false): number | undefined {
  if (!values.length) return
  let total = 0
  for (const value of values) {
    if (value == null || value < 0 || !(fractional ? Number.isFinite(value) : Number.isSafeInteger(value))) return
    total += value
    if (total > Number.MAX_SAFE_INTEGER) return
  }
  return total
}

export function toolDuration(tool: Step): number | undefined {
  // 复用 trace 中已配对的起止事件。运行中节点的 elapsedMs 是到当前时刻的动态值。
  if (tool.kind !== 'tool' || tool.state === 'running' || tool.events.length !== 2) return
  const [start, end] = tool.events
  if (start.event !== 'tool.started' || !['tool.completed', 'tool.failed', 'tool.unconfirmed'].includes(end.event)
    || start.request_id !== end.request_id || start.agent_call_id !== end.agent_call_id
    || start.role !== end.role || start.item_id !== end.item_id) return
  const ms = Date.parse(end.timestamp) - Date.parse(start.timestamp)
  return Number.isSafeInteger(ms) && ms >= 0 ? ms : undefined
}

export function callMetrics(step: Step, tools: Step[]) {
  const { events } = step
  const turns = events.filter(e => e.event === 'turn.completed')
  const chains = events.filter(e => e.event === 'chain.completed' || e.event === 'chain.failed')
  const models = events.filter(e => e.event === 'model.completed' || e.event === 'model.failed')
  const chainMs = sum(chains.map(e => e.elapsed_ms), true)
  const modelMs = sum(models.map(e => e.elapsed_ms), true)
  const intervals = tools.map(toolDuration).filter(ms => ms !== undefined)
  const toolMs = sum(intervals)

  const input = sum(turns.map(e => e.input_tokens))
  const output = sum(turns.map(e => e.output_tokens))
  const total = sum([input, output])
  // 逐轮检查子项，防止另一轮的较大分母掩盖冲突。未报告母项时不反推它。
  let conflict = false
  function subset(value?: number, limit?: number) {
    if (value != null && limit != null && value > limit) {
      conflict = true
      return
    }
    return value
  }
  const cached = sum(turns.map(e => subset(e.cached_input_tokens, e.input_tokens)))
  const reasoning = sum(turns.map(e => subset(e.reasoning_output_tokens, e.output_tokens)))
  const cacheWrite = sum(turns.map(e => subset(e.cache_write_input_tokens, e.input_tokens)))
  const uncached = input !== undefined && cached !== undefined ? input - cached : undefined

  // 结束事件自身可携带完整计量，缺少开始事件不能据此丢弃可见事实。
  let pending = 0
  for (const e of events) {
    if (e.event === 'turn.started') pending++
    if (e.event === 'turn.completed' && pending > 0) pending--
  }
  const partial = !events.some(e => e.event === 'agent.started') || chainMs === undefined
    || events.some(e => e.event === 'turn.failed') || pending > 0 || total === undefined || conflict
    || (models.length > 0 && modelMs === undefined)
    || intervals.length < tools.length || (tools.length > 0 && toolMs === undefined)
  return {
    turns: turns.length, input, output, total, cached, uncached, reasoning, cacheWrite,
    chainMs, modelMs, toolMs, models: models.length, timedTools: intervals.length, partial,
  }
}
