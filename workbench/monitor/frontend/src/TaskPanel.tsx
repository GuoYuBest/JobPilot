import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { ClipboardList, RefreshCw } from 'lucide-react'
import { recentTaskActivity } from './execution-flow'
import { requestHash } from './request-link'
import { TaskGuidance } from './TaskGuidance'
import {
  actionNames,
  readTask,
  stopReasons,
  taskPhases,
  taskStatuses,
  TaskReadError,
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
    read, pollDelay, connection + ':' + (trace?.status ?? ''), hidden || missingHistory, workflow,
  )
  function refresh() {
    setMissingHistory(false)
    snapshot.refresh()
  }
  return { ...snapshot, refresh }
}

export function TaskPanel({ id, connection, pin, trace, children, snapshot }: Props) {
  const { data: task, failed, loading, refresh } = snapshot
  const unconfirmed = task?.status === 'unconfirmed' && !failed
  const notice = unconfirmed
    ? receiptNotice(task, connection === 'connected' && trace?.id === id ? trace : undefined)
    : undefined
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
            ? task.execution_handoff.deferred ? '原执行已暂缓'
              : task.execution_handoff.claimed_at ? '已接手，结果待核实' : '已受理，未见接手记录'
            : task?.delivery_commit
            ? '已核验交付 · ' + task.delivery_commit.slice(0, 8)
            : task?.status === 'waiting_confirmation' && task.stop_reason === 'repair_limit' ? '等待人工介入'
            : task ? taskStatuses[task.status] : '原任务进度'}
        </h2>
        {task && (
          <span>
            第 {task.revision} 版 · {taskPhases[task.phase]}
            {task.task_id && ' T' + task.task_id} · 已完成修复 {task.repair_rounds} / 3 轮
          </span>
        )}
        <button className="link" disabled={loading} onClick={refresh}>
          <RefreshCw size={14} />
          重新读取任务
        </button>
      </div>
      {loading && <div role="status">正在核对原任务…</div>}
      {failed && (
        <div role="alert" className="notice">
          任务读取失败，当前状态无法核实。
          {snapshot.error instanceof TaskReadError && snapshot.error.missingHistory
            ? '历史快照缺少调用记录（503），无法核实进度。已暂停自动重读，可手动重新读取任务。'
            : snapshot.error instanceof TaskReadError && snapshot.error.status === 503
            ? '服务暂时无法读取任务记录（503）。请检查任务库和快照格式，页面会自动重读。'
            : '请重新读取任务。'}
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
          {!failed && <TaskGuidance task={task} notice={notice} paused={loading} />}
        </>
      )}
      {/* 日志窗口外的任务没有执行图，仍在原任务内提供核对依据。 */}
      {children}
      {task && <DecisionTimeline task={task} />}
    </section>
  )
}
