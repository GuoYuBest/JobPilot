import assert from 'node:assert/strict'
import { test } from 'node:test'

import { mountMonitor } from './monitor-test-page.ts'
import { pilotRoundEvents } from './pilot-progress.ts'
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
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' ? [] : {}))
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
