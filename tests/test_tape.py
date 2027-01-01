from __future__ import annotations

from pathlib import Path

import pytest
import republic

from bub.core.context import default_tape_context
from bub.core.store import AsyncTapeStoreAdapter, FileTapeStore, ForkTapeStore, InMemoryTapeStore, TapeQuery
from bub.core.tape import Tape, TapeContext, TapeEntry, to_messages


def test_tape_reexports_legacy_store_objects() -> None:
    from bub.core import store, tape

    expected_exports = {
        "AsyncTapeStore",
        "AsyncTapeStoreAdapter",
        "InMemoryQueryMixin",
        "InMemoryTapeStore",
        "TapeQuery",
        "TapeStore",
        "UnavailableTapeStore",
        "is_async_tape_store",
    }

    assert expected_exports <= set(dir(tape))
    for name in expected_exports:
        assert getattr(tape, name) is getattr(store, name)


@pytest.mark.parametrize("use_file_store", [False, True], ids=["memory", "file"])
@pytest.mark.parametrize("query", ["USER", "CAFÉ", "项目配置", "🚀"])
def test_core_tape_query_matches_visible_text(tmp_path: Path, use_file_store: bool, query: str) -> None:
    store = FileTapeStore(tmp_path) if use_file_store else InMemoryTapeStore()
    content = "café 项目配置 🚀"
    store.append("session", TapeEntry.message({"role": "user", "content": content}))
    store.append("session", TapeEntry.message({"role": "assistant", "content": "done"}))

    if use_file_store:
        store = FileTapeStore(tmp_path)
    matches = TapeQuery("session", store).query(query).all()

    assert [entry.payload["content"] for entry in matches] == [content]


@pytest.mark.asyncio
async def test_legacy_tool_call_without_content_replays_with_its_result(tmp_path: Path) -> None:
    store = InMemoryTapeStore()
    tape = Tape(AsyncTapeStoreAdapter(store), default_tape_context()).scoped("test-tape")
    await tape.ensure_bootstrap_anchor()
    calls = [{"id": "call-1", "name": "inspect", "arguments": "{}"}]
    store.append("test-tape", TapeEntry(id=0, kind="tool_call", payload={"calls": calls}))
    store.append("test-tape", TapeEntry.tool_result(["files found"]))

    call = republic.ToolCall("call-1", "inspect", "{}")
    assert await tape.read_messages() == [
        republic.assistant("", tool_calls=[call]),
        republic.tool(call, "files found"),
    ]


@pytest.mark.asyncio
async def test_tool_definitions_skip_initial_empty_sets_and_record_removal_and_restoration() -> None:
    tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), default_tape_context()).scoped("tools")
    definitions = [{"type": "function", "name": "inspect", "description": "List files", "parameters": {}}]
    await tape.record_chat(run_id="start", system_prompt=None, new_messages=[], response_text=None, tool_definitions=[])
    assert await tape.search(tape.query().kinds("tool_definitions")) == []

    for run_id, offered in (("add", definitions), ("remove", []), ("still-empty", []), ("restore", definitions)):
        await tape.record_chat(
            run_id=run_id, system_prompt=None, new_messages=[], response_text=None, tool_definitions=offered
        )

    entries = await tape.search(tape.query().kinds("tool_definitions"))
    assert [(entry.meta["run_id"], entry.payload["definitions"]) for entry in entries] == [
        ("add", definitions),
        ("remove", []),
        ("restore", definitions),
    ]
    assert all("context" not in entry.meta for entry in entries)


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [True, False], ids=["legacy", "with-tool-definitions"])
async def test_tool_replay_and_usage_survive_fork_and_reload(tmp_path: Path, legacy: bool) -> None:
    root = Tape(AsyncTapeStoreAdapter(FileTapeStore(tmp_path)), default_tape_context()).scoped("turn")
    call = republic.ToolCall("call-1", "inspect", "{}")
    definitions = [{"type": "function", "name": "inspect", "description": "List files", "parameters": {}}]
    usage = {"input_tokens": 8, "cached_tokens": 2, "total_tokens": 10}
    extra = {} if legacy else {"tool_definitions": definitions}
    async with root.fork_tape() as fork:
        await fork.ensure_bootstrap_anchor()
        await fork.record_chat(
            run_id="run",
            system_prompt=None,
            new_messages=[republic.user("Look.")],
            response_text=None,
            tool_calls=[{"id": call.id, "name": call.name, "arguments": "{}"}],
            tool_results=["files"],
            usage=usage,
            **extra,
        )
        messages = await fork.read_messages()
        assert messages == [
            republic.user("Look."),
            republic.assistant("", tool_calls=[call]),
            republic.tool(call, "files"),
        ]

    reopened = Tape(AsyncTapeStoreAdapter(FileTapeStore(tmp_path)), default_tape_context()).scoped("turn")
    assert await reopened.read_messages() == messages
    recorded = await reopened.search(reopened.query().kinds("tool_definitions"))
    assert [entry.payload["definitions"] for entry in recorded] == ([] if legacy else [definitions])
    info = await reopened.info()
    assert info.last_token_usage == 10
    assert info.last_token_cache_hit_rate == 0.25


