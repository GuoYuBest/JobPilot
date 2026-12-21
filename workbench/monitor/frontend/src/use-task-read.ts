import { useEffect, useState } from 'react'

// 只用于同源读取。切换页面或任务、重连、提交决定时丢弃在途旧快照，避免覆盖新版本。
export function useTaskRead<T>(
  read: (signal: AbortSignal) => Promise<T>,
  intervalMs: number | ((data: T) => number),
  refreshKey: string,
  suspended = false,
  // 同一请求收到新的流程快照时立即重读，其余日志更新不打断轮询。
  change?: object | null,
  timeoutMs = 10000,
) {
  const [data, setData] = useState<T>()
  const [failure, setFailure] = useState<{ cause: unknown }>()
  const [loading, setLoading] = useState(true)
  const [version, setVersion] = useState(0)
  function refresh() {
    setLoading(true)
    setVersion((current) => current + 1)
  }
  useEffect(() => {
    if (suspended) return
    const controller = new AbortController()
    let timer: number | undefined
    async function update() {
      let delay = intervalMs === 0 ? 0 : 10000
      try {
        const next = await read(AbortSignal.any([controller.signal, AbortSignal.timeout(timeoutMs)]))
        if (controller.signal.aborted) return
        setData(next)
        setFailure(undefined)
        delay = typeof intervalMs === 'number' ? intervalMs : intervalMs(next)
      } catch (cause) {
        if (controller.signal.aborted) return
        setFailure({ cause })
      }
      setLoading(false)
      if (delay) timer = window.setTimeout(update, delay)
    }
    void update()
    return () => {
      controller.abort()
      window.clearTimeout(timer)
    }
  }, [read, intervalMs, refreshKey, suspended, version, change, timeoutMs])
  return { data, failed: !!failure, error: failure?.cause, loading, refresh }
}
