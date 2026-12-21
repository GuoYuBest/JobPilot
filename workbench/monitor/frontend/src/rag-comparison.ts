import { request } from './json-request.ts'
import { isGemmaModel } from './model-settings.ts'
import { count } from './swe-cache.ts'
import { isObject } from './workflow.ts'

export const samples = { primary: '原始配对', rewrite: '低重合改写', reverse: '候选倒序' }
export type Sample = keyof typeof samples
export type Score = {
  cases: number; hits: number; required: number; selected: number; exact: number; delivered: number
  mean_ms: number; known_tokens: number; unknown_usage: number
}
type Group = { kind: Sample; cohort: string; families: number; baseline: Score; assisted: Score }
export type Run = { id: string; version: string; model: string; digest: string; groups: Group[] }
type Comparison = { runs: Run[]; skipped: number; limited: boolean }

function validScore(score: unknown, cases: number, delivered: number): score is Score {
  if (!isObject(score) || Object.keys(score).length !== 9) return false
  const { hits, selected, required, exact, mean_ms, known_tokens, unknown_usage } = score
  return score.cases === cases && score.delivered === delivered
    && count(hits) && count(selected) && count(required) && count(exact)
    && required >= cases && required <= 3 * cases && selected <= 3 * cases
    && hits <= Math.min(selected, required) && exact <= Math.min(cases, hits)
    && (exact === cases ? selected === hits && required === hits : required + selected - 2 * hits >= cases - exact)
    && typeof mean_ms === 'number' && Number.isFinite(mean_ms) && mean_ms >= 0
    && count(known_tokens) && count(unknown_usage) && unknown_usage <= cases
    && (unknown_usage < cases || known_tokens === 0)
}

function validGroup(row: unknown): row is Group {
  if (!isObject(row) || Object.keys(row).length !== 5 || !count(row.families) || !row.families
    || typeof row.kind !== 'string' || !Object.hasOwn(samples, row.kind)
    || typeof row.cohort !== 'string' || !/^[0-9a-f]{64}$/.test(row.cohort)) return false
  const size = row.families * (row.kind === 'primary' ? 2 : 1)
  return validScore(row.baseline, size, 0) && validScore(row.assisted, size, size)
    && row.baseline.required === row.assisted.required
}

function validRun(run: unknown): run is Run {
  if (!isObject(run) || Object.keys(run).length !== 5 || !isGemmaModel(run.model)
    || typeof run.id !== 'string' || !/^gemma-rag-\d{8}-\d{6}$/.test(run.id)
    || typeof run.digest !== 'string' || !/^[0-9a-f]{12}$/.test(run.digest)
    || typeof run.version !== 'string' || !/^[0-9a-f]{7,40}(?:\+working-tree)?$/.test(run.version)) return false
  const groups = run.groups
  return Array.isArray(groups) && (groups.length === 1 || groups.length === 3)
    && groups.every(validGroup) && groups[0].kind === 'primary'
    && groups.every(g => g.families === groups[0].families)
    && new Set(groups.map(g => g.kind)).size === groups.length
}

function validComparison(data: unknown, status: number): data is Comparison {
  return status === 200 && isObject(data) && Object.keys(data).length === 3 && count(data.skipped)
    && typeof data.limited === 'boolean' && Array.isArray(data.runs) && data.runs.every(validRun)
    && data.runs.every((r, i, rows) => !i || r.id < rows[i - 1].id)
}

export function loadComparison(signal: AbortSignal) {
  const error = 'RAG 定位对比读取失败，请检查本机服务后重试。'
  return request('/api/rag/comparison', validComparison, signal, undefined, error, () => new Error(error))
}

export function compatibleRuns(runs: Run[], current: Run, group: Group) {
  return runs.filter(r => r.id !== current.id && r.model === current.model && r.digest === current.digest
    && r.groups.some(g => g.kind === group.kind && g.cohort === group.cohort
      && g.families === group.families && g.baseline.required === group.baseline.required))
}
