import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { act } from 'react'
import { clockTime, resultTitle, roleName, sandboxName } from './labels.ts'
import { mountMonitor } from './monitor-test-page.ts'
import type { PilotStatus } from './pilot-contracts.ts'
import { id, other, timestamp, waiting } from './task-fixtures.ts'
import { buildTraces, type LogEvent } from './trace.ts'

function event(event: string, extras: Partial<LogEvent> = {}): LogEvent {
  return { event, request_id: id, timestamp, level: 'INFO', message: event, ...extras }
}

const start = event('request.started', { role: 'pilot' })
const finishCall = event('request.finished', { status: 'completed' })
const dispatched = event('pilot.plan.dispatched')
const ready = event('pilot.manager.ready')
const reviewed = event('pilot.review.completed')
const accepted = event('pilot.codex.started')
const finished = event('pilot.codex.completed')
const developerClaimed = event('pilot.developer.claimed')
const developerStarted = event('pilot.developer.started')
const developerReady = event('pilot.developer.ready')
const developerCompleted = event('pilot.developer.completed')
const testerClaimed = event('pilot.tester.claimed')
const testerStarted = event('pilot.tester.started')
const testerPassed = event('pilot.tester.passed')
const now = Date.parse(timestamp)

async function monitorWithStatus(t: TestContext, status: Partial<PilotStatus>) {
  const record: PilotStatus = {
    request_id: id, stage: 'review', state: 'unknown', label: '规划复核通过，未记录开发接手', recovery: null,
    automatic_repairs: 0, manual_repairs: 0, unclassified_repairs: 0, ...status,
  }
  t.mock.method(globalThis, 'fetch', async (path: string) =>
    Response.json(path === '/api/pilot/status' ? [record] : path === '/api/tasks' ? [] : {}))
  const monitor = await mountMonitor(t, id)
  const details = () => monitor.page.all('div').find(item => item.attributes.get('class') === 'pilot-role-details')!
  return { ...monitor, details }
}

for (const label of ['规划复核通过，未记录开发接手', '规划复核结果待核实']) {
  test(`无日志的「${label}」仍显示可查看的总控节点`, async t => {
    const { page, fire, details } = await monitorWithStatus(t, { label })
    const diagram = page.all('div').find(item => item.attributes.get('class') === 'pilot-request-diagram')!
    assert.ok(Number.parseFloat(Reflect.get(diagram.style, 'width')) > 0)
    const node = diagram.one('ol').one('li').one('button')
    assert.ok(node.textContent.includes('总控 Agent') && node.textContent.includes(label))
    assert.equal(diagram.all('time').length, 0)
    assert.equal(diagram.all('button').length, 1)
    await fire(node)
    assert.ok(details().textContent.includes(label))
    assert.equal(details().all('time').length, 0)
  })
}

test('桌面已交付但没有直连事件时，详情把缺失范围限定为日志', async t => {
  const label = '桌面 Codex 已交付'
  const { page, pushEvents, details } = await monitorWithStatus(t, { stage: 'codex', state: 'success', label })
  await pushEvents([start, dispatched, ready, reviewed])
  assert.ok(page.one('figcaption').textContent.includes(label))
  assert.ok(details().textContent.includes(label))
  assert.match(details().textContent, /接手日志未记录.*直连日志未记录/)
  assert.doesNotMatch(details().textContent, /交付状态未记录|原聊天接手未记录/)
  assert.equal(details().all('time').length, 0)
})

test('新轮次待人工批准不引用旧完成时间、交接连线和上轮错误，日志仍可查', async t => {
  const { page, pushEvents, details } = await monitorWithStatus(t, {
    stage: 'codex', state: 'blocked', label: '待人工批准', recovery: '请核实本次批准',
    automatic_repairs: 3, manual_repairs: 2, unclassified_repairs: 8,
  })
  for (const prior of [finished, event('pilot.codex.failed')]) {
    await pushEvents([dispatched, ready, reviewed, accepted, { ...prior, timestamp: new Date(now + 14000).toISOString() }])
    const flow = page.one('figure')
    assert.match(flow.textContent, /待人工批准.*自动返修 3 轮.*人工授权 2 次.*历史未分类 8 轮/)
    assert.doesNotMatch(flow.textContent, /交接给 Codex|开发结果回传|失败上报/)
    assert.match(details().textContent, /待人工批准.*请核实本次批准/)
    assert.doesNotMatch(details().textContent, /Codex 已接手|开发已完成|开发失败/)
    assert.equal(details().all('time').length, 0)
    assert.ok(page.all('section').find(item => item.attributes.get('id') === 'events')!.textContent.includes(prior.event))
  }
})

test('同轮只读审查待核实与独测通过各自保留来源，回传连线只用独测记录', async t => {
  const label = '只读审查结果待核实'
  const { page, pushEvents, fire, details } = await monitorWithStatus(t, { stage: 'tester', label })
  const passed = { ...testerPassed, timestamp: new Date(now + 17000).toISOString() }
  const audit = event('pilot.audit.started', { timestamp: new Date(now + 19000).toISOString() })
  await pushEvents([dispatched, ready, reviewed, accepted, event('pilot.codex.ready'), testerClaimed,
    testerStarted, passed, event('pilot.audit.claimed', { timestamp: new Date(now + 18000).toISOString() }), audit])
  const node = page.all('button').find(item => item.attributes.get('aria-label')?.startsWith('测试 Agent ·'))!
  assert.ok(node.textContent.includes(label))
  assert.equal(node.all('time').length, 0)
  await fire(node)
  const evidence = details().all('dd')
  assert.ok(details().textContent.includes(label))
  assert.ok(evidence.some(item => item.textContent.includes('独测已通过') &&
    item.one('time').attributes.get('title') === passed.timestamp))
  assert.ok(evidence.some(item => item.textContent.includes('只读审查') &&
    item.one('time').attributes.get('title') === audit.timestamp))
  for (const item of evidence) if (item.textContent.includes(label)) assert.equal(item.all('time').length, 0)
  await fire(page.one('button', '独测结果回传'))
  const edge = page.all('section').find(item => item.attributes.get('aria-label') === '连线详情')!
  assert.match(edge.textContent, /独测已通过/)
  assert.ok(!edge.textContent.includes(label))
  assert.equal(edge.one('time').textContent, clockTime(passed.timestamp))
})

test('完全访问、历史沙箱和未知权限使用可区分的标签', () => {
  assert.equal(sandboxName('danger-full-access'), '完全访问')
  assert.equal(sandboxName('workspace-write'), '工作区读写')
  assert.equal(sandboxName('read-only'), '只读')
  assert.equal(sandboxName('unrecognized'), '未知')
})

