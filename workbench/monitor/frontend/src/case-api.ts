import { request, validText } from './json-request.ts'
import { isRequestId } from './request-link.ts'
import { count } from './swe-cache.ts'
import { isId as isRoundId } from './swe-report.ts'
import { isTaskKey } from './task-api.ts'
import { isObject } from './workflow.ts'

const caseStates = ['pending', 'observing', 'review', 'ready', 'dismissed'] as const
export const repairAssessments = {
  evidence_pending: '还需核实原任务的改动和回执。',
  business_defect: '已确认代码缺陷。原任务已达返修上限，需人工处理。',
  workbench_blocker: '工作台开工签收能力不足。需先核查并修正工作台。',
} as const
export type CaseSummary = {
  id: string; version: string; request_id: string | null; round_id?: string
  origin: 'workbench' | 'desktop' | 'evaluation' | 'monitor'
  time: string | null; title: string; stage: string; status: typeof caseStates[number]
  rag: boolean; gemma: boolean; event_count: number
}
export type CaseDraft = {
  author: string; symptom: string; cause: string; fix: string; evidence: string; limits: string
  rag: boolean; sample_id: string | null; real_task: boolean
}
type CaseEvent = {
  time: string | null; event: string; message: string; stage: string | null
  role: string | null; model: string | null; elapsed_ms: number | null
}
type FailureDraft = {
  symptom: string
  evidence: Pick<CaseEvent, 'event' | 'stage' | 'time' | 'role'>
  impact: string
  root_cause: '待核实'
  fix: '待核实'
  retest: '待核实'
  evidence_gap: boolean
}
type CaseSample = {
  id: string; stage: string; model: string; state: 'pending' | 'approved' | 'rejected'; eligible: boolean
}
export type CaseDetail = CaseSummary & {
  revision: string | null; build: string | null; outcome: string; events: CaseEvent[]
  samples: CaseSample[]; draft: CaseDraft | null; reviewer: string | null; verification: string | null
  rag_document: string | null; training_json: string | null
  auto_draft?: FailureDraft | null
  repair_assessment?: keyof typeof repairAssessments
  repair_request_id?: string
}
type CaseList = { items: CaseSummary[]; invalid: number; incomplete?: boolean }
const text = (v: unknown) => typeof v === 'string' && !!v.trim()
export const caseDate = (v: unknown) => typeof v === 'string' && /^\d{4}-\d\d-\d\dT/.test(v) && Number.isFinite(Date.parse(v))
const nullable = (v: unknown) => v === null || text(v)
const sampleId = (v: unknown) => typeof v === 'string' && /^[a-f0-9]{32}\.[a-f0-9]{32}$/.test(v)
const line = (v: unknown, max = 500) => validText(v, max) && !/[\r\n]/.test(v)

function matchesOrigin(v: Record<string, unknown>) {
  if (typeof v.id !== 'string') return false
  const hasRequest = typeof v.request_id === 'string' && isRequestId(v.request_id)
  if (/^[a-f0-9]{32}$/.test(v.id)) {
    return (v.origin === 'workbench' || v.origin === 'desktop') && hasRequest && !('round_id' in v)
  }
  if ((!hasRequest && v.request_id !== null) || v.status !== 'pending' || v.gemma !== false || v.rag !== false) return false
  if (v.origin === 'evaluation') return /^e-[a-f0-9]{32}$/.test(v.id) && isRoundId(v.round_id)
  return (v.origin === 'monitor' || (v.origin === 'desktop' && v.request_id === null))
    && /^l-[a-f0-9]{32}$/.test(v.id) && !('round_id' in v)
}

function isSummary(v: unknown): v is CaseSummary {
  return isObject(v) && matchesOrigin(v)
    && typeof v.version === 'string' && /^[a-f0-9]{64}$/.test(v.version)
    && (caseDate(v.time) || (v.origin === 'evaluation' && v.time === null)) && text(v.title) && text(v.stage)
    && typeof v.status === 'string' && caseStates.some(status => status === v.status)
    && typeof v.rag === 'boolean' && typeof v.gemma === 'boolean' && count(v.event_count)
}

function isDraft(v: unknown): v is CaseDraft {
  return isObject(v) && Object.keys(v).length === 9 && line(v.author, 80) && line(v.symptom)
    && typeof v.rag === 'boolean' && typeof v.real_task === 'boolean'
    && (v.sample_id === null || sampleId(v.sample_id))
    && (!(v.rag || v.sample_id) || v.real_task)
    && [v.cause, v.fix, v.evidence, v.limits].every(value => line(value) || (!v.rag && !v.sample_id && value === ''))
}

