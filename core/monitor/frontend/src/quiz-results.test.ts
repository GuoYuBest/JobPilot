import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import { deleteComparisonModel, isLibrary, isQuizRuns, startJudge, type Dataset, type Library, type QuizRuns, type Result, type Run } from './quiz-api.ts'
import { judgeStats, latestComparison, quizPollDelay, quizStats, quizTrend, sameRubric } from './quiz-results.ts'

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
const grade = { id: 'q1', score: 1 as const, reason: '覆盖要求 <b>原文</b>', evidence: '甲' }
const judge = {
  model: '测试评审员', version: 1, started: '2026-01-12T10:00:00.123456+00:00', elapsed_ms: 500, results: [grade],
}
const progress = { bank_id: bank.id, judge_run_id: earlier.id, done: 0, total: 1 }

test('评审逐题匹配本次开放题，校验分档、中文理由、原文证据及对应的进度', () => {
  const state = { active: null, error: null, runs: [{ ...earlier, judge }] }
  assert.ok(isQuizRuns(state))
  assert.ok(isQuizRuns({ ...state, runs: [{ ...earlier, judge: null }], active: progress }))
  const more = { ...results[0], id: 'other', actual: '乙' }
  const two = { ...earlier, results: [...results, more] }
  const other = { ...grade, id: 'other', evidence: '乙' }
  for (const [items, valid] of [
    [[other, grade], true], [[grade, grade], false], [[grade], false], [[{ ...other, evidence: '甲' }, grade], false],
  ] as const) {
    assert.equal(isQuizRuns({ ...state, runs: [{ ...two, judge: { ...judge, results: items } }] }), valid)
  }
  for (const changes of [
    { score: 0.75 }, { score: true }, { id: 'q2', evidence: '答案二' },
    { evidence: '伪造' }, { evidence: ' ' }, { reason: 'ok' }, { reason: '中'.repeat(401) },
  ]) {
    const invalid = { ...judge, results: [{ ...grade, ...changes }] }
    assert.ok(!isQuizRuns({ ...state, runs: [{ ...earlier, judge: invalid }] }))
  }
  for (const fields of [{ started: '2026-01-12' }, { started: '2026-02-30T00:00:00Z' },
    { elapsed_ms: -1 }, { model: '' }, { version: 0 }]) {
    assert.ok(!isQuizRuns({ ...state, runs: [{ ...earlier, judge: { ...judge, ...fields } }] }))
  }
  assert.ok(!isQuizRuns({ ...state, active: progress }))
  for (const fields of [{ judge_run_id: 'unknown' }, { bank_id: 'other' }, { total: 2 }]) {
    assert.ok(!isQuizRuns({ ...state, runs: [earlier], active: { ...progress, ...fields } }))
  }
})

test('评审回执必须为对应记录的 202，丢失、错发或未受理均不重发', async t => {
  let status = 200
  let id = earlier.id
  const mock = t.mock.method(globalThis, 'fetch', async () => Response.json({
    runs: [latest, earlier], active: { ...progress, judge_run_id: id }, error: null,
  }, { status }))
  await assert.rejects(startJudge(earlier.id), /评审提交结果未知/)
  status = 202
  id = latest.id
  await assert.rejects(startJudge(earlier.id), /评审提交结果未知/)
  mock.mock.mockImplementationOnce(async () => { throw new Error('模拟中断') })
  await assert.rejects(startJudge(earlier.id), /不会自动重发/)
  mock.mock.mockImplementationOnce(async () => Response.json({ detail: '本条记录已评审' }, { status: 409 }))
  await assert.rejects(startJudge(earlier.id), /本条记录已评审/)
  assert.equal(mock.mock.callCount(), 4)
})

