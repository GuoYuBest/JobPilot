import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import { measuredCases, toolComparison, validHistory, validSnapshot } from './swe-report.ts'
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

test('学习实验未留计量时仍保留原始记录，整轮禁用直连差异和颜色', async t => {
  const learning = { ...item, id: 'JP-005', platform: { ...platform, rag_learning: true, elapsed_ms: 80 } }
  const cases = [item, learning]
  const snapshot = { report: { ...report, cases } }
  assert.ok(validSnapshot(snapshot) && snapshot.report)
  for (const key of ['cache_calls', 'tool_counts', 'tool_trace', 'stages'] as const) {
    assert.equal(measuredCases(snapshot.report.cases, key).comparable, false)
  }
  assert.equal(toolComparison(snapshot.report.cases).summary('total')?.comparable, false)
  const { section } = await mountComparison(t, cases)
  assert.match(section('RAG 辅助').textContent, /RAG 学习实验.*JP-005.*未记录 RAG 辅助/)
  assert.match(section('逐题验收').textContent, /40 ms.*总 Token 36.*RAG 学习实验.*80 ms/)
  for (const name of ['评测总览', '逐题验收', '阶段对比', '角色对比', '工具对比']) {
    assert.ok(section(name).all('span').every(el => !/swe-(change|delta|up|down|usage-bar)/.test(el.attributes.get('class') ?? '')), name)
    assert.doesNotMatch(section(name).textContent, /持平|个百分点/)
  }
})

test('阶段固定十行，切换核心和全部指标时保留组合用量与全程合计', async t => {
  const { section, fire } = await mountComparison(t, [item])
  const stages = section('阶段对比')
  assert.match(stages.textContent, /响应细分 1 \/ 1 题/)
  const stageTable = stages.one('table')
  assert.equal(stageTable.all('button').length, 0)
  assert.equal(stages.all('select').length, 0)
  const rows = stageTable.one('tbody').all('tr')
  assert.deepEqual(rows.map(row => row.one('th').textContent), [
    '检索', '阅读', '检索与阅读', '修改', '测试', '检查', '组合验证', '其他组合', '无工具响应', '其他操作',
  ])
  assert.ok(rows.every(row => row.all('td').length === 18))
  await fire(stages.one('button', '核心指标'))
  assert.equal(stages.one('button', '核心指标').attributes.get('aria-pressed'), 'true')
  assert.ok(rows.every(row => row.all('td').length === 12))
  assert.doesNotMatch(stageTable.one('thead').textContent, /输入|其中缓存|输出/)
  await fire(stages.one('button', '全部指标'))
  assert.equal(stages.one('button', '全部指标').attributes.get('aria-pressed'), 'true')
  assert.ok(rows.every(row => row.all('td').length === 18))
  assert.doesNotMatch(stages.textContent, /工具明细|估算 Token/)
  assert.deepEqual(rows[7].all('td').map(cell => cell.textContent),
    Array(2).fill(['3', '1', '25 ms', '12', '5', '41.7%', '7', '3', '15']).flat())
  assert.deepEqual(stageTable.one('tfoot').all('td').map(cell => cell.textContent),
    Array(2).fill(['3', '2', '40 ms', '28', '16', '57.1%', '12', '8', '36']).flat())
})

test('工具对比独立展开两侧明细，筛选混合中的工具并保留原响应编号、实测量和逐题差值', async t => {
  const current = { ...item, platform: { ...platform, elapsed_ms: 80 } }
  const old = { ...item, id: 'JP-002', direct: { ...direct, tool_trace: null }, platform: { ...platform, tool_trace: null } }
  const { tools, traces, fire, section } = await mountComparison(t, [current, old])
  assert.match(section('阶段对比').textContent, /响应细分 1 \/ 2 题/)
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
  assert.equal(tools.one('button', '按分类').attributes.get('aria-pressed'), 'true')
  assert.deepEqual(tools.one('tbody').all('button').map(el => el.textContent), [
    '文件查找', '文本检索', '文件读取', '文件修改', 'Git 操作', '测试工具', '代码检查', '其他工具',
  ])
  for (const node of await toggle('文件读取', true)) {
    assert.deepEqual(node.all('td').map(cell => cell.textContent), commandCells)
  }
  await toggle('文件读取', false)
  await fire(tools.one('button', '按阶段'))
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
  await fire(tools.one('button', '按操作'))
  assert.match(tools.textContent, /部分工具没有细分标签/)
  for (const node of await toggle('文件读取', true)) {
    assert.deepEqual(node.all('td').map(cell => cell.textContent), commandCells)
  }
  await toggle('文件读取', false)
})

test('单调用直连仅列合计，工作台展开实际角色，计入组合的工具与无工具响应，未采集的字符数保持缺测', async t => {
  const { section } = await mountComparison(t, [item])
  const roles = section('角色对比').one('tbody').all('tr')
  assert.deepEqual(roles.map(row => row.one('th').textContent), [
    'Codex 直连', 'JobPilot 工作台', '项目经理', '测试工程师',
  ])
  const cells = roles.map(row => row.all('td').map(cell => cell.textContent))
  assert.deepEqual(cells[0], ['1', '2', '3', '0', '35 ms', '7', '57.1%', '—', '—', '36'])
  assert.deepEqual(cells[1], ['2', '2', '3', '0', '35 ms', '12', '57.1%', '—', '—', '36'])
  assert.deepEqual(cells[2], ['1', '1', '3', '0', '25 ms', '7', '41.7%', '—', '—', '15'])
  assert.deepEqual(cells[3], ['1', '1', '0', '0', '10 ms', '5', '68.8%', '—', '—', '21'])
})

