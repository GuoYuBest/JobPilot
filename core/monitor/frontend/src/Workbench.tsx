import { useMemo, useRef, useState, type ReactNode } from 'react'
import {
  ArrowRight,
  ClipboardList,
  FilePenLine,
  ListChecks,
  Milestone,
  Pencil,
  RotateCcw,
  ShieldCheck,
  X,
} from 'lucide-react'
import { CopyButton } from './Details'
import { TaskEditor, TaskSchedule } from './TaskPlan'
import { planProgress, trackTasks } from './plan-progress'
import type { Trace } from './trace'
import {
  analysisRequest,
  checks,
  emptyDraft,
  parseProposal,
  previewOrder,
  requirements,
  type Draft,
  type Task,
} from './work-plan'
import './workbench.css'

type Proposal = ReturnType<typeof parseProposal>

function AnalysisDialog({ original, apply }: { original: string; apply: (proposal: Proposal) => void }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [text, setText] = useState('')
  const [error, setError] = useState('')
  const request = analysisRequest(original)
  function importDraft() {
    let proposal: Proposal
    try {
      proposal = parseProposal(text)
    } catch (err) {
      setError(err instanceof Error ? err.message : '分析结果无法读取。')
      return
    }
    apply(proposal)
    setText('')
    dialog.current?.close()
  }
  return (
    <>
      <button className="outline" disabled={!original.trim()} onClick={() => dialog.current?.showModal()}>
        <ClipboardList size={16} /> 整理为分析请求
      </button>
      <dialog className="analysis-dialog" ref={dialog} aria-label="项目经理分析">
        <div className="panel-bar">
          <h2>项目经理分析</h2>
          <button className="icon-button" aria-label="关闭分析" onClick={() => dialog.current?.close()}>
            <X />
          </button>
        </div>
        <div className="plan-body">
          <div className="row">
            <h3>1. 核对后复制到本项目对话</h3>
            <CopyButton text={request} label="复制分析请求" />
          </div>
          <textarea
            aria-label="只读分析请求"
            rows={8}
            value={request}
            readOnly
            onFocus={(e) => e.target.select()}
          />
          <label>
            2. 粘贴项目经理返回的 JSON
            <textarea
              rows={6}
              value={text}
              placeholder="仅导入建议。请检查内容与原话是否相符，特别是限制和否定条件。"
              onChange={(e) => {
                setText(e.target.value)
                setError('')
              }}
            />
          </label>
          {error && (
            <div className="notice" role="alert">
              {error}
            </div>
          )}
          <div className="row">
            <small>导入将替换当前草稿和任务，保留原话，仍需人工确认。</small>
            <button className="plan-action" disabled={!text.trim()} onClick={importDraft}>
              导入草稿
            </button>
          </div>
        </div>
      </dialog>
    </>
  )
}

type Props = {
  traces: Trace[]
  notice: ReactNode
  openRequest: (id: string) => void
}

