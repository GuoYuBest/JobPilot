import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  byPeriod, comparableRuns, isEvaluation, passed, ratio, selectScores, summarizeScores,
  type CaseScore, type Experiment, type Score,
} from './evaluation.ts'

function sample(fields: Partial<Score> = {}): Score {
  return {
    request_id: 'fixture', started: '2026-12-17T01:00:00+08:00', build_id: null,
    intent: 'execution', developer: true, outcome: 'unknown', first_pass: null,
    elapsed_ms: null, tokens: null, returns: 0, repairs: 0, repair_tokens: null,
    roles: [], tools: [], events: 1, ...fields,
  }
}

test('按请求起始日期和开发代码版本分组，不推断旧请求版本', () => {
  const version = 'abcdef0123456789'
  const rows = [sample(), sample({ developer: false }), sample({ intent: 'discussion', build_id: version })]
  assert.deepEqual(selectScores(rows, 'development'), [rows[0]])
  assert.deepEqual(selectScores(rows, 'execution'), rows.slice(0,2))
  assert.deepEqual(selectScores(rows, 'discussion'), rows.slice(-1))
  assert.equal(byPeriod(rows, 'date').get('2026-12-17')?.length, 3)
  assert.equal(byPeriod(rows, 'version').get('版本未知')?.length, 2)
  assert.deepEqual(byPeriod(rows, 'version').get(version), rows.slice(-1))
})

test('分派、测试审查、首轮退回和缺证据分别统计，缺失值不作为零参与计时', () => {
  const rows = [
    sample({ outcome: 'routed', elapsed_ms: 100 }),
    sample({ outcome: 'verified', first_pass: true, elapsed_ms: 400 }),
    sample({ first_pass: false, returns: 2, repair_tokens: 55 }),
    sample({ outcome: 'blocked' }), sample({ outcome: 'failed' }),
    sample({ outcome: 'cancelled' }), sample({ outcome: 'waiting' }),
  ]
  const s = summarizeScores(rows)
  assert.deepEqual([s.routed, s.closed, s.states.verified, s.development], [2,4,1,7])
  assert.deepEqual([s.pass, s.judged, s.returned, s.repairTokens], [1,2,2,55])
  assert.deepEqual([s.median, s.p95, s.timed], [250,400,2])
  assert.equal(s.tokens, null)
  const empty = summarizeScores([])
  assert.deepEqual([empty.median, empty.p95, empty.repairTokens], [null,null,null])
  assert.equal(ratio(0,0), '—')
  assert.equal(ratio(1,3), '33.3%')
})

test('重复聚合不改动输入，保留检查失败、无匹配、已知异常和缺失原因', () => {
  const role = { role: 'test_engineer', calls: 2, timed: 1, chain_ms: 5, last_ms: 5, tokens: 30, turns: 2, reported: 1 }
  const tool = { name: 'rg', success: 3, failed: 5, pending: 2, repeated: 1,
    reasons: { '测试未通过': 1, '检索无匹配': 1, '权限不足': 2, '原因未识别': 1 } }
  const rows = [sample({ roles: [role], tools: [tool], tokens: 30 }), sample({ roles: [role], tools: [tool], tokens: 30 })]
  const s = summarizeScores(rows)
  assert.deepEqual([s.finished, s.success, s.pending, s.repeated], [16,6,4,2])
  assert.deepEqual(s.counts, { checks: 2, empty: 2, errors: 4, unknown: 2 })
  assert.deepEqual([s.roles[0].chain_ms, s.roles[0].tokens, s.tokens], [10,60,60])
  assert.deepEqual(summarizeScores(rows), s)
})

