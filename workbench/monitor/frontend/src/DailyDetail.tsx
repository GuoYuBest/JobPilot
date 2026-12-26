import { useCallback, useState } from 'react'
import { BookOpen, CheckCircle2, ExternalLink, Layers, LayoutList } from 'lucide-react'
import { DailyAssistance } from './DailyAssistance'
import { DailyTable, amount, duration, missing, stageName } from './DailyTable'
import { readDailyDetail, type DailyCall, type DailyDetailData, type DailyTool } from './daily-detail'
import type { DailyTask } from './daily-report'
import { ToolDetails } from './DispatchDetails'
import { timingSteps } from './dispatch'
import { evidenceLabels, ratio } from './evaluation'
import { stamp } from './EvaluationParts'
import { roleName } from './labels'
import { requestHash } from './request-link'
import { receiptKinds, stopReasons, taskPhases, taskStatuses } from './task-api'
import { useTaskRead } from './use-task-read'

const views = [
  ['overview', '概览', LayoutList], ['usage', '用量明细', Layers],
  ['assist', '辅助记录', BookOpen], ['delivery', '交付验收', CheckCircle2],
] as const
const sum = (a: number | null, b: number | null) => a === null || b === null ? null : a + b
const subtract = (a: number | null, b: number | null) => a === null || b === null ? null : a - b
const developer = (role: string | null) => role === null ? missing : roleName(role)
const taskStatus = (task: DailyTask) =>
  task.status === 'completed' ? evidenceLabels[task.evidence] : taskStatuses[task.status]

function cacheRate(input: number | null, cached: number | null) {
  return input && cached !== null ? ratio(cached, input) : missing
}

function toolCount(tools: DailyTool[]) {
  return tools.reduce((n, tool) => n + tool.success + tool.failed + tool.pending, 0)
}

function totalResponses(calls: DailyCall[]) {
  return calls.length > 0 && calls.every(call => call.responses !== null)
    ? calls.reduce((n, call) => n + (call.responses ?? 0), 0) : null
}

function Overview({ detail }: { detail: DailyDetailData }) {
  const { task, calls, tools, log_incomplete: incomplete, stop_reason: stop } = detail
  const usage = task.usage
  const input = usage?.input_tokens ?? null
  const cached = usage?.cached_input_tokens ?? null
  const output = usage?.output_tokens ?? null
  const causes = [...new Set(tools.flatMap(tool => Object.keys(tool.reasons)))]
  const metrics = [
    ['总耗时', duration(usage?.elapsed_ms)], ['总 Token', amount(sum(input, output))],
    ['输入 Token', amount(input)], ['缓存输入', amount(cached)], ['非缓存输入', amount(subtract(input, cached))],
    ['输出 Token', amount(output)], ['缓存命中率', cacheRate(input, cached)],
    ['模型响应', amount(totalResponses(calls))],
    ['已记录工具调用', usage || tools.length ? amount(toolCount(tools)) : missing],
    ['已记录工具失败', amount(usage?.tool_failures)], ['返修轮数', amount(task.repair_rounds)],
  ]
  return <section id="daily-overview" className="panel swe-canvas swe-stages daily-section" aria-label="任务概览">
    <div className="row"><h2><LayoutList size={17} />任务概览</h2></div>
    <DailyTable label="任务概览" columns={['执行状态', ...metrics.map(([label]) => label)]}>
      <tr><th scope="row">{taskStatus(task)}<small>{taskPhases[task.phase]}</small></th>
        {metrics.map(([label, value]) => <td key={label}>{value}</td>)}</tr>
    </DailyTable>
    <div className="swe-notes daily-fieldset">
      {usage && <p>开始时间　{stamp(usage.started)}</p>}
      {detail.current_task_id !== undefined && <p><b>当前子任务</b>　{detail.current_task_id}</p>}
      {stop && <p><b>停止原因</b>　{stopReasons[stop]}</p>}
      {stop === 'invalid_receipt' && <p><b>回执校验</b>　{detail.plan_issue
        ? <><code>{detail.plan_issue}</code><span>（下标从 0 开始）</span></> : missing}</p>}
      {causes.length > 0 && <p><b>工具失败原因</b>　{causes.join('、')}</p>}
      {incomplete && <p role="status">本任务的监测记录有缺口，部分用量无法核实。</p>}
    </div>
  </section>
}

const usageColumns = [
  '阶段', '调用方', '已记录工具', '响应', '链耗时', '输入', '缓存输入', '命中率',
  '非缓存输入', '输出', '首响非缓存', '后续非缓存', '总 Token',
] as const

function callTools(call: DailyCall, tools: DailyTool[]) {
  const id = call.run?.agent_call_id
  const phase = call.run?.phase ?? (call.role === null ? 'intent' : null)
  const matched = tools.filter(tool => phase != null && tool.phase === phase && tool.role === call.role
    && (id ? tool.agent_call_id === id : phase === 'intent' && tool.agent_call_id === null))
  return matched.length ? toolCount(matched) : null
}

