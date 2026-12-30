import assert from 'node:assert/strict'
import { test } from 'node:test'

import { mountMonitor } from './monitor-test-page.ts'
import { pilotEventName, pilotRepairLabel, pilotRoundEvents, pilotTesterEvents } from './pilot-progress.ts'
import { id, other, timestamp } from './task-fixtures.ts'
import { buildTraces, type LogEvent } from './trace.ts'

const startedAt = Date.parse(timestamp)

function event(name: string, offset = 0, requestId = id): LogEvent {
  return {
    event: name, request_id: requestId, timestamp: new Date(startedAt + offset).toISOString(),
    level: 'INFO', message: name,
  }
}

const testFailed = event('pilot.tester.failed')
const testPassed = event('pilot.tester.passed')
const auditClaimed = event('pilot.audit.claimed')
const auditStarted = event('pilot.audit.started')
const auditDefects = event('pilot.audit.defects')
const auditPassed = event('pilot.audit.passed')
const failedAudit = [auditClaimed, auditStarted, auditDefects]
const review = event('pilot.repair.reviewing')
const stop = event('pilot.repair.stopped')
const exhausted = event('pilot.repair.exhausted')
const first = event('pilot.repair.1.claimed')
const second = event('pilot.repair.2.claimed')
const third = event('pilot.repair.3.claimed')
const initial = [
  { ...event('request.started'), role: 'pilot' },
  event('pilot.plan.dispatched'), event('pilot.manager.ready'), event('pilot.review.completed'),
  event('pilot.developer.claimed'), event('pilot.developer.started'), event('pilot.developer.ready'),
  event('pilot.tester.claimed'), event('pilot.tester.started'),
] satisfies LogEvent[]

function afterClaim(outcome: LogEvent, offset = 0) {
  return [
    event('pilot.developer.started', offset), event('pilot.developer.ready', offset),
    event('pilot.tester.claimed', offset), event('pilot.tester.started', offset), outcome,
  ]
}

function progress(events: LogEvent[], now = startedAt) {
  return buildTraces(events, now).find(trace => trace.id === id)!.pilot!
}

const planned = initial.slice(0, 4)
const awaiting = initial.slice(0, -2)
const testing = initial.slice(-2)
const handoff = [...planned, event('pilot.codex.started')]
const ready = event('pilot.codex.ready')
const direct = [...handoff, ready]
const testingDirect = [...direct, ...testing]
const repair = event('pilot.codex.repair.started')
const completed = event('pilot.codex.completed')
const testBlocked = event('pilot.tester.blocked')
const retryClaim = event('pilot.tester.retry_claimed')
const recoveryClaim = event('pilot.tester.recovery_claimed')
const recorded = event('pilot.tester.check.passed')
const uncertain = event('pilot.tester.execution.unconfirmed')
const interrupted = event('pilot.tester.interrupted')
const initialBlock = event('pilot.preflight.initial.timeout.blocked')
const retryBlock = event('pilot.preflight.retry.stream.blocked')
const genericBlock = event('pilot.workflow.preflight.blocked')

test('独测逐项记录只更新本次进度，正式签收前不触发审查、返修或交付', () => {
  const items = [recorded, event(recorded.event), event('pilot.tester.check.failed'), event('pilot.tester.check.unverified')]
  const observing = [...initial, ...items, event(recorded.event, 0, other), event('pilot.tester.check.unknown')]
  const pending = progress([...observing, auditClaimed, first, event('pilot.developer.completed')])
  assert.equal(pending.current.event, testing[1])
  assert.equal(pending.state, 'running')
  assert.equal(pending.repairRound, 0)
  assert.equal(pending.audit, undefined)
  assert.deepEqual(pending.events.slice(-4), items)
  assert.equal(pending.checkCounts, '本次已记录 4 项 · 通过 2 · 失败 1 · 未核实 1')
  assert.match(pending.checkSummary!, /已记录 4 项.*通过 2.*失败 1.*未核实 1.*整轮待签收/)
  for (const item of items) assert.match(pilotEventName(item.event)!, /整轮待签收/)
  const recent = [...initial, event(recorded.event, 300_000)]
  assert.equal(progress(recent, startedAt + 300_001).state, 'running')
  const stale = progress(recent, startedAt + 600_000)
  assert.equal(stale.state, 'unknown')
  assert.match(stale.recovery!, /原宿主核实.*静默不能确认进程已退出/)
  const signed = progress([...observing, testFailed])
  assert.equal(signed.checkSummary, pending.checkCounts)
  assert.equal(signed.state, 'failed')
  assert.doesNotMatch(signed.checkSummary!, /待签收/)
  assert.equal(progress([...observing, testFailed, first]).checkSummary, undefined)
  assert.equal(progress([...observing, testBlocked, retryClaim]).checkSummary, undefined)
})

