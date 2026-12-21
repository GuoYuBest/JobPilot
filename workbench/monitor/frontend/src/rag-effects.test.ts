import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'
import { loadEffects, type Period } from './rag-effects.ts'
import { mountMonitor } from './monitor-test-page.ts'

const noQueries = {
  queries: 0, matched: 0, provided: 0, feedback: 0, adopted: 0, helpful: 0, unhelpful: 0,
  hit_rate: null, adoption_rate: null, latency_ms: null, timed: 0,
}
const missing = { value: null, n: 0 }
const noTasks = { tasks: 0, first_pass: missing, recurrence: missing, repairs: missing, elapsed_ms: missing, tokens: missing }
const noCalls = { calls: 0, reviewed: 0, corrected: 0, correction_rate: null }
const noGemma: Period['gemma'] = {
  unavailable: false, invalid: 0,
  rows: (['a', 'b', 'c', 'd', 'e', 'de', 'f', 'g', 'h', 'i', 'desktop_b'] as const).map(stage => ({
    stage, legacy: 0, skipped: 0, errors: 0, queries: 0, matched: 0, provided: 0, failed: 0, adopted: 0,
    feedback: 0, hit_rate: null, adoption_rate: null, with_hint: noCalls, without_hint: noCalls,
  })),
}
const expansion = {
  ...noGemma.rows[0], legacy: 1, skipped: 2, errors: 3, queries: 10, matched: 6, provided: 5, failed: 2,
  adopted: 2, feedback: 3, hit_rate: 0.6, adoption_rate: 2 / 3,
  with_hint: { calls: 5, reviewed: 2, corrected: 1, correction_rate: 0.2 },
  without_hint: { ...noCalls, calls: 4 },
}
const gemma = {
  unavailable: false, invalid: 1, rows: noGemma.rows.map(row => {
    if (row.stage === 'a') return expansion
    if (row.stage === 'h') return { ...expansion, stage: row.stage, adopted: 0, adoption_rate: 0 }
    if (row.stage === 'desktop_b') return {
      ...row, queries: 4, matched: 0, hit_rate: 0, without_hint: { calls: 4, reviewed: 1, corrected: 0, correction_rate: 0 },
    }
    return row
  }),
}
const empty: Period = {
  days: 7, desktop: noQueries, workbench: noQueries, total: noQueries,
  all: noTasks, provided: noTasks, not_provided: noTasks, unlinked: 0, gemma: noGemma,
}
const desktop = {
  queries: 5, matched: 4, provided: 4, feedback: 3, adopted: 2, helpful: 1, unhelpful: 1,
  hit_rate: 0.8, adoption_rate: 2 / 3, latency_ms: 100, timed: 2,
}
const workbench = { ...noQueries, queries: 5, matched: 3, provided: 2, hit_rate: 0.6, latency_ms: 0, timed: 2 }
const total = { ...desktop, queries: 10, matched: 7, provided: 6, hit_rate: 0.7, latency_ms: 50, timed: 4 }
const zero = { value: 0, n: 1 }
const one = { value: 1, n: 1 }
const provided = {
  tasks: 1, first_pass: one, recurrence: missing, repairs: zero,
  elapsed_ms: { value: 60000, n: 1 }, tokens: { value: 1200, n: 1 },
}
const other = {
  tasks: 1, first_pass: zero, recurrence: zero, repairs: one, elapsed_ms: { value: 120000, n: 1 }, tokens: missing,
}
const all = {
  tasks: 2, first_pass: { value: 0.5, n: 2 }, recurrence: zero, repairs: { value: 0.5, n: 2 },
  elapsed_ms: { value: 90000, n: 2 }, tokens: { value: 1200, n: 1 },
}
const period: Period = { days: 30, desktop, workbench, total, all, provided, not_provided: other, unlinked: 1, gemma }
const report = { generated_at: '2026-02-01T11:22:33.001234Z', windows: [period, empty], invalid: 2, history_unavailable: false }
const legacy = { ...period, gemma: undefined }
const legacyEmpty = { ...empty, gemma: undefined }

