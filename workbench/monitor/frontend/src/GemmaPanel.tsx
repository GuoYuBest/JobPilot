import { useEffect, useState } from 'react'
import { ArrowUpRight, ChartNoAxesCombined, FlaskConical, RefreshCw } from 'lucide-react'
import { ratio } from './evaluation'
import { GemmaEvidence } from './GemmaEvidence'
import type { Evidence } from './gemma-evidence'
import { readGemma, type Delivery, type Retrieval } from './gemma-report'
import { duration, formatCount } from './labels'
import { useTaskRead } from './use-task-read'
import './gemma-panel.css'

const date = (timestamp: string) => new Date(timestamp).toLocaleString('zh-CN', { hour12: false })
const usage = (tokens: number, reports: number) => reports ? formatCount(tokens) : '—'
function difference(tokens: number, base: number) {
  const amount = Math.abs(tokens)
  return formatCount(amount) + (base ? '（' + ratio(amount, base) + '）' : '')
}

function estimate({ before_tokens: before, after_tokens: after, reread_tokens: extra }: Delivery) {
  const saved = before - after
  const net = saved - extra
  return {
    saving: before ? difference(saved, before) : '—',
    net: before ? (net < 0 ? '多用 ' : net > 0 ? '节省 ' : '持平 ') + difference(net, before) : '—',
  }
}

const methods = ['static', 'gemma', 'codex'] as const
type Method = typeof methods[number]
type Score = Retrieval['static']
const names = { static: '静态检索', gemma: 'Gemma 辅助', codex: 'Codex 直连' }
const quality: [string, (s: Score) => number | null][] = [
  ['精确率', s => s.precision], ['召回率', s => s.recall], ['F1', s => s.f1],
  ['完全正确率', s => s.exact / s.cases],
  ['Recall@5', s => s.recall_at_5 ?? null],
  ['Rerank Recall@5', s => s.rerank_recall_at_5 ?? null],
  ['MRR', s => s.mrr ?? null],
]

function revision(run: Retrieval) {
  const status = run.dirty === null ? '工作区状态未知' : run.dirty ? '有未提交改动' : '无未提交改动'
  return <>版本 <span title={run.head}>{run.head.slice(0, 8)}</span> · {status} · 题库 <span title={run.bank_sha256}>{run.bank_sha256.slice(0, 10)}</span></>
}

function model(run: Retrieval, method: Method) {
  if (method === 'static') return '无模型调用'
  if (method === 'gemma') return run.model
  return run.codex ? run.codex.model + ' · ' + run.codex.effort : '本轮未测'
}

function savings(score: Score, direct: Score) {
  if (score.unknown_usage) return '—'
  const saved = direct.known_tokens - score.known_tokens
  return <span className={saved < 0 ? 'gemma-drop' : saved > 0 ? 'gemma-rise' : undefined}>
    {saved < 0 ? '多用 ' : ''}{difference(saved, direct.known_tokens)}
  </span>
}

type RetrievalProps = { runs: Retrieval[]; unavailable: boolean; evidence?: Evidence[] }

