import { useState } from 'react'
import { ChartNoAxesCombined, RefreshCw } from 'lucide-react'
import { ratio } from './evaluation'
import { duration, formatCount } from './labels'
import { compatibleRuns, loadComparison, samples, type Run, type Sample, type Score } from './rag-comparison'
import { useTaskRead } from './use-task-read'
import './gemma-panel.css'

const quality: [string, (s: Score) => number | null][] = [
  ['目标命中率（召回率）', s => s.hits / s.required],
  ['完整正确率', s => s.exact / s.cases],
  ['精确率', s => s.selected ? s.hits / s.selected : null],
  ['F1', s => 2 * s.hits / (s.required + s.selected)],
]
const details: [string, (s: Score) => string][] = [
  ['命中 / 选出 / 应命中', s => [s.hits, s.selected, s.required].join(' / ')],
  ['完整正确 / 总组数', s => s.exact + ' / ' + s.cases],
  ['纠正提示送达 / 调用', s => s.delivered + ' / ' + s.cases],
  ['每次平均耗时', s => duration(s.mean_ms)],
  ['已知 Token / 缺报次数', s => (s.unknown_usage === s.cases ? '—' : formatCount(s.known_tokens)) + ' / ' + s.unknown_usage],
]

function revision(run: Run) {
  return run.version.endsWith('+working-tree') ? '基于 ' + run.version.split('+')[0] + ' 的工作区' : '版本 ' + run.version
}

function round(run: Run) {
  const d = run.id.slice(-15)
  return d.slice(0, 4) + '/' + d.slice(4, 6) + '/' + d.slice(6, 8)
    + ' ' + d.slice(9, 11) + ':' + d.slice(11, 13) + ':' + d.slice(13)
}

function Column({ title, run, options, change }: {
  title: string; run?: Run; options: Run[]; change?: (value: string) => void
}) {
  return <th scope="col">
    <label>{title}
      {run ? <select aria-label={title + '轮次'} title={run.id} value={run.id} disabled={!change}
        onChange={e => change?.(e.currentTarget.value)}>
        {options.map(r => <option key={r.id} value={r.id}>{round(r)}{!change && ' · 跟随当前轮'}</option>)}
      </select> : <small>暂无同条件轮次</small>}
    </label>
    <small>{run ? revision(run) : '仅比较本轮两组结果'}</small>
  </th>
}

function Rates({ title, values }: { title: string; values: (number | null)[] }) {
  const base = values[0]
  const known = values.filter(v => v !== null)
  const best = new Set(known).size > 1 ? Math.max(...known) : undefined
  return <tr><th scope="row">{title}</th>{values.map((value, i) => {
    const points = base === null || value === null || !i ? null : Math.round((value - base) * 1000) / 10
    return <td key={i} className={value === best ? 'gemma-best' : undefined}>
      {value === null ? '—' : <div className="gemma-bar">
        <span aria-hidden="true"><i style={{ width: value * 100 + '%' }} /></span>
        {ratio(value, 1)}
        {!i ? <em aria-hidden="true" /> : <em className={points === null || !points ? undefined : points > 0 ? 'gemma-rise' : 'gemma-drop'}>
          {points === null ? '—' : (points > 0 ? '+' : '') + points.toFixed(1)}
        </em>}
      </div>}
    </td>
  })}</tr>
}

export function RagComparison() {
  const { data, loading, failed, refresh } = useTaskRead(loadComparison, 0, 'rag-comparison')
  const [selection, select] = useState<{ id?: string; comparison?: string; kind: Sample }>({ kind: 'primary' })
  const runs = loading || failed ? [] : data?.runs ?? []
  const selected = runs.find(r => r.id === selection.id)
  const current = selected ?? runs[0]
  const group = selected?.groups.find(g => g.kind === selection.kind) ?? current?.groups[0]
  const options = current && group ? compatibleRuns(runs, current, group) : []
  const comparison = options.find(r => r.id === selection.comparison) ?? options[0]
  const scores = [group?.baseline, comparison?.groups.find(g => g.kind === group.kind)?.assisted, group?.assisted]

  return <section className="panel gemma rag-replay">
    <div className="panel-bar">
      <div className="row"><h2><ChartNoAxesCombined />RAG 定位对比</h2>
        <span className="counter">Gemma · 桌面 B 代码定位</span>
      </div>
      <div className="row">
        {current && <div className="eval-switch" role="group" aria-label="回放样本">
          {current.groups.map(g => <button key={g.kind} aria-pressed={g === group}
            onClick={() => select({ id: current.id, kind: g.kind })}>{samples[g.kind]}</button>)}
        </div>}
        <button disabled={loading} className="outline" onClick={refresh}><RefreshCw size={15} />刷新对比</button>
      </div>
    </div>
    {loading ? <p className="eval-caption" role="status">正在读取回放记录…</p>
      : failed || !data ? <div role="alert" className="notice">RAG 定位对比读取失败，请检查本机服务后重试。</div> : <>
        {(data.skipped > 0 || data.limited) && <div className="notice" role="status">
          {data.skipped > 0 && '跳过 ' + data.skipped + ' 轮无效回放。'}{data.limited && '已达到回放读取上限。'}
        </div>}
        {selection.id && !selected && current && <div className="notice" role="status">所选轮次已不可用，已显示最新轮次的原始配对。</div>}
        {!current || !group ? <p className="eval-caption">暂无可核验的配对数据。此处只读取已完成的本机回放。</p>
          : <>
            <div className="gemma-compare">
              <table aria-label="RAG 定位对比">
                <thead><tr>
                  <th scope="col">指标<small>{group.families} 个来源 · {group.baseline.cases} 组改写</small>
                    <small>差值相对无提示列，单位为百分点</small>
                  </th>
                  <Column title="无纠正提示" run={current} options={[current]} />
                  <Column title="对照轮 RAG" run={comparison} options={options}
                    change={id => select({ kind: group.kind, id: current.id, comparison: id })} />
                  <Column title="当前轮 RAG" run={current} options={runs}
                    change={id => select({ id, kind: runs.find(r => r.id === id)?.groups.some(g => g.kind === group.kind)
                      ? group.kind : 'primary' })} />
                </tr></thead>
                <tbody>
                  {quality.map(([title, read]) => <Rates key={title} title={title} values={scores.map(s => s ? read(s) : null)} />)}
                  <tr><th scope="rowgroup" colSpan={4}>样本统计与成本</th></tr>
                  {details.map(([label, read]) => <tr key={label}><th scope="row">{label}</th>
                    {scores.map((s, i) => <td key={i}>{s ? read(s) : '—'}</td>)}</tr>)}
                </tbody>
              </table>
            </div>
            <div className="gemma-context">
              <span>{current.model} · 模型摘要 {current.digest}</span>
              <span>临时库模拟核验，本机真实推理。提示送达只说明进入请求。小样本回放不能代表整体收益，耗时含加载波动。</span>
            </div>
          </>}
      </>}
  </section>
}
