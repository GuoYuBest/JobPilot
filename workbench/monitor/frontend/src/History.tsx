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
import { duration, entryName, formatCount, matchesRequest, nativeStageName, resultTitle, stateText, title, tokens } from './labels'
import type { HistoryEntry } from './request-link'
import { taskStatuses, type TaskHistoryStatus } from './task-api'
import type { State, Trace } from './trace'

type Props = {
  traces: HistoryEntry[]
  taskIds?: ReadonlySet<string>
  taskStates?: ReadonlyMap<string, TaskHistoryStatus>
  count: number
  truncated: boolean
  current?: string
  pinned: boolean
  select: (id?: string) => void
  close: () => void
  unassignedCount: number
  openUnassigned: () => void
}

function taskState(record?: TaskHistoryStatus): { state: State; label: string } {
  const status = record?.status
  const state = status === 'completed' ? 'success' : status === 'failed' ? 'failed'
    : status && ['blocked', 'waiting_confirmation', 'cancel_requested', 'cancelled'].includes(status) ? 'blocked'
    : 'unknown'
  return { state, label: record?.delivered ? '已核验交付' : status ? taskStatuses[status] : '原任务状态待核实' }
}

export function History({ traces, taskIds, taskStates, count, truncated, current, pinned, select, close,
  unassignedCount, openUnassigned }: Props) {
  const [query, setQuery] = useState('')
  const [status, setStatus] = useState('')
  const selected = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    selected.current?.scrollIntoView({ block: 'nearest' })
  }, [current, pinned])
  const search = query.trim().toLowerCase().replace(/^#/, '')
  function persisted(id: string) {
    const status = taskStates?.get(id)
    return status || taskIds?.has(id) ? taskState(status) : undefined
  }
  const matches = traces.filter((t) => {
    const known = persisted(t.id)
    if (!('events' in t)) return (!status || known?.state === status) &&
      ('已保存任务 ' + t.id + ' ' + (t.originalSummary ?? '')).toLowerCase().includes(search)
    return (
      matchesRequest(t, search) &&
      (!status ||
        (status === 'errors'
          ? t.events.some((e) => ['ERROR', 'CRITICAL'].includes(e.level))
          : (known?.state ?? t.pilot?.state ?? t.state) === status))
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
        <button className="scope" aria-haspopup="dialog" onClick={openUnassigned}>
          无编号事件 <span className="counter">{unassignedCount}</span>
        </button>
        {status && (
          <button className="scope" onClick={() => setStatus('')}>
            {status === 'errors' ? '含错误日志' : stateText[status as Trace['state']]} <X size={13} />
          </button>
        )}
      </div>
      <div className="history-list" key={query + status}>
        {matches.map((trace, i) => {
          const previous = matches[i - 1]
          const known = persisted(trace.id)
          if (!('events' in trace)) {
            return (
              <div key={trace.id}>
                {(!previous || 'events' in previous) && <div className="day">日志窗口外</div>}
                <button
                  className="history-item"
                  ref={trace.id === current ? selected : undefined}
                  aria-current={trace.id === current}
                  onClick={() => select(trace.id)}
                  title={[trace.originalSummary, trace.id, known?.label].filter(Boolean).join(' · ')}
                >
                  {known ? <StatusIcon state={known.state} label={known.label} /> : <FileText size={16} />}
                  <strong>{trace.originalSummary ?? '已保存任务'}</strong>
                  <small>#{trace.id.slice(0, 8)}{known && ' · ' + known.label}</small>
                </button>
              </div>
            )
          }
          const day = trace.startedAt.slice(0, 10)
          const EntryIcon =
            trace.entry === 'chat' ? MessageSquare : trace.entry === 'manual' ? Terminal : null
          const stateLabel = known?.label ?? (trace.pilot || trace.status === 'waiting_confirmation' ||
            trace.status === 'cancel_requested' ? resultTitle(trace) : undefined)
          const metrics = trace.pilotMetrics
          const nativeDetails = metrics && metrics.stages.map(({ stage, round, revision, attempt, row }) =>
            (round ? `第 ${round} 轮返修 · ` : '') + (revision ? `补测 ${revision} · ` : '') +
            nativeStageName(stage) + (attempt ? '续测 · ' : ' · ') +
            (row?.native_complete ? '已记' : row ? '部分' : '未记录') +
            (row ? ` · ${duration(row.elapsed_ms)} · ${formatCount(row.input_tokens === undefined ||
              row.output_tokens === undefined ? undefined : row.input_tokens + row.output_tokens)} Token` +
              ` · 工具 ${formatCount(row.tool_count)}` : '')).join('\n')
          return (
            <div key={trace.id}>
              {(!previous || !('events' in previous) || previous.startedAt.slice(0, 10) !== day) && (
                <div className="day">{day || '日志窗口外'}</div>
              )}
              <button
                className="history-item"
                ref={trace.id === current ? selected : undefined}
                aria-current={trace.id === current}
                onClick={() => select(trace.id)}
                title={[title(trace), trace.id, known?.label ?? resultTitle(trace), entryName(trace.entry)].join(' · ')}
              >
                <StatusIcon state={known?.state ?? trace.pilot?.state ?? trace.state}
                  label={known?.label ?? trace.pilot?.label} />
                <strong>{title(trace)}</strong>
                <time>{trace.startedAt.slice(11, 19)}</time>
                <small>
                  {EntryIcon && <EntryIcon aria-label={entryName(trace.entry)} size={14} />}#
                  {trace.id.slice(0, 8)}{stateLabel && <> <span>·</span> {stateLabel}</>}
                </small>
                <span className="history-metrics" title={nativeDetails || undefined}>
                  <span>耗时 {duration(trace.elapsedMs)}</span>
                  <span>{formatCount(tokens(trace))} Token</span>
                  {trace.events.length > 0 && <span>工具 {formatCount(metrics ? metrics.toolCount : trace.toolCount)} 次</span>}
                  {metrics?.nativeElapsedMs !== undefined && <span>原生 {duration(metrics.nativeElapsedMs)}</span>}
                  {metrics?.partial && <span>部分计量</span>}
                </span>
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
