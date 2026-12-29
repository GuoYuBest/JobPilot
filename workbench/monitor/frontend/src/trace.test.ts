import assert from 'node:assert/strict'
import { test } from 'node:test'
import { buildTraces, type LogEvent } from './trace.ts'

const base = Date.parse('2026-01-01T00:00:00Z')
const backend = { role: 'backend_developer' }
const frontend = { role: 'frontend_developer' }
const command = { tool: 'command_execution', item_id: 'item_1' }

function row(event: string, ms: number, fields: Partial<LogEvent> = {}): LogEvent {
  return {
    timestamp: new Date(base + ms).toISOString(),
    request_id: 'a',
    event,
    level: 'INFO',
    message: event,
    ...fields,
  }
}

test('工具失败与最终路由成功分开统计，只计 turn.completed 用量和链实际耗时', () => {
  const events = [
    row('request.started', 0),
    row('intent.started', 1),
    row('turn.completed', 4, {
      input_tokens: 100,
      cached_input_tokens: 60,
      output_tokens: 18,
      reasoning_output_tokens: 8,
    }),
    row('chain.completed', 5, { stage: 'intent', elapsed_ms: 4 }),
    row('intent.matched', 5, { ...backend, intent: 'execution' }),
    row('agent.created', 6, { ...backend, elapsed_ms: 1 }),
    row('agent.started', 7, backend),
    row('tool.started', 8, { ...backend, ...command }),
    row('tool.failed', 12, { ...backend, ...command, exit_code: 1 }),
    row('turn.completed', 15, {
      ...backend,
      input_tokens: 80,
      cache_write_input_tokens: 10,
      output_tokens: 2,
    }),
    row('model.completed', 16, { ...backend, elapsed_ms: 8, input_tokens: 80, output_tokens: 2 }),
    row('chain.completed', 16, { ...backend, elapsed_ms: 9.2 }),
    row('execution.report', 17, { ...backend, status: 'completed' }),
    row('intent.routed', 17, { intent: 'execution' }),
    row('request.finished', 18, { status: 'routed', elapsed_ms: 18.24 }),
  ]
  const [trace] = buildTraces(events)
  assert.equal(trace.status, 'routed')
  assert.equal(trace.state, 'success')
  assert.equal(trace.intent, 'execution')
  assert.equal(trace.elapsedMs, 18.24)
  assert.deepEqual([trace.inputTokens, trace.outputTokens], [180, 20])
  assert.deepEqual([trace.toolCount, trace.failedTools], [1, 1])
  assert.deepEqual(
    trace.steps.map((step) => step.kind),
    ['request', 'intent', 'agent', 'tool', 'result'],
  )
  const [, intent, agent, tool] = trace.steps
  assert.deepEqual([intent.inputTokens, intent.outputTokens, intent.elapsedMs], [100, 18, 4])
  assert.deepEqual([agent.inputTokens, agent.outputTokens, agent.elapsedMs], [80, 2, 9.2])
  assert.equal(agent.state, 'success')
  assert.equal(tool.parentId, agent.id)
  assert.equal(tool.state, 'failed')
  assert.equal(tool.elapsedMs, 4)
  assert.strictEqual(tool.events[0], events[7])
})

