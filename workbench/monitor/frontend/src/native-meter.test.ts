import assert from 'node:assert/strict'
import { test } from 'node:test'

import { logFacts, tokens } from './labels.ts'
import { id, other, timestamp } from './task-fixtures.ts'
import { buildTraces, type LogEvent } from './trace.ts'

const now = Date.parse(timestamp)
function event(event: string, extra: Partial<LogEvent> = {}): LogEvent {
  return { event, message: event, request_id: id, timestamp, level: 'INFO', ...extra }
}

function measured(role: 'manager' | 'developer' | 'tester', input: number, round?: number, revision?: number, attempt = 0) {
  return event('pilot.native.' + role + '.metrics', {
    input_tokens: input, cached_input_tokens: 2, output_tokens: 1, elapsed_ms: input * 2,
    tool_count: 1, failed_tool_count: 0, native_complete: true,
    ...(round === undefined ? {} : { native_round: round }),
    ...(revision === undefined ? {} : { native_revision: revision }),
    ...(revision !== undefined && role === 'tester' ? { native_attempt: attempt } : {}),
  })
}

function pair(round: number, revision: number, developer: number, tester = developer) {
  return [measured('developer', developer, round, revision), measured('tester', tester, round, revision)]
}

const plan = [
  event('request.started', { role: 'pilot' }), event('pilot.plan.dispatched'),
  event('pilot.manager.ready'), event('pilot.review.completed'), event('pilot.developer.claimed'),
  event('turn.completed', { role: 'pilot', input_tokens: 4, cached_input_tokens: 1, output_tokens: 1 }),
].map((row, i) => ({ ...row, timestamp: new Date(now - 6 + i).toISOString() }))
const candidate = ['pilot.developer.started', 'pilot.developer.ready', 'pilot.tester.claimed', 'pilot.tester.started']
const coverage = ['pilot.tester.passed', 'pilot.audit.claimed', 'pilot.audit.started', 'pilot.audit.blocked',
  'pilot.coverage.claimed', ...candidate]
const repair = ['pilot.tester.failed', 'pilot.repair.1.claimed', ...candidate]
const retry = ['pilot.tester.tool.blocked', 'pilot.tester.retry_claimed', 'pilot.tester.started']
const base = [measured('manager', 10), ...pair(0, 0, 10)]
const first = [...base, ...pair(0, 1, 10)]
const repaired = [...first, ...pair(1, 0, 20, 21), ...pair(1, 1, 30, 31),
  measured('tester', 32, 1, 1, 1), ...pair(1, 2, 40, 41)]
const full = [...candidate, ...coverage, ...repair, ...coverage, ...retry, ...coverage]

function trace(rows: LogEvent[], actions = full) {
  // 阶段证据保留写入顺序，指标有自己的归属，可在阶段之前或之后到达。
  const events = [...plan, ...actions.map((name, i) => event(name, { timestamp: new Date(now + i + 1).toISOString() })),
    ...rows, event('pilot.tester.passed', { timestamp: new Date(now + 100).toISOString() }),
    event('request.finished', { timestamp: new Date(now + 101).toISOString(), status: 'completed' })]
  return buildTraces(events, now + 102).find(t => t.id === id)!
}

