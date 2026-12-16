import { Activity, useEffect, useRef, useState } from 'react'
import {
  CalendarDays,
  CircleHelp,
  Download,
  FileClock,
  Menu,
  Moon,
  Pause,
  Play,
  Radio,
  RefreshCw,
  Sun,
  X,
} from 'lucide-react'
import { History } from './History'
import { Workbench } from './Workbench'
import { CopyId, Details, Metrics, RequestOverview, StatePill } from './Details'
import FlowPanel from './FlowPanel'
import { LogPanel, allLogs, type LogFilter } from './LogPanel'
import { entryName, exportLog } from './labels'
import { readRequestPin, requestHash, selectTrace } from './request-link'
import { revealFromLog, type GroupModes } from './tool-groups'
import type { Trace } from './trace'
import { useEvents } from './use-events'
import mark from '../mark.svg'

function RequestView({ trace }: { trace: Trace }) {
  const [active, select] = useState<string>()
  const [modes, setModes] = useState<GroupModes>({})
  const [filters, setFilters] = useState(allLogs)
  const [expanded, setExpanded] = useState(false)
  const selected =
    trace.steps.find((s) => s.id === active) ??
    trace.steps.find((s) => s.kind === 'agent' && s.state === 'running') ??
    trace.steps.find((s) => s.calledAt) ??
    trace.steps.find((s) => s.kind === 'agent') ??
    trace.steps.find((s) => s.kind === 'intent') ??
    trace.steps[0]
  function showLogs(filter: LogFilter) {
    setFilters(filter)
    const logs = document.getElementById('events')
    if (logs && logs.getBoundingClientRect().top > window.innerHeight - 160) {
      logs.scrollIntoView({ block: 'nearest' })
    }
  }
  useEffect(() => {
    const escape = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setExpanded(false)
    }
    window.addEventListener('keydown', escape)
    return () => window.removeEventListener('keydown', escape)
  }, [])
  return (
    <>
      <div className="summary">
        <div className="row">
          <h1>请求详情</h1>
          <CopyId id={trace.id} />
          <StatePill trace={trace} />
          {trace.entry && <span className="counter secondary">{entryName(trace.entry)}</span>}
        </div>
        <div className="row">
          <time title={trace.startedAt}>
            <CalendarDays size={15} />
            {trace.startedAt.slice(0, 19).replace('T', ' ')}
          </time>
          <button
            className="outline"
            onClick={() => exportLog(trace)}
            aria-label="导出日志"
            title="导出当前请求的脱敏日志"
          >
            <Download size={15} />
            <span>导出日志</span>
          </button>
        </div>
      </div>
      <RequestOverview trace={trace} />
      <Metrics trace={trace} onErrors={() => showLogs({ level: 'errors', query: '' })} />
      <div className="workspace">
        <FlowPanel
          trace={trace}
          selected={selected}
          select={select}
          modes={modes}
          change={(id, mode) => setModes((current) => ({ ...current, [id]: mode }))}
        />
        <Details trace={trace} step={selected} seeLogs={() => showLogs({ ...allLogs, scope: selected.id })} />
      </div>
      <LogPanel
        trace={trace}
        filters={filters}
        setFilters={setFilters}
        select={(step) => {
          select(step.id)
          setModes((current) => revealFromLog(current, step))
        }}
        expanded={expanded}
        setExpanded={setExpanded}
      />
    </>
  )
}