test('校验 RAG 效果的时间、计数、分母、来源与分组，缺证据时不能以零冒充', async t => {
  let body: unknown
  const signal = new AbortController().signal
  t.mock.method(globalThis, 'fetch', async () => Response.json(body))
  for (const change of [
    { generated_at: '2026-02-01' }, { history_unavailable: 1 }, { invalid: -1 },
    { windows: [] }, { windows: [empty, period] }, { windows: [empty, empty] },
    { windows: [legacy, empty] }, { windows: [period, legacyEmpty] },
    { windows: [{ ...legacy, days: 0 }] }, { windows: [{ ...legacy, unknown: 1 }] },
    { windows: [{ ...legacy, total: noQueries }] },
    ...[
      { gemma: null }, { gemma: { ...gemma, unavailable: true } }, { gemma: { ...gemma, rows: [] } },
      { gemma: { ...gemma, invalid: -1 } }, { gemma: { unavailable: true, invalid: 1, rows: [] } },
      { gemma: { ...gemma, rows: [...gemma.rows.slice(0, -1), { ...expansion, stage: 'desktop_b' }] } },
      ...[
        { stage: 'b' }, { stage: 'A' }, { skipped: -1 }, { legacy: 1.5 }, { errors: null }, { failed: 8 },
        { hit_rate: 0 }, { adoption_rate: null }, { adopted: 4 }, { feedback: 6 }, { matched: 0 },
        { without_hint: { ...expansion.without_hint, correction_rate: 0 } },
        { without_hint: { ...expansion.without_hint, calls: 5 } },
        { with_hint: { ...expansion.with_hint, correction_rate: 0.5 } },
        { with_hint: { ...expansion.with_hint, reviewed: 6 } },
        { with_hint: { ...expansion.with_hint, corrected: 3, correction_rate: 0.6 } },
      ].map(change => ({ gemma: { ...gemma, rows: [{ ...expansion, ...change }, ...gemma.rows.slice(1)] } })),
      { days: 0 }, { unlinked: 6 }, { all: { ...all, tasks: 3 } },
      { total: { ...total, hit_rate: 0.3 } }, { total: { ...total, provided: 4 } },
      { workbench: { ...workbench, latency_ms: null } }, { desktop: { ...desktop, timed: -1 } },
      { desktop: { ...desktop, adoption_rate: 0.5 } }, { all: { ...all, first_pass: { value: 1.1, n: 2 } } },
      { all: { ...all, tokens: { value: 100, n: 2 } } }, { provided: { ...provided, recurrence: { value: 0, n: 0 } } },
    ].map(change => ({ windows: [{ ...period, ...change }] })),
  ]) {
    body = { ...report, ...change }
    await assert.rejects(loadEffects(signal), /读取失败/)
  }
})

test('旧服务保留原有窗口和统计，提示重启，服务更新后刷新恢复 Gemma 数据', async t => {
  let updated = false
  t.mock.method(globalThis, 'fetch', async (path: string) => {
    if (path === '/api/rag/comparison') return Response.json({ runs: [], limited: false, skipped: 0 })
    if (path !== '/api/rag/effects') return Response.json([])
    return Response.json(updated ? report : { ...report, windows: [legacy, legacyEmpty] })
  })
  const { page, browser, refresh, fire } = await mountMonitor(t, 'fixture')
  browser.location.hash = '#rag-effects'
  await refresh()
  assert.match(page.textContent, /检索命中率70.0%.*工作台开发结果.*当前服务尚未提供 Gemma 统计，请重启工作台服务。/)
  assert.doesNotMatch(page.textContent, /统计读取失败|带提示结果采纳率/)
  await fire(page.one('button', '近 7 天'))
  assert.match(page.textContent, /本期暂无开发查询记录.*当前服务尚未提供 Gemma 统计/)
  updated = true
  await fire(page.one('button', '刷新统计'))
  assert.match(page.textContent, /本期没有可统计的 Gemma 经验查询/)
  assert.doesNotMatch(page.textContent, /请重启工作台服务/)
})

