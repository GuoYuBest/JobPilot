import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'

import { mountMonitor } from './monitor-test-page.ts'
import { id, other, timestamp } from './task-fixtures.ts'

test('两张流程图共用缩放、适应画布和滚轮，切图后恢复初始视口', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' || path === '/api/pilot/status' ? [] : {}))
  const { page, pushEvents, fire } = await mountMonitor(t, id)
  await pushEvents([{
    event: 'request.started', request_id: id, timestamp, level: 'INFO', message: '规划开始', role: 'pilot',
  }])

  const div = (className: string) => page.all('div').find(item => item.attributes.get('class') === className)!
  const control = (label: string) => div('workflow-viewport-controls zoom').all('button').find(item =>
    item.attributes.get('aria-label') === label)!
  const zoom = () => div('workflow-viewport-controls zoom').one('span').textContent
  for (const label of ['整体流程', '流程图']) {
    await fire(page.one('button', label))
    assert.equal(zoom(), '100%')
    const viewport = Object.assign(div('workflow-viewport'), {
      clientWidth: 400,
      clientHeight: 300,
      getBoundingClientRect: () => ({ left: 0, top: 0, width: 400, height: 300 }),
    })
    Object.assign(div('workflow-viewport-content'), { offsetWidth: 800, offsetHeight: 250 })

    await fire(control('放大'))
    assert.equal(zoom(), '125%')
    await fire(control('缩小'))
    assert.equal(zoom(), '100%')
    const wheel = Object.assign(new Event('wheel', { cancelable: true }), {
      deltaY: -120, deltaMode: 0, clientX: 90, clientY: 60,
    })
    await act(async () => { viewport.dispatchEvent(wheel) })
    assert.equal(wheel.defaultPrevented, true)
    assert.equal(zoom(), '127%')
    await fire(control('适应画布'))
    assert.equal(zoom(), '47%')
  }
})

test('实时阶段替换按下的卡片后，视口捕获拖动并在外部释放后响应滚轮', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' || path === '/api/pilot/status' ? [] : {}))
  const { page, browser, pushEvents } = await mountMonitor(t, id)
  const key = `jobpilot.monitor.viewport.v1.pilot.${id}`
  const saves: string[] = []
  Object.assign(localStorage, { setItem(name: string, value: string) {
    if (name === key) saves.push(value)
  } })
  const pilotEvent = (event: string) => ({
    event, request_id: id, timestamp, level: 'INFO', message: event, role: 'pilot',
  })
  await pushEvents(['request.started', 'pilot.plan.dispatched'].map(pilotEvent))
  const hasClass = (name: string, item: { attributes: Map<string, string> }) =>
    item.attributes.get('class')?.split(' ').includes(name)
  const viewport = page.all('div').find(item => hasClass('workflow-viewport', item))!
  const content = page.all('div').find(item => hasClass('workflow-viewport-content', item))!
  const capture = t.mock.fn<(pointerId: number) => void>()
  Object.assign(viewport, {
    setPointerCapture: capture,
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 600, height: 300 }),
  })
  const formerCard = viewport.all('div').find(item => hasClass('workflow-node', item))
  assert.ok(formerCard, '待接手的节点必须在阶段变化前可见')
  const pointer = (type: string, clientX: number, clientY: number, pointerId = 7) =>
    Object.assign(new Event(type, { bubbles: true }), { button: 0, clientX, clientY, pointerId, isPrimary: true })
  await act(() => {
    page.dispatchEvent(Object.defineProperty(pointer('pointerdown', 50, 50), 'target', { value: formerCard }))
  })
  await pushEvents([pilotEvent('pilot.manager.ready')], true)
  assert.ok(!viewport.all('div').includes(formerCard))
  await act(() => { browser.dispatchEvent(pointer('pointermove', 90, 75)) })
  assert.deepEqual(capture.mock.calls.map(call => call.arguments), [[7]])
  assert.match(String(Reflect.get(content.style, 'transform')), /translate\(40px, 25px\) scale\(1\)/)
  assert.equal(saves.length, 0)
  await act(() => { browser.dispatchEvent(pointer('pointerup', 640, 320)) })
  assert.ok(!hasClass('dragging', viewport))
  assert.equal(saves.length, 1)
  assert.deepEqual(JSON.parse(saves[0]), { x: 40, y: 25, scale: 1 })
  const wheel = Object.assign(new Event('wheel', { cancelable: true }), {
    deltaY: -120, deltaMode: 0, clientX: 90, clientY: 75,
  })
  await act(() => { viewport.dispatchEvent(wheel) })
  assert.match(String(Reflect.get(content.style, 'transform')), /scale\(1\.27/)
})

