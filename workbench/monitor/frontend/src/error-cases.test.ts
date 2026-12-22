import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import {
  loadCase, loadCases, type CaseDetail, type CaseDraft, type CaseSummary,
} from './case-api.ts'

const row: CaseSummary = {
  id: 'a'.repeat(32), version: 'b'.repeat(64), request_id: 'mock-task', origin: 'workbench',
  time: '2026-01-01T11:20:13+08:00', title: '模拟 CLI 超时', stage: 'unknown', status: 'pending',
  rag: false, gemma: false, event_count: 1,
}
const sampleId = 'd'.repeat(32) + '.' + 'e'.repeat(32)
const detail: CaseDetail = {
  ...row, revision: null, build: null, outcome: 'error',
  events: [{ time: null, event: 'mock.error', message: '<img src="private">超时', stage: 'unknown',
    role: 'backend_developer', model: null, elapsed_ms: 1234 }],
  samples: [
    { id: sampleId, model: 'gemma4', stage: 'b', state: 'approved', eligible: true },
    { id: sampleId.replaceAll('d', 'f'), model: 'gemma4', stage: 'g', state: 'pending', eligible: false },
  ],
  draft: null, reviewer: null, verification: null, rag_document: null, training_json: null,
}
const autoDraft: NonNullable<CaseDetail['auto_draft']> = {
  symptom: '仅确认执行异常', evidence: {
    event: detail.events[0].event, time: null, stage: 'unknown', role: 'backend_developer',
  },
  impact: '任务受阻', root_cause: '待核实', fix: '待核实', retest: '待核实', evidence_gap: true,
}
const draft: CaseDraft = {
  author: '甲', symptom: row.title, cause: '模拟原因', fix: '模拟修复', evidence: '模拟依据', limits: '测试环境',
  sample_id: sampleId, rag: true, real_task: true,
}
const ready: CaseSummary = { ...row, status: 'ready', version: 'd'.repeat(64), rag: true, gemma: true }
const complete: CaseDetail = {
  ...detail, ...ready, draft, reviewer: '乙', verification: '模拟复核', rag_document: '模拟知识', training_json: '{"messages":[]}',
}
const signal = new AbortController().signal
const evaluation: CaseSummary = {
  ...row, id: 'e-' + '3'.repeat(32), origin: 'evaluation', request_id: null,
  title: 'JP-005 · 直连 · 模拟异常', round_id: 'mock-round-27',
}
const log: CaseSummary = { ...row, id: 'l-' + '4'.repeat(32), origin: 'monitor', title: '模拟运行异常' }
const desktopLog: CaseSummary = {
  ...log, id: 'l-' + '5'.repeat(32), origin: 'desktop', request_id: null, title: '模拟桌面故障',
}

test('校验新来源、编号前缀和轮次，拒绝将评测和日志记录混作训练样本', async t => {
  let data: unknown
  t.mock.method(globalThis, 'fetch', async () => Response.json(data))
  const daily = { ...row, origin: 'desktop', id: '2'.repeat(32) }
  data = { invalid: 0, items: [daily, row, evaluation, log, desktopLog] }
  assert.deepEqual(await loadCases(signal), data)
  for (const bad of [
    ...[row, daily, log, desktopLog].map(item => ({ ...item, time: null })),
    { ...evaluation, time: 'bad' }, { ...evaluation, time: undefined },
    { ...evaluation, id: log.id }, { ...evaluation, round_id: undefined }, { ...evaluation, round_id: '../mock' },
    { ...evaluation, round_id: 'x'.repeat(81) }, { ...evaluation, rag: true }, { ...evaluation, request_id: '-' },
    { ...log, id: evaluation.id }, { ...log, round_id: 'test' }, { ...log, status: 'ready' }, { ...log, gemma: true },
    { ...log, origin: 'desktop' }, { ...log, origin: 'workbench' }, { ...desktopLog, id: row.id },
    { ...daily, request_id: null }, { ...daily, round_id: 'test' }, { ...row, request_id: null },
  ]) {
    data = { invalid: 0, items: [bad] }
    await assert.rejects(loadCases(signal), /刷新/)
  }
  data = { invalid: 0, items: [row], incomplete: 1 }
  await assert.rejects(loadCases(signal), /刷新/)
  for (const sample of [evaluation, log, desktopLog, { ...log, request_id: null }, { ...evaluation, request_id: 'demo' }]) {
    const record = { ...detail, ...sample, samples: [] }
    data = record
    assert.deepEqual(await loadCase(sample, signal), data)
    for (const bad of [
      { samples: detail.samples }, { draft }, { reviewer: '乙' }, { verification: '证据' },
      { training_json: '{}' }, { rag_document: '资料' }, { round_id: 'another-round' },
      { auto_draft: autoDraft }, { repair_assessment: 'evidence_pending' }, { repair_request_id: '9'.repeat(32) },
    ]) {
      data = { ...record, ...bad }
      await assert.rejects(loadCase(sample, signal), /刷新/)
    }
  }
})

