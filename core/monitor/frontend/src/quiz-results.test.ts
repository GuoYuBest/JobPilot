import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import { isLibrary, isQuizRuns, type Dataset, type Library, type QuizRuns, type Result, type Run } from './quiz-api.ts'
import { latestComparison, quizPollDelay, quizStats, quizTrend, sameRubric } from './quiz-results.ts'

const bank: Dataset = {
  id: 'test-bank', name: '模拟题库',
  questions: [
    { id: 'q1', category: '分类甲', question: '第一问', answer: '甲或乙，还有丙', keywords: ['甲|乙', '丙'], source: '模拟记录' },
    { id: 'q2', category: '分类甲', question: '第二问', answer: '答案二', keywords: [], source: '' },
    { id: 'q3', category: '分类乙', question: '第三问', answer: '答案三', keywords: [], source: '' },
  ],
}
const results: Result[] = [
  { ...bank.questions[0], actual: '<b>甲</b>', passed: false, score: 0.5, missing: ['丙'], elapsed_ms: 20 },
  { ...bank.questions[1], actual: '答案二', passed: true, score: 1, missing: [], elapsed_ms: 50 },
  { ...bank.questions[2], actual: '不同', passed: false, score: 0, missing: [], elapsed_ms: 80 },
]
const latest: Run = {
  id: 'latest', started: '2026-01-12T00:00:00Z', bank_id: bank.id, bank_name: bank.name,
  revision: 12, model: '模拟模型', sdk_version: '0.16.12', elapsed_ms: 180, results,
}
const earlier = { ...latest, id: 'earlier', revision: 11, started: '2026-01-11T00:00:00Z' }

test('题库和答题记录拒绝重复编号、异常进度、矛盾分数和缺少回答', () => {
  const report = { active: null, error: null, runs: [latest] }
  assert.ok(isLibrary({ revision: 1, banks: [bank] }))
  assert.ok(isQuizRuns(report))
  const history = Array.from({ length: 54 }, (_, i) => ({ ...latest, id: String(i), comparison_id: i ? 'ab-1' : null }))
  assert.ok(isQuizRuns({ ...report, runs: history }))
  assert.ok(!isQuizRuns({ ...report, runs: [...history, latest] }))
  assert.ok(!isQuizRuns({ ...report, runs: [{ ...latest, comparison_id: 'bad id' }] }))
  assert.ok(!isQuizRuns({ ...report, runs: [{ ...latest, prompt_version: 0 }] }))
  assert.ok(!isLibrary({ revision: 1, banks: [bank, bank] }))
  assert.ok(!isQuizRuns({ ...report, active: { bank_id: bank.id, done: 4, total: 3 } }))
  for (const fields of [{ actual: '' }, { score: 1 }, { passed: true }, { missing: ['未知要点'] }]) {
    assert.ok(!isQuizRuns({ ...report, runs: [{ ...latest, results: [{ ...results[0], ...fields }] }] }))
  }
})

test('从答题明细回到同库同题，保留对应标准答案', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string) => {
    if (path === '/api/tasks') return Response.json([])
    if (path === '/api/datasets') return Response.json({ revision: 12, banks: [bank] })
    return Response.json({ active: null, error: null, runs: [latest] })
  })
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  async function navigate(hash: string) {
    await act(async () => {
      browser.location.hash = hash
      browser.dispatchEvent(new Event('hashchange'))
    })
  }
  await navigate('#quiz')
  const target = page.all('a').filter(link => link.textContent === '到题库查看当前题目')[1]
  await fire(target)
  await navigate(target.attributes.get('href')!)
  const detail = page.all('article').find(item => item.attributes.get('aria-label') === '题目详情')!
  assert.match(detail.textContent, /第二问/)
  assert.match(detail.textContent, /答案二/)
})

test('分类通过率与逐题等权平均分分开，未覆盖要点和零分可区分', () => {
  assert.deepEqual(quizStats(results), {
    total: 3, passed: 1, failed: 2, partial: 1, zero: 1, average: 50, groups: [
      { category: '分类乙', passed: 0, total: 1 },
      { category: '分类甲', passed: 1, total: 2 },
    ],
  })
  assert.equal(quizStats([]).average, null)
})

test('同模型趋势按编号核对每题快照，排除题面、分类、答案、要点和模型变化', () => {
  assert.ok(sameRubric(bank.questions, [...results].reverse()))
  assert.ok(!sameRubric(bank.questions.slice(1), results))
  const changed = [{ answer: '新答案' }, { category: '分类丙' }, { keywords: ['甲'] }, { question: '新题目' }, { id: 'new' }]
  const runs = [
    latest, { ...latest, bank_id: 'other' }, earlier, { ...latest, model: '另一模型' },
    { ...latest, id: 'other-prompt', prompt_version: 2 },
    ...changed.map(fields => ({ ...earlier, results: [{ ...results[0], ...fields }, ...results.slice(1)] })),
  ]
  assert.deepEqual(quizTrend(runs, latest).map(item => item.id), ['earlier', 'latest'])
  assert.equal(runs[0], latest)
})

