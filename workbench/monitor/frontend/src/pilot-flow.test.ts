import assert from 'node:assert/strict'
import { test } from 'node:test'
import { resultTitle, roleName } from './labels.ts'
import { mountMonitor } from './monitor-test-page.ts'
import { id, other, timestamp } from './task-fixtures.ts'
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
const now = Date.parse(timestamp)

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

test('整体流程展示独立的四角色闭环，可切回实际请求流程图和时间线', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' ? [] : {}))
  const { page, pushEvents, fire } = await mountMonitor(t, id)
  const stages = () => page.all('ol').find(item => item.attributes.get('aria-label') === '执行阶段')
  const overview = () => page.all('figure').find(item => item.attributes.get('aria-label') === '整体流程画布')
  await pushEvents([start, dispatched, ready, reviewed, accepted, finished])
  assert.equal(overview(), undefined)
  assert.match(stages()!.textContent, /Codex 开发已完成/)
  const manager = () => stages()!.all('button').find(item => item.attributes.get('class')?.startsWith('stage agent'))!
  const logs = () => page.all('section').find(node => node.attributes.get('id') === 'events')!.one('table')
  await fire(page.one('button', '流程图'))
  await fire(manager())
  assert.equal(manager().attributes.get('aria-pressed'), 'true')
  assert.match(logs().textContent, /pilot\.manager\.ready/)
  assert.doesNotMatch(logs().textContent, /pilot\.review\.completed/)
  const requestCount = fetch.mock.callCount()

  await fire(page.one('button', '整体流程'))
  const canvas = overview()!
  assert.equal(page.one('button', '整体流程').attributes.get('aria-pressed'), 'true')
  assert.equal(stages(), undefined)
  assert.match(canvas.one('figcaption').textContent, /静态流程示意 · 多次中断示例/)
  assert.match(canvas.one('figcaption').textContent, /第 3 次中断后 · 暂停，等待核查/)
  assert.deepEqual(canvas.all('li').map(node => node.one('strong').textContent), [
    '总控 Agent', '项目经理 Agent', '开发 Agent', '测试 Agent',
  ])
  assert.deepEqual(canvas.all('span').filter(node => node.attributes.get('role') === 'img')
    .map(node => node.attributes.get('aria-label')), [
    '总控 Agent → 项目经理 Agent', '项目经理 Agent → 开发 Agent', '开发 Agent → 测试 Agent',
  ])
  assert.deepEqual(canvas.all('div').filter(node => node.attributes.get('role') === 'img')
    .map(node => [node.attributes.get('aria-label'), node.textContent]), [
    ['开发 Agent → 总控 Agent，中断上报 ×3', '中断上报 ×3'],
    ['总控 Agent → 开发 Agent，下发恢复指令 ×2', '下发恢复指令 ×2'],
    ['测试 Agent → 总控 Agent，测试结果回传', '测试结果回传'],
  ])
  assert.equal(canvas.all('button').length, 0)
  assert.equal(canvas.all('time').length, 0)

  await fire(page.one('button', '流程图'))
  assert.equal(overview(), undefined)
  assert.match(stages()!.textContent, /Codex 开发已完成/)
  assert.equal(manager().attributes.get('aria-pressed'), 'true')
  assert.match(logs().textContent, /pilot\.manager\.ready/)
  assert.doesNotMatch(logs().textContent, /pilot\.review\.completed/)
  await fire(page.one('button', '时间线'))
  assert.equal(overview(), undefined)
  assert.match(stages()!.textContent, /Codex 开发已完成/)
  assert.equal(window.location.hash, `#request=${id}`)
  assert.equal(fetch.mock.callCount(), requestCount)
})