test('仅有直连时保留工具均值和展开明细，缺失侧显示横线', async t => {
  const { tools, traces, fire } = await mountComparison(t, [{ ...item, platform: null }])
  assert.equal(traces().length, 0)
  assert.deepEqual(tools.one('tfoot').all('td').map(cell => cell.textContent),
    ['3', '1 (2/3)', '35 ms (2/3)', '12 B (2/3)', '2 (2/3)', ...Array(5).fill('—')])
  assert.doesNotMatch(tools.textContent, /rg --files/)
  await fire(tools.one('button', '全程'))
  assert.equal(traces().length, 1)
  assert.match(traces()[0].textContent, /Codex 直连 · 调用 1 · 响应 1.*rg --files.*35 ms.*12 B/)
  assert.match(tools.textContent, /此轮无同版本题目/)
})

test('旧直连只有总量，工作台各面板仍显示本侧记录，保留可比的总量差异', async t => {
  const old = { ...direct, stages: null, tool_counts: null, tool_trace: null, cache_calls: null }
  const { tools, traces, fire, section } = await mountComparison(t, [{ ...item, direct: old, platform: {
    ...platform, elapsed_ms: 80, cache_calls: [
      { ...call, role: 'project_manager', responses: 1, input_tokens: 12, cached_input_tokens: 5 },
      { ...call, role: 'test_engineer', responses: 1, first_elapsed_ms: 10, first_input_tokens: 16,
        first_cached_input_tokens: 11, input_tokens: 16, cached_input_tokens: 11 },
    ],
  } }])
  const overview = section('评测总览')
  assert.deepEqual(overview.one('tfoot').all('td').map(cell => cell.textContent),
    ['持平', '+100.0%', '持平', ...Array(5).fill('—')])
  assert.deepEqual(section('阶段对比').one('tfoot').all('td').map(cell => cell.textContent),
    [...Array(9).fill('—'), '3', '2', '80 ms', '28', '16', '57.1%', '12', '8', '36'])
  assert.match(tools.textContent, /直连 · 明细 0 \/ 1 题.*工作台 · 明细 1 \/ 1 题/)
  assert.deepEqual(tools.one('tfoot').all('td').map(cell => cell.textContent),
    [...Array(5).fill('—'), '3', '1 (2/3)', '35 ms (2/3)', '12 B (2/3)', '2 (2/3)'])
  const roles = section('角色对比')
  assert.match(roles.textContent, /项目经理.*测试工程师.*直连累计调用 —.*工作台累计调用 2 次/)
  assert.deepEqual(roles.one('tbody').all('tr')[0].all('td').map(cell => cell.textContent), Array(10).fill('—'))
  await fire(tools.one('button', '全程'))
  assert.equal(traces().length, 1)
  assert.match(traces()[0].textContent, /项目经理.*测试工程师/)
})

test('两侧覆盖数相同但题目不同，显示各自数值，不比较阶段、工具或缓存命中率', async t => {
  const second = { ...item, id: 'JP-002', direct: null, platform: { ...platform, elapsed_ms: 90,
    tool_trace: platform.tool_trace.map(turn => ({ ...turn, responses: turn.responses.map(row => ({
      ...row, tools: row.tools.map(tool => ({ ...tool, elapsed_ms: 15, timing: 'reported' })),
    })) })),
  } }
  const { tools, section } = await mountComparison(t, [{ ...item, platform: null }, second])
  const stages = section('阶段对比').one('tfoot')
  assert.match(stages.textContent, /40 ms.*90 ms/)
  assert.match(tools.one('tfoot').textContent, /35 ms.*45 ms/)
  assert.doesNotMatch(stages.all('td')[14].attributes.get('title')!, /持平|百分点/)
  for (const row of [stages, tools.one('tfoot')]) {
    assert.ok(row.all('td').every(cell => !cell.all('svg').length))
  }
  assert.ok(section('评测总览').one('tfoot').all('td').every(cell => cell.textContent === '—'))
})

test('原生直连按主子顺序列出三次调用，保留全局响应间隔和独立工具耗时，不显示独立首响', async t => {
  const native = {
    ...direct, cache_calls: [call, call, call], tool_trace: [turn, turn, turn],
    stages: direct.stages.map(s => ({ ...s, responses: 3, elapsed_ms: s.elapsed_ms * 3,
      input_tokens: s.input_tokens * 3, cached_input_tokens: s.cached_input_tokens * 3, output_tokens: s.output_tokens * 3 })),
    elapsed_ms: 120, input_tokens: 84, output_tokens: 24,
    tool_counts: { total: 9, search: 3, read: 3, edit: 6, verify: 0, other: 0 },
  }
  const { tools, traces, fire, section } = await mountComparison(t, [{ ...item, direct: native }])
  const roles = section('角色对比')
  assert.deepEqual(roles.one('tbody').all('tr').slice(0, 4).map(row => [row.one('th').textContent, row.all('td').at(-1)?.textContent]),
    [['Codex 直连', '108'], ['主线程', '36'], ['子线程 1', '36'], ['子线程 2', '36']])
  assert.match(roles.textContent, /直连累计调用 3 次平均首响 —.*全局计量更新间隔/)
  await fire(tools.one('button', '全程'))
  assert.match(traces()[0].textContent, /主线程 · 调用 1.*全局间隔 25 ms.*35 ms协议返回.*子线程 1 · 调用 2.*子线程 2 · 调用 3/)
})