test('案例仅请求列表和详情，保留已有记录的版本、来源和完整性校验', async t => {
  let data: unknown
  const requests: unknown[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    requests.push([path, init.method, init.body && JSON.parse(String(init.body))])
    assert.equal(init.mode, 'same-origin')
    assert.equal(init.cache, 'no-store')
    assert.equal(init.signal, signal)
    return data instanceof Response ? data : Response.json(data)
  })
  data = { invalid: 0, items: [row] }
  assert.deepEqual(await loadCases(signal), data)
  data = detail
  assert.deepEqual(await loadCase(row, signal), detail)
  assert.deepEqual(requests, [
    ['/api/cases', 'GET', undefined], ['/api/cases/detail', 'POST', { id: row.id }],
  ])
  data = { ...detail, auto_draft: autoDraft }
  assert.deepEqual(await loadCase(row, signal), data)
  for (const repair_assessment of ['evidence_pending', 'business_defect', 'workbench_blocker']) {
    data = { ...detail, auto_draft: autoDraft, repair_assessment }
    assert.deepEqual(await loadCase(row, signal), data)
  }
  const original = { ...row, request_id: '1'.repeat(32) }
  const linkedDetail = { ...detail, ...original, repair_request_id: '9'.repeat(32) }
  data = linkedDetail
  assert.deepEqual(await loadCase(original, signal), data)
  for (const repair_request_id of [original.request_id, '#request=' + linkedDetail.repair_request_id, null]) {
    data = { ...linkedDetail, repair_request_id }
    await assert.rejects(loadCase(original, signal), /刷新/)
  }
  for (const bad of [
    { ...detail, auto_draft: autoDraft, repair_assessment: 'unexpected' },
    { ...detail, repair_assessment: 'evidence_pending' },
    { ...detail, auto_draft: autoDraft, repair_assessment: null },
  ]) {
    data = bad
    await assert.rejects(loadCase(row, signal), /刷新/)
  }
  for (const bad of [{ root_cause: '猜测' }, { evidence: { ...autoDraft.evidence, event: 'other' } }]) {
    data = { ...detail, auto_draft: { ...autoDraft, ...bad } }
    await assert.rejects(loadCase(row, signal), /刷新/)
  }
  for (const bad of [[row, row], [detail], [{ ...row, id: 'bad' }], [{ ...row, request_id: '-' }]]) {
    data = { invalid: 0, items: bad }
    await assert.rejects(loadCases(signal), /刷新/)
  }
  for (const bad of [
    { id: 'd'.repeat(32) }, { origin: 'desktop' }, { request_id: 'other' }, { version: row.version },
    { event_count: 0 }, { events: [{ ...detail.events[0], elapsed_ms: -1 }] }, { reviewer: null },
    { training_json: null }, { draft: { ...draft, real_task: false } }, { draft: { ...draft, cause: '' } },
    { samples: [] }, { samples: [{ ...detail.samples[0], state: 'pending' }] },
  ]) {
    data = { ...complete, ...bad }
    await assert.rejects(loadCase(ready, signal), /刷新/)
  }
  data = { ...detail, rag_document: '敏感信息' }
  await assert.rejects(loadCase(row, signal), /刷新/)
  for (const status of [400, 409, 413, 422, 503]) {
    data = Response.json({ detail: '模拟敏感信息' }, { status })
    await assert.rejects(loadCase(row, signal), (error: Error) => {
      assert.match(error.message, /刷新/)
      assert.doesNotMatch(error.message, /模拟敏感信息/)
      return true
    })
  }
})

