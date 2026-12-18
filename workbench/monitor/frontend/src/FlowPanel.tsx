import { useEffect, useMemo, useRef, useState } from 'react'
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
import { clockTime, duration, stepCaption, stepTitle, stateText, toolCaller } from './labels'
import { spaceColumns, stride, type ExecutionFlow, type FlowStep, type Positions } from './execution-flow'
import {
  groupTools,
  previewSize,
  visibleTools,
  type Display,
  type GroupModes,
  type ToolGroup,
} from './tool-groups'
import type { State, Step, Trace } from './trace'

export function StatusIcon({ state }: { state: State }) {
  const Icon = { success: Check, blocked: ShieldMinus, failed: X, unknown: CircleDashed, running: Activity }[
    state
  ]
  return (
    <span title={stateText[state]} className={'status-icon ' + state}>
      <Icon size={state === 'blocked' ? 16 : 12} strokeWidth={state === 'blocked' ? 2 : 3} />
    </span>
  )
}

export function StepIcon({ step }: { step: Step }) {
  const Icon = { request: Send, intent: Sparkles, agent: Bot, tool: Terminal, result: FileCheck2 }[step.kind]
  return (
    <span className={'step-icon ' + step.kind}>
      <Icon size={19} />
    </span>
  )
}

type Props = { trace: Trace; selected: Step; select: (id: string) => void }
type StageNode = Node<{
  step: FlowStep; caption: string; active: boolean; order: number; select: () => void
}, 'stage'>
type GroupProps = Props & { group: ToolGroup; display: Display; change: (mode: Display) => void }
type GroupNode = Node<GroupProps, 'tools'>

function captionFor(step: FlowStep, trace: Trace) {
  if (step.activity === 'stale') return '待核实 · 暂无新进展'
  if (step.activity === 'live') return '正在执行'
  if (!step.events.length) return '计划参与 · 未见调用'
  return stepCaption(step, trace)
}

function Stage({ data }: NodeProps<StageNode>) {
  const { step, caption, active, select } = data
  const time = step.kind === 'request' ? step.startedAt.slice(11, 19) : duration(step.elapsedMs)
  const status = step.kind === 'request' || step.kind === 'intent' ? stateText[step.state] : undefined
  const description = [stepTitle(step), status, caption, time].filter(Boolean).join(' · ')
  return (
    <>
      <Handle type="target" id="in" position={Position.Left} />
      <Handle type="source" id="return" position={Position.Top} style={{ left: '38%' }} />
      <Handle type="target" id="retry" position={Position.Top} style={{ left: '62%' }} />
      <button
        type="button"
        className={`stage ${step.kind} ${step.state} ${active ? 'active' : ''} ${step.activity ?? ''}`}
        onClick={select}
        aria-pressed={active}
        aria-current={step.activity === 'live' ? 'step' : undefined}
        title={description}
        aria-label={description}
      >
        <span className="stage-top">
          <StepIcon step={step} />
          <span className="stage-time">{time}</span>
          <StatusIcon state={step.state} />
        </span>
        <strong>
          <span className="node-order">{String(data.order).padStart(2, '0')}</span>
          <span>{stepTitle(step)}</span>
        </strong>
        <small>
          <span>{caption}</span>
        </small>
      </button>
      <Handle type="source" id="next" position={Position.Right} />
      <Handle type="source" id="tools" position={Position.Bottom} />
    </>
  )
}

