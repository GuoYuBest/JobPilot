import { roles } from './labels.ts'
import { isObject } from './workflow.ts'

export const cacheRoles = {
  direct: 'Codex 直连', intent: '意图识别', project_manager: roles.project_manager,
  backend_developer: roles.backend_developer, frontend_developer: roles.frontend_developer,
  test_engineer: roles.test_engineer, code_reviewer: roles.code_reviewer, unknown: '角色未知',
}

export type CacheCall = {
  role: keyof typeof cacheRoles
  responses: number; first_elapsed_ms: number
  first_input_tokens: number; first_cached_input_tokens: number
  input_tokens: number; cached_input_tokens: number; cache_write_input_tokens: number | null
  prompt_chars: number | null; prefix_chars: number | null; repeated_chars: number | null
}

export const count = (value: unknown): value is number =>
  typeof value === 'number' && Number.isSafeInteger(value) && value >= 0

type Usage = Pick<CacheCall, 'responses' | 'input_tokens' | 'cached_input_tokens'> & { elapsed_ms: number }

export function validCacheCalls(raw: unknown, stages: Usage[] | null | undefined, side: 'direct' | 'platform') {
  if (raw == null) return true
  if (!stages || !Array.isArray(raw) || !raw.length || raw.length > 64) return false
  let ms = 0, responses = 0, input = 0, cached = 0, longest = 0
  for (const call of raw) {
    if (!isObject(call) || Object.keys(call).length !== 11
      || typeof call.role !== 'string' || !Object.hasOwn(cacheRoles, call.role)
      || (call.role === 'direct') !== (side === 'direct')) return false
    const { first_input_tokens: first, first_cached_input_tokens: hit, input_tokens: total,
      cached_input_tokens: read, cache_write_input_tokens: written, prompt_chars: chars,
      prefix_chars: prefix, repeated_chars: repeated } = call
    if (!count(call.first_elapsed_ms) || !count(call.responses) || !call.responses
      || !count(total) || !count(read) || !count(first) || !count(hit)
      || hit > first || hit > read || read - hit > total - first
      || (call.responses === 1 && (first !== total || hit !== read))
      || (written !== null && (!count(written) || written > total))) return false
    if ((chars === null) !== (raw[0].prompt_chars === null)) return false
    if (chars === null) {
      if (prefix !== null || repeated !== null) return false
    } else {
      if (!count(chars) || !count(prefix) || !count(repeated) || prefix > chars || prefix > longest
        || repeated > chars || (!longest && repeated > 0)) return false
      longest = Math.max(longest, chars)
    }
    ms += call.first_elapsed_ms
    responses += call.responses
    input += total
    cached += read
  }
  const sum = (key: keyof Usage) => stages.reduce((n, stage) => n + stage[key], 0)
  return ms <= sum('elapsed_ms') && responses === sum('responses')
    && input === sum('input_tokens') && cached === sum('cached_input_tokens')
}

export function cacheStats(calls: CacheCall[]) {
  const sum = (key: 'input_tokens' | 'cached_input_tokens' | 'first_input_tokens'
    | 'first_cached_input_tokens' | 'first_elapsed_ms') => calls.reduce((n, call) => n + call[key], 0)
  const complete = (key: 'cache_write_input_tokens' | 'prefix_chars' | 'repeated_chars' | 'prompt_chars') =>
    calls.reduce<number | undefined>((n, call) =>
      n === undefined || call[key] === null ? undefined : n + call[key], 0)
  const meanChars = (key: 'prefix_chars' | 'repeated_chars' | 'prompt_chars') => {
    const total = complete(key)
    return total === undefined ? undefined : Math.round(total / calls.length)
  }
  const input = sum('input_tokens'), cached = sum('cached_input_tokens')
  const first = sum('first_input_tokens'), hit = sum('first_cached_input_tokens')
  return {
    input, cached, first, hit, later: input - first, laterHit: cached - hit,
    firstMs: sum('first_elapsed_ms') / calls.length, written: complete('cache_write_input_tokens'),
    prompt: meanChars('prompt_chars'), prefix: meanChars('prefix_chars'), repeated: meanChars('repeated_chars'),
  }
}
