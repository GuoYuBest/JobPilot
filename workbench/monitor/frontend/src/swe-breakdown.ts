import { cacheRoles, type CacheCall } from './swe-cache.ts'
import { measuredCases, type Outcome, type Stage, type SweCase, usageMean } from './swe-report.ts'
import { type ToolDetail, toolGroups, type ToolTurn } from './swe-tools.ts'

type Side = 'direct' | 'platform'
type Response = ToolTurn['responses'][number]
const stageNames = {
  search: '检索', read: '阅读', both: '检索与阅读', edit: '修改', test: '测试',
  check: '检查', validation: '组合验证', combined: '其他组合', final: '无工具响应', other: '其他操作',
}
type Phase = keyof typeof stageNames
const phases = Object.keys(stageNames) as Phase[]

function tags(tool: ToolDetail) {
  const result = new Set<Phase>()
  for (const stage of tool.stages) {
    if (stage !== 'verify') result.add(stage)
    else {
      const groups = toolGroups(tool)
      if (groups.has('testing')) result.add('test')
      if (groups.has('checking') || !groups.has('testing')) result.add('check')
    }
  }
  return result
}

function classify(response: Response, calls?: Map<Phase, number>): Phase {
  const kinds = new Set<Phase>()
  for (const tool of response.tools) for (const key of tags(tool)) {
    if (calls) calls.set(key, (calls.get(key) ?? 0) + 1)
    kinds.add(key)
  }
  if (!kinds.size) return 'final'
  if (kinds.size === 1) return [...kinds][0]
  if (kinds.has('test') || kinds.has('check')) return 'validation'
  if (kinds.size === 2 && kinds.has('search') && kinds.has('read')) return 'both'
  return 'combined'
}

export function responsePhase(response: Response) {
  return stageNames[classify(response)]
}

function needsTrace(key: Phase | 'total') {
  return key === 'both' || key === 'test' || key === 'check' || key === 'validation' || key === 'combined'
}

function collect(outcomes: Outcome[]) {
  const rows = new Map<Phase, (Response | Stage)[]>(phases.map(key => [key, []]))
  const calls = new Map<Phase, number>()
  let tools = 0, elapsed = 0
  const totals: Stage[] = []
  for (const item of outcomes) {
    elapsed += item.elapsed_ms
    totals.push(...item.stages ?? [])
    const counts = item.tool_counts
    if (counts) tools += counts.total
    if (!item.tool_trace) {
      // 旧聚合不能反推出混合组合，也不能把验证强行拆成测试或检查。
      for (const stage of item.stages ?? []) {
        if (stage.stage !== 'mixed' && stage.stage !== 'verify') rows.get(stage.stage)?.push(stage)
      }
      if (counts) for (const key of ['search', 'read', 'edit', 'other'] as const) {
        calls.set(key, (calls.get(key) ?? 0) + counts[key])
      }
      continue
    }
    for (const turn of item.tool_trace) for (const response of turn.responses) {
      const phase = classify(response, counts ? calls : undefined)
      rows.get(phase)?.push(response)
      if (counts && (phase === 'both' || phase === 'combined' || phase === 'validation')) {
        calls.set(phase, (calls.get(phase) ?? 0) + response.tools.length)
      }
    }
  }
  const toolCount = outcomes.filter(item => item.tool_counts).length
  const complete = outcomes.every(item => item.tool_trace)
  function toolMean(key: Phase | 'total') {
    if (!toolCount) return null
    if (key === 'final') return 0
    if (key === 'total') return tools / toolCount
    if (!complete && needsTrace(key)) return null
    return (calls.get(key) ?? 0) / toolCount
  }
  function mean(key: Phase | 'total') {
    if (!complete && needsTrace(key)) return null
    return key === 'total' ? usageMean(totals, outcomes.length, elapsed) : usageMean(rows.get(key) ?? [], outcomes.length)
  }
  return { mean, toolMean, complete }
}

export function stageComparison(cases: SweCase[]) {
  const measured = measuredCases(cases, 'stages')
  const counted = measuredCases(cases, 'tool_counts')
  const traced = measuredCases(cases, 'tool_trace')
  const verification = [...traced.direct.results, ...traced.platform.results].flatMap(outcome =>
    (outcome.tool_trace ?? []).flatMap(call => call.responses.flatMap(response =>
      response.tools.filter(tool => tool.stages.includes('verify')))))
  const mixedSchemas = verification.some(tool => !tool.subtypes) && verification.some(tool => tool.subtypes)
  const direct = collect(measured.direct.results), platform = collect(measured.platform.results)
  function row(stage: Phase | 'total') {
    const compatible = !needsTrace(stage) || (direct.complete && platform.complete &&
      !(mixedSchemas && (stage === 'test' || stage === 'check' || stage === 'validation')))
    return {
      stage, label: stage === 'total' ? '全程合计' : stageNames[stage],
      direct: direct.mean(stage), platform: platform.mean(stage),
      tools: { direct: direct.toolMean(stage), platform: platform.toolMean(stage) },
      comparable: measured.comparable && compatible,
      toolsComparable: counted.comparable && compatible,
    }
  }
  return { measured, counted, traced, rows: phases.map(row), overall: row('total') }
}

