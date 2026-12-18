// 编译器来自宿主。目标项目只有 stdin 中的虚拟源码，禁止解析宿主文件系统或执行目标代码。
import { readFileSync } from 'node:fs'
import { posix } from 'node:path'
import ts from '../../core/monitor/frontend/node_modules/typescript/lib/typescript.js'

type Http = { method: string; path: string }
type Definition = { name: string; kind: string; start: number; end: number }

function createProgram(files: Map<string, ts.SourceFile>): ts.Program {
  const options: ts.CompilerOptions = {
    target: ts.ScriptTarget.Latest, jsx: ts.JsxEmit.Preserve, module: ts.ModuleKind.ESNext,
    moduleResolution: ts.ModuleResolutionKind.Bundler, allowImportingTsExtensions: true,
    moduleDetection: ts.ModuleDetectionKind.Force, noEmit: true, noLib: true, types: [],
  }
  const host: ts.CompilerHost = {
    getSourceFile: name => files.get(name),
    getDefaultLibFileName: () => '',
    getCurrentDirectory: () => '/',
    getCanonicalFileName: name => name,
    useCaseSensitiveFileNames: () => true,
    getNewLine: () => '\n',
    fileExists: name => files.has(name),
    readFile: name => files.get(name)?.text,
    writeFile: () => { throw Error() },
    resolveTypeReferenceDirectiveReferences: names =>
      names.map(() => ({ resolvedTypeReferenceDirective: undefined })),
    resolveModuleNameLiterals: (names, owner) => names.map(({ text }) => {
      if (!/^\.{1,2}\//.test(text)) return { resolvedModule: undefined }
      const path = posix.join(posix.dirname(owner), text).replace(/\.jsx?$/, '')
      const resolvedFileName = [path, path + '.ts', path + '.tsx', path + '/index.ts',
        path + '/index.tsx'].find(candidate => files.has(candidate))
      return { resolvedModule: resolvedFileName ? {
        resolvedFileName,
        extension: resolvedFileName.endsWith('.tsx') ? ts.Extension.Tsx : ts.Extension.Ts,
      } : undefined }
    }),
  }
  return ts.createProgram([...files.keys()], options, host)
}

function definition(node: ts.Node, line: number): [string, string] | undefined {
  if (ts.isExpressionStatement(node) && ts.isCallExpression(node.expression)) {
    const callee = node.expression.expression
    const base = ts.isPropertyAccessExpression(callee) ? callee.expression : callee
    if (ts.isIdentifier(base) && /^(test|it)$/.test(base.text)) return ['test_L' + line, 'test']
    if (ts.isSourceFile(node.parent)) return ['module_L' + line, 'module']
  }
  if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name)) {
    const init = node.initializer
    if (init && (ts.isArrowFunction(init) || ts.isFunctionExpression(init))) {
      return [node.name.text, 'function']
    }
    if (ts.isSourceFile(node.parent.parent.parent)) return [node.name.text, 'variable']
  }
  if (ts.isFunctionDeclaration(node)) return [node.name?.text ?? 'default', 'function']
  if (ts.isClassDeclaration(node)) return [node.name?.text ?? 'default', 'class']
  if (ts.isInterfaceDeclaration(node)) return [node.name.text, 'interface']
  if (ts.isTypeAliasDeclaration(node)) return [node.name.text, 'type']
  if (ts.isEnumDeclaration(node)) return [node.name.text, 'enum']
  if ((ts.isMethodDeclaration(node) || ts.isMethodSignature(node) ||
    (ts.isPropertyDeclaration(node) && node.initializer && ts.isArrowFunction(node.initializer))) &&
    ts.isIdentifier(node.name)) return [node.name.text, 'method']
  return undefined
}

function route(expr: ts.Expression): string {
  if (ts.isStringLiteralLike(expr)) return expr.text
  if (ts.isTemplateExpression(expr)) {
    return expr.head.text + expr.templateSpans.map(s => '{}' + s.literal.text).join('')
  }
  if (ts.isBinaryExpression(expr) && expr.operatorToken.kind === ts.SyntaxKind.PlusToken) {
    return route(expr.left) + route(expr.right)
  }
  return '{}'
}

function fetchMethod(options: ts.Expression | undefined, checker: ts.TypeChecker, depth = 0): string {
  if (!options) return 'GET'
  if (depth > 4) return '?'
  if (ts.isAsExpression(options)) return fetchMethod(options.expression, checker, depth + 1)
  if (ts.isIdentifier(options)) {
    const decl = checker.getSymbolAtLocation(options)?.valueDeclaration
    if (decl && ts.isVariableDeclaration(decl) && decl.initializer &&
      ts.isVariableDeclarationList(decl.parent) && (decl.parent.flags & ts.NodeFlags.Const)) {
      return fetchMethod(decl.initializer, checker, depth + 1)
    }
  }
  if (!ts.isObjectLiteralExpression(options)) return '?'
  let method = 'GET'
  for (const property of options.properties) {
    if (ts.isSpreadAssignment(property)) {
      const spread = fetchMethod(property.expression, checker, depth + 1)
      if (spread !== 'GET' || method !== 'GET') method = '?'
    } else if (property.name && ts.isComputedPropertyName(property.name)) {
      method = '?'
    } else if (property.name && (ts.isIdentifier(property.name) ||
      ts.isStringLiteral(property.name)) && property.name.text === 'method') {
      method = ts.isPropertyAssignment(property) && ts.isStringLiteralLike(property.initializer)
        ? property.initializer.text.toUpperCase() : '?'
    }
  }
  return /^(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)$/.test(method) ? method : '?'
}