function RetrievalPanel({ runs, unavailable, evidence = [] }: RetrievalProps) {
  const [selectedEvidence, setSelectedEvidence] = useState<string>()
  const evidenceId = selectedEvidence ?? evidence[0]?.id
  const hasEvidence = !!evidenceId
  const Header = hasEvidence ? 'tbody' : 'thead'
  const [selection, setSelection] = useState<Record<Method, string>>()
  const latest = runs[0]?.id
  // 首次切换时保留其余两列的编号，避免新归档改变正在查看的对照组。
  const ids = selection ?? { static: latest, gemma: latest, codex: latest }
  const columns = methods.map(method => {
    const run = runs.find(r => r.id === ids[method])
    return { method, run, score: run?.[method] }
  })
  const missing = columns.some(c => !c.run)
  const common = columns.every(c => c.run?.id === columns[0].run?.id) ? columns[0].run : undefined
  const direct = common?.codex
  const status = missing ? '所选轮次暂不可读，请重新选择。'
    : !common ? '跨轮对照，仅展示原值，暂停标优和节省量计算。'
    : !direct ? '本轮未测 Codex 直连，暂无节省量。'
    : direct.unknown_usage ? '直连用量缺报，暂停计算节省量。'
    : common.gemma.unknown_usage ? 'Gemma 用量缺报，暂不计算该列节省量。'
    : '以 Codex 直连为基准' + (direct.known_tokens ? '' : '，基准为零，仅显示差额。')

  function comparison(label: string, read: (s: Score) => number | null, isTime = false) {
    const values = columns.map(c => c.score ? read(c.score) : null)
    const known = values.filter(v => v !== null)
    const best = common && new Set(known).size > 1 ? (isTime ? Math.min : Math.max)(...known) : undefined
    return <tr key={label}><th scope="row">{label}</th>{values.map((value, i) =>
      <td key={methods[i]} className={value === best ? 'gemma-best' : undefined}>
        {value === null ? '—' : isTime ? duration(value) : <div className="gemma-bar">
          <span aria-hidden="true"><i style={{ width: value * 100 + '%' }} /></span>
          {ratio(value, 1)}
        </div>}
      </td>)}</tr>
  }

  function detail(label: string, read: (s: Score) => string) {
    return <tr><th scope="row">{label}</th>{columns.map(({ method, score }) =>
      <td key={method}>{score ? read(score) : '—'}</td>)}</tr>
  }

  return <section className="panel">
    <div className="panel-bar">
      <h2><ChartNoAxesCombined />离线检索对照</h2>
    </div>
    {(hasEvidence || runs.length > 0) && (
      <div className="gemma-compare">
        <table aria-label="离线检索对照">
          {hasEvidence && <GemmaEvidence runs={evidence} id={evidenceId} onSelect={setSelectedEvidence} />}
          {runs.length > 0 && <>
          <Header className="gemma-retrieval-head"><tr>
            <th scope="col">{hasEvidence ? '检索对照' : '指标'}<small>历史轮次</small><small>{common ? common.static.cases + ' 道题' : '模型与样本'}</small></th>
            {columns.map(({ method, run, score }) => <th scope="col" key={method}>
              <label htmlFor={'gemma-' + method}>{names[method]}</label>
              <select id={'gemma-' + method} aria-label={names[method] + '历史轮次'}
                title={ids[method]} value={ids[method]}
                onChange={event => setSelection({ ...ids, [method]: event.currentTarget.value })}>
                {!run && <option disabled value={ids[method]}>暂不可读 · {ids[method].slice(-10)}</option>}
                {runs.map(row => <option key={row.id} value={row.id}>
                  {date(row.timestamp)} · {row.id.slice(-10)}{row.codex ? ' · 三方' : ''}
                </option>)}
              </select>
              <small>{run ? model(run, method) : '—'}{!common && run && ' · ' + run.static.cases + ' 道题'}</small>
              {score?.ranking_cases != null && <small>排序样本 {score.ranking_cases} 题{score.initial_replayed && ' · 初排复算'}</small>}
              {!common && run && <small>{revision(run)}</small>}
            </th>)}
          </tr></Header>
          <tbody>
            <tr><th scope="rowgroup" colSpan={4}>检索质量</th></tr>
            {quality.map(([label, read]) => comparison(label, read))}
          </tbody>
          <tbody>
            <tr><th scope="rowgroup" colSpan={4}>样本统计</th></tr>
            {detail('命中 / 选出 / 应命中', s => [s.hits, s.selected, s.required].join(' / '))}
            {detail('完全正确 / 总题数', s => s.exact + ' / ' + s.cases)}
          </tbody>
          <tbody>
            <tr><th scope="rowgroup" colSpan={4}>性能与成本</th></tr>
            {comparison('每题平均耗时', s => s.mean_ms, true)}
            {detail('调用 / 失败', s => s.model_calls + ' / ' + s.model_failures)}
            {detail('已知 Token / 缺报次数', s => (s.model_calls
              ? usage(s.known_tokens, s.model_calls - s.unknown_usage) : '0') + ' / ' + s.unknown_usage)}
            <tr className="gemma-savings"><th scope="row">节省 Token 总数</th>
              {columns.map(({ method, score }) => <td key={method}>
                {!score || !direct || direct.unknown_usage ? '—' : method === 'codex' ? '对照基准' : savings(score, direct)}
              </td>)}
            </tr>
          </tbody>
          </>}
        </table>
      </div>
    )}
    {runs.length ? <>
      <div className="gemma-context" role="status">
        {common && <span>{revision(common)}</span>}<span>{status}</span>
      </div>
      <details><summary>指标说明</summary>
        <p>精确率 = 命中 / 选出，召回率 = 命中 / 应命中，F1 = 2 × 命中 /（选出 + 应命中）。完全正确率只判主定义和空结果，调用方与测试不计入。同轮高亮较高的质量指标和较低的平均耗时。</p>
        <p>Recall@5 按原始问题的初排前 5 项计算。标有“初排复算”的列使用同版源码快照离线复算。Rerank Recall@5 按 Gemma 辅助流程最终返回的前 5 项计算，当前最多返回 3 个主定义，包含保留静态结果和失败回退，未另用重排模型。两项均先算每题召回率，再取平均。</p>
        <p>MRR 是最终主定义中首个正确结果的排名倒数均值，未命中记 0。三项排序指标均不计应返回空结果的题目。未执行对应阶段或缺少排序依据时显示“—”。</p>
        <p>Codex 直连使用原生工具，每题独立启动一次会话。调用次数按会话统计，耗时含 CLI 启动，Token 为输入（含缓存）与输出之和。节省量为同轮直连总量减去本列用量，比例以直连总量为分母。模型分词方式不同，差额只供离线检索对比，不能折算为费用或实际开发任务的节省量。</p>
      </details>
    </> : <p role="status">{unavailable
      ? '无法读取离线检索报告。' : '暂无静态检索与 Gemma 的同题对照报告。'}</p>}
  </section>
}

