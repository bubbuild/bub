# ruff: noqa: S101

import asyncio
import hashlib
import json
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from bub_e2e import proxy as proxy_module
from bub_e2e.config import ChaosMode
from bub_e2e.proxy import Proxy
from yarl import URL

pytestmark = pytest.mark.asyncio
_STREAM = b"".join(f'data: {{"part": {i}}}\r\n\r\n'.encode() for i in range(5)) + b"data: [DONE]\r\n\r\n"
_CASE = "example-case"
_SEED = 202649
_KEY = "upstream-key-for-test"


@asynccontextmanager
async def _upstream(handler: Callable[[web.Request], Awaitable[web.StreamResponse]]) -> AsyncIterator[str]:
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        yield f"http://127.0.0.1:{runner.addresses[0][1]}"
    finally:
        await runner.cleanup()


def _proxy(tmp_path: Path, upstream: str, mode: ChaosMode = "none") -> Proxy:
    return Proxy(tmp_path, case_id=_CASE, real_api_key=_KEY, chaos_seed=_SEED, mode=mode, upstream_base=upstream)


def _url(proxy: Proxy, path: str) -> str:
    return f"http://127.0.0.1:{proxy.port}{path}"


def _auth(proxy: Proxy) -> dict[str, str]:
    return {"Authorization": f"Bearer {proxy.proxy_token}"}


def _ledger(directory: Path) -> dict:
    return json.loads((directory / "chaos-ledger.json").read_text())


def _events(directory: Path) -> list[dict]:
    return [json.loads(line) for line in (directory / "proxy-events.jsonl").read_text().splitlines()]


async def test_requires_proxy_token_and_only_forwards_real_key_to_upstream(tmp_path: Path) -> None:
    seen = []

    async def echo(request: web.Request) -> web.Response:
        seen.append((request.headers["Authorization"], await request.read(), request.path_qs))
        return web.json_response({"ok": True})

    async with (
        _upstream(echo) as upstream,
        _proxy(tmp_path, upstream + "/v1") as proxy,
        aiohttp.ClientSession() as client,
    ):
        url = _url(proxy, "/chat/completions?debug=1")
        for headers in ({}, _auth(proxy) | {"Authorization": f"Bearer {_KEY}"}, {"Authorization": "Bearer wrong"}):
            async with client.post(url, headers=headers, data=b"hello") as response:
                assert response.status == HTTPStatus.UNAUTHORIZED
        async with client.post(url, headers=_auth(proxy), data=b"hello") as response:
            assert response.status == HTTPStatus.OK
            assert await response.json() == {"ok": True}
        assert proxy.proxy_token != _KEY
        token = proxy.proxy_token
    assert seen == [(f"Bearer {_KEY}", b"hello", "/v1/chat/completions?debug=1")]
    events = _events(tmp_path)
    assert [event["status"] for event in events] == [401, 401, 401, 200]
    assert events[-1]["request_bytes"] == 5
    assert events[-1]["path"] == "/chat/completions"
    assert events[-1]["ttfb_ms"] <= events[-1]["total_ms"]
    assert _KEY not in str(events)
    assert token not in str(events)


async def test_retry_faults_are_seeded_and_model_discovery_is_unaffected(tmp_path: Path) -> None:
    reached = []

    async def answer(request: web.Request) -> web.Response:
        reached.append(request.path)
        if request.method == "GET":
            return web.json_response({"data": []})
        return web.Response(body=_STREAM, content_type="text/event-stream")

    async with _upstream(answer) as upstream, aiohttp.ClientSession() as client:
        for run in (tmp_path / "a", tmp_path / "b"):
            async with _proxy(run, upstream, "retry-seeded") as proxy:
                url, auth = _url(proxy, "/v1/chat/completions"), _auth(proxy)
                async with client.get(_url(proxy, "/models"), headers=auth) as response:
                    assert response.status == HTTPStatus.OK
                async with client.post(url, headers=auth) as response:
                    assert response.status == HTTPStatus.TOO_MANY_REQUESTS
                    assert response.headers["Retry-After"] in {"1", "2"}
                async with client.post(url, headers=auth) as response:
                    assert response.status in {HTTPStatus.BAD_GATEWAY, HTTPStatus.SERVICE_UNAVAILABLE}
                async with client.post(url, headers=auth, json={"stream": True}) as response:
                    assert response.status == HTTPStatus.OK
                    assert await response.read() == _STREAM
    assert reached == ["/models", "/v1/chat/completions"] * 2
    ledger = _ledger(tmp_path / "a")
    assert ledger == _ledger(tmp_path / "b")
    derived = int.from_bytes(hashlib.sha256(f"{_SEED}:{_CASE}".encode()).digest()[:8], "big")
    assert ledger["derived_seed"] == derived
    rng = random.Random(derived)  # noqa: S311 - compare a deliberate deterministic sequence
    retry_after = rng.randint(1, 2)
    status = rng.choice((502, 503))
    assert ledger["faults"] == [
        {"seq": 2, "fault": "http-429", "status": 429, "retry_after_s": retry_after},
        {"seq": 3, "fault": f"http-{status}", "status": status},
        {"seq": 4, "fault": "latency-jitter", "delay_ms": rng.randint(80, 250)},
    ]


