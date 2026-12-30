import assert from 'node:assert/strict'
import { test } from 'node:test'
import { developmentProgress } from './development-progress.ts'
import { mergeHistory, readRequestPin, requestHash, selectTrace } from './request-link.ts'
import {
  readTask,
  readTaskIds,
  readTaskSummaries,
  TaskReadError,
  type TaskView,
} from './task-api.ts'
import { blockedReview, id, other, plan, timestamp, waiting } from './task-fixtures.ts'
import { buildTraces, type LogEvent } from './trace.ts'

const signal = new AbortController().signal

test('开工核验只接受当前开发项的唯一布尔状态，旧接口仍可读', async (t) => {
  let checks: unknown
  t.mock.method(globalThis, 'fetch', async () => Response.json({ ...plan, preflight_checks: checks }))
  assert.equal((await readTask(id, signal)).preflight_checks, undefined)

  for (const valid of [[], [{ task_id: 2, verified: false }], [{ task_id: 2, verified: true }]]) {
    checks = valid
    const task = await readTask(id, signal)
    assert.deepEqual(task.preflight_checks, valid)
    assert.deepEqual(task.actions, [])
  }
  for (const invalid of [null, [{ task_id: 1, verified: true }], [{ task_id: 3, verified: true }],
    [{ task_id: 2, verified: 'true' }], [{ task_id: 2, verified: true, proof: {} }],
    [{ task_id: 2, verified: true }, { task_id: 2, verified: false }]]) {
    checks = invalid
    await assert.rejects(readTask(id, signal))
  }
})

