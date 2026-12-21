import { useCallback, useEffect, useState } from 'react'
import { ArrowUpRight, ChevronRight, FileSearch, ListFilter, RefreshCw, Search } from 'lucide-react'
import { loadCase, loadCases, type CaseSummary } from './case-api'
import { phaseNames } from './dispatch'
import { duration, roles } from './labels'
import { stages, type StageKey } from './model-settings'
import { requestHash } from './request-link'
import { useTaskRead } from './use-task-read'
import { stageNames } from './workflow'
import './error-cases.css'

const origins = { workbench: '工作台', desktop: '桌面开发' }
const phases: Record<string, string> = { ...phaseNames, ...stageNames, unknown: '环节未知', de: 'D/E 联合选材' }
const stamp = new Intl.DateTimeFormat('zh-CN', {
  month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
})

function stageName(stage: string) {
  if (Object.hasOwn(phases, stage)) return phases[stage]
  return Object.hasOwn(stages, stage) ? stage.toUpperCase() + ' ' + stages[stage as StageKey][0] : stage
}

function CaseEvents({ row }: { row: CaseSummary }) {
  const read = useCallback((signal: AbortSignal) => loadCase(row, signal), [row])
  const { data, loading, failed } = useTaskRead(read, 0, row.id)
  if (loading) return <p role="status">正在读取事件记录…</p>
  if (failed || !data) return <p role="alert">案例已变化或无法读取，请刷新列表核对。</p>
  return <>
    <h2>{row.title}</h2>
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
      <h3>事件记录 · {row.event_count} 条</h3>
      {!row.event_count && <p>没有记录到事件。</p>}
      <ol>{data.events.map((item, index) => <li key={index}>
        <time title={item.time ?? undefined}>{item.time ? stamp.format(new Date(item.time)) : '时间未知'}</time>
        <div>{item.event === 'case.stale' ? '来源记录已变化' : item.message}
          <small>{[item.event, item.stage && stageName(item.stage),
            item.role && (Object.hasOwn(roles, item.role) ? roles[item.role] : item.role),
            item.model, item.elapsed_ms !== null && duration(item.elapsed_ms)].filter(Boolean).join(' · ')}</small>
        </div>
      </li>)}</ol>
    </section>
  </>
}

function Preview({ row, select }: { row: CaseSummary; select: () => void }) {
  return <div className="case-preview">
    <div className="case-illustration"><FileSearch size={30} /></div>
    <small>{origins[row.origin]} · {stageName(row.stage)} · {row.event_count} 条事件</small>
    <h2>{row.title}</h2>
    <p>查看事件时间线、请求编号和代码版本。</p>
    <button className="case-primary" onClick={select}>查看案例<ChevronRight size={16} /></button>
  </div>
}

export default function ErrorCases() {
  const { data, failed, loading, refresh } = useTaskRead(loadCases, 0, 'cases')
  const [origin, setOrigin] = useState('')
  const [query, setQuery] = useState('')
  const [id, setId] = useState('')
  useEffect(() => {
    const title = document.title
    document.title = '错误案例库 · JobPilot'
    return () => { document.title = title }
  }, [])

  const search = query.trim().toLocaleLowerCase()
  const visible = (data?.items ?? []).filter(row => (!origin || origin === row.origin)
    && [row.title, row.stage, stageName(row.stage), row.id, row.request_id].some(s => s.toLocaleLowerCase().includes(search)))
  const selected = visible.find(row => row.id === id)

  return <main className="error-cases" aria-label="错误案例库">
    <div className="case-heading">
      <div>
        <h1>错误案例库</h1>
        <p>查看工作台和桌面 Codex 记录的日常开发异常。</p>
      </div>
      <button className="outline" disabled={loading} onClick={() => { setId(''); refresh() }}>
        <RefreshCw size={15} />刷新列表
      </button>
    </div>
    {loading ? <p role="status">正在读取案例列表…</p>
      : failed || !data ? <p role="alert">读取案例列表失败，请刷新核对。</p> : <>
        {data.invalid > 0 && <div role="alert">已跳过 {data.invalid} 条无法核实的记录，当前列表可能不完整。</div>}
        <section className="case-board">
          <div className="case-toolbar">
            <strong>{search || origin ? '匹配 ' + visible.length + ' 条，共 ' + data.items.length + ' 条' : '共 ' + data.items.length + ' 条记录'}</strong>
            <label className="case-search"><Search size={15} />
              <input type="search" autoComplete="off" value={query}
                aria-label="搜索案例" placeholder="现象、环节或编号" onInput={e => { setId(''); setQuery(e.currentTarget.value) }} />
            </label>
            <select className="outline" aria-label="案例来源" value={origin}
              onChange={e => { setId(''); setOrigin(e.currentTarget.value) }}>
              <option value="">全部来源</option>
              {Object.entries(origins).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select>
          </div>
          {visible.length ? <div className="case-workspace">
            <div className="case-list" aria-label="案例列表">
              {visible.map(row => <button key={row.id} aria-pressed={selected?.id === row.id}
                onClick={() => setId(row.id)}>
                <span className="case-heading"><small>{origins[row.origin]}</small><time>{stamp.format(new Date(row.time))}</time></span>
                <b>{row.title}</b>
                <small>{stageName(row.stage)} · {row.event_count} 条事件</small>
              </button>)}
            </div>
            {selected ? <article key={selected.id + selected.version} className="case-detail">
              <CaseEvents row={selected} />
            </article> : <Preview row={visible[0]} select={() => setId(visible[0].id)} />}
          </div> : <div className="case-preview">
            <div className="case-illustration"><ListFilter size={30} /></div>
            {data.items.length ? <>
              <h2>没有符合条件的案例</h2>
              <button className="outline" onClick={() => { setId(''); setQuery(''); setOrigin('') }}>清除筛选</button>
            </> : <>
              <h2>{data.invalid ? '暂无可显示的有效案例' : '还没有错误案例'}</h2>
              <p>采集到日常开发异常后，记录会显示在这里。</p>
            </>}
          </div>}
        </section>
      </>}
  </main>
}
