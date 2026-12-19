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

const outcomes = ['full', 'partial', 'cold', 'changed', 'uncovered', 'failed'] as const
const readKeys = [...outcomes, 'file_reuses', 'section_reuses', 'search_reuses', 'ast_reuses', 'manifest_changes'] as const
const qualityKeys = ['observed', 'truncated', 'repeated', 'complete'] as const
const followupActions = ['resumed', 'overlap', 'same_file', 'search', 'other', 'failed', 'no_read'] as const
const followupKeys = [...followupActions, 'confirmed'] as const
const recoveryKeys = [
  'file', 'batch', 'search', 'line', 'original_chars', 'returned_chars', 'body_chars', 'repeated_chars',
  'continuations', 'continued', 'retruncated', 'continuation_chars', 'estimated_tokens', 'opened', 'closed',
] as const
const timingKeys = [
  'read_batches', 'read_ms', 'preflight_calls', 'preflight_ms', 'lint_calls', 'lint_ms',
  'typecheck_calls', 'typecheck_ms', 'tests_calls', 'tests_ms',
] as const
type ReadStats = Record<typeof readKeys[number], number>
type ReadQuality = Record<typeof qualityKeys[number], number>
type ReadRecovery = Record<typeof recoveryKeys[number], number>
type ToolTimings = Record<typeof timingKeys[number], number>

export function timingSteps(time: ToolTimings) {
  return [
    ['只读批次', time.read_batches, time.read_ms],
    ['验证预检', time.preflight_calls, time.preflight_ms],
    ['Ruff', time.lint_calls, time.lint_ms],
    ['mypy', time.typecheck_calls, time.typecheck_ms],
    ['pytest', time.tests_calls, time.tests_ms],
  ] as const
}

export type DispatchRun = {
  agent_call_id?: string
  phase: keyof typeof phaseNames
  role: string
  task_id: number | null
  model: string | null
  effort: string | null
  escalated: boolean
  context_chars: number | null
  reused_reads: number | null
  eligible_reads: number | null
  read_stats?: ReadStats
  read_quality?: ReadQuality
  read_recovery?: ReadRecovery
  read_followup?: Record<typeof followupKeys[number], number>
  tool_timings?: ToolTimings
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

function hasCounts<K extends string>(value: unknown, keys: readonly K[]): value is Record<K, number> {
  return isObject(value) && Object.keys(value).length === keys.length &&
    keys.every(key => value[key] === 0 || isTaskId(value[key]))
}

function isReadRecovery(value: unknown, stats: ReadStats | undefined, quality: ReadQuality | undefined): value is ReadRecovery {
  if (!stats || !hasCounts(value, recoveryKeys)) return false
  const segments = value.file + value.batch + value.search + value.line
  return value.closed <= value.opened && value.closed <= value.continued &&
    value.retruncated <= value.continued && value.continued <= value.continuations &&
    value.continuations - value.continued <= stats.failed &&
    value.continued <= (quality?.observed ?? 0) && value.retruncated <= (quality?.truncated ?? 0) &&
    (value.continued > 0 || (!value.estimated_tokens && !value.continuation_chars)) &&
    Math.max(value.repeated_chars, value.continuation_chars) <= value.body_chars &&
    value.returned_chars <= value.original_chars &&
    (!!quality || (!value.body_chars && value.continuations > 0)) &&
    (!value.repeated_chars || !!quality?.repeated) &&
    (!!quality?.truncated || (!segments && !value.original_chars)) &&
    (!value.opened || !!quality?.truncated || value.continued > 0) &&
    !!segments === !!value.original_chars && segments <= 8 * (quality?.truncated ?? 0)
}

export function isDispatchRun(value: unknown, ids: Set<number>): value is DispatchRun {
  if (!isObject(value)) return false
  if (value.agent_call_id !== undefined && (typeof value.agent_call_id !== 'string' ||
    !/^[0-9a-f]{32}$/.test(value.agent_call_id))) return false
  const { phase, role, task_id, context_chars, reused_reads, eligible_reads, read_stats, tool_timings } = value
  if (read_stats !== undefined && (!hasCounts(read_stats, readKeys) ||
    read_stats.full !== reused_reads || !eligible_reads ||
    outcomes.reduce((sum, key) => sum + read_stats[key], 0) !== eligible_reads)) return false
  const quality = value.read_quality
  if (quality !== undefined && (!hasCounts(quality, qualityKeys) ||
    !read_stats || !isTaskId(eligible_reads) || !quality.observed ||
    quality.observed > eligible_reads - read_stats.failed ||
    quality.repeated > quality.observed || quality.complete + quality.truncated > quality.observed)) return false
  const { read_recovery: recovery, read_followup: followup } = value
  if (recovery !== undefined && !isReadRecovery(recovery, read_stats, quality)) return false
  if (followup !== undefined && (!recovery?.opened || !hasCounts(followup, followupKeys) ||
    followup.confirmed > recovery.opened || followup.resumed > recovery.continued ||
    followupActions.reduce((total, key) => total + followup[key], 0) !== recovery.opened)) return false
  if (tool_timings !== undefined && (!hasCounts(tool_timings, timingKeys) ||
    timingSteps(tool_timings).some(([, count, ms]) => !count && ms > 0))) return false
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
