import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  InvalidReviewError, loadCandidate, loadCandidates, reviewCandidate,
  type CandidateDetail, type CandidateSummary, type ReviewAction,
} from './candidate-api.ts'

const run = '1'.repeat(32)
const decision = '2'.repeat(32)
const id = `${run}.${decision}`
const version = 'a'.repeat(64)
const signal = new AbortController().signal
const summary: CandidateSummary = {
  id, version, model: 'gemma4:12b', stage: 'de', kind: null, signals: ['repair'],
  state: 'pending', proposed: false, validation: null,
}
const source: CandidateDetail['source'] = {
  run, decision, request_id: 'demo', metadata: { request_id: 'demo', source: 'manual' },
  candidate: { event: 'candidate', decision, stage: 'de', model: summary.model, candidates: ['甲', '乙'] },
  result: {
    event: 'result', decision, called: true, status: 'success', schema: { type: 'object' },
    messages: [{ role: 'system', content: '选材' }, { role: 'user', content: '测试' },
      { role: 'assistant', content: ' {} ' }],
  },
  uses: [{ event: 'use', decision, action: 'applied' }], feedback: {}, signals: summary.signals,
}
const proposal: ReviewAction = {
  version, action: 'propose', author: '甲', reason: '遗漏', answer: '{"review":[2]}',
}
const verify: ReviewAction = {
  version: 'b'.repeat(64), action: 'verify', reviewer: '乙', method: '逐条检查', evidence: '模拟证据',
  independent: true, real_task: true, result: 'passed',
}
const reject: ReviewAction = { version: 'c'.repeat(64), action: 'reject', reviewer: '丙', reason: '撤销' }
const pending: CandidateSummary = { ...summary, proposed: true, version: verify.version }
const approved: CandidateSummary = { ...pending, version: reject.version, state: 'approved', validation: 'passed' }
const detail: CandidateDetail = {
  ...approved, source,
  history: [proposal, verify].map(review => ({ current_source: true, review })),
}

test('候选请求同源、禁用缓存、传递取消信号，编号和三个审核动作只进 JSON 请求体', async t => {
  const list = { count: 1, invalid_requests: 2, items: [summary] }
  const rejected = { ...approved, version: 'd'.repeat(64), state: 'rejected' }
  const results = [list, detail, pending, approved, rejected]
  const calls: unknown[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    calls.push([path, init.method, init.body && JSON.parse(String(init.body))])
    assert.equal(init.signal, signal)
    assert.equal(init.mode, 'same-origin')
    assert.equal(init.cache, 'no-store')
    assert.equal(init.redirect, 'error')
    if (init.body) assert.equal(new Headers(init.headers).get('Content-Type'), 'application/json')
    return Response.json(results.shift())
  })
  assert.deepEqual(await loadCandidates(signal), list)
  assert.deepEqual(await loadCandidate(approved, signal), detail)
  assert.deepEqual(await reviewCandidate(summary, proposal, signal), pending)
  assert.deepEqual(await reviewCandidate(pending, verify, signal), approved)
  assert.deepEqual(await reviewCandidate(approved, reject, signal), rejected)
  assert.deepEqual(calls, [
    ['/api/candidates', 'GET', undefined], ['/api/candidates/detail', 'POST', { id }],
    ...[proposal, verify, reject].map(action => ['/api/candidates/review', 'POST', { id, ...action }]),
  ])
})

test('空列表有效，拒绝计数不一致、重复、明文混入和状态异常', async t => {
  const empty = { count: 0, invalid_requests: 0, items: [] }
  let result: unknown = empty
  t.mock.method(globalThis, 'fetch', async () => Response.json(result))
  assert.deepEqual(await loadCandidates(signal), empty)
  for (result of [
    { ...empty, count: 1 }, { ...empty, invalid_requests: -1 }, { ...empty, count: 2, items: [summary, summary] },
    ...[detail, { ...summary, stage: 'z' }, { ...summary, state: 'approved' }, { ...summary, version: '旧版' }]
      .map(item => ({ ...empty, count: 1, items: [item] })),
  ]) await assert.rejects(loadCandidates(signal), /读取失败/)
})

test('失败调用保留空白原答或缺失答复，拒绝错配来源、消息和异常历史', async t => {
  const failed = { ...source.result, status: 'failed', reason: 'service', messages: source.result.messages.slice(0, 2) }
  const signals = ['failed', 'missing_output']
  const missing = { ...summary, signals, source: { ...source, signals, result: failed }, history: [] }
  let result: unknown = missing
  t.mock.method(globalThis, 'fetch', async () => Response.json(result))
  assert.deepEqual(await loadCandidate(summary, signal), missing)
  const blank = { ...failed, messages: [...failed.messages, { role: 'assistant', content: '  ' }] }
  result = { ...missing, signals: ['failed'], source: { ...source, signals: ['failed'], result: blank } }
  assert.deepEqual(await loadCandidate(summary, signal), result)
  for (result of [
    { ...detail, id: `${run}.${run}` }, { ...detail, source: { ...source, decision: run } },
    { ...detail, source: { ...source, candidate: { ...source.candidate, provided: [{}] } } },
    { ...detail, source: { ...source, candidate: { ...source.candidate, originals: ['缺项'] } } },
    { ...detail, source: { ...source, result: { ...source.result, messages: failed.messages } } },
    { ...detail, source: { ...source, result: { ...source.result, decision: run } } },
    { ...detail, history: [{ current_source: true, review: { ...verify, independent: false } }] },
  ]) await assert.rejects(loadCandidate(summary, signal), /读取失败/)
})

