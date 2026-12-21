import type { ReactNode } from 'react'
import { duration } from './labels'
import './evaluation.css'

export const stamp = (s: string) => new Date(s).toLocaleString('zh-CN', { hour12: false })

export function time(ms: number | null) {
  if (ms == null || ms < 60000) return duration(ms ?? undefined)
  const seconds = Math.round(ms / 1000)
  if (seconds >= 3600) return Math.floor(seconds / 3600) + ' 小时 ' + Math.floor(seconds % 3600 / 60) + ' 分'
  return Math.floor(seconds / 60) + ' 分 ' + seconds % 60 + ' 秒'
}

export function Panel({ title, icon, action, children }: {
  title: string; icon: ReactNode; action?: ReactNode; children: ReactNode
}) {
  return (
    <section className="panel eval-panel" aria-label={title}>
      <div className="panel-bar"><h2>{icon}{title}</h2>{action}</div>
      {children}
    </section>
  )
}

type Card = readonly [icon: ReactNode, label: string, value: string, note: string]

export function MetricCards({ cards }: { cards: readonly Card[] }) {
  return <div className="eval-cards">
    {cards.map(([icon, label, value, note]) => <div className="panel" key={label}>
      <span className="eval-icon">{icon}</span>
      <div><span>{label}</span><strong>{value}</strong><small>{note}</small></div>
    </div>)}
  </div>
}
