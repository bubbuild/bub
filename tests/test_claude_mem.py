from __future__ import annotations

import contextlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from bub.builtin import claude_mem
from bub.builtin.agent import BubAgent
from bub.builtin.claude_mem import (
    HOSTED_MCP_URL,
    LOCAL_MCP_COMMAND,
    USER_AGENT,
    ClaudeMemClient,
    ClaudeMemPlugin,
    redact_metadata,
    redact_sensitive,
)
from bub.framework import BubFramework
from tests.model_fakes import ProviderService


class _LoopbackWorkerState:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.search_response: dict[str, Any] = {
            "observations": [],
            "sessions": [],
            "prompts": [],
            "totalResults": 0,
            "query": "",
        }
        self.semantic_response: dict[str, Any] = {"context": "", "count": 0}
        self.timeline_response: dict[str, Any] = {"content": [{"type": "text", "text": ""}]}
        self.batch_response: Any = []
        self.save_response: dict[str, Any] = {"ok": True, "id": 101}


class _MockWorkerHandler(BaseHTTPRequestHandler):
    state: _LoopbackWorkerState

    def log_message(self, *_args: Any) -> None:
        return

    def _read_json_body(self) -> Any:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return None
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _send_json(self, status: int, payload: Any) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _record(self, method: str, body: Any = None) -> str:
        parsed = urlsplit(self.path)
        headers = {k.lower(): v for k, v in self.headers.items()}
        self.state.requests.append({
            "method": method,
            "path": parsed.path,
            "query": parse_qs(parsed.query),
            "headers": headers,
            "body": body,
        })
        return parsed.path

    def do_GET(self) -> None:
        path = self._record("GET")
        if path == "/api/health":
            self._send_json(200, {"status": "ok"})
            return
        if path == "/api/search":
            self._send_json(200, self.state.search_response)
            return
        if path == "/api/timeline":
            self._send_json(200, self.state.timeline_response)
            return
        self._send_json(404, {"error": "unexpected route"})

    def do_POST(self) -> None:
        body = self._read_json_body()
        path = self._record("POST", body=body)
        if path == "/api/context/semantic":
            self._send_json(200, self.state.semantic_response)
            return
        if path == "/api/observations/batch":
            self._send_json(200, self.state.batch_response)
            return
        if path == "/api/memory/save":
            self._send_json(200, self.state.save_response)
            return
        self._send_json(404, {"error": "unexpected route"})


@contextlib.contextmanager
def _start_loopback_worker():
    state = _LoopbackWorkerState()

    class Handler(_MockWorkerHandler):
        pass

    Handler.state = state
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}", state
    finally:
        server.shutdown()
        server.server_close()


def test_builtin_opt_in_and_pluggy_registration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BUB_CLAUDE_MEM_ENABLED", raising=False)
    framework_off = BubFramework(config_file=tmp_path / "off.yml")
    framework_off.load_builtin_hooks()
    off_names = {item.name for item in framework_off.get_tools()}
    assert "claude_mem.search" not in off_names

    monkeypatch.setenv("BUB_CLAUDE_MEM_ENABLED", "true")
    framework_on = BubFramework(config_file=tmp_path / "on.yml")
    framework_on.load_builtin_hooks()
    on_tools = {item.name: item for item in framework_on.get_tools()}
    assert {
        "claude_mem.health",
        "claude_mem.search",
        "claude_mem.timeline",
        "claude_mem.get_observations",
        "claude_mem.recall",
        "claude_mem.save",
    }.issubset(on_tools)
    assert all(on_tools[name].deferred for name in on_tools if name.startswith("claude_mem."))

    framework_plugin = BubFramework(config_file=tmp_path / "plugin.yml")
    framework_plugin.plugin_manager.register(ClaudeMemPlugin(), name="claude-mem")
    assert {item.name for item in framework_plugin.get_tools()} == {item.name for item in claude_mem.TOOLS}
    assert LOCAL_MCP_COMMAND == ("npx", "-y", "claude-mem@17.18.1", "mcp")
    assert HOSTED_MCP_URL == "https://cmem.ai/api/mcp"


