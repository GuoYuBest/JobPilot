import assert from 'node:assert/strict'
import { test } from 'node:test'
import { bankIssue, exportExamples, fileLimit, findQuestions, splitKeywords, upsert } from './question-bank.ts'
import { isLibrary, previewQuestions, readLibrary, saveLibrary, type Dataset } from './quiz-api.ts'

const first = { id: 'a', question: '如何验证菜单？', answer: '核对标题。', category: '页面', keywords: [], source: '' }
const second = { id: 'b', question: '如何验证 API？', answer: '<tag>\n答案(1)', category: '接口',
  keywords: ['答案|回答', '标签'], source: '验收案例' }
const bank: Dataset = { id: 'test', name: '回归题库', questions: [first, second] }
const library = { revision: 1, banks: [bank] }

test('校验本地题库与版本，拒绝重复编号、缺少答案和损坏的评分要点', () => {
  assert.ok(isLibrary(library))
  assert.ok(isLibrary({ ...library, banks: [{ ...bank, questions: [] }] }))
  assert.ok(!isLibrary({ ...library, revision: 0 }))
  assert.ok(!isLibrary({ ...library, banks: [bank, bank] }))
  for (const questions of [
    [null], [first, first], [{ ...first, id: '../invalid' }], [{ ...first, question: '   ' }],
    [{ ...first, answer: null }], [{ ...first, keywords: [5] }], Array(201).fill(first),
    [{ ...first, keywords: ['保存；核对'] }], [{ ...first, keywords: ['保存\n核对'] }],
  ]) assert.ok(!isLibrary({ ...library, banks: [{ ...bank, questions }] }))
})

test('搜索题面、标准答案和原始题号，分类筛选无结果不沿用旧答案', () => {
  assert.equal(findQuestions(bank.questions, '如何', second.id).index, 1)
  for (const term of [' aPI ', '答案(1)', '<tag>', '#02']) {
    const filtered = findQuestions(bank.questions, term, first.id)
    assert.equal(filtered.matches.length, 1)
    assert.equal(filtered.current.id, second.id)
    assert.equal(filtered.current.number, 2)
  }
  assert.equal(findQuestions(bank.questions, '', first.id, '接口').current.number, 2)
  assert.equal(findQuestions(bank.questions, '#2', first.id, '页面').current, undefined)
  for (const term of ['missing', '#0', '#3']) assert.equal(findQuestions(bank.questions, term).current, undefined)
  assert.equal(findQuestions([], '').current, undefined)
})

test('按开发和业务场景叠加案例类型筛选，保留题号，普通来源不冒充场景', () => {
  const items = [
    { ...first, source: '模拟·业务·岗位采集', category: '正常案例' },
    { ...second, source: '模拟·开发·岗位列表', category: '正常案例' },
    { ...first, id: 'other', source: '业务案例', category: '正常案例' },
  ]
  assert.equal(findQuestions(items, '', first.id, '正常案例', '业务').matches.length, 1)
  assert.equal(findQuestions(items, 'API', first.id, '', '开发').current.number, 2)
  assert.equal(findQuestions(items, '', first.id, '负面案例', '业务').current, undefined)
})

test('编辑保留编号和原始顺序，导入提示重复题面、重复库名及容量上限', () => {
  const changed = { ...first, answer: '新答案' }
  assert.deepEqual(upsert(bank.questions, changed), [changed, second])
  assert.deepEqual(upsert([first], second), bank.questions)
  assert.notEqual(first.answer, changed.answer)
  assert.equal(bankIssue([bank], bank), '')
  assert.match(bankIssue([bank], { ...bank, id: 'other', name: '回归 题库' }), /名称已存在/)
  assert.match(bankIssue([bank], { ...bank, questions: [...bank.questions, { ...first, question: '如何验证ａｐｉ?' }] }), /重复/)
  assert.match(bankIssue([], { ...bank, questions: Array(201).fill(first) }), /200/)
  assert.match(bankIssue(Array(20).fill(bank), { ...bank, id: 'new' }), /20/)
})

test('200 道长题的 JSONL 导出可整库回导', () => {
  const questions = Array.from({ length: 200 }, (_, index) => ({
    ...first, id: String(index), question: '题'.repeat(997) + index, answer: '答'.repeat(2000),
    category: '类'.repeat(32), source: '源'.repeat(120),
    keywords: Array.from({ length: 12 }, (_, n) => '词'.repeat(78) + n),
  }))
  const size = new Blob([exportExamples(questions)]).size
  assert.ok(size > 2 * 1024 * 1024 && size <= fileLimit)
})

test('导出 JSONL 仅保留 LangSmith 样例字段，换行和分组原样保留', () => {
  assert.deepEqual(splitKeywords('答案|回答； 标签 \n问题; '), ['答案|回答', '标签', '问题'])
  const lines = exportExamples(bank.questions).split('\n')
  assert.equal(lines.length, 2)
  assert.deepEqual(JSON.parse(lines[1]), {
    inputs: { question: second.question }, outputs: { answer: second.answer },
    metadata: { category: second.category, keywords: second.keywords, source: second.source },
  })
})

test('同源读取和预检不写库，保存携带版本且冲突不重试', async t => {
  const { signal } = new AbortController()
  const calls: [string, RequestInit][] = []
  let response = Response.json(library)
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    calls.push([path, options])
    return response
  })
  assert.deepEqual(await readLibrary(signal), library)
  response = Response.json({ questions: bank.questions })
  assert.deepEqual(await previewQuestions('jsonl', '样例'), bank.questions)
  response = Response.json({ detail: '题库已更新，请刷新' }, { status: 409 })
  await assert.rejects(saveLibrary(library), /已更新/)
  assert.deepEqual(calls.map(([url, options]) => [url, options.method]), [
    ['/api/datasets', 'GET'], ['/api/datasets/preview', 'POST'], ['/api/datasets', 'POST'],
  ])
  assert.deepEqual(JSON.parse(String(calls[1][1].body)), { format: 'jsonl', text: '样例' })
  assert.deepEqual(JSON.parse(String(calls[2][1].body)), library)
  for (const [, options] of calls) {
    assert.equal(options.mode, 'same-origin')
    assert.equal(options.cache, 'no-store')
    assert.equal(options.redirect, 'error')
  }
  for (response of [Response.json({}, { status: 503 }), Response.json({}), new Response('<html>')]) {
    await assert.rejects(readLibrary(signal))
  }
})
