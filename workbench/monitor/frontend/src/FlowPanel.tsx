import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import {
  Background,
  Handle,
  MarkerType,
  Panel,
  Position,
  ReactFlow,
  useReactFlow,
  useStore,
  useViewport,
  type Edge,
  type Node,
  type NodeProps,
  type NodeChange,
} from '@xyflow/react'
import {
  Activity,
  Bot,
  Check,
  ChevronDown,
  ChevronUp,
  CircleDashed,
  Clock,
  FileCheck2,
  ListTree,
  Maximize2,
  Minimize2,
  Minus,
  Plus,
  RotateCcw,
  Scan,
  Send,
  ShieldMinus,
  Sparkles,
  Terminal,
  Workflow,
  X,
} from 'lucide-react'
import { clockTime, duration, roleName, stepCaption, stepTitle, stateText, toolCaller } from './labels'
import {
  spaceColumns, stageColumns, stride, type ExecutionFlow, type FlowColumn, type FlowStep, type Positions,
} from './execution-flow'
import {
  groupTools,
  previewSize,
  visibleTools,
  type Display,
  type GroupModes,
  type ToolGroup,
} from './tool-groups'
import type { State, Step, Trace } from './trace'
import type { PilotProgress } from './pilot-progress'
import WorkflowOverview from './WorkflowOverview'

export function StatusIcon({ state, label }: { state: State; label?: string }) {
  const Icon = { success: Check, blocked: ShieldMinus, failed: X, unknown: CircleDashed, running: Activity }[
    state
  ]
  return (
    <span title={label ?? stateText[state]} className={'status-icon ' + state}>
      <Icon size={state === 'blocked' ? 16 : 12} strokeWidth={state === 'blocked' ? 2 : 3} />
    </span>
  )
}

export function StepIcon({ step }: { step: Pick<Step, 'kind'> }) {
  const Icon = { request: Send, intent: Sparkles, agent: Bot, tool: Terminal, result: FileCheck2 }[step.kind]
  return (
    <span className={'step-icon ' + step.kind}>
      <Icon size={19} />
    </span>
  )
}

type Props = { trace: Trace; selected: Step; select: (id: string) => void }
type StageNode = Node<{
  steps: { step: FlowStep; caption: string; active: boolean }[]
  order: number
  select: Props['select']
}, 'stage'>
type GroupProps = Props & { group: ToolGroup; compactTitle?: string; display: Display; change: (mode: Display) => void }
type GroupNode = Node<GroupProps, 'tools'>

function captionFor(step: FlowStep, trace: Trace) {
  if (step.activity === 'observed') return '近期调用 · 结果待核实'
  if (step.activity === 'stale') return '待核实 · 暂无新进展'
  if (step.activity === 'live') return '正在执行'
  if (!step.call && !step.events.length) return '计划参与 · 未见调用'
  return stepCaption(step, trace)
}

function Stage({ data }: NodeProps<StageNode>) {
  const { steps, select } = data
  return (
    <>
      <Handle type="target" id="in" position={Position.Left} />
      <Handle type="source" id="return" position={Position.Top} style={{ left: '38%' }} />
      <Handle type="target" id="retry" position={Position.Top} style={{ left: '62%' }} />
      {steps.length === 1
        ? <SingleStage {...steps[0]} order={data.order} select={select} />
        : <AgentStage {...data} />}
      <Handle type="source" id="next" position={Position.Right} />
      <Handle type="source" id="tools" position={Position.Bottom} />
    </>
  )
}

function StageCardContent({ kind, state, title, order, caption, time, callLabel, statusLabel }: {
  kind: Step['kind']; state: State; title: string; order: number; caption: string; time?: ReactNode
  callLabel?: string; statusLabel?: string
}) {
  return <>
    <span className="stage-top">
      <StepIcon step={{ kind }} />
      <span className="stage-time">{time}</span>
      <StatusIcon state={state} label={statusLabel} />
    </span>
    <strong>
      <span className="node-order">{String(order).padStart(2, '0')}</span>
      <span>{title}</span>
    </strong>
    {callLabel && <span className="call-round">{callLabel}</span>}
    <small><span>{caption}</span></small>
  </>
}

