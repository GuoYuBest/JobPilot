import { type CacheCall, count, validRole } from './swe-cache.ts'
import { isObject } from './workflow.ts'

export const stageLabels = {
  search: '检索', read: '阅读', edit: '修改', verify: '验证', mixed: '混合', other: '其他', final: '无工具',
}
export const toolLabels = {
  commandExecution: '命令', fileChange: '文件修改', mcpToolCall: 'MCP 工具',
  dynamicToolCall: '动态工具', webSearch: '网络搜索', collabAgentToolCall: '协作调用',
}
export const statusLabels = {
  completed: '完成', failed: '失败', declined: '已拒绝', unknown: '状态未知', incomplete: '未完成',
}
export const timingLabels = { reported: '协议返回', observed: '事件间隔' }
const categories = ['search', 'read', 'edit', 'verify', 'other'] as const
const metrics = ['elapsed_ms', 'input_tokens', 'cached_input_tokens', 'output_tokens'] as const
type Category = typeof categories[number]
export type Stage = Record<typeof metrics[number], number> & {
  stage: keyof typeof stageLabels; responses: number
}
export type ToolCounts = Record<'total' | Category, number>
type ToolDetail = {
  kind: keyof typeof toolLabels; stages: Category[]; actions: string[]; status: keyof typeof statusLabels
  elapsed_ms: number | null; timing: keyof typeof timingLabels | null
  output_bytes: number | null; output_chars: number | null; estimated_tokens: number | null
}
type ToolResponse = Omit<Stage, 'responses'> & { tools: ToolDetail[] }
export type ToolTurn = { role: CacheCall['role']; responses: ToolResponse[] }
export const traceLabels = { ...stageLabels, ...toolLabels, total: '全程' }
export type TraceStage = keyof typeof traceLabels
export const toolStages = [...categories, 'mixed', 'final'] as const
export const toolKinds = Object.keys(toolLabels) as (keyof typeof toolLabels)[]

// 分类按工具筛选，混合及无工具按整次响应筛选。编号始终来自原始调用。
export function traceRows(turns: ToolTurn[], stage: TraceStage) {
  return turns.flatMap((turn, i) => turn.responses.flatMap((response, j) => {
    const { tools } = response
    const row = { role: turn.role, call: i + 1, index: j + 1, response, tools }
    if (stage === 'total' || response.stage === stage) return [row]
    if (stage === 'mixed' || stage === 'final') return []
    const matching = tools.filter(tool => tool.kind === stage || tool.stages.some(value => value === stage))
    return matching.length ? [{ ...row, tools: matching }] : []
  }))
}

// 直接遍历每次调用中的工具，避免把多分类命令的耗时和返回量累加多次。
export function toolMeans(turns: ToolTurn[], stage: TraceStage, cases: number) {
  const tools = traceRows(turns, stage).flatMap(row => row.tools)
  const metric = (read: (tool: ToolDetail) => number | null) => {
    let sum = 0, observed = 0
    for (const tool of tools) {
      const value = read(tool)
      if (value == null) continue
      sum += value
      observed++
    }
    return { value: observed ? sum / cases : null, observed, total: tools.length }
  }
  return {
    calls: { value: tools.length / cases, observed: tools.length, total: tools.length },
    failures: metric(t => t.status === 'unknown' || t.status === 'incomplete' ? null : Number(t.status === 'failed')),
    elapsed: metric(t => t.elapsed_ms),
    bytes: metric(t => t.output_bytes),
    estimate: metric(t => t.estimated_tokens),
  }
}

export type ToolMeans = ReturnType<typeof toolMeans>

function validCounts(raw: unknown): raw is ToolCounts {
  if (!isObject(raw) || Object.keys(raw).length !== categories.length + 1
    || !Object.hasOwn(raw, 'total') || !count(raw.total)) return false
  let sum = 0
  for (const kind of categories) {
    const calls = raw[kind]
    if (!Object.hasOwn(raw, kind) || !count(calls) || calls > raw.total) return false
    sum += calls
  }
  return sum >= raw.total
}