test('六类独测异常保留原调用，接手、补签及人工中断仍按真实前态处理', () => {
  const claimed = initial.slice(0, -1)
  for (const [cause, reason] of [
    ['storage', '读写'], ['check', '检查会话'], ['communication', '通信'],
    ['report', '回执格式'], ['receipt', '签收证据'], ['execution', '进程退出'],
  ]) {
    const warning = event(`pilot.tester.${cause}.unconfirmed`)
    assert.ok(pilotEventName(warning.event)?.includes(reason))
    for (const before of [claimed, initial]) {
      const pending = progress([...before, warning, retryClaim, event('pilot.developer.interrupted'), first])
      assert.equal(pending.state, 'unknown')
      assert.equal(pending.current.event, before.at(-1))
      assert.ok(pending.label.includes(reason))
      assert.match(pending.recovery!, /原宿主.*进程.*退出.*原编号.*候选树.*清单.*预算.*授权.*明确决定.*最多一次/)
      assert.equal(pending.events.at(-1), warning)
      const ended = progress([...before, warning, interrupted, recoveryClaim])
      assert.equal(ended.current.event, interrupted)
      assert.equal(ended.recovery, undefined)
    }
    assert.deepEqual(progress([...claimed, warning, testing[1]]).current, progress(initial).current)
    for (const receipt of [testPassed, testFailed, testBlocked]) {
      const signed = progress([...initial, warning, recorded, receipt])
      assert.equal(signed.current.event, receipt)
      assert.equal(signed.recovery, undefined)
      assert.match(signed.checkSummary!, /已记录 1 项/)
    }
  }
})

test('同候选恢复可从未签收的认领或接手开始，预检受阻保留原调用，两类续测共用一次机会', () => {
  for (const route of [direct, awaiting]) for (const active of [[testing[0]], [...testing, recorded]]) {
    const original = [...route, ...active]
    for (const extra of [[], [uncertain], [retryBlock], [uncertain, retryBlock]]) {
      const before = [...original, ...extra]
      if (extra.includes(retryBlock)) {
        const held = progress(before)
        assert.match(held.label, /续测预检受阻.*断流/)
        assert.match(held.recovery!, /尚未认领.*原进程.*授权/)
        assert.equal(held.current.event, active.length === 1 ? testing[0] : testing[1])
        assert.equal(held.current.state, 'unknown')
      }
      const resumed = progress([...before, recoveryClaim, recorded, testPassed, testBlocked, retryClaim, recoveryClaim])
      assert.equal(resumed.state, 'unknown')
      assert.equal(resumed.current.event, recoveryClaim)
      assert.equal(resumed.recovery, undefined)
      assert.equal(resumed.checkSummary, undefined)
      assert.equal(resumed.repairRound, 0)
      assert.deepEqual(pilotTesterEvents(resumed.events), [recoveryClaim])
      assert.ok(active.every(item => resumed.events.includes(item)))
    }
  }
  const finish = event('pilot.developer.completed')
  const passed = [...initial, recoveryClaim, testing[1], testPassed]
  assert.equal(progress([...passed, finish]).current.event, testPassed)
  assert.equal(progress([...passed, auditClaimed, auditStarted, auditPassed, finish]).current.event, finish)
  for (const entry of [[recoveryClaim], [testBlocked, retryClaim]]) {
    const resumed = [...initial, ...entry, testing[1]]
    for (const result of [uncertain, testBlocked]) {
      const held = progress([...resumed, result, recoveryClaim, retryClaim, retryBlock])
      assert.equal(held.events.at(-1), result)
      assert.match(held.recovery!, /不能再次续测/)
    }
    const next = progress([...resumed, testFailed, first, ...afterClaim(recoveryClaim)])
    assert.equal(next.current.event, recoveryClaim)
    assert.equal(next.repairRound, 1)
  }
})

