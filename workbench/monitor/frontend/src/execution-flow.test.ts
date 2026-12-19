import assert from 'node:assert/strict'
import { test } from 'node:test'
import { executionFlow, spaceColumns, stepEvidence, stride } from './execution-flow.ts'
import { id, other, plan } from './task-fixtures.ts'
import { buildTraces, type LogEvent } from './trace.ts'
import type { Workflow } from './workflow.ts'

const now = Date.parse('2026-01-01T01:00:00Z')
function event(event: string, role?: string, status?: string): LogEvent {
  return { event, role, status, intent: 'execution', message: event, level: 'INFO', request_id: id,
    timestamp: new Date(now).toISOString() }
}
const start = event('request.started')
const manager = event('agent.started', 'project_manager')
const dev = event('agent.started', 'frontend_developer')
const testCall = event('agent.started', 'test_engineer')
const done = event('execution.report', 'frontend_developer', 'completed')
const workflow: Workflow = {
  request_id: id,
  stages: [
    { stage: 'document', status: 'completed' }, { stage: 'development', status: 'running' },
    { stage: 'testing', status: 'pending' }, { stage: 'review', status: 'pending' },
  ],
  tasks: [
    { ...plan.tasks[1], status: 'running' },
    { ...plan.tasks[0], status: 'pending' },
  ],
}

test('执行图按调用与计划顺序展示全部角色，计划节点不虚构调用、回执或日志', () => {
  const [trace] = buildTraces([start, event('intent.matched','frontend_developer'),
    event('agent.created','test_engineer'), manager, dev], now)
  const original = JSON.stringify(trace)
  const flow = executionFlow(trace, workflow)
  assert.deepEqual(flow.stages.map(s => s.id), ['request','intent','agent-project_manager',
    'agent-frontend_developer','agent-test_engineer','agent-code_reviewer'])
  assert.deepEqual(flow.stages.filter(s => s.state === 'running').map(s => s.role), ['frontend_developer'])
  assert.equal(flow.current?.activity, 'live')
  assert.equal(flow.stages.at(-1)?.calledAt, undefined)
  assert.deepEqual(flow.stages.at(-1)?.events, [])
  assert.equal(stepEvidence(flow.stages[2], trace, workflow).find(s => s.key === 'document')?.label, '已完成')
  assert.equal(JSON.stringify(trace), original)
})

test('按同请求的调用编号关联返修和回执，日志截断、旧记录与角色冲突不猜配', () => {
  const run = { role: 'frontend_developer', phase: 'task' as const, task_id: 2, model: null,
    effort: null, escalated: false, context_chars: null, reused_reads: null, eligible_reads: null }
  const repair = { ...run, phase: 'repair' as const, agent_call_id: other }
  const receipt = { task_id: 2, kind: 'repair' as const, round: 1, message: '已修复', agent_call_id: other }
  const task = { ...plan, dispatch_runs: [run, { ...run, agent_call_id: id }, repair], receipts: [receipt] }
  const [trace] = buildTraces([start, dev, { ...dev, agent_call_id: other }, { ...done, agent_call_id: other }], now)
  const { calls } = executionFlow(trace, workflow, task)
  assert.equal(calls.length, 2)
  assert.equal(calls[0].activity, undefined)
  assert.equal(calls[1].activity?.state, 'success')
  assert.equal(calls[1].run, repair)
  assert.deepEqual(calls[1].receipts, [receipt])
  assert.equal(executionFlow(trace, workflow, { ...task, request_id: other }).calls[0].run, undefined)
  const [conflict] = buildTraces([start, { ...testCall, agent_call_id: other }], now)
  assert.equal(executionFlow(conflict, workflow, task).calls[1].activity, undefined)
})

test('同角色返工保留首次顺序和回向关系，当前高亮随本轮实际调用转移', () => {
  const events = [start, manager, dev, done, testCall]
  const active = executionFlow(buildTraces(events, now)[0])
  assert.equal(active.current?.role, 'test_engineer')
  const again = executionFlow(buildTraces([...events, dev, done, testCall, dev], now)[0])
  assert.deepEqual(again.stages.map(s => s.id), active.stages.map(s => s.id))
  assert.deepEqual(again.returns, [{ source: 'agent-test_engineer', target: 'agent-frontend_developer' }])
  assert.equal(again.current?.role, 'frontend_developer')
  assert.equal(again.stages.filter(s => s.activity).length, 1)
})

test('静默只提示待核实，结束、暂停、断线和已知中断均不显示正在执行', () => {
  const events = [start, manager, dev]
  const stale = executionFlow(buildTraces(events, now + 300000)[0], workflow)
  assert.equal(stale.current?.activity, 'stale')
  assert.equal(stale.current?.role, 'frontend_developer')
  assert.ok(stale.stages.every(step => step.state !== 'running'))
  for (const terminal of [event('request.finished',undefined,'routed'), event('request.paused'),
    event('request.cancelled')]) {
    assert.equal(executionFlow(buildTraces([...events, terminal], now)[0], workflow).current, undefined)
  }
  const [trace] = buildTraces(events, now)
  assert.equal(executionFlow(trace, workflow, undefined, false).current, undefined)
  assert.equal(executionFlow(trace, workflow, { ...plan, status:'unconfirmed',
    stop_reason: 'monitor_interrupted' }).current, undefined)
  assert.equal(executionFlow(trace, workflow, plan).current, undefined)
})

test('不按候选角色创建实际调用，不复用其他请求的计划和当前步骤', () => {
  const [trace] = buildTraces([start, event('intent.matched', 'frontend_developer'),
    event('intent.blocked'),event('request.finished',undefined,'unavailable')],now)
  const flow = executionFlow(trace,{...workflow, request_id: other},{...plan, request_id: other})
  assert.deepEqual(flow.stages.map(s => s.kind), ['request','intent','result'])
  assert.equal(flow.current, undefined)
})

test('左右拖过相邻角色时保持先后顺序和分支间距，刷新保留坐标，不修改快照', () => {
  const ids = ['request', 'agent-front', 'agent-back', 'agent-test']
  for (const x of [-380, 60, 310, 810]) {
    const moved = { 'agent-front': { x, y: -60 } }
    const result = spaceColumns(ids, moved, 'agent-front')
    assert.deepEqual(result['agent-front'], { x, y: -60 })
    for (let i = 1; i < ids.length; i++) assert.ok(result[ids[i]].x - result[ids[i-1]].x >= stride)
    assert.deepEqual(spaceColumns(ids, result), result)
    assert.deepEqual(moved, { 'agent-front': { x, y: -60 } })
    const extended = spaceColumns([...ids, 'result'], result)
    assert.ok(extended.result.x >= extended['agent-test'].x + stride)
  }
})
