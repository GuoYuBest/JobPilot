import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { act } from 'react'
import { assistTasks } from './assist-api.ts'
import { readSettings, type Settings } from './model-settings.ts'
import { mountMonitor } from './monitor-test-page.ts'

const off = { a: false, b: false, c: false, d: false, e: false, f: false, g: false, h: false, i: false }
const on = { a: true, b: true, c: true, d: true, e: true, f: true, g: true, h: true, i: true }

const current: Settings = {
  agent_provider: 'codex', assistant_model: 'helper:mini', gemma_model: 'gemma4:12b',
  gemma_stages: off, retrieval_override: null, summary_override: null,
  models: ['helper:mini', 'gemma4:12b', 'team/summary:4b'], ollama_available: true, revision: 'a'.repeat(64),
}

async function openSettings(t: TestContext, initial: Settings = current) {
  const posts: unknown[] = []
  const reads: string[] = []
  const server = {
    config: initial,
    read: async () => Response.json(server.config),
    write: async (_signal: AbortSignal) => Response.json(server.config),
  }
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit = {}) => {
    if (path === '/api/tasks') return Response.json([])
    if (path === '/api/assist') return Response.json({
      models: Object.fromEntries(assistTasks.map(task => [task, server.config.assistant_model])),
    })
    assert.equal(path, '/api/model-settings')
    assert.equal(options.mode, 'same-origin')
    assert.equal(options.cache, 'no-store')
    assert.equal(options.redirect, 'error')
    if (options.method === 'GET') {
      reads.push(path)
      return server.read()
    }
    assert.equal(options.method, 'POST')
    assert.equal(new Headers(options.headers).get('Content-Type'), 'application/json')
    posts.push(JSON.parse(String(options.body)))
    return server.write(options.signal!)
  })
  const ui = await mountMonitor(t, 'fixture')
  const navigate = (hash: string) => act(async () => {
    ui.browser.location.hash = hash
    ui.browser.dispatchEvent(new Event('hashchange'))
  })
  assert.equal(reads.length, 0)
  await navigate('#settings')
  const panel = () => {
    const main = ui.page.all('main').find(node => node.attributes.get('aria-label') === '系统设置')
    assert.ok(main)
    return main
  }
  function button(text: string) {
    const item = panel().all('button').find(button => button.textContent.startsWith(text))
    assert.ok(item, '缺少按钮 ' + text)
    return item
  }
  const select = async (name: string) => {
    const field = panel().one('select')
    field.value = name
    await ui.fire(field, 'change')
  }
  const stage = (key: keyof typeof off) => {
    const checkbox = panel().all('input').find(input => input.attributes.get('aria-label')?.startsWith(key.toUpperCase() + ' '))
    assert.ok(checkbox, '缺少复选框 ' + key)
    return checkbox
  }
  const toggle = async (key: keyof typeof off) => {
    const checkbox = stage(key)
    assert.ok(!checkbox.attributes.has('disabled'))
    checkbox.checked = !checkbox.checked
    await ui.fire(checkbox)
  }
  return { ...ui, reads, posts, server, panel, navigate, button, select, toggle, stage }
}