async def test_streams_before_upstream_finishes_without_chaos(tmp_path: Path) -> None:
    observed = asyncio.Event()
    first_event = b"data: first\n\n"
    done = b"data: [DONE]\n\n"

    async def answer(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(first_event)
        await asyncio.wait_for(observed.wait(), 3)
        await response.write(done)
        return response

    async with (
        _upstream(answer) as upstream,
        _proxy(tmp_path, upstream) as proxy,
        aiohttp.ClientSession() as client,
        client.post(_url(proxy, "/chat/completions"), headers=_auth(proxy)) as response,
    ):
        assert await asyncio.wait_for(response.content.readexactly(len(first_event)), 3) == first_event
        observed.set()
        assert await response.read() == done


async def test_sse_drop_aborts_after_complete_data_events_and_never_writes_done(tmp_path: Path) -> None:
    frames = [
        b": heartbeat\r\n\r\n",
        b"data: first\r\ndata: line two\r\n\r\n",
        b"data: second\r\r",
        b"data: third\n\n",
        b"data: [DONE]\n\n",
    ]

    async def answer(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        body = b"".join(frames)
        await response.write(body[:11])
        await asyncio.sleep(0.01)
        await response.write(body[11:])
        return response

    body = bytearray()
    async with (
        _upstream(answer) as upstream,
        _proxy(tmp_path, upstream, "sse-drop-seeded") as proxy,
        aiohttp.ClientSession() as client,
        client.post(_url(proxy, "/v1/chat/completions"), headers=_auth(proxy)) as response,
    ):
        assert response.status == HTTPStatus.OK
        with pytest.raises(aiohttp.ClientPayloadError):
            async for chunk in response.content.iter_any():
                body.extend(chunk)
    ledger = _ledger(tmp_path)
    expected_count = random.Random(ledger["derived_seed"]).randint(1, 3)  # noqa: S311
    expected_body = b"".join(frames[: expected_count + 1])
    assert body == expected_body
    assert b"[DONE]" not in body
    assert ledger["faults"] == [
        {
            "seq": 1,
            "fault": "sse-drop",
            "planned_events": expected_count,
            "events_sent": expected_count,
            "response_bytes": len(expected_body),
        }
    ]
    assert _events(tmp_path)[0]["response_bytes"] == len(expected_body)


async def test_forwards_only_model_discovery_and_chat_completions(tmp_path: Path) -> None:
    seen = []

    async def answer(request: web.Request) -> web.Response:
        seen.append((request.method, request.path))
        return web.json_response({"ok": True})

    allowed = [
        ("GET", "/models"),
        ("GET", "/v1/models"),
        ("POST", "/chat/completions"),
        ("POST", "/v1/chat/completions"),
    ]
    blocked = [
        ("GET", "/"),
        ("DELETE", "/v1/models"),
        ("HEAD", "/models"),
        ("POST", "/models"),
        ("GET", "/chat/completions"),
        ("POST", "/v2/chat/completions"),
        ("POST", "/v1/chat/completions/"),
        ("GET", "/%6dodels"),
    ]
    async with _upstream(answer) as upstream, _proxy(tmp_path, upstream) as proxy, aiohttp.ClientSession() as client:
        for method, path in blocked + allowed:
            url = URL(_url(proxy, path), encoded=True)
            async with client.request(method, url, headers=_auth(proxy)) as response:
                assert response.status == (HTTPStatus.OK if (method, path) in allowed else HTTPStatus.FORBIDDEN)
    assert seen == allowed
    assert [event["status"] for event in _events(tmp_path)] == [403] * len(blocked) + [200] * len(allowed)


@pytest.mark.parametrize("chunked", [False, True])
async def test_rejects_large_body_before_forwarding_or_injecting_chaos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chunked: bool
) -> None:
    monkeypatch.setattr(proxy_module, "MAX_REQUEST_BYTES", 16)
    seen = []

    async def answer(request: web.Request) -> web.Response:
        seen.append(await request.read())
        return web.json_response({"ok": True})

    async def chunks() -> AsyncIterator[bytes]:
        yield b"0123456789abcdef"
        yield b"g"

    async with (
        _upstream(answer) as upstream,
        _proxy(tmp_path, upstream, "retry-seeded") as proxy,
        aiohttp.ClientSession() as client,
    ):
        url = _url(proxy, "/chat/completions")
        async with client.post(url, headers=_auth(proxy), data=chunks() if chunked else b"x" * 17) as response:
            assert response.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        async with client.post(url, headers=_auth(proxy), data=b"x" * 16) as response:
            assert response.status == HTTPStatus.TOO_MANY_REQUESTS
    assert not seen
    assert [event["status"] for event in _events(tmp_path)] == [413, 429]
    assert [fault["seq"] for fault in _ledger(tmp_path)["faults"]] == [2]


async def test_active_proxies_isolate_ports_tokens_and_chaos_ledgers(tmp_path: Path) -> None:
    async def answer(request: web.Request) -> web.Response:
        return web.Response(body=_STREAM, content_type="text/event-stream")

    async with (
        _upstream(answer) as upstream,
        _proxy(tmp_path / "a", upstream, "retry-seeded") as first,
        _proxy(tmp_path / "b", upstream, "retry-seeded") as second,
        aiohttp.ClientSession() as client,
    ):
        assert first.port != second.port
        assert first.proxy_token != second.proxy_token
        async with client.post(_url(first, "/chat/completions"), headers=_auth(second)) as response:
            assert response.status == HTTPStatus.UNAUTHORIZED
        for proxy in (first, second):
            async with client.post(_url(proxy, "/chat/completions"), headers=_auth(proxy)) as response:
                assert response.status == HTTPStatus.TOO_MANY_REQUESTS

    for name in ("a", "b"):
        ledger = _ledger(tmp_path / name)
        assert [entry["fault"] for entry in ledger["faults"]] == ["http-429"]
