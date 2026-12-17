import type { Question, Result, Run } from './quiz-api.ts'

// 题库总版本也会随其他题库的修改变化。用每次保存的题目快照判断是否可比。
export function sameRubric(questions: Question[], results: Result[]): boolean {
  if (questions.length !== results.length) return false
  const byId = new Map(results.map(row => [row.id, row]))
  return questions.every(item => {
    const row = byId.get(item.id)
    return row && item.question === row.question && item.category === row.category
      && item.answer === row.answer && item.keywords.length === row.keywords.length
      && item.keywords.every((keyword, i) => keyword === row.keywords[i])
  })
}

export function quizTrend(runs: Run[], current: Run) {
  return runs.filter(run => run.bank_id === current.bank_id && run.model === current.model
    && (run.prompt_version ?? 1) === (current.prompt_version ?? 1)
    && sameRubric(current.results, run.results))
    .sort((a, b) => Date.parse(a.started) - Date.parse(b.started))
    .map(run => ({
      id: run.id, started: run.started, total: run.results.length,
      passed: run.results.filter(row => row.passed).length,
    }))
}

export function quizStats(rows: Result[]) {
  const categories = new Map<string, { category: string; passed: number; total: number }>()
  let passed = 0
  let zero = 0
  let points = 0
  for (const row of rows) {
    const group = categories.get(row.category) ?? { category: row.category, passed: 0, total: 0 }
    group.total++
    if (row.passed) {
      group.passed++
      passed++
    } else if (row.score === 0) {
      zero++
    }
    points += row.score
    categories.set(row.category, group)
  }
  return {
    total: rows.length, passed, failed: rows.length - passed, zero, partial: rows.length - passed - zero,
    average: rows.length ? 100 * points / rows.length : null,
    groups: [...categories.values()].sort((a, b) => a.passed / a.total - b.passed / b.total),
  }
}
