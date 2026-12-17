import { memo, useEffect, useRef, useState } from 'react'
import {
  Activity, BrainCircuit, ChartColumn, CheckCheck, ChevronDown, ChevronRight, Circle, CircleCheck,
  CircleDot, ClipboardList, Columns3, FileSearch, Folder, Folders, Gauge, GitBranch, HardDrive,
  Layers, LibraryBig, ListFilter, MessagesSquare, Pencil, Plug, Plus, Search, Wrench,
} from 'lucide-react'
import {
  allTodos, filterTodos, groupTodos, priorities, readTodos, saveTodo, statuses, todoKey, type Todo,
} from './todos'
import { TodoEditor } from './TodoEditor'
import './todo-list.css'

const categoryIcons = new Map([
  ['任务执行与恢复', Activity],
  ['工具与环境', Wrench],
  ['监测台与交互', Columns3],
  ['需求分析与返工', ClipboardList],
  ['上下文与 Token', MessagesSquare],
  ['并行开发', GitBranch],
  ['质量评估', ChartColumn],
  ['MCP 工具接入', Plug],
  ['Agent 推理强度分配', Gauge],
  ['本地模型与训练数据', BrainCircuit],
  ['开发知识库 RAG', LibraryBig],
])
const statusIcons = { open: Circle, active: CircleDot, done: CircleCheck }

