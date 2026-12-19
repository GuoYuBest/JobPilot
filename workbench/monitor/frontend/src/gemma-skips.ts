import { formatCount } from './labels.ts'
import { count } from './swe-cache.ts'
import { isObject } from './workflow.ts'

const stages = { file: '点名定位', index: '全库预检', search: '搜索筛选' }
const reasons = {
  file_unavailable: '快照或候选不可用',
  file_exact: '精确符号', file_route: '指定路由', file_few: '候选不足',
  file_reuse: '已判断或复用', file_changed: '快照变化', file_limit: '已用定位额度',
  index_scope: '范围受限', index_unavailable: '快照或索引不可用', index_reuse: '复用快照',
  index_changed: '快照变化', index_limit: '已用定位额度', index_exact: '精确符号',
  index_route: '指定路由', index_few: '候选不足', index_ambiguous: '候选有歧义',
  index_static: '保留静态结果', search_role: '角色不参与', search_limit: '已用筛选额度',
  search_mode: '符号、配对或自动展开', search_failed: '工具未成功', search_empty: '结果为空',
  search_gap: '截断、缺口或待补读', search_format: '格式或内容不合规',
  search_short: '搜索段不足 2,400 字符', search_files: '文件数不在 2–8 个范围内',
  search_scope: '范围或清单受限', search_all: '要求列全', search_private: '含脱敏内容',
  search_batch: '同批前序已中止',
}

type Reason = keyof typeof reasons
export type SkipCounts = Partial<Record<Reason, number>>

export function validSkips(value: unknown): value is SkipCounts {
  if (!isObject(value)) return false
  let total = 0
  for (const [key, n] of Object.entries(value)) {
    if (!Object.hasOwn(reasons, key) || !count(n) || n === 0) return false
    total += n
  }
  return count(total)
}

export function skipGroups(skips: SkipCounts) {
  const keys = Object.keys(reasons) as Reason[]
  return Object.entries(stages).flatMap(([prefix, stage]) => {
    const items = keys.filter(key => key.startsWith(prefix + '_') && skips[key])
      .map(key => reasons[key] + ' ' + formatCount(skips[key]) + ' 次')
    return items.length ? [{ stage, text: items.join('，') }] : []
  })
}
