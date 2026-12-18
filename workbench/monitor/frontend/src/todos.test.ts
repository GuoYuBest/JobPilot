import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import { projectTodos } from './todo-catalog.ts'
import {
  allTodos, encodeTodos, filterTodos, groupTodos, isTodo, readTodos, saveTodo, todoKey, todoStages, type Todo,
} from './todos.ts'

const sample: Todo = {
  id: 'sample', category: '搜索', title: '支持空结果', note: '校验 API', priority: 'P1', status: 'open',
}
const iteration = '迭代一优化'
const iterationStages = [
  ['collection', '信息收集', 'P0'],
  ['scheduling', '工具调度', 'P1'],
  ['simplification', '流程简化', 'P2'],
] as const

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
  assert.ok(projectTodos.every((item) => item.stage && item.stage !== 'unplanned'))
  assert.equal(isTodo({ ...sample, stage: 'invalid' }), false)
  assert.equal(encodeTodos(projectTodos), '[]')
  for (const value of [{ title: '  ' }, { category: '' }, { status: 'toString' }, { priority: 'P3' }, { note: 'a'.repeat(301) }]) {
    assert.equal(isTodo({ ...sample, ...value }), false)
  }
})

test('阶段和未完成 P0 筛选可组合，排除已解决项和其他阶段', () => {
  const urgent: Todo = { ...sample, priority: 'P0', stage: 'delivery' }
  const rows: Todo[] = [
    urgent,
    { ...urgent, id: 'closed', status: 'done' },
    { ...urgent, id: 'started', status: 'active' },
    { ...urgent, id: 'later', stage: 'learning' },
    { ...sample, id: 'normal', stage: 'delivery' },
    sample,
  ]
  const filter = { ...allTodos, stage: 'delivery', priority: 'urgent' } as const
  assert.deepEqual(filterTodos(rows, filter), [rows[0], rows[2]])
  assert.deepEqual(filterTodos(rows, { ...filter, status: 'active' }), [rows[2]])
  assert.deepEqual(filterTodos(rows, { ...filter, priority: 'P0' }), rows.slice(0, 3))
  assert.deepEqual(filterTodos(rows, { ...allTodos, stage: 'unplanned' }), [sample])
})

