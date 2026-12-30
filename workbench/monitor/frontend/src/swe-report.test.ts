import assert from 'node:assert/strict'
import { test } from 'node:test'
import { stageComparison } from './swe-breakdown.ts'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import type { TokenComparison } from './swe-assist.ts'
import { ragTotals, type RagAssist, type RagEntry } from './swe-rag.ts'
import { type Outcome, pairedCases, type Stage, summarize, toolComparison, validHistory, validSnapshot } from './swe-report.ts'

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

type Monitor = Awaited<ReturnType<typeof mountMonitor>>
function panel(page: Monitor['page'], name: string) {
  return page.all('section').find(el => el.attributes.get('aria-label') === name)!
}

function recordPickers(page: Monitor['page'], fire: Monitor['fire']) {
  const fields = () => page.all('select').filter(el => el.attributes.get('aria-label')?.endsWith('评测记录'))
  return {
    selected: () => fields().map(field => field.attributes.get('title')?.split(' · ').at(-1) ?? ''),
    async choose(side: '左侧' | '右侧', id: string) {
      const field = fields().find(el => el.attributes.get('aria-label') === side + '评测记录')!
      assert.ok(field.all('option').some(option => option.attributes.get('value') === id))
      field.value = id
      await fire(field, 'change')
    },
  }
}

const read: Stage = {
  stage: 'read', elapsed_ms: 80, input_tokens: 30, cached_input_tokens: 10, output_tokens: 20, responses: 2,
}
const measured = {
  ...example, direct: { ...example.direct, stages: [read] },
  platform: { ...passed, stages: [{ ...read, stage: 'verify' as const, cached_input_tokens: 15 }] },
}
const zero = { total: 0, search: 0, read: 0, edit: 0, verify: 0, other: 0 }
const mixed = {
  ...example, direct: { ...example.direct, stages: [{ ...read, stage: 'mixed' as const }],
    tool_counts: { ...zero, total: 2, search: 2, read: 1, other: 1 } },
  platform: { ...passed, stages: [{ ...read, stage: 'final' as const }], tool_counts: zero },
}

test('工具各侧有明细的已判题独立求均值，多分类工具全程只算一次，返回缺测保留覆盖数', () => {
  const command = {
    kind: 'commandExecution', stages: ['read', 'search'], actions: [], status: 'completed',
    elapsed_ms: 38, timing: 'reported', output_bytes: 12, output_chars: 5, estimated_tokens: 3,
  } as const
  const response = {
    stage: 'mixed', elapsed_ms: 80, input_tokens: 30, cached_input_tokens: 10, output_tokens: 20,
    tools: [{ ...command, stages: [...command.stages], actions: [] }, {
      kind: 'fileChange', stages: ['edit'], actions: [], status: 'failed',
      elapsed_ms: 0, timing: 'observed', output_bytes: null, output_chars: null, estimated_tokens: null,
    }],
  } satisfies NonNullable<Outcome['tool_trace']>[number]['responses'][number]
  const result: Outcome = {
    ...passed, stages: [{ ...read, stage: 'mixed', responses: 1 }],
    tool_counts: { ...zero, total: 2, search: 1, read: 1, edit: 1 },
    tool_trace: [{ role: 'direct', responses: [response] }],
  }
  const empty: Outcome = {
    ...passed, stages: [{ ...read, stage: 'final', responses: 1 }], tool_counts: zero,
    tool_trace: [{ role: 'project_manager', responses: [{ ...response, stage: 'final', tools: [] }] }],
  }
  const cases = [
    { ...example, direct: result, platform: empty },
    { ...example, id: 'JP-2', direct: { ...empty, tool_trace: [{ role: 'direct' as const,
      responses: [{ ...response, stage: 'final' as const, tools: [] }] }] }, platform: empty },
    { ...example, id: 'JP-3', direct: result, platform: { ...empty, tool_trace: null } },
    { ...example, id: 'JP-4', direct: result, platform: { ...empty, status: 'blocked' as const } },
  ]
  assert.ok(validSnapshot({ report: { ...report, cases } }))
  const paired = pairedCases(cases)
  const { traced, summary } = toolComparison(cases)
  assert.equal(traced.paired, 2)
  assert.equal(traced.direct.results.length, 4)
  assert.equal(traced.platform.results.length, 2)
  assert.equal(stageComparison(paired).counted.paired, 3)
  assert.equal(summary('total')?.comparable, false)
  assert.deepEqual(summary('total')?.direct, {
    calls: { value: 1.5, observed: 6, total: 6 },
    failures: { value: 0.75, observed: 6, total: 6 }, elapsed: { value: 28.5, observed: 6, total: 6 },
    bytes: { value: 9, observed: 3, total: 6 }, estimate: { value: 2.25, observed: 3, total: 6 },
  })
  assert.equal(summary('total')?.platform.elapsed.value, null)
  assert.equal(summary('total')?.platform.calls.value, 0)
  assert.deepEqual(summary('commandExecution'), summary('read'))
  assert.deepEqual(summary('fileChange'), summary('edit'))
  assert.equal(toolComparison([paired[2]]).summary('total')?.platform.calls.value, null)
  assert.deepEqual(summary('search'), summary('read'))
  assert.equal(summary('read')?.direct.elapsed.value, 28.5)
  assert.equal(summary('edit')?.direct.elapsed.value, 0)
  assert.equal(summary('edit')?.direct.bytes.value, null)
  assert.equal(summary('mixed'), null)
  assert.equal(summary('final'), null)
})

test('工具计数允许同次多类及零次，拒绝缺阶段、缺字段、额外字段、错误总数和非法数字', () => {
  const valid = (tool_counts: unknown, stages: unknown = [read]) => validSnapshot({
    report: { ...report, cases: [{ ...mixed, direct: { ...mixed.direct, stages, tool_counts } }] },
  })
  assert.ok(valid(null, null) && valid(undefined, null) && valid(zero) && valid(mixed.direct.tool_counts))
  assert.ok(!valid(zero, null) && !valid(zero, []))
  for (const bad of [false, [], {}, { ...zero, extra: 0 }, { ...zero, total: 1 },
    { ...zero, total: 2, read: 3 }, { ...zero, total: 3, read: 1, other: 1 },
    { ...zero, total: 2 ** 53, read: 2 ** 53 }]) assert.ok(!valid(bad))
  for (const field of Object.keys(zero)) {
    const missing = { ...zero }
    Reflect.deleteProperty(missing, field)
    assert.ok(!valid(missing))
    for (const value of [false, null, '1', -1, 0.1]) assert.ok(!valid({ ...zero, [field]: value }))
  }
})

