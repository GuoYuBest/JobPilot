import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'
import { roles } from './labels.ts'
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

const calls: CacheCall[] = [
  first,
  { ...first, role: 'warmup', input_tokens: 40, first_input_tokens: 40,
    cached_input_tokens: 0, first_cached_input_tokens: 0 },
  { ...first, role: 'project_manager', input_tokens: 50, first_input_tokens: 50,
    cached_input_tokens: 40, first_cached_input_tokens: 40 },
]
const warmed: Outcome = {
  ...legacy, output_tokens: 3, cache_calls: calls,
  stages: [{ stage: 'final', elapsed_ms: 300, input_tokens: 100, output_tokens: 3,
    cached_input_tokens: 50, responses: 3 }],
  tool_counts: { total: 0, search: 0, read: 0, edit: 0, verify: 0, other: 0 },
  tool_trace: calls.map(({ role, input_tokens, cached_input_tokens }) => ({
    role, responses: [{ stage: 'final', elapsed_ms: 100, input_tokens, cached_input_tokens, output_tokens: 1, tools: [] }],
  })),
}

test('公共预热只允许出现在工作台的评测调用和逐响应记录中', () => {
  const valid = (side: 'direct' | 'platform', result: Outcome) =>
    validSnapshot({ report: { ...report, cases: [{ ...example, [side]: result }] } })
  assert.ok(!Object.hasOwn(roles, 'warmup'))
  assert.ok(valid('platform', warmed))
  assert.ok(valid('platform', { ...warmed, cache_calls: null }))
  assert.ok(valid('platform', { ...warmed, tool_trace: null }))
  assert.ok(!valid('platform', { ...warmed, cache_calls: [first, { ...calls[1], role: 'intent' }, calls[2]] }))
  const asDirect = (role: CacheCall['role']) => role === 'warmup' ? role : 'direct'
  assert.ok(!valid('direct', { ...warmed, tool_trace: null,
    cache_calls: calls.map(call => ({ ...call, role: asDirect(call.role) })) }))
  assert.ok(!valid('direct', { ...warmed, cache_calls: null,
    tool_trace: warmed.tool_trace?.map(turn => ({ ...turn, role: asDirect(turn.role) })) }))
})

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

test('首次和后续响应按 Token 汇总，首响按调用次数平均', () => {
  assert.deepEqual(cacheStats([first, next]), {
    first: 40, hit: 10, later: 60, laterHit: 40, firstMs: 200,
  })
})

test('缓存汇总按本侧明细统计首响，旧报告仍按阶段展示命中率', async t => {
  const oldCase = { ...example, id: 'JP-2', platform: {
    ...legacy, stages: legacy.stages?.map(stage => ({ ...stage, cached_input_tokens: 30 })),
  } }
  const replies = [[example, oldCase], [example], [{ ...example, platform: warmed }], [oldCase]]
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    if (path === '/api/tasks' || path === '/api/pilot/status') return Response.json([])
    assert.equal(options.method, 'GET')
    const current = { ...report, cases: replies.shift() }
    return Response.json({ report: current, reports: [current], skipped: 0 })
  })
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#swe'
    browser.dispatchEvent(new Event('hashchange'))
  })
  assert.match(page.textContent, /阶段记录 2 \/ 2 题.*调用明细 1 \/ 2 题/)
  const panel = (name: string) => page.all('section').find(el => el.attributes.get('aria-label') === name)!
  const table = panel('阶段对比').one('table')
  const header = panel('角色对比').textContent
  assert.match(header, /左侧 · Codex 直连累计调用 2 次平均首响 100 ms首次命中率 100\.0%后续命中率 44\.4%/)
  assert.match(header, /右侧 · JobPilot 工作台累计调用 2 次平均首响 200 ms首次命中率 25\.0%后续命中率 66\.7%/)
  assert.match(table.one('tfoot').textContent, /50\.0%.*40\.0%/)
  assert.doesNotMatch(table.textContent, /累计调用|平均首响|公共前缀|重复行|意图识别|测试工程师/)
  assert.equal(table.all('details').length, 0)
  const roleRows = () => panel('角色对比').one('tbody').all('tr')
  assert.equal(roleRows().length, 4)
  await fire(page.one('button', '刷新报告'))
  assert.deepEqual(roleRows().map(row => row.one('th').textContent), [
    'Codex 直连', 'JobPilot 工作台', '意图识别', '测试工程师',
  ])
  assert.deepEqual(roleRows()[1].all('td').map(cell => cell.textContent), [
    '2', '3', '—', '—', '500 ms', '30', '50.0%', '10', '18', '105',
  ])
  assert.deepEqual(roleRows()[3].all('td').map(cell => cell.textContent), [
    '1', '2', '—', '—', '—', '30', '44.4%', '20', '35', '—',
  ])
  await fire(page.one('button', '刷新报告'))
  assert.deepEqual(roleRows().slice(1).map(row => {
    const cells = row.all('td')
    assert.equal(cells[3].textContent, '0')
    return [row.one('th').textContent, ...[0, 1, 2, 5, 6, 9].map(i => cells[i].textContent)]
  }), [
    ['JobPilot 工作台', '3', '3', '0', '50', '50.0%', '103'],
    ['意图识别', '1', '1', '0', '0', '100.0%', '11'],
    ['公共预热', '1', '1', '0', '40', '0.0%', '41'],
    ['项目经理', '1', '1', '0', '10', '80.0%', '51'],
  ])
  assert.match(panel('角色对比').textContent, /右侧 · JobPilot 工作台累计调用 3 次平均首响 100 ms首次命中率 50\.0%/)
  assert.match(panel('角色对比').textContent, /预热未缓存 40 \/ 50 Token/)
  await fire(page.one('button', '刷新报告'))
  assert.match(page.textContent, /调用明细 0 \/ 1 题/)
  assert.match(panel('阶段对比').one('tfoot').textContent, /50\.0%.*30\.0%/)
  assert.match(panel('角色对比').textContent, /左侧 · Codex 直连累计调用 1 次平均首响 100 ms.*右侧 · JobPilot 工作台累计调用 —平均首响 —/)
})
