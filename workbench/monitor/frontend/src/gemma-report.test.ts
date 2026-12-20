import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { act } from 'react'
import { isGemmaReport, type GemmaReport } from './gemma-report.ts'
import type { CompareDetail, CompareRun, Method } from './gemma-compare.ts'
import { assistHistory, type AssistGroup, type AssistRun } from './gemma-assist.ts'
import { evidenceRun } from './gemma-evidence-fixture.ts'
import { evidenceRates, type EvidenceRow } from './gemma-evidence.ts'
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
    (r: GemmaReport) => { Object.assign(r.runtime, { skips: { search_gap: 0 } }) },
    (r: GemmaReport) => { Object.assign(r.runtime, { skips: { raw: 1 } }) },
    (r: GemmaReport) => { Object.assign(r.runtime, { skips: null }) },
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

function threeWayReport() {
  const current = structuredClone(report)
  const [first, second] = current.offline.retrieval
  first.gemma.unknown_usage = 0
  first.codex = {
    ...score, model: 'gpt-5', effort: 'low', model_calls: 4, hits: 3, selected: 3,
    precision: 1, recall: 0.75, f1: 6 / 7, exact: 2, mean_ms: 4900, known_tokens: 1000,
  }
  second.static = { ...score, exact: 0 }
  second.codex = null
  return current
}

async function openComparison(t: TestContext, current: GemmaReport) {
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/gemma' ? current : []))
  const ui = await mountMonitor(t, 'fixture')
  ui.browser.location.hash = '#gemma'
  await ui.refresh()
  const panel = ui.page.all('main').find(m => m.attributes.get('class') === 'gemma')!
  const table = panel.all('table').find(node => node.attributes.get('aria-label') === '离线检索对照')!
  const values = (name: string) => table.all('tr').find(row => row.all('th')[0]?.textContent === name)!
    .all('td').map(cell => cell.textContent)
  const selectRun = async (column: number, id: string) => {
    const name = ['gemma-static', 'gemma-gemma', 'gemma-codex'][column]
    const select = table.all('select').find(el => el.attributes.get('id') === name)!
    select.value = id
    await ui.fire(select, 'change')
  }
  return {
    panel, table, values, fire: ui.fire,
    chooseAssist: async (id: string) => {
      const select = panel.all('select').find(el => el.attributes.get('aria-label') === '辅助测试集评测轮次')!
      select.value = id
      await ui.fire(select, 'change')
    },
    choose: (column: number, run: number) => selectRun(column, current.offline.retrieval[run].id),
    chooseEvidence: (index: number) => selectRun(1, current.offline.evidence![index].id),
    refresh: () => ui.fire(panel.one('button', '刷新报告')),
    selected: () => table.all('select').map(node => node.attributes.get('title')),
  }
}

function assistFixture(holdout = false): AssistRun {
  const fraction = (total: number) => ({ hits: total, total })
  const common = (n: number, cases: number) => ({
    precision: fraction(n), recall: fraction(n), f1: fraction(2 * n), exact: fraction(cases),
  })
  function group(key: AssistGroup['key'], cases: number, metrics: AssistGroup['metrics']): AssistGroup {
    return { key, cases, passed: cases, calls: cases, failures: 0, usage_reports: cases, known_tokens: cases * 100,
      elapsed_ms: cases * 20, metrics, ...(['A', 'B', 'D', 'E'].includes(key) ? { mrr: 1 } : {}) }
  }
  const n = holdout ? 4 : 26
  const links = (extras: number) => ({
    ...common(n, n), initial5: fraction(n), final5: fraction(n),
    primary: fraction(n), entered: fraction(extras), related: fraction(extras), lines: fraction(extras),
  })
  const targets = holdout ? 10 : 33
  const direct = holdout ? 0 : 6
  return {
    id: 'assist-' + (holdout ? 'd' : 'a').repeat(32), timestamp, head: 'b'.repeat(40), bank_sha256: 'a'.repeat(64),
    model: 'gemma4:12b', snapshot: 'c'.repeat(64), split: holdout ? 'holdout' : 'diagnostic',
    groups: [
      ...holdout ? [] : [group('A', 30, { ...common(26, 30), initial5: fraction(26), final5: fraction(26), empty: fraction(4) })],
      group('B', holdout ? 10 : 30, { ...common(targets, holdout ? 10 : 30), initial5: fraction(targets),
        final5: fraction(targets), ambiguous: fraction(holdout ? 0 : 2), lines: fraction(holdout ? 10 : 18) }),
      ...holdout ? [] : [group('C', 30, { ...common(40, 30), filtered: fraction(30),
        retained: fraction(40), chars: { hits: 1200, total: 3000 } })],
      group('D', n, { ...links(n - direct), caller: fraction(direct), test: fraction(direct) }),
      group('E', n, { ...links(n), planning: fraction(holdout ? 1 : 6), development: fraction(holdout ? 1 : 7),
        testing: fraction(holdout ? 1 : 6), review: fraction(holdout ? 1 : 7) }),
      group('F', holdout ? 2 : 18, { exact: fraction(holdout ? 2 : 18),
        supplement: fraction(holdout ? 2 : 14), empty: fraction(holdout ? 0 : 4) }),
    ],
  }
}