test('阶段按本侧总输入加权命中率，工具计数独立统计，混合和无工具不拆分', async t => {
  const historical = { ...mixed, id: 'JP-2', direct: {
    ...mixed.direct, input_tokens: 0, tool_counts: null,
    stages: [{ ...read, stage: 'mixed' as const, input_tokens: 0, cached_input_tokens: 0 }],
  }, platform: { ...mixed.platform, tool_counts: mixed.direct.tool_counts } }
  const cases = [mixed, historical, { ...mixed, id: 'JP-3', direct: { ...mixed.direct, status: 'blocked' as const } }]
  const { measured, counted, overall, rows } = stageComparison(cases)
  assert.equal(measured.paired, 2)
  assert.equal(counted.paired, 1)
  assert.deepEqual(overall.tools, { direct: 2, platform: 2 / 3 })
  assert.equal(overall.direct?.hitRate, 1 / 3)
  assert.equal(stageComparison(pairedCases([historical])).overall.direct?.hitRate, null)
  assert.deepEqual(rows.map(row => [row.label, row.tools?.direct]), [
    ['检索', 2], ['阅读', 1], ['检索与阅读', null], ['修改', 0], ['测试', null],
    ['检查', null], ['组合验证', null], ['其他组合', null], ['无工具响应', 0], ['其他操作', 1],
  ])
  t.mock.method(globalThis, 'fetch', async (path: string) => path === '/api/tasks'
    ? Response.json([]) : Response.json({ reports: [{ ...report, cases }], skipped: 0 }))
  const { page, browser } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#swe'
    browser.dispatchEvent(new Event('hashchange'))
  })
  assert.match(page.textContent, /阶段记录 2 \/ 2 题.*工具计数 1 \/ 2 题/)
  const search = panel(page, '阶段对比').one('tbody').all('tr')[0]
  assert.deepEqual(search.all('td').map(cell => cell.textContent), ['2', ...Array(8).fill('—'), '0.667', ...Array(8).fill('—')])
  assert.equal(search.all('span').length, 0)
  const edit = panel(page, '阶段对比').one('tbody').all('tr')[3]
  assert.deepEqual(edit.all('td').map(cell => cell.textContent), ['0', ...Array(8).fill('—'), '0', ...Array(8).fill('—')])
  assert.equal(edit.all('span').length, 0)
  assert.equal(panel(page, '阶段对比').one('tfoot').all('td')[0].textContent, '2')
  const totals = panel(page, '阶段对比').one('tfoot').all('td')
  assert.match(totals[5].attributes.get('title')!, /共 4 次响应\n缓存输入 10 ÷ 输入 30 ≈ 33.33%/)
  assert.match(totals[14].attributes.get('title')!, /缓存输入 30 ÷ 输入 90 ≈ 33.33%$/)
  assert.equal(search.all('td')[14].attributes.has('aria-label'), false)
})

test('阶段计数、时间和 Token 需与单题一致，旧报告仍可读取', () => {
  const valid = (stages: unknown) => validSnapshot({
    report: { ...report, cases: [{ ...example, direct: { ...passed, stages } }] },
  })
  assert.ok(valid(null))
  assert.ok(valid([read]))
  assert.ok(valid([{ ...read, output_tokens: 0 }, {
    ...read, stage: 'mixed', elapsed_ms: 20, input_tokens: 0, cached_input_tokens: 0,
  }]))
  for (const invalid of [[], {}, [null], [read, { ...read, elapsed_ms: 0, input_tokens: 0,
    cached_input_tokens: 0, output_tokens: 0 }]]) {
    assert.ok(!valid(invalid))
  }
  for (const change of [{ stage: 'constructor' }, { stage: 'agent' }, { command: 'x' }, { elapsed_ms: 101 },
    { elapsed_ms: -1 }, { responses: 0 }, { responses: 1.2 }, { responses: 2 ** 53 },
    { input_tokens: 31 }, { output_tokens: 21 }, { cached_input_tokens: 31 }, { cached_input_tokens: null }]) {
    assert.ok(!valid([{ ...read, ...change }]))
  }
})

test('单侧缺阶段不影响对方的统计，缓存不重复累加，未出现阶段仍用同一分母', () => {
  const paired = pairedCases([
    measured, { ...measured, id: 'JP-002', direct: { ...example.direct, stages: [{ ...read, stage: 'edit' }] } },
    { ...measured, id: 'JP-003', platform: passed }, { ...measured, id: 'JP-004', direct: null },
    { ...measured, id: 'JP-005', platform: { ...passed, status: 'blocked', stages: [read] } },
  ])
  assert.equal(paired.length, 3)
  const { rows, overall, measured: samples } = stageComparison(paired)
  assert.equal(samples.paired, 2)
  assert.equal(overall.comparable, false)
  assert.equal(rows.length, 10)
  assert.deepEqual(rows.filter(row => row.direct || row.platform).map(row => row.label), ['阅读', '修改'])
  assert.deepEqual(rows[1].direct, {
    responses: 4 / 3, elapsed: 160 / 3, input: 20, cached: 20 / 3, hitRate: 1 / 3,
    uncached: 40 / 3, output: 40 / 3, total: 100 / 3,
  })
  assert.equal(rows[1].platform, null)
  assert.deepEqual(overall.platform, {
    responses: 2, elapsed: 100, input: 30, cached: 15, hitRate: 0.5, uncached: 15, output: 20, total: 50,
  })
  assert.equal(stageComparison(pairedCases([example])).measured.paired, 0)
})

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
  const replies = [
    { reports: [], skipped: 0 }, { reports: [report], skipped: 0 },
    { reports: [{ ...report, cases: [measured] }], skipped: 0 }, {}, {},
  ]
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    if (path === '/api/tasks' || path === '/api/pilot/status') return Response.json([])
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
  assert.match(page.textContent, /阶段记录 0 \/ 1 题/)
  await fire(page.one('button', '刷新报告'))
  assert.match(page.textContent, /阶段记录 1 \/ 1 题.*工具计数 0 \/ 1 题/)
  const table = panel(page, '阶段对比').one('table')
  assert.deepEqual(table.one('tbody').all('th').map(node => node.textContent), [
    '检索', '阅读', '检索与阅读', '修改', '测试', '检查', '组合验证', '其他组合', '无工具响应', '其他操作',
  ])
  assert.deepEqual(table.one('tfoot').all('td').map(node => node.textContent), [
    '—', '2', '100 ms', '30', '10', '33.3%', '20', '20', '50',
    '—', '2', '100 ms', '30', '15', '50.0%', '15', '20', '50',
  ])
  await fire(page.one('button', '刷新报告'))
  assert.match(page.textContent, /报告读取失败.*保留上次读取的报告.*修复任务/)
  assert.deepEqual(reads, [...Array(4).fill('/api/swe/history'), '/api/swe'])
})

