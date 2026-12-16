import { ExternalLink, ListChecks, Plus, Trash2 } from 'lucide-react'
import { CopyButton } from './Details'
import { intentName, roleList, roleName, roles, stateText, statusName } from './labels'
import type { TaskRecord } from './plan-progress'
import { priorities, roleReceipt, taskBrief, type Draft, type Task } from './work-plan'

type EditorProps = { tasks: Task[]; change: (items: Task[]) => void; locked: boolean }

export function TaskEditor({ tasks, change, locked }: EditorProps) {
  function add() {
    const id = (tasks.at(-1)?.id ?? 0) + 1
    change([...tasks, { id, title: '', role: '', priority: 'P1', dependsOn: [], acceptance: '' }])
  }
  return (
    <>
      {!tasks.length && <small>暂无任务。按交付物添加任务，并为每项指定建议角色和验收标准。</small>}
      {tasks.map((task) => {
        const others = tasks.filter((t) => t.id !== task.id)
        const referenced = others.some((t) => t.dependsOn.includes(task.id))
        function update(fields: Partial<Task>) {
          change(tasks.map((t) => (t === task ? { ...t, ...fields } : t)))
        }
        return (
          <fieldset key={task.id} disabled={locked} className="panel plan-body">
            <div className="row">
              <h2>
                <ListChecks /> T{task.id}
              </h2>
              {referenced && <small>解除其他任务对该项的依赖后可删除</small>}
              <button
                className="icon-button"
                aria-label={'删除 T' + task.id}
                disabled={referenced}
                onClick={() => {
                  if (window.confirm('删除任务 T' + task.id + '？')) change(others)
                }}
              >
                <Trash2 />
              </button>
            </div>
            <div className="task-fields">
              <label>
                交付物
                <input value={task.title} onChange={(e) => update({ title: e.target.value })} />
              </label>
              <label>
                建议角色
                <select value={task.role} onChange={(e) => update({ role: e.target.value })}>
                  <option value="">请选择</option>
                  {Object.entries(roles).map(([key, name]) => (
                    <option key={key} value={key}>
                      {name}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                优先级
                <select value={task.priority} onChange={(e) => update({ priority: e.target.value })}>
                  {priorities.map((value) => (
                    <option key={value}>{value}</option>
                  ))}
                </select>
              </label>
            </div>
            <label>
              本项验收标准
              <textarea
                rows={2}
                value={task.acceptance}
                onChange={(e) => update({ acceptance: e.target.value })}
              />
            </label>
            {!!others.length && (
              <details>
                <summary>前置任务 · {task.dependsOn.map((id) => 'T' + id).join('、') || '无'}</summary>
                {others.map(({ id, title }) => (
                  <label key={id} className="dependency">
                    <input
                      type="checkbox"
                      checked={task.dependsOn.includes(id)}
                      onChange={(e) =>
                        update({
                          dependsOn: e.target.checked
                            ? [...task.dependsOn, id]
                            : task.dependsOn.filter((v) => v !== id),
                        })
                      }
                    />
                    T{id} {title}
                  </label>
                ))}
              </details>
            )}
          </fieldset>
        )
      })}
      {!locked && (
        <button className="outline" onClick={add}>
          <Plus size={16} /> 添加任务
        </button>
      )}
    </>
  )
}

type ScheduleProps = {
  draft: Draft
  records: TaskRecord[]
  link: (id: number, request: string) => void
  openRequest: (id: string) => void
}

export function TaskSchedule({ draft, records, link, openRequest }: ScheduleProps) {
  return (
    <>
      <section className="panel plan-body">
        <h2 id="plan-schedule" tabIndex={-1}>
          建议顺序 · 手动交接
        </h2>
        <span>先核对前置任务。把单项材料复制到项目对话，另行明确授权。项目经理和代码审查只读。</span>
        <small>编号由你手动关联。开发授权仅显示请求中的执行标记，页面不自动分派、重试或验收。</small>
      </section>
      {records.map(({ task, request, trace, hint, authorized, readOnly, state }, index) => {
        const brief = taskBrief(draft, task)
        return (
          <section className="panel plan-body" key={task.id}>
            <div className="row">
              <span className="counter">第 {index + 1} 项</span>
              <strong>
                T{task.id} · {task.title}
              </strong>
              <span className="pill violet">
                {task.priority} · {roleName(task.role)}
              </span>
            </div>
            <span>前置任务 · {task.dependsOn.map((v) => 'T' + v).join('、') || '无'}</span>
            <span>验收标准 · {task.acceptance}</span>
            <details>
              <summary>查看交接材料</summary>
              <textarea
                aria-label={'T' + task.id + ' 交接材料'}
                readOnly
                rows={7}
                value={brief}
                onFocus={(e) => e.target.select()}
              />
              <CopyButton text={brief} label="复制交接材料" />
            </details>
            <div className="row tracking">
              <label>
                关联请求
                <input
                  id={'plan-link-' + task.id}
                  aria-label={'T' + task.id + ' 关联请求'}
                  value={request}
                  placeholder="粘贴完整请求编号"
                  onChange={(e) => link(task.id, e.target.value)}
                />
              </label>
              <small role="status">
                {trace && (
                  <>
                    请求 · {trace.intent ? intentName(trace.intent) : '意图未记录'} ·{' '}
                    {trace.status ? statusName(trace.status) : stateText[trace.state]} · 实际调用{' '}
                    {roleList(trace.calledRoles)}
                    <br />
                    {readOnly ? (
                      state === 'success' ? (
                        '已返回只读答复'
                      ) : (
                        '只读角色'
                      )
                    ) : (
                      <>
                        {authorized == null ? '授权未确认' : authorized ? '请求有执行标记' : '请求未授权'}
                        {' · '}
                        {roleReceipt(trace, task.role)}
                      </>
                    )}
                    <br />
                  </>
                )}
                {state === 'pending' ? '未关联' : hint}
              </small>
              {trace && (
                <button className="outline" onClick={() => openRequest(trace.id)}>
                  查看监测 <ExternalLink size={14} />
                </button>
              )}
            </div>
          </section>
        )
      })}
    </>
  )
}
