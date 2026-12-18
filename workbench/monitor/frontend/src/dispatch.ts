import { roles } from './labels.ts'
import { isObject, isTaskId } from './workflow.ts'

export const riskNames = { low: '低风险', medium: '中风险', high: '高风险' }
export const strategyNames = { single: '单项', serial: '串行', parallel: '并行' }
export const phaseNames = {
  document: '需求文档', breakdown: '任务拆分', task: '开发',
  repair: '修复', test: '测试', review: '审查',
}
const efforts = ['low', 'medium', 'high', 'xhigh'] as const

export type DispatchPlan = {
  difficulty: 'L1' | 'L2' | 'L3' | 'L4'
  risk: keyof typeof riskNames
  strategy: keyof typeof strategyNames
  reason: string
  assignments: { task_id: number; effort: typeof efforts[number]; locations: number[] }[]
}

export type DispatchRun = {
  phase: keyof typeof phaseNames
  role: string
  task_id: number | null
  model: string | null
  effort: string | null
  escalated: boolean
  context_chars: number | null
  reused_reads: number | null
  eligible_reads: number | null
}

export function isDispatchPlan(value: unknown, ids: Set<number>, hasReview: boolean): value is DispatchPlan {
  if (!isObject(value)) return false
  const { difficulty, risk, strategy, reason, assignments } = value
  return (
    typeof difficulty === 'string' && ['L1', 'L2', 'L3', 'L4'].includes(difficulty) &&
    typeof risk === 'string' && Object.hasOwn(riskNames, risk) &&
    typeof strategy === 'string' && Object.hasOwn(strategyNames, strategy) &&
    typeof reason === 'string' && !!reason.trim() && Array.from(reason).length <= 512 &&
    ids.size > 0 && Array.isArray(assignments) && assignments.length === ids.size + Number(hasReview) &&
    assignments.every(row => isObject(row) &&
      ((row.task_id === 0 && hasReview) || (isTaskId(row.task_id) && ids.has(row.task_id))) &&
      efforts.some(effort => effort === row.effort) &&
      Array.isArray(row.locations) && row.locations.every(n => isTaskId(n) && n <= 3) &&
      new Set(row.locations).size === row.locations.length) &&
    new Set(assignments.map(row => row.task_id)).size === assignments.length
  )
}

function isCount(value: unknown): value is number | null {
  return value === null || value === 0 || isTaskId(value)
}

export function isDispatchRun(value: unknown, ids: Set<number>): value is DispatchRun {
  if (!isObject(value)) return false
  const { phase, role, task_id, context_chars, reused_reads, eligible_reads } = value
  return (
    typeof phase === 'string' && Object.hasOwn(phaseNames, phase) &&
    typeof role === 'string' && Object.hasOwn(roles, role) &&
    (phase === 'document' || phase === 'breakdown' || phase === 'review'
      ? task_id === null
      : isTaskId(task_id) && ids.has(task_id)) &&
    [value.model, value.effort].every(text => text === null || (typeof text === 'string' && !!text.trim())) &&
    typeof value.escalated === 'boolean' && isCount(context_chars) &&
    isCount(reused_reads) && isCount(eligible_reads) &&
    (reused_reads === null || eligible_reads === null || reused_reads <= eligible_reads)
  )
}