test('异号、未送验、已签收和中断后不采纳迟到的进度、异常及恢复', () => {
  for (const before of [awaiting, ...[testPassed, testFailed, testBlocked, interrupted].map(end => [...initial, end])])
    assert.deepEqual(progress([...before, recorded, uncertain, recoveryClaim]), progress(before))
  const foreign = [recorded, uncertain, recoveryClaim].map(row => ({ ...row, request_id: other }))
  assert.deepEqual(progress([...initial, ...foreign]), progress(initial))
  const claimed = initial.slice(0, -1)
  assert.deepEqual(progress([...claimed, recorded, testPassed]), progress(claimed))
  const late = [...initial, event(recoveryClaim.event, 5), event(recorded.event, 2)]
  assert.equal(progress(late).checkSummary, undefined)
})

test('开工与送验受阻及恢复', () => {
  for (const cause of ['paths', 'permission', 'settings', 'workspace', 'baseline']) {
    const blocked = event(`pilot.launch.${cause}.blocked`)
    for (const [before, next] of [
      [planned.slice(0, 2), planned[2]], [planned.slice(0, 3), planned[3]],
      [planned, initial[4]], [planned, handoff[4]], [initial.slice(0, 5), initial[5]],
      [[...initial, testFailed, first], initial[5]], [handoff, ready], [[...testingDirect, testFailed, repair], ready],
    ] as const) {
      const held = progress([...before, blocked])
      assert.match(held.label, next === ready ? /送验受阻/ : /开工受阻/)
      if (cause === 'paths') assert.match(held.recovery!, /路径.*批准范围/)
      assert.ok(held.recovery && held.state === 'blocked')
      assert.deepEqual(held.stages, progress([...before]).stages)
      const resumed = progress([...before, blocked, next])
      assert.ok(resumed.current.event === next && resumed.recovery === undefined)
    }
    for (const before of [direct, awaiting, [initial[0]], [...planned, event('pilot.review.failed')]])
      assert.deepEqual(progress([...before, blocked]), progress(before))
  }
})

test('预检和独测受阻与恢复', () => {
  const limit = progress([...initial, event('pilot.tester.limit.blocked'), retryClaim])
  assert.match(limit.label, /超时.*固定.*上限/)
  assert.match(limit.recovery!, /不可提时限续测/)
  const mixed = event('pilot.tester.mixed.blocked')
  for (const before of [initial, [...initial, testBlocked, retryClaim, testing[1]]]) {
    const held = progress([...before, mixed, retryBlock, retryClaim])
    assert.equal(held.events.at(-1), mixed)
    assert.match(held.label, /含已确认失败/)
    assert.match(held.recovery!, /核实已确认失败.*不可续测/)
  }
  const failedTest = [...initial, testBlocked]
  for (const before of [awaiting, failedTest]) {
    const legacy = progress([...before, genericBlock])
    assert.equal(legacy.label, '预检受阻，待宿主核对')
    assert.ok(legacy.current.event === before.at(-1) && legacy.state === 'blocked')
    assert.doesNotMatch(legacy.recovery!, /首次独测|续测/)
  }
  for (const [cause, reason, remedy, recovery] of [
    ['environment', '环境', '环境'], ['timeout', '超时', '时限', '提高'], ['tool', '工具', '工具', '工具恢复'],
    ['stream', '断流', '回执', '停止'], ['evidence', '证据', '补齐', '核实证据'], ['failed', '断言失败', '修复'],
    ['coverage', '验收', '对应'],
  ]) {
    for (const isRetry of [false, true]) {
      const before = isRetry ? failedTest : awaiting
      const blocked = event(`pilot.preflight.${isRetry ? 'retry' : 'initial'}.${cause}.blocked`)
      const held = progress([...before, blocked])
      assert.ok(held.state === 'blocked' && held.label.includes(reason) && held.recovery?.includes(remedy))
      assert.match(held.recovery!, isRetry ? /续测尚未认领/ : /首次独测尚未认领/)
      assert.ok(pilotEventName(blocked.event)?.includes(reason))
      assert.ok(held.repairRound === 0 && held.current.event === before.at(-1))
      assert.equal(held.stages.some(stage => stage.key === 'tester'), isRetry)
      const claim = isRetry ? retryClaim : testing[0]
      const resumed = progress([...before, blocked, claim, blocked])
      assert.ok(resumed.current.event === claim && resumed.recovery === undefined)
      assert.equal(resumed.events.filter(row => row === blocked).length, 1)
    }
    if (!recovery) continue
    const formal = event(`pilot.tester.${cause}.blocked`)
    const held = progress([...initial, formal])
    assert.ok(held.label.includes(reason) && held.recovery?.includes(recovery))
    const retry = progress([...initial, formal, retryBlock, retryClaim])
    if (cause === 'evidence') assert.deepEqual(retry, held)
    else assert.equal(retry.current.event, retryClaim)
    assert.match(held.recovery!, /各受阻项均须满足/)
    assert.equal(held.current.event, formal)
    assert.deepEqual(progress([...awaiting, formal]), progress(awaiting))
    const last = progress([...initial, testBlocked, retryClaim, testing[1], formal, retryClaim])
    assert.match(last.label, /续测受阻/)
    assert.match(last.recovery!, /不能再次续测/)
  }
})

