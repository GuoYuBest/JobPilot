import type { LogEvent, State } from './trace'

const planningStages = ['plan', 'manager', 'review'] as const
type StageKey = typeof planningStages[number] | 'codex' | 'developer' | 'tester'

export const stageLabels: Record<StageKey, string> = {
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
  // 任务库快照没有事件时间。同轮日志单独供详情与连线取证。
  loggedStages?: readonly PilotStage[]
  current: PilotStage
  events: readonly LogEvent[]
  repairRound: number
  automaticRepairs?: number
  manualRepairs?: number
  unclassifiedRepairs?: number
  repairClaim?: LogEvent
  checkCounts?: string
  checkSummary?: string
  recovery?: string
  audit?: StageStatus & { event: LogEvent }
}

const repairClaims: ReadonlyMap<string, number> = new Map([
  ['pilot.repair.1.claimed', 1],
  ['pilot.repair.2.claimed', 2],
  ['pilot.repair.3.claimed', 3],
])
const repairReview = 'pilot.repair.reviewing'
const repairStop = 'pilot.repair.stopped'
const manual = 'pilot.codex.manual.started'
export const isCodexRepair = (name?: string) => name === codexRepair || name === manual
const repairExhausted = 'pilot.repair.exhausted'
const codexRepair = 'pilot.codex.repair.started'
const mixed = 'pilot.tester.mixed.blocked'
const retryClaim = 'pilot.tester.retry_claimed'
const recoveryClaim = 'pilot.tester.recovery_claimed'
export const isContinuation = (name: string) => name === retryClaim || name === recoveryClaim
export const coverageClaim = 'pilot.coverage.claimed'
const retryUsed = '同候选已续测一次，不能再次续测，请原宿主核实原调用和回执。'
const recoveryConditions = '原宿主须确认原进程及子进程已退出、故障已排除，核对原编号、同一候选树、原检查清单、预算和授权，再明确决定是否续测，最多一次。'
const testingLabel = '正在独立测试'

const checkLabels = { passed: '通过', failed: '失败', unverified: '未核实' }
const checkEvents = new Map<string, keyof typeof checkLabels>([
  ['pilot.tester.check.passed', 'passed'],
  ['pilot.tester.check.failed', 'failed'],
  ['pilot.tester.check.unverified', 'unverified'],
])
const testerWarnings = new Map<string, string>([
  ['pilot.tester.storage.unconfirmed', '证据读写未确认'],
  ['pilot.tester.check.unconfirmed', '检查会话或候选核验异常'],
  ['pilot.tester.communication.unconfirmed', '通信中断或回执协议异常'],
  ['pilot.tester.report.unconfirmed', '回执格式校验失败'],
  ['pilot.tester.receipt.unconfirmed', '回执与签收证据未核实'],
  ['pilot.tester.execution.unconfirmed', '执行或进程退出未确认'],
])

