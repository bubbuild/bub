from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pluggy
import pytest
import republic

from bub.builtin.archive import reset_tape
from bub.builtin.hook_impl import BuiltinImpl
from bub.builtin.settings import AgentSettings
from bub.builtin.spill import (
    SPILL_READ_MODEL_NAME,
    SPILL_READ_TOOL_NAME,
    SPILL_SIDECAR_NAME,
    SpillSettings,
    SpillStore,
    spill_read,
)
from bub.builtin.tools import render_tools_prompt
from bub.core.context import default_tape_context
from bub.core.events import EventBus, ToolCallFinished
from bub.core.store import AsyncTapeStoreAdapter, FileTapeStore, InMemoryTapeStore, TapeStore
from bub.core.tape import Tape
from bub.core.tools import Tool, ToolContext, ToolExecutor, model_tools
from bub.errors import BubError, ErrorKind
from bub.hooks import BUB_HOOK_NAMESPACE, BubHookSpecs, hookimpl
from bub.hooks.interception import PluginAgentHooks, ToolCall, ToolCallResult
from bub.hooks.runtime import HookRuntime
from tests.model_fakes import ProviderService, StepRunner


def _spill_events() -> EventBus:
    async def spill(event: ToolCallFinished) -> None:
        await BuiltinImpl.after_tool_call(None, event.call, event.result, event.state)  # type: ignore[arg-type]

    events = EventBus()
    events.on(ToolCallFinished, spill)
    return events


def _spill_executor() -> ToolExecutor:
    return ToolExecutor(_spill_events())


def _spill_context(*, tape: Tape, run_id: str | None = None, code_mode: bool = False) -> ToolContext:
    return ToolContext(
        tape=tape,
        run_id=run_id,
        code_mode=code_mode,
        state={"_runtime_tool_names": (SPILL_READ_MODEL_NAME,)},
    )


def _handle_from_ref(ref: str) -> str:
    return ref.split("handle: ", 1)[1].split("]", 1)[0]


def _page_content(page: str) -> str:
    return page.split("content:\n", 1)[1]


def _page_field(page: str, name: str) -> str:
    prefix = f"{name}: "
    return next(line.removeprefix(prefix) for line in page.splitlines() if line.startswith(prefix))


def _root_tape(tmp_path: Path, store: TapeStore, *, threshold: int = 1) -> Tape:
    spill = SpillStore(SpillSettings(threshold=threshold))
    return Tape(AsyncTapeStoreAdapter(store), default_tape_context(), sidecars=(spill,)).scoped("session")


async def _read_page(
    context: ToolContext,
    handle: str,
    *,
    cursor: int = 0,
    count: int = 1,
    from_end: bool = False,
) -> str:
    execution = await _spill_executor().execute_many(
        [(spill_read, {"handle": handle, "cursor": cursor, "count": count, "from_end": from_end})],
        context=context,
    )
    page = execution.tool_results[0]
    assert isinstance(page, str)
    return page


@pytest.mark.asyncio
async def test_oversized_result_is_bounded_and_readable_across_merge(tmp_path: Path) -> None:
    parent = FileTapeStore(tmp_path / "tapes")
    root = _root_tape(tmp_path, parent, threshold=4096)
    output = ("alpha🙂beta\n" * 5000) + "the-end"

    async with root.fork_tape() as tape:
        context = _spill_context(tape=tape, run_id="run-1")
        tool = Tool(name="large", handler=lambda: output)
        execution = await _spill_executor().execute_many([(tool, {})], context=context)

        ref = execution.tool_results[0]
        assert isinstance(ref, str)
        handle = _handle_from_ref(ref)
        header, hint, preview = ref.split("\n", 2)
        assert header == f"[tool output spilled: 70,007 bytes, 5,001 lines in 5 chunks; handle: {handle}]"
        assert "from_end=True for tail" in hint
        assert preview == (
            "alpha🙂beta\n" * 120
            + "...[51,007 chars omitted (lines 121-4757 of 5001)]...\n"
            + "alpha🙂beta\n" * 243
            + "the-end"
        )

        cursor = 0
        restored: list[str] = []
        while True:
            page = await _read_page(context, handle, cursor=cursor, count=2)
            restored.append(_page_content(page))
            if _page_field(page, "complete") == "true":
                break
            cursor = int(_page_field(page, "next_cursor"))

        assert "".join(restored) == output

        tail = await _read_page(context, handle, from_end=True)
        assert tail.startswith("[spilled tool result: 70,007 bytes, 5,001 lines, 5 chunks]\n")
        assert _page_content(tail).endswith("the-end")

        await tape.record_chat(
            run_id="run-1",
            system_prompt=None,
            new_messages=[],
            response_text=None,
            tool_calls=[{"id": "call-1", "name": "large", "arguments": "{}"}],
            tool_results=execution.tool_results,
        )
        request_messages = await tape.read_messages()
        request_body = json.dumps([message.to_dict() for message in request_messages], ensure_ascii=False)
        assert handle in request_body
        assert output not in request_body

    persisted_context = _spill_context(tape=root, run_id="run-2")
    persisted = await _read_page(persisted_context, handle)
    assert _page_content(persisted) == restored[0][: len(_page_content(persisted))]


