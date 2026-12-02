"""Authenticated, streaming host proxy with deterministic per-case faults."""

import asyncio
import hashlib
import json
import random
import re
import secrets
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout, DummyCookieJar, web
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from .config import ChaosMode

DEFAULT_UPSTREAM = "https://api.deepseek.com"
MAX_REQUEST_BYTES = 32 * 1024 * 1024
_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


def is_chat_request(method: str, path: str) -> bool:
    return method == "POST" and path in {"/chat/completions", "/v1/chat/completions"}


def _allowed_route(method: str, path: str) -> bool:
    return is_chat_request(method, path) or (method == "GET" and path in {"/models", "/v1/models"})


def validate_upstream_base(upstream_base: str) -> URL:
    url = URL(upstream_base)
    if url.scheme not in {"http", "https"} or not url.host or url.user is not None or url.query or url.fragment:
        raise ValueError("upstream_base must be an HTTP(S) base URL without credentials, query, or fragment")
    return url


def _forward_headers(headers: CIMultiDictProxy[str], *, omit: set[str]) -> CIMultiDict[str]:
    excluded = _HOP_HEADERS | omit
    connection = headers.getall("Connection", [])
    excluded.update(value.strip().lower() for line in connection for value in line.split(","))
    return CIMultiDict((key, value) for key, value in headers.items() if key.lower() not in excluded)


@dataclass(slots=True)
class Fault:
    seq: int
    fault: str
    status: int | None = None
    retry_after_s: int | None = None
    delay_ms: int | None = None
    planned_events: int | None = None
    events_sent: int | None = None
    response_bytes: int | None = None


@dataclass(slots=True)
class RequestEvent:
    seq: int
    case_id: str
    method: str
    path: str
    status: int | None = None
    ttfb_ms: float | None = None
    total_ms: float = 0.0
    request_bytes: int = 0
    response_bytes: int = 0
    fault: str | None = None
    error: str | None = None
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


def _fault_record(fault: Fault) -> dict[str, str | int]:
    return {key: value for key, value in asdict(fault).items() if value is not None}


class _Chaos:
    def __init__(self, case_dir: Path, case_id: str, chaos_seed: int, mode: ChaosMode) -> None:
        self.case_id = case_id
        self.chaos_seed = chaos_seed
        self.mode = mode
        digest = hashlib.sha256(f"{chaos_seed}:{case_id}".encode()).digest()
        self.derived_seed = int.from_bytes(digest[:8], "big")
        self.random = random.Random(self.derived_seed)  # noqa: S311 - deliberately reproducible
        self.path = case_dir / "chaos-ledger.json"
        self.injected: list[Fault] = []
        self.chat_requests = 0

    def plan(self, event: RequestEvent) -> Fault | None:
        if not is_chat_request(event.method, event.path) or self.mode == "none":
            return None
        self.chat_requests += 1
        if self.mode == "sse-drop-seeded":
            return Fault(event.seq, "sse-drop", planned_events=self.random.randint(1, 3))
        match self.chat_requests:
            case 1:
                return Fault(event.seq, "http-429", status=429, retry_after_s=self.random.randint(1, 2))
            case 2:
                status = self.random.choice((502, 503))
                return Fault(event.seq, f"http-{status}", status=status)
            case _:
                return Fault(event.seq, "latency-jitter", delay_ms=self.random.randint(80, 250))

    def record(self, event: RequestEvent, fault: Fault) -> None:
        event.fault = fault.fault
        self.injected.append(fault)
        self.write()

    def write(self) -> None:
        ledger = {
            "chaos_seed": self.chaos_seed,
            "derived_seed": self.derived_seed,
            "case_id": self.case_id,
            "mode": self.mode,
            "faults": [_fault_record(fault) for fault in sorted(self.injected, key=lambda fault: fault.seq)],
        }
        self.path.write_text(json.dumps(ledger, indent=2) + "\n", encoding="utf-8")


