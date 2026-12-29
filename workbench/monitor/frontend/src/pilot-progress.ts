import type { LogEvent, State } from './trace'

const planningStages = ['plan', 'manager', 'review'] as const
type StageKey = typeof planningStages[number] | 'codex' | 'developer' | 'tester'

const stageLabels: Record<StageKey, string> = {
  plan: '接收与分派',
  manager: '项目经理',
  review: '规划复核',
  codex: 'Codex 直连',
  developer: '开发 Agent',
  tester: '测试 Agent',
}

type StageStatus = { state: State; label: string }
type PilotStage = StageStatus & { key: StageKey; name: string; event?: LogEvent }
export type PilotProgress = StageStatus & {
  stages: PilotStage[]
  current: PilotStage
  events: readonly LogEvent[]
  repairRound: number
  repairClaim?: LogEvent
}

const repairClaims: ReadonlyMap<string, number> = new Map([
  ['pilot.repair.1.claimed', 1],
  ['pilot.repair.2.claimed', 2],
  ['pilot.repair.3.claimed', 3],
])
const repairReview = 'pilot.repair.reviewing'
const repairStop = 'pilot.repair.stopped'
const repairExhausted = 'pilot.repair.exhausted'
const auditStatuses = new Map<string, StageStatus & { after: (string | undefined)[] }>([
  ['pilot.audit.claimed', { state: 'unknown', label: '只读审查已认领，等待确认接手', after: [undefined] }],
  ['pilot.audit.retry_claimed', { state: 'unknown', label: '同候选只读续审已认领，等待确认接手', after: ['pilot.audit.blocked'] }],
  ['pilot.audit.started', { state: 'running', label: '正在只读审查', after: ['pilot.audit.claimed', 'pilot.audit.retry_claimed'] }],
  ['pilot.audit.passed', { state: 'unknown', label: '只读审查已通过，待交付', after: ['pilot.audit.started'] }],
  ['pilot.audit.blocked', { state: 'blocked', label: '只读审查受阻', after: ['pilot.audit.started'] }],
  ['pilot.audit.defects', { state: 'failed', label: '只读审查发现缺陷', after: ['pilot.audit.started'] }],
])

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
  ['pilot.tester.claimed', ['tester', 'unknown', '独测已认领，等待确认接手']],
  ['pilot.tester.retry_claimed', ['tester', 'unknown', '同候选续测已认领，等待确认接手']],
  ['pilot.tester.started', ['tester', 'running', '正在独立测试']],
  ['pilot.tester.passed', ['tester', 'success', '独测已通过，待只读审查']],
  ['pilot.tester.failed', ['tester', 'failed', '独立测试失败']],
  ['pilot.tester.blocked', ['tester', 'blocked', '独立测试受阻']],
  ['pilot.tester.interrupted', ['tester', 'failed', '独立测试已中断']],
])

