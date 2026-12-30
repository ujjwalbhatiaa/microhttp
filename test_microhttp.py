"""Tests for microhttp. Run with: python -m pytest -q test_microhttp.py

Every test drives a real socket against a real server on 127.0.0.1:0, so the
parser, framing and socket handling are all exercised end to end.
"""

import http.client
import json
import os
import socket
import tempfile
import unittest

import microhttp


def build_app(static_dir):
    app = microhttp.App()

    @app.route("GET", "/hello/<name>")
    def hello(request, name):
        return microhttp.Response.json({"hello": name, "query": request.query})

    @app.route("GET", "/items/<item_id:int>")
    def item(request, item_id):
        return {"id": item_id, "type": type(item_id).__name__}

    @app.route("POST", "/echo")
    def echo(request):
        return microhttp.Response(status=201, body=request.body, headers=[("Content-Type", "application/octet-stream")])

    @app.route("POST", "/json")
    def read_json(request):
        return {"got": request.json()}

    @app.route("GET", "/boom")
    def boom(request):
        raise RuntimeError("kaboom")

    @app.route("GET", "/teapot")
    def teapot(request):
        raise microhttp.HTTPError(400, "no tea here")

    @app.route("GET", "/empty")
    def empty(request):
        return microhttp.Response(status=204)

    @app.route("GET", "/text")
    def text(request):
        return "plain string"

    app.static("/files", static_dir)
    return app


class ServerTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp()
        with open(os.path.join(cls.tmpdir, "hello.txt"), "w", encoding="utf-8") as handle:
            handle.write("hello static world")
        with open(os.path.join(cls.tmpdir, "page.html"), "w", encoding="utf-8") as handle:
            handle.write("<h1>hi</h1>")
        os.mkdir(os.path.join(cls.tmpdir, "sub"))
        with open(os.path.join(cls.tmpdir, "sub", "index.html"), "w", encoding="utf-8") as handle:
            handle.write("sub index")
        cls.logs = []
        cls.app = build_app(cls.tmpdir)
        cls.app.access_log = cls.logs.append
        cls.server = microhttp.Server(cls.app, port=0).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    # -- helpers -----------------------------------------------------------
    def conn(self, timeout=5):
        return http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=timeout)

    def request(self, method, path, body=None, headers=None):
        conn = self.conn()
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        payload = response.read()
        status, response_headers = response.status, dict((k.lower(), v) for k, v in response.getheaders())
        conn.close()
        return status, response_headers, payload

    def raw(self, data: bytes, read_bytes: int = 65536) -> bytes:
        sock = socket.create_connection(("127.0.0.1", self.server.port), timeout=5)
        try:
            sock.sendall(data)
            chunks = []
            while True:
                chunk = sock.recv(read_bytes)
                if not chunk:
                    break
                chunks.append(chunk)
                if sum(len(c) for c in chunks) >= read_bytes:
                    break
            return b"".join(chunks)
        finally:
            sock.close()


class RoutingTests(ServerTestCase):
    def test_get_with_path_param(self):
        status, headers, body = self.request("GET", "/hello/ada")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(json.loads(body)["hello"], "ada")

    def test_query_string_is_parsed(self):
        _, _, body = self.request("GET", "/hello/ada?x=1&x=2&y=z")
        self.assertEqual(json.loads(body)["query"], {"x": ["1", "2"], "y": ["z"]})

    def test_percent_decoding_of_path(self):
        _, _, body = self.request("GET", "/hello/ada%20lovelace")
        self.assertEqual(json.loads(body)["hello"], "ada lovelace")

    def test_int_converter(self):
        status, _, body = self.request("GET", "/items/42")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"id": "42", "type": "str"})

    def test_int_converter_rejects_non_digits(self):
        status, _, _ = self.request("GET", "/items/abc")
        self.assertEqual(status, 404)

    def test_unknown_path_is_404(self):
        status, headers, body = self.request("GET", "/nope")
        self.assertEqual(status, 404)
        self.assertIn(b"no route", body)

    def test_wrong_method_is_405_with_allow(self):
        status, headers, _ = self.request("DELETE", "/hello/ada")
        self.assertEqual(status, 405)
        self.assertIn("GET", headers["allow"])

    def test_handler_string_return(self):
        status, headers, body = self.request("GET", "/text")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"plain string")
        self.assertTrue(headers["content-type"].startswith("text/plain"))

    def test_http_error_from_handler(self):
        status, _, body = self.request("GET", "/teapot")
        self.assertEqual(status, 400)
        self.assertEqual(body, b"no tea here")

    def test_unhandled_exception_is_500(self):
        status, _, body = self.request("GET", "/boom")
        self.assertEqual(status, 500)
        self.assertEqual(body, b"internal server error")