function comparisonFixture(suffix = 'a'): CompareRun {
  const { head, bank_sha256, snapshot, model, groups } = assistFixture()
  const details: CompareDetail[] = []
  const reserved = new Set('B18 B19 B20 B29 B30 B31 B32 B38 B39 B40 D15 D16 D17 D18 E09 E10 E11 E12 F07 F08'.split(' '))
  for (const { key } of groups) {
    const end = key === 'B' ? 40 : key === 'F' ? 20 : 30
    for (let i = 1; i <= end; i++) {
      const id = key + String(i).padStart(2, '0')
      if (!reserved.has(id)) details.push({ id, static: 'passed', gemma: 'passed', codex: id === 'B27' ? 'unconfirmed' : 'passed' })
    }
  }
  const fraction = (total: number) => ({ hits: total, total })
  function arm(method: Method) {
    return structuredClone(groups).map(g => {
      const attempted_items = g.cases
      if (g.key === 'B') {
        g.cases = g.passed = 29
        Object.assign(g.metrics, { precision: fraction(32), recall: fraction(32), f1: fraction(64),
          exact: fraction(29), initial5: fraction(32), final5: fraction(32), lines: fraction(17) })
      }
      if (g.key === 'F') Object.assign(g.metrics, { precision: fraction(16), recall: fraction(16), f1: fraction(32) })
      if (method === 'static') g.calls = g.usage_reports = g.known_tokens = 0
      if (method === 'codex' && 'ABD'.includes(g.key)) delete g.metrics.initial5
      return { ...g, attempted_items }
    })
  }
  return { id: 'compare-' + suffix.repeat(32), timestamp, head, snapshot, bank_sha256, split: 'diagnostic',
    gemma: model, codex: 'gpt-5', effort: 'low', excluded: ['B27'], details,
    methods: { static: arm('static'), gemma: arm('gemma'), codex: arm('codex') } }
}

test('三方归档只计共同确认项，拒绝明细错位、重复、漏报或用量口径异常', () => {
  const valid = (compare: CompareRun[]) => isGemmaReport({ ...report, offline: { ...report.offline, compare } }, 200)
  const run = comparisonFixture()
  assert.ok(valid([run]))
  assert.ok(!valid([run, run]))
  for (const change of [
    (r: CompareRun) => { r.details.reverse() },
    (r: CompareRun) => { r.details[0].gemma = 'wrong_primary' },
    (r: CompareRun) => { r.excluded = [] },
    (r: CompareRun) => { r.methods.gemma[1].attempted_items-- },
    (r: CompareRun) => { r.methods.static[1].calls++ },
    (r: CompareRun) => { r.methods.codex[1].metrics.recall.total++ },
  ]) {
    const invalid = structuredClone(run)
    change(invalid)
    assert.ok(!valid([invalid]))
  }
})

test('实测日志按归档微秒从早到晚混排，默认对齐最新对照，保留原数组和同刻顺序', async t => {
  const current = structuredClone(report)
  const older = comparisonFixture(), latest = comparisonFixture('b'), tied = comparisonFixture('c')
  older.timestamp = timestamp.replace('123456', '123454')
  const full = assistFixture(), held = assistFixture(true)
  full.timestamp = timestamp.replace('123456', '123455')
  held.timestamp = timestamp.replace('123456', '123457')
  current.offline.compare = [latest, older, tied]
  current.offline.assist = [held, full]
  const history = assistHistory(Object.freeze(current.offline.compare), Object.freeze(current.offline.assist))
  assert.deepEqual(history.all, [older, full, latest, tied, held])
  assert.equal(history.latest, latest)
  const { panel, refresh } = await openComparison(t, current)
  const logs = () => panel.all('table').find(el => el.attributes.get('aria-label') === '辅助测试集通用指标')!.all('select')
  const paired = [older.id, latest.id, tied.id]
  assert.deepEqual(logs().map(el => el.options.map(o => o.attributes.get('value'))),
    [paired, [older.id, full.id, latest.id, tied.id, held.id], paired])
  assert.deepEqual(logs().map(el => el.attributes.get('title')), Array(3).fill(latest.id))
  current.offline.compare = []
  current.offline.assist = [full, held]
  await refresh()
  assert.deepEqual(logs().map(el => el.attributes.get('title')), [undefined, held.id, undefined])
})

