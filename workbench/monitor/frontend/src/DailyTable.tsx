import type { ReactNode } from 'react'
import { phaseNames } from './dispatch'
import { time } from './EvaluationParts'
import { formatCount } from './labels'

export const missing = '未记录'
export const amount = (value: number | null | undefined) => value == null ? missing : formatCount(value)
export const duration = (value: number | null | undefined) => value == null ? missing : time(value)

export function stageName(phase: keyof typeof phaseNames | 'intent' | null) {
  return phase === 'intent' ? '意图识别' : phase ? phaseNames[phase] : missing
}

export function DailyTable({ label, columns, children, footer }: {
  label: string
  columns: readonly string[]
  children: ReactNode
  footer?: ReactNode
}) {
  return <div className="swe-scroll">
    <table aria-label={label}>
      <thead><tr>{columns.map(column => <th key={column} scope="col">{column}</th>)}</tr></thead>
      <tbody>{children}</tbody>
      {footer && <tfoot>{footer}</tfoot>}
    </table>
  </div>
}
