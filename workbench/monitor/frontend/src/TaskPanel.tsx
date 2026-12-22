import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { ClipboardList, RefreshCw } from 'lucide-react'
import { recentTaskActivity } from './execution-flow'
import { roleList } from './labels'
import { requestHash } from './request-link'
import { TaskGuidance } from './TaskGuidance'
import {
  actionNames,
  clarificationLength,
  makeDecision,
  readTask,
  sendDecision,
  stopReasons,
  taskPhases,
  taskStatuses,
  TaskReadError,
  type DecisionAction,
  type TaskView,
} from './task-api'
import { useTaskRead } from './use-task-read'
import type { Trace } from './trace'
import type { Workflow } from './workflow'
import './task-panel.css'

function pollDelay(task: TaskView) {
  if (task.status === 'waiting_confirmation') return 10000
  return ['ready', 'unconfirmed', 'cancel_requested'].includes(task.status) ? 3000 : 0
}

function DecisionControls({
  task,
  disabled,
  confirming,
  submit,
}: {
  task: TaskView
  disabled: boolean
  confirming: boolean
  submit: (action: DecisionAction, draft: string, authorized: boolean) => void
}) {
  const [draft, setDraft] = useState('')
  const [checked, setChecked] = useState(false)
  // 服务重启后即使版本不变，也必须重新核对授权。
  useEffect(() => setChecked(false), [task.decision_token, disabled])
  const length = clarificationLength(task, draft)
  const pending = task.pending_clarification
  const authorize = task.requires_execution_authorization
  const roles = [...new Set(task.tasks.map((item) => item.role))]
  return (
    <fieldset disabled={disabled} className="task-decisions" aria-label="原任务操作">
      {task.actions.includes('supplement') && (
        <>
          {pending && (
            <div className="task-text">
              <strong>已保存的补充</strong>
              {'\n'}
              {pending}
            </div>
          )}
          <label htmlFor="clarification">
            答复或补充 <span className={length > 4096 ? 'danger-text' : ''}>{length} / 4096 字</span>
          </label>
          <textarea
            id="clarification"
            rows={3}
            placeholder={pending ? '追加内容请先点「补充说明」保存' : '填写答复或写明所选方案'}
            autoComplete="off"
            spellCheck={false}
            value={draft}
            aria-describedby="clarification-help"
            aria-invalid={length > 4096}
            onChange={(event) => setDraft(event.target.value)}
          />
          <span id="clarification-help" role="status">
            {length > 4096
              ? '含已保存的补充及换行，合计不能超过 4096 字。'
              : pending && draft.trim()
                ? '请先保存新增说明，再确认全部答复。'
                : '补充说明只保存文字。确认答复后仅进行只读规划，执行前会再次请求授权。'}
          </span>
        </>
      )}
      {confirming ? (
        <span>正在等待后续进度。若服务已中断，请先核对操作时间线并重新读取任务。</span>
      ) : authorize ? (
        <label className="grant">
          <input
            type="checkbox"
            autoComplete="off"
            checked={checked}
            onChange={(e) => setChecked(e.target.checked)}
          />
          我已核对第 {task.revision} 版的范围、子任务及验收条件，授权{roleList(roles)}按此计划继续执行
        </label>
      ) : (
        task.actions.includes('confirm') &&
        !task.actions.includes('supplement') && <span>本次确认仅允许继续只读规划。</span>
      )}
      <div className="row">
        {task.actions.map((action) => (
          <button
            key={action}
            type="button"
            className={'outline ' + action}
            disabled={(confirming && action === 'confirm') || !makeDecision(task, action, draft, checked)}
            onClick={() => submit(action, draft, checked)}
          >
            {actionNames[action]}
          </button>
        ))}
        {task.actions.includes('cancel') && <span>取消仅停止后续步骤，已执行的操作不会回滚。</span>}
      </div>
    </fieldset>
  )
}