test('三列实测独立选轮，更新汇总、通用、专项、成本与逐题，保留旧卷和模拟隔离', async t => {
  const current = structuredClone(report)
  const run = comparisonFixture(), next = comparisonFixture('b')
  next.details[29].codex = 'wrong_primary'
  const a = next.methods.codex[0]
  a.passed--
  a.metrics.exact.hits--
  a.metrics.empty.hits--
  a.known_tokens++
  const other = comparisonFixture('c')
  other.snapshot = 'd'.repeat(64)
  current.offline.compare = [run, next, other]
  const held = assistFixture(true)
  current.offline.assist = [assistFixture(), held]
  const { panel, chooseAssist, fire, refresh } = await openComparison(t, current)
  const table = (label: string) => panel.all('table').find(el => el.attributes.get('aria-label') === label)!
  const general = () => table('辅助测试集通用指标')
  const cell = (index: number) => general().one('tbody').all('td')[index]
  const color = (index: number) => cell(index).all('span')[0].attributes.get('data-compare')
  const change = async (i: number, id: string) => {
    const el = general().all('select')[i]
    el.value = id
    await fire(el, 'change')
  }
  assert.deepEqual(general().all('select').map(el => el.attributes.get('title')), [run.id, run.id, run.id])
  const foot = panel.all('div').find(el => el.attributes.get('class') === 'ga-foot')!
  assert.match(foot.textContent, /B27 未确认.*计分 159 项.*计量 160 项/)
  assert.ok(!panel.all('div').some(el => el.attributes.get('class') === 'ga-note'))
  assert.match(table('逐题结果').textContent, /B27.*不计分.*未确认/)
  assert.match(table('辅助测试集性能与成本').textContent, /平均 .*20 ms/)
  assert.equal(cell(21).textContent, '—')
  assert.equal(color(8), 'equal')
  await change(2, next.id)
  assert.equal(color(8), 'higher')
  assert.equal(color(16), undefined)
  assert.match(table('辅助测试集专项指标').textContent, /75.0%3 \/ 4/)
  assert.match(table('辅助测试集性能与成本').textContent, /16,001 Token/)
  assert.match(table('逐题结果').textContent, /A30.*主定义集合不符/)
  assert.match(panel.textContent, /通过 158 \/ 159/)
  await change(0, other.id)
  assert.equal(color(0), undefined)
  assert.equal(color(8), 'higher')
  await chooseAssist(held.id)
  assert.equal(cell(8).textContent, '—')
  assert.equal(cell(24 + 8).textContent, '100.0%')
  assert.equal(color(24 + 8), undefined)
  await fire(panel.one('button', '模拟对照'))
  assert.doesNotMatch(panel.textContent, /B27|逐题核对/)
  await fire(panel.one('button', '本轮实测'))
  await refresh()
  assert.deepEqual(general().all('select').map(el => el.attributes.get('title')), [other.id, held.id, next.id])
  current.offline.compare = [run, next]
  await refresh()
  assert.match(panel.textContent, /静态检索轮次暂不可读/)
  assert.equal(cell(0).textContent, '—')
  await change(0, run.id)
  await chooseAssist(run.id)
  await fire(panel.one('button', '仅看通过率'))
  assert.equal(general().one('tbody').all('td').length, 18)
  const filter = panel.all('select').find(el => el.attributes.get('aria-label') === '筛选通过情况')!
  filter.value = 'gemma'
  await fire(filter, 'change')
  assert.equal(table('逐题结果').one('tbody').all('tr').length, 1)
  assert.match(table('逐题结果').textContent, /A30/)
})

test('辅助卷按组和分母核对归档，拒绝跨卷、重复及异常计量', () => {
  const valid = (assist: unknown) => isGemmaReport({ ...report, offline: { ...report.offline, assist } }, 200)
  const run = assistFixture()
  assert.ok(valid([run, assistFixture(true)]))
  for (const invalid of [null, [run, run], [{ ...run, split: 'holdout' }], [{ ...run, groups: run.groups.slice(1) }]]) {
    assert.equal(valid(invalid), false)
  }
  for (const change of [
    (g: AssistGroup[]) => { g.reverse() },
    (g: AssistGroup[]) => { g[0].mrr = 1.1 },
    (g: AssistGroup[]) => { g[1].metrics.initial5.total++ },
    (g: AssistGroup[]) => { g[2].failures = 31 },
    (g: AssistGroup[]) => { g[3].metrics.related.total++ },
    (g: AssistGroup[]) => { g[3].metrics.primary.hits-- },
    (g: AssistGroup[]) => { delete g[4].mrr },
    (g: AssistGroup[]) => { g[4].metrics.review.hits-- },
    (g: AssistGroup[]) => { g[5].metrics.empty.hits-- },
    (g: AssistGroup[]) => { delete g[5].metrics.exact },
  ]) {
    const invalid = structuredClone(run)
    change(invalid.groups)
    assert.equal(valid([invalid]), false)
  }
})

