import { createParser } from 'eventsource-parser'

export interface SSECallbacks {
  onChunk: (content: string) => void
  onDone: (sessionId: number, messageId: number) => void
  onError: (detail: string) => void
  onAbort?: () => void
}

type Outcome = { kind: 'done'; sessionId: number; messageId: number }
  | { kind: 'error'; detail: string } | { kind: 'abort' }

export const DEFAULT_STREAM_TIMEOUT_MS = 180_000

/** One POST, one terminal callback. No retries of accepted model requests. */
export async function streamSSE(
  url: string, body: Record<string, unknown>, callbacks: SSECallbacks,
  options: { signal?: AbortSignal; timeoutMs?: number; token?: string } = {},
): Promise<void> {
  const controller = new AbortController()
  let outcome: Outcome | undefined
  let reader: ReadableStreamDefaultReader<Uint8Array> | undefined
  const settle = (next: Outcome) => { outcome ??= next }
  const abort = () => { settle({ kind: 'abort' }); controller.abort() }
  const timeoutMs = options.timeoutMs ?? DEFAULT_STREAM_TIMEOUT_MS
  const timer = setTimeout(() => {
    settle({ kind: 'error', detail: '回答超时，请稍后重试' })
    controller.abort()
  }, timeoutMs)
  options.signal?.addEventListener('abort', abort, { once: true })
  if (options.signal?.aborted) abort()

  try {
    if (outcome) return
    const response = await fetch(url, {
      method: 'POST', redirect: 'error', headers: {
        'Content-Type': 'application/json', Accept: 'text/event-stream',
        ...(options.token ? { Authorization: `Bearer ${options.token}` } : {}),
      }, body: JSON.stringify(body), signal: controller.signal,
    })
    if (!response.ok) {
      const error = await response.json().catch(() => null)
      settle({ kind: 'error', detail: typeof error?.detail === 'string' && error.detail.trim()
        ? error.detail : `HTTP ${response.status}` })
      return
    }
    if (response.headers.get('content-type')?.split(';')[0].trim().toLowerCase() !== 'text/event-stream') {
      settle({ kind: 'error', detail: '服务未返回有效的流式响应' })
      return
    }
    reader = response.body?.getReader()
    if (!reader) { settle({ kind: 'error', detail: '流式响应为空' }); return }
    const decoder = new TextDecoder('utf-8', { fatal: true })
    const parser = createParser({
      maxBufferSize: 1024 * 1024,
      onError(error) {
        if (error.type === 'max-buffer-size-exceeded') settle({ kind: 'error', detail: '流式响应超过大小限制' })
      },
      onEvent(event) {
        if (outcome) return
        let data
        try { data = JSON.parse(event.data) } catch {
          settle({ kind: 'error', detail: '流式响应格式错误' }); return
        }
        if (!data || typeof data !== 'object') {
          settle({ kind: 'error', detail: '流式响应格式错误' }); return
        }
        if (data.type === 'chunk') {
          if (typeof data.content !== 'string') settle({ kind: 'error', detail: '流式文本格式错误' })
          else callbacks.onChunk(data.content)
        } else if (data.type === 'done') {
          if (!Number.isSafeInteger(data.session_id) || data.session_id <= 0
            || !Number.isSafeInteger(data.message_id) || data.message_id <= 0) {
            settle({ kind: 'error', detail: '流式会话标识无效' })
          } else settle({ kind: 'done', sessionId: data.session_id, messageId: data.message_id })
        } else if (data.type === 'error') {
          const detail = data.detail ?? data.error
          settle({ kind: 'error', detail: typeof detail === 'string' ? detail : '回答失败，请稍后重试' })
        }
        // node_start/node_end and future non-terminal metadata are compatible.
      },
    })
    while (!outcome) {
      const { done, value } = await reader.read()
      if (done) {
        parser.feed(decoder.decode())
        settle({ kind: 'error', detail: '回答连接中断，未收到完成确认，请重试' })
        break
      }
      if (!outcome) parser.feed(decoder.decode(value, { stream: true }))
    }
  } catch {
    settle({ kind: 'error', detail: '回答连接异常，请检查网络后重试' })
  } finally {
    clearTimeout(timer)
    options.signal?.removeEventListener('abort', abort)
    controller.abort()
    if (reader) {
      try { await reader.cancel() } catch { /* Already aborted or closed. */ }
      reader.releaseLock()
    }
    // Settle before notifying; callbacks cannot cause a second terminal event.
    const final = outcome ?? { kind: 'error', detail: '回答连接异常，请重试' }
    if (final.kind === 'done') callbacks.onDone(final.sessionId, final.messageId)
    else if (final.kind === 'error') callbacks.onError(final.detail)
    else if (callbacks.onAbort) callbacks.onAbort()
    else callbacks.onError('已取消本次回答')
  }
}