const connectionLabels = {
  connected: '实时连接',
  connecting: '连接中',
  paused: '已暂停',
  retrying: '连接中断',
}
const emptyLabels = {
  connected: '暂无开发请求',
  connecting: '正在连接本地日志',
  paused: '已暂停接收',
  retrying: '正在等待重连',
}
export function Monitor() {
  const { traces, connection, paused, setPaused, reconnect, data } = useEvents()
  const [pinned, setPinned] = useState(() => readRequestPin(window.location.hash))
  const [drawer, setDrawer] = useState(false)
  const [planning, setPlanning] = useState(false)
  const [dark, setDark] = useState(() => localStorage.getItem('monitor-theme') === 'dark')
  const help = useRef<HTMLDialogElement>(null)
  const trace = selectTrace(traces, pinned)
  function selectRequest(id?: string) {
    const url = new URL(window.location.href)
    url.hash = requestHash(id)
    window.history.replaceState(window.history.state, '', url)
    setPinned(id)
    setPlanning(false)
    setDrawer(false)
  }
  useEffect(() => {
    const syncHash = () => {
      setPinned(readRequestPin(window.location.hash))
      setPlanning(false)
      setDrawer(false)
    }
    window.addEventListener('hashchange', syncHash)
    return () => window.removeEventListener('hashchange', syncHash)
  }, [])
  const unavailable = data.source === 'unavailable'
  const retry = connection === 'retrying'
  const action = retry ? '重新连接' : paused ? '继续接收' : '暂停接收'
  const theme = dark ? '切换浅色' : '切换深色'
  const waiting = planning && (connection === 'connecting' || paused)
  const notice = (waiting || retry || unavailable || data.skipped > 0 || data.truncated) && (
    <div className="notice" role="status">
      {waiting &&
        (paused ? '已暂停接收，进度保留在上次读取时。' : '正在读取日志快照，关联进度可能尚未更新。')}
      {retry && '实时连接已断开，显示上次读取的记录。'}
      {unavailable && '开发日志读取失败，请检查本机日志目录和读权限。'}
      {data.truncated && '仅显示最近的事件，部分请求记录可能不完整。'}
      {!!data.skipped && `已跳过 ${data.skipped} 条不符合格式的记录。`}
    </div>
  )
  useEffect(() => {
    const escape = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setDrawer(false)
    }
    window.addEventListener('keydown', escape)
    return () => window.removeEventListener('keydown', escape)
  }, [])
  return (
    <div className={'app' + (dark ? ' dark' : '') + (drawer ? ' drawer' : '')}>
      <header>
        {!planning && (
          <button className="icon-button mobile" aria-label="请求历史" onClick={() => setDrawer(true)}>
            <Menu />
          </button>
        )}
        <img width="34" height="34" src={mark} alt="" />
        <b>JobPilot</b>
        <span className="divider" />
        <nav className="switch views" aria-label="工作台视图">
          <button aria-pressed={!planning} onClick={() => setPlanning(false)}>
            Agent 监测台
          </button>
          <button aria-pressed={planning} onClick={() => setPlanning(true)}>
            开发工作台
          </button>
        </nav>
        <div className={'connection ' + connection} aria-live="polite">
          <i />
          {connectionLabels[connection]}
        </div>
        <button
          className="outline"
          onClick={() => (retry ? reconnect() : setPaused(!paused))}
          title={action}
          aria-label={action}
        >
          {retry ? <RefreshCw size={15} /> : paused ? <Play size={14} /> : <Pause size={14} />}{' '}
          <span>{action}</span>
        </button>
        <span className="divider secondary" />
        <button
          className="icon-button secondary"
          aria-label="使用说明"
          title="使用说明"
          onClick={() => help.current?.showModal()}
        >
          <CircleHelp />
        </button>
        <button
          className="icon-button"
          title={theme}
          aria-label={theme}
          onClick={() => {
            localStorage.setItem('monitor-theme', dark ? 'light' : 'dark')
            setDark(!dark)
          }}
        >
          {dark ? <Sun /> : <Moon />}
        </button>
      </header>
      <Activity mode={planning ? 'visible' : 'hidden'}>
        <Workbench traces={traces} notice={notice} openRequest={selectRequest} />
      </Activity>
      <Activity mode={planning ? 'hidden' : 'visible'}>
        {drawer && <button className="backdrop" aria-label="收起请求历史" onClick={() => setDrawer(false)} />}
        <History
          traces={traces}
          count={data.events.length}
          current={trace?.id}
          pinned={pinned !== undefined}
          select={selectRequest}
          close={() => setDrawer(false)}
        />
        <main key={trace?.id}>
          {notice}
          {trace ? (
            <RequestView trace={trace} />
          ) : pinned === null || (pinned !== undefined && connection === 'connected' && !unavailable) ? (
            <div className="empty" role="status">
              <FileClock size={36} />
              <h2>{pinned === null ? '请求链接无效' : '当前日志窗口内未找到此请求'}</h2>
              <p>{pinned === null ? '请检查链接中的请求编号。' : '请核对完整编号，或等待新的日志事件。'}</p>
              <button className="outline" onClick={() => selectRequest()}>
                <Radio size={15} />
                返回最新请求
              </button>
            </div>
          ) : (
            <div className="empty">
              <FileClock size={36} />
              <h2>{unavailable ? '无法读取开发日志' : emptyLabels[connection]}</h2>
              <p>页面只展示经 JobPilot 开发入口处理的请求，包含从 Codex 对话转入的开发需求。</p>
              <button className="outline" onClick={reconnect}>
                <RefreshCw size={15} />
                重新连接
              </button>
            </div>
          )}
        </main>
      </Activity>
      <dialog ref={help} aria-label="使用说明">
        <div className="panel-bar">
          <h2>监测台使用说明</h2>
          <button className="icon-button" aria-label="关闭说明" onClick={() => help.current?.close()}>
            <X />
          </button>
        </div>
        <article>
          <h3>准备开发任务</h3>
          <p>
            在开发工作台查看关键步骤，点“定位步骤”补充缺失内容或核对关联请求。记录验证依据后仍需人工核实。
            确认需求后编辑任务和前置依赖。材料需手动交给项目对话，执行须另行授权。
            工作台只在当前页面保留草稿。凭回执中的完整请求编号查看监测记录。
          </p>
          <h3>查看一次开发请求</h3>
          <p>
            默认跟随最新请求。点击历史记录可固定查看，点击历史栏的天线图标恢复跟随。暂停接收只影响当前页面。
            可按脱敏摘要、角色、工具名、编号或来源搜索。摘要由固定词表生成，可能遗漏条件。仅开始处理的角色计入实际调用，创建或复用实例只表示准备就绪。
          </p>
          <h3>定位工具失败</h3>
          <p>
            每个阶段的工具默认收起，展开可预览最多 5 次调用，再点“全部展开”可查看该阶段的所有调用。
            点选节点可查看详情和相关日志，点击日志行可展开字段并定位节点。
          </p>
          <p>
            点击“错误日志”可按具体操作或失败原因搜索。只显示能识别的工具和操作，组合命令中的某一项失败时，无法仅凭顺序确定是哪一项。
            旧日志缺少原因时显示“原因未记录”。单次工具失败后，请求仍可能完成。
          </p>
          <h3>数据范围</h3>
          <p>
            本机只读，最多展示最近 4000 条开发日志。时间沿用日志时区。请求连续 5
            分钟没有新事件且缺少结束记录时标记为未确认。缺失的耗时和用量以 — 表示。
          </p>
          <p>
            导出仅包含当前请求在窗口内的脱敏事件，不含需求原话、命令或模型原文。请求完成不代表代码已经通过验收。
          </p>
        </article>
      </dialog>
    </div>
  )
}
