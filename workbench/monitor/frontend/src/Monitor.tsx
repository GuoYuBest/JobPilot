import { lazy, Suspense, useEffect, useRef, useState, type ReactNode } from 'react'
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
import { ModelBadge } from './ModelBadge'
import { currentPage, MainNavigation, PlannedPanel, SectionNavigation, SettingsLink } from './Navigation'
import { showPlan, usePlanDetails } from './PlanDetails'
import { RoleManagement } from './RoleManagement'
import { executionFlow, persistedTrace } from './execution-flow'
import { CopyId, Details, Metrics, Quality, RequestOverview, StatePill } from './Details'
import FlowPanel from './FlowPanel'
import { DockPanel, DockReset, DockWorkspace } from './MonitorDock'
import { buildPilotRequestEdges } from './PilotRequestFlow'
import { PilotRoleDetails } from './PilotRoleDetails'
import WorkflowEdgeDetails, { type WorkflowEdgeSelection } from './WorkflowEdgeDetails'
import { workflowOverviewEdges } from './WorkflowOverview'
import type { PilotProgress } from './pilot-progress'
import { LogPanel, allLogs, type LogFilter } from './LogPanel'
import { entryName, exportLog } from './labels'
import { mergeHistory, readRequestPin, requestHash, selectTrace } from './request-link'
import { readTaskHistory, readTaskIds, type TaskView } from './task-api'
import { TaskPanel, useTaskSnapshot } from './TaskPanel'
import { TodoList } from './TodoList'
import { revealFromLog, type GroupModes } from './tool-groups'
import { emptyTrace, type Step, type Trace } from './trace'
import { useEvents } from './use-events'
import { useTaskRead } from './use-task-read'
import type { Workflow } from './workflow'
import './monitor-request-grid.css'
import mark from '../mark.svg'

const RagEffects = lazy(() => import('./RagEffects').catch(() => ({
  default: () => <main role="alert">RAG 效果页面加载失败，请刷新浏览器。</main>,
})))
const KnowledgePanel = lazy(() => import('./KnowledgePanel').catch(() => ({
  default: () => <main role="alert">知识页面加载失败，请刷新浏览器。</main>,
})))
const ErrorCases = lazy(() => import('./ErrorCases').catch(() => ({
  default: () => <main role="alert">错误案例库加载失败，请刷新浏览器。</main>,
})))
const TrainingSamples = lazy(() => import('./TrainingSamples').catch(() => ({
  default: () => <main role="alert">训练样本页面加载失败，请刷新浏览器。</main>,
})))
const ModelSettings = lazy(() => import('./ModelSettings').catch(() => ({
  default: () => <main role="alert">系统设置加载失败，请刷新浏览器。</main>,
})))
const AssistPanel = lazy(() => import('./AssistPanel').catch(() => ({
  default: () => <main className="assist" role="alert">辅助任务页面加载失败，请刷新浏览器。</main>,
})))
const EvaluationPanel = lazy(() => import('./EvaluationPanel').catch(() => ({
  default: () => <main className="evaluation" role="alert">评测页面加载失败，请刷新浏览器。</main>,
})))
const QuestionBank = lazy(() => import('./QuestionBank').catch(() => ({
  default: () => <main className="question-bank" role="alert">题库页面加载失败，请刷新浏览器。</main>,
})))
const QuizResults = lazy(() => import('./QuizResults').catch(() => ({
  default: () => <main className="quiz-results" role="alert">答题评测页面加载失败，请刷新浏览器。</main>,
})))
const SwePanel = lazy(() => import('./SwePanel').catch(() => ({
  default: () => <main role="alert">代码评测页面加载失败，请刷新浏览器。</main>,
})))
const GemmaPanel = lazy(() => import('./GemmaPanel').catch(() => ({
  default: () => <main role="alert">Gemma 评测页面加载失败，请刷新浏览器。</main>,
})))

type RequestProps = {
  trace?: Trace; traces: Trace[]; workflow?: Workflow | null; hasTask: boolean
}

