import { useCallback, useEffect, useMemo, useState } from 'react'
import { buildTraces, type LogEvent } from './trace'

type Snapshot = {
  events: LogEvent[]
  skipped: number
  truncated: boolean
  source: 'ready' | 'empty' | 'unavailable'
}
type Connection = 'connecting' | 'connected' | 'paused' | 'retrying'
const initial: Snapshot = { events: [], skipped: 0, truncated: false, source: 'empty' }
const maxEvents = 4000

// 首帧和重连均以快照替换旧窗口，避免重放时把同一工具记录计入两次。
export function useEvents() {
  const [window, setWindow] = useState<Snapshot>(initial)
  const [connection, setConnection] = useState<Connection>('connecting')
  const [paused, setPaused] = useState(false)
  const [revision, setRevision] = useState(0)
  const [now, setNow] = useState(Date.now)
  const reconnect = useCallback(() => {
    setRevision((v) => v + 1)
    setPaused(false)
  }, [])

  useEffect(() => {
    if (paused) {
      setConnection('paused')
      return
    }
    setConnection('connecting')
    const stream = new EventSource('/api/stream')
    function receive(event: MessageEvent<string>) {
      if (stream.readyState === EventSource.CLOSED) return
      let batch: Snapshot
      try {
        batch = JSON.parse(event.data) as Snapshot
        if (!Array.isArray(batch.events)) throw Error()
      } catch {
        setConnection('retrying')
        stream.close()
        return
      }
      setWindow((prev) => {
        if (event.type === 'snapshot') return batch
        const merged = prev.events.concat(batch.events)
        return {
          source: batch.source,
          events: merged.slice(-maxEvents),
          truncated: prev.truncated || batch.truncated || merged.length > maxEvents,
          skipped: prev.skipped + batch.skipped,
        }
      })
      setNow(Date.now())
      setConnection('connected')
    }
    stream.addEventListener('snapshot', receive)
    stream.addEventListener('append', receive)
    stream.onerror = () => setConnection('retrying')
    return () => stream.close()
  }, [paused, revision])

  const traces = useMemo(() => buildTraces(window.events, now), [window.events, now])
  const running = traces.some((t) => t.state === 'running')
  useEffect(() => {
    if (!running || paused) return
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [running, paused])
  return { traces, connection, paused, setPaused, reconnect, data: window }
}