@pytest.mark.asyncio
async def test_chat_completions_tool_calls_from_older_tapes_replay_with_their_results(tmp_path: Path) -> None:
    store = InMemoryTapeStore()
    tape = Tape(AsyncTapeStoreAdapter(store), default_tape_context()).scoped("test-tape")
    await tape.ensure_bootstrap_anchor()
    calls = [
        {"id": "call-1", "type": "function", "function": {"name": "fs_read", "arguments": '{"path": "a.txt"}'}},
        {"id": "call-2", "type": "function", "function": {"name": "tape_info", "arguments": {}}},
    ]
    store.append("test-tape", TapeEntry.tool_call(calls, content="Let me look."))
    store.append("test-tape", TapeEntry.tool_result(["hello", {"entries": 3}]))

    read = republic.ToolCall("call-1", "fs_read", '{"path": "a.txt"}')
    info = republic.ToolCall("call-2", "tape_info", "{}")
    assert await tape.read_messages() == [
        republic.assistant("Let me look.", tool_calls=[read, info]),
        republic.tool(read, "hello"),
        republic.tool(info, '{"entries": 3}'),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["", "done"])
async def test_text_only_response_remains_a_standalone_assistant_message(tmp_path: Path, content: str) -> None:
    tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), default_tape_context()).scoped("test-tape")
    await tape.ensure_bootstrap_anchor()
    await tape.record_chat(run_id="run-1", system_prompt=None, new_messages=[], response_text=content)

    assert await tape.read_messages() == [republic.assistant(content)]


@pytest.mark.asyncio
async def test_tape_fork_binds_temporary_fork_store_to_scoped_tape(tmp_path: Path) -> None:
    parent = InMemoryTapeStore()
    root = Tape(AsyncTapeStoreAdapter(parent), TapeContext()).scoped("test-tape")

    async with root.fork_tape(merge_back=True) as forked:
        first_store = forked.store

        assert isinstance(first_store, ForkTapeStore)
        assert first_store is not root.store

        await forked.append_event("step", {"value": 1})
        assert [entry.payload["name"] for entry in parent.read("test-tape") or []] == ["step"]

    assert [entry.payload["name"] for entry in parent.read("test-tape") or []] == ["step"]

    async with root.fork_tape(merge_back=False) as forked:
        second_store = forked.store
        await forked.append_event("step", {"value": 2})

    assert isinstance(second_store, ForkTapeStore)
    assert second_store is not first_store
    assert [entry.payload["data"]["value"] for entry in parent.read("test-tape") or []] == [1]


@pytest.mark.asyncio
async def test_tape_info_reports_last_token_cache_hit_rate(tmp_path: Path) -> None:
    tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext()).scoped("test-tape")
    await tape.record_chat(
        run_id="run-1",
        system_prompt=None,
        new_messages=[],
        response_text=None,
        usage={
            "input_tokens": 80,
            "output_tokens": 20,
            "total_tokens": 100,
            "cached_tokens": 60,
        },
    )

    info = await tape.info()

    assert info.last_token_usage == 100
    assert info.last_token_cache_hit_rate == 0.75


