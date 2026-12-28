import type { LogEvent, State } from './trace'

const planningStages = ['plan', 'manager', 'review'] as const
type StageKey = typeof planningStages[number] | 'codex' | 'developer'

const stageLabels: Record<StageKey, string> = {
  plan: '接收与分派',
  manager: '项目经理',
  review: '规划复核',
  codex: 'Codex 直连',
  developer: '开发 Agent',
}

type StageStatus = { state: State; label: string }
type PilotStage = StageStatus & { key: StageKey; name: string; event?: LogEvent }
export type PilotProgress = StageStatus & { stages: PilotStage[]; current: PilotStage; events: readonly LogEvent[] }

const statuses: ReadonlyMap<string, readonly [StageKey, State, string]> = new Map([
  ['pilot.plan.requested', ['plan', 'running', '已开始规划']],
  ['pilot.plan.dispatched', ['plan', 'success', '已同意规划']],
  ['pilot.plan.clarify', ['plan', 'blocked', '等待澄清']],
  ['pilot.plan.blocked', ['plan', 'blocked', '分派已停止']],
  ['pilot.plan.failed', ['plan', 'failed', '分派失败']],
  ['pilot.plan.interrupted', ['plan', 'failed', '分派中断']],
  ['pilot.plan.unconfirmed', ['plan', 'unknown', '分派结果未确认']],
  ['pilot.manager.ready', ['manager', 'success', '需求分析和任务拆分已确认']],
  ['pilot.manager.clarify', ['manager', 'blocked', '等待需求澄清']],
  ['pilot.manager.blocked', ['manager', 'blocked', '项目经理受阻']],
  ['pilot.manager.unconfirmed', ['manager', 'unknown', '项目经理回执未确认']],
  ['pilot.manager.invalid', ['manager', 'failed', '项目经理回执校验失败']],
  ['pilot.manager.failed', ['manager', 'failed', '项目经理调用失败']],
  ['pilot.manager.interrupted', ['manager', 'failed', '项目经理调用中断']],
  ['pilot.review.started', ['review', 'running', '已开始复核']],
  ['pilot.review.completed', ['review', 'success', '规划已复核']],
  ['pilot.review.clarify', ['review', 'blocked', '等待澄清']],
  ['pilot.review.stopped', ['review', 'blocked', '复核已停止']],
  ['pilot.review.failed', ['review', 'failed', '复核失败']],
  ['pilot.review.interrupted', ['review', 'failed', '复核中断']],
  ['pilot.review.unconfirmed', ['review', 'unknown', '复核结果未确认']],
  ['pilot.codex.started', ['codex', 'running', 'Codex 已接手']],
  ['pilot.codex.completed', ['codex', 'success', 'Codex 开发已完成']],
  ['pilot.codex.blocked', ['codex', 'blocked', 'Codex 开发受阻']],
  ['pilot.codex.failed', ['codex', 'failed', 'Codex 开发失败']],
  ['pilot.codex.interrupted', ['codex', 'failed', 'Codex 开发中断']],
  ['pilot.developer.claimed', ['developer', 'unknown', '开发已认领，等待确认接手']],
  ['pilot.developer.started', ['developer', 'running', '开发 Agent 已接手']],
  ['pilot.developer.ready', ['developer', 'unknown', '自检已回传，待独立验收']],
  ['pilot.developer.completed', ['developer', 'success', '开发已交付']],
  ['pilot.developer.blocked', ['developer', 'blocked', '开发 Agent 受阻']],
  ['pilot.developer.failed', ['developer', 'failed', '开发 Agent 执行失败']],
  ['pilot.developer.interrupted', ['developer', 'failed', '开发 Agent 已中断']],
])

const developerActive = ['pilot.developer.claimed', 'pilot.developer.started', 'pilot.developer.ready'] as const
const developerPredecessors = new Map<string, readonly (string | undefined)[]>([
  ['pilot.developer.claimed', [undefined]],
  ['pilot.developer.started', ['pilot.developer.claimed']],
  ['pilot.developer.ready', ['pilot.developer.started']],
  ['pilot.developer.completed', ['pilot.developer.ready']],
  ['pilot.developer.blocked', ['pilot.developer.started']],
  ['pilot.developer.failed', developerActive],
  ['pilot.developer.interrupted', developerActive],
])

const waiting = {
  plan: '分派未确认',
  manager: '未见项目经理回执',
  review: '未见复核回执',
}

const stale: Record<StageKey, string> = {
  plan: '已开始规划，结果未确认',
  manager: waiting.manager,
  review: '已开始复核，结果未确认',
  codex: 'Codex 已接手，结果未确认',
  developer: '开发 Agent 已接手，结果未确认',
}

export function pilotEventName(event: string) {
  const status = statuses.get(event)
  if (status) return stageLabels[status[0]] + ' · ' + status[2]
}

export function pilotProgress(events: LogEvent[], now: number, idleMs: number): PilotProgress | undefined {
  const observed = new Map<StageKey, PilotStage>()
  const acceptedEvents: LogEvent[] = []
  let isPilot = false
  let latest: PilotStage | undefined
  for (const event of events) {
    if (event.role === 'pilot') isPilot = true
    const status = statuses.get(event.event)
    if (!status) continue
    isPilot = true
    const [key, state, label] = status
    if (event.event === 'pilot.review.completed' && observed.get('manager')?.state !== 'success') continue
    const codexEvent = observed.get('codex')?.event?.event
    const developerEvent = observed.get('developer')?.event?.event
    if (key === 'codex') {
      if (developerEvent || observed.get('review')?.state !== 'success' ||
        (state === 'running' ? codexEvent !== undefined : codexEvent !== 'pilot.codex.started')) continue
    } else if (key === 'developer') {
      if (codexEvent || observed.get('review')?.state !== 'success' ||
        !developerPredecessors.get(event.event)?.includes(developerEvent)) continue
    } else if (codexEvent || developerEvent) {
      continue
    }
    if (key === 'manager') observed.delete('review')
    const age = now - Date.parse(event.timestamp)
    const isStale = state === 'running' && !(age >= 0 && age < idleMs)
    latest = { key, name: stageLabels[key], state: isStale ? 'unknown' : state, label: isStale ? stale[key] : label, event }
    observed.set(key, latest)
    acceptedEvents.push(event)
  }
  if (!isPilot) return

  const stages: PilotStage[] = planningStages.map(key => observed.get(key) ?? {
    key, name: stageLabels[key], state: 'unknown', label: waiting[key],
  })
  const execution = observed.get('developer') ?? observed.get('codex')
  if (execution) stages.push(execution)
  const manager = observed.get('manager')
  const current = latest?.event?.event === 'pilot.review.stopped' && manager && manager.state !== 'success'
    ? manager : latest ?? stages[0]
  if (current.state === 'success' && current.key !== 'codex' && current.key !== 'developer') {
    const next = current.key === 'plan' ? stageLabels.manager : stageLabels.review
    const label = current.key === 'review' ? current.label : `等待${next}`
    return { stages, current, state: 'unknown', label, events: acceptedEvents }
  }
  return { stages, current, state: current.state, label: latest ? current.label : '流程未确认', events: acceptedEvents }
}
