from __future__ import annotations

import http.client
import json
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from agentcost_lens.collector import Collector
from agentcost_lens.config import LensConfig, load_config
from agentcost_lens.db import Database
from agentcost_lens.pricing import PriceTable
from agentcost_lens.proxy import ProxyServer


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "read a file PRIVATE_TOOL_DESCRIPTION",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search",
            "description": "search web",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
        },
    },
]
PRICES = PriceTable.from_mapping(
    {"models": {"demo": {"input": 2, "output": 8, "cache_read": 0.5}}}
)


def _sse_bytes(chunks: list[dict[str, Any]]) -> bytes:
    return b"".join(("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode("utf-8") for chunk in chunks)


def _normal_stream_chunks() -> list[dict[str, Any]]:
    return [
        {
            "id": "chatcmpl-stub",
            "object": "chat.completion.chunk",
            "model": "demo",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": "PRIVATE_STREAM_TEXT "}, "finish_reason": None}],
        },
        {
            "id": "chatcmpl-stub",
            "object": "chat.completion.chunk",
            "model": "demo",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "stream-call",
                                "type": "function",
                                "function": {"name": "search", "arguments": "{\"query\":"},
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": "chatcmpl-stub",
            "object": "chat.completion.chunk",
            "model": "demo",
            "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "\"x\"}"}}]}, "finish_reason": "tool_calls"}],
        },
        {
            "id": "chatcmpl-stub",
            "object": "chat.completion.chunk",
            "model": "demo",
            "choices": [],
            "usage": {"prompt_tokens": 300, "completion_tokens": 15, "prompt_tokens_details": {"cached_tokens": 250}},
        },
    ]


def _no_usage_stream_chunks() -> list[dict[str, Any]]:
    return [
        {"id": "c", "model": "demo", "choices": [{"index": 0, "delta": {"content": "alpha beta "}, "finish_reason": None}]},
        {"id": "c", "model": "demo", "choices": [{"index": 0, "delta": {"content": "gamma delta epsilon"}, "finish_reason": "stop"}]},
    ]


def _slow_stream_chunks() -> list[dict[str, Any]]:
    return [
        {"id": "c", "model": "demo", "choices": [{"index": 0, "delta": {"content": "slow-1 "}, "finish_reason": None}]},
        {"id": "c", "model": "demo", "choices": [{"index": 0, "delta": {"content": "slow-2 "}, "finish_reason": None}]},
        {"id": "c", "model": "demo", "choices": [{"index": 0, "delta": {"content": "slow-3"}, "finish_reason": "stop"}]},
        {"id": "c", "model": "demo", "choices": [], "usage": {"prompt_tokens": 200, "completion_tokens": 8, "prompt_tokens_details": {"cached_tokens": 160}}},
    ]


class _StubUpstream(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _StubHandler)
        self.captured: list[dict[str, Any]] = []


