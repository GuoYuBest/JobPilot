import { request, validText } from './json-request.ts'
import { stageKeys, type StageKey } from './model-settings.ts'
import { count } from './swe-cache.ts'
import { isObject } from './workflow.ts'

type Validation = 'passed' | 'failed' | 'unknown'
export type ReviewAction = { version: string } & (
  | { action: 'propose'; author: string; reason: string; answer: string }
  | { action: 'reject'; reviewer: string; reason: string }
  | {
    action: 'verify'; reviewer: string; method: string; evidence: string; result: Validation
    independent: boolean; real_task: boolean
  }
)

export type CandidateSummary = {
  id: string
  origin?: 'desktop'
  stage: StageKey | 'de'
  model: string
  kind: 'read' | 'diff' | 'test' | 'handoff' | null
  signals: string[]
  state: 'pending' | 'approved' | 'rejected'
  version: string
  proposed: boolean
  validation: Validation | null
}
export type CandidateList = { count: number; invalid_requests: number; items: CandidateSummary[] }
type Row = Record<string, unknown>
type DesktopFeedback = {
  used: number[]; outside: boolean
  development: string; testing: string; review: string
}
type Message = { role: 'system' | 'user' | 'assistant'; content: string }
export type CandidateDetail = CandidateSummary & {
  source: {
    run: string; decision: string; request_id: string; metadata: Row
    candidate: Row & { candidates: string[]; subject?: string | null; originals?: string[]; provided?: number[] }
    result: Row & { messages: Message[]; status: 'success' | 'failed'; reason?: string | null }
    uses: Row[]; feedback: Row & { desktop?: DesktopFeedback }; signals: string[]
  }
  history: { current_source: boolean; review: ReviewAction }[]
}

const isVersion = (v: unknown) => typeof v === 'string' && /^[a-f0-9]{64}$/.test(v)
const hasText = (v: unknown) => typeof v === 'string' && !!v.trim()
const strings = (v: unknown): v is string[] => Array.isArray(v) && v.every(s => typeof s === 'string')
const isValidation = (v: unknown) => v === 'passed' || v === 'failed' || v === 'unknown'
const signalNames = new Set(['failed', 'missing_output', 'reread', 'rejected', 'repair', 'role_failure'])

function isReview(v: unknown): v is ReviewAction {
  if (!isObject(v) || !isVersion(v.version)) return false
  if (v.action === 'propose') return validText(v.author, 80) && hasText(v.reason) && hasText(v.answer)
  if (!validText(v.reviewer, 80)) return false
  if (v.action === 'reject') return hasText(v.reason)
  return v.action === 'verify' && hasText(v.method) && hasText(v.evidence) && isValidation(v.result)
    && typeof v.independent === 'boolean' && typeof v.real_task === 'boolean'
    && (v.result !== 'passed' || (v.independent && v.real_task))
}

function isSummary(v: unknown): v is CandidateSummary {
  return isObject(v) && typeof v.id === 'string' && /^[a-f0-9]{32}\.[a-f0-9]{32}$/.test(v.id)
    && isVersion(v.version) && hasText(v.model) && strings(v.signals)
    && v.signals.every(s => signalNames.has(s)) && new Set(v.signals).size === v.signals.length
    && (v.stage === 'de' || stageKeys.some(key => key === v.stage))
    && (v.origin === undefined || (v.origin === 'desktop' && v.stage === 'b'))
    && (v.stage === 'g' ? v.kind === 'read' || v.kind === 'diff' || v.kind === 'test'
      : v.stage === 'h' ? v.kind === 'handoff' : v.kind === null)
    && (v.state === 'pending' || v.state === 'approved' || v.state === 'rejected')
    && typeof v.proposed === 'boolean' && (v.validation === null || (v.proposed && isValidation(v.validation)))
    && (v.state !== 'approved' || v.validation === 'passed')
}

function summaryOnly(v: unknown): v is CandidateSummary {
  return isSummary(v) && Object.keys(v).length === (v.origin === 'desktop' ? 10 : 9)
}

function matchesSource(origin: CandidateSummary['origin'], source: unknown, desktop: unknown, size: number) {
  if (!origin) return desktop === undefined && (source === 'manual' || source === 'chat' || source === 'resume')
  if (source !== 'desktop' || !isObject(desktop) || Object.keys(desktop).length !== 5) return false
  const { used, outside, development, testing, review } = desktop
  return size > 0 && size <= 8 && Array.isArray(used) && new Set(used).size === used.length
    && used.every(n => count(n) && n > 0 && n <= size) && typeof outside === 'boolean'
    && [development, testing, review].every(text => validText(text, 500) && !/[\r\n]/.test(text))
}

