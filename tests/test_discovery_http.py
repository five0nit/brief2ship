from __future__ import annotations

import io
import threading
import time
import unittest
from email.message import Message
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from brief2ship.discovery_http import DiscoveryHttpClient, DiscoveryHttpStatusError, DiscoverySourceError


class RedirectHandler(BaseHTTPRequestHandler):
    target_requests = 0

    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/target")
            self.end_headers()
            return
        type(self).target_requests += 1
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, format, *args):  # noqa: A002, ARG002
        return


class SlowEmptyResponse:
    status = 200
    url = "https://example.com/payload"
    headers = Message()

    def getcode(self):
        return self.status

    def read1(self, size=-1):  # noqa: ARG002
        time.sleep(0.08)
        return b""

    def close(self):
        return None


class SlowEmptyOpener:
    def open(self, fullurl, data=None, timeout=None):  # noqa: ARG002
        return SlowEmptyResponse()


class BytesResponse(io.BytesIO):
    def __init__(self, body, status):
        super().__init__(body)
        self.headers = Message()
        self.status = status
        self.url = "https://pypi.org/simple/"


class DiscoveryHttpTests(unittest.TestCase):
    def response_client(self, body, *, declared_length=None, status=200):
        response = BytesResponse(body, status)
        if declared_length is not None:
            response.headers["Content-Length"] = str(declared_length)
        client = DiscoveryHttpClient(timeout=2)
        client._opener.open = lambda *args, **kwargs: response
        return client, response

    def test_stream_consumer_receives_bytes_without_body_buffering(self):
        client, response = self.response_client(b"abcdef", declared_length=6)
        chunks = []
        payload = client.request(response.url, on_chunk=chunks.append)
        self.assertEqual(b"abcdef", b"".join(chunks))
        self.assertEqual(b"", payload.body)
        self.assertTrue(response.closed)

    def test_oversized_stream_exposes_only_capped_prefix_then_fails_closed(self):
        for declared in (None, 50_019_522):
            with self.subTest(declared=declared):
                client, response = self.response_client(b"abcdef", declared_length=declared)
                chunks = []
                with self.assertRaisesRegex(DiscoverySourceError, "byte cap of 4"):
                    client.request(response.url, max_bytes=4, on_chunk=chunks.append)
                self.assertEqual(b"abcd", b"".join(chunks))
                self.assertTrue(response.closed)

    def test_buffered_request_still_rejects_oversized_declared_length_before_read(self):
        client, response = self.response_client(b"abcdef", declared_length=50_019_522)
        with patch.object(response, "read1", side_effect=AssertionError("must not read")):
            with self.assertRaisesRegex(DiscoverySourceError, "cap is 50000000"):
                client.request(response.url, max_bytes=50_000_000)
        self.assertTrue(response.closed)

    def test_premature_eof_is_not_success_even_after_valid_prefix(self):
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                client, response = self.response_client(b"abc", declared_length=5)
                with self.assertRaisesRegex(DiscoverySourceError, "incomplete response"):
                    client.request(response.url, on_chunk=(lambda chunk: None) if streaming else None)
                self.assertTrue(response.closed)

    def test_incomplete_chunked_response_is_wrapped_and_closed(self):
        client, response = self.response_client(b"")
        with patch.object(response, "read1", side_effect=IncompleteRead(b"prefix", 100)):
            with self.assertRaisesRegex(DiscoverySourceError, "response read failed"):
                client.request(response.url, on_chunk=lambda chunk: None)
        self.assertTrue(response.closed)

    def test_http_status_is_typed_without_consuming_error_body(self):
        client, response = self.response_client(b"error", status=404)
        chunks = []
        with self.assertRaises(DiscoveryHttpStatusError) as error:
            client.request(response.url, on_chunk=chunks.append)
        self.assertEqual(404, error.exception.status)
        self.assertEqual([], chunks)
        self.assertTrue(response.closed)

    def test_stream_consumer_time_counts_toward_request_deadline(self):
        client, response = self.response_client(b"abc")
        client.timeout = 0.01
        with self.assertRaisesRegex(DiscoverySourceError, "total timeout"):
            client.request(response.url, on_chunk=lambda chunk: time.sleep(0.02))
        self.assertTrue(response.closed)

    def test_consumer_failure_closes_response(self):
        client, response = self.response_client(b"abc")
        def fail(chunk):
            raise ValueError("fixture parser failed")
        with self.assertRaisesRegex(ValueError, "fixture parser failed"):
            client.request(response.url, on_chunk=fail)
        self.assertTrue(response.closed)

    def test_redirects_are_rejected_not_followed(self):
        RedirectHandler.target_requests = 0
        server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/redirect"
            with self.assertRaisesRegex(DiscoverySourceError, "HTTP 302"):
                DiscoveryHttpClient(timeout=2).request(url)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        self.assertEqual(RedirectHandler.target_requests, 0)

    def test_github_token_is_scoped_to_api_host(self):
        client = DiscoveryHttpClient(github_token="secret-test-token")
        self.assertIn("Authorization", client._headers("https://api.github.com/search/repositories"))
        self.assertNotIn("Authorization", client._headers("https://github.com/owner/repo"))
        self.assertNotIn("Authorization", client._headers("https://example.com/"))
        self.assertNotIn(
            "authorization",
            client._headers("https://example.com/", {"authorization": "Bearer injected"}),
        )

    def test_overall_network_budget_fails_closed_before_request(self):
        client = DiscoveryHttpClient(timeout=2, total_timeout=10)
        client._expires_at = 0.0
        with self.assertRaisesRegex(DiscoverySourceError, "budget exhausted"):
            client.request("https://example.com/payload")

    def test_empty_response_cannot_finish_after_request_deadline(self):
        client = DiscoveryHttpClient(timeout=0.05)
        client._opener = SlowEmptyOpener()  # type: ignore[assignment]
        with self.assertRaisesRegex(DiscoverySourceError, "total timeout"):
            client.request("https://example.com/payload")

    def test_crates_requests_are_paced_without_delaying_other_hosts(self):
        client = DiscoveryHttpClient()
        client._last_request["crates.io"] = 100.0
        with patch("brief2ship.discovery_http.time.monotonic", return_value=100.25), patch(
            "brief2ship.discovery_http.time.sleep"
        ) as sleep:
            client._pace("https://crates.io/api/v1/crates")
            sleep.assert_called_once_with(0.75)
        with patch("brief2ship.discovery_http.time.sleep") as sleep:
            client._pace("https://registry.npmjs.org/-/v1/search")
            sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