test('忽略错序预检，受阻不交付', () => {
  for (const [before, blocked] of [
    [awaiting.slice(0, -1), initialBlock], [awaiting, retryBlock], [initial, genericBlock],
    [[...initial, testBlocked], initialBlock], [[...initial, testPassed], retryBlock],
    [[...initial, testBlocked, retryClaim, testing[1], testBlocked], retryBlock],
    [awaiting, event(initialBlock.event, 0, other)], [awaiting, event('pilot.preflight.initial.other.blocked')],
  ] as const) {
    assert.deepEqual(progress([...before, blocked]), progress([...before]))
  }
  const blocked = progress([...awaiting, initialBlock, retryClaim, testPassed, first, event('pilot.developer.completed')])
  assert.ok(blocked.state === 'blocked' && blocked.events.at(-1) === initialBlock)
})

test('同一批多因受阻按原阶段恢复', () => {
  const many = event('pilot.tester.stream.timeout.tool.blocked')
  for (const before of [initial, [...initial, testBlocked, retryClaim, testing[1]]]) {
    const held = progress([...before, many])
    assert.match(held.label, /断流.*超时.*工具/)
    assert.match(held.recovery!, /通道恢复.*提高.*工具恢复/)
    if (before === initial) assert.equal(progress([...before, many, retryClaim]).current.event, retryClaim)
    else assert.match(held.recovery!, /不能再次续测/)
  }
  for (const cause of ['evidence', 'limit', 'mixed']) {
    const block = event(`pilot.tester.${cause}.tool.blocked`)
    assert.equal(progress([...initial, block, retryBlock, retryClaim]).events.at(-1), block)
  }
  const early = event('pilot.preflight.initial.failed.timeout.blocked')
  assert.match(progress([...direct, early]).label, /断言失败.*超时/)
  assert.equal(progress([...direct, early, ready]).recovery, undefined)
  assert.deepEqual(progress([...initial, event('pilot.tester.tool.timeout.blocked')]), progress(initial))
})

test('预检失败重送不计返修', () => {
  const failed = event('pilot.preflight.initial.failed.blocked')
  const resubmitted = event(ready.event, 1)
  const recovered = progress([...direct, failed, initialBlock, resubmitted, event(ready.event, 2), event(completed.event, 3)])
  assert.equal(recovered.current.event, resubmitted)
  assert.deepEqual(recovered.events.slice(-4), [ready, failed, initialBlock, resubmitted])
  assert.equal(recovered.label, 'Codex 已送验，待工作台独测')
  assert.ok(recovered.recovery === undefined && recovered.repairRound === 0)
  assert.equal(recovered.stages.some(stage => stage.key === 'tester'), false)

  for (const before of [direct, [...direct, initialBlock], [...direct, genericBlock],
    [...direct, event(failed.event, 0, other)], [...direct, failed, testing[0]],
    [...testingDirect, testBlocked, event('pilot.preflight.retry.failed.blocked')], [...awaiting, failed]]) {
    assert.deepEqual(progress([...before, resubmitted]), progress(before))
  }
  assert.equal(progress([...direct, failed, event(ready.event, 1, other)]).state, 'blocked')
})

test('关闭工作台保留待审或原受阻审查，重新启用后才认领', () => {
  const disabled = event('pilot.audit.disabled')
  for (const route of [direct, awaiting]) {
    assert.deepEqual(progress([...route, disabled]), progress(route))
    const passed = [...route, ...testing, testPassed]
    for (const retry of [false, true]) {
      const before = retry ? [...passed, auditClaimed, auditStarted, event('pilot.audit.blocked')] : passed
      const blocked = progress([...before, disabled])
      assert.equal(blocked.state, 'blocked')
      assert.match(blocked.recovery ?? '', /启用工作台/)
      assert.deepEqual(blocked.audit, progress(before).audit)
      const claim = retry ? event('pilot.audit.retry_claimed') : auditClaimed
      const resumed = progress([...before, disabled, claim, disabled, auditStarted, auditPassed])
      assert.equal(resumed.audit?.event, auditPassed)
      assert.equal(resumed.recovery, undefined)
    }
  }
})

