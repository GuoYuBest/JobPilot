import assert from 'node:assert/strict'
import { test } from 'node:test'
import { isRequestId, mergeHistory, readRequestPin, requestHash, selectTrace } from './request-link.ts'
import { matchesRequest, title } from './labels.ts'
import { buildTraces } from './trace.ts'

const traces = buildTraces(
  ['task-1', 'task-10'].map((request_id) => ({
    timestamp: '2026-01-01T11:12:13+08:00',
    request_id,
    event: 'request.started',
    message: '开始',
    level: 'INFO',
  })),
)

test('带编号的链接在快照抵达后精确定位，目标不在窗口内时不回落到其他请求', () => {
  const pin = readRequestPin('#request=task%2D1')
  assert.equal(pin, 'task-1')
  assert.equal(selectTrace([], pin), undefined)
  assert.equal(selectTrace(traces, pin)?.id, 'task-1')
  assert.equal(selectTrace(traces.slice(0, 1), pin), undefined)
  assert.equal(selectTrace(traces, 'task'), undefined)
})

test('切换历史请求重建链接，取消定位后恢复跟随，独立事件不生成地址', () => {
  for (const trace of traces) {
    const pin = readRequestPin(requestHash(trace.id))
    assert.equal(selectTrace(traces, pin), trace)
  }
  assert.equal(requestHash('fragment:1'), '')
  assert.equal(requestHash(), '')
  assert.equal(readRequestPin(''), undefined)
  assert.equal(selectTrace(traces, readRequestPin(''))?.id, 'task-10')
})

test('按完整编号展示与检索任务原摘要，无事件时保留摘要，导出事件不变', () => {
  const trace = traces[0]
  const text = '恢复 comparison_size 的实际读取'
  const existing = JSON.stringify(trace)
  const result = mergeHistory(traces, new Set(['saved']), new Map([[trace.id, text], ['saved', '无日志原文']]))
  const first = result[0]
  assert.ok('events' in first)
  assert.equal(title(first), text)
  assert.ok(matchesRequest(first, 'comparison_size'))
  assert.equal(result[1].originalSummary, undefined)
  assert.equal(result[2].originalSummary, '无日志原文')
  assert.equal(JSON.stringify(trace), existing)
  assert.equal(first.events, trace.events)
})

test('无效、重复或超长的编号不会误选最新请求', () => {
  for (const hash of [
    '#request=',
    '#request=-',
    '#request=%E0%A4',
    '#request=%2F',
    '#request=task-1&request=task-10',
    '#request=task-1&extra=1',
    '#request=' + 'a'.repeat(65),
    '#request',
  ]) {
    const pin = readRequestPin(hash)
    assert.equal(pin, null)
    assert.equal(selectTrace(traces, pin), undefined)
  }
})

test('请求定位只接受完整原始编号，不接受地址片段、转义编号或独立事件', () => {
  assert.equal(isRequestId('task-1'), true)
  assert.equal(isRequestId('a'.repeat(64)), true)
  for (const id of [
    '',
    '-',
    '#request=task-1',
    'task%2D1',
    'task-1&request=task-10',
    'fragment:1',
    'a'.repeat(65),
  ]) {
    assert.equal(isRequestId(id), false)
  }
})
