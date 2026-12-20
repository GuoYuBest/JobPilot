import assert from 'node:assert/strict'
import { test } from 'node:test'
import { evidenceRun } from './gemma-evidence-fixture.ts'
import { evidenceScore, validEvidence } from './gemma-evidence.ts'

test('多选包含目标计一次命中，初排第六与最终第二分别计分，交接只计入全卷成本', () => {
  const run = evidenceRun('holdout', true)
  Object.assign(run.rows[0], { stage: 'primary', outcome: 'wrong_primary', calls: 1, usage_reports: 1,
    ranking: { pool_size: 6, initial_rank: 6, selected: 2, hit_rank: 2 } })
  Object.assign(run.rows[1], { stage: 'rank', outcome: 'not_recalled', calls: 0, usage_reports: 0,
    known_tokens: 0, ranking: { pool_size: 2, initial_rank: 0, selected: 0, hit_rank: 0 } })
  run.rows[2].outcome = 'excerpt_missing'
  Object.assign(run.rows.find(r => r.stage === 'handoff')!, { elapsed_ms: 110, outcome: 'model_error',
    usage_reports: 0, known_tokens: 0 })
  assert.ok(validEvidence(run))
  assert.deepEqual(evidenceScore(run.rows), {
    cases: 18, required: 18, exact: 16, hits: 17, selected: 18, precision: 17/18, recall: 17/18, f1: 34/36,
    ranking_cases: 18, recall_at_5: 16/18, rerank_recall_at_5: 17/18, mrr: 16.5/18,
    mean_ms: 15, model_calls: 35, model_failures: 1, unknown_usage: 1, known_tokens: 360,
  })
})

test('旧档只还原主定义完全正确，缺数与新档实际零命中分开', () => {
  const old = evidenceRun('diagnostic')
  const ranked = evidenceRun('diagnostic', true)
  for (const [i, row] of ranked.rows.entries()) {
    if (row.stage === 'handoff') continue
    if (i < 15) Object.assign(old.rows[i], { stage: 'primary', outcome: 'wrong_primary', calls: 1, usage_reports: 1 })
    Object.assign(row, { stage: 'rank', outcome: 'pool_empty', calls: 0, known_tokens: 0, usage_reports: 0,
      ranking: { pool_size: 0, initial_rank: 0, selected: 0, hit_rank: 0 } })
  }
  assert.ok(validEvidence(old) && validEvidence(ranked))
  const a = evidenceScore(old.rows), b = evidenceScore(ranked.rows)
  assert.equal(a.exact, 19)
  assert.equal(a.required, 34)
  for (const key of ['precision', 'recall', 'f1', 'mrr', 'recall_at_5', 'rerank_recall_at_5', 'hits', 'selected'] as const) {
    assert.equal(a[key], null)
    assert.equal(b[key], key === 'precision' ? null : 0)
  }
})

test('拒绝跨题型、残缺名次、虚假命中及与首个失分点不符的排名', () => {
  for (const change of [
    { initial_rank: 0 }, { initial_rank: 9 }, { selected: 2 }, { hit_rank: 2 }, { hit_rank: true },
    { pool_size: 1 }, { extra: 1 }, { selected: 4 }, { pool_size: 9 }, { selected: 1.1 },
  ]) {
    const run = evidenceRun('diagnostic', true)
    Object.assign(run.rows[0].ranking!, change)
    assert.equal(validEvidence(run), false)
  }
  const run = evidenceRun('holdout', true)
  const row = run.rows[0]
  const original = row.ranking!
  delete row.ranking
  assert.equal(validEvidence(run), false)
  Object.assign(row, { ranking: null })
  assert.equal(validEvidence(run), false)
  Object.assign(row, { ranking: original, stage: 'primary', outcome: 'wrong_primary', calls: 1, usage_reports: 1 })
  assert.equal(validEvidence(run), false)
  Object.assign(original, { pool_size: 2, selected: 2, hit_rank: 0 })
  assert.equal(validEvidence(run), false)
  original.hit_rank = 2
  assert.ok(validEvidence(run))
  run.rows.find(r => r.stage === 'handoff')!.ranking = original
  assert.equal(validEvidence(run), false)
})
