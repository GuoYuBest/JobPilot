import { request, validText as text } from './json-request.ts'
import { isObject } from './workflow.ts'

export type Question = {
  id: string; category: string; question: string; answer: string; keywords: string[]; source: string
}
export type Dataset = { id: string; name: string; questions: Question[] }
export type Library = { revision: number; banks: Dataset[] }
export type Result = Question & {
  actual: string; score: number; passed: boolean; missing: string[]; elapsed_ms: number
}
export type JudgeGrade = { id: string; score: 0 | 0.5 | 1; reason: string; evidence: string }
export type JudgeReport = {
  model: string; version: number; started: string; elapsed_ms: number; results: JudgeGrade[]
}
export type Run = {
  id: string; bank_id: string; bank_name: string; revision: number; started: string
  comparison_id?: string | null
  model: string; sdk_version: string; prompt_version?: number; elapsed_ms: number; results: Result[]
  judge?: JudgeReport | null
}
export type QuizRuns = {
  comparison_size?: 8 | 16 | null
  active: { bank_id: string; done: number; total: number; judge_run_id?: string | null } | null
  error: string | null
  runs: Run[]
}

const isId = (value: unknown): value is string => typeof value === 'string' && /^[a-zA-Z0-9_-]{1,64}$/.test(value)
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

function validUtc(value: unknown): value is string {
  if (typeof value !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)$/.test(value)) return false
  // Date.parse 会把 2 月 30 日等非法日期进位到下月，需要和原始日期时间核对。
  const parsed = new Date(value)
  return parsed.getUTCFullYear() > 0 && parsed.toISOString().slice(0, 19) === value.slice(0, 19)
}

function isJudgeReport(v: unknown, answers: Result[]): v is JudgeReport {
  if (!isObject(v) || !text(v.model, 160) || !count(v.version, 1) || !count(v.elapsed_ms)
    || !validUtc(v.started) || !Array.isArray(v.results) || !v.results.length) return false
  const open = new Map(answers.filter(row => row.keywords.length).map(row => [row.id, row.actual]))
  return v.results.length === open.size && v.results.every(item =>
    isObject(item) && isId(item.id) && (item.score === 0 || item.score === 0.5 || item.score === 1)
    && text(item.reason, 400) && /[\u3400-\u9fff]/.test(item.reason)
    && text(item.evidence, 300) && open.get(item.id)?.includes(item.evidence)) && unique(v.results)
}

function isRun(v: unknown): v is Run {
  return isObject(v) && isId(v.id) && isId(v.bank_id) && text(v.bank_name, 60)
    && (v.comparison_id == null || isId(v.comparison_id))
    && count(v.revision, 1) && typeof v.started === 'string' && Number.isFinite(Date.parse(v.started))
    && text(v.model, 160) && text(v.sdk_version, 40) && count(v.elapsed_ms)
    && (v.prompt_version === undefined || count(v.prompt_version, 1))
    && Array.isArray(v.results) && v.results.length > 0 && v.results.length <= 200
    && v.results.every(isResult) && unique(v.results)
    && (v.judge == null || isJudgeReport(v.judge, v.results))
}

export function isQuizRuns(v: unknown): v is QuizRuns {
  if (!isObject(v)) return false
  const { active, error, runs } = v
  if (!Array.isArray(runs) || runs.length > 54 || !runs.every(isRun) || !unique(runs)) return false
  if (v.comparison_size != null) {
    const id = runs.find(run => run.comparison_id)?.comparison_id
    const batch = runs.filter(run => run.comparison_id === id)
    if (!id || (v.comparison_size !== 8 && v.comparison_size !== 16)
      || batch.length !== v.comparison_size || new Set(batch.map(run => run.model)).size * 8 !== batch.length) return false
  }
  if (active === null) return error === null || text(error, 256)
  if (!isObject(active) || !isId(active.bank_id) || error !== null || !count(active.done)
    || !count(active.total, 1) || active.done > active.total || active.total > 200) return false
  if (active.judge_run_id == null) return true
  const target = runs.find(run => run.id === active.judge_run_id)
  return !!target && !target.judge && target.bank_id === active.bank_id
    && target.results.filter(item => item.keywords.length).length === active.total
}

export const readLibrary = (signal: AbortSignal) => request('/api/datasets', isLibrary, signal)
export const saveLibrary = (library: Library) =>
  request('/api/datasets', isLibrary, AbortSignal.timeout(15000), library)
export const readRuns = (signal: AbortSignal) => request('/api/quiz-runs', isQuizRuns, signal)
export const startRun = (revision: number, bankId: string) =>
  request('/api/quiz-runs', isQuizRuns, AbortSignal.timeout(15000), { revision, bank_id: bankId })

export const startJudge = (runId: string) =>
  request('/api/quiz-judge', (v, status): v is QuizRuns =>
    status === 202 && isQuizRuns(v) && v.active?.judge_run_id === runId && v.active.done === 0,
  AbortSignal.timeout(15000), { run_id: runId, confirm_external: true }, '评审提交结果未知，请刷新核对。系统不会自动重发。')

export type ComparisonRow = { id: string; model: string; records: Run[] }

export const deleteComparisonModel = ({ id, model, records }: ComparisonRow) =>
  request('/api/quiz-comparisons/delete', (v, status): v is { comparison_id: string; model: string; deleted: number } =>
    status === 200 && isObject(v) && v.comparison_id === id && v.model === model && v.deleted === records.length,
  AbortSignal.timeout(15000), {
    comparison_id: id, model, run_ids: records.map(run => run.id),
    judged_run_ids: records.filter(run => run.judge).map(run => run.id), confirm_delete: true,
  }, '删除结果未知，请刷新核对。系统不会自动重发。')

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