test('历史报告拒绝重复轮次、错误计数和无效报告', () => {
  assert.ok(validHistory({ reports: [report], skipped: 2 }))
  for (const reports of [[report, report], [null], [23], [{ ...report, cases: [] }]]) {
    assert.ok(!validHistory({ reports, skipped: 0 }))
  }
  assert.ok(!validHistory({ reports: [], skipped: -1 }))
})

test('阶段命中率显示缓存占输入比，悬停核对响应数、两侧原始计数及百分点差', async t => {
  function outcome(input: number, cached: number): Outcome {
    return { ...passed, input_tokens: input, stages: [
      { ...read, stage: 'other', input_tokens: input, cached_input_tokens: cached, responses: 1 },
    ] }
  }
  const cases = [{ ...example, direct: outcome(18683, 18008), platform: outcome(26460, 26338) }]
  t.mock.method(globalThis, 'fetch', async (path: string) => path === '/api/tasks'
    ? Response.json([]) : Response.json({ reports: [{ ...report, cases }], skipped: 0 }))
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#swe'
    browser.dispatchEvent(new Event('hashchange'))
  })
  const table = panel(page, '阶段对比')
  const cells = () => table.one('tbody').all('tr').at(-1)!.all('td')
  assert.equal(cells()[5].textContent, '96.4%')
  assert.match(cells()[5].attributes.get('title')!, /18,008 ÷ 输入 18,683 ≈ 96.39%/)
  const hint = '其他操作 · JobPilot 工作台 · 共 1 次响应\n缓存输入 26,338 ÷ 输入 26,460 ≈ 99.54%\n直连 96.39%，工作台高 3.15 个百分点'
  assert.equal(cells()[14].textContent, '99.5%')
  assert.equal(cells()[14].attributes.get('title'), hint)
  assert.equal(cells()[14].attributes.get('aria-label'), hint)
  assert.equal(cells()[14].one('span').attributes.has('title'), false)
  await fire(table.one('button', '核心指标'))
  assert.equal(cells()[9].attributes.get('title'), hint)
})

test('以左侧为基准，仅右侧显示数值大小箭头，相等时隐藏', async t => {
  const current = { ...report, id: 'local-2', cases: [{ ...measured, platform: {
    ...passed, stages: [{ ...read, responses: 3, cached_input_tokens: 8 }],
  } }] }
  const before = { ...report, cases: [{ ...current.cases[0], platform: {
    ...passed, stages: [{ ...read, responses: 1, cached_input_tokens: 15 }],
  } }] }
  let reads = 0
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    if (path === '/api/tasks' || path === '/api/pilot/status') return Response.json([])
    assert.equal(options.method, 'GET')
    assert.equal(path, '/api/swe/history')
    reads++
    return Response.json({ reports: [current, before], skipped: 2 })
  })
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#swe'
    browser.dispatchEvent(new Event('hashchange'))
  })
  const { choose, selected } = recordPickers(page, fire)
  const arrows = () => panel(page, '阶段对比').one('tfoot').all('td').map(cell =>
    cell.all('svg')[0]?.attributes.get('aria-label') ?? '')
  assert.match(page.textContent, /另有 2 份记录未载入/)
  assert.deepEqual(arrows(), [
    ...Array(10).fill(''), '高于左侧 2', '', '', '低于左侧 10', '低于左侧 33.3%', '高于左侧 20', '', '',
  ])
  const direct = panel(page, '评测总览').one('tbody').all('tr')[0]
  assert.match(direct.one('th').textContent, /Codex 直连/)
  assert.equal(direct.all('span').filter(el => el.attributes.has('title')).length, 0)
  await choose('右侧', before.id)
  assert.deepEqual(arrows(), [
    ...Array(10).fill(''), '低于左侧 2', '', '', '高于左侧 10', '高于左侧 33.3%', '低于左侧 20', '', '',
  ])
  assert.deepEqual(selected(), [current.id, before.id])
  assert.equal(reads, 1)
  await fire(page.one('button', '刷新报告'))
  assert.deepEqual(selected(), [current.id, before.id])
  await choose('右侧', current.id)
  assert.deepEqual(selected(), [current.id, current.id])
  assert.equal(reads, 2)
})

test('存储不可写时仍可切换轮次，受阻或异常带部分计数时逐题结果不标比较箭头', async t => {
  const incomplete = { ...blocked, fixed: 0, retained: 0, elapsed_ms: 40, input_tokens: 4 }
  const current = { ...report, id: 'local-2', cases: [{ ...example, platform: incomplete }] }
  const before = { ...report, cases: [{ ...example, direct: { ...incomplete, status: 'error' } }] }
  t.mock.method(globalThis, 'fetch', async (path: string) => path === '/api/tasks'
    ? Response.json([]) : Response.json({ reports: [current, before], skipped: 0 }))
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#swe'
    browser.dispatchEvent(new Event('hashchange'))
  })
  const result = () => page.all('article').find(node => node.textContent.includes('JP-001'))!
  const markers = () => result().all('span').filter(el => el.attributes.has('title'))
  assert.equal(markers().length, 0)
  Object.assign(localStorage, { setItem() { throw new Error('禁止写入') } })
  const { choose, selected } = recordPickers(page, fire)
  await choose('左侧', before.id)
  await choose('右侧', before.id)
  assert.deepEqual(selected(), [before.id, before.id])
  assert.match(result().textContent, /执行异常.*已解决/)
  assert.match(page.textContent, /浏览器无法保存选择/)
  assert.equal(markers().length, 0)
})

