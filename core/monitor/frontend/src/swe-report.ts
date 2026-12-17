import { request, validText } from './json-request.ts'
import { type CacheCall, count, validCacheCalls } from './swe-cache.ts'
import { isObject } from './workflow.ts'

export const stageLabels = {
  search: '检索', read: '阅读', edit: '修改', verify: '验证', mixed: '混合', other: '其他', final: '无工具',
}
const toolKinds = ['search', 'read', 'edit', 'verify', 'other'] as const
type ToolCounts = Record<'total' | typeof toolKinds[number], number>
export type Stage = {
  stage: keyof typeof stageLabels
  elapsed_ms: number; responses: number
  input_tokens: number; cached_input_tokens: number; output_tokens: number
}
export type Outcome = {
  status: 'resolved' | 'unresolved' | 'error' | 'blocked'
  fixed: number | null; retained: number | null; elapsed_ms: number
  input_tokens: number | null; output_tokens: number | null
  reason: string; request_id: string | null
  stages?: Stage[] | null
  tool_counts?: ToolCounts | null
  cache_calls?: CacheCall[] | null
}
export type SweCase = {
  id: string; title: string; requirement: string; base: string; reference: string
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

function validToolCounts(raw: unknown, stages: Stage[] | null | undefined) {
  if (raw == null) return true
  if (!stages?.length || !isObject(raw) || Object.keys(raw).length !== toolKinds.length + 1
    || !Object.hasOwn(raw, 'total') || !count(raw.total)) return false
  let sum = 0
  for (const kind of toolKinds) {
    const calls = raw[kind]
    if (!Object.hasOwn(raw, kind) || !count(calls) || calls > raw.total) return false
    sum += calls
  }
  return sum >= raw.total
}

function validOutcome(value: unknown, red: number, green: number, side: 'direct' | 'platform') {
  if (value === null) return true
  if (!isObject(value)) return false
  const { status, request_id, elapsed_ms, input_tokens, output_tokens, fixed, retained, reason } = value
  if (!count(elapsed_ms) || !validText(reason, 400)
    || (request_id !== null && !(typeof request_id === 'string' && /^[a-f0-9]{32}$/.test(request_id)))
    || (input_tokens !== null && !count(input_tokens)) || (output_tokens !== null && !count(output_tokens))
    || (fixed !== null && (!count(fixed) || fixed > red))
    || (retained !== null && (!count(retained) || retained > green))) return false
  if (!validStages(value.stages, elapsed_ms, input_tokens, output_tokens)
    || !validToolCounts(value.tool_counts, value.stages)
    || !validCacheCalls(value.cache_calls, value.stages, side)) return false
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
  return Array.isArray(rows) && rows.length > 0 && rows.length <= 100 && rows.every(row =>
    isObject(row) && isId(row.id) && validText(row.title, 120) && validText(row.requirement, 4000)
    && isSha(row.base) && isSha(row.reference) && count(row.red) && row.red > 0
    && count(row.green) && row.green > 0 && validOutcome(row.direct, row.red, row.green, 'direct')
    && validOutcome(row.platform, row.red, row.green, 'platform')) && new Set(rows.map(row => row.id)).size === rows.length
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

export function pairedCases(cases: SweCase[]) {
  return cases.filter((item): item is SweCase & { direct: Outcome; platform: Outcome } =>
    isJudged(item.direct) && isJudged(item.platform))
}

export function stageMeans(paired: ReturnType<typeof pairedCases>) {
  const measured = paired.filter(item => item.direct.stages?.length && item.platform.stages?.length)
  const tools = measured.flatMap(item => {
    const direct = item.direct.tool_counts, platform = item.platform.tool_counts
    return direct && platform ? [{ direct, platform }] : []
  })
  const count = measured.length
  function mean(side: 'direct' | 'platform', stage?: string) {
    const outcomes = measured.map(item => item[side])
    const rows = outcomes.flatMap(row => row.stages ?? []).filter(row => !stage || row.stage === stage)
    if (!rows.length) return null
    const sum = (field: keyof Omit<Stage, 'stage'>) => rows.reduce((n, row) => n + row[field], 0)
    const input = sum('input_tokens'), output = sum('output_tokens'), cached = sum('cached_input_tokens')
    const elapsed = stage ? sum('elapsed_ms') : outcomes.reduce((n, row) => n + row.elapsed_ms, 0)
    return {
      responses: sum('responses') / count, elapsed: elapsed / count,
      input: input / count, cached: cached / count, hitRate: input ? cached / input : null,
      uncached: (input - cached) / count, output: output / count, total: (input + output) / count,
    }
  }
  function toolMean(kind: keyof ToolCounts) {
    if (!tools.length) return null
    const average = (side: 'direct' | 'platform') =>
      tools.reduce((sum, item) => sum + item[side][kind], 0) / tools.length
    return { direct: average('direct'), platform: average('platform') }
  }
  const rows = (Object.keys(stageLabels) as Stage['stage'][]).map(stage => ({
    label: stageLabels[stage], direct: mean('direct', stage), platform: mean('platform', stage),
    tools: stage === 'mixed' || stage === 'final' ? null : toolMean(stage),
  }))
  return {
    count, toolCount: tools.length,
    rows: rows.filter(row => row.direct || row.platform || row.tools),
    overall: { label: '全程', direct: mean('direct'), platform: mean('platform'), tools: toolMean('total') },
  }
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
