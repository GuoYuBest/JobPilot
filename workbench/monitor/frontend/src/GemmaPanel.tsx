import { useEffect, useState } from 'react'
import { ArrowUpRight, ChartNoAxesCombined, FlaskConical, RefreshCw } from 'lucide-react'
import { ratio } from './evaluation'
import { Breakdown, GemmaEvidence } from './GemmaEvidence'
import { GemmaAssist, AssistControls } from './GemmaAssist'
import { evidenceScore, type Evidence } from './gemma-evidence'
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
type Score = Retrieval['static'] | ReturnType<typeof evidenceScore>
const names = { static: '静态检索', gemma: 'Gemma 辅助', codex: 'Codex 直连' }
const quality: [string, (s: Score) => number | null][] = [
  ['精确率', s => s.precision], ['召回率', s => s.recall], ['F1', s => s.f1],
  ['完全正确率', s => s.exact / s.cases],
  ['Recall@5', s => s.recall_at_5 ?? null],
  ['Rerank Recall@5', s => s.rerank_recall_at_5 ?? null],
  ['MRR', s => s.mrr ?? null],
]

function revision(run: Retrieval | Evidence) {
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

// Python 归档精确到微秒，Date.parse 只能比较到毫秒。
function microseconds(timestamp: string) {
  return Number((timestamp.match(/\.\d{3}(\d{1,3})/)?.[1] ?? '').padEnd(3, '0'))
}

function newestFirst(a: Retrieval | Evidence, b: Retrieval | Evidence) {
  return Date.parse(b.timestamp) - Date.parse(a.timestamp) || microseconds(b.timestamp) - microseconds(a.timestamp)
}

function optionText(run: Retrieval | Evidence) {
  const type = 'split' in run ? (run.split === 'diagnostic' ? '诊断' : '盲测') : '普通检索'
  return type + ' · ' + date(run.timestamp) + ' · ' + run.id.slice(-10) + ('codex' in run && run.codex ? ' · 三方' : '')
}

function RetrievalPanel({ runs, unavailable, evidence = [] }: RetrievalProps) {
  const [selection, setSelection] = useState<Record<Method, string>>()
  const history = [...evidence, ...runs].sort(newestFirst)
  const latest = history[0]
  const baseline = latest && 'static' in latest ? latest.id : ''
  const ids = selection ?? { static: baseline, gemma: latest?.id, codex: baseline }
  const isSpecial = ids.gemma?.startsWith('evidence-')
  const special = evidence.find(r => r.id === ids.gemma)
  const metrics = special && evidenceScore(special.rows)
  // 首次进入普通检索时对齐同轮。以后即使暂时切到专项，也保留两列对照。
  function choose(method: Method, id: string) {
    if (!ids.static && id.startsWith('retrieval-')) setSelection({ static: id, gemma: id, codex: id })
    else setSelection({ ...ids, [method]: id })
  }

  const columns = methods.map(method => {
    const run = isSpecial ? undefined : runs.find(r => r.id === ids[method])
    const score = method === 'gemma' && isSpecial ? metrics : run?.[method]
    return { method, run, score }
  })
  const missing = columns.some(c => !c.run)
  const common = columns.every(c => c.run?.id === columns[0].run?.id) ? columns[0].run : undefined
  const direct = common?.codex
  const status = special ? '静态检索和 Codex 直连未参加专项，暂无节省量。'
    : isSpecial ? '所选专项轮次暂不可读，请重新选择。'
    : missing ? '所选轮次暂不可读，请重新选择。'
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
      <span>{isSpecial ? '独立题库 · 选材专项，组号沿用原题库' : '独立题库 · 普通检索'}</span>
    </div>
    {(latest || selection) && <>
      <div className="gemma-compare">
        <table aria-label="离线检索对照">
          <thead><tr>
            <th scope="col">{isSpecial ? '选材专项 · 60 题' : '指标'}
              <small>{isSpecial ? '历史轮次' : '普通检索 · 选材专项未测'}</small>
              <small>{special ? (special.split === 'diagnostic' ? '本轮诊断 40 题 · 另留 20 题盲测' : '本轮盲测 20 题')
                : common ? common.static.cases + ' 道题' : '模型与样本'}</small>
            </th>
            {columns.map(({ method, run, score }) => {
              if (isSpecial && method !== 'gemma') return <th scope="col" key={method} className="gemma-untested">
                {names[method]}<small>专项未测</small>
              </th>
              const options = method === 'gemma' ? history : runs
              const id = ids[method]
              return <th scope="col" key={method}>
                <label htmlFor={'gemma-' + method}>{names[method]}</label>
                <select id={'gemma-' + method} aria-label={names[method] + '历史轮次'}
                  title={id} value={id} disabled={!options.length}
                  onChange={event => choose(method, event.currentTarget.value)}>
                  {!run && !special && <option disabled value={id}>暂不可读 · {id.slice(-10)}</option>}
                  {options.map(row => <option key={row.id} value={row.id}>{optionText(row)}</option>)}
                </select>
                <small>{special?.model ?? (run ? model(run, method) : '—')}{!common && run && ' · ' + run.static.cases + ' 道题'}</small>
                {score?.ranking_cases != null && <small>排序样本 {score.ranking_cases} 题{'initial_replayed' in score && score.initial_replayed && ' · 初排复算'}</small>}
                {!common && run && <small>{revision(run)}</small>}
              </th>
            })}
          </tr></thead>
          <tbody>
            <tr><th scope="rowgroup" colSpan={4}>通用指标 · 检索质量
              {metrics && ' · 主定义 ' + metrics.cases + ' 题（不含 E 组交接补选）'}
              {metrics?.hits === null && ' · 旧报告缺少选出与排名记录，七项中仅可计算完全正确率'}
            </th></tr>
            {quality.map(([label, read]) => comparison(label, read))}
          </tbody>
          {special && <GemmaEvidence run={special} />}
          <tbody>
            <tr><th scope="rowgroup" colSpan={4}>样本统计</th></tr>
            {detail('命中 / 选出 / 应命中', s => [s.hits ?? '—', s.selected ?? '—', s.required].join(' / '))}
            {detail('完全正确 / 总题数', s => s.exact + ' / ' + s.cases)}
          </tbody>
          <tbody>
            <tr><th scope="rowgroup" colSpan={4}>性能与成本{special && ' · 全卷 ' + special.rows.length + ' 题'}</th></tr>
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
          {special && <tbody className="gemma-evidence"><tr><td colSpan={4}>
            <Breakdown key={special.id} rows={special.rows} />
          </td></tr></tbody>}
        </table>
      </div>
      <div className="gemma-context" role="status">
        {special && <span>{revision(special)} · 快照 <span title={special.snapshot}>{special.snapshot.slice(0, 10)}</span></span>}
        {common && <span>{revision(common)}</span>}
        <span>{status}</span>
      </div>
      <details><summary>指标说明</summary>
        <p>精确率 = 命中 / 选出，召回率 = 命中 / 应命中，F1 = 2 × 命中 /（选出 + 应命中）。完全正确率只判主定义和空结果，调用方与测试不计入。同轮高亮较高的质量指标和较低的平均耗时。</p>
        <p>Recall@5 看初排前 5 项，Rerank Recall@5 看 Gemma 辅助流程最终返回的前 5 项，均先算每题召回率，再取平均。MRR 是最终主定义中首个正确结果的排名倒数均值。三项均排除应返回空结果的题，未命中记 0，缺少排序依据显示“—”。</p>
        {isSpecial
          ? <p>专项按实际候选顺序和 Gemma 的主定义选择计分。目标未入围或主定义调用失败时，最终结果记为未命中。多选包含目标计一次命中，但不算完全正确。整题通过还要满足该题的关联或摘录要求，交接补选单独判分。</p>
          : <p>普通检索标有“初排复算”的列使用同版源码快照离线复算。最终结果最多包含 3 个主定义，包括保留的静态结果和失败回退，未另用重排模型。未执行的阶段显示“—”。</p>}
        <p>Codex 直连使用原生工具，每题独立启动一次会话。调用次数按会话统计，耗时含 CLI 启动，Token 为输入（含缓存）与输出之和。节省量为同轮直连总量减去本列用量，比例以直连总量为分母。模型分词方式不同，差额只供离线检索对比，不能折算为费用或实际开发任务的节省量。</p>
      </details>
    </>}
    {!latest && <p role="status">{unavailable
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
  const [demo, setDemo] = useState(false)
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
        <span className="counter">辅助测试集</span>
        {demo ? <span>仅供预览 · 模拟数据</span> : data && <span>检索辅助{data.enabled ? '已开启' : '已关闭'}{data.model && ' · ' + data.model}</span>}
      </div>
      <div className="row">
        {!demo && <>
          {data && <time dateTime={data.generated_at}>更新于 {date(data.generated_at)}</time>}
          <a href="#swe" title="进入代码评测后选择「最新 Gemma」">GP 代码评测<ArrowUpRight size={15} /></a>
          <button className="outline" disabled={loading} onClick={refresh}><RefreshCw size={14} />刷新报告</button>
        </>}
        <AssistControls demo={demo} change={setDemo} />
      </div>
    </div>
    {demo && <div className="notice" role="status">模拟对照模式　·　三列均为虚构数据，仅演示切换检索日志时的页面变化。切回「本轮实测」可查看本机诊断结果。</div>}
    {!demo && failed && <div className="notice" role="alert">Gemma 报告读取失败，请检查本机服务。{data && '下方保留上次读取结果。'}</div>}
    {!demo && !data && !failed && <p role="status">正在读取 Gemma 评测报告…</p>}
    {!demo && offline && (offline.skipped || offline.limited || offline.unavailable) ? <div className="notice" role="status">
        {offline.unavailable && '离线归档读取异常。'}{offline.limited && '离线报告数量受限。'}
        {!!offline.skipped && '已跳过 ' + offline.skipped + ' 份离线报告。'}
    </div> : null}
    {(offline || demo) && <GemmaAssist comparisons={offline?.compare ?? []} runs={offline?.assist ?? []} demo={demo} unavailable={!!offline?.unavailable} />}
    {offline && <details className="gemma-archives" hidden={demo}>
      <summary>独立历史报告 · 检索对照、选材专项与工具筛选实验</summary>
      <RetrievalPanel runs={offline.retrieval} unavailable={offline.unavailable} evidence={offline.evidence} />
      <DeliveryPanel rows={offline.delivery} unavailable={offline.unavailable} />
    </details>}
    {!demo && <p>本页只读取已有记录。页面可见时每分钟刷新。时间为浏览器本地时间，选材专项使用评测记录时间，普通检索和工具实验使用报告修改时间。缺失数据或分母为零显示「—」。</p>}
  </main>
}
