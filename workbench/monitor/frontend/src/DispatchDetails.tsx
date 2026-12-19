import { Fragment } from 'react'
import { phaseNames, riskNames, strategyNames, timingSteps, type DispatchPlan, type DispatchRun } from './dispatch'
import { ratio } from './evaluation'
import { roleName } from './labels'
import type { TaskView } from './task-api'

export function ProposedEffort({ plan, id }: { plan: DispatchPlan; id: number }) {
  const assignment = plan.assignments.find(row => row.task_id === id)
  if (!assignment) return null
  return (
    <span>
      建议推理 {assignment.effort}
      {' · 上下文位置 ' + (assignment.locations.map(n => '#' + n).join('、') || '全部可用')}
    </span>
  )
}

export function ToolDetails({ run, inPanel = false }: { run: DispatchRun; inPanel?: boolean }) {
  const { read_stats: stats, read_quality: quality, read_recovery: recovery, tool_timings: time } = run
  const followup = run.read_followup
  const steps = time ? timingSteps(time).filter(([, count]) => count > 0) : []
  if (!stats && (inPanel || !steps.length)) return null
  const content = (
    <details className="dispatch-tools">
      <summary>{inPanel ? '搜读与复用明细' : roleName(run.role) + ' · 工具明细'}</summary>
      {stats && <>
        <p>搜读结果　完整命中 {stats.full} · 部分复用 {stats.partial} · 无候选 {stats.cold} · 旧结果失效 {stats.changed} · 范围未覆盖 {stats.uncovered} · 失败 {stats.failed}</p>
        {quality && <p title="统计 read_batch、inspect_code 和 search_code 的成功返回，含空结果。同一会话中相同查询从第二次起计重复，文件变化后仍计。有效覆盖指非空且未截断。">
          搜读质量　截断率 {ratio(quality.truncated, quality.observed)}（{quality.truncated}/{quality.observed}）
          {' · 重复读取率 '}{ratio(quality.repeated, quality.observed)}（{quality.repeated}/{quality.observed}）
          {' · 有效覆盖率 '}{ratio(quality.complete, quality.observed)}（{quality.complete}/{quality.observed}）
        </p>}
        {recovery && <>
          {!!recovery.original_chars && <p title="按有明确原因的截断段计数，一次请求可能有多段。字符数只统计这些段。">
            截断段　单段过长 {recovery.file} · 批次限额 {recovery.batch} · 搜索 {recovery.search} · 超长行 {recovery.line}
            {' · 已返回 '}{recovery.returned_chars.toLocaleString('zh-CN')} / {recovery.original_chars.toLocaleString('zh-CN')} 字符
          </p>}
          {!!recovery.body_chars && <p title="同一工具会话中，查询和整段原文都相同才算重复。按引用压缩前计数，不能当作实际模型输入量。">
            工具原文（引用压缩前）　{recovery.body_chars.toLocaleString('zh-CN')} 字符 · 完全重复 {recovery.repeated_chars.toLocaleString('zh-CN')} 字符
          </p>}
          {!!(recovery.opened || recovery.continuations) && <p title="只计经续读入口发出的请求。按需未读、失效和再次截断产生的区间也可能尚未补齐。Token 只估算成功续读的正文。">
            续读成功　{ratio(recovery.continued, recovery.continuations)}（{recovery.continued}/{recovery.continuations}）
            {' · 再次截断 '}{recovery.retruncated} 次 · 未补齐 {recovery.opened - recovery.closed} 个区间
            {!!recovery.continued && <> · 返回 {recovery.continuation_chars.toLocaleString('zh-CN')} 字符 · 估算 {recovery.estimated_tokens.toLocaleString('zh-CN')} Token</>}
          </p>}
          {followup && <p title="CLI 工具完成事件原样确认下发的编号只计一次，无法判断模型是否已阅读。">
            CLI 确认下发　{followup.confirmed}/{recovery.opened} 个续读编号
          </p>}
          {followup && <p title="每个编号只看同一角色下一批搜读，忽略同批请求、Git 和验证。行号相交仅表示请求范围与缺口重叠，不能据此判断是否补齐或为何选择该操作。">
            签发后首批搜读（{recovery.opened} 个编号）　按编号续读 {followup.resumed} · 同文件行号相交 {followup.overlap}
            {' · 同文件其他读取 '}{followup.same_file} · 仅搜索 {followup.search} · 其他读取 {followup.other}
            {' · 全部失败 '}{followup.failed} · 无后续搜读 {followup.no_read}
          </p>}
        </>}
        <p>复用文件次　文件 {stats.file_reuses} · 片段 {stats.section_reuses} · 检索 {stats.search_reuses} · 语法树 {stats.ast_reuses}（可重叠） · 清单变化 {stats.manifest_changes} 次</p>
      </>}
      {!inPanel && steps.length > 0 && <p>累计耗时　{steps
        .map(([name, count, ms]) => name + ' ' + count + ' 次 / ' + ms.toLocaleString('zh-CN') + ' ms').join(' · ')}</p>}
    </details>
  )
  return inPanel ? content : <tr><td colSpan={6}>{content}</td></tr>
}

function RunTable({ runs }: { runs: DispatchRun[] }) {
  return (
    <table className="dispatch-runs">
      <caption>实际调用记录 · 未记录的值显示为 —</caption>
      <thead><tr>
        <th>阶段</th><th>角色</th><th>模型</th><th>推理档位</th>
        <th>输入上下文字符数</th><th>复用命中 / 有效搜读</th>
      </tr></thead>
      <tbody>{runs.map((run, index) => (
        <Fragment key={index}><tr>
          <td>{run.task_id ? 'T' + run.task_id + ' · ' : ''}
            {run.role === 'test_engineer' && run.phase === 'task' ? '测试' : phaseNames[run.phase]}</td>
          <td>{roleName(run.role)}</td>
          <td>{run.model ?? '—'}</td>
          <td>{run.effort ?? '—'}{run.escalated && <strong> · 已升级</strong>}</td>
          <td>{run.context_chars ?? '—'}</td>
          <td>{run.reused_reads ?? '—'} / {run.eligible_reads ?? '—'}</td>
        </tr>
        <ToolDetails run={run} />
        </Fragment>
      ))}</tbody>
    </table>
  )
}

export function DispatchDetails({ task }: { task: TaskView }) {
  const { dispatch, dispatch_runs } = task
  return <>
    {dispatch && (
      <div className="task-receipt">
        <strong>项目经理建议 · 难度 {dispatch.difficulty} · {riskNames[dispatch.risk]} · {strategyNames[dispatch.strategy]}</strong>
        <div>分工理由 · {dispatch.reason}</div>
        {dispatch.strategy === 'parallel' && <div>并行仅为建议，当前按依赖顺序调用。</div>}
        {dispatch.assignments.some(row => row.task_id === 0) &&
          <div>只读审查 · <ProposedEffort plan={dispatch} id={0} /></div>}
      </div>
    )}
    {dispatch_runs.length > 0 && <RunTable runs={dispatch_runs} />}
  </>
}
