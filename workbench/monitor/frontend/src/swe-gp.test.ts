import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import { compareCases, resolvePicks } from './swe-comparison.ts'
import { type GpData, type GpPhase, gpTotals } from './swe-gp.ts'
import { type Outcome, type SweReport, pairedCases, validSnapshot } from './swe-report.ts'

const stage: GpPhase = {
  role: 'project_manager', phase: 'document', tools: 2, responses: 1, elapsed_ms: 31.5,
  input_tokens: 40, output_tokens: 10, cached_input_tokens: null,
}
const data: GpData = {
  model: 'gemma4:12b', assisted: true, repair_rounds: 0,
  phases: [stage, { ...stage, phase: 'breakdown', input_tokens: 60, responses: 2 }],
  diagnostics: { developer_padding_fixes: 1, tester_padding_fixes: 0, review_duplicate: false },
  actions: [{ name: 'run_tests', calls: 4, failed: 1, elapsed_ms: 11.5 }],
}
const outcome: Outcome = {
  status: 'resolved', fixed: 1, retained: 3, elapsed_ms: 70, input_tokens: 100, output_tokens: 20,
  reason: '离线通过', request_id: 'a'.repeat(32),
}
const item = {
  id: 'GP-002', title: '测试声明', requirement: '模拟需求', base: 'a'.repeat(40), reference: 'b'.repeat(64),
  materials: 'c'.repeat(64), red: 1, green: 3, platform: { ...outcome, gp: data }, direct: null,
}
const report: SweReport = {
  version: 1, id: 'swe-gp-002-sample', created: '2026-01-01T00:00:00Z', model: 'gemma4:12b', cases: [item],
}
const direct: SweReport = {
  ...report, id: 'swe-gp-002-before', model: 'remote', cases: [{
    ...item, platform: null, direct: { ...outcome, elapsed_ms: 200, request_id: null,
      gp: { model: 'remote', assisted: false, phases: [] } },
  }],
}
const jp: SweReport = {
  ...report, id: 'swe-basic', model: 'local', cases: [{
    ...item, id: 'JP-001', platform: outcome, direct: outcome, reference: 'd'.repeat(40), materials: undefined,
  }],
}

test('GP 角色、用量、工具和辅助标识与回执对齐，缺失保持未知', () => {
  const check = (patch: object) => validSnapshot({ report: { ...report, cases: [
    { ...item, platform: { ...outcome, gp: { ...data, ...patch } } },
  ] } })
  assert.ok(validSnapshot({ report }) && validSnapshot({ report: direct }))
  assert.equal(validSnapshot({ report: { ...report, cases: [{ ...item, platform: {
    ...item.platform, rag_learning: true,
  } }] } }), false)
  assert.equal(validSnapshot({ report: { ...report, cases: [{ ...item, platform: {
    ...item.platform, rag_assist: { status: 'off', version: null, entries: [] },
  } }] } }), false)
  assert.ok(check({ phases: [], actions: null }))
  for (const patch of [
    { phases: [stage] }, { phases: [stage, { ...data.phases[1], phase: 'direct' }] },
    { phases: [stage, { ...data.phases[1], cached_input_tokens: 61 }] },
    { phases: [stage, { ...data.phases[1], elapsed_ms: 42 }] },
    { assisted: false }, { diagnostics: { review_limit: '正确' } },
    ...[{ failed: 5 }, { calls: 3 }, { name: 'other' }, { elapsed_ms: -2 }]
      .map(change => ({ actions: [{ ...data.actions![0], ...change }] })),
  ]) assert.equal(check(patch), false)
  assert.equal(gpTotals(data.phases).cached, null)
  assert.equal(gpTotals([{ ...stage, tools: null }]).tools, null)
  for (const id of ['swe-basic', 'swe-gp-002-', 'swe-gp-001-old', 'swe-gp-003-sample']) {
    assert.equal(validSnapshot({ report: { ...report, id } }), false)
  }
  assert.equal(validSnapshot({ report: { ...jp, id: 'swe-gp-003-other' } }), false)
})

test('GP 仅同材料同版本已判且未辅助时配对，允许单侧与保留手选结果', () => {
  const standard = { ...report, cases: [{ ...item, platform: { ...outcome, gp: { ...data, assisted: false, diagnostics: null } } }] }
  assert.deepEqual(resolvePicks([report, direct], null), { left: '', right: report.id })
  assert.deepEqual(resolvePicks([standard, direct], null), { left: direct.id, right: report.id })
  assert.deepEqual(resolvePicks([standard, direct], { left: '', right: report.id }), { left: '', right: report.id })
  assert.equal(pairedCases(compareCases(direct, standard)).length, 1)
  assert.equal(pairedCases(compareCases(direct, report)).length, 0)
  assert.equal(compareCases(direct, { ...standard, cases: [{ ...standard.cases[0], materials: 'f'.repeat(64) }] }).length, 2)
})

test('从保存的 JP 选择切到最新 Gemma，六面板都可读且辅助轮次无差异箭头', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => path === '/api/tasks'
    ? Response.json([]) : Response.json({ reports: [report, direct, jp], skipped: 0 }))
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  let saved = JSON.stringify({ left: jp.id, right: jp.id })
  Object.assign(localStorage, { getItem: () => saved, setItem: (_: string, v: string) => { saved = v } })
  await act(async () => {
    browser.location.hash = '#swe'
    browser.dispatchEvent(new Event('hashchange'))
  })
  const panel = (label: string) => page.all('section').find(el => el.attributes.get('aria-label') === label)!
  assert.match(panel('逐题验收').textContent, /JP-001/)
  await fire(page.one('button', '最新 Gemma'))
  assert.deepEqual(JSON.parse(saved), { left: '', right: report.id })
  const overview = panel('评测总览')
  assert.match(overview.textContent, /gemma4:12b.*辅助评测.*开发 1 条.*测试 0 条.*边界重复且漏测 错误/)
  assert.deepEqual(overview.one('tbody').all('td').map(c => c.textContent), ['100.0%', '70 ms', '120', '—', '—', '2', '3', '4'])
  assert.match(panel('阶段对比').textContent, /需求梳理.*任务拆分/)
  assert.match(panel('Gemma 辅助').textContent, /GP 轮次单独统计主模型和规则辅助/)
  assert.match(panel('RAG 辅助').textContent, /GP 专用轮次不参与/)
  assert.match(panel('工具对比').textContent, /执行测试4111.5 ms/)
  assert.match(panel('角色对比').textContent, /项目经理23463 ms/)
  assert.equal(panel('逐题验收').one('a').attributes.get('href'), '#request=' + outcome.request_id)
  const left = page.all('select').find(field => field.attributes.get('aria-label') === '左侧评测记录')!
  left.value = direct.id
  await fire(left, 'change')
  assert.doesNotMatch(panel('逐题验收').textContent, /%|持平/)
  assert.match(panel('评测总览').textContent, /仅展示各侧结果/)
})
