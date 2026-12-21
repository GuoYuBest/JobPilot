import { request, validText } from './json-request.ts'
import { isObject } from './workflow.ts'

export const stageKeys = ['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h', 'i'] as const
export type StageKey = typeof stageKeys[number]
export const stages: Record<StageKey, [string, string]> = {
  a: ['需求语义检索', '从需求中提取并扩展检索词'],
  b: ['代码精准定位', '定位目标函数、类或接口'],
  c: ['搜索结果精简', '筛选较长的多文件搜索结果'],
  d: ['关联代码选取', '选取调用方、依赖和相关测试'],
  e: ['多角色选材', '按各角色的职责选择代码证据'],
  f: ['交接补全', '从候选中补选交接遗漏的证据'],
  g: ['工具结果精简', '精简补读、差异和成功测试回执'],
  h: ['角色交接压缩', '精简角色间传递的技术说明'],
  i: ['历史上下文压缩', '为可追溯的历史对话生成摘要'],
}
type GemmaStages = Record<StageKey, boolean>

export type ModelChoice = {
  agent_provider: 'codex' | 'gemma'
  assistant_model: string | null
  gemma_stages: GemmaStages
}
export type Settings = ModelChoice & {
  gemma_model: string | null
  retrieval_override: string | null
  summary_override: string | null
  models: string[]
  ollama_available: boolean
  revision: string
}

const path = '/api/model-settings'

function localModel(name: unknown): name is string {
  return validText(name, 160) && /^[\w.-]+(?:\/[\w.-]+)*(?::[\w.-]+)?$/.test(name)
    && !name.toLowerCase().split(/[./:_-]/).includes('cloud')
}

export function isGemmaModel(name: unknown): name is string {
  return localModel(name) && !/cloud/i.test(name) && /^gemma\d*(?:\.\d+)?(?::[\w.-]+)?$/i.test(name)
}

function isStages(value: unknown): value is GemmaStages {
  return isObject(value) && Object.keys(value).length === stageKeys.length
    && stageKeys.every(key => typeof value[key] === 'boolean')
}

export function sameStages(a: GemmaStages, b: GemmaStages) {
  return stageKeys.every(key => a[key] === b[key])
}

function isSettings(data: unknown, status: number): data is Settings {
  return status === 200 && isObject(data)
    && (data.agent_provider === 'codex' || data.agent_provider === 'gemma')
    && (data.gemma_model === null || isGemmaModel(data.gemma_model))
    && isStages(data.gemma_stages)
    && (data.retrieval_override === null || localModel(data.retrieval_override))
    && (data.summary_override === null || localModel(data.summary_override))
    && (data.assistant_model === null || localModel(data.assistant_model))
    && Array.isArray(data.models) && data.models.every(localModel)
    && new Set(data.models).size === data.models.length
    && typeof data.ollama_available === 'boolean'
    && typeof data.revision === 'string' && /^[a-f0-9]{64}$/.test(data.revision)
}

export function readSettings(signal: AbortSignal) {
  return request(path, isSettings, signal)
}

export function saveSettings(choice: ModelChoice, revision: string, signal: AbortSignal) {
  const { agent_provider, assistant_model, gemma_stages } = choice
  return request(path, (data, status): data is Settings => {
    return isSettings(data, status) && data.agent_provider === agent_provider
      && data.assistant_model === assistant_model && sameStages(data.gemma_stages, gemma_stages)
  }, signal, { agent_provider, assistant_model, gemma_stages, revision })
}
