import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { clearMonitorPreference, readMonitorPreference, writeMonitorPreference } from './monitor-storage.ts'

function mockStorage(t: TestContext, value: Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>) {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value })
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'localStorage', original)
    else Reflect.deleteProperty(globalThis, 'localStorage')
  })
}

test('监测偏好可往返和删除，损坏记录不影响其他键', t => {
  const values = new Map([['malformed', '{'], ['separate', '"keep"']])
  mockStorage(t, {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value),
    removeItem: (key: string) => values.delete(key),
  })
  assert.equal(readMonitorPreference('malformed'), null)
  writeMonitorPreference('layout', { left: 263 })
  assert.deepEqual(readMonitorPreference('layout'), { left: 263 })
  clearMonitorPreference('layout')
  assert.equal(readMonitorPreference('layout'), null)
  assert.equal(readMonitorPreference('separate'), 'keep')
})

test('浏览器禁止存储时监测偏好读取回退且写入、复位不会抛错', t => {
  const blocked = () => { throw new DOMException('Storage unavailable', 'SecurityError') }
  mockStorage(t, { getItem: blocked, setItem: blocked, removeItem: blocked })
  assert.equal(readMonitorPreference('layout'), null)
  assert.doesNotThrow(() => writeMonitorPreference('layout', {}))
  assert.doesNotThrow(() => clearMonitorPreference('layout'))
})
