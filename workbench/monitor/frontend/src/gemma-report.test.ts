import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'
import { isGemmaReport, type GemmaReport } from './gemma-report.ts'
import { mountMonitor } from './monitor-test-page.ts'

const timestamp = '2026-02-01T01:02:03.123456+00:00'
const id = 'fixture-12345678901234567890'
const score = {
  cases: 4, required: 4, hits: 2, selected: 4, exact: 1, model_calls: 0, model_failures: 0,
  unknown_usage: 0, known_tokens: 0, mean_ms: 40, precision: 0.5, recall: 0.5, f1: 0.5,
}
const runs = ['a', 'b'].map((key, i) => ({
  id: 'retrieval-' + key.repeat(32), timestamp, head: key.repeat(40), bank_sha256: key.repeat(64),
  model: i ? 'gemma4:4b' : 'gemma4:12b', dirty: i ? null : false, static: score,
  gemma: { ...score, model_calls: 2, model_failures: 1, known_tokens: 123, unknown_usage: 1, exact: 3 },
}))
const report: GemmaReport = {
  generated_at: timestamp, enabled: true, model: null,
  offline: {
    retrieval: runs, skipped: 0, limited: false, unavailable: false,
    delivery: [{
      id: 'search-delivery-' + 'e'.repeat(32), timestamp, cases: 2, filtered: 1, retained: 2,
      before_tokens: 100, after_tokens: 80, reread_tokens: 35, known_tokens: 0, usage_reports: 0,
      mean_ms: 300, p95_ms: 400,
    }],
  },
  runtime: {
    requests: 5, participated: 2, skipped: 0, legacy_selected: 1, legacy_failed: 0, legacy_empty: 0,
    static_events: 0, gemma_requests: 0, selected: 5, kept: 2, failed: 1, unavailable: 2, measured: 2,
    before_tokens: 800, after_tokens: 500, rereads: 1, reread_tokens: 200,
    stages: [
      { stage: 'keywords', calls: 2, failures: 1, known_tokens: 230, usage_reports: 1, mean_ms: 120, p95_ms: 200 },
      { stage: 'locate', calls: 0, failures: 0, known_tokens: 0, usage_reports: 0, mean_ms: null, p95_ms: null },
      { stage: 'filter', calls: 0, failures: 0, known_tokens: 0, usage_reports: 0, mean_ms: null, p95_ms: null },
    ],
    recent: [{ timestamp, request_id: id, event: 'retrieval.keywords', message: '检索词扩展',
      role: 'backend_developer', elapsed_ms: 200, tokens: null }],
  },
}

test('拒绝损坏的指标、乱序阶段、越界请求链接和重复轮次', () => {
  assert.ok(isGemmaReport(report, 200))
  assert.equal(isGemmaReport(report, 202), false)
  for (const corrupt of [
    (r: GemmaReport) => { r.runtime.stages.reverse() },
    (r: GemmaReport) => { r.runtime.stages[0].usage_reports = 3 },
    (r: GemmaReport) => { r.runtime.stages[0].mean_ms = NaN },
    (r: GemmaReport) => { r.runtime.recent[0].request_id = 'x&request=y' },
    (r: GemmaReport) => { r.runtime.recent[0].tokens = -1 },
    (r: GemmaReport) => { r.runtime.participated = 6 },
    (r: GemmaReport) => { r.runtime.rereads = 3 },
    (r: GemmaReport) => { r.offline.retrieval[0].static.f1 = 0.1 },
    (r: GemmaReport) => { r.offline.retrieval[0].static.cases = 5 },
    (r: GemmaReport) => { r.offline.delivery[0].retained = 4 },
    (r: GemmaReport) => { r.offline.retrieval.push(runs[0]) },
  ]) {
    const invalid = structuredClone(report)
    corrupt(invalid)
    assert.equal(isGemmaReport(invalid, 200), false, String(corrupt))
  }
})

test('Codex 直连仅接受同题、每题一次、低档位且计量有效的对照，兼容缺失和空值', () => {
  const direct = { ...score, model: 'gpt-5', effort: 'low', model_calls: 4 }
  const valid = (codex: unknown) => isGemmaReport({
    ...report, offline: { ...report.offline, retrieval: [{ ...runs[0], codex }, runs[1]] },
  }, 200)
  assert.ok(valid(null))
  assert.ok(valid(direct))
  for (const invalid of [
    { model: ' ' }, { effort: 'high' }, { cases: 5, model_calls: 5 }, { model_calls: 3 }, { model_failures: 1 },
    { required: 6, recall: 2 / 6, f1: 4 / 10 }, { unknown_usage: 4, known_tokens: 1 }, { f1: 0.1 },
  ]) assert.equal(valid({ ...direct, ...invalid }), false, JSON.stringify(invalid))
})

