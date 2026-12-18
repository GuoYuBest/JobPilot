import { request, validText } from './json-request.ts'
import { isObject } from './workflow.ts'

export type ModelChoice = { agent_provider: 'codex' | 'gemma'; assistant_model: string | null }
export type Settings = ModelChoice & {
  gemma_model: string | null
  models: string[]
  ollama_available: boolean
  revision: string
}

const path = '/api/model-settings'

function localModel(name: unknown): name is string {
  return validText(name, 160) && /^[\w.-]+(?:\/[\w.-]+)*(?::[\w.-]+)?$/.test(name)
    && !name.toLowerCase().split(/[./:_-]/).includes('cloud')
}

function isSettings(data: unknown, status: number): data is Settings {
  return status === 200 && isObject(data)
    && (data.agent_provider === 'codex' || data.agent_provider === 'gemma')
    && (data.gemma_model === null || (localModel(data.gemma_model) && !/cloud/i.test(data.gemma_model)
      && /^gemma\d*(?:\.\d+)?(?::[\w.-]+)?$/i.test(data.gemma_model)))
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
  const { agent_provider, assistant_model } = choice
  return request(path, (data, status): data is Settings => {
    return isSettings(data, status) && data.agent_provider === agent_provider
      && data.assistant_model === assistant_model
  }, signal, { agent_provider, assistant_model, revision })
}