async def _request_body(request: web.Request, event: RequestEvent) -> bytearray:
    # Enforce the limit before sending anything upstream, including chunked requests.
    if (length := request.content_length) is not None and length > MAX_REQUEST_BYTES:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_REQUEST_BYTES, actual_size=length)
    body = bytearray()
    async for chunk in request.content.iter_chunked(64 * 1024):
        event.request_bytes += len(chunk)
        if event.request_bytes > MAX_REQUEST_BYTES:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_REQUEST_BYTES, actual_size=event.request_bytes)
        body.extend(chunk)
    return body


_SSE_LINE_END = re.compile(rb"\r\n|\r|\n")


async def _sse_lines(upstream: ClientResponse) -> AsyncIterator[tuple[bytes, bytes]]:
    """Split LF, CRLF and CR lines, including a CRLF split across chunks."""
    line = bytearray()
    pending_cr = b""
    async for chunk in upstream.content.iter_any():
        chunk = pending_cr + chunk
        pending_cr = b"\r" if chunk.endswith(b"\r") else b""
        if pending_cr:
            chunk = chunk[:-1]
        start = 0
        for match in _SSE_LINE_END.finditer(chunk):
            line.extend(chunk[start : match.start()])
            yield bytes(line), match.group()
            line.clear()
            start = match.end()
        line.extend(chunk[start:])
    if line or pending_cr:
        yield bytes(line), pending_cr


async def _sse_frames(upstream: ClientResponse) -> AsyncIterator[tuple[bytes, list[bytes]]]:
    """Yield frames without mistaking comment/heartbeat frames for data events."""
    frame = bytearray()
    data: list[bytes] = []
    async for line, ending in _sse_lines(upstream):
        frame.extend(line + ending)
        if not line:
            yield bytes(frame), data
            frame.clear()
            data = []
            continue
        field_name, _, value = line.partition(b":")
        if field_name in {b"data", b"\xef\xbb\xbfdata"}:
            data.append(value.removeprefix(b" "))
    if frame:
        yield bytes(frame), data if b"\n".join(data).strip() == b"[DONE]" else []