@pytest.mark.asyncio
async def test_tape_info_omits_cache_hit_rate_when_usage_has_no_cache_details(tmp_path: Path) -> None:
    tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext()).scoped("test-tape")
    await tape.record_chat(
        run_id="run-1",
        system_prompt=None,
        new_messages=[],
        response_text=None,
        usage={"input_tokens": 80, "output_tokens": 20, "total_tokens": 100},
    )

    info = await tape.info()

    assert info.last_token_cache_hit_rate is None


@pytest.mark.asyncio
async def test_context_excluded_entries_do_not_reach_custom_context_selectors(tmp_path: Path) -> None:
    def select_events(entries, _context):
        return [
            {"role": "assistant", "content": str(entry.payload.get("name"))}
            for entry in entries
            if entry.kind == "event"
        ]

    tape = Tape(
        AsyncTapeStoreAdapter(InMemoryTapeStore()),
        TapeContext(anchor=None, select=select_events),
    ).scoped("test-tape")
    await tape.append_event("visible", {})
    await tape.append_event("hidden", {}, context=False)

    assert await tape.read_messages() == [{"role": "assistant", "content": "visible"}]


@pytest.mark.asyncio
async def test_new_messages_round_trip_through_the_tape(tmp_path: Path) -> None:
    tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), default_tape_context()).scoped("test-tape")
    await tape.ensure_bootstrap_anchor()
    prompt = republic.user("Describe this.", republic.image(b"png-bytes", media_type="image/png"))
    await tape.record_chat(run_id="run-1", system_prompt=None, new_messages=[prompt], response_text="A picture.")

    assert await tape.read_messages() == [prompt, republic.assistant("A picture.")]


def test_legacy_payloads_convert_to_republic_messages() -> None:
    call = republic.ToolCall("call-1", "inspect", "{}")
    payloads = [
        {
            "role": "user",
            "content": [{"type": "image", "url": "data:image/png;base64,cG5n", "media_type": "image/png"}],
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call-1", "name": "inspect", "arguments": "{}"}],
            "reasoning": "Look first.",
            "provider_data": [{"api_format": "responses", "payload": {"type": "reasoning"}}],
        },
        {"role": "tool", "tool_call_id": "call-1", "content": {"files": 2}},
    ]

    assert to_messages(payloads) == [
        republic.user(republic.Image("image/png", data=b"png")),
        republic.Message(
            "assistant",
            (
                republic.Text(""),
                republic.Reasoning("Look first."),
                republic.ProviderData("responses", {"type": "reasoning"}),
            ),
            tool_calls=(call,),
        ),
        republic.tool(call, '{"files": 2}'),
    ]


@pytest.mark.asyncio
async def test_default_context_answers_tool_calls_left_without_results() -> None:
    store = InMemoryTapeStore()
    tape = Tape(AsyncTapeStoreAdapter(store), default_tape_context()).scoped("test-tape")
    await tape.ensure_bootstrap_anchor()
    store.append(tape.name, TapeEntry.message({"role": "user", "content": "list files"}))
    store.append(tape.name, TapeEntry.tool_call([{"id": "c1", "name": "bash", "arguments": "{}"}]))
    store.append(tape.name, TapeEntry.message({"role": "user", "content": "are you there?"}))

    messages = await tape.read_messages()

    assert [message.role for message in messages] == ["user", "assistant", "tool", "user"]
    assert messages[2].tool_call is not None
    assert messages[2].tool_call.id == "c1"
    assert messages[2].is_error


@pytest.mark.asyncio
async def test_default_context_keeps_tool_results_next_to_their_calls_when_runs_interleave() -> None:
    store = InMemoryTapeStore()
    tape = Tape(AsyncTapeStoreAdapter(store), default_tape_context()).scoped("test-tape")
    await tape.ensure_bootstrap_anchor()
    store.append(tape.name, TapeEntry.tool_call([{"id": "c1", "name": "bash", "arguments": "{}"}], run_id="a"))
    store.append(tape.name, TapeEntry.message({"role": "user", "content": "from another run"}, run_id="b"))
    store.append(tape.name, TapeEntry.tool_result(["listing"], run_id="a"))

    messages = await tape.read_messages()

    assert [message.role for message in messages] == ["assistant", "tool", "user"]
    assert messages[1].text == "listing"
    assert not messages[1].is_error