test('拒绝错位的调度建议和不可信的读取计数，建议不参与授权', async (t) => {
  const dispatch = plan.dispatch!
  const { assignments } = dispatch
  const [assignment] = assignments
  const run = { role: 'test_engineer', phase: 'test', task_id: 1, model: null, effort: null,
    escalated: false, context_chars: 0, reused_reads: 1, eligible_reads: 1 }
  const review = { ...run, phase: 'review', role: 'code_reviewer', task_id: null }
  const stats = { full: 1, cold: 0, partial: 0, failed: 0, changed: 0, uncovered: 0, manifest_changes: 0,
    file_reuses: 1, ast_reuses: 0, search_reuses: 0, section_reuses: 0 }
  const quality = { observed: 1, repeated: 1, complete: 1, truncated: 0 }
  const timings = { read_batches: 1, read_ms: 0, preflight_calls: 0, preflight_ms: 0,
    lint_calls: 0, lint_ms: 0, typecheck_calls: 0, typecheck_ms: 0, tests_calls: 0, tests_ms: 0 }
  let extra: Record<string, unknown> = { dispatch_runs: [run, review] }
  t.mock.method(globalThis, 'fetch', async () => Response.json({ ...plan, ...extra }))
  const task = await readTask(id, signal)
  assert.deepEqual(task.dispatch_runs, [run, review])
  const measured = { ...run, read_stats: stats, read_quality: quality }
  const linked = { ...run, agent_call_id: other }
  const receipt = { task_id: 1, kind: 'test', round: 0, message: '通过', agent_call_id: other }
  extra = { dispatch_runs: [linked], receipts: [receipt] }
  assert.deepEqual((await readTask(id, signal)).receipts, [receipt])
  for (extra of [
    { dispatch_runs: [linked, linked] },
    { dispatch_runs: [{ ...run, agent_call_id: 'bad' }] },
    { dispatch_runs: [run], receipts: [receipt] },
    { dispatch_runs: [linked], receipts: [{ ...receipt, kind: 'repair' }] },
    { dispatch_runs: [linked], receipts: [{ ...receipt, task_id: 2 }] },
  ]) await assert.rejects(readTask(id, signal))
  extra = { dispatch_runs: [measured, review] }
  assert.deepEqual((await readTask(id, signal)).dispatch_runs[0], measured)
  const recovery = {
    file: 1, batch: 1, search: 0, line: 0, original_chars: 12000, returned_chars: 7000,
    body_chars: 7200, repeated_chars: 0, continuations: 0, continued: 0, retruncated: 0,
    continuation_chars: 0, estimated_tokens: 0, opened: 2, closed: 0,
  }
  const paged = { ...measured, read_quality: { ...quality, complete: 0, truncated: 1 }, read_recovery: recovery }
  extra = { dispatch_runs: [paged, review] }
  assert.deepEqual((await readTask(id, signal)).dispatch_runs[0], paged)
  const followup = { confirmed: 2, resumed: 0, overlap: 1, same_file: 0, search: 0, other: 0, failed: 0, no_read: 1 }
  const tracked = { ...paged, read_followup: followup }
  extra = { dispatch_runs: [tracked, review] }
  assert.deepEqual((await readTask(id, signal)).dispatch_runs[0], tracked)
  extra = { dispatch_runs: [{ ...paged, read_followup: { ...followup, confirmed: 0 } }] }
  assert.equal((await readTask(id, signal)).dispatch_runs[0].read_followup?.confirmed, 0)
  for (const invalid of [
    null, { ...followup, resumed: undefined }, { ...followup, path: 'private' },
    ...[undefined, -1, 3, 0.5, true, null].map(confirmed => ({ ...followup, confirmed })),
    { ...followup, resumed: 1, no_read: 0 },
    { ...followup, other: 1 }, { ...followup, overlap: 0 }, { ...followup, failed: -1, search: 1 },
    { ...followup, overlap: 0.5, no_read: 1.5 }, { ...followup, same_file: false },
  ]) {
    extra = { dispatch_runs: [{ ...paged, read_followup: invalid }] }
    await assert.rejects(readTask(id, signal))
  }
  for (const change of [
    { closed: 1 }, { continuations: 1 }, { retruncated: 1 }, { continued: 1 }, { estimated_tokens: 1 },
    { repeated_chars: 7201 }, { continuation_chars: 1 }, { original_chars: 6999 },
    { line: 7 }, { search: -1 }, { line: true }, { raw: 'private' }, { opened: undefined },
  ]) {
    extra = { dispatch_runs: [{ ...paged, read_recovery: { ...recovery, ...change } }] }
    await assert.rejects(readTask(id, signal))
  }
  const failed = { ...run, reused_reads: 0, read_stats: { ...stats, full: 0, failed: 1 }, read_recovery: {
    ...recovery, file: 0, batch: 0, original_chars: 0, returned_chars: 0, body_chars: 0, opened: 0, continuations: 1,
  } }
  extra = { dispatch_runs: [failed, review] }
  assert.deepEqual((await readTask(id, signal)).dispatch_runs[0], failed)
  for (const invalid of [
    { ...quality, observed: 2 }, { ...quality, repeated: 2 }, { ...quality, truncated: 1 },
    { ...quality, complete: -1 }, { ...quality, raw: 'private' }, { observed: 1 },
    { observed: 0, repeated: 0, complete: 0, truncated: 0 },
  ]) {
    extra = { dispatch_runs: [{ ...measured, read_quality: invalid }] }
    await assert.rejects(readTask(id, signal))
  }
  for (extra of [
    { dispatch: null },
    { dispatch: undefined },
    { dispatch_runs: undefined },
    { receipts: undefined },
    { summary: undefined },
    { delivery_commit: undefined },
    { stop_reason: undefined },
    { dispatch: { ...dispatch, strategy: 'invalid' } },
    { dispatch: { ...dispatch, assignments: assignments.slice(1) } },
    { dispatch: { ...dispatch, assignments: [...assignments.slice(1), assignment, assignment] } },
    { dispatch: { ...dispatch, assignments: [...assignments.slice(1), { ...assignment, locations: [4] }] } },
    { dispatch_runs: [{ ...run, reused_reads: 2 }] },
    { dispatch_runs: [{ ...run, read_quality: quality }] },
    { dispatch_runs: [{ ...measured, read_recovery: recovery }] },
    { dispatch_runs: [{ ...measured, read_followup: followup }] },
    { dispatch_runs: [{ ...failed, read_followup: { ...followup, confirmed: 0, overlap: 0, no_read: 0 } }] },
    { dispatch_runs: [{ ...paged, read_quality: undefined }] },
    { dispatch_runs: [{ ...measured, eligible_reads: 2, read_stats: { ...stats, failed: 1 }, read_quality: { ...quality, observed: 2 } }] },
    { dispatch_runs: [{ ...run, read_stats: { ...stats, cold: 1 } }] },
    { dispatch_runs: [{ ...run, read_stats: { ...stats, full: 0, partial: 1 } }] },
    { dispatch_runs: [{ ...run, read_stats: { ...stats, file_reuses: -1 } }] },
    { dispatch_runs: [{ ...run, tool_timings: { ...timings, tests_ms: 1 } }] },
    { dispatch_runs: [{ ...run, tool_timings: { ...timings, read_ms: null } }] },
    { dispatch_runs: [{ ...run, tool_timings: { ...timings, raw: 'private' } }] },
    { dispatch_runs: [{ ...run, context_chars: -1 }] },
    { dispatch_runs: [{ ...run, task_id: 3 }] },
    { dispatch_runs: [{ ...run, task_id: null }] },
    { dispatch_runs: [{ ...review, task_id: 0 }] },
  ]) await assert.rejects(readTask(id, signal))
})

