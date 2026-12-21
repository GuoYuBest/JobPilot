import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { act } from 'react'
import { fetchDatasetFile, generateDataset, loadDataset, type Dataset } from './case-dataset.ts'
import { mountMonitor } from './monitor-test-page.ts'

const path = '/api/cases/dataset'
const idle: Dataset = {
  status: 'idle', version: null, created_at: null, model: null, total: 5, invalid: 1, incomplete: true,
  sources: { desktop: 2, workbench: 1, evaluation: 1, monitor: 1 }, excluded: 2,
  topics: [
    { key: 'timeout', title: '超时', count: 3, generated: 0 },
    { key: 'response', title: '答复异常', count: 2, generated: 0 },
  ],
  samples: 0, message: '模拟状态',
}
const running: Dataset = {
  ...idle, status: 'running', version: 'a'.repeat(64), created_at: '2026-01-01T10:00:00Z', model: 'mock',
}
const version = 'b'.repeat(64)
const ready: Dataset = {
  ...running, status: 'ready', version, samples: 2, topics: idle.topics.map(t => ({ ...t, generated: 1 })),
}
const signal = new AbortController().signal
const row = '{"messages":[{"role":"user","content":"虚构问题"},{"role":"assistant","content":"虚构答复"}]}\n'
const file = () => new Response(row.repeat(2), { headers: { 'Content-Type': 'application/x-ndjson; charset=UTF-8' } })

test('同源读写仅携带固定动作或完整版本，校验来源、主题、候选总数和下载格式', async t => {
  let result: unknown = ready
  const calls: unknown[] = []
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    assert.equal(options.cache, 'no-store')
    assert.equal(options.mode, 'same-origin')
    assert.equal(options.redirect, 'error')
    assert.equal(options.signal, signal)
    calls.push([url, options.method, options.body && JSON.parse(String(options.body))])
    return result instanceof Response ? result : Response.json(result)
  })
  assert.deepEqual(await loadDataset(signal), ready)
  result = running
  assert.deepEqual(await generateDataset(signal), running)
  result = file()
  assert.equal(await (await fetchDatasetFile(version, signal)).text(), row.repeat(2))
  await assert.rejects(fetchDatasetFile('../bad', signal))
  assert.deepEqual(calls, [
    [path, 'GET', undefined], [path, 'POST', { action: 'generate' }], [path + '/download', 'POST', { version }],
  ])
  for (const change of [
    { status: 'other' }, { status: 'stale' }, { version: null }, { version: version.toUpperCase() },
    { created_at: 'bad' }, { model: 1 }, { total: 6 }, { invalid: -1 }, { incomplete: 1 },
    { sources: { ...ready.sources, evaluation: null } }, { samples: 3 }, { message: '' },
    { excluded: 4 }, { topics: [ready.topics[0], ready.topics[0]] }, { samples: 0, topics: [] },
    { topics: [{ ...ready.topics[0], generated: 2 }] }, { status: 'unknown' },
  ]) {
    result = { ...ready, ...change }
    await assert.rejects(loadDataset(signal))
    await assert.rejects(generateDataset(signal))
  }
  for (result of [Response.json({}), new Response('', { headers: { 'Content-Type': 'application/x-ndjson' } }),
    Response.json({ detail: '模拟私有信息' }, { status: 409 })]) {
    await assert.rejects(fetchDatasetFile(version, signal), /训练集/)
  }
})

async function open(t: TestContext, initial: Dataset) {
  const state = { data: initial, list: { invalid: 0, incomplete: false }, reject: false, conflict: false, reads: 0, posts: [] as unknown[] }
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    if (url === '/api/cases') return Response.json({ ...state.list, items: [] })
    if (url === '/api/candidates') return Response.json({ invalid_requests: 0, count: 0, items: [] })
    if (!url.startsWith(path)) return Response.json([])
    if (options.method === 'GET') {
      state.reads++
      return Response.json(state.data)
    }
    state.posts.push(JSON.parse(String(options.body)))
    if (url === path + '/download') {
      if (!state.conflict) return file()
      state.data = { ...idle, status: 'stale' }
      return Response.json({ detail: '模拟私有信息' }, { status: 409 })
    }
    if (state.reject) throw Error('模拟私有信息')
    state.data = running
    return Response.json(state.data, { status: 202 })
  })
  const ui = await mountMonitor(t, 'fixture')
  const go = (hash: string) => act(async () => {
    ui.browser.location.hash = hash
    ui.browser.dispatchEvent(new Event('hashchange'))
  })
  await go('#cases')
  const main = () => ui.page.all('main').find(n => n.attributes.get('aria-label') ===
    (ui.browser.location.hash === '#cases' ? '错误案例库' : '训练样本'))!
  const click = (label: string, n = 1) => ui.fire(main().one('button', label), 'click', n)
  return { main, click, state, go, browser: ui.browser }
}

