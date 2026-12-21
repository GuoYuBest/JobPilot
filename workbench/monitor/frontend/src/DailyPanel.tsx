import { useState, type ReactNode } from 'react'
import { RefreshCw, Search } from 'lucide-react'
import { DailyDetail } from './DailyDetail'
import { readDaily, type DailyTask } from './daily-report'
import { evidenceLabels } from './evaluation'
import { stamp } from './EvaluationParts'
import { taskStatuses } from './task-api'
import { useTaskRead } from './use-task-read'

function taskLabel(task: DailyTask) {
  const chars = Array.from(task.summary ?? '开发任务')
  return [
    task.usage ? stamp(task.usage.started) : '时间未记录',
    task.status === 'completed' ? evidenceLabels[task.evidence] : taskStatuses[task.status],
    '#' + task.request_id.slice(0, 8),
    chars.length > 56 ? chars.slice(0, 56).join('') + '…' : chars.join(''),
  ].join(' · ')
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
  const task = rows.find(row => row.request_id === selected) ?? rows[0]
  const empty = items.length ? '没有符合筛选条件的任务' : '暂无可核实的日常开发任务'
  function refreshAll() {
    if (task) setSelected(task.request_id)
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
    {failed && <div role="alert" className="notice">日常开发任务读取失败。{data && '下方保留上次读取的结果。'}</div>}
    {!data && !failed && <p className="swe-blank" role="status">正在读取日常开发任务…</p>}
    {data && <section className="swe-toolbar daily-toolbar" aria-label="日常开发任务">
      <div className="swe-picker">
        <h2>开发任务</h2>
        <select aria-label="选择开发任务" value={task?.request_id ?? ''} disabled={!task}
          aria-controls={task ? 'daily-selection' : undefined} title={task?.summary ?? task?.request_id}
          onChange={e => setSelected(e.target.value)}>
          {!task && <option value="">{empty}</option>}
          {rows.map(row => <option key={row.request_id} value={row.request_id}>{taskLabel(row)}</option>)}
        </select>
      </div>
      <div className="daily-filters row">
        <select className="outline" aria-label="筛选任务状态" value={state} onChange={e => setState(e.target.value)}>
          <option value="">全部状态</option>
          <option value="confirmed">已核验交付</option>
          {Object.entries(taskStatuses).map(([key, label]) =>
            <option value={key} key={key}>{label}</option>)}
        </select>
        <label className="search"><Search size={16} /><input type="search" aria-label="搜索日常开发任务"
          placeholder="任务摘要、请求编号或提交" value={query} onChange={e => setQuery(e.target.value)} /></label>
      </div>
    </section>}
    {task && <DailyDetail key={task.request_id + '/' + task.revision} task={task} refreshKey={String(refreshIndex)} />}
    {data && !task && <p className="panel swe-blank" role="status">{empty}</p>}
    {data && (data.skipped > 0 || data.log_incomplete) && <div className="swe-notes daily-notes" role="status">
      {data.skipped > 0 && <span>另有 {data.skipped} 份任务快照无法核实来源，未计入日常任务。</span>}
      {data.log_incomplete && <span>监测日志不完整，部分用量可能缺失。</span>}
    </div>}
  </main>
}