test('同题双表均显示 Codex 直连，差值仍按 Gemma 对静态，切换旧轮后无残留', async t => {
  const current = structuredClone(report)
  current.offline.retrieval[0].codex = {
    ...score, model: 'gpt-5', effort: 'low', model_calls: 4, hits: 3, selected: 3,
    precision: 1, recall: 0.75, f1: 6 / 7, exact: 2, mean_ms: 4900, known_tokens: 23456, unknown_usage: 1,
  }
  current.offline.retrieval[1].codex = null
  current.offline.retrieval.push({
    ...runs[0], id: 'retrieval-' + 'c'.repeat(32),
    codex: { ...current.offline.retrieval[0].codex, hits: 0, selected: 0, precision: null, recall: 0, f1: 0,
      exact: 0, known_tokens: 0, unknown_usage: 4 },
  })
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/gemma' ? current : []))
  const ui = await mountMonitor(t, 'fixture')
  ui.browser.location.hash = '#gemma'
  await ui.refresh()
  const panel = ui.page.all('main').find(m => m.attributes.get('class') === 'gemma')!
  const [quality, usage] = panel.all('table')
  const column = (table: typeof quality) => table.one('tbody').all('tr').map(row => row.all('td')[2].textContent)
  assert.match(ui.page.textContent, /Codex 直连 · gpt-5 · low/)
  assert.match(ui.page.textContent, /每题独立启动一次会话.*CLI 启动.*含缓存/)
  for (const table of [quality, usage]) assert.equal(table.all('th')[3].textContent, 'Codex 直连')
  assert.deepEqual(column(quality), ['100.0%', '75.0%', '85.7%', '50.0%'])
  assert.deepEqual(column(usage), ['3 / 3 / 4', '2 / 4', '4.90 s', '4 / 0', '23,456 / 1'])
  assert.equal(quality.one('tbody').all('tr')[3].all('td')[3].textContent, '+50.0')
  const select = panel.one('select')
  select.value = runs[1].id
  await ui.fire(select, 'change')
  assert.match(ui.page.textContent, /Codex 直连未测/)
  assert.doesNotMatch(ui.page.textContent, /gpt-5|23,456/)
  assert.deepEqual(column(quality), Array(4).fill('未测'))
  assert.deepEqual(column(usage), Array(5).fill('未测'))
  select.value = current.offline.retrieval[2].id
  await ui.fire(select, 'change')
  assert.deepEqual(column(quality), ['—', '0.0%', '0.0%', '0.0%'])
  assert.equal(column(usage)[4], '— / 4')
})