const measuredAssist = {
  mode: 'gemma_code', policy: 'runtime',
  usage: {
    stages: [
      { stage: 'keywords', calls: 1, failures: 0, known_tokens: 23, usage_reports: 1, elapsed_ms: 10 },
      { stage: 'locate', calls: 1, failures: 1, known_tokens: 0, usage_reports: 0, elapsed_ms: 9 },
      { stage: 'filter', calls: 2, failures: 1, known_tokens: 40, usage_reports: 1, elapsed_ms: 20 },
    ],
    code_selected: 1, measured: 1, before_tokens: 100, after_tokens: 35, rereads: 1, reread_tokens: 15,
  },
} satisfies NonNullable<Outcome['gemma_assist']>

const comparison = {
  baseline_id: 'swe-default', role_match: 'different', replaced_tokens: 6543,
  baseline_read_tokens: 1000, current_read_tokens: 9040, net_tokens: -1497,
  baseline_total: 345396, current_total: 361151, savings_rate: -15755 / 345396,
} satisfies TokenComparison

test('独占定位对比只接受 JP-001 工作台运行时 Gemma 的完整字段和有效数值', () => {
  const valid = (data: unknown, patch = {}, id = 'JP-001') => validSnapshot({ report: { ...report,
    cases: [{ ...example, id, platform: { ...passed, gemma_assist: { ...measuredAssist, comparison: data, ...patch } } }],
  } })
  assert.ok(valid(comparison))
  assert.ok(valid('incomplete', { usage: null }))
  assert.ok(valid('no_baseline'))
  assert.ok(!valid(comparison, {}, 'JP-002'))
  assert.ok(!valid('incomplete', { mode: 'static', usage: null }))
  assert.ok(!valid(comparison, { policy: 'fixed' }))
  for (const invalid of [null, undefined, false, 'unknown', [], { baseline_id: 'swe-default' }]) {
    assert.ok(!valid(invalid))
  }
  for (const patch of [{ raw: '拒绝原文' }, { baseline_id: '非法' }, { role_match: 'maybe' },
    { replaced_tokens: -1 }, { baseline_read_tokens: 0.5 }, { current_read_tokens: true },
    { net_tokens: 1.5 }, { net_tokens: Number.MIN_SAFE_INTEGER - 1 }, { replaced_tokens: null },
    { current_total: Number.MAX_SAFE_INTEGER + 1 }, { current_total: null }, { baseline_total: 0 },
    { savings_rate: Infinity }, { savings_rate: NaN }, { savings_rate: '0.2' }]) {
    assert.ok(!valid({ ...comparison, ...patch }))
  }
})

test('独占定位只随右侧切换，搜索、搜读和整轮分别显示正负、零、计量缺失与基线状态', async t => {
  const record = (id: string, data: TokenComparison, usage = data === 'incomplete' ? null : measuredAssist.usage) => ({
    ...report, id, cases: [{ ...example, platform: { ...passed, gemma_assist: { ...measuredAssist, usage, comparison: data } } }],
  })
  const reports = [
    record('extra', comparison), report,
    record('saved', { ...comparison, role_match: 'same', current_read_tokens: 1000, net_tokens: 6543,
      baseline_total: 100, current_total: 90, savings_rate: 0.1 }),
    record('even', { ...comparison, role_match: 'unknown', replaced_tokens: 0, current_read_tokens: 1000,
      net_tokens: 0, current_total: 345396, savings_rate: 0 }),
    record('zero', { ...comparison, baseline_total: 0, savings_rate: null }),
    record('missing', { ...comparison, current_read_tokens: null, net_tokens: null, current_total: null, savings_rate: null }),
    record('partial', { ...comparison, replaced_tokens: null, net_tokens: null }),
    record('overflow', { ...comparison, replaced_tokens: Number.MAX_SAFE_INTEGER, current_read_tokens: 0, net_tokens: null }),
    record('unpaired', 'no_baseline'), record('incomplete', 'incomplete'),
  ]
  t.mock.method(globalThis, 'fetch', async (path: string) =>
    Response.json(path === '/api/tasks' ? [] : { reports, skipped: 0 }))
  const { page, browser, fire, refresh } = await mountMonitor(t, 'fixture')
  browser.location.hash = '#swe'
  await refresh()
  const { choose } = recordPickers(page, fire)
  const text = () => panel(page, 'Gemma 辅助').textContent
  const initial = text()
  assert.match(initial, /工具精简估算净节省 Token\s*50.*默认工作台基线\s*swe-default.*推理档位不同/)
  assert.match(initial, /搜索替代量 · 估算 Token6,543.*搜读净节省 · 估算 Token−1,497.*6,543 \+ 1,000 − 9,040/)
  assert.match(initial, /整轮 Codex 实测收益率−4\.6%.*345,396 → 361,151.*不能归因于 Gemma/)
  await choose('左侧', 'saved')
  assert.equal(text(), initial)
  await choose('右侧', 'saved')
  assert.match(text(), /净节省 · 估算 Token\+6,543.*实测收益率\+10\.0%/)
  assert.doesNotMatch(text(), /推理档位/)
  await choose('右侧', 'even')
  assert.match(text(), /推理档位未知.*搜索替代量 · 估算 Token0.*净节省 · 估算 Token0.*实测收益率0\.0%/)
  await choose('右侧', 'zero')
  assert.match(text(), /实测收益率—.*基线用量为零/)
  await choose('右侧', 'missing')
  assert.match(text(), /搜索替代量 · 估算 Token6,543.*净节省 · 估算 Token—.*搜读计量不完整.*345,396 → —.*整轮用量不完整/)
  await choose('右侧', 'partial')
  assert.match(text(), /搜索替代量 · 估算 Token—.*基线搜索返回计量不完整.*实测收益率−4\.6%/)
  await choose('右侧', 'overflow')
  assert.match(text(), /超出安全整数范围.*实测收益率−4\.6%/)
  await choose('右侧', 'unpaired')
  assert.match(text(), /未找到更早且匹配的默认工作台轮次/)
  await choose('右侧', 'incomplete')
  assert.match(text(), /无法确认 Gemma 已参与定位且 Codex 搜索为零.*缺少计量/)
  await choose('右侧', report.id)
  assert.doesNotMatch(text(), /独占定位|实测收益率|swe-default/)
})