test('未见阶段记录的历史总控调用不会被标记为整单完成', () => {
  const [trace] = buildTraces([start, event('agent.started', { role: 'pilot' }), finishCall,
    event('request.resumed', { role: 'pilot' }), event('agent.started', { role: 'pilot' }), finishCall], now)
  assert.equal(roleName('pilot'), '总控 Agent')
  assert.equal(trace.state, 'success')
  assert.equal(trace.pilot?.state, 'unknown')
  assert.equal(resultTitle(trace), '流程未确认')
  assert.deepEqual(trace.pilot?.stages.map(stage => [stage.name, stage.state]), [
    ['接收与分派', 'unknown'], ['项目经理', 'unknown'], ['规划复核', 'unknown'],
  ])
})

test('复核、接手、开发完成依同编号证据顺序确认，陈旧开始记录的结果仍未知', () => {
  const [waiting] = buildTraces([start, dispatched, ready, reviewed, finishCall], now)
  assert.equal(waiting.pilot?.stages[1].state, 'success')
  assert.equal(waiting.pilot?.state, 'unknown')
  assert.equal(resultTitle(waiting), '规划已复核')
  for (const events of [[start, finished], [start, dispatched, ready, reviewed, finished],
    [start, dispatched, ready, accepted, reviewed, finished],
    [start, dispatched, ready, reviewed, { ...accepted, request_id: other }, finished]]) {
    const trace = buildTraces(events, now).find(trace => trace.id === id)
    assert.equal(trace?.pilot?.stages[3], undefined)
  }
  const [active] = buildTraces([start, dispatched, ready, reviewed, accepted], now)
  assert.equal(active.pilot?.state, 'running')
  const [stale] = buildTraces([start, dispatched, ready, reviewed, accepted], now + 300_000)
  assert.equal(stale.pilot?.state, 'unknown')
  assert.equal(resultTitle(stale), 'Codex 已接手，结果未确认')
  const [done] = buildTraces([start, dispatched, ready, reviewed, accepted, finished], now)
  assert.equal(done.pilot?.state, 'success')
  assert.equal(resultTitle(done), 'Codex 开发已完成')
})

test('规划复核缺同号有效经理回执时不足以确认直连', () => {
  for (const reports of [[], [event('pilot.manager.invalid')], [ready, event('pilot.manager.invalid')],
    [{ ...ready, request_id: other }]]) {
    const trace = buildTraces([start, dispatched, ...reports, reviewed, accepted, finished], now)
      .find(trace => trace.id === id)
    assert.equal(trace?.pilot?.stages[2].state, 'unknown')
    assert.equal(trace?.pilot?.stages[3], undefined)
    assert.ok(trace?.events.includes(reviewed))
  }
})

test('新的经理回执使接手前的复核失效，已确认的交接保留原证据', () => {
  const invalid = event('pilot.manager.invalid')
  const corrected = event('pilot.manager.ready')
  const repeatReview = event('pilot.review.completed')
  const planning = [start, dispatched, ready, reviewed]
  for (const update of [invalid, corrected]) {
    const [trace] = buildTraces([...planning, update, accepted, finished], now)
    assert.equal(trace.pilot?.stages[2].state, 'unknown')
    assert.equal(trace.pilot?.stages[3], undefined)
    assert.ok(trace.events.includes(reviewed))
  }
  const [rechecked] = buildTraces([...planning, invalid, corrected, repeatReview, accepted, finished], now)
  assert.equal(rechecked.pilot?.stages[2].event, repeatReview)
  assert.equal(rechecked.pilot?.state, 'success')
  const [handoff] = buildTraces([...planning, accepted, invalid, finished], now)
  assert.equal(handoff.pilot?.stages[1].event, ready)
  assert.equal(handoff.pilot?.stages[2].event, reviewed)
  assert.equal(handoff.pilot?.state, 'success')
  assert.ok(handoff.events.includes(invalid))
})

test('同一请求的明确终态不被重复开始或相冲突的终态覆盖', () => {
  const failed = event('pilot.codex.failed')
  const [trace] = buildTraces([start, dispatched, ready, reviewed, accepted, failed, accepted, finished], now)
  assert.equal(trace.pilot?.stages[3].event, failed)
  assert.equal(trace.pilot?.state, 'failed')
  assert.ok(trace.events.includes(finished))
})

test('开发 Agent 按已认领、启动、待验收和已交付的同号证据推进', () => {
  const planning = [start, dispatched, ready, reviewed]
  const progressions = [
    [[developerClaimed], 'unknown', '开发已认领，等待确认接手'],
    [[developerClaimed, developerStarted], 'running', '开发 Agent 已接手'],
    [[developerClaimed, developerStarted, developerReady], 'unknown', '自检已回传，待独立验收'],
    [[developerClaimed, developerStarted, developerReady, developerCompleted], 'success', '开发已交付'],
  ] as const
  for (const [events, state, label] of progressions) {
    const [trace] = buildTraces([...planning, ...events, finishCall], now)
    assert.equal(trace.pilot?.state, state)
    assert.equal(trace.pilot?.current.key, 'developer')
    assert.equal(resultTitle(trace), label)
  }

  const [stale] = buildTraces([...planning, developerClaimed, developerStarted], now + 300_000)
  assert.equal(stale.pilot?.state, 'unknown')
  assert.equal(resultTitle(stale), '开发 Agent 已接手，结果未确认')

  for (const badChain of [
    [developerStarted, developerReady, developerCompleted],
    [developerClaimed, developerReady, developerCompleted],
    [developerClaimed, developerStarted, developerCompleted],
  ]) {
    const [trace] = buildTraces([...planning, ...badChain], now)
    assert.notEqual(trace.pilot?.state, 'success')
    assert.ok(trace.events.includes(developerCompleted))
  }
  const [withoutReview] = buildTraces([start, dispatched, ready, developerClaimed, developerStarted], now)
  assert.equal(withoutReview.pilot?.stages.some(stage => stage.key === 'developer'), false)
  const wrongId = { ...developerReady, request_id: other }
  const own = buildTraces([...planning, developerClaimed, developerStarted, wrongId, developerCompleted], now)
    .find(trace => trace.id === id)
  assert.equal(own?.pilot?.current.event, developerStarted)
})

test('开发 Agent 的异常保持原结果，直连和开发 Agent 记录不能互相补齐', () => {
  const planning = [start, dispatched, ready, reviewed]
  const endings = [
    [[developerClaimed], 'pilot.developer.interrupted', 'failed'],
    [[developerClaimed, developerStarted], 'pilot.developer.blocked', 'blocked'],
    [[developerClaimed, developerStarted, developerReady], 'pilot.developer.failed', 'failed'],
  ] as const
  for (const [events, name, state] of endings) {
    const finalEvent = event(name)
    const [trace] = buildTraces([...planning, ...events, finalEvent,
      developerClaimed, developerStarted, developerReady, developerCompleted], now)
    assert.equal(trace.pilot?.state, state)
    assert.equal(trace.pilot?.current.event, finalEvent)
  }
  const [native] = buildTraces([...planning, developerClaimed, developerStarted, accepted, finished], now)
  assert.equal(native.pilot?.current.event, developerStarted)
  assert.ok(native.pilot?.events.every(event => !event.event.startsWith('pilot.codex.')))
  const [direct] = buildTraces([...planning, accepted, developerClaimed, developerStarted, developerReady, developerCompleted, finished], now)
  assert.equal(direct.pilot?.current.event, finished)
  assert.ok(direct.pilot?.events.every(event => !event.event.startsWith('pilot.developer.')))
})