test('审查中释放占用', () => {
  const stop = event('pilot.developer.interrupted')
  const retry = [auditStarted, event('pilot.audit.blocked'), event('pilot.audit.retry_claimed')]
  for (const route of [direct, awaiting]) for (const tail of [[], [auditStarted], retry, [...retry, auditStarted]]) {
    const ended = progress([...route, ...testing, testPassed, auditClaimed, ...tail,
      stop, auditStarted, auditPassed, completed, event('pilot.developer.completed')])
    assert.ok(ended.state === 'failed' && ended.current.event === stop)
    assert.ok(!ended.audit && ended.events.at(-1) === stop && ended.events.includes(tail.at(-1) ?? auditClaimed))
  }
})

test('直连须独测和审查通过', () => {
  const passed = [...testing, testPassed]
  const audit = [auditClaimed, auditStarted, auditPassed]
  for (const partial of [[], [initialBlock], passed, audit, [...passed, auditPassed],
    [...passed, auditClaimed, auditStarted, event(auditPassed.event, 0, other)],
    [...passed, auditClaimed, auditStarted, event('pilot.audit.blocked')]]) {
    const held = progress([...direct, ...partial, event('pilot.developer.completed'), completed])
    assert.notEqual(held.state, 'success')
    assert.equal(held.events.includes(completed), false)
  }
  const done = progress([...direct, initialBlock, ...passed, ...audit, completed, initialBlock])
  assert.ok(done.current.event === completed && done.state === 'success' && done.recovery === undefined)
  assert.equal(done.stages.some(stage => stage.key === 'developer'), false)
})

test('直连失败新旧回执', async t => {
  t.mock.method(globalThis, 'fetch', async () => Response.json([]))
  const { page, pushEvents } = await mountMonitor(t, id)
  for (const failed of [event('pilot.codex.failed'), event('pilot.developer.failed')]) {
    assert.deepEqual(progress([...testingDirect, failed]), progress(testingDirect))
    for (const before of [direct, [...testingDirect, testFailed, repair]]) {
      const rows = [...before, failed, ready, completed]
      const [trace] = buildTraces(rows, startedAt)
      assert.equal(trace.pilotMetrics?.stages.some(item => item.stage === 'developer'), false)
      const ended = trace.pilot!
      assert.ok(ended.current.event === failed && ended.current.key === 'codex' && ended.state === 'failed')
      await pushEvents(rows)
      assert.ok(page.one('button', '失败上报'))
    }
  }
})

