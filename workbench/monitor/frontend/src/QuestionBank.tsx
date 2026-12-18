import { useEffect, useMemo, useRef, useState } from 'react'
import {
  ArrowUpRight, BookOpen, ChevronLeft, ChevronRight, Download, FolderPlus, List, Pencil, Plus,
  RefreshCw, Search, SearchX, Trash2, Upload,
} from 'lucide-react'
import {
  focusedQuestion, readLibrary, saveLibrary, selectedBank, selectBank,
  type Dataset, type Library, type Question,
} from './quiz-api'
import { bankIssue, downloadText, exportExamples, findQuestions, scenario, upsert } from './question-bank'
import { BankEditor, type Editor } from './BankEditor'
import { useTaskRead } from './use-task-read'
import './question-bank.css'

function Reader({ bank, selected, select, edit, remove, disabled }: {
  bank: Dataset
  selected?: string
  select: (id: string) => void
  edit: (item: Question) => void
  remove: (item: Question, next?: string) => void
  disabled: boolean
}) {
  const [query, setQuery] = useState('')
  const [category, setCategory] = useState('')
  const [domain, setDomain] = useState('')
  const active = useRef<HTMLButtonElement>(null)
  const questions = bank.questions
  const categories = useMemo(() => [...new Set(questions.map(q => q.category))], [questions])
  const filter = categories.includes(category) ? category : ''
  const domains = [...new Set(questions.map(scenario).filter(Boolean))]
  const scope = domains.includes(domain) ? domain : ''
  const { matches, index, current } = useMemo(
    () => findQuestions(questions, query, selected, filter, scope), [questions, query, selected, filter, scope],
  )
  const filtered = !!(query.trim() || filter || scope)
  useEffect(() => {
    active.current?.scrollIntoView({ block: 'nearest' })
  }, [current?.id, query, filter, questions])

  return <div className="bank-layout">
    <section className="panel" aria-label="题目列表">
      <div className="bank-search">
        <div className="row">
          <h2><List />题目列表</h2>
          <span aria-live="polite">{filtered ? '匹配 ' + matches.length + ' / ' : '共 '}{questions.length} 道</span>
        </div>
        <label className="search">
          <Search size={16} />
          <input type="search" aria-label="搜索题目、标准答案或编号" placeholder="搜索题目、标准答案或 #编号"
            value={query} onChange={event => setQuery(event.target.value)} />
        </label>
        <div className="bank-filters">
          <select className="outline" aria-label="按分类筛选" value={filter} onChange={event => setCategory(event.target.value)}>
            <option value="">全部分类</option>
            {categories.map(value => <option key={value} value={value}>{value} · {questions.filter(q => q.category === value).length}</option>)}
          </select>
          {domains.length > 1 && <select className="outline" aria-label="按场景筛选" value={scope}
            onChange={event => setDomain(event.target.value)}>
            <option value="">全部场景</option>
            {domains.map(value => <option key={value} value={value}>{value} · {questions.filter(q => scenario(q) === value).length}</option>)}
          </select>}
        </div>
      </div>
      <div className="bank-list">
        {matches.map((item, position) => {
          const isActive = current.id === item.id
          return <button key={item.id} type="button" aria-current={isActive} tabIndex={isActive ? 0 : -1}
            ref={isActive ? active : undefined} onClick={() => select(item.id)}
            onKeyDown={event => {
              if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return
              event.preventDefault()
              const step = event.key === 'ArrowUp' ? -1 : 1
              const next = matches[position + step]
              if (next) {
                select(next.id)
                const button = step === 1 ? event.currentTarget.nextElementSibling : event.currentTarget.previousElementSibling
                if (button instanceof HTMLButtonElement) button.focus()
              }
            }}>
            <span>{String(item.number).padStart(2, '0')}</span>
            <span>{item.question}</span>
          </button>
        })}
      </div>
    </section>
    {current ? <article className="panel" aria-label="题目详情">
      <div className="panel-bar">
        <h2 aria-live="polite"><BookOpen />第 {current.number} 题</h2>
        <div className="row">
          <span className="bank-position">{filtered && '筛选结果 '}{index + 1} / {matches.length}</span>
          <button className="outline" disabled={index === 0} onClick={() => select(matches[index - 1].id)}>
            <ChevronLeft size={16} />上一题
          </button>
          <button className="outline" disabled={index === matches.length - 1} onClick={() => select(matches[index + 1].id)}>
            下一题<ChevronRight size={16} />
          </button>
          <button className="outline" disabled={disabled} onClick={() => edit(questions[current.number - 1])}>
            <Pencil size={14} />编辑题目
          </button>
          <button className="icon-button" aria-label="删除题目" title="删除题目" disabled={disabled}
            onClick={() => remove(questions[current.number - 1], (matches[index + 1] ?? matches[index - 1])?.id)}>
            <Trash2 />
          </button>
        </div>
      </div>
      <div className="bank-reading" key={current.id} tabIndex={0} role="region" aria-label="题目与标准答案">
        <div className="bank-meta">
          <span className="counter">{current.category}</span>
          {current.source && <span>来源　{current.source}</span>}
        </div>
        <h3 dir="auto">{current.question}</h3>
        <h4>标准答案</h4>
        <div dir="auto">{current.answer}</div>
        <h4>评分要点</h4>
        {current.keywords.length > 0 && <div className="bank-keywords">
          {current.keywords.map((word, index) => <span key={index}>{word}</span>)}
        </div>}
        <p>{current.keywords.length
          ? '开放题仅统计要点覆盖率。每组命中一个词即可，组内同义词用 | 分隔。需人工核对原意、否定条件和是否照抄。'
          : '没有设置要点，按标准答案全文匹配。'}匹配时忽略空白、大小写和全半角差异。</p>
      </div>
    </article> : <div className="panel bank-empty" role="status">
      <SearchX size={28} />
      <strong>没有匹配的题目或标准答案</strong>
      <button className="link" onClick={() => { setQuery(''); setCategory(''); setDomain('') }}>清空筛选</button>
    </div>}
  </div>
}

