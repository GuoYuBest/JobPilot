import { useEffect, useRef, useState } from 'react'
import { Download, FileStack } from 'lucide-react'
import { fetchDatasetFile, generateDataset, loadDataset, type Dataset } from './case-dataset'
import { downloadBlob } from './question-bank'
import { useTaskRead } from './use-task-read'
import './case-dataset.css'

const labels = {
  idle: '尚未生成', running: '生成中', ready: '已生成', empty: '无可用样本',
  failed: '生成失败', unknown: '结果未知', stale: '版本已过期',
}
const pollDelay = (data: Dataset) => data.status === 'running' ? 3000 : 0
type Action = 'generate' | 'download'

export function useCaseDataset() {
  const request = useRef<AbortController | null>(null)
  const [busy, setBusy] = useState<Action>()
  const [error, setError] = useState<Action>()
  const read = useTaskRead(loadDataset, pollDelay, 'case-dataset', !!busy)
  const data = read.loading || read.failed ? undefined : read.data
  const canGenerate = !busy && error !== 'generate' && (data?.status === 'idle' || data?.status === 'stale')
  useEffect(() => () => request.current?.abort(), [])

  async function run(action: Action) {
    if (!data || request.current || (action === 'generate' && !canGenerate)) return
    const controller = new AbortController()
    request.current = controller
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(30000)])
    setBusy(action)
    setError(undefined)
    try {
      if (action === 'generate') {
        await generateDataset(signal)
      } else if (data.status === 'ready' && data.version) {
        const file = await fetchDatasetFile(data.version, signal)
        if (!signal.aborted) downloadBlob('jobpilot-gemma-' + data.version.slice(0, 12) + '.jsonl', file)
      }
    } catch {
      if (!controller.signal.aborted) setError(action)
    } finally {
      request.current = null
      if (!controller.signal.aborted) {
        setBusy(undefined)
        read.refresh()
      }
    }
  }

  function refresh() {
    setError(undefined)
    read.refresh()
  }
  return { data, busy, error, canGenerate, run, refresh, loading: read.loading }
}

function Breakdown({ data }: { data: Dataset }) {
  const { sources, version, created_at, model, topics } = data
  return <details>
    <summary>全库 {data.total} 条 · 排除 {data.excluded} 条 · 去重后 {topics.length} 个主题
      {version && <span> · 版本 {version.slice(0, 12)}</span>}</summary>
    <div>桌面开发 {sources.desktop} · 工作台 {sources.workbench} · 评测 {sources.evaluation} · 运行日志 {sources.monitor}</div>
    {version && <div>完整版本 <code>{version}</code></div>}
    {(created_at || model) && <div>{[created_at && new Date(created_at).toLocaleString('zh-CN'), model].filter(Boolean).join(' · ')}</div>}
    {topics.length > 0 && <>
      <div>同一案例的同类错误只计一次。每个主题最多合成一条样本，案例可跨主题，各主题案例数不能相加。</div>
      <div className="dataset-topics">{topics.map(t =>
        <span key={t.key}>{t.title} · {t.count} 条案例 · {t.generated} 条样本</span>)}</div>
    </>}
  </details>
}

export function CaseDataset({ state, fromCases = false }: {
  state: ReturnType<typeof useCaseDataset>; fromCases?: boolean
}) {
  const { data, busy, loading, error, run } = state
  return <section className="case-dataset" aria-label="错误案例训练集">
    <div className="dataset-summary">
      <FileStack size={18} />
      <strong>错误案例训练集</strong>
      <span data-status={data?.status} aria-live="polite">{busy === 'generate' ? '正在提交…'
        : loading ? '读取中…' : data ? labels[data.status] : '状态读取失败，请刷新列表'}</span>
      {data?.status === 'ready' && <b>{data.samples} 条合成样本</b>}
      {fromCases ? <a href="#datasets">训练样本</a> : <a href="#cases">错误案例库</a>}
      {data?.status === 'ready' && <button className="outline" disabled={!!busy} onClick={() => run('download')}>
        <Download size={15} />{busy === 'download' ? '下载中…' : '下载 JSONL'}
      </button>}
    </div>
    {data && <Breakdown data={data} />}
    <div id="dataset-scope">{fromCases && '按全库去重，不受当前筛选影响。仅向受限 Codex 发送归并后的类别和数量，不发送原文。'}
      合成候选未经审核，单独导出 JSONL，不计入审核列表，不会自动训练。</div>
    {error === 'generate' && <div role="alert">提交结果未知，未自动重发。请刷新列表核对。</div>}
    {error === 'download' && <div role="alert">下载失败，请核对最新状态和版本。</div>}
    {data && <>
      {!fromCases && (data.incomplete || data.invalid > 0) && <div role="alert">来源不完整，仅统计可读取的案例。
        {data.invalid > 0 && '无法核实 ' + data.invalid + ' 条记录。'}</div>}
      {data.status === 'running' && <div>自动查询进度，重新打开页面可继续查看。</div>}
      {['unknown', 'failed', 'empty'].includes(data.status) && <div>{data.message} 同一版本不会重复生成。</div>}
      {data.status === 'stale' && <div>案例来源已变化，旧版本不可下载。
        {fromCases ? '请点击本页的「Codex 生成训练集」生成新版本。' : '请在错误案例库生成新版本。'}
      </div>}
    </>}
  </section>
}