test('自定义画布在刷新后按请求和图类型恢复，适应画布清除旧视口', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' || path === '/api/pilot/status' ? [] : {}))
  const { browser, page, pushEvents, refresh, fire } = await mountMonitor(t, id)
  const preferences = new Map<string, string>()
  Object.assign(localStorage, {
    getItem: (key: string) => preferences.get(key) ?? null,
    setItem: (key: string, value: string) => { preferences.set(key, value) },
    removeItem: (key: string) => { preferences.delete(key) },
  })
  const events = [id, other].map(request_id => ({
    event: 'request.started', request_id, timestamp, level: 'INFO', message: '规划开始', role: 'pilot',
  }))
  await pushEvents(events)

  const find = (className: string) => page.all('div').find(item => item.attributes.get('class') === className)!
  const control = (name: string) => find('workflow-viewport-controls zoom').all('button').find(item =>
    item.attributes.get('aria-label') === name)!
  const transform = () => Reflect.get(find('workflow-viewport-content').style, 'transform')
  const setDimensions = () => {
    Object.assign(find('workflow-viewport'), { clientWidth: 400, clientHeight: 300 })
    Object.assign(find('workflow-viewport-content'), { offsetWidth: 800, offsetHeight: 250 })
  }
  async function selectRequest(requestId: string) {
    await act(() => {
      browser.location.hash = 'request=' + requestId
      browser.dispatchEvent(new Event('hashchange'))
    })
  }

  const pilotKey = `jobpilot.monitor.viewport.v1.pilot.${id}`
  setDimensions()
  await fire(control('放大'))
  const pilotView = transform()
  assert.equal(pilotView, 'translate(-50px, -37.5px) scale(1.25)')
  assert.deepEqual(JSON.parse(preferences.get(pilotKey)!), { x: -50, y: -37.5, scale: 1.25 })

  await fire(page.one('button', '整体流程'))
  assert.equal(transform(), 'translate(0px, 0px) scale(1)')
  setDimensions()
  await fire(control('缩小'))
  const overviewView = transform()
  assert.equal(overviewView, 'translate(40px, 30px) scale(0.8)')

  await refresh()
  await pushEvents(events)
  assert.equal(page.one('button', '整体流程').attributes.get('aria-pressed'), 'true')
  assert.equal(transform(), overviewView)
  await fire(page.one('button', '流程图'))
  assert.equal(transform(), pilotView)
  await fire(page.one('button', '整体流程'))
  assert.equal(transform(), overviewView)
  await selectRequest(other)
  assert.equal(transform(), 'translate(0px, 0px) scale(1)')
  await selectRequest(id)
  assert.equal(transform(), overviewView)
  await fire(page.one('button', '流程图'))
  assert.equal(transform(), pilotView)

  setDimensions()
  await fire(control('适应画布'))
  assert.ok(!preferences.has(pilotKey))
  await refresh()
  await pushEvents(events)
  assert.equal(transform(), 'translate(0px, 0px) scale(1)')
})

test('损坏或不可访问的视口存储不影响缩放操作', async t => {
  t.mock.method(globalThis, 'fetch', async () => Response.json([]))
  const { page, pushEvents, fire } = await mountMonitor(t, id)
  const key = `jobpilot.monitor.viewport.v1.pilot.${id}`
  Object.assign(localStorage, {
    getItem: (name: string) => name === key ? '{"x":0,"y":0,"scale":99}' : null,
    setItem: () => { throw new Error('禁止写入') },
    removeItem: () => { throw new Error('禁止删除') },
  })
  await pushEvents([{ event: 'request.started', request_id: id, timestamp, level: 'INFO', message: '规划开始', role: 'pilot' }])
  const view = page.all('div').find(item => item.attributes.get('class') === 'workflow-viewport')!
  Object.assign(view, { clientWidth: 400, clientHeight: 300 })
  const buttons = page.all('div').find(item => item.attributes.get('class') === 'workflow-viewport-controls zoom')!
  assert.equal(buttons.one('span').textContent, '100%')
  await fire(buttons.all('button').find(item => item.attributes.get('aria-label') === '放大')!)
  assert.equal(buttons.one('span').textContent, '125%')
})
