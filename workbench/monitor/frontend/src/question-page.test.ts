import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import { id } from './task-fixtures.ts'
import { selectedBank, type Library } from './quiz-api.ts'

const question = { id: 'one', question: '如何验证标题？', answer: '<b>标准答案一</b>', category: '页面',
  keywords: ['标准答案|参考答案'], source: '验收用例' }
const other = { ...question, id: 'two', question: '如何验证搜索？', answer: '标准答案二' }

async function mountBank(t: TestContext) {
  const calls: string[] = []
  let data: Library = { revision: 1, banks: [{ id: 'default', name: '开发回归', questions: [question, other] }] }
  let conflict = false
  const input = { ...other, id: 'three', question: '导入的题目', answer: '导入的标准答案' }
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    calls.push((options.method ?? 'GET') + ' ' + path)
    if (path === '/api/tasks') return Response.json([])
    if (path === '/api/datasets/preview') return Response.json({ questions: [input] })
    if (path !== '/api/datasets') throw Error('未知接口')
    if (options.method === 'POST') {
      if (conflict) return Response.json({ detail: '题库版本冲突，请刷新' }, { status: 409 })
      const draft: Library = JSON.parse(String(options.body))
      if (draft.revision !== data.revision) throw Error('无效版本')
      data = { ...draft, revision: draft.revision + 1 }
    }
    return Response.json(data)
  })
  const ui = await mountMonitor(t, id)
  const create = document.createElement.bind(document)
  // 测试环境仅补齐浏览器原生对话框的打开和关闭。
  t.mock.method(document, 'createElement', (name: string) => {
    const node = create(name)
    return name === 'dialog' ? Object.assign(node, { showModal() {}, close() {} }) : node
  })
  async function navigate(hash: string) {
    await act(async () => {
      ui.browser.location.hash = hash
      ui.browser.dispatchEvent(new Event('hashchange'))
    })
  }
  const reader = () => {
    const item = ui.page.all('article').find(node => node.attributes.get('aria-label') === '题目详情')
    assert.ok(item)
    return item
  }
  calls.length = 0
  await navigate('#questions')
  const click = async (label: string) => {
    const button = ui.page.all('button').find(item =>
      item.attributes.get('aria-label') === label || item.textContent === label)
    assert.ok(button, label)
    await ui.fire(button)
  }
  const dialog = () => ui.page.all('dialog').find(item => item.attributes.get('class') === 'bank-editor')!
  const submit = () => ui.fire(dialog().one('form'), 'submit')
  return { ...ui, calls, navigate, reader, dialog, click, submit, library: () => data, conflict: () => { conflict = true } }
}

test('题库直达仅加载中文题库，按样例编号切换答案，返回时保留固定请求', async (t) => {
  const { page, browser, refresh, calls, reader, navigate, click } = await mountBank(t)
  const primary = () => page.one('header').one('nav')
  assert.equal(primary().one('a', '质量评测').attributes.get('aria-current'), 'true')
  assert.equal(page.one('a', '评测题库').attributes.get('aria-current'), 'page')
  assert.equal(page.all('main').find(n => n.attributes.get('class') === 'question-bank')?.one('a', '答题评测').attributes.get('href'), '#quiz')
  assert.deepEqual(calls, ['GET /api/datasets'])
  assert.match(reader().textContent, /<b>标准答案一<\/b>/)
  assert.equal(reader().all('b').length, 0)
  await click('下一题')
  assert.match(reader().textContent, /标准答案二/)
  assert.doesNotMatch(reader().textContent, /标准答案一/)
  await click('上一题')
  assert.match(reader().textContent, /标准答案一/)
  const pin = '#request=' + id
  assert.equal(primary().one('a', '运行监测').attributes.get('href'), pin)
  await navigate(pin)
  assert.doesNotMatch(page.textContent, /任务列表读取失败/)
  const monitoring = page.all('nav').find(nav => nav.attributes.get('aria-label') === '运行监测导航')
  assert.equal(monitoring?.one('a', 'Agent 监测台').attributes.get('aria-current'), 'page')
  assert.equal(monitoring?.one('a', 'Agent 监测台').attributes.get('href'), pin)
  assert.equal(primary().one('a', '运行监测').attributes.get('aria-current'), 'page')
  browser.location.hash = '#questions'
  calls.length = 0
  await refresh()
  assert.match(reader().textContent, /标准答案一/)
  assert.deepEqual(calls, ['GET /api/datasets'])
})

test('新建题库和题目，批量预检不改题库，确认后才导入并共享选择', async t => {
  const { dialog, library, fire, click, submit, reader, calls } = await mountBank(t)
  await click('新建题库')
  const name = dialog().one('input')
  name.value = '模拟题库'
  await fire(name, 'input')
  await submit()
  assert.equal(library().banks.length, 2)
  assert.equal(selectedBank(library())?.name, '模拟题库')
  await click('新增题目')
  const [prompt, answer, keywords] = dialog().all('textarea')
  for (const [node, value] of [[prompt, '新题目'], [answer, '标准答案'], [keywords, '要点一；要点二|另一种说法']] as const) {
    node.value = value
    await fire(node, 'input')
  }
  await submit()
  assert.equal(library().revision, 3)
  assert.deepEqual(library().banks[1].questions[0].keywords, ['要点一', '要点二|另一种说法'])
  await click('批量导入')
  const input = dialog().one('textarea')
  input.value = '[{"question":"导入的题目","answer":"导入的标准答案"}]'
  await fire(input, 'input')
  await submit()
  assert.equal(calls.at(-1), 'POST /api/datasets/preview')
  assert.match(dialog().textContent, /预检 1 道/)
  assert.equal(library().revision, 3)
  await submit()
  assert.equal(library().banks[1].questions.length, 2)
  assert.match(reader().textContent, /导入的标准答案/)
  await click('删除题目')
  assert.equal(library().banks[1].questions.length, 1)
  await click('删除题库')
  assert.equal(library().banks.length, 1)
  assert.equal(selectedBank(library())?.name, '开发回归')
})

test('编辑冲突保留输入和原答案，不自动覆盖', async t => {
  const { dialog, reader, calls, fire, click, submit, conflict } = await mountBank(t)
  conflict()
  await click('编辑题目')
  const answer = dialog().all('textarea')[1]
  answer.value = '修改后的答案'
  await fire(answer, 'input')
  await submit()
  assert.match(dialog().textContent, /版本冲突/)
  assert.equal(answer.value, '修改后的答案')
  assert.match(reader().textContent, /标准答案一/)
  assert.deepEqual(calls, ['GET /api/datasets', 'POST /api/datasets'])
})

test('替换题库要独立确认，取消及更改预检内容均不覆盖原题', async t => {
  const { browser, dialog, library, calls, fire, click, submit } = await mountBank(t)
  await click('批量导入')
  const [mode] = dialog().all('select')
  mode.value = 'replace'
  await fire(mode, 'change')
  const text = dialog().one('textarea')
  text.value = '[{"question":"导入的题目","answer":"导入的标准答案"}]'
  await fire(text, 'input')
  await submit()
  const cancel = t.mock.method(browser, 'confirm', () => false)
  await submit()
  assert.equal(cancel.mock.callCount(), 1)
  assert.equal(library().revision, 1)
  text.value += ' '
  await fire(text, 'input')
  assert.doesNotMatch(dialog().textContent, /确认导入/)
  await submit()
  assert.deepEqual(calls, ['GET /api/datasets', 'POST /api/datasets/preview', 'POST /api/datasets/preview'])
  cancel.mock.restore()
  await submit()
  assert.deepEqual(library().banks[0].questions.map(q => q.id), ['three'])
})
