import { memo, useEffect, useRef, useState } from 'react'
import {
  Activity, BrainCircuit, ChartColumn, CheckCheck, ChevronDown, ChevronRight, Circle, CircleAlert, CircleCheck,
  CircleDot, ClipboardList, Columns3, FileSearch, Folder, Folders, Gauge, GitBranch, HardDrive,
  Layers, LibraryBig, ListFilter, MessagesSquare, Pencil, Plug, Plus, Search, Workflow, Wrench,
} from 'lucide-react'
import {
  allTodos, filterTodos, groupTodos, priorities, readTodos, saveTodo, statuses, todoKey, todoStages,
  type Todo, type TodoFilter, type TodoStage,
} from './todos'
import { TodoEditor } from './TodoEditor'
import './todo-list.css'

const categoryIcons = new Map([
  ['迭代一优化', Workflow],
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
        <span className="todo-stage-label">{todoStages[item.stage ?? 'unplanned']}</span>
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
  const categoryStages = new Set(categories.get(filter.category)?.map((item) => item.stage ?? 'unplanned'))
  const urgent = filterTodos(items, { ...allTodos, priority: 'urgent' }).length
  const stageItems = filterTodos(items, { ...filter, stage: '' })
  const matches = filterTodos(items, { ...filter, status: '' })
  const visible = groupTodos(filterTodos(matches, filter))
  const done = items.filter((item) => item.status === 'done').length
  const percent = Math.round(100 * done / items.length)

  useEffect(() => {
    const original = document.title
    document.title = '项目待办 · JobPilot'
    const sync = (event: StorageEvent) => {
      if (event.key === todoKey || event.key === null) setList(readTodos())
    }
    window.addEventListener('storage', sync)
    return () => {
      document.title = original
      window.removeEventListener('storage', sync)
    }
  }, [])

  function show(next: Partial<TodoFilter>) {
    setFilter({ ...allTodos, ...next })
    setCollapsed([])
    main.current?.scrollTo?.(0, 0)
  }

  function openEditor(item?: Todo, category = filter.category) {
    setError('')
    setEditor(item ?? {
      id: '', category, title: '', note: '',
      stage: filter.stage || 'unplanned',
      priority: filter.priority === 'urgent' ? 'P0' : (filter.priority || 'P1') as Todo['priority'],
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
    if (editor && next && (!editor.id || editor.category !== next.category || editor.stage !== next.stage)) {
      show({ category: next.category, stage: filter.stage ? next.stage : '' })
    }
    if (!next && !updated.items.some((item) => item.category === filter.category)) show({})
  }

  return (
    <>
      <aside className="todo-sidebar" aria-label="任务分类">
        <h2><Folders /> 任务分类</h2>
        <div className="todo-categories">
          {['', ...categories.keys()].map((category) => {
            const Icon = !category ? Layers : categoryIcons.get(category) ?? Folder
            return (
              <button key={category} aria-pressed={filter.category === category} onClick={() => show({ category })}>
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
      <main ref={main} className="todo-main" aria-label="项目待办">
        <div className="todo-toolbar">
          <div className="summary">
            <h1>{filter.category || '项目待办'}</h1>
            <button
              className="outline todo-urgent"
              aria-label={'未完成 P0 ' + urgent}
              aria-pressed={filter.priority === 'urgent'}
              title="查看所有分类中未解决和解决中的 P0 任务"
              onClick={() => show({ priority: filter.priority === 'urgent' ? '' : 'urgent' })}
            >
              <CircleAlert size={15} /> 未完成 P0 <strong>{urgent}</strong>
            </button>
            <button className="todo-primary" onClick={() => openEditor()} disabled={failed}>
              <Plus size={17} /> 新增任务
            </button>
          </div>
          <div className="todo-stages" role="group" aria-label="按开发阶段筛选">
            <button aria-pressed={!filter.stage} onClick={() => show({ ...filter, stage: '' })}>
              全部阶段 <span>{stageItems.length}</span>
            </button>
            {(Object.keys(todoStages) as TodoStage[]).map((stage, index) => {
              if (filter.category && !categoryStages.has(stage) && filter.stage !== stage) return null
              const count = stageItems.filter((item) => (item.stage ?? 'unplanned') === stage).length
              if (stage === 'unplanned' && !count && filter.stage !== stage) return null
              return (
                <button
                  key={stage} aria-pressed={filter.stage === stage}
                  onClick={() => show({ ...filter, stage })}
                >
                  {stage !== 'unplanned' && <b>0{index + 1}</b>}
                  {todoStages[stage]} <span>{count}</span>
                </button>
              )
            })}
          </div>
          <div className="todo-filters">
            <div className="todo-statuses" role="group" aria-label="按状态筛选">
              {Object.entries({ '': '全部', ...statuses }).map(([key, name]) => (
                <button
                  key={key} aria-pressed={filter.status === key}
                  disabled={filter.priority === 'urgent' && key === 'done'}
                  onClick={() => show({ ...filter, status: key })}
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
                onChange={(event) => show({ ...filter, priority: event.target.value })}
              >
                <option value="">全部优先级</option>
                {filter.priority === 'urgent' && <option value="urgent">未完成 P0</option>}
                {Object.entries(priorities).map(([key, name]) => <option key={key} value={key}>{key} {name}</option>)}
              </select>
            </label>
            <label className="search">
              <Search size={15} />
              <input
                type="search" aria-label="搜索任务" placeholder="搜索任务、分类或说明" value={filter.search}
                onChange={(event) => show({ ...filter, search: event.target.value })}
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
            <button className="link" onClick={() => show({})}>清空筛选</button>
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