test('独测节点接受同号且有开发回执的测试链，历史开发不补独测事件', () => {
  const planning = [start, dispatched, ready, reviewed]
  const inDevelopment = [...planning, developerClaimed, developerStarted]
  const awaiting = [...inDevelopment, developerReady]
  for (const events of [
    [...inDevelopment, testerClaimed, testerStarted, testerPassed, developerReady],
    [...awaiting, testerStarted, testerPassed],
    [...awaiting, { ...testerClaimed, request_id: other }, testerStarted, testerPassed],
    [...planning, accepted, testerClaimed, testerStarted, testerPassed, finished],
    [...awaiting, developerCompleted, testerClaimed, testerStarted, testerPassed],
  ]) {
    const trace = buildTraces(events, now).find(trace => trace.id === id)
    assert.equal(trace?.pilot?.stages.some(stage => stage.key === 'tester'), false)
  }
  const [claimed] = buildTraces([...awaiting, testerClaimed, testerPassed, developerCompleted], now)
  assert.equal(claimed.pilot?.current.event, testerClaimed)
  const [stale] = buildTraces([...awaiting, testerClaimed, testerStarted], now + 300_000)
  assert.equal(resultTitle(stale), '独测已开始，结果未确认')
  const [passed] = buildTraces([...awaiting, testerClaimed, testerStarted, testerPassed], now)
  assert.equal(passed.pilot?.current.event, testerPassed)
  assert.equal(passed.pilot?.state, 'unknown')
  assert.equal(resultTitle(passed), '独测已通过，待只读审查')
  const [completed] = buildTraces([...awaiting, testerClaimed, testerStarted, testerPassed, developerCompleted], now)
  assert.equal(completed.pilot?.state, 'success')
  assert.equal(completed.pilot?.current.event, developerCompleted)
  for (const [outcome, state] of [['failed', 'failed'], ['blocked', 'blocked'], ['interrupted', 'failed']]) {
    const terminal = event(`pilot.tester.${outcome}`)
    const [trace] = buildTraces([...awaiting, testerClaimed, testerStarted, terminal, testerPassed, developerCompleted], now)
    assert.equal(trace.pilot?.current.event, terminal)
    assert.equal(trace.pilot?.state, state)
  }
})

test('真实独测节点展示原请求回传、右栏详情及阶段日志', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' || path === '/api/pilot/status' ? [] : {}))
  const { page, pushEvents, fire } = await mountMonitor(t, id)
  const node = () => page.all('button').find(item =>
    item.attributes.get('aria-label')?.startsWith('测试 Agent ·'))
  await pushEvents([start, dispatched, ready, reviewed, developerClaimed, developerStarted, developerReady])
  assert.equal(node(), undefined)
  const top = page.one('main').all('div').find(item => item.attributes.get('class') === 'dock-request-top')!
  assert.equal(top.all('dl').some(item => item.attributes.get('aria-label') === '请求概览'), false)
  assert.doesNotMatch(top.textContent, /日志摘要/)
  await pushEvents([testerClaimed, testerStarted, testerPassed], true)
  assert.match(node()!.textContent, /独测已通过，待只读审查/)
  assert.match(page.one('aside').textContent, /请求历史 1/)
  await fire(node()!)
  const detail = page.all('div').find(item => item.attributes.get('class') === 'pilot-role-details')!
  assert.match(detail.textContent, /候选版本独立验证.*原任务接手.*测试 Agent 已接手/)
  const logs = page.all('section').find(item => item.attributes.get('id') === 'events')!.one('table')
  assert.match(logs.textContent, /pilot\.tester\.passed/)
  assert.doesNotMatch(logs.textContent, /pilot\.developer\.ready/)
  await fire(page.one('button', '独测结果回传'))
  const edges = page.all('section').find(item => item.attributes.get('aria-label') === '连线详情')!
  assert.match(edges.textContent, /测试 Agent → 总控 Agent.*独测已通过，待只读审查/)
})

test('逐项进度和异常不产生结果连线，恢复后清除旧提示并保留同号记录', async t => {
  t.mock.timers.enable({ apis: ['Date', 'setInterval'], now })
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' || path === '/api/pilot/status' ? [] : {}))
  const { page, pushEvents } = await mountMonitor(t, id)
  const caption = () => page.one('figcaption').textContent
  const detail = () => page.all('div').find(item => item.attributes.get('class') === 'pilot-role-details')!.textContent
  const logs = () => page.all('section').find(item => item.attributes.get('id') === 'events')!.one('table').textContent
  const passed = event('pilot.tester.check.passed', { message: '模拟原始输出' })
  await pushEvents([start, dispatched, ready, reviewed, accepted, event('pilot.codex.ready'), testerClaimed,
    testerStarted, passed, event('pilot.tester.check.unverified')])
  assert.match(caption(), /已记录 2 项.*通过 1.*未核实 1.*整轮待签收/)
  assert.match(detail(), /逐项检查.*已记录 2 项/)
  await pushEvents([event('pilot.tester.storage.unconfirmed', { message: '模拟错误正文' }),
    event('pilot.tester.communication.unconfirmed')], true)
  assert.match(caption(), /签收未确认.*读写.*通信.*原宿主.*退出.*授权/)
  assert.match(detail(), /当前阻碍.*读写.*恢复条件.*原编号.*最多一次/)
  assert.doesNotMatch(page.one('figure').textContent, /正在独立测试|独测结果回传|独测已通过/)
  assert.doesNotMatch(caption() + detail() + logs(), /模拟原始输出|模拟错误正文/)
  await pushEvents([event('pilot.tester.recovery_claimed'), testerPassed], true)
  assert.match(detail(), /恢复续测已认领.*原任务接手未确认/)
  assert.doesNotMatch(caption() + detail(), /通信|读写|已记录 2 项|独测已通过/)
  assert.match(logs(), /pilot\.tester\.storage\.unconfirmed/)
  await pushEvents([testerStarted, passed, testerPassed], true)
  assert.match(caption(), /独测已通过.*已记录 1 项.*通过 1.*未核实 0/)
  assert.doesNotMatch(detail(), /整轮待签收|恢复条件/)
  assert.match(page.one('figure').textContent, /独测结果回传/)
})