test('辅助统计拒绝错误阶段、直连混入、无请求编号及不可核实的结果', () => {
  const withAssist = { ...passed, gemma_assist: measuredAssist }
  const valid = (platform: Outcome, direct: Outcome | null = null) =>
    validSnapshot({ report: { ...report, cases: [{ ...example, platform, direct }] } })
  assert.ok(valid(withAssist))
  assert.ok(!valid(passed, withAssist))
  assert.ok(!valid({ ...withAssist, request_id: null }))
  assert.ok(!valid({ ...passed, gemma_assist: { ...measuredAssist, mode: 'static' } }))
  assert.ok(!valid({ ...passed, gemma_assist: {
    ...measuredAssist, policy: 'fixed', usage: { ...measuredAssist.usage, skips: {} },
  } }))
  for (const patch of [{ rereads: 2 }, { code_selected: 2 }, { measured: 2 }, { before_tokens: 35 },
    { reread_tokens: -1 }, { stages: [] }, { raw: '拒绝正文' }, { skips: null }, { skips: [] },
    { skips: { search_short: 0 } }, { skips: { search_role: 0.5 } }, { skips: { file_exact: -1 } },
    { skips: { index_scope: Number.MAX_SAFE_INTEGER + 1 } }, { skips: { search_text: 1 } },
    { skips: { toString: 1 } }, { skips: { search_gap: '1' } }, { skips: {}, text: '拒绝正文' },
    { skips: { file_exact: Number.MAX_SAFE_INTEGER, search_role: 1 } }]) {
    const outcome = structuredClone(withAssist)
    Object.assign(outcome.gemma_assist.usage, patch)
    assert.equal(valid(outcome), false)
  }
  for (const patch of [{ calls: 0 }, { failures: 2 }, { stage: 'locate' }, { stage: 'other' },
    { elapsed_ms: NaN }, { usage_reports: 0 }, { known_tokens: 3.5 }]) {
    const outcome = structuredClone(withAssist)
    Object.assign(outcome.gemma_assist.usage.stages[0], patch)
    assert.equal(valid(outcome), false)
  }
})

const hit: RagEntry = {
  role: 'backend_developer', phase: 'task', outcome: 'hit', elapsed_ms: 15.5,
  lesson: 'K01', title: '示例知识', tokens: 80, adoption: 'used',
}
const miss: RagEntry = {
  role: 'frontend_developer', phase: 'repair', outcome: 'miss', elapsed_ms: 3,
  lesson: null, title: null, tokens: null, adoption: null,
}
const recorded: RagAssist = {
  status: 'recorded', version: 'a'.repeat(64),
  entries: [hit, miss, { ...miss, outcome: 'error' }, { ...hit, tokens: null, adoption: null }],
}
const off: RagAssist = { status: 'off', version: null, entries: [] }
const unavailable: RagAssist = { ...recorded, status: 'unavailable', entries: [] }

test('RAG 仅接受有请求的 JP 工作台，校验状态、版本、命中、送达和采纳关联', () => {
  function valid(rag_assist: unknown, changes: object = {}) {
    return validSnapshot({ report: { ...report, cases: [{
      ...example, platform: { ...passed, rag_assist }, ...changes,
    }] } })
  }
  for (const value of [off, unavailable, recorded, { ...recorded, entries: Array(64).fill(hit) }]) assert.ok(valid(value))
  assert.equal(valid(undefined, { direct: { ...passed, rag_assist: recorded } }), false)
  assert.equal(valid(undefined, { platform: { ...passed, request_id: null, rag_assist: recorded } }), false)
  assert.equal(valid(recorded, { id: 'OTHER-001' }), false)
  const learning = { ...passed, rag_learning: true }
  assert.ok(valid(undefined, { platform: { ...learning, request_id: null } }))
  assert.ok(valid(undefined, { platform: { ...learning, rag_assist: unavailable } }))
  assert.equal(valid(undefined, { direct: learning }), false)
  assert.equal(valid(undefined, { platform: learning, id: 'OTHER-001' }), false)
  assert.equal(valid(undefined, { platform: { ...learning, rag_assist: off } }), false)
  for (const rag_learning of [false, 0, null, 'yes']) {
    assert.equal(valid(undefined, { platform: { ...passed, rag_learning } }), false)
  }
  for (const value of [
    null, { ...recorded, status: 'off' }, { ...off, entries: [hit] }, { ...unavailable, entries: [miss] },
    { ...recorded, version: null }, { ...recorded, version: 'Z'.repeat(64) }, { ...recorded, entries: Array(65).fill(hit) },
    ...[
      { phase: 'test' }, { role: 'project_manager' }, { elapsed_ms: -1 }, { elapsed_ms: Infinity }, { elapsed_ms: 2 ** 53 },
      { outcome: 'miss' }, { outcome: 'error' }, { lesson: 'K1' }, { title: ' ' }, { title: '题'.repeat(81) },
      { tokens: null }, { tokens: 0 }, { tokens: 1.2 }, { tokens: 2 ** 53 }, { adoption: 'yes' }, { raw: '额外内容' },
    ].map(change => ({ ...recorded, entries: [{ ...hit, ...change }] })),
    { ...recorded, entries: [{ ...miss, adoption: 'unused' }] },
  ]) assert.equal(valid(value), false)
  assert.equal(ragTotals([{ ...hit, adoption: null, tokens: null }]).tokens, undefined)
  assert.equal(ragTotals([hit, { ...hit, tokens: Number.MAX_SAFE_INTEGER }]).tokens, undefined)
})

