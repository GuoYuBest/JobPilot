import assert from 'node:assert/strict'
import { test } from 'node:test'
import { mountMonitor } from './monitor-test-page.ts'

const ids = ['pilot', 'pilot_manager', 'pilot_developer', 'pilot_tester', 'pilot_reviewer'] as const
type Role = typeof ids[number]
const defaults = { effort: null, model: null }
const rolesAtDefault = () => Object.fromEntries(ids.map(id => [id, defaults])) as Record<Role, {
  effort: string | null; model: string | null
}>

test('角色档位独立保存、刷新后读取，并在冲突后恢复默认', async t => {
  const names = ['总控 Agent', '项目经理 Agent', '开发 Agent', '测试 Agent', '只读审查 Agent']
  const roles = rolesAtDefault()
  let revision = 1
  let settingsReads = 0
  const writes: unknown[] = []
  const pilotModel = 'fixture-pilot'
  const nativeModel = 'fixture-native'
  const native = { model: nativeModel, efforts: ['low', 'medium'] }
  const capabilities = {
    pilot: { model: pilotModel, efforts: ['high'] },
    pilot_manager: native, pilot_developer: native, pilot_tester: native, pilot_reviewer: native,
  }
  const snapshot = () => ({ revision, capabilities, roles })
  t.mock.method(globalThis, 'fetch', async (path: string, options?: RequestInit) => {
    if (path === '/api/roles') {
      return Response.json(ids.map((id, index) => ({
        id, name: names[index], description: '模拟角色', can_execute: id === 'pilot_developer' || id === 'pilot_tester',
      })))
    }
    if (path !== '/api/agent-settings') return Response.json([])
    assert.equal(options?.mode, 'same-origin')
    if (options?.method !== 'POST') {
      settingsReads += 1
      return Response.json(snapshot())
    }
    const body: { role: Role; revision: number; effort: string | null; expected_model: string | null }
      = JSON.parse(String(options.body))
    writes.push(body)
    if (body.revision !== revision) return Response.json({ detail: '配置已变化，请重新读取。' }, { status: 409 })
    revision += 1
    roles[body.role] = body.effort === null ? defaults : { effort: body.effort, model: capabilities[body.role].model }
    return Response.json(snapshot())
  })
  const ui = await mountMonitor(t, 'fixture')
  ui.browser.location.hash = '#agents'
  await ui.refresh()
  assert.equal(ui.page.all('form').length, 0)
  assert.equal(ui.page.all('button').filter(node => node.textContent === '设置').length, 5)
  assert.equal(settingsReads, 0)
  assert.match(ui.page.all('tr').at(-1)?.textContent ?? '', /只读审查 Agent模拟角色只读/)
  const open = (name: string) => {
    const button = ui.page.all('button').find(node => node.attributes.get('aria-label') === `设置${name}的推理强度`)
    assert.ok(button)
    return ui.fire(button)
  }
  const choose = async (value: string) => {
    const select = ui.page.one('form').one('select')
    select.value = value
    await ui.fire(select, 'change')
  }
  const save = () => ui.fire(ui.page.one('form'), 'submit')

  await open('总控 Agent')
  assert.ok(ui.page.one('option', '高'))
  assert.match(ui.page.textContent, /fixture-pilot/)
  await choose('high')
  await save()
  assert.match(ui.page.textContent, /已保存，对新任务生效/)
  await open('开发 Agent')
  assert.ok(ui.page.one('h2', '开发 Agent的推理强度'))
  assert.ok(ui.page.one('option', '低'))
  assert.match(ui.page.textContent, /fixture-native/)
  await choose('low')
  await save()
  await open('只读审查 Agent')
  assert.ok(ui.page.one('h2', '只读审查 Agent的推理强度'))
  await choose('medium')
  await save()
  assert.equal(roles.pilot.effort, 'high')
  assert.equal(roles.pilot_developer.effort, 'low')
  assert.equal(roles.pilot_reviewer.effort, 'medium')

  await ui.refresh()
  await open('只读审查 Agent')
  assert.equal(ui.page.one('button', '恢复默认').attributes.has('disabled'), false)
  assert.ok(ui.page.one('button', '保存').attributes.has('disabled'))
  await open('总控 Agent')
  assert.equal(ui.page.one('button', '恢复默认').attributes.has('disabled'), false)
  revision += 1
  await ui.fire(ui.page.one('button', '恢复默认'))
  await save()
  assert.match(ui.page.textContent, /配置已变化/)
  await save()
  assert.equal(writes.length, 4)
  await ui.fire(ui.page.one('button', '重新读取'))
  await ui.fire(ui.page.one('button', '恢复默认'))
  await save()
  assert.match(ui.page.textContent, /已保存，对新任务生效/)
  assert.equal(roles.pilot.effort, null)
  assert.equal(roles.pilot_developer.effort, 'low')
  assert.deepEqual(writes, [
    { role: 'pilot', revision: 1, effort: 'high', expected_model: pilotModel },
    { role: 'pilot_developer', revision: 2, effort: 'low', expected_model: nativeModel },
    { role: 'pilot_reviewer', revision: 3, effort: 'medium', expected_model: nativeModel },
    { role: 'pilot', revision: 4, effort: null, expected_model: null },
    { role: 'pilot', revision: 5, effort: null, expected_model: null },
  ])
})

test('模型能力未知时可恢复默认，保存回执不一致时必须重新读取', async t => {
  const role = 'pilot_reviewer'
  const roles = rolesAtDefault()
  roles[role] = { effort: 'high', model: 'former-model' }
  const capabilities = Object.fromEntries(ids.map(id => [id, { model: null, efforts: [] }]))
  const savedBefore = { revision: 2, capabilities, roles: { ...roles } }
  const savedAfter = { revision: 3, capabilities, roles: { ...roles, [role]: defaults } }
  const writes: unknown[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, options?: RequestInit) => {
    if (path === '/api/roles') return Response.json([
      { id: role, name: '只读审查 Agent', description: '模拟审查角色', can_execute: false },
    ])
    if (path !== '/api/agent-settings') return Response.json([])
    if (options?.method !== 'POST') return Response.json(writes.length ? savedAfter : savedBefore)
    writes.push(JSON.parse(String(options.body)))
    return Response.json(savedBefore)
  })
  const ui = await mountMonitor(t, 'fixture')
  ui.browser.location.hash = '#agents'
  await ui.refresh()
  await ui.fire(ui.page.one('button', '设置'))
  assert.match(ui.page.textContent, /暂无法确认模型支持的档位/)
  assert.ok(ui.page.one('option', '高（当前不可用）').attributes.has('disabled'))
  assert.equal(ui.page.one('form').all('option').length, 2)
  await ui.fire(ui.page.one('button', '恢复默认'))
  await ui.fire(ui.page.one('form'), 'submit', 2)
  assert.deepEqual(writes, [{ role, revision: 2, effort: null, expected_model: null }])
  assert.match(ui.page.textContent, /无法确认保存结果，请重新读取/)
  assert.doesNotMatch(ui.page.textContent, /已保存/)
  await ui.fire(ui.page.one('button', '重新读取'))
  assert.equal(ui.page.one('form').one('select').value, '')
  assert.ok(ui.page.one('button', '保存').attributes.has('disabled'))
  assert.equal(writes.length, 1)
})
