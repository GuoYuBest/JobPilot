import type { Trace } from './trace'

function counts() {
  return { finished: 0, checks: 0, empty: 0, errors: 0, unknown: 0, pending: 0 }
}

type ToolCounts = ReturnType<typeof counts>

export function failureGroup(reason?: string) {
  if (reason === '测试未通过' || reason === '代码检查未通过') return 'checks'
  if (reason === '检索无匹配') return 'empty'
  if (!reason || reason === '原因未识别') return 'unknown'
  return 'errors'
}

/** 由 trace 配对后的终态统计，保留原始失败标记，不把进行中或未确认计入分母。 */
export function toolQuality(trace: Trace) {
  const total = counts()
  const groups = new Map<string, ToolCounts & { role?: string; name: string }>()
  for (const step of trace.steps) {
    if (step.kind !== 'tool') continue
    const name = step.toolName ?? step.toolType ?? '未标注'
    const key = [step.role, name].join('/')
    const group = groups.get(key) ?? { ...counts(), role: step.role, name }
    groups.set(key, group)
    const reason = step.events.at(-1)?.failure_reason
    for (const row of [total, group]) {
      if (step.state === 'running' || step.state === 'unknown') {
        row.pending++
        continue
      }
      row.finished++
      if (step.state !== 'failed') continue
      row[failureGroup(reason)]++
    }
  }
  return { total, groups: [...groups.values()].sort((a, b) => b.errors - a.errors || b.finished - a.finished) }
}

/** 跨轮次只累计已报告的模型时间与用量，不重复加上链耗时、缓存或推理子项。 */
export function rework(trace: Trace) {
  let returned = 0
  let rounds = 0
  let repeated = 0
  let elapsedMs: number | undefined
  let tokens: number | undefined
  for (const row of trace.events) {
    if (row.event === 'agent.repair.completed') rounds++
    if (row.event === 'agent.defects.repeated') repeated++
    if (row.event === 'agent.defects') returned++
    if (!returned) continue
    if (row.event === 'model.completed' && row.elapsed_ms != null) {
      elapsedMs = (elapsedMs ?? 0) + row.elapsed_ms
    }
    if (row.event === 'turn.completed' && (row.input_tokens != null || row.output_tokens != null)) {
      tokens = (tokens ?? 0) + (row.input_tokens ?? 0) + (row.output_tokens ?? 0)
    }
  }
  return { returned, rounds, repeated, elapsedMs, tokens }
}

/** 只接受串行工作流中与角色启动配对的完成回执。 */
function verified(trace: Trace) {
  let active: string | undefined
  let developed = false, tested = false, reviewed = false
  for (const e of trace.events) {
    const dev = e.role === 'backend_developer' || e.role === 'frontend_developer'
    if (e.event === 'agent.started') {
      active = e.role
      if (dev) developed = tested = reviewed = false
      if (e.role === 'test_engineer') tested = reviewed = false
      if (e.role === 'code_reviewer') reviewed = false
    } else if (e.event === 'execution.report') {
      const accepted = active === e.role && e.status === 'completed'
      active = undefined
      if (dev) {
        developed = accepted
        tested = reviewed = false
      } else if (e.role === 'test_engineer') {
        tested = developed && accepted
        reviewed = false
      } else if (e.role === 'code_reviewer') reviewed = tested && accepted
    }
  }
  return reviewed && trace.status === 'routed'
}

/** 首次明确退回或已完成审查的分派才能判定首轮结果。排除截断、受阻和单独测试。 */
export function firstPass(traces: Trace[]) {
  let passed = 0
  let returned = 0
  for (const trace of traces) {
    if (trace.intent !== 'execution' || trace.events.filter(e => e.event === 'request.started').length !== 1) continue
    if (!trace.calledRoles.some(role => role === 'backend_developer' || role === 'frontend_developer')) continue
    if (!trace.calledRoles.includes('test_engineer')) continue
    if (trace.events.some(e => e.event === 'agent.defects')) returned++
    else if (verified(trace)) passed++
  }
  return { passed, total: passed + returned }
}
