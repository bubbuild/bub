from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from bub.builtin.agent import BubAgent
from bub.builtin.settings import AgentSettings
from bub.builtin.subagents import SUBAGENT_TOOLS, run_subagent, subagent_wait
from bub.core import Tape, default_tape_context, session_tape_name
from bub.core.store import AsyncTapeStoreAdapter, InMemoryTapeStore
from bub.core.tape import TapeEntry
from bub.core.tools import Tool, ToolContext, tool
from tests.model_fakes import ProviderService


def _make_agent(
    store: InMemoryTapeStore | None = None,
    *,
    completion_args: dict[str, object] | None = None,
    tools: list[Tool] | None = None,
) -> BubAgent:
    framework = MagicMock()
    framework.get_tape_store.return_value = store or InMemoryTapeStore()
    framework.build_tape_context.return_value = default_tape_context()
    framework.get_tape_sidecars.return_value = ()
    framework.get_steering_inbox.return_value = None
    framework.get_system_prompt.return_value = "Base system prompt."
    framework.get_tools.return_value = tools or []
    framework.build_state = MagicMock()
    agent = BubAgent(framework)
    agent.settings = AgentSettings(
        model="openai:gpt-5",
        api_key="test-key",
        client_args={"api_format": "chat"},
        completion_args=completion_args or {},
    )
    agent.skill_dirs = []
    return agent


@pytest.mark.asyncio
async def test_session_affinity_and_cache_retention_lifecycle(
    provider_transport: ProviderService, tmp_path: Path
) -> None:
    for _ in range(6):
        provider_transport.reply_chat()

    store = InMemoryTapeStore()
    agent = _make_agent(store)
    state = {"_runtime_workspace": str(tmp_path)}
    tape = agent.tape(session_tape_name("user/s1", tmp_path), state=state)

    # Multi-turn stability on the same session tape.
    for prompt in ("turn 1", "turn 2"):
        stream = await agent.run_stream(session_id="user/s1", prompt=prompt, state=state)
        _ = [event async for event in stream]

    first_key = provider_transport.body(0)["prompt_cache_key"]
    assert len(first_key) == 32
    assert provider_transport.body(1)["prompt_cache_key"] == first_key
    assert first_key == await tape.session_id()

    # History-inheriting forked runs reuse the parent's affinity key so provider caches stay warm.
    fork_stream = await agent.run_stream(session_id="temp/sub-1", prompt="fork 1", state=dict(state), fork_from=tape)
    _ = [event async for event in fork_stream]
    assert provider_transport.body(2)["prompt_cache_key"] == first_key

    # Fresh non-inheriting temp runs get their own independent session affinity key.
    temp_stream = await agent.run_stream(session_id="temp/sub-2", prompt="fresh child", state=dict(state))
    _ = [event async for event in temp_stream]
    temp_key = provider_transport.body(3)["prompt_cache_key"]
    assert len(temp_key) == 32
    assert temp_key != first_key

    # Reset always rotates session_id even when caller supplies custom state.
    await tape.reset(state={"session_id": first_key, "reason": "fresh"})
    rotated_id = await tape.session_id()
    assert rotated_id != first_key

    stream_after_reset = await agent.run_stream(session_id="user/s1", prompt="turn 3", state=state)
    _ = [event async for event in stream_after_reset]
    assert provider_transport.body(4)["prompt_cache_key"] == rotated_id

    # Subsequent forked runs pick up the parent's rotated session_id.
    fork_stream_after = await agent.run_stream(
        session_id="temp/sub-3", prompt="fork 2", state=dict(state), fork_from=tape
    )
    _ = [event async for event in fork_stream_after]
    assert provider_transport.body(5)["prompt_cache_key"] == rotated_id