function isEvent(v: unknown): v is CaseEvent {
  return isObject(v) && (v.time === null || caseDate(v.time)) && text(v.event) && text(v.message)
    && nullable(v.stage) && nullable(v.role) && nullable(v.model)
    && (v.elapsed_ms === null || (typeof v.elapsed_ms === 'number' && Number.isFinite(v.elapsed_ms) && v.elapsed_ms >= 0))
}

function isSample(v: unknown): v is CaseSample {
  return isObject(v) && sampleId(v.id) && text(v.stage) && text(v.model)
    && (v.state === 'pending' || v.state === 'approved' || v.state === 'rejected')
    && typeof v.eligible === 'boolean' && (!v.eligible || v.state === 'approved')
}

function isFailureDraft(v: unknown, events: CaseEvent[]): v is FailureDraft {
  if (!isObject(v) || Object.keys(v).length !== 7 || !line(v.symptom) || !line(v.impact)
    || v.root_cause !== '待核实' || v.fix !== '待核实' || v.retest !== '待核实'
    || typeof v.evidence_gap !== 'boolean' || !isObject(v.evidence)) return false
  const { event, time, stage, role } = v.evidence
  return Object.keys(v.evidence).length === 4 && events.some(e =>
    event === e.event && time === e.time && stage === e.stage && role === e.role)
}

function isDetail(v: unknown, row: CaseSummary): v is CaseDetail {
  if (!isObject(v)) return false
  const { build, revision, outcome, events, samples, draft, reviewer, verification,
    rag_document, training_json, auto_draft, repair_assessment, repair_request_id } = v
  if (!isSummary(v) || v.id !== row.id || v.request_id !== row.request_id || v.origin !== row.origin || v.round_id !== row.round_id
    || !nullable(build) || !nullable(revision) || !text(outcome)
    || !Array.isArray(events) || events.length !== v.event_count || !events.every(isEvent)
    || !Array.isArray(samples) || !samples.every(isSample) || new Set(samples.map(s => s.id)).size !== samples.length
    || !(draft === null || isDraft(draft))) return false
  if (repair_assessment !== undefined && (v.origin !== 'workbench' || auto_draft == null
    || typeof repair_assessment !== 'string' || !Object.hasOwn(repairAssessments, repair_assessment))) return false
  if (repair_request_id !== undefined && (v.origin !== 'workbench' || !isTaskKey(v.request_id)
    || !isTaskKey(repair_request_id) || repair_request_id === v.request_id)) return false
  if (v.id.startsWith('l-') || v.id.startsWith('e-')) {
    return !samples.length && draft === null && reviewer === null && verification === null
      && rag_document === null && training_json === null
      && (auto_draft === undefined || auto_draft === null)
  }
  if (auto_draft !== undefined && auto_draft !== null && !isFailureDraft(auto_draft, events)) return false
  const { status } = v
  if (status === 'ready' || status === 'dismissed') {
    if (!line(reviewer, 80) || !line(verification)) return false
  } else if (reviewer !== null || verification !== null) return false
  if (status === 'pending' && draft !== null) return false
  if (v.rag !== (status !== 'dismissed' && !!draft?.rag)
    || v.gemma !== (status !== 'dismissed' && !!draft?.sample_id)) return false
  if (status === 'observing' && (!draft || v.gemma || v.rag)) return false
  if ((status === 'review' || status === 'ready') && (!draft || (!v.rag && !v.gemma))) return false
  if (draft?.sample_id && !samples.some(s => s.id === draft.sample_id && s.eligible)) return false
  if (status === 'ready' && draft?.author === reviewer) return false
  return (status === 'ready' && v.rag ? text(rag_document) : rag_document === null)
    && (status === 'ready' && v.gemma ? text(training_json) : training_json === null)
}

const unavailable = '案例读取失败或记录已变化，请刷新列表核对。'
const readError = () => new Error(unavailable)

export function loadCases(signal: AbortSignal): Promise<CaseList> {
  return request('/api/cases', (v, status): v is CaseList =>
    status === 200 && isObject(v) && count(v.invalid) && Array.isArray(v.items)
    && (v.incomplete === undefined || typeof v.incomplete === 'boolean')
    && v.items.every(item => isSummary(item) && Object.keys(item).length === (item.origin === 'evaluation' ? 12 : 11))
    && new Set(v.items.map(item => item.id)).size === v.items.length,
  signal, undefined, unavailable, readError)
}

export function loadCase(row: CaseSummary, signal: AbortSignal): Promise<CaseDetail> {
  return request('/api/cases/detail', (v, status): v is CaseDetail =>
    status === 200 && isDetail(v, row) && v.version === row.version && v.status === row.status
    && v.title === row.title && v.stage === row.stage && v.time === row.time && v.event_count === row.event_count
    && v.rag === row.rag && v.gemma === row.gemma,
  signal, { id: row.id }, unavailable, readError)
}
