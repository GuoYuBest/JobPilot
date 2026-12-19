import { useEffect, useState } from 'react'
import { Activity, ArrowUpRight, ChartNoAxesCombined, CodeXml, FlaskConical, History, RefreshCw, Search } from 'lucide-react'
import { ratio } from './evaluation'
import { readGemma, type Delivery, type Retrieval, type Runtime } from './gemma-report'
import { duration, formatCount, roles } from './labels'
import { isGemmaModel } from './model-settings'
import { requestHash } from './request-link'
import { outcomeLabels, readSwe } from './swe-report'
import { useTaskRead } from './use-task-read'
import './gemma-panel.css'

const date = (timestamp: string) => new Date(timestamp).toLocaleString('zh-CN', { hour12: false })
const percent = (value: number | null) => value === null ? '—' : ratio(value, 1)
const usage = (tokens: number, reports: number) => reports ? formatCount(tokens) : '—'
const shortId = (id: string) => id.length > 18 ? id.slice(0, 8) + '…' + id.slice(-6) : id
function estimate({ before_tokens: before, after_tokens: after, reread_tokens: extra }: Runtime | Delivery) {
  const saved = before - after
  const net = saved - extra
  const change = (tokens: number) => formatCount(Math.abs(tokens)) + '（' + ratio(Math.abs(tokens), before) + '）'
  return {
    saving: before ? change(saved) : '—',
    net: before ? (net < 0 ? '多用 ' : net > 0 ? '节省 ' : '持平 ') + change(net) : '—',
  }
}
const stages = { keywords: '检索词扩展', locate: '候选定位', filter: '搜索结果筛选' }
const measures = { precision: '精确率', recall: '召回率', f1: 'F1', exact: '完全正确率' } as const
const details: [string, (s: Retrieval['static']) => string][] = [
  ['命中 / 选出 / 应命中', s => [s.hits, s.selected, s.required].join(' / ')],
  ['完全正确 / 总题数', s => s.exact + ' / ' + s.cases],
  ['每题平均耗时', s => duration(s.mean_ms)],
  ['调用 / 失败', s => s.model_calls + ' / ' + s.model_failures],
  ['已知 Token / 缺报次数', s => usage(s.known_tokens, s.model_calls - s.unknown_usage) + ' / ' + s.unknown_usage],
]

function ScoreBar({ score }: { score: number | null }) {
  return <td><div className="gemma-bar">
    <span aria-hidden="true">{score !== null && <i style={{ width: (score * 100) + '%' }} />}</span>
    <b>{percent(score)}</b>
  </div></td>
}

function Comparison({ run }: { run: Retrieval }) {
  const direct = run.codex
  return <>
    <div className="gemma-meta">
      <b>{run.model}</b>
      {direct ? <b className="gemma-codex">Codex 直连 · {direct.model} · {direct.effort}</b>
        : <span>Codex 直连未测</span>}
      <span>{run.static.cases} 道同题</span>
      <span title={run.head}>版本 {run.head.slice(0, 8)} · {run.dirty === null ? '工作区状态未知'
        : run.dirty ? '有未提交改动' : '无未提交改动'}</span>
      <span title={'SHA-256 · ' + run.bank_sha256}>题库 {run.bank_sha256.slice(0, 10)}</span>
    </div>
    <div className="gemma-compare">
      <table aria-label="同题检索质量">
        <thead><tr><th>指标</th><th>静态检索</th><th>Gemma 辅助</th><th>Codex 直连</th>
          <th title="Gemma 辅助减静态检索（百分点）">Gemma − 静态</th></tr></thead>
        <tbody>{(Object.keys(measures) as (keyof typeof measures)[]).map(key => {
          const score = (s: Retrieval['static']) => key === 'exact' ? s.exact / s.cases : s[key]
          const a = score(run.static), b = score(run.gemma)
          const diff = a === null || b === null ? null : Math.round(1000 * (b - a)) / 10
          return <tr key={key}>
            <th scope="row">{measures[key]}</th>
            <ScoreBar score={a} /><ScoreBar score={b} />
            {direct ? <ScoreBar score={score(direct)} /> : <td className="gemma-untested">未测</td>}
            <td className={!diff ? '' : diff > 0 ? 'gemma-rise' : 'gemma-drop'}>
              {diff === null ? '—' : (diff > 0 ? '+' : '') + diff.toFixed(1)}
            </td>
          </tr>
        })}</tbody>
      </table>
      <table aria-label="同题检索明细">
        <thead><tr><th>样本与用量</th><th>静态检索</th><th>Gemma 辅助</th><th>Codex 直连</th></tr></thead>
        <tbody>{details.map(([label, value]) =>
          <tr key={label}><th scope="row">{label}</th><td>{value(run.static)}</td><td>{value(run.gemma)}</td>
            {direct ? <td>{value(direct)}</td> : <td className="gemma-untested">未测</td>}
          </tr>)}</tbody>
      </table>
    </div>
    <p>差值单位为百分点。精确率 = 命中 / 选出，召回率 = 命中 / 应命中，F1 = 2 × 命中 /（选出 + 应命中）。完全正确率只判主定义和空结果，调用方与测试不计入。
      {direct && <><br />Codex 直连使用原生工具，每题独立启动一次会话。调用次数按会话统计，耗时含 CLI 启动，Token 为输入（含缓存）与输出之和。</>}
    </p>
  </>
}