test('Codex 三轮返修', () => {
  const failed = [...testingDirect, testFailed]
  const defects = [...testing, testPassed, ...failedAudit]
  for (const before of [direct, [...testingDirect, testBlocked], [...testingDirect, testPassed],
    [...initial, testFailed]]) {
    assert.ok(!progress([...before, repair]).events.includes(repair))
  }
  assert.deepEqual(progress([...failed, first, review, stop, exhausted]), progress(failed))
  const repaired = [...failed, repair, repair, ready, ...defects, event(repair.event)]
  const released = event('pilot.developer.interrupted')
  const ended = progress([...repaired, released, ready, ...defects, repair, completed])
  assert.equal(ended.events.at(-1), released)
  assert.equal(ended.label, 'Codex 返修已中断')
  assert.equal(ended.state, 'failed')
  const next = progress([...repaired, completed])
  assert.equal(next.current.key, 'codex')
  assert.equal(next.repairRound, 2)
  assert.ok(next.events.includes(testFailed) && next.events.includes(auditDefects))
  assert.deepEqual(pilotRoundEvents(next), [repaired.at(-1)])
  assert.equal(next.stages.some(stage => stage.key === 'tester'), false)
  const rechecked = [...repaired, ready, ...testing, testPassed]
  assert.equal(progress([...rechecked, completed]).label, '独测已通过，待只读审查')
  assert.equal(progress([...rechecked, auditClaimed, auditStarted, auditPassed, completed]).state, 'success')
  const final = [...rechecked, ...failedAudit, repair, ready, ...testing]
  for (const tail of [[testFailed], [testPassed, ...failedAudit]]) {
    const max = progress([...final, exhausted, ...tail, repair, exhausted, exhausted, repair])
    assert.ok(max.repairRound === 3 && max.state === 'blocked')
    assert.deepEqual(max.events.slice(-2), [tail.at(-1), exhausted])
    assert.match(max.label, tail.length === 1 ? /独测.*人工/ : /审查.*人工/)
    const manual = event('pilot.codex.manual.started')
    for (const rows of [failed, final, [...initial, testFailed]]) {
      assert.deepEqual(progress([...rows, manual]), progress(rows))
    }
    const held = [...final, ...tail, exhausted, manual, manual]
    assert.equal(progress(held).repairRound, 4)
    assert.equal(progress(held).automaticRepairs, 3)
    assert.equal(progress(held).manualRepairs, 1)
    assert.equal(progress([...final, ...tail, manual]).current.event, manual)
    assert.match(progress([...held, event('pilot.launch.paths.blocked')]).label, /送验受阻/)
    const nextTest = [...held, ready, ...testing]
    assert.match(progress([...nextTest, ...tail, exhausted]).label, /人工.*等待/)
    for (const before of [final, nextTest]) {
      for (const [cause, reason, remedy] of [
        ['permission', '写入权限不足', '写入授权'], ['settings', '角色配置不可用', '推理档位'],
      ]) {
        const block = event(`pilot.launch.${cause}.blocked`)
        const rows = [...before, ...tail, exhausted, block, repair]
        const pending = progress(rows)
        assert.equal(pending.label, `人工接回受阻 · ${reason}`)
        assert.ok(pending.state === 'blocked' && pending.recovery?.includes(remedy))
        assert.match(pending.recovery!, /人工授权/)
        assert.equal(pending.events.at(-1), block)
        assert.equal(pending.repairRound, before === final ? 3 : 4)
        const resumed = progress([...rows, manual])
        assert.ok(resumed.current.event === manual && resumed.recovery === undefined)
        assert.equal(resumed.repairRound, pending.repairRound + 1)
      }
    }
    const metrics = event('pilot.native.tester.metrics')
    const [trace] = buildTraces([...nextTest, { ...metrics, native_round: 4, input_tokens: 9 },
      testPassed, auditClaimed, auditStarted, auditPassed, completed], startedAt)
    assert.equal(trace.pilot?.state, 'success')
    assert.equal(trace.inputTokens, 9)
    assert.equal(trace.pilotMetrics?.partial, true)
    assert.equal(trace.pilotMetrics?.stages.at(-1)?.round, 4)
    assert.ok(trace.pilotMetrics?.stages.every(item => item.stage !== 'developer'))
  }
})

test('历史未分类轮次保留原分类，不能从累计轮次推断人工授权', () => {
  const saved = { ...progress(direct), repairRound: 13, automaticRepairs: 3, manualRepairs: 2, unclassifiedRepairs: 8 }
  assert.equal(pilotRepairLabel(saved), '自动返修 3 轮 · 人工授权 2 次 · 历史未分类 8 轮')
  assert.equal(pilotRepairLabel({ ...saved, automaticRepairs: undefined, manualRepairs: undefined, unclassifiedRepairs: 13 }),
    '历史未分类 13 轮')
})