test('跨角色和意图阶段复用同一 item_id 时各自配对，支持仅有结束事件和未确认结果', () => {
  const [trace] = buildTraces([
    row('intent.started', 0),
    row('tool.started', 1, command),
    row('tool.completed', 2, command),
    row('agent.started', 3, backend),
    row('agent.started', 3, frontend),
    row('tool.started', 4, { ...backend, ...command }),
    row('tool.started', 5, { ...frontend, ...command }),
    row('tool.completed', 6, { ...backend, item_id: 'item_1' }),
    row('tool.unconfirmed', 8, { ...frontend, ...command }),
    row('tool.completed', 9, { ...backend, ...command }),
    row('tool.completed', 10, { ...frontend, tool: 'file_change', file_count: 2 }),
  ])
  const [intent, a, b] = trace.steps.filter((step) => step.kind !== 'tool')
  const tools = trace.steps.filter((step) => step.kind === 'tool')
  assert.deepEqual(trace.roles, [backend.role, frontend.role])
  assert.equal(trace.toolCount, 5)
  assert.equal(trace.failedTools, 0)
  assert.deepEqual(
    tools.map((t) => t.parentId),
    [intent.id, a.id, b.id, a.id, b.id],
  )
  assert.deepEqual(
    tools.map((t) => t.elapsedMs),
    [1, 2, 3, undefined, undefined],
  )
  assert.deepEqual(
    tools.map((t) => t.state),
    ['success', 'success', 'unknown', 'success', 'success'],
  )
  assert.equal(new Set(trace.steps.map((step) => step.id)).size, trace.steps.length)
})

test('同角色交错调用复用工具编号，各自保留耗时与用量，模型事件不重复计量', () => {
  const a = { ...backend, agent_call_id: 'a'.repeat(32) }
  const b = { ...backend, agent_call_id: 'b'.repeat(32) }
  const events = [
    row('request.started', 0, { intent: 'execution' }),
    row('agent.started', 1, a), row('tool.started', 2, { ...a, ...command }),
    row('agent.started', 2, b), row('tool.started', 2, { ...b, ...command }),
    row('tool.failed', 4, { ...b, ...command }), row('turn.completed', 4, { ...b, input_tokens: 15 }),
    row('chain.failed', 5, { ...b, elapsed_ms: 3 }),
    row('tool.completed', 6, { ...a, ...command }),
    row('turn.completed', 7, { ...a, input_tokens: 24, cached_input_tokens: 14, output_tokens: 4 }),
    row('model.completed', 8, { ...a, input_tokens: 24, elapsed_ms: 6 }),
    row('chain.completed', 9, { ...a, elapsed_ms: 8 }),
    row('execution.report', 10, { ...a, status: 'completed' }),
  ]
  const [trace] = buildTraces(events, base + 10)
  assert.deepEqual(trace.calls.map(c => [c.id, c.state, c.inputTokens, c.cachedInputTokens, c.outputTokens,
    c.elapsedMs, c.tools[0].state, c.tools[0].elapsedMs]), [
    [a.agent_call_id, 'success', 24, 14, 4, 8, 'success', 4],
    [b.agent_call_id, 'failed', 15, undefined, undefined, 3, 'failed', 2],
  ])
  assert.equal(trace.inputTokens, 39)
  assert.equal(trace.toolCount, 2)
  assert.equal(trace.failedTools, 1)
  assert.equal(trace.steps.find(s => s.kind === 'agent')?.elapsedMs, 11)
  assert.ok(trace.calls.every(c => c.events.every(e => e.agent_call_id === c.id)))
  const [partial] = buildTraces(events.slice(4))
  assert.equal(partial.calls[0].tools[0].id, trace.calls[1].tools[0].id)
  assert.equal(partial.calls[1].tools[0].elapsedMs, undefined)
  assert.equal(partial.calls[1].calledAt, undefined)
})

test('角色或启动冲突不归属，旧工具不跨恢复接续，另一请求的同号调用独立', () => {
  const a = { ...backend, agent_call_id: 'a'.repeat(32) }
  const b = { ...backend, agent_call_id: 'b'.repeat(32) }
  const [other, trace] = buildTraces([
    row('agent.started', 0, a), row('chain.completed', 1, { ...a, ...frontend }),
    row('agent.started', 2, b), row('agent.started', 3, b),
    row('tool.started', 4, { ...backend, ...command }), row('request.resumed', 5),
    row('tool.completed', 6, { ...backend, ...command }),
    row('agent.started', 7, { ...a, request_id: 'other' }),
  ], base + 10)
  assert.equal(trace.toolCount, 2)
  assert.equal(trace.calls.length, 0)
  assert.equal(other.calls[0].id, a.agent_call_id)
})

