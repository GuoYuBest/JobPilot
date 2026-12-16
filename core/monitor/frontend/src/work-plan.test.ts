import assert from 'node:assert/strict'
import { test } from 'node:test'
import { roles } from './labels.ts'
import { planProgress, trackTasks } from './plan-progress.ts'
import { buildTraces, type LogEvent, type Trace } from './trace.ts'
import {
  analysisRequest,
  emptyDraft,
  parseProposal,
  previewOrder,
  requirementIssue,
  roleReceipt,
  taskBrief,
  type Task,
} from './work-plan.ts'

const original = '请给演示列表加一个筛选器，\n不要修改后端。'
const draft = {
  ...emptyDraft,
  goal: '按类别查看演示数据',
  scope: '只改演示列表，不改后端',
  acceptance: '选择分类后只显示匹配的行',
  reverse: '保留现状需要逐行查看',
  counterexample: '无匹配时显示空状态',
  conflict: '与现有搜索条件取交集',
  feasibility: '演示数据已有分类字段',
}
const task: Task = {
  id: 1,
  title: '演示列表筛选',
  role: 'frontend_developer',
  priority: 'P1',
  dependsOn: [],
  acceptance: '清空条件恢复原列表',
}
const proposal = JSON.stringify({ ...draft, tasks: [{ ...task, id: undefined }] })

test('只读分析请求保留原话和否定条件，角色来自监测台标签', () => {
  const text = analysisRequest(original)
  assert.ok(text.startsWith('JobPilot 讨论 '))
  assert.ok(text.endsWith(JSON.stringify(original)))
  for (const role of Object.keys(roles)) assert.ok(text.includes(role))
  assert.match(text, /方案评审与实际实验/)
})

test('原话、必填记录或澄清未完成时提示，方案对比和 A/B 设计可以留空', () => {
  assert.match(requirementIssue(' ', draft)!, /原话/)
  for (const key of ['goal', 'scope', 'acceptance', 'reverse', 'counterexample', 'conflict', 'feasibility']) {
    assert.ok(requirementIssue(original, { ...draft, [key]: '  ' }))
  }
  assert.match(requirementIssue(original, { ...draft, questions: '是否多选？' })!, /澄清/)
  assert.equal(requirementIssue(original, draft), undefined)
})

test('导入只能得到未确认的建议，允许空任务和待澄清项', () => {
  assert.deepEqual(parseProposal(proposal), { draft, tasks: [task] })
  const pending = { ...emptyDraft, questions: '需要什么分类？' }
  assert.deepEqual(parseProposal(JSON.stringify({ ...pending, tasks: [] })), { draft: pending, tasks: [] })
})

test('无效或带权限、回执、覆盖原话的输入全部拒绝', () => {
  for (const text of ['', 'null', '[]', '{}', proposal.slice(0, -1), proposal + '说明']) {
    assert.throws(() => parseProposal(text))
  }
  for (const extra of [
    { original: '新原话' },
    { confirmed: true },
    { execute: true },
    { status: 'completed' },
    { questions: null },
    { tasks: null },
    { reverse: undefined },
  ]) {
    assert.throws(() => parseProposal(JSON.stringify({ ...JSON.parse(proposal), ...extra })))
  }
  for (const extra of [
    { role: 'constructor' },
    { role: 'unknown' },
    { priority: 'P9' },
    { acceptance: ' ' },
    { request_id: 'task-1' },
    { id: 3 },
    { dependsOn: ['1'] },
    { dependsOn: [2, 2] },
    { dependsOn: [1] },
  ]) {
    const invalid = { ...JSON.parse(proposal).tasks[0], ...extra }
    assert.throws(() => parseProposal(JSON.stringify({ ...draft, tasks: [invalid] })))
  }
})

test('每一步先满足依赖，再取最高优先级，同优先级保持录入顺序，保留原任务列表', () => {
  const tasks = [
    { ...task, priority: 'P0', dependsOn: [3, 4] },
    { ...task, id: 3, priority: 'P2' },
    { ...task, id: 4 },
    { ...task, id: 5 },
    { ...task, id: 6, priority: 'P2' },
  ]
  assert.deepEqual(
    previewOrder(tasks).order.map((t) => t.id),
    [4, 5, 3, 1, 6],
  )
  assert.deepEqual(
    tasks.map((t) => t.id),
    [1, 3, 4, 5, 6],
  )
  assert.deepEqual(previewOrder([]), { order: [] })
})

