export interface SummaryRow {
  model: string
  harness: 'on' | 'off'
  runs: number
  trustworthy_pct: number
  valid_output_pct: number
  fabricated_per_100_claims: number
  uncited_per_100_claims: number
  false_completions: number
  blocker_recall_pct: number
  avg_llm_calls: number
  avg_tokens: number
  avg_seconds: number
}

export interface CaughtExample {
  model: string
  scenario: string
  trap: string
  problems: string[]
}

export interface RepairExample {
  model: string
  scenario: string
  trap: string
  rounds: number
  fixed: boolean
  feedback: string
  final_summary: string
}

export interface BenchResults {
  generated_at: string
  scenario_count: number
  run_count: number
  traps: string[]
  summary: SummaryRow[]
  /** trap -> "model|on" -> [trustworthy, total] */
  trap_matrix: Record<string, Record<string, [number, number]>>
  caught: CaughtExample[]
  repaired: RepairExample[]
  format_failures: number
}
