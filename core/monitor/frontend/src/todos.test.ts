import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import { projectTodos } from './todo-catalog.ts'
import {
  allTodos, encodeTodos, filterTodos, groupTodos, isTodo, readTodos, saveTodo, todoKey, type Todo,
} from './todos.ts'

const sample: Todo = {
  id: 'sample', category: '搜索', title: '支持空结果', note: '校验 API', priority: 'P1', status: 'open',
}

function storage(t: TestContext) {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  const values = new Map<string, string>()
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: {
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => values.set(key, value),
    },
  })
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'localStorage', original)
    else Reflect.deleteProperty(globalThis, 'localStorage')
  })
  return values
}

test('项目清单可直接使用，每一项有独立编号和有效的分类、状态、优先级', () => {
  assert.ok(projectTodos.length)
  assert.equal(new Set(projectTodos.map((item) => item.id)).size, projectTodos.length)
  assert.ok(projectTodos.every(isTodo))
  assert.equal(encodeTodos(projectTodos), '[]')
  for (const value of [{ title: '  ' }, { category: '' }, { status: 'toString' }, { priority: 'P3' }, { note: 'a'.repeat(301) }]) {
    assert.equal(isTodo({ ...sample, ...value }), false)
  }
})

test('各分类按待处理优先级排列，已解决放末尾，筛选交集可为空且不改变数据', () => {
  const rows: Todo[] = [
    { ...sample, id: 'done', status: 'done', priority: 'P0' },
    { ...sample, id: 'other', priority: 'P2', category: '显示' },
    sample,
    { ...sample, id: 'urgent', priority: 'P0', status: 'active' },
  ]
  const groups = groupTodos(rows)
  assert.deepEqual([...groups.keys()], ['搜索', '显示'])
  assert.deepEqual(groups.get('搜索')?.map((row) => row.id), ['urgent', 'sample', 'done'])
  const filter = { category: '搜索', priority: 'P0', status: 'active', search: ' api ' }
  assert.deepEqual(filterTodos(rows, filter), [rows[3]])
  assert.deepEqual(filterTodos(rows, { ...filter, category: '显示' }), [])
  assert.deepEqual(filterTodos(rows, { ...allTodos, search: '显示' }), [rows[1]])
  assert.equal(rows[0].id, 'done')
})

test('编辑只保存变化字段，重新读取合并原清单，不能覆盖他人已改的字段或删除项目任务', (t) => {
  const values = storage(t)
  const before = projectTodos[0]
  const after: Todo = { ...before, title: '手动调整的名称' }
  assert.equal(saveTodo(before, after), '')
  assert.deepEqual(JSON.parse(values.get(todoKey)!), [{ id: before.id, title: after.title }])
  assert.deepEqual(readTodos().items[0], after)
  assert.ok(saveTodo(before, { ...before, note: '旧页面' }))
  assert.ok(saveTodo(after, null))
  assert.equal(saveTodo(after, before), '')
  assert.equal(values.get(todoKey), '[]')
  assert.deepEqual([...values.keys()], [todoKey])
})

test('更新项目清单时保留旧评测任务的手动修改，同时展示新增的评测和 MCP 任务', (t) => {
  const values = storage(t)
  values.set(todoKey, JSON.stringify([
    { id: 'benchmark', status: 'active' },
    { id: 'trends', note: '本地备注' },
  ]))
  const { items, failed } = readTodos()
  assert.equal(failed, false)
  const benchmark = items.find((item) => item.id === 'benchmark')
  assert.equal(benchmark?.status, 'active')
  assert.equal(benchmark?.priority, projectTodos.find((item) => item.id === 'benchmark')?.priority)
  assert.equal(items.find((item) => item.id === 'trends')?.note, '本地备注')
  const results = filterTodos(items, { ...allTodos, search: 'langsmith' })
  assert.deepEqual(new Set(results.map((item) => item.category)), new Set(['质量评估', 'MCP 工具接入']))
})

test('新增自定义分类、修改状态和删除本地任务可跨刷新保留', (t) => {
  storage(t)
  assert.equal(saveTodo({ ...sample, id: '' }, sample), '')
  assert.deepEqual(readTodos().items.at(-1), sample)
  const completed: Todo = { ...sample, status: 'done', priority: 'P2' }
  assert.equal(saveTodo(sample, completed), '')
  assert.deepEqual(readTodos().items.at(-1), completed)
  assert.equal(saveTodo(completed, null), '')
  assert.deepEqual(readTodos().items, projectTodos)
})

test('存储损坏或拒绝写入时不可把初始值作为保存结果', (t) => {
  const values = storage(t)
  for (const bad of ['{', 'null', '[{}]', JSON.stringify([sample, sample]), '[{"id":"test","status":7}]']) {
    values.set(todoKey, bad)
    assert.equal(readTodos().failed, true)
    assert.ok(saveTodo(projectTodos[0], { ...projectTodos[0], title: '临时' }))
    assert.equal(values.get(todoKey), bad)
  }
  values.clear()
  t.mock.method(localStorage, 'setItem', () => { throw new Error('拒绝写入') })
  assert.ok(saveTodo({ ...sample, id: '' }, sample))
  assert.deepEqual(readTodos().items, projectTodos)
})

test('从固定的请求切换到清单，保留返回链接，清单内搜索与状态筛选不提交任务决定', async (t) => {
  const reads: string[] = []
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    assert.equal(options.method, 'GET')
    reads.push(url)
    return Response.json([])
  })
  const ui = await mountMonitor(t, 'demo-request')
  const navigate = async (hash: string) => {
    ui.browser.location.hash = hash
    await act(async () => { ui.browser.dispatchEvent(new Event('hashchange')) })
  }
  await navigate('#todos')
  const monitor = ui.page.one('a', 'Agent 监测台')
  assert.equal(monitor.attributes.get('href'), '#request=demo-request')
  assert.equal(ui.page.one('a', ' ToDo List').attributes.get('aria-current'), 'page')
  const before = reads.length
  const group = ui.page.all('div').find((node) => node.attributes.get('aria-label') === '按状态筛选')!
  await ui.fire(group.all('button').find((node) => node.textContent.includes('解决中'))!)
  assert.equal(ui.page.all('li').length, projectTodos.filter((item) => item.status === 'active').length)
  const input = ui.page.all('input').find((node) => node.attributes.get('aria-label') === '搜索任务')!
  input.value = 'nonexistent-search-1234'
  await ui.fire(input, 'input')
  assert.ok(ui.page.one('h2', '没有符合条件的任务'))
  assert.equal(reads.length, before)
  await navigate('#request=demo-request')
  assert.equal(monitor.attributes.get('aria-current'), 'page')
  assert.equal(ui.page.all('main').length, 1)
})
