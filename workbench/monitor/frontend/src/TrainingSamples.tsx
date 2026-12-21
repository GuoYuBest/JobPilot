import { useCallback, useEffect, useState } from 'react'
import { ArrowUpRight, ChevronRight, FileCheck2, RefreshCw, ShieldCheck } from 'lucide-react'
import { loadCandidate, loadCandidates, type CandidateSummary } from './candidate-api'
import { CaseDataset, useCaseDataset } from './CaseDataset'
import { stageKeys, stages } from './model-settings'
import { useTaskRead } from './use-task-read'
import { SampleReview } from './SampleReview'
import './training-samples.css'

const states = { all: '全部样本', pending: '待审核', approved: '已通过', rejected: '已拒绝' }
const signals: Record<string, string> = {
  failed: '调用失败', missing_output: '缺少答复', reread: '工具重读',
  rejected: '未采纳', repair: '有返修', role_failure: '角色异常',
}
const kinds = { read: '补读', diff: '差异', test: '测试', handoff: '交接' }

function stageName(key: CandidateSummary['stage']) {
  return key === 'de' ? 'D/E 联合选材' : key.toUpperCase() + ' ' + stages[key][0]
}

function EmptySamples() {
  return <div className="sample-empty">
    <svg width="128" height="96" viewBox="0 0 128 96" aria-hidden="true" strokeLinejoin="round" strokeLinecap="round">
      <ellipse cx="64" cy="84" rx="51" ry="5" fill="var(--soft)" />
      <g stroke="var(--ring)" fill="var(--selected)">
        <rect x="28" y="20" width="50" height="61" rx="6" transform="rotate(-14 53 50)" />
        <rect x="52" y="17" width="50" height="63" rx="6" transform="rotate(12 77 48)" />
        <path d="M14 34h6m-3-3v6M100 10h8m-4-4v8" />
      </g>
      <rect x="38" y="9" width="53" height="70" rx="7" fill="var(--card)" stroke="var(--branch)" />
      <path d="M50 26h16" stroke="var(--primary)" strokeWidth="4" />
      <path d="M50 39h28M50 49h24M50 59h14" stroke="var(--ring)" strokeWidth="3" />
      <circle cx="88" cy="68" r="16" fill="var(--primary)" stroke="var(--card)" strokeWidth="3" />
      <path d="m82 68 4 4 8-9" fill="none" stroke="var(--card)" strokeWidth="3" />
    </svg>
    <h2>还没有可审核的样本</h2>
    <p>工作台日常任务结束后，或桌面 Codex 补齐旁路采集的使用记录后，可在这里审核样本。<br />
      跳过的调用和独立评测不计入样本。</p>
    <a href="#settings">查看 Gemma 辅助环节 <ArrowUpRight size={15} /></a>
  </div>
}

function SampleDetail({ item, onSaving, onSaved }: {
  item: CandidateSummary
  onSaving: (saving: boolean) => void
  onSaved: (message: string) => void
}) {
  const read = useCallback((signal: AbortSignal) => loadCandidate(item, signal), [item])
  const { data, loading, failed } = useTaskRead(read, 0, item.id)
  if (loading) return <p role="status">正在读取样本原文…</p>
  if (failed || !data || data.version !== item.version) {
    return <p role="alert">样本已变化或无法读取，请刷新列表后重新选择。</p>
  }
  return <>
    <div className="sample-heading">
      <h2>{item.origin === 'desktop' ? '桌面旁路' : '工作台'} · {stageName(item.stage)}{item.kind && ' · ' + kinds[item.kind]}</h2>
      <span className={'sample-state ' + item.state}>{states[item.state]}</span>
    </div>
    <SampleReview detail={data} onSaving={onSaving} onSaved={onSaved} />
  </>
}

