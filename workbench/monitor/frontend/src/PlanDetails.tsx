import { useEffect, useState, type SyntheticEvent } from 'react'
import { FileText, ListOrdered } from 'lucide-react'
import { DispatchDetails, ProposedEffort } from './DispatchDetails'
import { planRows, visibleResult } from './development-progress'
import { roleName } from './labels'
import { receiptKinds, type TaskView } from './task-api'
import { documentFields, type Workflow } from './workflow'
import './plan-details.css'

function RequirementDocument({ document }: { document: NonNullable<Workflow['document']> }) {
  const keys = (Object.keys(documentFields) as (keyof typeof documentFields)[]).filter((key) =>
    document[key]?.trim(),
  )
  return (
    <dl className="requirement-document">
      {keys.map((key) => (
        <div key={key} className={key === 'acceptance' ? 'requirement-checks' : undefined}>
          <dt>{documentFields[key]}</dt>
          <dd>{document[key]}</dd>
        </div>
      ))}
    </dl>
  )
}

function Subtasks({
  tasks,
  receipts,
  dispatch,
  preflightChecks,
  idleSince,
  label = '子任务执行顺序',
}: {
  tasks: NonNullable<Workflow['tasks']>
  receipts?: TaskView['receipts']
  dispatch?: TaskView['dispatch']
  preflightChecks?: TaskView['preflight_checks']
  idleSince?: string
  label?: string
}) {
  return (
    <ol className="subtasks" aria-label={label}>
      {tasks.map((task) => {
        const progress = visibleResult(task.status, task.summary, idleSince)
        const reports = receipts?.filter(row => row.task_id === task.id) ?? []
        const preflight = preflightChecks?.find(check => check.task_id === task.id)
        return <li key={task.id}>
          <strong>T{task.id}</strong>
          <span className="counter">{task.priority}</span>
          <div>
            <strong>{task.title}</strong>
            {dispatch && <div><ProposedEffort plan={dispatch} id={task.id} /></div>}
            <div className="task-checks"><span>验收标准</span><div>{task.acceptance}</div></div>
            {preflight && <div className="task-checks">
              <span>宿主开工核验</span><div>{preflight.verified ? '已核验' : '待核实'}</div>
            </div>}
            {reports.map((report, index) => (
              <div className="task-receipt" key={index}>
                <strong>{receiptKinds[report.kind]}{report.round > 0 && ' · 第 ' + report.round + ' 轮'}</strong>
                <div>{report.message}</div>
              </div>
            ))}
            {progress.detail && (!reports.length || task.status !== 'completed') &&
              <div className="task-update">进展 · {progress.detail}</div>}
          </div>
          <span>{roleName(task.role)}</span>
          <span>前置 · {task.dependsOn.map((id) => 'T' + id).join('、') || '无'}</span>
          <span className={'pill ' + progress.state}>{progress.label}</span>
        </li>
      })}
    </ol>
  )
}

function useSectionState(authorization?: number) {
  const [open, setOpen] = useState(!!authorization)
  useEffect(() => {
    if (authorization) setOpen(true)
  }, [authorization])
  return { open, onToggle: (event: SyntheticEvent<HTMLDetailsElement>) => setOpen(event.currentTarget.open) }
}

function planDocument(task?: TaskView, workflow?: Workflow | null) {
  const doc = task
    ? { goal: task.goal ?? '', scope: task.scope ?? '', acceptance: task.acceptance ?? '' }
    : workflow?.document
  return doc && Object.values(doc).some(value => value?.trim()) ? doc : undefined
}

// 明细可能随日志窗口在任务面板和执行流程下方切换，开合状态由同一请求持有。
export function usePlanDetails({ task, workflow, idleSince, live, readNotice }: {
  task?: TaskView; workflow?: Workflow | null; idleSince?: string; live?: boolean; readNotice?: string
}) {
  const doc = planDocument(task, workflow)
  const rows = task ? planRows(task, live ? workflow : undefined) : workflow?.tasks ?? []
  const authorization = task?.requires_execution_authorization ? task.revision : undefined
  const documentSection = useSectionState(authorization)
  const taskSection = useSectionState(authorization)
  const notice = readNotice ?? (!task && workflow === null ? '流程数据无效，暂时无法核实。' : undefined)
  return <>
    <details id="plan-document" {...documentSection}>
      <summary><FileText size={15} />需求文档{doc && !task && ' · 脱敏摘要'}</summary>
      {notice && <p role="status">{notice}</p>}
      {doc ? <RequirementDocument document={doc} /> : !notice && <p>暂无需求文档。</p>}
    </details>
    <details id="plan-tasks" {...taskSection}>
      <summary><ListOrdered size={15} />子任务与回执{rows.length > 0 && (task
        ? ' · 已完成 ' + task.completed_ids.length + ' / ' + rows.length
        : ' · ' + rows.length + ' · 脱敏摘要')}</summary>
      {notice && <p role="status">{notice}</p>}
      {task && <DispatchDetails task={task} />}
      {rows.length > 0 ? <>
        <Subtasks tasks={rows} receipts={task?.receipts} dispatch={task?.dispatch} idleSince={idleSince}
          preflightChecks={task?.preflight_checks}
          label={task ? '按原编号排列的子任务与回执' : undefined} />
        {task && <p>完成数以当前版本保存的回执为准。任务变化时自动更新。</p>}
      </> : !notice && <p>暂无子任务。</p>}
    </details>
  </>
}

export function showPlan(id: 'plan-document' | 'plan-tasks') {
  const panel = document.querySelector<HTMLDetailsElement>('details#' + id)
  if (!panel) return
  panel.open = true
  panel.querySelector('summary')?.focus({ preventScroll: true })
  panel.scrollIntoView({ block: 'start' })
}
