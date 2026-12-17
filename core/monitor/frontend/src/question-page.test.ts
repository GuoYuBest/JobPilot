import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import { id } from './task-fixtures.ts'

test('题库直达仅加载题库，按样例编号切换答案，返回时保留固定请求', async (t) => {
  const reads: string[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    reads.push(path)
    assert.equal(options.method ?? 'GET', 'GET')
    if (path === '/api/tasks') return Response.json([])
    assert.equal(path, '/api/question-bank')
    return Response.json({
      name: 'LangChain Docs Q&A',
      source_url: 'https://smith.langchain.com/public/452ccafc-18e1-4314-885b-edd735f17b9d/d',
      imported_at: '2026-01-01T00:00:00Z',
      questions: [
        { id: '00000000-0000-4000-8000-000000000001', question: '同一题面', answer: '<b>参考一</b>' },
        { id: '00000000-0000-4000-8000-000000000002', question: '同一题面', answer: null },
      ],
    })
  })
  const { page, browser, fire, refresh } = await mountMonitor(t, id)
  const primary = () => page.one('header').one('nav')
  assert.equal(primary().one('a', '运行监测').attributes.get('aria-current'), 'page')
  reads.length = 0
  async function navigate(hash: string) {
    await act(async () => {
      browser.location.hash = hash
      browser.dispatchEvent(new Event('hashchange'))
    })
  }
  await navigate('#questions')
  assert.equal(primary().one('a', '质量评测').attributes.get('aria-current'), 'true')
  assert.equal(page.one('a', '评测题库').attributes.get('aria-current'), 'page')
  const article = () => {
    const reader = page.all('article').find(node => node.attributes.get('aria-label') === '题目详情')
    assert.ok(reader)
    return reader
  }
  const detail = () => article().textContent
  assert.deepEqual(reads, ['/api/question-bank'])
  assert.ok(detail().includes('<b>参考一</b>'))
  assert.equal(article().all('b').length, 0)
  await fire(page.one('button', '下一题'))
  assert.match(detail(), /未提供参考答案/)
  assert.doesNotMatch(detail(), /参考一/)
  await fire(page.one('button', '上一题'))
  assert.match(detail(), /参考一/)
  const pin = '#request=' + id
  assert.equal(primary().one('a', '运行监测').attributes.get('href'), pin)
  await navigate(pin)
  assert.doesNotMatch(page.textContent, /任务列表读取失败/)
  const monitoring = page.all('nav').find(nav => nav.attributes.get('aria-label') === '运行监测导航')
  assert.equal(monitoring?.one('a', 'Agent 监测台').attributes.get('aria-current'), 'page')
  assert.equal(monitoring?.one('a', 'Agent 监测台').attributes.get('href'), pin)
  assert.equal(primary().one('a', '运行监测').attributes.get('aria-current'), 'page')
  browser.location.hash = '#questions'
  reads.length = 0
  await refresh()
  assert.match(detail(), /参考一/)
  assert.deepEqual(reads, ['/api/question-bank'])
})
