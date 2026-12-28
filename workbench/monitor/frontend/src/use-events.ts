import { useCallback, useEffect, useMemo, useState } from 'react'
import { buildTraces, type LogEvent } from './trace'
import { readWorkflows, type Workflows } from './workflow'

type Snapshot = {
  events: LogEvent[]
  workflows: Workflows
  skipped: number
  truncated: boolean
  source: 'ready' | 'empty' | 'unavailable'
}
type Connection = 'connecting' | 'connected' | 'paused' | 'retrying'
const initial: Snapshot = { events: [], workflows: new Map(), skipped: 0, truncated: false, source: 'empty' }
const maxEvents = 4000

// 首帧和重连均以快照替换旧窗口，避免重放时把同一工具记录计入两次。
export function useEvents(suspended: boolean) {
  const [window, setWindow] = useState<Snapshot>(initial)
  const [connection, setConnection] = useState<Connection>('connecting')
  const [paused, setPaused] = useState(false)
  const inactive = suspended || paused
  const [revision, setRevision] = useState(0)
  const [now, setNow] = useState(Date.now)
  const reconnect = useCallback(() => {
    setRevision((v) => v + 1)
    setPaused(false)
  }, [])

  useEffect(() => {
    if (inactive) {
      setConnection('paused')
      return
    }
    setConnection('connecting')
    const stream = new EventSource('/api/stream')
    function receive(event: MessageEvent<string>) {
      if (stream.readyState === EventSource.CLOSED) return
      let batch: Omit<Snapshot, 'workflows'> & { workflows?: unknown }
      try {
        batch = JSON.parse(event.data)
        if (!Array.isArray(batch.events)) throw Error()
      } catch {
        setConnection('retrying')
        stream.close()
        return
      }
      setWindow((prev) => {
        if (event.type === 'snapshot') {
          return { ...batch, workflows: readWorkflows(batch.workflows, batch.events) }
        }
        const merged = prev.events.concat(batch.events)
        const events = merged.slice(-maxEvents)
        return {
          source: batch.source,
          events,
          workflows: readWorkflows(batch.workflows, events, prev.workflows),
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
  }, [inactive, revision])

  const traces = useMemo(() => buildTraces(window.events, now), [window.events, now])
  const unassignedEvents = useMemo(() => window.events.filter(row => row.request_id === '-'), [window.events])
  const running = traces.some((t) => t.state === 'running' || t.pilot?.state === 'running')
  useEffect(() => {
    if (!running || inactive) return
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [running, inactive])
  return { traces, unassignedEvents, connection, paused, setPaused, reconnect, data: window }
}