function endpoint(node: ts.CallExpression | ts.NewExpression, target: string | undefined,
  checker: ts.TypeChecker): Http | undefined {
  const args = node.arguments
  if (!args?.length) return
  const callee = node.expression
  let method: string
  if (target && /(?:^|\/)json-request\.ts:request$/.test(target)) {
    method = args.length < 4 || (ts.isIdentifier(args[3]) && args[3].text === 'undefined')
      ? 'GET' : 'POST'
  } else if (ts.isIdentifier(callee) && !checker.getSymbolAtLocation(callee)?.declarations) {
    if (callee.text === 'fetch') method = fetchMethod(args[1], checker)
    else if (callee.text === 'EventSource' && ts.isNewExpression(node)) method = 'GET'
    else return
  } else return
  const path = route(args[0]).split(/[?#]/, 1)[0]
  if (path.length <= 180 && /^\/api(?:\/(?:[A-Za-z0-9_-]+|\{\}))+\/?$/.test(path)) {
    return { method, path }
  }
}

function index(sources: Record<string, string>) {
  const files = new Map<string, ts.SourceFile>()
  for (const [path, source] of Object.entries(sources)) {
    if (!/\.tsx?$/.test(path) || path !== posix.normalize(path) || posix.isAbsolute(path) ||
      path.startsWith('../') || typeof source !== 'string') throw Error()
    files.set('/' + path, ts.createSourceFile('/' + path, source, ts.ScriptTarget.Latest, true))
  }
  const program = createProgram(files)
  const checker = program.getTypeChecker()
  const errors: string[] = []
  const duplicates = new Set<string>()
  const unique = new Set<string>()
  const definitions = new Map<ts.Node, Definition>()
  const omitted = new Set<ts.Node>()
  for (const [file, source] of files) {
    const path = file.slice(1)
    if (program.getSyntacticDiagnostics(source).length) {
      errors.push(path)
      continue
    }
    const lineAt = (offset: number) => source.getLineAndCharacterOfPosition(offset).line + 1
    function visit(node: ts.Node, prefix: string): void {
      const start = lineAt(node.getStart(source))
      const item = definition(node, start)
      if (item) {
        if (!/^[a-zA-Z_$][\w$]*$/.test(item[0])) {
          omitted.add(node)
          return
        }
        const name = prefix + item[0]
        if (unique.has(name)) duplicates.add(name)
        unique.add(name)
        definitions.set(node, { name, kind: item[1], start, end: lineAt(node.end - 1) })
        prefix = name + '.'
      }
      ts.forEachChild(node, child => visit(child, prefix))
    }
    visit(source, path + ':')
  }
  // 父容器重复时，其成员的归属同样不确定。按声明先于成员的遍历顺序传播。
  for (const { name } of definitions.values()) {
    const dot = name.lastIndexOf('.')
    if (dot > name.indexOf(':') && duplicates.has(name.slice(0, dot))) duplicates.add(name)
  }

  // 只信任解析到已收集声明的绑定。局部遮蔽、同名重载、外部模块均不按文本猜测。
  function resolve(node: ts.Node): string | undefined {
    if (ts.isPropertyAccessExpression(node)) return resolve(node.name)
    if (ts.isParenthesizedExpression(node) || ts.isNonNullExpression(node)) {
      return resolve(node.expression)
    }
    let symbol = ts.isShorthandPropertyAssignment(node.parent)
      ? checker.getShorthandAssignmentValueSymbol(node.parent) : checker.getSymbolAtLocation(node)
    if (!symbol) return
    if (symbol.flags & ts.SymbolFlags.Alias) symbol = checker.getAliasedSymbol(symbol)
    const decls = symbol.declarations
    if (decls?.length === 1) return definitions.get(decls[0])?.name
  }

  const symbols = []
  for (const [node, info] of definitions) {
    if (duplicates.has(info.name)) continue
    const refs = new Set<string>()
    const calls = new Set<string>()
    const http: Http[] = []
    function visit(child: ts.Node): void {
      if (definitions.has(child) || omitted.has(child)) return
      const call = ts.isCallExpression(child) || ts.isNewExpression(child)
      const jsx = ts.isJsxOpeningElement(child) || ts.isJsxSelfClosingElement(child)
      const target = call ? resolve(child.expression) : jsx ? resolve(child.tagName)
        : ts.isIdentifier(child) ? resolve(child) : undefined
      if (target && target !== info.name && !duplicates.has(target)) {
        refs.add(target)
        if (call || jsx) calls.add(target)
      }
      if (call) {
        const request = endpoint(child, target, checker)
        if (request) http.push(request)
      }
      ts.forEachChild(child, visit)
    }
    ts.forEachChild(node, visit)
    symbols.push({ ...info, refs: [...refs], calls: [...calls], http })
  }
  return { symbols, duplicates: [...duplicates], errors }
}

try {
  const result = JSON.stringify(index(JSON.parse(readFileSync(0, 'utf8'))))
  if (Buffer.byteLength(result, 'utf8') > 8 * 1024 * 1024) throw Error()
  process.stdout.write(result)
} catch {
  // 不输出输入、异常消息、栈或诊断原文。宿主将缺口交给当前角色核实。
  process.exitCode = 1
}
