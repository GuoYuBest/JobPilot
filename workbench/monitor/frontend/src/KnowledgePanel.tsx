import { useCallback, useEffect, useState } from 'react'
import { ArrowRight, BookOpen, ChartColumn, RefreshCw, Search } from 'lucide-react'
import { isHit, loadKnowledge, metrics, origins, searchKnowledge, validQuery, type Records } from './knowledge-api'
import { useTaskRead } from './use-task-read'
import './knowledge.css'

const timeoutMs = 45000
const modes = { hybrid: '混合检索 · 关键词与语义', keyword: '已降级 · 仅关键词检索', empty: '暂无可检索资料' }

function RecordsPanel({ data, search = false }: { data: Records; search?: boolean }) {
  const [id, setId] = useState('')
  const [origin, setOrigin] = useState('')
  const [filter, setFilter] = useState('')
  const term = filter.trim().toLowerCase()
  const rows = data.items.filter(row => (!origin || row.origin === origin)
    && (!term || [row.title, row.text, row.source, row.revision, row.evidence, row.limits, row.id, row.version]
      .some(field => field.toLowerCase().includes(term))))
  const selected = rows.find(row => row.id === id) ?? rows[0]

  return <section className="panel knowledge-records">
    <div className="panel-bar">
      <h2><BookOpen />{search ? '检索命中' : '知识条目'} · {rows.length} 条</h2>
      <span className="knowledge-mode" data-mode={data.mode}>{modes[data.mode]}</span>
      {!search && <>
        <input type="search" className="outline" aria-label="筛选知识库" placeholder="筛选标题、正文、来源或版本"
          autoComplete="off" value={filter} onInput={e => { setFilter(e.currentTarget.value); setId('') }} />
        <select className="outline" aria-label="知识来源" value={origin}
          onChange={e => { setOrigin(e.currentTarget.value); setId('') }}>
          <option value="">全部来源</option>
          {Object.entries(origins).map(([key, title]) => <option value={key} key={key}>{title}</option>)}
        </select>
      </>}
    </div>
    {data.skipped > 0 && <p className="knowledge-skipped" role="status">已跳过 {data.skipped} 条，当前资料可能不完整。</p>}
    {selected ? <div className="knowledge-columns">
      <div className="knowledge-list" aria-label={search ? '命中列表' : '知识列表'} key={origin + ':' + term}>
        {rows.map((item, index) => <button key={item.id} aria-pressed={item === selected} onClick={() => setId(item.id)}>
          <span>{isHit(item) && <b>#{index + 1} · 综合 {item.score.toFixed(3)}</b>}{origins[item.origin]}</span>
          <strong>{item.title}</strong>
          <small>{item.source}</small>
        </button>)}
      </div>
      <article key={selected.id} aria-label="知识详情">
        <h2>{selected.title}</h2>
        {selected.origin === 'procedure' && <p>由错误分类激活的通用排查方法，已独立验证，不含评测题面或答案。</p>}
        {isHit(selected) && <div className="knowledge-score">
          <strong>综合 {selected.score.toFixed(3)}</strong>
          <span>关键词 {selected.keyword.toFixed(3)}</span>
          <span>语义 {selected.semantic?.toFixed(3) ?? '未计分'}</span>
        </div>}
        <div className="knowledge-text">{selected.text}</div>
        <dl>
          <dt>来源</dt><dd>{origins[selected.origin]} · {selected.source}</dd>
          <dt>来源版本</dt><dd>{selected.revision}</dd>
          <dt>验证依据</dt><dd>{selected.evidence}</dd>
          <dt>适用范围</dt><dd>{selected.limits}</dd>
          <dt>条目版本</dt><dd><code>{selected.version}</code></dd>
          <dt>条目编号</dt><dd><code>{selected.id}</code></dd>
        </dl>
      </article>
    </div> : <div className="knowledge-empty" role="status">
      {data.mode === 'empty' || (!search && !data.items.length) ? '知识库中暂无可用资料。'
        : search ? '没有命中相关资料，请换个关键词再试。' : '没有符合筛选条件的条目。'}
    </div>}
  </section>
}

function Library() {
  const { data, loading, failed, refresh } = useTaskRead(loadKnowledge, 0, 'knowledge', false, undefined, timeoutMs)
  return <>
    <div className="row">
      <div>
        <h1>知识库</h1>
        <p>查看项目指南、核验案例、修复记录和自动提炼的排查方法。</p>
      </div>
      <a href="#rag">试用 RAG 检索<ArrowRight size={15} /></a>
      <button className="outline" disabled={loading} onClick={refresh}><RefreshCw size={15} />刷新知识库</button>
    </div>
    {loading ? <p role="status">正在读取知识库…</p>
      : failed || !data ? <p role="alert">知识库读取失败，请刷新重试。</p> : <>
        <section className="panel knowledge-stats">
          <h2><ChartColumn />开发检索记录 <small>按查询次数统计，不含网页试搜</small></h2>
          <dl>{Object.entries(metrics).map(([key, name]) => <div key={key}>
            <dt>{name}</dt><dd>{data.stats[key as keyof typeof metrics]}</dd>
          </div>)}</dl>
          <p>桌面采纳和有用性仅统计明确反馈。工作台角色回执只反映执行结果，不能据此判断检索是否改善了开发效果。</p>
        </section>
        <RecordsPanel data={data} />
      </>}
  </>
}

function RagSearch() {
  const [input, setInput] = useState('')
  const [query, setQuery] = useState('')
  const read = useCallback((signal: AbortSignal) => searchKnowledge(query, signal), [query])
  const { data, loading, failed, error, refresh } = useTaskRead(read, 0, 'rag', !query, undefined, timeoutMs)
  const busy = !!query && loading
  const valid = validQuery(input)
  function search() {
    if (busy || !valid) return
    setQuery(input.trim())
    refresh()
  }
  return <>
    <div className="row">
      <div>
        <h1>RAG 检索</h1>
        <p>输入开发问题，按相关性查看原文片段、来源与适用范围。网页试搜不计入开发反馈。</p>
      </div>
      <a href="#knowledge">查看知识库<ArrowRight size={15} /></a>
    </div>
    <div className="panel knowledge-query" role="search">
      <div className="row">
        <Search size={18} />
        <textarea rows={1} value={input} aria-label="检索问题" placeholder="输入关键词或简短问题" autoComplete="off"
          onInput={e => { setInput(e.currentTarget.value); setQuery('') }}
          onKeyDown={e => {
            if (e.key === 'Enter' && !e.nativeEvent.isComposing) { e.preventDefault(); search() }
          }} />
        <button disabled={!valid || busy} onClick={search}>{busy ? '检索中…' : '检索'}</button>
      </div>
      <p>仅限单行，最多 200 个字符。请勿输入敏感信息或评测内容。</p>
      {input && !valid && <p role="alert">请输入 1–200 个字符的单行问题。</p>}
    </div>
    {!query ? <div className="panel knowledge-empty">按 Enter 或点击「检索」查看命中结果。</div>
      : loading ? <p role="status">正在检索，首次加载可能较慢…</p>
        : failed || !data ? <p role="alert">{error instanceof Error ? error.message : '检索失败，请重试。'}</p>
          : <RecordsPanel data={data} search />}
  </>
}

export default function KnowledgePanel({ search }: { search: boolean }) {
  const title = search ? 'RAG 检索' : '知识库'
  useEffect(() => {
    const previous = document.title
    document.title = title + ' · JobPilot'
    return () => { document.title = previous }
  }, [title])
  return <main className="knowledge" aria-label={title}>{search ? <RagSearch /> : <Library />}</main>
}
