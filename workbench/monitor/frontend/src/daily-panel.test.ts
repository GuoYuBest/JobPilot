import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import type { DailyReport, DailyTask } from './daily-report.ts'

const task: DailyTask = {
  request_id: 'a'.repeat(32), summary: '更新列表提示', status: 'completed', phase: 'delivery',
  revision: 12, evidence: 'confirmed', commit_id: 'b'.repeat(40), repair_rounds: 0,
  usage: {
    started: '2026-01-01T00:00:00Z', elapsed_ms: 125000, input_tokens: 1200,
    cached_input_tokens: 950, output_tokens: 43, tool_failures: 2,
  },
}

test('日常任务区分交付和待核实，缓存不重复计入，筛选与刷新不触发 SWE', async t => {
  const reads: string[] = []
  const data: DailyReport = {
    items: [task, {
      ...task, request_id: 'c'.repeat(32), status: 'unconfirmed', phase: 'document',
      evidence: 'plan', summary: null, commit_id: null, usage: null,
    }], skipped: 3, log_incomplete: true,
  }
  let failed = false
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    if (url !== '/api/daily' && !url.startsWith('/api/swe')) return Response.json([])
    reads.push(url)
    assert.equal(options.method, 'GET')
    if (url === '/api/swe/history') return Response.json({ reports: [], skipped: 0 })
    if (failed) return Response.json({ detail: '模拟私有错误' }, { status: 503 })
    return Response.json(data)
  })
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  const go = (hash: string) => act(async () => {
    browser.location.hash = hash
    browser.dispatchEvent(new Event('hashchange'))
  })
  await go('#swe-daily')
  assert.equal(page.one('a', '代码评测').attributes.get('aria-current'), 'page')
  assert.equal(page.one('a', '日常开发').attributes.get('aria-current'), 'page')
  assert.equal(page.one('a', '自建 SWE').attributes.get('href'), '#swe')
  assert.equal(page.one('a', '更新列表提示').attributes.get('href'), '#request=' + task.request_id)
  assert.match(page.textContent, /3 份任务快照无法核实来源.*监测日志不完整/s)
  const [first, second] = page.one('tbody').all('tr')
  assert.match(first.textContent, /已核验交付提交 bbbbbbb/)
  assert.deepEqual(first.all('td').slice(1).map(cell => cell.textContent),
    ['2 分 5 秒', '1,243', '950', '250', '43', '2', '0'])
  assert.match(second.textContent, /时间未记录.*当前步骤待核实.*需求文档/s)
  assert.doesNotMatch(second.textContent, /已核验交付|提交 bbbbbbb/)
  const select = page.all('select').find(node => node.attributes.get('aria-label') === '筛选任务状态')
  assert.ok(select)
  select.value = 'confirmed'
  await fire(select, 'change')
  assert.equal(page.one('tbody').all('tr').length, 1)
  failed = true
  await fire(page.one('button', '刷新任务'))
  assert.match(page.textContent, /读取失败.*保留上次读取的结果.*更新列表提示/s)
  assert.doesNotMatch(page.textContent, /模拟私有错误/)
  assert.deepEqual(reads, ['/api/daily', '/api/daily'])
  await go('#swe')
  assert.equal(page.one('a', '日常开发').attributes.get('href'), '#swe-daily')
  assert.match(page.textContent, /暂无代码评测报告/)
  assert.doesNotMatch(page.textContent, /更新列表提示|日常开发任务读取失败/)
  failed = false
  data.items = []
  await go('#swe-daily')
  assert.match(page.textContent, /暂无可核实的日常开发任务/)
  assert.deepEqual(reads.slice(-2), ['/api/swe/history', '/api/daily'])
})
