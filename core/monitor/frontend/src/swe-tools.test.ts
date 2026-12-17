import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import { validHistory, validSnapshot } from './swe-report.ts'
import { validTools } from './swe-tools.ts'

const command = {
  kind: 'commandExecution', stages: ['read', 'search'], actions: ['rg --files', 'Get-Content'],
  status: 'completed', elapsed_ms: 35, timing: 'reported', output_bytes: 12, output_chars: 5, estimated_tokens: 2,
}
const edit = {
  kind: 'fileChange', stages: ['edit'], actions: [], status: 'failed', elapsed_ms: 0, timing: 'observed',
  output_bytes: 0, output_chars: 0, estimated_tokens: 0,
}
const missing = {
  ...edit, kind: 'mcpToolCall', status: 'unknown', timing: null, elapsed_ms: null,
  output_bytes: null, output_chars: null, estimated_tokens: null,
}
const mixed = { stage: 'mixed', elapsed_ms: 25, input_tokens: 12, cached_input_tokens: 5, output_tokens: 3 }
const final = { stage: 'final', elapsed_ms: 10, input_tokens: 16, cached_input_tokens: 11, output_tokens: 5 }
const response = { ...mixed, tools: [command, edit, missing] }
const last = { ...final, tools: [] }
const turn = { role: 'direct', responses: [response, last] }
const call = {
  role: 'direct', responses: 2, first_elapsed_ms: 25, first_input_tokens: 12, first_cached_input_tokens: 5,
  input_tokens: 28, cached_input_tokens: 16, cache_write_input_tokens: null,
  prompt_chars: null, prefix_chars: null, repeated_chars: null,
}
const direct = {
  status: 'resolved', fixed: 1, retained: 1, reason: '验收通过', request_id: null,
  elapsed_ms: 40, input_tokens: 28, output_tokens: 8, cache_calls: [call],
  stages: [{ ...mixed, responses: 1 }, { ...final, responses: 1 }],
  tool_counts: { total: 3, search: 1, read: 1, edit: 2, verify: 0, other: 0 }, tool_trace: [turn],
}
const platform = { ...direct, cache_calls: null, tool_trace: [
  { role: 'project_manager', responses: [response] }, { role: 'test_engineer', responses: [last] },
] }
const item = {
  id: 'JP-001', title: '测试任务', requirement: '测试', base: '1'.repeat(40), reference: '2'.repeat(40),
  red: 1, green: 1, direct, platform,
}
const report = { version: 1, id: 'local-1', model: 'fixture', created: '2026-01-01T00:00:00Z', cases: [item] }
const valid = (changes: object) => validSnapshot({
  report: { ...report, cases: [{ ...item, direct: { ...direct, ...changes } }] },
})

test('工具明细兼容缺测，校验角色顺序、首响、阶段实测和重叠分类计数', () => {
  assert.ok(validHistory({ reports: [report], skipped: 0 }))
  assert.ok(valid({ tool_trace: null }) && valid({ tool_trace: undefined }))
  for (const changes of [
    { tool_trace: [] }, { tool_trace: platform.tool_trace, cache_calls: null }, { tool_trace: [null] },
    { stages: null, cache_calls: null }, { tool_counts: null }, { tool_counts: { ...direct.tool_counts, edit: 1 } },
    { cache_calls: [{ ...call, first_elapsed_ms: 26 }] }, { cache_calls: [{ ...call, first_input_tokens: 13 }] },
    { tool_trace: [{ ...turn, responses: [last, response] }] }, { tool_trace: [{ ...turn, raw: 'x' }] },
    { tool_trace: [{ ...turn, responses: [] }] }, { tool_trace: [{ ...turn, responses: [response] }] },
  ]) assert.ok(!valid(changes))
  for (const change of [{ stage: 'read' }, { stage: 'constructor' }, { tools: [] }, { raw: 'x' },
    { elapsed_ms: 24 }, { input_tokens: 11 }, { cached_input_tokens: 6 }, { output_tokens: 4 }]) {
    assert.ok(!valid({ tool_trace: [{ ...turn, responses: [{ ...response, ...change }, last] }], cache_calls: null }))
  }
})

