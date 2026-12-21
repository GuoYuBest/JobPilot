import { request, validText } from './json-request.ts'
import { count } from './swe-cache.ts'
import { isObject } from './workflow.ts'

export const origins = { guide: '项目指南', case: '核验案例', repair: '修复记录', procedure: '自动提炼' }
export const metrics = {
  queries: '开发查询', matched: '命中资料', provided: '提供资料', adopted: '桌面采纳',
  helpful: '桌面反馈有用', unhelpful: '桌面反馈无用', completed: '角色回执成功', failed: '角色回执失败',
}

type Entry = {
  id: string; version: string; origin: keyof typeof origins; title: string; text: string
  source: string; revision: string; evidence: string; limits: string
}
type Hit = Entry & { score: number; keyword: number; semantic: number | null }
export type Records = { items: (Entry | Hit)[]; skipped: number; mode: 'hybrid' | 'keyword' | 'empty' }
type Library = Records & { stats: Record<keyof typeof metrics, number> }
type Results = Records & { items: Hit[] }

const inRange = (v: unknown, min = 0) => typeof v === 'number' && v >= min && v <= 1

export function isHit(row: Entry): row is Hit {
  return 'score' in row
}

function validRecords(v: unknown, search: boolean): v is Records {
  if (!isObject(v) || Object.keys(v).length !== (search ? 3 : 4) || !count(v.skipped)
    || !Array.isArray(v.items) || (v.mode !== 'hybrid' && v.mode !== 'keyword' && v.mode !== 'empty')
    || (v.mode === 'empty' && v.items.length)) return false
  const ids = new Set<string>()
  for (const row of v.items) {
    if (!isObject(row) || Object.keys(row).length !== (search ? 12 : 9)
      || typeof row.id !== 'string' || !/^[a-f0-9]{32}$/.test(row.id) || ids.has(row.id)
      || typeof row.version !== 'string' || !/^[a-f0-9]{64}$/.test(row.version)
      || typeof row.origin !== 'string' || !Object.hasOwn(origins, row.origin)
      || ![row.title, row.text, row.source, row.revision, row.evidence, row.limits]
        .every(field => typeof field === 'string' && field.trim())) return false
    if (search && (!inRange(row.score) || !inRange(row.keyword)
      || !(row.semantic === null || (v.mode === 'hybrid' && inRange(row.semantic, -1))))) return false
    ids.add(row.id)
  }
  return true
}

export function loadKnowledge(signal: AbortSignal) {
  const message = '知识库读取失败，请刷新重试。'
  return request('/api/knowledge', (v, status): v is Library => {
    if (status !== 200 || !validRecords(v, false) || !('stats' in v)) return false
    const stats = v.stats
    return isObject(stats) && Object.keys(stats).length === Object.keys(metrics).length
      && Object.keys(metrics).every(key => count(stats[key]))
  }, signal, undefined, message, () => new Error(message))
}

export function validQuery(query: string) {
  return validText(query.trim(), 200) && !/[\r\n\u2028\u2029]/.test(query.trim())
}

export function searchKnowledge(query: string, signal: AbortSignal) {
  const message = '检索失败，请检查本机服务后重试。'
  const invalid = '查询未通过校验，请输入 1–200 个字符的单行问题，移除敏感信息和评测内容。'
  if (!validQuery(query)) return Promise.reject(new Error(invalid))
  return request('/api/rag/search', (v, status): v is Results => status === 200 && validRecords(v, true),
    signal, { query: query.trim() }, message,
    status => new Error([400, 413, 422].includes(status) ? invalid : message))
}