test('原请求在开工、首次独测和续测预检受阻时展示恢复条件，认领后清除提示', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' || path === '/api/pilot/status' ? [] : {}))
  const { page, pushEvents } = await mountMonitor(t, id)
  const caption = () => page.one('figcaption').textContent
  const detail = () => page.all('div').find(item => item.attributes.get('class') === 'pilot-role-details')!.textContent
  const testing = () => page.all('button').find(item => item.attributes.get('aria-label')?.startsWith('测试 Agent ·'))
  await pushEvents([start, dispatched, event('pilot.launch.paths.blocked')])
  assert.match(caption(), /开工受阻.*路径.*批准范围/)
  assert.match(detail(), /恢复条件.*批准范围/)
  assert.doesNotMatch(page.one('figure').textContent, /交接给|候选交接/)

  await pushEvents([ready, reviewed, accepted, event('pilot.codex.ready'), event('pilot.preflight.initial.timeout.blocked')], true)
  assert.match(caption(), /首次独测预检受阻.*超时.*首次独测尚未认领.*时限/)
  assert.match(page.one('aside').textContent, /首次独测预检受阻/)
  assert.doesNotMatch(caption(), /开工受阻/)
  assert.equal(testing(), undefined)
  await pushEvents([testerClaimed, testerStarted, event('pilot.tester.timeout.blocked')], true)
  assert.match(caption(), /独立测试受阻.*超时.*提高.*时限/)
  assert.doesNotMatch(caption(), /预检/)
  await pushEvents([event('pilot.preflight.retry.stream.blocked')], true)
  assert.match(caption(), /续测预检受阻.*断流.*续测尚未认领.*回执/)
  assert.match(testing()!.textContent, /独立测试受阻/)
  await pushEvents([event('pilot.tester.retry_claimed')], true)
  assert.doesNotMatch(caption(), /预检|断流/)
  assert.match(detail(), /同候选续测已认领.*原任务接手未确认/)
  assert.doesNotMatch(page.one('figure').textContent, /独测结果回传/)
  await pushEvents([testerStarted, testerPassed, event('pilot.audit.claimed'), event('pilot.audit.started'),
    event('pilot.audit.defects')], true)
  assert.match(detail(), /独测已通过.*只读审查发现缺陷/)
  assert.doesNotMatch(detail(), /待只读审查/)
  await pushEvents([event('pilot.codex.repair.started')], true)
  assert.equal(testing(), undefined)
  assert.match(detail(), /Codex 已接手返修/)
  assert.doesNotMatch(detail(), /只读审查发现缺陷/)
  await pushEvents([event('pilot.codex.ready'), testerClaimed, testerStarted, testerPassed,
    event('pilot.audit.claimed'), event('pilot.audit.started'), event('pilot.audit.passed'), finished], true)
  assert.match(caption(), /Codex 开发已完成/)
  assert.match(detail(), /独测已通过.*只读审查已通过/)
  assert.doesNotMatch(page.one('figure').textContent, /开发 Agent|尚未认领|预检受阻/)
})

test('直连返修仅计本轮有据的原生测试，拒绝旧轮指标且不生成开发 Agent', () => {
  const metrics = event('pilot.native.tester.metrics', { native_round: 0, input_tokens: 12 })
  const candidate = [event('pilot.codex.ready'), testerClaimed, testerStarted]
  const [trace] = buildTraces([start, dispatched, ready, reviewed, accepted,
    ...candidate, metrics, event('pilot.tester.failed'), event('pilot.codex.repair.started'),
    ...candidate, { ...metrics }, { ...metrics, native_round: 1, input_tokens: 9 }, testerPassed], now)
  assert.equal(trace.inputTokens, 21)
  assert.equal(trace.pilotMetrics?.partial, true)
  assert.deepEqual(trace.pilotMetrics?.stages.map(({ stage, round }) => [stage, round]),
    [['manager', 0], ['tester', 0], ['tester', 1]])
})

test('人工释放须先结束在途独测', async t => {
  const direct = [start, dispatched, ready, reviewed, accepted]
  const submitted = [...direct, event('pilot.codex.ready')]
  const testing = [...submitted, testerClaimed, testerStarted]
  const stopped = event('pilot.developer.interrupted')
  for (const before of [direct, [...submitted, testerClaimed], testing]) {
    const [ignored] = buildTraces([...before, stopped], now)
    assert.equal(ignored.pilot?.events.includes(stopped), false)
  }
  const released = [...testing, event('pilot.tester.interrupted'), stopped]
  for (const events of [[...submitted, stopped], released]) {
    const [trace] = buildTraces([...events, testerClaimed, finished], now)
    assert.equal(trace.pilot?.current.event, stopped)
    assert.equal(trace.pilot?.current.key, 'codex')
    assert.equal(trace.pilot?.state, 'failed')
    assert.equal(trace.pilotMetrics?.stages.some(item => item.stage === 'developer'), false)
  }
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' || path === '/api/pilot/status' ? [] : {}))
  const { page, pushEvents, fire } = await mountMonitor(t, id)
  const detail = () => page.all('div').find(item => item.attributes.get('class') === 'pilot-role-details')!.textContent
  await pushEvents([...testing, testerPassed, event('pilot.audit.claimed'), event('pilot.audit.started')])
  assert.match(detail(), /只读审查/)
  await pushEvents([stopped], true)
  assert.doesNotMatch(detail(), /只读审查/)
  assert.match(page.one('figcaption').textContent, /Codex 送验已中断/)
  await fire(page.one('button', '中断上报'))
  const edge = page.all('section').find(item => item.attributes.get('aria-label') === '连线详情')!
  assert.match(edge.textContent, /Codex 送验已中断/)
  assert.doesNotMatch(edge.textContent, /开发 Agent/)
})