test('任务暂时不可用时仅传递 HTTP 状态，不回显错误正文或发送决定', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    assert.equal(path, '/api/tasks/' + id)
    assert.equal(options.method, undefined)
    return Response.json({ detail: '禁止显示的错误正文' }, { status: 503 })
  })
  await assert.rejects(readTask(id, signal), (error) =>
    error instanceof TaskReadError && error.status === 503 && !error.message)
  assert.equal(fetch.mock.callCount(), 1)
})

test('摘要索引仅同源只读，保留原文并拒绝无效编号和正文', async (t) => {
  const summary = '修复测试集\n保留格式  '
  let payload: unknown = { [id]: summary }
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    assert.equal(path, '/api/tasks/summaries')
    assert.equal(options.signal, signal)
    assert.equal(options.mode, 'same-origin')
    assert.equal(options.cache, 'no-store')
    assert.equal(options.redirect, 'error')
    assert.equal(options.method, undefined)
    return Response.json(payload)
  })
  assert.deepEqual(await readTaskSummaries(signal), new Map([[id, summary]]))
  for (payload of [[], null, { short: '标题' }, { [id]: 1 }, { [id]: ' ' }])
    await assert.rejects(readTaskSummaries(signal))
})

function log(event: string, fields: Partial<LogEvent> = {}): LogEvent {
  return { event, timestamp, message: event, level: 'INFO', request_id: id, ...fields }
}

test('任务编号与日志取并集，同一任务补充、确认、日志轮转后都能按原链接定位', async (t) => {
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    assert.equal(path, '/api/tasks')
    assert.equal(options.mode, 'same-origin')
    assert.equal(options.cache, 'no-store')
    return Response.json([id, other])
  })
  const ids = await readTaskIds(signal)
  for (const events of [
    [],
    [log('request.paused')],
    [log('request.supplemented'), log('request.confirmed')],
  ]) {
    const before = JSON.stringify(events)
    const history = mergeHistory(buildTraces(events), ids)
    assert.equal(history.length, 2)
    assert.equal(selectTrace(history, readRequestPin(requestHash(id)))?.id, id)
    assert.deepEqual(selectTrace(history, other), { id: other })
    assert.equal(selectTrace(history, id.slice(0, 8)), undefined)
    assert.equal(JSON.stringify(events), before)
  }
})

