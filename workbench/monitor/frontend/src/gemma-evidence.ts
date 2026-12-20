import { isGemmaModel } from './model-settings.ts'
import { count } from './swe-cache.ts'
import { isObject } from './workflow.ts'

export const groups = {
  A: ['主定义定位', 8, 3], B: ['关联代码', 12, 4], C: ['角色选材', 12, 4],
  D: ['长定义截取', 12, 4], E: ['交接补选', 8, 2], F: ['干扰排除', 8, 3],
} as const
export const roles = { planning: '规划', development: '开发', testing: '测试', review: '审查' }
export const stages = { rank: '候选', primary: '主定义', role: '角色选材', excerpt: '源码截取', handoff: '交接补选' }
export const outcomes = {
  passed: '通过', pool_empty: '候选池不可用，原因未定', not_recalled: '目标未入围',
  wrong_primary: '主定义选择有误', related_absent: '必要关联未入围', wrong_related: '漏选必要关联',
  excerpt_missing: '未保留关键行', wrong_handoff: '交接补选有误', model_error: '模型调用失败',
}

type Ranking = { pool_size: number; initial_rank: number; selected: number; hit_rank: number }
export type EvidenceRow = {
  id: string; role: keyof typeof roles; stage: keyof typeof stages; outcome: keyof typeof outcomes
  calls: number; usage_reports: number; known_tokens: number; elapsed_ms: number
  ranking?: Ranking
}
export type Evidence = {
  id: string; timestamp: string; model: string; head: string; dirty: boolean
  bank_sha256: string; snapshot: string; split: 'diagnostic' | 'holdout'; rows: EvidenceRow[]
}

const related = (id: string) => id.startsWith('B') || id.startsWith('C')

function validRanking(value: unknown, stage: unknown, outcome: unknown): value is Ranking {
  if (!isObject(value) || Object.keys(value).length !== 4) return false
  const { pool_size: size, initial_rank: initial, selected, hit_rank: hit } = value
  if (!count(size) || size === 1 || size > 8 || !count(initial) || initial > size
    || !count(selected) || selected > Math.min(3, size) || !count(hit) || hit > selected) return false
  if (stage === 'rank') return !initial && !selected && (size === 0) === (outcome === 'pool_empty')
  if (!initial || stage === 'handoff') return false
  if (stage === 'primary' && outcome === 'model_error') return !selected
  if (selected === size && !hit) return false
  return (selected === 1 && hit === 1) === (stage === 'role' || stage === 'excerpt')
}

function validRow(row: unknown): row is EvidenceRow {
  if (!isObject(row) || typeof row.id !== 'string'
    || typeof row.role !== 'string' || !Object.hasOwn(roles, row.role)
    || !count(row.calls) || !count(row.known_tokens) || !count(row.usage_reports)
    || row.usage_reports > row.calls || (!row.usage_reports && row.known_tokens)
    || typeof row.elapsed_ms !== 'number' || !Number.isFinite(row.elapsed_ms)
    || row.elapsed_ms < 0 || row.elapsed_ms > Number.MAX_SAFE_INTEGER) return false
  const { id, calls, outcome, stage } = row
  const ranked = Object.hasOwn(row, 'ranking')
  if (Object.keys(row).length !== (ranked ? 9 : 8) || (ranked && !validRanking(row.ranking, stage, outcome))) return false
  if (id.startsWith('E')) return stage === 'handoff' && calls === 1
    && (outcome === 'wrong_handoff' || outcome === 'model_error' || outcome === 'passed')
  switch (stage) {
    case 'rank': return !calls && (outcome === 'pool_empty' || outcome === 'not_recalled')
    case 'primary': return calls === 1 && (outcome === 'wrong_primary' || outcome === 'model_error')
    case 'role': return (calls === 2 && (outcome === 'model_error' || (related(id) && outcome === 'wrong_related')))
      || (calls === 1 && related(id) && outcome === 'related_absent')
    case 'excerpt': return (calls === 2 || (calls === 1 && !related(id)))
      && (outcome === 'excerpt_missing' || outcome === 'passed')
    default: return false
  }
}

const digest = (value: unknown) => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value)

