import { Cpu } from 'lucide-react'
import { readAssistConfig } from './assist-api'
import { modelName, modelRequest } from './labels'
import type { Trace } from './trace'
import { useTaskRead } from './use-task-read'

export function ModelBadge({ trace, connection, latest }: { trace?: Trace; connection: string; latest: boolean }) {
  const event = trace && modelRequest(trace.events)
  const model = modelName(event)
  const codex = event?.event.startsWith('codex.')
  const gemma = event?.event === 'gemma.requested'
  // 旧版服务可能只返回通用的 turn 计量。配置仅说明当前设置，不能回填请求。
  const needConfig = !!event && !model && !codex
  const config = useTaskRead(readAssistConfig, 0, connection, !needConfig || connection !== 'connected')
  const local = needConfig && !config.failed ? config.data : undefined
  const helpers = local && !gemma ? new Set(Object.values(local.models)) : undefined
  const helper = helpers?.size === 1 ? local?.models.intent : undefined
  const name = model ?? local?.agent_model ?? helper
  const source = model ? event?.model_source === 'configured' ? (latest ? '最近请求配置' : 'Codex 配置')
    : latest ? '最近请求' : '请求模型'
    : local?.agent_model ? '本机配置' : helper ? '辅助配置' : ''
  const missing = codex ? 'Codex · 型号未记录' : gemma ? 'Gemma · 型号未记录'
    : trace ? '模型未记录' : '暂无模型记录'
  const provider = codex ? 'Codex' : '本机 Gemma'
  const title = model
    ? provider + ' · ' + model + (event?.model_source === 'configured' ? '（调用时的配置值）' : '（本次请求最近指定的型号）')
    : name ? '本次请求未记录型号。' + source + ' ' + name + '，仅表示当前配置，未检测模型连接。'
    : missing
  return (
    <div className={'model-badge' + (name ? '' : ' unknown')} title={title} aria-label={title}>
      <Cpu size={16} aria-hidden="true" />
      {source && <span>{source}</span>}
      <strong>{name ?? missing}</strong>
    </div>
  )
}
