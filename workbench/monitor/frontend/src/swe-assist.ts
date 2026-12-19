import { validSkips, type SkipCounts } from './gemma-skips.ts'
import { count } from './swe-cache.ts'
import { isObject } from './workflow.ts'

export const assistStages = { keywords: '检索词扩展', locate: '代码定位', filter: '搜索结果筛选' }
export type AssistStage = {
  stage: keyof typeof assistStages
  calls: number; failures: number; known_tokens: number; usage_reports: number; elapsed_ms: number
}
export type AssistUsage = {
  stages: AssistStage[]
  skips?: SkipCounts
  code_selected: number; measured: number; before_tokens: number; after_tokens: number
  rereads: number; reread_tokens: number
}
export type GemmaAssist = {
  mode: 'static' | 'gemma_code' | 'other'
  policy: 'fixed' | 'runtime'
  usage: AssistUsage | null
}

export function validAssist(value: unknown): value is GemmaAssist {
  if (!isObject(value) || Object.keys(value).length !== 3
    || (value.mode !== 'static' && value.mode !== 'gemma_code' && value.mode !== 'other')
    || (value.policy !== 'fixed' && value.policy !== 'runtime')) return false
  const u = value.usage
  if (u === null) return true
  if (value.mode !== 'gemma_code' || !isObject(u)) return false
  const hasSkips = Object.hasOwn(u, 'skips')
  if (Object.keys(u).length !== (hasSkips ? 8 : 7)
    || (hasSkips && (value.policy !== 'runtime' || !validSkips(u.skips)))
    || !Array.isArray(u.stages) || u.stages.length !== Object.keys(assistStages).length
    || !count(u.code_selected) || !count(u.measured) || !count(u.rereads) || u.rereads > u.measured
    || !count(u.before_tokens) || !count(u.after_tokens) || !count(u.reread_tokens)
    || u.before_tokens - u.after_tokens < u.measured
    || (!u.measured && (u.before_tokens || u.after_tokens))
    || (!u.rereads && u.reread_tokens)) return false
  const successes = new Map<string, number>()
  let calls = 0, tokens = 0, elapsed = 0
  for (const row of u.stages) {
    if (!isObject(row) || Object.keys(row).length !== 6
      || typeof row.stage !== 'string' || !Object.hasOwn(assistStages, row.stage) || successes.has(row.stage)
      || !count(row.calls) || !count(row.failures) || row.failures > row.calls
      || !count(row.usage_reports) || row.usage_reports > row.calls
      || !count(row.known_tokens) || (!row.usage_reports && row.known_tokens)
      || typeof row.elapsed_ms !== 'number' || !Number.isFinite(row.elapsed_ms)
      || row.elapsed_ms < 0 || row.elapsed_ms > Number.MAX_SAFE_INTEGER || (!row.calls && row.elapsed_ms)) return false
    successes.set(row.stage, row.calls - row.failures)
    calls += row.calls
    tokens += row.known_tokens
    elapsed += row.elapsed_ms
  }
  return count(calls) && count(tokens) && elapsed <= Number.MAX_SAFE_INTEGER
    && u.measured <= successes.get('filter')!
    && u.code_selected <= successes.get('keywords')! + successes.get('locate')!
}

export function netSavings(usage: AssistUsage) {
  return usage.measured ? usage.before_tokens - usage.after_tokens - usage.reread_tokens : null
}