test('自动草稿展示脱敏现象及证据缺口，浏览不提交审核', async t => {
  const paths: string[] = []
  const stage = 'preflight_admission'
  const original = { ...row, request_id: '1'.repeat(32) }
  const repairId = '9'.repeat(32)
  t.mock.method(globalThis, 'fetch', async (path: string) => {
    paths.push(path)
    if (path === '/api/cases') return Response.json({ invalid: 0, items: [original] })
    if (path === '/api/cases/detail') return Response.json({
      ...detail, ...original, events: [{ ...detail.events[0], stage }],
      auto_draft: { ...autoDraft, evidence: { ...autoDraft.evidence, stage } },
      repair_assessment: 'workbench_blocker', repair_request_id: repairId,
    })
    return Response.json([])
  })
  const { main, selectCase } = await open(t)
  await selectCase(original)
  const article = main().one('article')
  assert.match(article.textContent, /自动复盘草稿 · 待核验.*失败阶段开工前核验.*仅确认执行异常.*mock\.error.*任务受阻.*根因待核实修正待核实复验待核实/s)
  assert.match(article.textContent, /已存证据可能缺少部分过程/)
  assert.match(article.textContent, /处理方向工作台开工签收能力不足/)
  assert.equal(article.one('a', '查看关联修复任务').attributes.get('href'), '#request=' + repairId)
  assert.equal(article.one('a', '查看原请求').attributes.get('href'), '#request=' + original.request_id)
  assert.equal(article.all('form').length, 0)
  assert.ok(!paths.includes('/api/cases/review'))
})

async function open(t: TestContext) {
  const ui = await mountMonitor(t, 'fixture')
  await act(async () => {
    ui.browser.location.hash = '#cases'
    ui.browser.dispatchEvent(new Event('hashchange'))
  })
  const main = () => ui.page.all('main').find(m => m.attributes.get('class') === 'error-cases')!
  const click = (label: string, times = 1) => ui.fire(main().one('button', label), 'click', times)
  const selectCase = (item: CaseSummary) => ui.fire(main().all('button').find(b => b.textContent.includes(item.title))!)
  async function fill(index: number, value: string, tag = 'input') {
    const field = main().all(tag)[index]
    field.value = value
    await ui.fire(field, tag === 'select' ? 'change' : 'input')
  }
  return { ...ui, main, click, fill, selectCase }
}

test('案例按需刷新，切入释放 SSE，直接打开不建立连接，切出保留手动暂停选择', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) =>
    Response.json(path === '/api/cases' ? { items: [], invalid: 0 } : []))
  const { page, browser, streams, fire, refresh, click } = await open(t)
  const go = (hash: string) => act(async () => {
    browser.location.hash = hash
    browser.dispatchEvent(new Event('hashchange'))
  })
  const states = () => streams.map(s => s.readyState)
  const header = () => page.one('header')
  assert.deepEqual(states(), [2])
  assert.match(header().textContent, /案例按需刷新/)
  assert.doesNotMatch(header().textContent, /实时连接|暂停接收|继续接收|重新连接/)
  await refresh()
  await click('刷新列表')
  assert.deepEqual(states(), [2])
  await go('#request=fixture')
  assert.deepEqual(states(), [2, 1])
  assert.match(header().textContent, /实时连接/)
  await fire(header().all('button').find(b => b.attributes.get('aria-label') === '暂停接收')!)
  await go('#cases')
  await go('#request=fixture')
  assert.deepEqual(states(), [2, 2])
  assert.match(header().textContent, /继续接收/)
})

