import { useEffect, useRef, useState } from 'react'
import {
  FileText,
  History as HistoryIcon,
  ListFilter,
  MessageSquare,
  Radio,
  Search,
  Terminal,
  X,
} from 'lucide-react'
import { StatusIcon } from './FlowPanel'
import { duration, entryName, resultTitle, stateText, title } from './labels'
import type { Trace } from './trace'

type Props = {
  traces: Trace[]
  count: number
  current?: string
  pinned: boolean
  select: (id?: string) => void
  close: () => void
}

export function History({ traces, count, current, pinned, select, close }: Props) {
  const [query, setQuery] = useState('')
  const [status, setStatus] = useState('')
  const selected = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    selected.current?.scrollIntoView({ block: 'nearest' })
  }, [current, pinned])
  const search = query.trim().toLowerCase().replace(/^#/, '')
  const matches = traces.filter(
    (t) =>
      [t.id, title(t), ...t.roles, t.intent, t.startedAt, t.entry, entryName(t.entry)]
        .join(' ')
        .toLowerCase()
        .includes(search) &&
      (!status ||
        (status === 'errors'
          ? t.events.some((e) => ['ERROR', 'CRITICAL'].includes(e.level))
          : t.state === status)),
  )
  function clear() {
    setStatus('')
    setQuery('')
  }
  return (
    <aside className="history" aria-label="请求历史">
      <div className="history-head">
        <div className="row">
          <h2>
            <HistoryIcon />
            请求历史 <span className="counter">{matches.length}</span>
          </h2>
          <button
            className="icon-button follow"
            title="跟随最新请求"
            aria-label="跟随最新请求"
            aria-pressed={!pinned}
            onClick={() => {
              clear()
              select()
            }}
          >
            <Radio />
          </button>
          <button className="icon-button mobile" aria-label="关闭历史" onClick={close}>
            <X />
          </button>
        </div>
        <div className="history-search row">
          <label className="search">
            <Search size={15} />
            <input
              type="search"
              aria-label="搜索请求"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="编号、角色、来源…"
            />
          </label>
          <label className={'filter' + (status ? ' active' : '')} title="按请求状态筛选">
            <ListFilter size={17} />
            <select aria-label="请求状态" value={status} onChange={(e) => setStatus(e.target.value)}>
              <option value="">全部状态</option>
              <option value="errors">含错误日志</option>
              {Object.entries(stateText).map(([key, label]) => (
                <option key={key} value={key}>
                  {label}
                </option>
              ))}
            </select>
          </label>
        </div>
        {status && (
          <button className="scope" onClick={() => setStatus('')}>
            {status === 'errors' ? '含错误日志' : stateText[status as Trace['state']]} <X size={13} />
          </button>
        )}
      </div>
      <div className="history-list" key={query + status}>
        {matches.map((trace, i) => {
          const day = trace.startedAt.slice(0, 10)
          const EntryIcon =
            trace.entry === 'chat' ? MessageSquare : trace.entry === 'manual' ? Terminal : null
          return (
            <div key={trace.id}>
              {matches[i - 1]?.startedAt.slice(0, 10) !== day && <div className="day">{day}</div>}
              <button
                className="history-item"
                ref={trace.id === current ? selected : undefined}
                aria-current={trace.id === current}
                onClick={() => select(trace.id)}
                title={[trace.id, resultTitle(trace), entryName(trace.entry)].join(' · ')}
              >
                <StatusIcon state={trace.state} />
                <strong>{title(trace)}</strong>
                <time>{trace.startedAt.slice(11, 19)}</time>
                <small>
                  {EntryIcon && <EntryIcon aria-label={entryName(trace.entry)} size={14} />}#
                  {trace.id.slice(0, 8)} <span>·</span> {duration(trace.elapsedMs)}
                </small>
              </button>
            </div>
          )
        })}
        {!matches.length && (
          <div className="empty">
            <p>{traces.length ? '没有匹配的请求' : '暂无请求'}</p>
            {(query || status) && (
              <button className="link" onClick={clear}>
                清除筛选
              </button>
            )}
          </div>
        )}
      </div>
      <footer>
        <FileText size={15} /> llm.jsonl <span>{count} 条事件</span>
      </footer>
    </aside>
  )
}
