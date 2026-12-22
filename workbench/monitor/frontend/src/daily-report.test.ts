import assert from 'node:assert/strict'
import { test } from 'node:test'
import { isDailyReport, readDaily, type DailyTask, type DailyUsage } from './daily-report.ts'
import { id, other, timestamp } from './task-fixtures.ts'

const usage: DailyUsage = {
  started: timestamp, elapsed_ms: 22, input_tokens: 10, cached_input_tokens: 10, output_tokens: 0, tool_failures: 1,
}
const task: DailyTask = {
  request_id: id, summary: '修改导航文字', status: 'completed', phase: 'delivery', revision: 5, repair_rounds: 0,
  evidence: 'confirmed', commit_id: 'd'.repeat(40), usage,
}
const empty = { items: [], skipped: 0, log_incomplete: false }
const accepts = (patch: Record<string, unknown>) => isDailyReport({ ...empty, items: [{ ...task, ...patch }] })

test('只读日常任务，空报告与读取失败、残缺响应分开处理', async t => {
  const signal = new AbortController().signal
  let response = Response.json(empty)
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    assert.equal(path, '/api/daily')
    assert.deepEqual(options, { signal, method: 'GET', mode: 'same-origin', cache: 'no-store', redirect: 'error',
      headers: { Accept: 'application/vnd.jobpilot.daily+json' } })
    return response
  })
  assert.equal((await readDaily(signal)).activity.length, 0)
  for (response of [Response.json(empty, { status: 500 }), Response.json(empty, { status: 206 }),
    Response.json({ items: [] }), new Response('invalid')]) await assert.rejects(readDaily(signal))
})

test('统一查询接受来源明确的同号记录，拒绝错配编号、状态和伪造桌面用量', async t => {
  const desktop = {
    task_id: id, summary: '桌面记录', status: 'started', started_at: timestamp,
    finished_at: null, elapsed_ms: null, delivery: null,
  }
  const workbench = {
    source: 'workbench', id, status: 'confirmed', started_at: timestamp,
    elapsed_ms: usage.elapsed_ms, summary: task.summary, commit_id: task.commit_id, usage, record: task,
  }
  const desktopRow = {
    source: 'desktop', id, status: 'desktop-started', started_at: timestamp,
    elapsed_ms: null, summary: desktop.summary, commit_id: null, usage: null, record: desktop,
  }
  let payload: { activity: unknown[]; skipped: number; log_incomplete: boolean } = {
    activity: [workbench, desktopRow], skipped: 0, log_incomplete: false,
  }
  t.mock.method(globalThis, 'fetch', async () => Response.json(payload))
  const signal = new AbortController().signal
  assert.deepEqual((await readDaily(signal)).activity, payload.activity)
  for (const wrong of [{ ...desktopRow, usage }, { ...desktopRow, status: 'confirmed' },
    { ...desktopRow, id: other }, workbench]) {
    payload = { ...payload, activity: [workbench, wrong] }
    await assert.rejects(readDaily(signal))
  }
})

test('同一任务只统计一次，保留日志缺失、跳过和未确认状态', () => {
  const pending = { ...task, request_id: other, evidence: 'pending', summary: null, commit_id: null, usage: null }
  assert.ok(isDailyReport({ items: [task, pending], skipped: 1, log_incomplete: true }))
  assert.ok(accepts({ summary: '🌍'.repeat(240), repair_rounds: 3 }))
  for (const patch of [{ items: [task, task] }, { items: null }, { skipped: -1 }, { log_incomplete: 0 }, { body: '' }])
    assert.ok(!isDailyReport({ ...empty, ...patch }))
  for (const patch of [
    { request_id: id.toUpperCase() }, { request_id: 'bad' }, { summary: ' ' }, { summary: '🌍'.repeat(241) },
    { summary: undefined }, { revision: 0 }, { revision: 1.2 }, { repair_rounds: -1 }, { repair_rounds: 4 },
    { status: 'unknown' }, { phase: 'constructor' }, { evidence: 'unknown', commit_id: null }, { usage: undefined },
    { prompt: '' },
  ]) assert.ok(!accepts(patch))
})

test('旧版缺调用历史的计数只能是跳过总数中的正整数', () => {
  const report = { ...empty, skipped: 3 }
  assert.ok(isDailyReport(report))
  assert.ok(isDailyReport({ ...report, legacy_missing_dispatch: 3 }))
  for (const value of [0, -1, 1.5, 4, '2', null, undefined, Number.MAX_SAFE_INTEGER + 1]) {
    assert.ok(!isDailyReport({ ...report, legacy_missing_dispatch: value }))
  }
})

test('仅完成交付核验阶段且有完整提交编号的确认记录可显示为已交付', () => {
  for (const evidence of ['plan', 'development', 'repair', 'testing', 'review', 'task']) {
    assert.ok(accepts({ status: 'failed', phase: 'task', evidence, commit_id: null }))
    assert.ok(!accepts({ evidence }))
  }
  for (const patch of [
    { status: 'failed' }, { phase: 'review' }, { commit_id: null }, { commit_id: 'D'.repeat(40) },
    { commit_id: 'd'.repeat(7) }, { evidence: 'pending' }, { evidence: 'pending', commit_id: null, status: 'blocked' },
  ]) assert.ok(!accepts(patch))
})

test('日志未知值与零分开，拒绝缓存超出输入、非法时间和计数', () => {
  assert.ok(accepts({ usage: { ...usage, started: '2026-01-01T08:00:00.314+08:00', cached_input_tokens: null } }))
  assert.ok(accepts({ usage: { ...usage, elapsed_ms: null, input_tokens: null, cached_input_tokens: null, output_tokens: null } }))
  for (const patch of [
    { started: 'invalid' }, { started: '2026-01-01T00:00:00' }, { elapsed_ms: -1 }, { elapsed_ms: Infinity },
    { input_tokens: null }, { input_tokens: -1 }, { cached_input_tokens: 11 }, { cached_input_tokens: -1 },
    { output_tokens: 0.5 }, { tool_failures: -1 }, { tool_failures: undefined }, { payload: '' },
  ]) assert.ok(!accepts({ usage: { ...usage, ...patch } }))
})

test('桌面收据单列当前证据，不接受重复、缺证或混入工作台字段', () => {
  const receipt = {
    commit_id: 'd'.repeat(40), summary: '调整导航文案', recorded_at: timestamp,
    python_tests: 12, frontend_tests: null, browser_verified: null, review_passed: true,
  }
  const desktop = { items: [receipt], skipped: 0, unavailable: false }
  assert.ok(isDailyReport({ ...empty, items: [task], desktop }))
  assert.ok(isDailyReport({ ...empty, items: [task], desktop: { items: [], skipped: 1, unavailable: true } }))
  assert.ok(!isDailyReport({ ...empty, desktop: { ...desktop, items: [receipt, receipt] } }))
  assert.ok(!isDailyReport({ ...empty, desktop: null }))
  for (const patch of [
    { commit_id: 'd'.repeat(7) },
    { summary: '带有\n换行的摘要' },
    { recorded_at: '2026-01-01T00:00:00' },
    { python_tests: 0 },
    { python_tests: null },
    { frontend_tests: 2.5 },
    { browser_verified: false },
    { review_passed: false },
    { usage },
  ]) assert.ok(!isDailyReport({ ...empty, desktop: { ...desktop, items: [{ ...receipt, ...patch }] } }))
})
