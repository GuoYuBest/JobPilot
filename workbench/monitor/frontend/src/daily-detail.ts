import { caseDate } from './case-api.ts'
import { isDailyTask, type DailyTask } from './daily-report.ts'
import { isDispatchRun, phaseNames, type DispatchRun } from './dispatch.ts'
import { request, validText } from './json-request.ts'
import { roles } from './labels.ts'
import { count } from './swe-cache.ts'
import { isTaskKey, receiptKinds, stopReasons } from './task-api.ts'
import { isObject, isTaskId } from './workflow.ts'

type Phase = keyof typeof phaseNames
type Counter = number | null

export type DailyCall = {
  run: DispatchRun | null
  role: string | null
  elapsed_ms: Counter
  input_tokens: Counter
  cached_input_tokens: Counter
  output_tokens: Counter
  first_input_tokens: Counter
  first_cached_input_tokens: Counter
  responses: Counter
}

export type DailyTool = {
  name: string
  role: string | null
  agent_call_id: string | null
  phase: Phase | 'intent' | null
  success: number
  failed: number
  pending: number
  elapsed_ms: Counter
  reasons: Record<string, number>
}

const lookups = ['skipped', 'error', 'miss', 'matched', 'provided'] as const

type GemmaRow = {
  timestamp: string
  stage: string
  role: string | null
  status: string
  tokens: Counter
  elapsed_ms: Counter
  before_tokens: Counter
  after_tokens: Counter
  lookup: typeof lookups[number] | null
}

type RagRow = {
  timestamp: string
  phase: Phase
  role: string
  trigger: 'start' | 'failure' | null
  result: 'completed' | 'failed' | null
  latency_ms: Counter
  provided: boolean
  entries: { id: string; version: string }[]
  adopted: boolean | null
}

type CheckRow = {
  kind: keyof typeof receiptKinds
  task_id: number | null
  status: 'completed' | 'blocked' | 'failed' | 'defects'
  round: number
  verified_tests: Counter
  frontend_passed: boolean | null
}

type CaseLink = {
  case_id: number
  development_ids: number[]
  test_ids: number[]
}

export type DailyDetailData = {
  task: DailyTask
  log_incomplete: boolean
  stop_reason: keyof typeof stopReasons | null
  plan_issue?: string
  current_task_id?: number
  calls: DailyCall[]
  tools: DailyTool[]
  assistance: { gemma: GemmaRow[]; rag: RagRow[]; gemma_incomplete: boolean; rag_incomplete: boolean }
  acceptance: {
    criteria_count: Counter
    changed_count: Counter
    checks: CheckRow[]
    checked_ids: number[]
    confirmed_at: string | null
    case_links?: CaseLink[]
  }
}

const counter = (v: unknown) => v === null || count(v)
const elapsed = (v: unknown) => v === null
  || (typeof v === 'number' && Number.isFinite(v) && v >= 0 && v <= Number.MAX_SAFE_INTEGER)
const date = (v: unknown): v is string => typeof v === 'string' && caseDate(v) && /(Z|[+-]\d\d:\d\d)$/.test(v)
const oneOf = (v: unknown, values: object) => typeof v === 'string' && Object.hasOwn(values, v)
const role = (v: unknown) => v === null || oneOf(v, roles)
const phase = (v: unknown) => oneOf(v, phaseNames)
const flag = (v: unknown) => v === null || typeof v === 'boolean'
const label = (v: unknown, limit: number): v is string => validText(v, limit) && !/[\x00-\x1f\x7f]/.test(v)
const version = (v: unknown) => typeof v === 'string' && /^[0-9a-f]{64}$/.test(v)
const size = (value: unknown, keys: number): value is Record<string, unknown> =>
  isObject(value) && Object.keys(value).length === keys
const noMoreThan = (part: unknown, total: unknown) =>
  part === null || (count(part) && count(total) && part <= total)

// 字段和类别的白名单由后端判断，页面只接收可独立显示的三段短标签。
const planIssue = /^(需求分析|文档定稿|任务拆分) · (整体|未知字段|[A-Za-z]\w*(?:\[(?:0|[1-9]\d{0,2})\]|\.[A-Za-z]\w*)*) · [a-z][a-z_]*$/

function isCall(value: unknown): value is DailyCall {
  if (!size(value, 9)) return false
  const { run, elapsed_ms, input_tokens, cached_input_tokens, output_tokens,
    first_input_tokens, first_cached_input_tokens, responses } = value
  if (run !== null && (!isObject(run) || !isDispatchRun(run, new Set(isTaskId(run.task_id) ? [run.task_id] : []))
    || run.role !== value.role || 'proof' in run || 'standard_tools' in run)) return false
  return role(value.role) && elapsed(elapsed_ms) && counter(input_tokens) && counter(output_tokens)
    && noMoreThan(cached_input_tokens, input_tokens) && noMoreThan(first_input_tokens, input_tokens)
    && noMoreThan(first_cached_input_tokens, cached_input_tokens)
    && noMoreThan(first_cached_input_tokens, first_input_tokens) && counter(responses)
    && (first_input_tokens === null || count(responses) && responses > 0)
    && (!count(first_input_tokens) || !count(first_cached_input_tokens) || !count(cached_input_tokens)
      || !count(input_tokens) || first_input_tokens - first_cached_input_tokens <= input_tokens - cached_input_tokens)
}