test('暂停不会显示为运行，恢复后不沿用原待澄清结果，取消仅说明停止后续步骤', () => {
  const events = [log('request.started'), log('intent.clarify'), log('request.paused', { intent: 'clarify' })]
  const now = Date.parse(timestamp)
  assert.equal(buildTraces(events, now)[0].status, 'waiting_confirmation')
  events.push(log('request.supplemented'))
  assert.equal(buildTraces(events, now)[0].state, 'blocked')
  events.push(log('request.confirmed'))
  assert.equal(buildTraces(events, now)[0].state, 'unknown')
  events.push(log('request.resumed', { authorized: true }), log('intent.matched', { intent: 'execution' }))
  const [active] = buildTraces(events, now)
  assert.equal(active.state, 'running')
  assert.equal(developmentProgress(active)[0].label, '执行')
  events.push(log('request.cancelled'))
  assert.equal(buildTraces(events, now)[0].status, 'cancel_requested')
})

test('恢复后的授权只能与本次调用及本次回执配对', () => {
  const role = 'frontend_developer'
  const start = log('agent.started', { role })
  const receipt = log('execution.report', { role, status: 'completed' })
  const events = [
    log('request.started', { authorized: false }),
    log('intent.matched', { intent: 'execution', role }),
    start,
    receipt,
    log('request.paused'),
    log('request.resumed', { authorized: true }),
  ]
  function label() {
    const [trace] = buildTraces(events, Date.parse(timestamp))
    return developmentProgress(trace).find((stage) => stage.key === 'development')?.label
  }
  assert.equal(label(), '未确认')
  events.push(start, receipt)
  assert.equal(label(), '已回执')
  events.push(log('request.resumed', { authorized: false }), start, receipt)
  assert.equal(label(), '未确认')
})

test('刷新读取当前文档、依赖、已完成回执编号、时间线和修复数，不触发写入', async (t) => {
  const snapshot: TaskView = {
    ...plan,
    revision: 11,
    question: null,
    status: 'unconfirmed',
    task_id: 1,
    completed_ids: [2],
  }
  const get = t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    assert.equal(path, '/api/tasks/' + id)
    assert.equal(options.method, undefined)
    assert.equal(options.headers, undefined)
    assert.equal(options.cache, 'no-store')
    return Response.json(snapshot)
  })
  assert.deepEqual(await readTask(id, signal), snapshot)
  snapshot.status = 'cancel_requested'
  snapshot.revision++
  assert.deepEqual(await readTask(id, signal), snapshot)
  assert.equal(get.mock.callCount(), 2)
  snapshot.delivery_commit = 'a'.repeat(40)
  await assert.rejects(readTask(id, signal))
  snapshot.status = 'completed'
  snapshot.phase = 'delivery'
  snapshot.task_id = null
  snapshot.completed_ids = snapshot.tasks.map(item => item.id)
  assert.deepEqual(await readTask(id, signal), snapshot)
  snapshot.delivery_commit = 'untrusted'
  await assert.rejects(readTask(id, signal))
})

test('拒绝跨任务、版本、角色、进度、授权、空值与依赖不符的快照', async (t) => {
  let payload: unknown = []
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json(payload))
  assert.equal((await readTaskIds(signal)).size, 0)
  payload = ['../tasks']
  await assert.rejects(readTaskIds(signal))
  await assert.rejects(readTask('../tasks', signal))
  assert.equal(fetch.mock.callCount(), 2)
  for (const change of [
    { request_id: other },
    { revision: '7' },
    { status: 'unknown' },
    { pending_clarification: '旧答复' },
    { question: null },
    { scope: '' },
    { completed_ids: [2] },
    { task_id: 4 },
    { repair_rounds: 4 },
    { summary: {} },
    { receipts: null },
    { receipts: [{ task_id: 3, kind: 'development', round: 0, message: '错配' }] },
    { receipts: [{ task_id: 2, kind: 'unknown', round: 0, message: '种类错误' }] },
    { receipts: [{ task_id: 2, kind: 'repair', round: 4, message: '轮数错误' }] },
    { receipts: [{ task_id: 2, kind: 'repair', round: 1, message: ' ' }] },
    { timeline: [{ ...plan.timeline[0], authorized: true }] },
    { tasks: [{ ...plan.tasks[1], dependsOn: [1] }] },
    { tasks: [{ ...plan.tasks[1], role: 'other' }] },
  ]) {
    payload = { ...plan, ...change }
    await assert.rejects(readTask(id, signal))
  }
})

