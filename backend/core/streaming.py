"""Resource ownership for ASGI streams, including send-side disconnects."""

from anyio import CancelScope
from starlette.responses import StreamingResponse


class ClosingStreamingResponse(StreamingResponse):
    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A send() failure occurs outside the generator; explicitly unwind it
            # before request-scoped database dependencies are released.
            close = getattr(self.body_iterator, "aclose", None)
            if close is not None:
                with CancelScope(shield=True):
                    await close()
