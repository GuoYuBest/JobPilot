// 由 python -m workbench.monitor.backend.monitor_contracts 生成，请勿手改。
export type CodexModel = string
export const roleEfforts = ["low", "medium", "high"] as const
export type RoleEffort = typeof roleEfforts[number]
export const roleIds = ["pilot", "pilot_manager", "pilot_developer", "pilot_tester", "pilot_reviewer"] as const
export type RoleId = typeof roleIds[number]
export type RoleSettings = {
  effort: RoleEffort | null
  model: CodexModel | null
}
export type Capabilities = {
  model: string | null
  efforts: Array<RoleEffort>
}
export type AgentSettingsReply = {
  revision: number
  capabilities: Record<RoleId, Capabilities>
  roles: Record<RoleId, RoleSettings>
}
export type Selection = {
  role: RoleId
  revision: number
  effort: RoleEffort | null
  expected_model?: CodexModel | null
}
export const stages = ["plan", "manager", "review", "codex", "developer", "tester"] as const
export const states = ["unknown", "success", "failed", "blocked", "running"] as const
export type PilotStatus = {
  request_id: string
  stage: typeof stages[number]
  state: typeof states[number]
  label: string
  recovery: string | null
  automatic_repairs: number
  manual_repairs: number
  unclassified_repairs: number
}
