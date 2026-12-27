import { useId, useRef, useState } from 'react'
import { Activity, Bot, Terminal } from 'lucide-react'

import { clockTime, roleName } from './labels'
import { pilotEventName } from './pilot-progress'
import type { PilotProgress } from './pilot-progress'
import type { LogEvent } from './trace'
import WorkflowEdgeDetails from './WorkflowEdgeDetails'
import type { WorkflowEdgeDetail } from './WorkflowEdgeDetails'
import WorkflowViewport from './WorkflowViewport'

type StageKey = PilotProgress['current']['key']
type FlowEdge = WorkflowEdgeDetail & {
  id: string
  path: string
  x: number
  y: number
  warning?: boolean
}

const roles = [
  { key: 'plan', name: roleName('pilot'), icon: Activity, kind: 'supervisor' },
  { key: 'manager', name: '项目经理 Agent', icon: Bot, kind: 'agent' },
  { key: 'codex', name: 'Codex 直连', icon: Terminal, kind: 'tool' },
] as const

const roleWidth = 160
const roleStep = 280
const rowTop = 72
const rowBottom = 176
const managerReceipts = ['pilot.manager.ready', 'pilot.manager.clarify', 'pilot.manager.blocked']

const eventEntry = (event: LogEvent) => ({
  title: pilotEventName(event.event) ?? event.event,
  timestamp: event.timestamp,
})

function requestEdges({ events, stages }: PilotProgress): FlowEdge[] {
  const controller = roles[0].name
  const manager = roles[1].name
  const codex = roles[2].name
  const edges: FlowEdge[] = []
  const dispatches = events.filter(event => event.event === 'pilot.plan.dispatched')
  if (dispatches.length) {
    edges.push({
      id: 'dispatch', label: '分派需求', from: controller, to: manager,
      entries: dispatches.map(eventEntry), path: 'M164 124 H276', x: 220, y: 124,
    })
  }

  const receipt = stages.find(stage => stage.key === 'manager')?.event
  if (receipt) {
    const hasReceipt = managerReceipts.includes(receipt.event)
    const warning = receipt.event.endsWith('.failed') || receipt.event.endsWith('.interrupted')
    if (hasReceipt || warning) {
      const reviewEvents = events.slice(events.indexOf(receipt) + 1).filter(event => event.event.startsWith('pilot.review.'))
      const label = hasReceipt ? (reviewEvents.length ? '回传与复核' : '回传需求分析')
        : receipt.event.endsWith('.interrupted') ? '中断上报' : '失败上报'
      edges.push({
        id: 'manager-return', label, from: manager, to: controller, warning,
        entries: [receipt, ...reviewEvents].map(eventEntry),
        path: 'M360 176 V202 Q360 212 350 212 H78 Q68 212 68 202 V177', x: 214, y: 212,
      })
    }
  }

  const handoff = events.find(event => event.event === 'pilot.codex.started')
  if (handoff) {
    edges.push({
      id: 'handoff', label: '交接给 Codex 直连', from: controller, to: codex,
      entries: [eventEntry(handoff)],
      path: 'M80 72 V34 Q80 24 90 24 H630 Q640 24 640 34 V71', x: 360, y: 24,
    })
  }

  const codexResult = stages.find(stage => stage.key === 'codex')?.event
  const resultLabels: Readonly<Record<string, string>> = {
    'pilot.codex.completed': '开发结果回传',
    'pilot.codex.interrupted': '中断上报',
    'pilot.codex.failed': '失败上报',
    'pilot.codex.blocked': '受阻上报',
  }
  const resultLabel = codexResult && resultLabels[codexResult.event]
  if (codexResult && resultLabel) {
    const warning = codexResult.event !== 'pilot.codex.completed'
    edges.push({
      id: 'codex-report', label: resultLabel, from: codex, to: controller, warning,
      entries: [{ ...eventEntry(codexResult), detail: warning ? '阶段日志仅记录状态和时间。' : undefined }],
      path: 'M640 176 V236 Q640 246 630 246 H62 Q52 246 52 236 V177', x: 346, y: 246,
    })
  }
  return edges
}