class BodyTests(ServerTestCase):
    def test_post_echo(self):
        status, headers, body = self.request("POST", "/echo", body=b"payload")
        self.assertEqual(status, 201)
        self.assertEqual(body, b"payload")
        self.assertEqual(headers["content-length"], "7")

    def test_post_json(self):
        status, _, body = self.request("POST", "/json", body=b'{"a": [1, 2]}', headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["got"], {"a": [1, 2]})

    def test_invalid_json_is_400(self):
        status, _, _ = self.request("POST", "/json", body=b"{oops")
        self.assertEqual(status, 400)

    def test_chunked_request_body(self):
        raw = (
            b"POST /echo HTTP/1.1\r\nHost: x\r\nConnection: close\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"
        )
        data = self.raw(raw)
        self.assertIn(b"201", data.split(b"\r\n")[0])
        self.assertIn(b"hello world", data)

    def test_oversized_body_is_413(self):
        raw = b"POST /echo HTTP/1.1\r\nHost: x\r\nConnection: close\r\nContent-Length: 2000000\r\n\r\n"
        data = self.raw(raw)
        self.assertIn(b"413", data.split(b"\r\n")[0])


class ProtocolTests(ServerTestCase):
    def test_keep_alive_two_requests_one_socket(self):
        conn = self.conn()
        conn.request("GET", "/hello/one")
        first = conn.getresponse()
        first.read()
        conn.request("GET", "/hello/two")
        second = conn.getresponse()
        payload = second.read()
        conn.close()
        self.assertEqual(first.status, 200)
        self.assertEqual(second.status, 200)
        self.assertEqual(json.loads(payload)["hello"], "two")

    def test_connection_close_is_honoured(self):
        data = self.raw(b"GET /hello/bye HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        self.assertIn(b"Connection: close", data)

    def test_head_has_headers_but_no_body(self):
        data = self.raw(b"HEAD /text HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        head, _, body = data.partition(b"\r\n\r\n")
        self.assertIn(b"200", head.split(b"\r\n")[0])
        self.assertIn(b"Content-Length: 12", head)
        self.assertEqual(body, b"")

    def test_204_has_no_content_length(self):
        status, headers, body = self.request("GET", "/empty")
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")
        self.assertNotIn("content-length", headers)

    def test_malformed_request_line_is_400(self):
        data = self.raw(b"NOTHTTP\r\n\r\n")
        self.assertIn(b"400", data.split(b"\r\n")[0])

    def test_unsupported_version_is_505(self):
        data = self.raw(b"GET /text HTTP/2.0\r\nHost: x\r\n\r\n")
        self.assertIn(b"505", data.split(b"\r\n")[0])

    def test_oversized_headers_is_431(self):
        big = b"X-Big: " + b"a" * 20000 + b"\r\n"
        data = self.raw(b"GET /text HTTP/1.1\r\nHost: x\r\n" + big + b"\r\n")
        self.assertIn(b"431", data.split(b"\r\n")[0])

    def test_server_header_present(self):
        _, headers, _ = self.request("GET", "/text")
        self.assertEqual(headers["server"], microhttp.SERVER_NAME)


class StaticFileTests(ServerTestCase):
    def test_serves_file_with_content_type(self):
        status, headers, body = self.request("GET", "/files/hello.txt")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"hello static world")
        self.assertTrue(headers["content-type"].startswith("text/plain"))
        self.assertIn("etag", headers)
        self.assertEqual(headers["accept-ranges"], "bytes")

    def test_html_content_type(self):
        _, headers, _ = self.request("GET", "/files/page.html")
        self.assertTrue(headers["content-type"].startswith("text/html"))

    def test_directory_serves_index(self):
        status, _, body = self.request("GET", "/files/sub")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"sub index")

    def test_etag_revalidation_is_304(self):
        _, headers, _ = self.request("GET", "/files/hello.txt")
        status, _, body = self.request("GET", "/files/hello.txt", headers={"If-None-Match": headers["etag"]})
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")

    def test_range_request_is_206(self):
        status, headers, body = self.request("GET", "/files/hello.txt", headers={"Range": "bytes=0-4"})
        self.assertEqual(status, 206)
        self.assertEqual(body, b"hello")
        self.assertEqual(headers["content-range"], "bytes 0-4/18")
        self.assertEqual(headers["content-length"], "5")

    def test_suffix_range(self):
        status, _, body = self.request("GET", "/files/hello.txt", headers={"Range": "bytes=-5"})
        self.assertEqual(status, 206)
        self.assertEqual(body, b"world")

    def test_unsatisfiable_range_is_416(self):
        status, headers, _ = self.request("GET", "/files/hello.txt", headers={"Range": "bytes=500-600"})
        self.assertEqual(status, 416)
        self.assertEqual(headers["content-range"], "bytes */18")

    def test_path_traversal_is_blocked(self):
        status, _, _ = self.request("GET", "/files/../microhttp.py")
        self.assertIn(status, (403, 404))

    def test_missing_file_is_404(self):
        status, _, _ = self.request("GET", "/files/ghost.txt")
        self.assertEqual(status, 404)

    def test_static_rejects_post(self):
        status, _, _ = self.request("POST", "/files/hello.txt", body=b"x")
        self.assertEqual(status, 405)


