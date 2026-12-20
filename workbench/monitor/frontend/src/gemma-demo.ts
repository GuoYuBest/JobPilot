import type { AssistGroup, Fraction } from './gemma-assist.ts'

// 仅供页面演示。每轮依次列出 A–F 的虚构通过数，不生成归档编号或读取实测结果。
const passes = {
  static: [[11, 18, 15, 12, 17, 10], [14, 16, 18, 14, 16, 11]],
  gemma: [[16, 19, 20, 14, 19, 11], [19, 21, 22, 12, 23, 12]],
  codex: [[17, 23, 20, 16, 21, 13], [20, 24, 21, 18, 22, 14]],
}

function fraction(hits: number, total: number): Fraction {
  return { hits, total }
}

function retrieval(hits: number, targets: number, extra: number) {
  const selected = hits + extra
  return {
    precision: fraction(hits, selected), recall: fraction(hits, targets),
    f1: fraction(2 * hits, selected + targets),
  }
}

function ranked(hits: number, targets: number, extra: number) {
  return {
    ...retrieval(hits, targets, extra),
    initial5: fraction(hits - 2, targets), final5: fraction(hits, targets),
  }
}

export function demoGroups(method: keyof typeof passes, round: number): AssistGroup[] {
  if (round !== 1 && round !== 2) throw new RangeError('模拟检索日志仅有两轮')
  const [a, b, c, d, e, f] = passes[method][round - 1]
  const extra = { static: 6, gemma: 4, codex: 5 }[method]
  const ms = { static: 61, gemma: 840, codex: 1832 }[method]
  const tokens = { static: 0, gemma: 539, codex: 1175 }[method]
  function group(key: AssistGroup['key'], cases: number, passed: number, exact: number,
    metrics: AssistGroup['metrics']): AssistGroup {
    const calls = method === 'static' ? 0 : cases
    const scale = round === 1 ? 1 : 0.9
    return {
      key, cases, passed, calls, failures: 0, usage_reports: calls,
      elapsed_ms: Math.round(cases * ms * scale), known_tokens: Math.round(calls * tokens * scale),
      metrics: { exact: fraction(exact, cases), ...metrics },
      ...metrics.final5 && { mrr: (metrics.final5.hits - 1) / metrics.final5.total },
    }
  }
  const empty = Math.floor(f / 4)
  // E 组按规划、开发、测试、审查轮流分配通过项，分组之和与整卷保持一致。
  const role = (offset: number) => fraction(Math.floor((e + offset) / 4), offset >= 2 ? 7 : 6)
  return [
    group('A', 30, a, a, { ...ranked(a + 1, 26, extra + 2), empty: fraction(Math.floor(a / 5), 4) }),
    group('B', 30, b, b + 3, {
      ...ranked(b + 5, 33, extra), ambiguous: fraction(b >= 21 ? 2 : 1, 2), lines: fraction(b - 9, b - 6),
    }),
    group('C', 30, c, c, {
      ...retrieval(c + 11, 43, extra), filtered: fraction(c + 6, 30),
      retained: fraction(c + 13, 43), chars: fraction(c * 2100, 120000),
    }),
    group('D', 26, d, d + 3, {
      ...ranked(d + 5, 26, extra), primary: fraction(d + 3, 26), entered: fraction(d - 2, d - 2),
      related: fraction(d - 3, d - 2), lines: fraction(d - 4, d - 3),
      caller: fraction(4, 6), test: fraction(5, 6),
    }),
    group('E', 26, e, e + 2, {
      ...ranked(e + 3, 26, Math.min(extra, 2 * (24 - e))), primary: fraction(e + 2, 26), entered: fraction(e + 2, e + 2),
      related: fraction(e + 1, e + 2), lines: fraction(e, e + 1),
      planning: role(3), development: role(2), testing: role(1), review: role(0),
    }),
    group('F', 18, f, f, { supplement: fraction(f - empty, 14), empty: fraction(empty, 4) }),
  ]
}
