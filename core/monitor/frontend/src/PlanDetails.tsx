import { useEffect, useState, type SyntheticEvent } from 'react'
import { FileText, ListOrdered } from 'lucide-react'
import { planRows, visibleResult } from './development-progress'
import { roleName } from './labels'
import type { TaskView } from './task-api'
import { documentFields, type Workflow } from './workflow'
import './plan-details.css'

// 兼容旧计划的圈号清单，新版按原文换行。保留标号和每条验收原文。
function Acceptance({ text }: { text: string }) {
  if (!text.trimStart().startsWith('①')) return text
  return text.split(/(?=[②-⑳])/u).map((line, i) => <span className="acceptance-line" key={i}>{line}</span>)
}

function RequirementDocument({ document }: { document: NonNullable<Workflow['document']> }) {
  const keys = (Object.keys(documentFields) as (keyof typeof documentFields)[]).filter((key) =>
    document[key]?.trim(),
  )
  if (!keys.length) return <p>暂无需求文档内容。</p>
  return (
    <dl className="requirement-document">
      {keys.map((key) => (
        <div key={key} className={key === 'acceptance' ? 'requirement-checks' : undefined}>
          <dt>{documentFields[key]}</dt>
          <dd>{key === 'acceptance' ? <Acceptance text={document[key] ?? ''} /> : document[key]}</dd>
        </div>
      ))}
    </dl>
  )
}

function Subtasks({
  tasks,
  idleSince,
  label = '子任务执行顺序',
}: {
  tasks: NonNullable<Workflow['tasks']>
  idleSince?: string
  label?: string
}) {
  if (!tasks.length) return <p>后端返回的子任务列表为空。</p>
  return (
    <ol className="subtasks" aria-label={label}>
      {tasks.map((task) => {
        const progress = visibleResult(task.status, task.summary, idleSince)
        return <li key={task.id}>
          <strong>T{task.id}</strong>
          <span className="counter">{task.priority}</span>
          <div>
            <strong>{task.title}</strong>
            <div className="task-checks"><span>验收标准</span><div><Acceptance text={task.acceptance} /></div></div>
            {progress.detail && <div className="task-update">进展 · {progress.detail}</div>}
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

export function planDocument(task?: TaskView, workflow?: Workflow | null) {
  const doc = task
    ? { goal: task.goal ?? '', scope: task.scope ?? '', acceptance: task.acceptance ?? '' }
    : workflow?.document
  return doc && Object.values(doc).some(value => value?.trim()) ? doc : undefined
}

// 明细可能随日志窗口在任务面板和执行流程下方切换，开合状态由同一请求持有。
export function usePlanDetails({ task, workflow, idleSince, live }: {
  task?: TaskView; workflow?: Workflow | null; idleSince?: string; live?: boolean
}) {
  const doc = planDocument(task, workflow)
  const tasks = task ? planRows(task, live ? workflow : undefined) : workflow?.tasks
  const authorization = task?.requires_execution_authorization ? task.revision : undefined
  const documentSection = useSectionState(authorization)
  const taskSection = useSectionState(authorization)
  const rows = tasks && (tasks.length > 0 || !task) ? tasks : undefined
  if (!doc && !rows) return null
  return <>
    {doc && (
      <details id="plan-document" {...documentSection}>
        <summary><FileText size={15} />需求文档{!task && ' · 脱敏摘要'}</summary>
        <RequirementDocument document={doc} />
      </details>
    )}
    {rows && (
      <details id="plan-tasks" {...taskSection}>
        <summary><ListOrdered size={15} />{task
          ? '子任务与回执 · 已完成 ' + task.completed_ids.length + ' / ' + rows.length
          : '子任务 · ' + rows.length + ' · 脱敏摘要'}</summary>
        <Subtasks tasks={rows} idleSince={idleSince}
          label={task ? '按原编号排列的子任务与回执' : undefined} />
        {task && <p>完成数以当前版本保存的回执为准。任务变化时自动更新。</p>}
      </details>
    )}
  </>
}

export function showPlan(id: 'plan-document' | 'plan-tasks') {
  const panel = document.querySelector<HTMLDetailsElement>('details#' + id)
  if (!panel) return
  panel.open = true
  panel.querySelector('summary')?.focus({ preventScroll: true })
  panel.scrollIntoView({ block: 'start' })
}
