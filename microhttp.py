"""microhttp - a small HTTP/1.1 server built directly on sockets.

Nothing here uses `http.server`: the request line and headers are parsed by hand,
responses are serialized by hand, and connections are driven by a thread per
socket. The point is to make the protocol visible: keep-alive, Content-Length
framing, conditional requests (ETag), byte ranges, and the error codes that go
with each.

Public surface:

    app = App()
    @app.route("GET", "/hello/<name>")
    def hello(req, name): return Response.text(f"hi {name}")

    app.static("/files", "public")
    server = Server(app, host="127.0.0.1", port=0)
    server.start()          # background thread
    server.port             # the bound port
    server.stop()
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import socket
import socketserver
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

SERVER_NAME = "microhttp/1.0"
MAX_HEADER_BYTES = 16 * 1024
MAX_BODY_BYTES = 1 * 1024 * 1024
SOCKET_TIMEOUT = 10.0

REASONS = {
    200: "OK",
    201: "Created",
    204: "No Content",
    206: "Partial Content",
    301: "Moved Permanently",
    304: "Not Modified",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    408: "Request Timeout",
    413: "Payload Too Large",
    416: "Range Not Satisfiable",
    431: "Request Header Fields Too Large",
    500: "Internal Server Error",
    505: "HTTP Version Not Supported",
}


class HTTPError(Exception):
    """Raised inside a handler to return a specific status code."""

    def __init__(self, status: int, message: str = ""):
        self.status = status
        self.message = message
        super().__init__(message or REASONS.get(status, "error"))


@dataclass
class Request:
    method: str
    target: str
    version: str
    headers: Dict[str, str]
    body: bytes = b""
    path: str = "/"
    query: Dict[str, List[str]] = field(default_factory=dict)
    params: Dict[str, str] = field(default_factory=dict)
    remote: Tuple[str, int] = ("", 0)

    def header(self, name: str, default: Optional[str] = None) -> Optional[str]:
        return self.headers.get(name.lower(), default)

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8") or "null")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPError(400, f"invalid JSON body: {exc}") from exc

    @property
    def wants_keep_alive(self) -> bool:
        connection = (self.header("connection") or "").lower()
        if self.version == "HTTP/1.0":
            return connection == "keep-alive"
        return connection != "close"


@dataclass
class Response:
    status: int = 200
    body: bytes = b""
    headers: List[Tuple[str, str]] = field(default_factory=list)

    @classmethod
    def text(cls, text: str, status: int = 200, content_type: str = "text/plain; charset=utf-8") -> "Response":
        return cls(status=status, body=text.encode("utf-8"), headers=[("Content-Type", content_type)])

    @classmethod
    def json(cls, payload: Any, status: int = 200) -> "Response":
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        return cls(status=status, body=body, headers=[("Content-Type", "application/json")])

    @classmethod
    def html(cls, text: str, status: int = 200) -> "Response":
        return cls(status=status, body=text.encode("utf-8"), headers=[("Content-Type", "text/html; charset=utf-8")])

    def set_header(self, name: str, value: str) -> "Response":
        self.headers = [(k, v) for k, v in self.headers if k.lower() != name.lower()]
        self.headers.append((name, value))
        return self

    def get_header(self, name: str) -> Optional[str]:
        for key, value in self.headers:
            if key.lower() == name.lower():
                return value
        return None


# --------------------------------------------------------------------------
# Request parsing
# --------------------------------------------------------------------------

REQUEST_LINE_RE = re.compile(r"^([A-Z]+) (\S+) (HTTP/\d\.\d)$")


class BadRequest(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        super().__init__(message)


def read_request(sock: socket.socket, buffer: bytes = b"", remote: Tuple[str, int] = ("", 0)) -> Tuple[Optional[Request], bytes]:
    """Read one request from ``sock``.

    Returns ``(request, leftover)`` where leftover holds bytes of the next
    pipelined request. Returns ``(None, b"")`` when the peer closed cleanly.
    """
    data = buffer
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            if not data.strip():
                return None, b""
            raise BadRequest(400, "connection closed mid-request")
        data += chunk
        if len(data) > MAX_HEADER_BYTES:
            raise BadRequest(431, "request headers too large")

    head, rest = data.split(b"\r\n\r\n", 1)
    try:
        text = head.decode("iso-8859-1")
    except UnicodeDecodeError as exc:  # pragma: no cover - iso-8859-1 decodes anything
        raise BadRequest(400, f"undecodable headers: {exc}") from exc

    lines = text.split("\r\n")
    match = REQUEST_LINE_RE.match(lines[0].strip())
    if not match:
        raise BadRequest(400, "malformed request line")
    method, target, version = match.groups()
    if version not in {"HTTP/1.1", "HTTP/1.0"}:
        raise BadRequest(505, f"unsupported version {version}")

    headers: Dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            continue
        if ":" not in line:
            raise BadRequest(400, f"malformed header line: {line!r}")
        name, value = line.split(":", 1)
        name = name.strip().lower()
        if not name or " " in name:
            raise BadRequest(400, f"malformed header name: {name!r}")
        value = value.strip()
        if name in headers:
            headers[name] = f"{headers[name]}, {value}"
        else:
            headers[name] = value

    if headers.get("transfer-encoding", "").lower() == "chunked":
        body, rest = _read_chunked(sock, rest)
    else:
        try:
            length = int(headers.get("content-length", "0"))
        except ValueError as exc:
            raise BadRequest(400, "invalid Content-Length") from exc
        if length < 0:
            raise BadRequest(400, "negative Content-Length")
        if length > MAX_BODY_BYTES:
            raise BadRequest(413, "request body too large")
        body = rest
        while len(body) < length:
            chunk = sock.recv(min(65536, length - len(body)))
            if not chunk:
                raise BadRequest(400, "connection closed mid-body")
            body += chunk
        rest = body[length:]
        body = body[:length]

    parts = urlsplit(target)
    request = Request(
        method=method,
        target=target,
        version=version,
        headers=headers,
        body=body,
        path=unquote(parts.path or "/"),
        query=parse_qs(parts.query, keep_blank_values=True),
        remote=remote,
    )
    return request, rest


def _read_chunked(sock: socket.socket, buffer: bytes) -> Tuple[bytes, bytes]:
    data = buffer
    out = bytearray()

    def need() -> None:
        nonlocal data
        chunk = sock.recv(4096)
        if not chunk:
            raise BadRequest(400, "connection closed mid-chunk")
        data += chunk

    while True:
        while b"\r\n" not in data:
            need()
        line, data = data.split(b"\r\n", 1)
        try:
            size = int(line.split(b";")[0], 16)
        except ValueError as exc:
            raise BadRequest(400, "invalid chunk size") from exc
        if size == 0:
            while b"\r\n" not in data:
                need()
            _, data = data.split(b"\r\n", 1)
            return bytes(out), data
        while len(data) < size + 2:
            need()
        out.extend(data[:size])
        data = data[size + 2:]
        if len(out) > MAX_BODY_BYTES:
            raise BadRequest(413, "request body too large")


# --------------------------------------------------------------------------
# Response serialization
# --------------------------------------------------------------------------

def serialize(response: Response, request: Optional[Request], keep_alive: bool, head_only: bool = False) -> bytes:
    status = response.status
    reason = REASONS.get(status, "Unknown")
    lines = [f"HTTP/1.1 {status} {reason}"]
    has_length = response.get_header("Content-Length") is not None
    has_type = response.get_header("Content-Type") is not None
    body = response.body or b""
    if status not in {204, 304} and not has_length:
        lines.append(f"Content-Length: {len(body)}")
    if status not in {204, 304} and not has_type and body:
        lines.append("Content-Type: text/plain; charset=utf-8")
    lines.append(f"Server: {SERVER_NAME}")
    if request is not None:
        lines.append(f"Date: {_http_date()}")
    lines.append(f"Connection: {'keep-alive' if keep_alive else 'close'}")
    for name, value in response.headers:
        lines.append(f"{name}: {value}")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("iso-8859-1")
    if head_only or status in {204, 304}:
        return head
    return head + body


def _http_date() -> str:
    from email.utils import formatdate

    return formatdate(usegmt=True)


# --------------------------------------------------------------------------
# Routing
# --------------------------------------------------------------------------

Handler = Callable[..., Response]


class Route:
    def __init__(self, method: str, pattern: str, handler: Handler):
        self.method = method.upper()
        self.pattern = pattern
        self.handler = handler
        regex = ["^"]
        for part in re.split(r"(<[^>]+>)", pattern):
            if not part:
                continue
            if part.startswith("<") and part.endswith(">"):
                name = part[1:-1]
                converter = ".*"
                if ":" in name:
                    name, kind = name.split(":", 1)
                    if kind == "int":
                        converter = r"\d+"
                    elif kind != "str":
                        raise ValueError(f"unknown path converter {kind!r}")
                regex.append(f"(?P<{name}>{converter})")
            else:
                regex.append(re.escape(part))
        regex.append("$")
        self.regex = re.compile("".join(regex))

    def match(self, path: str) -> Optional[Dict[str, str]]:
        found = self.regex.match(path)
        return found.groupdict() if found else None


class App:
    def __init__(self) -> None:
        self.routes: List[Route] = []
        self.static_mounts: List[Tuple[str, str]] = []
        self.access_log: Optional[Callable[[str], None]] = None
        self.error_hook: Optional[Callable[[Exception], None]] = None

    def route(self, method: str, pattern: str, handler: Optional[Handler] = None):
        def register(func: Handler) -> Handler:
            self.routes.append(Route(method, pattern, func))
            return func

        return register(handler) if handler else register

    def static(self, prefix: str, directory: str) -> None:
        self.static_mounts.append((prefix.rstrip("/"), os.path.abspath(directory)))

    def dispatch(self, request: Request) -> Response:
        for route in self.routes:
            params = route.match(request.path)
            if params is None:
                continue
            if route.method != request.method and not (route.method == "GET" and request.method == "HEAD"):
                raise HTTPError(405, f"{request.method} not allowed on {request.path}")
            request.params = params
            result = route.handler(request, **params)
            if isinstance(result, Response):
                return result
            if isinstance(result, (dict, list)):
                return Response.json(result)
            if isinstance(result, str):
                return Response.text(result)
            if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], int):
                return Response(status=result[0], body=str(result[1]).encode("utf-8"))
            raise HTTPError(500, "handler returned an unsupported value")

        for prefix, directory in self.static_mounts:
            if request.path == prefix or request.path.startswith(prefix + "/"):
                relative = request.path[len(prefix):].lstrip("/") or "index.html"
                return serve_static(directory, relative, request)

        raise HTTPError(404, f"no route for {request.path}")


def serve_static(root: str, relative: str, request: Request) -> Response:
    if request.method not in {"GET", "HEAD"}:
        raise HTTPError(405, "static files are read-only")
    candidate = os.path.abspath(os.path.join(root, relative))
    if not (candidate == root or candidate.startswith(root + os.sep)):
        raise HTTPError(403, "path escapes the static root")
    if os.path.isdir(candidate):
        candidate = os.path.join(candidate, "index.html")
    if not os.path.isfile(candidate):
        raise HTTPError(404, f"{relative} not found")

    with open(candidate, "rb") as handle:
        body = handle.read()
    etag = '"' + hashlib.sha1(body).hexdigest() + '"'
    content_type = mimetypes.guess_type(candidate)[0] or "application/octet-stream"
    headers = [("Content-Type", content_type), ("ETag", etag), ("Accept-Ranges", "bytes")]

    if request.header("if-none-match") == etag:
        return Response(status=304, headers=headers)

    range_header = request.header("range")
    if range_header:
        start, end = _parse_range(range_header, len(body))
        if start is None:
            return Response(
                status=416,
                headers=[("Content-Range", f"bytes */{len(body)}"), ("Content-Type", content_type)],
            )
        partial = body[start: end + 1]
        headers.append(("Content-Range", f"bytes {start}-{end}/{len(body)}"))
        headers.append(("Content-Length", str(len(partial))))
        return Response(status=206, body=partial, headers=headers)

    return Response(status=200, body=body, headers=headers)


def _parse_range(header: str, size: int) -> Tuple[Optional[int], int]:
    match = re.match(r"^bytes=(\d*)-(\d*)$", header.strip())
    if not match:
        return None, 0
    start_text, end_text = match.groups()
    if start_text == "" and end_text == "":
        return None, 0
    if start_text == "":
        length = int(end_text)
        if length <= 0 or size == 0:
            return None, 0
        return max(0, size - length), size - 1
    start = int(start_text)
    end = int(end_text) if end_text else size - 1
    if start >= size or start > end:
        return None, 0
    return start, min(end, size - 1)


# --------------------------------------------------------------------------
# Server
# --------------------------------------------------------------------------

class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:  # pragma: no cover - exercised through Server tests
        app: App = self.server.app  # type: ignore[attr-defined]
        sock: socket.socket = self.request
        sock.settimeout(SOCKET_TIMEOUT)
        buffer = b""
        remote = self.client_address
        while True:
            try:
                request, buffer = read_request(sock, buffer, remote)
            except BadRequest as exc:
                response = Response.text(exc.message, status=exc.status)
                sock.sendall(serialize(response, None, keep_alive=False))
                return
            except socket.timeout:
                return
            if request is None:
                return
            try:
                response = app.dispatch(request)
            except HTTPError as exc:
                response = Response.text(exc.message or REASONS.get(exc.status, "error"), status=exc.status)
                if exc.status == 405:
                    response.set_header("Allow", ", ".join(sorted({r.method for r in app.routes})))
            except Exception as exc:  # noqa: BLE001 - a handler bug must not kill the server
                if app.error_hook:
                    app.error_hook(exc)
                response = Response.text("internal server error", status=500)

            keep_alive = request.wants_keep_alive
            payload = serialize(response, request, keep_alive, head_only=request.method == "HEAD")
            try:
                sock.sendall(payload)
            except OSError:
                return
            if app.access_log:
                app.access_log(f"{remote[0]} {request.method} {request.target} {response.status}")
            if not keep_alive:
                return


class _ThreadingServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class Server:
    def __init__(self, app: App, host: str = "127.0.0.1", port: int = 8000):
        self.app = app
        self._server = _ThreadingServer((host, port), _Handler)
        self._server.app = app  # type: ignore[attr-defined]
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    @property
    def host(self) -> str:
        return self._server.server_address[0]

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> "Server":
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread:
            self._thread.join(timeout=5)


def serve(app: App, host: str = "127.0.0.1", port: int = 8000) -> None:  # pragma: no cover
    server = Server(app, host, port).start()
    print(f"serving on {server.url}")
    try:
        while True:
            threading.Event().wait(1)
    except KeyboardInterrupt:
        server.stop()


if __name__ == "__main__":  # pragma: no cover
    demo = App()

    @demo.route("GET", "/hello/<name>")
    def hello(request: Request, name: str) -> Response:
        return Response.json({"hello": name, "query": request.query})

    @demo.route("POST", "/echo")
    def echo(request: Request) -> Response:
        return Response(status=201, body=request.body)

    serve(demo)
