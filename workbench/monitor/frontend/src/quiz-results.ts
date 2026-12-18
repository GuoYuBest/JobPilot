import type { Dataset, JudgeGrade, Question, QuizRuns, Result, Run } from './quiz-api.ts'

const comparisonSize = 24

// 串行运行时组间会短暂无活动。只为近期未完成的对比继续读取，避免中断后无限轮询。
export function quizPollDelay({ active, error, runs, comparison_size }: QuizRuns, now = Date.now()) {
  if (active) return 1500
  const head = runs.find(run => run.comparison_id)
  if (error || !head) return 0
  const age = now - Date.parse(head.started) - head.elapsed_ms
  if (Math.abs(age) > 120000) return 0
  const completed = new Set(runs.filter(run => run.comparison_id === head.comparison_id)
    .map(run => [run.model, run.bank_id].join('/')))
  return completed.size < (comparison_size ?? comparisonSize) ? 3000 : 0
}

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

export function quizStats(rows: Pick<Result, 'category' | 'passed' | 'score'>[]) {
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

export function disagrees(row: Result, grade?: JudgeGrade) {
  return !!grade && row.passed !== (grade.score === 1)
}

// 按题等权。开放题要点覆盖率只供对照，不填补尚未完成的语义评审。
export function judgeStats(runs: Run[]) {
  let total = 0
  let open = 0
  let reviewed = 0
  let passed = 0
  let exactPoints = 0
  let openPoints = 0
  let differences = 0
  const first = runs.find(run => run.judge)?.judge
  let mismatch = false
  for (const run of runs) {
    const report = run.judge
    if (report && (report.model !== first?.model || report.version !== first.version)) mismatch = true
    const grades = new Map(report?.results.map(grade => [grade.id, grade]))
    total += run.results.length
    for (const row of run.results) {
      if (!row.keywords.length) {
        exactPoints += row.score
        continue
      }
      open++
      const grade = grades.get(row.id)
      if (!grade) continue
      reviewed++
      openPoints += grade.score
      if (grade.score === 1) passed++
      if (disagrees(row, grade)) differences++
    }
  }
  const complete = total > 0 && reviewed === open && !mismatch
  return {
    open, reviewed, mismatch,
    semantic: complete && open ? { average: openPoints * 100 / open, passed, differences } : null,
    combined: complete ? { average: (openPoints + exactPoints) * 100 / total, passed: passed + exactPoints, total } : null,
  }
}

// API 按完成时间倒序返回。本轮未跑完时不能拿旧实验补缺，也不能把重复记录算两遍。
export function latestComparison(banks: Dataset[], runs: Run[], retained?: QuizRuns['comparison_size']) {
  const head = runs.find(run => run.comparison_id)
  if (!head?.comparison_id) return null
  const tasks = banks.filter(bank => /^p[01]-/.test(bank.id))
  const batch = runs.filter(run => run.comparison_id === head.comparison_id)
  const models = [...new Set(batch.map(run => run.model).reverse())]
  const mismatch = tasks.length !== 8 || tasks.some(bank => !bank.questions.length)
    || models.length > 3 || batch.some(run => {
      const bank = tasks.find(item => item.id === run.bank_id)
      return !bank || !sameRubric(bank.questions, run.results) || run.revision !== head.revision
        || (run.prompt_version ?? 1) !== (head.prompt_version ?? 1) || run.sdk_version !== head.sdk_version
    })
  const rows = mismatch ? [] : models.map(model => {
    const records = tasks.flatMap(bank =>
      batch.find(run => run.model === model && run.bank_id === bank.id) ?? [])
    const answers = records.flatMap(run => run.results)
    const elapsed = records.reduce((sum, run) => sum + run.elapsed_ms, 0)
    return {
      model, records, elapsed, all: quizStats(answers), judging: judgeStats(records),
      exact: quizStats(answers.filter(row => !row.keywords.length)),
      open: quizStats(answers.filter(row => row.keywords.length > 0)),
    }
  })
  const completed = rows.reduce((sum, row) => sum + row.records.length, 0)
  const total = tasks.reduce((sum, bank) => sum + bank.questions.length, 0)
  const reports = rows.flatMap(row => row.records.flatMap(run => run.judge ?? []))
  const judgeMismatch = reports.some(report =>
    report.model !== reports[0].model || report.version !== reports[0].version)
  // 仅服务端已确认的逐行删除能缩小本轮规模，不能从残缺记录推断已完成。
  const expected = retained ?? comparisonSize
  return { head, id: head.comparison_id, mismatch, judgeMismatch, rows, completed, total, expected,
    complete: !mismatch && completed === expected && rows.length * tasks.length === expected }
}
