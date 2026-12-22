import { useCallback, useEffect, useState } from 'react'
import { ArrowUpRight, FileSearch, ListFilter, RefreshCw, Search, Sparkles, TriangleAlert } from 'lucide-react'
import { CaseDataset, useCaseDataset } from './CaseDataset'
import { loadCase, loadCases, repairAssessments, type CaseSummary } from './case-api'
import { phaseNames } from './dispatch'
import { duration, roles } from './labels'
import { stages, type StageKey } from './model-settings'
import { requestHash } from './request-link'
import { useTaskRead } from './use-task-read'
import { stageNames } from './workflow'
import './error-cases.css'

const origins = { workbench: '工作台', desktop: '桌面开发', evaluation: '评测', monitor: '运行日志' }
const phases: Record<string, string> = {
  ...phaseNames, ...stageNames, unknown: '环节未知', preflight: '审查前核验',
  preflight_admission: '开工前核验', de: 'D/E 联合选材', evaluation: '代码评测',
}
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
  const draft = data.auto_draft
  return <>
    <h2>{row.title}</h2>
    <p>{origins[row.origin]} · {stageName(row.stage)} · {row.time ? new Date(row.time).toLocaleString('zh-CN') : '时间未知'}
      {row.origin !== 'desktop' && row.request_id && <a href={requestHash(row.request_id)}>查看原请求<ArrowUpRight size={14} /></a>}
      {data.repair_request_id && <a href={requestHash(data.repair_request_id)}>查看关联修复任务<ArrowUpRight size={14} /></a>}
      {row.origin === 'evaluation' && <a href="#swe">代码评测<ArrowUpRight size={14} /></a>}
    </p>
    {row.round_id && <p>评测轮次 · {row.round_id}</p>}
    <details>
      <summary>请求与版本</summary>
      <dl className="case-fields">
        <dt>请求编号</dt><dd>{row.request_id ?? '未记录'}</dd><dt>案例编号</dt><dd>{row.id}</dd>
        <dt>源码版本</dt><dd>{data.revision ?? '未记录'}</dd><dt>构建标识</dt><dd>{data.build ?? '未记录'}</dd>
        <dt>原始结果</dt><dd>{data.outcome}</dd>
      </dl>
    </details>
    {draft && <details open>
      <summary>自动复盘草稿 · 待核验</summary>
      <dl className="case-fields">
        <dt>失败阶段</dt><dd>{stageName(draft.evidence.stage ?? 'unknown')}</dd>
        <dt>现象</dt><dd>{draft.symptom}</dd>
        <dt>证据</dt><dd>{[draft.evidence.event, draft.evidence.time,
          draft.evidence.role && (Object.hasOwn(roles, draft.evidence.role)
            ? roles[draft.evidence.role] : draft.evidence.role)].filter(Boolean).join(' · ')}</dd>
        <dt>影响</dt><dd>{draft.impact}</dd>
        <dt>根因</dt><dd>{draft.root_cause}</dd>
        <dt>修正</dt><dd>{draft.fix}</dd>
        <dt>复验</dt><dd>{draft.retest}</dd>
        {data.repair_assessment && <><dt>处理方向</dt><dd>{repairAssessments[data.repair_assessment]}</dd></>}
      </dl>
      {draft.evidence_gap && <p>已存证据可能缺少部分过程。</p>}
    </details>}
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

type SourceStatus = { incomplete?: boolean; invalid: number }

function SourceWarning({ list, dataset }: { list?: SourceStatus; dataset?: SourceStatus }) {
  const skipped = list?.invalid ?? 0
  const unverified = dataset?.invalid ?? 0
  if (!list?.incomplete && !dataset?.incomplete && !skipped && !unverified) return null
  return <div className="case-source-warning" role="note">
    <TriangleAlert size={16} aria-hidden="true" />
    <span>来源不完整，仅展示和统计可核实的记录。
      {skipped > 0 && `列表已跳过 ${skipped} 条无法核实的记录。`}
      {unverified > 0 && unverified !== skipped && `训练集统计中有 ${unverified} 条记录无法核实。`}
    </span>
  </div>
}

