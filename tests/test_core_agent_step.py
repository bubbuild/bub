from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path

import httpx2
import pytest
import republic
from republic.errors import APIStatusError, StreamIncompleteError

from bub.builtin.settings import AgentSettings
from bub.core import Agent
from bub.core.context import default_tape_context
from bub.core.events import ChatFinished, ToolCallStarted
from bub.core.store import AsyncTapeStoreAdapter, FileTapeStore, InMemoryTapeStore
from bub.core.tape import Tape, TapeContext, TapeEntry
from bub.core.tools import Tool
from bub.errors import BubError, ErrorKind
from bub.prompt import to_content
from tests.model_fakes import ProviderService, StepRunner, chat_events, sse, tool_events


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "http_error", "incomplete"])
async def test_model_call_closes_its_owned_client(
    tmp_path: Path, provider_service: ProviderService, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    clients = []
    constructor = httpx2.AsyncClient

    def create_client(**kwargs):
        client = constructor(**kwargs, transport=httpx2.MockTransport(provider_service._respond))
        clients.append(client)
        return client

    monkeypatch.setattr(httpx2, "AsyncClient", create_client)
    error = None
    if outcome == "http_error":
        provider_service.reply(httpx2.Response(401, json={"error": "unauthorized"}))
        error = APIStatusError
    else:
        provider_service.reply(sse(chat_events() if outcome == "success" else chat_events()[:-1]))
        if outcome == "incomplete":
            error = StreamIncompleteError
    runner = StepRunner(AgentSettings(client_args={"api_format": "chat", "max_retries": 0}))
    tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext(anchor=None)).scoped("owned")
    with pytest.raises(error) if error is not None else nullcontext():
        events = [
            event
            async for event in runner.run(tape=tape, model="openai:test", tools=[], system_prompt=None, prompt="hello")
        ]
        assert events[-1].data == {"ok": True, "text": "done"}
    assert len(clients) == 1
    assert clients[0].is_closed


@pytest.mark.asyncio
async def test_unknown_tool_returns_an_error_result(tmp_path: Path, provider_service: ProviderService) -> None:
    provider_service.reply(
        sse(
            tool_events([
                {"index": 0, "id": "call-1", "function": {"name": "missing_tool", "arguments": "{}"}},
            ])
        )
    )
    async with provider_service.client() as client:
        runner = StepRunner(AgentSettings(client_args={"http_client": client, "api_format": "chat"}))
        tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext(anchor=None)).scoped("unknown")
        events = [
            event
            async for event in runner.run(
                tape=tape, model="openai:test", tools=[], system_prompt=None, prompt=to_content("Run the tool.")
            )
        ]
    result = next(event.data["tool_results"][0] for event in events if event.kind == "tool_result")
    assert isinstance(result, BubError)
    assert result.kind == ErrorKind.TOOL
    assert "missing_tool" in result.message
    assert events[-1].kind == "final"