function DecisionTimeline({ task }: { task: TaskView }) {
  const list = useRef<HTMLOListElement>(null)
  useEffect(() => {
    if (list.current) list.current.scrollTop = list.current.scrollHeight
  }, [task.timeline.length])
  return (
    <div className="decision-history">
      <strong>人工操作时间线</strong>
      {!task.timeline.length ? (
        <span>暂无人工操作</span>
      ) : (
        <ol ref={list} aria-label="人工操作时间线">
          {task.timeline.map((entry) => (
            <li key={entry.expected_revision}>
              <time dateTime={entry.timestamp}>
                {new Date(entry.timestamp).toLocaleString('zh-CN', { hour12: false })}
              </time>
              <span>第 {entry.expected_revision} 版</span>
              <strong>{actionNames[entry.action]}</strong>
              {entry.action === 'confirm' && (entry.authorized ? '授权执行' : '仅只读规划')}
            </li>
          ))}
        </ol>
      )}
    </div>
  )
}

type Props = {
  id: string; connection: string; pin: () => void; snapshot: ReturnType<typeof useTaskSnapshot>
  trace?: Trace; children?: ReactNode
}

function receiptNotice(task: TaskView, trace?: Trace) {
  // 接口也用 unknown_result 表示执行期间尚未提交回执，不能据此断言已停止。
  if (task.stop_reason && task.stop_reason !== 'unknown_result')
    return stopReasons[task.stop_reason] + '。请核对已有回执和工作区，勿重复执行。'
  const step = task.task_id ? 'T' + task.task_id : taskPhases[task.phase]
  if (trace?.idleSince) {
    const time = trace.idleSince.slice(0, 19).replace('T', ' ')
    return step + ' 尚无本轮完成回执。最后活动于 ' + time +
      '，已超过 5 分钟没有新进展。请核对原进程和工作区，勿重复执行。'
  }
  if (task.recent_call !== undefined && recentTaskActivity(task, trace))
    return '已观测到近期调用，当前步骤的执行结果待核实。'
  if (task.recent_call === undefined && trace?.state === 'running') return null
  return step + ' 的执行结果尚未确认。请核对原任务和工作区，勿重复执行。'
}

export function useTaskSnapshot(
  id: string, connection: string, hidden: boolean, trace?: Trace, workflow?: Workflow | null,
) {
  const [submitting, setSubmitting] = useState(false)
  const [missingHistory, setMissingHistory] = useState(false)
  const revision = useRef(0)
  const read = useCallback(async (signal: AbortSignal) => {
    const next = await readTask(id, signal).catch((error: unknown) => {
      if (!signal.aborted && error instanceof TaskReadError && error.missingHistory) setMissingHistory(true)
      throw error
    })
    signal.throwIfAborted()
    if (next.revision < revision.current) throw Error('任务快照已过期')
    revision.current = next.revision
    return next
  }, [id])
  const snapshot = useTaskRead(
    read, pollDelay, connection + ':' + (trace?.status ?? ''), submitting || hidden || missingHistory, workflow,
  )
  function refresh() {
    setMissingHistory(false)
    snapshot.refresh()
  }
  return { ...snapshot, refresh, submitting, setSubmitting }
}

