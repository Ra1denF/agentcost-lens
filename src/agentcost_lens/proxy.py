"""Dependency-free OpenAI-compatible passthrough proxy.

The proxy forwards requests and responses byte-for-byte (apart from transport
framing and removing AgentCost tracing headers) and parses usage opportunistically.
It never modifies prompts or adds tokens to an upstream request. If capture
fails, forwarding continues and the event is counted as dropped.
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .collector import Collector
from .config import LensConfig
from .models import LLMResponse, clean_id, now_iso
from .protocol import StreamAccumulator, llm_request_from_payload, llm_response_from_payload

_CAPTURE_SUFFIXES = ("/chat/completions", "/completions", "/responses")
_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "host",
    "accept-encoding",
}
_STRIP_REQUEST_HEADERS = {"x-session-id"}


def _is_capture_path(path: str) -> bool:
    normalized = path.rstrip("/") or "/"
    return any(normalized.endswith(suffix) for suffix in _CAPTURE_SUFFIXES)


def _connection_tokens(headers: Any) -> set[str]:
    tokens: set[str] = set()
    try:
        items = headers.items()
    except Exception:
        return tokens
    for key, value in items:
        if str(key).lower() == "connection":
            tokens.update(part.strip().lower() for part in str(value).split(",") if part.strip())
    return tokens


def _request_headers(
    incoming: Any, *, upstream_netloc: str, body_length: int, send_length: bool
) -> dict[str, str]:
    skip = set(_HOP_BY_HOP) | _connection_tokens(incoming)
    headers: dict[str, str] = {}
    for key, value in incoming.items():
        lower = str(key).lower()
        if lower in skip or lower in _STRIP_REQUEST_HEADERS or lower.startswith("x-agentcost-"):
            continue
        headers[str(key)] = str(value)
    headers["Host"] = upstream_netloc
    headers["Accept-Encoding"] = "identity"
    if send_length:
        headers["Content-Length"] = str(body_length)
    return headers


def _response_headers(upstream_headers: list[tuple[str, str]]) -> list[tuple[str, str]]:
    skip = set(_HOP_BY_HOP) | {"server", "date"}
    skip |= _connection_tokens(upstream_headers)
    result: list[tuple[str, str]] = []
    for key, value in upstream_headers:
        lower = str(key).lower()
        if lower in skip:
            continue
        # Header values come from upstream; reject control characters that
        # could break HTTP framing.
        if any(ch in str(value) for ch in "\r\n"):
            continue
        result.append((str(key), str(value)))
    return result


@dataclass(frozen=True, slots=True)
class _Upstream:
    scheme: str
    host: str
    port: int | None
    netloc: str
    base_path: str


def _parse_upstream(url: str) -> _Upstream:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("upstream must be an http:// or https:// URL with a host")
    if parsed.username or parsed.password:
        raise ValueError("credentials in upstream URLs are not supported; use request Authorization headers")
    if parsed.query or parsed.fragment:
        raise ValueError("upstream URL must not contain a query string or fragment")
    netloc = parsed.hostname
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    return _Upstream(
        scheme=parsed.scheme,
        host=parsed.hostname,
        port=parsed.port,
        netloc=netloc,
        base_path=parsed.path.rstrip("/"),
    )


class _ProxyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler], owner: "ProxyServer"):
        super().__init__(address, handler)
        self.owner = owner


class _ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "AgentCostLensProxy/0.1"
    sys_version = ""

    # Deliberately no access logging: query strings or headers may contain secrets.
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def log_error(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    @property
    def owner(self) -> "ProxyServer":
        return self.server.owner  # type: ignore[attr-defined]

    def do_GET(self) -> None:  # noqa: N802
        if urlsplit(self.path).path == "/__agentcost/health":
            self._handle_health()
            return
        self._handle()

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle()

    def do_POST(self) -> None:  # noqa: N802
        self._handle()

    def do_PUT(self) -> None:  # noqa: N802
        self._handle()

    def do_PATCH(self) -> None:  # noqa: N802
        self._handle()

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._handle()

    # -- small response helpers -------------------------------------------
    def _send_json(self, status: int, payload: Mapping[str, Any], *, request_id: str | None = None) -> None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True

    def _handle_health(self) -> None:
        collector = self.owner.collector
        try:
            state = collector.db.get_degrade_state()
        except Exception:
            state = {"degraded": False}
        self._send_json(
            200,
            {
                "status": "ok",
                "service": "agentcost-lens-proxy",
                "degraded": bool(state.get("degraded")),
                "queue_depth": collector.queue_depth,
                "pending": collector.pending_count,
                "dropped": collector.stats().get("dropped", 0),
            },
        )

    def _read_request_body(self) -> tuple[bytes | None, int | None]:
        """Return (body, error_status). Empty bodies are b''."""

        max_bytes = self.owner.config.max_request_bytes
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer_encoding:
            chunks: list[bytes] = []
            total = 0
            while True:
                line = self.rfile.readline(4096)
                if not line:
                    return None, 400
                try:
                    size = int(line.split(b";", 1)[0].strip(), 16)
                except ValueError:
                    return None, 400
                if size == 0:
                    # Consume trailer headers up to the blank line.
                    while True:
                        trailer = self.rfile.readline(8192)
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                total += size
                if total > max_bytes:
                    return None, 413
                data = self.rfile.read(size)
                if len(data) != size:
                    return None, 400
                chunks.append(data)
                ending = self.rfile.read(2)
                if ending != b"\r\n":
                    return None, 400
            return b"".join(chunks), None
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b"", None
        try:
            length = int(raw_length)
        except ValueError:
            return None, 400
        if length < 0:
            return None, 400
        if length > max_bytes:
            return None, 413
        data = self.rfile.read(length)
        if len(data) != length:
            return None, 400
        return data, None

    def _upstream_target(self, incoming_path: str) -> str:
        upstream = self.owner.upstream
        parsed = urlsplit(incoming_path)
        path = parsed.path or "/"
        if upstream.base_path:
            if path == upstream.base_path or path.startswith(upstream.base_path + "/"):
                target_path = path
            else:
                target_path = upstream.base_path + path
        else:
            target_path = path
        if parsed.query:
            target_path += "?" + parsed.query
        return target_path

    # -- request capture ---------------------------------------------------
    def _start_capture(self, body: bytes) -> str | None:
        if self.command != "POST" or not _is_capture_path(urlsplit(self.path).path):
            return None
        if len(body) > self.owner.config.max_request_bytes:
            return None
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(payload, Mapping):
            return None
        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), Mapping) else {}
        session_id = (
            self.headers.get("X-AgentCost-Session-Id")
            or self.headers.get("X-Session-Id")
            or metadata.get("session_id")
            or payload.get("user")
            or "unassigned"
        )
        task_id = (
            self.headers.get("X-AgentCost-Task-Id")
            or metadata.get("task_id")
            or payload.get("task_id")
            or "unassigned"
        )
        request_id = self.headers.get("X-AgentCost-Request-Id") or metadata.get("request_id")
        try:
            request = llm_request_from_payload(
                payload,
                session_id=str(session_id),
                task_id=str(task_id),
                provider=self.owner.provider,
                request_id=(str(request_id) if request_id else None),
                timestamp=now_iso(),
            )
            return self.owner.collector.on_llm_request(request)
        except Exception:
            return None

    def _finish_capture(
        self,
        request_id: str | None,
        response: LLMResponse,
        *,
        started: float,
    ) -> None:
        if not request_id:
            return
        try:
            response.timestamp = now_iso()
            self.owner.collector.on_llm_response(response, request_id=request_id)
        except Exception:
            return

    def _error_response(
        self,
        request_id: str | None,
        *,
        error_class: str,
        started: float,
        http_status: int,
        message: str,
    ) -> None:
        elapsed_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
        self._finish_capture(
            request_id,
            LLMResponse(
                request_id=request_id,
                status="error",
                error_class=error_class,
                latency_ms=elapsed_ms,
                provider=self.owner.provider,
            ),
            started=started,
        )
        self._send_json(
            http_status,
            {"error": {"message": message, "type": "agentcost_proxy_error", "code": error_class}},
            request_id=request_id,
        )

    # -- forwarding --------------------------------------------------------
    def _handle(self) -> None:
        started = time.perf_counter()
        method = self.command
        body, read_error = self._read_request_body()
        if read_error is not None:
            self._send_json(
                read_error,
                {"error": {"message": "invalid or oversized request body", "type": "agentcost_proxy_error"}},
            )
            return
        assert body is not None
        tracked_id = self._start_capture(body)
        upstream = self.owner.upstream
        config = self.owner.config
        target = self._upstream_target(self.path)
        headers = _request_headers(
            self.headers,
            upstream_netloc=upstream.netloc,
            body_length=len(body),
            send_length=method in {"POST", "PUT", "PATCH"} or bool(body),
        )
        conn: http.client.HTTPConnection | None = None
        upstream_resp: http.client.HTTPResponse | None = None
        try:
            try:
                if upstream.scheme == "https":
                    conn = http.client.HTTPSConnection(
                        upstream.host,
                        upstream.port,
                        timeout=config.proxy.connect_timeout_seconds,
                        context=ssl.create_default_context(),
                    )
                else:
                    conn = http.client.HTTPConnection(
                        upstream.host,
                        upstream.port,
                        timeout=config.proxy.connect_timeout_seconds,
                    )
                conn.connect()
                if conn.sock is not None:
                    conn.sock.settimeout(config.proxy.timeout_seconds)
                conn.request(
                    method,
                    target,
                    body=body if (body or method in {"POST", "PUT", "PATCH"}) else None,
                    headers=headers,
                )
                upstream_resp = conn.getresponse()
            except (socket.timeout, TimeoutError):
                self._error_response(
                    tracked_id,
                    error_class="upstream_timeout",
                    started=started,
                    http_status=504,
                    message="upstream timed out",
                )
                return
            except (ssl.SSLError, http.client.HTTPException, OSError):
                self._error_response(
                    tracked_id,
                    error_class="upstream_connection_error",
                    started=started,
                    http_status=502,
                    message="upstream request failed",
                )
                return

            status = upstream_resp.status
            headers_in = upstream_resp.getheaders()
            content_type = (upstream_resp.getheader("Content-Type") or "").lower()
            is_sse = "text/event-stream" in content_type
            http_error = status >= 400
            error_class = f"http_{status}" if http_error else None

            if method == "HEAD":
                self._send_upstream_headers(status, headers_in, content_length=None, extra_id=tracked_id)
                self._finish_capture(
                    tracked_id,
                    self._empty_response(tracked_id, http_error, error_class, started),
                    started=started,
                )
                return
            if status in {204, 304}:
                self._send_upstream_headers(status, headers_in, content_length=None, extra_id=tracked_id)
                self._finish_capture(
                    tracked_id,
                    self._empty_response(tracked_id, http_error, error_class, started),
                    started=started,
                )
                return

            if is_sse:
                self._relay_sse(
                    upstream_resp,
                    tracked_id=tracked_id,
                    status=status,
                    error_class=error_class,
                    headers_in=headers_in,
                    started=started,
                )
                return

            content_length_header = upstream_resp.getheader("Content-Length")
            declared_length: int | None = None
            try:
                if content_length_header is not None:
                    parsed_length = int(content_length_header)
                    if parsed_length >= 0:
                        declared_length = parsed_length
            except ValueError:
                declared_length = None
            capture_limit = config.max_response_capture_bytes
            encoding = (upstream_resp.getheader("Content-Encoding") or "identity").strip().lower()
            if (declared_length is not None and declared_length > capture_limit) or encoding not in {"", "identity"}:
                self._relay_uncaptured(
                    upstream_resp,
                    status=status,
                    headers_in=headers_in,
                    tracked_id=tracked_id,
                    http_error=http_error,
                    error_class=error_class,
                    started=started,
                )
                return
            payload_bytes = upstream_resp.read(capture_limit + 1)
            if len(payload_bytes) > capture_limit:
                self._relay_uncaptured(
                    upstream_resp,
                    status=status,
                    headers_in=headers_in,
                    tracked_id=tracked_id,
                    http_error=http_error,
                    error_class=error_class,
                    started=started,
                    prefix=payload_bytes,
                )
                return
            ended = time.perf_counter()
            try:
                self._send_upstream_headers(
                    status, headers_in, content_length=len(payload_bytes), extra_id=tracked_id
                )
                if payload_bytes:
                    self.wfile.write(payload_bytes)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                self.close_connection = True
            if not tracked_id:
                return
            try:
                payload = json.loads(payload_bytes.decode("utf-8"))
                if not isinstance(payload, Mapping):
                    payload = {}
            except (UnicodeDecodeError, ValueError):
                payload = {}
            response = llm_response_from_payload(
                payload,
                request_id=tracked_id,
                provider=self.owner.provider,
                latency_ms=max(0.0, (ended - started) * 1000.0),
                status="error" if http_error else "ok",
                error_class=error_class,
                timestamp=now_iso(),
            )
            self._finish_capture(tracked_id, response, started=started)
        finally:
            if upstream_resp is not None:
                try:
                    upstream_resp.close()
                except Exception:
                    pass
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _empty_response(
        self,
        tracked_id: str | None,
        http_error: bool,
        error_class: str | None,
        started: float,
    ) -> LLMResponse:
        return LLMResponse(
            request_id=tracked_id,
            latency_ms=max(0.0, (time.perf_counter() - started) * 1000.0),
            status="error" if http_error else "ok",
            error_class=error_class,
            provider=self.owner.provider,
        )

    def _send_upstream_headers(
        self,
        status: int,
        headers_in: list[tuple[str, str]],
        *,
        content_length: int | None,
        chunked: bool = False,
        extra_id: str | None = None,
    ) -> None:
        self.send_response(status)
        for key, value in _response_headers(headers_in):
            self.send_header(key, value)
        if extra_id:
            self.send_header("X-AgentCost-Request-Id", extra_id)
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        elif content_length is not None:
            self.send_header("Content-Length", str(content_length))
        self.end_headers()

    def _client_write(self, data: bytes, *, chunked: bool) -> None:
        if not data:
            return
        if chunked:
            self.wfile.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")
        else:
            self.wfile.write(data)
        self.wfile.flush()

    def _client_end(self, *, chunked: bool) -> None:
        if chunked:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    def _relay_sse(
        self,
        upstream_resp: http.client.HTTPResponse,
        *,
        tracked_id: str | None,
        status: int,
        error_class: str | None,
        headers_in: list[tuple[str, str]],
        started: float,
        prefix: bytes = b"",
    ) -> None:
        """Forward a streaming response with backpressure while feeding the parser."""

        try:
            upstream_length = int(upstream_resp.getheader("Content-Length") or "")
            if upstream_length < 0:
                upstream_length = None
        except ValueError:
            upstream_length = None
        use_chunked = upstream_length is None and self.request_version == "HTTP/1.1"
        if upstream_length is None and not use_chunked:
            self.close_connection = True
        try:
            self._send_upstream_headers(
                status,
                headers_in,
                content_length=upstream_length,
                chunked=use_chunked,
                extra_id=tracked_id,
            )
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
            self._finish_capture(
                tracked_id,
                LLMResponse(
                    request_id=tracked_id,
                    status="aborted",
                    error_class="client_disconnected",
                    provider=self.owner.provider,
                ),
                started=started,
            )
            return
        accumulator = StreamAccumulator(max_output_chars=self.owner.config.max_stream_output_chars)
        first_byte_at: float | None = None
        client_failed = False
        upstream_failed = False
        try:
            if prefix:
                first_byte_at = time.perf_counter()
                accumulator.feed_bytes(prefix)
                self._client_write(prefix, chunked=use_chunked)
            while True:
                try:
                    chunk = upstream_resp.read1(16_384)
                except (socket.timeout, TimeoutError, OSError, http.client.HTTPException):
                    upstream_failed = True
                    break
                if not chunk:
                    break
                if first_byte_at is None:
                    first_byte_at = time.perf_counter()
                accumulator.feed_bytes(chunk)
                try:
                    self._client_write(chunk, chunked=use_chunked)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    client_failed = True
                    self.close_connection = True
                    break
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            client_failed = True
            self.close_connection = True
        ended = time.perf_counter()
        if not client_failed and not upstream_failed:
            try:
                self._client_end(chunked=use_chunked)
            except OSError:
                self.close_connection = True
        if tracked_id:
            if client_failed:
                response = LLMResponse(
                    request_id=tracked_id,
                    status="aborted",
                    error_class="client_disconnected",
                    latency_ms=max(0.0, (ended - started) * 1000.0),
                    time_to_first_token_ms=(
                        (first_byte_at - started) * 1000.0 if first_byte_at is not None else None
                    ),
                    provider=self.owner.provider,
                )
            else:
                effective_status = "error" if (status >= 400 or upstream_failed) else "ok"
                effective_error = error_class
                if upstream_failed and not effective_error:
                    effective_error = "upstream_stream_error"
                response = accumulator.to_response(
                    request_id=tracked_id,
                    provider=self.owner.provider,
                    latency_ms=max(0.0, (ended - started) * 1000.0),
                    time_to_first_token_ms=(
                        (first_byte_at - started) * 1000.0 if first_byte_at is not None else None
                    ),
                    status=effective_status,
                    timestamp=now_iso(),
                )
                if effective_error and response.status == "ok":
                    response.status = "error"
                    response.error_class = effective_error
                elif effective_error and not response.error_class:
                    response.error_class = effective_error
            self._finish_capture(tracked_id, response, started=started)

    def _relay_uncaptured(
        self,
        upstream_resp: http.client.HTTPResponse,
        *,
        status: int,
        headers_in: list[tuple[str, str]],
        tracked_id: str | None,
        http_error: bool,
        error_class: str | None,
        started: float,
        prefix: bytes = b"",
    ) -> None:
        """Forward large/compressed bodies without buffering; record a fallback estimate."""

        upstream_length: int | None = None
        try:
            raw_length = upstream_resp.getheader("Content-Length")
            if raw_length is not None:
                upstream_length = int(raw_length)
                if upstream_length < 0:
                    upstream_length = None
        except ValueError:
            upstream_length = None
        use_chunked = upstream_length is None and self.request_version == "HTTP/1.1"
        if upstream_length is None and not use_chunked:
            self.close_connection = True
        try:
            self._send_upstream_headers(
                status,
                headers_in,
                content_length=upstream_length,
                chunked=use_chunked,
                extra_id=tracked_id,
            )
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
            return
        try:
            if prefix:
                self._client_write(prefix, chunked=use_chunked)
            while True:
                chunk = upstream_resp.read1(16_384)
                if not chunk:
                    break
                self._client_write(chunk, chunked=use_chunked)
            if use_chunked:
                self._client_end(chunked=True)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
        finally:
            if tracked_id:
                self._finish_capture(
                    tracked_id,
                    LLMResponse(
                        request_id=tracked_id,
                        status="error" if http_error else "ok",
                        error_class=error_class,
                        latency_ms=max(0.0, (time.perf_counter() - started) * 1000.0),
                        provider=self.owner.provider,
                    ),
                    started=started,
                )


class ProxyServer:
    """Owns a threaded HTTP server and its usual background collector."""

    def __init__(
        self,
        config: LensConfig,
        *,
        collector: Collector | None = None,
        upstream: str | None = None,
        provider: str | None = None,
        host: str | None = None,
        port: int | None = None,
    ) -> None:
        self.config = config
        self.upstream = _parse_upstream(upstream or config.proxy.upstream)
        self.provider = clean_id(provider or config.proxy.provider, "openai", max_len=64)
        self.collector = collector or Collector(config)
        self._owns_collector = collector is None
        bind_host = host or config.proxy.host
        bind_port = config.proxy.port if port is None else port
        self._httpd = _ProxyHTTPServer((bind_host, int(bind_port)), _ProxyHandler, self)
        self.host, self.port = self._httpd.server_address[0], int(self._httpd.server_address[1])
        self._thread: threading.Thread | None = None
        self._closed = False

    def start_background(self) -> "ProxyServer":
        if self._thread is not None:
            return self
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="agentcost-lens-proxy",
            daemon=True,
        )
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        try:
            self._httpd.serve_forever(poll_interval=0.2)
        finally:
            self._closed = True
            self._httpd.server_close()
            if self._owns_collector:
                self.collector.close()

    def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._thread is not None:
            self._httpd.shutdown()
            self._thread.join(timeout=3.0)
        self._httpd.server_close()
        if self._owns_collector:
            self.collector.close()
