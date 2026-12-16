import type { Trace } from './trace'

// undefined 跟随最新，null 表示无效链接。无效或未命中的链接不能回落到另一条请求。
export type RequestPin = string | undefined | null

export function isRequestId(id: string | null): id is string {
  // 与开发日志中的 REQUEST_ID_PATTERN 保持一致。短横线表示无请求上下文。
  return id !== null && id !== '-' && /^[a-zA-Z0-9_.-]{1,64}$/.test(id)
}

export function readRequestPin(hash: string): RequestPin {
  if (!hash) return undefined
  if (!hash.startsWith('#request=')) return null
  const params = new URLSearchParams(hash.slice(1))
  const id = params.get('request')
  return params.size === 1 && isRequestId(id) ? id : null
}

export function requestHash(id?: string): string {
  // 独立事件的内部编号只在当前窗口有效。
  return id && !id.startsWith('fragment:') ? '#request=' + encodeURIComponent(id) : ''
}

export type HistoryEntry = Trace | { id: string }

// 仅任务库中存在的编号不伪造事件、时间或调用状态。
export function mergeHistory(traces: Trace[], ids: ReadonlySet<string>): HistoryEntry[] {
  const visible = new Set(traces.map((trace) => trace.id))
  return [
    ...traces,
    ...Array.from(ids)
      .filter((id) => !visible.has(id))
      .map((id) => ({ id })),
  ]
}

export function selectTrace<T extends HistoryEntry>(traces: T[], pin: RequestPin): T | undefined {
  return pin === undefined ? traces[0] : traces.find((trace) => trace.id === pin)
}