export default function ErrorCases() {
  const { data, failed, loading, refresh } = useTaskRead(loadCases, 0, 'cases')
  const dataset = useCaseDataset()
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
    && [row.title, row.stage, stageName(row.stage), row.id, row.request_id, row.round_id]
      .some(s => s?.toLocaleLowerCase().includes(search)))
  const selected = visible.find(row => row.id === id)

  return <main className="error-cases" aria-label="错误案例库">
    <div className="case-heading">
      <div>
        <h1>错误案例库</h1>
        <p>查看工作台、桌面 Codex、代码评测和运行日志中的异常记录。</p>
      </div>
      <div className="case-heading">
        <button className="outline" disabled={loading || !!dataset.busy}
          onClick={() => { setId(''); refresh(); dataset.refresh() }}>
          <RefreshCw size={15} />刷新列表
        </button>
        <button className="case-primary" disabled={loading || failed || !dataset.canGenerate}
          aria-describedby="dataset-scope" onClick={() => dataset.run('generate')}>
          <Sparkles size={15} />Codex 生成训练集
        </button>
      </div>
    </div>
    <CaseDataset state={dataset} fromCases />
    <SourceWarning list={loading || failed ? undefined : data} dataset={dataset.data} />
    {loading ? <p role="status">正在读取案例列表…</p>
      : failed || !data ? <p role="alert">读取案例列表失败，请刷新核对。</p> :
        <section className="case-board">
          <div className="case-toolbar">
            <strong>{search || origin ? '匹配 ' + visible.length + ' 条，共 ' + data.items.length + ' 条' : '共 ' + data.items.length + ' 条记录'}</strong>
            <label className="case-search"><Search size={15} />
              <input type="search" autoComplete="off" value={query}
                aria-label="搜索案例" placeholder="现象、环节、编号或评测轮次" onInput={e => { setId(''); setQuery(e.currentTarget.value) }} />
            </label>
            <select className="outline" aria-label="案例来源" value={origin}
              onChange={e => { setId(''); setOrigin(e.currentTarget.value) }}>
              <option value="">全部来源</option>
              {Object.entries(origins).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select>
          </div>
          {visible.length ? <div className="case-workspace">
            <div key={origin + ':' + search} className="case-list" aria-label="案例列表">
              {visible.map(row => <button key={row.id} aria-pressed={selected?.id === row.id}
                onClick={() => setId(row.id)}>
                <span className="case-heading"><small className="case-origin" data-origin={row.origin}>{origins[row.origin]}</small>
                  <time>{row.time ? stamp.format(new Date(row.time)) : '时间未知'}</time></span>
                <b>{row.title}</b>
                {row.round_id && <small>轮次 · {row.round_id}</small>}
                <small>{stageName(row.stage)} · {row.event_count} 条事件</small>
              </button>)}
            </div>
            {selected ? <article key={selected.id + selected.version} className="case-detail">
              <CaseEvents row={selected} />
            </article> : <div className="case-preview">
              <div className="case-illustration"><FileSearch size={30} aria-hidden="true" /></div>
              <h2>请选择左侧案例查看详情</h2>
            </div>}
          </div> : <div className="case-preview">
            <div className="case-illustration"><ListFilter size={30} /></div>
            {data.items.length ? <>
              <h2>没有符合条件的案例</h2>
              <button className="outline" onClick={() => { setId(''); setQuery(''); setOrigin('') }}>清除筛选</button>
            </> : <>
              <h2>{data.invalid || data.incomplete ? '暂无可显示的有效案例' : '还没有错误案例'}</h2>
              <p>采集到异常后，记录会显示在这里。</p>
            </>}
          </div>}
        </section>}
  </main>
}