test('缺失依赖、自依赖、间接循环不给出部分可执行顺序', () => {
  for (const dependsOn of [[0], [1], [3]]) assert.ok(previewOrder([{ ...task, dependsOn }]).issue)
  const preview = previewOrder([
    { ...task, dependsOn: [2] },
    { ...task, id: 2, dependsOn: [3] },
    { ...task, id: 3, dependsOn: [1] },
    { ...task, id: 4 },
  ])
  assert.match(preview.issue!, /循环依赖/)
  assert.deepEqual(preview.order, [])
})

test('单项交接保留范围、建议角色、前置和验收，明确要求另行授权', () => {
  const text = taskBrief(draft, { ...task, id: 3, dependsOn: [1, 2] })
  for (const fact of [draft.scope, task.title, task.acceptance, '前端开发', 'T1、T2', '另行明确授权']) {
    assert.ok(text.includes(fact))
  }
  assert.ok(!text.includes(original))
})

test('按建议角色显示执行回执，同一请求中其他角色的结果与路由终态均不能替代', () => {
  const base = {
    request_id: 'test-1',
    timestamp: '2026-01-01T00:00:00Z',
    level: 'INFO',
    message: '测试记录',
  }
  const report = { ...base, event: 'execution.report', role: 'test_engineer', status: 'completed' }
  const [trace] = buildTraces([
    { ...base, event: 'agent.started', role: 'frontend_developer' },
    { ...base, event: 'agent.started', role: 'test_engineer' },
    report,
    { ...base, event: 'request.finished', intent: 'execution', status: 'error' },
  ])
  assert.match(roleReceipt(trace, 'test_engineer'), /执行回执 · 已完成/)
  assert.match(roleReceipt(trace, 'frontend_developer'), /结果未确认/)
  assert.match(roleReceipt(trace, 'code_reviewer'), /未见代码审查的调用记录/)
  const [duplicate] = buildTraces([...trace.events, report])
  assert.match(roleReceipt(duplicate, 'test_engineer'), /核实/)
})

test('关键步骤定位原话、澄清、必填验证和需求确认，导入建议不代表已拆分或授权', () => {
  const preview = previewOrder([task])
  const blank = planProgress('', emptyDraft, false, preview, [])
  assert.equal(blank.focus.target, 'plan-original')
  assert.equal(blank.steps.length, 9)
  const pending = planProgress(original, { ...draft, questions: '是否多选？' }, false, preview, [])
  assert.equal(pending.steps[0].label, '待澄清')
  assert.equal(pending.focus.target, 'plan-questions')
  const incomplete = planProgress(original, { ...draft, conflict: ' ' }, false, preview, [])
  assert.equal(incomplete.focus.target, 'plan-conflict')
  assert.equal(incomplete.focus.title, '合理性验证')
  const proposal = planProgress(original, draft, false, preview, [])
  assert.equal(proposal.steps[1].label, '已记录')
  assert.equal(proposal.focus.target, 'plan-confirm')
  assert.equal(proposal.steps[3].label, '待拆分')
  assert.equal(proposal.steps[4].state, undefined)
})

test('确认后没有任务、字段缺失和循环依赖都留在拆分步骤并给出原因', () => {
  const cases: [Task[], RegExp][] = [
    [[], /添加任务/],
    [[{ ...task, title: '' }], /补全 T1/],
    [
      [
        { ...task, dependsOn: [2] },
        { ...task, id: 2, dependsOn: [1] },
      ],
      /循环依赖/,
    ],
  ]
  for (const [items, issue] of cases) {
    const preview = previewOrder(items)
    const progress = planProgress(original, draft, true, preview, [])
    assert.equal(progress.focus.title, '任务拆分')
    assert.equal(progress.focus.stage, 1)
    assert.match(progress.focus.hint, issue)
    assert.equal(progress.steps[4].state, undefined)
  }
})

const started: LogEvent = {
  request_id: 'dev-1',
  timestamp: '2026-01-01T00:00:00Z',
  level: 'INFO',
  message: '演示',
  event: 'request.started',
  authorized: true,
}
const called = { ...started, event: 'agent.started', role: task.role, authorized: undefined }
const report = { ...called, event: 'execution.report', status: 'completed' }
const finished = {
  ...started,
  event: 'request.finished',
  authorized: undefined,
  intent: 'execution',
  status: 'routed',
}
const completed = [started, called, report, finished]

function overview(tasks: Task[], links: Record<number, string>, traces: Trace[]) {
  const preview = previewOrder(tasks)
  const records = trackTasks(preview.order, links, traces)
  const progress = planProgress(original, draft, true, preview, records)
  const labels = Object.fromEntries(progress.steps.map((step) => [step.title, step.label]))
  return { ...progress, records, labels }
}