export function TaskPanel({ id, connection, pin, trace, children, snapshot }: Props) {
  const { data: task, failed, loading, refresh, submitting, setSubmitting } = snapshot
  const [feedback, setFeedback] = useState<{ error: boolean; text: string }>()
  const [confirmedRevision, setConfirmedRevision] = useState<number>()
  const busy = useRef(false)
  // 202 后短暂的 ready 仍可能允许 confirm，不能让连续点击再次启动规划。
  const confirming = task?.status === 'ready' &&
    (task.execution_handoff ? !task.execution_handoff.deferred : task.revision === confirmedRevision)
  const unconfirmed = task?.status === 'unconfirmed' && !failed
  const notice = unconfirmed
    ? receiptNotice(task, connection === 'connected' && trace?.id === id ? trace : undefined)
    : undefined
  function reload() {
    setFeedback(undefined)
    setConfirmedRevision(undefined)
    refresh()
  }
  async function submit(action: DecisionAction, draft: string, authorized: boolean) {
    if (busy.current || failed || loading || !task || task.request_id !== id) return
    if (confirming && action === 'confirm') return
    if (action === 'cancel' && !window.confirm('确定取消此任务的后续步骤？已执行的操作不会回滚。')) return
    busy.current = true
    setSubmitting(true)
    setFeedback(undefined)
    try {
      const result = await sendDecision(task, action, draft, authorized)
      setFeedback(result)
      if (!result.error && action === 'confirm') setConfirmedRevision(task.revision + 1)
    } catch {
      setFeedback({ error: true, text: '操作结果待核实。请核对任务版本与人工操作时间线，勿重复提交。' })
    } finally {
      refresh()
      setSubmitting(false)
      busy.current = false
    }
  }
  return (
    <section
      className="panel plan-details task-panel"
      aria-label="原任务进度"
      onFocus={pin}
      onPointerDown={pin}
    >
      <div className="progress-heading">
        <h2>
          <ClipboardList />
          {failed ? '原任务状态待核实' : task?.execution_handoff && task.status === 'ready'
            ? task.execution_handoff.deferred ? '等待重新确认执行'
              : task.execution_handoff.claimed_at ? '已接手，结果待核实' : '已受理，等待接手'
            : task?.delivery_commit
            ? '已核验交付 · ' + task.delivery_commit.slice(0, 8)
            : task?.status === 'waiting_confirmation' && task.stop_reason === 'repair_limit' ? '等待人工介入'
            : notice === null ? '等待当前步骤回执' : task ? taskStatuses[task.status] : '原任务进度'}
        </h2>
        {task && (
          <span>
            第 {task.revision} 版 · {taskPhases[task.phase]}
            {task.task_id && ' T' + task.task_id} · 已完成修复 {task.repair_rounds} / 3 轮
          </span>
        )}
        <button className="link" disabled={loading || submitting} onClick={reload}>
          <RefreshCw size={14} />
          重新读取任务
        </button>
      </div>
      {feedback && (
        <div
          role={feedback.error ? 'alert' : 'status'}
          className={feedback.error ? 'notice' : 'task-response'}
        >
          {feedback.text}
        </div>
      )}
      {(loading || submitting) && <div role="status">{submitting ? '正在提交决定…' : '正在核对原任务…'}</div>}
      {failed && (
        <div role="alert" className="notice">
          任务读取失败，当前状态无法核实。
          {snapshot.error instanceof TaskReadError && snapshot.error.missingHistory
            ? '历史快照缺少调用记录（503），无法核实进度。已暂停自动重读，可手动重新读取任务。'
            : snapshot.error instanceof TaskReadError && snapshot.error.status === 503
            ? '服务暂时无法读取任务记录（503）。请检查任务库和快照格式，页面会自动重读。'
            : '请重新读取后再操作。'}
        </div>
      )}
      {task && (
        <>
          {task.repair_source_request_id && (
            <p className="task-text"><a href={requestHash(task.repair_source_request_id)}>查看修复来源任务</a></p>
          )}
          {!trace && task.summary && (
            <div className="task-text"><strong>请求摘要</strong>{'\n'}{task.summary}</div>
          )}
          {task.question && !failed && (
            <div className="task-text question">
              <strong>{task.stop_reason === 'repair_limit' ? '自动修复已停止' : '待确认问题与方案'}</strong>
              {'\n'}
              {task.question}
            </div>
          )}
          {!failed && <TaskGuidance task={task} notice={notice} connected={connection === 'connected'}
            paused={loading || submitting || confirming || !!feedback?.error} />}
        </>
      )}
      {/* 日志窗口外的任务没有执行图，仍在原任务内提供核对依据。 */}
      {children}
      {task && (
        <>
          {task.actions.length > 0 && !failed && (
            <DecisionControls
              key={task.revision}
              task={task}
              disabled={loading || submitting}
              confirming={confirming}
              submit={submit}
            />
          )}
          <DecisionTimeline task={task} />
        </>
      )}
    </section>
  )
}