test('综合分按题等权，语义半分不通过，仅统计是否通过的分歧', () => {
  const graded = { ...earlier, judge }
  assert.deepEqual(judgeStats([graded]), {
    open: 1, reviewed: 1, mismatch: false,
    semantic: { average: 100, passed: 1, differences: 1 },
    combined: { average: 200 / 3, passed: 2, total: 3 },
  })
  const half = { ...judge, results: [{ ...grade, score: 0.5 as const }] }
  const exact = { ...latest, results: results.slice(1) }
  assert.deepEqual(judgeStats([exact]).combined, { average: 50, passed: 1, total: 2 })
  assert.deepEqual(judgeStats([exact, { ...earlier, judge: half }]), {
    open: 1, reviewed: 1, mismatch: false,
    semantic: { average: 50, passed: 0, differences: 0 },
    combined: { average: 50, passed: 2, total: 5 },
  })
  assert.equal(judgeStats([graded, latest]).combined, null)
  assert.equal(judgeStats([graded, latest]).semantic, null)
  assert.equal(judgeStats([exact]).semantic, null)
})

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

test('同轮每模型独立统计评审覆盖，缺失、评审模型或版本不一致均不报综合分', () => {
  const report = { ...judge, results: [{ ...grade, evidence: 'q1' }] }
  const mixed = comparisonRuns.map((run, i) => ({ ...run, judge: i < 10 ? report : null }))
  const summary = latestComparison(tasks, mixed)!
  const byModel = (name: string) => summary.rows.find(item => item.model === name)!
  assert.equal(byModel('甲').all.average, 50)
  assert.deepEqual(byModel('甲').judging.combined, { average: 1600 / 24, passed: 16, total: 24 })
  assert.equal(byModel('乙').judging.reviewed, 2)
  assert.equal(byModel('乙').judging.combined, null)
  assert.equal(byModel('丙').judging.reviewed, 0)
  for (const fields of [{ model: '另一位评审员' }, { version: 2 }]) {
    const edited = [{ ...mixed[0], judge: { ...report, ...fields } }, ...mixed.slice(1)]
    const row = latestComparison(tasks, edited)!.rows.find(item => item.model === '甲')!
    assert.ok(row.judging.mismatch)
    assert.equal(row.judging.combined, null)
    assert.equal(row.all.average, 50)
  }
})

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
  let runs: Run[] = [comparisonRuns[0]]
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
  const report = { ...judge, results: [{ ...grade, evidence: 'q1' }] }
  runs = comparisonRuns.map((run, i) => ({ ...run, judge: i < 10 ? report : null }))
  await fire(page.one('button', '刷新结果'))
  assert.match(comparison().textContent, /8 题 · 33.3%/)
  assert.match(comparison().textContent, /8\/16 · 50.0%/)
  assert.match(comparison().textContent, /50.0% · 8 题/)
  assert.match(comparison().textContent, /已评 2 \/ 8 道开放题/)
  assert.match(comparison().textContent, /100.0 · 8 题66.7 · 16 \/ 24/)
  await fire(comparison().one('button', '甲'))
  assert.ok(page.one('button', '查看分歧'))
  assert.ok(page.one('button', '任务集42 / 3'))
  assert.match(page.textContent, /综合得分分布.*通过 2 题部分正确 0 题零分 1 题/)
  await fire(comparison().one('button', '乙'))
  await fire(page.one('button', '任务集41 / 3'))
  assert.equal(comparison().one('button', '乙').attributes.get('aria-pressed'), 'true')
  assert.ok(page.one('p', '乙任务集4q1'))
  assert.ok(page.one('button', 'Codex 评审'))
  runs = runs.map(run => run.model === '乙' ? { ...run, judge: { ...report, version: 2 } } : run)
  await fire(page.one('button', '刷新结果'))
  assert.match(comparison().textContent, /评审标准版本不一致/)
  assert.doesNotMatch(comparison().textContent, /66.7 · 16 \/ 24/)
  assert.match(comparison().textContent, /8 题 · 33.3%/)
  assert.deepEqual(posts, [])
})

test('删除回执须核对指定模型、轮次和数量，状态不明不自动重发', async t => {
  const ok = { comparison_id: 'abc', model: '甲', deleted: 8 }
  const replies = [Response.json({ ...ok, deleted: 24 }), Response.json({ ...ok, comparison_id: 'old' }),
    Response.json({ ...ok, model: '乙' }), Response.json(ok, { status: 202 })]
  const mock = t.mock.method(globalThis, 'fetch', async () => replies.shift()!)
  for (let i = 1; i <= 4; i++) {
    await assert.rejects(deleteComparisonModel({ id: 'abc', model: '甲', records: comparisonRuns.slice(0, 8) }), /删除结果未知/)
    assert.equal(mock.mock.callCount(), i)
  }
})