test('主 Agent 与辅助模型独立选择，单次保存使用原版本，切换到辅助任务读取新值，历史请求不变', async t => {
  const { page, pushEvents, button, panel, select, fire, server, posts, reads, navigate, refresh } = await openSettings(t)
  assert.equal(document.title, '系统设置 · JobPilot')
  assert.equal(button('Codex CLI').attributes.get('aria-pressed'), 'true')
  assert.ok(button('保存设置').attributes.has('disabled'))
  assert.match(button('本机 Gemma').textContent, /仅支持只读和受控测试/)
  assert.deepEqual(panel().one('select').all('option').map(item => item.textContent), current.models)
  const theme = page.one('header').all('button').find(button => button.attributes.get('aria-label') === '切换深色')
  assert.ok(theme)
  await fire(theme)
  assert.match(page.children[0].attributes.get('class') ?? '', /dark/)
  await select('not-in-catalog')
  assert.ok(button('保存设置').attributes.has('disabled'))
  await pushEvents([{ request_id: 'fixture', event: 'codex.requested', model: 'fixture-v1',
    model_source: 'requested', timestamp: '2026-01-01T00:00:01Z', message: '模拟', level: 'INFO' }])
  await fire(button('本机 Gemma'))
  await select('team/summary:4b')
  await fire(button('撤销更改'))
  assert.equal(button('Codex CLI').attributes.get('aria-pressed'), 'true')
  assert.ok(button('保存设置').attributes.has('disabled'))
  await fire(button('本机 Gemma'))
  await select('team/summary:4b')
  assert.deepEqual(posts, [])
  server.config = { ...current, agent_provider: 'gemma', assistant_model: 'team/summary:4b', revision: 'b'.repeat(64) }
  await fire(button('保存设置'), 'click', 2)
  assert.deepEqual(posts, [{ agent_provider: 'gemma', assistant_model: 'team/summary:4b',
    gemma_stages: off, revision: current.revision }])
  assert.match(panel().textContent, /设置已保存/)
  assert.match(page.one('header').textContent, /最近请求fixture-v1/)
  assert.equal(reads.length, 1)
  await refresh()
  assert.equal(button('本机 Gemma').attributes.get('aria-pressed'), 'true')
  assert.equal(reads.length, 2)
  await navigate('#assist')
  assert.match(page.textContent, /team\/summary:4b/)
})

test('本机服务离线时可切回 Codex，原辅助值不丢失，刷新后只列真实可用模型', async t => {
  const offline = { ...current, ollama_available: false, agent_provider: 'gemma' as const, models: [] }
  const { button, panel, fire, server, posts } = await openSettings(t, offline)
  assert.ok(panel().one('select').attributes.has('disabled'))
  assert.match(panel().textContent, /Ollama 未连接/)
  assert.match(panel().textContent, /helper:mini（保留原设置）/)
  await fire(button('Codex CLI'))
  server.config = { ...offline, agent_provider: 'codex', revision: 'd'.repeat(64) }
  await fire(button('保存设置'))
  assert.deepEqual(posts, [{ agent_provider: 'codex', assistant_model: current.assistant_model,
    gemma_stages: off, revision: current.revision }])
  assert.ok(button('本机 Gemma').attributes.has('disabled'))
  server.config = { ...server.config, ollama_available: true, models: ['team/summary:4b'] }
  await fire(button('刷新设置'))
  assert.ok(button('本机 Gemma').attributes.has('disabled'))
  assert.match(panel().textContent, /当前辅助模型不在本机列表中/)
  server.config = { ...server.config, models: ['gemma4:12b'] }
  await fire(button('刷新设置'))
  await fire(button('本机 Gemma'))
  server.config = { ...server.config, agent_provider: 'gemma', revision: 'e'.repeat(64) }
  await fire(button('保存设置'))
  assert.deepEqual(posts[1], { agent_provider: 'gemma', assistant_model: current.assistant_model,
    gemma_stages: off, revision: 'd'.repeat(64) })
})

test('冲突或回执与选择不符时提示重读，未确认的写入不重发', async t => {
  const { button, panel, fire, server, posts, reads } = await openSettings(t)
  server.write = async () => Response.json({ detail: '模型配置已变更，请刷新后重新选择。' }, { status: 409 })
  await fire(button('本机 Gemma'))
  await fire(button('保存设置'))
  assert.match(panel().textContent, /模型配置已变更/)
  assert.equal(reads.length, 1)
  assert.equal(posts.length, 1)
  assert.ok(button('Codex CLI').attributes.has('disabled'))
  server.config = { ...current, revision: 'c'.repeat(64) }
  server.write = async () => Response.json(server.config)
  await fire(button('重新读取'))
  await fire(button('本机 Gemma'))
  await fire(button('保存设置'))
  assert.deepEqual(posts[1], { agent_provider: 'gemma', assistant_model: current.assistant_model,
    gemma_stages: off, revision: 'c'.repeat(64) })
  assert.match(panel().textContent, /操作结果未知/)
  server.read = async () => Response.json({ detail: '服务不可用' }, { status: 503 })
  await fire(button('重新读取'))
  assert.match(panel().textContent, /服务不可用/)
  assert.equal(panel().all('select').length, 0)
  assert.equal(posts.length, 2)
})

