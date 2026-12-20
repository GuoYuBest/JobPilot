import { isGemmaModel } from './model-settings.ts'
import type { CompareRun, Method } from './gemma-compare.ts'
import { count } from './swe-cache.ts'
import { isObject } from './workflow.ts'

// Python 归档精确到微秒，Date.parse 只能比较到毫秒。
function microseconds(timestamp: string) {
  return Number((timestamp.match(/\.\d{3}(\d{1,3})/)?.[1] ?? '').padEnd(3, '0'))
}

export function compareArchiveTime(a: { timestamp: string }, b: { timestamp: string }) {
  return Date.parse(a.timestamp) - Date.parse(b.timestamp) || microseconds(a.timestamp) - microseconds(b.timestamp)
}

export function assistHistory(comparisons: readonly CompareRun[], runs: readonly AssistRun[]) {
  const all = [...comparisons, ...runs].sort(compareArchiveTime)
  const paired = all.filter(run => 'methods' in run)
  // 默认对齐最近的三方对照。同刻保留接口返回的第一轮。
  const defaults = paired.length ? paired : all
  const latest = defaults.find(run => compareArchiveTime(run, defaults[defaults.length - 1]) === 0)
  return { all, paired, latest }
}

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

// 三路卷保留全部尝试的计量，质量分母只取共同可判分的题号。旧单路仍按原卷核验。
type CompareScope = { method: Method; attempted: number; ids: string[] }

function validMetrics(raw: unknown, key: Key, cases: number, passed: number, scope?: CompareScope) {
  if (!isObject(raw)) return false
  // 直连自主搜索没有初排记录。只有给定候选的题目才能对比初排。
  const searchEnd = { A: 'A26', B: 'B12', C: '', D: 'D06', E: '', F: '' }[key]
  const searches = scope?.ids.filter(id => id <= searchEnd).length
  const names = Object.keys(specialMetrics[key])
  names.push('exact')
  if (key !== 'F' || scope) names.push('precision', 'recall', 'f1')
  if (key !== 'C' && key !== 'F') {
    names.push('final5')
    if (scope?.method !== 'codex' || !searches) names.push('initial5')
  }
  if (Object.keys(raw).length !== names.length || !names.every(name => validFraction(raw[name]))) return false
  const m = raw as Record<string, Fraction>
  if (m.exact.total !== cases || m.exact.hits < passed) return false
  const keepAll = key === 'C' && scope?.method === 'static'
  if (m.precision && ((!keepAll && m.precision.total > cases * 3) || m.precision.hits !== m.recall.hits
    || m.f1.hits !== 2 * m.recall.hits || m.f1.total !== m.recall.total + m.precision.total)) return false
  if (m.initial5 && m.initial5.total !== m.recall.total) return false
  if (m.final5 && (m.final5.total !== m.recall.total || m.final5.hits !== m.recall.hits)) return false
  if (key === 'D' || key === 'E') {
    const direct = searches ?? (key === 'D' && cases === 26 ? 6 : 0)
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
    case 'A': return m.empty.total === (scope?.ids.filter(id => id >= 'A27').length ?? 4)
      && m.recall.total === cases - m.empty.total && m.exact.hits === passed
      && m.empty.hits <= passed && passed - m.empty.hits <= m.recall.hits
    case 'B': {
      const search = searches ?? (cases === 30 ? 12 : 0)
      const ambiguous = scope?.ids.filter(id => id === 'B11' || id === 'B12').length ?? (cases === 30 ? 2 : 0)
      const extra = scope ? ambiguous + Number(scope.ids.includes('B12')) : cases === 30 ? 3 : 0
      return m.ambiguous.total === ambiguous && m.recall.total === cases + extra && m.exact.hits <= m.recall.hits
        && m.lines.total <= Math.min(m.exact.hits, cases - search)
        && passed >= m.lines.hits && passed - m.lines.hits <= search
    }
    case 'C': return m.filtered.total === cases && m.retained.total === m.recall.total
      && m.retained.hits >= m.recall.hits && m.chars.total > 0 && passed <= m.filtered.hits
      && m.recall.total >= cases && m.recall.total <= 3 * cases
    case 'F': return m.exact.hits === passed && m.empty.total === (scope?.ids.filter(id => id >= 'F17').length ?? (cases === 18 ? 4 : 0))
      && m.supplement.total + m.empty.total === cases
      && m.supplement.hits + m.empty.hits === passed
  }
}

export function validGroup(g: unknown, key: Key, cases: number, scope?: CompareScope): g is AssistGroup {
  if (!isObject(g) || g.key !== key || g.cases !== cases || !count(g.passed) || g.passed > cases
    || !count(g.calls) || g.calls > (scope?.attempted ?? cases) * 2 || !count(g.failures) || g.failures > g.calls
    || !count(g.known_tokens) || !count(g.usage_reports) || g.usage_reports > g.calls
    || (!g.usage_reports && g.known_tokens) || typeof g.elapsed_ms !== 'number'
    || !Number.isFinite(g.elapsed_ms) || g.elapsed_ms < 0) return false
  const ranked = key !== 'C' && key !== 'F'
  return Object.keys(g).length === (ranked ? 10 : 9) + Number(!!scope)
    && (!scope || (g.attempted_items === scope.attempted && (scope.method !== 'static' || !g.calls)))
    && (!ranked || typeof g.mrr === 'number' && g.mrr >= 0 && g.mrr <= 1)
    && validMetrics(g.metrics, key, cases, g.passed, scope)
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
