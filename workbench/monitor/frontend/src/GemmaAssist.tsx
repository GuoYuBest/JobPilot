import { useState } from 'react'
import { ChartNoAxesCombined } from 'lucide-react'
import { ratio } from './evaluation'
import { duration, formatCount } from './labels'
import { datasets, qualityMetrics, specialMetrics, type AssistGroup, type AssistRun, type Fraction } from './gemma-assist'

function Rate({ value }: { value?: Fraction }) {
  return value?.total ? <>{ratio(value.hits, value.total)}
    <small>{formatCount(value.hits)} / {formatCount(value.total)}</small></> : <>—</>
}

function dataset(group: AssistGroup) {
  return <th scope="row">{group.key} · {datasets[group.key]}</th>
}

function Results({ run }: { run: AssistRun }) {
  const rows = run.groups
  const sum = (field: Exclude<keyof AssistGroup, 'key' | 'metrics' | 'mrr'>) =>
    rows.reduce((total, group) => total + group[field], 0)
  const cases = sum('cases')
  const passed = sum('passed')
  const tokens = (calls: number, reports: number, known: number) =>
    (calls && !reports ? '—' : formatCount(known)) + ' / ' + (calls - reports)
  return <>
    <div className="gemma-context">
      <span><strong>全卷通过 {passed} / {cases} · {ratio(passed, cases)}</strong>　{run.model} · {run.split === 'diagnostic'
        ? '诊断卷，另留 20 项' : '留出卷，A、C 无留出项'}</span>
      <span>版本 <span title={run.head}>{run.head.slice(0, 8)}</span> · 题库 <span title={run.bank_sha256}>{run.bank_sha256.slice(0, 10)}</span> · 快照 <span title={run.snapshot}>{run.snapshot.slice(0, 10)}</span></span>
    </div>
    <div className="assist-grid">
      <table aria-label="辅助测试集通用指标">
        <thead><tr><th>通用指标 · 测试集</th><th>通过率</th>
          {Object.values(qualityMetrics).map(name => <th key={name}>{name}</th>)}<th>MRR</th>
        </tr></thead>
        <tbody>{rows.map(g => <tr key={g.key}>
          {dataset(g)}
          <td><div className="gemma-bar">
            <span aria-hidden="true"><i style={{ width: 100 * g.passed / g.cases + '%' }} /></span>
            <div><strong><Rate value={{ hits: g.passed, total: g.cases }} /></strong></div>
          </div></td>
          {Object.keys(qualityMetrics).map(key => <td key={key}><Rate value={g.metrics[key]} /></td>)}
          <td>{g.mrr === undefined ? '—' : ratio(g.mrr, 1)}</td>
        </tr>)}</tbody>
      </table>
      <p>通过率按各组全部要求判定。检索质量统计 A、B、D、E 的主定义和 C 的文件，F 仅核对补选集合。两项 Recall@5 按目标计，MRR 按有目标的评分项计。— 表示不适用或缺少完整记录。</p>
      <table className="assist-special" aria-label="辅助测试集专项指标">
        <thead><tr><th>专项指标 · 测试集</th><th>命中 / 计入数</th></tr></thead>
        <tbody>{rows.map(g => <tr key={g.key}>
          {dataset(g)}
          <td><dl>{Object.entries(specialMetrics[g.key]).map(([name, label]) => <div key={name}>
            <dt>{label}</dt><dd><Rate value={g.metrics[name]} /></dd>
          </div>)}</dl></td>
        </tr>)}</tbody>
      </table>
      <table aria-label="辅助测试集性能与成本">
        <thead><tr><th>性能与成本 · 测试集</th><th>评分项</th><th>每项平均耗时</th><th>累计耗时</th><th>调用 / 失败</th><th>已知 Token / 缺报次数</th></tr></thead>
        <tbody>{rows.map(g => <tr key={g.key}>{dataset(g)}<td>{g.cases}</td>
          <td>{duration(g.elapsed_ms / g.cases)}</td><td>{duration(g.elapsed_ms)}</td>
          <td>{g.calls} / {g.failures}</td><td>{tokens(g.calls, g.usage_reports, g.known_tokens)}</td>
        </tr>)}</tbody>
        <tfoot><tr><th scope="row">全卷合计</th><td>{cases}</td><td>{duration(sum('elapsed_ms') / cases)}</td>
          <td>{duration(sum('elapsed_ms'))}</td><td>{sum('calls')} / {sum('failures')}</td>
          <td>{tokens(sum('calls'), sum('usage_reports'), sum('known_tokens'))}</td></tr></tfoot>
      </table>
    </div>
    <p>C 组按回执字符统计缩减，保留率含原文回退。D、E 组按实际进入的环节统计，角色通过率按该角色全组计。共享调用只计一次，本机用量不能推算 Codex 节省量。</p>
  </>
}

export function GemmaAssist({ runs }: { runs: AssistRun[] }) {
  const [selected, choose] = useState<string>()
  if (!runs.length && !selected) return null
  const current = selected ?? runs[0].id
  const run = runs.find(r => r.id === current)
  return <section className="panel gemma-assist">
    <div className="panel-bar">
      <h2><ChartNoAxesCombined />辅助测试集对比</h2>
      <label>评测轮次
        <select aria-label="辅助测试集评测轮次" value={current} onChange={e => choose(e.currentTarget.value)}
          title={current} disabled={!runs.length}>
          {!run && <option value={current} disabled>暂不可读 · {current.slice(-10)}</option>}
          {runs.map(r => <option key={r.id} value={r.id}>
            {r.split === 'diagnostic' ? '诊断' : '留出'} · {new Date(r.timestamp).toLocaleString('zh-CN', { hour12: false })} · {r.id.slice(-10)}
          </option>)}
        </select>
      </label>
    </div>
    {run ? <Results run={run} /> : <p role="status">所选辅助测试集轮次暂不可读，请重新选择。</p>}
  </section>
}
