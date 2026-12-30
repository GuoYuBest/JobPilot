import { count, request, validText } from './json-request.ts'
import { stages, states, type PilotStatus } from './pilot-contracts.ts'
import { stageLabels, type PilotProgress } from './pilot-progress.ts'
import { emptyTrace, type Trace } from './trace.ts'
import { isObject } from './workflow.ts'

export function isPilotStatusList(value: unknown): value is PilotStatus[] {
  if (!Array.isArray(value)) return false
  const ids = new Set<string>()
  return value.every(item => {
    if (!isObject(item) || Object.keys(item).length !== 8 || typeof item.request_id !== 'string'
      || !/^[0-9a-f]{32}$/.test(item.request_id) || ids.has(item.request_id)) return false
    ids.add(item.request_id)
    return stages.some(key => key === item.stage) && states.some(state => state === item.state)
      && validText(item.label, 128) && (item.recovery === null || validText(item.recovery, 512))
      && count(item.automatic_repairs) && count(item.manual_repairs) && count(item.unclassified_repairs)
      && Number.isSafeInteger(item.automatic_repairs + item.manual_repairs + item.unclassified_repairs)
  })
}

export const readPilotStatus = (signal: AbortSignal) =>
  request('/api/pilot/status', isPilotStatusList, signal)

// 日志保留作历史依据。当前进度和恢复提示只采用同号的已核实快照。
function project(trace: Trace, record: PilotStatus | undefined, pending: boolean, failed: boolean): Trace {
  const log = trace.pilot
  if (!record && (!log || (!pending && !failed))) return trace
  const status = failed ? undefined : record
  const key = record?.stage ?? log!.current.key
  const state = status?.state ?? 'unknown'
  const label = status?.label ?? (failed ? '研发进度待核实' : '正在核实研发进度')
  const current = { key, name: stageLabels[key], state, label }
  const total = status ? status.automatic_repairs + status.manual_repairs + status.unclassified_repairs : 0
  // 旧轮次的日志仍可在 trace.events 查询。轮次未核实的记录不能用来连接本轮角色。
  const matching = status && log && log.repairRound === total &&
    log.automaticRepairs === status.automatic_repairs && log.manualRepairs === status.manual_repairs
    ? log : undefined
  const loggedStages = matching?.stages ?? []
  const stages = loggedStages.map(stage => {
    if (stage.key === key) return current
    if (stage.state === 'running' || (stage === matching?.current &&
      (stage.state !== 'success' || stage.key === 'codex' || stage.key === 'developer')))
      return { key: stage.key, name: stage.name, state: 'unknown' as const, label: '见阶段日志' }
    return stage
  })
  if (!stages.includes(current)) stages.push(current)
  // 开工、续测预检及关闭审查入口的拒绝不写角色回执。保留原因，不能覆盖任务阶段。
  const last = matching?.events.at(-1)?.event ?? ''
  const lastBlock = matching && (state === 'unknown' || state === 'blocked') && matching.state === 'blocked'
    && (last.startsWith('pilot.launch.') || last.startsWith('pilot.preflight.retry.')
      || last === 'pilot.workflow.preflight.blocked' || last === 'pilot.audit.disabled')
    ? '最近一次尝试记录：' + matching.label : undefined
  const pilot: PilotProgress = {
    current, stages, loggedStages, events: matching?.events ?? [], state, label,
    recovery: [status?.recovery, lastBlock].filter(Boolean).join(' ') || undefined,
    repairRound: total,
    automaticRepairs: status?.automatic_repairs,
    manualRepairs: status?.manual_repairs,
    unclassifiedRepairs: status?.unclassified_repairs,
    repairClaim: matching?.repairClaim,
    audit: matching?.audit,
    checkSummary: matching?.checkCounts,
  }
  return { ...trace, pilot, state, idleSince: undefined }
}

export function applyPilotStatus(traces: Trace[], data: PilotStatus[] | undefined, failed: boolean): Trace[] {
  const remaining = new Map(data?.map(item => [item.request_id, item]))
  const result = traces.map(trace => {
    const record = remaining.get(trace.id)
    remaining.delete(trace.id)
    return project(trace, record, !data, failed)
  })
  for (const [id, record] of remaining) result.push(project(emptyTrace(id), record, false, failed))
  return result
}
