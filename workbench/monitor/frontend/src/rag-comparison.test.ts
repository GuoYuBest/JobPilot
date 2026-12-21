import assert from 'node:assert/strict'
import { test } from 'node:test'
import { mountMonitor } from './monitor-test-page.ts'
import { loadComparison, type Run } from './rag-comparison.ts'

const baseline = { cases: 2, required: 4, hits: 1, selected: 3, exact: 0, delivered: 0,
  mean_ms: 340, known_tokens: 650, unknown_usage: 0 }
const assisted = { ...baseline, hits: 3, exact: 1, delivered: 2, known_tokens: 0, unknown_usage: 2 }
const primary = { kind: 'primary', cohort: 'f'.repeat(64), families: 1, baseline, assisted } as const
const single = { ...baseline, cases: 1, required: 2, hits: 0, selected: 0, unknown_usage: 1, known_tokens: 0 }
const current: Run = {
  id: 'gemma-rag-20260201-010300', version: '10ccddd+working-tree', digest: 'c'.repeat(12),
  model: 'gemma4:12b-qlora-v3',
  groups: [primary, { kind: 'rewrite', cohort: 'b'.repeat(64), families: 1, baseline: single,
    assisted: { ...single, selected: 2, delivered: 1, hits: 2, exact: 1 } },
  { kind: 'reverse', cohort: 'c'.repeat(64), families: 1, baseline: single, assisted: { ...single, delivered: 1 } }],
}
const previous: Run = { ...current, id: 'gemma-rag-20260201-010200', version: '1234cdd',
  groups: [{ ...primary, assisted: { ...assisted, hits: 2, exact: 0 } }] }
const older = { ...previous, id: 'gemma-rag-20260201-010100', version: '21bcddd', groups: [primary] }
const unrelated = { ...previous, id: 'gemma-rag-20260201-010000', groups: [{ ...primary, cohort: 'a'.repeat(64) }] }
const report = { runs: [current, previous, older, unrelated], skipped: 1, limited: true }

test('RAG 回放严格校验轮次、回放组、提示送达、样本统计与用量缺报', async t => {
  let body: unknown
  t.mock.method(globalThis, 'fetch', async () => Response.json(body))
  const signal = new AbortController().signal
  for (const runs of [
    [previous, current], [current, current], [{ ...previous, digest: '1234' }], [{ ...previous, groups: [] }],
    ...[{ cohort: 'invalid' }, { kind: 'other' }, { families: 0 }, { baseline: assisted },
      ...[{ exact: 2 }, { selected: 2 }, { selected: 7 }, { delivered: 1 }, { mean_ms: -1 }, { unknown_usage: 3 }, { known_tokens: 5 }]
        .map(change => ({ assisted: { ...assisted, ...change } })),
    ].map(change => [{ ...previous, groups: [{ ...primary, ...change }] }]),
  ]) {
    body = { ...report, runs }
    await assert.rejects(loadComparison(signal), /读取失败/)
  }
})

test('对比切换只用本机快照，日常接口故障不影响回放，刷新故障不保留旧成绩', async t => {
  const calls: RequestInit[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    if (path !== '/api/rag/comparison') return Response.json([], { status: 503 })
    calls.push(init)
    if (calls.length === 2) return Response.json({ detail: '内部错误' }, { status: 503 })
    return Response.json(calls.length === 1 ? report : { ...report, runs: [current, unrelated] })
  })
  const { page, browser, fire, refresh } = await mountMonitor(t, 'fixture')
  browser.location.hash = '#rag-effects'
  await refresh()
  const table = () => page.all('table').find(el => el.attributes.get('aria-label') === 'RAG 定位对比')!
  const scores = (label: string) => table().all('tr').find(row => row.all('th')[0]?.textContent === label)!
    .all('td').map(td => td.textContent)
  async function choose(column: number, id: string) {
    const field = table().all('select')[column]
    field.value = id
    await fire(field, 'change')
  }
  assert.equal(calls[0].method, 'GET')
  assert.equal(calls[0].mode, 'same-origin')
  assert.equal(calls[0].body, undefined)
  assert.match(page.textContent, /跳过 1 轮无效回放.*读取上限.*统计读取失败/)
  assert.deepEqual(table().all('select').map(el => el.attributes.get('title')), [current.id, previous.id, current.id])
  assert.deepEqual(scores('目标命中率（召回率）'), ['25.0%', '50.0%+25.0', '75.0%+50.0'])
  assert.deepEqual(scores('完整正确率'), ['0.0%', '0.0%0.0', '50.0%+50.0'])
  assert.deepEqual(scores('已知 Token / 缺报次数'), ['650 / 0', '— / 2', '— / 2'])
  await choose(1, older.id)
  assert.deepEqual(scores('完整正确 / 总组数'), ['0 / 2', '1 / 2', '1 / 2'])
  await fire(page.one('button', '低重合改写'))
  assert.match(table().textContent, /暂无同条件轮次/)
  assert.deepEqual(scores('完整正确 / 总组数'), ['0 / 1', '—', '1 / 1'])
  await fire(page.one('button', '候选倒序'))
  assert.deepEqual(scores('精确率'), ['—', '—', '—'])
  assert.deepEqual(scores('命中 / 选出 / 应命中'), ['0 / 0 / 2', '—', '0 / 0 / 2'])
  await choose(1, previous.id)
  assert.deepEqual(scores('完整正确 / 总组数'), ['0 / 2', '1 / 2', '0 / 2'])
  assert.equal(calls.length, 1)
  await fire(page.one('button', '刷新对比'))
  assert.match(page.textContent, /RAG 定位对比读取失败/)
  assert.doesNotMatch(page.textContent, /内部错误|目标命中率/)
  await fire(page.one('button', '刷新对比'))
  assert.match(page.textContent, /所选轮次已不可用/)
  assert.deepEqual(scores('完整正确 / 总组数'), ['0 / 2', '—', '1 / 2'])
})