function CallRow({ call, tools }: { call: DailyCall; tools: DailyTool[] }) {
  const { run, role, input_tokens: input, cached_input_tokens: cached, output_tokens: output,
    first_input_tokens: first, first_cached_input_tokens: firstCached } = call
  const uncached = subtract(input, cached)
  const firstUncached = subtract(first, firstCached)
  return <tr>
    <th scope="row">{run ? stageName(run.phase) : role === null ? '意图识别' : missing}
      {run?.task_id ? <small>子任务 {run.task_id}</small> : null}</th>
    <td>{role === null ? '意图识别' : roleName(role)}
      {run?.model && <small>{run.model} {run.effort}</small>}</td>
    <td>{amount(callTools(call, tools))}</td><td>{amount(call.responses)}</td><td>{duration(call.elapsed_ms)}</td>
    <td>{amount(input)}</td><td>{amount(cached)}</td><td>{cacheRate(input, cached)}</td>
    <td>{amount(uncached)}</td><td>{amount(output)}</td>
    <td>{amount(firstUncached)}</td><td>{amount(subtract(uncached, firstUncached))}</td>
    <td>{amount(sum(input, output))}</td>
  </tr>
}

function Usage({ detail }: { detail: DailyDetailData }) {
  const { task: { usage }, calls, tools } = detail
  const input = usage?.input_tokens ?? null
  const cached = usage?.cached_input_tokens ?? null
  const output = usage?.output_tokens ?? null
  const diagnostics = calls.flatMap(({ run }) => {
    if (!run) return []
    const steps = run.tool_timings ? timingSteps(run.tool_timings).filter(([, count]) => count > 0) : []
    return run.read_stats || steps.length ? [{ run, steps }] : []
  })
  return <section id="daily-usage" className="panel swe-canvas swe-stages daily-section" aria-label="阶段用量">
    <div className="row">
      <h2><Layers size={17} />阶段用量</h2><span className="swe-caption">按执行顺序 · 缓存命中率 = 缓存输入 ÷ 输入</span>
    </div>
    <DailyTable label="阶段与角色用量" columns={usageColumns} footer={<tr>
      <th scope="row">全程合计</th><td>—</td>
      <td>{usage || tools.length ? amount(toolCount(tools)) : missing}</td>
      <td>{amount(totalResponses(calls))}</td><td title="任务总耗时">{duration(usage?.elapsed_ms)}</td>
      <td>{amount(input)}</td><td>{amount(cached)}</td><td>{cacheRate(input, cached)}</td>
      <td>{amount(subtract(input, cached))}</td><td>{amount(output)}</td>
      <td title="仅按调用显示">—</td><td title="仅按调用显示">—</td><td>{amount(sum(input, output))}</td>
    </tr>}>
      {calls.length ? calls.map((call, index) => <CallRow key={index} call={call} tools={tools} />)
        : <tr><td colSpan={usageColumns.length} className="swe-empty">未记录可核实的阶段用量。</td></tr>}
    </DailyTable>
    {tools.length > 0 && <details className="daily-table-details">
      <summary>工具调用明细</summary>
      <DailyTable label="工具调用明细" columns={[
        '工具', '阶段', '角色', '成功', '失败', '未确认', '工具耗时', '失败原因',
      ]}>{tools.map((tool, index) => <tr key={index}>
        <th scope="row">{tool.name}</th><td>{stageName(tool.phase)}</td><td>{developer(tool.role)}</td>
        <td>{amount(tool.success)}</td><td>{amount(tool.failed)}</td><td>{amount(tool.pending)}</td>
        <td>{duration(tool.elapsed_ms)}</td>
        <td>{Object.entries(tool.reasons).map(([reason, n]) => `${reason} × ${n}`).join('、') || '—'}</td>
      </tr>)}</DailyTable>
    </details>}
    {diagnostics.length > 0 && <details className="daily-table-details">
      <summary>搜读与验证计时</summary>
      <DailyTable label="搜读与验证计时" columns={['阶段', '调用方', '搜读与复用', '验证与读取计时']}>
        {diagnostics.map(({ run, steps }, index) => <tr key={index}>
          <th scope="row">{stageName(run.phase)}
            {run.task_id ? <small>子任务 {run.task_id}</small> : null}</th>
          <td>{roleName(run.role)}</td>
          <td>{run.read_stats ? <ToolDetails run={run} inPanel /> : missing}</td>
          <td>{steps.length ? steps.map(([name, count, ms]) => `${name} ${count} 次 / ${duration(ms)}`).join(' · ') : missing}</td>
        </tr>)}
      </DailyTable>
    </details>}
    <div className="swe-notes">全程合计取任务记录，耗时包含整个请求。缓存计入输入，工具耗时单独记录。</div>
  </section>
}

const checkStatuses = { completed: '已完成', blocked: '受阻', failed: '失败', defects: '发现缺陷' }