function RetrievalPanel({ runs, unavailable }: { runs: Retrieval[]; unavailable: boolean }) {
  const [selection, setSelection] = useState('')
  const selected = runs.find(run => run.id === selection)
  const run = selected ?? runs[0]
  return <section className="panel">
    <div className="panel-bar">
      <h2><ChartNoAxesCombined />离线检索对照</h2>
      {run && <label>历史轮次
        <select value={run.id} title={run.id} onChange={event => setSelection(event.currentTarget.value)}>
          {runs.map(row => <option key={row.id} value={row.id}>{date(row.timestamp)} · {row.id.slice(-10)}</option>)}
        </select>
      </label>}
    </div>
    {selection && !selected && run && <p role="status">所选轮次暂不可读，当前展示最新可读轮次。</p>}
    {run ? <Comparison run={run} /> : <p role="status">{unavailable
      ? '无法读取离线检索报告。' : '暂无静态检索与 Gemma 的同题对照报告。'}</p>}
  </section>
}

function RuntimePanel({ data }: { data: Runtime }) {
  const total = data.stages.reduce((sum, row) => sum + row.calls, 0)
  const failures = data.stages.reduce((sum, row) => sum + row.failures, 0)
  const reports = data.stages.reduce((sum, row) => sum + row.usage_reports, 0)
  const tokens = data.stages.reduce((sum, row) => sum + row.known_tokens, 0)
  return <section className="panel">
    <div className="panel-bar"><h2><Activity />运行监测</h2>
      <span>可读日志归档 · 仅统计明确启用检索辅助的普通工作台请求</span></div>
    {data.requests ? <>
      <dl className="gemma-facts">
        <div><dt>启用辅助的请求</dt><dd>{formatCount(data.requests)}</dd></div>
        <div><dt>Gemma 参与率</dt><dd>{ratio(data.participated, data.requests)} <small>{data.participated} 个请求</small></dd></div>
        <div><dt>模型调用失败率</dt><dd>{ratio(failures, total)} <small>{failures} / {total} 次</small></dd></div>
        <div><dt>已知 Token</dt><dd>{usage(tokens, reports)} <small>缺报 {total - reports} 次</small></dd></div>
      </dl>
      <div className="gemma-scroll"><table aria-label="运行阶段">
        <thead><tr><th>阶段</th><th>调用次数</th><th>失败次数</th><th>失败率</th><th>平均耗时</th>
          <th>P95 耗时</th><th>已知 Token</th><th>缺报次数</th></tr></thead>
        <tbody>{data.stages.map(s => <tr key={s.stage}>
          <th scope="row">{stages[s.stage]}</th><td>{s.calls}</td><td>{s.failures}</td><td>{ratio(s.failures, s.calls)}</td>
          <td>{duration(s.mean_ms ?? undefined)}</td><td>{duration(s.p95_ms ?? undefined)}</td>
          <td>{usage(s.known_tokens, s.usage_reports)}</td><td>{s.calls - s.usage_reports}</td>
        </tr>)}</tbody>
      </table></div>
      <p>同一请求内尝试调用一次即计为参与。P95 表示 95% 的调用耗时不超过该值。缺报次数按模型调用统计。</p>
    </> : <p>暂无带启用标记的工作台请求，无法计算参与率。</p>}
  </section>
}