test('首次进入和筛选后提示选择，点选才读取详情，切换和刷新隔离旧证据', async t => {
  const desktop: CaseSummary = { ...row, id: '2'.repeat(32), origin: 'desktop', title: '模拟桌面异常' }
  let result: unknown = { items: [row, desktop], invalid: 1 }
  let resolve!: (reply: Response) => void
  let reads = 0
  t.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    if (path === '/api/cases') return result ? Response.json(result) : Response.json({}, { status: 503 })
    if (!path.endsWith('/cases/detail')) return Response.json([])
    reads++
    if (JSON.parse(String(init.body)).id === row.id) return new Promise<Response>(done => { resolve = done })
    return Response.json({ ...detail, ...desktop, events: [{ ...detail.events[0], message: '模拟桌面事件' }] })
  })
  const { page, main, click, fill, selectCase } = await open(t)
  assert.equal(page.one('a', '错误案例库').attributes.get('aria-current'), 'page')
  assert.equal(document.title, '错误案例库 · JobPilot')
  assert.equal(reads, 0)
  assert.match(main().textContent, /已跳过 1 条.*共 2 条记录.*模拟 CLI 超时/s)
  assert.match(main().textContent, /请选择左侧案例查看详情/)
  assert.doesNotMatch(main().textContent, /查看案例/)
  assert.equal(main().textContent.split(row.title).length, 2)
  assert.equal(main().all('article').length, 0)
  await selectCase(row)
  await selectCase(desktop)
  await act(async () => resolve(Response.json(detail)))
  assert.match(main().textContent, /模拟桌面事件/)
  assert.doesNotMatch(main().textContent, /请选择左侧案例查看详情/)
  assert.doesNotMatch(main().textContent, /private|查看原请求/)
  await fill(0, 'workbench', 'select')
  assert.doesNotMatch(main().textContent, /模拟桌面/)
  assert.match(main().textContent, /匹配 1 条，共 2 条/)
  assert.match(main().textContent, /请选择左侧案例查看详情/)
  await fill(0, '不存在')
  await click('清除筛选')
  assert.match(main().textContent, /模拟桌面/)
  assert.match(main().textContent, /请选择左侧案例查看详情/)
  result = { items: [], invalid: 0 }
  await click('刷新列表')
  assert.match(main().textContent, /还没有错误案例/)
  result = null
  await click('刷新列表')
  assert.match(main().textContent, /读取案例列表失败/)
  assert.doesNotMatch(main().textContent, /还没有错误案例/)
  assert.equal(reads, 2)
})

test('独立评测缺少轮次时间时列表与详情都展示时间未知', async t => {
  const entry: CaseSummary = { ...evaluation, stage: 'evaluation', time: null }
  t.mock.method(globalThis, 'fetch', async (path: string) => {
    if (path === '/api/cases') return Response.json({ items: [entry], invalid: 0 })
    if (path === '/api/cases/detail') return Response.json({ ...detail, ...entry, samples: [] })
    return Response.json([])
  })
  const { main, selectCase } = await open(t)
  assert.equal(main().one('time').textContent, '时间未知')
  await selectCase(entry)
  assert.match(main().one('article').textContent, /评测 · 代码评测 · 时间未知/)
})