test('监测页在流程图和时间线展示同一项目经理阶段，整单状态和历史同步', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' ? [] : {}))
  const { page, pushEvents, fire } = await mountMonitor(t, id)
  const stages = () => page.all('ol').find(item => item.attributes.get('aria-label') === '执行阶段')!
  const status = () => page.all('div').find(item => item.attributes.get('aria-label') === '总控进度')!
  const flow = () => page.all('section').find(item => item.attributes.get('class')?.includes('flow-panel'))!
  const history = () => page.one('aside').all('button').find(item => item.attributes.get('aria-current') === 'true')!
  const badge = () => page.all('span').find(node => node.textContent === '规划已复核' &&
    node.attributes.get('class') === 'pill unknown')
  const links = () => stages().all('span')
    .map(node => node.attributes.get('class'))
    .filter(className => className?.startsWith('pilot-connector'))
  const labels = () => stages().all('strong').map(item => item.textContent)
  const actions = () => stages().all('button').filter(item => item.attributes.get('class')?.startsWith('pilot-action'))
  await pushEvents([start, finishCall, { ...ready, request_id: other }, { ...accepted, request_id: other }])
  assert.equal(stages().all('button').length, 0)
  assert.equal(stages().all('time').length, 0)
  assert.match(stages().textContent, /未见项目经理回执/)
  assert.deepEqual(links(), [])
  assert.deepEqual(actions(), [])
  assert.deepEqual(labels(), ['01接收与分派', '02项目经理'])
  await pushEvents([start, event('intent.matched', { role: 'frontend_developer' }),
    event('agent.started', { role: 'pilot' }), finishCall, dispatched, ready, reviewed])
  await fire(page.one('button', '流程图'))
  assert.deepEqual(labels(), ['01接收与分派', '02项目经理'])
  assert.deepEqual(links(), ['pilot-connector up'])
  assert.match(stages().textContent, /项目经理需求分析和任务拆分已确认/)
  assert.deepEqual(actions().map(item => item.textContent), ['总控复核规划规划已复核'])
  const manager = () => stages().all('button').find(item => item.attributes.get('class')?.startsWith('stage agent'))!
  assert.match(manager().attributes.get('class') ?? '', /^stage agent success$/)
  assert.equal(manager().one('time').textContent, ready.timestamp.slice(11, 19))
  assert.match(manager().all('span').find(node => node.attributes.get('class')?.includes('status-icon'))
    ?.attributes.get('class') ?? '', /status-icon success/)
  await fire(manager())
  assert.equal(manager().attributes.get('aria-pressed'), 'true')
  assert.match(manager().attributes.get('class') ?? '', /\bactive\b/)
  const logs = page.all('section').find(node => node.attributes.get('id') === 'events')!
  assert.match(logs.one('table').textContent, /pilot\.manager\.ready/)
  assert.doesNotMatch(logs.one('table').textContent, /pilot\.review\.completed/)
  assert.match(status().textContent, /总控 Agent规划复核规划已复核/)
  assert.equal(status().textContent.match(/规划已复核/g)?.length, 1)
  await fire(actions()[0])
  assert.match(logs.one('table').textContent, /pilot\.review\.completed/)
  assert.doesNotMatch(logs.one('table').textContent, /pilot\.manager\.ready/)
  assert.match(history().textContent, /规划已复核/)
  assert.ok(badge())
  assert.doesNotMatch(flow().textContent, /意图识别/)
  await fire(page.one('button', '时间线'))
  assert.match(stages().textContent, /项目经理需求分析和任务拆分已确认/)
  assert.deepEqual(labels(), ['01接收与分派', '02项目经理'])
  assert.deepEqual(links(), ['pilot-connector up'])
  assert.doesNotMatch(flow().textContent, /意图识别/)
  await pushEvents([accepted, event('pilot.codex.interrupted')], true)
  assert.match(status().textContent, /Codex 开发中断/)
  assert.match(status().textContent, /规划已复核/)
  assert.deepEqual(labels(), ['01接收与分派', '02项目经理', '03Codex 直连'])
  assert.deepEqual(links(), ['pilot-connector up', 'pilot-connector down'])
  assert.match(stages().textContent, /Codex 直连Codex 开发中断/)
  assert.match(history().textContent, /Codex 开发中断/)
  assert.deepEqual(actions().map(item => item.textContent), [
    '总控复核规划规划已复核', '交接给 Codex 直连桌面宿主已确认接手',
  ])
  await fire(actions()[1])
  assert.match(logs.one('table').textContent, /pilot\.codex\.started/)
  assert.doesNotMatch(logs.one('table').textContent, /pilot\.review\.completed/)
})

test('总控只为有效项目经理回执显示回交连线，并保留停止复核的日志入口', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' ? [] : {}))
  const { page, pushEvents, fire } = await mountMonitor(t, id)
  const status = () => page.all('div').find(item => item.attributes.get('aria-label') === '总控进度')!
  const stages = () => page.all('ol').find(item => item.attributes.get('aria-label') === '执行阶段')!
  const actions = () => stages().all('button').filter(item => item.attributes.get('class')?.startsWith('pilot-action'))
  await pushEvents([start, dispatched, ready])
  assert.deepEqual(actions().map(item => item.textContent), ['收到项目经理回执未见复核记录'])
  await pushEvents([start, dispatched, ready, event('pilot.review.failed')])
  assert.deepEqual(actions().map(item => item.textContent), ['总控复核规划复核失败'])
  for (const [outcome, returned] of [['invalid', false], ['unconfirmed', false], ['blocked', true]] as const) {
    await pushEvents([start, dispatched, event(`pilot.manager.${outcome}`), event('pilot.review.stopped')])
    assert.equal(stages().all('span').some(node => node.attributes.get('class') === 'pilot-connector up'), returned)
    assert.equal(stages().all('li').length, 2)
    assert.deepEqual(actions().map(item => item.textContent), ['总控复核规划复核已停止'])
    await fire(status().one('button', '复核已停止'))
    const logs = page.all('section').find(node => node.attributes.get('id') === 'events')!
    assert.match(logs.one('table').textContent, /pilot\.review\.stopped/)
  }
})
