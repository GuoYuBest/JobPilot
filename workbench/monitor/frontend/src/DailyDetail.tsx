import { Fragment, useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { BookOpen, CheckCircle2, ChartNoAxesCombined, LayoutList, ExternalLink } from 'lucide-react'
import { readDailyDetail, type DailyCall, type DailyDetailData } from './daily-detail'
import type { DailyTask } from './daily-report'
import { ToolDetails } from './DispatchDetails'
import { phaseNames, timingSteps } from './dispatch'
import { evidenceLabels, ratio } from './evaluation'
import { stamp, time } from './EvaluationParts'
import { skipGroups } from './gemma-skips'
import { formatCount, roleName } from './labels'
import { stageKeys, stages } from './model-settings'
import { requestHash } from './request-link'
import { receiptKinds, stopReasons, taskPhases, taskStatuses } from './task-api'
import { useTaskRead } from './use-task-read'

const views = [
  ['overview', '概览', LayoutList], ['usage', '用量明细', ChartNoAxesCombined],
  ['assist', '辅助记录', BookOpen], ['delivery', '交付验收', CheckCircle2],
] as const
const missing = '未记录'
const amount = (n: number | null | undefined) => n == null ? missing : formatCount(n)
const duration = (n: number | null | undefined) => n == null ? missing : time(n)
const sum = (a: number | null, b: number | null) => a === null || b === null ? null : a + b
const subtract = (a: number | null, b: number | null) => a === null || b === null ? null : a - b
const yesNo = (flag: boolean | null) => flag === null ? missing : flag ? '是' : '否'
const developer = (role: string | null) => role === null ? missing : roleName(role)
const taskStatus = (task: DailyTask) =>
  task.status === 'completed' ? evidenceLabels[task.evidence] : taskStatuses[task.status]

function stageName(phase: keyof typeof phaseNames | 'intent' | null) {
  return phase === 'intent' ? '意图识别' : phase ? phaseNames[phase] : missing
}

function RunTable({ label, columns, children }: { label: string; columns: string[]; children: ReactNode }) {
  return <div className="swe-scroll"><table aria-label={label}>
    <thead><tr>{columns.map(column => <th key={column} scope="col">{column}</th>)}</tr></thead>
    <tbody>{children}</tbody>
  </table></div>
}

function Overview({ detail }: { detail: DailyDetailData }) {
  const { task, calls, tools, log_incomplete: incomplete, stop_reason: stop } = detail
  const usage = task.usage
  const input = usage?.input_tokens ?? null
  const cached = usage?.cached_input_tokens ?? null
  const output = usage?.output_tokens ?? null
  const totalTools = tools.reduce((n, tool) => n + tool.success + tool.failed + tool.pending, 0)
  const responses = calls.length > 0 && calls.every(call => call.responses !== null)
    ? calls.reduce((n, call) => n + (call.responses ?? 0), 0) : null
  const causes = [...new Set(tools.flatMap(tool => Object.keys(tool.reasons)))]
  const metrics = [
    ['总耗时', duration(usage?.elapsed_ms)], ['总 Token', amount(sum(input, output))],
    ['输入 Token', amount(input)], ['缓存输入', amount(cached)], ['非缓存输入', amount(subtract(input, cached))],
    ['输出 Token', amount(output)], ['缓存命中率', input && cached !== null ? ratio(cached, input) : missing],
    ['模型响应', amount(responses)],
    ['已记录工具调用', usage || totalTools ? amount(totalTools) : missing],
    ['已记录工具失败', amount(usage?.tool_failures)], ['返修轮数', amount(task.repair_rounds)],
  ]
  return <>
    <dl className="daily-metrics">{metrics.map(([label, value]) =>
      <div key={label}><dt>{label}</dt><dd>{value}</dd></div>
    )}</dl>
    <div className="daily-fieldset">
      <p><b>执行状态</b>　{taskStatus(task)} · {taskPhases[task.phase]}
        {usage ? ' · ' + stamp(usage.started) : ''}</p>
      {stop && <p><b>停止原因</b>　{stopReasons[stop]}</p>}
      {causes.length > 0 && <p><b>工具失败原因</b>　{causes.join('、')}</p>}
      {incomplete && <p role="status">本任务的监测记录有缺口，部分用量无法核实。</p>}
    </div>
  </>
}

function CallRows({ call }: { call: DailyCall }) {
  const { run, role, input_tokens: input, cached_input_tokens: cached, output_tokens: output,
    first_input_tokens: first, first_cached_input_tokens: firstCached } = call
  const uncached = subtract(input, cached)
  const firstUncached = subtract(first, firstCached)
  const toolTimes = run?.tool_timings ? timingSteps(run.tool_timings).filter(([, n]) => n > 0) : []
  return <>
    <tr>
      <th scope="row">{run ? stageName(run.phase) : role === null ? '意图识别' : missing}
        {run?.task_id ? <small>子任务 {run.task_id}</small> : null}</th>
      <td>{role === null ? '意图识别' : roleName(role)}
        {run?.model && <small>{run.model} {run.effort}</small>}</td>
      <td>{duration(call.elapsed_ms)}</td><td>{amount(call.responses)}</td><td>{amount(input)}</td>
      <td>{amount(cached)}</td><td>{amount(uncached)}</td><td>{amount(output)}</td>
      <td>{amount(firstUncached)}</td><td>{amount(subtract(uncached, firstUncached))}</td>
      <td>{amount(sum(input, output))}</td>
    </tr>
    {run && (run.read_stats || toolTimes.length > 0) && <tr>
      <td colSpan={11}>
        {run.read_stats && <ToolDetails run={run} inPanel />}
        {toolTimes.length > 0 && <details className="dispatch-tools"><summary>验证与读取计时</summary>
          <p>{toolTimes.map(([name, n, ms]) => `${name} ${n} 次 / ${duration(ms)}`).join(' · ')}</p>
        </details>}
      </td>
    </tr>}
  </>
}

function Usage({ detail }: { detail: DailyDetailData }) {
  const { calls, tools } = detail
  return <>
    <h3>按执行顺序</h3>
    {calls.length ? <RunTable label="阶段与角色用量" columns={[
      '阶段', '调用方', '链耗时', '模型响应', '输入', '缓存输入', '非缓存输入', '输出',
      '首响非缓存', '后续非缓存', '总 Token',
    ]}>{calls.map((call, index) => <CallRows key={index} call={call} />)}</RunTable>
      : <p className="swe-blank">未记录可核实的阶段用量。</p>}
    <h3>工具调用</h3>
    {tools.length ? <RunTable label="工具调用明细" columns={[
      '工具', '阶段', '角色', '成功', '失败', '未确认', '工具耗时', '失败原因',
    ]}>{tools.map((tool, index) => <tr key={index}>
      <th scope="row">{tool.name}</th><td>{stageName(tool.phase)}</td><td>{developer(tool.role)}</td>
      <td>{amount(tool.success)}</td><td>{amount(tool.failed)}</td><td>{amount(tool.pending)}</td>
      <td>{duration(tool.elapsed_ms)}</td>
      <td>{Object.entries(tool.reasons).map(([reason, n]) => `${reason} × ${n}`).join('、') || '—'}</td>
    </tr>)}</RunTable> : <p className="swe-blank">未记录可核实的工具调用。</p>}
    <p className="swe-notes">缓存已计入输入 Token。阶段链耗时包含对应步骤，工具耗时单列供排查。</p>
  </>
}

const gemmaStages: Record<string, string> = {
  ...Object.fromEntries(stageKeys.map(key => [key, key.toUpperCase() + ' · ' + stages[key][0]])),
  de: 'D/E 联合选材',
  'retrieval.keywords': '检索词提取', 'retrieval.locate': '代码定位', 'retrieval.filter': '结果筛选',
  'material.read': '补读精简', 'material.diff': '差异精简', 'material.test': '测试目标精简',
  'material.handoff': '交接精简', 'material.reread': '代码重读', 'material.diff_reread': '差异重读',
  'retrieval.delivered': '精简搜索送达', 'retrieval.reread': '完整重查', 'context.summarized': '历史摘要',
}
const gemmaStatuses: Record<string, string> = {
  completed: '调用完成', failed: '调用失败', skipped: '跳过',
  delivered: '已确认送达', reread: '已补读', prepared: '已生成精简副本', lookup: '采集批次',
}
const lookupStatuses = { skipped: '跳过', error: '检索异常', miss: '未命中', matched: '命中', provided: '已提供' }
const captureSkips: Record<string, string> = {
  no_candidates: '无候选', no_history: '无可用历史', protected: '资料受保护', ineligible: '条件不符',
  limit: '已达额度', cache: '缓存复用', scope: '范围受限',
}

function gemmaStageName(stage: string) {
  if (stage.startsWith('capture.')) {
    const [, phase, reason] = stage.split('.')
    return `${gemmaStages[phase] ?? phase} · ${captureSkips[reason] ?? reason}`
  }
  if (stage.startsWith('retrieval.skip_')) {
    const reason = stage.slice('retrieval.skip_'.length)
    const item = skipGroups({ [reason]: 1 })[0]
    if (item) return item.stage + ' · ' + item.text
  }
  return gemmaStages[stage] ?? stage
}

function Assistance({ detail }: { detail: DailyDetailData }) {
  const { gemma, rag, gemma_incomplete: gemmaMissing, rag_incomplete: ragMissing } = detail.assistance
  const calls = gemma.filter(row => row.status === 'completed' || row.status === 'failed')
  const known = calls.filter(row => row.tokens !== null)
  const knownTokens = known.reduce((n, row) => n + (row.tokens ?? 0), 0)
  const failures = calls.filter(row => row.status === 'failed').length
  const matched = rag.filter(row => row.entries.length > 0).length
  const provided = rag.filter(row => row.provided).length
  return <>
    <h3>Gemma 辅助</h3>
    {calls.length > 0 && <p className="daily-detail-summary">
      已记录模型调用 {calls.length} 次 · 失败 {failures} 次 · Token {known.length ? amount(knownTokens) : missing}
      {known.length < calls.length && `（${calls.length - known.length} 次缺报）`}
    </p>}
    {gemmaMissing && <p className="daily-detail-summary" role="status">部分 Gemma 记录缺失或无法核实。</p>}
    {gemma.length ? <RunTable label="Gemma 辅助记录" columns={[
      '时间', '环节', '角色', '状态', '耗时', 'Gemma Token', '材料前 → 后（估算）', '经验检索',
    ]}>{gemma.map((row, index) => <tr key={index}>
      <td>{stamp(row.timestamp)}
        {(row.status === 'lookup' || row.stage.startsWith('capture.')) && <small>采集批次开始</small>}</td>
      <th scope="row">{gemmaStageName(row.stage)}</th>
      <td>{developer(row.role)}</td><td>{gemmaStatuses[row.status] ?? row.status}</td>
      <td>{duration(row.elapsed_ms)}</td><td>{amount(row.tokens)}</td>
      <td>{row.before_tokens === null && row.after_tokens === null
        ? missing : `${amount(row.before_tokens)} → ${amount(row.after_tokens)}`}</td>
      <td>{row.lookup ? lookupStatuses[row.lookup] : missing}</td>
    </tr>)}</RunTable> : <p className="swe-blank">未记录可核实的 Gemma 辅助。</p>}
    <h3>RAG · 开发知识检索</h3>
    {rag.length > 0 && <p className="daily-detail-summary">
      已记录检索 {rag.length} 次 · 命中 {matched} 次 · 提供 {provided} 次
    </p>}
    {ragMissing && <p className="daily-detail-summary" role="status">部分开发知识检索记录缺失或无法核实。</p>}
    {rag.length ? <RunTable label="开发知识检索记录" columns={[
      '时间', '阶段', '角色', '触发', '检索耗时', '命中条目（编号和版本）', '提供', '采纳', '角色结果',
    ]}>{rag.map((row, index) => <tr key={index}>
      <td>{stamp(row.timestamp)}</td><td>{stageName(row.phase)}</td><td>{developer(row.role)}</td>
      <td>{row.trigger === 'start' ? '调用前' : row.trigger === 'failure' ? '工具失败时' : missing}</td>
      <td>{duration(row.latency_ms)}</td>
      <td>{row.entries.length ? row.entries.map(e => <code key={e.id} title={e.id + ' / ' + e.version}>
        {e.id.slice(0, 8)} · {e.version.slice(0, 8)}
      </code>) : '未命中'}</td>
      <td>{yesNo(row.provided)}</td><td>{yesNo(row.adopted)}</td>
      <td>{row.result === 'completed' ? '已完成' : row.result === 'failed' ? '失败' : missing}</td>
    </tr>)}</RunTable> : <p className="swe-blank">未记录可核实的开发知识检索。</p>}
    <p className="swe-notes">Gemma 为本机模型用量。材料前后为内容估算。</p>
  </>
}

const checkStatuses = { completed: '已完成', blocked: '受阻', failed: '失败', defects: '发现缺陷' }

function Delivery({ detail }: { detail: DailyDetailData }) {
  const { task, acceptance, stop_reason: stop } = detail
  const { criteria_count: criteria, checked_ids: checked, changed_count: changed, confirmed_at: confirmed, checks } = acceptance
  return <>
    <dl className="daily-delivery">
      <div><dt>验收条件数</dt><dd>{amount(criteria)}</dd></div>
      <div><dt title="每个开发项仅取最近一次开发或返修的执行凭据，文件去重统计">最近一轮核实的改动文件数</dt><dd>{amount(changed)}</dd></div>
      <div><dt>交付证据</dt><dd>{evidenceLabels[task.evidence]}{stop && ' · ' + stopReasons[stop]}</dd></div>
      {task.commit_id && <div><dt>交付提交</dt><dd><code title={task.commit_id}>{task.commit_id.slice(0, 7)}</code>
        {confirmed && ' · ' + stamp(confirmed)}{checked.length > 0 && ' · 已核对子任务 ' + checked.join('、')}</dd></div>}
    </dl>
    <h3>验收回执</h3>
    {checks.length ? <RunTable label="逐步验收结果" columns={[
      '环节', '子任务', '轮次', '结果', '已验证测试数', '前端验证',
    ]}>{checks.map((check, index) => <tr key={index}>
      <th scope="row">{receiptKinds[check.kind]}</th><td>{check.task_id ?? '—'}</td>
      <td>{check.round}</td><td>{checkStatuses[check.status]}</td>
      <td>{amount(check.verified_tests)}</td>
      <td>{check.frontend_passed === null ? missing : check.frontend_passed ? '通过' : '未通过'}</td>
    </tr>)}</RunTable> : <p className="swe-blank">未记录可核实的验收回执。</p>}
  </>
}

export function DailyDetail({ task, refreshKey }: { task: DailyTask; refreshKey: string }) {
  const [view, setView] = useState<typeof views[number][0]>('overview')
  const region = useRef<HTMLElement>(null)
  const read = useCallback((signal: AbortSignal) => readDailyDetail(task.request_id, signal), [task.request_id])
  const { data, failed, loading } = useTaskRead(read, 0, refreshKey)
  const mismatched = data != null && data.task.revision !== task.revision
  const detail = mismatched ? undefined : data
  useEffect(() => {
    region.current?.scrollIntoView({ block: 'nearest' })
  }, [])
  return <section className="panel swe-canvas daily-detail" id="daily-selection" ref={region} aria-label="所选任务">
    <div className="row daily-detail-heading">
      <div><h2>{task.summary ?? '开发任务明细'}</h2><small>#{task.request_id.slice(0, 8)} · 版本 {task.revision}</small></div>
      <a href={requestHash(task.request_id)} className="outline"><ExternalLink size={14} />查看运行监测</a>
    </div>
    <nav className="daily-views" aria-label="所选任务视图">
      {views.map(([key, label, Icon]) => <button type="button" key={key} aria-pressed={key === view}
        onClick={() => setView(key)}><Icon size={15} />{label}</button>)}
    </nav>
    {mismatched && <p className="daily-detail-summary" role="status">任务版本已更新，请刷新任务。</p>}
    {failed && <p className="daily-detail-summary" role="alert">
      任务明细读取失败。{detail && '保留上次读取的同版本结果。'}
    </p>}
    {loading && !detail && !mismatched && <p className="swe-blank" role="status">正在读取任务明细…</p>}
    {detail && <Fragment>
      {view === 'overview' && <Overview detail={detail} />}
      {view === 'usage' && <Usage detail={detail} />}
      {view === 'assist' && <Assistance detail={detail} />}
      {view === 'delivery' && <Delivery detail={detail} />}
    </Fragment>}
  </section>
}