test('同一角色下一轮重用编号时，缺失的结束记录保持未确认', () => {
  const [trace] = buildTraces(
    [
      row('request.started', 0),
      row('agent.started', 1, backend),
      row('tool.started', 2, { ...backend, ...command }),
      row('turn.completed', 4, { ...backend, input_tokens: 10 }),
      row('turn.started', 6, backend),
      row('tool.completed', 8, { ...backend, ...command, exit_code: 1 }),
      row('turn.completed', 10, { ...backend, input_tokens: 15 }),
    ],
    base + 11,
  )
  assert.equal(trace.state, 'running')
  assert.equal(trace.inputTokens, 25)
  assert.deepEqual([trace.toolCount, trace.failedTools], [2, 1])
  assert.deepEqual(
    trace.steps.filter((s) => s.kind === 'tool').map((s) => [s.state, s.elapsedMs]),
    [
      ['unknown', undefined],
      ['failed', undefined],
    ],
  )
})

test('按最后活动排序，保留事件原对象和同毫秒写入顺序，输入不变', () => {
  const later = row('request.finished', 20, { status: 'routed' })
  const first = row('request.started', 0, { timestamp: '2026-01-01T08:00:00+08:00' })
  const second = row('intent.started', 0)
  const other = row('request.started', 10, { request_id: 'b' })
  const original = [later, other, first, second]
  const traces = buildTraces(original, base + 25)
  assert.deepEqual(
    traces.map((t) => t.id),
    ['a', 'b'],
  )
  assert.deepEqual(traces[0].events, [first, second, later])
  assert.strictEqual(traces[0].events[0], first)
  assert.strictEqual(original[0], later)
  assert.equal(traces[0].elapsedMs, 20)
  assert.equal(traces[1].elapsedMs, 15)
})

test('未结束请求只在有近期活动时显示运行，预先创建但未调用的角色保持未确认', () => {
  const events = [
    row('request.started', 0),
    row('agent.reused', 1, backend),
    row('agent.created', 2, frontend),
    row('agent.started', 3, backend),
    row('tool.started', 4, { ...backend, ...command }),
  ]
  const [active] = buildTraces(events, base + 10)
  assert.equal(active.state, 'running')
  assert.deepEqual(
    active.steps.map((s) => s.state),
    ['success', 'running', 'unknown', 'running'],
  )
  assert.equal(active.steps[1].elapsedMs, 7)
  assert.equal(active.steps[1].calledAt, events[3].timestamp)
  assert.equal(active.steps[2].calledAt, undefined)
  assert.equal(active.steps[3].elapsedMs, 6)
  assert.equal(
    active.steps.some((s) => s.kind === 'result'),
    false,
  )
  const [stale] = buildTraces(events, base + 300_005)
  assert.equal(stale.state, 'unknown')
  assert.equal(stale.elapsedMs, undefined)
  assert.equal(
    stale.steps.some((step) => step.state === 'running'),
    false,
  )
})

test('仅命中角色但无执行权限时不生成 Agent，入口拦截时不生成意图', () => {
  const [denied] = buildTraces([
    row('request.started', 0),
    row('intent.matched', 1, { ...backend, intent: 'execution' }),
    row('intent.blocked', 2),
    row('request.finished', 3, { status: 'unavailable' }),
  ])
  assert.equal(denied.state, 'blocked')
  assert.deepEqual(denied.roles, [backend.role])
  assert.deepEqual(denied.candidateRoles, [backend.role])
  assert.deepEqual(denied.calledRoles, [])
  assert.deepEqual(
    denied.steps.map((s) => s.kind),
    ['request', 'intent', 'result'],
  )
  assert.equal(denied.steps[1].state, 'blocked')
  const [disabled] = buildTraces([
    row('request.started', 0),
    row('request.blocked', 1),
    row('request.finished', 2, { status: 'unavailable' }),
  ])
  assert.deepEqual(
    disabled.steps.map((s) => s.kind),
    ['request', 'result'],
  )
  const [repairBlocked] = buildTraces([
    row('request.resumed', 0),
    row('request.repair.blocked', 1),
    row('request.finished', 2, { status: 'unavailable' }),
  ])
  assert.equal(repairBlocked.state, 'blocked')
  assert.deepEqual(repairBlocked.calledRoles, [])
})