const tasks = Array.from({ length: 8 }, (_, i) => ({
  ...bank, id: `p${i < 4 ? 0 : 1}-task${i}`, name: '任务集' + i,
}))
const comparisonRuns = ['甲', '乙', '丙'].flatMap(model => tasks.map(task => ({
  ...latest, model, id: task.id + model.charCodeAt(0), comparison_id: 'abc', bank_id: task.id,
  results: results.map(row => ({ ...row, actual: model + task.name + row.id })),
})))

test('组间空闲仅短时轮询未完成的同轮对比，完整、错误或超时后停止', () => {
  const now = Date.parse(latest.started) + latest.elapsed_ms + 1000
  const idle = { active: null, error: null, runs: [latest] }
  const gap = { ...idle, runs: [latest, ...comparisonRuns.slice(1), comparisonRuns[1]] }
  assert.equal(quizPollDelay(idle, now), 0)
  assert.equal(quizPollDelay({ ...idle, active: { bank_id: bank.id, done: 0, total: 3 } }, now), 1500)
  assert.equal(quizPollDelay(gap, now), 3000)
  assert.equal(quizPollDelay(gap, now + 120000), 0)
  assert.equal(quizPollDelay({ ...gap, error: '中断' }, now), 0)
  assert.equal(quizPollDelay({ ...idle, runs: comparisonRuns }, now), 0)
})

test('多模型只聚合同轮同标准记录，重复记录不双计，残缺轮次不用其他历史补齐', () => {
  assert.equal(latestComparison(tasks, [latest]), null)
  const full = latestComparison(tasks, [latest, ...comparisonRuns, comparisonRuns[0]])!
  assert.ok(full.complete)
  assert.equal(full.completed, 24)
  assert.equal(full.total, 24)
  for (const row of full.rows) {
    assert.equal(row.all.average, 50)
    assert.equal(row.all.passed, 8)
    assert.equal(row.exact.passed, 8)
    assert.equal(row.exact.total, 16)
    assert.equal(row.open.average, 50)
    assert.equal(row.elapsed, 8 * latest.elapsed_ms)
  }
  const newer = { ...comparisonRuns[1], comparison_id: 'newer' }
  const partial = latestComparison(tasks, [newer, ...comparisonRuns])!
  assert.equal(partial.completed, 1)
  assert.equal(partial.complete, false)
  for (const fields of [{ sdk_version: '0.99' }, { revision: 99 }, { prompt_version: 3 },
    { results: [{ ...results[0], answer: '改动标准答案' }, ...results.slice(1)] }]) {
    const edited = [{ ...comparisonRuns[0], ...fields }, ...comparisonRuns.slice(1)]
    assert.ok(latestComparison(tasks, edited)?.mismatch)
  }
  assert.ok(latestComparison(tasks.slice(1), comparisonRuns)?.mismatch)
})

test('对比未齐只显示进度，选择模型后切换任务集仍显示同轮该模型的明细', async t => {
  let runs = [comparisonRuns[0]]
  const posts: string[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, opts: RequestInit = {}) => {
    if (opts.method === 'POST') posts.push(path)
    if (path === '/api/tasks') return Response.json([])
    if (path === '/api/datasets') return Response.json({ revision: 12, banks: tasks })
    return Response.json({ active: null, error: null, runs })
  })
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#quiz'
    browser.dispatchEvent(new Event('hashchange'))
  })
  const comparison = () => page.all('section').find(n => n.attributes.get('aria-label') === '本轮模型对比')!
  assert.match(comparison().textContent, /1 \/ 24 组/)
  assert.doesNotMatch(comparison().textContent, /%/)
  runs = comparisonRuns
  await fire(page.one('button', '刷新结果'))
  assert.match(comparison().textContent, /8 题 · 33.3%/)
  assert.match(comparison().textContent, /8\/16 · 50.0%/)
  assert.match(comparison().textContent, /50.0% · 8 题/)
  await fire(comparison().one('button', '乙'))
  await fire(page.one('button', '任务集41 / 3'))
  assert.equal(comparison().one('button', '乙').attributes.get('aria-pressed'), 'true')
  assert.ok(page.one('p', '乙任务集4q1'))
  assert.deepEqual(posts, [])
})