@pytest.mark.asyncio
async def test_tool_result_event_carries_failed_calls_as_bub_errors(provider_service: ProviderService) -> None:
    def fail() -> str:
        raise BubError(ErrorKind.TOOL, "command exited with code 1")

    provider_service.reply(
        sse(
            tool_events([
                {"index": 0, "id": "call-ok", "function": {"name": "ok", "arguments": "{}"}},
                {"index": 1, "id": "call-fail", "function": {"name": "fail", "arguments": "{}"}},
            ])
        )
    )
    tools = [Tool(name="ok", handler=lambda: "done"), Tool(name="fail", handler=fail)]
    async with provider_service.client() as client:
        runner = StepRunner(AgentSettings(client_args={"http_client": client, "api_format": "chat"}))
        tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext(anchor=None)).scoped("errors")
        events = [
            event
            async for event in runner.run(
                tape=tape, model="openai:test", tools=tools, system_prompt=None, prompt=to_content("Run both.")
            )
        ]

    ok, failed = next(event.data["tool_results"] for event in events if event.kind == "tool_result")
    assert ok == "done"
    assert isinstance(failed, BubError)
    assert "command exited with code 1" in failed.message
    [entry] = await tape.store.fetch_all(tape.query().kinds("tool_result"))
    assert entry.payload["results"] == ["done", failed.as_dict()]


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["", "Check byte equality.\nOnly exact equality counts."])
@pytest.mark.parametrize("continuation_prompt", ["Continue.", "", None])
async def test_tool_turn_replays_after_tape_reload(
    tmp_path: Path, provider_service: ProviderService, content: str, continuation_prompt: str | None
) -> None:
    provider_service.reply(
        sse(
            tool_events(
                [
                    {"index": index, "id": f"call-{name}", "function": {"name": name, "arguments": "{}"}}
                    for index, name in enumerate(("inspect", "compare"))
                ],
                text=content,
            )
        )
    )
    provider_service.reply(sse(chat_events("Compared.")))
    tools = [Tool(name="inspect", handler=lambda: "files found"), Tool(name="compare", handler=lambda: "bytes differ")]
    async with provider_service.client() as client:
        runner = StepRunner(AgentSettings(client_args={"http_client": client, "api_format": "chat"}))
        root = Tape(AsyncTapeStoreAdapter(FileTapeStore(tmp_path)), default_tape_context()).scoped("turn")
        async with root.fork_tape() as tape:
            await tape.ensure_bootstrap_anchor()
            events = [
                event
                async for event in runner.run(
                    tape=tape,
                    model="openai:test",
                    tools=tools,
                    system_prompt=None,
                    prompt=to_content("Compare the outputs."),
                )
            ]
        reopened = Tape(AsyncTapeStoreAdapter(FileTapeStore(tmp_path)), default_tape_context()).scoped("turn")
        follow_up = [
            event
            async for event in runner.run(
                tape=reopened,
                model="openai:test",
                tools=tools,
                system_prompt=None,
                prompt=None if continuation_prompt is None else to_content(continuation_prompt),
            )
        ]
    assert next(event.data["tool_results"] for event in events if event.kind == "tool_result") == [
        "files found",
        "bytes differ",
    ]
    messages = provider_service.body()["messages"]
    users = [message["content"] for message in messages if message["role"] == "user"]
    assert users == ["Compare the outputs.", *([continuation_prompt] if continuation_prompt is not None else [])]
    assistant = next(message for message in messages if message["role"] == "assistant")
    assert (assistant.get("content") or "") == content
    assert {call["id"]: call["function"]["name"] for call in assistant["tool_calls"]} == {
        "call-inspect": "inspect",
        "call-compare": "compare",
    }
    assert {message["tool_call_id"]: message["content"] for message in messages if message["role"] == "tool"} == {
        "call-inspect": "files found",
        "call-compare": "bytes differ",
    }
    assert follow_up[-1].data == {"ok": True, "text": "Compared."}


@pytest.mark.asyncio
async def test_continuation_sends_steering_without_a_prompt(tmp_path: Path, provider_service: ProviderService) -> None:
    provider_service.reply(sse(chat_events()))
    async with provider_service.client() as client:
        runner = StepRunner(AgentSettings(client_args={"http_client": client, "api_format": "chat"}))
        tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), default_tape_context()).scoped("steering")
        await tape.ensure_bootstrap_anchor()
        events = [
            event
            async for event in runner.run(
                tape=tape,
                model="openai:test",
                tools=[],
                system_prompt=None,
                prompt=None,
                steering_messages=[["new user direction"]],
            )
        ]
    assert provider_service.body()["messages"] == [{"role": "user", "content": "new user direction"}]
    assert events[-1].data == {"ok": True, "text": "done"}
    assert republic.user("new user direction") in await tape.read_messages()


