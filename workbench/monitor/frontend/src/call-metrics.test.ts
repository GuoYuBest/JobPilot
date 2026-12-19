import assert from 'node:assert/strict'
import { test } from 'node:test'
import { callMetrics, toolDuration } from './call-metrics.ts'
import { buildTraces, type LogEvent } from './trace.ts'

const role = 'test_engineer'
const request = 'a'.repeat(32)
const owner = 'b'.repeat(32)
const command = { tool: 'command_execution', item_id: 'item_1' }
const usage = { input_tokens: 10, output_tokens: 3, cached_input_tokens: 7,
  reasoning_output_tokens: 2, cache_write_input_tokens: 1 }

function row(event: string, ms: number, fields: Partial<LogEvent> = {}): LogEvent {
  return { event, timestamp: new Date(ms).toISOString(), request_id: request, agent_call_id: owner,
    level: 'INFO', message: event, role, ...fields }
}

function metrics(...events: LogEvent[]) {
  const [trace] = buildTraces(events)
  const call = trace.calls[0]
  return callMetrics(call, call.tools)
}

const start = row('agent.started', 0)
const turn = row('turn.completed', 20, usage)
const chain = row('chain.completed', 40, { elapsed_ms: 39.75 })

test('仅统计本次调用的已完成轮，模型、链、工具以及重复上报的用量彼此独立', () => {
  const second = { agent_call_id: 'c'.repeat(32) }
  const result = metrics(start, row('turn.started', 1), row('tool.started', 2, command),
    row('agent.started', 3, second), row('tool.started', 4, { ...second, ...command }),
    row('tool.completed', 6, { ...second, ...command }), row('tool.failed', 9, command),
    row('turn.completed', 10, { ...second, input_tokens: 900 }), turn, row('turn.started', 21),
    row('turn.completed', 22, { ...usage, input_tokens: 30, cached_input_tokens: 0 }),
    row('model.completed', 31, { ...usage, elapsed_ms: 10.25 }),
    row('model.failed', 35, { elapsed_ms: 4.5 }), row('chain.failed', 36, { ...usage, elapsed_ms: 36 }))
  assert.deepEqual(result, {
    turns: 2, input: 40, output: 6, total: 46, cached: 7, uncached: 33, reasoning: 4, cacheWrite: 2,
    models: 2, modelMs: 14.75, chainMs: 36, toolMs: 7, timedTools: 1, partial: false,
  })
})

test('零计量有效，缺少可选项、没有工具或模型耗时时不补零', () => {
  const result = metrics(start, row('turn.completed', 1, {
    input_tokens: 0, output_tokens: 0, cached_input_tokens: 0,
  }), row('chain.completed', 2, { elapsed_ms: 0 }))
  assert.deepEqual(result, {
    turns: 1, input: 0, output: 0, total: 0, cached: 0, uncached: 0, reasoning: undefined,
    cacheWrite: undefined, models: 0, modelMs: undefined, chainMs: 0, timedTools: 0,
    toolMs: undefined, partial: false,
  })
})

test('按字段要求每轮完整，缓存和推理的单轮异常不能被其他轮次抵消', () => {
  const missing = metrics(start, turn, row('turn.completed', 21, { cached_input_tokens: 2, output_tokens: 0 }), chain)
  assert.deepEqual([missing.input, missing.output, missing.total, missing.cached, missing.uncached,
    missing.reasoning, missing.cacheWrite, missing.partial], [undefined, 3, undefined, 9, undefined, undefined, undefined, true])
  const invalid = metrics(start, turn, row('turn.completed', 21, {
    ...usage, cached_input_tokens: 11, reasoning_output_tokens: 4, cache_write_input_tokens: 11,
  }), chain)
  assert.deepEqual([invalid.total, invalid.cached, invalid.uncached, invalid.reasoning, invalid.cacheWrite, invalid.partial],
    [26, undefined, undefined, undefined, undefined, true])
  const noCache = metrics(start, turn, row('turn.completed', 21, { ...usage, cached_input_tokens: undefined }), chain)
  assert.deepEqual([noCache.total, noCache.cached, noCache.uncached, noCache.partial], [26, undefined, undefined, false])
})

test('未配对、失败或缺失的轮次只提示记录不全，保留有证据的计量', () => {
  for (const events of [
    [turn, chain], [start, turn], [start, turn, row('turn.started', 24), chain],
    [start, turn, row('turn.failed', 27, usage), chain],
  ]) {
    const result = metrics(...events)
    assert.deepEqual([result.turns, result.total, result.partial], [1, 13, true])
  }
  const empty = metrics(start, row('model.completed', 3, { ...usage, elapsed_ms: 2 }), chain)
  assert.deepEqual([empty.turns, empty.total, empty.partial], [0, undefined, true])
})

test('计数拒绝负数、小数和溢出，耗时允许小数且不补缺项', () => {
  for (const input_tokens of [-1, 0.1, NaN, Infinity, Number.MAX_SAFE_INTEGER]) {
    const result = metrics(start, turn, row('turn.completed', 24, { input_tokens, output_tokens: 1 }), chain)
    assert.deepEqual([result.input, result.total, result.output, result.partial], [undefined, undefined, 4, true])
  }
  const overflow = metrics(start, row('turn.completed', 2, { ...usage, input_tokens: Number.MAX_SAFE_INTEGER }), chain)
  assert.deepEqual([overflow.input, overflow.total, overflow.partial], [Number.MAX_SAFE_INTEGER, undefined, true])
  for (const elapsed_ms of [-1, Infinity, undefined]) {
    const result = metrics(start, turn, row('model.completed', 21, { elapsed_ms: 1.25 }),
      row('model.failed', 22, { elapsed_ms }), row('chain.completed', 23, { elapsed_ms }))
    assert.deepEqual([result.models, result.modelMs, result.chainMs, result.partial], [2, undefined, undefined, true])
  }
})

test('工具仅累计已配对的可见间隔，包括失败和未确认结果，不把运行中动态值当成实耗', () => {
  const [trace] = buildTraces([
    row('request.started', 0, { role: undefined, agent_call_id: undefined }), start,
    row('tool.completed', 2, command), row('tool.started', 3, command), row('tool.failed', 3, command),
    row('tool.started', 5, command), row('tool.unconfirmed', 12, command), row('tool.started', 13, command),
  ], 50)
  const [step] = trace.calls
  assert.equal(step.tools.at(-1)?.elapsedMs, 37)
  assert.deepEqual(step.tools.map(toolDuration), [undefined, 0, 7, undefined])
  const measured = callMetrics(step, step.tools)
  assert.deepEqual([measured.timedTools, measured.toolMs, measured.partial], [2, 7, true])
  const pair = step.tools[2]
  for (const end of [row('tool.completed', 1, command), row('tool.completed', 8, { item_id: 'item_2' }),
    { ...pair.events[1], timestamp: 'invalid' }]) {
    assert.equal(toolDuration({ ...pair, events: [pair.events[0], end] }), undefined)
  }
})
