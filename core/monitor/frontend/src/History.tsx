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
import { duration, entryName, matchesRequest, resultTitle, stateText, title } from './labels'
import type { HistoryEntry } from './request-link'
import type { Trace } from './trace'

type Props = {
  traces: HistoryEntry[]
  count: number
  truncated: boolean
  current?: string
  pinned: boolean
  select: (id?: string) => void
  close: () => void
}

export function History({ traces, count, truncated, current, pinned, select, close }: Props) {
  const [query, setQuery] = useState('')
  const [status, setStatus] = useState('')
  const selected = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    selected.current?.scrollIntoView({ block: 'nearest' })
  }, [current, pinned])
  const search = query.trim().toLowerCase().replace(/^#/, '')
  const matches = traces.filter((t) => {
    if (!('events' in t)) return !status &&
      ('已保存任务 ' + t.id + ' ' + (t.originalSummary ?? '')).toLowerCase().includes(search)
    return (
      matchesRequest(t, search) &&
      (!status ||
        (status === 'errors'
          ? t.events.some((e) => ['ERROR', 'CRITICAL'].includes(e.level))
          : t.state === status))
    )
  })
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
              placeholder="摘要、角色、工具…"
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
          const previous = matches[i - 1]
          if (!('events' in trace)) {
            return (
              <div key={trace.id}>
                {(!previous || 'events' in previous) && <div className="day">日志窗口外</div>}
                <button
                  className="history-item"
                  ref={trace.id === current ? selected : undefined}
                  aria-current={trace.id === current}
                  onClick={() => select(trace.id)}
                  title={[trace.originalSummary, trace.id].filter(Boolean).join(' · ')}
                >
                  <FileText size={16} />
                  <strong>{trace.originalSummary ?? '已保存任务'}</strong>
                  <small>#{trace.id.slice(0, 8)}</small>
                </button>
              </div>
            )
          }
          const day = trace.startedAt.slice(0, 10)
          const EntryIcon =
            trace.entry === 'chat' ? MessageSquare : trace.entry === 'manual' ? Terminal : null
          return (
            <div key={trace.id}>
              {(!previous || !('events' in previous) || previous.startedAt.slice(0, 10) !== day) && (
                <div className="day">{day}</div>
              )}
              <button
                className="history-item"
                ref={trace.id === current ? selected : undefined}
                aria-current={trace.id === current}
                onClick={() => select(trace.id)}
                title={[title(trace), trace.id, resultTitle(trace), entryName(trace.entry)].join(' · ')}
              >
                <StatusIcon state={trace.state} />
                <strong>{title(trace)}</strong>
                <time>{trace.startedAt.slice(11, 19)}</time>
                <small>
                  {EntryIcon && <EntryIcon aria-label={entryName(trace.entry)} size={14} />}#
                  {trace.id.slice(0, 8)} <span>·</span>{' '}
                  {trace.status === 'waiting_confirmation' || trace.status === 'cancel_requested'
                    ? resultTitle(trace)
                    : duration(trace.elapsedMs)}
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
        <FileText size={15} /> llm.jsonl
        <span title={truncated ? '实时列表仅含最近事件，较早的统计可在质量评测中查看。' : undefined}>
          {truncated && '最近 '}{count} 条事件
        </span>
      </footer>
    </aside>
  )
}
