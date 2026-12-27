import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'

import { mountMonitor } from './monitor-test-page.ts'
import { id, other, timestamp } from './task-fixtures.ts'

const storageKey = 'jobpilot.monitor.dock.v1'
const requestStarted = { request_id: id, event: 'request.started', timestamp,
  level: 'INFO', message: '规划开始', role: 'pilot' }

test('面板通过停靠菜单换位，切换请求后保留布局并可恢复默认', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' ? [] : {}))
  const { browser, page, pushEvents, fire } = await mountMonitor(t, id)
  await pushEvents([id, other].map(request_id => ({
    request_id, event: 'request.started', timestamp, level: 'INFO', message: '规划开始', role: 'pilot',
  })))

  const dock = (panel: string) => page.all('div').find(item =>
    item.attributes.get('data-dock-panel') === panel)?.attributes.get('data-dock-slot')
  const grip = () => page.all('button').find(item => item.attributes.get('aria-label') === '移动请求历史')!
  assert.equal(dock('history'), 'left')
  assert.equal(dock('detail'), 'right')

  await fire(grip())
  const menu = page.all('div').find(item => item.attributes.get('aria-label') === '停靠请求历史')!
  assert.equal(menu.one('button', '左侧').attributes.get('disabled'), '')
  await fire(menu.one('button', '右侧'))
  assert.equal(dock('history'), 'right')
  assert.equal(dock('detail'), 'left')

  await act(() => {
    browser.location.hash = 'request=' + other
    browser.dispatchEvent(new Event('hashchange'))
  })
  assert.ok(page.one('aside').all('button').some(item =>
    item.attributes.get('aria-current') === 'true' && item.textContent.includes(other.slice(0, 8))))
  assert.equal(dock('history'), 'right')
  assert.equal(dock('detail'), 'left')

  const workspace = () => page.all('div').find(item => item.attributes.get('class') === 'monitor-dock')!
  const history = page.one('aside')
  await act(() => {
    browser.location.hash = 'agents'
    browser.dispatchEvent(new Event('hashchange'))
  })
  assert.equal(workspace().attributes.get('hidden'), '')
  assert.equal(page.one('aside'), history)
  await act(() => {
    browser.location.hash = 'request=' + other
    browser.dispatchEvent(new Event('hashchange'))
  })
  assert.equal(workspace().attributes.get('hidden'), undefined)
  assert.equal(dock('history'), 'right')
  assert.equal(dock('detail'), 'left')

  await fire(page.one('button', '恢复默认布局'))
  assert.equal(dock('history'), 'left')
  assert.equal(dock('detail'), 'right')
})

test('换位和键盘调宽同时写入，刷新后恢复，复位后清除保存的布局', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' ? [] : {}))
  const { page, refresh, pushEvents, fire } = await mountMonitor(t, id)
  const storage = new Map<string, string>()
  Object.assign(localStorage, {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => storage.set(key, value),
    removeItem: (key: string) => storage.delete(key),
  })
  await pushEvents([requestStarted])

  const workspace = () => page.all('div').find(item => item.attributes.get('class') === 'monitor-dock')!
  const panelAt = (slot: string) => page.all('div').find(item => item.attributes.get('data-dock-slot') === slot)!
  Object.assign(panelAt('left'), { offsetWidth: 232 })
  Object.assign(panelAt('center'), { offsetWidth: 600 })
  Object.assign(workspace(), { querySelector: (query: string) => {
    const match = /^\[data-dock-slot="([^"]+)"\]$/.exec(query)
    return match && panelAt(match[1])
  } })
  const divider = page.all('div').find(item => item.attributes.get('data-dock-divider') === 'left')!
  await act(() => {
    const event = Object.assign(new Event('keydown', { bubbles: true }), { key: 'ArrowRight' })
    page.dispatchEvent(Object.defineProperty(event, 'target', { value: divider }))
  })
  const grip = () => page.all('button').find(item => item.attributes.get('aria-label') === '移动请求历史')!
  await fire(grip())
  const menu = page.all('div').find(item => item.attributes.get('aria-label') === '停靠请求历史')!
  await fire(menu.one('button', '右侧'))
  assert.deepEqual(JSON.parse(storage.get(storageKey) ?? 'null'), {
    positions: { history: 'right', flow: 'center', detail: 'left', logs: 'bottom' },
    sizes: { left: 256, right: 306, bottom: 224 },
  })

  await refresh()
  await pushEvents([requestStarted])
  assert.equal(panelAt('right').attributes.get('data-dock-panel'), 'history')
  assert.equal(Reflect.get(workspace().style, '--dock-left'), '256px')
  await fire(page.one('button', '恢复默认布局'))
  assert.equal(storage.has(storageKey), false)
  await refresh()
  await pushEvents([requestStarted])
  assert.equal(panelAt('left').attributes.get('data-dock-panel'), 'history')
  assert.equal(Reflect.get(workspace().style, '--dock-left'), '232px')
})

for (const [name, preference] of [
  ['重复槽位', {
    positions: { history: 'right', flow: 'center', detail: 'right', logs: 'bottom' },
    sizes: { left: 2000, right: 306, bottom: 224 },
  }],
  ['超限尺寸', {
    positions: { history: 'right', flow: 'center', detail: 'left', logs: 'bottom' },
    sizes: { left: 1_000_000, right: 306, bottom: 224 },
  }],
  ['存储禁用', null],
] as const) {
  test(`${name}时使用默认布局，换位和复位仍可用`, async t => {
    t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' ? [] : {}))
    const { page, refresh, pushEvents, fire } = await mountMonitor(t, id)
    Object.assign(localStorage, {
      getItem: () => {
        if (!preference) throw new Error('存储不可用')
        return JSON.stringify(preference)
      },
      setItem: () => { throw new Error('存储不可用') },
      removeItem: () => { throw new Error('存储不可用') },
    })
    await refresh()
    await pushEvents([requestStarted])
    const pane = page.all('div').find(item => item.attributes.get('data-dock-panel') === 'history')!
    assert.equal(pane.attributes.get('data-dock-slot'), 'left')
    assert.equal(Reflect.get(page.all('div').find(item => item.attributes.get('class') === 'monitor-dock')!.style,
      '--dock-left'), '232px')
    await fire(pane.all('button').find(item => item.attributes.get('aria-label') === '移动请求历史')!)
    const menu = pane.all('div').find(item => item.attributes.get('aria-label') === '停靠请求历史')!
    await fire(menu.one('button', '右侧'))
    assert.equal(pane.attributes.get('data-dock-slot'), 'right')
    await fire(page.one('button', '恢复默认布局'))
    assert.equal(pane.attributes.get('data-dock-slot'), 'left')
  })
}