test('任务评测集按最新快照分别显示结果、待测和题目更新，切换不启动评测', async t => {
  const banks = [
    { ...bank, id: 'p0-test', name: 'P0 · 意图识别' },
    { ...bank, id: 'p1-logs', name: 'P1 · 日志分析' },
    { ...bank, id: 'p1-risk', name: 'P1 · 风险判断', questions: bank.questions.slice(0, 1) },
    bank,
  ]
  const runs = [{ ...latest, bank_id: 'p0-test' }, { ...earlier, bank_id: 'p1-risk' }]
  const posts: string[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, opts: RequestInit = {}) => {
    if (opts.method === 'POST') posts.push(path)
    if (path === '/api/tasks') return Response.json([])
    if (path === '/api/datasets') return Response.json({ revision: 12, banks })
    return Response.json({ active: null, error: null, runs })
  })
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#quiz'
    browser.dispatchEvent(new Event('hashchange'))
  })
  const board = page.all('section').find(n => n.attributes.get('aria-label') === '中文任务评测集')!
  assert.match(board.textContent, /3 套 · 7 题/)
  assert.match(board.textContent, /意图识别1 \/ 3/)
  assert.match(board.textContent, /风险判断题目已更新/)
  assert.doesNotMatch(board.textContent, /模拟题库/)
  await fire(board.one('button', '日志分析待测 · 3 题'))
  assert.match(page.textContent, /暂无评测记录/)
  await fire(board.one('button', '意图识别1 \/ 3'))
  assert.match(page.textContent, /通过率33.3%/)
  assert.deepEqual(posts, [])
})

test('答题页仅主动启动一次，进度、结果、筛选、历史、异常和归档题库可区分', async t => {
  let library: Library = { revision: 12, banks: [bank] }
  let data: QuizRuns = { active: null, error: null, runs: [] }
  const posts: unknown[] = []
  let disconnected = false
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    if (path === '/api/tasks') return Response.json([])
    if (path === '/api/datasets') return Response.json(library)
    if (path !== '/api/quiz-runs') return new Response(null, { status: 404 })
    if (options.method === 'POST') {
      posts.push(JSON.parse(String(options.body)))
      data = { ...data, active: { bank_id: bank.id, done: 1, total: 3 } }
    }
    return disconnected ? new Response(null, { status: 503 }) : Response.json(data)
  })
  const { page, browser, fire, refresh } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#quiz'
    browser.dispatchEvent(new Event('hashchange'))
  })
  const panel = () => page.all('main').find(node => node.attributes.get('class') === 'quiz-results')!
  const update = () => fire(panel().one('button', '刷新结果'))
  assert.match(panel().textContent, /暂无评测记录/)
  assert.equal(document.title, '答题评测 · JobPilot')
  assert.equal(panel().one('a', '管理题库').attributes.get('href'), '#questions')
  assert.equal(posts.length, 0)
  await fire(panel().one('button', '开始评测'), 'click', 2)
  assert.deepEqual(posts, [{ revision: 12, bank_id: bank.id }])
  assert.match(panel().textContent, /正在评测.*1 \/ 3 题/)
  assert.ok(panel().one('button', '评测中…').attributes.has('disabled'))
  data = { active: null, error: null, runs: [latest] }
  await update()
  assert.match(panel().textContent, /通过率33.3%/)
  assert.match(panel().textContent, /得分分布/)
  assert.match(panel().textContent, /未命中 1 项/)
  assert.ok(panel().one('p', '<b>甲</b>'))
  assert.equal(panel().all('details').length, 3)
  assert.equal(panel().all('details')[1].one('a', '到题库查看当前题目').attributes.get('href'), '#questions')
  await fire(panel().one('button', '只看未通过'))
  assert.equal(panel().all('details').length, 2)
  await fire(panel().all('button').find(node => node.textContent.startsWith('分类甲'))!)
  assert.equal(panel().one('details').one('h3').textContent, '第一问')
  library = { revision: 13, banks: [{ ...bank, questions: bank.questions.slice(1) }] }
  data = { active: null, error: null, runs: [latest, earlier] }
  await update()
  assert.match(panel().textContent, /评分标准不同/)
  assert.match(panel().textContent, /通过率趋势/)
  disconnected = true
  await update()
  assert.match(panel().textContent, /读取评测记录失败/)
  assert.match(panel().textContent, /通过率33.3%/)
  disconnected = false
  library = { revision: 14, banks: [] }
  await refresh()
  assert.match(panel().textContent, /仅历史/)
  assert.doesNotMatch(panel().textContent, /到题库查看当前题目/)
  assert.ok(panel().one('button', '开始评测').attributes.has('disabled'))
  assert.equal(posts.length, 1)
})