test('通用、专项与用量逐行标识测试集，切换和刷新不会串卷', async t => {
  const current = structuredClone(report)
  const full = assistFixture(), held = assistFixture(true)
  current.offline.assist = [full, held]
  const { panel, chooseAssist, refresh, fire } = await openComparison(t, current)
  const tables = () => panel.all('table').filter(el => el.attributes.get('aria-label')?.startsWith('辅助测试集'))
  assert.equal(tables().length, 3)
  await fire(panel.one('button', '全部展开'))
  await fire(panel.one('button', '展开各组'))
  for (const table of tables()) assert.match(table.textContent, /A 需求语义检索.*B 代码精准定位.*C 搜索结果精简.*D 关联代码选取.*E 多角色选材.*F 交接补全/)
  const general = tables()[0]
  assert.equal(general.all('select').length, 3)
  assert.equal(general.all('tbody')[0].all('td').length, 6 * 24)
  assert.equal(general.all('span').some(s => s.attributes.has('data-compare')), false)
  const cells = (i: number) => general.all('tbody')[0].all('tr')[i].all('td')
  assert.equal(cells(1)[9].all('span')[0].attributes.get('title'), '33 / 33')
  for (const i of [3, 4, 5]) {
    const n = full.groups[i].cases
    for (const j of [8, 12]) assert.equal(cells(i)[j].all('span')[0].attributes.get('title'), n + ' / ' + n)
  }
  const specialValues = (label: string) => tables()[1].all('tr').find(row =>
    row.all('th').some(th => th.textContent === label))!.all('td').map(td => td.textContent)
  assert.deepEqual(specialValues('回执字符缩减率'), ['—', '40.0%1,200 / 3,000', '—'])
  assert.match(tables()[2].textContent, /全卷合计.*16,000 Token.*缺报 0 次/)
  await chooseAssist(held.id)
  await refresh()
  assert.match(panel.textContent, /Gemma 辅助.*通过 20 \/ 20/)
  for (const table of tables()) assert.doesNotMatch(table.textContent, /需求语义检索|搜索结果精简/)
  assert.deepEqual(specialValues('歧义保留率'), ['—', '—', '—'])
  await fire(panel.one('button', '模拟对照'))
  current.offline.assist = [full]
  for (const hidden of [true, false]) await act(async () => {
    Object.assign(document, { hidden })
    document.dispatchEvent(new Event('visibilitychange'))
  })
  await fire(panel.one('button', '本轮实测'))
  assert.equal(tables().length, 0)
  assert.match(panel.textContent, /所选辅助测试集轮次暂不可读/)
  await chooseAssist(full.id)
  assert.match(panel.textContent, /Gemma 辅助.*通过 160 \/ 160/)
})

test('模拟日志隔离空实测，直连切轮重算同一指标，通用、专项与成本均无箭头', async t => {
  const { panel, fire } = await openComparison(t, structuredClone(report))
  assert.match(panel.textContent, /暂无可用的辅助测试集实测报告/)
  await fire(panel.one('button', '模拟对照'))
  assert.match(panel.textContent, /三列均为虚构数据/)
  const [general, special, cost] = panel.all('table')
  const logs = general.all('select')
  const cells = general.all('tbody')[0].all('td')
  const color = (i: number) => cells[i].all('span')[0].attributes.get('data-compare')
  assert.equal(color(0), 'lower')
  assert.equal(color(8), 'higher')
  assert.equal(color(16), undefined)
  assert.equal(color(24 + 8), 'lower')
  assert.equal(color(48 + 8 + 7), undefined)
  assert.equal(special.all('td')[1].all('span')[0].attributes.get('data-compare'), 'equal')
  assert.equal(cost.all('td')[0].all('span')[0].attributes.get('data-compare'), 'lower')
  const before = cost.textContent
  logs[2].value = '2'
  await fire(logs[2], 'change')
  assert.equal(color(8), 'lower')
  assert.equal(cells[8].textContent, '63.3%')
  assert.notEqual(cost.textContent, before)
  assert.equal(special.all('td')[1].all('span')[0].attributes.get('data-compare'), 'lower')
  await fire(general.all('button')[3])
  assert.match(special.textContent, /调用方命中率/)
  assert.doesNotMatch(panel.textContent, /↑|↓/)
  await fire(panel.one('button', '本轮实测'))
  assert.match(panel.textContent, /暂无可用的辅助测试集实测报告/)
  assert.doesNotMatch(panel.textContent, /模拟检索日志|三列均为虚构数据/)
})

test('专项严格核对题号、分卷、首个未通过阶段及调用用量', () => {
  const valid = (evidence: unknown) => isGemmaReport({ ...report, offline: { ...report.offline, evidence } }, 200)
  const run = evidenceRun('diagnostic')
  assert.ok(valid([run, evidenceRun('holdout')]))
  for (const invalid of [null, [run, run], [{ ...run, split: 'holdout' }], [{ ...run, dirty: null }],
    [{ ...run, snapshot: 'wrong' }], [{ ...run, rows: run.rows.slice(1) }], [{ ...run, rows: [...run.rows].reverse() }]]) {
    assert.equal(valid(invalid), false)
  }
  for (const patch of [{ id: 'A02' }, { role: 'user' }, { outcome: 'wrong_handoff', stage: 'handoff', calls: 1 },
    { outcome: 'wrong_related', stage: 'role' }, { calls: 3 }, { elapsed_ms: -1 }, { usage_reports: 0 },
    { usage_reports: 3 }, { extra: 'test' }, { outcome: 'model_error' }]) {
    const invalid = structuredClone(run)
    Object.assign(invalid.rows[0], patch)
    assert.equal(valid([invalid]), false, JSON.stringify(patch))
  }
})