class _StubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/v1/models":
            self._json(200, {"object": "list", "data": [{"id": "demo"}]})
        else:
            self._json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            body = {}
        captured = {
            "path": self.path,
            "headers": {str(key).lower(): str(value) for key, value in self.headers.items()},
            "raw": raw,
            "json": body,
        }
        self.server.captured.append(captured)  # type: ignore[attr-defined]
        if not self.path.endswith("/chat/completions"):
            self._json(200, {"usage": {"prompt_tokens": 9, "completion_tokens": 1}, "data": []})
            return
        mode = body.get("mode", "normal")
        if body.get("stream"):
            if mode == "no_usage":
                chunks = _no_usage_stream_chunks()
            elif mode == "slow":
                chunks = _slow_stream_chunks()
            else:
                chunks = _normal_stream_chunks()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Upstream-Test", "1")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                for index, chunk in enumerate(chunks):
                    frame = ("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode("utf-8")
                    self.wfile.write(f"{len(frame):X}\r\n".encode("ascii") + frame + b"\r\n")
                    self.wfile.flush()
                    if mode == "slow" and index in (0, 1):
                        time.sleep(0.45)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            self.close_connection = True
            return
        if mode == "error":
            self._json(500, {"error": {"message": "upstream exploded PRIVATE_ERROR_DETAIL", "type": "server_error", "code": "server_error"}})
            return
        payload = {
            "id": "chatcmpl-stub",
            "object": "chat.completion",
            "model": "demo",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "PRIVATE_ASSISTANT_TEXT",
                        "tool_calls": [
                            {
                                "id": "call-a",
                                "type": "function",
                                "function": {"name": "read_file", "arguments": "{\"path\":\"PRIVATE_PATH\"}"},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {
                "prompt_tokens": 200,
                "completion_tokens": 30,
                "prompt_tokens_details": {"cached_tokens": 150},
            },
        }
        self._json(200, payload)


def _http_request(
    port: int, method: str, path: str, *, body: Any = None, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    raw = b""
    if body is not None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=raw if body is not None else None, headers=headers or {})
        response = conn.getresponse()
        data = response.read()
        return response.status, {str(k).lower(): str(v) for k, v in response.getheaders()}, data
    finally:
        conn.close()


class ProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.upstream = _StubUpstream()
        self.upstream_thread = threading.Thread(target=self.upstream.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.upstream_thread.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = load_config(db_path=self.root / "lens.sqlite3")
        self.config.proxy.upstream = f"http://127.0.0.1:{self.upstream.server_address[1]}"
        self.db = Database(self.config.db_path)
        self.collector = Collector(self.config, db=self.db, price_table=PRICES)
        self.proxy = ProxyServer(self.config, collector=self.collector, port=0).start_background()

    def tearDown(self) -> None:
        self.proxy.stop()
        self.collector.close(3)
        self.upstream.shutdown()
        self.upstream.server_close()
        self.tmp.cleanup()

    def _wait_records(self, count: int, *, db: Database | None = None, collector: Collector | None = None, timeout: float = 4.0) -> None:
        database = db or self.db
        col = collector or self.collector
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            flushed = col.flush(0.2)
            if flushed and col.pending_count == 0 and col.queue_depth == 0 and database.count_requests() >= count:
                return
            time.sleep(0.01)
        self.fail(
            f"timed out waiting for {count} records; got {database.count_requests()}, "
            f"pending={col.pending_count}, queue={col.queue_depth}, stats={col.stats()}"
        )

    def _headers(self, **extra: str) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer sk-test-SECRET-AUTH",
            "X-AgentCost-Session-Id": "proxy-session",
            "X-AgentCost-Task-Id": "proxy-task",
        }
        headers.update(extra)
        return headers

    def test_nonstream_captures_usage_without_mutating_request_or_leaking_content(self) -> None:
        body = {
            "model": "demo",
            "messages": [
                {"role": "system", "content": "PRIVATE_SYSTEM_TEXT"},
                {"role": "user", "content": "PRIVATE_USER_TEXT"},
            ],
            "tools": TOOLS,
            "temperature": 0.2,
        }
        headers = self._headers(**{"X-Session-Id": "must-not-forward", "X-Custom": "kept"})
        status, response_headers, data = _http_request(self.proxy.port, "POST", "/v1/chat/completions", body=body, headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["choices"][0]["message"]["content"], "PRIVATE_ASSISTANT_TEXT")
        self.assertTrue(response_headers.get("x-agentcost-request-id", "").startswith("req_"))
        self.assertEqual(response_headers.get("x-upstream-test"), None)  # non-stream upstream did not set it

        sent = self.upstream.captured[-1]
        # The upstream receives byte-identical client JSON and no proxy metadata headers.
        self.assertEqual(sent["raw"], json.dumps(body).encode("utf-8"))
        self.assertEqual(sent["json"], body)
        self.assertNotIn("stream_options", sent["json"])
        self.assertEqual(sent["headers"].get("authorization"), "Bearer sk-test-SECRET-AUTH")
        self.assertNotIn("x-agentcost-session-id", sent["headers"])
        self.assertNotIn("x-agentcost-task-id", sent["headers"])
        self.assertNotIn("x-session-id", sent["headers"])
        self.assertEqual(sent["headers"].get("x-custom"), "kept")
        self.assertEqual(sent["headers"].get("accept-encoding"), "identity")
        self.assertEqual(sent["headers"].get("host"), f"127.0.0.1:{self.upstream.server_address[1]}")

        self._wait_records(1)
        records = self.db.get_records(session_id="proxy-session")
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.task_id, "proxy-task")
        self.assertEqual(record.request_id, response_headers["x-agentcost-request-id"])
        self.assertEqual((record.input_tokens, record.cache_read_tokens, record.output_tokens), (50, 150, 30))
        self.assertEqual(record.total_input_tokens, 200)
        self.assertFalse(record.is_estimated)
        self.assertEqual(record.usage_source, "openai:prompt_tokens")
        self.assertEqual(record.estimated_cost, 0.000415)
        self.assertEqual(record.finish_reason, "tool_calls")
        self.assertFalse(record.streamed)
        self.assertEqual(record.provider, "openai")
        self.assertEqual(record.model, "demo")
        self.assertEqual([call.name for call in record.tool_calls], ["read_file"])
        self.assertGreater(record.unused_tool_schema_tokens, 0)
        self.assertEqual(record.unused_tool_schema_tokens, sum(t.schema_tokens for t in record.tools if t.name == "search"))
        self.assertIsNotNone(record.latency_ms)
        self.assertGreaterEqual(record.latency_ms or 0, 0)
        stats = self.collector.stats()
        self.assertEqual(stats["recorded"], 1)
        self.assertEqual(stats["dropped"], 0)
        metrics = self.db.latest_metrics()
        assert metrics is not None
        self.assertEqual(metrics["plugin_overhead_tokens"], 0.0)

        # Sensitive request/response/auth data is not present in any database artifact.
        wal = Path(str(self.db.path) + "-wal")
        blobs = [self.db.path.read_bytes()] + ([wal.read_bytes()] if wal.exists() else [])
        for secret in (
            b"PRIVATE_USER_TEXT",
            b"PRIVATE_SYSTEM_TEXT",
            b"PRIVATE_ASSISTANT_TEXT",
            b"PRIVATE_PATH",
            b"PRIVATE_TOOL_DESCRIPTION",
            b"sk-test-SECRET-AUTH",
            b"PRIVATE_ERROR_DETAIL",
        ):
            for blob in blobs:
                self.assertNotIn(secret, blob)

        # Health endpoint is local-only metadata and confirms observability.
        h_status, _, h_body = _http_request(self.proxy.port, "GET", "/__agentcost/health")
        self.assertEqual(h_status, 200)
        health = json.loads(h_body)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["dropped"], 0)
        self.assertEqual(self.db.count_requests(), 1)

    def test_streaming_relays_sse_usage_and_accumulated_tool_calls(self) -> None:
        body = {"model": "demo", "messages": [{"role": "user", "content": "PRIVATE_STREAM_PROMPT"}], "tools": TOOLS, "stream": True}
        status, response_headers, data = _http_request(
            self.proxy.port, "POST", "/v1/chat/completions", body=body, headers=self._headers()
        )
        self.assertEqual(status, 200)
        self.assertEqual(data, _sse_bytes(_normal_stream_chunks()))
        self.assertEqual(response_headers.get("transfer-encoding"), "chunked")
        self.assertEqual(response_headers.get("content-type"), "text/event-stream")
        self.assertEqual(response_headers.get("x-upstream-test"), "1")
        sent = self.upstream.captured[-1]
        self.assertEqual(sent["raw"], json.dumps(body).encode("utf-8"))
        self.assertNotIn("stream_options", sent["json"])

        self._wait_records(1)
        record = self.db.get_records(session_id="proxy-session")[0]
        self.assertTrue(record.streamed)
        self.assertEqual((record.input_tokens, record.cache_read_tokens, record.output_tokens), (50, 250, 15))
        self.assertFalse(record.is_estimated)
        self.assertEqual(record.usage_source, "openai:prompt_tokens")
        self.assertEqual(record.estimated_cost, 0.000345)
        self.assertEqual(record.finish_reason, "tool_calls")
        self.assertEqual([(call.name, call.call_id) for call in record.tool_calls], [("search", "stream-call")])
        self.assertGreater(record.unused_tool_schema_tokens, 0)
        self.assertEqual(record.unused_tool_schema_tokens, sum(t.schema_tokens for t in record.tools if t.name == "read_file"))
        self.assertIsNotNone(record.time_to_first_token_ms)
        self.assertIsNotNone(record.latency_ms)
        self.assertGreater(record.latency_ms or 0, 0)

    def test_streaming_without_usage_chunk_is_explicitly_estimated(self) -> None:
        body = {
            "model": "demo",
            "messages": [{"role": "user", "content": "please estimate this"}],
            "tools": TOOLS,
            "stream": True,
            "mode": "no_usage",
        }
        status, _, data = _http_request(
            self.proxy.port, "POST", "/v1/chat/completions", body=body, headers=self._headers()
        )
        self.assertEqual(status, 200)
        self.assertEqual(data, _sse_bytes(_no_usage_stream_chunks()))
        self._wait_records(1)
        record = self.db.get_records(session_id="proxy-session")[0]
        self.assertTrue(record.streamed)
        self.assertTrue(record.is_estimated)
        self.assertEqual(record.usage_source, "tokenizer:heuristic-v2")
        self.assertEqual(record.cache_read_tokens, 0)
        self.assertEqual(record.input_tokens, record.context_breakdown.total())
        self.assertEqual(record.input_tokens, record.context_breakdown.history + record.context_breakdown.system + record.tool_schema_tokens)
        self.assertGreater(record.output_tokens, 3)
        self.assertIsNotNone(record.estimated_cost)
        self.assertEqual(record.finish_reason, "stop")

    def test_stream_is_forwarded_without_waiting_for_completion(self) -> None:
        body = {
            "model": "demo",
            "messages": [{"role": "user", "content": "slow stream"}],
            "stream": True,
            "mode": "slow",
        }
        conn = http.client.HTTPConnection("127.0.0.1", self.proxy.port, timeout=10)
        start = time.perf_counter()
        conn.request("POST", "/v1/chat/completions", body=json.dumps(body), headers=self._headers())
        response = conn.getresponse()
        first = response.read1(4096)
        first_elapsed = time.perf_counter() - start
        rest = response.read()
        total_elapsed = time.perf_counter() - start
        conn.close()
        self.assertEqual(response.status, 200)
        self.assertTrue(first.startswith(b"data: "), first[:40])
        self.assertEqual(first + rest, _sse_bytes(_slow_stream_chunks()))
        self.assertLess(first_elapsed, 0.45, "proxy buffered the stream instead of forwarding the first chunk")
        self.assertGreater(total_elapsed, 0.80)
        self._wait_records(1)
        record = self.db.get_records(session_id="proxy-session")[0]
        self.assertTrue(record.streamed)
        self.assertEqual((record.input_tokens, record.cache_read_tokens, record.output_tokens), (40, 160, 8))
        # 40 uncached * $2/M + 160 cached * $0.50/M + 8 output * $8/M
        self.assertEqual(record.estimated_cost, 0.000224)
        self.assertIsNotNone(record.time_to_first_token_ms)
        self.assertLess(record.time_to_first_token_ms or 9999, 500)
        self.assertGreaterEqual(record.latency_ms or 0, 700)

    def test_upstream_error_is_recorded_and_repeat_is_marked_retry_after_error(self) -> None:
        body = {"model": "demo", "messages": [{"role": "user", "content": "PRIVATE_FAILED_PROMPT"}], "tools": TOOLS, "mode": "error"}
        for _ in range(2):
            status, _, data = _http_request(
                self.proxy.port, "POST", "/v1/chat/completions", body=body, headers=self._headers()
            )
            self.assertEqual(status, 500)
            self.assertEqual(json.loads(data)["error"]["code"], "server_error")
        self._wait_records(2)
        records = sorted(self.db.get_records(session_id="proxy-session"), key=lambda r: r.attempt)
        self.assertEqual([r.attempt for r in records], [1, 2])
        self.assertFalse(records[0].is_retry)
        self.assertTrue(records[1].is_retry)
        self.assertEqual(records[1].retry_of, records[0].request_id)
        self.assertEqual(records[1].retry_reason, "retry_after_error")
        for record in records:
            self.assertEqual(record.status, "error")
            self.assertEqual(record.error_class, "http_500")
            self.assertEqual(record.input_tokens, 0)
            self.assertEqual(record.output_tokens, 0)
            self.assertTrue(record.usage_source.startswith("unavailable:"))
        wal = Path(str(self.db.path) + "-wal")
        for blob in [self.db.path.read_bytes()] + ([wal.read_bytes()] if wal.exists() else []):
            self.assertNotIn(b"PRIVATE_FAILED_PROMPT", blob)
            self.assertNotIn(b"PRIVATE_ERROR_DETAIL", blob)

    def test_connection_failure_returns_502_and_records_error(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
        sock.close()
        cfg2 = load_config(db_path=self.root / "dead.sqlite3")
        cfg2.proxy.upstream = f"http://127.0.0.1:{closed_port}"
        collector2 = Collector(cfg2, price_table=PRICES)
        proxy2 = ProxyServer(cfg2, collector=collector2, port=0).start_background()
        try:
            body = {"model": "demo", "messages": [{"role": "user", "content": "will fail"}]}
            status, _, data = _http_request(
                proxy2.port,
                "POST",
                "/v1/chat/completions",
                body=body,
                headers=self._headers(),
            )
            self.assertEqual(status, 502)
            self.assertEqual(json.loads(data)["error"]["code"], "upstream_connection_error")
            self._wait_records(1, db=collector2.db, collector=collector2)
            record = collector2.db.get_records()[0]
            self.assertEqual(record.status, "error")
            self.assertEqual(record.error_class, "upstream_connection_error")
            self.assertEqual(record.input_tokens, 0)
            self.assertEqual(record.output_tokens, 0)
            self.assertEqual(proxy2.collector.stats()["recorded"], 1)
        finally:
            proxy2.stop()
            collector2.close(3)

    def test_non_llm_endpoints_pass_through_without_records(self) -> None:
        status, _, data = _http_request(
            self.proxy.port, "GET", "/v1/models", headers={"Authorization": "Bearer sk-test-SECRET-AUTH"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["data"][0]["id"], "demo")
        status, _, data = _http_request(
            self.proxy.port,
            "POST",
            "/v1/embeddings",
            body={"model": "demo", "input": "PRIVATE_EMBEDDING_INPUT"},
            headers=self._headers(),
        )
        self.assertEqual(status, 200)
        self.assertIn("data", json.loads(data))
        self.assertEqual(self.upstream.captured[-1]["raw"], json.dumps({"model": "demo", "input": "PRIVATE_EMBEDDING_INPUT"}).encode("utf-8"))
        time.sleep(0.05)
        self.collector.flush(1)
        self.assertEqual(self.db.count_requests(), 0)
        self.assertEqual(self.collector.pending_count, 0)
        self.assertEqual(self.collector.stats()["recorded"], 0)

    def test_default_bind_is_local_and_missing_body_endpoint_is_safe(self) -> None:
        self.assertEqual(self.proxy.host, "127.0.0.1")
        self.assertEqual(self.config.dashboard.host, "127.0.0.1")
        # Missing model is still forwarded unmodified; the proxy must not invent one.
        status, _, _ = _http_request(self.proxy.port, "POST", "/v1/chat/completions", body={}, headers=self._headers())
        self.assertEqual(status, 200)
        self.assertEqual(self.upstream.captured[-1]["raw"], b"{}")
        self._wait_records(1)
        self.assertEqual(self.db.get_records()[0].model, "unknown")


if __name__ == "__main__":
    unittest.main()