test('RAG 辅助按右侧轮次和逐题展示，保留未知计量并区分采纳反馈和整题验收', async t => {
  const record = (id: string, rag_assist?: RagAssist) => ({
    ...report, id, cases: [{ ...example, platform: { ...passed, rag_assist } }],
  })
  const other: RagAssist = { ...recorded, entries: [{ ...hit, adoption: 'unused' }, { ...hit, adoption: null }, hit] }
  const active = record('active', recorded)
  active.cases.push({ ...example, id: 'JP-002', platform: { ...failed, request_id: 'c'.repeat(32), rag_assist: other } })
  const mixed = record('mixed', recorded)
  mixed.cases.push({ ...example, id: 'JP-002', platform: { ...blocked, request_id: 'c'.repeat(32), rag_assist: unavailable } })
  mixed.cases.push({ ...example, id: 'JP-003', platform: { ...failed, request_id: 'd'.repeat(32), rag_assist: off } })
  const reports = [
    active, record('idle', { ...recorded, entries: [] }), record('missing'), record('off', off),
    record('unknown', unavailable), mixed,
  ]
  let reads = 0
  t.mock.method(globalThis, 'fetch', async (path: string) => {
    if (path !== '/api/swe/history') return Response.json([])
    reads++
    return Response.json({ reports, skipped: 0 })
  })
  const { page, browser, fire, refresh } = await mountMonitor(t, 'fixture')
  browser.location.hash = '#swe'
  await refresh()
  const { choose } = recordPickers(page, fire)
  const view = () => panel(page, 'RAG 辅助')
  const text = () => view().textContent
  const totals = () => view().one('tfoot').all('td').map(cell => cell.textContent)
  const anchor = page.one('button', 'RAG 辅助')
  await fire(anchor)
  assert.equal(anchor.attributes.get('aria-current'), 'location')
  assert.match(panel(page, '评测总览').textContent, /RAG 已开启.*不能单独归因/)
  assert.match(text(), /有计量 2 \/ 2 题.*明确采纳且整题通过　JP-001.*--rag/)
  assert.doesNotMatch(text(), /明确采纳且整题通过　JP-001、JP-002|示例知识/)
  assert.deepEqual(totals(), ['2 题', '7', '5', '4未确认 1', '2未知 1', '1', '83.5 ms', '320', '—'])
  await fire(view().one('button', 'JP-001'))
  assert.match(text(), /知识版本.*a{64}.*首次开发后端开发命中K01 · 示例知识已送达已采纳.*返修前端开发未命中.*检索失败.*未确认未知/)
  await fire(view().one('button', 'JP-002'))
  assert.match(text(), /已送达明确未用.*已送达未知/)
  await choose('左侧', 'missing')
  assert.match(text(), /示例知识/)
  await choose('右侧', 'idle')
  assert.match(text(), /未触发检索/)
  assert.deepEqual(totals(), ['1 题', '0', '0', '0', '0', '0', '0 ms', '0', '—'])
  await choose('右侧', 'unknown')
  assert.match(text(), /计量不可核实/)
  assert.doesNotMatch(text(), /本轮合计|示例知识|0 ms/)
  await choose('右侧', 'missing')
  assert.match(text(), /未记录 RAG 辅助或缺少归档/)
  await choose('右侧', 'off')
  assert.match(text(), /本轮未开启/)
  await choose('右侧', 'mixed')
  assert.match(panel(page, '评测总览').textContent, /部分题确认开启 RAG/)
  assert.match(text(), /有计量 1 \/ 3 题.*JP-002计量不可核实.*受阻.*JP-003未开启/)
  assert.deepEqual(totals(), ['1 题', '4', '2', '1未确认 1', '1', '1', '37 ms', '80', '—'])
  await choose('右侧', 'active')
  assert.doesNotMatch(text(), /示例知识/)
  assert.equal(reads, 1)
})

test('学习实验和冻结知识分组，切回普通轮次恢复原对照', async t => {
  const ordinary = { ...measured, platform: {
    ...measured.platform, rag_assist: recorded, gemma_assist: { ...measuredAssist, comparison },
  } }
  const learning = { ...measured, id: 'JP-005', platform: {
    ...measured.platform, rag_learning: true as const, request_id: 'f'.repeat(32),
    rag_assist: { ...recorded, entries: [{ ...hit, lesson: 'K11', title: '模拟通用排查' }] },
  } }
  const reports = [
    { ...report, id: 'experiment', cases: [ordinary, learning] },
    { ...report, id: 'baseline', cases: [ordinary] },
  ]
  assert.equal(pairedCases(reports[0].cases).length, 0)
  assert.equal(stageComparison(reports[0].cases).overall.comparable, false)
  t.mock.method(globalThis, 'fetch', async (path: string) =>
    Response.json(path === '/api/tasks' ? [] : { reports, skipped: 0 }))
  const { page, browser, fire, refresh } = await mountMonitor(t, 'fixture')
  browser.location.hash = '#swe'
  await refresh()
  const { choose } = recordPickers(page, fire)
  const rag = () => panel(page, 'RAG 辅助')
  const picker = page.all('select').find(el => el.attributes.get('aria-label') === '右侧评测记录')!
  assert.match(picker.attributes.get('title') ?? '', /RAG 学习实验/)
  assert.match(panel(page, '评测总览').textContent, /RAG 学习实验题号.*JP-005.*多种策略.*不与直连/)
  assert.doesNotMatch(panel(page, 'Gemma 辅助').textContent, /整轮 Codex 实测收益率/)
  assert.match(rag().textContent, /RAG 学习实验.*--rag --rag-learning.*复发.*分别核实/)
  assert.deepEqual(rag().one('tfoot').all('tr').map(el => el.one('th').textContent), ['学习实验小计', '普通组小计'])
  assert.deepEqual(rag().one('tfoot').all('tr').map(el => el.all('td')[1].textContent), ['1', '4'])
  await fire(rag().one('button', 'JP-005'))
  assert.match(rag().textContent, /K11 · 模拟通用排查/)
  await choose('右侧', 'baseline')
  assert.doesNotMatch(rag().textContent, /学习实验|K11/)
  assert.match(panel(page, 'Gemma 辅助').textContent, /整轮 Codex 实测收益率/)
  assert.match(panel(page, '逐题验收').textContent, /持平/)
})