test('多角色中断时按开始处理的顺序去重，排除仅创建、复用及仅有工具记录的角色', () => {
  const [trace] = buildTraces([
    row('request.started', 0, { request_summary: '检查日志监测' }),
    row('intent.matched', 1, frontend),
    row('intent.matched', 2, backend),
    row('intent.matched', 2, frontend),
    row('agent.created', 3, frontend),
    row('agent.reused', 4, backend),
    row('agent.reused', 4, { role: 'project_manager' }),
    row('agent.started', 5, backend),
    row('agent.started', 5, backend),
    row('tool.failed', 6, { ...command, role: 'code_reviewer' }),
    row('execution.report', 7, { ...backend, status: 'blocked' }),
    row('request.finished', 8, { status: 'unavailable' }),
  ])
  assert.equal(trace.requestSummary, '检查日志监测')
  assert.deepEqual(trace.candidateRoles, [frontend.role, backend.role])
  assert.deepEqual(trace.calledRoles, [backend.role])
  assert.equal(trace.state, 'blocked')
})

test('摘要只取请求开始事件，截断窗口不从其他事件恢复摘要或候选角色', () => {
  const [partial] = buildTraces([
    row('agent.started', 0, { ...frontend, request_summary: '展示需求摘要' }),
    row('agent.started', 1, backend),
    row('intent.routed', 2, { role_count: 3 }),
  ])
  assert.equal(partial.requestSummary, undefined)
  assert.deepEqual(partial.candidateRoles, [])
  assert.deepEqual(partial.calledRoles, [frontend.role, backend.role])
})

test('同编号工具名称来自同一角色的开始或结束，名称冲突时保留两条证据', () => {
  const [trace] = buildTraces([
    row('tool.started', 0, { ...command, ...frontend, tool_name: 'npm' }),
    row('tool.started', 1, { ...command, ...backend }),
    row('tool.completed', 2, { ...command, ...backend, tool_name: 'git' }),
    row('tool.failed', 3, { ...command, ...frontend }),
    row('tool.started', 4, { ...command, ...backend, tool_name: 'rg' }),
    row('tool.completed', 5, { ...command, ...backend, tool_name: 'python' }),
  ])
  assert.deepEqual(
    trace.steps.map((step) => [step.toolName, step.state, step.elapsedMs]),
    [
      ['npm', 'failed', 3],
      ['git', 'success', 1],
      ['rg', 'unknown', undefined],
      ['python', 'success', undefined],
    ],
  )
  assert.equal(trace.events[1].tool_name, undefined)
})

test('同一工具不同操作不能因编号复用而错误归因', () => {
  const common = { ...command, ...backend, tool_name: 'git' }
  const [trace] = buildTraces([
    row('tool.started', 0, { ...common, tool_action: 'git status' }),
    row('tool.failed', 2, { ...common, tool_action: 'git diff', failure_reason: '权限不足' }),
  ])
  assert.deepEqual(
    trace.steps.map((step) => [step.toolAction, step.state, step.elapsedMs]),
    [['git status', 'unknown', undefined], ['git diff', 'failed', undefined]],
  )
  assert.equal(trace.failedTools, 1)
})

test('窗口淘汰较早事件后仍能按原节点定位同一次调用，同毫秒的重复记录独立展示', () => {
  const rows = [
    row('tool.completed', 1, command),
    row('tool.started', 2, command),
    row('tool.failed', 3, command),
  ]
  const [before] = buildTraces(rows)
  const [after] = buildTraces([...rows.slice(1), row('tool.failed', 3, command), row('tool.failed', 3, command)])
  assert.equal(before.steps[1].id, after.steps[0].id)
  assert.equal(new Set(after.steps.map((s) => s.id)).size, 3)
  assert.equal(after.toolCount, 3)
})

