import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import {
  CaseInputError, loadCase, loadCases, reviewCase, type CaseAction, type CaseDetail, type CaseDraft, type CaseSummary,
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
const draft: CaseDraft = {
  author: '甲', symptom: row.title, cause: '模拟原因', fix: '模拟修复', evidence: '模拟依据', limits: '测试环境',
  sample_id: sampleId, rag: true, real_task: true,
}
const review: CaseSummary = { ...row, status: 'review', version: 'c'.repeat(64), rag: true, gemma: true }
const ready: CaseSummary = { ...review, status: 'ready', version: 'd'.repeat(64) }
const approval: CaseAction = { action: 'approve', reviewer: '乙', verification: '模拟复核', independent: true, real_task: true }
const verified = { reviewer: approval.reviewer, verification: approval.verification }
const complete: CaseDetail = {
  ...detail, ...ready, draft, ...verified, rag_document: '模拟知识', training_json: '{"messages":[]}',
}
const signal = new AbortController().signal

test('案例接口校验版本、来源、事件与去向，拒绝未核实的产物和不匹配的回执', async t => {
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
  const save: CaseAction = { action: 'save', draft }
  data = { ...detail, ...review, draft }
  assert.deepEqual(await reviewCase(detail, save, signal), data)
  assert.deepEqual(requests, [
    ['/api/cases', 'GET', undefined], ['/api/cases/detail', 'POST', { id: row.id }],
    ['/api/cases/review', 'POST', { ...save, id: row.id, version: row.version }],
  ])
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
  for (const bad of [{ ...review, draft: { ...draft, symptom: '其他内容' } }, { ...review, draft, version: row.version }]) {
    data = { ...detail, ...bad }
    await assert.rejects(reviewCase(detail, save, signal), /未知/)
  }
  for (const status of [400, 409, 413, 422, 503]) {
    data = Response.json({ detail: '模拟敏感信息' }, { status })
    await assert.rejects(reviewCase(detail, save, signal), (error: Error) => {
      assert.equal(error instanceof CaseInputError, status === 413 || status === 422)
      assert.doesNotMatch(error.message, /模拟敏感信息/)
      return true
    })
  }
})

async function open(t: TestContext) {
  const ui = await mountMonitor(t, 'fixture')
  await act(async () => {
    ui.browser.location.hash = '#cases'
    ui.browser.dispatchEvent(new Event('hashchange'))
  })
  const main = () => ui.page.all('main').find(m => m.attributes.get('class') === 'error-cases')!
  const click = (label: string, times = 1) => ui.fire(main().one('button', label), 'click', times)
  async function fill(index: number, value: string, tag = 'input') {
    const field = main().all(tag)[index]
    field.value = value
    await ui.fire(field, tag === 'select' ? 'change' : 'input')
  }
  async function check(index: number) {
    const box = main().all('input')[index]
    box.checked = true
    await ui.fire(box)
  }
  return { ...ui, main, click, fill, check }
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

test('从知识与训练打开案例，首条只读摘要，筛选切换和刷新隔离旧证据', async t => {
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
  const { page, main, click, fill, fire } = await open(t)
  assert.equal(page.one('a', '错误案例库').attributes.get('aria-current'), 'page')
  assert.equal(document.title, '错误案例库 · JobPilot')
  assert.equal(reads, 0)
  assert.match(main().textContent, /已跳过 1 条.*模拟 CLI 超时.*原因尚待核实/s)
  await click('查看案例')
  await fire(main().all('button').find(b => b.textContent.includes(desktop.title))!)
  await act(async () => resolve(Response.json(detail)))
  assert.match(main().textContent, /模拟桌面事件/)
  assert.doesNotMatch(main().textContent, /private|查看原请求/)
  await fill(0, 'workbench', 'select')
  assert.doesNotMatch(main().textContent, /模拟桌面/)
  await fill(0, '不存在')
  await click('清除筛选')
  assert.match(main().textContent, /模拟桌面/)
  result = { items: [], invalid: 0 }
  await click('刷新列表')
  assert.match(main().textContent, /还没有错误案例/)
  result = null
  await click('刷新列表')
  assert.match(main().textContent, /读取案例列表失败/)
  assert.doesNotMatch(main().textContent, /还没有错误案例/)
  assert.equal(reads, 2)
})

test('观察、选择样本、独立复核、取用与撤回全流程，过期后不可重发', async t => {
  const observing: CaseSummary = { ...row, version: 'e'.repeat(64), status: 'observing' }
  const dismissed: CaseSummary = { ...row, version: 'f'.repeat(64), status: 'dismissed' }
  const observation = { ...draft, rag: false, sample_id: null, real_task: false, cause: '', fix: '', evidence: '', limits: '' }
  let current = row
  let source = detail
  const writes: CaseAction[] = []
  const replies: [CaseSummary, CaseDetail][] = [
    [observing, { ...detail, ...observing, draft: observation }],
    [review, { ...detail, ...review, draft }],
    [ready, complete],
    [dismissed, { ...detail, ...dismissed, draft, ...verified }],
  ]
  t.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    if (path === '/api/cases') return Response.json({ items: [current], invalid: 0 })
    if (path === '/api/cases/detail') return Response.json(source)
    if (path !== '/api/cases/review') return Response.json([])
    const { id, version, ...action } = JSON.parse(String(init.body))
    assert.equal(id, current.id)
    assert.equal(version, current.version)
    writes.push(action)
    const reply = replies.shift()
    if (!reply) return Response.json({}, { status: 409 })
    ;[current, source] = reply
    return Response.json(source)
  })
  const { main, click, fill, check } = await open(t)
  await click('查看案例')
  assert.equal(main().one('a', '查看原请求').attributes.get('href'), '#request=mock-task')
  assert.equal(main().all('img').length, 0)
  assert.match(main().textContent, /private.*1.23 s/s)
  assert.ok(main().all('select')[1].all('option')[2].attributes.has('disabled'))
  await fill(1, ' 甲 ')
  await click('保存观察记录', 2)
  assert.deepEqual(writes, [{ action: 'save', draft: observation }])
  for (const [i, text] of [draft.cause, draft.fix, draft.evidence, draft.limits].entries()) await fill(i + 3, text)
  await check(7)
  await fill(1, sampleId, 'select')
  assert.ok(main().one('button', '提交核验').attributes.has('disabled'))
  await check(8)
  await click('提交核验')
  assert.deepEqual(writes[1], { action: 'save', draft })
  assert.doesNotMatch(main().textContent, /模拟知识/)
  await fill(1, '甲')
  await fill(2, '模拟复核')
  await check(3)
  await check(4)
  assert.ok(main().one('button', '核验通过并生成文本').attributes.has('disabled'))
  await fill(1, '乙')
  await click('核验通过并生成文本')
  assert.deepEqual(writes[2], approval)
  assert.match(main().textContent, /模拟知识.*messages/s)
  assert.ok(main().one('button', '提交核验').attributes.has('disabled'))
  await click('撤回结果')
  await fill(1, '乙')
  await fill(2, '模拟复核')
  await click('确认撤回')
  assert.deepEqual(writes[3], { action: 'dismiss', ...verified })
  assert.doesNotMatch(main().textContent, /模拟知识|messages/)
  await check(8)
  await click('提交核验', 2)
  assert.equal(writes.length, 5)
  assert.match(main().textContent, /已变化/)
  assert.ok(main().one('fieldset').attributes.has('disabled'))
})

test('复制文本前重新核实来源与版本。撤销或失效后不写剪贴板', async t => {
  let current = complete
  const copied: string[] = []
  const original = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true, value: { writeText: async (text: string) => { copied.push(text) } },
  })
  t.after(() => {
    if (original) Object.defineProperty(navigator, 'clipboard', original)
    else Reflect.deleteProperty(navigator, 'clipboard')
  })
  t.mock.method(globalThis, 'fetch', async (path: string) => {
    if (path === '/api/cases') return Response.json({ items: [ready], invalid: 0 })
    return Response.json(path === '/api/cases/detail' ? current : [])
  })
  const { main, click, fire } = await open(t)
  await click('查看案例')
  const buttons = main().all('button').filter(b => b.textContent === '复制文本')
  assert.equal(buttons.length, 2)
  await fire(buttons[1])
  assert.deepEqual(copied, [complete.training_json])
  current = detail
  await fire(buttons[0])
  assert.match(main().textContent, /结果无法核实/)
  assert.deepEqual(copied, [complete.training_json])
})