test('退回批次与修复轮数、角色和当前待修编号一致，达上限不能确认', async t => {
  const task = blockedReview()
  let payload: unknown = task
  t.mock.method(globalThis, 'fetch', async () => Response.json(payload))
  assert.deepEqual(await readTask(id, signal), task)
  const closed = task.defect_batches.slice(0, 3)
  const last = task.defect_batches[3]
  for (const bad of [
    { defect_batches: undefined }, { defect_batches: closed }, { repair_rounds: 2 },
    { stop_reason: null }, { actions: ['confirm'], requires_execution_authorization: true },
    { completed_ids: [3] }, { task_id: 3 }, { phase: 'review' },
    ...[{ test_id: 2 }, { target_ids: [1, 2] }, { target_ids: [] }, { target_ids: [2, 2] },
      { pending_ids: [2] }, { pending_ids: [3, 2] }, { pending_ids: [] }, { pending_ids: [2, 4] }]
      .map(change => ({ defect_batches: [...closed, { ...last, ...change }] })),
  ]) {
    payload = { ...task, ...bad }
    await assert.rejects(readTask(id, signal))
  }
})

test('只接受历史只读契约，拒绝缺字段、授权标记、决策令牌和旧操作列表', async t => {
  let payload: unknown = waiting
  const reads = t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    assert.equal(path, '/api/tasks/' + id)
    assert.equal(options.method, undefined)
    assert.equal(options.headers, undefined)
    assert.equal(options.body, undefined)
    assert.equal(options.mode, 'same-origin')
    assert.equal(options.redirect, 'error')
    assert.equal(options.cache, 'no-store')
    return Response.json(payload)
  })
  const invalid = [
    ...[undefined, null, {}, ['confirm'], ['cancel'], ['supplement'], ['other']].map(actions => ({ actions })),
    ...[undefined, false, '', 'old-token'].map(decision_token => ({ decision_token })),
    ...[undefined, null, true, 0, 'false'].map(requires_execution_authorization => ({ requires_execution_authorization })),
    { actions: ['confirm', 'supplement', 'cancel'], decision_token: 'old-token' },
    { actions: ['confirm', 'cancel'], decision_token: 'old-token', requires_execution_authorization: true },
  ]
  for (const view of [waiting, plan]) {
    payload = view
    assert.deepEqual(await readTask(id, signal), view)
    for (const change of invalid) {
      payload = { ...view, ...change }
      await assert.rejects(readTask(id, signal))
    }
  }
  assert.equal(reads.mock.callCount(), 2 * (invalid.length + 1))
})

test('操作记录按版本升序回读，拒绝伪造动作、重复版本和越权历史', async t => {
  const confirmed = { action: 'confirm', expected_revision: 7, timestamp, authorized: true }
  const cancelled = { action: 'cancel', expected_revision: 11, timestamp, authorized: false }
  let timeline = [...plan.timeline, confirmed, cancelled]
  t.mock.method(globalThis, 'fetch', async () => Response.json({
    ...plan, status: 'cancelled', question: null, revision: 12, timeline,
  }))
  assert.deepEqual((await readTask(id, signal)).timeline, timeline)
  for (timeline of [
    [confirmed, confirmed], [cancelled, confirmed],
    [{ ...confirmed, expected_revision: 12 }], [{ ...confirmed, timestamp: 'invalid' }],
    [{ ...cancelled, authorized: true }], [{ ...cancelled, action: 'resume' }],
  ]) await assert.rejects(readTask(id, signal))
})
