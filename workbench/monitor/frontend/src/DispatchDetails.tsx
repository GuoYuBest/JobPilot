import { phaseNames, riskNames, strategyNames, type DispatchPlan, type DispatchRun } from './dispatch'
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

function RunTable({ runs }: { runs: DispatchRun[] }) {
  return (
    <table className="dispatch-runs">
      <caption>实际调用记录 · 未记录的值显示为 —</caption>
      <thead><tr>
        <th>阶段</th><th>角色</th><th>模型</th><th>推理档位</th>
        <th>输入上下文字符数</th><th>复用命中 / 有效搜读</th>
      </tr></thead>
      <tbody>{runs.map((run, index) => (
        <tr key={index}>
          <td>{run.task_id ? 'T' + run.task_id + ' · ' : ''}
            {run.role === 'test_engineer' && run.phase === 'task' ? '测试' : phaseNames[run.phase]}</td>
          <td>{roleName(run.role)}</td>
          <td>{run.model ?? '—'}</td>
          <td>{run.effort ?? '—'}{run.escalated && <strong> · 已升级</strong>}</td>
          <td>{run.context_chars ?? '—'}</td>
          <td>{run.reused_reads ?? '—'} / {run.eligible_reads ?? '—'}</td>
        </tr>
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
