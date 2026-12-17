import { useEffect, useState, type ReactNode } from 'react'
import { FileText, ListOrdered, Route } from 'lucide-react'
import { developmentProgress, planRows, visibleResult } from './development-progress'
import { StatusIcon } from './FlowPanel'
import { roleName } from './labels'
import type { TaskView } from './task-api'
import type { Trace } from './trace'
import { documentFields, type StageKey, type Workflow } from './workflow'
import './development-progress.css'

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

function PlanSection({ id, title, authorization, children }: {
  id: string; title: ReactNode; authorization?: number; children: ReactNode
}) {
  const [open, setOpen] = useState(!!authorization)
  useEffect(() => {
    if (authorization) setOpen(true)
  }, [authorization])
  return <details id={id} open={open} onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{title}</summary>
    {children}
  </details>
}

export function PlanDetails({ task, workflow, idleSince, live }: {
  task?: TaskView; workflow?: Workflow | null; idleSince?: string; live?: boolean
}) {
  const doc = task
    ? { goal: task.goal ?? '', scope: task.scope ?? '', acceptance: task.acceptance ?? '' }
    : workflow?.document
  const tasks = task ? planRows(task, live ? workflow : undefined) : workflow?.tasks
  const authorization = task?.requires_execution_authorization ? task.revision : undefined
  return <>
    {doc && Object.values(doc).some(value => value?.trim()) && (
      <PlanSection id="plan-document" authorization={authorization}
        title={<><FileText size={15} />需求文档{!task && ' · 脱敏摘要'}</>}>
        <RequirementDocument document={doc} />
      </PlanSection>
    )}
    {tasks && (tasks.length > 0 || !task) && (
      <PlanSection id="plan-tasks" authorization={authorization}
        title={<><ListOrdered size={15} />{task
          ? '子任务与回执 · 已完成 ' + task.completed_ids.length + ' / ' + tasks.length
          : '子任务 · ' + tasks.length + ' · 脱敏摘要'}</>}>
        <Subtasks tasks={tasks} idleSince={idleSince}
          label={task ? '按原编号排列的子任务与回执' : undefined} />
        {task && <p>完成数以当前版本保存的回执为准。任务变化时自动更新。</p>}
      </PlanSection>
    )}
  </>
}

export function DevelopmentProgress({ trace, workflow, hasTask }: {
  trace: Trace; workflow?: Workflow | null; hasTask: boolean
}) {
  const [selected, select] = useState<StageKey>()
  function showStage(key: StageKey) {
    select(key)
    const target = ['document', 'validation', 'enhancement'].includes(key) ? 'plan-document'
      : ['breakdown', 'prioritization'].includes(key) ? 'plan-tasks' : undefined
    const panel = target && document.querySelector<HTMLDetailsElement>('details#' + target)
    if (panel) {
      panel.open = true
      panel.querySelector('summary')?.focus({ preventScroll: true })
      panel.scrollIntoView({ block: 'start' })
    }
  }
  const stages = developmentProgress(trace, workflow)
  const current =
    stages.find((item) => item.key === selected) ??
    stages.find((item) => item.state === 'failed' || item.state === 'blocked') ??
    stages.find((item) => item.stale) ??
    stages.find((item) => item.state === 'running') ??
    stages.filter((item) => item.state === 'success').at(-1) ??
    stages[0]
  const failure = trace.events.find((e) =>
    [
      'agent.plan.failed',
      'request.tracking.failed',
      'request.failed',
      'request.blocked',
      'router.failed',
    ].includes(e.event),
  )
  return (
    <section className="panel development-progress" aria-label="开发流程">
      <div className="progress-heading">
        <h2>
          <Route />
          开发流程
        </h2>
        {!workflow && (
          <span role="status" className={workflow === null ? 'danger-text' : undefined}>
            {workflow === null ? '流程数据无效，仅显示日志记录' : '仅收到日志，缺少记录的环节无法确认'}
          </span>
        )}
        {selected && (
          <button className="link" onClick={() => select(undefined)}>
            跟随进度
          </button>
        )}
      </div>
      <ol className="stage-list" aria-label="处理阶段">
        {stages.map((item) => (
          <li key={item.key}>
            <button
              type="button"
              aria-pressed={current.key === item.key}
              aria-controls="stage-detail"
              onClick={() => showStage(item.key)}
            >
              <strong>{item.name}</strong>
              <span>
                <StatusIcon state={item.state} />
                {item.label}
              </span>
            </button>
          </li>
        ))}
      </ol>
      <div className="stage-detail" id="stage-detail" aria-live="polite">
        <strong>{current.name}</strong> · {hasTask && current.key === 'document' && current.state === 'success'
          ? '已生成需求文档，可在原任务中核对目标、范围与限制及验收标准。'
          : current.detail}
      </div>
      {failure && (
        <div className="notice" role="status">
          {failure.message}
        </div>
      )}
      {!hasTask && <PlanDetails workflow={workflow} idleSince={trace.idleSince} />}
    </section>
  )
}
