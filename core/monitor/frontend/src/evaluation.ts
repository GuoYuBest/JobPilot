import { failureGroup } from './quality.ts'
import { isRequestId } from './request-link.ts'
import { isObject } from './workflow.ts'

export const outcomes = {
  verified: '测试与审查通过', routed: '分派完成', failed: '失败', blocked: '受阻',
  waiting: '等待确认', unknown: '待核实', cancelled: '已取消',
}
export const scopes = {
  execution: '执行请求', development: '仅开发任务', discussion: '讨论', draft: '草案', all: '全部请求',
}
export const evidenceLabels = {
  confirmed: '已核验交付', pending: '待入口核验', missing: '缺任务快照', unavailable: '快照读取异常',
  plan: '缺有效计划', development: '缺开发自检', repair: '修复证据不完整', testing: '缺独立测试通过记录',
  review: '缺审查通过记录', task: '任务未完成', log: '监测证据不完整',
}
type Delivery = {
  status: keyof typeof evidenceLabels; revision: number | null
  commit_id: string | null; confirmed_at: string | null
}
export type Scope = keyof typeof scopes
export type RoleUsage = {
  role: string; calls: number; timed: number; chain_ms: number; last_ms: number | null
  tokens: number | null; turns: number; reported: number
}
type Tool = {
  name: string; success: number; failed: number; pending: number; repeated: number
  reasons: Record<string, number>
}
export type Score = {
  request_id: string; started: string; build_id: string | null
  intent: 'execution' | 'discussion' | 'draft' | 'other'; outcome: keyof typeof outcomes
  developer: boolean; first_pass: boolean | null; elapsed_ms: number | null
  delivery?: Delivery | null
  tokens: number | null; returns: number; repairs: number; repair_tokens: number | null
  roles: RoleUsage[]; tools: Tool[]; events: number
}
type Benchmark = {
  suite: string; started: string; build_id: string | null; elapsed_ms: number
  groups: { name: string; passed: number; total: number }[]
}
export const stateNames = {
  routed: '分派完成', clarify: '等待确认', unavailable: '受阻', error: '异常', unknown: '未知',
}
type Branches = (keyof typeof stateNames)[][]
export type CaseScore = {
  name: string; group: string; expected: Branches; observed: Branches
  assertions: boolean; matched: boolean
}
export type Experiment = Omit<Benchmark, 'groups'> & { sdk_version: string; cases: CaseScore[] }
export type Evaluation = {
  refreshed: string; skipped: number; fragments: number; retained: number
  requests: Score[]; benchmarks: Benchmark[]
  langsmith_runs?: Experiment[]
}

function number(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0
}
function nullable(value: unknown) {
  return value === null || number(value)
}
function date(value: unknown) {
  return typeof value === 'string' && Number.isFinite(Date.parse(value))
}
function build(value: unknown) {
  return value === null || (typeof value === 'string' && /^[0-9a-f]{16}$/.test(value))
}

function branches(value: unknown): value is Branches {
  return Array.isArray(value) && value.every(branch => Array.isArray(branch)
    && branch.every(state => typeof state === 'string' && Object.hasOwn(stateNames, state)))
}

function isExperiment(run: unknown): run is Experiment {
  if (!isObject(run) || !date(run.started) || !build(run.build_id) || !number(run.elapsed_ms)
    || typeof run.suite !== 'string' || !/^workflow-v\d+$/.test(run.suite)
    || typeof run.sdk_version !== 'string' || !/^\d+\.\d+\.\d+$/.test(run.sdk_version)
    || !Array.isArray(run.cases) || !run.cases.length) return false
  const names = new Set<string>()
  for (const row of run.cases) {
    if (!isObject(row) || typeof row.name !== 'string' || !/^[一-龥]{2,32}$/.test(row.name)
      || names.has(row.name) || typeof row.group !== 'string' || !/^[一-龥]{2,16}$/.test(row.group)
      || !branches(row.expected) || !row.expected.length || row.expected.some(b => !b.length)
      || !branches(row.observed) || typeof row.assertions !== 'boolean'
      || row.matched !== (JSON.stringify(row.observed) === JSON.stringify(row.expected))) return false
    names.add(row.name)
  }
  return true
}