export default function QuestionBank() {
  const { data, loading, failed, refresh } = useTaskRead(readLibrary, 0, '')
  const [library, setLibrary] = useState<Library>()
  const [bankId, setBankId] = useState<string>()
  const [questionId, setQuestionId] = useState(focusedQuestion)
  const [editor, setEditor] = useState<Editor>()
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [message, setMessage] = useState('')
  const [reset, setReset] = useState(0)
  const writing = useRef(false)
  const bank = library && (library.banks.find(item => item.id === bankId) ?? selectedBank(library))
  const disabled = loading || saving || failed
  useEffect(() => { if (data) setLibrary(data) }, [data])
  useEffect(() => {
    const original = document.title
    document.title = '评测题库 · JobPilot'
    return () => { document.title = original }
  }, [])

  function choose(id?: string, question?: string) {
    setBankId(id)
    selectBank(id ?? '', question)
    setQuestionId(question)
    setMessage('')
    setError('')
  }
  function open(value?: Editor) {
    setEditor(value)
    setError('')
    setMessage('')
  }
  async function save(draft?: Dataset, selected?: string) {
    if (!library || disabled || writing.current) return
    if (draft) {
      const issue = bankIssue(library.banks, draft)
      if (issue) { setError(issue); return }
    }
    const banks = draft ? upsert(library.banks, draft) : library.banks.filter(item => item.id !== bank?.id)
    writing.current = true
    setSaving(true)
    setError('')
    setMessage('')
    try {
      const result = await saveLibrary({ banks, revision: library.revision })
      setLibrary(result)
      choose(draft?.id ?? result.banks[0]?.id, editor?.type === 'rename' ? questionId : selected)
      if (editor?.type === 'question' || editor?.type === 'import') setReset(value => value + 1)
      setEditor(undefined)
      setMessage(editor?.type === 'import' ? '导入成功' : editor ? '已保存' : '已删除')
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '保存结果未知，请刷新后核对。')
    } finally {
      writing.current = false
      setSaving(false)
    }
  }

  return <main className="question-bank" aria-label="评测题库">
    <div className="summary">
      <div className="row">
        <h1>评测题库</h1>
        <span className="counter">LangSmith · 本地</span>
        <span className="bank-status" role="status">{saving ? '保存中…' : message}</span>
      </div>
      <div className="row">
        <button className="outline" disabled={loading || saving} onClick={() => { open(); refresh() }}>
          <RefreshCw size={15} />{loading ? '读取中…' : failed ? '重新读取' : '刷新题库'}
        </button>
        {library && <>
          <button className="outline" disabled={disabled} onClick={() => open({ type: 'import' })}>
            <Upload size={15} />批量导入
          </button>
          <button className="outline" disabled={!bank?.questions.length || saving} title="导出为 LangSmith JSONL 文件"
            onClick={() => bank && downloadText(bank.name + '.jsonl', exportExamples(bank.questions))}>
            <Download size={15} />导出题库
          </button>
          {bank && <button className="outline" disabled={disabled} onClick={() => open({ type: 'question' })}>
            <Plus size={15} />新增题目
          </button>}
          <a className="bank-primary" href="#quiz" onClick={() => selectBank(bank?.id ?? '')}>
            答题评测<ArrowUpRight size={16} />
          </a>
        </>}
      </div>
    </div>
    {failed && <div className="notice" role="alert">
      读取失败，请检查本机监测服务和版本。{library && '当前显示上次读取的题库，重新读取后可编辑。'}
    </div>}
    {!editor && error && <div role="alert" className="notice">{error}</div>}
    {library && <div className="panel bank-toolbar">
      {bank && <>
        <select aria-label="选择题库" className="outline" title={bank.name} value={bank.id}
          onChange={event => choose(event.target.value)} disabled={saving}>
          {library.banks.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>
        <button className="icon-button" title="重命名题库" aria-label="重命名题库" disabled={disabled}
          onClick={() => open({ type: 'rename' })}><Pencil /></button>
        <button className="icon-button" title="删除题库" aria-label="删除题库" disabled={disabled}
          onClick={() => {
            if (window.confirm('删除「' + bank.name + '」及其中的 ' + bank.questions.length + ' 道题？此操作无法撤销。')) void save()
          }}><Trash2 /></button>
        <span className="divider" />
      </>}
      <button className="link" disabled={disabled} onClick={() => open({ type: 'create' })}><FolderPlus size={16} />新建题库</button>
      <span className="bank-position">共 {library.banks.length} 个题库 · 版本 {library.revision}</span>
    </div>}
    {bank?.questions.length ? <Reader key={bank.id + ':' + reset} bank={bank} selected={questionId}
      select={setQuestionId} disabled={disabled} edit={item => open({ type: 'question', item })}
      remove={(item, next) => {
        if (window.confirm('确定删除这道题及其标准答案？此操作无法撤销。')) {
          void save({ ...bank, questions: bank.questions.filter(q => q.id !== item.id) }, next)
        }
      }} /> : library && <div className="panel bank-empty" role="status">
        <BookOpen size={28} /><strong>{bank ? '此题库暂无题目' : '还没有题库'}</strong>
        {bank ? '可以新增一道题，也可以批量导入中文题目与标准答案。' : '请新建题库，或通过批量导入建立题库。'}
      </div>}
    {library && editor && <BankEditor editor={editor} bank={bank} library={library} error={error}
      saving={saving} close={() => open()} save={save} />}
  </main>
}