test('专项独立展示实际分母、缺口及成本，只有专项也能打开，零分母留空', async t => {
  const current = structuredClone(report)
  current.offline.retrieval = []
  const run = evidenceRun('diagnostic')
  current.offline.evidence = [run]
  function set(id: string, stage: EvidenceRow['stage'], outcome: EvidenceRow['outcome'], calls: number) {
    Object.assign(run.rows.find(row => row.id === id)!, { stage, outcome, calls, usage_reports: 0, known_tokens: 0 })
  }
  set('A01', 'rank', 'pool_empty', 0)
  set('B01', 'rank', 'not_recalled', 0)
  set('B02', 'role', 'related_absent', 1)
  set('C01', 'role', 'wrong_related', 2)
  set('C02', 'role', 'model_error', 2)
  set('D01', 'excerpt', 'excerpt_missing', 2)
  set('E01', 'handoff', 'wrong_handoff', 1)
  set('F01', 'primary', 'wrong_primary', 1)
  assert.deepEqual(evidenceRates(run.rows).map(([, hits, count]) => [hits, count]),
    [[32, 40], [32, 33], [31, 32], [14, 15], [12, 14], [27, 28], [5, 6], [4, 5]])
  const { table, values, refresh } = await openComparison(t, current)
  assert.match(table.textContent, /诊断 40 题.*20 题盲测.*专项未测.*Gemma 辅助.*Codex 直连.*专项未测/)
  assert.deepEqual(values('整题通过率'), ['—', '32 / 40 80.0%', '—'])
  assert.deepEqual(values('完全正确 / 总题数'), ['—', '31 / 34', '—'])
  assert.deepEqual(values('完全正确率'), ['—', '91.2%', '—'])
  assert.deepEqual(values('调用 / 失败'), ['—', '68 / 1', '—'])
  assert.deepEqual(values('已知 Token / 缺报次数'), ['—', '640 / 9', '—'])
  assert.match(table.textContent, /A01 审查 · 候选池不可用.*C02 审查 · 角色选材 · 模型调用失败.*E01 审查 · 交接补选有误/)
  run.rows.filter(row => row.id.startsWith('F')).forEach(row => set(row.id, 'rank', 'pool_empty', 0))
  await refresh()
  assert.deepEqual(values('干扰排除命中率 · F'), ['—', '—', '—'])
})