@pytest.mark.asyncio
async def test_tool_result_without_its_call_in_context_is_still_sent(
    tmp_path: Path, provider_service: ProviderService
) -> None:
    provider_service.reply(sse(chat_events()))
    async with provider_service.client() as client:
        runner = StepRunner(AgentSettings(client_args={"http_client": client, "api_format": "chat"}))
        tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext(anchor=None)).scoped("orphan")
        await tape.store.append(
            tape.name,
            TapeEntry.message({"role": "tool", "tool_call_id": "call-1", "name": "inspect", "content": "Ready"}),
        )
        events = [
            event
            async for event in runner.run(
                tape=tape, model="openai:test", tools=[], system_prompt="Be brief.", prompt=to_content("Continue.")
            )
        ]
    messages = provider_service.body()["messages"]
    assert messages[0] == {"role": "system", "content": "Be brief."}
    assert messages[1]["tool_calls"][0]["id"] == "call-1"
    assert messages[1]["tool_calls"][0]["function"]["name"] == "inspect"
    assert messages[2] == {"role": "tool", "tool_call_id": "call-1", "content": "Ready"}
    assert events[-1].data == {"ok": True, "text": "done"}


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", ["[]", "null", "1", "not json"])
async def test_invalid_tool_arguments_come_back_to_the_model_as_a_failed_result(
    provider_service: ProviderService, arguments: str
) -> None:
    provider_service.reply(
        sse(tool_events([{"index": 0, "id": "call-1", "function": {"name": "inspect", "arguments": arguments}}]))
    )
    provider_service.reply(sse(chat_events("recovered")))
    invoked = []
    store = InMemoryTapeStore()
    async with provider_service.client() as client:
        model = republic.get_model("openai:test", http_client=client, api_format="chat", api_key="test")
        agent = Agent(store=store, tools=[Tool(name="inspect", handler=lambda: invoked.append(True))])
        async with agent.run(["Inspect."], model=model, tape="invalid") as stream:
            events = [event async for event in stream]

    assert not invoked
    assert events[-1].data == {"ok": True, "text": "recovered"}
    [result] = next(event.data["tool_results"] for event in events if event.kind == "tool_result")
    assert isinstance(result, BubError)
    assert result.kind == ErrorKind.INVALID_INPUT
    assert result.details == {"arguments": arguments, "arguments_length": len(arguments), "truncated": False}
    # The call is sent back with arguments any provider accepts, followed by the error.
    assistant, tool = provider_service.body()["messages"][-2:]
    assert assistant["tool_calls"][0]["function"] == {"name": "inspect", "arguments": "{}"}
    assert "Call it again with a JSON object" in tool["content"]


@pytest.mark.asyncio
async def test_tool_arguments_cut_off_at_the_token_limit_say_so(provider_service: ProviderService) -> None:
    cut_off = '{"command": "' + "x" * 2000
    call = {"index": 0, "id": "call-1", "function": {"name": "bash", "arguments": cut_off}}
    provider_service.reply(sse([{"choices": [{"delta": {"tool_calls": [call]}, "finish_reason": "length"}]}, "[DONE]"]))
    async with provider_service.client() as client:
        runner = StepRunner(AgentSettings(client_args={"http_client": client, "api_format": "chat"}))
        tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext(anchor=None)).scoped("cut-off")
        events = [
            event
            async for event in runner.run(
                tape=tape,
                model="openai:test",
                tools=[Tool(name="bash", handler=lambda command: command)],
                system_prompt=None,
                prompt=to_content("Run it."),
            )
        ]

    [result] = next(event.data["tool_results"] for event in events if event.kind == "tool_result")
    assert "output token limit (max_tokens)" in result.message
    assert result.details == {
        "arguments": f"{cut_off[:500]}…{cut_off[-500:]}",
        "arguments_length": len(cut_off),
        "truncated": True,
    }
    [run] = [
        entry for entry in await tape.store.fetch_all(tape.query().kinds("event")) if entry.payload["name"] == "run"
    ]
    assert run.payload["data"]["finish_reason"] == "length"