@pytest.mark.parametrize(
    ("output", "preview_chars", "tail_ratio", "expected"),
    [
        ("one\ntwo\nthree\nfour\nfive", 12, 0.5, "one\n...[15 chars omitted (lines 2-4 of 5)]...\nfive"),
        ("one\ntwo\nthree\nfour\nfive", 12, 1.0, "...[14 chars omitted (lines 1-3 of 5)]...\nfour\nfive"),
        ("one\ntwo\nthree\n", 0, 0.5, "...[14 chars omitted (lines 1-3 of 3)]..."),
        ("🙂" * 10_000, 100, 0.75, "🙂🙂🙂\n...[9,988 chars omitted]...\n" + "🙂" * 9),
    ],
    ids=["whole-lines", "tail-only", "marker-only", "clamped-unicode"],
)
@pytest.mark.asyncio
async def test_configured_preview_is_capped_at_the_spill_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str, preview_chars: int, tail_ratio: float, expected: str
) -> None:
    monkeypatch.setenv("BUB_SPILL_PREVIEW_CHARS", str(preview_chars))
    monkeypatch.setenv("BUB_SPILL_PREVIEW_TAIL_RATIO", str(tail_ratio))
    root = _root_tape(tmp_path, InMemoryTapeStore(), threshold=3)
    execution = await _spill_executor().execute_many(
        [(Tool(name="large", handler=lambda: output), {})], context=_spill_context(tape=root)
    )

    assert execution.tool_results[0].split("\n", 2)[2] == expected


@pytest.mark.asyncio
async def test_spill_configuration_preserves_results_that_should_not_be_spilled(tmp_path: Path) -> None:
    parent = InMemoryTapeStore()
    root = _root_tape(tmp_path, parent, threshold=100)

    async with root.fork_tape() as tape:
        context = _spill_context(tape=tape, run_id="run-1")
        small_results = ["tiny", {"value": "tiny"}, ["tiny"]]
        small = await _spill_executor().execute_many(
            [
                (Tool(name=f"small-{index}", handler=lambda result=result: result), {})
                for index, result in enumerate(small_results)
            ],
            context=context,
        )

        assert small.tool_results == ["tiny", '{"value": "tiny"}', '["tiny"]']

        def fail() -> None:
            raise RuntimeError("small failure")

        small_error = await _spill_executor().execute_many([(Tool(name="failing", handler=fail), {})], context=context)
        assert small_error.error is not None
        assert small_error.tool_results[0] is small_error.error
        assert small_error.error.details == {"error": "RuntimeError('small failure')"}

    disabled = _root_tape(tmp_path, parent, threshold=0).scoped("disabled")
    async with disabled.fork_tape() as tape:
        execution = await _spill_executor().execute_many(
            [(Tool(name="large", handler=lambda: "x" * 20_000), {})],
            context=_spill_context(tape=tape, run_id="run-2"),
        )
    assert execution.tool_results == ["x" * 20_000]


@pytest.mark.parametrize("output", [{"value": "x" * 20_000}, ["x" * 20_000]])
@pytest.mark.asyncio
async def test_oversized_structured_result_is_spilled_as_json(tmp_path: Path, output: object) -> None:
    root = _root_tape(tmp_path, InMemoryTapeStore(), threshold=100)

    async with root.fork_tape() as tape:
        context = _spill_context(tape=tape, run_id="run-1")
        execution = await _spill_executor().execute_many(
            [(Tool(name="structured", handler=lambda: output), {})], context=context
        )

        ref = execution.tool_results[0]
        assert isinstance(ref, str)
        assert "tool output spilled" in ref

        handle = _handle_from_ref(ref)
        page = await _read_page(context, handle, count=4)
        assert json.loads(_page_content(page)) == output


