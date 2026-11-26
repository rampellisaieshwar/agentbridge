"""A tiny asyncio HTTP/1.1 server with the slice of the FastAPI API the bridge uses.

Why not FastAPI: it pulls in pydantic-core, which Homebrew would have to compile with Rust on
every install. The bridge only serves a few local endpoints, so the standard library is enough.

Supported: App.get/post(path) routes, Request.headers / query_params / body() / json() /
is_disconnected(), HTTPException(status), JSONResponse, PlainTextResponse, or a plain dict reply.
One request per connection (Connection: close).
"""
import asyncio
import json
import logging
from urllib.parse import parse_qsl, urlsplit

log = logging.getLogger("agentbridge.http")
MAX_HEADER = 64 * 1024
MAX_BODY = 16 * 1024 * 1024
REASONS = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
           413: "Payload Too Large", 500: "Internal Server Error"}


class HTTPException(Exception):
    def __init__(self, status_code, detail=None):
        super().__init__(status_code)
        self.status_code = status_code
        self.detail = detail or REASONS.get(status_code, "Error")


class JSONResponse:
    def __init__(self, content, status_code=200):
        self.body = json.dumps(content).encode()
        self.status_code = status_code
        self.media_type = "application/json"


class PlainTextResponse:
    def __init__(self, content, status_code=200):
        self.body = str(content).encode()
        self.status_code = status_code
        self.media_type = "text/plain; charset=utf-8"


class Request:
    def __init__(self, method, target, headers, body, reader):
        parts = urlsplit(target)
        self.method = method
        self.path = parts.path
        self.query_params = dict(parse_qsl(parts.query, keep_blank_values=True))
        self.headers = headers
        self._body = body
        # The client sends nothing after its body, so a read only returns when it hangs up.
        self._watch = asyncio.ensure_future(reader.read(1))

    async def body(self):
        return self._body

    async def json(self):
        return json.loads(self._body or b"null")

    async def is_disconnected(self):
        if not self._watch.done():
            return False
        return self._watch.cancelled() or self._watch.exception() is not None or self._watch.result() == b""

    def close(self):
        self._watch.cancel()


class App:
    def __init__(self):
        self.routes = {}

    def route(self, method, path):
        def register(handler):
            self.routes[(method, path)] = handler
            return handler
        return register

    def get(self, path):
        return self.route("GET", path)

    def post(self, path):
        return self.route("POST", path)

    async def handle(self, reader, writer):
        request = None
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            if len(head) > MAX_HEADER:
                raise HTTPException(400)
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = (lines[0].split(" ", 2) + ["", ""])[:3]
            headers = {}
            for line in lines[1:]:
                name, sep, value = line.partition(":")
                if sep:
                    headers[name.strip().lower()] = value.strip()
            length = int(headers.get("content-length") or 0)
            if length > MAX_BODY:
                raise HTTPException(413)
            body = await asyncio.wait_for(reader.readexactly(length), 30) if length else b""
            handler = self.routes.get((method, urlsplit(target).path))
            if handler is None:
                known = any(path == urlsplit(target).path for _, path in self.routes)
                raise HTTPException(405 if known else 404)
            request = Request(method, target, headers, body, reader)
            result = await handler(request)
            if isinstance(result, (JSONResponse, PlainTextResponse)):
                response = result
            else:
                response = JSONResponse(result if result is not None else {})
        except HTTPException as e:
            response = JSONResponse({"detail": e.detail}, e.status_code)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError,
                ConnectionError, ValueError):
            response = JSONResponse({"detail": "Bad Request"}, 400)
        except Exception:
            log.exception("request handler failed")
            response = JSONResponse({"detail": "Internal Server Error"}, 500)
        finally:
            if request:
                request.close()
        try:
            writer.write(f"HTTP/1.1 {response.status_code} {REASONS.get(response.status_code, 'OK')}\r\n"
                         f"Content-Type: {response.media_type}\r\nContent-Length: {len(response.body)}\r\n"
                         "Connection: close\r\n\r\n".encode() + response.body)
            await writer.drain()
        except ConnectionError:
            pass  # the client already left (e.g. a hook process that was killed)
        finally:
            writer.close()


async def serve(app, host, port):
    """Serve `app` until cancelled."""
    server = await asyncio.start_server(app.handle, host, port, limit=MAX_HEADER)
    async with server:
        await server.serve_forever()