test('请求历史按卡片显示有据的统计，详情保留复制、布局复位和日志筛选', async t => {
  const old = 'c'.repeat(32)
  const summaries = { [id]: '检查请求统计', [other]: '部分日志', [old]: '旧任务' }
  t.mock.method(globalThis, 'fetch', async (path: string) => {
    if (path === '/api/pilot/status') return Response.json([])
    if (path === '/api/tasks') return Response.json([old])
    if (path === '/api/tasks/summaries') return Response.json(summaries)
    assert.equal(path, '/api/tasks/' + old)
    return Response.json({ ...waiting, request_id: old, summary: summaries[old] })
  })
  const { page, browser, pushEvents, fire } = await mountMonitor(t, id)
  Object.assign(browser, {
    history: {
      replaceState: (_: unknown, __: string, url: URL) => {
        browser.location.href = url.href
      },
    },
  })
  await pushEvents([
    { ...start, entry: 'chat' }, dispatched, ready, reviewed,
    event('turn.completed', { input_tokens: 0, output_tokens: 0 }),
    event('tool.started', { item_id: 'fixture-tool' }),
    event('tool.failed', { item_id: 'fixture-tool', level: 'ERROR' }),
    { ...finishCall, elapsed_ms: 0 },
    { ...finishCall, request_id: other, timestamp: '2026-01-01T00:01:15Z' },
  ])

  const history = page.one('aside')
  const card = (title: string) => history.all('button').find(node => node.attributes.get('title')?.startsWith(title))!
  const metrics = (title: string) => card(title).all('span')
    .find(node => node.attributes.get('class') === 'history-metrics')?.children.map(item => item.textContent)
  assert.deepEqual(metrics(summaries[id]), ['耗时 0 ms', '0 Token', '工具 1 次', '部分计量'])
  assert.deepEqual(metrics(summaries[other]), ['耗时 —', '— Token', '工具 0 次'])
  assert.equal(metrics(summaries[old]), undefined)
  assert.equal(card(summaries[id]).one('time').textContent, '00:00:00')
  assert.equal(card(summaries[other]).one('time').textContent, '00:01:15')
  assert.equal(card(summaries[old]).all('time').length, 0)
  assert.match(card(summaries[id]).one('small').textContent, /#aaaaaaaa.*规划已复核/)
  assert.equal(card(summaries[other]).one('small').textContent, '#bbbbbbbb')

  const main = page.one('main')
  const top = main.all('div').find(node => node.attributes.get('class') === 'dock-request-top')!
  assert.equal(top.all('h1').length, 0)
  const overview = top.all('dl').find(node => node.attributes.get('aria-label') === '请求概览')!
  assert.deepEqual(overview.all('dt').map(node => node.textContent), ['工具'])
  assert.doesNotMatch(top.textContent, /日志摘要|请求摘要|检查请求统计/)
  assert.ok(top.all('div').every(node => !node.attributes.get('class')?.includes('dock-summary-line')))
  const detailBar = main.all('div').find(node => node.attributes.get('class') === 'panel-bar dock-detail-bar')!
  const removeItem = t.mock.fn()
  Object.assign(localStorage, { removeItem })
  await fire(detailBar.one('button', '恢复默认布局'))
  assert.equal(removeItem.mock.callCount(), 1)
  const copy = () => page.one('main').all('button').find(node => node.attributes.get('aria-label') === '复制请求 ID')
  await fire(main.one('button', '请求与需求'))
  assert.equal(copy()?.attributes.get('title'), id)

  const logs = main.all('section').find(item => item.attributes.get('id') === 'events')!
  const logLevel = logs.one('select')
  logLevel.value = 'errors'
  await fire(logLevel, 'change')
  assert.equal(logs.one('tbody').all('tr').length, 1)
  assert.match(logs.one('tbody').textContent, /tool\.failed/)

  const stateFilter = history.one('select')
  stateFilter.value = 'errors'
  await fire(stateFilter, 'change')
  assert.equal(history.all('button').filter(node => node.attributes.has('aria-current')).length, 1)
  await fire(history.all('button').find(node => node.textContent.trim() === '含错误日志')!)
  await fire(card(summaries[other]))
  assert.equal(card(summaries[other]).attributes.get('aria-current'), 'true')
  const resumed = { request_id: other, timestamp: '2026-01-01T00:02:00Z' }
  await pushEvents([
    event('request.resumed', resumed),
    event('turn.completed', { ...resumed, input_tokens: 1000, output_tokens: 24 }),
    { ...finishCall, ...resumed, timestamp: '2026-01-01T00:02:02Z', elapsed_ms: 2000 },
  ], true)
  assert.deepEqual(metrics(summaries[other]), ['耗时 2.00 s', '1,024 Token', '工具 0 次'])
  assert.deepEqual(metrics(summaries[id]), ['耗时 0 ms', '0 Token', '工具 1 次', '部分计量'])
  await fire(card(summaries[old]))
  assert.equal(copy()?.attributes.get('title'), old)
  assert.match(page.one('main').textContent, /当前日志窗口没有此任务的事件/)
  assert.match(page.one('main').textContent, /请求摘要\s*旧任务/)
})

test('非 Pilot 请求的摘要只在请求节点详情显示，顶部保留意图和角色信息', async t => {
  t.mock.method(globalThis, 'fetch', async () => Response.json([]))
  const { page, pushEvents } = await mountMonitor(t, id)
  await pushEvents([event('request.started', { request_summary: '查看已记录的摘要' })])
  const top = page.one('main').all('div').find(item => item.attributes.get('class') === 'dock-request-top')!
  const overview = top.all('dl').find(item => item.attributes.get('aria-label') === '请求概览')!
  assert.deepEqual(overview.all('dt').map(item => item.textContent), ['意图', '候选角色', '实际调用'])
  assert.doesNotMatch(top.textContent, /日志摘要|查看已记录的摘要/)
  const details = page.one('main').all('section').find(item => item.attributes.get('class') === 'panel details')!
  assert.match(details.textContent, /日志摘要\s*查看已记录的摘要/)
})

test('同号原生角色计量保留真实零、累计一次并标记历史缺测', () => {
  const manager = event('pilot.native.manager.metrics', { input_tokens: 20, cached_input_tokens: 6,
    output_tokens: 3, elapsed_ms: 80, tool_count: 1, failed_tool_count: 1, native_complete: true })
  const developer = event('pilot.native.developer.metrics', { input_tokens: 0, cached_input_tokens: 0,
    output_tokens: 0, elapsed_ms: 0, tool_count: 0, failed_tool_count: 0, native_complete: true })
  const tester = event('pilot.native.tester.metrics', { elapsed_ms: 10, native_complete: false })
  const traces = buildTraces([start, dispatched, ready, reviewed, developerClaimed, developerStarted,
    developerReady, testerClaimed, testerStarted, testerPassed, manager, manager, developer, tester,
    { ...manager, request_id: other }, event('turn.completed', { role: 'pilot',
      input_tokens: 10, cached_input_tokens: 2, output_tokens: 5 }),
    event('turn.completed', { role: 'another', input_tokens: 500, output_tokens: 40 }),
    { ...finishCall, elapsed_ms: 60 }], now)
  const trace = traces.find(item => item.id === id)!
  assert.equal(trace.inputTokens, 30)
  assert.equal(trace.cachedInputTokens, 8)
  assert.equal(trace.outputTokens, 8)
  assert.equal(trace.elapsedMs, 60)
  assert.equal(trace.pilotMetrics?.nativeElapsedMs, 90)
  assert.equal(trace.pilotMetrics?.toolCount, 1)
  assert.equal(trace.pilotMetrics?.stages.find(item => item.stage === 'developer')?.row?.tool_count, 0)
  assert.equal(trace.pilotMetrics?.partial, true)
  const [historical] = buildTraces([start, dispatched, ready, finishCall], now)
  assert.equal(historical.pilotMetrics?.toolCount, undefined)
  assert.equal(historical.pilotMetrics?.partial, true)
})

test('原生阶段计量齐全时，请求可以有已确认的零次工具调用', () => {
  const zero = { input_tokens: 0, cached_input_tokens: 0, output_tokens: 0, elapsed_ms: 10,
    tool_count: 0, failed_tool_count: 0, native_complete: true }
  const events = [start, dispatched, ready, reviewed, developerClaimed, developerStarted,
    developerReady, testerClaimed, testerStarted, testerPassed, finishCall,
    event('pilot.native.manager.metrics', zero), event('pilot.native.developer.metrics', zero),
    event('pilot.native.tester.metrics', zero),
    event('turn.completed', { role: 'pilot', input_tokens: 10, output_tokens: 5 })]
  const [complete] = buildTraces(events, now)
  assert.equal(complete.pilotMetrics?.toolCount, 0)
  assert.equal(complete.pilotMetrics?.partial, false)
  const [withUnmeasuredDirectRun] = buildTraces([...events, event('pilot.codex.started')], now)
  assert.equal(withUnmeasuredDirectRun.pilotMetrics?.toolCount, undefined)
  assert.equal(withUnmeasuredDirectRun.pilotMetrics?.partial, true)
  const [withObservedTool] = buildTraces([
    ...events, event('pilot.codex.started'), event('tool.started', { tool: 'shell' }),
  ], now)
  assert.equal(withObservedTool.pilotMetrics?.toolCount, 1)
  assert.equal(withObservedTool.pilotMetrics?.partial, true)
})

test('同一请求按首次和返修分别累加，重复事件只计入各自轮次一次', () => {
  const usage = { input_tokens: 10, cached_input_tokens: 5, output_tokens: 2, elapsed_ms: 40,
    tool_count: 1, failed_tool_count: 0, native_complete: true }
  const repairDeveloper = event('pilot.native.developer.metrics', { ...usage, native_round: 1 })
  const repairTester = event('pilot.native.tester.metrics', { ...usage, native_round: 1,
    input_tokens: 18, output_tokens: 3, elapsed_ms: 45, tool_count: 2 })
  const repairClaimed = event('pilot.repair.1.claimed')
  const initial = [start, dispatched, event('pilot.native.manager.metrics', usage), ready, reviewed,
    developerClaimed, developerStarted, event('pilot.native.developer.metrics', usage), developerReady,
    testerClaimed, testerStarted, event('pilot.native.tester.metrics', usage), event('pilot.tester.failed'),
    event('turn.completed', { role: 'pilot', input_tokens: 4, cached_input_tokens: 0, output_tokens: 1 })]
  const repair = [repairClaimed, { ...repairClaimed }, developerStarted, repairDeveloper, { ...repairDeveloper },
    developerReady, testerClaimed, testerStarted, repairTester, testerPassed, finishCall]
  const [complete] = buildTraces([...initial, ...repair], now)
  assert.equal(complete.pilot?.repairRound, 1)
  assert.equal(complete.inputTokens, 62)
  assert.equal(complete.outputTokens, 12)
  assert.equal(complete.cachedInputTokens, 25)
  assert.equal(complete.pilotMetrics?.toolCount, 6)
  assert.equal(complete.pilotMetrics?.nativeElapsedMs, 205)
  assert.equal(complete.pilotMetrics?.partial, false)

  const [initialOnly] = buildTraces([...initial, ...repair.filter(row => row.native_round !== 1)], now)
  assert.equal(initialOnly.pilotMetrics?.toolCount, 3)
  assert.equal(initialOnly.pilotMetrics?.nativeElapsedMs, 120)
  assert.equal(initialOnly.pilotMetrics?.partial, true)
  assert.deepEqual(initialOnly.pilotMetrics?.stages.filter(item => item.round === 1)
    .map(item => [item.stage, item.row]), [['developer', undefined], ['tester', undefined]])

  const conflict = { ...repairDeveloper, input_tokens: 100 }
  const [conflicting] = buildTraces([
    ...initial, repairClaimed, developerStarted, repairDeveloper, conflict, { ...repairDeveloper },
    { ...repairTester, native_round: 2 }, developerReady, testerClaimed, testerStarted, repairTester,
    testerPassed, finishCall,
  ], now)
  assert.equal(conflicting.inputTokens, 52)
  assert.equal(conflicting.outputTokens, 10)
  assert.equal(conflicting.pilotMetrics?.toolCount, 5)
  assert.equal(conflicting.pilotMetrics?.nativeElapsedMs, 165)
  assert.equal(conflicting.pilotMetrics?.partial, true)
})

test('开发 Agent 在原请求内显示接手和待验收，回传与交付继续使用右栏详情', async t => {
  t.mock.timers.enable({ apis: ['Date', 'setInterval'], now })
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' || path === '/api/pilot/status' ? [] : {}))
  const { page, pushEvents, fire } = await mountMonitor(t, id)
  const node = () => page.all('button').find(item => item.attributes.get('aria-label')?.startsWith('开发 Agent ·')
    && item.attributes.get('aria-label')?.endsWith('查看阶段日志'))!
  const detail = () => page.all('div').find(item => item.attributes.get('class') === 'pilot-role-details')!
  const edges = () => page.all('section').find(item => item.attributes.get('aria-label') === '连线详情')!
  const logs = () => page.all('section').find(item => item.attributes.get('id') === 'events')!.one('table')
  await pushEvents([start, dispatched, ready, reviewed, developerClaimed])
  assert.match(node().textContent, /等待确认接手/)
  assert.doesNotMatch(node().attributes.get('class') ?? '', /\blive\b/)
  assert.match(page.one('aside').textContent, /请求历史 1/)
  assert.match(detail().textContent, /开发接手未确认/)

  await pushEvents([developerStarted], true)
  assert.match(node().attributes.get('class') ?? '', /\blive\b/)
  const manager = () => page.all('button').find(item => item.attributes.get('aria-label')?.startsWith('项目经理 Agent ·')
    && item.attributes.get('aria-label')?.endsWith('查看阶段日志'))!
  await fire(manager())
  assert.equal(manager().attributes.get('aria-pressed'), 'true')
  assert.doesNotMatch(manager().attributes.get('class') ?? '', /\blive\b/)
  assert.match(node().attributes.get('class') ?? '', /\blive\b/)

  await pushEvents([developerReady], true)
  assert.doesNotMatch(node().attributes.get('class') ?? '', /\blive\b/)
  await fire(node())
  assert.match(detail().textContent, /代码实施与自检.*自检已回传，待独立验收/)
  assert.doesNotMatch(detail().textContent, /开发已交付|Codex 直连/)
  assert.match(logs().textContent, /pilot\.developer\.ready/)
  assert.doesNotMatch(logs().textContent, /pilot\.review\.completed/)
  await fire(page.one('button', '交接给 开发 Agent'))
  assert.match(edges().textContent, /总控 Agent → 开发 Agent.*开发 Agent 已接手/)
  await fire(page.one('button', '开发回执待验收'))
  assert.match(edges().textContent, /开发 Agent → 总控 Agent.*待独立验收/)

  await pushEvents([developerCompleted], true)
  assert.match(edges().textContent, /开发交付已核验.*待独立验收.*开发已交付/)
  assert.match(page.one('aside').textContent, /开发已交付/)
  assert.match(page.one('aside').textContent, /请求历史 1/)
})

test('规划调用已结束后，开发接手静默超时仍更新为结果未确认', async t => {
  t.mock.timers.enable({ apis: ['Date', 'setInterval'], now })
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' || path === '/api/pilot/status' ? [] : {}))
  const { page, pushEvents } = await mountMonitor(t, id)
  await pushEvents([start, dispatched, ready, reviewed, finishCall, developerClaimed, developerStarted])
  const progress = () => page.one('figure').one('figcaption').textContent
  const node = () => page.all('button').find(item => item.attributes.get('aria-label')?.startsWith('开发 Agent ·'))!
  assert.match(progress(), /开发 Agent 已接手/)
  assert.doesNotMatch(progress(), /结果未确认/)
  assert.match(node().attributes.get('class') ?? '', /\blive\b/)
  await act(() => t.mock.timers.tick(300_000))
  assert.match(progress(), /开发 Agent 已接手，结果未确认/)
  assert.doesNotMatch(node().attributes.get('class') ?? '', /\blive\b/)
})

test('停止复核时总控保留已观察到的项目经理问题，直连失败、受阻与中断单独归类', () => {
  for (const [outcome, state, title] of [
    ['blocked', 'blocked', '项目经理受阻'], ['invalid', 'failed', '项目经理回执校验失败'],
    ['unconfirmed', 'unknown', '项目经理回执未确认'],
    ['failed', 'failed', '项目经理调用失败'], ['interrupted', 'failed', '项目经理调用中断'],
  ]) {
    const [trace] = buildTraces([start, dispatched, event(`pilot.manager.${outcome}`),
      event('pilot.review.started'), event('pilot.review.stopped')], now)
    assert.equal(trace.pilot?.current.key, 'manager')
    assert.equal(trace.pilot?.state, state)
    assert.equal(resultTitle(trace), title)
    assert.equal(trace.pilot?.stages[2].label, '复核已停止')
  }
  for (const [outcome, state, title] of [
    ['failed', 'failed', 'Codex 开发失败'], ['blocked', 'blocked', 'Codex 开发受阻'],
    ['interrupted', 'failed', 'Codex 开发中断'],
  ]) {
    const [trace] = buildTraces([start, dispatched, ready, reviewed, accepted, event(`pilot.codex.${outcome}`)], now)
    assert.equal(trace.pilot?.current.key, 'codex')
    assert.equal(trace.pilot?.state, state)
    assert.equal(resultTitle(trace), title)
  }
})


test('整体流程各条连线可查看示例详情，切回实际流程保留角色选择和日志', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' || path === '/api/pilot/status' ? [] : {}))
  const { page, pushEvents, fire } = await mountMonitor(t, id)
  const overview = () => page.all('figure').find(item => item.attributes.get('aria-label') === '整体流程画布')
  const details = () => page.all('section').find(item => item.attributes.get('class') === 'panel dock-detail')!
  const panel = () => details().all('section').find(item => item.attributes.get('aria-label') === '连线详情')
  const manager = () => page.all('button').find(item =>
    item.attributes.get('aria-label')?.startsWith('项目经理 Agent ·'))!
  const logs = () => page.all('section').find(node => node.attributes.get('id') === 'events')!.one('table')
  await pushEvents([start, dispatched, ready, reviewed, accepted, finished])
  assert.equal(overview(), undefined)
  await fire(page.one('button', '开发结果回传'))
  assert.match(panel()!.textContent, /Codex 直连 → 总控 Agent.*Codex 开发已完成/)
  await fire(manager())
  assert.equal(panel(), undefined)
  assert.equal(manager().attributes.get('aria-pressed'), 'true')
  assert.match(logs().textContent, /pilot\.manager\.ready/)
  assert.doesNotMatch(logs().textContent, /pilot\.review\.completed/)
  const requestCount = fetch.mock.callCount()

  await fire(page.one('button', '整体流程'))
  const canvas = overview()!
  assert.equal(page.one('button', '整体流程').attributes.get('aria-pressed'), 'true')
  assert.match(canvas.one('figcaption').textContent, /静态流程示意 · 多次中断示例/)
  assert.deepEqual(canvas.one('ol').all('li').map(node => node.one('strong').textContent), [
    '总控 Agent', '项目经理 Agent', '开发 Agent', '测试 Agent',
  ])
  for (const [label, count] of [
    ['分派需求', 1], ['传递规划', 1], ['交付测试', 1], ['中断上报 ×3', 3],
    ['下发恢复指令 ×2', 2], ['测试结果回传', 1],
  ] as const) {
    const edge = canvas.one('button', label)
    assert.match(edge.attributes.get('aria-label') ?? '', /→/)
    await fire(edge)
    assert.equal(canvas.one('button', label).attributes.get('aria-expanded'), 'true')
    assert.match(panel()!.textContent, /示例数据/)
    assert.ok(!canvas.all('section').includes(panel()!))
    assert.equal(panel()!.all('li').length, count)
    assert.equal(panel()!.all('time').length, 0)
  }
  await fire(panel()!.one('button'))
  assert.equal(panel(), undefined)
  await fire(canvas.one('button', '传递规划'))
  await fire(page.one('button', '流程图'))
  assert.equal(overview(), undefined)
  assert.equal(panel(), undefined)
  assert.equal(manager().attributes.get('aria-pressed'), 'true')
  assert.match(logs().textContent, /pilot\.manager\.ready/)
  assert.ok(page.all('button').every(item => item.textContent !== '时间线'))
  assert.equal(window.location.hash, `#request=${id}`)
  assert.equal(fetch.mock.callCount(), requestCount)
})