test('截断丢失意图时链结束不能确认执行，仅明确只读或收到完成回执才确认', () => {
  const agent = { ...backend, agent_call_id: 'd'.repeat(32) }
  const begin = row('agent.started', 1, agent)
  const chain = row('chain.completed', 2, agent)
  for (const events of [[row('request.started', 0, { intent: 'execution' }), begin, chain],
    [begin, chain], [chain]]) {
    const [trace] = buildTraces(events, base + 5)
    assert.equal(trace.calls[0].state, 'unknown')
    assert.equal(trace.steps.find(step => step.kind === 'agent')?.state, 'unknown')
  }
  for (const intent of ['discussion', 'draft']) {
    const [trace] = buildTraces([row('intent.matched', 0, { intent }), begin, chain])
    assert.equal(trace.calls[0].state, 'success')
  }
  const [confirmed] = buildTraces([chain, row('execution.report', 3, { ...agent, status: 'completed' })])
  assert.equal(confirmed.calls[0].state, 'success')
  const [resumed] = buildTraces([row('request.started', 0), begin, row('request.resumed', 3)], base + 5)
  assert.equal(resumed.state, 'running')
  assert.equal(resumed.calls[0].state, 'unknown')
})

test('链完成无法单独确认执行结果，失败和受限以角色回执为准', () => {
  const chain = row('chain.completed', 1, backend)
  const end = row('request.finished', 3, { status: 'error', intent: 'execution' })
  const [failed] = buildTraces([chain, row('execution.report', 2, { ...backend, status: 'failed' }), end])
  assert.equal(failed.state, 'failed')
  assert.equal(failed.steps[0].state, 'failed')
  const [blocked] = buildTraces([chain, row('execution.report', 2, { ...backend, status: 'blocked' }), end])
  assert.equal(blocked.steps[0].state, 'blocked')
  const [partial] = buildTraces([chain, end])
  assert.equal(partial.steps[0].state, 'unknown')
})

test('开发知识告警保持在请求日志中，意图成功与执行失败分别显示', () => {
  const warning = row('knowledge.failed', 3, { level: 'WARNING' })
  const [trace] = buildTraces([
    row('request.started', 0),
    row('intent.started', 1),
    row('intent.matched', 2, frontend),
    warning,
    row('agent.started', 4, frontend),
    row('execution.invalid', 5, { ...frontend, level: 'ERROR' }),
    row('request.finished', 6, { intent: 'execution', status: 'error' }),
  ])

  assert.deepEqual(trace.candidateRoles, [frontend.role])
  assert.deepEqual(trace.steps.map(({ kind, state }) => [kind, state]), [
    ['request', 'success'], ['intent', 'success'], ['agent', 'failed'], ['result', 'failed'],
  ])
  assert.strictEqual(trace.events[3], warning)
  assert.ok(trace.steps.every(step => !step.events.includes(warning)))
})

test('意图链实际失败时仍显示失败', () => {
  const [trace] = buildTraces([
    row('request.started', 0),
    row('intent.started', 1),
    row('chain.failed', 2, { stage: 'intent', level: 'ERROR' }),
    row('request.finished', 3, { status: 'error' }),
  ])

  assert.equal(trace.steps.find(step => step.kind === 'intent')?.state, 'failed')
  assert.equal(trace.steps.find(step => step.kind === 'result')?.state, 'failed')
})

const firstAudit = [
  'request.started', 'pilot.plan.dispatched', 'pilot.manager.ready', 'pilot.review.completed',
  'pilot.developer.claimed', 'pilot.developer.started', 'pilot.developer.ready',
  'pilot.tester.claimed', 'pilot.tester.started', 'pilot.tester.passed',
  'pilot.audit.claimed', 'pilot.audit.started',
].map((name, index) => row(name, index))

