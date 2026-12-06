import assert from 'node:assert/strict'
import test from 'node:test'
import { readFile } from 'node:fs/promises'
import { Buffer } from 'node:buffer'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { createRequire } from 'node:module'
import { pathToFileURL, URL } from 'node:url'
import ts from 'typescript'

const { TextEncoder, ReadableStream, Response, AbortController, queueMicrotask } = globalThis

async function loadModule(path) {
  const source = await readFile(new URL(path, import.meta.url), 'utf8')
  let { outputText } = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.ESNext } })
  const parserUrl = pathToFileURL(createRequire(import.meta.url).resolve('eventsource-parser')).href
  outputText = outputText.replace(/from ['"]eventsource-parser['"]/g, `from ${JSON.stringify(parserUrl)}`)
  return import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`)
}
const { streamSSE } = await loadModule('../src/services/sse.ts')
const { RequestScope } = await loadModule('../src/services/requestScope.ts')
const { applyEmptySessionHistory } = await loadModule('../src/services/chatHistory.ts')
const encode = (text) => new TextEncoder().encode(text)
const frame = (data) => `data: ${JSON.stringify(data)}\n\n`
const done = frame({ type: 'done', session_id: 11, message_id: 22 })

function observer() {
  const calls = []
  return { calls, callbacks: {
    onChunk: (text) => calls.push(['chunk', text]),
    onDone: (...ids) => calls.push(['done', ...ids]),
    onError: (detail) => calls.push(['error', detail]),
    onAbort: () => calls.push(['abort']),
  } }
}

function reply(parts, { close = true, contentType = 'text/event-stream' } = {}) {
  let cancelled = false
  let source
  const body = new ReadableStream({
    start(controller) {
      source = controller
      for (const part of parts) controller.enqueue(typeof part === 'string' ? encode(part) : part)
      if (close) controller.close()
    },
    cancel() { cancelled = true },
  })
  return { response: new Response(body, { headers: { 'Content-Type': contentType } }), body,
    get cancelled() { return cancelled }, abort: () => source.error(new Error('aborted test body')) }
}

function useFetch(t, implementation) {
  const original = globalThis.fetch
  globalThis.fetch = implementation
  t.after(() => { globalThis.fetch = original })
}

test('SSE parses split UTF-8, CRLF, multiline data and metadata without retrying POST', async (t) => {
  const bytes = encode(': heartbeat\r\nretry: 20\r\n\r\n' + frame({ type: 'node_start', node_id: 'first' })
    + 'data: {"type":"chunk",\r\ndata: "content":"你好"}\r\n\r\n' + done)
  const chunks = [...bytes].map((value) => Uint8Array.of(value))
  const stream = reply(chunks)
  let requests = 0
  useFetch(t, async (_, options) => { requests++; assert.equal(options.method, 'POST'); return stream.response })
  const result = observer()
  await streamSSE('/stream', {}, result.callbacks)
  assert.deepEqual(result.calls, [['chunk', '你好'], ['done', 11, 22]])
  assert.equal(requests, 1)
  assert.equal(stream.body.locked, false)
})

test('first terminal event wins and reader is cancelled and unlocked', async (t) => {
  const stream = reply([done + frame({ type: 'error', detail: 'late' }) + frame({ type: 'chunk', content: 'late' })], { close: false })
  useFetch(t, async () => stream.response)
  const result = observer()
  await streamSSE('/stream', {}, result.callbacks)
  assert.deepEqual(result.calls, [['done', 11, 22]])
  assert.equal(stream.cancelled, true)
  assert.equal(stream.body.locked, false)
})

for (const [name, parts] of [
  ['empty EOF', []], ['truncated completion', [done.trimEnd()]],
  ['EOF after content', [frame({ type: 'chunk', content: 'partial' })]],
  ['invalid JSON', ['data: {invalid}\n\n']], ['invalid UTF8', [Uint8Array.of(255)]],
  ['invalid completion IDs', [frame({ type: 'done', session_id: '11', message_id: -1 })]],
  ['oversized incomplete frame', ['data: ' + 'x'.repeat(1024 * 1024 + 1)]],
]) {
  test(`${name} produces one error, never success`, async (t) => {
    const stream = reply(parts)
    useFetch(t, async () => stream.response)
    const result = observer()
    await streamSSE('/stream', {}, result.callbacks)
    assert.equal(result.calls.filter(([type]) => type === 'error').length, 1)
    assert.equal(result.calls.some(([type]) => type === 'done'), false)
    assert.equal(stream.body.locked, false)
  })
}

test('server error is terminal and keeps its actionable message', async (t) => {
  useFetch(t, async () => reply([frame({ type: 'error', detail: 'Session not found' }) + done]).response)
  const result = observer()
  await streamSSE('/stream', {}, result.callbacks)
  assert.deepEqual(result.calls, [['error', 'Session not found']])
})

for (const [detail, expected] of [['Session not found', 'Session not found'], [[{ msg: 'invalid' }], 'HTTP 404']]) {
  test('HTTP error detail is a safe string', async (t) => {
    useFetch(t, async () => new Response(JSON.stringify({ detail }), { status: 404 }))
    const result = observer()
    await streamSSE('/stream', {}, result.callbacks)
    assert.deepEqual(result.calls, [['error', expected]])
  })
}

for (const response of [
  () => new Response('<html>proxy</html>'),
  () => new Response(null, { headers: { 'Content-Type': 'text/event-stream' } }),
]) {
  test('invalid response body exits through error', async (t) => {
    useFetch(t, async () => response())
    const result = observer()
    await streamSSE('/stream', {}, result.callbacks)
    assert.equal(result.calls.length, 1)
    assert.equal(result.calls[0][0], 'error')
  })
}

test('already aborted request does not send a POST', async (t) => {
  const controller = new AbortController()
  controller.abort()
  useFetch(t, () => assert.fail('Must not fetch'))
  const result = observer()
  await streamSSE('/stream', {}, result.callbacks, { signal: controller.signal })
  assert.deepEqual(result.calls, [['abort']])
})

for (const phase of ['headers', 'body']) {
  test(`timeout covers ${phase}, is an error and closes the stream`, { timeout: 2000 }, async (t) => {
    const stream = reply([], { close: false })
    useFetch(t, (_, { signal }) => {
      if (phase === 'headers') return new Promise((_, reject) => signal.addEventListener('abort', () => reject(new Error('abort'))))
      signal.addEventListener('abort', stream.abort, { once: true })
      return Promise.resolve(stream.response)
    })
    const result = observer()
    await streamSSE('/stream', {}, result.callbacks, { timeoutMs: 10 })
    assert.equal(result.calls.length, 1)
    assert.equal(result.calls[0][0], 'error')
    assert.match(result.calls[0][1], /超时/)
    assert.equal(stream.body.locked, false)
  })
}

test('explicit cancellation during read only calls onAbort and removes listener', async (t) => {
  const stream = reply([], { close: false })
  const controller = new AbortController()
  let removed = 0
  const remove = controller.signal.removeEventListener.bind(controller.signal)
  controller.signal.removeEventListener = (...args) => { removed++; remove(...args) }
  useFetch(t, (_, { signal }) => {
    signal.addEventListener('abort', stream.abort, { once: true })
    queueMicrotask(() => controller.abort())
    return Promise.resolve(stream.response)
  })
  const result = observer()
  await streamSSE('/stream', {}, result.callbacks, { signal: controller.signal })
  assert.deepEqual(result.calls, [['abort']])
  assert.equal(removed, 1)
  assert.equal(stream.body.locked, false)
})

test('callback exception cannot issue a second terminal callback or retain reader lock', async (t) => {
  const stream = reply([done], { close: false })
  useFetch(t, async () => stream.response)
  const result = observer()
  result.callbacks.onDone = () => { throw new Error('consumer callback') }
  await assert.rejects(streamSSE('/stream', {}, result.callbacks), /consumer callback/)
  assert.deepEqual(result.calls, [])
  assert.equal(stream.body.locked, false)
  assert.equal(stream.cancelled, true)
})

test('new course/request invalidates old callbacks before abort, and late finish cannot clear new owner', () => {
  const scope = new RequestScope()
  let oldCleanup = 0
  const first = scope.start(() => oldCleanup++)
  first.signal.addEventListener('abort', () => assert.equal(first.isCurrent(), false))
  const second = scope.start()
  assert.equal(first.signal.aborted, true)
  assert.equal(oldCleanup, 1)
  first.finish()
  assert.equal(second.isCurrent(), true)
  scope.cancel()
  assert.equal(second.isCurrent(), false)
})

test('user abort retains request ownership until its terminal callback', () => {
  const scope = new RequestScope()
  const request = scope.start()
  scope.abort()
  assert.equal(request.signal.aborted, true)
  assert.equal(request.isCurrent(), true)
  request.finish()
  assert.equal(request.isCurrent(), false)
})

test('late old-course terminal cannot overwrite the new conversation', async (t) => {
  const scope = new RequestScope()
  const old = scope.start()
  const oldBody = reply([], { close: false })
  let ready
  const started = new Promise((resolve) => { ready = resolve })
  useFetch(t, (url, { signal }) => {
    if (url === '/old') {
      signal.addEventListener('abort', oldBody.abort, { once: true })
      ready()
      return Promise.resolve(oldBody.response)
    }
    return Promise.resolve(reply([done]).response)
  })
  const calls = []
  const callbacks = (owner, label) => ({
    onChunk: () => { if (owner.isCurrent()) calls.push([label, 'chunk']) },
    onDone: (...ids) => { if (owner.isCurrent()) { owner.finish(); calls.push([label, ...ids]) } },
    onError: () => { if (owner.isCurrent()) calls.push([label, 'error']) },
    onAbort: () => { if (owner.isCurrent()) calls.push([label, 'abort']) },
  })
  const oldRequest = streamSSE('/old', {}, callbacks(old, 'old'), { signal: old.signal })
  await started
  const current = scope.start()
  await streamSSE('/new', {}, callbacks(current, 'new'), { signal: current.signal })
  await oldRequest
  assert.deepEqual(calls, [['new', 11, 22]])
})

for (const complete of [false, true]) {
test(`actual loopback HTTP completion=${complete} has one terminal callback and never retries`, { timeout: 3000 }, async (t) => {
  let requests = 0
  const server = createServer((_, response) => {
    requests++
    response.writeHead(200, { 'Content-Type': 'text/event-stream', Connection: 'close' })
    response.end(frame({ type: 'chunk', content: 'TCP reply' }) + (complete ? done : ''))
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  t.after(() => new Promise((resolve) => server.close(resolve)))
  const result = observer()
  await streamSSE(`http://127.0.0.1:${server.address().port}/stream`, {}, result.callbacks)
  assert.equal(requests, 1)
  assert.deepEqual(result.calls[0], ['chunk', 'TCP reply'])
  assert.equal(result.calls[1][0], complete ? 'done' : 'error')
  assert.equal(result.calls.length, 2)
})
}

