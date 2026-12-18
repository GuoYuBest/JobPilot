import { request, validText } from './json-request.ts'
import { isObject } from './workflow.ts'

export const assistTasks = ['intent', 'requirements', 'summary', 'logs', 'retrieval', 'examples'] as const
export type AssistTask = typeof assistTasks[number]
export const inputLimit = 4000
type AssistConfig = { models: Record<AssistTask, string>; agent_model?: string }
export type AssistResult = {
  task: AssistTask
  model: string
  elapsed_ms: number
  fields: { label: string; value: string }[]
}

export function readAssistConfig(signal: AbortSignal) {
  return request('/api/assist', (v, status): v is AssistConfig => {
    if (status !== 200 || !isObject(v) || !isObject(v.models)) return false
    const { models } = v
    return (v.agent_model === undefined || validText(v.agent_model, 160)) &&
      Object.keys(models).length === assistTasks.length && assistTasks.every(task => validText(models[task], 160))
  }, signal)
}

export function runAssist(task: AssistTask, text: string, signal: AbortSignal) {
  return request('/api/assist', (v, status): v is AssistResult => {
    if (status !== 200 || !isObject(v) || v.task !== task || !validText(v.model, 160)
      || typeof v.elapsed_ms !== 'number' || !Number.isSafeInteger(v.elapsed_ms) || v.elapsed_ms < 0) return false
    const { fields } = v
    return Array.isArray(fields) && fields.length > 0 && fields.length <= 8
      && fields.every(f => isObject(f) && validText(f.label, 4000) && validText(f.value, 4000))
      && new Set(fields.map(f => f.label.trim())).size === fields.length
  }, signal, { task, text }, '未收到完整结果，请检查本机服务。任务不会自动重试。')
}