function RequestContent({ id, connection, hidden, pin, indexNotice, header, ...props }: RequestProps & {
  id: string; connection: string; hidden: boolean; pin: () => void; indexNotice?: string; header: ReactNode
}) {
  const { trace, hasTask, workflow } = props
  const snapshot = useTaskSnapshot(id, connection, hidden || !hasTask, trace, workflow)
  const task = hasTask && snapshot.data?.request_id === id ? snapshot.data : undefined
  const knownTrace = trace ?? (task?.dispatch_runs.some(run => run.agent_call_id) ? emptyTrace(id) : undefined)
  const connected = connection === 'connected' && (!hasTask || (!!task && !snapshot.failed))
  const flowTrace = hasTask && (!task || snapshot.failed) && knownTrace
    ? persistedTrace(knownTrace) : knownTrace
  let readNotice = indexNotice
  if (hasTask) {
    readNotice = snapshot.failed ? '任务读取失败，当前内容可能不完整。'
      : !task && snapshot.loading ? '正在读取原任务…' : undefined
  }
  const plan = usePlanDetails({
    task, workflow, readNotice, idleSince: trace?.idleSince,
    live: connected && task?.recent_call === undefined && (trace?.state === 'running' || !!trace?.idleSince),
  })
  const taskPanel = hasTask && <TaskPanel id={id} connection={connection} trace={trace} pin={pin} snapshot={snapshot}>
      {!flowTrace && plan}
    </TaskPanel>
  return flowTrace ? <RequestView {...props}
      trace={task?.summary ? { ...flowTrace, originalSummary: task.summary } : flowTrace}
      pin={pin} task={snapshot.failed ? undefined : task} connected={connected} header={header} taskPanel={taskPanel}>
      {plan}
    </RequestView> : <>
      {header}
      {taskPanel}
      <div className="notice">当前日志窗口没有此任务的事件，仅显示已保存的任务资料。</div>
  </>
}

type DetailTab = 'node' | 'request' | 'receipt'
type PlanSection = Parameters<typeof showPlan>[0]
type PilotStage = PilotProgress['current']['key']

