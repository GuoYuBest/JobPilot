import { ratio } from './evaluation'
import { evidenceRates, groups, outcomes, roles, stages, type Evidence, type EvidenceRow } from './gemma-evidence'

export function Breakdown({ rows }: { rows: EvidenceRow[] }) {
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

export function GemmaEvidence({ run }: { run: Evidence }) {
  const { rows } = run
  return <tbody className="gemma-evidence">
    <tr><th scope="rowgroup" colSpan={4}>专项指标 · 命中 / 计入题数</th></tr>
    {evidenceRates(rows).map(([label, hits, count]) => <tr key={label}>
      <th scope="row">{label}</th><td>—</td>
      <td>{count ? <div className="gemma-bar">
        <small>{hits} / {count} </small>
        <span aria-hidden="true"><i style={{ width: hits * 100 / count + '%' }} /></span>
        {ratio(hits, count)}
      </div> : '—'}</td><td>—</td>
    </tr>)}
  </tbody>
}
