import { useEffect, useMemo, useState } from 'react'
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
} from '@xyflow/react'
import {
  Activity,
  Bot,
  Check,
  CircleDashed,
  Clock,
  FileCheck2,
  ListTree,
  Maximize2,
  Minimize2,
  Minus,
  Plus,
  Scan,
  Send,
  ShieldMinus,
  Sparkles,
  Terminal,
  Workflow,
  X,
} from 'lucide-react'
import { clockTime, duration, stepCaption, stepTitle, stateText } from './labels'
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

type GraphNode = Node<
  { step: Step; caption: string; index?: number; active: boolean; select: () => void },
  'stage'
>
function Stage({ data }: NodeProps<GraphNode>) {
  const { step, caption, index, active, select } = data
  const tool = step.kind === 'tool'
  const time = step.kind === 'request' ? step.startedAt.slice(11, 19) : duration(step.elapsedMs)
  const status = step.kind === 'request' || step.kind === 'intent' ? stateText[step.state] : undefined
  const description = [stepTitle(step), step.events[0].item_id, status, caption, time]
    .filter(Boolean)
    .join(' · ')
  return (
    <>
      <Handle type="target" position={tool ? Position.Top : Position.Left} />
      <button
        type="button"
        className={`stage ${step.kind} ${step.state} ${active ? 'active' : ''}`}
        onClick={select}
        aria-pressed={active}
        title={description}
        aria-label={index ? '工具 ' + index + ' · ' + description : description}
      >
        {!tool && (
          <span className="stage-top">
            <StepIcon step={step} />
            <span className="stage-time">{time}</span>
            <StatusIcon state={step.state} />
          </span>
        )}
        <strong>
          {tool && <Terminal size={15} />}
          <span>{stepTitle(step)}</span>
        </strong>
        <small>
          {tool && <StatusIcon state={step.state} />}
          <span>{caption}</span>
        </small>
      </button>
      {!tool && (
        <>
          <Handle type="source" id="next" position={Position.Right} />
          <Handle type="source" id="tools" position={Position.Bottom} />
        </>
      )}
    </>
  )
}
const nodeTypes = { stage: Stage }
const fit = { padding: { x: '5%', top: '21px', bottom: '52px' }, maxZoom: 1.25 } as const
const width = 144
const stride = 178

function layout(trace: Trace, selected: Step, select: (id: string) => void) {
  const stages = trace.steps.filter((step) => step.kind !== 'tool')
  const tools = trace.steps.filter((step) => step.kind === 'tool')
  const nodes: GraphNode[] = []
  const edges: Edge[] = []

  function insert(step: Step, x: number, y: number, index?: number) {
    nodes.push({
      id: step.id,
      type: 'stage',
      position: { x, y },
      width,
      height: index ? 82 : 116,
      data: {
        step,
        caption: stepCaption(step, trace),
        index,
        active: selected.id === step.id,
        select: () => select(step.id),
      },
    })
  }
  stages.forEach((step, i) => {
    insert(step, (i - (stages.length - 1) / 2) * stride, 0)
    if (i > 0) {
      edges.push({
        id: 'edge-' + i,
        source: stages[i - 1].id,
        target: step.id,
        sourceHandle: 'next',
        type: 'straight',
        style: { stroke: 'var(--edge)', strokeWidth: 1.8 },
        markerEnd: { type: MarkerType.ArrowClosed, color: 'var(--edge)', width: 14, height: 14 },
      })
    }
  })
  tools.forEach((step, i) => {
    insert(step, (i - (tools.length - 1) / 2) * (stride - 16), stages.length ? 164 : 0, i + 1)
    if (step.parentId) {
      edges.push({
        id: 'child-' + step.id,
        source: step.parentId,
        sourceHandle: 'tools',
        target: step.id,
        type: 'smoothstep',
        style: { stroke: 'var(--branch)', strokeWidth: 1.6 },
      })
    }
  })
  return { nodes, edges }
}

function ZoomControls() {
  const { zoomIn, zoomOut, fitView } = useReactFlow()
  const { zoom } = useViewport()
  const size = useStore((s) => s.width + 'x' + s.height)
  useEffect(() => {
    const frame = requestAnimationFrame(() => void fitView(fit))
    return () => cancelAnimationFrame(frame)
  }, [size, fitView])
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
    </Panel>
  )
}

type Props = { trace: Trace; selected: Step; select: (id: string) => void }
function Canvas({ trace, selected, select }: Props) {
  const { nodes, edges } = useMemo(() => layout(trace, selected, select), [trace, selected, select])
  return (
    <ReactFlow
      nodes={nodes}
      edges={edges}
      nodeTypes={nodeTypes}
      nodesDraggable={false}
      nodesConnectable={false}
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
      <ZoomControls />
    </ReactFlow>
  )
}

export default function FlowPanel(props: Props) {
  const { trace, selected, select } = props
  const [narrow, setNarrow] = useState(() => window.matchMedia('(max-width: 660px)').matches)
  const [preferTimeline, setTimeline] = useState<boolean>()
  const timeline = preferTimeline ?? (narrow || trace.toolCount > 6)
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
          {trace.steps.map((step) => (
            <button key={step.id} aria-pressed={step.id === selected.id} onClick={() => select(step.id)}>
              <time>{clockTime(step.startedAt)}</time>
              <StatusIcon state={step.state} />
              <span className="timeline-label">
                <strong>{stepTitle(step)}</strong>
                <small>{[stepCaption(step, trace), step.events[0].item_id].filter(Boolean).join(' · ')}</small>
              </span>
              <span>
                <Clock size={13} /> {duration(step.elapsedMs)}
              </span>
            </button>
          ))}
        </div>
      ) : (
        <div className="graph-wrap">
          <Canvas key={trace.id + '-' + trace.steps.length + '-' + expanded} {...props} />
        </div>
      )}
      {expanded && (
        <div className="focus-caption">
          <ListTree size={15} />
          {stepTitle(selected)} · {stepCaption(selected, trace)} · {duration(selected.elapsedMs)}
        </div>
      )}
    </section>
  )
}
