import { useCallback, useEffect, useState } from 'react'
import { ArrowUpRight, ChevronRight, FileSearch, ListFilter, RefreshCw, Search, ShieldCheck } from 'lucide-react'
import { caseStates, loadCase, loadCases, type CaseSummary } from './case-api'
import { CaseReview } from './CaseReview'
import { phaseNames } from './dispatch'
import { duration, roles } from './labels'
import { stages, type StageKey } from './model-settings'
import { requestHash } from './request-link'
import { useTaskRead } from './use-task-read'
import { stageNames } from './workflow'
import './error-cases.css'

const filters = { all: '全部案例', ...caseStates }
const origins = { workbench: '工作台', desktop: '桌面开发' }
const phases: Record<string, string> = { ...phaseNames, ...stageNames, unknown: '环节待确认', de: 'D/E 联合选材' }
const stamp = new Intl.DateTimeFormat('zh-CN', {
  month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
})

function stageName(stage: string) {
  if (Object.hasOwn(phases, stage)) return phases[stage]
  return Object.hasOwn(stages, stage) ? stage.toUpperCase() + ' ' + stages[stage as StageKey][0] : stage
}

function Badge({ status }: CaseSummary) {
  return <span className={'case-status ' + status}>{caseStates[status]}</span>
}

function CaseEvidence({ row, saving, saved }: {
  row: CaseSummary; saving: (flag: boolean) => void; saved: (message: string) => void
}) {
  const read = useCallback((signal: AbortSignal) => loadCase(row, signal), [row])
  const { data, loading, failed } = useTaskRead(read, 0, row.id)
  if (loading) return <p role="status">正在读取案例证据…</p>
  if (failed || !data) return <p role="alert">案例已变化或无法读取，请刷新列表核对。</p>
  return <>
    <div className="case-heading">
      <h2>{row.title}</h2>
      <Badge {...row} />
    </div>
    <p>{origins[row.origin]} · {stageName(row.stage)} · {new Date(row.time).toLocaleString('zh-CN')}
      {row.origin === 'workbench' && <a href={requestHash(row.request_id)}>查看原请求<ArrowUpRight size={14} /></a>}
    </p>
    <details>
      <summary>请求与版本</summary>
      <dl className="case-fields">
        <dt>请求编号</dt><dd>{row.request_id}</dd><dt>案例编号</dt><dd>{row.id}</dd>
        <dt>源码版本</dt><dd>{data.revision ?? '未记录'}</dd><dt>构建标识</dt><dd>{data.build ?? '未记录'}</dd>
        <dt>原始结果</dt><dd>{data.outcome}</dd>
      </dl>
    </details>
    <section className="case-trace">
      <h3>事件证据 · {row.event_count} 条</h3>
      {row.status === 'pending' && <p>原因尚待核实。请先核对事件与实际影响，再记录判断。</p>}
      {row.origin === 'desktop' && <p>桌面开发记录由 Codex 报告，需结合实际任务核对。</p>}
      {!row.event_count && <p>缺少可核对的事件。</p>}
      <ol>{data.events.map((item, index) => <li key={index}>
        <time title={item.time ?? undefined}>{item.time ? stamp.format(new Date(item.time)) : '时间未知'}</time>
        <div>{item.message}
          <small>{[item.event, item.stage && stageName(item.stage),
            item.role && (Object.hasOwn(roles, item.role) ? roles[item.role] : item.role),
            item.model, item.elapsed_ms !== null && duration(item.elapsed_ms)].filter(Boolean).join(' · ')}</small>
        </div>
      </li>)}</ol>
    </section>
    <CaseReview detail={data} saving={saving} saved={saved} />
  </>
}

function Preview({ row, select }: { row: CaseSummary; select: () => void }) {
  return <div className="case-preview">
    <div className="case-illustration"><FileSearch size={30} /></div>
    <small>{origins[row.origin]} · {stageName(row.stage)} · {row.event_count} 条事件</small>
    <h2>{row.title}</h2>
      <p>{row.status === 'pending' ? '已记录异常现象，原因尚待核实。' : caseStates[row.status]}<br />
      打开后可查看证据、记录分析和核验处理结果。</p>
    <button className="case-primary" onClick={select}>查看案例<ChevronRight size={16} /></button>
  </div>
}