type Block = { phase: 'launch' | 'initial' | 'retry' | 'preflight' | 'tester' | 'audit'; label: string; recovery: string }
const blocks = new Map<string, Block>([
  ['pilot.audit.disabled', { phase: 'audit', label: '只读审查未认领 · 工作台已关闭',
    recovery: '启用工作台后，按原任务和原候选继续审查。' }],
  [mixed, { phase: 'tester', label: '独立测试受阻 · 含已确认失败', recovery: '请宿主先核实已确认失败，不可续测。' }],
  ['pilot.tester.limit.blocked', { phase: 'tester', label: '独立测试受阻 · 超时且时限固定或已达上限', recovery: '不可提时限续测，请宿主核实。' }],
  ['pilot.workflow.preflight.blocked', {
    phase: 'preflight', label: '预检受阻，待宿主核对', recovery: '请宿主按原编号核实检查环境和已有回执。',
  }],
])
for (const [cause, reason, recovery] of [
  ['paths', '路径未通过核验', '核对计划路径与批准范围。'],
  ['permission', '写入权限不足', '核实本轮写入授权和工作台开关。'],
  ['settings', '角色配置不可用', '核对角色、模型和已批准的推理档位。'],
  ['workspace', '工作区占用冲突', '核实原任务状态，确认工作区可用。'],
  ['baseline', '基线不符', '重新核对当前版本和已批准的基线。'],
]) {
  blocks.set(`pilot.launch.${cause}.blocked`, { phase: 'launch', label: `开工受阻 · ${reason}`, recovery })
}
for (const [cause, reason, recovery, afterTest] of [
  ['environment', '环境检查未通过', '恢复检查环境并重新核验。'],
  ['timeout', '检查超时', '核实执行结果和获批时限。', '确认原调用停止并提高超时项的获批时限。'],
  ['tool', '检查工具异常', '确认检查工具恢复可用。', '确认原调用停止且工具恢复可用。'],
  ['stream', '回执断流', '核实原调用状态和回执。', '确认原调用停止、回执通道恢复。'],
  ['evidence', '检查证据不足', '补齐可核验的检查结果。', '先补齐并核实证据，不可直接续测。'],
  ['failed', '断言失败', '修复失败项并重新核验。'],
  ['coverage', '验收映射不足', '补齐验收项与检查的对应关系。'],
]) {
  if (afterTest) blocks.set(`pilot.tester.${cause}.blocked`, {
    phase: 'tester', label: `独立测试受阻 · ${reason}`, recovery: afterTest,
  })
  for (const [phase, name] of [['initial', '首次独测'], ['retry', '续测']] as const) {
    blocks.set(`pilot.preflight.${phase}.${cause}.blocked`, {
      phase, label: `${name}预检受阻 · ${reason}`, recovery: `${name}尚未认领。${recovery}`,
    })
  }
}

// 与阶段日志共享固定顺序，只组合本阶段允许同时发生的原因。
for (const [prefix, causes] of [
  ['pilot.tester', ['evidence', 'limit', 'mixed', 'stream', 'timeout', 'tool']],
  ['pilot.preflight.initial', ['evidence', 'failed', 'stream', 'timeout', 'tool']],
] as const) {
  const groups: string[][] = [[]]
  for (const cause of causes) groups.push(...groups.map(group => [...group, cause]))
  for (const group of groups) {
    if (group.length < 2) continue
    const parts = group.map(cause => blocks.get(`${prefix}.${cause}.blocked`)!)
    const phase = parts[0].phase
    blocks.set(`${prefix}.${group.join('.')}.blocked`, {
      phase,
      label: parts.map((part, i) => i ? part.label.split(' · ')[1] : part.label).join('、'),
      recovery: parts.map((part, i) => i ? part.recovery.replace('首次独测尚未认领。', '') : part.recovery).join(''),
    })
  }
}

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
  ['pilot.codex.ready', ['codex', 'unknown', 'Codex 已送验，待工作台独测']],
  [codexRepair, ['codex', 'running', 'Codex 已接手返修']],
  [manual, ['codex', 'running', 'Codex 已获人工授权接回返修']],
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
  [retryClaim, ['tester', 'unknown', '同候选续测已认领，等待确认接手']],
  [recoveryClaim, ['tester', 'unknown', '同候选恢复续测已认领，等待确认接手']],
  ['pilot.tester.started', ['tester', 'running', testingLabel]],
  ['pilot.tester.passed', ['tester', 'success', '独测已通过，待只读审查']],
  ['pilot.tester.failed', ['tester', 'failed', '独立测试失败']],
  ['pilot.tester.blocked', ['tester', 'blocked', '独立测试受阻']],
  ['pilot.tester.interrupted', ['tester', 'failed', '独立测试已中断']],
])