@pytest.mark.asyncio
async def test_deferred_tools_surface_in_bub_agent_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider_transport: ProviderService
) -> None:
    monkeypatch.setenv("BUB_HOME", str(tmp_path))
    monkeypatch.setenv("BUB_CLIENT_ARGS", '{"api_format":"chat"}')
    framework = BubFramework(config_file=tmp_path / "config.yml")
    framework.workspace = tmp_path
    framework.load_builtin_hooks()
    framework.plugin_manager.register(ClaudeMemPlugin(), name="claude-mem")
    provider_transport.reply_chat("done")
    agent = BubAgent(framework, skill_dirs=[])

    stream = await agent.run_stream(session_id="cmem-deferred", prompt="Hi", model="openrouter:test-model")
    _ = [event async for event in stream]

    system_prompt = "\n".join(m["content"] for m in provider_transport.body(0)["messages"] if m["role"] == "system")
    assert "<deferred_tools>" in system_prompt
    assert "- claude_mem_search" in system_prompt
    assert "- claude_mem_save" in system_prompt


@pytest.mark.asyncio
async def test_client_fails_closed_on_empty_project_and_bad_url() -> None:
    with _start_loopback_worker() as (base_url, state):
        client = ClaudeMemClient(base_url=base_url)
        for bad_project in (None, "", "  \t\n"):
            res = await client.search(query="auth", project=bad_project)
            assert "error" in res
            res_save = await client.save(text="hello", project=bad_project)
            assert "error" in res_save
        assert state.requests == []

    remote = ClaudeMemClient(base_url="https://example.com:37777")
    assert "error" in await remote.health()


@pytest.mark.asyncio
async def test_headers_no_browser_origin_and_auth_tokens() -> None:
    worker_auth = "local-" + "worker-token"
    with _start_loopback_worker() as (base_url, state):
        client = ClaudeMemClient(base_url=base_url, token=worker_auth)
        res = await client.health()

    assert res["offline"] is False
    assert len(state.requests) == 1
    headers = state.requests[0]["headers"]
    assert headers["user-agent"] == USER_AGENT
    assert headers["x-claude-mem-token"] == worker_auth
    assert headers["authorization"] == f"Bearer {worker_auth}"
    for forbidden in ("origin", "referer", "sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest"):
        assert forbidden not in headers


@pytest.mark.asyncio
async def test_progressive_disclosure_semantic_threshold_and_project_filtering() -> None:
    with _start_loopback_worker() as (base_url, state):
        client = ClaudeMemClient(base_url=base_url)

        # Short query (<3 chars) does not call /api/context/semantic
        short = await client.search(query="ab", project="alpha")
        assert short["totalResults"] == 0
        assert [r["path"] for r in state.requests] == ["/api/search"]

        # >=3 chars falls back to /api/context/semantic and parses #<id>
        state.requests.clear()
        state.semantic_response = {"context": "- #42 Rotate JWT\n- #43 Audit logs", "count": 2}
        state.timeline_response = {"content": [{"type": "text", "text": "#41 prev\n#42 target"}]}
        state.batch_response = {
            "observations": [
                {"id": 42, "project": "alpha", "text": "Alpha JWT"},
                {"id": 43, "project": "beta", "text": "Beta leak"},
            ]
        }

        recalled = await client.recall(query="JWT", project="alpha", limit=5)
        assert [r["path"] for r in state.requests] == [
            "/api/search",
            "/api/context/semantic",
            "/api/timeline",
            "/api/observations/batch",
        ]
        assert state.requests[1]["body"] == {"q": "JWT", "project": "alpha", "limit": 5, "format": "index"}
        assert state.requests[2]["query"]["anchor"] == ["42"]
        assert "query" not in state.requests[2]["query"]
        assert state.requests[3]["body"]["countAccess"] is False
        assert [obs["id"] for obs in recalled["observations"]] == [42]

        # List batch response shape also supported
        state.batch_response = [{"id": 9, "project": "alpha", "text": "List shape"}]
        list_obs = await client.get_observations(ids=[9], project="alpha")
        assert [obs["id"] for obs in list_obs["observations"]] == [9]


