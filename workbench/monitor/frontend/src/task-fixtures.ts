import type { TaskView } from './task-api.ts'
import type { LogEvent } from './trace.ts'

export const id = 'a'.repeat(32)
export const other = 'b'.repeat(32)
export const timestamp = '2026-01-01T00:00:00Z'
export const waiting: TaskView = {
  request_id: id,
  summary: null,
  receipts: [],
  dispatch: null,
  dispatch_runs: [],
  delivery_commit: null,
  stop_reason: null,
  revision: 2,
  phase: 'intent',
  status: 'waiting_confirmation',
  question: '选择日期还是城市？',
  pending_clarification: null,
  goal: null,
  scope: null,
  acceptance: null,
  tasks: [],
  task_id: null,
  completed_ids: [],
  repair_rounds: 0,
  defect_batches: [],
  timeline: [],
  actions: ['confirm', 'supplement', 'cancel'],
  requires_execution_authorization: false,
  decision_token: 'fixture',
}
export const plan: TaskView = {
  ...waiting,
  revision: 7,
  dispatch: {
    difficulty: 'L2', risk: 'medium', strategy: 'single', reason: '展示日期',
    assignments: [1, 2, 0].map(task_id => ({ task_id, effort: 'medium', locations: [1] })),
  },
  phase: 'task',
  question: '请确认执行范围',
  goal: '展示日期',
  scope: '桌面监测台',
  acceptance: '显示日期',
  tasks: [
    { id: 1, title: '测试', dependsOn: [2], role: 'test_engineer', priority: 'P1', acceptance: '检查格式' },
    {
      id: 2,
      title: '展示',
      dependsOn: [],
      role: 'frontend_developer',
      priority: 'P0',
      acceptance: '显示日期',
    },
  ],
  timeline: [
    { action: 'supplement', expected_revision: 2, authorized: false, timestamp },
    { action: 'confirm', expected_revision: 3, authorized: false, timestamp },
  ],
  task_id: 2,
  actions: ['confirm', 'cancel'],
  requires_execution_authorization: true,
}

// 首测退回，复测通过后才第一次审查。审查再次退回，第二轮修复后通过。
export function repairHistory() {
  const task: TaskView = {
    ...structuredClone(plan), revision: 26, phase: 'delivery', status: 'completed', completed_ids: [2, 1],
    task_id: null, repair_rounds: 2, question: null, actions: [], decision_token: null,
    defect_batches: [
      { test_id: 1, target_ids: [2], pending_ids: [] },
      { test_id: null, target_ids: [2], pending_ids: [] },
    ],
    requires_execution_authorization: false, dispatch_runs: [], receipts: [],
  }
  const events: LogEvent[] = []
  function record(event: string, fields: Partial<LogEvent> = {}) {
    events.push({ event, level: 'INFO', message: event, request_id: id,
      timestamp: new Date(Date.parse(timestamp) + events.length * 1000).toISOString(), ...fields })
  }
  record('request.started', { intent: 'execution' })
  record('agent.created', { role: 'frontend_developer' })
  function call(phase: TaskView['dispatch_runs'][number]['phase'], round: number, defects = false) {
    const role = { document: 'project_manager', breakdown: 'project_manager', task: 'frontend_developer',
      repair: 'frontend_developer', test: 'test_engineer', review: 'code_reviewer' }[phase]
    const task_id = phase === 'test' ? 1 : role === 'frontend_developer' ? 2 : null
    const index = task.dispatch_runs.length + 1
    const owner = { role, agent_call_id: index.toString(16).padStart(32, '0') }
    task.dispatch_runs.push({ ...owner, phase, task_id, model: null, effort: null, escalated: false,
      context_chars: null, reused_reads: null, eligible_reads: null })
    record('agent.started', owner)
    if (task_id) {
      const tool = { ...owner, tool: 'command_execution', item_id: 'item_1' }
      record('tool.started', tool)
      record('tool.completed', tool)
    }
    record('turn.completed', { ...owner, input_tokens: 100 + index, output_tokens: index })
    record('chain.completed', { ...owner, elapsed_ms: 1000 + index })
    if (phase === 'document' || phase === 'breakdown') return
    if (defects) record('agent.defects', owner)
    else record('execution.report', { ...owner, status: 'completed' })
    if (task_id || defects) task.receipts.push({ agent_call_id: owner.agent_call_id, task_id: task_id ?? 2,
      kind: phase === 'task' ? 'development' : phase, round, message: defects ? '需返修' : '本次已完成' })
  }
  call('document', 0)
  call('breakdown', 0)
  call('task', 0)
  call('test', 0, true)
  call('repair', 1)
  call('test', 1)
  call('review', 1, true)
  call('repair', 2)
  call('test', 2)
  call('review', 2)
  record('request.finished', { status: 'routed', intent: 'execution' })
  return { task, events }
}