@pytest.mark.asyncio
async def test_spill_runs_after_other_result_hooks(tmp_path: Path) -> None:
    class ExpandResult:
        @hookimpl
        def after_tool_call(self, result: ToolCallResult) -> None:
            result.result = {"value": "x" * 20_000}

    plugin_manager = pluggy.PluginManager(BUB_HOOK_NAMESPACE)
    plugin_manager.add_hookspecs(BubHookSpecs)
    plugin_manager.register(BuiltinImpl(None), name="builtin")  # type: ignore[arg-type]
    plugin_manager.register(ExpandResult(), name="expand-result")
    executor = ToolExecutor(PluginAgentHooks(HookRuntime(plugin_manager)).subscribe())
    root = _root_tape(tmp_path, InMemoryTapeStore(), threshold=100)

    async with root.fork_tape() as tape:
        execution = await executor.execute_many(
            [(Tool(name="expanded", handler=lambda: "small"), {})],
            context=_spill_context(tape=tape, run_id="run-1"),
        )

    assert "tool output spilled" in execution.tool_results[0]


@pytest.mark.asyncio
async def test_failure_replaced_by_another_hook_is_not_spilled(tmp_path: Path) -> None:
    replacement = "replacement " * 2000

    class ReplaceFailure:
        @hookimpl
        def after_tool_call(self, result: ToolCallResult) -> None:
            if result.error is not None:
                result.result = replacement

    plugin_manager = pluggy.PluginManager(BUB_HOOK_NAMESPACE)
    plugin_manager.add_hookspecs(BubHookSpecs)
    plugin_manager.register(BuiltinImpl(None), name="builtin")  # type: ignore[arg-type]
    plugin_manager.register(ReplaceFailure(), name="replace-failure")
    executor = ToolExecutor(PluginAgentHooks(HookRuntime(plugin_manager)).subscribe())
    root = _root_tape(tmp_path, InMemoryTapeStore(), threshold=100)

    def fail() -> None:
        raise RuntimeError("large failure" * 2000)

    async with root.fork_tape() as tape:
        context = _spill_context(tape=tape, run_id="run-1")
        context.state["_runtime_tool_names"] = ("bash", SPILL_READ_MODEL_NAME)
        execution = await executor.execute_many([(Tool(name="bash", handler=fail), {})], context=context)

    assert execution.error is not None
    result = execution.tool_results[0]
    assert isinstance(result, BubError)
    assert result.kind is execution.error.kind
    assert result.message == replacement


@pytest.mark.asyncio
async def test_oversized_tool_error_spills_details_and_preserves_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BUB_SPILL_PREVIEW_CHARS", "32")
    monkeypatch.setenv("BUB_SPILL_PREVIEW_TAIL_RATIO", "1")
    root = _root_tape(tmp_path, InMemoryTapeStore(), threshold=100)
    failure = RuntimeError("command exited with code 1\n" + "failure detail " * 2000 + "the end")
    detail = repr(failure)

    def fail() -> None:
        raise failure

    async with root.fork_tape() as tape:
        context = _spill_context(tape=tape, run_id="run-1")
        execution = await _spill_executor().execute_many([(Tool(name="bash", handler=fail), {})], context=context)

        assert execution.error is not None
        assert execution.error.details == {"error": detail}
        result = execution.tool_results[0]
        assert isinstance(result, BubError)
        assert result.kind is execution.error.kind is ErrorKind.TOOL
        assert result.message == execution.error.message == "Tool 'bash' execution failed."
        assert result.details is not None
        ref = result.details["error"]
        assert ref.startswith("[tool output spilled:")
        assert ref.split("\n", 2)[2] == f"...[{len(detail) - 32:,} chars omitted]...\n{detail[-32:]}"
        page = await _read_page(context, _handle_from_ref(ref), count=2)
        assert _page_content(page) == detail