export default function TrainingSamples() {
  const { data, loading, failed, refresh } = useTaskRead(loadCandidates, 0, 'datasets')
  const dataset = useCaseDataset()
  const [state, setState] = useState('all')
  const [stage, setStage] = useState('')
  const [signal, setSignal] = useState('')
  const [id, setId] = useState('')
  const [saving, setSaving] = useState(false)
  const [notice, setNotice] = useState('')
  useEffect(() => {
    const title = document.title
    document.title = '训练样本 · JobPilot'
    return () => { document.title = title }
  }, [])

  function select(key = '') {
    setId(key)
    setNotice('')
  }

  const items = data?.items ?? []
  const matching = items.filter(item => (!stage || item.stage === stage)
    && (!signal || (signal === 'any' ? item.signals.length : item.signals.includes(signal))))
  const visible = matching.filter(item => state === 'all' || state === item.state)
  const selected = visible.find(item => item.id === id)
  return <main className="training-samples" aria-label="训练样本">
    <div className="sample-heading">
      <div>
        <h1>训练样本</h1>
        <p>查看本机 Gemma 的原始答复，提交答案并由另一人核验。审核通过后不会自动训练。</p>
      </div>
      <button className="outline" disabled={loading || saving || !!dataset.busy} onClick={() => { select(); refresh(); dataset.refresh() }}>
        <RefreshCw size={15} />刷新列表
      </button>
    </div>
    <CaseDataset state={dataset} />
    {notice && <div role="status" className="sample-notice">{notice}</div>}
    {loading ? <div role="status">正在读取样本列表…</div>
      : failed || !data ? <div role="alert">训练样本读取失败，请检查本机服务后刷新列表。</div>
      : <>
        {data.invalid_requests > 0 && <div role="alert">已跳过 {data.invalid_requests} 个记录异常的请求，请核对本机采集数据。</div>}
        <section className="sample-board" aria-label="样本审核">
          <div className="sample-filters">
            <div role="group" aria-label="审核状态">
              {Object.entries(states).map(([key, label]) =>
                <button key={key} aria-pressed={state === key} disabled={saving}
                  onClick={() => { if (key !== state) { select(); setState(key) } }}>
                  {label}<span>{key === 'all' ? matching.length : matching.filter(item => item.state === key).length}</span>
                </button>)}
            </div>
            <select className="outline" aria-label="辅助环节" value={stage} disabled={saving}
              onChange={event => { select(); setStage(event.currentTarget.value) }}>
              <option value="">全部环节</option>
              {stageKeys.map(key => <option key={key} value={key}>{stageName(key)}</option>)}
              <option value="de">{stageName('de')}</option>
            </select>
            <select className="outline" aria-label="复盘线索" value={signal} disabled={saving}
              onChange={event => { select(); setSignal(event.currentTarget.value) }}>
              <option value="">全部线索</option>
              <option value="any">有复盘线索</option>
              {Object.entries(signals).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
            </select>
          </div>
          {!items.length && !data.invalid_requests ? <EmptySamples />
            : !visible.length ? <div className="sample-empty">
              <h2>{items.length ? '没有符合条件的样本' : '没有可显示的有效样本'}</h2>
              {!!items.length && <button className="outline" onClick={() => {
                select(); setState('all'); setStage(''); setSignal('')
              }}>清除筛选</button>}
            </div> : <div className="sample-workspace">
              <div className="sample-list" aria-label="样本列表">
                {visible.map(item => <button key={item.id} disabled={saving}
                  aria-pressed={item.id === id} onClick={() => select(item.id)}>
                  <span className="sample-heading"><b>{stageName(item.stage)}</b>
                    <span className={'sample-state ' + item.state}>{states[item.state]}</span></span>
                  <small>{item.model} · {item.id.slice(-8)}</small>
                  <span className="sample-tags">
                    <span>{item.origin === 'desktop' ? '桌面旁路' : '工作台'}</span>
                    {item.kind && <span>{kinds[item.kind]}</span>}
                    {item.signals.map(key => <span key={key}>{signals[key]}</span>)}
                    {item.proposed && item.state === 'pending' &&
                      <b>{item.validation === 'unknown' ? '待复核' : '待核验'}</b>}
                  </span>
                  <ChevronRight size={15} />
                </button>)}
              </div>
              {selected ? <article key={selected.id + selected.version} className="sample-detail">
                <SampleDetail item={selected} onSaving={setSaving} onSaved={message => {
                  setNotice(message)
                  refresh()
                }} />
              </article> : <div className="sample-empty">
                <FileCheck2 size={34} /><h2>选择一条样本查看原文</h2>
                <p>重读、返修等线索仅供复盘，请结合实际输入和任务证据判断。</p>
              </div>}
            </div>}
          <div className="sample-foot"><ShieldCheck size={16} />仅限本机审核 · 原文未脱敏 · 评测数据独立存放</div>
        </section>
      </>}
  </main>
}
