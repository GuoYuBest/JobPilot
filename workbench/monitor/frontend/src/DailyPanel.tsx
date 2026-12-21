import { useState, type ReactNode } from 'react'
import { ChevronRight, ExternalLink, RefreshCw, Search } from 'lucide-react'
import { DailyDetail } from './DailyDetail'
import { readDaily, type DailyTask } from './daily-report'
import { evidenceLabels } from './evaluation'
import { stamp, time } from './EvaluationParts'
import { formatCount } from './labels'
import { requestHash } from './request-link'
import { taskPhases, taskStatuses } from './task-api'
import { useTaskRead } from './use-task-read'

function TaskRow({ task, selected, select }: { task: DailyTask; selected: boolean; select: () => void }) {
  const { request_id: id, usage, evidence, commit_id: commit, status } = task
  const total = usage?.input_tokens != null && usage.output_tokens != null
    ? usage.input_tokens + usage.output_tokens : undefined
  const uncached = usage?.input_tokens != null && usage.cached_input_tokens != null
    ? usage.input_tokens - usage.cached_input_tokens : undefined
  return <tr data-selected={selected || undefined}>
    <th scope="row">
      <button type="button" className="daily-pick" aria-pressed={selected}
        aria-controls={selected ? 'daily-selection' : undefined} title={task.summary ?? id} onClick={select}>
        <span>{task.summary || '开发任务 #' + id.slice(0, 8)}</span><ChevronRight size={15} />
      </button>
      <small><a href={requestHash(id)} title={id}><code>#{id.slice(0, 8)}</code><ExternalLink size={11} /></a>
        {' · '}{usage ? stamp(usage.started) : '时间未记录'}</small>
    </th>
    <td>
      <strong data-state={evidence === 'confirmed' ? 'confirmed' : status}>
        {status === 'completed' ? evidenceLabels[evidence] : taskStatuses[status]}
      </strong>
      <small>{commit ? <code title={commit}>提交 {commit.slice(0, 7)}</code>
        : taskPhases[task.phase] + (status === 'completed' ? '' : ' · ' + evidenceLabels[evidence])}</small>
    </td>
    <td>{time(usage?.elapsed_ms ?? null)}</td>
    <td>{formatCount(total)}</td>
    <td>{formatCount(usage?.cached_input_tokens ?? undefined)}</td>
    <td>{formatCount(uncached)}</td>
    <td>{formatCount(usage?.output_tokens ?? undefined)}</td>
    <td>{formatCount(usage?.tool_failures)}</td>
    <td>{task.repair_rounds}</td>
  </tr>
}

export function DailyPanel({ heading }: { heading: ReactNode }) {
  const { data, loading, failed, refresh } = useTaskRead(readDaily, 0, '')
  const [query, setQuery] = useState('')
  const [state, setState] = useState('')
  const [selected, setSelected] = useState<string>()
  const [refreshIndex, setRefreshIndex] = useState(0)
  const items = data?.items ?? []
  const term = query.trim().replace(/^#/, '').toLowerCase()
  const rows = items.filter(t => (!state || (t.evidence === 'confirmed' ? 'confirmed' : t.status) === state)
    && (!term || t.request_id.includes(term) || t.commit_id?.includes(term) || t.summary?.toLowerCase().includes(term)))
  const delivered = items.filter(t => t.evidence === 'confirmed').length
  const task = rows.find(row => row.request_id === selected)
  function refreshAll() {
    refresh()
    setRefreshIndex(index => index + 1)
  }
  return <main className="swe" aria-label="代码评测">
    <div className="summary">
      {heading}
      <button type="button" className="outline" disabled={loading} onClick={refreshAll}>
        <RefreshCw size={14} />刷新任务
      </button>
    </div>
    <div className="row swe-meta">选择一条日常开发任务，查看它的用量和交付证据。</div>
    {failed && <div role="alert" className="notice">日常开发任务读取失败。{data && '下方保留上次读取的结果。'}</div>}
    {!data && !failed && <p className="swe-blank" role="status">正在读取日常开发任务…</p>}
    {data && <section className="panel swe-canvas swe-stages daily-tasks" aria-label="日常开发任务">
      <div className="daily-filters row">
        <h2>开发任务 <span className="counter">{rows.length} / {items.length}</span></h2>
        <span>共核验交付 {delivered} 项</span>
        <select className="outline" aria-label="筛选任务状态" value={state} onChange={e => setState(e.target.value)}>
          <option value="">全部状态</option>
          <option value="confirmed">已核验交付</option>
          {Object.entries(taskStatuses).map(([key, label]) =>
            <option value={key} key={key}>{label}</option>)}
        </select>
        <label className="search"><Search size={16} /><input type="search" aria-label="搜索日常开发任务"
          placeholder="任务摘要、请求编号或提交" value={query} onChange={e => setQuery(e.target.value)} /></label>
      </div>
      {rows.length > 0 ? <div className="swe-scroll"><table aria-label="日常开发验收与用量">
        <thead><tr>
          <th>任务与开始时间</th><th>任务状态与交付证据</th><th>耗时</th><th>总 Token</th>
          <th>缓存输入</th><th>非缓存输入</th><th>输出</th><th>工具失败</th><th>返修轮数</th>
        </tr></thead>
        <tbody>{rows.map(row => <TaskRow key={row.request_id} task={row}
          selected={row.request_id === selected} select={() => setSelected(row.request_id)} />)}</tbody>
      </table></div> : <p className="swe-blank" role="status">{items.length ? '没有符合筛选条件的任务' : '暂无可核实的日常开发任务'}</p>}
      <div className="swe-notes">
        <p>用量按现有日志统计，缓存输入已计入总 Token。缺失数据用「—」表示。返修轮数按任务记录统计。</p>
        {data.skipped > 0 && <p role="status">另有 {data.skipped} 份任务快照无法核实来源，未计入日常任务。</p>}
        {data.log_incomplete && <p role="status">监测日志不完整，部分用量可能缺失。</p>}
      </div>
    </section>}
    {task && <DailyDetail key={task.request_id + '/' + task.revision} task={task} refreshKey={String(refreshIndex)} />}
  </main>
}
