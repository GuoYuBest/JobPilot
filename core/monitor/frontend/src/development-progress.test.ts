import assert from 'node:assert/strict'
import { test } from 'node:test'
import { developmentProgress, visibleResult } from './development-progress.ts'
import { buildTraces, type LogEvent } from './trace.ts'
import { readWorkflows, type Workflow } from './workflow.ts'

const now = Date.parse('2026-01-01T08:00:00Z')
const frontend = { role: 'frontend_developer' }
const testRole = { role: 'test_engineer' }

function event(event: string, fields: Partial<LogEvent> = {}): LogEvent {
  return {
    request_id: 'demo-1',
    timestamp: new Date(now).toISOString(),
    level: 'INFO',
    message: event,
    event,
    ...fields,
  }
}

const start = event('request.started', { entry: 'chat', authorized: true })
const matched = event('intent.matched', { ...frontend, intent: 'execution' })
const called = event('agent.started', frontend)
const report = event('execution.report', { ...frontend, status: 'completed' })
const finish = event('request.finished', { status: 'routed' })

function stages(events: LogEvent[], workflow?: Workflow | null) {
  const [trace] = buildTraces(events, now)
  const items = developmentProgress(trace, workflow)
  return Object.fromEntries(items.map((item) => [item.key, item]))
}

test('实际角色回执与分派结束不能补齐需求文档、优先级、测试或交付', () => {
  const result = stages([start, matched, called, report, finish])
  assert.equal(result.intent.label, '执行')
  assert.equal(result.development.label, '已回执')
  for (const key of [
    'enhancement',
    'validation',
    'document',
    'breakdown',
    'prioritization',
    'testing',
    'review',
    'delivery',
  ]) {
    assert.equal(result[key].label, '未记录')
  }
})

test('区分澄清、权限受阻、执行中和多角色中断，未调用的候选不计完成', () => {
  assert.equal(stages([start, event('intent.clarify')]).intent.label, '待澄清')
  assert.equal(stages([start, matched, event('intent.blocked')]).intent.state, 'blocked')
  assert.equal(stages([start, matched, called]).development.state, 'running')
  const backend = { role: 'backend_developer' }
  const partial = [
    start,
    matched,
    event('intent.matched', backend),
    event('agent.reused', backend),
    called,
    report,
  ]
  assert.equal(stages(partial).development.state, 'unknown')
  assert.match(stages(partial).development.detail, /后端开发 · 未见调用记录/)
  const failure = event('execution.report', { ...backend, status: 'failed' })
  assert.equal(stages([...partial, event('agent.started', backend), failure]).development.state, 'failed')
})

test('缺少授权、截断、重复回执、只完成链和测试受限不能推断开发或测试通过', () => {
  for (const rows of [
    [event('request.started', { authorized: false }), matched, called, report],
    [matched, called, report],
    [start, matched, report],
    [start, matched, called, report, report],
    [start, matched, called, event('chain.completed', frontend)],
  ])
    assert.equal(stages([...rows, finish]).development.state, 'unknown')
  const blocked = stages([
    start,
    matched,
    called,
    report,
    event('agent.started', testRole),
    event('execution.report', { ...testRole, status: 'blocked' }),
  ])
  assert.equal(blocked.testing.state, 'blocked')
  assert.equal(blocked.development.label, '已回执')
})

test('只读讨论不能显示为开发，审查答复不等于验收', () => {
  const reviewer = { role: 'code_reviewer' }
  const events = [
    event('request.started'),
    event('intent.matched', { intent: 'discussion', ...frontend }),
    called,
    event('chain.completed', frontend),
    event('agent.started', reviewer),
    event('chain.completed', reviewer),
  ]
  assert.equal(stages(events).review.state, 'unknown')
  const result = stages([...events, finish])
  assert.equal(result.review.label, '已答复')
  assert.equal(result.development.label, '未记录')
  assert.equal(result.delivery.state, 'unknown')
})

const workflow: Workflow = {
  request_id: start.request_id,
  stages: [
    { stage: 'enhancement', status: 'completed', summary: '补充筛选条件' },
    { stage: 'validation', status: 'completed' },
    { stage: 'document', status: 'completed' },
    { stage: 'breakdown', status: 'completed' },
    { stage: 'prioritization', status: 'completed' },
    { stage: 'development', status: 'running' },
    { stage: 'testing', status: 'pending' },
  ],
  document: { goal: '显示筛选条件', scope: '桌面浏览器', acceptance: '可清空', conflict: '保留搜索' },
  tasks: [
    {
      id: 2,
      title: '添加筛选',
      ...frontend,
      priority: 'P1',
      dependsOn: [],
      acceptance: '可操作',
      status: 'running',
    },
    {
      id: 1,
      title: '验证交互',
      ...testRole,
      priority: 'P0',
      dependsOn: [2],
      acceptance: '可复现',
      status: 'pending',
    },
  ],
}