test('新旧专项与普通检索共用表头，按时间倒序，同刻专项优先，切换不残留质量、成本或详情', async t => {
  const current = threeWayReport()
  const diagnostic = evidenceRun('diagnostic', true)
  const holdout = evidenceRun('holdout')
  holdout.timestamp = timestamp.replace('123456', '123455')
  holdout.head = 'f'.repeat(40)
  holdout.rows[0].outcome = 'excerpt_missing'
  current.offline.evidence = [holdout, diagnostic]
  const { selected, chooseEvidence, values, choose, panel, table } = await openComparison(t, current)
  assert.equal(panel.all('table').length, 2)
  assert.equal(table.one('thead').all('tr').length, 1)
  assert.deepEqual(selected(), [diagnostic.id])
  const sections = () => table.all('tbody').flatMap(group => group.all('th').slice(0, 1))
    .map(th => th.textContent.split(' · ')[0])
  assert.deepEqual(sections(), ['通用指标', '专项指标', '样本统计', '性能与成本'])
  const options = table.one('select').options.map(o => o.textContent)
  assert.deepEqual(options.map(s => s.split(' · ')[0]), ['诊断', '普通检索', '普通检索', '盲测'])
  assert.ok(options[0].includes(new Date(timestamp).toLocaleString('zh-CN', { hour12: false })))
  assert.match(options[1], /aaaaaaaaaa · 三方/)
  for (const label of ['精确率', '召回率', 'F1', '完全正确率', 'Recall@5', 'Rerank Recall@5', 'MRR']) {
    assert.deepEqual(values(label), ['—', '100.0%', '—'])
  }
  assert.match(panel.textContent, /排序样本 34 题.*全卷 40 题.*版本 cccccccc.*快照 eeeeeeeeee/)
  assert.deepEqual(values('命中 / 选出 / 应命中'), ['—', '34 / 34 / 34', '—'])
  assert.deepEqual(values('已知 Token / 缺报次数'), ['—', '800 / 0', '—'])
  assert.equal(table.all('i').length, 15)
  await chooseEvidence(0)
  assert.match(panel.textContent, /本轮盲测 20 题.*旧报告.*全卷 20 题.*A06 审查 · 未保留关键行.*版本 ffffffff/)
  assert.deepEqual(sections(), ['通用指标', '专项指标', '样本统计', '性能与成本'])
  assert.doesNotMatch(panel.textContent, /排序样本|版本 cccccccc/)
  for (const label of ['精确率', '召回率', 'F1', 'Recall@5', 'Rerank Recall@5', 'MRR']) {
    assert.deepEqual(values(label), ['—', '—', '—'])
  }
  assert.deepEqual(values('命中 / 选出 / 应命中'), ['—', '— / — / 18', '—'])
  assert.deepEqual(values('整题通过率'), ['—', '19 / 20 95.0%', '—'])
  assert.deepEqual(values('完全正确 / 总题数'), ['—', '18 / 18', '—'])
  assert.deepEqual(values('已知 Token / 缺报次数'), ['—', '400 / 0', '—'])
  await choose(1, 0)
  assert.deepEqual(selected(), Array(3).fill(runs[0].id))
  assert.match(panel.textContent, /普通检索 · 选材专项未测.*版本 aaaaaaaa/)
  assert.doesNotMatch(panel.textContent, /整题通过率|分组成绩|旧报告|快照 eeeeeeeeee|A06 审查/)
  assert.deepEqual(values('节省 Token 总数'), ['1,000（100.0%）', '877（87.7%）', '对照基准'])
  await choose(0, 1)
  await chooseEvidence(1)
  assert.deepEqual(selected(), [diagnostic.id])
  assert.deepEqual(values('每题平均耗时'), ['—', '10 ms', '—'])
  assert.deepEqual(values('节省 Token 总数'), ['—', '—', '—'])
  for (const label of ['每题平均耗时', '调用 / 失败', '已知 Token / 缺报次数']) table.one('th', label)
  await choose(1, 1)
  assert.deepEqual(selected(), [runs[1].id, runs[1].id, runs[0].id])
  assert.deepEqual(values('完全正确率'), ['0.0%', '75.0%', '50.0%'])
  assert.deepEqual(values('节省 Token 总数'), ['—', '—', '—'])
  assert.match(panel.textContent, /跨轮/)
  assert.ok(!table.all('td').some(cell => cell.attributes.get('class') === 'gemma-best'))
})

test('普通检索较新时默认三列同轮，切换专项后归档缺失不能被其他轮次覆盖', async t => {
  const current = threeWayReport()
  current.offline.retrieval[0].timestamp = timestamp.replace('123456', '123457')
  current.offline.evidence = [evidenceRun('diagnostic'), evidenceRun('holdout')]
  const { selected, chooseEvidence, values, refresh, panel, table } = await openComparison(t, current)
  assert.deepEqual(selected(), Array(3).fill(runs[0].id))
  await chooseEvidence(1)
  const id = current.offline.evidence[1].id
  current.offline.evidence.pop()
  await refresh()
  assert.match(panel.textContent, /所选专项轮次暂不可读/)
  assert.deepEqual(selected(), [id])
  assert.deepEqual(values('完全正确率'), ['—', '—', '—'])
  assert.doesNotMatch(table.textContent, /整题通过率/)
  current.offline.evidence = []
  current.offline.retrieval = []
  await refresh()
  assert.deepEqual(selected(), [id])
  current.offline.evidence.push(evidenceRun('diagnostic'))
  await refresh()
  assert.match(panel.textContent, /所选专项轮次暂不可读/)
  await chooseEvidence(0)
  assert.match(table.textContent, /本轮诊断 40 题/)
})

test('初排、辅助筛选和最终排序紧接完全正确率，列按原轮次独立切换', async t => {
  const current = threeWayReport()
  const first = current.offline.retrieval[0]
  Object.assign(first.static, { ranking_cases: 3, recall_at_5: 0.5, initial_replayed: true, mrr: 0.25 })
  Object.assign(first.gemma, { ranking_cases: 3, recall_at_5: 0.5, rerank_recall_at_5: 0, mrr: 0 })
  Object.assign(first.codex!, { ranking_cases: 3, mrr: 1 })
  const { panel, table, values, choose } = await openComparison(t, current)
  assert.deepEqual(table.all('tbody')[0].all('th').slice(-4).map(h => h.textContent),
    ['完全正确率', 'Recall@5', 'Rerank Recall@5', 'MRR'])
  assert.match(panel.textContent, /排序样本 3 题 · 初排复算/)
  assert.deepEqual(values('Recall@5'), ['50.0%', '50.0%', '—'])
  assert.deepEqual(values('Rerank Recall@5'), ['—', '0.0%', '—'])
  assert.deepEqual(values('MRR'), ['25.0%', '0.0%', '100.0%'])
  await choose(1, 1)
  assert.deepEqual(values('MRR'), ['25.0%', '—', '100.0%'])
  assert.deepEqual(values('Rerank Recall@5'), ['—', '—', '—'])
  await choose(0, 1)
  assert.doesNotMatch(panel.textContent, /排序样本 3 题 · 初排复算/)
  assert.deepEqual(values('Recall@5'), ['—', '—', '—'])
})