test('未通过与暂无法判断的核验分别返回拒绝与待审核', async t => {
  let response: CandidateSummary
  t.mock.method(globalThis, 'fetch', async () => Response.json(response))
  for (const result of ['failed', 'unknown'] as const) {
    response = { ...approved, validation: result, state: result === 'failed' ? 'rejected' : 'pending' }
    const action: ReviewAction = { ...verify, result, real_task: false, independent: false }
    assert.deepEqual(await reviewCandidate(pending, action, signal), response)
  }
})

test('仅 413 和 422 可继续编辑，网络中断、错号、原版本、错误状态和无效回执均不重发或回显正文', async t => {
  const replies = [
    new Response('模拟原文', { status: 413 }), Response.json({ detail: '模拟原文' }, { status: 422 }),
    Response.json({ detail: '模拟原文' }, { status: 409 }), Response.json({ detail: '模拟原文' }, { status: 503 }),
    Response.json({ ...pending, id: `${decision}.${run}` }), Response.json({ ...pending, version }),
    Response.json(approved), Response.json(pending, { status: 202 }), new Response('模拟原文'), null,
  ]
  let calls = 0
  t.mock.method(globalThis, 'fetch', async () => {
    const reply = replies[calls++]
    if (!reply) throw new Error('模拟原文')
    return reply
  })
  for (const [i] of replies.entries()) {
    await assert.rejects(reviewCandidate(summary, proposal, signal), (error: Error) => {
      assert.equal(error instanceof InvalidReviewError, i < 2)
      assert.doesNotMatch(error.message, /模拟原文/)
      if (i >= 2) assert.match(error.message, /刷新/)
      return true
    })
    assert.equal(calls, i + 1)
  }
})

test('桌面旁路仅支持 B，列表、明细、用材证据和审核回执须匹配同一来源', async t => {
  const row: CandidateSummary = { ...summary, stage: 'b', origin: 'desktop', signals: [] }
  const desktop = { used: [2, 1], outside: true, development: '开发', testing: '测试', review: '审查' }
  const trace = {
    ...source, metadata: { ...source.metadata, source: 'desktop' },
    candidate: { ...source.candidate, stage: 'b' },
    result: { ...source.result, messages: [...source.result.messages.slice(0, 2), { role: 'assistant', content: '[]' }] },
    feedback: { desktop }, uses: [], signals: [],
  }
  const item = { ...row, source: trace, history: [] }
  const list = { count: 1, invalid_requests: 0, items: [row] }
  let result: unknown = list
  t.mock.method(globalThis, 'fetch', async () => Response.json(result))
  assert.deepEqual(await loadCandidates(signal), list)
  for (const bad of [{ stage: 'd' }, { origin: 'other' }, { source: trace }]) {
    result = { ...list, items: [{ ...row, ...bad }] }
    await assert.rejects(loadCandidates(signal), /读取失败/)
  }
  result = item
  assert.deepEqual(await loadCandidate(row, signal), item)
  await assert.rejects(loadCandidate(summary, signal), /读取失败/)
  for (const bad of [
    { used: [1, 1] }, { used: [0] }, { used: [3] }, { used: [true] }, { used: [1.5] },
    { outside: 0 }, { testing: ' ' }, { review: '换\n行' }, { development: '文'.repeat(501) },
  ]) {
    result = { ...item, source: { ...trace, feedback: { desktop: { ...desktop, ...bad } } } }
    await assert.rejects(loadCandidate(row, signal), /读取失败/)
  }
  for (const bad of [{ metadata: source.metadata }, { feedback: {} }]) {
    result = { ...item, source: { ...trace, ...bad } }
    await assert.rejects(loadCandidate(row, signal), /读取失败/)
  }
  for (const bad of [{ metadata: trace.metadata }, { feedback: trace.feedback }]) {
    result = { ...detail, source: { ...source, ...bad } }
    await assert.rejects(loadCandidate(approved, signal), /读取失败/)
  }
  result = { ...pending, stage: 'b' }
  await assert.rejects(reviewCandidate(row, proposal, signal), /结果未知/)
  result = { ...row, proposed: true, version: verify.version }
  await assert.rejects(reviewCandidate(summary, proposal, signal), /结果未知/)
})