test('真实连线只刷新右栏，保留当前画布与日志筛选，并读取同一连线的最新记录', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' || path === '/api/pilot/status' ? [] : {}))
  const { page, browser, pushEvents, fire } = await mountMonitor(t, id)
  const details = () => page.all('section').find(item => item.attributes.get('class') === 'panel dock-detail')!
  const edgeDetails = () => details().all('section').find(item => item.attributes.get('aria-label') === '连线详情')
  const figure = () => page.all('figure').find(item => item.attributes.get('aria-label') === '请求执行流程')!
  const viewport = () => figure().all('div').find(item => item.attributes.get('class') === 'workflow-viewport')!
  const content = () => viewport().all('div').find(item => item.attributes.get('class') === 'workflow-viewport-content')!
  const transform = () => Reflect.get(content().style, 'transform')
  const logs = () => page.all('section').find(node => node.attributes.get('id') === 'events')!.one('table')
  await pushEvents([start, dispatched, ready])
  await fire(figure().all('button').find(item => item.attributes.get('aria-label')?.startsWith('项目经理 Agent ·'))!)
  const canvas = viewport()
  const diagram = content()
  const scroll = t.mock.method(Object.getPrototypeOf(canvas), 'scrollIntoView')
  Object.assign(canvas, { clientWidth: 480, clientHeight: 320 })
  await fire(figure().all('button').find(item => item.attributes.get('aria-label') === '放大')!)
  const zoomedTransform = transform()
  assert.equal(zoomedTransform, 'translate(-60px, -40px) scale(1.25)')

  await fire(details().one('button', '请求与需求'))
  await fire(figure().one('button', '回传需求分析'))
  assert.equal(details().one('button', '节点').attributes.get('aria-pressed'), 'true')
  assert.equal(edgeDetails()!.one('h3').textContent, '回传需求分析')
  await pushEvents([reviewed, accepted, finished], true)
  assert.equal(edgeDetails()!.one('h3').textContent, '回传与复核')
  assert.match(edgeDetails()!.textContent, /规划已复核/)

  for (const [label, evidence] of [
    ['分派需求', '已同意规划'],
    ['交接给 Codex 直连', 'Codex 已接手'],
    ['开发结果回传', 'Codex 开发已完成'],
  ]) {
    await fire(details().one('button', '回执'))
    await fire(figure().one('button', label))
    assert.equal(details().one('button', '节点').attributes.get('aria-pressed'), 'true')
    assert.equal(edgeDetails()!.one('h3').textContent, label)
    assert.ok(edgeDetails()!.textContent.includes(evidence))
    assert.ok(!figure().all('section').includes(edgeDetails()!))
    assert.equal(viewport(), canvas)
    assert.equal(content(), diagram)
    assert.equal(transform(), zoomedTransform)
    assert.match(logs().textContent, /pilot\.manager\.ready/)
    assert.doesNotMatch(logs().textContent, /pilot\.review\.completed/)
  }
  assert.equal(scroll.mock.callCount(), 0)

  // The selected result can disappear when the incoming log window changes.
  await pushEvents([start, dispatched, ready])
  assert.equal(edgeDetails(), undefined)
  await pushEvents([reviewed, accepted, finished], true)
  assert.equal(edgeDetails(), undefined)
  const dispatchPath = figure().all('path').find(item => item.attributes.get('class') === 'pilot-edge-hit')!
  await fire(dispatchPath)
  assert.equal(edgeDetails()!.one('h3').textContent, '分派需求')
  await act(() => {
    browser.location.hash = 'request=' + other
    browser.dispatchEvent(new Event('hashchange'))
  })
  assert.ok(!page.all('section').some(item => item.attributes.get('aria-label') === '连线详情'))
})

