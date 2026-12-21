import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { act } from 'react'
import { loadKnowledge, searchKnowledge } from './knowledge-api.ts'
import { mountMonitor } from './monitor-test-page.ts'

const entry = {
  id: 'a'.repeat(32), version: 'b'.repeat(64), origin: 'guide', title: '模拟指南', text: '<img src="mock">',
  source: 'workbench/demo.md', revision: '123abcf', evidence: '核验依据示例', limits: '仅在演示环境适用',
}
const hit = { ...entry, score: 0.85, keyword: 0.9, semantic: -0.1 }
const procedure = {
  ...entry, id: 'e'.repeat(32), origin: 'procedure', title: '通用排查', text: '核对接口边界',
  source: 'K11 · 日常 1 个请求 · 隔离实验 2 个请求',
}
const stats = { queries: 8, matched: 6, provided: 5, adopted: 2, helpful: 1, unhelpful: 1, completed: 2, failed: 1 }
const library = {
  items: [entry, { ...entry, id: 'c'.repeat(32), origin: 'repair', title: '模拟修复', text: '修复演示' }, procedure],
  skipped: 2, mode: 'hybrid', stats,
}
const results = { items: [hit], mode: 'hybrid', skipped: 0 }

test('按契约校验条目、统计、命中分数和模式，异常响应不显示原文', async t => {
  const signal = new AbortController().signal
  let data: unknown
  t.mock.method(globalThis, 'fetch', async () => Response.json(data))
  for (const change of [
    { stats: { ...stats, queries: -1 } }, { stats: { ...stats, matched: null } }, { skipped: 1.5 },
    { items: [entry, entry] }, { mode: 'empty' }, { items: [hit] }, { items: [{ ...entry, origin: 'evaluation' }] },
    { items: [{ ...entry, id: 'c'.repeat(31) }] }, { items: [{ ...entry, version: 'A'.repeat(64) }] },
    { items: [{ ...entry, evidence: '' }] }, { items: [{ ...entry, limits: null }] },
  ]) {
    data = { ...library, ...change }
    await assert.rejects(loadKnowledge(signal), /知识库读取失败/)
  }
  for (const change of [
    { mode: 'wrong' }, { mode: 'keyword' }, { items: [entry] }, { items: [{ ...hit, semantic: -1.1 }] },
    { items: [{ ...hit, keyword: -0.01 }] }, { items: [{ ...hit, score: 1.1 }] }, { items: [hit, hit] },
  ]) {
    data = { ...results, ...change }
    await assert.rejects(searchKnowledge('模拟', signal), /检索失败/)
  }
})

async function open(t: TestContext, hash: string) {
  const ui = await mountMonitor(t, 'fixture')
  const go = async (target: string) => act(async () => {
    ui.browser.location.hash = target
    ui.browser.dispatchEvent(new Event('hashchange'))
  })
  await go(hash)
  const main = () => ui.page.all('main').find(m => m.attributes.get('class') === 'knowledge')!
  const click = (name: string) => ui.fire(main().one('button', name))
  const fill = async (value: string, tag = 'textarea') => {
    const node = main().one(tag)
    node.value = value
    await ui.fire(node, tag === 'select' ? 'change' : 'input')
  }
  return { ...ui, main, click, fill, go }
}

