import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { act } from 'react'
import { assistTasks, runAssist } from './assist-api.ts'
import { mountMonitor } from './monitor-test-page.ts'

const models = Object.fromEntries(assistTasks.map(id => [id, id === 'logs' ? '模拟日志模型' : 'gemma4:12b']))
const fields = [{ label: '摘要', value: '<b>原文</b>' }, { label: '待确认', value: '未提供' }]
const result = { task: 'intent', model: models.intent, elapsed_ms: 120, fields }

async function openAssist(t: TestContext, missing = false) {
  const posts: { task: string; text: string }[] = []
  const api = {
    missing,
    reply: async (task: string) => Response.json({ ...result, task, model: models[task] }),
  }
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit = {}) => {
    if (path === '/api/tasks') return Response.json([])
    assert.equal(path, '/api/assist')
    assert.equal(options.mode, 'same-origin')
    assert.equal(options.redirect, 'error')
    assert.equal(options.cache, 'no-store')
    if (options.method === 'GET') return Response.json({ models: api.missing ? { ...models, logs: '' } : models })
    assert.equal(options.method, 'POST')
    assert.equal(new Headers(options.headers).get('Content-Type'), 'application/json')
    const body = JSON.parse(String(options.body))
    posts.push(body)
    return api.reply(body.task)
  })
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  async function navigate(hash: string) {
    await act(async () => {
      browser.location.hash = hash
      browser.dispatchEvent(new Event('hashchange'))
    })
  }
  await navigate('#assist')
  const panel = () => page.all('main').find(item => item.attributes.get('aria-label') === '辅助任务')!
  const button = (name: string) => panel().one('button', name)
  const input = async (value: string) => {
    const area = panel().one('textarea')
    area.value = value
    await fire(area, 'input')
  }
  return { api, page, panel, posts, navigate, fire, button, input }
}

test('六种辅助任务只在用户发起时提交任务和原文，查看和切换不调用模型', async t => {
  const { page, panel, posts, button, fire, input } = await openAssist(t)
  assert.equal(document.title, '辅助任务 · JobPilot')
  assert.equal(page.one('a', '辅助任务').attributes.get('aria-current'), 'page')
  assert.equal(page.one('a', '运行监测').attributes.get('href'), '#request=fixture')
  const names = ['意图初筛', '需求整理', '上下文摘要', '日志摘录', '检索词提取', '评测数据整理']
  await input('  模拟文本  ')
  for (const [index, task] of assistTasks.entries()) {
    await fire(button(names[index]))
    assert.equal(posts.length, index)
    assert.equal(panel().all('dd').length, 0)
    assert.match(panel().textContent, task === 'logs' ? /模拟日志模型/ : /Gemma 4 12B/)
    await fire(button('生成结果'), 'click', 2)
    assert.equal(posts.length, index + 1)
    assert.deepEqual(posts[index], { task, text: '  模拟文本  ' })
    assert.ok(panel().one('dd', '<b>原文</b>'))
    assert.ok(panel().textContent.includes(models[task]))
    assert.match(panel().textContent, /120 ms/)
    assert.ok(button('复制结果'))
  }
  await input('新的输入')
  assert.equal(panel().all('dd').length, 0)
  await fire(button('清空'))
  assert.equal(panel().one('textarea').value, '')
})

test('配置缺失需手动刷新，空白、空字符和超长原文不能提交，按 Unicode 计数', async t => {
  const { api, panel, posts, button, fire, input } = await openAssist(t, true)
  const disabled = () => button('生成结果').attributes.has('disabled')
  assert.doesNotMatch(panel().textContent, /Gemma/)
  await fire(button('填入示例'))
  assert.ok(disabled())
  api.missing = false
  await fire(button('重新读取'))
  assert.ok(!disabled())
  for (const invalid of [' \t\n', '甲\0乙', '文'.repeat(4001)]) {
    await input(invalid)
    assert.ok(disabled())
  }
  await input('🌱'.repeat(4000))
  assert.match(panel().textContent, /4000 \/ 4000/)
  assert.ok(!disabled())
  assert.equal(posts.length, 0)
})

test('离开页面丢弃在途响应且不会重发，失败后保留原文供核对', async t => {
  const { api, panel, posts, button, fire, navigate } = await openAssist(t)
  let finish!: (value: Response) => void
  api.reply = () => new Promise<Response>(resolve => { finish = resolve })
  await fire(button('填入示例'))
  await fire(button('生成结果'), 'click', 2)
  assert.ok(button('日志摘录').attributes.has('disabled'))
  assert.ok(button('生成中…').attributes.has('disabled'))
  await navigate('#tasks')
  await navigate('#assist')
  await act(async () => finish(Response.json(result)))
  assert.equal(posts.length, 1)
  assert.equal(panel().all('dd').length, 0)
  assert.equal(panel().one('textarea').value, '')
  api.reply = async () => Response.json({ detail: '本机模型不可用。' }, { status: 503 })
  await fire(button('填入示例'))
  await fire(button('生成结果'))
  assert.match(panel().textContent, /本机模型不可用/)
  assert.ok(panel().one('textarea').value)
  assert.equal(posts.length, 2)
})

test('拒绝任务错配、耗时异常、字段重复、缺失和无效响应', async t => {
  let bad: unknown
  t.mock.method(globalThis, 'fetch', async () => Response.json(bad))
  for (const changes of [
    { task: 'summary' }, { elapsed_ms: -1 }, { model: '' }, { fields: [] }, { fields: [...fields, fields[0]] },
    { fields: [{ label: '标签', value: ' ' }] }, { fields: [{ label: ' ', value: '结果' }] },
    { fields: Array.from({ length: 9 }, (_, i) => ({ label: String(i), value: '结果' })) },
  ]) {
    bad = { ...result, ...changes }
    await assert.rejects(runAssist('intent', '模拟文本', AbortSignal.timeout(1000)), /未收到完整结果/)
  }
})
