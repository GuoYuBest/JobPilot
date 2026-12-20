import { datasets, validGroup, type AssistGroup } from './gemma-assist.ts'
import { roles } from './gemma-evidence.ts'
import { validText } from './json-request.ts'
import { isGemmaModel } from './model-settings.ts'
import { count } from './swe-cache.ts'
import { isObject } from './workflow.ts'

export const methods = ['static', 'gemma', 'codex'] as const
export type Method = typeof methods[number]
export const outcomes = {
  passed: '通过', wrong_primary: '主定义集合不符', missing_link: '关联证据不足',
  ambiguous: '未保留歧义', not_recalled: '主定义未入围', excerpt_missing: '关键行缺失',
  not_filtered: '未精简', wrong_files: '选取文件不符', wrong_related: '漏选关联',
  wrong_handoff: '交接补选不符', related_absent: '关联未入围', model_error: '调用失败',
  unconfirmed: '未确认',
}

export type CompareGroup = AssistGroup & { attempted_items: number }
export type CompareDetail = Record<Method, keyof typeof outcomes> & {
  id: string; role?: keyof typeof roles | null
}
export type CompareRun = {
  id: string; timestamp: string; head: string; bank_sha256: string; snapshot: string
  split: 'diagnostic'; gemma: string; codex: string; effort: 'low'; excluded: string[]
  methods: Record<Method, CompareGroup[]>; details: CompareDetail[]
}

// 诊断卷保留原编号，留出项不参与任何一列。
const diagnostic = {
  A: [[1, 30]], B: [[1, 17], [21, 28], [33, 37]], C: [[1, 30]],
  D: [[1, 14], [19, 30]], E: [[1, 8], [13, 30]], F: [[1, 6], [9, 20]],
}
const keys = Object.keys(datasets) as AssistGroup['key'][]
const ids = keys.flatMap(k => diagnostic[k].flatMap(([start, end]) =>
  Array.from({ length: end - start + 1 }, (_, i) => k + String(i + start).padStart(2, '0'))))

function validDetail(row: unknown, index: number): row is CompareDetail {
  return isObject(row) && row.id === ids[index] && Object.keys(row).length === (Object.hasOwn(row, 'role') ? 5 : 4)
    && (row.role == null || (typeof row.role === 'string' && Object.hasOwn(roles, row.role)))
    && methods.every(m => typeof row[m] === 'string' && Object.hasOwn(outcomes, row[m]))
}

export function validCompare(run: Record<string, unknown>): run is CompareRun {
  const { details, excluded, methods: data } = run
  if (Object.keys(run).length !== 12 || typeof run.id !== 'string' || !/^compare-[a-f0-9]{32}$/.test(run.id)
    || typeof run.timestamp !== 'string' || !run.timestamp.endsWith('+00:00')
    || typeof run.head !== 'string' || !/^[a-f0-9]{40}$/.test(run.head)
    || ![run.bank_sha256, run.snapshot].every(s => typeof s === 'string' && /^[a-f0-9]{64}$/.test(s))
    || run.split !== 'diagnostic' || !isGemmaModel(run.gemma) || !validText(run.codex, 160) || run.effort !== 'low'
    || !Array.isArray(details) || details.length !== ids.length || !details.every(validDetail)
    || !Array.isArray(excluded) || !isObject(data) || Object.keys(data).length !== methods.length) return false
  const unknown = details.filter(r => methods.some(m => r[m] === 'unconfirmed'))
  if (unknown.length !== excluded.length || unknown.some((r, i) => r.id !== excluded[i])) return false
  const scored = details.filter(r => !excluded.includes(r.id))
  return methods.every(method => {
    const groups = data[method]
    if (!Array.isArray(groups) || groups.length !== keys.length) return false
    return keys.every((key, i) => {
      const rows = scored.filter(r => r.id.startsWith(key))
      const scope = { method, attempted: ids.filter(id => id.startsWith(key)).length, ids: rows.map(r => r.id) }
      const group = groups[i]
      return validGroup(group, key, rows.length, scope)
        && group.passed === rows.filter(row => row[method] === 'passed').length
    }) && count(groups.reduce((n, g) => n + g.known_tokens, 0))
      && groups.reduce((n, g) => n + g.elapsed_ms, 0) <= Number.MAX_SAFE_INTEGER
  })
}
