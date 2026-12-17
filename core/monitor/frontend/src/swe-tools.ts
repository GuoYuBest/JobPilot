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