test('按题号、轮次和来源筛选，缺失部分证据仍展示有效记录，不为缺失的请求生成链接', async t => {
  const items = [row, log, evaluation, desktopLog]
  const reads: string[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    if (!path.startsWith('/api/cases') || (path === '/api/cases/dataset' && init.method === 'GET')) return Response.json([])
    reads.push(path)
    if (path === '/api/cases') return Response.json({ items, incomplete: true, invalid: 1 })
    const entry = items.find(item => item.id === JSON.parse(String(init.body)).id)
    return Response.json({ ...detail, ...entry, samples: [] })
  })
  const { main, fill, selectCase } = await open(t)
  assert.match(main().textContent, /已跳过 1 条.*共 4 条记录/s)
  assert.match(main().textContent, /来源不完整/)
  assert.match(main().textContent, /评测.*JP-005.*mock-round-27/s)
  assert.deepEqual(main().one('select').all('option').map(o => o.textContent), ['全部来源', '工作台', '桌面开发', '评测', '运行日志'])
  for (const search of ['jp-005', 'ROUND-27']) {
    await fill(0, search)
    assert.match(main().textContent, /匹配 1 条，共 4 条.*JP-005/s)
  }
  await fill(0, '')
  await fill(0, 'evaluation', 'select')
  await selectCase(evaluation)
  assert.match(main().one('article').textContent, /JP-005.*评测轮次 · mock-round-27.*请求编号未记录/s)
  assert.doesNotMatch(main().textContent, /查看原请求/)
  assert.equal(main().one('a', '代码评测').attributes.get('href'), '#swe')
  await fill(0, 'monitor', 'select')
  await selectCase(log)
  assert.equal(main().one('a', '查看原请求').attributes.get('href'), '#request=mock-task')
  assert.doesNotMatch(main().one('article').textContent, /JP-005|mock-round-27/)
  await fill(0, 'desktop', 'select')
  await selectCase(desktopLog)
  assert.match(main().one('article').textContent, /模拟桌面故障.*请求编号未记录/s)
  assert.equal(main().one('article').all('a').length, 0)
  assert.deepEqual(reads, ['/api/cases', ...Array(3).fill('/api/cases/detail')])
})

test('历史来源变化仅提示记录已变化，保留事件数量和普通事件原文', async t => {
  const summary = { ...row, event_count: 2 }
  const stale = { ...detail.events[0], event: 'case.stale', message: '来源或样本审核已变化，原转换失效，需重新分析' }
  t.mock.method(globalThis, 'fetch', async (path: string) => {
    if (path === '/api/cases') return Response.json({ invalid: 0, items: [summary] })
    if (path === '/api/cases/detail') return Response.json({ ...detail, ...summary, events: [...detail.events, stale] })
    return Response.json([])
  })
  const { main, selectCase } = await open(t)
  await selectCase(summary)
  assert.equal(main().all('li').length, 2)
  assert.match(main().textContent, /事件记录 · 2 条.*<img src="private">超时.*来源记录已变化.*case\.stale/s)
  assert.doesNotMatch(main().textContent, /样本审核|原转换失效|重新分析/)
})

test('只显示错误记录、原请求和事件时间线，历史分析及产物不展示，过期时不沿用旧记录', async t => {
  const calls: string[] = []
  let current: CaseDetail = { ...complete, revision: '1'.repeat(40), build: '3'.repeat(16) }
  t.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    if (!path.startsWith('/api/cases') || (path === '/api/cases/dataset' && init.method === 'GET')) return Response.json([])
    calls.push(init.method + ' ' + path)
    if (path === '/api/cases') return Response.json({ invalid: 0, items: [ready] })
    return Response.json(current)
  })
  const { main, click, selectCase } = await open(t)
  await selectCase(ready)
  assert.equal(main().one('a', '查看原请求').attributes.get('href'), '#request=mock-task')
  assert.equal(main().all('img').length, 0)
  assert.match(main().textContent, /请求编号mock-task.*源码版本1{40}.*构建标识3{16}.*事件记录 · 1 条.*时间未知.*private.*1.23 s/s)
  assert.doesNotMatch(main().textContent, /待分析|观察中|待核验|可取用|已忽略|分析|忽略|核验|转换|模拟原因|模拟知识|模拟复核|messages|Gemma|RAG/)
  const article = main().one('article')
  for (const tag of ['button', 'input', 'textarea', 'select', 'form', 'fieldset']) assert.equal(article.all(tag).length, 0)
  assert.equal(main().all('input').length, 1)
  assert.equal(main().all('select').length, 1)
  current = { ...current, version: row.version }
  await click('刷新列表')
  assert.match(main().textContent, /请选择左侧案例查看详情/)
  assert.equal(main().all('article').length, 0)
  await selectCase(ready)
  assert.match(main().textContent, /案例已变化或无法读取/)
  assert.doesNotMatch(main().textContent, /private|查看原请求/)
  assert.deepEqual(calls, ['GET /api/cases', 'POST /api/cases/detail', 'GET /api/cases', 'POST /api/cases/detail'])
})
