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
export type TokenComparison = 'no_baseline' | 'incomplete' | {
  baseline_id: string
  role_match: 'same' | 'different' | 'unknown'
  replaced_tokens: number | null
  baseline_read_tokens: number | null
  current_read_tokens: number | null
  net_tokens: number | null
  baseline_total: number | null
  current_total: number | null
  savings_rate: number | null
}
export type GemmaAssist = {
  mode: 'static' | 'gemma_code' | 'other'
  policy: 'fixed' | 'runtime'
  usage: AssistUsage | null
  comparison?: TokenComparison
}

function validComparison(value: unknown): value is TokenComparison {
  if (value === 'no_baseline' || value === 'incomplete') return true
  if (!isObject(value) || Object.keys(value).length !== 9 || typeof value.baseline_id !== 'string'
    || (value.role_match !== 'same' && value.role_match !== 'different' && value.role_match !== 'unknown')) return false
  const estimates = [value.replaced_tokens, value.baseline_read_tokens, value.current_read_tokens]
  if (![...estimates, value.baseline_total, value.current_total].every(n => n === null || count(n))) return false
  if (value.net_tokens !== null && (!Number.isSafeInteger(value.net_tokens) || estimates.includes(null))) return false
  return value.savings_rate === null || (Number.isFinite(value.savings_rate)
    && !!value.baseline_total && value.current_total !== null)
}

export function validAssist(value: unknown): value is GemmaAssist {
  if (!isObject(value)) return false
  const compared = Object.hasOwn(value, 'comparison')
  if (Object.keys(value).length !== (compared ? 4 : 3)
    || (compared && (value.mode !== 'gemma_code' || value.policy !== 'runtime' || !validComparison(value.comparison)))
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