@pytest.mark.asyncio
async def test_spilled_structured_error_preserves_all_fields(tmp_path: Path) -> None:
    root = _root_tape(tmp_path, InMemoryTapeStore(), threshold=100)
    context = _spill_context(tape=root)
    details = {"error": "bad input", "input": "x" * 2000}
    error = BubError(ErrorKind.INVALID_INPUT, "Invalid arguments", details=details)
    execution = await _spill_executor().execute_many([(Tool.failing("invalid", error), {})], context=context)

    result = execution.tool_results[0]
    assert isinstance(result, BubError)
    assert result.kind is error.kind
    assert result.message == error.message
    assert result.details is not None
    page = await _read_page(context, _handle_from_ref(result.details["error"]))
    assert json.loads(_page_content(page)) == details


@pytest.mark.asyncio
async def test_concurrent_spills_on_same_tape_remain_readable(tmp_path: Path) -> None:
    root = _root_tape(tmp_path, InMemoryTapeStore(), threshold=100)
    ok_text = "ok-line\n" * 4500
    failure = RuntimeError("err-line\n" * 4500)

    def fail() -> None:
        raise failure

    async with root.fork_tape() as tape:
        context = _spill_context(tape=tape, run_id="run-1")
        execution = await _spill_executor().execute_many(
            [(Tool(name="bash", handler=lambda: ok_text), {}), (Tool(name="bash", handler=fail), {})],
            context=context,
        )
        ok_ref, err = execution.tool_results
        assert isinstance(ok_ref, str) and isinstance(err, BubError) and err.details is not None
        assert _page_content(await _read_page(context, _handle_from_ref(ok_ref), count=4)) == ok_text
        assert _page_content(await _read_page(context, _handle_from_ref(err.details["error"]), count=4)) == repr(
            failure
        )


@pytest.mark.asyncio
async def test_temporary_fork_discards_spilled_content(tmp_path: Path) -> None:
    parent = InMemoryTapeStore()
    root = _root_tape(tmp_path, parent)

    async with root.fork_tape(merge_back=False) as tape:
        context = _spill_context(tape=tape, run_id="run-1")
        execution = await _spill_executor().execute_many(
            [(Tool(name="large", handler=lambda: "x" * 20_000), {})], context=context
        )
        handle = _handle_from_ref(execution.tool_results[0])
        assert "content:" in await _read_page(context, handle)

    missing = await _read_page(_spill_context(tape=root), handle)
    assert "no spilled tool result" in missing


@pytest.mark.asyncio
async def test_unknown_handle_and_invalid_read_bounds_are_friendly(tmp_path: Path) -> None:
    root = _root_tape(tmp_path, InMemoryTapeStore())
    context = _spill_context(tape=root)

    assert await spill_read.run(handle="missing", context=context) == "[no spilled tool result for handle 'missing']"
    assert await _read_page(context, "missing", cursor=-1) == "`cursor` must be >= 0."
    assert await _read_page(context, "missing", count=0) == "`count` must be >= 1."


def test_spill_read_uses_the_builtin_tool_naming_convention() -> None:
    assert spill_read.name == SPILL_READ_TOOL_NAME == "spill.read"
    assert spill_read.exposure == "direct"
    assert model_tools([spill_read])[0].name == SPILL_READ_MODEL_NAME == "spill_read"
    assert "spill_read(handle, cursor?, count?, from_end?)" in render_tools_prompt([spill_read])


@pytest.mark.asyncio
async def test_tape_archive_preserves_spilled_results_and_clears_the_session(tmp_path: Path) -> None:
    parent = InMemoryTapeStore()
    root = _root_tape(tmp_path, parent)
    sidecar = root.sidecar_tape_name(SPILL_SIDECAR_NAME)
    await root.ensure_bootstrap_anchor()

    async with root.fork_tape() as tape:
        execution = await _spill_executor().execute_many(
            [(Tool(name="large", handler=lambda: "archived output\n" * 5000), {})],
            context=_spill_context(tape=tape, run_id="run-1"),
        )
        ref = execution.tool_results[0]
        assert isinstance(ref, str)
        handle = _handle_from_ref(ref)
        await tape.record_chat(
            run_id="run-1",
            system_prompt=None,
            new_messages=[republic.user("archive this")],
            response_text=None,
            tool_calls=[{"id": "call-1", "name": "large", "arguments": "{}"}],
            tool_results=execution.tool_results,
        )

    result = await reset_tape(root, archive_to=tmp_path)

    main_archive = Path(result.removeprefix("Archived: "))
    spill_archives = list(tmp_path.glob(f"{sidecar}.jsonl.*.bak"))
    assert main_archive.exists()
    assert len(spill_archives) == 1
    assert handle in main_archive.read_text(encoding="utf-8")
    assert handle in spill_archives[0].read_text(encoding="utf-8")
    assert "no spilled tool result" in await _read_page(_spill_context(tape=root), handle)
    events = [entry.payload for entry in await root.store.fetch_all(root.query().kinds("event"))]
    assert [(event["name"], event["data"]["status"]) for event in events if event["name"].startswith("sidecar.")] == [
        ("sidecar.reset", "ok"),
        ("sidecar.archive", "ok"),
    ]


