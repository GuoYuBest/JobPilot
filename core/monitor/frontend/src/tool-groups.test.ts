import assert from 'node:assert/strict'
import { test } from 'node:test'
import { groupTools, revealFromLog, visibleTools } from './tool-groups.ts'
import { buildTraces, type LogEvent } from './trace.ts'

function event(name: string, role?: string, id = 1): LogEvent {
  return {
    request_id: 'test',
    timestamp: '2026-01-01T00:00:00Z',
    message: name,
    level: name === 'tool.failed' ? 'ERROR' : 'INFO',
    event: name,
    role,
    ...(name.startsWith('tool.') ? { tool: 'command_execution', item_id: 'item_' + id } : {}),
  }
}

test('意图和多个角色复用编号时分组独立，保留原始工具计数', () => {
  const [trace] = buildTraces([
    event('intent.started'),
    event('tool.started'),
    event('tool.completed'),
    event('agent.started', 'backend_developer'),
    event('agent.started', 'frontend_developer'),
    event('tool.started', 'frontend_developer'),
    event('tool.started', 'backend_developer'),
    event('tool.failed', 'backend_developer'),
    event('tool.completed', 'frontend_developer'),
    event('tool.unconfirmed', 'backend_developer', 2),
    event('request.finished'),
  ])
  const groups = groupTools(trace.steps)
  assert.deepEqual(
    groups.map((group) => [group.parentId, group.tools.length, group.failed]),
    [['intent', 1, 0], ['agent-frontend_developer', 1, 0], ['agent-backend_developer', 2, 1]],
  )
  assert.equal(groups.flatMap(({ tools }) => tools).length, trace.toolCount)
  assert.deepEqual(visibleTools(groups[2], 'closed', 'intent'), [])
  assert.deepEqual(visibleTools(groups[2], 'preview', 'intent'), groups[2].tools)
})

test('工具预览最多五条，包含失败和日志选中项，完全展开保留 95 条原始节点及其次序', () => {
  const [trace] = buildTraces([
    event('intent.started'),
    ...Array.from({ length: 95 }, (_, i) => event(i === 2 ? 'tool.failed' : 'tool.completed', undefined, i)),
  ])
  const [group] = groupTools(trace.steps)
  const preview = visibleTools(group, 'preview', group.tools[0].id)
  assert.deepEqual(preview, [group.tools[0], group.tools[2], ...group.tools.slice(-3)])
  const all = visibleTools(group, 'all', 'intent')
  assert.equal(all.length, 95)
  assert.deepEqual(all, trace.steps.slice(1))
  assert.strictEqual(all[2], trace.steps[3])
  assert.equal(group.failed, 1)
})

test('截断窗口按调用方分开保留独立工具，失败多于预览上限时仍可定位任意节点', () => {
  const [trace] = buildTraces([
    ...Array.from({ length: 41 }, (_, i) => event('tool.failed', 'backend_developer', i)),
    event('tool.failed', 'frontend_developer'),
    event('tool.unconfirmed'),
  ])
  const groups = groupTools(trace.steps)
  assert.equal(new Set(groups.map((group) => group.id)).size, 3)
  assert.ok(groups.every((group) => !group.parentId))
  const [backend] = groups
  assert.equal(backend.failed, 41)
  assert.deepEqual(visibleTools(backend, 'preview', 'unknown'), backend.tools.slice(-5))
  assert.deepEqual(visibleTools(backend, 'preview', backend.tools[7].id), [
    backend.tools[7],
    ...backend.tools.slice(-4),
  ])
  assert.deepEqual(groupTools([]), [])
})

test('同一调用收起后再次从日志定位时重新打开，不影响其他组或已全部展开的组', () => {
  const [trace] = buildTraces([
    event('agent.started', 'backend_developer'),
    event('tool.started', 'backend_developer'),
    event('tool.failed', 'backend_developer'),
    event('agent.started', 'frontend_developer'),
    event('tool.completed', 'frontend_developer'),
  ])
  const [backend, frontend] = groupTools(trace.steps)
  const tool = backend.tools[0]
  const modes = revealFromLog({ [frontend.id]: 'all' }, tool)
  assert.deepEqual(modes, { [frontend.id]: 'all', [backend.id]: 'preview' })
  assert.deepEqual(revealFromLog({ ...modes, [backend.id]: 'closed' }, tool), modes)
  assert.strictEqual(revealFromLog(modes, frontend.tools[0]), modes)
  assert.strictEqual(revealFromLog(modes, trace.steps[0]), modes)
})