function Delivery({ detail }: { detail: DailyDetailData }) {
  const { task, acceptance, stop_reason: stop } = detail
  const { criteria_count: criteria, checked_ids: checked, changed_count: changed, confirmed_at: confirmed,
    checks, case_links: caseLinks } = acceptance
  function renderReceiptLinks(ids: number[], column: 'development' | 'test') {
    return ids.length ? ids.map((id, position) => {
      const links = checks.map((check, index) => {
        if (check.task_id !== id || (column === 'test' ? check.kind !== 'test' :
          check.kind !== 'development' && check.kind !== 'repair')) return null
        const target = `daily-receipt-${index}`
        return <button key={target} type="button" className="outline" aria-controls={target}
          onClick={() => document.getElementById(target)?.scrollIntoView({ block: 'center' })}>
          {id} · {receiptKinds[check.kind]} · 第 {check.round} 轮
        </button>
      }).filter(link => link !== null)
      return <span key={id}>{position > 0 && '、'}{links.length ? links : id}</span>
    }) : missing
  }
  return <section id="daily-delivery" className="panel swe-canvas swe-stages daily-section" aria-label="交付验收">
    <div className="row"><h2><CheckCircle2 size={17} />交付验收</h2></div>
    <DailyTable label="交付结果" columns={['交付证据', '验收条件数', '最近一轮核实的改动文件数', '交付提交', '确认时间', '已核对子任务']}>
      <tr>
        <th scope="row">{evidenceLabels[task.evidence]}{stop && <small>{stopReasons[stop]}</small>}</th>
        <td>{amount(criteria)}</td>
        <td title="各开发项仅取最近一次开发或返修凭据，按文件去重">{amount(changed)}</td>
        <td>{task.commit_id ? <code title={task.commit_id}>{task.commit_id.slice(0, 7)}</code> : missing}</td>
        <td>{confirmed ? stamp(confirmed) : missing}</td>
        <td>{checked.length > 0 ? checked.join('、') : missing}</td>
      </tr>
    </DailyTable>
    <h3>验收案例与计划子任务</h3>
    {caseLinks ? <DailyTable label="验收案例关联" columns={['验收案例', '开发子任务', '独立测试子任务']}>
      {caseLinks.map(link => <tr key={link.case_id}>
        <th scope="row">{link.case_id}</th>
        <td>{renderReceiptLinks(link.development_ids, 'development')}</td>
        <td>{renderReceiptLinks(link.test_ids, 'test')}</td>
      </tr>)}
    </DailyTable> : <p className="swe-notes">未记录验收案例与子任务的关联。</p>}
    <h3>验收回执</h3>
    {checks.length ? <DailyTable label="逐步验收结果" columns={[
      '环节', '子任务', '轮次', '结果', '已验证测试数', '前端验证',
    ]}>{checks.map((check, index) => <tr key={index} id={`daily-receipt-${index}`}>
      <th scope="row">{receiptKinds[check.kind]}</th><td>{check.task_id ?? '—'}</td>
      <td>{check.round}</td><td>{checkStatuses[check.status]}</td>
      <td>{amount(check.verified_tests)}</td>
      <td>{check.frontend_passed === null ? missing : check.frontend_passed ? '通过' : '未通过'}</td>
    </tr>)}</DailyTable> : <p className="swe-notes">未记录可核实的验收回执。</p>}
  </section>
}

export function DailyDetail({ task, refreshKey }: { task: DailyTask; refreshKey: string }) {
  const [view, setView] = useState<typeof views[number][0]>('overview')
  const read = useCallback((signal: AbortSignal) => readDailyDetail(task.request_id, signal), [task.request_id])
  const { data, failed, loading } = useTaskRead(read, 0, refreshKey)
  const mismatched = data != null && data.task.revision !== task.revision
  const detail = mismatched ? undefined : data
  return <section className="swe-comparison daily-detail" id="daily-selection" aria-label="所选任务">
    <div className="daily-detail-toolbar">
      <nav className="swe-nav daily-views" aria-label="所选任务视图">
        {views.map(([key, label, Icon]) => <button type="button" key={key} disabled={!detail}
          aria-current={key === view ? 'location' : undefined} aria-controls={detail ? 'daily-' + key : undefined}
          onClick={() => {
            setView(key)
            document.getElementById('daily-' + key)?.scrollIntoView({ block: 'start' })
          }}><Icon size={15} />{label}</button>)}
      </nav>
      <div className="row daily-detail-links">
        <small><code title={task.request_id}>#{task.request_id.slice(0, 8)}</code> · 版本 {task.revision}</small>
        <a href={requestHash(task.request_id)} className="outline"><ExternalLink size={14} />查看运行监测</a>
      </div>
    </div>
    {mismatched && <p className="daily-detail-summary" role="status">任务版本已更新，请刷新任务。</p>}
    {failed && <p className="daily-detail-summary" role="alert">
      任务明细读取失败。{detail && '保留上次读取的同版本结果。'}
    </p>}
    {loading && !detail && !mismatched && <p className="swe-blank" role="status">正在读取任务明细…</p>}
    {detail && <>
      <Overview detail={detail} />
      <Usage detail={detail} />
      <DailyAssistance detail={detail} />
      <Delivery detail={detail} />
    </>}
  </section>
}
