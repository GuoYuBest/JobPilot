import { useEffect, useState } from 'react'

// 仅轮询同源 GET。切换页面或任务、重连、提交决定时丢弃在途旧快照，避免覆盖新版本。
export function useTaskRead<T>(
  read: (signal: AbortSignal) => Promise<T>,
  intervalMs: number | ((data: T) => number),
  refreshKey: string,
  suspended = false,
) {
  const [data, setData] = useState<T>()
  const [failed, setFailed] = useState(false)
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
        const next = await read(AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]))
        if (controller.signal.aborted) return
        setData(next)
        setFailed(false)
        delay = typeof intervalMs === 'number' ? intervalMs : intervalMs(next)
      } catch {
        if (controller.signal.aborted) return
        setFailed(true)
      }
      setLoading(false)
      if (delay) timer = window.setTimeout(update, delay)
    }
    void update()
    return () => {
      controller.abort()
      window.clearTimeout(timer)
    }
  }, [read, intervalMs, refreshKey, suspended, version])
  return { data, failed, loading, refresh }
}
