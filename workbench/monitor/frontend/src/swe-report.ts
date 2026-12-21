import { type GemmaAssist, validAssist } from './swe-assist.ts'
import { type GpData, validGp } from './swe-gp.ts'
import { type RagAssist, validRag } from './swe-rag.ts'
import { request, validText } from './json-request.ts'
import { type CacheCall, count, validCacheCalls } from './swe-cache.ts'
import { groupLabels, isSubtype, type Stage, stageLabels, type ToolCounts, toolMeans, type ToolTurn, type TraceStage, validTools } from './swe-tools.ts'
import { isObject } from './workflow.ts'

export { type Stage, stageLabels }
export const outcomeLabels = { resolved: '已解决', unresolved: '未解决', error: '执行异常', blocked: '受阻' }
export type Outcome = {
  status: 'resolved' | 'unresolved' | 'error' | 'blocked'
  fixed: number | null; retained: number | null; elapsed_ms: number
  input_tokens: number | null; output_tokens: number | null
  reason: string; request_id: string | null
  gp?: GpData
  gemma_assist?: GemmaAssist
  rag_assist?: RagAssist
  rag_learning?: true
  stages?: Stage[] | null
  tool_counts?: ToolCounts | null
  tool_trace?: ToolTurn[] | null
  cache_calls?: CacheCall[] | null
}
export type SweCase = {
  id: string; title: string; requirement: string; base: string; reference: string
  materials?: string
  red: number; green: number; direct: Outcome | null; platform: Outcome | null
}
export type SweReport = { version: 1; id: string; created: string; model: string; cases: SweCase[] }

export const isId = (value: unknown): value is string => typeof value === 'string' && /^[A-Za-z0-9-]{1,80}$/.test(value)
const isSha = (value: unknown) => typeof value === 'string' && /^[a-f0-9]{40}$/.test(value)

function validStages(raw: unknown, elapsed: number, input: number | null, output: number | null):
  raw is Stage[] | null | undefined {
  if (raw == null) return true
  if (!Array.isArray(raw) || !raw.length || raw.length > Object.keys(stageLabels).length) return false
  const names = new Set<string>()
  let ms = 0, incoming = 0, outgoing = 0
  for (const row of raw) {
    if (!isObject(row) || Object.keys(row).length !== 6
      || typeof row.stage !== 'string' || !Object.hasOwn(stageLabels, row.stage)
      || names.has(row.stage) || !count(row.elapsed_ms) || !count(row.responses) || !row.responses
      || !count(row.input_tokens) || !count(row.output_tokens)
      || !count(row.cached_input_tokens) || row.cached_input_tokens > row.input_tokens) return false
    names.add(row.stage)
    ms += row.elapsed_ms
    incoming += row.input_tokens
    outgoing += row.output_tokens
  }
  return ms <= elapsed && incoming === input && outgoing === output
}

function validOutcome(value: unknown, gp: string | null, id: string, red: number, green: number, side: 'direct' | 'platform') {
  if (value === null) return true
  if (!isObject(value)) return false
  const { status, request_id, elapsed_ms, input_tokens, output_tokens, fixed, retained, reason } = value
  if (!count(elapsed_ms) || !validText(reason, 400)
    || (request_id !== null && !(typeof request_id === 'string' && /^[a-f0-9]{32}$/.test(request_id)))
    || (input_tokens !== null && !count(input_tokens)) || (output_tokens !== null && !count(output_tokens))
    || (fixed !== null && (!count(fixed) || fixed > red))
    || (retained !== null && (!count(retained) || retained > green))) return false
  if (value.rag_assist !== undefined || value.rag_learning !== undefined) {
    if (gp || side !== 'platform' || !/^JP-[0-9]{3}$/.test(id)) return false
    if (value.rag_learning !== undefined && value.rag_learning !== true) return false
    if (value.rag_assist !== undefined && (!request_id || !validRag(value.rag_assist)
      || (value.rag_learning && value.rag_assist.status === 'off'))) return false
  }
  if (value.gemma_assist !== undefined) {
    if (gp || side !== 'platform' || !request_id || !validAssist(value.gemma_assist)) return false
    const comparison = value.gemma_assist.comparison
    if (comparison !== undefined && (id !== 'JP-001' || (typeof comparison === 'object' && !isId(comparison.baseline_id)))) return false
  }
  if (!validStages(value.stages, elapsed_ms, input_tokens, output_tokens)
    || !validCacheCalls(value.cache_calls, value.stages, side)
    || !validTools(value.tool_counts, value.tool_trace, value.stages, value.cache_calls, side)) return false
  if (gp) {
    if (!validGp(value.gp, side, gp, input_tokens, output_tokens, elapsed_ms, value.stages, value.tool_counts)
      || (side === 'direct' && request_id !== null)
      || (side === 'platform' && (status === 'resolved' || status === 'unresolved') && !request_id)) return false
  } else if (value.gp != null) return false
  if (status === 'blocked' || status === 'error') return true
  return (status === 'resolved' || status === 'unresolved') && fixed !== null && retained !== null
    && (status === 'resolved') === (fixed === red && retained === green)
}