test('质量评测下按需汇总，窗口切换不发请求，按明确反馈和有效任务分别展示观察统计', async t => {
  const calls: RequestInit[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    if (path === '/api/rag/comparison') return Response.json({ runs: [], limited: false, skipped: 0 })
    if (path !== '/api/rag/effects') return Response.json([])
    calls.push(init)
    if (calls.length === 2) return Response.json({ detail: '内部错误示例' }, { status: 503 })
    if (calls.length === 3) return Response.json({
      ...report, history_unavailable: true,
      windows: [{ ...empty, desktop, total: desktop, gemma: { unavailable: true, invalid: 0, rows: [] } }],
    })
    return Response.json(report)
  })
  const { page, streams, fire, browser, refresh } = await mountMonitor(t, 'fixture')
  const go = async (hash: string) => act(async () => {
    browser.location.hash = hash
    browser.dispatchEvent(new Event('hashchange'))
  })
  const main = () => page.all('main').find(el => el.attributes.get('aria-label') === 'RAG 效果')!
  const click = (label: string) => fire(main().one('button', label))
  await go('#rag-effects')
  assert.equal(document.title, 'RAG 效果 · JobPilot')
  assert.equal(page.one('a', 'RAG 效果').attributes.get('aria-current'), 'page')
  assert.equal(main().one('a', '查看知识库').attributes.get('href'), '#knowledge')
  assert.ok(streams.every(s => s.readyState === 2))
  assert.match(page.one('header').textContent, /统计按需刷新/)
  assert.equal(calls[0].method, 'GET')
  assert.equal(calls[0].body, undefined)
  assert.equal(calls[0].mode, 'same-origin')
  assert.match(main().textContent, /跳过 2 条.*检索命中率70.0%.*知识采纳率 · 桌面66.7%2 \/ 3.*50 ms4 \/ 10/)
  assert.match(main().textContent, /反馈覆盖率 75.0%.*采纳 · 有用 1.*采纳 · 无用 1.*明确未用 1.*未反馈 1/)
  assert.match(main().textContent, /暂无可核验的配对数据.*未提供资料不代表关闭 RAG/)
  assert.match(main().textContent, /1 次工作台查询未计入/)
  const taskRows = main().all('table')[1].one('tbody').all('tr')
  assert.deepEqual(taskRows.map(row => row.all('strong').map(strong => strong.textContent)), [
    ['50.0%', '100.0%', '0.0%'], ['0.0%', '—', '0.0%'], ['0.5', '0', '1'], ['1 分 30 秒', '1 分 0 秒', '2 分 0 秒'],
    ['1,200', '1,200', '—'],
  ])
  assert.deepEqual(taskRows[1].all('small').map(cell => cell.textContent), ['1 个', '0 个', '1 个'])
  const gemmaRows = (label: string) => main().all('table').find(el => el.attributes.get('aria-label') === label)!
    .one('tbody').all('tr').map(tr => tr.all('td').map(td => td.textContent))
  const rows = gemmaRows('Gemma 命中与纠错')
  assert.equal(rows.length, 11)
  assert.deepEqual(rows[0], ['A需求语义检索', '60.0%命中 6 / 10 次', '5', '66.7%采纳 2 / 3 次反馈', '20纠正 1 / 5 次 · 核验 2', '—纠正 — / 4 次 · 核验 0'])
  assert.equal(rows[5][0], 'D/E联合选材')
  assert.equal(rows[8][3], '不计采纳')
  assert.equal(rows[10][3], '不计采纳')
  assert.equal(rows[10][5], '0纠正 0 / 4 次 · 核验 1')
  assert.match(main().textContent, /已排除 1 个样本记录异常的请求.*精简副本生成率 0.0%.*无法推断实际错误率/)
  await click('记录覆盖')
  assert.deepEqual(gemmaRows('Gemma 记录覆盖')[0], ['A需求语义检索', '1', '2', '3', '10', '1', '2'])
  await click('命中与纠错')
  await click('近 7 天')
  assert.equal(main().one('button', '近 7 天').attributes.get('aria-pressed'), 'true')
  assert.match(main().textContent, /检索命中率—.*本期暂无开发查询记录.*本期没有可核实/)
  assert.match(main().textContent, /本期没有可统计的 Gemma 经验查询/)
  assert.equal(gemmaRows('Gemma 命中与纠错')[0][1], '—')
  assert.equal(calls.length, 1)
  await click('刷新统计')
  assert.match(main().textContent, /读取失败/)
  assert.doesNotMatch(main().textContent, /内部错误示例|暂无开发查询|检索命中率/)
  await click('刷新统计')
  assert.match(main().textContent, /检索命中率80.0%.*任务历史不可用/)
  assert.match(main().textContent, /Gemma 样本暂时无法读取/)
  assert.doesNotMatch(main().textContent, /带提示结果采纳率/)
  assert.doesNotMatch(main().all('table')[1].textContent, /0 个/)
  const previous = streams.length
  await refresh()
  assert.equal(streams.length, previous)
  assert.equal(calls.length, 4)
  await go('#request=fixture')
  assert.equal(streams.at(-1)?.readyState, 1)
  await fire(page.one('header').all('button').find(el => el.attributes.get('aria-label') === '暂停接收')!)
  await go('#rag-effects')
  await go('#request=fixture')
  assert.ok(page.one('header').all('button').some(el => el.attributes.get('aria-label') === '继续接收'))
})