export function blockedReview(): TaskView {
  const closed = { test_id: 1, target_ids: [2], pending_ids: [] }
  return {
    ...plan, revision: 24, repair_rounds: 3, stop_reason: 'repair_limit',
    question: '三轮修复后仍需人工核查。', actions: ['cancel'], requires_execution_authorization: false,
    tasks: [
      { ...plan.tasks[0], dependsOn: [2, 3] }, plan.tasks[1],
      { ...plan.tasks[1], id: 3, role: 'backend_developer', title: '返回日期' },
    ],
    dispatch: {
      ...plan.dispatch!, strategy: 'serial', assignments: [1, 2, 3, 0].map(task_id => ({
        task_id, effort: 'medium', locations: [1],
      })),
    },
    defect_batches: [closed, closed, closed, { test_id: null, target_ids: [2, 3], pending_ids: [2, 3] }],
    receipts: [
      ...[0, 1, 2].map(round => ({
        kind: 'test' as const, round, task_id: 1, message: '日期格式与验收要求不一致',
      })),
      ...[2, 3].map(task_id => ({
        kind: 'review' as const, round: 3, task_id, message: '前后端对空日期的处理不一致，缺少边界验证。',
      })),
    ],
  }
}

export function measuredHistory() {
  const { task, events } = repairHistory()
  const run = task.dispatch_runs[4]
  run.eligible_reads = run.reused_reads = 1
  run.read_stats = {
    full: 1, cold: 0, partial: 0, failed: 0, changed: 0, uncovered: 0, manifest_changes: 0,
    file_reuses: 1, ast_reuses: 0, search_reuses: 0, section_reuses: 1,
  }
  run.tool_timings = { read_batches: 1, read_ms: 12, preflight_calls: 1, preflight_ms: 0,
    lint_calls: 0, lint_ms: 0, typecheck_calls: 0, typecheck_ms: 0, tests_calls: 1, tests_ms: 100 }
  const i = events.findIndex(e => e.agent_call_id === run.agent_call_id)
  const start = events[i]
  function row(event: string, ms: number, fields: Partial<LogEvent>): LogEvent {
    return { ...start, event, message: event, timestamp: new Date(Date.parse(start.timestamp) + ms).toISOString(), ...fields }
  }
  const read = { tool: 'command_execution', tool_name: 'read_batch', item_id: 'item_1' }
  const check = { ...read, tool_name: 'pytest', item_id: 'item_2' }
  events.splice(i + 1, 4,
    row('tool.started', 100, read), row('tool.completed', 112, read),
    row('turn.completed', 1000, { input_tokens: 10000, cached_input_tokens: 9500, output_tokens: 345,
      reasoning_output_tokens: 200 }),
    row('model.completed', 1050, { elapsed_ms: 1020 }),
    row('tool.started', 1400, check),
    row('tool.failed', 1520, { ...check, exit_code: 1, failure_reason: '校验未通过' }),
    row('turn.completed', 3500, { input_tokens: 5000, cached_input_tokens: 2000, output_tokens: 145,
      reasoning_output_tokens: 50 }),
    row('model.completed', 3510, { elapsed_ms: 2380 }),
    row('chain.completed', 3600, { elapsed_ms: 3600 }))
  return { task, events }
}
