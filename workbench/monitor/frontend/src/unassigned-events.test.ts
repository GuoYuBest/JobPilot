import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'

import { mountMonitor } from './monitor-test-page.ts'
import { id, timestamp } from './task-fixtures.ts'

const unassigned = { request_id: '-', event: 'desktop.review.failed', timestamp,
  level: 'ERROR', message: '桌面审查失败' }
const numbered = { request_id: id, event: 'config.changed', timestamp,
  level: 'INFO', message: '编号请求仅剩一条记录' }

test('请求历史只计入有编号的请求，单独查看无编号错误和实时追加事件', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/tasks' ? [] : {}))
  const { page, browser, pushEvents, fire, refresh } = await mountMonitor(t, id)
  await act(() => {
    browser.location.hash = ''
    browser.dispatchEvent(new Event('hashchange'))
  })

  const dialog = () => page.all('dialog').find(node => node.attributes.get('aria-label') === '无编号事件')!
  const history = () => page.one('aside')
  async function openEvents(count: number) {
    const panel = dialog()
    Object.assign(panel, {
      showModal() { panel.setAttribute('open', '') },
      close() { panel.removeAttribute('open'); panel.dispatchEvent(new Event('close')) },
    })
    await fire(history().one('button', '无编号事件 ' + count))
    assert.equal(panel.attributes.get('open'), '')
    return panel
  }

  const emptyPanel = await openEvents(0)
  assert.match(emptyPanel.textContent, /暂无无编号事件/)
  await pushEvents([unassigned])
  assert.equal(history().one('h2').textContent, '请求历史 0')
  assert.equal(history().all('button').filter(node => node.attributes.get('class') === 'history-item').length, 0)
  assert.equal(emptyPanel.one('button', unassigned.event).attributes.get('aria-expanded'), 'false')
  await fire(emptyPanel.one('button', unassigned.event))
  assert.match(emptyPanel.one('pre').textContent, /"request_id": "-"/)
  await fire(emptyPanel.all('button').find(node => node.attributes.get('aria-label') === '关闭无编号事件')!)
  assert.equal(emptyPanel.attributes.get('open'), undefined)

  await pushEvents([numbered], true)
  assert.equal(history().one('h2').textContent, '请求历史 1')
  const requestLog = () => page.all('section').find(node => node.attributes.get('id') === 'events')!
  assert.match(requestLog().textContent, /编号请求仅剩一条记录/)
  assert.doesNotMatch(requestLog().textContent, /桌面审查失败/)

  await refresh()
  await pushEvents([numbered, unassigned])
  assert.equal(history().one('h2').textContent, '请求历史 1')
  const panel = await openEvents(1)
  assert.match(panel.textContent, /桌面审查失败/)
  assert.doesNotMatch(panel.textContent, /编号请求仅剩一条记录/)
})
