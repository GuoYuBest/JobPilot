import { projectTodos } from './todo-catalog.ts'
import type { PlannedTask } from './workflow.ts'

export const statuses = { open: '未解决', active: '解决中', done: '已解决' }
export const priorities = { P0: '紧急', P1: '高', P2: '常规' }
export const todoStages = {
  evaluation: '质量评测',
  delivery: '可靠交付',
  efficiency: '工具与模型',
  learning: '持续优化',
  collection: '信息收集',
  scheduling: '工具调度',
  simplification: '流程简化',
  unplanned: '未分阶段',
}
export type TodoStage = keyof typeof todoStages
export type Todo = {
  id: string
  category: string
  title: string
  note: string
  priority: PlannedTask['priority']
  status: keyof typeof statuses
  stage?: TodoStage
}
export type TodoFilter = { category: string; search: string; priority: string; status: string; stage?: TodoStage | '' }
export const allTodos: TodoFilter = { category: '', search: '', priority: '', status: '', stage: '' }
export const todoKey = 'jobpilot-todos-v1'
export const limits = { title: 80, category: 24, note: 300 }

export function isTodo(input: unknown): input is Todo {
  if (typeof input !== 'object' || !input || Array.isArray(input)) return false
  const value = input as Record<string, unknown>
  return (
    typeof value.id === 'string' &&
    /^[a-z0-9-]{1,64}$/.test(value.id) &&
    typeof value.title === 'string' && !!value.title.trim() && value.title.length <= limits.title &&
    typeof value.category === 'string' && !!value.category.trim() && value.category.length <= limits.category &&
    typeof value.note === 'string' && value.note.length <= limits.note &&
    (value.stage === undefined || (typeof value.stage === 'string' && Object.hasOwn(todoStages, value.stage))) &&
    typeof value.priority === 'string' && Object.hasOwn(priorities, value.priority) &&
    typeof value.status === 'string' && Object.hasOwn(statuses, value.status)
  )
}

// 只持久化手动修改的字段，让项目新增的问题和未改动的说明跟随版本更新。
const baseline = new Map(projectTodos.map((item) => [item.id, item]))
const fields = ['category', 'title', 'note', 'priority', 'status', 'stage'] as const

export function encodeTodos(items: Todo[]): string {
  const changes = []
  for (const item of items) {
    const original = baseline.get(item.id)
    const changed = fields.filter((key) => original?.[key] !== item[key])
    if (changed.length) {
      changes.push({ id: item.id, ...Object.fromEntries(changed.map((key) => [key, item[key]])) })
    }
  }
  return JSON.stringify(changes)
}

export function readTodos(): { items: Todo[]; failed: boolean } {
  try {
    const changes: unknown = JSON.parse(localStorage.getItem(todoKey) ?? '[]')
    if (!Array.isArray(changes)) throw new Error()
    const items = new Map(baseline)
    const seen = new Set<string>()
    for (const change of changes) {
      const item = { ...baseline.get(change.id), ...change }
      if (!isTodo(item) || seen.has(item.id)) throw new Error()
      seen.add(item.id)
      items.set(item.id, item)
    }
    return { items: Array.from(items.values()), failed: false }
  } catch {
    // 避免用初始清单覆盖暂时无法读取或格式不兼容的记录。
    return { items: projectTodos, failed: true }
  }
}

export function saveTodo(previous: Todo, next: Todo | null): string {
  const current = readTodos()
  if (current.failed) return '无法读取本地清单，未保存更改。请检查网站存储设置。'
  const index = current.items.findIndex((item) => item.id === previous.id)
  const existing = current.items[index]
  if (previous.id && (!existing || fields.some((key) => previous[key] !== existing[key]))) {
    return '这条任务已在其他页面更改，请重新核对。'
  }
  if (next) {
    if (!isTodo(next) || (previous.id ? previous.id !== next.id : current.items.some((item) => item.id === next.id))) {
      return '请核对任务内容。'
    }
    if (existing) current.items[index] = next
    else current.items.push(next)
  } else {
    if (!existing || baseline.has(previous.id)) return '只能删除手动新增的任务。'
    current.items = current.items.filter((item) => item !== existing)
  }
  try {
    localStorage.setItem(todoKey, encodeTodos(current.items))
    return ''
  } catch {
    return '保存失败，请检查本站的存储权限和剩余空间。'
  }
}

const stageOrder = Object.keys(todoStages)
function rank(item: Todo) {
  const priority = (item.status === 'done' ? 3 : 0) + Number(item.priority[1])
  return priority * stageOrder.length + stageOrder.indexOf(item.stage ?? 'unplanned')
}

export function groupTodos(items: Todo[]) {
  const groups = new Map<string, Todo[]>()
  for (const item of [...items].sort((a, b) => rank(a) - rank(b))) {
    const group = groups.get(item.category)
    if (group) group.push(item)
    else groups.set(item.category, [item])
  }
  return groups
}

export function filterTodos(items: Todo[], filter: TodoFilter) {
  const query = filter.search.trim().toLowerCase()
  return items.filter((item) =>
    (!filter.category || item.category === filter.category) &&
    (!filter.stage || (item.stage ?? 'unplanned') === filter.stage) &&
    (!filter.status || item.status === filter.status) &&
    (filter.priority === 'urgent'
      ? item.priority === 'P0' && item.status !== 'done'
      : !filter.priority || item.priority === filter.priority) &&
    (!query || [item.category, item.title, item.note].some((part) => part.toLowerCase().includes(query))),
  )
}