test('真实请求的连线只展示有据的交接和中断，详情不混入示例', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' || path === '/api/pilot/status' ? [] : {}))
  const { page, pushEvents, fire } = await mountMonitor(t, id)
  const flow = () => page.all('section').find(item => item.attributes.get('class')?.includes('flow-panel'))!
  const panel = () => page.all('section').find(item => item.attributes.get('aria-label') === '连线详情')
  const history = () => page.one('aside').all('button').find(item => item.attributes.get('aria-current') === 'true')!
  await pushEvents([start, finishCall, { ...ready, request_id: other }, { ...accepted, request_id: other }])
  assert.match(flow().textContent, /未见项目经理回执/)
  assert.doesNotMatch(flow().textContent, /Codex 直连|中断上报|下发恢复指令/)
  await pushEvents([start, event('intent.matched', { role: 'frontend_developer' }), finishCall,
    dispatched, ready, reviewed, { ...event('pilot.codex.interrupted'), request_id: other }])
  assert.match(flow().textContent, /规划已复核/)
  assert.match(history().textContent, /规划已复核/)
  assert.doesNotMatch(flow().textContent, /意图识别|Codex 直连|中断上报/)
  const interrupted = event('pilot.codex.interrupted')
  await pushEvents([accepted, interrupted], true)
  assert.match(flow().textContent, /Codex 开发中断/)
  assert.match(history().textContent, /Codex 开发中断/)
  assert.doesNotMatch(flow().textContent, /下发恢复指令|测试 Agent/)
  const report = flow().all('button').find(item => item.attributes.get('aria-label')?.includes('中断上报'))!
  await fire(report)
  assert.match(panel()!.textContent, /Codex 直连 → 总控 Agent/)
  assert.match(panel()!.textContent, /Codex 开发中断/)
  assert.doesNotMatch(panel()!.textContent, /示例数据|第 2 次/)
  assert.equal(panel()!.all('li').length, 1)
  assert.equal(panel()!.one('time').textContent, clockTime(interrupted.timestamp))
})

