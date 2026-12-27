import { ArrowRight, CornerDownLeft, MapPin } from 'lucide-react'
import { roleName } from './labels'
import { stopReasons, taskPhases, type DefectBatch, type TaskView } from './task-api'

function taskPosition(task: TaskView) {
  const item = task.tasks.find(row => row.id === task.task_id)
  if (!item) return taskPhases[task.phase]
  const repair = task.defect_batches.at(-1)?.pending_ids.includes(item.id)
  const phase = repair ? '退回项' : item.role === 'test_engineer' ? '测试' : '开发'
  return phase + ' T' + item.id + ' · ' + roleName(item.role) + ' · ' + item.title
}

function nextStep(task: TaskView, notice: string | null | undefined, connected: boolean) {
  if (task.status === 'cancelled' || task.status === 'cancel_requested')
    return '不再启动后续步骤。已取得的结果保留，已执行的操作不会回滚。' +
      (task.status === 'cancel_requested' ? '请核对当前调用结果，勿重复执行。' : '')
  if (task.stop_reason === 'repair_limit')
    return '请人工核对退回说明、原任务回执和工作区。无法继续自动修复。'
  if (task.status === 'completed')
    return task.delivery_commit ? null : '请对照验收条件核对改动、回执和独立验收结果。'
  if (task.status === 'blocked' || task.status === 'failed') {
    const reason = task.stop_reason ? stopReasons[task.stop_reason] : '任务未继续'
    return reason + '。请先核对该阶段的回执、相关日志和工作区，勿重复执行。'
  }
  if (!task.actions.length && ['waiting_confirmation', 'ready', 'unconfirmed'].includes(task.status))
    return '此任务仅供历史核对。请查阅已有回执和日志。'
  if (task.status === 'unconfirmed') return notice ?? '等待当前步骤返回结果，无需重复操作。'
  if (!connected) return '实时状态不可用，请先重新读取任务，核对版本和人工操作时间线。'
  if (task.status === 'ready') {
    if (task.execution_handoff?.deferred)
      return '本轮因工作区占用未启动。请确认工作区已可用，再核对当前任务版本并确认。'
    if (task.execution_handoff && !task.execution_handoff.claimed_at)
      return '确认已保存，执行端尚未接手。请核对人工操作时间线，勿重复确认。'
    return '等待进度更新。若长时间未变化，请先核对原进程和人工操作时间线，勿重复确认。'
  }
  if (!task.actions.includes('confirm')) return '当前页面不能确认继续，请通过原入口核对处理方式。'
  if (task.requires_execution_authorization)
    return '核对需求、子任务和授权范围。仅在同意执行时勾选授权并确认。'
  if (task.actions.includes('supplement'))
    return task.pending_clarification ? '核对已保存的补充，确认后仅继续只读规划。'
      : '请在下方答复待确认问题。确认后仅继续只读规划。'
  return '核对方案，确认后仅继续只读规划。'
}

// 独测回执属于测试项。总审查的同一条说明会按目标重复，完整一致时只展示一次。
function returnMessage(task: TaskView, batch: DefectBatch, round: number) {
  const rows = task.receipts.filter(row => row.round === round)
  if (batch.test_id !== null) {
    const tests = rows.filter(row => row.kind === 'test' && row.task_id === batch.test_id)
    if (tests.length === 1 && !rows.some(row => row.kind === 'review')) return tests[0].message
    return
  }
  const reviews = rows.filter(row => row.kind === 'review')
  if (reviews.length === batch.target_ids.length &&
    new Set(reviews.map(row => row.task_id)).size === reviews.length &&
    reviews.every(row => batch.target_ids.includes(row.task_id) && row.message === reviews[0].message &&
      row.agent_call_id === reviews[0].agent_call_id)) return reviews[0].message
}

function ReturnHistory({ task }: { task: TaskView }) {
  if (!task.defect_batches.length) return null
  const stopped = task.status === 'cancelled' || task.status === 'cancel_requested'
  return <section aria-label="缺陷退回记录" className="task-returns">
    {task.defect_batches.map((batch, round) => {
      const { test_id, target_ids, pending_ids } = batch
      const pending = pending_ids.length > 0
      const message = returnMessage(task, batch, round)
      const state = !pending ? '已收到修复回执' : stopped ? '已取消后续步骤'
        : task.stop_reason === 'repair_limit' ? '需人工介入' : '待修复'
      return <details key={round + state} open={pending && !stopped}>
        <summary>
          <CornerDownLeft size={14} />第 {round + 1} 次退回
          <span>{test_id === null ? '只读审查' : '独立测试 T' + test_id}</span>
          <span>涉及 {target_ids.map(id => 'T' + id).join('、')}</span>
          <span className={pending && !stopped ? 'pending' : ''}>{state}</span>
        </summary>
        <div className="return-body">
          {pending && <p>尚无完成回执　{pending_ids.map(id => 'T' + id).join('、')}</p>}
          {message ? <><strong>退回说明 · 角色回执</strong><p>{message}</p></>
            : <p>缺少可唯一匹配的退回回执，无法核实具体原因。</p>}
        </div>
      </details>
    }).reverse()}
  </section>
}

export function TaskGuidance({ task, notice, connected, paused }: {
  task: TaskView; notice?: string | null; connected: boolean; paused: boolean
}) {
  const next = paused ? null : nextStep(task, notice, connected)
  const blocked = task.status === 'blocked' || task.status === 'failed' ||
    task.status === 'waiting_confirmation' || !!notice
  return <>
    {next && <div className={'task-guidance' + (blocked ? ' attention' : '')} role="status">
      <div><MapPin size={15} /><strong>{taskPosition(task)}</strong></div>
      <div><ArrowRight size={15} /><span><strong>下一步　</strong>{next}</span></div>
    </div>}
    <ReturnHistory task={task} />
  </>
}
