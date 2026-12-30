import { isObject } from './workflow.ts'

export const count = (value: unknown): value is number =>
  typeof value === 'number' && Number.isSafeInteger(value) && value >= 0

export function validText(value: unknown, max: number): value is string {
  return typeof value === 'string' && !!value.trim() && [...value].length <= max
}

export async function request<T>(
  path: string, validate: (data: unknown, status: number) => data is T, signal: AbortSignal, body?: unknown,
  unavailable = body === undefined ? '读取失败，请检查本机服务。' : '操作结果未知，请刷新核对后再操作。',
  rejected?: (status: number) => Error,
  accept?: string,
): Promise<T> {
  const write = body !== undefined
  let response: Response
  let data: unknown
  try {
    response = await fetch(path, {
      signal, mode: 'same-origin', cache: 'no-store', redirect: 'error', method: write ? 'POST' : 'GET',
      ...write && { body: JSON.stringify(body) },
      ...((write || accept) && {
        headers: { ...write && { 'Content-Type': 'application/json' }, ...accept && { Accept: accept } },
      }),
    })
    if (response.ok || !rejected) data = await response.json()
  } catch {
    throw new Error(unavailable)
  }
  if (!response.ok) {
    if (rejected) throw rejected(response.status)
    if (isObject(data) && validText(data.detail, 256)) throw new Error(data.detail)
    throw new Error(unavailable)
  }
  if (!validate(data, response.status)) throw new Error(unavailable)
  return data
}