test('Gemma 辅助跟随工作台，区分实测、补读、静态、缺测与零次调用', async t => {
  const record = (id: string, gemma_assist?: Outcome['gemma_assist']) => ({
    ...report, id, cases: [{ ...example, platform: { ...passed, gemma_assist } }],
  })
  const idle = structuredClone(measuredAssist)
  Object.assign(idle.usage, {
    code_selected: 0, measured: 0, before_tokens: 0, after_tokens: 0, rereads: 0, reread_tokens: 0,
    skips: { search_short: 2, file_exact: 1, index_reuse: 3, search_role: 1 },
  })
  for (const s of idle.usage.stages) Object.assign(s,
    { calls: 0, failures: 0, known_tokens: 0, usage_reports: 0, elapsed_ms: 0 })
  const reports = [
    record('active', measuredAssist), record('static', { mode: 'static', policy: 'fixed', usage: null }),
    record('missing'), record('unknown', { ...measuredAssist, usage: null }), record('idle', idle),
    record('extra', { ...measuredAssist, usage: { ...measuredAssist.usage, reread_tokens: 85, skips: {} } }),
    record('mixed', { ...measuredAssist, usage: { ...measuredAssist.usage, skips: { search_limit: 1 } } }),
  ]
  t.mock.method(globalThis, 'fetch', async (path: string) =>
    Response.json(path === '/api/tasks' ? [] : { reports, skipped: 0 }))
  const { page, browser, fire, refresh } = await mountMonitor(t, 'fixture')
  browser.location.hash = '#swe'
  await refresh()
  const { choose } = recordPickers(page, fire)
  const text = () => panel(page, 'Gemma 辅助').textContent
  assert.match(text(), /调用 4 次.*失败 2 次.*已知 Token 63.*估算净节省 Token\s*50/)
  assert.match(text(), /检索词扩展.*100 − 35 − 15.*代码定位.*0.0%.*— \/ 1.*搜索结果筛选.*50.0%/)
  assert.match(text(), /未记录跳过原因/)
  await choose('左侧', 'static')
  assert.match(text(), /已参与/)
  await choose('右侧', 'static')
  assert.match(text(), /估算净节省 Token\s*—.*静态检索 · 未启用/)
  assert.doesNotMatch(text(), /100 − 35/)
  await choose('右侧', 'missing')
  assert.match(text(), /缺少辅助归档/)
  await choose('右侧', 'unknown')
  assert.match(text(), /已启用 · 缺少计量/)
  await choose('右侧', 'idle')
  assert.match(text(), /调用 0 次.*已启用 · 未调用.*无法估算/)
  assert.match(text(), /点名定位.*精确符号 1 次.*全库预检.*复用快照 3 次.*搜索筛选.*角色不参与 1 次.*搜索段不足 2,400 字符 2 次/)
  await choose('右侧', 'extra')
  assert.match(text(), /估算净节省 Token\s*多用 20/)
  assert.match(text(), /无跳过记录/)
  assert.doesNotMatch(text(), /精确符号/)
  await choose('右侧', 'mixed')
  assert.match(text(), /调用 4 次.*已参与.*搜索筛选.*已用筛选额度 1 次/)
})

test('历史接口不可用时显示最新报告和明确提示', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => {
    if (path === '/api/tasks' || path === '/api/pilot/status') return Response.json([])
    if (path === '/api/swe/history') return Response.json({}, { status: 503 })
    return Response.json({ report })
  })
  const { page, browser } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#swe'
    browser.dispatchEvent(new Event('hashchange'))
  })
  assert.match(page.textContent, /历史记录读取失败，当前仅显示最新报告/)
  assert.match(page.textContent, /local-1/)
})