function Filtering({ data }: { data: Runtime }) {
  const outcomes = data.selected + data.kept + data.failed + data.unavailable
  const fallback = data.failed + data.unavailable
  const cost = estimate(data)
  return <section className="panel">
    <div className="panel-bar"><h2><Search />搜索结果筛选与重查</h2><span>可读日志归档 · 全部结果事件</span></div>
    {outcomes ? <>
      <dl className="gemma-facts">
        <div><dt>精简率</dt><dd>{ratio(data.selected, outcomes)} <small>{data.selected} / {outcomes} 次</small></dd></div>
        <div><dt>故障回退率</dt><dd>{ratio(fallback, outcomes)} <small>{fallback} / {outcomes} 次</small></dd></div>
        <div><dt>完整重查率</dt><dd>{ratio(data.rereads, data.measured)} <small>{data.rereads} / {data.measured} 次</small></dd></div>
        <div><dt>重查后净差 · 估算 Token</dt><dd>{cost.net}</dd></div>
      </dl>
      {data.measured > 0 && <p>文本估算 · 筛选前 {formatCount(data.before_tokens)} → 筛选后 {formatCount(data.after_tokens)}，
        节省 {cost.saving}，重查额外增加 {formatCount(data.reread_tokens)} Token。仅计 CLI 已确认且有估算的精简结果，同会话同参只计首次成功完整重查。</p>}
      <p>故障回退率 =（筛选失败 {data.failed} 次 + 清单不可用 {data.unavailable} 次）/ 全部 {outcomes} 次结果。主动保留原结果 {data.kept} 次不计入故障。完整重查率以 {data.measured} 次已确认且有估算的精简为分母。</p>
    </> : <p>暂无搜索结果筛选记录。</p>}
    <p>代码检索结果事件 · 已选 {data.legacy_selected}，空选 {data.legacy_empty}，失败 {data.legacy_failed}，静态 {data.static_events}。另有 {data.gemma_requests} 条以 Gemma 为角色模型发起请求的事件。事件数与辅助模型调用次数分别统计。</p>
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

function GpPanel({ hidden, version }: { hidden: boolean; version: number }) {
  const { data, failed, loading } = useTaskRead(readSwe, 0, String(version), hidden)
  const rows = data?.reports.flatMap(report => report.cases.flatMap(item =>
    (['platform', 'direct'] as const).flatMap(side => {
      const result = item[side]
      return result?.gp && isGemmaModel(result.gp.model)
        ? [{ report, item, side, result, gp: result.gp }] : []
    }))) ?? []
  return <section className="panel">
    <div className="panel-bar"><h2><CodeXml />GP 代码评测</h2>
      <a href="#swe">查看代码评测详情<ArrowUpRight size={15} /></a>
    </div>
    {failed && <p role="alert">GP 报告读取失败。{data && '下方保留上次读取结果。'}</p>}
    {data?.latestOnly && <p role="status">历史归档读取失败，仅核对最新代码评测报告。</p>}
    {!!data?.skipped && <p role="status">已跳过 {data.skipped} 份代码评测报告。</p>}
    {rows.length ? <>
      <div className="gemma-scroll"><table aria-label="Gemma 代码评测历史">
        <thead><tr><th>评测时间 / 轮次</th><th>题号</th><th>模型 / 渠道</th><th>结果</th>
          <th>修复通过</th><th>回归通过</th><th>耗时</th><th>输入 / 输出 Token</th></tr></thead>
        <tbody>{rows.map(({ report, item, result, side, gp }) => <tr key={report.id + side}>
          <th scope="row" title={report.id}>{date(report.created)}<small>{shortId(report.id)}</small></th>
          <td title={item.title}>{item.id}</td>
          <td>{gp.model}<small>{side === 'platform' ? '工作台' : '直连'}{gp.assisted && ' · 辅助评测'}</small></td>
          <td title={result.reason}>{outcomeLabels[result.status]}</td>
          <td>{result.fixed ?? '—'} / {item.red}</td><td>{result.retained ?? '—'} / {item.green}</td>
          <td>{duration(result.elapsed_ms)}</td>
          <td>{formatCount(result.input_tokens ?? undefined)} / {formatCount(result.output_tokens ?? undefined)}</td>
        </tr>)}</tbody>
      </table></div>
      <p>仅列出 GP 记录中明确标注 Gemma 型号的一侧。辅助评测单独标注，各轮题目与版本可能不同。可在代码评测中选择「最新 Gemma」查看详情。</p>
    </> : !failed && <p role="status">{loading ? '正在读取 GP 报告…' : '可读报告中暂无 Gemma 参与的 GP 代码评测。'}</p>}
  </section>
}

function RecentPanel({ rows }: { rows: Runtime['recent'] }) {
  return <section className="panel">
    <div className="panel-bar"><h2><History />最近检索事件</h2><span>可读日志归档 · 最多 30 条</span></div>
    {rows.length ? <div className="gemma-scroll"><table aria-label="最近检索事件">
      <thead><tr><th>时间</th><th>事件</th><th>角色</th><th>耗时</th><th>Token</th><th>原请求</th></tr></thead>
      <tbody>{rows.map((r, index) => <tr key={index}>
        <td>{date(r.timestamp)}</td><td title={r.event}>{r.message}</td>
        <td>{r.role && Object.hasOwn(roles, r.role) ? roles[r.role] : r.role ?? '—'}</td>
        <td>{duration(r.elapsed_ms ?? undefined)}</td><td>{formatCount(r.tokens ?? undefined)}</td>
        <td><a href={requestHash(r.request_id)} title={r.request_id}>{shortId(r.request_id)}<ArrowUpRight size={14} /></a></td>
      </tr>)}</tbody>
    </table></div> : <p>暂无检索事件。</p>}
  </section>
}

export default function GemmaPanel() {
  const [hidden, setHidden] = useState(document.hidden)
  const [gpVersion, setGpVersion] = useState(0)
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
        <button className="outline" disabled={loading} onClick={() => {
          refresh()
          setGpVersion(v => v + 1)
        }}><RefreshCw size={14} />刷新报告</button>
      </div>
    </div>
    {failed && <div className="notice" role="alert">Gemma 报告读取失败，请检查本机服务。{data && '下方保留上次读取结果。'}</div>}
    {!data && !failed && <p role="status">正在读取 Gemma 评测报告…</p>}
    {data && offline && <>
      {(offline.skipped || offline.limited || offline.unavailable || data.runtime.skipped) ? <div className="notice" role="status">
        {offline.unavailable && '离线归档读取异常。'}{offline.limited && '离线报告数量受限。'}
        {!!offline.skipped && '已跳过 ' + offline.skipped + ' 份离线报告。'}
        {!!data.runtime.skipped && '已跳过 ' + data.runtime.skipped + ' 条无效日志。'}
      </div> : null}
      <RetrievalPanel runs={offline.retrieval} unavailable={offline.unavailable} />
      <RuntimePanel data={data.runtime} />
      <Filtering data={data.runtime} />
      <DeliveryPanel rows={offline.delivery} unavailable={offline.unavailable} />
    </>}
    <GpPanel hidden={hidden} version={gpVersion} />
    {data && <RecentPanel rows={data.runtime.recent} />}
    <p>本页只读取已有记录。检索报告在页面可见时每分钟刷新，GP 报告在进入、恢复可见及手动刷新时读取。时间为浏览器本地时间，离线检索和工具实验按报告修改时间排列。缺失数据或分母为零显示「—」。</p>
  </main>
}