test('修复长时间无新事件，旧回执和静默告警都不能让阶段及子任务继续显示运行', () => {
  const rows = [start, matched, called, report, called,
    event('execution.silent', { ...frontend, timestamp: new Date(now + 300_000).toISOString() })]
  const [trace] = buildTraces(rows, now + 300_000)
  assert.equal(trace.idleSince, called.timestamp)
  assert.equal(trace.steps.find(s => s.role === frontend.role)?.state, 'unknown')
  const result = developmentProgress(trace, workflow)
  assert.equal(result.find(s => s.key === 'development')?.label, '待核实')
  assert.equal(result.find(s => s.key === 'testing')?.label, '待处理')
  assert.equal(result.find(s => s.key === 'document')?.label, '已完成')
  assert.equal(visibleResult('running', '正在处理', trace.idleSince).label, '待核实')
  assert.equal(visibleResult('completed', '已收到', trace.idleSince).label, '已完成')
  assert.equal(workflow.stages.find(s => s.stage === 'development')?.status, 'running')
  const [updated] = buildTraces([...rows, event('tool.started', {
    ...frontend, timestamp: new Date(now + 320_000).toISOString(),
  })], now + 320_000)
  assert.equal(updated.idleSince, undefined)
  assert.equal(developmentProgress(updated, workflow).find(s => s.key === 'development')?.state, 'running')
  assert.equal(buildTraces([start, finish], now + 600_000)[0].idleSince, undefined)
})

test('流程按完整编号隔离，展示后端顺序和阶段结果，不污染导出日志', () => {
  const other = { ...start, request_id: 'demo-10' }
  const events = [start, matched, other]
  const original = JSON.stringify(events)
  const map = readWorkflows([workflow, { ...workflow, request_id: '-' }], events)
  assert.equal(map.size, 1)
  assert.equal(map.get(other.request_id), undefined)
  assert.equal(stages([other], workflow).document.label, '未记录')
  const current = map.get(start.request_id)
  assert.equal(current?.document?.scope, '桌面浏览器')
  assert.deepEqual(
    current?.tasks?.map((task) => task.id),
    [2, 1],
  )
  const result = stages([start, matched], current)
  assert.equal(result.enhancement.detail, '补充筛选条件')
  assert.equal(result.development.state, 'running')
  assert.equal(result.testing.label, '待处理')
  assert.equal(JSON.stringify(events), original)
})

test('只替换增量中指定的请求，清空任务不沿用旧列表，重连和窗口淘汰不保留旧资料', () => {
  const other = { ...start, request_id: 'demo-10' }
  const events = [start, other]
  const first = readWorkflows([workflow], events)
  assert.equal(readWorkflows(undefined, events, first).get(start.request_id), workflow)
  const stopped = {
    request_id: start.request_id,
    stages: [{ stage: 'testing', status: 'blocked', summary: '缺少样例' }],
    tasks: [],
  }
  const next = readWorkflows([stopped], events, first)
  assert.deepEqual(next.get(start.request_id)?.tasks, [])
  assert.equal(next.get(start.request_id)?.document, undefined)
  assert.equal(stages([start], next.get(start.request_id)).testing.detail, '缺少样例')
  assert.equal(readWorkflows(undefined, [other], next).size, 0)
  assert.equal(readWorkflows(undefined, events).size, 0)
})

test('错误流程明确失效，不保留上次成功状态，仍可读取原请求的日志证据', () => {
  const task = workflow.tasks![0]
  const first = readWorkflows([workflow], [start])
  for (const rows of [
    null,
    [workflow, workflow],
    [{ ...workflow, authorized: true }],
    [{ ...workflow, tasks: [{ ...task, command: '未授权的字段' }] }],
    [{ ...workflow, document: { goal: null } }],
    [{ ...workflow, stages: [{ stage: 'delivery', status: 'routed' }] }],
    [{ ...workflow, stages: [workflow.stages[0], workflow.stages[0]] }],
    ...[
      { priority: 'P3' },
      { id: 0 },
      { role: 'other' },
      { dependsOn: [9] },
      { dependsOn: [2] },
      { status: null },
    ].map((change) => [{ ...workflow, tasks: [{ ...task, ...change }] }]),
  ]) {
    const current = readWorkflows(rows, [start], first).get(start.request_id)
    assert.equal(current, null)
    assert.equal(stages([start, matched], current).intent.label, '执行')
  }
})