@pytest.mark.asyncio
async def test_empty_arguments_at_the_token_limit_do_not_run_the_tool(provider_service: ProviderService) -> None:
    calls = [
        {"index": 0, "id": "call-1", "function": {"name": "inspect", "arguments": "{}"}},
        {"index": 1, "id": "call-2", "function": {"name": "inspect", "arguments": ""}},
    ]
    provider_service.reply(sse([{"choices": [{"delta": {"tool_calls": calls}, "finish_reason": "length"}]}, "[DONE]"]))
    invoked = []
    async with provider_service.client() as client:
        runner = StepRunner(AgentSettings(client_args={"http_client": client, "api_format": "chat"}))
        tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext(anchor=None)).scoped("empty")
        events = [
            event
            async for event in runner.run(
                tape=tape,
                model="openai:test",
                tools=[Tool(name="inspect", handler=lambda: invoked.append(True) or "ok")],
                system_prompt=None,
                prompt=to_content("Inspect."),
            )
        ]

    # Only the last call can have been cut off.
    complete, cut_off = next(event.data["tool_results"] for event in events if event.kind == "tool_result")
    assert complete == "ok"
    assert invoked == [True]
    assert "output token limit (max_tokens)" in cut_off.message


@pytest.mark.asyncio
async def test_arguments_that_fail_to_decode_without_a_json_error_come_back_to_the_model(
    provider_service: ProviderService,
) -> None:
    # 5000 digits pass the JSON grammar but exceed Python's integer conversion limit.
    arguments = '{"count": ' + "9" * 5000 + "}"
    provider_service.reply(
        sse(tool_events([{"index": 0, "id": "call-1", "function": {"name": "inspect", "arguments": arguments}}]))
    )
    provider_service.reply(sse(chat_events("recovered")))
    async with provider_service.client() as client:
        model = republic.get_model("openai:test", http_client=client, api_format="chat", api_key="test")
        agent = Agent(tools=[Tool(name="inspect", handler=lambda count: count)])
        async with agent.run(["Inspect."], model=model, tape="digits") as stream:
            events = [event async for event in stream]

    [result] = next(event.data["tool_results"] for event in events if event.kind == "tool_result")
    assert result.kind == ErrorKind.INVALID_INPUT
    assert events[-1].data == {"ok": True, "text": "recovered"}


@pytest.mark.asyncio
async def test_step_failing_after_the_model_answered_is_recorded_without_inventing_results(
    provider_service: ProviderService,
) -> None:
    provider_service.reply_chat(
        "Checking.",
        [
            {"id": "call-1", "name": "inspect", "arguments": "{}"},
            {"id": "call-2", "name": "delete", "arguments": "{}"},
            {"id": "call-3", "name": "inspect", "arguments": "not json"},
        ],
    )
    store = InMemoryTapeStore()

    def broken_handler(event: ToolCallStarted) -> None:
        if event.call.tool == "delete":
            raise RuntimeError("handler broke")

    def broken_recorder(event: ChatFinished) -> None:
        raise ValueError("recorder broke")

    async with provider_service.client() as client:
        model = republic.get_model("openai:test", http_client=client, api_format="chat", api_key="test")
        agent = Agent(
            store=store,
            tools=[Tool(name="inspect", handler=lambda: "ok"), Tool(name="delete", handler=lambda: "deleted")],
        )
        agent.events.on(ToolCallStarted, broken_handler)
        agent.events.on(ChatFinished, broken_recorder)
        # The step's own error is raised, not one from recording it.
        with pytest.raises(RuntimeError, match="handler broke"):
            async with agent.run(["Inspect."], model=model, tape="failed") as stream:
                _ = [event async for event in stream]

    entries = {entry.kind: entry.payload for entry in store.read("failed") or [] if entry.kind != "event"}
    assert entries["message"] == {"role": "user", "content": "Inspect."}
    assert [call["arguments"] for call in entries["tool_call"]["calls"]] == ["{}", "{}", "{}"]
    # The call that succeeded is not recorded as failed with the other call's error.
    ran, broke, invalid = entries["tool_result"]["results"]
    assert ran == broke == invalid
    assert ran["message"].startswith("The outcome of this call is unknown")
    assert "handler broke" in ran["message"]
    assert entries["error"] == {"kind": "unknown", "message": "handler broke"}
    [run] = [entry.payload["data"] for entry in store.read("failed") or [] if entry.payload.get("name") == "run"]
    assert run["status"] == "error"
    assert run["finish_reason"] == "tool_calls"
    assert run["usage"]["output_tokens"] == 2