function validDetail(raw: unknown): raw is ToolDetail {
  if (!isObject(raw) || Object.keys(raw).length !== 9) return false
  const { kind, status, stages, actions, elapsed_ms, timing, output_bytes, output_chars, estimated_tokens } = raw
  if (typeof kind !== 'string' || !Object.hasOwn(toolLabels, kind)
    || typeof status !== 'string' || !Object.hasOwn(statusLabels, status)
    || !Array.isArray(stages) || !stages.length || stages.length > categories.length
    || !stages.every(stage => categories.includes(stage)) || new Set(stages).size !== stages.length
    || !Array.isArray(actions) || actions.length > (kind === 'commandExecution' ? 3 : 0)
    || !actions.every(label => typeof label === 'string' && label.length <= 37
      && /^[a-zA-Z][a-zA-Z0-9-]*(?: [-a-zA-Z0-9]+)*$/.test(label))
    || new Set(actions).size !== actions.length) return false
  if (timing === null ? elapsed_ms !== null
    : typeof timing !== 'string' || !Object.hasOwn(timingLabels, timing) || !count(elapsed_ms)) return false
  if (output_bytes === null) return output_chars === null && estimated_tokens === null
  return count(output_bytes) && count(output_chars) && count(estimated_tokens)
    && output_chars <= output_bytes && output_bytes <= 4 * output_chars
    && (output_bytes === 0) === (estimated_tokens === 0)
}

function validResponse(row: unknown): row is ToolResponse {
  return isObject(row) && Object.keys(row).length === 6 && typeof row.stage === 'string'
    && Object.hasOwn(stageLabels, row.stage) && Array.isArray(row.tools) && row.tools.length <= 256
    && row.tools.every(validDetail) && count(row.input_tokens) && count(row.cached_input_tokens)
    && row.cached_input_tokens <= row.input_tokens && count(row.elapsed_ms) && count(row.output_tokens)
}

export function validTools(counts: unknown, trace: unknown, stages: Stage[] | null | undefined,
  calls: CacheCall[] | null | undefined, side: 'direct' | 'platform') {
  if (counts == null) return trace == null
  if (!stages?.length || !validCounts(counts)) return false
  if (trace == null) return true
  if (counts.total > 2048 || !Array.isArray(trace) || !trace.length || trace.length > 64
    || (calls && trace.length !== calls.length)) return false
  const pending = new Map(stages.map(row => [row.stage, { ...row }]))
  const remaining = { ...counts }
  let responses = 0
  for (const [index, turn] of trace.entries()) {
    if (!isObject(turn) || Object.keys(turn).length !== 2 || !validRole(turn.role, side)
      || !Array.isArray(turn.responses) || !turn.responses.length || turn.responses.length > 1024) return false
    responses += turn.responses.length
    if (responses > 2048) return false
    let input = 0, cached = 0
    for (const row of turn.responses) {
      if (!validResponse(row) || row.tools.length > remaining.total) return false
      input += row.input_tokens
      cached += row.cached_input_tokens
      const kinds = new Set<Category>()
      for (const tool of row.tools) {
        remaining.total--
        for (const kind of tool.stages) {
          kinds.add(kind)
          remaining[kind]--
        }
      }
      const stage = kinds.size > 1 ? 'mixed' : kinds.values().next().value ?? 'final'
      const expected = pending.get(stage)
      if (row.stage !== stage || !expected) return false
      expected.responses--
      for (const field of metrics) expected[field] -= row[field]
    }
    const call = calls?.[index], first = turn.responses[0]
    if (call && (call.role !== turn.role || call.responses !== turn.responses.length
      || call.first_elapsed_ms !== first.elapsed_ms || call.first_input_tokens !== first.input_tokens
      || call.first_cached_input_tokens !== first.cached_input_tokens
      || call.input_tokens !== input || call.cached_input_tokens !== cached)) return false
  }
  return Object.values(remaining).every(n => n === 0)
    && [...pending.values()].every(row => row.responses === 0 && metrics.every(field => row[field] === 0))
}
