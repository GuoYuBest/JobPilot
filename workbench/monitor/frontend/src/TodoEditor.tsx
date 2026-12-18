import { useEffect, useRef, useState } from 'react'
import { Trash2, X } from 'lucide-react'
import { isTodo, limits, priorities, statuses, todoStages, type Todo, type TodoStage } from './todos'
import { projectTodos } from './todo-catalog'

type Props = {
  item: Todo
  categories: string[]
  close: () => void
  save: (item: Todo | null) => void
  error: string
}

export function TodoEditor({ item, categories, close, save, error }: Props) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [draft, setDraft] = useState(item)
  const adding = !item.id
  const title = adding ? '新增任务' : '编辑任务'
  const original = projectTodos.find((row) => row.id === item.id)
  useEffect(() => {
    const current = dialog.current!
    current.showModal()
    current.querySelector('input')?.focus()
    return () => current.close()
  }, [])
  return (
    <dialog ref={dialog} className="todo-editor" aria-label={title} onCancel={close}>
      <div className="panel-bar">
        <h2>{title}</h2>
        <button className="icon-button" aria-label="关闭" onClick={close}><X /></button>
      </div>
      <form
        onSubmit={(event) => {
          event.preventDefault()
          const next = {
            ...draft,
            id: item.id || crypto.randomUUID(),
            title: draft.title.trim(),
            category: draft.category.trim(),
            note: draft.note.trim(),
          }
          if (isTodo(next)) save(next)
        }}
      >
        <label>
          任务名称
          <input
            required maxLength={limits.title} value={draft.title}
            placeholder="简要描述要解决的问题"
            onChange={(event) => setDraft({ ...draft, title: event.target.value })}
          />
        </label>
        <label>
          分类
          <input
            required list="todo-categories" maxLength={limits.category} value={draft.category}
            placeholder="选择已有分类，或输入新分类"
            onChange={(event) => setDraft({ ...draft, category: event.target.value })}
          />
          <datalist id="todo-categories">
            {categories.map((category) => <option key={category} value={category} />)}
          </datalist>
        </label>
        <div className="row">
          <label>
            开发阶段
            <select
              value={draft.stage ?? 'unplanned'}
              onChange={(event) => setDraft({ ...draft, stage: event.target.value as TodoStage })}
            >
              {Object.entries(todoStages).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
            </select>
          </label>
          <label>
            优先级
            <select value={draft.priority} onChange={(e) => setDraft({ ...draft, priority: e.target.value as Todo['priority'] })}>
              {Object.entries(priorities).map(([key, name]) => <option key={key} value={key}>{key} {name}</option>)}
            </select>
          </label>
          <label>
            状态
            <select value={draft.status} onChange={(e) => setDraft({ ...draft, status: e.target.value as Todo['status'] })}>
              {Object.entries(statuses).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
            </select>
          </label>
        </div>
        <label>
          说明（选填）
          <textarea
            maxLength={limits.note} rows={3} value={draft.note}
            placeholder="记录进展或验收条件，请勿填写密钥或个人信息"
            onChange={(event) => setDraft({ ...draft, note: event.target.value })}
          />
        </label>
        {error && <div className="notice" role="alert">{error}</div>}
        <div className="row todo-actions">
          {original ? (
            <button type="button" className="link" onClick={() => setDraft(original)}>恢复项目初始值</button>
          ) : !adding && (
            <button
              type="button" className="danger-text"
              onClick={() => { if (window.confirm('确定删除这条本地任务吗？')) save(null) }}
            >
              <Trash2 size={15} /> 删除
            </button>
          )}
          <button type="button" className="outline" onClick={close}>取消</button>
          <button type="submit" className="todo-primary" disabled={!draft.title.trim() || !draft.category.trim()}>
            保存
          </button>
        </div>
      </form>
    </dialog>
  )
}