@pytest.mark.asyncio
async def test_forked_subagent_preserves_parent_cache_prefix_and_blocks_nesting(
    provider_transport: ProviderService, tmp_path: Path
) -> None:
    @tool(name="tests.lookup")
    def lookup() -> str:
        return "ok"

    profiles = tmp_path / ".agents" / "agents"
    profiles.mkdir(parents=True)
    (profiles / "reviewer.md").write_text(
        "---\ndescription: Reviews changes\n---\nOnly report bugs.\n",
        encoding="utf-8",
    )

    for _ in range(4):
        provider_transport.reply_chat("done")

    store = InMemoryTapeStore()
    agent = _make_agent(store, tools=[lookup, *SUBAGENT_TOOLS])
    state: dict[str, object] = {"_runtime_workspace": str(tmp_path), "_runtime_agent": agent, "session_id": "user/s1"}
    stream = await agent.run_stream(session_id="user/s1", prompt="parent turn", state=state)
    _ = [event async for event in stream]

    parent_req = provider_transport.body(0)
    parent_system = [m for m in parent_req["messages"] if m["role"] == "system"]
    tape = agent.tape(session_tape_name("user/s1", tmp_path), state=state)
    ctx = ToolContext(tape=tape, state=state, events=agent.events)

    # Forked subagent with profile instructions keeps identical cache key, tools, and system prompt prefix.
    started_fork = await run_subagent.run(prompt="check it", agent="reviewer", session="fork", context=ctx)
    [fork_res] = await subagent_wait.run(task_ids=[started_fork["task_id"]], timeout_seconds=10, context=ctx)
    assert fork_res["status"] == "completed"

    fork_req = provider_transport.body(1)
    assert fork_req["prompt_cache_key"] == parent_req["prompt_cache_key"]
    assert fork_req["tools"] == parent_req["tools"]
    assert [m for m in fork_req["messages"] if m["role"] == "system"] == parent_system
    assert "Only report bugs." in json.dumps(fork_req["messages"][-1])

    # Non-inheriting temp subagent gets an isolated cache key and strips subagent tools as before.
    started_temp = await run_subagent.run(prompt="fresh work", session="temp", context=ctx)
    [temp_res] = await subagent_wait.run(task_ids=[started_temp["task_id"]], timeout_seconds=10, context=ctx)
    assert temp_res["status"] == "completed"

    temp_req = provider_transport.body(2)
    assert temp_req["prompt_cache_key"] != parent_req["prompt_cache_key"]
    temp_tool_names = {item["function"]["name"] for item in temp_req["tools"]}
    assert "subagent" not in temp_tool_names

    # Runtime guard prevents nested subagent calls even when forked subagents keep the parent tool schema.
    nested_ctx = ToolContext(
        tape=tape,
        state={**state, "_runtime_thread_id": f"subagent:{started_fork['task_id']}"},
        events=agent.events,
    )
    with pytest.raises(RuntimeError, match="nested subagents"):
        await run_subagent.run(prompt="nested", context=nested_ctx)
    with pytest.raises(RuntimeError, match="nested subagents"):
        await subagent_wait.run(context=nested_ctx)


@pytest.mark.asyncio
async def test_legacy_tape_fallback_and_cache_retention_modes(
    provider_transport: ProviderService, tmp_path: Path
) -> None:
    provider_transport.reply_chat()
    provider_transport.reply_chat()
    store = InMemoryTapeStore()
    tape_name = session_tape_name("user/legacy", tmp_path)
    store.append(tape_name, TapeEntry.anchor("session/start", state={"owner": "human"}))

    legacy_tape = Tape(AsyncTapeStoreAdapter(store), default_tape_context(), _name=tape_name)
    legacy_id = await legacy_tape.session_id()
    assert len(legacy_id) == 32
    assert await legacy_tape.session_id() == legacy_id

    agent = _make_agent(store, completion_args={"cache_retention": "long"})
    state = {"_runtime_workspace": str(tmp_path)}
    stream = await agent.run_stream(session_id="user/legacy", prompt="hello", state=state)
    _ = [event async for event in stream]
    assert provider_transport.body(0)["prompt_cache_key"] == legacy_id
    assert provider_transport.body(0)["prompt_cache_retention"] == "24h"

    agent.settings = AgentSettings(
        model="openai:gpt-5",
        api_key="test-key",
        client_args={"api_format": "chat"},
        completion_args={"cache_retention": "none"},
    )
    stream_none = await agent.run_stream(session_id="user/legacy", prompt="no cache", state=state)
    _ = [event async for event in stream_none]
    assert "prompt_cache_key" not in provider_transport.body(1)
    assert "prompt_cache_retention" not in provider_transport.body(1)