export function isNative(result: Outcome) {
  return !result.gp && result.cache_calls?.length === 3 && result.cache_calls[0].role === 'direct'
}

export function callLabel(result: Outcome, role: CacheCall['role'], index: number) {
  return isNative(result) ? index === 0 ? '主线程' : '子线程 ' + index : cacheRoles[role]
}

type RoleRow = {
  readStreak: number | null
  side: Side; label: string; summary: boolean; calls: number | null; responses: number | null
  tools: number | null; elapsed: number | null; firstUncached: number | null; hitRate: number | null
  prefix: number | null; repeated: number | null; total: number | null; share: number | null
}

type Call = { cache?: CacheCall; turn?: ToolTurn }
function longestReadStreak(records: Call[]) {
  let longest = 0
  for (const { turn } of records) {
    if (!turn) return null
    let streak = 0
    for (const response of turn.responses) {
      const phase = classify(response)
      streak = phase === 'read' || phase === 'search' || phase === 'both' ? streak + 1 : 0
      longest = Math.max(streak, longest)
    }
  }
  return longest
}

function roleRows(side: Side, outcomes: Outcome[]): RoleRow[] {
  const calls: Call[] = []
  const grouped = new Map<string, Call[]>()
  for (const result of outcomes) {
    const turns = result.tool_trace, caches = result.cache_calls
    const records = turns ?? caches
    if (!records) continue
    records.forEach(({ role }, index) => {
      const call = { cache: caches?.[index], turn: turns?.[index] }
      calls.push(call)
      const label = callLabel(result, role, index)
      const roleCalls = grouped.get(label) ?? []
      roleCalls.push(call)
      grouped.set(label, roleCalls)
    })
  }
  const all = outcomes.flatMap(item => item.stages ?? [])

  const overall = usageMean(all, 1)
  function row(records: Call[], label: string, summary: boolean): RoleRow {
    const complete = !summary || (outcomes.length > 0 && outcomes.every(item => item.tool_trace || item.cache_calls))
    const cache = records.flatMap(call => call.cache ?? [])
    const responses = records.flatMap(call => call.turn?.responses ?? [])
    const full = records.every(call => call.turn)
    const usage = summary ? overall : full ? usageMean(responses, 1) : null
    function average(key: 'prefix_chars' | 'repeated_chars') {
      return complete && records.length && cache.length === records.length && cache.every(c => c[key] != null)
        ? cache.reduce((sum, c) => sum + (c[key] ?? 0), 0) / cache.length : null
    }
    let input = 0, cached = 0, firstUncached = 0, responseCount = 0
    for (const { turn, cache } of records) {
      const first = turn?.responses[0]
      if (cache) {
        input += cache.input_tokens
        cached += cache.cached_input_tokens
        firstUncached += cache.first_input_tokens - cache.first_cached_input_tokens
        responseCount += cache.responses
      } else if (first && turn) {
        firstUncached += first.input_tokens - first.cached_input_tokens
        responseCount += turn.responses.length
        for (const response of turn.responses) {
          input += response.input_tokens
          cached += response.cached_input_tokens
        }
      }
    }
    const tools = summary ? outcomes.length && outcomes.every(item => item.tool_counts)
      ? outcomes.reduce((n, item) => n + (item.tool_counts?.total ?? 0), 0) : null
      : full ? responses.reduce((n, response) => n + response.tools.length, 0) : null
    return {
      side, label, summary, calls: complete ? records.length : null,
      readStreak: complete ? longestReadStreak(records) : null,
      responses: usage?.responses ?? (complete ? responseCount : null), tools, elapsed: usage?.elapsed ?? null,
      firstUncached: complete ? firstUncached : null, hitRate: usage ? usage.hitRate : input ? cached / input : null,
      prefix: average('prefix_chars'), repeated: average('repeated_chars'), total: usage?.total ?? null,
      share: usage && overall?.total ? usage.total / overall.total : null,
    }
  }
  const totals = row(calls, side === 'direct' ? 'Codex 直连' : 'JobPilot 工作台', true)
  if (side === 'direct' && !outcomes.some(isNative)) return [totals]
  return [totals, ...Array.from(grouped, ([label, records]) => row(records, label, false))]
}

export function roleComparison(cases: SweCase[]) {
  const measured = measuredCases(cases, 'stages')
  return [...roleRows('direct', measured.direct.results), ...roleRows('platform', measured.platform.results)]
}