test('未配置模型和空列表保留未设置状态，离开设置页取消在途等待', async t => {
  const { button, fire, panel, posts, navigate, server, select } = await openSettings(t, {
    ...current, gemma_model: null, assistant_model: null, models: [],
  })
  assert.match(panel().textContent, /暂无可用模型/)
  assert.ok(button('本机 Gemma').attributes.has('disabled'))
  server.config = { ...server.config, models: ['test:1b'] }
  await fire(button('刷新设置'))
  assert.equal(panel().one('option', '未设置').attributes.get('value'), '')
  await select('test:1b')
  let aborted = false
  server.write = signal => new Promise((_resolve, reject) => {
    signal.addEventListener('abort', () => { aborted = true; reject(new Error()) })
  })
  await fire(button('保存设置'), 'click', 2)
  assert.ok(button('保存中').attributes.has('disabled'))
  assert.ok(button('刷新设置').attributes.has('disabled'))
  await navigate('#agents')
  assert.ok(aborted)
  assert.equal(posts.length, 1)
})

test('拒绝非本机标识、重复清单和无效配置版本', async t => {
  let data: unknown
  t.mock.method(globalThis, 'fetch', async () => Response.json(data))
  for (const invalid of [
    { agent_provider: 'other' }, { assistant_model: 'fixture-cloud:2b' }, { models: ['abc', 'abc'] },
    { gemma_model: 'unknown:7b' }, { revision: 'invalid' }, { models: ['a'.repeat(161)] },
    { ollama_available: 1 }, { assistant_model: 'https://example.invalid' },
    { gemma_stages: false }, { gemma_stages: undefined }, { gemma_stages: null },
    { gemma_stages: { ...off, h: 'true' } }, { gemma_stages: { ...off, a: undefined } },
    { gemma_stages: { ...off, extra: false } }, { gemma_stages: [] },
    { summary_override: 'gemma4:cloud' }, { summary_override: undefined },
    { retrieval_override: 'gemma4:cloud' }, { retrieval_override: undefined },
  ]) {
    data = { ...current, ...invalid }
    await assert.rejects(readSettings(new AbortController().signal), /读取失败/)
  }
})

test('A–I 逐项切换并撤销，混选只保存一次，刷新后按回执恢复', async t => {
  const initial = { ...current, gemma_stages: on, assistant_model: 'gemma4:12b' }
  const { panel, button, toggle, fire, refresh, server, posts, select, stage } = await openSettings(t, initial)
  assert.match(panel().textContent, /Gemma 辅助环节.*已选 9 \/ 9/)
  assert.match(panel().textContent, /未勾选的环节沿用默认流程/)
  const names = ['A 需求语义检索', 'B 代码精准定位', 'C 搜索结果精简', 'D 关联代码选取', 'E 多角色选材',
    'F 交接补全', 'G 工具结果精简', 'H 角色交接压缩', 'I 历史上下文压缩']
  assert.deepEqual(panel().all('input').map(input => input.attributes.get('aria-label')), names)
  const keys = Object.keys(on) as (keyof typeof on)[]
  for (const key of keys) {
    await toggle(key)
    for (const other of keys) assert.equal(stage(other).checked, key !== other)
    await fire(button('撤销更改'))
    assert.equal(stage(key).checked, true)
  }
  assert.deepEqual(posts, [])
  await fire(button('全不选'))
  assert.ok(panel().all('input').every(input => !input.checked))
  await fire(button('全选'))
  assert.ok(button('保存设置').attributes.has('disabled'))
  for (const key of ['b', 'd', 'h'] as const) await toggle(key)
  const mixed = { ...on, b: false, d: false, h: false }
  server.config = { ...initial, gemma_stages: mixed, revision: 'b'.repeat(64) }
  await fire(button('保存设置'), 'click', 2)
  assert.deepEqual(posts, [{ agent_provider: 'codex', assistant_model: 'gemma4:12b',
    gemma_stages: mixed, revision: current.revision }])
  assert.match(panel().textContent, /设置已保存/)
  await refresh()
  for (const key of keys) assert.equal(stage(key).checked, mixed[key])
  await select('helper:mini')
  assert.match(panel().textContent, /未配置 Gemma/)
  assert.ok(button('保存设置').attributes.has('disabled'))
  await fire(button('全不选'))
  assert.ok(!button('保存设置').attributes.has('disabled'))
  server.config = { ...server.config, gemma_stages: off, assistant_model: 'helper:mini', revision: 'c'.repeat(64) }
  await fire(button('保存设置'))
  await refresh()
  assert.match(panel().textContent, /已选 0 \/ 9/)
})

