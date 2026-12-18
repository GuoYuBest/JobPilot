import type { TaskView } from './task-api.ts'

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
  repair_rounds: 2,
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