function RequestView({ trace, traces, workflow, task, connected, pin, header, taskPanel, children }: RequestProps & {
  trace: Trace; task?: TaskView; connected: boolean; pin: () => void; header: ReactNode; taskPanel: ReactNode; children: ReactNode
}) {
  const [active, select] = useState<string>()
  const [modes, setModes] = useState<GroupModes>({})
  const [filters, setFilters] = useState(allLogs)
  const [expanded, setExpanded] = useState(false)
  const [tab, setTab] = useState<DetailTab>(task?.requires_execution_authorization ? 'request' : 'node')
  const [planLink, setPlanLink] = useState<{ id: PlanSection }>()
  const [pilotStage, setPilotStage] = useState<PilotStage>()
  const [edgeSelection, setEdgeSelection] = useState<WorkflowEdgeSelection>()
  const nodeTab = useRef<HTMLButtonElement>(null)
  const flow = executionFlow(trace, workflow, task, connected)
  const view = { ...(task?.recent_call === undefined ? trace : persistedTrace(trace, task)), steps: flow.steps }
  const hasEvents = trace.events.length > 0
  const selected = flow.steps.find(s => s.id === active)
    ?? flow.current
    ?? flow.stages.find(s => s.calledAt || s.agentCallId)
    ?? flow.steps[0]
  const pilot = view.pilot
  const pilotEdges = pilot ? buildPilotRequestEdges(pilot) : []
  const edgeDetail = edgeSelection && (edgeSelection.view === 'overview' ? workflowOverviewEdges : pilotEdges)
    .find(edge => edge.id === edgeSelection.id)
  const lostEdge = !!edgeSelection && !edgeDetail
  const shownStage = pilotStage ?? pilot?.current.key
  const pilotDetail = pilot && shownStage && (pilotStage || !active)
  const failure = trace.events.find(e => [
    'agent.plan.failed', 'request.tracking.failed', 'request.failed', 'request.blocked',
    'request.repair.blocked', 'router.failed',
  ].includes(e.event))
  function showLogs(filter: LogFilter) {
    setFilters(filter)
    const logs = document.getElementById('events')
    if (logs && logs.getBoundingClientRect().top > window.innerHeight - 160) {
      logs.scrollIntoView({ block: 'nearest' })
    }
  }
  function showStep(step: Step) {
    select(step.id)
    setPilotStage(undefined)
    setEdgeSelection(undefined)
    setTab('node')
    setModes((current) => revealFromLog(current, step))
  }
  function selectStage(stage: PilotStage) {
    setPilotStage(stage)
    setEdgeSelection(undefined)
    setTab('node')
    setFilters({ ...allLogs, query: `pilot.${stage}.` })
  }
  function selectEdge(selection?: WorkflowEdgeSelection) {
    setEdgeSelection(selection)
    if (selection) setTab('node')
  }
  function openPlan(id: PlanSection) {
    setTab(id === 'plan-document' ? 'request' : 'receipt')
    setPlanLink({ id })
  }
  useEffect(() => {
    if (planLink) showPlan(planLink.id)
  }, [planLink])
  useEffect(() => {
    if (lostEdge) setEdgeSelection(undefined)
  }, [lostEdge])
  useEffect(() => {
    const escape = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setExpanded(false)
    }
    window.addEventListener('keydown', escape)
    return () => window.removeEventListener('keydown', escape)
  }, [])
  return (
    <>
      <div className="dock-request-top">
      <div className="dock-summary-line">
        {header}
        {hasEvents && <Metrics trace={trace} onErrors={() => showLogs({ level: 'errors', query: '' })} />}
        <DockReset />
      </div>
      {taskPanel}
      {hasEvents ? <RequestOverview trace={trace} /> :
        <div className="notice">当前日志窗口没有此任务的事件，流程仅展示已保存的调用和计划。</div>}
      {failure && <div className="notice" role="status">{failure.message}</div>}
      {workflow === null && <div className="notice" role="status">流程数据无效，当前仅显示可核对的记录。</div>}
      {hasEvents && <Quality key={trace.id} trace={trace} traces={traces} />}
      </div>
      <div className="dock-request-panels">
      <DockPanel panel="flow">
        <FlowPanel
          flow={flow}
          trace={view}
          selected={selected}
          select={(id) => {
            select(id)
            setPilotStage(undefined)
            setEdgeSelection(undefined)
            setTab('node')
          }}
          showPilotLogs={selectStage}
          pilotEdges={pilotEdges}
          edgeSelection={edgeDetail ? edgeSelection : undefined}
          selectEdge={selectEdge}
          modes={modes}
          change={(id, mode) => setModes((current) => ({ ...current, [id]: mode }))}
        />
      </DockPanel>
      <DockPanel panel="detail">
        <section className="panel dock-detail">
          <div className="panel-bar dock-detail-bar">
            <h2>详情</h2>
          </div>
          <div className="switch dock-detail-tabs" role="group" aria-label="详情视图">
            <button type="button" ref={nodeTab} aria-pressed={tab === 'node'} onClick={() => setTab('node')}>节点</button>
            <button type="button" aria-pressed={tab === 'request'} onClick={() => setTab('request')}>请求与需求</button>
            <button type="button" title="子任务与回执" aria-pressed={tab === 'receipt'} onClick={() => setTab('receipt')}>回执</button>
          </div>
          {tab === 'node' && (edgeDetail
            ? <WorkflowEdgeDetails detail={{ ...edgeDetail, example: edgeSelection?.view === 'overview' }}
                onClose={() => {
                  setEdgeSelection(undefined)
                  nodeTab.current?.focus({ preventScroll: true })
                }} />
            : pilotDetail
            ? <PilotRoleDetails progress={pilot} stage={shownStage}
                seeLogs={() => showLogs({ ...allLogs, query: `pilot.${shownStage}.` })} />
            : selected
              ? <Details workflow={workflow} task={task} trace={view} step={selected} select={showStep}
                  openPlan={openPlan} seeLogs={() => showLogs({ ...allLogs, scope: selected.id })} />
              : <p className="notice">当前请求尚无节点详情。</p>)}
          <section className="plan-details dock-plan" aria-label={task ? '任务明细' : '计划摘要'}
            data-tab={tab} hidden={tab === 'node'} onFocus={pin} onPointerDown={pin}>
            {children}
          </section>
        </section>
      </DockPanel>
      <DockPanel panel="logs">
        {hasEvents ? <LogPanel
        trace={view}
        filters={filters}
        setFilters={setFilters}
        select={showStep}
        expanded={expanded}
        setExpanded={setExpanded}
        /> : <section className="panel logs"><div className="panel-bar"><h2>事件日志</h2></div>
          <p className="notice">当前窗口没有此请求的事件。</p></section>}
      </DockPanel>
      </div>
    </>
  )
}