export function comparableRuns(runs: Experiment[], current: Experiment) {
  return runs.slice(runs.indexOf(current) + 1).filter(other =>
    other.suite === current.suite && other.cases.length === current.cases.length &&
    current.cases.every(row => other.cases.some(old => row.name === old.name
      && row.group === old.group && JSON.stringify(row.expected) === JSON.stringify(old.expected))))
}

export function passed(row: CaseScore) {
  return row.assertions && row.matched
}

function validDelivery(item: Record<string, unknown>) {
  const data = item.delivery
  if (data == null) return true
  if (!isObject(data) || !item.developer || item.intent !== 'execution' ||
    typeof data.status !== 'string' || !Object.hasOwn(evidenceLabels, data.status)) return false
  if (data.revision !== null && (!Number.isSafeInteger(data.revision) || Number(data.revision) < 1)) return false
  if (data.status === 'confirmed') {
    return item.outcome === 'verified' && data.revision !== null && date(data.confirmed_at)
      && typeof data.commit_id === 'string' && /^[0-9a-f]{40}$/.test(data.commit_id)
  }
  return data.commit_id === null && data.confirmed_at === null
    && (data.status !== 'pending' || (item.outcome === 'verified' && data.revision !== null))
}

export function isEvaluation(data: unknown): data is Evaluation {
  return isObject(data) && date(data.refreshed) && [data.skipped, data.fragments, data.retained].every(number)
    && Array.isArray(data.requests) && data.requests.every((item: unknown) =>
      isObject(item) && typeof item.request_id === 'string' && isRequestId(item.request_id)
      && date(item.started) && build(item.build_id) && typeof item.developer === 'boolean' && validDelivery(item)
      && typeof item.outcome === 'string' && Object.hasOwn(outcomes, item.outcome)
      && typeof item.intent === 'string' && ['execution','discussion','draft','other'].includes(item.intent)
      && (item.first_pass === null || typeof item.first_pass === 'boolean')
      && [item.elapsed_ms, item.tokens, item.repair_tokens].every(nullable)
      && [item.returns, item.repairs, item.events].every(number)
      && Array.isArray(item.roles) && item.roles.every((role: unknown) =>
        isObject(role) && typeof role.role === 'string' && nullable(role.tokens) && nullable(role.last_ms)
        && [role.calls, role.timed, role.chain_ms, role.turns, role.reported].every(number))
      && Array.isArray(item.tools) && item.tools.every((tool: unknown) =>
        isObject(tool) && typeof tool.name === 'string' && isObject(tool.reasons)
        && [tool.success, tool.failed, tool.pending, tool.repeated, ...Object.values(tool.reasons)].every(number)
        && Object.values(tool.reasons).reduce<number>((sum, n) => sum + Number(n), 0) === tool.failed))
    && (data.langsmith_runs === undefined ||
      (Array.isArray(data.langsmith_runs) && data.langsmith_runs.every(isExperiment)))
    && Array.isArray(data.benchmarks) && data.benchmarks.every((run: unknown) =>
      isObject(run) && date(run.started) && build(run.build_id) && typeof run.suite === 'string'
      && number(run.elapsed_ms) && Array.isArray(run.groups) && run.groups.length > 0
      && run.groups.every((g: unknown) => isObject(g) && typeof g.name === 'string'
        && number(g.passed) && number(g.total) && g.total > 0 && g.passed <= g.total))
}

export async function readEvaluation(signal: AbortSignal) {
  const response = await fetch('/api/evaluation', {
    method: 'GET', mode: 'same-origin', cache: 'no-store', redirect: 'error', signal,
  })
  if (!response.ok) throw Error('评测不可用')
  const data: unknown = await response.json()
  if (!isEvaluation(data)) throw Error('评测数据格式错误')
  return data
}

export function selectScores(rows: Score[], scope: Scope) {
  if (scope === 'all') return rows
  return rows.filter(r => scope === 'development' ? r.intent === 'execution' && r.developer : r.intent === scope)
}

export function byPeriod(rows: Score[], mode: 'date' | 'version') {
  const groups = new Map<string, Score[]>()
  for (const row of rows) {
    const label = mode === 'date' ? row.started.slice(0, 10) : row.build_id ?? '版本未知'
    const group = groups.get(label)
    if (group) group.push(row)
    else groups.set(label, [row])
  }
  return groups
}