test('知识库按来源和正文就地筛选，明确统计口径、来源版本和范围，失败不残留上次内容', async t => {
  const requests: string[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    if (path !== '/api/knowledge') return Response.json([])
    requests.push(init.method ?? '')
    if (requests.length === 2) return Response.json({ detail: '模拟私有内容' }, { status: 503 })
    return Response.json(requests.length === 1 ? library : { ...library, mode: 'empty', skipped: 0, items: [] })
  })
  const { main, fill, click, fire, page, go, streams } = await open(t, '#knowledge')
  assert.equal(document.title, '知识库 · JobPilot')
  assert.equal(page.one('a', '知识库').attributes.get('aria-current'), 'page')
  assert.ok(streams.every(stream => stream.readyState === 2))
  assert.match(main().textContent, /不含网页试搜.*开发查询8.*提供资料5.*桌面采纳2.*角色回执成功2.*角色回执失败1/)
  assert.match(main().textContent, /混合检索.*已跳过 2 条/)
  assert.match(main().one('article').textContent, /<img src="mock">.*123abcf.*核验依据示例.*仅在演示环境适用/)
  assert.equal(main().all('img').length, 0)
  await fire(main().all('button').find(b => b.textContent.includes('模拟修复'))!)
  assert.match(main().one('article').textContent, /修复演示/)
  assert.equal(main().one('option', '自动提炼').attributes.get('value'), 'procedure')
  await fill('procedure', 'select')
  assert.match(main().textContent, /知识条目 · 1 条.*自动提炼.*通用排查/)
  assert.match(main().one('article').textContent, /已独立验证.*核对接口边界.*K11 · 日常 1 个请求/)
  await fill('guide', 'select')
  assert.match(main().textContent, /知识条目 · 1 条.*模拟指南/)
  await fill('修复演示', 'input')
  assert.match(main().textContent, /没有符合筛选条件/)
  await fill('', 'select')
  assert.match(main().one('article').textContent, /模拟修复/)
  assert.deepEqual(requests, ['GET'])
  await click('刷新知识库')
  assert.match(main().textContent, /知识库读取失败/)
  assert.doesNotMatch(main().textContent, /模拟私有内容|修复演示|暂无可用资料/)
  await click('刷新知识库')
  assert.match(main().textContent, /知识库中暂无可用资料/)
  const trial = main().one('a', '试用 RAG 检索').attributes.get('href')
  assert.equal(trial, '#rag')
  await go(trial)
  assert.equal(document.title, 'RAG 检索 · JobPilot')
  assert.ok(streams.every(stream => stream.readyState === 2))
  await go('#request=fixture')
  assert.equal(streams.at(-1)?.readyState, 1)
})

test('试搜仅手动提交单行查询，展示降级、无命中和拒绝，换词后隔离旧响应', async t => {
  const requests: RequestInit[] = []
  let resolve!: (reply: Response) => void
  const late = new Promise<Response>(done => { resolve = done })
  t.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    if (path !== '/api/rag/search') return Response.json([])
    requests.push(init)
    if (requests.length === 1) return late
    if (requests.length === 2) return Response.json({ ...results, items: [{ ...hit, ...procedure }] })
    if (requests.length === 3) return Response.json({ ...results, mode: 'keyword', items: [{ ...hit, semantic: null }] })
    if (requests.length === 4) return Response.json({ ...results, items: [] })
    return Response.json({ detail: '内部错误示例' }, { status: requests.length === 5 ? 422 : 503 })
  })
  const { main, click, fill, page } = await open(t, '#rag')
  assert.equal(page.one('a', '知识与训练').attributes.get('aria-current'), 'true')
  for (const invalid of [' ', '有\n换行', '词'.repeat(201)]) {
    await fill(invalid)
    assert.ok(main().one('button', '检索').attributes.has('disabled'))
  }
  const term = '例'.repeat(200)
  await fill('  ' + term + '  ')
  assert.equal(requests.length, 0)
  await click('检索')
  assert.equal(requests[0].method, 'POST')
  assert.equal(requests[0].body, JSON.stringify({ query: term }))
  assert.equal(requests[0].mode, 'same-origin')
  assert.match(main().textContent, /正在检索/)
  await fill('下一个问题')
  assert.equal(requests[0].signal?.aborted, true)
  await click('检索')
  await act(async () => resolve(Response.json({ ...results, items: [] })))
  assert.match(main().textContent, /检索命中 · 1 条.*综合 0.850.*关键词 0.900.*语义 -0.100/)
  assert.match(main().one('article').textContent, /通用排查.*不含评测题面或答案.*自动提炼 · K11/)
  await click('检索')
  assert.match(main().textContent, /已降级 · 仅关键词检索.*语义 未计分/)
  await click('检索')
  assert.match(main().textContent, /没有命中相关资料/)
  await click('检索')
  assert.match(main().textContent, /查询未通过校验/)
  await click('检索')
  assert.match(main().textContent, /检索失败/)
  assert.equal(document.title, 'RAG 检索 · JobPilot')
  assert.doesNotMatch(main().textContent, /内部错误示例|没有命中相关资料|模拟指南/)
  assert.equal(requests.length, 6)
})
