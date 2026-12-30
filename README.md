# microhttp

An HTTP/1.1 server written from scratch on top of `socket`: the request line and
headers are parsed by hand, responses are serialized by hand, and each connection
is driven by its own thread. No `http.server`, no framework, no dependencies.

I wrote it to get the protocol out of the black box: what "keep-alive" actually
requires of the parser, why `Content-Length` framing matters when two requests
share a socket, how conditional requests and byte ranges save bandwidth, and
which status code belongs to each failure.

## What it does

- Hand-written request parsing: request line, case-insensitive headers, duplicate
  header folding, `Content-Length` bodies and `Transfer-Encoding: chunked`
- Response serialization with correct framing: `Content-Length`, `Date`, `Server`,
  `Connection: keep-alive|close`, and no body or length on `204`/`304`
- Keep-alive by default on HTTP/1.1 (and opt-in on 1.0), pipelined leftovers kept
  in the connection buffer
- `HEAD` returns the headers of the matching `GET` with no body
- Router with path params and an `int` converter: `/items/<item_id:int>`
- Static file serving with `Content-Type`, `ETag` revalidation (`304`),
  `Range` requests (`206` + `Content-Range`, `416` when unsatisfiable), directory
  indexes, and path-traversal protection
- `405` with an `Allow` header, `400` on malformed input, `413`/`431` on size
  limits, `505` on an unsupported version, `500` without killing the server
- Access-log hook and error hook

## Usage

```python
import microhttp

app = microhttp.App()

@app.route("GET", "/hello/<name>")
def hello(request, name):
    return microhttp.Response.json({"hello": name, "query": request.query})

@app.route("POST", "/echo")
def echo(request):
    return microhttp.Response(status=201, body=request.body)

app.static("/files", "public")

server = microhttp.Server(app, host="127.0.0.1", port=8000).start()
print(server.url)
```

```bash
python3 microhttp.py     # runs the demo app on http://127.0.0.1:8000
curl -s localhost:8000/hello/ada?x=1
curl -s -X POST --data-binary 'bytes' localhost:8000/echo
curl -sI localhost:8000/files/hello.txt
curl -s -r 0-4 localhost:8000/files/hello.txt   # 206 Partial Content
```

## Design notes

- **One connection, one thread.** `ThreadingTCPServer` with daemon threads and a
  socket timeout; a slow client cannot block others, and a handler exception is
  turned into a `500` rather than a dropped connection.
- **The parser owns framing.** `read_request` returns `(request, leftover)` so a
  pipelined request that arrived in the same TCP segment is not lost. It refuses
  to buffer past `MAX_HEADER_BYTES` (`431`) or `MAX_BODY_BYTES` (`413`) instead of
  growing without bound.
- **Serialization is a pure function.** `serialize(response, request, keep_alive)`
  is what the socket sees, which makes the header/body rules testable without a
  socket at all.
- **Static serving is deliberately paranoid.** The requested path is resolved with
  `os.path.abspath` and must stay inside the mounted root; anything else is `403`.
  ETags are content hashes, so revalidation is exact.
- **Errors are values.** Handlers raise `HTTPError(status, message)` or return a
  `Response`; the server renders both the same way.

## Tests

```bash
python3 -m pytest -q test_microhttp.py
# 38 passed
```

Every test drives a real socket against a real server bound to
`127.0.0.1:0`. The suite covers routing and converters, query parsing and
percent-decoding, request bodies (including chunked and oversized), keep-alive
with two requests on one socket, `Connection: close`, `HEAD`, `204`, malformed
requests, unsupported versions, oversized headers, static files with ETag/`304`,
byte ranges (`206`, suffix ranges, `416`), path traversal, method-not-allowed
with `Allow`, and the access log.

## Limitations

Deliberately out of scope: HTTP/2, TLS (put it behind a reverse proxy), gzip
content negotiation, chunked *responses*, `Expect: 100-continue`, caching beyond
ETag, and async I/O. The thread-per-connection model is fine for teaching and for
small services, not for high concurrency.