test('连续人工返修只计入已接回且有同轮独测证据的用量，保留直连缺测提示', async t => {
  const manual = event('pilot.codex.manual.started')
  const attempt = [testFailed, repair, ready, ...testing]
  const final = [...testingDirect, ...attempt, ...attempt, ...attempt, testFailed, exhausted]
  const fourth = { ...event('pilot.native.tester.metrics'), native_round: 4,
    input_tokens: 9, cached_input_tokens: 1, output_tokens: 5, elapsed_ms: 12,
    tool_count: 2, failed_tool_count: 0, native_complete: true }
  const fifth = { ...fourth, native_round: 5, input_tokens: 11 }
  const rows = [...final, fourth, manual, fourth, ready, ...testing, fourth, { ...fourth },
    testFailed, exhausted, manual, ready, ...testing, fourth, fifth,
    { ...fifth, event: 'pilot.native.developer.metrics' }, { ...fifth, request_id: other },
    { ...fifth, native_round: Number.MAX_SAFE_INTEGER + 1 }, testPassed]
  const getTrace = (events: LogEvent[]) => buildTraces(events, startedAt).find(trace => trace.id === id)!
  const trace = getTrace(rows)
  assert.equal(trace.inputTokens, 20)
  assert.equal(trace.pilotMetrics?.toolCount, 4)
  assert.equal(trace.pilotMetrics?.nativeElapsedMs, 24)
  assert.equal(trace.pilotMetrics?.partial, true)
  assert.deepEqual(trace.pilotMetrics?.stages.filter(stage => stage.row).map(stage => stage.round), [4, 5])
  assert.equal(trace.pilot?.repairRound, 5)
  assert.equal(trace.pilot?.automaticRepairs, 3)
  assert.equal(trace.pilot?.manualRepairs, 2)
  assert.equal(getTrace([...rows, { ...fifth, input_tokens: 3 }]).inputTokens, 9)
  assert.equal(getTrace([...final, repair, ready, ...testing, fourth]).inputTokens, undefined)

  t.mock.method(globalThis, 'fetch', async () => Response.json([]))
  const { page, pushEvents, fire } = await mountMonitor(t, id)
  await pushEvents(rows.filter(row => row.request_id === id))
  assert.match(page.one('figcaption').textContent, /自动返修 3 轮.*人工授权 2 次/)
  assert.doesNotMatch(page.one('figcaption').textContent, /计量不完整/)
  await fire(page.all('button').find(item => item.attributes.get('aria-label')?.startsWith('Codex 直连 ·'))!)
  const details = page.all('div').find(item => item.attributes.get('class') === 'pilot-role-details')!
  assert.match(details.textContent, /自动返修 3 轮.*人工授权 2 次/)
})

test('返修认领在原任务保留失败证据并重置当前独测，复测通过等待只读审查', () => {
  const events = [...initial, testFailed, review, first]
  const claimed = progress(events)
  assert.equal(claimed.repairRound, 1)
  assert.equal(claimed.current.event, first)
  assert.equal(claimed.stages.some(stage => stage.key === 'tester'), false)
  assert.ok(claimed.events.includes(testFailed))
  assert.deepEqual(pilotRoundEvents(claimed), [first])

  const passed = progress([...events, ...afterClaim(testPassed), second])
  assert.equal(passed.current.event, testPassed)
  assert.equal(passed.repairRound, 1)
  assert.equal(passed.state, 'unknown')
  assert.equal(passed.label, '独测已通过，待只读审查')
  assert.equal(passed.events.includes(second), false)
})

test('同候选技术续测通过后进入原任务审查与交付', () => {
  const blocked = event('pilot.tester.blocked')
  const retry = event('pilot.tester.retry_claimed')
  const completed = event('pilot.developer.completed')
  const verified = progress([...initial, blocked, retry, event('pilot.tester.started'),
    testPassed, auditClaimed, auditStarted, auditPassed, completed])
  assert.equal(verified.current.event, completed)
  assert.equal(verified.repairRound, 0)
  assert.ok(verified.events.includes(blocked))
  const repeated = progress([...initial, blocked, retry, event('pilot.tester.started'), blocked, retry])
  assert.equal(repeated.current.event, blocked)
  assert.equal(repeated.events.filter(item => item === retry).length, 1)
  assert.equal(progress([...initial, retry]).events.includes(retry), false)
})

test('监测忽略缺证、异号、跳轮和重复认领，受阻不得当作失败进入返修', () => {
  const cases: LogEvent[][] = [
    [...initial, first],
    [...initial, event('pilot.tester.blocked'), first],
    [...initial, testFailed, second],
    [...initial, testFailed, event(first.event, 0, other)],
    [initial[0], first, ...afterClaim(testPassed)],
  ]
  for (const events of cases) assert.equal(progress(events).repairRound, 0)

  const duplicate = progress([...initial, testFailed, first, ...afterClaim(testFailed), first])
  assert.equal(duplicate.repairRound, 1)
  assert.equal(duplicate.current.event, testFailed)
  assert.equal(duplicate.events.filter(item => item === first).length, 1)
})