function SingleStage({ step, caption, active, order, select }: StageNode['data']['steps'][number] & {
  order: number; select: Props['select']
}) {
  const time = step.kind === 'request' ? step.startedAt.slice(11, 19) : duration(step.elapsedMs)
  const status = step.kind === 'request' || step.kind === 'intent' ? stateText[step.state] : undefined
  const description = [stepTitle(step), status, caption, time, step.agentCallId].filter(Boolean).join(' · ')
  return (
    <button
      type="button"
      className={`stage ${step.kind} ${step.state} ${active ? 'active' : ''} ${step.activity ?? ''}`}
      onClick={() => select(step.id)}
      aria-pressed={active}
      aria-current={step.activity === 'live' ? 'step' : undefined}
      title={description}
      aria-label={description}
    >
      <StageCardContent kind={step.kind} state={step.state} title={step.call ? roleName(step.role) : stepTitle(step)}
        order={order} caption={caption} time={time} callLabel={step.call?.label}
        statusLabel={step.call ? caption : undefined} />
    </button>
  )
}

function AgentStage({ steps, order, select }: StageNode['data']) {
  const first = steps[0].step
  const role = roleName(first.role)
  const activity = steps.find(({ step }) => step.activity)?.step.activity
  const activeRow = useRef<HTMLButtonElement>(null)
  const list = useRef<HTMLDivElement>(null)
  const selectedId = steps.find(({ active }) => active)?.step.id
  useEffect(() => {
    const row = activeRow.current
    const container = list.current
    if (!row || !container) return
    const visibleBottom = container.scrollTop + container.clientHeight
    if (row.offsetTop < container.scrollTop) container.scrollTop = row.offsetTop
    else if (row.offsetTop + row.offsetHeight > visibleBottom) {
      container.scrollTop = row.offsetTop + row.offsetHeight - container.clientHeight
    }
  }, [selectedId])
  return (
    <div className={`stage agent agent-stage ${selectedId ? 'active' : ''} ${activity ?? ''}`} role="group" aria-label={role}>
      <div className="agent-stage-title">
        <StepIcon step={first} />
        <strong>
          <span className="node-order">{String(order).padStart(2, '0')}</span>
          <span>{role}</span>
        </strong>
      </div>
      <div className="agent-stage-steps nowheel" ref={list}>
        {steps.map(({ step, caption, active }) => {
          const label = step.call?.label ?? stepTitle(step)
          const time = duration(step.elapsedMs)
          const description = [role, label, caption, time, step.agentCallId].filter(Boolean).join(' · ')
          return (
            <button
              type="button" className={`agent-stage-step nodrag ${step.state}`} key={step.id}
              ref={active ? activeRow : undefined}
              aria-label={description} title={description} aria-pressed={active}
              aria-current={step.activity === 'live' ? 'step' : undefined}
              onClick={() => select(step.id)}
            >
              <span className="agent-stage-label">{label}</span>
              <StatusIcon state={step.state} label={caption} />
              <small>{caption}</small>
              <span className="stage-time">{time}</span>
            </button>
          )
        })}
      </div>
    </div>
  )
}

