import assert from 'node:assert/strict'
import { test } from 'node:test'
import { cliStatus, clockTime, entryName, logFacts, logSource, tokens, title } from './labels.ts'
import { buildTraces, type LogEvent } from './trace.ts'

const event: LogEvent = {
  timestamp: '2026-01-01T11:12:13+08:00',
  request_id: 'test',
  event: 'agent.created',
  message: '创建',
  role: 'backend_developer',
  level: 'INFO',
}

test('分别展示实例创建、CLI 本轮状态和请求状态', () => {
  const events = ['agent.created', 'codex.requested', 'codex.started', 'turn.completed', 'codex.failed'].map(
    (key) => ({ ...event, event: key }),
  )
  const [created] = buildTraces(events.slice(0, 1))
  assert.equal(cliStatus(created.steps[0]), undefined)
  const [completed] = buildTraces(events.slice(0, -1))
  assert.equal(cliStatus(completed.steps[0]), '本轮完成')
  assert.equal(completed.state, 'unknown')
  const [failed] = buildTraces(events)
  assert.equal(cliStatus(failed.steps[0]), '异常退出')
  assert.equal(title(failed), '后端开发 · 开发请求')
})

test('时间不混入时区后缀，缺失指标与有效零值分开显示', () => {
  assert.equal(clockTime(event.timestamp), '11:12:13')
  assert.equal(clockTime('2026-01-01T11:12:13.002000Z'), '11:12:13.002')
  assert.match(logFacts({ ...event, exit_code: 0 }), /exit_code=0/)
  const [trace] = buildTraces([event])
  assert.equal(tokens(trace), undefined)
  assert.equal(tokens({ ...trace, inputTokens: 0, outputTokens: 0 }), 0)
})

test('只使用请求开始事件标注来源，旧记录和缺少开始事件时不推测', () => {
  const started = { ...event, event: 'request.started', role: undefined }
  for (const [entry, expected] of [
    ['chat', 'Codex 对话'],
    ['manual', '直接调用'],
    [undefined, '未标注'],
  ] as const) {
    const start = { ...started, entry }
    const [trace] = buildTraces([start, event])
    assert.equal(trace.entry, entry)
    assert.equal(entryName(trace.entry), expected)
    assert.equal(logSource(start), expected)
  }
  const [partial] = buildTraces([{ ...event, entry: 'chat' }])
  assert.equal(partial.entry, undefined)
  assert.equal(logSource(partial.events[0]), '后端开发')
})
