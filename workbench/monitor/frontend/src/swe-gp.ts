import type { Stage } from './swe-tools.ts'
import { count, validRole } from './swe-cache.ts'
import { validText } from './json-request.ts'
import { isObject } from './workflow.ts'

export const gpPhases = {
  direct: '直连', intent: '意图识别', document: '需求梳理', breakdown: '任务拆分',
  task: '开发', repair: '返修', test: '独立测试', review: '代码审查',
}
const rolePhases = {
  direct: ['direct'], intent: ['intent'], project_manager: ['document', 'breakdown'],
  backend_developer: ['task', 'repair'], test_engineer: ['test'], code_reviewer: ['review'],
}
export const gpActions = {
  inspect_code: '检查代码目录', read_batch: '批量读取', file_change: '修改文件', run_tests: '执行测试', git_diff: '读取差异',
}
const counters = ['manager_files', 'developer_files', 'manager_sources', 'developer_sources',
  'first_gaps', 'final_gaps', 'independent_cases', 'developer_padding_fixes', 'tester_padding_fixes'] as const
const reviews = ['review_limit', 'review_duplicate', 'review_clean'] as const
type Diagnostics = Partial<Record<typeof counters[number], number | null> & Record<typeof reviews[number], boolean | null>>
export type GpPhase = {
  role: keyof typeof rolePhases; phase: keyof typeof gpPhases | null
  responses: number | null; tools: number | null; elapsed_ms: number | null
  input_tokens: number | null; output_tokens: number | null; cached_input_tokens: number | null
}
type Action = { name: keyof typeof gpActions; calls: number; failed: number; elapsed_ms: number }
export type GpData = {
  model: string; assisted: boolean; phases: GpPhase[]
  actions?: Action[] | null; diagnostics?: Diagnostics | null; repair_rounds?: number | null
}

function validDiagnostics(data: unknown, assisted: boolean) {
  if (!isObject(data)) return false
  for (const [key, value] of Object.entries(data)) {
    if (reviews.some(k => k === key)) {
      if (value !== null && typeof value !== 'boolean') return false
    } else if (!counters.some(k => k === key)) return false
    else if (value !== null && (!count(value) || (key.endsWith('_files') && (value < 1 || value > 4))
      || (key.endsWith('_sources') && value > 4) || (key.endsWith('_fixes') && !assisted))) return false
  }
  return true
}

const milliseconds = (value: unknown) => typeof value === 'number' && Number.isFinite(value)
  && value >= 0 && value <= Number.MAX_SAFE_INTEGER

function validPhase(row: unknown, side: 'direct' | 'platform'): row is GpPhase {
  if (!isObject(row) || Object.keys(row).length !== 8 || !validRole(row.role, side) || !Object.hasOwn(rolePhases, row.role)) return false
  const allowed = rolePhases[row.role as GpPhase['role']]
  return (row.phase === null || (typeof row.phase === 'string' && allowed.includes(row.phase)))
    && [row.responses, row.tools, row.input_tokens, row.output_tokens, row.cached_input_tokens].every(n => n === null || count(n))
    && (row.elapsed_ms === null || milliseconds(row.elapsed_ms))
    && (row.cached_input_tokens === null || (count(row.input_tokens) && count(row.cached_input_tokens)
      && row.cached_input_tokens <= row.input_tokens))
}

function sumKnown(values: (number | null)[]): number | null {
  return values.length ? values.reduce<number | null>((sum, n) =>
    sum === null || n === null ? null : sum + n, 0) : null
}

export function gpTotals(rows: GpPhase[]) {
  const sum = (key: Exclude<keyof GpPhase, 'role' | 'phase'>) => sumKnown(rows.map(row => row[key]))
  const input = sum('input_tokens'), output = sum('output_tokens')
  return { calls: rows.length || null, responses: sum('responses'), tools: sum('tools'), elapsed: sum('elapsed_ms'),
    input, output, cached: sum('cached_input_tokens'), total: sumKnown([input, output]) }
}

export function validGp(data: unknown, side: 'direct' | 'platform', id: string,
  input: number | null, output: number | null, elapsed: number, stages: Stage[] | null | undefined,
  tools: unknown): data is GpData {
  const diagnosticsAllowed = side === 'platform' && id === 'GP-002'
  if (!isObject(data) || !validText(data.model, 160) || typeof data.assisted !== 'boolean'
    || (!diagnosticsAllowed && data.assisted) || !Array.isArray(data.phases)
    || Object.keys(data).some(key => !['model', 'assisted', 'phases', 'diagnostics', 'actions', 'repair_rounds'].includes(key))
    || data.phases.length > (side === 'direct' ? 1 : 64) || !data.phases.every(row => validPhase(row, side))
    || (data.diagnostics != null && (!diagnosticsAllowed || !validDiagnostics(data.diagnostics, data.assisted)))
    || (data.repair_rounds != null && (side !== 'platform' || !count(data.repair_rounds)))) return false
  const totals = gpTotals(data.phases)
  if (data.phases.length) {
    if (totals.input !== input || totals.output !== output
      || data.phases.reduce((sum, phase) => sum + (phase.elapsed_ms ?? 0), 0) > elapsed + 1) return false
    if (stages && ((totals.responses !== null && totals.responses !== sumKnown(stages.map(s => s.responses)))
      || (totals.cached !== null && totals.cached !== sumKnown(stages.map(s => s.cached_input_tokens)))
      || (totals.tools !== null && isObject(tools) && totals.tools !== tools.total))) return false
  }
  if (data.actions == null) return true
  const names = new Set<string>()
  if (side !== 'platform' || !Array.isArray(data.actions)) return false
  for (const row of data.actions) {
    if (!isObject(row) || Object.keys(row).length !== 4 || typeof row.name !== 'string' || !Object.hasOwn(gpActions, row.name) || names.has(row.name)
      || !count(row.calls) || !row.calls || !count(row.failed) || row.failed > row.calls || !milliseconds(row.elapsed_ms)) return false
    names.add(row.name)
  }
  return totals.tools === data.actions.reduce((n, row) => n + row.calls, 0)
}