const testerActive = ['pilot.tester.claimed', 'pilot.tester.retry_claimed', 'pilot.tester.started'] as const
const testerPredecessors = new Map<string, readonly (string | undefined)[]>([
  ['pilot.tester.claimed', [undefined]],
  ['pilot.tester.retry_claimed', ['pilot.tester.blocked']],
  ['pilot.tester.started', ['pilot.tester.claimed', 'pilot.tester.retry_claimed']],
  ['pilot.tester.passed', ['pilot.tester.started']],
  ['pilot.tester.failed', testerActive],
  ['pilot.tester.blocked', ['pilot.tester.started']],
  ['pilot.tester.interrupted', testerActive],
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
  tester: '独测已开始，结果未确认',
}

export function pilotEventName(event: string) {
  const round = repairClaims.get(event)
  if (round) return `开发 Agent · 已认领第 ${round} 轮返修`
  if (event === repairReview) return '总控 Agent · 核对返修依据'
  if (event === repairStop) return '总控 Agent · 已停止自动返修'
  if (event === repairExhausted) return '总控 Agent · 三轮返修额度已用尽'
  const audit = auditStatuses.get(event)
  if (audit) return audit.label
  const status = statuses.get(event)
  if (status) return stageLabels[status[0]] + ' · ' + status[2]
}

export function pilotRoundEvents({ events, repairClaim }: PilotProgress): readonly LogEvent[] {
  return repairClaim ? events.slice(events.indexOf(repairClaim)) : events
}

export function pilotProgress(events: LogEvent[], now: number, idleMs: number): PilotProgress | undefined {
  const observed = new Map<StageKey, PilotStage>()
  const acceptedEvents: LogEvent[] = []
  let isPilot = false
  let latest: PilotStage | undefined
  let repairRound = 0
  let repairClaim: LogEvent | undefined
  let repairControl: LogEvent | undefined
  let audit: LogEvent | undefined
  let auditRequired = false
  let testerRetried = false
  for (const event of events) {
    if (event.role === 'pilot') isPilot = true
    const activeDeveloper = observed.get('developer')?.event
    const developerEvent = repairClaim && activeDeveloper === repairClaim ? 'pilot.developer.claimed' : activeDeveloper?.event
    const testerEvent = observed.get('tester')?.event?.event
    const nextAudit = auditStatuses.get(event.event)
    if (nextAudit) {
      if (developerEvent === 'pilot.developer.ready' && testerEvent === 'pilot.tester.passed' &&
        nextAudit.after.includes(audit?.event)) {
        audit = event
        auditRequired = true
        acceptedEvents.push(event)
      }
      continue
    }
    const nextRound = repairClaims.get(event.event)
    if (nextRound || event.event === repairReview || event.event === repairStop || event.event === repairExhausted) {
      if (developerEvent !== 'pilot.developer.ready' ||
        (testerEvent !== 'pilot.tester.failed' && audit?.event !== 'pilot.audit.defects') ||
        repairControl?.event === repairStop || repairControl?.event === repairExhausted) continue
      if (nextRound) {
        if (nextRound !== repairRound + 1) continue
        repairRound = nextRound
        repairClaim = event
        repairControl = undefined
        audit = undefined
        latest = { key: 'developer', name: stageLabels.developer, state: 'unknown', label: '返修已认领，等待确认接手', event }
        observed.set('developer', latest)
        observed.delete('tester')
        testerRetried = false
      } else {
        if (repairControl?.event === event.event ||
          (event.event === repairExhausted) !== (repairRound === repairClaims.size)) continue
        repairControl = event
      }
      acceptedEvents.push(event)
      continue
    }
    const status = statuses.get(event.event)
    if (!status) continue
    const [key, state, label] = status
    if (key !== 'tester') isPilot = true
    if (event.event === 'pilot.review.completed' && observed.get('manager')?.state !== 'success') continue
    const codexEvent = observed.get('codex')?.event?.event
    if (key === 'codex') {
      if (developerEvent || observed.get('review')?.state !== 'success' ||
        (state === 'running' ? codexEvent !== undefined : codexEvent !== 'pilot.codex.started')) continue
    } else if (key === 'developer') {
      if (codexEvent || observed.get('review')?.state !== 'success' ||
        !developerPredecessors.get(event.event)?.includes(developerEvent)) continue
      if (testerActive.some(active => active === testerEvent)) continue
      if (event.event === 'pilot.developer.completed' &&
        ((testerEvent && testerEvent !== 'pilot.tester.passed') || (auditRequired && audit?.event !== 'pilot.audit.passed'))) continue
    } else if (key === 'tester') {
      if (developerEvent !== 'pilot.developer.ready' ||
        !testerPredecessors.get(event.event)?.includes(testerEvent)) continue
      if (event.event === 'pilot.tester.retry_claimed') {
        if (testerRetried) continue
        testerRetried = true
      }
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
  const tester = observed.get('tester')
  if (tester) stages.push(tester)
  const manager = observed.get('manager')
  const current = latest?.event?.event === 'pilot.review.stopped' && manager && manager.state !== 'success'
    ? manager : latest ?? stages[0]
  const progress = { stages, current, events: acceptedEvents, repairRound, repairClaim }
  if (repairControl && current.key === 'tester') {
    const auditFailed = audit?.event === 'pilot.audit.defects'
    if (repairControl.event === repairExhausted)
      return { ...progress, state: 'blocked', label: auditFailed
        ? '三轮返修后审查仍发现缺陷，等待人工处理' : '三轮返修后独测仍失败，等待人工处理' }
    if (repairControl.event === repairStop) return { ...progress, state: 'blocked', label: '总控已停止返修' }
    const age = now - Date.parse(repairControl.timestamp)
    if (age >= 0 && age < idleMs) return { ...progress, state: 'running', label: auditFailed
      ? '总控正在核对审查缺陷' : '总控正在核对独测失败' }
    return { ...progress, state: 'unknown', label: '返修决定未确认' }
  }
  const auditStatus = audit && auditStatuses.get(audit.event)
  if (audit && auditStatus && current.key === 'tester') {
    const age = now - Date.parse(audit.timestamp)
    if (audit.event === 'pilot.audit.started' && !(age >= 0 && age < idleMs)) {
      return { ...progress, state: 'unknown', label: '只读审查结果未确认' }
    }
    return { ...progress, state: auditStatus.state, label: auditStatus.label }
  }
  if (current.key === 'tester' && current.state === 'success') {
    return { ...progress, state: 'unknown', label: current.label }
  }
  if (current.state === 'success' && current.key !== 'codex' && current.key !== 'developer') {
    const next = current.key === 'plan' ? stageLabels.manager : stageLabels.review
    const label = current.key === 'review' ? current.label : `等待${next}`
    return { ...progress, state: 'unknown', label }
  }
  return { ...progress, state: current.state, label: latest ? current.label : '流程未确认' }
}
