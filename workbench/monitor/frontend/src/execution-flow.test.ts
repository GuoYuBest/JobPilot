import assert from 'node:assert/strict'
import { test } from 'node:test'
import { executionFlow, spaceColumns, stageColumns, stepEvidence, stride, type FlowStep } from './execution-flow.ts'
import { id, other, plan, repairHistory, waiting } from './task-fixtures.ts'
import { buildTraces, emptyTrace, type LogEvent } from './trace.ts'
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
  assert.deepEqual(flow.stages.map(s => s.id), ['request','agent-project_manager',
    'agent-frontend_developer','agent-test_engineer','agent-code_reviewer'])
  assert.deepEqual(flow.stages.filter(s => s.state === 'running').map(s => s.role), ['frontend_developer'])
  assert.equal(flow.current?.activity, 'live')
  assert.equal(flow.stages.at(-1)?.calledAt, undefined)
  assert.deepEqual(flow.stages.at(-1)?.events, [])
  assert.equal(stepEvidence(flow.stages[1], trace, workflow).find(s => s.key === 'document')?.label, '已完成')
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

const [documentRun, breakdownRun] = repairHistory().task.dispatch_runs
const planned = { ...plan, dispatch_runs: [documentRun, breakdownRun] }
const savedDoc = ['success', '文档已保存']
const savedPlan = ['success', '计划已保存']
const unknown = ['unknown', '未确认']

function planningResults(task: typeof plan, events: LogEvent[] = []) {
  const trace = events.length ? buildTraces([start, ...events], now)[0] : emptyTrace(id)
  return executionFlow(trace, undefined, task).stages.filter(s => s.agentCallId)
    .map(s => [s.state, s.call?.result])
}

test('等待执行授权时纯快照可确认规划成果，免拆分时不补造拆分调用', () => {
  assert.deepEqual(planningResults(planned), [savedDoc, savedPlan])
  assert.deepEqual(planningResults({ ...planned, phase: 'review' }), [savedDoc, savedPlan])
  const single = { ...plan, dispatch_runs: [documentRun] }
  const stages = executionFlow(emptyTrace(id), undefined, single).stages
  assert.deepEqual(stages.filter(s => s.role === manager.role).map(s => s.call?.result), ['文档已保存'])
})

test('流程图把需求文档与任务拆分归入一张卡，保留每次调用的状态和选择编号', () => {
  const callId = breakdownRun.agent_call_id
  const fault = { ...event('chain.failed', manager.role), agent_call_id: callId }
  const [trace] = buildTraces([start, { ...manager, agent_call_id: callId }, fault], now)
  const { stages, steps } = executionFlow(trace, undefined, planned)
  const calls = stages.filter(step => step.role === manager.role)
  const card = stageColumns(stages).find(column => column.id === calls[0].id)
  assert.deepEqual(card?.steps.map(step => [step.id, step.call?.label, step.state]), [
    [calls[0].id, '需求文档', 'success'],
    [calls[1].id, '任务拆分', 'failed'],
  ])
  assert.ok(card?.steps.every(step => steps.find(source => source.id === step.id) === step))
  assert.equal(stageColumns(stages.filter(step => step.id !== calls[1].id))
    .find(column => column.steps[0] === calls[0])?.id, card?.id)
})

test('同角色相邻开发项合列，按角色切换分段，旧记录与计划节点仍单独展示', () => {
  function phase(id: string, role: string, agentCallId?: string): FlowStep {
    return { id, kind: 'agent', role, agentCallId, startedAt: '', events: [], state: 'unknown' }
  }
  const stages = [
    phase('backend-old', 'backend_developer'),
    phase('backend-1', 'backend_developer', '1'),
    phase('backend-2', 'backend_developer', '2'),
    phase('test-1', 'test_engineer', '3'),
    phase('backend-repair', 'backend_developer', '4'),
    phase('review-planned', 'code_reviewer'),
  ]
  const grouped = stageColumns(stages)
  assert.deepEqual(grouped.map(({ id, steps }) => [id, steps.map(step => step.id)]), [
    ['backend-old', ['backend-old']],
    ['backend-1', ['backend-1', 'backend-2']],
    ['test-1', ['test-1']],
    ['backend-repair', ['backend-repair']],
    ['review-planned', ['review-planned']],
  ])
  assert.deepEqual(grouped.flatMap(column => column.steps), stages)
})