test('旧本地任务保留在未分阶段，允许安排阶段并拒绝覆盖其他页面的更新', (t) => {
  const values = storage(t)
  values.set(todoKey, JSON.stringify([sample, { id: 'permissions', note: '保留原备注' }]))
  const { items, failed } = readTodos()
  assert.equal(failed, false)
  assert.deepEqual(filterTodos(items, { ...allTodos, stage: 'unplanned' }), [sample])
  const original = items.find((item) => item.id === 'permissions')!
  assert.equal(original.note, '保留原备注')
  assert.equal(original.stage, 'delivery')
  const planned: Todo = { ...sample, stage: 'efficiency' }
  assert.equal(saveTodo(sample, planned), '')
  assert.ok(saveTodo(sample, { ...sample, stage: 'evaluation' }))
  assert.deepEqual(readTodos().items.at(-1), planned)
  assert.equal(saveTodo(original, { ...original, stage: 'unplanned' }), '')
  assert.equal(readTodos().items.find((item) => item.id === original.id)?.stage, 'unplanned')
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

test('迭代一每阶段两条未解决任务，合并本地清单时保留已有修改和自建任务', (t) => {
  const values = storage(t)
  const local = JSON.stringify([{ id: 'permissions', note: '本地记录', status: 'done' }, sample])
  values.set(todoKey, local)
  const { items, failed } = readTodos()
  assert.equal(failed, false)
  const filter = { ...allTodos, category: iteration }
  assert.equal(filterTodos(items, filter).length, 6)
  for (const [stage, label, priority] of iterationStages) {
    assert.equal(todoStages[stage], label)
    const rows = filterTodos(items, { ...filter, stage })
    assert.equal(rows.length, 2)
    assert.ok(rows.every(item => item.priority === priority && item.status === 'open'))
  }
  const original = items.find(item => item.id === 'permissions')!
  assert.equal(original.note, '本地记录')
  assert.equal(original.status, 'done')
  assert.deepEqual(items.at(-1), sample)
  assert.equal(values.get(todoKey), local)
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

test('从固定请求切换到清单，按分类、阶段和状态筛选及搜索均保留返回链接且不提交决定', async (t) => {
  const reads: string[] = []
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    assert.equal(options.method ?? 'GET', 'GET')
    reads.push(url)
    return Response.json([])
  })
  const ui = await mountMonitor(t, 'demo-request')
  const navigate = async (hash: string) => {
    ui.browser.location.hash = hash
    await act(async () => { ui.browser.dispatchEvent(new Event('hashchange')) })
  }
  await navigate('#todos')
  const monitor = ui.page.one('a', '运行监测')
  assert.equal(monitor.attributes.get('href'), '#request=demo-request')
  assert.equal(ui.page.one('a', '工作台').attributes.get('aria-current'), 'page')
  assert.ok(ui.page.one('h1', '项目待办'))
  const workbench = ui.page.all('nav').find(nav => nav.attributes.get('aria-label') === '工作台导航')
  assert.equal(workbench?.one('a', '项目待办').attributes.get('aria-current'), 'page')
  assert.equal(workbench?.one('a', '项目待办').attributes.get('href'), '#todos')
  const before = reads.length
  const phases = ui.page.all('div').find((node) => node.attributes.get('aria-label') === '按开发阶段筛选')!
  const categories = ui.page.all('aside').find(node => node.attributes.get('aria-label') === '任务分类')!
  const category = (name: string) => categories.all('button').find(node => node.textContent.includes(name))!
  const stageButtons = () => phases.all('button')
  await ui.fire(category(iteration))
  assert.equal(ui.page.all('li').length, 6)
  assert.equal(stageButtons().length, 4)
  for (const [stage, label] of iterationStages) {
    const button = stageButtons().find(node => node.textContent.includes(label))!
    assert.equal(button.one('span').textContent, '2')
    await ui.fire(button)
    assert.equal(category(iteration).attributes.get('aria-pressed'), 'true')
    assert.deepEqual(
      ui.page.all('li').map(row => row.one('strong').textContent),
      projectTodos.filter(item => item.category === iteration && item.stage === stage).map(item => item.title),
    )
  }
  await ui.fire(category('工具与环境'))
  assert.equal(ui.page.all('li').length, projectTodos.filter(item => item.category === '工具与环境').length)
  assert.ok(stageButtons().every(node => !iterationStages.some(([, label]) => node.textContent.includes(label))))
  await ui.fire(category('全部任务'))
  assert.equal(ui.page.all('li').length, projectTodos.length)
  for (const [stage, label] of Object.entries(todoStages)) {
    if (stage !== 'unplanned') assert.ok(stageButtons().some(node => node.textContent.includes(label)))
  }
  await ui.fire(phases.all('button').find((node) => node.textContent.includes(todoStages.evaluation))!)
  assert.equal(ui.page.all('li').length, projectTodos.filter((item) => item.stage === 'evaluation').length)
  const urgent = ui.page.all('button').find((node) => node.attributes.get('aria-label')?.startsWith('未完成 P0'))!
  await ui.fire(urgent)
  assert.equal(ui.page.all('li').length, projectTodos.filter((item) => item.priority === 'P0' && item.status !== 'done').length)
  await ui.fire(urgent)
  assert.equal(ui.page.all('li').length, projectTodos.length)
  const group = ui.page.all('div').find((node) => node.attributes.get('aria-label') === '按状态筛选')!
  await ui.fire(group.all('button').find((node) => node.textContent.includes('解决中'))!)
  assert.equal(ui.page.all('li').length, projectTodos.filter((item) => item.status === 'active').length)
  const input = ui.page.all('input').find((node) => node.attributes.get('aria-label') === '搜索任务')!
  input.value = 'nonexistent-search-1234'
  await ui.fire(input, 'input')
  assert.ok(ui.page.one('h2', '没有符合条件的任务'))
  assert.equal(reads.length, before)
  await navigate('#request=demo-request')
  assert.doesNotMatch(ui.page.textContent, /任务列表读取失败/)
  assert.equal(monitor.attributes.get('aria-current'), 'page')
  assert.equal(ui.page.all('main').length, 1)
})