@pytest.mark.asyncio
async def test_timeline_anchor_query_mutual_exclusivity() -> None:
    with _start_loopback_worker() as (base_url, state):
        client = ClaudeMemClient(base_url=base_url)
        assert "error" in await client.timeline(project="alpha", anchor=1, query="auth")
        assert "error" in await client.timeline(project="alpha")
        assert "error" in await client.timeline(project="alpha", anchor=True)  # type: ignore[arg-type]
        assert state.requests == []


@pytest.mark.asyncio
async def test_save_redacts_nested_private_and_case_insensitive_bearer_secrets() -> None:
    nested_text = (
        "Keep A <private>outer <private>inner</private> OUTER_LEAK</private> "
        "<pri<private>x</private>vate>RECONSTRUCTED_LEAK</private> "
        "bearer AbCdEfGh123456 sk-proj-supersecretkey123456 Keep B"
    )
    nested_title = "Title <private>TOP_SECRET <private>DEEP</private></private> BEARER ZzYyXxWwVvUu123456"
    nested_metadata = {
        "k_<private>KEY_LEAK</private>": "ok",
        "note": "<private>a <private>b</private> META_LEAK</private>",
        "auth": "bEaReR mixedCaseSecret9999",
        "tags": ["safe", "ghp_1234567890abcdefghij1234567890"],
    }

    clean_text, _ = redact_sensitive(nested_text)
    assert "OUTER_LEAK" not in clean_text
    assert "RECONSTRUCTED_LEAK" not in clean_text
    assert "AbCdEfGh123456" not in clean_text
    assert "sk-proj-supersecretkey123456" not in clean_text
    assert "Keep A" in clean_text and "Keep B" in clean_text

    clean_meta, _ = redact_metadata(nested_metadata)
    dumped_meta = json.dumps(clean_meta)
    assert "KEY_LEAK" not in dumped_meta
    assert "META_LEAK" not in dumped_meta
    assert "mixedCaseSecret9999" not in dumped_meta
    assert "ghp_1234567890abcdefghij1234567890" not in dumped_meta

    with _start_loopback_worker() as (base_url, state):
        client = ClaudeMemClient(base_url=base_url)
        res = await client.save(
            text=nested_text,
            project="alpha",
            title=nested_title,
            metadata=nested_metadata,
        )
        assert res["saved"] is True
        serialized = json.dumps(state.requests[0]["body"])
        for secret in (
            "OUTER_LEAK",
            "RECONSTRUCTED_LEAK",
            "AbCdEfGh123456",
            "sk-proj-supersecretkey123456",
            "TOP_SECRET",
            "DEEP",
            "ZzYyXxWwVvUu123456",
            "KEY_LEAK",
            "META_LEAK",
            "mixedCaseSecret9999",
            "ghp_1234567890abcdefghij1234567890",
        ):
            assert secret not in serialized

        state.requests.clear()
        skipped = await client.save(text="<private>only secret</private>", project="alpha")
        assert skipped["saved"] is False
        assert skipped["skipped"] is True
        assert state.requests == []


@pytest.mark.asyncio
async def test_offline_worker_degrades_gracefully() -> None:
    with _start_loopback_worker() as (base_url, _):
        pass
    client = ClaudeMemClient(base_url=base_url)
    for res in (
        await client.health(),
        await client.search(query="auth", project="alpha"),
        await client.timeline(project="alpha", anchor=1),
        await client.get_observations(ids=[1], project="alpha"),
        await client.save(text="decision", project="alpha"),
    ):
        assert res["offline"] is True
        assert "error" in res


@pytest.mark.asyncio
async def test_tool_wrappers_run_through_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    with _start_loopback_worker() as (base_url, state):
        monkeypatch.setenv("BUB_CLAUDE_MEM_BASE_URL", base_url)
        monkeypatch.setenv("BUB_CLAUDE_MEM_PROJECT", "alpha")
        state.search_response = {
            "observations": [{"id": 7, "project": "alpha", "title": "Configured"}],
            "sessions": [],
            "prompts": [],
            "totalResults": 1,
            "query": "config",
        }
        health_res = await claude_mem.claude_mem_health.run()
        search_res = await claude_mem.claude_mem_search.run(query="config")
        assert health_res["offline"] is False
        assert [obs["id"] for obs in search_res["observations"]] == [7]