function DeliveryPanel({ rows, unavailable }: { rows: Delivery[]; unavailable: boolean }) {
  return <section className="panel">
    <div className="panel-bar"><h2><FlaskConical />离线工具筛选实验</h2><span>独立样例 · 强制补读</span></div>
    {rows.length ? <>
      <div className="gemma-scroll"><table aria-label="离线工具筛选实验">
        <thead><tr><th>实验轮次</th><th>样例</th><th>精简率</th><th>目标保留率</th>
          <th>精简节省 · 估算 Token</th><th>补读后净差 · 估算 Token</th><th>额外耗时均值 / P95</th><th>已知 Token / 缺报样例</th></tr></thead>
        <tbody>{rows.map(r => {
          const cost = estimate(r)
          return <tr key={r.id}>
          <th scope="row" title={r.id}>{date(r.timestamp)}<small>{r.id.slice(-10)}</small></th><td>{r.cases}</td>
          <td>{ratio(r.filtered, r.cases)}</td><td>{ratio(r.retained, r.cases)}</td>
          <td>{cost.saving}<small>{formatCount(r.before_tokens)} → {formatCount(r.after_tokens)}</small></td>
          <td>{cost.net}<small>补读 +{formatCount(r.reread_tokens)}</small></td>
          <td>{duration(r.mean_ms)} / {duration(r.p95_ms)}</td>
          <td>{usage(r.known_tokens, r.usage_reports)} / {r.cases - r.usage_reports}</td>
        </tr>})}</tbody>
      </table></div>
      <p>每个精简样例均强制补读一次。节省与净差均以筛选前文本估算量为基准，不能推算实际请求节省量。已知 Token 仅汇总有用量报告的样例。</p>
    </> : <p>{unavailable ? '无法读取离线工具筛选报告。' : '暂无离线工具筛选实验。'}</p>}
  </section>
}

export default function GemmaPanel() {
  const [hidden, setHidden] = useState(document.hidden)
  const { data, failed, loading, refresh } = useTaskRead(readGemma, 60000, '', hidden)
  useEffect(() => {
    const previous = document.title
    document.title = 'Gemma 评测 · JobPilot'
    const sync = () => setHidden(document.hidden)
    document.addEventListener('visibilitychange', sync)
    return () => {
      document.title = previous
      document.removeEventListener('visibilitychange', sync)
    }
  }, [])
  const offline = data?.offline
  return <main className="gemma" aria-label="Gemma 评测">
    <div className="summary">
      <div className="row"><h1>Gemma 评测</h1>
        {data && <span className="counter">检索辅助{data.enabled ? '已开启' : '已关闭'}{data.model && ' · ' + data.model}</span>}
      </div>
      <div className="row">
        {data && <time dateTime={data.generated_at}>更新于 {date(data.generated_at)}</time>}
        <a href="#swe" title="进入代码评测后选择「最新 Gemma」">GP 代码评测<ArrowUpRight size={15} /></a>
        <button className="outline" disabled={loading} onClick={refresh}><RefreshCw size={14} />刷新报告</button>
      </div>
    </div>
    {failed && <div className="notice" role="alert">Gemma 报告读取失败，请检查本机服务。{data && '下方保留上次读取结果。'}</div>}
    {!data && !failed && <p role="status">正在读取 Gemma 评测报告…</p>}
    {data && offline && <>
      {(offline.skipped || offline.limited || offline.unavailable) ? <div className="notice" role="status">
        {offline.unavailable && '离线归档读取异常。'}{offline.limited && '离线报告数量受限。'}
        {!!offline.skipped && '已跳过 ' + offline.skipped + ' 份离线报告。'}
      </div> : null}
      <RetrievalPanel runs={offline.retrieval} unavailable={offline.unavailable} evidence={offline.evidence} />
      <DeliveryPanel rows={offline.delivery} unavailable={offline.unavailable} />
    </>}
    <p>本页只读取已有记录。页面可见时每分钟刷新。时间为浏览器本地时间，离线检索和工具实验按报告修改时间排列。缺失数据或分母为零显示「—」。</p>
  </main>
}