test('只有服务端确认删除后才缩减轮次，原始残缺轮次仍不汇总', () => {
  const runs = comparisonRuns.slice(8)
  const data = { active: null, error: null, runs }
  const now = Date.parse(latest.started) + latest.elapsed_ms + 10
  assert.ok(!latestComparison(tasks, runs)?.complete)
  assert.equal(quizPollDelay(data, now), 3000)
  assert.ok(isQuizRuns({ ...data, comparison_size: 16 }))
  assert.ok(!isQuizRuns({ ...data, comparison_size: 8 }))
  assert.ok(!isQuizRuns({ ...data, comparison_size: '16' }))
  assert.equal(quizPollDelay({ ...data, comparison_size: 16 }, now), 0)
  assert.ok(latestComparison(tasks, runs, 16)?.complete)
  assert.ok(!latestComparison(tasks, runs.slice(1), 16)?.complete)
})

test('逐行删除只提交目标模型，保护当前选择、其他模型的评审及普通记录', async t => {
  const ordinary = { ...latest, bank_id: tasks[0].id, model: '单独评测' }
  const report = { ...judge, results: [{ ...grade, evidence: 'q1' }] }
  const batch = comparisonRuns.map((run, i) => i === 0 || run.model === '丙' ? { ...run, judge: report } : run)
  let data: QuizRuns = { active: { bank_id: ordinary.bank_id, done: 1, total: 3 },
    error: null, runs: [...batch, ordinary] }
  const posts: unknown[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit = {}) => {
    if (path === '/api/tasks') return Response.json([])
    if (path === '/api/datasets') return Response.json({ revision: 12, banks: tasks })
    if (options.method !== 'POST') return Response.json(data)
    const body = JSON.parse(String(options.body))
    posts.push([path, options.mode, body])
    if (posts.length === 1) return Response.json({ detail: '对比已变化' }, { status: 409 })
    data = { ...data, runs: data.runs.filter(run => run.model !== body.model),
      comparison_size: posts.length === 2 ? 16 : posts.length === 3 ? 8 : undefined }
    return Response.json({ comparison_id: 'abc', model: body.model, deleted: 8 })
  })
  const { page, browser, fire, refresh } = await mountMonitor(t, 'fixture')
  const prompts: string[] = []
  t.mock.method(browser, 'confirm', (text = '') => {
    prompts.push(text)
    return prompts.length > 1
  })
  await act(async () => {
    browser.location.hash = '#quiz'
    browser.dispatchEvent(new Event('hashchange'))
  })
  const remove = (model: string) => page.all('button').find(node =>
    node.attributes.get('aria-label') === '删除 ' + model + ' 的本轮评测记录')!
  assert.doesNotMatch(page.textContent, /删除本轮对比/)
  assert.ok(remove('甲').attributes.has('disabled'))
  data = { ...data, active: null }
  await fire(page.one('button', '刷新结果'))
  await fire(page.one('button', '乙'))
  await fire(page.one('button', '任务集01 / 3'))
  await fire(remove('甲'))
  assert.equal(posts.length, 0)
  for (const keyword of ['无法撤销', '8 组', '24 份回答', '1 条 Codex 评分', 'abc', '「甲」', '不卸载本机模型']) {
    assert.ok(prompts[0].includes(keyword))
  }
  await fire(remove('甲'))
  assert.match(page.textContent, /对比已变化/)
  assert.deepEqual(posts, [['/api/quiz-comparisons/delete', 'same-origin', {
    comparison_id: 'abc', model: '甲', run_ids: batch.slice(0, 8).map(run => run.id),
    judged_run_ids: [batch[0].id], confirm_delete: true,
  }]])
  await fire(remove('甲'), 'click', 2)
  assert.equal(posts.length, 2)
  assert.ok(!remove('甲'))
  assert.equal(page.one('button', '乙').attributes.get('aria-pressed'), 'true')
  await fire(remove('乙'))
  assert.ok(!remove('乙'))
  assert.equal(page.one('button', '丙').attributes.get('aria-pressed'), 'true')
  await refresh()
  assert.match(page.textContent, /66.7 · 16 \/ 24/)
  assert.ok(page.one('button', '查看分歧'))
  await fire(remove('丙'))
  assert.equal(posts.length, 4)
  assert.doesNotMatch(page.textContent, /本轮模型对比|删除本轮对比|对比已变化/)
  assert.match(page.textContent, /单独评测/)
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

test('只在明确确认后评审所选旧记录，刷新显示进度，按记录切换和筛选分歧', async t => {
  let data: QuizRuns = { active: null, error: null, runs: [latest, earlier] }
  const posts: unknown[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit = {}) => {
    if (path === '/api/tasks') return Response.json([])
    if (path === '/api/datasets') return Response.json({ revision: 12, banks: [bank] })
    if (options.method === 'POST') {
      posts.push([path, options.mode, JSON.parse(String(options.body))])
      data = { ...data, active: progress }
      return Response.json(data, { status: 202 })
    }
    return Response.json(data)
  })
  const { page, browser, fire, refresh } = await mountMonitor(t, 'fixture')
  let confirmed = false
  const prompts: string[] = []
  t.mock.method(browser, 'confirm', (prompt = '') => {
    prompts.push(prompt)
    return confirmed
  })
  await act(async () => {
    browser.location.hash = '#quiz'
    browser.dispatchEvent(new Event('hashchange'))
  })
  const panel = () => page.all('main').find(node => node.attributes.get('class') === 'quiz-results')!
  async function choose(id: string) {
    const record = panel().all('select')[1]
    record.value = id
    await fire(record, 'change')
  }
  await choose(earlier.id)
  await fire(panel().one('button', 'Codex 评审'))
  assert.equal(posts.length, 0)
  for (const keyword of ['1 道开放题', '外部 Codex', '模拟题库', '模拟模型', 'v11', earlier.id,
    '题面', '标准答案', '评分要点', '实际回答', '额度', '敏感资料']) assert.ok(prompts[0].includes(keyword))
  confirmed = true
  await fire(panel().one('button', 'Codex 评审'), 'click', 2)
  assert.deepEqual(posts, [['/api/quiz-judge', 'same-origin', { run_id: earlier.id, confirm_external: true }]])
  await refresh()
  assert.match(panel().textContent, /Codex 评审中.*0 \/ 1 题/)
  assert.ok(panel().one('button', '开始评测').attributes.has('disabled'))
  assert.ok(panel().one('button', 'Codex 评审').attributes.has('disabled'))
  await fire(panel().one('button', '查看评审中记录'))
  data = { active: null, error: null, runs: [latest, { ...earlier, judge }] }
  await fire(panel().one('button', '刷新结果'))
  assert.match(panel().textContent, /本套综合分66.7.*开放题语义均分100.0.*通过判定分歧1 题/)
  assert.match(panel().textContent, /规则均分50.0/)
  assert.match(panel().textContent, /综合评分.*分类甲2 \/ 2100.*规则通过率趋势/)
  await fire(panel().one('button', '只看综合未通过'))
  assert.match(panel().one('details').textContent, /第三问/)
  assert.ok(!panel().all('button').some(button => button.textContent === 'Codex 评审'))
  await fire(panel().one('button', '查看分歧'))
  const detail = panel().one('details')
  assert.ok(detail.one('p', grade.reason))
  assert.ok(detail.one('p', grade.evidence))
  await fire(panel().one('button', '只看分歧'))
  assert.equal(panel().all('details').length, 3)
  await choose(latest.id)
  assert.doesNotMatch(panel().textContent, /回答原文摘录|查看分歧|综合分66.7/)
  assert.ok(panel().one('button', 'Codex 评审'))
  data = { ...data, runs: [{ ...latest, results: results.slice(1) }] }
  await fire(panel().one('button', '刷新结果'))
  assert.match(panel().textContent, /本套均为定式题/)
  assert.ok(!panel().all('button').some(button => button.textContent === 'Codex 评审'))
  assert.equal(posts.length, 1)
})