test('真实 Pilot 节点切换专属详情，完成事件不能补出独立测试和提交', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' || path === '/api/pilot/status' ? [] : {}))
  const { page, pushEvents, fire } = await mountMonitor(t, id)
  await pushEvents([start, dispatched, ready, reviewed, accepted, finished])
  const detail = () => page.all('div').find(item => item.attributes.get('class') === 'pilot-role-details')!
  const card = (name: string) => page.all('button').find(item =>
    item.attributes.get('aria-label')?.startsWith(name + ' ·') &&
    item.attributes.get('aria-label')?.includes('查看阶段日志'))!

  await fire(page.one('button', '请求与需求'))
  await fire(card('总控 Agent'))
  assert.match(detail().textContent, /调度与复核.*委派对象.*项目经理 Agent/)
  assert.doesNotMatch(detail().textContent, /独立测试明细/)
  await fire(card('项目经理 Agent'))
  assert.match(detail().textContent, /需求与任务拆分.*任务拆分阶段日志未记录/)
  await fire(card('Codex 直连'))
  assert.match(detail().textContent, /实施与交付.*Codex 开发已完成/)
  assert.match(detail().textContent, /独立测试明细阶段日志未记录.*提交版本阶段日志未记录/)
})

test('同号任务已中断时覆盖日志中的完成状态，保留日志供核对', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => {
    if (path === '/api/pilot/status') return Response.json([{
      request_id: id, stage: 'codex', state: 'failed', label: '开发已中断', recovery: null,
      automatic_repairs: 3, manual_repairs: 2, unclassified_repairs: 8,
    }])
    return Response.json(path === '/api/tasks' ? [] : {})
  })
  const { page, pushEvents } = await mountMonitor(t, id)
  await pushEvents([start, dispatched, ready, reviewed, accepted, finished])
  assert.match(page.one('aside').textContent, /开发已中断/)
  assert.match(page.one('figcaption').textContent, /开发已中断.*自动返修 3 轮.*人工授权 2 次.*历史未分类 8 轮/)
  assert.doesNotMatch(page.one('figcaption').textContent, /开发已完成/)
})
