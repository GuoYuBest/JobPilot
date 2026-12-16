import { useState } from 'react'
import {
  ChevronDown,
  FileSearch,
  ListFilter,
  Maximize2,
  Minimize2,
  Search,
  TerminalSquare,
  X,
} from 'lucide-react'
import { clockTime, logFacts, logSource, stepTitle } from './labels'
import type { Step, Trace } from './trace'

export type LogFilter = { level: string; query: string; scope?: string }
export const allLogs: LogFilter = { level: '', query: '' }

type Props = {
  trace: Trace
  filters: LogFilter
  setFilters: (filters: LogFilter) => void
  select: (id: string) => void
  expanded: boolean
  setExpanded: (value: boolean) => void
}

export function LogPanel({ trace, filters, setFilters, select, expanded, setExpanded }: Props) {
  const { query, level, scope } = filters
  const [openRow, setOpenRow] = useState<number>()
  const selected = trace.steps.find((s) => s.id === scope)
  const owners = new Map(trace.steps.flatMap((s) => s.events.map((e) => [e, s] as const)))
  function inScope(s?: Step) {
    return !selected || s?.id === selected.id || s?.parentId === selected.id
  }
  const rows = trace.events
    .map((event, index) => ({ event, index, owner: owners.get(event), facts: logFacts(event) }))
    .filter(
      ({ event: e, facts, owner }) =>
        inScope(owner) &&
        (!level || (level === 'errors' ? ['ERROR', 'CRITICAL'].includes(e.level) : e.level === level)) &&
        [e.event, e.message, e.level, e.timestamp, logSource(e), facts]
          .join(' ')
          .toLowerCase()
          .includes(query.trim().toLowerCase()),
    )
  return (
    <section className={'panel logs' + (expanded ? ' expanded' : '')} id="events">
      <div className="panel-bar">
        <h2>
          <TerminalSquare />
          事件日志 <span className="counter">{rows.length}</span>
        </h2>
        <div className="row log-filters">
          {selected && (
            <button
              className="scope"
              onClick={() => setFilters({ ...filters, scope: undefined })}
              title="移除节点筛选"
            >
              {stepTitle(selected)} {selected.events[0].item_id} <X size={13} />
            </button>
          )}
          <label className="search">
            <Search size={15} />
            <input
              type="search"
              aria-label="搜索日志"
              placeholder="搜索日志"
              value={query}
              onChange={(e) => setFilters({ ...filters, query: e.target.value })}
            />
          </label>
          <label className="log-level">
            <ListFilter size={15} />
            <select
              aria-label="日志等级"
              value={level}
              onChange={(e) => setFilters({ ...filters, level: e.target.value })}
            >
              <option value="">全部级别</option>
              <option value="errors">全部错误</option>
              {['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'].map((l) => (
                <option key={l}>{l}</option>
              ))}
            </select>
            <ChevronDown size={14} />
          </label>
          <button
            className="icon-button"
            aria-label={expanded ? '收起日志' : '展开日志'}
            title={expanded ? '收起日志' : '展开日志'}
            onClick={() => setExpanded(!expanded)}
          >
            {expanded ? <Minimize2 /> : <Maximize2 />}
          </button>
        </div>
      </div>
      <div className="log-scroll" key={[query, level, scope].join('|')}>
        {rows.length === 0 ? (
          <div className="empty">
            <FileSearch />
            <p>没有匹配的日志</p>
            <button className="link" onClick={() => setFilters(allLogs)}>
              清除筛选
            </button>
          </div>
        ) : (
          <table className="event-table">
            <thead>
              <tr>
                <th>时间</th>
                <th>级别</th>
                <th>来源</th>
                <th>事件</th>
                <th>日志内容</th>
              </tr>
            </thead>
            <tbody>
              {rows.reverse().map(({ event: e, facts, index, owner }) => {
                const toggle = () => {
                  setOpenRow(openRow === index ? undefined : index)
                  if (owner) select(owner.id)
                }
                return (
                  <tr
                    key={index}
                    className={'log-' + e.level + (openRow === index ? ' open' : '')}
                    onClick={toggle}
                  >
                    <td>
                      <time>{clockTime(e.timestamp)}</time>
                    </td>
                    <td>
                      <span className={'level ' + e.level}>{e.level}</span>
                    </td>
                    <td>{logSource(e)}</td>
                    <td>
                      <button className="event-name" aria-expanded={openRow === index}>
                        {e.event}
                      </button>
                    </td>
                    <td>
                      <div className="message">
                        {e.message}
                        {facts && <span>{facts}</span>}
                      </div>
                      {openRow === index && <pre>{JSON.stringify(e, null, 2)}</pre>}
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        )}
      </div>
    </section>
  )
}