test('A3 H3 H5 T6 原生同值补测和同候选续测按实际调用累加，重播和逆序不改变各轮计量', () => {
  for (const rows of [repaired, [...repaired].reverse(),
    [repaired[9], ...repaired.slice(5), ...repaired.slice(0, 5), { ...repaired[9] }, { ...repaired[2], request_id: other }]]) {
    const t = trace(rows)
    assert.equal(t.pilot?.repairRound, 1)
    assert.equal(t.pilot?.automaticRepairs, 1)
    const metrics = t.pilotMetrics!
    assert.equal(metrics.partial, false)
    assert.deepEqual(metrics.stages.map(s => [s.round, s.revision, s.stage, s.attempt, s.row?.input_tokens]), [
      [0, 0, 'manager', 0, 10], [0, 0, 'developer', 0, 10], [0, 0, 'tester', 0, 10],
      [0, 1, 'developer', 0, 10], [0, 1, 'tester', 0, 10],
      [1, 0, 'developer', 0, 20], [1, 0, 'tester', 0, 21],
      [1, 1, 'developer', 0, 30], [1, 1, 'tester', 0, 31], [1, 1, 'tester', 1, 32],
      [1, 2, 'developer', 0, 40], [1, 2, 'tester', 0, 41],
    ])
    for (const [round, count, inputs] of [[0, 5, 50], [1, 7, 215]]) {
      const subtotal = metrics.stages.filter(s => s.round === round)
      assert.equal(subtotal.length, count)
      assert.equal(subtotal.reduce((sum, s) => sum + s.row!.input_tokens!, 0), inputs)
      assert.equal(subtotal.reduce((sum, s) => sum + s.row!.elapsed_ms!, 0), inputs * 2)
    }
    assert.deepEqual([t.inputTokens, t.outputTokens, t.cachedInputTokens, tokens(t)], [269, 13, 25, 282])
    assert.equal(metrics.toolCount, 12)
    assert.equal(metrics.nativeElapsedMs, 530)
    assert.match(logFacts(metrics.stages[9].row!), /第 1 轮返修.*补测 1.*技术续测/)
    const [replayed] = buildTraces([...t.events].reverse(), now + 102)
    assert.equal(replayed.inputTokens, t.inputTokens)
    assert.deepEqual(replayed.pilotMetrics, metrics)
  }
})

test('A3 经理首轮指标晚于返修认领仍归首轮，重播去重，非法绑定不计入', () => {
  const late = { ...measured('manager', 10, 0), timestamp: new Date(now + 90).toISOString() }
  const legacy = { ...base[0], timestamp: late.timestamp }
  for (const rows of [[late, ...repaired.slice(1)], [legacy, ...repaired.slice(1)], [...repaired, late]]) {
    const t = trace(rows)
    assert.equal(t.inputTokens, 269)
    assert.equal(t.pilotMetrics?.partial, false)
    assert.equal(t.pilotMetrics?.stages[0].row?.input_tokens, 10)
    assert.equal(t.pilotMetrics?.nativeElapsedMs, 530)
  }
  for (const invalid of [{ native_round: 1 }, { native_revision: 0 }, { native_attempt: 0 }]) {
    const t = trace([...repaired.slice(1), { ...late, ...invalid }])
    assert.equal(t.inputTokens, 259)
    assert.equal(t.pilotMetrics?.partial, true)
  }
})

test('A3 H6 T7 同次耗时或输入冲突只撤回无法证实的字段，缺工具和无归属记录不得补零', () => {
  const conflict = { ...repaired[7], elapsed_ms: 99 }
  const token = { ...repaired[8], input_tokens: 200 }
  const unbound = measured('tester', 100, undefined, 1)
  const partial = repaired.map((row, i) => i === 9 ? { ...row, elapsed_ms: undefined }
    : i === 11 ? { ...row, tool_count: undefined } : row)
  for (const rows of [[...partial, token, conflict, unbound], [unbound, conflict, token, ...partial, unbound, conflict]]) {
    const t = trace(rows)
    const metrics = t.pilotMetrics!
    assert.equal(metrics.partial, true)
    assert.equal(metrics.stages.length, 12)
    assert.equal(t.inputTokens, 238)
    assert.equal(t.outputTokens, 13)
    assert.equal(metrics.nativeElapsedMs, 406)
    assert.equal(metrics.toolCount, 11)
    assert.equal(metrics.stages[7].row?.elapsed_ms, undefined)
    assert.equal(metrics.stages[7].row?.input_tokens, 30)
    assert.equal(metrics.stages[8].row?.input_tokens, undefined)
    assert.equal(metrics.stages[9].row?.elapsed_ms, undefined)
    assert.equal(metrics.stages[11].row?.tool_count, undefined)
    for (const i of [7, 8, 9, 11]) assert.equal(metrics.stages[i].row?.native_complete, false)
  }
})