function add(previous: number | null, next: number | null) {
  return next == null ? previous : (previous ?? 0) + next
}

export function summarizeScores(rows: Score[]) {
  const roles = new Map<string, RoleUsage>()
  const tools = new Map<string, Tool>()
  const reasons = new Map<string, number>()
  const counts = { checks: 0, empty: 0, unknown: 0, errors: 0 }
  const states: Record<Score['outcome'], number> = {
    verified: 0, routed: 0, failed: 0, blocked: 0, waiting: 0, cancelled: 0, unknown: 0,
  }
  const times: number[] = []
  const evidence = new Map<Delivery['status'], number>()
  let developmentTokens = 0, missingUsage = 0
  let development = 0, pass = 0, judged = 0, returned = 0, repairs = 0, withUsage = 0
  let tokens: number | null = null, repairTokens: number | null = null
  let success = 0, failed = 0, pending = 0, repeated = 0
  for (const row of rows) {
    states[row.outcome]++
    if (row.intent === 'execution' && row.developer) {
      development++
      if (row.tokens == null) missingUsage++
      else developmentTokens += row.tokens
      if (row.delivery) {
        const key = row.delivery.status
        evidence.set(key, (evidence.get(key) ?? 0) + 1)
      }
    }
    if (row.elapsed_ms != null) times.push(row.elapsed_ms)
    if (row.first_pass != null) judged++
    if (row.first_pass) pass++
    if (row.tokens != null) withUsage++
    tokens = add(tokens, row.tokens)
    repairTokens = add(repairTokens, row.repair_tokens)
    returned += row.returns
    repairs += row.repairs
    for (const entry of row.roles) {
      const role = roles.get(entry.role)
      if (!role) roles.set(entry.role, { ...entry })
      else {
        role.calls += entry.calls
        role.timed += entry.timed
        role.chain_ms += entry.chain_ms
        role.turns += entry.turns
        role.reported += entry.reported
        role.tokens = add(role.tokens, entry.tokens)
      }
    }
    for (const tool of row.tools) {
      const group = tools.get(tool.name) ?? { name: tool.name, success: 0, failed: 0, pending: 0, repeated: 0, reasons: {} }
      success += tool.success
      failed += tool.failed
      pending += tool.pending
      repeated += tool.repeated
      group.success += tool.success
      group.failed += tool.failed
      group.pending += tool.pending
      group.repeated += tool.repeated
      for (const [reason, n] of Object.entries(tool.reasons)) {
        counts[failureGroup(reason)] += n
        reasons.set(reason, (reasons.get(reason) ?? 0) + n)
        group.reasons[reason] = (group.reasons[reason] ?? 0) + n
      }
      tools.set(tool.name, group)
    }
  }
  times.sort((a,b) => a-b)
  const mid = Math.floor(times.length / 2)
  const median = !times.length ? null : times.length % 2 ? times[mid] : (times[mid-1]+times[mid])/2
  const p95 = times[Math.ceil(times.length * 0.95) - 1] ?? null
  const routed = states.verified + states.routed
  const delivered = evidence.get('confirmed') ?? 0
  const covered = [...evidence.values()].reduce((a,b) => a+b,0)
  return {
    evidence, delivered, covered, missingUsage,
    perDelivery: delivered && !missingUsage && development === covered
      && !evidence.has('unavailable') && !evidence.has('missing')
      ? Math.round(developmentTokens / delivered) : null,
    states, development, pass, judged, routed, returned, repairs, repairTokens, tokens, withUsage, counts,
    closed: routed + states.failed + states.blocked, success, failed, pending, repeated,
    finished: success + failed, median, p95, timed: times.length,
    roles: [...roles.values()].sort((a,b) => b.chain_ms - a.chain_ms),
    reasons: [...reasons].sort((a,b) => b[1]-a[1]),
    tools: [...tools.values()].sort((a,b) => b.failed - a.failed || b.success - a.success),
  }
}

export function ratio(n: number, d: number) {
  return d ? (100*n/d).toFixed(1) + '%' : '—'
}