export function validSnapshot(data: unknown): data is { report: SweReport | null } {
  if (!isObject(data)) return false
  const v = data.report
  if (v === null) return true
  if (!isObject(v) || v.version !== 1 || !isId(v.id) || !validText(v.model, 160)
    || typeof v.created !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)$/.test(v.created)) return false
  const date = new Date(v.created)
  if (!(date.getUTCFullYear() > 0) || date.toISOString().slice(0, 19) !== v.created.slice(0, 19)) return false
  const rows = v.cases
  const gp = /^swe-(gp-00[12])-[a-z0-9-]{1,48}$/.exec(v.id)?.[1].toUpperCase() ?? null
  if (!gp && /^swe-gp-/i.test(v.id)) return false
  const digest = (value: unknown) => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value)
  return Array.isArray(rows) && rows.length > 0 && rows.length <= 100 && rows.every(row =>
    isObject(row) && isId(row.id) && validText(row.title, 120) && validText(row.requirement, 4000)
    && isSha(row.base) && (gp ? rows.length === 1 && row.id === gp && digest(row.reference) && digest(row.materials)
      && (row.platform != null || row.direct != null) : isSha(row.reference) && row.materials == null && !/^GP-/i.test(row.id))
    && count(row.red) && row.red > 0
    && count(row.green) && row.green > 0 && validOutcome(row.direct, gp, row.id, row.red, row.green, 'direct')
    && validOutcome(row.platform, gp, row.id, row.red, row.green, 'platform')) && new Set(rows.map(row => row.id)).size === rows.length
}

type History = { reports: SweReport[]; skipped: number }

export function validHistory(data: unknown): data is History {
  if (!isObject(data) || !count(data.skipped) || !Array.isArray(data.reports)) return false
  const seen = new Set<string>()
  for (const report of data.reports) {
    if (!report || !validSnapshot({ report }) || seen.has(report.id)) return false
    seen.add(report.id)
  }
  return true
}

export async function readSwe(signal: AbortSignal) {
  try {
    const history = await request('/api/swe/history', validHistory, signal)
    return { ...history, latestOnly: false }
  } catch (error) {
    if (signal.aborted) throw error
    const { report } = await request('/api/swe', validSnapshot, signal)
    if (!report) throw error
    return { reports: [report], skipped: 0, latestOnly: true }
  }
}

export function isJudged(row: Outcome | null | undefined): row is Outcome {
  return row?.status === 'resolved' || row?.status === 'unresolved'
}

export function hasLearning(cases?: SweCase[]) {
  return cases?.some(item => item.platform?.rag_learning) ?? false
}

export function pairedCases(cases: SweCase[]) {
  // 实验标记独立于计量归档。即使只标了一题，整轮也不与直连计算差值。
  if (hasLearning(cases)) return []
  return cases.filter((item): item is SweCase & { direct: Outcome; platform: Outcome } =>
    isJudged(item.direct) && isJudged(item.platform) && !item.platform.gp?.assisted)
}

type Usage = Omit<Stage, 'responses'> & { responses?: number }
export function usageMean(rows: Usage[], count: number, elapsedMs?: number) {
  if (!rows.length || !count) return null
  const sum = (field: keyof Omit<Stage, 'stage' | 'responses'>) =>
    rows.reduce((n, row) => n + row[field], 0)
  const responses = rows.reduce((n, row) => n + (row.responses ?? 1), 0)
  const input = sum('input_tokens'), output = sum('output_tokens'), cached = sum('cached_input_tokens')
  return {
    responses: responses / count, elapsed: (elapsedMs ?? sum('elapsed_ms')) / count,
    input: input / count, cached: cached / count, hitRate: input ? cached / input : null,
    uncached: (input - cached) / count, output: output / count, total: (input + output) / count,
  }
}

// compareCases 已拆分同题异版。覆盖题数相等仍可能是不同题，需核对共有记录。
export function measuredCases(cases: SweCase[], field: 'stages' | 'tool_counts' | 'tool_trace' | 'cache_calls') {
  function sample(side: 'direct' | 'platform') {
    const judged = cases.map(item => item[side]).filter(isJudged)
    return { judged: judged.length, results: judged.filter(item => item[field]) }
  }
  const direct = sample('direct'), platform = sample('platform')
  const paired = pairedCases(cases).filter(item => item.direct[field] && item.platform[field]).length
  return { direct, platform, paired, comparable: paired > 0 && paired === direct.results.length && paired === platform.results.length }
}

export function toolComparison(cases: SweCase[]) {
  const traced = measuredCases(cases, 'tool_trace')
  const direct = traced.direct.results.flatMap(item => item.tool_trace ?? [])
  const platform = traced.platform.results.flatMap(item => item.tool_trace ?? [])
  const all = [...direct, ...platform].flatMap(turn => turn.responses.flatMap(row => row.tools))
  const mixedVersions = all.some(tool => !tool.subtypes) && all.some(tool => tool.subtypes)
  function summary(stage: TraceStage) {
    if (stage === 'mixed' || stage === 'final') return null
    const comparable = traced.comparable && (!mixedVersions || !(isSubtype(stage) || Object.hasOwn(groupLabels, stage)))
    return {
      direct: toolMeans(direct, stage, traced.direct.results.length),
      platform: toolMeans(platform, stage, traced.platform.results.length), comparable,
    }
  }
  return { traced, summary }
}

export function summarize(items: (Outcome | null)[]) {
  const results = items.filter((row): row is Outcome => row !== null)
  const resolved = results.filter(row => row.status === 'resolved').length
  const errors = results.filter(row => row.status === 'error').length
  const blocked = results.filter(row => row.status === 'blocked').length
  const judged = results.length - errors - blocked
  const elapsed = results.reduce((n, row) => n + row.elapsed_ms, 0)
  const tokens = results.reduce<number | null>((sum, row) => sum === null || row.input_tokens === null
    || row.output_tokens === null ? null : sum + row.input_tokens + row.output_tokens, 0)
  return { total: items.length, pending: items.length - results.length, judged, resolved, errors, blocked,
    elapsed: results.length ? elapsed : undefined, tokens: results.length ? tokens : null }
}