test('总控判断待核实、停止和三轮耗尽均保留原失败节点', () => {
  const reviewing = progress([...initial, testFailed, review])
  assert.equal(reviewing.state, 'running')
  assert.equal(reviewing.current.event, testFailed)
  assert.equal(progress([...initial, testFailed, review], startedAt + 300_000).label, '返修决定未确认')

  const stopped = progress([...initial, testFailed, review, stop, first])
  assert.equal(stopped.state, 'blocked')
  assert.equal(stopped.label, '总控已停止返修')
  assert.equal(stopped.repairRound, 0)
  assert.equal(stopped.current.event, testFailed)
  assert.equal(progress([...initial, testFailed, exhausted]).events.includes(exhausted), false)

  const retry = progress([...initial, testFailed, first, ...afterClaim(testFailed),
    second, ...afterClaim(testFailed), third, ...afterClaim(testFailed),
    exhausted, event('pilot.repair.4.claimed')])
  assert.equal(retry.repairRound, 3)
  assert.equal(retry.current.event, testFailed)
  assert.equal(retry.label, '三轮返修后独测仍失败，等待人工处理')
  assert.equal(retry.events.filter(item => item === testFailed).length, 4)
})

test('审查缺陷触发同号返修，保留独测通过及旧审查并展示本轮进度', () => {
  const beforeAudit = [...initial, testPassed]
  assert.equal(progress([...beforeAudit, auditDefects, first]).repairRound, 0)
  assert.equal(progress([...beforeAudit, auditClaimed, auditStarted], startedAt + 300_000).label,
    '只读审查结果未确认')
  const failed = [...beforeAudit, ...failedAudit]
  assert.equal(progress(failed).label, '只读审查发现缺陷')
  assert.equal(progress([...failed, review]).label, '总控正在核对审查缺陷')
  assert.equal(progress([...failed, stop, first]).label, '总控已停止返修')
  const rechecked = [...failed, review, first, ...afterClaim(testPassed)]
  assert.equal(progress([...rechecked, auditDefects, second]).repairRound, 1)
  const delivered = event('pilot.developer.completed')
  assert.ok(!progress([...rechecked, delivered]).events.includes(delivered))
  const done = progress([...rechecked, auditClaimed, auditStarted, auditPassed])
  assert.equal(done.repairRound, 1)
  assert.equal(done.label, '只读审查已通过，待交付')
  assert.equal(done.current.event, testPassed)
  assert.ok(done.events.includes(auditDefects))
  assert.ok(!pilotRoundEvents(done).includes(auditDefects))
  assert.equal(progress([...rechecked, auditClaimed, auditStarted, auditPassed, delivered]).state, 'success')
})

test('独测和审查缺陷交替使用同一个三轮返修计数', () => {
  const retry = progress([...initial, testPassed, ...failedAudit, first,
    ...afterClaim(testFailed), second, ...afterClaim(testPassed), ...failedAudit, third,
    ...afterClaim(testPassed), ...failedAudit, exhausted, event('pilot.repair.4.claimed')])
  assert.equal(retry.repairRound, 3)
  assert.equal(retry.label, '三轮返修后审查仍发现缺陷，等待人工处理')
  assert.equal(retry.current.event, testPassed)
})

test('返修流程图沿用一条请求历史，右侧使用本轮开发和独测回执', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) =>
    Response.json(path === '/api/tasks' || path === '/api/pilot/status' ? [] : {}))
  const { page, pushEvents, fire } = await mountMonitor(t, id)
  const findNode = (role: string) => page.all('button').find(button =>
    button.attributes.get('aria-label')?.startsWith(`${role} ·`) &&
    button.attributes.get('aria-label')?.endsWith('查看阶段日志'))
  const details = () => page.all('div').find(node => node.attributes.get('class') === 'pilot-role-details')!

  await pushEvents([...initial, testFailed, event(first.event, 1000)])
  assert.match(page.one('aside').textContent, /请求历史 1/)
  assert.match(page.one('figcaption').textContent, /第 1 轮返修/)
  assert.equal(findNode('测试 Agent'), undefined)
  await fire(findNode('开发 Agent')!)
  assert.match(details().textContent, /开发接手未确认.*开发自检未记录/)
  await fire(page.one('button', '已认领待确认'))
  const edge = page.all('section').find(item => item.attributes.get('aria-label') === '连线详情')!
  assert.match(edge.textContent, /已认领第 1 轮返修/)
  assert.doesNotMatch(edge.textContent, /开发 Agent 已接手/)

  await pushEvents(afterClaim(event(testPassed.event, 2000), 2000), true)
  await fire(findNode('测试 Agent')!)
  assert.match(details().textContent, /独测已通过，待只读审查/)
  assert.ok(details().all('time').some(node => node.attributes.get('title') === event(testPassed.event, 2000).timestamp))
})