test('同候选续审保留受阻记录，并在新审查通过后显示交付', () => {
  const blocked = row('pilot.audit.blocked', 12)
  const retry = row('pilot.audit.retry_claimed', 13)
  const duplicate = row(retry.event, 14)
  const restarted = row('pilot.audit.started', 15)
  const passed = row('pilot.audit.passed', 16)
  const delivered = row('pilot.developer.completed', 17)
  const claimedEvents = [...firstAudit, blocked, retry, duplicate]
  const [claimed] = buildTraces(claimedEvents, base + 20)
  assert.equal(claimed.pilot?.state, 'unknown')
  assert.match(claimed.pilot?.label ?? '', /同候选只读续审已认领/)
  assert.deepEqual(claimed.pilot?.events.slice(-2), [blocked, retry])

  const [running] = buildTraces([...claimedEvents, restarted], base + 20)
  assert.equal(running.pilot?.state, 'running')
  const [finished] = buildTraces([...claimedEvents, restarted, passed, delivered], base + 20)
  assert.equal(finished.pilot?.state, 'success')
  assert.equal(finished.pilot?.repairRound, 0)
  assert.equal(finished.pilot?.current.event, delivered)
  assert.deepEqual(finished.pilot?.events.slice(-5), [blocked, retry, restarted, passed, delivered])
  assert.ok(finished.events.includes(blocked))
})

test('续审忽略非法前驱和异号事件，仍要求审查启动和通过才可交付', () => {
  const blocked = row('pilot.audit.blocked', 12)
  const defects = row('pilot.audit.defects', 12)
  const retry = row('pilot.audit.retry_claimed', 13)
  const passed = row('pilot.audit.passed', 14)
  const delivered = row('pilot.developer.completed', 15)
  const invalidSequences = [
    [...firstAudit, retry],
    [...firstAudit, defects, retry, passed],
    [...firstAudit, blocked, { ...retry, request_id: 'other' }, passed],
  ]
  for (const sequence of invalidSequences) {
    const pilot = buildTraces([...sequence, delivered], base + 20).find(trace => trace.id === 'a')?.pilot
    assert.ok(pilot)
    assert.ok(!pilot.events.some(event => event.event === retry.event))
    assert.ok(!pilot.events.includes(delivered))
  }

  const [pending] = buildTraces([...firstAudit, blocked, retry, passed, delivered], base + 20)
  assert.equal(pending.pilot?.state, 'unknown')
  assert.ok(!pending.pilot?.events.includes(passed))
  assert.ok(!pending.pilot?.events.includes(delivered))

  const restarted = row('pilot.audit.started', 14)
  const failedAgain = row('pilot.audit.defects', 15)
  const repair = row('pilot.repair.1.claimed', 16)
  const [repairing] = buildTraces([...firstAudit, blocked, retry, restarted, failedAgain, repair], base + 20)
  assert.equal(repairing.pilot?.repairRound, 1)
  assert.equal(repairing.pilot?.current.event, repair)
  assert.ok(repairing.pilot?.events.includes(failedAgain))
})

test('有编号的残缺请求保留证据，无编号事件不参与请求投影', () => {
  assert.deepEqual(buildTraces([]), [])
  const result = buildTraces(
    [
      row('config.failed', 0, { request_id: '-' }),
      row('agent.created', 0, { ...frontend, request_id: '-' }),
      row('tool.completed', 1, { ...backend, ...command }),
      row('turn.completed', 2, { ...backend, output_tokens: 0 }),
    ],
    base + 3,
  )
  assert.equal(result.length, 1)
  const [partial] = result
  assert.equal(partial.events.length, 2)
  assert.equal(partial.state, 'unknown')
  assert.deepEqual(
    partial.steps.map((s) => s.kind),
    ['tool', 'agent'],
  )
  assert.equal(partial.steps[0].parentId, partial.steps[1].id)
  assert.equal(partial.inputTokens, undefined)
  assert.equal(partial.outputTokens, 0)
})