class UnitTests(unittest.TestCase):
    def test_parse_range_variants(self):
        self.assertEqual(microhttp._parse_range("bytes=0-3", 10), (0, 3))
        self.assertEqual(microhttp._parse_range("bytes=4-", 10), (4, 9))
        self.assertEqual(microhttp._parse_range("bytes=-3", 10), (7, 9))
        self.assertEqual(microhttp._parse_range("bytes=9-2", 10), (None, 0))
        self.assertEqual(microhttp._parse_range("bytes=0-99", 10), (0, 9))
        self.assertEqual(microhttp._parse_range("items=0-1", 10), (None, 0))

    def test_route_matching(self):
        route = microhttp.Route("GET", "/a/<x>/b/<y:int>", lambda *a, **k: None)
        self.assertEqual(route.match("/a/one/b/22"), {"x": "one", "y": "22"})
        self.assertIsNone(route.match("/a/one/b/two"))
        self.assertIsNone(route.match("/a/one/b/22/extra"))

    def test_serialize_keep_alive_header(self):
        payload = microhttp.serialize(microhttp.Response.text("hi"), None, keep_alive=True)
        head, _, body = payload.partition(b"\r\n\r\n")
        self.assertIn(b"Connection: keep-alive", head)
        self.assertIn(b"Content-Length: 2", head)
        self.assertEqual(body, b"hi")

    def test_request_wants_keep_alive_defaults(self):
        request = microhttp.Request("GET", "/", "HTTP/1.1", {})
        self.assertTrue(request.wants_keep_alive)
        legacy = microhttp.Request("GET", "/", "HTTP/1.0", {})
        self.assertFalse(legacy.wants_keep_alive)
        legacy_close = microhttp.Request("GET", "/", "HTTP/1.0", {"connection": "keep-alive"})
        self.assertTrue(legacy_close.wants_keep_alive)

    def test_access_log_records_requests(self):
        server = microhttp.Server(build_app(tempfile.mkdtemp()), port=0).start()
        logs = []
        server.app.access_log = logs.append
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
            conn.request("GET", "/text")
            conn.getresponse().read()
            conn.close()
        finally:
            server.stop()
        self.assertTrue(any("/text 200" in line for line in logs))


if __name__ == "__main__":
    unittest.main()
