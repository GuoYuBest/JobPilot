import assert from 'node:assert/strict'
import { test } from 'node:test'
import { firstPass, rework, toolQuality } from './quality.ts'
import { buildTraces, type LogEvent } from './trace.ts'

const dev = 'backend_developer'
const tester = 'test_engineer'
function event(name: string, values: Partial<LogEvent> = {}): LogEvent {
  return {
    event: name, role: dev, timestamp: '2026-01-01T00:00:00Z', level: 'INFO',
    message: name, request_id: 'sample', ...values,
  }
}

test('工具分母只含已确认调用，单列无匹配、校验失败和旧日志', () => {
  const [trace] = buildTraces([
    event('tool.started', { tool_name: 'rg', item_id: 'item_1' }),
    event('tool.failed', { tool_name: 'rg', item_id: 'item_1', failure_reason: '检索无匹配' }),
    event('tool.failed', { tool_name: 'rg', failure_reason: '权限不足' }),
    event('tool.completed', { tool_name: 'rg' }),
    event('tool.failed', { tool_name: 'rg', role: tester }),
    event('tool.failed', { failure_reason: '原因未识别' }),
    event('tool.failed', { failure_reason: '测试未通过' }),
    event('tool.failed', { failure_reason: '代码检查未通过' }),
    event('tool.unconfirmed'),
    event('tool.started'),
  ])
  const { total, groups } = toolQuality(trace)
  assert.deepEqual(total, { finished: 7, errors: 1, checks: 2, empty: 1, unknown: 2, pending: 2 })
  assert.equal(groups.length, 3)
  assert.equal(groups[0].role, dev)
  assert.equal(groups[0].finished, 3)
  assert.equal(trace.failedTools, 6)
})

test('退回后用量包含复测和审查，排除首次开发、链重复计时和已包含的缓存', () => {
  const [trace] = buildTraces([
    event('turn.completed', { input_tokens: 99 }),
    event('agent.defects', { role: tester }),
    event('turn.completed', { input_tokens: 45, cached_input_tokens: 30, output_tokens: 10 }),
    event('model.completed', { elapsed_ms: 100 }),
    event('chain.completed', { elapsed_ms: 110 }),
    event('agent.repair.completed'),
    event('turn.completed', { role: tester, input_tokens: 5 }),
    event('agent.defects', { role: tester }),
    event('agent.defects.repeated', { role: tester }),
  ])
  assert.deepEqual(rework(trace), { returned: 2, rounds: 1, repeated: 1, elapsedMs: 100, tokens: 60 })
  assert.equal(rework(buildTraces([event('agent.defects')])[0]).tokens, undefined)
})

test('首轮结果不把重测通过当首轮通过，排除窗口片段、讨论和执行中请求', () => {
  const report = (role: string) => event('execution.report', { role, status: 'completed' })
  const start = [event('request.started', { intent: 'execution' }), event('agent.started'), report(dev), event('agent.started', { role: tester })]
  const end = [report(tester), event('agent.started', { role: 'code_reviewer' }), report('code_reviewer'), event('request.finished', { intent: 'execution', status: 'routed' })]
  const traces = [
    [...start, ...end],
    [...start, ...end.filter(e => e.event !== 'execution.report')],
    [...start, ...end.filter(e => e.event !== 'agent.started')],
    [...start, event('agent.defects'), ...end],
    [...start, event('agent.defects')],
    [...start.slice(1), ...end],
    [...start, event('request.finished', { intent: 'discussion', status: 'routed' })],
    start,
  ].map(rows => buildTraces(rows)[0])
  assert.deepEqual(firstPass(traces), { passed: 1, total: 3 })
})

test('同一角色重试累计链耗时，模型耗时不再叠加', () => {
  const [trace] = buildTraces([600000, 600000, 636000, 828000].flatMap(elapsed_ms => [
    event('agent.started'), event('model.completed', { elapsed_ms: elapsed_ms - 1 }),
    event('chain.completed', { elapsed_ms }),
  ]))
  assert.equal(trace.steps.find(step => step.role === dev)?.elapsedMs, 2_664_000)
})
