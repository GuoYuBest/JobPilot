import { useRef, useState } from 'react'
import { FileText, ListOrdered, Route } from 'lucide-react'
import { developmentProgress, visibleResult } from './development-progress'
import { StatusIcon } from './FlowPanel'
import { roleName } from './labels'
import type { Trace } from './trace'
import { documentFields, type StageKey, type Workflow } from './workflow'
import './development-progress.css'

export function RequirementDocument({ document }: { document: NonNullable<Workflow['document']> }) {
  const keys = (Object.keys(documentFields) as (keyof typeof documentFields)[]).filter((key) =>
    document[key]?.trim(),
  )
  if (!keys.length) return <p>暂无需求文档内容。</p>
  return (
    <dl className="requirement-document">
      {keys.map((key) => (
        <div key={key}>
          <dt>{documentFields[key]}</dt>
          <dd>{document[key]}</dd>
        </div>
      ))}
    </dl>
  )
}

export function Subtasks({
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
            <div>验收标准 · {task.acceptance}</div>
            {progress.detail && <div>进展 · {progress.detail}</div>}
          </div>
          <span>{roleName(task.role)}</span>
          <span>前置 · {task.dependsOn.map((id) => 'T' + id).join('、') || '无'}</span>
          <span className={'pill ' + progress.state}>{progress.label}</span>
        </li>
      })}
    </ol>
  )
}

export function DevelopmentProgress({ trace, workflow }: { trace: Trace; workflow?: Workflow | null }) {
  const [selected, select] = useState<StageKey>()
  const documentPanel = useRef<HTMLDetailsElement>(null)
  const tasksPanel = useRef<HTMLDetailsElement>(null)
  function showStage(key: StageKey) {
    select(key)
    if (documentPanel.current && ['document', 'validation', 'enhancement'].includes(key)) {
      documentPanel.current.open = true
    }
    if (tasksPanel.current && ['breakdown', 'prioritization'].includes(key)) {
      tasksPanel.current.open = true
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
  const document = workflow?.document
  const tasks = workflow?.tasks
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
        <strong>{current.name}</strong> · {current.detail}
      </div>
      {failure && (
        <div className="notice" role="status">
          {failure.message}
        </div>
      )}
      {document && (
        <details ref={documentPanel}>
          <summary>
            <FileText size={15} />
            需求文档
          </summary>
          <RequirementDocument document={document} />
        </details>
      )}
      {tasks && (
        <details ref={tasksPanel}>
          <summary>
            <ListOrdered size={15} />
            子任务 · {tasks.length}
          </summary>
            <Subtasks tasks={tasks} idleSince={trace.idleSince} />
        </details>
      )}
    </section>
  )
}