test('案例页仅保留一条来源提醒，不重复统计，训练样本页仍独立提示', async t => {
  const { main, click, state, go } = await open(t, idle)
  function warning() {
    const notes = main().all('div').filter(n => n.attributes.get('role') === 'note')
    assert.equal(notes.length, 1)
    assert.equal(notes[0].attributes.get('class'), 'case-source-warning')
    assert.equal(main().textContent.match(/来源不完整/g)?.length, 1)
    return notes[0].textContent
  }
  assert.match(warning(), /训练集.*1 条/)
  state.list = { invalid: 1, incomplete: true }
  await click('刷新列表')
  assert.deepEqual(warning().match(/\d+ 条/g), ['1 条'])
  state.list.invalid = 2
  await click('刷新列表')
  assert.match(warning(), /已跳过 2 条.*训练集.*1 条/s)
  state.data = { ...idle, invalid: 0, incomplete: false }
  state.list.invalid = 0
  await click('刷新列表')
  assert.match(warning(), /来源不完整/)
  state.list.incomplete = false
  await click('刷新列表')
  assert.doesNotMatch(main().textContent, /来源不完整/)
  state.data = idle
  await go('#datasets')
  assert.match(main().textContent, /来源不完整.*无法核实 1 条/s)
  assert.deepEqual(state.posts, [])
})

test('全库生成防重复，轮询和切换页面仅 GET，按最新版本下载原始文件，过期拒绝旧版', async t => {
  const { main, click, state, go, browser } = await open(t, idle)
  const create = document.createElement.bind(document)
  const downloads: string[] = []
  t.mock.method(document, 'createElement', (name: string) => {
    const node = create(name)
    return name === 'a' ? Object.assign(node, { click: () => downloads.push(Reflect.get(node, 'download')) }) : node
  })
  let poll!: () => Promise<void>
  t.mock.method(browser, 'setTimeout', (callback: () => Promise<void>, delay: number) => {
    if (delay === 3000) poll = callback
    else return setTimeout(callback, delay)
  })
  assert.match(main().textContent, /全库 5 条.*排除 2 条.*2 个主题.*不发送原文.*来源不完整/s)
  assert.doesNotMatch(main().textContent, /案例来源已变化|请点击本页/)
  assert.deepEqual(state.posts, [])
  await click('Codex 生成训练集', 2)
  assert.match(main().textContent, /生成中/)
  assert.doesNotMatch(main().textContent, /案例来源已变化|请点击本页/)
  assert.ok(main().one('button', 'Codex 生成训练集').attributes.has('disabled'))
  await go('#datasets')
  assert.match(main().textContent, /生成中/)
  const before = state.reads
  state.data = ready
  await act(poll)
  assert.equal(state.reads, before + 1)
  assert.match(main().textContent, /2 条合成样本.*版本 b{12}.*同一案例.*超时.*未经审核.*不会自动训练/s)
  assert.doesNotMatch(main().textContent, /Codex 生成训练集|案例来源已变化/)
  await click('下载 JSONL', 2)
  assert.deepEqual(downloads, ['jobpilot-gemma-bbbbbbbbbbbb.jsonl'])
  await go('#cases')
  state.conflict = true
  await click('下载 JSONL')
  assert.match(main().textContent, /版本已过期.*下载失败/s)
  assert.equal(main().one('button', 'Codex 生成训练集').attributes.has('disabled'), false)
  assert.doesNotMatch(main().textContent, /下载 JSONL|模拟私有信息/)
  assert.equal(downloads.length, 1)
  assert.deepEqual(state.posts, [{ action: 'generate' }, { version }, { version }])
})

test('请求未确认不重发，刷新可恢复，同一版本的空结果、失败和未知均不可再次提交', async t => {
  const { main, click, state, go } = await open(t, idle)
  const generate = () => main().one('button', 'Codex 生成训练集')
  state.reject = true
  await click('Codex 生成训练集')
  assert.match(main().textContent, /提交结果未知，未自动重发/)
  assert.ok(generate().attributes.has('disabled'))
  for (const status of ['unknown', 'empty', 'failed'] as const) {
    state.data = { ...running, status }
    await click('刷新列表')
    assert.ok(generate().attributes.has('disabled'))
    assert.doesNotMatch(main().textContent, /下载 JSONL|模拟私有信息|未自动重发|案例来源已变化|请点击本页/)
  }
  state.data = { ...idle, status: 'stale' }
  await click('刷新列表')
  assert.equal(generate().attributes.has('disabled'), false)
  assert.match(main().textContent, /案例来源已变化，旧版本不可下载。请点击本页的「Codex 生成训练集」生成新版本。/)
  assert.doesNotMatch(main().textContent, /请在错误案例库生成新版本|下载 JSONL/)
  await go('#datasets')
  assert.match(main().textContent, /案例来源已变化，旧版本不可下载。请在错误案例库生成新版本。/)
  assert.doesNotMatch(main().textContent, /Codex 生成训练集|下载 JSONL/)
  assert.deepEqual(state.posts, [{ action: 'generate' }])
})