function isTool(value: unknown): value is DailyTool {
  if (!size(value, 9)) return false
  const { name, agent_call_id, success, failed, pending, elapsed_ms, reasons } = value
  return label(name, 96) && role(value.role) && (agent_call_id === null || isTaskKey(agent_call_id))
    && (value.phase === null || value.phase === 'intent' || phase(value.phase))
    && count(success) && count(failed) && count(pending) && count(success + failed + pending)
    && elapsed(elapsed_ms) && isObject(reasons)
    && Object.entries(reasons).every(([key, v]) => label(key, 160) && count(v))
    && Object.values(reasons).reduce<number>((sum, v) => sum + Number(v), 0) <= failed
}

function isGemma(value: unknown): value is GemmaRow {
  return size(value, 9) && date(value.timestamp) && label(value.stage, 96) && role(value.role)
    && label(value.status, 64) && elapsed(value.elapsed_ms) && counter(value.tokens)
    && counter(value.before_tokens) && counter(value.after_tokens)
    && (value.lookup === null || lookups.some(v => v === value.lookup))
}

function isRag(value: unknown): value is RagRow {
  return size(value, 9) && date(value.timestamp) && phase(value.phase) && oneOf(value.role, roles)
    && (value.trigger === null || value.trigger === 'start' || value.trigger === 'failure')
    && (value.result === null || value.result === 'completed' || value.result === 'failed')
    && elapsed(value.latency_ms) && typeof value.provided === 'boolean' && flag(value.adopted)
    && Array.isArray(value.entries) && value.entries.length <= 3 && (!value.provided || value.entries.length > 0)
    && value.entries.every(v => size(v, 2) && isTaskKey(v.id) && version(v.version))
    && new Set(value.entries.map(v => v.id)).size === value.entries.length
}

function isCheck(value: unknown): value is CheckRow {
  return size(value, 6) && oneOf(value.kind, receiptKinds)
    && (value.task_id === null || isTaskId(value.task_id))
    && ['completed', 'blocked', 'failed', 'defects'].some(v => v === value.status)
    && count(value.round) && value.round <= 3 && counter(value.verified_tests) && flag(value.frontend_passed)
}

function isCaseLink(value: unknown): value is CaseLink {
  return size(value, 3) && isTaskId(value.case_id)
    && Array.isArray(value.development_ids) && value.development_ids.every(isTaskId)
    && Array.isArray(value.test_ids) && value.test_ids.every(isTaskId)
    && value.development_ids.length + value.test_ids.length > 0
    && new Set(value.development_ids).size === value.development_ids.length
    && new Set(value.test_ids).size === value.test_ids.length
}

function validCaseLinks(value: unknown, criteriaCount: unknown): boolean {
  if (!Array.isArray(value) || value.length === 0 || value.length !== criteriaCount || !value.every(isCaseLink)) return false
  const caseIds = new Set(value.map(link => link.case_id))
  const developerIds = new Set(value.flatMap(link => link.development_ids))
  return caseIds.size === value.length && value.every(link => link.case_id <= value.length
    && link.test_ids.every(id => !developerIds.has(id)))
}

export function isDailyDetail(value: unknown, status = 200): value is DailyDetailData {
  if (status !== 200 || !isObject(value) || !isDailyTask(value.task) || typeof value.log_incomplete !== 'boolean'
    || (value.stop_reason !== null && !oneOf(value.stop_reason, stopReasons))
    || !Array.isArray(value.calls) || !value.calls.every(isCall)
    || !Array.isArray(value.tools) || !value.tools.every(isTool)) return false
  const hasPlanIssue = Object.hasOwn(value, 'plan_issue')
  const hasCurrentTask = Object.hasOwn(value, 'current_task_id')
  if (Object.keys(value).length !== 7 + Number(hasPlanIssue) + Number(hasCurrentTask) || (hasPlanIssue && (
    value.stop_reason !== 'invalid_receipt' || !label(value.plan_issue, 160) || !planIssue.test(value.plan_issue)
  )) || (hasCurrentTask && (!isTaskId(value.current_task_id) || value.task.phase !== 'task'
    || !['blocked', 'failed', 'unconfirmed'].includes(value.task.status)))) return false
  const { assistance, acceptance } = value
  if (!size(assistance, 4) || typeof assistance.gemma_incomplete !== 'boolean'
    || typeof assistance.rag_incomplete !== 'boolean'
    || !Array.isArray(assistance.gemma) || !assistance.gemma.every(isGemma)
    || !Array.isArray(assistance.rag) || !assistance.rag.every(isRag)) return false
  if (!isObject(acceptance)) return false
  const hasCaseLinks = Object.hasOwn(acceptance, 'case_links')
  if (Object.keys(acceptance).length !== 5 + Number(hasCaseLinks)
    || (hasCaseLinks && !validCaseLinks(acceptance.case_links, acceptance.criteria_count))
    || !counter(acceptance.criteria_count) || !counter(acceptance.changed_count)
    || !Array.isArray(acceptance.checks) || !acceptance.checks.every(isCheck)
    || !Array.isArray(acceptance.checked_ids) || !acceptance.checked_ids.every(isTaskId)
    || new Set(acceptance.checked_ids).size !== acceptance.checked_ids.length) return false
  return value.task.evidence === 'confirmed'
    ? date(acceptance.confirmed_at) && acceptance.checked_ids.length > 0 && value.stop_reason === null
    : acceptance.confirmed_at === null && acceptance.checked_ids.length === 0
}

export function readDailyDetail(id: string, signal: AbortSignal): Promise<DailyDetailData> {
  return request(`/api/daily/${id}`, (value, status): value is DailyDetailData =>
    isDailyDetail(value, status) && value.task.request_id === id, signal)
}