function TodoRow({ item, edit, update, disabled }: {
  item: Todo
  edit: () => void
  update: (next: Todo) => void
  disabled: boolean
}) {
  const Icon = statusIcons[item.status]
  return (
    <li className="todo-row">
      <label className={'todo-choice todo-' + item.priority}>
        {item.priority} {priorities[item.priority]}
        <select
          aria-label={item.title + '的优先级'} value={item.priority} disabled={disabled}
          onChange={(event) => update({ ...item, priority: event.target.value as Todo['priority'] })}
        >
          {Object.entries(priorities).map(([key, name]) => <option key={key} value={key}>{key} {name}</option>)}
        </select>
      </label>
      <div className="todo-text">
        <strong>{item.title}</strong>
        {item.note && <p>{item.note}</p>}
      </div>
      <label className={'todo-choice todo-' + item.status}>
        <Icon size={15} /> {statuses[item.status]} <ChevronDown size={14} />
        <select
          aria-label={item.title + '的状态'} value={item.status} disabled={disabled}
          onChange={(event) => update({ ...item, status: event.target.value as Todo['status'] })}
        >
          {Object.entries(statuses).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
        </select>
      </label>
      <button className="icon-button" title="编辑任务" aria-label={'编辑' + item.title} onClick={edit} disabled={disabled}>
        <Pencil />
      </button>
    </li>
  )
}

export const TodoList = memo(function TodoList() {
  const [{ items, failed }, setList] = useState(readTodos)
  const [filter, setFilter] = useState(allTodos)
  const [collapsed, setCollapsed] = useState<string[]>([])
  const [editor, setEditor] = useState<Todo>()
  const [error, setError] = useState('')
  const main = useRef<HTMLElement>(null)
  const categories = groupTodos(items)
  const matches = filterTodos(items, { ...filter, status: '' })
  const visible = groupTodos(filterTodos(matches, filter))
  const done = items.filter((item) => item.status === 'done').length
  const percent = Math.round(100 * done / items.length)

  useEffect(() => {
    const original = document.title
    document.title = 'ToDo List · JobPilot'
    const sync = (event: StorageEvent) => {
      if (event.key === todoKey || event.key === null) setList(readTodos())
    }
    window.addEventListener('storage', sync)
    return () => {
      document.title = original
      window.removeEventListener('storage', sync)
    }
  }, [])

  function showCategory(category: string) {
    setFilter({ ...allTodos, category })
    setCollapsed([])
    main.current?.scrollTo(0, 0)
  }

  function openEditor(item?: Todo, category = filter.category) {
    setError('')
    setEditor(item ?? {
      id: '', category, title: '', note: '',
      priority: (filter.priority || 'P1') as Todo['priority'],
      status: 'open',
    })
  }

  function save(previous: Todo, next: Todo | null) {
    const message = saveTodo(previous, next)
    const updated = readTodos()
    setList(updated)
    setError(message)
    if (message) return
    setEditor(undefined)
    if (editor && next && (!editor.id || editor.category !== next.category)) showCategory(next.category)
    if (!next && !updated.items.some((item) => item.category === filter.category)) showCategory('')
  }

  return (
    <>
      <aside className="todo-sidebar" aria-label="任务分类">
        <h2><Folders /> 任务分类</h2>
        <div className="todo-categories">
          {['', ...categories.keys()].map((category) => {
            const Icon = !category ? Layers : categoryIcons.get(category) ?? Folder
            return (
              <button key={category} aria-pressed={filter.category === category} onClick={() => showCategory(category)}>
                <Icon size={17} />
                <span>{category || '全部任务'}</span>
                <span className="counter">{categories.get(category)?.length ?? items.length}</span>
              </button>
            )
          })}
        </div>
        <div className="todo-progress">
          <div className="row"><CheckCheck size={17} /> 总体进度 <strong>{percent}%</strong></div>
          <progress value={done} max={items.length} aria-label="总体进度" />
          已解决 {done} / {items.length} 项
        </div>
        <div className="todo-storage">
          <HardDrive size={16} />
          <span>手动维护清单<br />更改仅存于本浏览器的当前端口</span>
        </div>
      </aside>
      <main ref={main} className="todo-main" aria-label="ToDo List">
        <div className="todo-toolbar">
          <div className="summary">
            <h1>{filter.category || '全部任务'}</h1>
            <button className="todo-primary" onClick={() => openEditor()} disabled={failed}>
              <Plus size={17} /> 新增任务
            </button>
          </div>
          <div className="todo-filters">
            <div className="todo-statuses" role="group" aria-label="按状态筛选">
              {Object.entries({ '': '全部', ...statuses }).map(([key, name]) => (
                <button
                  key={key} aria-pressed={filter.status === key}
                  onClick={() => { setFilter({ ...filter, status: key }); setCollapsed([]) }}
                >
                  {key && <i className={'todo-' + key} />}
                  {name} <span>{key ? matches.filter((item) => item.status === key).length : matches.length}</span>
                </button>
              ))}
            </div>
            <label className="outline">
              <ListFilter size={15} />
              <select
                aria-label="筛选优先级" value={filter.priority}
                onChange={(event) => { setFilter({ ...filter, priority: event.target.value }); setCollapsed([]) }}
              >
                <option value="">全部优先级</option>
                {Object.entries(priorities).map(([key, name]) => <option key={key} value={key}>{key} {name}</option>)}
              </select>
            </label>
            <label className="search">
              <Search size={15} />
              <input
                type="search" aria-label="搜索任务" placeholder="搜索任务、分类或说明" value={filter.search}
                onChange={(event) => { setFilter({ ...filter, search: event.target.value }); setCollapsed([]) }}
              />
            </label>
          </div>
        </div>
        {failed && <div className="notice" role="alert">本地清单无法读取，当前只读展示项目初始任务。请检查网站存储后刷新。</div>}
        {error && !editor && <div className="notice" role="alert">{error}</div>}
        {Array.from(visible, ([category, rows]) => {
          const hidden = collapsed.includes(category)
          const Icon = categoryIcons.get(category) ?? Folder
          const total = categories.get(category)!
          const solved = total.filter((item) => item.status === 'done').length
          return (
            <section className="panel todo-group" key={category} aria-label={category}>
              <div className="todo-heading">
                <h2>
                  <button
                    aria-expanded={!hidden}
                    onClick={() => setCollapsed(hidden ? collapsed.filter((c) => c !== category) : [...collapsed, category])}
                  >
                    {hidden ? <ChevronRight /> : <ChevronDown />}
                    <Icon /> {category} <span className="counter">{rows.length}</span>
                  </button>
                </h2>
                <span>已解决 {solved} / {total.length}</span>
                <progress value={solved} max={total.length} aria-label={category + '完成进度'} />
                <button
                  className="icon-button" disabled={failed} title="添加子任务" aria-label={'在' + category + '下添加子任务'}
                  onClick={() => openEditor(undefined, category)}
                >
                  <Plus />
                </button>
              </div>
              {!hidden && (
                <ul>
                  {rows.map((item) => (
                    <TodoRow
                      key={item.id} item={item} edit={() => openEditor(item)}
                      update={(next) => save(item, next)} disabled={failed}
                    />
                  ))}
                </ul>
              )}
            </section>
          )
        })}
        {!visible.size && (
          <div className="panel todo-empty">
            <FileSearch size={30} />
            <h2>没有符合条件的任务</h2>
            <button className="link" onClick={() => showCategory('')}>清空筛选</button>
          </div>
        )}
        {editor && (
          <TodoEditor
            item={editor} categories={[...categories.keys()]} error={error} save={(next) => save(editor, next)}
            close={() => { setEditor(undefined); setError('') }}
          />
        )}
      </main>
    </>
  )
})