test('两侧候选按来源显示完整本地时间，独立选择后刷新与重新挂载均保留', async t => {
  const latest = { ...report, id: 'new-run', created: '2026-01-02T16:50:48Z', cases: [{ ...measured, direct: null }] }
  const old = { ...report, id: 'old-run', created: '2026-01-02T16:50:47Z', cases: [{ ...measured, direct: {
    ...passed, request_id: null, elapsed_ms: 200, input_tokens: 80, stages: [{ ...read, input_tokens: 80 }],
  }, platform: { ...measured.platform, request_id: 'b'.repeat(32) } }] }
  const other = { ...report, id: 'both', created: '2026-01-01T19:24:03Z', cases: [
    measured, { ...measured, id: 'JP-002', direct: null, platform: null },
  ] }
  const directOnly = { ...report, id: 'direct-only', cases: [{ ...measured, platform: null }] }
  const all = [latest, old, other, directOnly]
  let history: (typeof all)[number][] = all
  let reads = 0
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    if (path === '/api/tasks' || path === '/api/pilot/status') return Response.json([])
    assert.equal(options.method, 'GET')
    assert.equal(path, '/api/swe/history')
    reads++
    return Response.json({ reports: history, skipped: 0 })
  })
  const { page, browser, fire, refresh } = await mountMonitor(t, 'fixture')
  const records = new Map<string, string>()
  Object.assign(localStorage, {
    getItem: (key: string) => records.get(key) ?? null,
    setItem: (key: string, value: string) => records.set(key, value),
  })
  await act(async () => {
    browser.location.hash = '#swe'
    browser.dispatchEvent(new Event('hashchange'))
  })
  const { choose, selected } = recordPickers(page, fire)
  const grid = () => page.all('section').find(el => el.attributes.get('aria-label') === '逐题验收')!
  const canvas = page.all('section').filter(el => el.attributes.get('aria-label') === '评测对比')
  assert.equal(canvas.length, 1)
  assert.equal(canvas[0].all('select').length, 2)
  assert.deepEqual(canvas[0].all('section').map(el => el.attributes.get('aria-label')), [
    '评测总览', '阶段对比', 'Gemma 辅助', 'RAG 辅助', '工具对比', '角色对比', '逐题验收',
  ])
  const nav = canvas[0].one('nav')
  const targets = nav.all('button').filter(el => el.attributes.has('aria-controls'))
  assert.deepEqual(targets.map(el => el.attributes.get('aria-controls')), [
    'swe-overview', 'swe-stages', 'swe-assist', 'swe-rag', 'swe-tools', 'swe-roles', 'swe-cases',
  ])
  assert.equal(targets[0].attributes.get('aria-current'), 'location')
  assert.ok(nav.one('button', '统计口径'))
  const links = () => grid().all('a').map(link => link.attributes.get('href'))
  assert.deepEqual(selected(), [old.id, latest.id])
  assert.doesNotMatch(canvas[0].textContent, /历史记录|查看报告|设为左侧|设为右侧|双方均已判分|开发任务/)
  const [left, right] = canvas[0].all('select')
  const label = (item: (typeof all)[number]) =>
    new Date(item.created).toLocaleString('zh-CN', { hour12: false }) + ' · ' + item.id
  const partial = label(other) + ' · 已测 1/2'
  assert.deepEqual(left.all('option').map(option => option.textContent), [label(old), partial, label(directOnly)])
  assert.deepEqual(right.all('option').map(option => option.textContent), [label(latest), label(old), partial])
  assert.deepEqual(links(), ['#request=' + passed.request_id])
  assert.match(grid().textContent, /总 Token 100.*总 Token 50−50.0%/)
  assert.match(panel(page, '阶段对比').one('tfoot').textContent, /200 ms80.*100 ms30/)
  await choose('右侧', old.id)
  assert.deepEqual(selected(), [old.id, old.id])
  assert.doesNotMatch(canvas[0].textContent, /返回最新/)
  await choose('左侧', other.id)
  assert.deepEqual(selected(), [other.id, old.id])
  assert.match(grid().textContent, /JP-002.*此轮无同版本题目/)
  assert.doesNotMatch(page.textContent, /交换左右/)
  assert.deepEqual(links(), ['#request=' + 'b'.repeat(32)])
  await choose('左侧', old.id)
  await choose('右侧', other.id)
  assert.equal(reads, 1)
  const saved = grid().textContent
  assert.deepEqual(selected(), [old.id, other.id])
  assert.match(saved, /总 Token 100.*总 Token 50−50.0%/)
  assert.deepEqual(links(), ['#request=' + passed.request_id])
  history = [{ ...latest, id: 'newer' }, ...all]
  await fire(page.one('button', '刷新报告'))
  assert.deepEqual(selected(), [old.id, other.id])
  assert.equal(grid().textContent, saved)
  await refresh()
  assert.deepEqual(selected(), [old.id, other.id])
  assert.equal(grid().textContent, saved)
  history = [latest]
  await fire(page.one('button', '刷新报告'))
  assert.match(page.textContent, /已选记录暂不可用.*暂无Codex 直连评测记录/)
  assert.deepEqual(selected(), ['', latest.id])
  assert.doesNotMatch(page.textContent, /交换左右/)
  history = all
  await fire(page.one('button', '刷新报告'))
  assert.equal(grid().textContent, saved)
  assert.deepEqual(selected(), [old.id, other.id])
  await choose('右侧', latest.id)
  assert.deepEqual(selected(), [old.id, latest.id])
  await choose('左侧', directOnly.id)
  assert.deepEqual(selected(), [directOnly.id, latest.id])
})

test('只保留左右下拉，移除历史表、已判摘要和开发任务标题栏，保留汇总与逐题差值', async t => {
  const testCase = { ...example, direct: { ...example.direct, elapsed_ms: 200, input_tokens: 60 } }
  const both = { ...report, cases: [testCase, { ...testCase, id: 'JP-2' }] }
  t.mock.method(globalThis, 'fetch', async (path: string) => path === '/api/tasks'
    ? Response.json([]) : Response.json({ reports: [both], skipped: 0 }))
  const { page, browser } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#swe'
    browser.dispatchEvent(new Event('hashchange'))
  })
  const toolbar = page.all('div').find(el => el.attributes.get('class') === 'swe-toolbar')!
  assert.equal(toolbar.all('select').length, 2)
  assert.equal(toolbar.all('button').length, 0)
  assert.ok(page.one('button', '刷新报告'))
  assert.ok(!page.all('section').some(el => el.attributes.get('aria-label') === '历史记录'))
  assert.ok(!page.all('div').some(el => /swe-paired|swe-heading/.test(el.attributes.get('class') ?? '')))
  const grid = page.all('section').find(el => el.attributes.get('aria-label') === '逐题验收')!
  assert.equal(grid.all('h2').length, 0)
  assert.equal(grid.all('article').length, 2)
  const deltas = (node: typeof grid) => node.all('span').map(el => el.attributes.get('title'))
    .filter(title => title?.startsWith('右侧相对左侧'))
  const overview = panel(page, '评测总览')
  assert.deepEqual(overview.one('tbody').all('th').map(el => el.textContent), [
    'Codex 直连已解决 0 / 2', 'JobPilot 工作台已解决 2 / 2',
  ])
  assert.deepEqual(overview.one('thead').all('th').map(cell => cell.textContent), [
    '评测对象', '解决率', '总耗时', '总 Token', '未缓存输入', '缓存命中率', '模型调用', '模型响应', '工具调用',
  ])
  assert.deepEqual(overview.one('tbody').all('tr').map(row => row.all('td').map(cell => cell.textContent)), [
    ['0.0%', '400 ms', '160', '—', '—', '—', '—', '—'],
    ['100.0%', '200 ms', '100', '—', '—', '—', '—', '—'],
  ])
  assert.deepEqual(deltas(overview.one('tfoot')), ['右侧相对左侧 −200 ms', '右侧相对左侧 −60 Token'])
  for (const item of grid.all('article')) {
    assert.deepEqual(deltas(item), ['右侧相对左侧 −100 ms', '右侧相对左侧 −30 Token'])
  }
})