export default function ErrorCases() {
  const { data, failed, loading, refresh } = useTaskRead(loadCases, 0, 'cases')
  const [status, setStatus] = useState('all')
  const [origin, setOrigin] = useState('')
  const [query, setQuery] = useState('')
  const [id, setId] = useState('')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  useEffect(() => {
    const title = document.title
    document.title = '错误案例库 · JobPilot'
    return () => { document.title = title }
  }, [])

  const search = query.trim().toLocaleLowerCase()
  const matching = (data?.items ?? []).filter(row => (!origin || origin === row.origin)
    && [row.title, row.stage, stageName(row.stage), row.id, row.request_id].some(s => s.toLocaleLowerCase().includes(search)))
  const visible = matching.filter(row => status === 'all' || row.status === status)
  const selected = visible.find(row => row.id === id)

  function select(key = '') {
    setId(key)
    setNotice('')
  }

  return <main className="error-cases" aria-label="错误案例库">
    <div className="case-heading">
      <div>
        <h1>错误案例库</h1>
        <p>从日常开发的异常记录中核实原因，整理可复用的知识和训练样本。</p>
      </div>
      <button className="outline" disabled={loading || busy} onClick={() => { select(); refresh() }}>
        <RefreshCw size={15} />刷新列表
      </button>
    </div>
    {notice && <div role="status">{notice}</div>}
    {loading ? <p role="status">正在读取案例列表…</p>
      : failed || !data ? <p role="alert">读取案例列表失败，请刷新核对。</p> : <>
        {data.invalid > 0 && <div role="alert">已跳过 {data.invalid} 条无法核实的记录，当前列表可能不完整。</div>}
        <section className="case-board">
          <div className="case-toolbar">
            <div>{Object.entries(filters).map(([key, label]) => <button key={key}
              disabled={busy} aria-pressed={key === status} onClick={() => { select(); setStatus(key) }}>
              {label}<span>{key === 'all' ? matching.length : matching.filter(row => row.status === key).length}</span>
            </button>)}</div>
            <label className="case-search"><Search size={15} />
              <input type="search" autoComplete="off" disabled={busy} value={query}
                aria-label="搜索案例" placeholder="现象、环节或编号" onInput={e => { select(); setQuery(e.currentTarget.value) }} />
            </label>
            <select className="outline" disabled={busy} aria-label="案例来源" value={origin}
              onChange={e => { select(); setOrigin(e.currentTarget.value) }}>
              <option value="">全部来源</option>
              {Object.entries(origins).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select>
          </div>
          {visible.length ? <div className="case-workspace">
            <div className="case-list" aria-label="案例列表">
              {visible.map(row => <button key={row.id} aria-pressed={selected?.id === row.id} disabled={busy}
                onClick={() => select(row.id)}>
                <span className="case-heading"><Badge {...row} /><time>{stamp.format(new Date(row.time))}</time></span>
                <b>{row.title}</b>
                <small>{origins[row.origin]} · {stageName(row.stage)} · {row.event_count} 条事件</small>
                {(row.gemma || row.rag) && <small>已选 {[row.rag && 'RAG', row.gemma && 'Gemma'].filter(Boolean).join(' · ')}</small>}
              </button>)}
            </div>
            {selected ? <article key={selected.id + selected.version} className="case-detail">
              <CaseEvidence row={selected} saving={setBusy} saved={message => {
                setNotice(message)
                setStatus('all')
                refresh()
              }} />
            </article> : <Preview row={visible[0]} select={() => select(visible[0].id)} />}
          </div> : <div className="case-preview">
            <div className="case-illustration"><ListFilter size={30} /></div>
            {data.items.length ? <>
              <h2>没有符合条件的案例</h2>
              <button className="outline" onClick={() => { select(); setQuery(''); setOrigin(''); setStatus('all') }}>清除筛选</button>
            </> : <>
              <h2>{data.invalid ? '暂无可显示的有效案例' : '还没有错误案例'}</h2>
              <p>工作台与桌面 Codex 记录的日常开发异常会显示在这里。<br />独立评测不进入案例库。</p>
            </>}
          </div>}
          <div className="case-note"><ShieldCheck size={15} />仅限本机审核 · 核验通过后可复制文本，不自动启动训练或写入 RAG 索引</div>
        </section>
      </>}
  </main>
}