test('检索覆盖仅影响 A–H，替换辅助模型不覆盖检索配置', async t => {
  const { panel, button, stage, toggle, fire, server, posts, select } = await openSettings(t)
  assert.ok(stage('a').attributes.has('disabled'))
  server.config = { ...current, retrieval_override: 'gemma4:4b' }
  await fire(button('刷新设置'))
  await select('gemma4:12b')
  assert.ok(stage('h').attributes.has('disabled'))
  assert.ok(!stage('i').attributes.has('disabled'))
  assert.match(panel().textContent, /未找到本机模型/)
  await fire(button('撤销更改'))
  server.config = { ...current, retrieval_override: 'gemma4:12b' }
  await fire(button('刷新设置'))
  await toggle('a')
  await select('team/summary:4b')
  assert.ok(stage('i').attributes.has('disabled'))
  assert.match(panel().textContent, /A–H.*gemma4:12b/)
  const mixed = { ...off, a: true }
  server.config = { ...server.config, assistant_model: 'team/summary:4b', gemma_stages: mixed, revision: 'e'.repeat(64) }
  await fire(button('保存设置'))
  assert.deepEqual(posts, [{ agent_provider: 'codex', assistant_model: 'team/summary:4b',
    gemma_stages: mixed, revision: current.revision }])
  assert.match(panel().textContent, /设置已保存/)
})

test('摘要覆盖只管 I，A–H 不能启用时仍能单选历史摘要', async t => {
  const { panel, button, stage, toggle, fire, server, posts } = await openSettings(t,
    { ...current, summary_override: 'gemma4:12b' })
  assert.ok(button('全选').attributes.has('disabled'))
  assert.ok(stage('h').attributes.has('disabled'))
  await toggle('i')
  const mixed = { ...off, i: true }
  server.config = { ...server.config, gemma_stages: mixed, revision: 'e'.repeat(64) }
  await fire(button('保存设置'))
  assert.deepEqual(posts, [{ agent_provider: 'codex', assistant_model: current.assistant_model,
    gemma_stages: mixed, revision: current.revision }])
  assert.match(panel().textContent, /设置已保存/)
})

test('离线允许保留原设置或关闭，未勾选时不可新启用', async t => {
  const mixed = { ...off, c: true, i: true }
  const initial = { ...current, agent_provider: 'gemma' as const, ollama_available: false,
    models: [], gemma_stages: mixed, assistant_model: 'gemma4:12b' }
  const { stage, button, toggle, fire, server, posts } = await openSettings(t, initial)
  await fire(button('Codex CLI'))
  server.config = { ...initial, agent_provider: 'codex', revision: 'b'.repeat(64) }
  await fire(button('保存设置'))
  assert.equal(posts.length, 1)
  assert.equal(stage('c').checked, true)
  assert.ok(stage('a').attributes.has('disabled'))
  await toggle('c')
  await toggle('i')
  server.config = { ...server.config, gemma_stages: off, revision: 'c'.repeat(64) }
  await fire(button('保存设置'))
  assert.deepEqual(posts[1], { agent_provider: 'codex', assistant_model: 'gemma4:12b',
    gemma_stages: off, revision: 'b'.repeat(64) })
  assert.ok(stage('c').attributes.has('disabled'))
  assert.ok(stage('i').attributes.has('disabled'))
})

test('选中项数量相同但回执项目不符时不报保存成功，也不自动重试', async t => {
  const { panel, button, toggle, fire, server, posts } = await openSettings(t, { ...current, assistant_model: 'gemma4:12b' })
  await toggle('h')
  server.config = { ...server.config, gemma_stages: { ...off, i: true }, revision: 'b'.repeat(64) }
  await fire(button('保存设置'))
  assert.match(panel().textContent, /操作结果未知/)
  assert.ok(panel().all('input').every(item => item.attributes.has('disabled')))
  assert.equal(posts.length, 1)
})
