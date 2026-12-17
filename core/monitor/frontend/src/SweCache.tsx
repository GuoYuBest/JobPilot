import { ratio } from './evaluation'
import { duration, formatCount } from './labels'
import { cacheRoles, cacheStats, type CacheCall } from './swe-cache'
import { type pairedCases, stageMeans } from './swe-report'

const names = { direct: '左侧 · ' + cacheRoles.direct, platform: '右侧 · JobPilot 工作台' }

function CacheRow({ title, calls, side }: {
  title: string; calls: CacheCall[]; side?: 'direct' | 'platform'
}) {
  const stats = cacheStats(calls)
  return <tr>
    <th scope="row" className={side}>{title}</th>
    <td>{formatCount(calls.length)}</td>
    <td>{duration(stats.firstMs)}</td>
    <td>{ratio(stats.hit, stats.first)}</td>
    <td>{ratio(stats.laterHit, stats.later)}</td>
    <td>{ratio(stats.cached, stats.input)}</td>
    <td>{formatCount(stats.input - stats.cached)}</td>
    <td>{formatCount(stats.written)}</td>
    <td>{formatCount(stats.prompt)}</td>
    <td>{formatCount(stats.prefix)}</td>
    <td>{formatCount(stats.repeated)}</td>
  </tr>
}

export function SweCache({ paired }: { paired: ReturnType<typeof pairedCases> }) {
  const measured = paired.filter(item => item.direct.cache_calls?.length && item.platform.cache_calls?.length)
  if (!measured.length) {
    const { overall } = stageMeans(paired)
    if (!overall.direct || !overall.platform) return null
    return <section className="swe-stages" aria-label="缓存分析">
      <div className="row">
        <h2>输入缓存命中率</h2>
        <b className="direct">{names.direct} {ratio(overall.direct.cached, overall.direct.input)}</b>
        <b className="platform">{names.platform} {ratio(overall.platform.cached, overall.platform.input)}</b>
        <span className="swe-notes">按上表输入 Token 统计。本轮缺少双侧调用明细，无法拆分角色和首次响应。</span>
      </div>
    </section>
  }
  const direct = measured.flatMap(item => item.direct.cache_calls ?? [])
  const platform = measured.flatMap(item => item.platform.cache_calls ?? [])
  const groups = new Map<CacheCall['role'], CacheCall[]>()
  for (const call of platform) {
    const calls = groups.get(call.role)
    if (calls) calls.push(call)
    else groups.set(call.role, [call])
  }
  return <section className="swe-stages" aria-label="缓存分析">
    <div className="row">
      <h2>缓存分析</h2>
      <span className="counter">双侧调用明细齐全 {measured.length} / {paired.length} 道已判题</span>
    </div>
    <div className="swe-scroll">
      <table aria-label="直连、工作台及工作台各角色的输入缓存统计">
        <colgroup span={3} /><colgroup span={3} /><colgroup span={2} /><colgroup span={3} />
        <thead>
          <tr>
            <th scope="col" rowSpan={2}>调用方</th>
            <th scope="col" rowSpan={2}>调用次数</th>
            <th scope="col" rowSpan={2}>平均首响耗时</th>
            <th scope="colgroup" colSpan={3}>输入缓存命中率</th>
            <th scope="colgroup" colSpan={2}>累计 Token</th>
            <th scope="colgroup" colSpan={3}>每次调用平均字符数</th>
          </tr>
          <tr>{['首次响应', '后续响应', '全程', '未缓存输入', '缓存写入', '提示词', '公共前缀', '重复行']
            .map(label => <th key={label} scope="col">{label}</th>)}</tr>
        </thead>
        <tbody>
          <CacheRow title={names.direct} calls={direct} side="direct" />
          <CacheRow title={names.platform} calls={platform} side="platform" />
          {[...groups].map(([role, calls]) =>
            <CacheRow key={role} title={'右侧 · ' + cacheRoles[role]} calls={calls} />)}
        </tbody>
      </table>
    </div>
    <div className="swe-notes">
      前两行分别汇总左右两侧，工作台调用另按角色列出。每次调用的首次响应单列，耗时计至首次用量更新。命中率按输入 Token 加权，写入量不另加到总量。缺测或无输入时显示「—」。
      <br />提示词仅含宿主可见文本。公共前缀取与同题同侧此前调用相同的最长开头，重复行统计此前出现过的完整非空行。两者可能重叠，均不能直接换算成缓存命中量。
    </div>
  </section>
}