export function Workbench({ traces, notice, openRequest }: Props) {
  const page = useRef<HTMLElement>(null)
  const currentStage = useRef<HTMLButtonElement>(null)
  const [stage, setStage] = useState(0)
  const [original, setOriginal] = useState('')
  const [draft, setDraft] = useState(emptyDraft)
  const [confirmed, setConfirmed] = useState(false)
  const [tasks, setTasks] = useState<Task[]>([])
  const [links, setLinks] = useState<Record<number, string>>({})
  const [imported, setImported] = useState(false)
  const preview = useMemo(() => previewOrder(tasks), [tasks])
  const records = useMemo(
    () => trackTasks(confirmed ? preview.order : [], links, traces),
    [confirmed, preview, links, traces],
  )
  const { steps, focus, issue } = planProgress(original, draft, confirmed, preview, records)
  const hasLinks = Object.values(links).some((value) => value.trim())
  const stages = [
    { icon: FilePenLine, title: '需求管理', status: confirmed ? '已确认' : '待确认', enabled: true },
    { icon: ListChecks, title: '任务管理', status: tasks.length + ' 项', enabled: confirmed },
    {
      icon: Milestone,
      title: '任务调度',
      status: '预览与跟踪',
      enabled: confirmed && !!preview.order.length,
    },
  ]

  function showStage(index: number, target?: string) {
    setStage(index)
    requestAnimationFrame(() => {
      const element = target && document.getElementById(target)
      if (element) {
        element.focus({ preventScroll: true })
        element.scrollIntoView({ block: 'center' })
      } else {
        page.current?.scrollTo(0, 0)
        currentStage.current?.focus({ preventScroll: true })
      }
    })
  }

  function reset() {
    if (!window.confirm('清空本页的需求、任务和关联编号？已发出的请求不会受到影响。')) return
    setOriginal('')
    setDraft(emptyDraft)
    setConfirmed(false)
    setTasks([])
    setLinks({})
    setImported(false)
    showStage(0)
  }

  function editPlan() {
    if (hasLinks && !window.confirm('修改计划会清除本页的请求关联，是否继续？')) return
    setLinks({})
    if (stage === 0) setConfirmed(false)
  }

  function renderFields(group: typeof requirements | typeof checks) {
    return (
      <div className="draft-fields">
        {Object.entries(group).map(([key, [label, hint]]) => {
          return (
            <label key={key}>
              {label}
              {(key === 'comparison' || key === 'ab') && '（选填）'}
              <textarea
                id={'plan-' + key}
                rows={2}
                readOnly={confirmed}
                value={draft[key as keyof Draft]}
                placeholder={hint}
                onChange={(e) => setDraft({ ...draft, [key]: e.target.value })}
              />
            </label>
          )
        })}
      </div>
    )
  }

  return (
    <main ref={page} className="workbench" spellCheck={false}>
      <div className="plan-frame">
        <div className="summary">
          <h1>Agent 开发工作台</h1>
          <div className="row">
            <small>仅当前页保留，刷新后清空</small>
            <button className="outline" onClick={reset}>
              <RotateCcw size={14} /> 新建需求
            </button>
          </div>
        </div>
        <section className="panel plan-progress" aria-label="关键步骤">
          <ol>
            {steps.map(({ title, label, state }, index) => (
              <li key={title} className={state} aria-current={title === focus.title ? 'step' : undefined}>
                <span aria-hidden="true">{index + 1}</span>
                <strong>{title}</strong>
                <small>{label}</small>
              </li>
            ))}
          </ol>
          <div className="row">
            <div role="status">
              <strong>{focus.title}</strong>
              {focus.hint}
            </div>
            <button className="outline" onClick={() => showStage(focus.stage, focus.target)}>
              定位步骤 <ArrowRight size={14} />
            </button>
          </div>
        </section>
        {(stage === 2 || hasLinks) && notice}
        <nav className="plan-steps" aria-label="开发阶段">
          {stages.map(({ icon: Icon, title, status, enabled }, i) => (
            <button
              key={title}
              ref={stage === i ? currentStage : undefined}
              disabled={!enabled}
              aria-current={stage === i ? 'step' : undefined}
              onClick={() => showStage(i)}
            >
              <Icon size={18} /> {title} <small>{status}</small>
            </button>
          ))}
        </nav>
        <div className="plan-stage" key={stage}>
          {stage === 0 && (
            <>
              <section className="panel">
                <div className="panel-bar">
                  <h2>
                    <FilePenLine /> 需求原话
                  </h2>
                  {confirmed ? (
                    <button className="outline" onClick={editPlan}>
                      <Pencil size={14} /> 修改需求
                    </button>
                  ) : (
                    <AnalysisDialog
                      key={original}
                      original={original}
                      apply={(proposal) => {
                        setDraft(proposal.draft)
                        setTasks(proposal.tasks)
                        setImported(true)
                      }}
                    />
                  )}
                </div>
                <div className="plan-body">
                  <textarea
                    id="plan-original"
                    rows={3}
                    aria-label="需求原话"
                    placeholder="用自己的话描述要解决的问题。请勿输入密钥、凭据或个人资料。"
                    value={original}
                    readOnly={confirmed}
                    onChange={(e) => setOriginal(e.target.value)}
                  />
                  <small>
                    可以手动填写下方内容，或将分析请求复制到项目对话后导入建议。页面不会调用模型或启动开发。
                  </small>
                </div>
              </section>
              {imported && !confirmed && (
                <div className="notice" role="status">
                  已导入建议和 {tasks.length} 项任务。请对照当前原话复核，确认后再编辑任务。
                </div>
              )}
              <section className="panel">
                <div className="panel-bar">
                  <h2>
                    <ClipboardList /> 结构化需求
                  </h2>
                  <small>待澄清问题解决后请清空该项</small>
                </div>
                {renderFields(requirements)}
              </section>
              <section className="panel">
                <div className="panel-bar">
                  <h2>
                    <ShieldCheck /> 合理性验证
                  </h2>
                  <small>记录依据与风险，填写方案不代表已完成实验</small>
                </div>
                {renderFields(checks)}
              </section>
              <div className="summary">
                <span role="status">
                  {issue ?? '请核实全部内容。确认需求仅用于整理任务，不授予开发权限。'}
                </span>
                <button
                  id="plan-confirm"
                  className="plan-action"
                  disabled={!!issue}
                  onClick={() => {
                    setConfirmed(true)
                    showStage(1)
                  }}
                >
                  {confirmed ? '查看任务' : '确认需求并拆分'} <ArrowRight size={16} />
                </button>
              </div>
            </>
          )}
          {stage === 1 && (
            <>
              <section className="panel">
                <div className="panel-bar">
                  <h2 id="plan-editor" tabIndex={-1}>
                    <ListChecks /> 任务拆分
                  </h2>
                  {hasLinks && (
                    <button className="outline" onClick={editPlan}>
                      修改任务
                    </button>
                  )}
                </div>
                <div className="plan-body">
                  <strong>{draft.goal}</strong>
                  <small>总体验收 · {draft.acceptance}</small>
                </div>
              </section>
              <TaskEditor tasks={tasks} change={setTasks} locked={hasLinks} />
              <div className="summary">
                <span role="status">
                  {preview.issue ??
                    (tasks.length ? '前置任务优先，依赖满足后按 P0、P1、P2 排序。' : '请先添加任务。')}
                </span>
                <button className="plan-action" disabled={!preview.order.length} onClick={() => showStage(2)}>
                  预览调度顺序 <ArrowRight size={16} />
                </button>
              </div>
            </>
          )}
          {stage === 2 && (
            <TaskSchedule
              draft={draft}
              records={records}
              link={(id, request) => setLinks({ ...links, [id]: request })}
              openRequest={openRequest}
            />
          )}
        </div>
      </div>
    </main>
  )
}