class Proxy:
    """Use as an async context manager; only the temporary token goes to Harbor."""

    def __init__(
        self,
        case_dir: Path,
        *,
        case_id: str,
        real_api_key: str,
        chaos_seed: int,
        mode: ChaosMode = "none",
        upstream_base: str = DEFAULT_UPSTREAM,
    ) -> None:
        self._upstream_base = str(validate_upstream_base(upstream_base)).rstrip("/")
        self._real_api_key = real_api_key
        self.proxy_token = secrets.token_urlsafe(24)
        self._case_dir = case_dir
        self._events_path = case_dir / "proxy-events.jsonl"
        self._chaos = _Chaos(case_dir, case_id, chaos_seed, mode)
        self._seq = 0
        self.port = 0

    async def __aenter__(self) -> "Proxy":
        self._case_dir.mkdir(parents=True, exist_ok=True)
        self._events_path.write_text("", encoding="utf-8")
        self._chaos.write()
        self._session = ClientSession(
            timeout=ClientTimeout(total=None, connect=30, sock_read=300),
            auto_decompress=False,
            cookie_jar=DummyCookieJar(),
        )
        app = web.Application(handler_args={"auto_decompress": False})
        app.router.add_route("*", "/{path:.*}", self._handle)
        self._runner = web.AppRunner(app, access_log=None, shutdown_timeout=5)
        try:
            await self._runner.setup()
            await web.TCPSite(self._runner, "0.0.0.0", 0).start()  # noqa: S104 - Docker host gateway
            self.port = self._runner.addresses[0][1]
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def __aexit__(self, *_exc: object) -> None:
        try:
            await self._runner.cleanup()
        finally:
            await self._session.close()

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        started = monotonic()
        self._seq += 1
        event = RequestEvent(self._seq, self._chaos.case_id, request.method, request.rel_url.raw_path)
        expected_auth = f"Bearer {self.proxy_token}".encode()
        received_auth = request.headers.getall("Authorization", [])
        try:
            if not _allowed_route(event.method, event.path):
                return self._json_response(event, 403, "Route is not allowed")
            if len(received_auth) != 1 or not secrets.compare_digest(received_auth[0].encode(), expected_auth):
                return self._json_response(event, 401, "Unauthorized", headers={"WWW-Authenticate": "Bearer"})
            body = await _request_body(request, event)
            fault = self._chaos.plan(event)
            if fault is not None and fault.status is not None:
                self._chaos.record(event, fault)
                headers = {"Retry-After": str(fault.retry_after_s)} if fault.retry_after_s is not None else None
                return self._json_response(event, fault.status, "Injected transient failure", headers=headers)
            return await self._forward(request, event, fault, started, body)
        except web.HTTPRequestEntityTooLarge:
            return self._json_response(event, 413, "Request body is too large")
        except (ClientError, TimeoutError, ConnectionError) as exc:
            # Do not record exception messages, which can include upstream URLs/headers.
            event.error = type(exc).__name__
            return self._json_response(event, 502, "Upstream request failed")
        except asyncio.CancelledError:
            event.error = "CancelledError"
            raise
        finally:
            event.total_ms = round((monotonic() - started) * 1000, 3)
            with self._events_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(asdict(event)) + "\n")

    @staticmethod
    def _json_response(
        event: RequestEvent, status: int, message: str, *, headers: dict[str, str] | None = None
    ) -> web.Response:
        response = web.json_response({"error": {"message": message}}, status=status, headers=headers)
        event.status = status
        event.response_bytes = len(response.body or b"")
        return response

    async def _forward(
        self, request: web.Request, event: RequestEvent, fault: Fault | None, started: float, body: bytearray
    ) -> web.StreamResponse:
        headers = _forward_headers(request.headers, omit={"authorization", "host", "content-length", "expect"})
        headers["Authorization"] = f"Bearer {self._real_api_key}"
        drop = fault is not None and fault.planned_events is not None
        if drop:
            headers["Accept-Encoding"] = "identity"
        async with self._session.request(
            request.method,
            URL(self._upstream_base + request.rel_url.raw_path_qs, encoded=True),
            headers=headers,
            skip_auto_headers={"Accept-Encoding", "Content-Type"},
            data=body or None,
            allow_redirects=False,
            auto_decompress=drop,
        ) as upstream:
            if fault is not None and fault.delay_ms is not None:
                await asyncio.sleep(fault.delay_ms / 1000)
                self._chaos.record(event, fault)
            omit = {"content-encoding", "content-length"} if drop else set()
            response = web.StreamResponse(status=upstream.status, headers=_forward_headers(upstream.headers, omit=omit))
            await response.prepare(request)
            event.status = upstream.status
            try:
                if fault is not None and drop and upstream.content_type == "text/event-stream":
                    if await self._stream_with_cut(request, response, upstream, event, fault, started):
                        return response
                else:
                    async for chunk in upstream.content.iter_any():
                        await self._write_chunk(response, event, chunk, started)
                await response.write_eof()
            except (ClientError, TimeoutError, ConnectionError) as exc:
                event.error = type(exc).__name__
                self._abort(request)
            return response

    async def _stream_with_cut(
        self,
        request: web.Request,
        response: web.StreamResponse,
        upstream: ClientResponse,
        event: RequestEvent,
        fault: Fault,
        started: float,
    ) -> bool:
        sent = 0
        async for frame, data in _sse_frames(upstream):
            if b"\n".join(data).strip() == b"[DONE]":
                break
            await self._write_chunk(response, event, frame, started)
            sent += bool(data)
            if sent == fault.planned_events:
                break
        else:
            return False
        if not self._abort(request):
            return True
        fault.events_sent = sent
        fault.response_bytes = event.response_bytes
        self._chaos.record(event, fault)
        return True

    @staticmethod
    async def _write_chunk(response: web.StreamResponse, event: RequestEvent, chunk: bytes, started: float) -> None:
        if event.ttfb_ms is None:
            event.ttfb_ms = round((monotonic() - started) * 1000, 3)
        await response.write(chunk)
        event.response_bytes += len(chunk)

    @staticmethod
    def _abort(request: web.Request) -> bool:
        if (transport := request.transport) is None or transport.is_closing():
            return False
        transport.abort()
        return True
