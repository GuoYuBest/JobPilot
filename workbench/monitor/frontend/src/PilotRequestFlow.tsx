import { useId } from 'react'
import { Activity, Bot, ClipboardCheck, Terminal } from 'lucide-react'

import { clockTime, roleName } from './labels'
import { pilotEventName, pilotRepairLabel, pilotRoundEvents, pilotTesterEvents } from './pilot-progress'
import type { PilotProgress } from './pilot-progress'
import type { LogEvent } from './trace'
import type { WorkflowEdgeControls, WorkflowEdgeDetail } from './WorkflowEdgeDetails'
import WorkflowViewport from './WorkflowViewport'

type StageKey = PilotProgress['current']['key']
export type PilotRequestEdge = WorkflowEdgeDetail & {
  id: string
  path: string
  x: number
  y: number
  warning?: boolean
}

const controllerRole = { name: roleName('pilot'), icon: Activity, kind: 'supervisor' } as const
const roles = {
  plan: controllerRole,
  review: controllerRole,
  manager: { name: '项目经理 Agent', icon: Bot, kind: 'agent' },
  codex: { icon: Terminal, kind: 'tool' },
  developer: { icon: Terminal, kind: 'agent' },
  tester: { icon: ClipboardCheck, kind: 'agent' },
} as const

const roleWidth = 160
const roleStep = 280
const rowTop = 72
const rowBottom = 176
const managerReceipts = ['pilot.manager.ready', 'pilot.manager.clarify', 'pilot.manager.blocked']

const eventEntry = (event: LogEvent) => ({
  title: pilotEventName(event.event) ?? event.event,
  timestamp: event.timestamp,
})

export function buildPilotRequestEdges(progress: PilotProgress): PilotRequestEdge[] {
  const { events, repairClaim } = progress
  const stages = progress.loggedStages ?? progress.stages
  const controller = roles.plan.name
  const manager = roles.manager.name
  const edges: PilotRequestEdge[] = []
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

  const execution = stages.find(stage => stage.key === 'developer' || stage.key === 'codex')
  if (!execution) return edges
  const roundEvents = pilotRoundEvents(progress)
  const executionEvents = roundEvents.filter(event => event === repairClaim || event === execution.event ||
    event.event.startsWith(`pilot.${execution.key}.`))
  const handoff = executionEvents.filter(event => event.event.endsWith('.claimed') || event.event.endsWith('.started'))
  const started = handoff.some(event => event.event.endsWith('.started'))
  if (handoff.length) {
    edges.push({
      id: 'handoff', label: started ? `交接给 ${execution.name}` : '已认领待确认', from: controller, to: execution.name,
      entries: handoff.map(eventEntry),
      path: 'M80 72 V34 Q80 24 90 24 H630 Q640 24 640 34 V71', x: 360, y: 24,
    })
  }

  const result = execution.event
  const resultLabels: Readonly<Record<string, string>> = {
    'pilot.codex.ready': 'Codex 送验',
    'pilot.codex.completed': '开发结果回传',
    'pilot.developer.ready': '开发回执待验收',
    'pilot.developer.completed': '开发交付已核验',
    'pilot.codex.interrupted': '中断上报',
    'pilot.developer.interrupted': '中断上报',
    'pilot.codex.failed': '失败上报',
    'pilot.developer.failed': '失败上报',
    [`pilot.${execution.key}.blocked`]: '受阻上报',
  }
  const resultLabel = result && resultLabels[result.event]
  if (result && resultLabel) {
    const warning = execution.state === 'failed' || execution.state === 'blocked'
    edges.push({
      id: 'codex-report', label: resultLabel, from: execution.name, to: controller, warning,
      entries: executionEvents.filter(event => event === result || event.event.endsWith('.ready'))
        .map(event => event === result && warning
          ? { title: `${execution.name} · ${execution.label}`, timestamp: event.timestamp, detail: '阶段日志仅记录状态和时间。' }
          : eventEntry(event)),
      path: 'M640 176 V236 Q640 246 630 246 H62 Q52 246 52 236 V177', x: 346, y: 246,
    })
  }
  const tester = stages.find(stage => stage.key === 'tester')
  if (tester?.event) {
    const testHandoff = pilotTesterEvents(roundEvents)
      .filter(event => event.event.endsWith('claimed') || event.event.endsWith('.started'))
    edges.push({
      id: 'test-handoff', label: '候选交接', from: execution.name, to: tester.name,
      entries: testHandoff.map(eventEntry), path: 'M724 124 H836', x: 780, y: 124,
    })
    if (!testHandoff.includes(tester.event)) {
      edges.push({
        id: 'test-report', label: '独测结果回传', from: tester.name, to: controller,
        warning: tester.state === 'failed' || tester.state === 'blocked',
        entries: [{ title: tester.label, timestamp: tester.event.timestamp }],
        path: 'M920 176 V268 Q920 278 910 278 H36 Q26 278 26 268 V177', x: 473, y: 278,
      })
    }
  }
  return edges
}