test('阶段未推进或成果缺失，不能靠调用记录确认文档或计划', () => {
  for (const missing of [{ goal: null }, { scope: ' ' }, { acceptance: null }])
    assert.deepEqual(planningResults({ ...planned, ...missing }), [unknown, unknown])
  for (const phase of ['intent', 'document'] as const)
    assert.deepEqual(planningResults({ ...planned, phase, status: 'unconfirmed' }), [unknown, unknown])
  for (const missing of [{ dispatch: null }, { tasks: [] }, { phase: 'breakdown' as const }])
    assert.deepEqual(planningResults({ ...planned, ...missing }), [savedDoc, unknown])
})

test('重复澄清只归属最后一次同阶段调用，后续无编号也不能沿用前次编号', () => {
  const docs = [documentRun, { ...documentRun, agent_call_id: other }]
  const pending = { ...waiting, phase: 'document' as const, dispatch_runs: docs }
  assert.deepEqual(planningResults(pending), [unknown, ['blocked', '待澄清']])
  assert.deepEqual(planningResults({ ...pending, status: 'blocked' }), [unknown, ['blocked', '受阻']])
  assert.deepEqual(planningResults({ ...plan, dispatch_runs: [...docs, breakdownRun] }),
    [unknown, savedDoc, savedPlan])
  const legacy = planned.dispatch_runs.map(run => ({ ...run, agent_call_id: undefined }))
  assert.deepEqual(planningResults({ ...plan, dispatch_runs: [documentRun, legacy[0], breakdownRun, legacy[1]] }),
    [unknown, unknown])
})

test('同号角色冲突、重复启动和明确失败或受阻不能被规划快照覆盖', () => {
  const agent_call_id = documentRun.agent_call_id
  const started = { ...manager, agent_call_id }
  assert.deepEqual(planningResults(planned, [{ ...dev, agent_call_id }]), [unknown, savedPlan])
  assert.deepEqual(planningResults(planned, [started, started]), [unknown, savedPlan])
  const failed = { ...event('chain.failed', manager.role), agent_call_id }
  const blocked = { ...event('execution.report', manager.role, 'blocked'), agent_call_id }
  assert.deepEqual(planningResults(planned, [started, failed]), [['failed', '失败'], savedPlan])
  assert.deepEqual(planningResults(planned, [started, blocked]), [['blocked', '受阻'], savedPlan])
  const ended = { ...event('chain.completed', manager.role), agent_call_id }
  assert.deepEqual(planningResults({ ...planned, request_id: other }, [started, ended]), [unknown])
})

test('按真实顺序拆分两轮返修，工具、用量、回执和角色证据不跨轮', () => {
  const { task, events } = repairHistory()
  const [trace] = buildTraces(events)
  const before = JSON.stringify(trace)
  const flow = executionFlow(trace, workflow, task)
  const calls = flow.stages.filter(s => s.kind === 'agent')
  assert.deepEqual(calls.map(s => s.call?.label), [
    '需求文档', '任务拆分', 'T2 · 首次开发', 'T1 · 首测', 'T2 · 第1轮修复',
    'T1 · 第1轮复测', '首次审查', 'T2 · 第2轮修复', 'T1 · 第2轮复测', '第1次复审',
  ])
  assert.deepEqual(calls.slice(0, 2).map(s => s.call?.result), ['文档已保存', '计划已保存'])
  assert.deepEqual(calls.map(s => s.state), ['success', 'success', 'success', 'blocked', 'success',
    'success', 'blocked', 'success', 'success', 'success'])
  assert.equal(flow.current, undefined)
  assert.equal(flow.returns.length, 0)
  assert.equal(new Set(calls.map(s => s.id)).size, calls.length)
  assert.equal(flow.steps.filter(s => s.kind === 'tool').length, trace.toolCount)
  for (const [i, step] of calls.entries()) {
    const run = task.dispatch_runs[i]
    assert.equal(step.agentCallId, run.agent_call_id)
    assert.equal(step.inputTokens, 101 + i)
    assert.equal(step.elapsedMs, 1001 + i)
    assert.deepEqual(stepEvidence(step, trace, workflow), [])
    const tools = flow.steps.filter(s => s.parentId === step.id)
    assert.equal(tools.length, run.task_id ? 1 : 0)
    assert.ok(tools.every(t => t.agentCallId === step.agentCallId))
  }
  assert.equal(JSON.stringify(trace), before)
  const archived = executionFlow(emptyTrace(id), undefined, task)
  assert.deepEqual(archived.stages.map(s => s.id), calls.map(s => s.id))
  assert.deepEqual(archived.stages.slice(0, 2).map(s => [s.state, s.call?.result]), [savedDoc, savedPlan])
  assert.ok(archived.stages.every(s => !s.events.length && !s.calledAt && s.elapsedMs === undefined))
  assert.equal(archived.stages[2].call?.result, '已存回执')
  assert.equal(archived.stages[2].state, 'unknown')
})