@pytest.mark.asyncio
async def test_streaming_reports_usage_and_records_it_in_tape(
    tmp_path: Path, provider_service: ProviderService
) -> None:
    provider_service.reply(sse(chat_events()))
    async with provider_service.client() as client:
        runner = StepRunner(AgentSettings(max_tokens=100, client_args={"http_client": client, "api_format": "chat"}))
        tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext(anchor=None)).scoped("usage")
        events = [
            event
            async for event in runner.run(
                tape=tape, model="openai:test", tools=[], system_prompt=None, prompt=to_content("hello")
            )
        ]
    assert provider_service.body()["stream_options"] == {"include_usage": True}
    usage = next(event.data for event in events if event.kind == "usage")
    assert usage["usage"]["input_tokens"] == 3
    assert usage["usage"]["output_tokens"] == 2
    assert usage["usage"]["total_tokens"] == 5
    assert usage["elapsed_seconds"] >= 0
    assert events[-1].data == {"ok": True, "text": "done"}
    assert (await tape.info()).last_token_usage == 5


@pytest.mark.asyncio
async def test_streaming_measures_generation_time_without_time_to_first_chunk(
    tmp_path: Path, provider_service: ProviderService
) -> None:
    provider_service.reply(sse(chat_events()))
    async with provider_service.client() as client:
        runner = StepRunner(AgentSettings(max_tokens=100, client_args={"http_client": client, "api_format": "chat"}))
        tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext(anchor=None)).scoped("speed")
        events = [
            event
            async for event in runner.run(
                tape=tape, model="openai:test", tools=[], system_prompt=None, prompt=to_content("hello")
            )
        ]
    usage = next(event.data for event in events if event.kind == "usage")
    assert usage["ttft_seconds"] is not None
    assert usage["ttft_seconds"] >= 0
    assert usage["total_seconds"] >= usage["ttft_seconds"]
    assert usage["elapsed_seconds"] >= 0
    # Generation time starts at the first chunk, so it excludes what the request and prefill took.
    assert usage["elapsed_seconds"] <= usage["total_seconds"] - usage["ttft_seconds"] + 1e-6


@pytest.mark.asyncio
async def test_streaming_without_any_chunk_times_the_whole_call(
    tmp_path: Path, provider_service: ProviderService
) -> None:
    provider_service.reply(
        sse([{"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 0, "total_tokens": 3}}, "[DONE]"])
    )
    async with provider_service.client() as client:
        runner = StepRunner(AgentSettings(max_tokens=100, client_args={"http_client": client, "api_format": "chat"}))
        tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext(anchor=None)).scoped("speed")
        events = [
            event
            async for event in runner.run(
                tape=tape, model="openai:test", tools=[], system_prompt=None, prompt=to_content("hello")
            )
        ]
    usage = next(event.data for event in events if event.kind == "usage")
    assert usage["ttft_seconds"] is None
    assert usage["elapsed_seconds"] == pytest.approx(usage["total_seconds"])


@pytest.mark.asyncio
async def test_anthropic_request_enables_caching_and_generation_options(
    tmp_path: Path, provider_service: ProviderService
) -> None:
    provider_service.reply(
        sse([
            {"type": "message_start", "message": {"id": "test", "usage": {}}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "done"}},
            {"type": "message_stop"},
        ])
    )
    async with provider_service.client() as client:
        runner = StepRunner(
            AgentSettings(max_tokens=100, client_args={"http_client": client}, completion_args={"temperature": 0.2})
        )
        tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext(anchor=None)).scoped("cache")
        events = [
            event
            async for event in runner.run(
                tape=tape, model="anthropic:test", tools=[], system_prompt=None, prompt=to_content("hello")
            )
        ]
    assert provider_service.body()["cache_control"] == {"type": "ephemeral"}
    assert provider_service.body()["temperature"] == 0.2
    assert provider_service.body()["max_tokens"] == 100
    assert events[-1].data == {"ok": True, "text": "done"}


