import { isId, type SweCase, type SweReport } from './swe-report.ts'
import { isObject } from './workflow.ts'

export type Arm = 'direct' | 'platform'
export type Picks = { left: string; right: string }
type Compared = SweCase & { absent?: 'left' | 'right' }

const storageKey = 'jobpilot-swe-comparison'

function picked(value: unknown, arm: Arm): string | null {
  if (value === '' || isId(value)) return value
  // 旧版记录允许交换来源，只迁移符合当前固定方向的选择。
  if (!isObject(value)) return null
  if (!isId(value.id) || (value.arm !== 'direct' && value.arm !== 'platform')) return null
  return value.arm === arm ? value.id : ''
}

function parsePicks(value: unknown): Picks | null {
  if (!isObject(value)) return null
  const left = picked(value.left, 'direct'), right = picked(value.right, 'platform')
  return left === null || right === null ? null : { left, right }
}

export function readPicks(): Picks | null {
  try {
    return parsePicks(JSON.parse(localStorage.getItem(storageKey) ?? 'null'))
  } catch {
    return null
  }
}

export function savePicks(picks: Picks): boolean {
  try {
    const value = parsePicks(picks)
    if (!value) return false
    localStorage.setItem(storageKey, JSON.stringify(value))
    return true
  } catch {
    return false
  }
}

export function hasResults(report: SweReport, arm: Arm): boolean {
  return report.cases.some(row => row[arm] != null)
}

export function resolvePicks(reports: SweReport[], saved: Picks | null): Picks | null {
  if (!reports.length) return null
  // 历史接口已按创建时间倒序排列。临时缺失的轮次恢复后，仍可按原选择显示。
  function resolve(choice: string | undefined, arm: Arm): string {
    if (choice && reports.some(report => report.id === choice && hasResults(report, arm))) return choice
    return reports.find(report => hasResults(report, arm))?.id ?? ''
  }
  const right = resolve(saved?.right, 'platform')
  let left = resolve(saved?.left, 'direct')
  const selected = reports.find(report => report.id === right)
  if (selected?.cases[0].platform?.gp && (!saved || !saved.left)) {
    left = saved ? '' : gpBaseline(reports, selected)
  } else if (left && saved?.left !== left && right === reports[0].id && left !== right) {
    // 最新工作台轮次可能只跑了工作台。优先配齐同一套题，避免单题复测占用整套基准。
    const latest = reports[0]
    const complete = reports.find(report => report.cases.length === latest.cases.length
      && report.cases.every(row => row.direct)
      && compareCases(report, latest).every(row => !row.absent))
    if (complete) left = complete.id
  }
  return { left, right }
}

export function gpBaseline(reports: SweReport[], platform: SweReport) {
  if (platform.cases[0].platform?.gp?.assisted) return ''
  return reports.find(report => hasResults(report, 'direct')
    && compareCases(report, platform).every(row => !row.absent))?.id ?? ''
}

export function compareCases(left: SweReport | undefined, right: SweReport | undefined): Compared[] {
  // 每轮题号已校验唯一。题号相同但验收条件改变时保留两行，避免跨版本配对。
  const remaining = new Map(right?.cases.map(row => [row.id, row]))
  const rows = (left?.cases ?? []).map<Compared>(row => {
    const other = remaining.get(row.id)
    if (other && row.materials === other.materials && row.base === other.base && row.reference === other.reference
      && row.requirement === other.requirement && row.red === other.red && row.green === other.green) {
      remaining.delete(row.id)
      return { ...row, platform: other.platform }
    }
    return { ...row, platform: null, absent: 'right' }
  })
  for (const row of remaining.values()) {
    rows.push({ ...row, direct: null, absent: 'left' })
  }
  return rows
}
