import { isObject } from './workflow.ts'

export type Question = {
  id: string; category: string; question: string; answer: string; keywords: string[]; source: string
}
export type Dataset = { id: string; name: string; questions: Question[] }
export type Library = { revision: number; banks: Dataset[] }
export type Result = Question & {
  actual: string; score: number; passed: boolean; missing: string[]; elapsed_ms: number
}
export type Run = {
  id: string; bank_id: string; bank_name: string; revision: number; started: string
  comparison_id?: string | null
  model: string; sdk_version: string; prompt_version?: number; elapsed_ms: number; results: Result[]
}
export type QuizRuns = {
  active: { bank_id: string; done: number; total: number } | null
  error: string | null
  runs: Run[]
}

const isId = (value: unknown): value is string => typeof value === 'string' && /^[a-zA-Z0-9_-]{1,64}$/.test(value)
const text = (s: unknown, max: number) => typeof s === 'string' && !!s.trim() && [...s].length <= max
const count = (n: unknown, min = 0): n is number => typeof n === 'number' && Number.isSafeInteger(n) && n >= min
const groups = (v: unknown): v is string[] =>
  Array.isArray(v) && v.length <= 12 && v.every(s => text(s, 80) && !/[;；\r\n]/.test(s))
const unique = (items: { id: string }[]) => new Set(items.map(item => item.id)).size === items.length

function isQuestion(v: unknown): v is Question {
  return isObject(v) && isId(v.id) && text(v.category, 32) && text(v.question, 1000)
    && text(v.answer, 2000) && groups(v.keywords) && typeof v.source === 'string' && [...v.source].length <= 120
}

function isQuestions(v: unknown): v is Question[] {
  return Array.isArray(v) && v.length <= 200 && v.every(isQuestion) && unique(v)
}

export function isLibrary(v: unknown): v is Library {
  return isObject(v) && count(v.revision, 1) && Array.isArray(v.banks) && v.banks.length <= 20
    && v.banks.every(b => isObject(b) && isId(b.id) && text(b.name, 60) && isQuestions(b.questions))
    && unique(v.banks) && v.banks.reduce((n, b) => n + b.questions.length, 0) <= 500
}

function isResult(v: unknown): v is Result {
  if (!isObject(v)) return false
  const { actual, elapsed_ms, score, passed, missing } = v
  return isQuestion(v) && text(actual, 12000) && count(elapsed_ms)
    && typeof score === 'number' && score >= 0 && score <= 1 && passed === (score === 1)
    && groups(missing) && missing.every(group => v.keywords.includes(group))
    && (v.keywords.length ? score === (v.keywords.length - missing.length) / v.keywords.length
      : score === 0 || score === 1)
}

function isRun(v: unknown): v is Run {
  return isObject(v) && isId(v.id) && isId(v.bank_id) && text(v.bank_name, 60)
    && (v.comparison_id == null || isId(v.comparison_id))
    && count(v.revision, 1) && typeof v.started === 'string' && Number.isFinite(Date.parse(v.started))
    && text(v.model, 160) && text(v.sdk_version, 40) && count(v.elapsed_ms)
    && (v.prompt_version === undefined || count(v.prompt_version, 1))
    && Array.isArray(v.results) && v.results.length > 0 && v.results.length <= 200
    && v.results.every(isResult) && unique(v.results)
}

export function isQuizRuns(v: unknown): v is QuizRuns {
  if (!isObject(v)) return false
  const { active, error, runs } = v
  return (active === null || (isObject(active) && isId(active.bank_id)
    && count(active.done) && count(active.total, 1) && active.done <= active.total && active.total <= 200))
    && (error === null || text(error, 256))
    && Array.isArray(runs) && runs.length <= 54 && runs.every(isRun) && unique(runs)
}

async function request<T>(
  path: string, validate: (data: unknown) => data is T, signal: AbortSignal, body?: unknown,
): Promise<T> {
  const write = body !== undefined
  const unavailable = write ? '操作结果未知，请刷新核对后再操作。' : '读取失败，请检查本机服务。'
  let response: Response
  let data: unknown
  try {
    response = await fetch(path, {
      signal, mode: 'same-origin', cache: 'no-store', redirect: 'error', method: write ? 'POST' : 'GET',
      ...write && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) },
    })
    data = await response.json()
  } catch {
    throw new Error(unavailable)
  }
  if (!response.ok) {
    if (isObject(data) && typeof data.detail === 'string' && text(data.detail, 256)) throw new Error(data.detail)
    throw new Error(unavailable)
  }
  if (!validate(data)) throw new Error(unavailable)
  return data
}

export const readLibrary = (signal: AbortSignal) => request('/api/datasets', isLibrary, signal)
export const saveLibrary = (library: Library) =>
  request('/api/datasets', isLibrary, AbortSignal.timeout(15000), library)
export const readRuns = (signal: AbortSignal) => request('/api/quiz-runs', isQuizRuns, signal)
export const startRun = (revision: number, bankId: string) =>
  request('/api/quiz-runs', isQuizRuns, AbortSignal.timeout(15000), { revision, bank_id: bankId })

export async function previewQuestions(format: 'json' | 'jsonl' | 'csv', text: string) {
  const data = await request('/api/datasets/preview',
    (v): v is { questions: Question[] } => isObject(v) && isQuestions(v.questions) && v.questions.length > 0,
    AbortSignal.timeout(15000), { format, text })
  return data.questions
}

// 仅保存当前标签页的题库编号，正文和历史记录一律由本机服务管理。
let current: string | undefined
let focus: string | undefined
export function selectBank(id: string, questionId?: string) {
  current = id
  focus = questionId
  try { sessionStorage.setItem('selected-dataset', id) } catch { /* 禁用存储时仍可在页内切换。 */ }
}

export function focusedQuestion() {
  return focus
}

export function selectedBank(library: Library): Dataset | undefined {
  try { current ??= sessionStorage.getItem('selected-dataset') ?? undefined } catch { /* 仅使用内存。 */ }
  return library.banks.find(b => b.id === current) ?? library.banks[0]
}
