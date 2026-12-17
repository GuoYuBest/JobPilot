import { useEffect, useMemo, useRef, useState } from 'react'
import {
  BookOpen, ChevronLeft, ChevronRight, ExternalLink, List, RefreshCw, Search, SearchX,
} from 'lucide-react'
import { findQuestions, readBank, type Bank } from './question-bank'
import { useTaskRead } from './use-task-read'
import './question-bank.css'

function Reader({ questions }: Pick<Bank, 'questions'>) {
  const [query, setQuery] = useState('')
  const [selected, setSelected] = useState<string>()
  const active = useRef<HTMLButtonElement>(null)
  const { matches, index, current } = useMemo(
    () => findQuestions(questions, query, selected), [questions, query, selected],
  )
  useEffect(() => {
    active.current?.scrollIntoView({ block: 'nearest' })
  }, [current?.id, query, questions])

  return <div className="bank-layout">
    <section className="panel" aria-label="题目列表">
      <div className="bank-search">
        <div className="row">
          <h2><List />题目列表</h2>
          <span aria-live="polite">{query.trim() ? '匹配 ' + matches.length + ' / ' : '共 '}{questions.length} 道</span>
        </div>
        <label className="search">
          <Search size={16} />
          <input type="search" aria-label="搜索题目、参考答案或编号" placeholder="搜索题目、参考答案或 #编号"
            value={query} onChange={event => setQuery(event.target.value)} />
        </label>
      </div>
      <div className="bank-list">
        {matches.map((item, position) => {
          const isActive = current.id === item.id
          return <button key={item.id} type="button" aria-current={isActive} tabIndex={isActive ? 0 : -1}
            ref={isActive ? active : undefined} onClick={() => setSelected(item.id)}
            onKeyDown={event => {
              if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return
              event.preventDefault()
              const step = event.key === 'ArrowUp' ? -1 : 1
              const next = matches[position + step]
              if (next) {
                setSelected(next.id)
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
          <span className="bank-position">{query.trim() && '筛选结果 '}{index + 1} / {matches.length}</span>
          <button className="outline" disabled={index === 0} onClick={() => setSelected(matches[index - 1].id)}>
            <ChevronLeft size={16} />上一题
          </button>
          <button className="outline" disabled={index === matches.length - 1}
            onClick={() => setSelected(matches[index + 1].id)}>
            下一题<ChevronRight size={16} />
          </button>
        </div>
      </div>
      <div className="bank-reading" key={current.id} tabIndex={0} role="region" aria-label="题目与参考答案">
        <h3 dir="auto">{current.question}</h3>
        <h4>参考答案</h4>
        {current.answer?.trim() ? <div dir="auto">{current.answer}</div>
          : <span className="bank-position">该题未提供参考答案。</span>}
      </div>
    </article> : <div className="panel bank-empty" role="status">
      <SearchX size={28} />
      <strong>没有匹配的题目或参考答案</strong>
      <button className="link" onClick={() => setQuery('')}>清空搜索</button>
    </div>}
  </div>
}

export default function QuestionBank() {
  const { data, loading, failed, refresh } = useTaskRead(readBank, 0, '')
  useEffect(() => {
    const original = document.title
    document.title = 'LangSmith 题库 · JobPilot'
    return () => { document.title = original }
  }, [])
  const bank = typeof data === 'object' ? data : undefined
  return <main className="question-bank" aria-label="LangSmith 题库">
    <div className="summary">
      <div className="row">
        <h1>LangSmith 题库</h1>
        {bank && <a className="link bank-source" target="_blank" rel="noopener noreferrer"
          href={bank.source_url} title="在新标签页查看 LangSmith 公开题库">
          {bank.name}<ExternalLink size={14} />
        </a>}
      </div>
      <div className="row">
        {bank && <time dateTime={bank.imported_at}>
          导入于 {new Date(bank.imported_at).toLocaleString('zh-CN', { hour12: false })}
        </time>}
        <button className="outline" disabled={loading} onClick={refresh}>
          <RefreshCw size={15} />{loading ? '读取中…' : failed || !bank ? '重新读取' : '刷新题库'}
        </button>
      </div>
    </div>
    {failed && <div className="notice" role="alert">
      读取失败，请检查本机监测服务和版本。{bank && '当前显示上次成功读取的题库。'}
    </div>}
    {bank && (bank.questions.length ? <Reader questions={bank.questions} />
      : <div className="panel bank-empty" role="status">此题库暂无题目。</div>)}
    {!bank && !failed && (loading ? <div role="status">正在读取本地题库…</div>
      : data === 'missing' ? <div className="panel bank-empty" role="status">
        <BookOpen size={28} /><strong>尚未导入本地题库</strong>
        在项目根目录运行以下命令，完成后点击「重新读取」。
        <code>uv run --locked python -m core.monitor.import_questions</code>
      </div> : <div role="alert" className="notice">无法核实本地题库，请检查文件权限或重新导入。</div>)}
  </main>
}
