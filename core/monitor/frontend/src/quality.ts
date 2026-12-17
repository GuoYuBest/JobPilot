import type { Trace } from './trace'

function counts() {
  return { finished: 0, checks: 0, empty: 0, errors: 0, unknown: 0, pending: 0 }
}

type ToolCounts = ReturnType<typeof counts>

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
      if (reason === '测试未通过' || reason === '代码检查未通过') row.checks++
      else if (reason === '检索无匹配') row.empty++
      else if (!reason || reason === '原因未识别') row.unknown++
      else row.errors++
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

/** 首次明确退回或已完成审查的分派才能判定首轮结果。排除截断、受阻和单独测试。 */
export function firstPass(traces: Trace[]) {
  let passed = 0
  let returned = 0
  for (const trace of traces) {
    if (!trace.events.some(e => e.event === 'request.started')) continue
    if (!trace.calledRoles.some(role => role === 'backend_developer' || role === 'frontend_developer')) continue
    if (!trace.calledRoles.includes('test_engineer')) continue
    if (trace.events.some(e => e.event === 'agent.defects')) returned++
    else if (trace.intent === 'execution' && trace.status === 'routed' && trace.calledRoles.includes('code_reviewer')) passed++
  }
  return { passed, total: passed + returned }
}
