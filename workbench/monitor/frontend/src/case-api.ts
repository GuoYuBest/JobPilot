import { request, validText } from './json-request.ts'
import { isRequestId } from './request-link.ts'
import { count } from './swe-cache.ts'
import { isObject } from './workflow.ts'

export const caseStates = {
  pending: '待分析', observing: '观察中', review: '待核验', ready: '可取用', dismissed: '已忽略',
}
export type CaseSummary = {
  id: string; version: string; request_id: string; origin: 'workbench' | 'desktop'
  time: string; title: string; stage: string; status: keyof typeof caseStates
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
type CaseSample = {
  id: string; stage: string; model: string; state: 'pending' | 'approved' | 'rejected'; eligible: boolean
}
export type CaseDetail = CaseSummary & {
  revision: string | null; build: string | null; outcome: string; events: CaseEvent[]
  samples: CaseSample[]; draft: CaseDraft | null; reviewer: string | null; verification: string | null
  rag_document: string | null; training_json: string | null
}
type CaseList = { items: CaseSummary[]; invalid: number }
export type CaseAction =
  | { action: 'save'; draft: CaseDraft }
  | { action: 'approve'; reviewer: string; verification: string; independent: true; real_task: true }
  | { action: 'dismiss'; reviewer: string; verification: string }

const text = (v: unknown) => typeof v === 'string' && !!v.trim()
const date = (v: unknown) => typeof v === 'string' && /^\d{4}-\d\d-\d\dT/.test(v) && Number.isFinite(Date.parse(v))
const nullable = (v: unknown) => v === null || text(v)
const sampleId = (v: unknown) => typeof v === 'string' && /^[a-f0-9]{32}\.[a-f0-9]{32}$/.test(v)
const line = (v: unknown, max = 500) => validText(v, max) && !/[\r\n]/.test(v)

function isSummary(v: unknown): v is CaseSummary {
  return isObject(v) && typeof v.id === 'string' && /^[a-f0-9]{32}$/.test(v.id)
    && typeof v.version === 'string' && /^[a-f0-9]{64}$/.test(v.version)
    && typeof v.request_id === 'string' && isRequestId(v.request_id)
    && (v.origin === 'workbench' || v.origin === 'desktop') && date(v.time) && text(v.title) && text(v.stage)
    && typeof v.status === 'string' && Object.hasOwn(caseStates, v.status)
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
  return isObject(v) && (v.time === null || date(v.time)) && text(v.event) && text(v.message)
    && nullable(v.stage) && nullable(v.role) && nullable(v.model)
    && (v.elapsed_ms === null || (typeof v.elapsed_ms === 'number' && Number.isFinite(v.elapsed_ms) && v.elapsed_ms >= 0))
}

function isSample(v: unknown): v is CaseSample {
  return isObject(v) && sampleId(v.id) && text(v.stage) && text(v.model)
    && (v.state === 'pending' || v.state === 'approved' || v.state === 'rejected')
    && typeof v.eligible === 'boolean' && (!v.eligible || v.state === 'approved')
}

function isDetail(v: unknown, row: CaseSummary): v is CaseDetail {
  if (!isObject(v)) return false
  const { build, revision, outcome, events, samples, draft, reviewer, verification, rag_document, training_json } = v
  if (!isSummary(v) || v.id !== row.id || v.request_id !== row.request_id || v.origin !== row.origin
    || !nullable(build) || !nullable(revision) || !text(outcome)
    || !Array.isArray(events) || events.length !== v.event_count || !events.every(isEvent)
    || !Array.isArray(samples) || !samples.every(isSample) || new Set(samples.map(s => s.id)).size !== samples.length
    || !(draft === null || isDraft(draft))) return false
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
    && v.items.every(item => isSummary(item) && Object.keys(item).length === 11)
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

export class CaseInputError extends Error {}

function reviewError(status: number) {
  if (status === 413 || status === 422) return new CaseInputError('请核对字段长度、敏感内容、样本资格与核验人。')
  if (status === 400 || status === 409) return new Error('案例或审核条件已变化，请刷新核对。')
  return new Error('审核结果未知，请刷新核对后再操作。')
}

export function reviewCase(row: CaseDetail, action: CaseAction, signal: AbortSignal): Promise<CaseDetail> {
  const { id, version } = row
  return request('/api/cases/review', (v, status): v is CaseDetail => {
    if (status !== 200 || !isDetail(v, row) || v.version === version) return false
    const draft = action.action === 'save' ? action.draft : row.draft
    if (draft === null ? v.draft !== null
      : (Object.keys(draft) as (keyof CaseDraft)[]).some(key => v.draft?.[key] !== draft[key])) return false
    if (action.action === 'save') return v.status === (action.draft.rag || action.draft.sample_id ? 'review' : 'observing')
    return v.status === (action.action === 'approve' ? 'ready' : 'dismissed')
      && v.reviewer === action.reviewer && v.verification === action.verification
  }, signal, { id, version, ...action }, undefined, reviewError)
}