test('Gemma 评测可直达，分开统计同题、归档和样例，手动刷新保留选择，离开时取消旧读取', async t => {
  let result: unknown = report
  const signals: AbortSignal[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    if (path !== '/api/gemma') return Response.json([])
    assert.equal(init.method, 'GET')
    signals.push(init.signal!)
    return Response.json(result)
  })
  const ui = await mountMonitor(t, 'previous')
  assert.equal(signals.length, 0)
  ui.browser.location.hash = '#gemma'
  await ui.refresh()
  const page = ui.page
  assert.equal(document.title, 'Gemma 评测 · JobPilot')
  assert.equal(page.one('a', 'Gemma 评测').attributes.get('aria-current'), 'page')
  assert.equal(page.one('a', 'GP 代码评测').attributes.get('href'), '#swe')
  assert.equal(page.one('a', '运行监测').attributes.get('href'), '#')
  assert.ok(page.all('a').some(a => a.attributes.get('href') === '#request=' + id && a.attributes.get('title') === id))
  const panel = page.all('main').find(m => m.attributes.get('class') === 'gemma')!
  assert.match(panel.textContent, /完全正确率25.0%75.0%未测\+50.0/)
  assert.match(panel.textContent, /Gemma 参与率40.0%/)
  assert.match(panel.textContent, /已知 Token230 缺报 1 次/)
  assert.match(panel.textContent, /故障回退率30.0%/)
  assert.match(panel.textContent, /节省 100（12.5%）/)
  assert.match(panel.textContent, /多用 15（15.0%）/)
  assert.match(panel.textContent, /GP 报告读取失败/)
  const select = panel.one('select')
  select.value = runs[1].id
  await ui.fire(select, 'change')
  assert.match(panel.textContent, /gemma4:4b/)
  result = {}
  await ui.fire(panel.one('button', '刷新报告'))
  assert.match(panel.textContent, /Gemma 报告读取失败.*保留上次/)
  result = report
  await ui.fire(panel.one('button', '刷新报告'))
  assert.doesNotMatch(panel.textContent, /Gemma 报告读取失败/)
  assert.match(panel.textContent, /GP 报告读取失败/)
  assert.match(panel.textContent, /gemma4:4b/)
  assert.equal(signals.length, 3)
  await act(async () => {
    Object.assign(document, { hidden: true })
    document.dispatchEvent(new Event('visibilitychange'))
  })
  assert.ok(signals[2].aborted)
  await act(async () => {
    Object.assign(document, { hidden: false })
    document.dispatchEvent(new Event('visibilitychange'))
  })
  assert.equal(signals.length, 4)
  assert.match(panel.textContent, /gemma4:4b/)
  await act(async () => {
    ui.browser.location.hash = '#request=' + id
    ui.browser.dispatchEvent(new Event('hashchange'))
  })
  assert.ok(signals[3].aborted)
  assert.equal(page.one('a', '运行监测').attributes.get('href'), '#request=' + id)
  await act(async () => {
    ui.browser.location.hash = '#gemma'
    ui.browser.dispatchEvent(new Event('hashchange'))
  })
  assert.equal(page.one('a', '运行监测').attributes.get('href'), '#request=' + id)
})

test('无参与标记、缺失报告与损坏记录均有提示，不用零代替比例', async t => {
  const empty = structuredClone(report)
  Object.assign(empty.offline, { retrieval: [], delivery: [], skipped: 2, limited: true })
  Object.assign(empty.runtime, { requests: 0, participated: 0, recent: [], skipped: 3 })
  Object.assign(empty.runtime.stages[0], { calls: 0, failures: 0, usage_reports: 0, known_tokens: 0, mean_ms: null, p95_ms: null })
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/gemma' ? empty : []))
  const ui = await mountMonitor(t, 'fixture')
  ui.browser.location.hash = '#gemma'
  await ui.refresh()
  assert.match(ui.page.textContent, /暂.*同题对照报告/)
  assert.match(ui.page.textContent, /无法计算参与率/)
  assert.match(ui.page.textContent, /已跳过 2 份离线报告。已跳过 3 条无效日志/)
  assert.match(ui.page.textContent, /暂无检索事件/)
  assert.doesNotMatch(ui.page.textContent, /Gemma 参与率0.0%/)
})

test('GP 按各侧明确型号筛选，保留辅助标记与缺失用量，独立于主接口', async t => {
  const outcome = {
    status: 'resolved', fixed: 2, retained: 3, elapsed_ms: 100, input_tokens: 80, output_tokens: null,
    reason: '模拟通过', request_id: 'a'.repeat(32), gp: { model: 'gemma4:12b', phases: [], assisted: true },
  }
  const item = {
    id: 'GP-002', title: '模拟任务', requirement: '模拟需求', base: 'a'.repeat(40), reference: 'b'.repeat(64),
    materials: 'c'.repeat(64), red: 2, green: 3, platform: outcome,
    direct: { ...outcome, request_id: null, gp: { model: 'other', phases: [], assisted: false } },
  }
  const gp = { version: 1, id: 'swe-gp-002-here', created: '2026-01-01T00:00:00Z', model: 'other', cases: [item] }
  t.mock.method(globalThis, 'fetch', async (path: string) =>
    Response.json(path === '/api/swe/history' ? { reports: [gp], skipped: 1 } : []))
  const ui = await mountMonitor(t, 'fixture')
  ui.browser.location.hash = '#gemma'
  await ui.refresh()
  assert.match(ui.page.textContent, /Gemma 报告读取失败/)
  assert.match(ui.page.textContent, /已跳过 1 份代码评测报告/)
  const table = ui.page.all('table').find(row => row.attributes.get('aria-label') === 'Gemma 代码评测历史')!
  assert.match(table.textContent, /GP-002gemma4:12b工作台 · 辅助评测已解决2 \/ 23 \/ 3100 ms80 \/ —/)
  assert.doesNotMatch(table.textContent, /other|直连/)
})
