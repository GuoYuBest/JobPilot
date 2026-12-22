import { useState, type ReactNode } from 'react'
import { RefreshCw, Search } from 'lucide-react'
import { DailyDetail } from './DailyDetail'
import { DesktopDelivery } from './DesktopDelivery'
import { activityKey, desktopTaskStatuses, newestActivity, readDaily, type DailyActivity } from './daily-report'
import { evidenceLabels } from './evaluation'
import { stamp } from './EvaluationParts'
import { readRequestPin } from './request-link'
import { isTaskKey, taskStatuses } from './task-api'
import { useTaskRead } from './use-task-read'

// undefined 保留普通搜索，null 表示链接查询无匹配。
function readSearchRequest(query: string): string | null | undefined {
  let hash = query
  if (!/^#request(?:[=&]|$)/i.test(query)) {
    const isRootRelativeRequest = /^\/(?!\/)[^#]*#request(?:[=&]|$)/i.test(query)
    if (!isRootRelativeRequest && !/^(?:[a-z][a-z\d+.-]*:\/\/|https?:|\/\/)/i.test(query)) return undefined
    const url = URL.parse(query, isRootRelativeRequest ? window.location.origin : undefined)
    if (!url || url.origin !== window.location.origin || url.pathname !== window.location.pathname) return null
    hash = url.hash
  }
  const id = readRequestPin(hash)
  return isTaskKey(id) ? id : null
}

function taskLabel(task: DailyActivity) {
  const chars = Array.from(task.summary ?? '开发任务')
  const summary = chars.length > 56 ? chars.slice(0, 56).join('') + '…' : chars.join('')
  if (task.source === 'desktop') {
    if ('task_id' in task.record) {
      return [
        stamp(task.record.started_at), '桌面 Codex', desktopTaskStatuses[task.record.status],
        '#' + task.id.slice(0, 8), summary,
      ].join(' · ')
    }
    return [stamp(task.record.recorded_at), '桌面 Codex', task.id.slice(0, 8), summary].join(' · ')
  }
  return [
    task.started_at ? stamp(task.started_at) : '时间未记录',
    '工作台',
    task.record.status === 'completed' ? evidenceLabels[task.record.evidence] : taskStatuses[task.record.status],
    '#' + task.id.slice(0, 8),
    summary,
  ].join(' · ')
}

export function DailyPanel({ heading }: { heading: ReactNode }) {
  const { data, loading, failed, refresh } = useTaskRead(readDaily, 0, '')
  const [query, setQuery] = useState('')
  const [state, setState] = useState('')
  const [selected, setSelected] = useState<string>()
  const [refreshIndex, setRefreshIndex] = useState(0)
  const items = data?.activity ?? []
  const desktop = data?.desktop
  const search = query.trim()
  const request = readSearchRequest(search)
  const term = search.replace(/^#/, '').toLowerCase()
  const choices = items.filter(t => (!state || t.status === state)
    && (request === undefined
      ? !term || t.id.includes(term) || t.commit_id?.includes(term) || t.summary?.toLowerCase().includes(term)
      : t.source === 'workbench' && t.id === request))
  const task = choices.find(item => activityKey(item) === selected) ?? newestActivity(choices)
  const empty = items.length
    ? '没有符合筛选条件的任务' : '暂无可核实的日常开发任务'
  const selectedKey = task ? activityKey(task) : ''
  const legacy = data?.legacy_missing_dispatch ?? 0
  const otherSkipped = (data?.skipped ?? 0) - legacy
  const hasNotes = data && (data.skipped > 0 || data.log_incomplete || desktop?.unavailable || !!desktop?.skipped)
  function refreshAll() {
    if (task) setSelected(selectedKey)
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
        <select aria-label="选择开发任务" value={selectedKey} disabled={!task}
          aria-controls={task ? 'daily-selection' : undefined} title={task?.summary ?? (selectedKey || undefined)}
          onChange={e => setSelected(e.target.value)}>
          {!task && <option value="">{empty}</option>}
          {choices.map(item => <option key={activityKey(item)} value={activityKey(item)}>{taskLabel(item)}</option>)}
        </select>
      </div>
      <div className="daily-filters row">
        <select className="outline" aria-label="筛选任务状态" value={state} onChange={e => setState(e.target.value)}>
          <option value="">全部状态</option>
          <option value="confirmed">工作台已核验交付</option>
          <option value="desktop-delivered">桌面交付已登记</option>
          <option value="desktop-started">桌面已建档，未记录结束</option>
          {Object.entries(taskStatuses).map(([key, label]) =>
            <option value={key} key={key}>{label}</option>)}
        </select>
        <label className="search"><Search size={16} /><input type="search" aria-label="搜索日常开发任务"
          placeholder="任务摘要、任务编号、提交或监测链接" value={query} onChange={e => setQuery(e.target.value)} /></label>
      </div>
    </section>}
    {task && (task.source === 'workbench'
      ? <DailyDetail key={task.id + '/' + task.record.revision} task={task.record} refreshKey={String(refreshIndex)} />
      : <DesktopDelivery key={selectedKey} record={task.record} />)}
    {data && !task && <p className="panel swe-blank" role="status">{empty}</p>}
    {hasNotes && <div className="swe-notes daily-notes" role="status">
      {legacy > 0 && <span>另有 {legacy} 份旧版任务快照未记录调用历史，未计入日常任务。</span>}
      {otherSkipped > 0 && <span>另有 {otherSkipped} 份任务快照无法核实，未计入日常任务。</span>}
      {data.log_incomplete && <span>监测日志不完整，部分用量可能缺失。</span>}
      {desktop?.unavailable && <span>桌面开发记录暂不可读。</span>}
      {!!desktop?.skipped && <span>另有 {desktop.skipped} 条桌面开发记录无法核实来源。</span>}
    </div>}
  </main>
}