test('排序指标拒绝越界分值、无样本、来源与阶段矛盾', () => {
  for (const patch of [{ mrr: -1 }, { mrr: 1.1 }, { mrr: '1' }, { ranking_cases: 0 },
    { ranking_cases: 5 }, { ranking_cases: null, mrr: 0 }, { initial_replayed: true },
    { initial_replayed: 1 }, { rerank_recall_at_5: 1 }]) {
    const current = threeWayReport()
    Object.assign(current.offline.retrieval[0].static, { ranking_cases: 3 }, patch)
    assert.equal(isGemmaReport(current, 200), false, JSON.stringify(patch))
  }
})

test('同轮指标对比，切换未测轮次清除直连数据和差额', async t => {
  const { panel, table, values, choose, selected } = await openComparison(t, threeWayReport())
  assert.equal(table.all('select').length, 3)
  assert.doesNotMatch(panel.textContent, /同轮联动/)
  assert.deepEqual(selected(), Array(3).fill(runs[0].id))
  assert.equal(new Set(table.all('select')[0].options.map(option => option.textContent)).size, 2)
  assert.deepEqual(table.all('tbody').map(group => group.all('th')[0].textContent), ['通用指标 · 检索质量', '样本统计', '性能与成本'])
  assert.match(table.textContent, /静态检索.*Gemma 辅助.*Codex 直连.*gpt-5.*low/)
  assert.match(panel.textContent, /每题独立启动一次会话.*CLI 启动.*含缓存/)
  assert.deepEqual(values('精确率'), ['50.0%', '50.0%', '100.0%'])
  assert.deepEqual(values('召回率'), ['50.0%', '50.0%', '75.0%'])
  assert.deepEqual(values('F1'), ['50.0%', '50.0%', '85.7%'])
  assert.deepEqual(values('完全正确率'), ['25.0%', '75.0%', '50.0%'])
  assert.deepEqual(values('命中 / 选出 / 应命中'), ['2 / 4 / 4', '2 / 4 / 4', '3 / 3 / 4'])
  assert.deepEqual(values('完全正确 / 总题数'), ['1 / 4', '3 / 4', '2 / 4'])
  assert.deepEqual(values('每题平均耗时'), ['40 ms', '40 ms', '4.90 s'])
  assert.deepEqual(values('调用 / 失败'), ['0 / 0', '2 / 1', '4 / 0'])
  assert.deepEqual(values('已知 Token / 缺报次数'), ['0 / 0', '123 / 0', '1,000 / 0'])
  assert.deepEqual(values('节省 Token 总数'), ['1,000（100.0%）', '877（87.7%）', '对照基准'])
  await choose(2, 1)
  assert.deepEqual(selected(), [runs[0].id, runs[0].id, runs[1].id])
  assert.match(table.textContent, /gemma4:12b.*本轮未测/)
  assert.doesNotMatch(table.textContent, /gpt-5|1,000|877/)
  assert.deepEqual(values('完全正确率'), ['25.0%', '75.0%', '—'])
  assert.deepEqual(values('节省 Token 总数'), ['—', '—', '—'])
})

test('各列独立锁定轮次，新增和缺失归档不替换选择，回到同轮恢复标优与节省量', async t => {
  const current = threeWayReport()
  const [first, second] = current.offline.retrieval
  Object.assign(second, { head: first.head, bank_sha256: first.bank_sha256, dirty: first.dirty })
  second.gemma.exact = 2
  const { panel, table, values, choose, refresh, selected } = await openComparison(t, current)
  const best = () => table.all('td').filter(cell => cell.attributes.get('class')?.includes('gemma-best'))
  assert.ok(best().length)
  await choose(1, 1)
  assert.deepEqual(selected(), [first.id, second.id, first.id])
  assert.match(panel.textContent, /跨轮/)
  assert.equal(best().length, 0)
  assert.deepEqual(values('完全正确率'), ['25.0%', '50.0%', '50.0%'])
  assert.deepEqual(values('节省 Token 总数').slice(0, 2), ['—', '—'])
  const latest = { ...second, id: 'retrieval-' + 'c'.repeat(32) }
  current.offline.retrieval.unshift(latest)
  await refresh()
  assert.deepEqual(selected(), [first.id, second.id, first.id])
  assert.deepEqual(values('完全正确率'), ['25.0%', '50.0%', '50.0%'])
  current.offline.retrieval.pop()
  await refresh()
  assert.match(panel.textContent, /暂不可读/)
  assert.equal(best().length, 0)
  assert.deepEqual(values('节省 Token 总数').slice(0, 2), ['—', '—'])
  await choose(0, 0)
  assert.deepEqual(selected(), [latest.id, second.id, first.id])
  assert.deepEqual(values('完全正确率'), ['0.0%', '—', '50.0%'])
  assert.match(panel.textContent, /暂不可读/)
  current.offline.retrieval.push(second)
  await refresh()
  assert.deepEqual(selected(), [latest.id, second.id, first.id])
  assert.match(table.textContent, /gemma4:4b/)
  await choose(1, 1)
  assert.deepEqual(selected(), [latest.id, first.id, first.id])
  assert.deepEqual(values('节省 Token 总数'), ['—', '—', '—'])
  await choose(0, 1)
  assert.deepEqual(selected(), [first.id, first.id, first.id])
  assert.ok(best().length)
  assert.doesNotMatch(panel.textContent, /暂不可读|跨轮/)
  assert.deepEqual(values('节省 Token 总数'), ['1,000（100.0%）', '877（87.7%）', '对照基准'])
})

