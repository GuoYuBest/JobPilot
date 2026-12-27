import { X } from 'lucide-react'

import { clockTime } from './labels'

export type WorkflowEdgeDetail = {
  label: string
  from: string
  to: string
  entries: readonly { title: string; detail?: string; timestamp?: string }[]
  example?: boolean
}

export type WorkflowEdgeSelection = {
  view: 'pilot' | 'overview'
  id: string
}

export type WorkflowEdgeControls = {
  selectedEdgeId?: string
  onSelectEdge: (id: string) => void
}

export default function WorkflowEdgeDetails({ detail, onClose }: {
  detail: WorkflowEdgeDetail
  onClose: () => void
}) {
  return (
    <section className="workflow-edge-details" aria-label="连线详情" aria-live="polite">
      <header>
        <div>
          <h3>{detail.label}</h3>
          <p>{detail.from} → {detail.to}{detail.example && <small>示例数据</small>}</p>
        </div>
        <button type="button" className="icon-button" onClick={onClose} aria-label="关闭连线详情">
          <X size={16} aria-hidden="true" />
        </button>
      </header>
      {detail.entries.length > 0 ? <ol>
        {detail.entries.map(({ title, detail: description, timestamp }, index) => (
          <li key={index}>
            <strong>{title}</strong>
            {timestamp && <time dateTime={timestamp}>{clockTime(timestamp)}</time>}
            {description && <p>{description}</p>}
          </li>
        ))}
      </ol> : <p>暂无相关记录</p>}
    </section>
  )
}
