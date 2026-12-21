import type { Dataset, Question } from './quiz-api'

export const fileLimitMiB = 5
export const fileLimit = fileLimitMiB * 1024 * 1024
export const csvTemplate = '分类,题目,标准答案,评分要点,来源\r\n回归验证,切换页面后如何确认请求定位正确？,核对完整请求编号并检查暂停状态。,请求编号|请求ID；暂停状态,示例\r\n'

export function scenario(item: Question) {
  return /^模拟·(开发|业务)·/.exec(item.source)?.[1] ?? ''
}

// 题号跟随原始顺序，筛选与切换时以样例 ID 维持题目和答案的对应关系。
export function findQuestions(questions: Question[], query: string, selectedId?: string, category = '', domain = '') {
  const term = query.trim().toLowerCase()
  const number = /^#\d+$/.test(term) ? Number(term.slice(1)) : null
  const matches = questions.map((item, index) => ({ ...item, number: index + 1 }))
    .filter(item => !category || item.category === category)
    .filter(item => !domain || scenario(item) === domain)
    .filter(item => number !== null ? item.number === number
      : !term || item.question.toLowerCase().includes(term) || item.answer.toLowerCase().includes(term))
  const index = Math.max(0, matches.findIndex(item => item.id === selectedId))
  return { matches, index, current: matches[index] }
}

export function splitKeywords(text: string) {
  return text.split(/[;；\r\n]/).map(item => item.trim()).filter(Boolean)
}

// 只做及时提示。完整的 Unicode 大小写折叠及容量、字段校验由服务端执行。
function comparable(text: string) {
  return text.normalize('NFKC').toLowerCase().replace(/\s/g, '')
}

export function bankIssue(banks: Dataset[], draft: Dataset) {
  if (!draft.name.trim()) return '请输入题库名称。'
  const rest = banks.filter(item => item.id !== draft.id)
  if (rest.length >= 20) return '最多保存 20 个题库。'
  if (rest.some(item => comparable(item.name) === comparable(draft.name))) return '题库名称已存在。'
  if (draft.questions.length > 200) return '单个题库最多 200 道题。'
  if (rest.reduce((count, item) => count + item.questions.length, draft.questions.length) > 500) {
    return '所有题库合计最多 500 道题。'
  }
  const seen = new Map<string, number>()
  for (const [index, item] of draft.questions.entries()) {
    const key = comparable(item.question)
    const previous = seen.get(key)
    if (previous) return '第 ' + (index + 1) + ' 题与第 ' + previous + ' 题重复，同一题库中的题面需唯一。'
    seen.set(key, index + 1)
  }
  return ''
}

export function upsert<T extends { id: string }>(items: T[], value: T) {
  return items.some(item => item.id === value.id)
    ? items.map(item => item.id === value.id ? value : item)
    : [...items, value]
}

export function exportExamples(questions: Question[]) {
  return questions.map(({ question, answer, category, keywords, source }) => JSON.stringify({
    inputs: { question }, outputs: { answer }, metadata: { category, keywords, source },
  })).join('\n')
}

export function downloadText(filename: string, text: string) {
  const type = filename.endsWith('.csv') ? 'text/csv;charset=utf-8' : 'application/x-ndjson'
  downloadBlob(filename, new Blob([text], { type }))
}

export function downloadBlob(filename: string, blob: Blob) {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}
