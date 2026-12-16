import type { Step } from './trace'

export type ToolGroup = {
  id: string
  parentId?: string
  tools: Step[]
  failed: number
}
export type Display = 'closed' | 'preview' | 'all'
export type GroupModes = Partial<Record<string, Display>>
export const previewSize = 5

function groupId(step: Step) {
  // 窗口被截断时可能只剩工具。按调用方分别展示，不创建虚假的阶段。
  return 'tools-' + (step.parentId ?? 'missing-' + (step.role ?? 'unknown'))
}

export function revealFromLog(modes: GroupModes, step: Step): GroupModes {
  if (step.kind !== 'tool') return modes
  const id = groupId(step)
  return (modes[id] ?? 'closed') === 'closed' ? { ...modes, [id]: 'preview' } : modes
}

/** 仅生成展示分组。保留原始节点，日志定位、计数和导出继续使用同一份调用记录。 */
export function groupTools(steps: Step[]): ToolGroup[] {
  const groups = new Map<string, ToolGroup>()
  for (const step of steps) {
    if (step.kind !== 'tool') continue
    const id = groupId(step)
    let group = groups.get(id)
    if (!group) {
      group = { id, parentId: step.parentId, tools: [], failed: 0 }
      groups.set(id, group)
    }
    group.tools.push(step)
    if (step.state === 'failed') group.failed++
  }
  return [...groups.values()]
}

export function visibleTools(group: ToolGroup, display: Display, selectedId: string): Step[] {
  if (display === 'closed') return []
  const { tools } = group
  if (display === 'all' || tools.length <= previewSize) return tools

  // 保留日志定位到的调用，优先最近的失败，其余按最近活动补满。显示时仍按调用顺序。
  const selected = tools.find((tool) => tool.id === selectedId)
  const preview = new Set<Step>(selected ? [selected] : [])
  for (const failedOnly of [true, false]) {
    for (let i = tools.length - 1; i >= 0 && preview.size < previewSize; i--) {
      if (!failedOnly || tools[i].state === 'failed') preview.add(tools[i])
    }
  }
  return tools.filter((tool) => preview.has(tool))
}