test('拒绝非结构化原文、未知字段、重复标签和不一致的时间及 UTF-8 计量', () => {
  const check = (tool: object) => valid({ tool_trace: [
    { ...turn, responses: [{ ...response, tools: [tool, edit, missing] }, last] },
  ] })
  for (const field of Object.keys(command)) {
    const copy = { ...command }
    Reflect.deleteProperty(copy, field)
    assert.ok(!check(copy))
  }
  for (const change of [{ output: 'x' }, { kind: 'constructor' }, { kind: 'fileChange' }, { status: 'x' },
    { stages: ['read', 'read', 'search'] }, { stages: ['mixed'] }, { actions: ['rg C:/fake'] },
    { actions: ['git', 'git'] }, { actions: ['a', 'b', 'c', 'd'] }, { timing: null }, { timing: 'other' },
    { elapsed_ms: null }, { elapsed_ms: -1 }, { elapsed_ms: 0.5 }, { output_bytes: null },
    { output_chars: 13 }, { output_chars: 2 }, { estimated_tokens: 0 }, { estimated_tokens: 2 ** 53 }]) {
    assert.ok(!check({ ...command, ...change }))
  }
})

test('限定每次调用、响应与整题的工具及响应数量，零工具响应可保留', () => {
  function check(turns: number, responses: number, tools: number) {
    const n = turns * responses, total = n * tools
    const row = { stage: tools ? 'edit' as const : 'final' as const,
      elapsed_ms: 0, input_tokens: 0, cached_input_tokens: 0, output_tokens: 0 }
    const response = { ...row, tools: Array(tools).fill(edit) }
    const trace = Array(turns).fill({ role: 'direct', responses: Array(responses).fill(response) })
    return validTools({ total, edit: total, search: 0, read: 0, verify: 0, other: 0 },
      trace, [{ ...row, responses: n }], null, 'direct')
  }
  assert.ok(check(64, 32, 1) && check(2, 1024, 0) && check(1, 8, 256))
  assert.ok(!check(65, 1, 0) && !check(1, 1025, 0) && !check(1, 1, 257))
  assert.ok(!check(3, 683, 0) && !check(1, 9, 256))
})

test('逐题左右分别展开，混合响应只列一次实测值，独立耗时和估算区分零值与缺测', async t => {
  const old = { ...item, id: 'JP-002', direct: { ...direct, tool_trace: null }, platform: null }
  t.mock.method(globalThis, 'fetch', async (path: string) => path === '/api/tasks'
    ? Response.json([]) : Response.json({ reports: [{ ...report, cases: [item, old] }], skipped: 0 }))
  const { page, browser } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#swe'
    browser.dispatchEvent(new Event('hashchange'))
  })
  const [first, second] = page.all('section').find(el => el.attributes.get('aria-label') === '逐题验收')!.all('article')
  assert.match(second.textContent, /报告未提供工具明细.*待测/)
  const [, left, right] = first.all('details')
  assert.match(left.textContent, /2 次响应 · 3 次工具调用/)
  assert.equal(first.all('table').length, 0)
  for (const node of [left, right]) {
    Object.assign(node, { open: true })
    await act(async () => { node.dispatchEvent(new Event('toggle')) })
    assert.equal(node.all('tbody').length, 2)
    assert.match(node.textContent, /混合 · 25 ms实际 Token.*输入 12 · 其中缓存 5 · 输出 3/)
    assert.match(node.textContent, /无工具 · 10 ms/)
    assert.deepEqual(node.all('td').map(cell => cell.textContent), [
      '命令 · 完成阅读、检索 · rg --files、Get-Content', '35 ms协议返回', '12 B5 字符', '2',
      '文件修改 · 失败修改', '0 ms事件间隔', '0 B0 字符', '0',
      'MCP 工具 · 状态未知修改', '—', '—', '—',
    ])
  }
  assert.match(left.textContent, /Codex 直连 · 调用 1 · 响应 2/)
  assert.match(right.textContent, /项目经理 · 调用 1 · 响应 1.*测试工程师 · 调用 2 · 响应 1/)
  assert.match(first.textContent, /总 Token 36.*总 Token 36/)
})