@pytest.mark.asyncio
async def test_session_reasoning_and_runtime_options_override_completion_defaults(
    tmp_path: Path, provider_service: ProviderService
) -> None:
    provider_service.reply(sse(chat_events()))
    async with provider_service.client() as client:
        runner = StepRunner(
            AgentSettings(
                client_args={
                    "http_client": client,
                    "api_format": "chat",
                    "extra_body": {"metadata": {"client": True}},
                },
                completion_args={
                    "reasoning_effort": "low",
                    "tools": [republic.Tool("ignored")],
                    "max_tokens": 1,
                    "extra_body": {"metadata": {"request": True}},
                },
            )
        )
        tape = Tape(
            AsyncTapeStoreAdapter(InMemoryTapeStore()),
            TapeContext(anchor=None, state={"reasoning_effort": "high"}),
        ).scoped("reasoning")
        _ = [
            event
            async for event in runner.run(
                tape=tape, model="openai:test", tools=[], system_prompt=None, prompt=to_content("hello")
            )
        ]
    request = provider_service.body()
    assert request["reasoning_effort"] == "high"
    assert request["model"] == "test"
    assert request["messages"] == [{"role": "user", "content": "hello"}]
    assert request["max_completion_tokens"] == 16384
    assert request["stream"] is True
    assert "tools" not in request
    assert request["metadata"] == {"client": True, "request": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("request_reasoning", [None, "medium"])
async def test_wire_reasoning_follows_republic_extra_body_precedence(
    tmp_path: Path, provider_service: ProviderService, request_reasoning: str | None
) -> None:
    provider_service.reply(sse(chat_events()))
    async with provider_service.client() as client:
        runner = StepRunner(
            AgentSettings(
                client_args={"http_client": client, "api_format": "chat", "extra_body": {"reasoning_effort": "low"}},
                completion_args={"extra_body": {"reasoning_effort": request_reasoning} if request_reasoning else {}},
            )
        )
        tape = Tape(
            AsyncTapeStoreAdapter(InMemoryTapeStore()),
            TapeContext(anchor=None, state={"reasoning_effort": "high"}),
        ).scoped("wire-reasoning")
        _ = [
            event
            async for event in runner.run(
                tape=tape, model="openai:test", tools=[], system_prompt=None, prompt=to_content("hello")
            )
        ]
    assert provider_service.body()["reasoning_effort"] == (request_reasoning or "low")


@pytest.mark.asyncio
async def test_truncated_stream_never_executes_tools(tmp_path: Path, provider_service: ProviderService) -> None:
    provider_service.reply(
        sse([
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "id": "call-1", "function": {"name": "echo", "arguments": "{}"}}
                            ]
                        }
                    }
                ]
            }
        ])
    )
    invoked = []
    async with provider_service.client() as client:
        runner = StepRunner(AgentSettings(client_args={"http_client": client, "api_format": "chat"}))
        tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext(anchor=None)).scoped("truncated")
        with pytest.raises(republic.errors.StreamIncompleteError):
            _ = [
                event
                async for event in runner.run(
                    tape=tape,
                    model="openai:test",
                    tools=[Tool(name="echo", handler=lambda: invoked.append(True))],
                    system_prompt=None,
                    prompt=to_content("hello"),
                )
            ]
    assert not invoked
    assert not await tape.store.fetch_all(tape.query().kinds("tool_call", "tool_result"))


