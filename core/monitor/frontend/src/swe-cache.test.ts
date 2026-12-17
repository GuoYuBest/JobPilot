import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import { type CacheCall, cacheStats } from './swe-cache.ts'
import { type Outcome, validSnapshot } from './swe-report.ts'

const first: CacheCall = {
  role: 'intent', responses: 1, first_elapsed_ms: 100, first_input_tokens: 10,
  first_cached_input_tokens: 10, input_tokens: 10, cached_input_tokens: 10,
  cache_write_input_tokens: null, prompt_chars: 30, prefix_chars: 0, repeated_chars: 0,
}
const next: CacheCall = {
  role: 'test_engineer', responses: 2, first_elapsed_ms: 300, first_input_tokens: 30,
  first_cached_input_tokens: 0, input_tokens: 90, cached_input_tokens: 40,
  cache_write_input_tokens: 30, prompt_chars: 50, prefix_chars: 20, repeated_chars: 35,
}
const legacy: Outcome = {
  status: 'resolved', fixed: 1, retained: 1, reason: '通过', request_id: null,
  elapsed_ms: 600, input_tokens: 100, output_tokens: 5,
  stages: [{ stage: 'read', elapsed_ms: 500, input_tokens: 100, output_tokens: 5,
    cached_input_tokens: 50, responses: 3 }],
}
const direct: Outcome = { ...legacy, cache_calls: [{ ...first, role: 'direct',
  responses: 3, input_tokens: 100, cached_input_tokens: 50 }] }
const example = {
  id: 'JP-1', title: '缓存测试', requirement: '模拟需求', base: '1'.repeat(40),
  reference: '2'.repeat(40), red: 1, green: 1, direct, platform: { ...legacy, cache_calls: [first, next] },
}
const report = { version: 1, id: 'local-1', model: 'fixture', created: '2026-01-01T00:00:00Z' }

test('调用明细兼容缺测，拒绝角色、缓存、首响、阶段和字符计量冲突', () => {
  const valid = (cache_calls: unknown, stages: unknown = legacy.stages) => validSnapshot({
    report: { ...report, cases: [{ ...example, platform: { ...legacy, cache_calls, stages } }] },
  })
  assert.ok(valid(null))
  assert.ok(valid([first, next]))
  assert.ok(!valid([{ ...first, prompt_chars: 0 }, { ...next, prefix_chars: 0, repeated_chars: 1 }]))
  const missing = { prompt_chars: null, prefix_chars: null, repeated_chars: null }
  assert.ok(valid([{ ...first, ...missing }, { ...next, ...missing, role: 'unknown' }]))
  assert.ok(!valid([first, { ...next, ...missing }]))
  assert.ok(!valid([first, next], null))
  for (const bad of [[], {}, [null], Array(65).fill(first), [{ ...first, prefix_chars: 1 }, next],
    [{ ...first, repeated_chars: 1 }, next], [{ ...first, first_input_tokens: 9, first_cached_input_tokens: 9 }, next]]) {
    assert.ok(!valid(bad))
  }
  for (const change of [{ role: 'direct' }, { role: 'constructor' }, { prompt: '模拟原文' }, { responses: 3 },
    { first_elapsed_ms: 401 }, { input_tokens: 91 }, { cached_input_tokens: 41 },
    { first_input_tokens: 51 }, { first_cached_input_tokens: 31 }, { first_elapsed_ms: -1 },
    { cache_write_input_tokens: 91 }, { prefix_chars: 31 }, { repeated_chars: 51 },
    { repeated_chars: null }, { prefix_chars: 1.5 }, { prompt_chars: 2 ** 53 }]) {
    assert.ok(!valid([first, { ...next, ...change }]))
  }
  assert.ok(!validSnapshot({ report: { ...report, cases: [{ ...example, direct: example.platform }] } }))
})

test('缺失写入与字符统计不补零，首次和后续响应按 Token 汇总', () => {
  assert.deepEqual(cacheStats([first, next]), {
    input: 100, cached: 50, first: 40, hit: 10, later: 60, laterHit: 40, firstMs: 200,
    written: undefined, prompt: 40, prefix: 10, repeated: 18,
  })
  const unknown = cacheStats([first, { ...next, prompt_chars: null, prefix_chars: null, repeated_chars: null }])
  assert.equal(unknown.prefix, undefined)
  assert.equal(unknown.repeated, undefined)
})

test('缓存分析固定左直连右工作台，仅右侧拆分角色，单侧缺明细时只展示整体命中率', async t => {
  const oldCase = { ...example, id: 'JP-2', platform: {
    ...legacy, stages: legacy.stages?.map(stage => ({ ...stage, cached_input_tokens: 30 })),
  } }
  const replies = [[example, oldCase], [oldCase]]
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    if (path === '/api/tasks') return Response.json([])
    assert.equal(options.method, 'GET')
    const current = { ...report, cases: replies.shift() }
    return Response.json({ report: current, reports: [current], skipped: 0 })
  })
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#swe'
    browser.dispatchEvent(new Event('hashchange'))
  })
  assert.match(page.textContent, /双侧调用明细齐全 1 \/ 2/)
  const table = page.all('table').find(node => node.textContent.includes('公共前缀'))!
  const rows = table.one('tbody').all('tr')
  assert.deepEqual(rows.map(row => row.one('th').textContent), [
    '左侧 · Codex 直连', '右侧 · JobPilot 工作台', '右侧 · 意图识别', '右侧 · 测试工程师',
  ])
  const cells = (index: number) => rows[index].all('td').map(cell => cell.textContent)
  assert.equal(cells(0)[1], '100 ms')
  assert.deepEqual(cells(1), ['2', '200 ms', '25.0%', '66.7%', '50.0%', '50', '—', '40', '10', '18'])
  assert.equal(cells(2)[3], '—')
  assert.equal(cells(3)[6], '30')
  await fire(page.one('button', '刷新报告'))
  assert.match(page.textContent, /输入缓存命中率左侧 · Codex 直连 50\.0%右侧 · JobPilot 工作台 30\.0%.*缺少双侧调用明细/)
  assert.doesNotMatch(page.textContent, /公共前缀/)
})
