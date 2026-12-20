import { isGemmaModel } from './model-settings.ts'
import { count } from './swe-cache.ts'
import { isObject } from './workflow.ts'

export const datasets = {
  A: '需求语义检索', B: '代码精准定位', C: '搜索结果精简',
  D: '关联代码选取', E: '多角色选材', F: '交接补全',
}
type Key = keyof typeof datasets
const sizes = { diagnostic: [30, 30, 30, 26, 26, 18], holdout: [0, 10, 0, 4, 4, 2] }
export const qualityMetrics = {
  precision: '精确率', recall: '召回率', f1: 'F1', exact: '完全正确率',
  initial5: 'Recall@5', final5: 'Rerank Recall@5',
}
const links = { primary: '主定义选对率', entered: '关联入围率', related: '角色选材命中率', lines: '关键行保留率' }
export const specialMetrics = {
  A: { empty: '应空选正确率' },
  B: { lines: links.lines, ambiguous: '歧义保留率' },
  C: { retained: '必需命中行保留率', filtered: '回执精简率', chars: '回执字符缩减率' },
  D: { related: links.related, primary: links.primary, entered: links.entered, lines: links.lines,
    caller: '调用方命中率', test: '测试命中率' },
  E: { ...links, planning: '规划通过率', development: '开发通过率', testing: '测试通过率', review: '审查通过率' },
  F: { supplement: '应补选完全正确率', empty: '应空选正确率' },
}
export type Fraction = { hits: number; total: number }
export type AssistGroup = {
  key: Key; cases: number; passed: number; calls: number; failures: number
  known_tokens: number; usage_reports: number; elapsed_ms: number
  metrics: Record<string, Fraction>; mrr?: number
}
export type AssistRun = {
  id: string; timestamp: string; head: string; model: string; bank_sha256: string; snapshot: string
  split: keyof typeof sizes; groups: AssistGroup[]
}

function validFraction(value: unknown): value is Fraction {
  return isObject(value) && Object.keys(value).length === 2
    && count(value.hits) && count(value.total) && value.hits <= value.total
}

function validMetrics(raw: unknown, key: Key, cases: number, passed: number) {
  if (!isObject(raw)) return false
  const names = Object.keys(specialMetrics[key])
  names.push('exact')
  if (key !== 'F') {
    names.push('precision', 'recall', 'f1')
    if (key !== 'C') names.push('initial5', 'final5')
  }
  if (Object.keys(raw).length !== names.length || !names.every(name => validFraction(raw[name]))) return false
  const m = raw as Record<string, Fraction>
  if (m.exact.total !== cases || m.exact.hits < passed) return false
  if (key !== 'F' && (m.precision.total > cases * 3 || m.precision.hits !== m.recall.hits
    || m.f1.hits !== 2 * m.recall.hits || m.f1.total !== m.recall.total + m.precision.total)) return false
  if (m.initial5 && (m.initial5.total !== m.recall.total || m.final5.total !== m.recall.total
    || m.final5.hits !== m.recall.hits)) return false
  const direct = key === 'D' && cases === 26 ? 6 : 0
  if (key === 'D' || key === 'E') {
    const located = m.primary.hits - m.entered.total
    const complete = passed - m.lines.hits
    if (m.recall.total !== cases || m.exact.hits !== m.primary.hits || m.exact.hits > m.recall.hits
      || m.primary.total !== cases || m.entered.total > cases - direct || complete < 0
      || complete > located || located > direct || m.related.total !== m.entered.hits
      || m.lines.total !== m.related.hits) return false
    if (key === 'D') return [m.caller, m.test].every(v => v.total === direct && v.hits >= complete)
    return m.planning.total + m.development.total + m.testing.total + m.review.total === cases
      && m.planning.hits + m.development.hits + m.testing.hits + m.review.hits === passed
  }
  switch (key) {
    case 'A': return m.empty.total === 4 && m.initial5.total === 26 && m.exact.hits === passed
      && m.empty.hits <= passed && passed - m.empty.hits <= m.recall.hits
    case 'B': return m.ambiguous.total === (cases === 30 ? 2 : 0)
      && m.recall.total === (cases === 30 ? 33 : 10) && m.exact.hits <= m.recall.hits
      && m.lines.total <= Math.min(m.exact.hits, cases === 30 ? 18 : 10)
      && passed >= m.lines.hits && passed - m.lines.hits <= (cases === 30 ? 12 : 0)
    case 'C': return m.filtered.total === cases && m.retained.total === m.recall.total
      && m.retained.hits >= m.recall.hits && m.chars.total > 0 && passed <= m.filtered.hits
      && m.recall.total >= cases && m.recall.total <= 3 * cases
    case 'F': return m.exact.hits === passed && m.empty.total === (cases === 18 ? 4 : 0)
      && m.supplement.total + m.empty.total === cases
      && m.supplement.hits + m.empty.hits === passed
  }
}

function validGroup(g: unknown, key: Key, cases: number): g is AssistGroup {
  if (!isObject(g) || g.key !== key || g.cases !== cases || !count(g.passed) || g.passed > cases
    || !count(g.calls) || g.calls > cases * 2 || !count(g.failures) || g.failures > g.calls
    || !count(g.known_tokens) || !count(g.usage_reports) || g.usage_reports > g.calls
    || (!g.usage_reports && g.known_tokens) || typeof g.elapsed_ms !== 'number'
    || !Number.isFinite(g.elapsed_ms) || g.elapsed_ms < 0) return false
  const ranked = key !== 'C' && key !== 'F'
  return Object.keys(g).length === (ranked ? 10 : 9)
    && (!ranked || typeof g.mrr === 'number' && g.mrr >= 0 && g.mrr <= 1)
    && validMetrics(g.metrics, key, cases, g.passed)
}

export function validAssist(run: Record<string, unknown>) {
  if (Object.keys(run).length !== 8 || typeof run.id !== 'string' || !/^assist-[a-f0-9]{32}$/.test(run.id)
    || typeof run.timestamp !== 'string' || !run.timestamp.endsWith('+00:00')
    || !isGemmaModel(run.model) || typeof run.head !== 'string' || !/^[a-f0-9]{40}$/.test(run.head)
    || ![run.bank_sha256, run.snapshot].every(s => typeof s === 'string' && /^[a-f0-9]{64}$/.test(s))
    || run.split !== 'diagnostic' && run.split !== 'holdout' || !Array.isArray(run.groups)) return false
  const counts = sizes[run.split]
  const keys = (Object.keys(datasets) as Key[]).filter((_, i) => counts[i])
  const totals = counts.filter(Boolean)
  const groups = run.groups
  return groups.length === keys.length && groups.every((g, i) => validGroup(g, keys[i], totals[i]))
    && count(groups.reduce((n, g) => n + g.known_tokens, 0))
    && groups.reduce((n, g) => n + g.elapsed_ms, 0) <= Number.MAX_SAFE_INTEGER
}