const testerClaims = ['pilot.tester.claimed', retryClaim, recoveryClaim] as const
const testerActive = [...testerClaims, 'pilot.tester.started'] as const
const recoverable = ['pilot.tester.claimed', 'pilot.tester.started'] as const
const testerPredecessors = new Map<string, readonly (string | undefined)[]>([
  ['pilot.tester.claimed', [undefined]],
  [retryClaim, ['pilot.tester.blocked']],
  [recoveryClaim, recoverable],
  ['pilot.tester.started', testerClaims],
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
  const check = checkEvents.get(event)
  if (check) return `独测已记录一项${checkLabels[check]}结果，整轮待签收`
  const warning = testerWarnings.get(event)
  if (warning) return `独测签收未确认 · ${warning}`
  const block = blocks.get(event)
  if (block) return block.phase === 'tester' ? block.label : `${block.label} · ${block.recovery}`
  const round = repairClaims.get(event)
  if (round) return `开发 Agent · 已认领第 ${round} 轮返修`
  if (event === coverageClaim) return '开发 Agent · 已认领同轮补测'
  if (event === repairReview) return '总控 Agent · 核对返修依据'
  if (event === repairStop) return '总控 Agent · 已停止自动返修'
  if (event === repairExhausted) return '总控 Agent · 三轮返修额度已用尽'
  const audit = auditStatuses.get(event)
  if (audit) return audit.label
  const status = statuses.get(event)
  if (status) return stageLabels[status[0]] + ' · ' + status[2]
}

export function pilotRoundEvents({ events, repairClaim }: PilotProgress): readonly LogEvent[] {
  for (let i = events.length - 1; i >= 0; i--) {
    if (events[i] === repairClaim || events[i].event === coverageClaim) return events.slice(i)
  }
  return events
}

export function pilotRepairLabel({
  repairRound, automaticRepairs, manualRepairs, unclassifiedRepairs,
}: PilotProgress) {
  if (!repairRound) return
  if (!manualRepairs && !unclassifiedRepairs) return `第 ${repairRound} 轮返修`
  const parts = []
  if (automaticRepairs !== undefined) parts.push(`自动返修 ${automaticRepairs} 轮`)
  if (manualRepairs !== undefined) parts.push(`人工授权 ${manualRepairs} 次`)
  if (unclassifiedRepairs) parts.push(`历史未分类 ${unclassifiedRepairs} 轮`)
  return parts.join(' · ')
}

export function pilotTesterEvents(roundEvents: readonly LogEvent[]): readonly LogEvent[] {
  const tests = roundEvents.filter(row => row.event.startsWith('pilot.tester.'))
  const retry = tests.findIndex(row => isContinuation(row.event))
  return retry < 0 ? tests : tests.slice(retry)
}

export function pilotProgress(events: LogEvent[], now: number, idleMs: number): PilotProgress | undefined {
  const isRecent = (event: LogEvent) => {
    const age = now - Date.parse(event.timestamp)
    return age >= 0 && age < idleMs
  }
  const observed = new Map<StageKey, PilotStage>()
  const acceptedEvents: LogEvent[] = []
  let isPilot = false
  let latest: PilotStage | undefined
  let repairRound = 0
  let manualRepairs = 0
  let repairClaim: LogEvent | undefined
  let repairControl: LogEvent | undefined
  let audit: LogEvent | undefined
  let auditRequired = false
  let testerRetried = false
  const warnings = new Set<string>()
  let checks: Record<keyof typeof checkLabels, number> | undefined
  let canResubmit = false
  for (const event of events) {
    if (event.role === 'pilot') isPilot = true
    const activeDeveloper = observed.get('developer')?.event
    const developerEvent = activeDeveloper && (activeDeveloper === repairClaim || activeDeveloper.event === coverageClaim)
      ? 'pilot.developer.claimed' : activeDeveloper?.event
    const codexEvent = observed.get('codex')?.event?.event
    const ready = developerEvent === 'pilot.developer.ready' || codexEvent === 'pilot.codex.ready'
    const test = observed.get('tester')
    const result = test?.event?.event
    const testerEvent = result && /^pilot\.tester\.(?:(?:tool|stream|timeout)\.)+blocked$/.test(result)
      ? 'pilot.tester.blocked' : result
    // 逐项记录和异常都不替代原认领、接手或正式签收。
    const check = checkEvents.get(event.event)
    const warning = testerWarnings.get(event.event)
    if (check || warning) {
      if (!ready || !test || !testerActive.some(active => active === testerEvent)) continue
      if (check) {
        if (testerEvent !== 'pilot.tester.started') continue
        checks ??= { passed: 0, failed: 0, unverified: 0 }
        checks[check]++
        if (isRecent(event)) {
          test.state = 'running'
          test.label = testingLabel
        }
      }
      if (warning) warnings.add(warning)
      auditRequired = true
      acceptedEvents.push(event)
      continue
    }
    const hasDefect = testerEvent === 'pilot.tester.failed' || audit?.event === 'pilot.audit.defects'
    const repairStopped = repairControl?.event === repairStop || repairControl?.event === repairExhausted
    const block = blocks.get(event.event)
    if (block && block.phase !== 'tester') {
      if (block.phase === 'audit') {
        if (!ready || testerEvent !== 'pilot.tester.passed' || (audit && audit.event !== 'pilot.audit.blocked')) continue
        auditRequired = true
      } else if (block.phase === 'launch') {
        const awaitingLaunch = (!codexEvent && !developerEvent && latest?.state === 'success') ||
          developerEvent === 'pilot.developer.claimed' || codexEvent === 'pilot.codex.started' ||
          isCodexRepair(codexEvent) || (ready && canResubmit)
        const manualCheck = codexEvent === 'pilot.codex.ready' && repairRound >= repairClaims.size &&
          (event.event === 'pilot.launch.permission.blocked' || event.event === 'pilot.launch.settings.blocked')
        const canRepair = !repairStopped && repairRound < repairClaims.size
        if (!awaitingLaunch && !(ready && hasDefect && (canRepair || manualCheck))) continue
      } else {
        const recovering = block.phase === 'retry' && recoverable.some(active => active === testerEvent)
        if (!ready || testerRetried || (testerEvent && testerEvent !== 'pilot.tester.blocked' && !recovering)) continue
        if (block.phase === 'initial' && testerEvent) continue
        if (block.phase === 'retry' && !testerEvent) continue
        if (codexEvent && block.phase === 'initial' && event.event.includes('.failed.')) canResubmit = true
        auditRequired = true
      }
      // 预检和开工检查没有角色回执，保持原节点和认领条件。
      acceptedEvents.push(event)
      continue
    }
    const nextAudit = auditStatuses.get(event.event)
    if (nextAudit) {
      if (ready && testerEvent === 'pilot.tester.passed' && nextAudit.after.includes(audit?.event)) {
        audit = event
        auditRequired = true
        acceptedEvents.push(event)
      }
      continue
    }
    // 旧送验失败和人工释放沿用开发事件。
    const failed = event.event === 'pilot.codex.failed' || event.event === 'pilot.developer.failed'
    if ((codexEvent === 'pilot.codex.ready' || isCodexRepair(codexEvent)) && (failed || event.event === 'pilot.developer.interrupted')) {
      if (testerActive.some(active => active === testerEvent)) continue
      latest = { key: 'codex', name: stageLabels.codex, state: 'failed', event,
        label: failed ? 'Codex 开发失败' : isCodexRepair(codexEvent) ? 'Codex 返修已中断' : 'Codex 送验已中断' }
      observed.set('codex', latest)
      acceptedEvents.push(event)
      continue
    }
    const directRepair = isCodexRepair(event.event)
    if (event.event === coverageClaim) {
      // 补测须有同一候选的独测通过、审查受阻和新认领。计量本身不能推进流程。
      if (codexEvent || !ready || testerEvent !== 'pilot.tester.passed' || audit?.event !== 'pilot.audit.blocked') continue
      audit = undefined
      observed.delete('tester')
      testerRetried = false
      checks = undefined
      latest = { key: 'developer', name: stageLabels.developer, state: 'unknown', label: '补测已认领，等待确认接手', event }
      observed.set('developer', latest)
      acceptedEvents.push(event)
      continue
    }
    const nextRound = directRepair ? repairRound + 1 : repairClaims.get(event.event)
    if (nextRound || event.event === repairReview || event.event === repairStop || event.event === repairExhausted) {
      const authorized = event.event === manual
      if (!ready || !hasDefect || (repairStopped && !authorized)) continue
      if (event.event !== repairExhausted && directRepair !== !!codexEvent) continue
      if (nextRound) {
        if (nextRound !== repairRound + 1 || (nextRound > repairClaims.size) !== authorized) continue
        repairRound = nextRound
        if (authorized) manualRepairs++
        repairClaim = event
        repairControl = undefined
        audit = undefined
        observed.delete('tester')
        testerRetried = false
        checks = undefined
        if (!directRepair) {
          latest = { key: 'developer', name: stageLabels.developer, state: 'unknown', label: '返修已认领，等待确认接手', event }
          observed.set('developer', latest)
          acceptedEvents.push(event)
          continue
        }
      } else {
        if (repairControl?.event === event.event ||
          (event.event === repairExhausted) !== (repairRound >= repairClaims.size)) continue
        repairControl = event
        acceptedEvents.push(event)
        continue
      }
    }
    const name = block ? 'pilot.tester.blocked' : event.event
    const status = statuses.get(name)
    if (!status) continue
    const [key, state, label] = status
    if (key !== 'tester') isPilot = true
    if (event.event === 'pilot.review.completed' && observed.get('manager')?.state !== 'success') continue
    if (key === 'codex') {
      if (developerEvent || observed.get('review')?.state !== 'success') continue
      if (event.event === 'pilot.codex.started') {
        if (codexEvent) continue
      } else if (event.event === 'pilot.codex.ready' && codexEvent === event.event) {
        if (!canResubmit) continue
      } else if (event.event === 'pilot.codex.completed') {
        // 旧直连仅有接手和交付事件。进入送验流程后须本轮独测和审查都通过。
        if (codexEvent !== 'pilot.codex.started' &&
          !(ready && testerEvent === 'pilot.tester.passed' && audit?.event === 'pilot.audit.passed')) continue
      } else if (!directRepair && codexEvent !== 'pilot.codex.started' && !isCodexRepair(codexEvent)) continue
    } else if (key === 'developer') {
      if (codexEvent || observed.get('review')?.state !== 'success' ||
        !developerPredecessors.get(event.event)?.includes(developerEvent)) continue
      if (testerActive.some(active => active === testerEvent)) continue
      if (event.event === 'pilot.developer.completed' &&
        ((testerEvent && testerEvent !== 'pilot.tester.passed') || (auditRequired && audit?.event !== 'pilot.audit.passed'))) continue
    } else if (key === 'tester') {
      if (!ready || !testerPredecessors.get(name)?.includes(testerEvent)) continue
      if (isContinuation(event.event)) {
        if (testerRetried) continue
        testerRetried = true
        if (event.event === recoveryClaim) auditRequired = true
        checks = undefined
      }
      warnings.clear()
    } else if (codexEvent || developerEvent) {
      continue
    }
    if (key === 'manager') observed.delete('review')
    canResubmit = false
    const isStale = state === 'running' && !isRecent(event)
    latest = { key, name: stageLabels[key], state: isStale ? 'unknown' : state, label: isStale ? stale[key] : label, event }
    if (name === 'pilot.tester.blocked') {
      latest.label = block?.label ?? label
      if (testerRetried) latest.label = latest.label.replace('独立测试', '续测')
    }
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
  if (tester && execution?.event?.event.endsWith('.ready'))
    execution.label = execution.key === 'codex' ? 'Codex 已送验' : '自检已回传'
  const manager = observed.get('manager')
  const current = latest?.event?.event === 'pilot.review.stopped' && manager && manager.state !== 'success'
    ? manager : latest ?? stages[0]
  const ended = execution?.state === 'failed' || execution?.state === 'success'
  if (ended && audit?.event.match(/claimed$|started$/)) audit = undefined
  const auditStatus = audit && auditStatuses.get(audit.event)
  const staleAudit = audit?.event === 'pilot.audit.started' && !isRecent(audit)
  const auditEvidence = audit && auditStatus && {
    event: audit, state: staleAudit ? 'unknown' as const : auditStatus.state,
    label: staleAudit ? '只读审查结果未确认' : ended && audit.event === 'pilot.audit.passed' ? '只读审查已通过' : auditStatus.label,
  }
  if (tester?.state === 'success' && (auditEvidence || execution?.state === 'failed')) tester.label = '独测已通过'
  const checkCounts = checks && `本次已记录 ${checks.passed + checks.failed + checks.unverified} 项` +
    ` · 通过 ${checks.passed} · 失败 ${checks.failed} · 未核实 ${checks.unverified}`
  const checkSummary = checkCounts && checkCounts +
    (tester?.event?.event === 'pilot.tester.started' ? ' · 整轮待签收' : '')
  const progress = { stages, current, events: acceptedEvents, repairRound, repairClaim,
    automaticRepairs: repairRound - manualRepairs, manualRepairs, audit: auditEvidence, checkCounts, checkSummary }
  const block = blocks.get(acceptedEvents.at(-1)?.event ?? '')
  if (block?.phase === 'launch' && current === tester && execution?.key === 'codex' && repairRound >= repairClaims.size)
    return { ...progress, state: 'blocked', label: block.label.replace('开工', '人工接回'),
      recovery: block.recovery + '接回须核实本次人工授权。' }
  const recovering = block?.phase === 'retry' && recoverable.some(active => active === current.event?.event)
  if ((warnings.size || recovering) && current.event?.event === 'pilot.tester.started') {
    current.state = 'unknown'
    current.label = stale.tester
  }
  if (block && block.phase !== 'tester') {
    return { ...progress, state: 'blocked', recovery: block.recovery + (recovering ? recoveryConditions : ''),
      label: current.key === 'codex' ? block.label.replace('开工', '送验') : block.label }
  }
  if (warnings.size) return { ...progress, state: 'unknown', label: `独测签收未确认 · ${[...warnings].join('、')}`,
    recovery: testerRetried ? retryUsed : recoveryConditions }
  if (current.event?.event === 'pilot.tester.started' && current.state === 'unknown')
    return { ...progress, state: 'unknown', label: current.label,
      recovery: testerRetried ? retryUsed : '请原宿主核实原调用和回执，静默不能确认进程已退出。' }
  if (current === tester && current.state === 'blocked')
    return { ...progress, state: 'blocked', label: current.label,
      recovery: testerRetried ? '同候选已续测一次，不能再次续测。' + (block?.recovery ?? '请宿主核实原记录。')
        : block && block.recovery + '各受阻项均须满足恢复条件。' }
  if (repairControl && current.key === 'tester') {
    const auditFailed = audit?.event === 'pilot.audit.defects'
    if (repairControl.event === repairExhausted)
      return { ...progress, state: 'blocked', label: (repairClaim?.event === manual ? '人工授权' : '三轮') +
        (auditFailed ? '返修后审查仍发现缺陷，等待人工处理' : '返修后独测仍失败，等待人工处理') }
    if (repairControl.event === repairStop) return { ...progress, state: 'blocked', label: '总控已停止返修' }
    if (isRecent(repairControl)) return { ...progress, state: 'running', label: auditFailed
      ? '总控正在核对审查缺陷' : '总控正在核对独测失败' }
    return { ...progress, state: 'unknown', label: '返修决定未确认' }
  }
  if (auditEvidence && current.key === 'tester')
    return { ...progress, state: auditEvidence.state, label: auditEvidence.label }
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
