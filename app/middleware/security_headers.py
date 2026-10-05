import re

from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Files people uploaded. Opened directly, an old SVG or a mislabelled file could run
# script on our origin; the sandbox policy stops that without affecting <img> embeds.
# All of /static gets it: uploads are also reachable through the generic /static
# mount, and the app itself is served from / and /assets, never from /static.
USER_CONTENT_PREFIX = "/static/"
_REPEATED_SLASHES = re.compile(r"/{2,}")
USER_CONTENT_CSP = b"default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; sandbox"


class SecurityHeadersMiddleware:
    """Adds X-Content-Type-Options: nosniff everywhere, and a sandbox CSP on uploads.

    Plain ASGI (not BaseHTTPMiddleware) so streaming and file responses pass through
    untouched.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # "/static//uploads/x" (or a decoded %2F) still reaches a file, so match the
        # path with repeated slashes collapsed
        path = _REPEATED_SLASHES.sub("/", scope.get("path", ""))
        user_content = path.startswith(USER_CONTENT_PREFIX) or path == "/static"

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() != b"x-content-type-options"
                ]
                headers.append((b"x-content-type-options", b"nosniff"))
                if user_content:
                    headers.append((b"content-security-policy", USER_CONTENT_CSP))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)
