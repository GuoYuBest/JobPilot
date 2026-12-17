import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import { type Outcome, summarize, validSnapshot } from './swe-report.ts'

const passed: Outcome = {
  status: 'resolved', fixed: 1, retained: 3, reason: '验收通过', request_id: 'a'.repeat(32),
  elapsed_ms: 100, input_tokens: 30, output_tokens: 20,
}
const failed: Outcome = { ...passed, status: 'unresolved', retained: 2, reason: '回归未通过' }
const blocked: Outcome = { ...passed, status: 'blocked', fixed: null, retained: null, input_tokens: null }
const example = {
  id: 'JP-001', title: '修复任务', requirement: '<em>模拟需求</em>', base: '1'.repeat(40),
  reference: '2'.repeat(40), red: 1, green: 3, direct: { ...failed, request_id: null }, platform: passed,
}
const report = { version: 1, id: 'local-1', model: 'fixture', created: '2026-01-01T00:00:00Z', cases: [example] }

test('严格校验代码评测快照与结果证据，拒绝非法链接、缺分或错误分母', () => {
  assert.ok(validSnapshot({ report }))
  assert.ok(validSnapshot({ report: null }))
  assert.ok(!validSnapshot({ report: { ...report, cases: [example, example] } }))
  assert.ok(!validSnapshot({ report: { ...report, created: '2026-02-30T00:00:00Z' } }))
  for (const part of [{ status: 'unresolved' }, { request_id: '#invalid' }, { retained: null },
    { fixed: 2 }, { input_tokens: -1 }, { elapsed_ms: true }]) {
    assert.ok(!validSnapshot({ report: { ...report, cases: [{ ...example, platform: { ...passed, ...part } }] } }))
  }
})

test('受阻、异常和待测不进入已判分母，未知用量不会补零', () => {
  assert.deepEqual(summarize([passed, failed, blocked, null, { ...blocked, status: 'error' }]), {
    total: 5, resolved: 1, judged: 2, pending: 1, blocked: 1, errors: 1, elapsed: 400, tokens: null,
  })
  assert.equal(summarize([null]).elapsed, undefined)
  assert.equal(summarize([passed, failed]).tokens, 100)
})

test('代码评测可直达、刷新只发 GET，区分无报告和失败，保留可核查的请求链接', async t => {
  const reads: string[] = []
  const replies = [{ report: null }, { report }, {}]
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    if (path === '/api/tasks') return Response.json([])
    assert.equal(options.method, 'GET')
    reads.push(path)
    return Response.json(replies.shift())
  })
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#swe'
    browser.dispatchEvent(new Event('hashchange'))
  })
  assert.ok(page.one('h1', '代码评测'))
  assert.match(page.textContent, /暂无代码评测报告/)
  await fire(page.one('button', '刷新报告'))
  assert.match(page.textContent, /修复任务.*<em>模拟需求<\/em>.*回归未通过.*验收通过/)
  assert.equal(page.all('em').length, 0)
  assert.equal(page.one('a', '查看请求 ').attributes.get('href'), '#request=' + passed.request_id)
  await fire(page.one('button', '刷新报告'))
  assert.match(page.textContent, /报告读取失败.*保留上次读取的报告.*修复任务/)
  assert.deepEqual(reads, ['/api/swe', '/api/swe', '/api/swe'])
})