export default function PilotRequestFlow({ requestId, progress, edges, selected, onSelect,
  selectedEdgeId, onSelectEdge }: WorkflowEdgeControls & {
  requestId: string
  progress: PilotProgress
  edges: readonly PilotRequestEdge[]
  selected?: StageKey
  onSelect: (stage: StageKey) => void
}) {
  const arrow = useId()
  const { stages, current, state, label } = progress
  const repairLabel = pilotRepairLabel(progress)
  const review = stages.find(stage => stage.key === 'review')
  const stageRoles = stages.filter(stage => stage.key !== 'review')
  // 规划复核与分派共用总控节点。没有分派日志时，仍可单独显示已核实的总控状态。
  if (current.key === 'review' && !current.event) {
    if (stageRoles[0]?.key === 'plan') stageRoles[0] = current
    else stageRoles.unshift(current)
  }
  const width = roleWidth + roleStep * (stageRoles.length - 1)
  const height = stageRoles.some(stage => stage.key === 'tester') ? 304 : 268
  const canSelect = (stage: PilotProgress['current']) => !!stage.event ||
    (progress.loggedStages && (stage === current || progress.loggedStages.some(item => item.key === stage.key && item.event)))
  const active = stages.some(stage => stage.key === selected && canSelect(stage)) ? selected : current.key

  return (
    <figure className="workflow-overview pilot-request-flow" aria-label="请求执行流程">
      <figcaption>
        <span>总控进度</span>
        <span className={`pill ${state}`} aria-live="polite">{label}</span>
        {progress.checkSummary && <span aria-live="polite">{progress.checkSummary}</span>}
        {progress.recovery && <span role="status">{progress.recovery}</span>}
        {repairLabel && <span className="pill">{repairLabel}</span>}
        {review?.event && <button type="button" className={`pill ${review.state}`}
          aria-pressed={selected === 'review'} aria-label={`${review.label} · 查看规划复核日志`}
          onClick={() => onSelect('review')}>{review.label}</button>}
      </figcaption>
      <WorkflowViewport diagramClassName="pilot-request-diagram" diagramStyle={{ width, height }}
        requestId={requestId} viewKind="pilot">
        <svg className="pilot-request-edges" width={width} height={height} aria-hidden="true">
          <defs>
            <marker id={arrow} markerWidth="7" markerHeight="8" refX="6" refY="4" orient="auto"
              markerUnits="userSpaceOnUse">
              <path d="M0 0 L7 4 L0 8 Z" fill="context-stroke" />
            </marker>
          </defs>
          {edges.map(edge => <g key={edge.id}
            className={`pilot-request-edge${edge.warning ? ' warning' : ''}${edge.id === selectedEdgeId ? ' selected' : ''}`}>
            <path d={edge.path} markerEnd={`url(#${arrow})`} />
            <path className="pilot-edge-hit" d={edge.path} onClick={() => onSelectEdge(edge.id)} />
          </g>)}
        </svg>
        {edges.map(edge => <button type="button" key={edge.id}
          className={`pilot-edge-label${edge.warning ? ' warning' : ''}`}
          style={{ left: edge.x, top: edge.y }}
          aria-label={`${edge.from} → ${edge.to} · ${edge.label}`}
          aria-pressed={edge.id === selectedEdgeId} onClick={() => onSelectEdge(edge.id)}>{edge.label}</button>)}
        <ol className="workflow-roles pilot-request-roles" aria-label="执行角色"
          style={{ top: rowTop, gap: roleStep - roleWidth }}>
          {stageRoles.map(stage => {
            const { icon: Icon, kind } = roles[stage.key]
            const name = stage.key === 'plan' || stage.key === 'review' || stage.key === 'manager'
              ? roles[stage.key].name : stage.name
            const timestamp = stage.event?.timestamp
            const live = stage.event && stage.state === 'running' ? ' live' : ''
            const className = `stage workflow-node ${stage.state}${live}${stage.key === active ? ' active' : ''}`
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
              {canSelect(stage) ? <button type="button" className={className}
                aria-pressed={stage.key === active} aria-label={`${name} · ${stage.label} · ${stage.event ? '查看阶段日志' : '查看角色详情'}`}
                onClick={() => onSelect(stage.key)}>{card}</button> : <div className={className}>{card}</div>}
            </li>
          })}
        </ol>
      </WorkflowViewport>
    </figure>
  )
}
