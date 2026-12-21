// 仅由沙箱内的 frontend_build.py 启动。Windows 的 stdin/stdout 专供 esbuild 协议。
import assert from 'node:assert/strict'
import childProcess from 'node:child_process'
import { createHash } from 'node:crypto'
import { EventEmitter } from 'node:events'
import { createReadStream, createWriteStream } from 'node:fs'
import { createRequire } from 'node:module'
import { resolve } from 'node:path'
import * as esbuild from 'esbuild'

async function connectService(): Promise<void> {
  const binary = resolve('node_modules/@esbuild/win32-x64/esbuild.exe')
  assert.equal(process.arch, 'x64')
  assert.equal(createRequire(import.meta.url).resolve('@esbuild/win32-x64/esbuild.exe'), binary)
  const original = childProcess.spawn
  let connected = false
  // 仅在 initialize 期间接入 Python 已启动的同版本服务，进程存活与回收归 Python 管理。
  function connect(command: string, args: string[], options: unknown) {
    assert.equal(connected, false)
    assert.equal(command, binary)
    assert.deepEqual(args, ['--service=0.27.7', '--ping'])
    assert.deepEqual(options, {
      windowsHide: true, stdio: ['pipe', 'pipe', 'inherit'], cwd: process.cwd(),
    })
    connected = true
    return Object.assign(new EventEmitter(), {
      stdin: createWriteStream('', { fd: 1 }),
      stdout: createReadStream('', { fd: 0 }),
      ref() {}, unref() {}, kill() {},
    })
  }
  try {
    Object.assign(childProcess, { spawn: connect })
    await esbuild.initialize({})
    assert.ok(connected)
  } finally {
    childProcess.spawn = original
  }
}

async function buildReport(): Promise<string> {
  assert.equal(esbuild.version, '0.27.7')
  const windows = process.platform === 'win32'
  if (windows) await connectService()
  const { build, version } = await import('vite')
  assert.equal(version, '7.3.5')
  const bundle = await build({
    configFile: false,
    envFile: false,
    css: { postcss: { plugins: [] } },
    resolve: { preserveSymlinks: windows },
    logLevel: 'silent',
    build: { write: false },
  })
  assert.ok('output' in bundle)
  const { output } = bundle
  const html = output.find(file => file.fileName === 'index.html')
  assert.ok(html?.type === 'asset')
  const index = Buffer.from(html.source).toString()
  assert.ok(output.some(file =>
    file.type === 'chunk' && file.isEntry && file.fileName.endsWith('.js') &&
    index.includes(`src="/${file.fileName}"`),
  ))

  const digest = createHash('sha256')
  let size = 0
  const names = new Set<string>()
  output.sort((a, b) => Buffer.compare(Buffer.from(a.fileName), Buffer.from(b.fileName)))
  for (const file of output) {
    assert.ok(file.fileName && !file.fileName.includes('\0') && !names.has(file.fileName))
    names.add(file.fileName)
    const data = Buffer.from(file.type === 'chunk' ? file.code : file.source)
    assert.ok(data.length > 0)
    digest.update(file.fileName).update('\0').update(createHash('sha256').update(data).digest())
    size += data.length
  }
  return `Vite OK: ${output.length} assets, ${size} bytes, sha256=${digest.digest('hex')}`
}

try {
  const report = await buildReport()
  process.stderr.write(report)
} catch {
  process.exitCode = 1
} finally {
  await esbuild.stop()
}