export default function PilotRequestFlow({ requestId, progress, selected, onSelect }: {
  requestId: string
  progress: PilotProgress
  selected?: StageKey
  onSelect: (stage: StageKey) => void
}) {
  const [selectedEdge, setSelectedEdge] = useState<string>()
  const selectedEdgeButton = useRef<HTMLButtonElement>(null)
  const arrow = useId()
  const { stages, current, state, label } = progress
  const review = stages.find(stage => stage.key === 'review')
  const stageRoles = stages.filter(stage => stage.key !== 'review')
  const edges = requestEdges(progress)
  const edgeDetail = edges.find(edge => edge.id === selectedEdge)
  const width = roleWidth + roleStep * (stageRoles.length - 1)
  const active = stages.some(stage => stage.key === selected && stage.event) ? selected : current.key

  return (
    <figure className="workflow-overview pilot-request-flow" aria-label="请求执行流程">
      <figcaption>
        <span>总控进度</span>
        <span className={`pill ${state}`} aria-live="polite">{label}</span>
        {review?.event && <button type="button" className={`pill ${review.state}`}
          aria-pressed={selected === 'review'} aria-label={`${review.label} · 查看规划复核日志`}
          onClick={() => onSelect('review')}>{review.label}</button>}
      </figcaption>
      <WorkflowViewport diagramClassName="pilot-request-diagram" diagramStyle={{ width }}
        requestId={requestId} viewKind="pilot">
        <svg className="pilot-request-edges" width={width} height={268} aria-hidden="true">
          <defs>
            <marker id={arrow} markerWidth="7" markerHeight="8" refX="6" refY="4" orient="auto"
              markerUnits="userSpaceOnUse">
              <path d="M0 0 L7 4 L0 8 Z" fill="context-stroke" />
            </marker>
          </defs>
          {edges.map(edge => <g key={edge.id}
            className={`pilot-request-edge${edge.warning ? ' warning' : ''}${edge.id === selectedEdge ? ' selected' : ''}`}>
            <path d={edge.path} markerEnd={`url(#${arrow})`} />
            <path className="pilot-edge-hit" d={edge.path} onClick={() => setSelectedEdge(edge.id)} />
          </g>)}
        </svg>
        {edges.map(edge => <button type="button" key={edge.id}
          ref={edge.id === selectedEdge ? selectedEdgeButton : undefined}
          className={`pilot-edge-label${edge.warning ? ' warning' : ''}`}
          style={{ left: edge.x, top: edge.y }}
          aria-label={`${edge.from} → ${edge.to} · ${edge.label}`}
          aria-pressed={edge.id === selectedEdge} onClick={() => setSelectedEdge(edge.id)}>{edge.label}</button>)}
        <ol className="workflow-roles pilot-request-roles" aria-label="执行角色"
          style={{ top: rowTop, gap: roleStep - roleWidth }}>
          {stageRoles.map((stage, index) => {
            const { name, icon: Icon, kind } = roles[index]
            const timestamp = stage.event?.timestamp
            const className = `stage workflow-node ${stage.state}${stage.key === active ? ' active' : ''}`
            const card = <>
              <span className="stage-top">
                <span className={`step-icon ${kind}`}><Icon size={19} aria-hidden="true" /></span>
                {timestamp && <time className="stage-time" dateTime={timestamp}>{clockTime(timestamp).slice(0, 8)}</time>}
              </span>
              <strong>{name}</strong>
              <small>{stage.label}</small>
            </>
            return <li className="workflow-role" key={stage.key}
              style={{ width: roleWidth, height: rowBottom - rowTop }}
              aria-current={stage.key === current.key ? 'step' : undefined}>
              {stage.event ? <button type="button" className={className}
                aria-pressed={stage.key === active} aria-label={`${name} · ${stage.label} · 查看阶段日志`}
                onClick={() => onSelect(stage.key)}>{card}</button> : <div className={className}>{card}</div>}
            </li>
          })}
        </ol>
      </WorkflowViewport>
      {edgeDetail && <WorkflowEdgeDetails detail={edgeDetail} onClose={() => {
        selectedEdgeButton.current?.focus()
        setSelectedEdge(undefined)
      }} />}
    </figure>
  )
}