test('区分部分缺报、全部缺报、额外消耗及零基准，不把缺报当成零用量', async t => {
  const current = threeWayReport()
  const { gemma, codex } = current.offline.retrieval[0]
  assert.ok(codex)
  gemma.unknown_usage = 1
  const { values, refresh } = await openComparison(t, current)
  const saved = () => values('节省 Token 总数').slice(0, 2)
  assert.deepEqual(values('已知 Token / 缺报次数'), ['0 / 0', '123 / 1', '1,000 / 0'])
  assert.deepEqual(saved(), ['1,000（100.0%）', '—'])
  gemma.unknown_usage = 0
  codex.unknown_usage = 1
  await refresh()
  assert.deepEqual(saved(), ['—', '—'])
  Object.assign(codex, { hits: 0, selected: 0, precision: null, recall: 0, f1: 0, exact: 0, known_tokens: 0, unknown_usage: 4 })
  await refresh()
  assert.equal(values('精确率')[2], '—')
  assert.equal(values('召回率')[2], '0.0%')
  assert.equal(values('已知 Token / 缺报次数')[2], '— / 4')
  assert.deepEqual(saved(), ['—', '—'])
  codex.unknown_usage = 0
  await refresh()
  assert.deepEqual(saved(), ['0', '多用 123'])
  codex.known_tokens = 100
  await refresh()
  assert.deepEqual(saved(), ['100（100.0%）', '多用 23（23.0%）'])
  gemma.known_tokens = 100
  await refresh()
  assert.equal(saved()[1], '0（0.0%）')
})

test('Gemma 页仅显示两项离线报告，刷新保留选择，离开时取消旧读取，不加载 GP', async t => {
  const current = structuredClone(report)
  current.runtime.skipped = 3
  current.runtime.skips = { search_empty: 5, search_gap: 2 }
  let result: unknown = current
  const signals: AbortSignal[] = []
  const paths: string[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    paths.push(path)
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
  const panel = page.all('main').find(m => m.attributes.get('class') === 'gemma')!
  assert.deepEqual(panel.all('h2').map(h => h.textContent), ['离线检索对照', '离线工具筛选实验'])
  assert.equal(panel.all('table').length, 2)
  assert.ok(!panel.all('div').some(node => node.attributes.get('class') === 'notice'))
  assert.doesNotMatch(panel.textContent, /无效日志|GP 报告|最近检索事件|搜索结果筛选与重查|运行监测/)
  assert.match(panel.textContent, /多用 15（15.0%）/)
  const select = panel.all('select')[1]
  select.value = runs[1].id
  await ui.fire(select, 'change')
  assert.match(panel.textContent, /gemma4:4b/)
  result = {}
  await ui.fire(panel.one('button', '刷新报告'))
  assert.match(panel.textContent, /Gemma 报告读取失败.*保留上次/)
  result = current
  await ui.fire(panel.one('button', '刷新报告'))
  assert.doesNotMatch(panel.textContent, /Gemma 报告读取失败/)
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
  assert.ok(!paths.some(path => path.startsWith('/api/swe')))
})

test('离线报告缺失、受限或损坏保留提示，不再混入运行日志', async t => {
  const empty = structuredClone(report)
  Object.assign(empty.offline, { retrieval: [], delivery: [], skipped: 2, limited: true })
  empty.runtime.skipped = 3
  t.mock.method(globalThis, 'fetch', async (path: string) => Response.json(path === '/api/gemma' ? empty : []))
  const ui = await mountMonitor(t, 'fixture')
  ui.browser.location.hash = '#gemma'
  await ui.refresh()
  assert.match(ui.page.textContent, /暂.*同题对照报告/)
  assert.match(ui.page.textContent, /离线报告数量受限.*已跳过 2 份离线报告/)
  assert.doesNotMatch(ui.page.textContent, /无效日志|暂无检索事件/)
  empty.offline.unavailable = true
  await ui.fire(ui.page.one('button', '刷新报告'))
  assert.match(ui.page.textContent, /无法读取离线检索报告/)
  assert.match(ui.page.textContent, /无法读取离线工具筛选报告/)
})
