import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'

import { mountMonitor } from './monitor-test-page.ts'
import { id, timestamp } from './task-fixtures.ts'

test('两张流程图共用缩放、适应画布和滚轮，切图后恢复初始视口', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' ? [] : {}))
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
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' ? [] : {}))
  const { page, browser, pushEvents } = await mountMonitor(t, id)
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
  const formerCard = viewport.all('div').find(item => hasClass('workflow-node', item))!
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
  await act(() => { browser.dispatchEvent(pointer('pointerup', 640, 320)) })
  assert.ok(!hasClass('dragging', viewport))
  const wheel = Object.assign(new Event('wheel', { cancelable: true }), {
    deltaY: -120, deltaMode: 0, clientX: 90, clientY: 75,
  })
  await act(() => { viewport.dispatchEvent(wheel) })
  assert.match(String(Reflect.get(content.style, 'transform')), /scale\(1\.27/)
})