test('已保存的旧调用不被滞后流程点亮，实时节点跨签收保持标识且未签收不判成功', () => {
  const { task, events } = repairHistory()
  const repair = task.dispatch_runs[4]
  const start = events.findIndex(e => e.agent_call_id === repair.agent_call_id)
  const pending = { ...task, status: 'unconfirmed' as const, dispatch_runs: task.dispatch_runs.slice(0, 4),
    receipts: task.receipts.slice(0, 2), task_id: 2, phase: 'task' as const }
  const [live] = buildTraces(events.slice(0, start + 2), Date.parse(events[start + 1].timestamp))
  const flow = executionFlow(live, workflow, pending)
  assert.equal(flow.current?.agentCallId, repair.agent_call_id)
  assert.equal(flow.stages.filter(s => s.activity).length, 1)
  assert.equal(executionFlow(live, workflow, pending, false).current, undefined)
  const [ended] = buildTraces(events.slice(0, start + 6), Date.parse(events[start + 5].timestamp))
  const stale = executionFlow(ended, workflow, pending)
  assert.equal(stale.current, undefined)
  assert.equal(stale.stages.find(s => s.id === flow.current?.id)?.call?.result, '角色报告完成')
  assert.equal(executionFlow(ended, workflow, task).stages.find(s => s.id === flow.current?.id)?.state, 'success')
})

test('持久任务的待核实和取消优先于旧日志，近期调用只能用于定位', () => {
  const call = { ...dev, agent_call_id: other }
  const [live] = buildTraces([start, call], now)
  const task = { ...plan, status: 'unconfirmed' as const, recent_call: other }
  const recent = executionFlow(live, workflow, task)
  assert.equal(recent.current?.agentCallId, other)
  assert.equal(recent.current?.activity, 'observed')
  assert.equal(recent.current?.state, 'unknown')
  assert.ok(!recent.stages.some(step => step.state === 'running'))
  assert.equal(executionFlow(live, workflow, { ...task, recent_call: id }).current, undefined)
  assert.equal(executionFlow(live, workflow, { ...task, recent_call: null }).current, undefined)
  const [old] = buildTraces([start, call, event('request.finished', undefined, 'routed')], now)
  const done = executionFlow(old, workflow, task)
  assert.equal(done.current, undefined)
  assert.equal(done.stages.find(step => step.kind === 'result')?.state, 'unknown')
  const cancelled = executionFlow(old, workflow, { ...task, status: 'cancel_requested', recent_call: null })
  assert.equal(cancelled.stages.find(step => step.kind === 'result')?.state, 'blocked')
})

test('修改返修任务、依赖和定位时不影响原计划或另一份返修记录', () => {
  const original = structuredClone(plan)
  const first = repairHistory().task
  const second = repairHistory().task
  first.tasks.push({ ...first.tasks[1], id: 3 })
  first.tasks[0].dependsOn.push(3)
  first.dispatch!.assignments[0].locations.push(2)
  assert.deepEqual(plan, original)
  assert.deepEqual(second.tasks, original.tasks)
  assert.deepEqual(second.dispatch, original.dispatch)
})