function StepRow({ step, trace, selected, select }: Props & { step: FlowStep }) {
  const title = stepTitle(step)
  const caption = captionFor(step, trace)
  const item = step.events[0]?.item_id
  const description = [clockTime(step.startedAt), title, caption, item, duration(step.elapsedMs)]
    .filter(Boolean)
    .join(' · ')
  return (
    <button
      className={`step-row ${step.state} ${step.activity ?? ''}`}
      aria-current={step.activity === 'live' ? 'step' : undefined}
      aria-pressed={step.id === selected.id}
      aria-label={description}
      title={description}
      onClick={() => select(step.id)}
    >
      <time>{clockTime(step.startedAt) || '—'}</time>
      <StatusIcon state={step.state} />
      <span className="timeline-label">
        <strong>{title}</strong>
        <small>{caption}</small>
      </span>
      {item && <code>{item}</code>}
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
  const caller = toolCaller(group.tools[0])
  const count = group.tools.length
  const visible = visibleTools(group, display, selected.id)
  const active = group.tools.includes(selected)
  const rows = useRef<HTMLDivElement>(null)
  // 日志跳转或切换视图时，确保选中项在长列表的可见区域内。
  useEffect(() => {
    if (!open || !active) return
    rows.current?.querySelector('[aria-pressed="true"]')?.scrollIntoView({ block: 'nearest' })
  }, [selected.id, active, open, all])

  return (
    <div className={`tool-group nopan nodrag ${open ? 'open' : ''} ${active ? 'active' : ''}`}>
      <button
        className="tool-toggle"
        aria-expanded={open}
        aria-label={`${open ? '收起' : '展开'}${caller}的工具调用，共 ${count} 次，${group.failed} 次失败`}
        onClick={() => change(open ? 'closed' : 'preview')}
      >
        <Terminal size={16} />
        <strong>{caller}</strong>
        <span className="tool-total">工具调用 {count} 次</span>
        <span className={group.failed ? 'danger-text' : ''}>{group.failed} 次失败</span>
        {open ? <ChevronUp size={16} /> : <ChevronDown size={16} />}
      </button>
      {open && (
        <>
          <div className="tool-rows nowheel" ref={rows}>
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

function layout({ trace, selected, select }: Props, groups: GroupProps[], flow: ExecutionFlow, positions: Positions) {
  const { stages } = flow
  const nodes: (StageNode | GroupNode)[] = []
  const edges: Edge[] = []
  stages.forEach((step, i) => {
    const position = positions[step.id]
    nodes.push({
      id: step.id,
      type: 'stage',
      position,
      width,
      height: 116,
      // 受控节点随事件更新重建。传入卡片的已知尺寸，保留 React Flow 的连接端点。
      measured: { width, height: 116 },
      data: {
        step,
        order: i + 1,
        caption: captionFor(step, trace),
        active: selected.id === step.id,
        select: () => select(step.id),
      },
    })
    if (i > 0) {
      const previous = nodes[i - 1]
      const color = step.activity === 'live' ? 'var(--primary)' : 'var(--edge)'
      edges.push({
        id: previous.id + '->' + step.id,
        source: previous.id,
        target: step.id,
        sourceHandle: 'next',
        targetHandle: 'in',
        type: 'smoothstep',
        style: { stroke: color, strokeWidth: 2.2 },
        markerEnd: { type: MarkerType.ArrowClosed, color, width: 13, height: 13 },
      })
    }
  })
  for (const { source, target } of flow.returns) {
    edges.push({
      id: 'return:' + source + '->' + target, source, target,
      sourceHandle: 'return', targetHandle: 'retry', type: 'smoothstep',
      style: { stroke: 'var(--amber)', strokeWidth: 2, strokeDasharray: '5 4' },
      markerEnd: { type: MarkerType.ArrowClosed, color: 'var(--amber)', width: 13, height: 13 },
    })
  }
  // 工具只按所属阶段占一列。限制可见行高，展开全部时在组内滚动，画布不随调用数增长。
  if (!groups.length) return { nodes, edges }
  const gap = 14
  const span = (stages.length - 1) * stride + width
  const columns = groups.map((data) => {
    const index = nodes.findIndex((n) => n.id === data.group.parentId)
    const parent = nodes[index]
    return {
      data,
      center: parent ? index * stride + width / 2 : span / 2,
      offsetX: parent ? parent.position.x - index * stride : 0,
      offsetY: parent?.position.y ?? 0,
      width: data.display === 'closed' ? 180 : 324,
    }
  }).sort((a, b) => a.center - b.center)
  const total = columns.reduce((sum, col) => sum + col.width + gap, -gap)
  const center = columns.reduce((sum, col) => sum + col.center, 0) / columns.length
  let x = total > span ? (span - total) / 2 : Math.max(0, Math.min(span - total, center - total / 2))
  for (const { data, width: columnWidth, offsetX, offsetY } of columns) {
    const { group, display } = data
    const count = group.tools.length
    const rows = Math.min(count, previewSize) + (count > previewSize ? 1 : 0)
    const height = display === 'closed' ? 60 : 42 + rows * 34
    nodes.push({
      id: group.id,
      type: 'tools',
      position: { x: x + offsetX, y: stages.length ? 150 + offsetY : 0 },
      draggable: false,
      width: columnWidth,
      height,
      measured: { width: columnWidth, height },
      data,
    })
    x += columnWidth + gap
    if (group.parentId) {
      edges.push({
        id: 'child-' + group.id,
        source: group.parentId,
        sourceHandle: 'tools',
        target: group.id,
        type: 'smoothstep',
        style: { stroke: 'var(--branch)', strokeWidth: 1.6 },
      })
    }
  }
  return { nodes, edges }
}

function ZoomControls({ layoutKey, reset }: { layoutKey: string; reset: () => void }) {
  const { zoomIn, zoomOut, fitView } = useReactFlow()
  const { zoom } = useViewport()
  const size = useStore((s) => s.width + 'x' + s.height)
  useEffect(() => {
    const frame = requestAnimationFrame(() => void fitView(fit))
    return () => cancelAnimationFrame(frame)
  }, [size, fitView, layoutKey])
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
  const ids = flow.stages.map(s => s.id)
  const { nodes, edges } = layout(props, groups, flow, spaceColumns(ids, positions))
  const origin = useRef<Positions | null>(null)
  const [reset, setReset] = useState(0)
  const layoutKey = reset + nodes.map((n) => [n.id, n.width, n.height].join(':')).join('|')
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
      <ZoomControls layoutKey={layoutKey} reset={() => { move({}); setReset(n => n + 1) }} />
    </ReactFlow>
  )
}

type FlowProps = Props & { flow: ExecutionFlow; modes: GroupModes; change: (id: string, mode: Display) => void }

export default function FlowPanel({ flow, modes, change, ...props }: FlowProps) {
  const { trace, selected } = props
  const [positions, move] = useState<Positions>({})
  const groups = useMemo(() => groupTools(trace.steps), [trace])
  const cards: GroupProps[] = groups.map((group) => ({
    ...props,
    group,
    display: modes[group.id] ?? 'closed',
    change: (mode) => change(group.id, mode),
  }))
  const [narrow, setNarrow] = useState(() => window.matchMedia('(max-width: 660px)').matches)
  const [preferTimeline, setTimeline] = useState<boolean>()
  const timeline = preferTimeline ?? narrow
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
        {flow.current && (
          <button className={'flow-current ' + flow.current.activity}
            title="跟随当前步骤" onClick={() => props.select('')} aria-live="polite">
            {flow.current.activity === 'live' ? '当前' : '待核实'} · {stepTitle(flow.current)}
          </button>
        )}
        <div className="row">
          <div className="switch">
            <button onClick={() => setTimeline(false)} aria-pressed={!timeline}>
              流程图
            </button>
            <button onClick={() => setTimeline(true)} aria-pressed={timeline}>
              时间线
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
      {timeline ? (
        <div className="timeline">
          {flow.stages.map(step => (
            <div key={step.id}>
              <StepRow step={step} {...props} />
              {cards.filter(card => card.group.parentId === step.id).map(card =>
                <ToolCalls key={card.group.id} {...card} />)}
            </div>
          ))}
          {cards.filter(card => !card.group.parentId).map(card => <ToolCalls key={card.group.id} {...card} />)}
        </div>
      ) : (
        <div className="graph-wrap">
          <Canvas groups={cards} flow={flow} positions={positions} move={move} {...props} />
        </div>
      )}
      {expanded && (
        <div className="focus-caption">
          <ListTree size={15} />
          {stepTitle(selected)} · {captionFor(selected, trace)} · {duration(selected.elapsedMs)}
        </div>
      )}
    </section>
  )
}
