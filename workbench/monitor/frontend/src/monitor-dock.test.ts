import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'

import { mountMonitor } from './monitor-test-page.ts'
import { id, other, timestamp } from './task-fixtures.ts'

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
