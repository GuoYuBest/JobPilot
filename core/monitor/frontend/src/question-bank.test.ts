import assert from 'node:assert/strict'
import { test } from 'node:test'
import { findQuestions, isBank, readBank, type Bank } from './question-bank.ts'

const first = { id: 'aa000001-0000-4000-8000-000000000001', question: 'Test Q', answer: null }
const second = { id: 'bb000002-0000-4000-8000-000000000002', question: 'Test Q', answer: ' <tag>\nA(1) ' }
const bank: Bank = {
  name: 'LangChain Docs Q&A',
  source_url: 'https://smith.langchain.com/public/452ccafc-18e1-4314-885b-edd735f17b9d/d',
  imported_at: '2026-12-17T04:00:11.123456Z',
  questions: [first, second],
}

test('允许空题库、同题不同编号和缺失答案，拒绝无效来源、时间、编号和字段', () => {
  assert.ok(isBank(bank))
  assert.ok(isBank({ ...bank, questions: [] }))
  for (const change of [
    { name: '其他题库' }, { source_url: 'https://example.org/' }, { imported_at: 'bad' },
    { imported_at: '2026-12-17T12:00:00+08:00' }, { questions: {} }, { questions: [null] },
    { questions: [first, { ...second, id: first.id.toUpperCase() }] },
    { questions: [{ ...first, id: 'invalid' }] }, { questions: [{ ...first, question: '   ' }] },
    { questions: [{ ...first, answer: {} }] }, { questions: [{ ...first, answer: undefined }] },
  ]) assert.ok(!isBank({ ...bank, ...change }))
})

test('搜索题目、答案和原始题号，选中项随筛选变化，结果为空不沿用旧答案', () => {
  const all = findQuestions(bank.questions, ' tEsT ', second.id)
  assert.equal(all.matches.length, 2)
  assert.equal(all.index, 1)
  assert.equal(all.current.answer, second.answer)
  for (const term of [' a(1) ', '<tag>', '#02']) {
    const filtered = findQuestions(bank.questions, term, first.id)
    assert.equal(filtered.matches.length, 1)
    assert.equal(filtered.index, 0)
    assert.equal(filtered.current.id, second.id)
    assert.equal(filtered.current.number, 2)
  }
  assert.equal(findQuestions(bank.questions, '#1', second.id).current.answer, null)
  for (const term of ['missing', '#0', '#3']) {
    assert.equal(findQuestions(bank.questions, term, second.id).current, undefined)
  }
  assert.equal(findQuestions([], '').current, undefined)
})

test('只读同源题库一次，禁止重定向和缓存，区分未导入、损坏、旧服务与错误响应', async t => {
  const { signal } = new AbortController()
  let response = Response.json(bank)
  const mock = t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    assert.equal(url, '/api/question-bank')
    assert.deepEqual(options, { method: 'GET', mode: 'same-origin', cache: 'no-store', redirect: 'error', signal })
    return response
  })
  assert.deepEqual(await readBank(signal), bank)
  assert.equal(mock.mock.callCount(), 1)
  response = Response.json({ detail: '尚未导入本地题库。' }, { status: 404 })
  assert.equal(await readBank(signal), 'missing')
  response = Response.json({}, { status: 503 })
  assert.equal(await readBank(signal), 'unavailable')
  for (response of [Response.json({ detail: 'Not Found' }, { status: 404 }),
    new Response(null, { status: 403 }), Response.json({}), new Response('<html>')]) {
    await assert.rejects(readBank(signal))
  }
})