test('确认与授权分开，执行和只读答复分开，所有关联请求完成后仍须人工验收', () => {
  const review = { ...task, id: 2, role: 'code_reviewer', dependsOn: [1] }
  const traces = buildTraces([
    ...completed,
    { ...started, request_id: 'review', authorized: false },
    { ...called, request_id: 'review', role: review.role },
    { ...finished, request_id: 'review', intent: 'discussion' },
  ])
  const pending = overview([review, task], {}, traces)
  assert.equal(pending.focus.title, '开发授权')
  assert.equal(pending.focus.target, 'plan-link-1')
  assert.equal(pending.labels.开发授权, '0/1 有记录')
  const partial = overview([review, task], { 1: 'dev-1' }, traces)
  assert.equal(partial.focus.title, '代码审查')
  assert.equal(partial.focus.target, 'plan-link-2')
  const result = overview([review, task], { 1: ' dev-1 ', 2: 'review' }, traces)
  assert.equal(result.labels.开发授权, '1/1 有记录')
  assert.equal(result.labels['Agent 开发'], '回执 1/1')
  assert.equal(result.labels.测试验证, '未安排')
  assert.equal(result.labels.代码审查, '答复 1/1')
  assert.equal(result.labels.验收交付, '待人工验收')
  assert.equal(result.steps.at(-1)?.state, undefined)
  assert.match(result.focus.hint, /未同步验收/)
})

test('关联无效、未命中、同一请求重复关联时不借用其他任务或最新请求的结果', () => {
  const traces = buildTraces(completed)
  for (const id of ['-', '#request=dev-1', 'missing']) {
    const result = overview([task], { 1: id }, traces)
    assert.equal(result.records[0].trace, undefined)
    assert.equal(result.labels['Agent 开发'], '待核对')
  }
  const repeated = overview([task, { ...task, id: 2 }], { 1: 'dev-1', 2: ' dev-1 ' }, traces)
  assert.match(repeated.focus.hint, /同一请求/)
  assert.ok(repeated.records.every((r) => r.state === 'unknown'))
  assert.equal(repeated.labels.开发授权, '0/2 有记录')
})

test('缺失、冲突、只读或其他角色的证据不得计入执行完成', () => {
  for (const events of [
    [called, report, finished],
    [{ ...started, authorized: false }, called, report, finished],
    [started, report, finished],
    [started, called, finished],
    [started, called, { ...report, role: 'test_engineer' }, finished],
    [started, called, { ...finished, intent: 'draft' }],
    [started, called, report, report, finished],
    [started, called, report, { ...called, role: 'test_engineer' }, finished],
    [started, called, { ...called, event: 'execution.invalid' }, finished],
    [started, called, report, { ...started, event: 'request.tracking.failed' }, finished],
    [...completed, { ...finished, status: 'error' }],
  ]) {
    const result = overview([task], { 1: 'dev-1' }, buildTraces(events))
    assert.equal(result.labels['Agent 开发'], '待核对')
    assert.equal(result.labels.验收交付, '待回执')
  }
})

test('区分测试请求正在处理、静默未确认、受阻和失败，定位异常项而非未交接项', () => {
  const testing = { ...task, id: 2, role: 'test_engineer' }
  const events = [started, { ...called, role: testing.role, intent: 'execution' }]
  const read = (traces: Trace[]) => overview([task, testing], { 2: 'dev-1' }, traces)
  assert.equal(read(buildTraces(events, Date.parse(started.timestamp))).labels.测试验证, '请求中')
  assert.equal(read(buildTraces(events, Date.parse(started.timestamp) + 310_000)).labels.测试验证, '待核对')
  const blocked = read(
    buildTraces([
      ...events,
      { ...report, role: testing.role, status: 'blocked' },
      { ...finished, status: 'unavailable' },
    ]),
  )
  assert.equal(blocked.labels.测试验证, '受阻')
  assert.equal(blocked.focus.target, 'plan-link-2')
  assert.match(blocked.focus.hint, /测试工程师.*受限/)
  const failed = read(buildTraces([...events, { ...finished, status: 'error' }]))
  assert.equal(failed.labels.测试验证, '失败')
  const denied = read(
    buildTraces([started, { ...started, event: 'intent.blocked' }, { ...finished, status: 'unavailable' }]),
  )
  assert.match(denied.focus.hint, /执行权限/)
})
