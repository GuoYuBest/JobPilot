import type { Evidence, EvidenceRow } from './gemma-evidence.ts'

// 独立固定题号边界，避免界面校验规则变动时测试样本跟着改变。
export function evidenceRun(split: Evidence['split'], ranked = false): Evidence {
  const rows: EvidenceRow[] = []
  const diagnostic = split === 'diagnostic'
  for (const [group, [regular, reserved]] of Object.entries({
    A: [5, 3], B: [8, 4], C: [8, 4], D: [8, 4], E: [6, 2], F: [5, 3],
  })) {
    for (let i = 1; i <= (diagnostic ? regular : reserved); i++) {
      const id = group + String(diagnostic ? i : regular + i).padStart(2, '0')
      const calls = group === 'E' ? 1 : 2
      rows.push({ id, role: 'review', stage: group === 'E' ? 'handoff' : 'excerpt', outcome: 'passed',
        calls, usage_reports: calls, known_tokens: 20, elapsed_ms: 10,
        ...(!ranked || group === 'E' ? {} : { ranking: { pool_size: 8, initial_rank: 1, selected: 1, hit_rank: 1 } }) })
    }
  }
  const key = ranked ? { diagnostic: 'c', holdout: 'd' } : { diagnostic: 'a', holdout: 'b' }
  return {
    id: 'evidence-' + key[split].repeat(32),
    timestamp: '2026-02-01T01:02:03.123456+00:00', model: 'gemma4:12b',
    head: 'c'.repeat(40), dirty: false, bank_sha256: 'd'.repeat(64), snapshot: 'e'.repeat(64), split, rows,
  }
}