@pytest.mark.asyncio
@pytest.mark.parametrize("next_model", ["google:model-one", "google:model-two", "openai:model-one"])
async def test_provider_state_is_replayed_only_to_its_api_format_after_reload(
    tmp_path: Path, provider_service: ProviderService, next_model: str
) -> None:
    opaque = {"executableCode": {"language": "PYTHON", "code": "1 + 1"}}
    provider_service.reply(
        sse([
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                opaque,
                                {
                                    "functionCall": {"id": "call-1", "name": "lookup", "args": {}},
                                    "thoughtSignature": "signature",
                                },
                            ]
                        },
                        "finishReason": "STOP",
                    }
                ]
            }
        ])
    )
    provider_service.reply(
        sse(
            chat_events()
            if next_model.startswith("openai:")
            else [{"candidates": [{"content": {"parts": [{"text": "done"}]}, "finishReason": "STOP"}]}]
        )
    )
    async with provider_service.client() as client:
        runner = StepRunner(AgentSettings(client_args={"http_client": client}))
        tape = Tape(AsyncTapeStoreAdapter(FileTapeStore(tmp_path)), default_tape_context()).scoped("metadata")
        await tape.ensure_bootstrap_anchor()
        tools = [Tool(name="lookup", handler=lambda: "lookup result")]
        _ = [
            event
            async for event in runner.run(
                tape=tape, model="google:model-one", tools=tools, system_prompt=None, prompt=to_content("lookup")
            )
        ]
        reopened = Tape(AsyncTapeStoreAdapter(FileTapeStore(tmp_path)), default_tape_context()).scoped("metadata")
        if next_model.startswith("openai:"):
            runner.settings.client_args["api_format"] = "chat"
        events = [
            event
            async for event in runner.run(
                tape=reopened, model=next_model, tools=tools, system_prompt=None, prompt=to_content("Continue.")
            )
        ]
    request = json.dumps(provider_service.body())
    assert "lookup result" in request
    assert ("signature" in request) is next_model.startswith("google:")
    assert ("executableCode" in request) is next_model.startswith("google:")
    assert events[-1].data == {"ok": True, "text": "done"}


@pytest.mark.asyncio
async def test_named_tool_choice_is_sent_to_anthropic(tmp_path: Path, provider_service: ProviderService) -> None:
    provider_service.reply(
        sse([
            {"type": "message_start", "message": {"id": "test", "usage": {}}},
            {"type": "message_stop"},
        ])
    )
    async with provider_service.client() as client:
        runner = StepRunner(
            AgentSettings(client_args={"http_client": client}, completion_args={"tool_choice": republic.Tool("echo")})
        )
        tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext(anchor=None)).scoped("choice")
        _ = [
            event
            async for event in runner.run(
                tape=tape,
                model="anthropic:test",
                tools=[Tool(name="echo", handler=lambda: "done")],
                system_prompt=None,
                prompt=to_content("hello"),
            )
        ]
    assert provider_service.body()["tool_choice"] == {"type": "tool", "name": "echo"}


@pytest.mark.asyncio
async def test_record_chat_writes_system_prompt_only_when_it_changes() -> None:
    tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext(anchor=None)).scoped("system")
    for system_prompt in ["Be brief.", "Be brief.", None, "Be verbose.", "Be verbose.", "Be brief."]:
        await tape.record_chat(run_id="run", system_prompt=system_prompt, new_messages=[], response_text="ok")

    entries = list(await tape.store.fetch_all(tape.query().kinds("system")))
    assert [entry.payload["content"] for entry in entries] == ["Be brief.", "Be verbose.", "Be brief."]
