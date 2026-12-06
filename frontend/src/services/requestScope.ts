/** A new context invalidates old callbacks before cancelling their I/O. */
export class RequestScope {
  private current: { controller: AbortController; onCancel?: () => void } | null = null

  start(onCancel?: () => void) {
    this.cancel()
    const request = { controller: new AbortController(), onCancel }
    this.current = request
    return {
      signal: request.controller.signal,
      isCurrent: () => this.current === request,
      finish: () => { if (this.current === request) this.current = null },
    }
  }

  abort() { this.current?.controller.abort() }

  cancel() {
    const request = this.current
    this.current = null
    if (request) {
      try { request.onCancel?.() } finally { request.controller.abort() }
    }
  }
}