function StepRow({ step, trace, selected, select, display }: Props & { step: FlowStep; display?: Display }) {
  const title = stepTitle(step)
  const caption = captionFor(step, trace)
  const item = step.kind === 'tool' ? step.events[0]?.item_id : undefined
  const row = useRef<HTMLButtonElement>(null)
  const active = step.id === selected.id
  // 日志跳转和切换视图时跟随所选调用或工具，不查找其他分组里的同名项。
  useEffect(() => {
    if (active && (step.call || display)) row.current?.scrollIntoView({ block: 'nearest' })
  }, [step.id, active, display])
  const description = [clockTime(step.startedAt), title, caption, item, duration(step.elapsedMs), step.agentCallId]
    .filter(Boolean)
    .join(' · ')
  return (
    <button
      ref={row}
      className={`step-row ${step.state} ${step.activity ?? ''}`}
      aria-current={step.activity === 'live' ? 'step' : undefined}
      aria-pressed={active}
      aria-label={description}
      title={description}
      onClick={() => select(step.id)}
    >
      <time>{clockTime(step.startedAt) || '—'}</time>
      <StatusIcon state={step.state} label={step.call ? caption : undefined} />
      <span className="timeline-label">
        <strong>{title}</strong>
        <small>{caption}</small>
      </span>
      {item && <code>{item}</code>}
      {step.call && step.agentCallId && <code>#{step.agentCallId.slice(0, 8)}</code>}
      <span className="step-cost">
        <Clock size={13} /> {duration(step.elapsedMs)}
      </span>
    </button>
  )
}

function ToolCalls(props: GroupProps) {
  const { group, selected, display, change } = props
  const open = display !== 'closed'
  const all = display === 'all'
  const caller = toolCaller(group.tools[0], props.trace)
  const callId = group.tools[0].agentCallId
  const count = group.tools.length
  const visible = visibleTools(group, display, selected.id)
  const active = group.tools.includes(selected)

  return (
    <div className={`tool-group nopan nodrag ${open ? 'open' : ''} ${active ? 'active' : ''} ${callId ? 'call-tools' : ''}`}>
      <button
        className="tool-toggle"
        aria-expanded={open}
        title={callId && `${caller} · ${callId}`}
        aria-label={`${open ? '收起' : '展开'}${caller}的工具调用，共 ${count} 次，${group.failed} 次失败${callId ? ' · ' + callId : ''}`}
        onClick={() => change(open ? 'closed' : 'preview')}
      >
        <Terminal size={16} />
        <strong>{props.compactTitle ?? caller}</strong>
        <span className="tool-total">工具调用 {count} 次</span>
        <span className={group.failed ? 'danger-text' : ''}>{group.failed} 次失败</span>
        {open ? <ChevronUp size={16} /> : <ChevronDown size={16} />}
      </button>
      {open && (
        <>
          <div className="tool-rows nowheel">
            {visible.map((step) => (
              <StepRow key={step.id} {...props} step={step} />
            ))}
          </div>
          {count > previewSize && (
            <button
              className="tool-more"
              aria-expanded={all}
              onClick={() => change(all ? 'preview' : 'all')}
            >
              {all ? '仅看预览' : `全部展开（${count} 次）`}
              {all ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
            </button>
          )}
        </>
      )}
    </div>
  )
}

function ToolBranch({ data }: NodeProps<GroupNode>) {
  return (
    <>
      <Handle type="target" position={Position.Top} />
      <ToolCalls {...data} />
    </>
  )
}

const nodeTypes = { stage: Stage, tools: ToolBranch }
const fit = { padding: { x: '4%', top: '44px', bottom: '48px' }, maxZoom: 1.25 } as const
const width = 144
const singleStageHeight = 116
const maxAgentRows = 4

function layout(
  { trace, selected, select }: Props, groups: GroupProps[], flow: ExecutionFlow,
  columns: FlowColumn[], positions: Positions,
) {
  const stageIndices = new Map(columns.flatMap((column, i) => column.steps.map(step => [step.id, i] as const)))
  const nodes: (StageNode | GroupNode)[] = []
  const edges: Edge[] = []
  let maxHeight = 0
  columns.forEach(({ id, steps }, i) => {
    const position = positions[id]
    const height = steps.length === 1 ? singleStageHeight : 58 + 42 * Math.min(steps.length, maxAgentRows)
    maxHeight = Math.max(maxHeight, height)
    nodes.push({
      id,
      type: 'stage',
      position,
      width,
      height,
      // 受控节点随事件更新重建。传入卡片的已知尺寸，保留 React Flow 的连接端点。
      measured: { width, height },
      data: {
        order: i + 1,
        steps: steps.map(step => ({ step, caption: captionFor(step, trace), active: selected.id === step.id })),
        select,
      },
    })
    if (i > 0) {
      const previous = nodes[i - 1]
      const color = steps.some(step => step.activity === 'live') ? 'var(--primary)' : 'var(--edge)'
      edges.push({
        id: previous.id + '->' + id,
        source: previous.id,
        target: id,
        sourceHandle: 'next',
        targetHandle: 'in',
        type: 'smoothstep',
        style: { stroke: color, strokeWidth: 2.2 },
        markerEnd: { type: MarkerType.ArrowClosed, color, width: 13, height: 13 },
      })
    }
  })
  for (const link of flow.returns) {
    const source = columns[stageIndices.get(link.source) ?? -1]?.id
    const target = columns[stageIndices.get(link.target) ?? -1]?.id
    if (!source || !target || source === target) continue
    edges.push({
      id: 'return:' + link.source + '->' + link.target, source, target,
      sourceHandle: 'return', targetHandle: 'retry', type: 'smoothstep',
      style: { stroke: 'var(--amber)', strokeWidth: 2, strokeDasharray: '5 4' },
      markerEnd: { type: MarkerType.ArrowClosed, color: 'var(--amber)', width: 13, height: 13 },
    })
  }
  // 工具只按所属阶段占一列。限制可见行高，展开全部时在组内滚动，画布不随调用数增长。
  if (!groups.length) return { nodes, edges, stageIndices }
  const gap = 14
  const span = (columns.length - 1) * stride + width
  const toolColumns = groups.map((data) => {
    const parentId = data.group.parentId
    const index = parentId ? stageIndices.get(parentId) ?? -1 : -1
    const parent = nodes[index]
    const call = columns[index]?.steps.find(step => step.id === parentId)?.call
    return {
      data: call ? { ...data, compactTitle: String(index + 1).padStart(2, '0') + ' · ' + call.label } : data,
      center: parent ? index * stride + width / 2 : span / 2,
      offsetX: parent ? parent.position.x - index * stride : 0,
      offsetY: parent?.position.y ?? 0,
      source: parent?.id,
      width: data.display === 'closed' ? 180 : 324,
    }
  }).sort((a, b) => a.center - b.center)
  const total = toolColumns.reduce((sum, col) => sum + col.width + gap, -gap)
  const center = toolColumns.reduce((sum, col) => sum + col.center, 0) / toolColumns.length
  let x = total > span ? (span - total) / 2 : Math.max(0, Math.min(span - total, center - total / 2))
  // 多轮调用中有些阶段没有工具。保留这些空列，避免把工具移到其他轮次下方。
  if (flow.calls.length) x = -Infinity
  for (const { data, width: columnWidth, center, offsetX, offsetY, source } of toolColumns) {
    const { group, display } = data
    if (flow.calls.length) x = Math.max(x, center - columnWidth / 2)
    const count = group.tools.length
    const rows = Math.min(count, previewSize) + (count > previewSize ? 1 : 0)
    const height = display === 'closed' ? 60 : 42 + rows * 34
    nodes.push({
      id: group.id,
      type: 'tools',
      position: { x: x + offsetX, y: columns.length ? maxHeight + 34 + offsetY : 0 },
      draggable: false,
      width: columnWidth,
      height,
      measured: { width: columnWidth, height },
      data,
    })
    x += columnWidth + gap
    if (source) {
      edges.push({
        id: 'child-' + group.id,
        source,
        sourceHandle: 'tools',
        target: group.id,
        type: 'smoothstep',
        style: { stroke: 'var(--branch)', strokeWidth: 1.6 },
      })
    }
  }
  return { nodes, edges, stageIndices }
}

function ZoomControls({ layoutKey, focus, reset }: { layoutKey: string; focus?: string; reset: () => void }) {
  const { zoomIn, zoomOut, fitView, getNodes, getNodesBounds, getViewport } = useReactFlow()
  const { zoom } = useViewport()
  const viewportWidth = useStore((s) => s.width)
  const viewportHeight = useStore((s) => s.height)
  const previous = useRef('')
  useEffect(() => {
    const frame = requestAnimationFrame(() => {
      const key = layoutKey + ':' + viewportWidth + ':' + viewportHeight
      const sameLayout = previous.current === key
      previous.current = key
      const nodes = getNodes()
      if (!focus || getNodesBounds(nodes).width * 0.9 <= viewportWidth) {
        if (!sameLayout) void fitView(fit)
        return
      }
      // 长流程默认聚焦选中步骤，仍可手动适应全图。点击可见节点时保留用户的缩放和平移。
      const target = nodes.find(n => n.id === focus)
      if (!target) return
      const { x, y, zoom } = getViewport()
      const left = target.position.x * zoom + x
      const top = target.position.y * zoom + y
      if (sameLayout && left >= 0 && left + (target.width ?? 0) * zoom <= viewportWidth
        && top >= 0 && top + (target.height ?? 0) * zoom <= viewportHeight) return
      const nearby = nodes.filter(n => Math.abs(n.position.x - target.position.x) < viewportWidth / 2 - width / 2)
      void fitView({ ...fit, nodes: nearby, minZoom: 0.9, maxZoom: 1 })
    })
    return () => cancelAnimationFrame(frame)
  }, [viewportWidth, viewportHeight, fitView, getNodes, getNodesBounds, getViewport, layoutKey, focus])
  return (
    <Panel position="bottom-left" className="zoom">
      <button title="缩小" aria-label="缩小" onClick={() => void zoomOut()}>
        <Minus size={15} />
      </button>
      <span>{Math.round(zoom * 100)}%</span>
      <button title="放大" aria-label="放大" onClick={() => void zoomIn()}>
        <Plus size={15} />
      </button>
      <button title="适应画布" aria-label="适应画布" onClick={() => void fitView(fit)}>
        <Scan size={16} />
      </button>
      <button title="恢复节点布局" aria-label="恢复节点布局" onClick={reset}>
        <RotateCcw size={15} />
      </button>
    </Panel>
  )
}

function Canvas({ groups, flow, positions, move, ...props }: Props & {
  groups: GroupProps[]; flow: ExecutionFlow; positions: Positions; move: (positions: Positions) => void
}) {
  const columns = stageColumns(flow.stages)
  const ids = columns.map(column => column.id)
  const { nodes, edges, stageIndices } = layout(props, groups, flow, columns, spaceColumns(ids, positions))
  const origin = useRef<Positions | null>(null)
  const [reset, setReset] = useState(0)
  const layoutKey = reset + nodes.map((n) => [n.id, n.width, n.height].join(':')).join('|')
  const selected = props.selected
  const focus = selected.kind === 'tool'
    ? groups.find(({ group }) => group.tools.includes(selected))?.group.id
    : columns[stageIndices.get(selected.id) ?? -1]?.id
  function onNodesChange(changes: NodeChange[]) {
    for (const change of changes) {
      if (change.type !== 'position' || !change.position || !ids.includes(change.id)) continue
      const start = origin.current ?? positions
      move(spaceColumns(ids, { ...start, [change.id]: change.position }, change.id))
    }
  }
  return (
    <ReactFlow
      nodes={nodes}
      edges={edges}
      nodeTypes={nodeTypes}
      onNodesChange={onNodesChange}
      onNodeDragStart={() => { origin.current = positions }}
      onNodeDragStop={() => { origin.current = null; setReset(n => n + 1) }}
      nodesDraggable
      nodeDragThreshold={4}
      autoPanOnNodeDrag={false}
      nodesConnectable={false}
      edgesReconnectable={false}
      elementsSelectable={false}
      nodesFocusable={false}
      edgesFocusable={false}
      deleteKeyCode={null}
      minZoom={0.25}
      maxZoom={2}
      fitView
      fitViewOptions={fit}
      zoomOnScroll={false}
      panOnDrag
      zoomOnDoubleClick={false}
      aria-label="执行流程画布"
    >
      <Background color="var(--dot)" gap={16} size={1.1} />
      <ZoomControls layoutKey={layoutKey} focus={flow.calls.length ? focus : undefined}
        reset={() => { move({}); setReset(n => n + 1) }} />
    </ReactFlow>
  )
}

type FlowProps = Omit<Props, 'selected'> & {
  selected?: Step; flow: ExecutionFlow; modes: GroupModes; change: (id: string, mode: Display) => void
  showPilotLogs: (stage: PilotProgress['current']['key']) => void
}

const pilotStageKinds = { plan: 'request', manager: 'agent', review: 'result', codex: 'tool' } as const
const managerReceipts = ['pilot.manager.ready', 'pilot.manager.clarify', 'pilot.manager.blocked']

function PilotFlow({ progress, timeline, selected, onSelect }: {
  progress: PilotProgress; timeline: boolean; selected?: PilotProgress['current']['key']; onSelect: FlowProps['showPilotLogs']
}) {
  const { state, label, current, stages } = progress
  const active = stages.some(stage => stage.key === selected && stage.event) ? selected : current.key
  const manager = stages.find(stage => stage.key === 'manager')
  const returned = managerReceipts.includes(manager?.event?.event ?? '')
  const review = stages.find(stage => stage.key === 'review')
  const reviewAction = review?.event
    ? { title: '总控复核规划', detail: review.label, state: review.state, logs: 'review' as const }
    : undefined
  const actions = {
    plan: undefined,
    review: undefined,
    manager: reviewAction ?? (returned ? {
      title: '收到项目经理回执', detail: '未见复核记录', state: 'unknown', logs: 'manager',
    } : undefined),
    codex: { title: '交接给 Codex 直连', detail: '桌面宿主已确认接手', state: 'success', logs: 'codex' },
  } as const
  const reviewStatus = review?.event && (
    <button type="button" className={`pill ${review.state}`} aria-pressed={selected === 'review'}
      aria-label={`规划复核 · ${review.label} · 查看阶段日志`} onClick={() => onSelect('review')}>
      <StatusIcon state={review.state} label={review.label} />{review.label}
    </button>
  )
  return (
    <div className={'pilot-flow' + (timeline ? ' timeline-heading' : '')}>
      <div className={`pilot-overview ${state}`} aria-label="总控进度">
        <div className="pilot-overview-title">
          <span className="step-icon"><Activity size={19} /></span>
          <strong>{roleName('pilot')}</strong>
        </div>
        <div className="pilot-overview-status" aria-live="polite">
          <span>{current.name}</span>
          {current.key === 'review' ? reviewStatus : (
            <>
              <span className={`pill ${state}`}><StatusIcon state={state} label={label} />{label}</span>
              {reviewStatus}
            </>
          )}
        </div>
      </div>
      <div className="pilot-canvas">
        <ol className="pilot-stages" aria-label="执行阶段">
          {stages.filter(stage => stage.key !== 'review').map((stage, index) => {
            const kind = pilotStageKinds[stage.key]
            const isActive = stage.key === active
            const className = `stage ${kind} ${stage.state}${isActive ? ' active' : ''}`
            const timestamp = stage.event?.timestamp
            const action = actions[stage.key]
            const card = <StageCardContent kind={kind} state={stage.state} title={stage.name} order={index + 1}
              caption={stage.label} statusLabel={stage.label} time={timestamp && <time dateTime={timestamp} title={clockTime(timestamp)}>
                {clockTime(timestamp).slice(0, 8)}
              </time>} />
            return <li key={stage.key} className={`pilot-stage pilot-stage-${stage.key}`}
              aria-current={stage.key === current.key ? 'step' : undefined}>
              {stage.key === 'manager' && returned && <span className="pilot-connector up" aria-hidden="true" />}
              {stage.key === 'codex' && <span className="pilot-connector down" aria-hidden="true" />}
              {action && <button type="button" className={`pilot-action ${action.state}`}
                aria-label={`${action.title} · ${action.detail} · 查看动作日志`} onClick={() => onSelect(action.logs)}>
                <b>{action.title}</b>
                <span><StatusIcon state={action.state} />{action.detail}</span>
              </button>}
              {stage.event ? <button type="button" className={className} aria-pressed={isActive}
                aria-label={`${stage.name} · ${stage.label} · 查看阶段日志`} onClick={() => onSelect(stage.key)}>
                {card}
              </button> : <div className={className}>{card}</div>}
            </li>
          })}
        </ol>
      </div>
    </div>
  )
}

export default function FlowPanel({ flow, modes, change, showPilotLogs, ...props }: FlowProps) {
  const { trace, selected } = props
  const [selectedPilotStage, setSelectedPilotStage] = useState<PilotProgress['current']['key']>()
  function selectPilotStage(stage: PilotProgress['current']['key']) {
    setSelectedPilotStage(stage)
    showPilotLogs(stage)
  }
  const [positions, move] = useState<Positions>({})
  const groups = useMemo(() => groupTools(trace.steps), [trace])
  const rowProps = selected && { ...props, selected }
  const cards: GroupProps[] = rowProps ? groups.map((group) => ({
    ...rowProps,
    group,
    display: modes[group.id] ?? 'closed',
    change: (mode) => change(group.id, mode),
  })) : []
  const [narrow, setNarrow] = useState(() => window.matchMedia('(max-width: 660px)').matches)
  const [preferredView, setView] = useState<'graph' | 'timeline' | 'overview'>()
  const view = preferredView ?? (narrow ? 'timeline' : 'graph')
  const timeline = view === 'timeline'
  const overview = view === 'overview'
  useEffect(() => {
    const media = window.matchMedia('(max-width: 660px)')
    const resize = () => setNarrow(media.matches)
    media.addEventListener('change', resize)
    return () => media.removeEventListener('change', resize)
  }, [])
  const [expanded, setExpanded] = useState(false)
  useEffect(() => {
    const keyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setExpanded(false)
    }
    window.addEventListener('keydown', keyDown)
    return () => window.removeEventListener('keydown', keyDown)
  }, [])
  return (
    <section className={'panel flow-panel' + (expanded ? ' expanded' : '')}>
      <div className="panel-bar">
        <h2>
          <Workflow />
          执行流程
        </h2>
        {!overview && flow.current && !trace.pilot && (
          <button className={'flow-current ' + flow.current.activity}
            title={`跟随当前步骤 · ${stepTitle(flow.current)}`} onClick={() => props.select('')} aria-live="polite">
            {flow.current.activity === 'live' ? '当前' : flow.current.activity === 'observed' ? '近期调用' : '待核实'} · {stepTitle(flow.current)}
          </button>
        )}
        <div className="row">
          <div className="switch">
            <button onClick={() => setView('graph')} aria-pressed={view === 'graph'}>
              流程图
            </button>
            <button onClick={() => setView('timeline')} aria-pressed={timeline}>
              时间线
            </button>
            <button onClick={() => setView('overview')} aria-pressed={overview}>
              整体流程
            </button>
          </div>
          <button
            className="icon-button"
            title={expanded ? '还原画布' : '放大画布'}
            aria-label={expanded ? '还原画布' : '放大画布'}
            onClick={() => setExpanded(!expanded)}
          >
            {expanded ? <Minimize2 /> : <Maximize2 />}
          </button>
        </div>
      </div>
      {!overview && trace.pilot && <PilotFlow progress={trace.pilot} timeline={timeline}
        selected={selectedPilotStage} onSelect={selectPilotStage} />}
      {overview ? <WorkflowOverview /> : timeline ? (
        <div className="timeline">
          {!rowProps && <p className="notice">未见可展示的调用，详情可在事件日志中核对。</p>}
          {rowProps && <>
            {flow.stages.map(step => (
              <div key={step.id}>
                <StepRow step={step} {...rowProps} />
                {cards.filter(card => card.group.parentId === step.id).map(card =>
                  <ToolCalls key={card.group.id} {...card} />)}
              </div>
            ))}
            {cards.filter(card => !card.group.parentId).map(card => <ToolCalls key={card.group.id} {...card} />)}
          </>}
        </div>
      ) : !trace.pilot && (
        <div className="graph-wrap">
          {rowProps ? <Canvas groups={cards} flow={flow} positions={positions} move={move} {...rowProps} /> :
            <p className="notice">未见可展示的流程节点，详情可在事件日志中核对。</p>}
        </div>
      )}
      {!overview && expanded && selected && (!trace.pilot || timeline) && (
        <div className="focus-caption">
          <ListTree size={15} />
          {stepTitle(selected)} · {captionFor(selected, trace)} · {duration(selected.elapsedMs)}
        </div>
      )}
    </section>
  )
}