function isResult(v: unknown, decision: string) {
  if (!isObject(v) || v.event !== 'result' || v.decision !== decision || v.called !== true) return false
  const { messages } = v
  return Array.isArray(messages) && (messages.length === 2 || messages.length === 3)
    && messages.every((m, index) => isObject(m) && m.role === ['system', 'user', 'assistant'][index]
      && (index === 2 ? typeof m.content === 'string' : hasText(m.content)))
    && (v.status === 'success' ? messages.length === 3 && v.reason == null
      : v.status === 'failed' && hasText(v.reason))
}

function isDetail(v: unknown, id: string): v is CandidateDetail {
  if (!isObject(v) || v.id !== id) return false
  const { source, history } = v
  if (!isObject(source) || !isSummary(v)) return false
  const { run, decision, request_id, metadata, candidate, result, uses, feedback, signals } = source
  return typeof run === 'string' && typeof decision === 'string' && id === `${run}.${decision}`
    && validText(request_id, 64) && isObject(metadata) && metadata.request_id === request_id
    && isObject(candidate) && candidate.event === 'candidate' && candidate.decision === decision
    && candidate.stage === v.stage && candidate.model === v.model && (candidate.kind ?? null) === v.kind
    && strings(candidate.candidates) && (candidate.subject == null || typeof candidate.subject === 'string')
    && (candidate.originals === undefined ||
      (strings(candidate.originals) && candidate.originals.length === candidate.candidates.length))
    && (candidate.provided === undefined ||
      (Array.isArray(candidate.provided) && candidate.provided.every(n => count(n) && n > 0)))
    && isResult(result, decision)
    && Array.isArray(uses) && uses.every(u => isObject(u) && u.event === 'use' && u.decision === decision)
    && isObject(feedback) && matchesSource(v.origin, metadata.source, feedback.desktop, candidate.candidates.length)
    && strings(signals) && signals.length === v.signals.length
    && signals.every((s, index) => s === v.signals[index])
    && Array.isArray(history) && history.every(h =>
      isObject(h) && typeof h.current_source === 'boolean' && isReview(h.review))
}

const unavailable = '候选读取失败，请刷新核对本机记录。'
const readError = () => new Error(unavailable)

export function loadCandidates(signal: AbortSignal): Promise<CandidateList> {
  return request('/api/candidates', (v, status): v is CandidateList =>
    status === 200 && isObject(v) && count(v.invalid_requests) && Array.isArray(v.items)
    && v.count === v.items.length && v.items.every(summaryOnly)
    && new Set(v.items.map(item => item.id)).size === v.count,
  signal, undefined, unavailable, readError)
}

export function loadCandidate({ id, origin }: CandidateSummary, signal: AbortSignal): Promise<CandidateDetail> {
  return request('/api/candidates/detail', (v, status): v is CandidateDetail =>
    status === 200 && isDetail(v, id) && v.origin === origin, signal, { id }, unavailable, readError)
}

export class InvalidReviewError extends Error {}

function reviewError(status: number) {
  if (status === 413) return new InvalidReviewError('审核内容过长，请缩短后再提交。')
  if (status === 422) return new InvalidReviewError('审核未通过校验，请检查答案格式、审核人和证据。')
  if (status === 409) return new Error('审核记录已变化，请刷新核对。')
  return new Error('审核结果未知，请刷新核对后再操作。')
}

export function reviewCandidate(
  { id, origin }: CandidateSummary, action: ReviewAction, signal: AbortSignal,
): Promise<CandidateSummary> {
  return request('/api/candidates/review', (v, status): v is CandidateSummary => {
    if (status !== 200 || !summaryOnly(v) || v.id !== id || v.origin !== origin || v.version === action.version) return false
    if (action.action === 'reject') return v.state === 'rejected'
    if (action.action === 'propose') return v.state === 'pending' && v.proposed && v.validation === null
    return v.validation === action.result &&
      v.state === ({ passed: 'approved', failed: 'rejected', unknown: 'pending' } as const)[action.result]
  }, signal, { ...action, id }, undefined, reviewError)
}