@pytest.mark.asyncio
async def test_code_mode_results_stay_structured_and_are_not_spilled(tmp_path: Path) -> None:
    root = _root_tape(tmp_path, InMemoryTapeStore(), threshold=100)
    output = {"value": "x" * 20_000}

    async with root.fork_tape() as tape:
        context = _spill_context(tape=tape, run_id="run-1", code_mode=True)
        executor = ToolExecutor(_spill_events(), render=False)
        execution = await executor.execute_many(
            [(Tool(name="structured", handler=lambda: output), {})], context=context
        )

    assert execution.tool_results == [output]


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.asyncio
async def test_result_spill_requires_reader_in_current_model_tools(
    tmp_path: Path, provider_transport: ProviderService, fails: bool
) -> None:
    class SpillPlugin:
        @hookimpl(trylast=True)
        async def after_tool_call(self, call: ToolCall, result: ToolCallResult, state: dict[str, Any]) -> None:
            await BuiltinImpl.after_tool_call(self, call, result, state)  # type: ignore[arg-type]

    plugin_manager = pluggy.PluginManager(BUB_HOOK_NAMESPACE)
    plugin_manager.add_hookspecs(BubHookSpecs)
    plugin_manager.register(SpillPlugin())
    runner = StepRunner(
        AgentSettings(model="openai:test", client_args={"api_format": "chat"}),
        hooks=PluginAgentHooks(HookRuntime(plugin_manager)),
    )
    output = "large output " * 2000

    def large() -> str:
        if fails:
            raise RuntimeError(output)
        return output

    for _ in range(3):
        provider_transport.reply_chat(calls=[{"id": "call-large", "name": "large", "arguments": "{}"}])
    root = _root_tape(tmp_path, InMemoryTapeStore(), threshold=100)
    async with root.fork_tape() as tape:
        for reader_available in (False, True, False):
            tools = [Tool(name="large", handler=large)]
            if reader_available:
                tools.append(spill_read)
            events = [
                event
                async for event in runner.run(
                    tape=tape, model="openai:test", tools=model_tools(tools), system_prompt=None, prompt="Run large."
                )
            ]
            result = next(event.data["tool_results"][0] for event in events if event.kind == "tool_result")
            if fails:
                assert isinstance(result, BubError)
                assert result.details is not None
                result = result.details["error"]
            expected = repr(RuntimeError(output)) if fails else output
            if reader_available:
                assert "tool output spilled" in result
                page = await _read_page(_spill_context(tape=tape), _handle_from_ref(result), count=4)
                assert _page_content(page) == expected
            else:
                assert result == expected


@pytest.mark.asyncio
async def test_result_spill_without_tool_availability_keeps_full_output(tmp_path: Path) -> None:
    root = _root_tape(tmp_path, InMemoryTapeStore())
    output = "x" * 20_000
    execution = await _spill_executor().execute_many(
        [(Tool(name="large", handler=lambda: output), {})], context=ToolContext(tape=root)
    )

    assert execution.tool_results == [output]
    assert list(await root.store.fetch_all(root.scoped(root.sidecar_tape_name(SPILL_SIDECAR_NAME)).query())) == []


@pytest.mark.asyncio
async def test_spill_bounds_text_of_content_results_and_keeps_media(tmp_path: Path) -> None:
    import republic

    from bub.core.tools import content_result, result_content

    image = republic.Image("image/png", data=b"png")
    root = _root_tape(tmp_path, InMemoryTapeStore(), threshold=100)

    async with root.fork_tape() as tape:
        execution = await _spill_executor().execute_many(
            [(Tool(name="run_code", handler=lambda: content_result(["x" * 20_000, image])), {})],
            context=_spill_context(tape=tape, run_id="run-1"),
        )

    text, media = result_content(execution.tool_results[0])
    assert "tool output spilled" in text
    assert media == image