test('同角色多任务首测与首次开发分别按原编号判断，不能把第一次执行标成复测', () => {
  const { task } = repairHistory()
  task.tasks.push({ ...task.tasks[0], id: 3 }, { ...task.tasks[1], id: 4 })
  task.dispatch_runs[5].task_id = 3
  task.dispatch_runs[4].phase = 'task'
  task.dispatch_runs[4].task_id = 4
  task.receipts[3].task_id = 3
  task.receipts[2] = { ...task.receipts[2], kind: 'development', task_id: 4, round: 0 }
  const flow = executionFlow(emptyTrace(id), undefined, task)
  assert.equal(flow.stages[4].call?.label, 'T4 · 首次开发')
  assert.equal(flow.stages[5].call?.label, 'T3 · 首测')
})

test('历史混合记录的未编号调用独立汇总，纯日志只展示可确认的调用与工具', () => {
  const { task, events } = repairHistory()
  const first = task.dispatch_runs[2]
  const old = first.agent_call_id
  delete first.agent_call_id
  delete task.receipts[0].agent_call_id
  const [trace] = buildTraces(events.map(row => row.agent_call_id === old
    ? { ...row, agent_call_id: undefined } : row))
  const flow = executionFlow(trace, undefined, task)
  const devs = flow.stages.filter(step => step.role === first.role)
  assert.deepEqual(devs.map(node => node.inputTokens), [103, 105, 108])
  assert.equal(devs[0].call?.label, '未分轮')
  assert.equal(flow.steps.filter(step => step.parentId === devs[0].id).length, 1)
  const logs = executionFlow(trace)
  assert.equal(logs.stages.filter(node => node.kind === 'agent').length, 10)
  assert.ok(logs.stages.every(node => !node.call?.label.includes('修复')))
  const [partial] = buildTraces(events.filter(row => row.event.startsWith('tool.')))
  const tools = executionFlow(partial)
  assert.ok(tools.stages.every(node => node.call?.label === '调用片段' && !node.calledAt))
  assert.equal(tools.steps.filter(step => step.kind === 'tool' && step.parentId).length, 6)
})

test('截断旧调用开头后，同角色新调用不能挤掉旧工具、用量或回执的日志入口', () => {
  const { task, events } = repairHistory()
  const old = task.dispatch_runs[2].agent_call_id
  const repair = task.dispatch_runs[4].agent_call_id
  const tail = events.filter(e => e.agent_call_id === old && e.event !== 'agent.started')
    .map(e => ({ ...e, agent_call_id: undefined }))
  const next = events.filter(e => e.agent_call_id === repair)
  for (const prior of [tail, tail.slice(0, 2), tail.slice(2)]) {
    const [trace] = buildTraces([...prior, ...next])
    const flow = executionFlow(trace)
    assert.deepEqual(flow.stages.map(s => s.inputTokens), [prior.length === 2 ? undefined : 103, 105])
    const [legacy, current] = flow.stages
    assert.equal(legacy.calledAt, undefined)
    assert.equal(legacy.call?.label, '未分轮')
    assert.equal(current.agentCallId, repair)
    const owned = flow.steps.filter(s => s.id === legacy.id || s.parentId === legacy.id)
    assert.ok(prior.every(e => owned.some(step => step.events.includes(e))))
    assert.ok(next.every(e => owned.every(step => !step.events.includes(e))))
  }
  const [created] = buildTraces([event('agent.created', dev.role), event('agent.reused', dev.role), ...next])
  assert.equal(executionFlow(created).stages.length, 1)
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
  assert.deepEqual(flow.stages.map(s => s.kind), ['request','result'])
  assert.equal(flow.current, undefined)
})

test('旧意图识别不占流程节点，识别事件和独立工具仍可核对', () => {
  const intent = { ...event('intent.matched', 'frontend_developer'), stage: 'intent' }
  const tool = { ...event('tool.started'), stage: 'intent', item_id: 'item_0', tool: 'command_execution' }
  const [trace] = buildTraces([start, intent, tool], now)
  const flow = executionFlow(trace)
  assert.ok(trace.events.includes(intent))
  assert.ok(trace.steps.some(step => step.kind === 'intent'))
  assert.ok(!flow.steps.some(step => step.kind === 'intent'))
  assert.ok(flow.steps.some(step => step.kind === 'tool' && !step.parentId && step.events.includes(tool)))
  assert.notEqual(flow.current?.id, 'intent')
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
