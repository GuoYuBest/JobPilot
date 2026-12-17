import { isObject } from './workflow.ts'

const sourceUrl = 'https://smith.langchain.com/public/452ccafc-18e1-4314-885b-edd735f17b9d/d'
const uuid = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i

type Question = { id: string; question: string; answer: string | null }
export type Bank = {
  name: 'LangChain Docs Q&A'
  source_url: typeof sourceUrl
  imported_at: string
  questions: Question[]
}

export function isBank(value: unknown): value is Bank {
  if (!isObject(value) || value.name !== 'LangChain Docs Q&A' || value.source_url !== sourceUrl
    || typeof value.imported_at !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z$/.test(value.imported_at)
    || !Number.isFinite(Date.parse(value.imported_at)) || !Array.isArray(value.questions)) return false
  const seen = new Set<string>()
  for (const entry of value.questions) {
    if (!isObject(entry) || typeof entry.id !== 'string' || !uuid.test(entry.id)
      || seen.has(entry.id.toLowerCase()) || typeof entry.question !== 'string' || !entry.question.trim()
      || !(entry.answer === null || typeof entry.answer === 'string')) return false
    seen.add(entry.id.toLowerCase())
  }
  return true
}

export async function readBank(signal: AbortSignal) {
  const response = await fetch('/api/question-bank', {
    method: 'GET', mode: 'same-origin', cache: 'no-store', redirect: 'error', signal,
  })
  if (response.status === 404) {
    // 旧版监测服务也可能返回 404，只有新版接口的明确答复才表示未导入。
    const error: unknown = await response.json()
    if (isObject(error) && error.detail === '尚未导入本地题库。') return 'missing' as const
  }
  if (response.status === 503) return 'unavailable' as const
  if (response.status !== 200) throw Error('无法读取题库')
  const data: unknown = await response.json()
  if (!isBank(data)) throw Error('题库数据格式错误')
  return data
}

// 题号跟随原始顺序，筛选与切换时以样例 ID 维持题目和答案的对应关系。
export function findQuestions(questions: Question[], query: string, selectedId?: string) {
  const term = query.trim().toLowerCase()
  const number = /^#\d+$/.test(term) ? Number(term.slice(1)) : null
  const matches = questions.map((item, index) => ({ ...item, number: index + 1 }))
    .filter(item => number !== null ? item.number === number
      : !term || item.question.toLowerCase().includes(term) || item.answer?.toLowerCase().includes(term))
  const index = Math.max(0, matches.findIndex(item => item.id === selectedId))
  return { matches, index, current: matches[index] }
}