test('HTTP redirect cannot replay an accepted POST', { timeout: 3000 }, async (t) => {
  let redirected = 0
  const server = createServer((request, response) => {
    if (request.url === '/target') redirected++
    response.writeHead(request.url === '/target' ? 200 : 307, {
      Location: '/target', 'Content-Type': 'text/event-stream', Connection: 'close',
    })
    response.end(done)
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  t.after(() => new Promise((resolve) => server.close(resolve)))
  const result = observer()
  await streamSSE(`http://127.0.0.1:${server.address().port}/stream`, {}, result.callbacks)
  assert.equal(redirected, 0)
  assert.equal(result.calls.length, 1)
  assert.equal(result.calls[0][0], 'error')
})

test('late history cannot overwrite newly sent messages or a reset session', () => {
  const empty = { localId: 1, serverSessionId: 11, courseId: 1, messages: [] }
  const history = [{ id: 9, role: 'assistant', content: 'historical answer' }]
  assert.deepEqual(applyEmptySessionHistory(empty, 11, history).messages, history)
  const sending = { ...empty, messages: [{ id: 12, role: 'user', content: 'new question' }] }
  assert.equal(applyEmptySessionHistory(sending, 11, history), sending)
  const reset = { ...empty, serverSessionId: undefined }
  assert.equal(applyEmptySessionHistory(reset, 11, history), reset)
})