// 轮次互斥。题号、数量和分组边界均须吻合，不能把残缺轮次算成全卷成绩。
export function validEvidence(run: Record<string, unknown>) {
  if (Object.keys(run).length !== 9 || typeof run.id !== 'string' || !/^evidence-[a-f0-9]{32}$/.test(run.id)
    || typeof run.head !== 'string' || !/^[a-f0-9]{40}$/.test(run.head) || typeof run.dirty !== 'boolean'
    || !digest(run.bank_sha256) || !digest(run.snapshot) || !isGemmaModel(run.model)
    || (run.split !== 'diagnostic' && run.split !== 'holdout') || !Array.isArray(run.rows)) return false
  const expected: string[] = []
  for (const [group, [, size, held]] of Object.entries(groups)) {
    for (let i = 1; i <= size; i++) {
      if ((i > size - held) === (run.split === 'holdout')) expected.push(group + String(i).padStart(2, '0'))
    }
  }
  const rows = run.rows
  return rows.length === expected.length && rows.every((item, i) => validRow(item) && item.id === expected[i]
    && (item.stage === 'handoff' || !!item.ranking === !!rows[0].ranking))
    && count(rows.reduce((n, row) => n + row.known_tokens, 0))
    && rows.reduce((n, row) => n + row.elapsed_ms, 0) <= Number.MAX_SAFE_INTEGER
}

// 每道非交接题有一个主定义。旧档只能从走到的阶段还原完全正确数，多选可能包含正确项。
export function evidenceScore(rows: EvidenceRow[]) {
  const questions = rows.filter(r => r.stage !== 'handoff')
  const cases = questions.length
  const exact = questions.filter(r => r.stage === 'role' || r.stage === 'excerpt').length
  const ranks = questions.flatMap(r => r.ranking ? [r.ranking] : [])
  const complete = cases > 0 && ranks.length === cases
  const hits = ranks.filter(r => r.hit_rank > 0).length
  const selected = ranks.reduce((sum, r) => sum + r.selected, 0)
  const total = (key: 'calls' | 'usage_reports' | 'known_tokens' | 'elapsed_ms') =>
    rows.reduce((sum, r) => sum + r[key], 0)
  return {
    cases, required: cases, exact, hits: complete ? hits : null, selected: complete ? selected : null,
    precision: complete && selected ? hits / selected : null,
    recall: complete ? hits / cases : null,
    f1: complete ? 2 * hits / (selected + cases) : null,
    ranking_cases: complete ? cases : null,
    recall_at_5: complete ? ranks.filter(r => r.initial_rank > 0 && r.initial_rank <= 5).length / cases : null,
    // 每题最终最多三项，因此最终前五覆盖全部选出项。
    rerank_recall_at_5: complete ? hits / cases : null,
    mrr: complete ? ranks.reduce((sum, r) => sum + (r.hit_rank ? 1 / r.hit_rank : 0), 0) / cases : null,
    mean_ms: total('elapsed_ms') / rows.length,
    model_calls: total('calls'), model_failures: rows.filter(r => r.outcome === 'model_error').length,
    unknown_usage: total('calls') - total('usage_reports'), known_tokens: total('known_tokens'),
  }
}

export function evidenceRates(rows: EvidenceRow[]) {
  const pool = rows.filter(r => r.stage !== 'handoff' && r.outcome !== 'pool_empty')
  const primary = pool.filter(r => r.stage !== 'rank')
  const selected = primary.filter(r => r.stage !== 'primary')
  const linked = selected.filter(r => related(r.id))
  const choices = linked.filter(r => r.outcome !== 'related_absent')
  const excerpts = selected.filter(r => r.stage === 'excerpt')
  const handoffs = rows.filter(r => r.stage === 'handoff')
  const noise = primary.filter(r => r.id.startsWith('F'))
  const passed = (samples: EvidenceRow[]) => samples.filter(r => r.outcome === 'passed').length
  return [
    ['整题通过率', passed(rows), rows.length],
    ['主定义召回率', primary.length, pool.length],
    ['主定义选对率', selected.length, primary.length],
    ['关联证据入围率 · B/C', choices.length, linked.length],
    ['角色选材命中率 · B/C', choices.filter(r => r.stage === 'excerpt').length, choices.length],
    ['关键行保留率', passed(excerpts), excerpts.length],
    ['交接补选命中率 · E', passed(handoffs), handoffs.length],
    ['干扰排除命中率 · F', noise.filter(r => r.stage !== 'primary').length, noise.length],
  ] as const
}
