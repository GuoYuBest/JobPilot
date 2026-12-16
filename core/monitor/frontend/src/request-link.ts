import type { Trace } from './trace'

// undefined 跟随最新，null 表示无效链接。无效或未命中的链接不能回落到另一条请求。
export type RequestPin = string | undefined | null

export function readRequestPin(hash: string): RequestPin {
  if (!hash) return undefined
  if (!hash.startsWith('#request=')) return null
  const params = new URLSearchParams(hash.slice(1))
  const id = params.get('request')
  // 与开发日志中的 REQUEST_ID_PATTERN 保持一致。短横线表示无请求上下文。
  return params.size === 1 && id && id !== '-' && /^[a-zA-Z0-9_.-]{1,64}$/.test(id) ? id : null
}

export function requestHash(id?: string): string {
  // 独立事件的内部编号只在当前窗口有效。
  return id && !id.startsWith('fragment:') ? '#request=' + encodeURIComponent(id) : ''
}

export function selectTrace(traces: Trace[], pin: RequestPin): Trace | undefined {
  return pin === undefined ? traces[0] : traces.find((trace) => trace.id === pin)
}
