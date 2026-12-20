import { ratio } from './evaluation'
import { evidenceRates, groups, outcomes, roles, stages, type Evidence, type EvidenceRow } from './gemma-evidence'
import { duration, formatCount } from './labels'

function Breakdown({ rows }: { rows: EvidenceRow[] }) {
  const missed = rows.filter(r => r.outcome !== 'passed')
  return <details>
    <summary>分组成绩与失分原因 · 未通过 {missed.length} 题</summary>
    <dl>
      {Object.entries(groups).map(([key, [title]]) => {
        const total = rows.filter(r => r.id.startsWith(key)).length
        const failures = missed.filter(r => r.id.startsWith(key))
        return <div key={key}>
          <dt>{key} · {title}　{total - failures.length} / {total}</dt>
          <dd>{failures.length ? failures.map(r => <span key={r.id}>
            <strong>{r.id}</strong> {roles[r.role]} · {r.outcome === 'model_error' && stages[r.stage] + ' · '}{outcomes[r.outcome]}
          </span>) : '全部通过'}</dd>
        </div>
      })}
    </dl>
    <p>每题只记首个未通过环节。整题通过率包含所有失败。主定义召回只统计有候选池的题，选对率与 F 组排除干扰只统计目标已入围的题。B/C 组在主定义选对后检查必要关联是否入围，入围后再核对指定角色的选择。</p>
    <p>关键行保留率只统计进入源码截取的题。E 组单独测给定候选的交接补选。分项分母不含未到达该环节的题。专项结果不代表 Codex 实际用量变化。</p>
  </details>
}

function EvidenceMetrics({ run }: { run: Evidence }) {
  const { rows } = run
  const total = (field: 'calls' | 'known_tokens' | 'usage_reports' | 'elapsed_ms') =>
    rows.reduce((sum, row) => sum + row[field], 0)
  const calls = total('calls'), reported = total('usage_reports')
  const costs = [
    ['每题平均耗时', duration(total('elapsed_ms') / rows.length)],
    ['模型调用 / 失败', calls + ' / ' + rows.filter(r => r.outcome === 'model_error').length],
    ['已知 Token / 缺报次数', (reported ? formatCount(total('known_tokens')) : '—') + ' / ' + (calls - reported)],
  ]
  return <tbody className="gemma-evidence">
    {evidenceRates(rows).map(([label, hits, count]) => <tr key={label}>
      <th scope="row">{label}</th><td>—</td>
      <td>{count ? <div className="gemma-bar">
        <small>{hits} / {count} </small>
        <span aria-hidden="true"><i style={{ width: hits * 100 / count + '%' }} /></span>
        {ratio(hits, count)}
      </div> : '—'}</td><td>—</td>
    </tr>)}
    {costs.map(([label, value]) => <tr key={label}>
      <th scope="row">{label}</th><td>—</td><td>{value}</td><td>—</td>
    </tr>)}
    <tr><td colSpan={4}>
      <div className="gemma-context">
        <span title={run.head}>版本 {run.head.slice(0, 8)} · {run.dirty ? '有未提交改动' : '无未提交改动'}</span>
        <span title={run.bank_sha256}>题库 {run.bank_sha256.slice(0, 10)}</span>
        <span title={run.snapshot}>快照 {run.snapshot.slice(0, 10)}</span>
      </div>
      <Breakdown key={run.id} rows={rows} />
    </td></tr>
  </tbody>
}

type EvidenceProps = { runs: Evidence[]; id: string; onSelect: (id: string) => void }

export function GemmaEvidence({ runs, id, onSelect }: EvidenceProps) {
  const run = runs.find(item => item.id === id)
  return <>
    <thead className="gemma-evidence-head"><tr>
      <th scope="col">选材专项 · 60 题
        {run && <small>{run.split === 'diagnostic' ? '本轮诊断 40 题 · 另留 20 题盲测' : '本轮盲测 20 题'}</small>}
      </th>
      <th scope="col">静态检索<small>专项未测</small></th>
      <th scope="col">
        <label htmlFor="gemma-evidence">Gemma 辅助</label>
        <select id="gemma-evidence" aria-label="选材专项历史轮次" title={id}
          value={id} disabled={!runs.length} onChange={event => onSelect(event.currentTarget.value)}>
          {!run && <option disabled value={id}>暂不可读 · {id.slice(-10)}</option>}
          {runs.map(row => <option key={row.id} value={row.id}>
            {row.split === 'diagnostic' ? '诊断' : '盲测'} · {new Date(row.timestamp).toLocaleString('zh-CN', { hour12: false })} · {row.id.slice(-10)}
          </option>)}
        </select>
        {run && <small>{run.model} · 命中 / 计入题数</small>}
      </th>
      <th scope="col">Codex 直连<small>专项未测</small></th>
    </tr></thead>
    {run ? <EvidenceMetrics run={run} /> : <tbody><tr><td colSpan={4} role="status">
      所选专项轮次暂不可读，请重新选择。
    </td></tr></tbody>}
  </>
}
