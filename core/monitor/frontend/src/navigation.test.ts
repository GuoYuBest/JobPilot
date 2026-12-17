import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'

test('质量评测分组切页复用记录，保留实验选择、暂停状态和请求定位', async (t) => {
  const runs = [3, 2, 1].map(day => ({
    started: '2026-01-0' + day + 'T00:00:00Z', suite: 'workflow-v1',
    sdk_version: '0.16.12', elapsed_ms: 10, build_id: null,
    cases: [{
      name: '模拟场景', group: '测试', expected: [['routed']], observed: [['routed']],
      matched: true, assertions: day > 1,
    }],
  }))
  const reads: string[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    reads.push(path)
    assert.equal(options.method ?? 'GET', 'GET')
    if (path === '/api/tasks') return Response.json([])
    return Response.json({
      refreshed: runs[0].started, retained: 0, skipped: 0, fragments: 0,
      requests: [], benchmarks: [], langsmith_runs: runs,
    })
  })
  const { page, browser, fire, refresh } = await mountMonitor(t, 'fixture')
  const monitorTitle = document.title
  const primary = () => page.one('header').one('nav')
  const secondary = () => page.all('nav').find(nav => nav.attributes.get('aria-label') === '质量评测导航')!
  async function navigate(hash: string) {
    await act(async () => {
      browser.location.hash = hash
      browser.dispatchEvent(new Event('hashchange'))
    })
  }
  const checkPage = (label: string) => {
    assert.ok(page.one('h1', label))
    assert.equal(document.title, label + ' · JobPilot')
    assert.equal(primary().one('a', '质量评测').attributes.get('aria-current'), 'true')
    const active = secondary().all('a').filter(a => a.attributes.has('aria-current'))
    assert.deepEqual(active.map(a => a.textContent), [label])
  }
  assert.deepEqual(primary().all('a').map(a => a.textContent), ['工作台', '运行监测', '质量评测'])
  assert.equal(primary().one('a', '质量评测').attributes.get('href'), '#evaluation')
  await fire(page.one('header').all('button').find(b => b.attributes.get('aria-label') === '暂停接收')!)
  reads.length = 0
  await navigate('#evaluation')
  checkPage('质量概览')
  assert.deepEqual(secondary().all('a').map(a => [a.textContent, a.attributes.get('href')]), [
    ['质量概览', '#evaluation'], ['评测题库', '#questions'], ['评测实验', '#experiments'], ['实验对比', '#compare'],
  ])
  assert.ok(page.all('div').some(div => div.attributes.get('aria-label') === '评测样本'))
  const panel = () => page.all('main').find(main => main.attributes.get('class') === 'evaluation')!
  const scrolled = Object.assign(panel(), { scrollTop: 500 })
  await navigate('#experiments')
  checkPage('评测实验')
  assert.equal(scrolled.scrollTop, 0)
  assert.ok(!page.all('div').some(div => div.attributes.get('aria-label') === '评测样本'))
  const picker = panel().one('select')
  picker.value = runs[1].started
  await fire(picker, 'change')
  assert.equal(panel().all('a').find(a => a.textContent.includes('与历史实验对比'))?.attributes.get('href'), '#compare')
  await fire(panel().all('button').find(b => b.textContent.includes('离线基准'))!)
  assert.match(panel().textContent, /还没有本地基准记录/)
  await navigate('#compare')
  checkPage('实验对比')
  assert.equal(panel().all('select').length, 2)
  assert.equal(panel().all('select')[1].all('option').length, 1)
  assert.match(panel().textContent, /较对照改善 1 项 · 退步 0 项/)
  const selection = panel().all('select')[0]
  selection.value = runs[2].started
  await fire(selection, 'change')
  assert.match(panel().textContent, /暂无相同评测集的更早记录/)
  assert.doesNotMatch(panel().textContent, /较对照改善/)
  assert.deepEqual(reads, ['/api/evaluation'])
  assert.equal(primary().one('a', '运行监测').attributes.get('href'), '#request=fixture')
  await navigate('#todos')
  assert.equal(document.title, '项目待办 · JobPilot')
  await navigate('#experiments')
  checkPage('评测实验')
  await navigate('#request=fixture')
  assert.equal(document.title, monitorTitle)
  assert.doesNotMatch(page.textContent, /任务列表读取失败/)
  assert.ok(page.one('header').all('button').some(b => b.attributes.get('aria-label') === '继续接收'))
  browser.location.hash = '#compare'
  await refresh()
  checkPage('实验对比')
  assert.equal(panel().all('select')[1].all('option').length, 2)
})