test('拒绝异常版本、错误计数、未知结果和失真的评测记录', () => {
  const run = { suite: 'workflow-v1', started: sample().started, build_id: null, elapsed_ms: 1, groups: [{ name: '回归', passed: 1, total: 1 }] }
  const data = { refreshed: sample().started, retained: 1, skipped: 0, fragments: 0, requests: [sample()], benchmarks: [run] }
  assert.ok(isEvaluation(data))
  for (const change of [{ build_id: 'private' }, { request_id: '../' }, { outcome: 'toString' },
    { tokens: -1 }, { tools: [{ name: 'test', success: 0, failed: 1, pending: 0, repeated: 0, reasons: {} }] }]) {
    assert.equal(isEvaluation({ ...data, requests: [{ ...sample(), ...change }] }), false)
  }
  assert.equal(isEvaluation({ ...data, benchmarks: [{ ...run, groups: [{ name: '回归', passed: 2, total: 1 }] }] }), false)
})

const scenario: CaseScore = {
  group: '需求与授权', name: '澄清后恢复', expected: [['clarify', 'routed']],
  observed: [['clarify', 'routed']], assertions: true, matched: true,
}
const experiment: Experiment = {
  suite: 'workflow-v1', started: sample().started, build_id: null,
  elapsed_ms: 51, sdk_version: '0.16.12', cases: [scenario],
}

test('本地评测兼容旧服务，拒绝异常状态、重复场景、伪造分数和无效版本', () => {
  const data = { refreshed: sample().started, retained: 0, skipped: 0, fragments: 0, requests: [], benchmarks: [] }
  assert.ok(isEvaluation(data))
  assert.ok(isEvaluation({ ...data, langsmith_runs: [experiment] }))
  for (const fields of [
    { cases: [] }, { cases: [scenario, scenario] }, { sdk_version: 'private' }, { suite: 'test' },
    { cases: [{ ...scenario, observed: [['toString']], matched: false }] },
    { cases: [{ ...scenario, observed: [] }] }, { cases: [{ ...scenario, assertions: 1 }] },
  ]) assert.equal(isEvaluation({ ...data, langsmith_runs: [{ ...experiment, ...fields }] }), false)
})

test('状态和断言需同时通过，实验对照排除其他套件、不同预期和更晚的运行', () => {
  const earlier = { ...experiment, build_id: 'a'.repeat(16), started: '2026-12-16T00:00:00Z' }
  const mismatch: CaseScore = { ...scenario, observed: [['routed']], matched: false }
  const prior = { ...earlier, cases: [mismatch] }
  const runs = [
    { ...experiment, started: '2026-12-18T01:00:00Z' }, experiment,
    { ...earlier, suite: 'workflow-v2' }, { ...earlier, cases: [{ ...scenario, expected: [] }] }, prior,
  ]
  assert.deepEqual(comparableRuns(runs, experiment), [prior])
  assert.ok(passed(scenario))
  assert.ok(!passed(mismatch))
  assert.ok(!passed({ ...scenario, assertions: false }))
})

test('已确认交付须绑定完整提交及完成回执，缺失任务不当作交付失败', () => {
  const delivery = {
    status: 'confirmed', revision: 8, commit_id: 'a'.repeat(40), confirmed_at: sample().started,
  } as const
  const row = sample({ delivery, outcome: 'verified', tokens: 100 })
  const data = { refreshed: row.started, retained: 0, skipped: 0, fragments: 0, requests: [row], benchmarks: [] }
  assert.ok(isEvaluation(data))
  for (const change of [{ commit_id: 'a' }, { revision: 0 }, { confirmed_at: null }, { status: 'pending' }]) {
    assert.equal(isEvaluation({ ...data, requests: [{ ...row, delivery: { ...delivery, ...change } }] }), false)
  }
  assert.equal(isEvaluation({ ...data, requests: [sample({ delivery })] }), false)
  const failed = sample({ outcome: 'failed', tokens: 40,
    delivery: { status: 'testing', revision: 3, commit_id: null, confirmed_at: null } })
  const s = summarizeScores([row, failed, sample({ intent: 'discussion', tokens: 180 })])
  assert.deepEqual([s.covered, s.delivered, s.perDelivery], [2,1,140])
  assert.equal(summarizeScores([row, { ...failed, tokens: null }]).perDelivery, null)
  assert.equal(summarizeScores([row, sample({ tokens: 1 })]).perDelivery, null)
  assert.equal(summarizeScores([failed]).perDelivery, null)
})