test('A3 直连首轮排除同号新旧开发指标，保留经理和独测用量', () => {
  const direct = [...plan.slice(0, 4), plan[5], event('pilot.codex.started'), event('pilot.codex.ready'),
    event('pilot.tester.claimed'), event('pilot.tester.started'), base[0], measured('tester', 12)]
  for (const row of [measured('developer', 30), measured('developer', 30, 0), measured('developer', 30, 0, 1)]) {
    const [t] = buildTraces([...direct, row], now)
    assert.ok(t.pilot?.stages.some(stage => stage.key === 'codex'))
    assert.deepEqual(t.pilotMetrics?.stages.map(item => item.stage), ['manager', 'tester'])
    assert.equal(t.inputTokens, 26)
    assert.equal(t.pilotMetrics?.toolCount, 2)
    assert.equal(t.pilotMetrics?.nativeElapsedMs, 44)
    assert.equal(t.pilotMetrics?.partial, true)
  }
})

test('A3 T8 旧指标维持首轮，同一首轮的新旧回放不翻倍，补测只增加新增调用', () => {
  const old = [measured('manager', 10), measured('developer', 10), measured('tester', 10)]
  const legacy = trace(old, candidate)
  assert.equal(legacy.inputTokens, 34)
  assert.equal(legacy.pilotMetrics?.partial, false)
  for (const rows of [[...old, ...pair(0, 1, 10)], [...first, ...old]]) {
    const mixed = trace(rows, [...candidate, ...coverage])
    assert.equal(mixed.inputTokens, 54)
    assert.equal(mixed.pilotMetrics?.stages.length, 5)
    assert.equal(mixed.pilotMetrics?.partial, false)
    assert.equal(mixed.pilot?.repairRound, 0)
  }
  assert.equal(trace([...old, ...pair(0, 1, 20)], [...candidate, ...coverage]).inputTokens, 74)
  const fixed = trace([...base, ...pair(1, 0, 20), ...pair(1, 1, 30), ...pair(1, 2, 40)],
    [...candidate, ...repair, ...coverage, ...coverage])
  assert.equal(fixed.inputTokens, 214)
  assert.equal(fixed.pilotMetrics?.partial, false)
})

test('A3 H4 缺少前一轮、补测或续测指标应保留缺口，孤立返修认领不能新增轮次', () => {
  const sameTime = trace(repaired).events.map(row => ({ ...row, timestamp }))
  const [unconfirmed] = buildTraces(sameTime.reverse(), now)
  assert.equal(unconfirmed.pilot?.repairRound, 0)
  assert.equal(unconfirmed.pilotMetrics?.partial, true)
  for (const missing of [1, 3, 6, 8, 9, 10, 11]) {
    const t = trace(repaired.filter((_, i) => i !== missing))
    assert.equal(t.inputTokens, 269 - repaired[missing].input_tokens!)
    assert.equal(t.pilotMetrics?.stages[missing].row, undefined)
    assert.equal(t.pilotMetrics?.partial, true)
  }
  for (const invalid of [{ ...base[1], native_revision: -1 }, { ...base[2], native_attempt: undefined },
    { ...base[1], native_round: undefined }, { ...base[1], native_attempt: 1 },
    measured('tester', 100, 1, 0), event('pilot.native.developer.metrics', { native_complete: false })]) {
    const t = trace([...base, invalid], candidate)
    assert.equal(t.inputTokens, 34)
    assert.equal(t.pilotMetrics?.partial, true)
  }
  const early = [measured('developer', 20, 1, 1), measured('tester', 35, 1, 0)]
  for (const entries of [early, [...early].reverse()]) {
    const t = trace([...base, ...entries], [...candidate, 'pilot.tester.failed', 'pilot.repair.1.claimed'])
    assert.equal(t.inputTokens, 54)
    assert.equal(t.pilotMetrics?.stages.some(s => s.stage === 'tester' && s.round === 1 && s.row), false)
    assert.equal(t.pilotMetrics?.partial, true)
  }
})