const connectionLabels = {
  connected: '实时连接',
  connecting: '连接中',
  paused: '已暂停接收事件',
  retrying: '连接中断',
}
const emptyLabels = {
  connected: '暂无开发请求',
  connecting: '正在连接本地日志',
  paused: '已暂停接收',
  retrying: '正在等待重连',
}

function readTheme() {
  try {
    return localStorage.getItem('monitor-theme') === 'dark'
  } catch {
    return false
  }
}

export function Monitor() {
  const [page, setPage] = useState(currentPage)
  const { view } = page
  const knowledge = view === 'knowledge' || view === 'rag'
  const onDemand = knowledge ? '知识按需读取' : view === 'cases' ? '案例按需刷新'
    : view === 'rag-effects' || page.href === '#swe-daily' ? '统计按需刷新' : ''
  const { traces, unassignedEvents, connection, paused, setPaused, reconnect, data } = useEvents(!!onDemand)
  const monitoring = view === 'monitor'
  const panel = monitoring ? '' : view === 'todos' ? ' show-todos' : ' show-page'
  const [pinned, setPinned] = useState(() => readRequestPin(monitoring ? window.location.hash : ''))
  const monitorHref = requestHash(pinned ?? undefined) || '#'
  const [drawer, setDrawer] = useState(false)
  const [dark, setDark] = useState(readTheme)
  const [modelVersion, setModelVersion] = useState('')
  const help = useRef<HTMLDialogElement>(null)
  const unassigned = useRef<HTMLDialogElement>(null)
  const [showUnassigned, setShowUnassigned] = useState(false)
  const [unassignedFilters, setUnassignedFilters] = useState(allLogs)
  useEffect(() => {
    if (showUnassigned) unassigned.current?.showModal()
  }, [showUnassigned])
  const recentPause = traces[0]?.status === 'waiting_confirmation' ? traces[0].id : ''
  const refreshKey = [connection, traces.length, recentPause, data.workflows.size].join(':')
  const index = useTaskRead(readTaskIds, 15000, refreshKey, !monitoring)
  const summaries = useTaskRead(readTaskHistory, 15000, refreshKey, !monitoring)
  const taskIds = new Set([...(index.data ?? []), ...(summaries.data?.states?.keys() ?? [])])
  const history = mergeHistory(traces, taskIds, summaries.data?.summaries)
  const current = selectTrace(history, pinned)
  const trace = current && 'events' in current ? current : undefined
  const hasTask = current && taskIds.has(current.id)
  const workflow = trace ? data.workflows.get(trace.id) : undefined
  function selectRequest(id?: string) {
    const url = new URL(window.location.href)
    url.hash = requestHash(id)
    window.history.replaceState(window.history.state, '', url)
    setPinned(id)
    setDrawer(false)
  }
  useEffect(() => {
    const syncHash = () => {
      const next = currentPage()
      setPage(next)
      if (next.view === 'monitor') setPinned(readRequestPin(window.location.hash))
      setDrawer(false)
    }
    window.addEventListener('hashchange', syncHash)
    return () => window.removeEventListener('hashchange', syncHash)
  }, [])
  const unavailable = data.source === 'unavailable'
  const retry = connection === 'retrying'
  const action = retry ? '重新连接' : paused ? '继续接收' : '暂停接收'
  const theme = dark ? '切换浅色' : '切换深色'
  const waiting = paused || (trace && connection === 'connecting')
  const partial = data.truncated && trace && !trace.events.some(row => row.event === 'request.started')
  const notice = (waiting || retry || unavailable || data.skipped > 0 || partial) && (
    <div className="notice" role="status">
      {waiting &&
        (paused
          ? '已暂停接收日志事件。任务执行不受影响，任务面板仍会刷新。'
          : '正在读取日志快照，进度可能尚未更新。')}
      {retry && '实时连接已断开，显示上次读取的记录。'}
      {unavailable && '开发日志读取失败，请检查本机日志目录和读权限。'}
      {partial && '当前窗口缺少本次请求的开始事件，较早的步骤和用量可能不完整。'}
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
  const requestNotices = <>
    {notice}
    {summaries.failed && <div className="notice" role="status">
      暂时无法更新历史摘要，已保存的任务仍可单独查看。
    </div>}
    {index.failed && (
      <div className="notice row" role="alert">
        任务列表读取失败，当前历史可能不完整。
        <button className="link" disabled={index.loading} onClick={index.refresh}>重新读取列表</button>
      </div>
    )}
  </>
  const requestHeader = current && <div className="dock-request-heading">
    {requestNotices}
    <div className="summary">
      <div className="row">
        <h1 title={current.originalSummary}>{current.originalSummary ?? '请求详情'}</h1>
        <CopyId id={current.id} />
        {trace && !hasTask && <StatePill trace={trace} />}
        {trace?.entry && <span className="counter secondary">{entryName(trace.entry)}</span>}
      </div>
      {trace && (
        <div className="row">
          <time title={trace.startedAt}>
            <CalendarDays size={15} />
            {trace.startedAt.slice(0, 19).replace('T', ' ')}
          </time>
          <button className="outline" onClick={() => exportLog(trace)}
            aria-label="导出日志" title="导出当前请求的脱敏日志">
            <Download size={15} />
            <span>导出日志</span>
          </button>
        </div>
      )}
    </div>
  </div>
  return (
    <div className={'app' + (dark ? ' dark' : '') + (drawer ? ' drawer' : '') + panel}>
      <header>
        <button className="icon-button mobile" aria-label="请求历史" onClick={() => setDrawer(true)}>
          <Menu />
        </button>
        <img width="34" height="34" src={mark} alt="" />
        <b>JobPilot</b>
        <span className="divider" />
        <MainNavigation page={page} monitorHref={monitorHref} />
        {onDemand ? <div className="model-badge unknown"><FileClock size={16} />
          {onDemand}
        </div> : <>
          <ModelBadge key={modelVersion} trace={monitoring ? trace : traces[0]} latest={!monitoring} connection={connection} />
          <div className={'connection ' + connection} aria-live="polite" title="监测台与日志服务的连接状态">
            <i />
            {connectionLabels[connection]}
          </div>
          <button
            className="outline"
            onClick={() => (retry ? reconnect() : setPaused(!paused))}
            title={action + '日志事件，不改变任务执行状态'}
            aria-label={action}
          >
            {retry ? <RefreshCw size={15} /> : paused ? <Play size={14} /> : <Pause size={14} />}{' '}
            <span>{action}</span>
          </button>
        </>}
        <span className="divider secondary" />
        <SettingsLink page={page} />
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
            try {
              localStorage.setItem('monitor-theme', dark ? 'light' : 'dark')
            } catch {
              // 浏览器禁用存储时，主题仅在本页生效。
            }
            setDark(!dark)
          }}
        >
          {dark ? <Sun /> : <Moon />}
        </button>
      </header>
      <SectionNavigation page={page} monitorHref={monitorHref} />
      {view === 'planned' && <PlannedPanel page={page} monitorHref={monitorHref} />}
      {view === 'todos' && <TodoList />}
      {view === 'roles' && <RoleManagement />}
      {knowledge && (
        <Suspense fallback={<main role="status">正在加载{page.label}…</main>}>
          <KnowledgePanel key={view} search={view === 'rag'} />
        </Suspense>
      )}
      {view === 'cases' && (
        <Suspense fallback={<main role="status">正在加载错误案例库…</main>}>
          <ErrorCases />
        </Suspense>
      )}
      {view === 'datasets' && (
        <Suspense fallback={<main role="status">正在加载训练样本…</main>}>
          <TrainingSamples />
        </Suspense>
      )}
      {view === 'settings' && (
        <Suspense fallback={<main className="model-settings" role="status">正在加载系统设置…</main>}>
          <ModelSettings onSaved={setModelVersion} />
        </Suspense>
      )}
      {view === 'assist' && (
        <Suspense fallback={<main className="assist" role="status">正在加载辅助任务…</main>}>
          <AssistPanel />
        </Suspense>
      )}
      {(view === 'overview' || view === 'experiments' || view === 'compare') && (
        <Suspense fallback={<main className="evaluation" role="status">正在加载评测页面…</main>}>
          <EvaluationPanel view={view} />
        </Suspense>
      )}
      {view === 'questions' && (
        <Suspense fallback={<main className="question-bank" role="status">正在加载题库…</main>}>
          <QuestionBank />
        </Suspense>
      )}
      {view === 'quiz' && (
        <Suspense fallback={<main className="quiz-results" role="status">正在加载答题评测…</main>}>
          <QuizResults />
        </Suspense>
      )}
      {view === 'swe' && (
        <Suspense fallback={<main role="status">正在加载代码评测…</main>}>
          <SwePanel daily={page.href === '#swe-daily'} />
        </Suspense>
      )}
      {view === 'gemma' && (
        <Suspense fallback={<main role="status">正在加载 Gemma 评测…</main>}>
          <GemmaPanel />
        </Suspense>
      )}
      {view === 'rag-effects' && (
        <Suspense fallback={<main role="status">正在加载 RAG 效果…</main>}>
          <RagEffects />
        </Suspense>
      )}
      {drawer && <button className="backdrop" aria-label="收起请求历史" onClick={() => setDrawer(false)} />}
      <DockWorkspace enabled={monitoring && !!trace} hidden={!monitoring}>
      <DockPanel panel="history"><History
        traces={history}
        taskIds={summaries.data?.states || !summaries.data || summaries.failed ? taskIds : undefined}
        taskStates={summaries.failed ? undefined : summaries.data?.states}
        count={data.events.length}
        truncated={data.truncated}
        current={current?.id}
        pinned={pinned !== undefined}
        select={selectRequest}
        close={() => setDrawer(false)}
        unassignedCount={unassignedEvents.length}
        openUnassigned={() => setShowUnassigned(true)}
      /></DockPanel>
      <main className="request-main" key={current?.id}>
        {current ? (
          <>
            <RequestContent
              key={current.id} id={current.id} trace={trace} traces={traces} workflow={workflow}
              hasTask={!!hasTask} connection={connection} hidden={!monitoring} header={requestHeader}
              indexNotice={index.failed ? '任务列表读取失败，当前内容可能不完整。'
                : !index.data && index.loading ? '正在读取任务列表…' : undefined}
              pin={() => {
                if (pinned === undefined) selectRequest(current.id)
              }}
            />
          </>
        ) : pinned === null ||
          (pinned !== undefined && connection === 'connected' && !unavailable && index.data) ? (
          <>{requestNotices}<div className="empty" role="status">
            <FileClock size={36} />
            <h2>{pinned === null ? '请求链接无效' : '任务列表和当前日志窗口内未找到此请求'}</h2>
            <p>{pinned === null ? '请检查链接中的请求编号。' : '请核对完整编号，或等待新的日志事件。'}</p>
            <button className="outline" onClick={() => selectRequest()}>
              <Radio size={15} />
              返回最新请求
            </button>
          </div></>
        ) : (
          <>{requestNotices}<div className="empty">
            <FileClock size={36} />
            <h2>
              {index.loading
                ? '正在读取任务列表'
                : unavailable
                  ? '无法读取开发日志'
                  : index.failed
                    ? '无法核实任务列表'
                    : emptyLabels[connection]}
            </h2>
            <p>页面只展示经 JobPilot 开发入口处理的请求，包含从 Codex 对话转入的开发需求。</p>
            <button className="outline" onClick={reconnect}>
              <RefreshCw size={15} />
              重新连接
            </button>
          </div></>
        )}
      </main></DockWorkspace>
      <dialog className="unassigned-logs" ref={unassigned} aria-label="无编号事件"
        onClose={() => setShowUnassigned(false)}>
        {showUnassigned && <LogPanel events={unassignedEvents} filters={unassignedFilters}
          setFilters={setUnassignedFilters} close={() => unassigned.current?.close()} />}
      </dialog>
      <dialog ref={help} aria-label="使用说明">
        <div className="panel-bar">
          <h2>监测台使用说明</h2>
          <button className="icon-button" aria-label="关闭说明" onClick={() => help.current?.close()}>
            <X />
          </button>
        </div>
        <article>
          <h3>识别规划中的功能</h3>
          <p>二级导航中的时钟表示该页面还在规划中。打开后可以查看功能说明，不会启动任务、运行实验或修改设置。</p>
          <h3>查看质量评测</h3>
          <p>在「质量概览」按日期或开发版本对比请求。进入「评测题库」维护中文题目、标准答案和评分要点，也可以批量导入或导出。</p>
          <p>在「答题评测」选择题库后手动运行。本机模型只读取题面，LangSmith 在本地对照要点或标准答案评分。结果用于排查漏答，仍需人工核对语义和事实。</p>
          <p>在「评测实验」查看离线基准或 LangSmith 本地实验，打开「实验对比」核对场景变化。浏览和刷新只读取本机记录，不启动实验。</p>
          <h3>在工作台维护项目待办</h3>
          <p>
            在分类下新增子任务，或输入新分类。点击优先级或状态即可修改。未解决和解决中的任务按 P0 到 P2 排列，已解决的排在分类末尾。
            页面修改仅保存在本浏览器的当前端口，清除网站数据会丢失修改。清单不会触发开发或更改原任务。
          </p>
          <h3>在运行监测中跟踪执行流程</h3>
          <p>
            这里只显示经 JobPilot 开发入口处理的请求。当前执行的节点会发光。点选角色查看阶段依据，拖动卡片调整位置，按序号和箭头核对先后。
            在详情区切换「请求与需求」或「回执」，核对本次计划与进展。拖动面板标题栏可以换位，拖动分隔线可以调整尺寸。
            仅有日志时，未记录的环节保持未知。角色已回执不代表测试通过或完成交付。
          </p>
          <h3>查看一次开发请求</h3>
          <p>
            默认跟随最新请求。点击历史记录可固定查看，点击历史栏的天线图标恢复跟随。暂停接收只暂停日志事件，不暂停任务。
            可按原摘要、角色、工具名、编号或来源搜索。旧请求没有保存原摘要时显示日志摘要。
            仅开始处理的角色计入实际调用，创建或复用实例只表示准备就绪。
          </p>
          <h3>在原任务上答复</h3>
          <p>
            补充说明只保存答复。确认澄清后将只读规划，核对计划并勾选授权才能执行。
            取消任务会停止后续步骤，已执行的操作不会回滚。遇到连接中断，请先重新读取任务并核对人工操作时间线。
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
            本机最多展示最近 4000 条只读开发日志。时间沿用日志时区。请求连续 5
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
