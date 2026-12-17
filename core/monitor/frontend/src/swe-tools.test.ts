import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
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

async function mountComparison(t: TestContext, cases: object[]) {
  t.mock.method(globalThis, 'fetch', async (path: string) => path === '/api/tasks'
    ? Response.json([]) : Response.json({ reports: [{ ...report, cases }], skipped: 0 }))
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#swe'
    browser.dispatchEvent(new Event('hashchange'))
  })
  const section = (name: string) => page.all('section').find(el => el.attributes.get('aria-label') === name)!
  const tools = section('工具对比')
  const traces = () => tools.all('div').filter(el => el.attributes.get('class') === 'swe-trace')
    .map(el => el.one('table'))
  return { tools, traces, fire, section }
}

test('工具对比独立展开两侧明细，筛选混合中的工具并保留原响应编号、实测量和逐题差值', async t => {
  const current = { ...item, platform: { ...platform, elapsed_ms: 80 } }
  const old = { ...item, id: 'JP-002', direct: { ...direct, tool_trace: null }, platform: { ...platform, tool_trace: null } }
  const { tools, traces, fire, section } = await mountComparison(t, [current, old])
  const stages = section('阶段对比')
  assert.equal(stages.all('button').length, 0)
  assert.doesNotMatch(stages.textContent, /工具明细|估算 Token/)
  const headings = tools.one('thead').all('th').map(cell => cell.textContent)
  for (const name of ['工具次数', '失败次数', '工具耗时', '返回大小', '估算 Token']) assert.ok(headings.includes(name), name)
  const grid = section('逐题验收')
  const results = grid.textContent
  assert.doesNotMatch(results, /工具明细|rg --files/)
  assert.match(results, /40 ms.*总 Token 36.*80 ms\+100\.0%.*总 Token 36持平/)
  async function toggle(label: string, open: boolean, tables = open ? 2 : 0) {
    const button = () => tools.one('button', label)
    assert.equal(button().attributes.get('aria-expanded'), String(!open))
    await fire(button())
    assert.equal(button().attributes.get('aria-expanded'), String(open))
    assert.equal(traces().length, tables)
    assert.equal(grid.textContent, results)
    return traces()
  }
  assert.equal(traces().length, 0)
  assert.doesNotMatch(tools.textContent, /rg --files/)
  const commandCells = ['命令 · 完成阅读、检索 · rg --files、Get-Content', '35 ms协议返回', '12 B5 字符', '2']
  const editCells = ['文件修改 · 失败修改', '0 ms事件间隔', '0 B0 字符', '0']
  const mcpCells = ['MCP 工具 · 状态未知修改', '—', '—', '—']
  for (const node of await toggle('检索', true)) {
    assert.equal(node.all('tbody').length, 1)
    assert.match(node.textContent, /混合/)
    assert.deepEqual(node.all('td').map(cell => cell.textContent), commandCells)
  }
  assert.match(tools.textContent, /JP-001.*Codex 直连 · 调用 1 · 响应 1.*项目经理 · 调用 1 · 响应 1.*JP-002.*未提供工具明细/)
  await toggle('检索', false)
  await toggle('验证', true, 0)
  assert.match(tools.textContent, /JP-001.*本阶段无匹配记录.*JP-002.*报告未提供工具明细/)
  await toggle('验证', false)
  for (const node of await toggle('混合', true)) {
    assert.equal(node.all('tbody').length, 1)
    assert.match(node.textContent, /混合 · 25 ms实际 Token.*输入 12 · 其中缓存 5 · 输出 3/)
    assert.deepEqual(node.all('td').map(cell => cell.textContent), [...commandCells, ...editCells, ...mcpCells])
  }
  await toggle('混合', false)
  const [left, right] = await toggle('无工具', true)
  assert.match(left.textContent, /Codex 直连 · 调用 1 · 响应 2/)
  assert.match(right.textContent, /测试工程师 · 调用 2 · 响应 1/)
  for (const node of [left, right]) {
    assert.equal(node.all('tbody').length, 1)
    assert.match(node.textContent, /无工具 · 10 ms/)
    assert.doesNotMatch(node.textContent, /rg --files|文件修改|MCP 工具/)
  }
  await toggle('无工具', false)
  for (const node of await toggle('全程', true)) {
    assert.equal(node.all('tbody').length, 2)
    assert.match(node.textContent, /混合.*rg --files.*文件修改.*MCP 工具.*无工具 · 10 ms/)
  }
  await toggle('全程', false)
  assert.doesNotMatch(tools.textContent, /rg --files/)
  await fire(tools.one('button', '按工具类型'))
  assert.equal(tools.one('button', '按工具类型').attributes.get('aria-pressed'), 'true')
  assert.equal(tools.one('button', '按阶段').attributes.get('aria-pressed'), 'false')
  for (const [kind, cells] of Object.entries({ 命令: commandCells, 文件修改: editCells, 'MCP 工具': mcpCells })) {
    for (const node of await toggle(kind, true)) {
      assert.equal(node.all('tbody').length, 1)
      assert.deepEqual(node.all('td').map(cell => cell.textContent), cells)
    }
    await toggle(kind, false)
  }
})

test('单侧工具明细可查看，不将单侧记录纳入双侧工具均值', async t => {
  const { tools, traces, fire } = await mountComparison(t, [{ ...item, platform: null }])
  assert.equal(traces().length, 0)
  assert.match(tools.one('tfoot').textContent, /暂无双侧可比明细/)
  assert.doesNotMatch(tools.textContent, /35 ms|12 B|rg --files/)
  await fire(tools.one('button', '全程'))
  assert.equal(traces().length, 1)
  assert.match(traces()[0].textContent, /Codex 直连 · 调用 1 · 响应 1.*rg --files.*35 ms.*12 B/)
  assert.match(tools.textContent, /此轮无同版本题目/)
})
