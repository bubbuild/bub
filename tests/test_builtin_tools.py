from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import republic

import bub.builtin.tools as builtin_tools
from bub.builtin.settings import AgentSettings
from bub.builtin.shell_manager import ShellManager
from bub.builtin.tools import (
    bash,
    bash_output,
    fs_read,
    kill_bash,
    quit_tool,
    render_tools_prompt,
    resolve_tool_names,
    set_model,
    set_reasoning_effort,
    tape_info,
)
from bub.core.store import AsyncTapeStoreAdapter, InMemoryTapeStore
from bub.core.tape import Tape, TapeContext
from bub.core.tools import Tool, ToolContext, ToolExecutor, is_content_result, result_content, tool
from bub.errors import ErrorKind


def _tool_context(tmp_path, **state) -> ToolContext:
    tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext()).scoped("test-tape")
    return ToolContext(tape=tape, run_id="test-run", state={"_runtime_workspace": str(tmp_path), **state})


def _python_shell(code: str) -> str:
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"


def _shell_id(result: str) -> str:
    return result.split("shell_id: ", 1)[1].splitlines()[0].strip()


@pytest.mark.asyncio
async def test_tape_info_formats_token_cache_hit_rate(tmp_path) -> None:
    context = _tool_context(tmp_path)
    await context.tape.record_chat(
        run_id="run-1",
        system_prompt=None,
        new_messages=[],
        response_text=None,
        usage={
            "input_tokens": 8,
            "output_tokens": 2,
            "total_tokens": 10,
            "cached_tokens": 3,
        },
    )

    result = await tape_info.run(context=context)

    assert result["last_token_cache_hit_rate"] == 0.375
    assert "last_token_cache_hit_rate: 37.50%" in tape_info.render(result)


def test_render_tools_prompt_renders_available_tools_block() -> None:
    first_name = "tests.prompt_one"
    second_name = "tests.prompt_two"

    @tool(name=first_name, description="First tool")
    def prompt_one() -> str:
        return "one"

    @tool(name=second_name)
    def prompt_two() -> str:
        return "two"

    rendered = render_tools_prompt([prompt_one, prompt_two])

    assert rendered == "<available_tools>\n- tests_prompt_one(): First tool\n- tests_prompt_two()\n</available_tools>"


def test_render_tools_prompt_includes_model_name_and_parameter_signature() -> None:
    tool_name = "tests.prompt_signature"

    @tool(name=tool_name, description="Read a file")
    def prompt_signature(path: str, offset: int = 0) -> str:
        return f"{path}:{offset}"

    rendered = render_tools_prompt([prompt_signature])

    assert rendered == "<available_tools>\n- tests_prompt_signature(path, offset?): Read a file\n</available_tools>"


def test_render_tools_prompt_returns_empty_string_for_empty_input() -> None:
    assert render_tools_prompt([]) == ""


def test_render_tools_prompt_excludes_command_tools() -> None:
    internal_tool = Tool(name="tests.internal", handler=lambda: None, exposure="command")

    assert render_tools_prompt([internal_tool]) == ""


def test_resolve_tool_names_accepts_runtime_names_and_model_aliases() -> None:
    dotted_name = "tests.resolve_alias"
    underscored_name = "tests_with_underscore"
    excluded_name = "tests.excluded_tool"
    names = [dotted_name, underscored_name, excluded_name]
    assert resolve_tool_names(
        [" tests_resolve_alias ", " tests_with_underscore "], exclude={" tests_excluded_tool "}, all_names=names
    ) == {
        dotted_name,
        underscored_name,
    }
    assert resolve_tool_names(None, exclude={" tests_resolve_alias "}, all_names=names) == {
        underscored_name,
        excluded_name,
    }
    assert excluded_name not in resolve_tool_names(None, exclude={" tests_excluded_tool "}, all_names=names)


def test_resolve_tool_names_rejects_unknown_names() -> None:
    with pytest.raises(ValueError, match="tests_missing_tool"):
        resolve_tool_names([" tests_missing_tool "], all_names=())

    with pytest.raises(ValueError, match="tests_missing_tool"):
        resolve_tool_names(None, exclude={" tests_missing_tool "}, all_names=())


def test_set_model_takes_context() -> None:
    tool_obj = set_model
    assert tool_obj.context is True
    assert tool_obj.parameters == {
        "type": "object",
        "properties": {"model_id": {"type": "string"}},
        "required": ["model_id"],
    }


@pytest.mark.asyncio
async def test_set_model_writes_model_into_state_and_records_on_tape(tmp_path) -> None:
    context = _tool_context(tmp_path)
    assert "model" not in context.state

    result = await set_model.run(model_id="openai:gpt-4o", context=context)

    assert context.state["model"] == "openai:gpt-4o"
    assert result == "Session model set to openai:gpt-4o (applies from the next turn)."
    # The switch is also persisted as a `model_switch` event on the session
    # tape, which load_state recovers on the next turn / after restart.
    entries = list(await context.tape.store.fetch_all(context.tape.query().kinds("event")))
    switches = [entry for entry in entries if entry.kind == "event" and entry.payload.get("name") == "model_switch"]
    assert len(switches) == 1
    assert switches[0].payload.get("data") == {"model": "openai:gpt-4o"}


@pytest.mark.asyncio
async def test_set_model_overwrites_previous_model(tmp_path) -> None:
    context = _tool_context(tmp_path, model="openai:gpt-4o")

    await set_model.run(model_id="anthropic:claude-3", context=context)

    assert context.state["model"] == "anthropic:claude-3"


def test_set_reasoning_effort_is_a_builtin_command_tool() -> None:
    assert set_reasoning_effort in builtin_tools.TOOLS
    assert set_reasoning_effort.context is True
    assert set_reasoning_effort.exposure == "command"
    assert set_reasoning_effort.parameters == {
        "type": "object",
        "properties": {"reasoning_effort": {"type": "string"}},
        "required": ["reasoning_effort"],
    }


@pytest.mark.asyncio
async def test_set_reasoning_effort_writes_state_and_records_on_tape(tmp_path) -> None:
    context = _tool_context(tmp_path)

    result = await set_reasoning_effort.run(reasoning_effort=" high ", context=context)

    assert context.state["reasoning_effort"] == "high"
    assert result == "Session reasoning effort set to high (applies from the next turn)."
    entries = list(await context.tape.store.fetch_all(context.tape.query().kinds("event")))
    switches = [
        entry for entry in entries if entry.kind == "event" and entry.payload.get("name") == "reasoning_effort_switch"
    ]
    assert len(switches) == 1
    assert switches[0].payload.get("data") == {"reasoning_effort": "high"}


@pytest.mark.asyncio
async def test_set_reasoning_effort_rejects_empty_value(tmp_path) -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        await set_reasoning_effort.run(reasoning_effort="  ", context=_tool_context(tmp_path))


def test_bash_schema_exposes_command_parameter() -> None:
    assert bash.parameters["properties"]["command"]["type"] == "string"
    assert bash.parameters["required"] == ["command"]
    assert "cmd" not in bash.parameters["properties"]


@pytest.mark.asyncio
async def test_bash_returns_stdout_for_foreground_command(tmp_path) -> None:
    result = await bash.run(command=_python_shell("print('hello')"), context=_tool_context(tmp_path))

    assert result == "hello"


@pytest.mark.asyncio
async def test_foreground_bash_releases_shell_from_shell_manager(tmp_path, monkeypatch) -> None:
    manager = ShellManager()
    monkeypatch.setattr(builtin_tools, "shell_manager", manager)

    result = await bash.run(command=_python_shell("print('hello')"), context=_tool_context(tmp_path))

    assert result == "hello"
    assert manager._shells == {}


@pytest.mark.asyncio
async def test_foreground_bash_releases_shell_when_command_fails(tmp_path, monkeypatch) -> None:
    manager = ShellManager()
    monkeypatch.setattr(builtin_tools, "shell_manager", manager)

    with pytest.raises(RuntimeError, match="command exited with code"):
        await bash.run(command=_python_shell("import sys; sys.exit(2)"), context=_tool_context(tmp_path))

    assert manager._shells == {}


@pytest.mark.asyncio
async def test_foreground_bash_terminates_shell_when_cancelled(tmp_path, monkeypatch) -> None:
    manager = ShellManager()
    monkeypatch.setattr(builtin_tools, "shell_manager", manager)

    task = asyncio.create_task(
        bash.run(
            command=_python_shell("import time; time.sleep(10)"),
            context=_tool_context(tmp_path, session_id="session:target"),
        )
    )
    await asyncio.sleep(0.1)

    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    assert manager._shells == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(("configured", "explicit", "expected"), [(None, None, 120), (45, None, 45), (45, 7, 7)])
async def test_bash_foreground_timeout_precedence(
    tmp_path: Path, configured: int | None, explicit: int | None, expected: int
) -> None:
    context = _tool_context(tmp_path)
    if configured is not None:
        context.state["_runtime_agent"] = SimpleNamespace(settings=AgentSettings(bash_timeout_seconds=configured))

    with patch("asyncio.timeout", wraps=asyncio.timeout) as timeout:
        await bash.run(command="echo done", timeout_seconds=explicit, context=context)

    timeout.assert_called_once_with(expected)


@pytest.mark.asyncio
async def test_background_bash_ignores_timeout_seconds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = ShellManager()
    monkeypatch.setattr(builtin_tools, "shell_manager", manager)

    started = await bash.run(
        command=_python_shell("print('ok')"),
        background=True,
        timeout_seconds=0,
        context=_tool_context(tmp_path),
    )
    await kill_bash.run(shell_id=_shell_id(started))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output", "tail"),
    [
        pytest.param("old\n" * 10 + "new\n" * 20, "new\n" * 20, id="line-limit"),
        pytest.param("x" * 2000 + "\nlast", "last", id="char-limit"),
    ],
)
async def test_bash_timeout_bounds_output_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str, tail: str
) -> None:
    manager = AsyncMock(spec=ShellManager)
    manager.start.return_value = SimpleNamespace(shell_id="test", termination_task=None, output=output)
    manager.wait_closed.side_effect = TimeoutError
    monkeypatch.setattr(builtin_tools, "shell_manager", manager)

    result = await bash.run(command="build", context=_tool_context(tmp_path))

    assert result == (
        "command timed out after 120 seconds; continuing in background\nshell_id: test\n"
        f"output_chars: {len(output)}\noutput_tail:\n{tail}"
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
@pytest.mark.asyncio
@pytest.mark.parametrize("shell_exits", [False, True])
@pytest.mark.parametrize("ignore_term", [False, True])
async def test_timed_out_bash_keeps_descendants_until_killed(tmp_path, monkeypatch, shell_exits, ignore_term) -> None:
    manager = ShellManager()
    monkeypatch.setattr(builtin_tools, "shell_manager", manager)
    monkeypatch.setattr(manager, "TERMINATE_TIMEOUT", 0.2)
    pid_file = tmp_path / "child.pid"
    code = (
        "import os, signal, time; from pathlib import Path; "
        + ("signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignore_term else "")
        + f"Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(30)"
    )
    command = f"{_python_shell(code)} & " + ("exit 0" if shell_exits else "wait")
    try:
        async with asyncio.timeout(5):
            result = await bash.run(command=command, timeout_seconds=1, context=_tool_context(tmp_path))
        shell_id = _shell_id(result)
        assert result == f"command timed out after 1 seconds; continuing in background\nshell_id: {shell_id}"
        shell = manager.get(shell_id)
        assert all(not task.cancelled() for task in shell.read_tasks)
        pid = int(pid_file.read_text())
        os.kill(pid, 0)
        await kill_bash.run(shell_id=shell_id)
        assert manager._shells == {}
        # An orphan can briefly remain a zombie until the OS reaps it.
        ps = shutil.which("ps")
        assert ps is not None
        status = subprocess.run([ps, "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
        assert not status.stdout.strip() or status.stdout.strip().startswith("Z")
    finally:
        await asyncio.gather(*(manager.terminate(shell_id) for shell_id in list(manager._shells)))
        if pid_file.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)


@pytest.mark.asyncio
async def test_timed_out_bash_preserves_output_and_completes_in_background(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ShellManager()
    monkeypatch.setattr(builtin_tools, "shell_manager", manager)
    gate = tmp_path / "continue"
    command = _python_shell(
        "import sys, time\n"
        "from pathlib import Path\n"
        "print('before timeout', flush=True)\n"
        f"while not Path({str(gate)!r}).exists():\n"
        "    time.sleep(0.01)\n"
        "print('after timeout', flush=True)\n"
        "print('stderr after timeout', file=sys.stderr, flush=True)\n"
    )
    try:
        result = await bash.run(
            command=command, timeout_seconds=1, context=_tool_context(tmp_path, session_id="session:target")
        )
        shell_id = _shell_id(result)
        assert result == (
            f"command timed out after 1 seconds; continuing in background\nshell_id: {shell_id}\n"
            "output_chars: 15\noutput_tail:\nbefore timeout\n"
        )
        shell = manager.get(shell_id)
        assert shell.returncode is None
        assert shell.session_id == "session:target"
        output = await bash_output.run(shell_id=shell_id)
        assert output == (
            f"id: {shell_id}\nstatus: running\nexit_code: null\n"
            "range: 0-15/15\nnext_offset: 15\neof: false\noutput:\nbefore timeout"
        )

        gate.touch()
        async with asyncio.timeout(5):
            await shell.process.wait()
            await asyncio.gather(*shell.read_tasks)
        output = await bash_output.run(shell_id=shell_id)
        assert "status: exited" in output
        assert "exit_code: 0" in output
        assert "before timeout" in output
        assert "after timeout" in output
        assert "stderr after timeout" in output
        assert manager._shells == {}
    finally:
        gate.touch()
        await asyncio.gather(*(manager.terminate(shell_id) for shell_id in list(manager._shells)))


@pytest.mark.asyncio
async def test_shell_termination_bounds_output_drain(monkeypatch) -> None:
    manager = ShellManager()
    shell = await manager.start(cmd=_python_shell("pass"), cwd=None)
    await shell.process.wait()
    await asyncio.gather(*shell.read_tasks)
    reader = asyncio.create_task(asyncio.Event().wait())
    shell.read_tasks.append(reader)
    monkeypatch.setattr(manager, "DRAIN_TIMEOUT", 0.01)

    async with asyncio.timeout(2):
        await manager.terminate(shell.shell_id)

    assert reader.cancelled()
    assert manager._shells == {}


@pytest.mark.asyncio
async def test_fs_read_returns_images_as_content(tmp_path, monkeypatch) -> None:
    png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    (tmp_path / "shot.PNG").write_bytes(png)
    (tmp_path / "notes.txt").write_text("line one\nline two", encoding="utf-8")
    executor = ToolExecutor()
    context = _tool_context(tmp_path)

    image_result = await executor.execute(fs_read, {"path": "shot.PNG"}, context=context)
    text_result = await executor.execute(fs_read, {"path": "notes.txt", "offset": 1}, context=context)

    assert is_content_result(image_result)
    assert result_content(image_result) == [
        f"Image shot.PNG (image/png, {len(png)} bytes):",
        republic.image(png, media_type="image/png"),
    ]
    assert text_result == f"path: {tmp_path / 'notes.txt'}\nlines: 1-1/2\neof: true\ncontent:\nline two"

    monkeypatch.setattr(builtin_tools, "MAX_IMAGE_BYTES", len(png) - 1)
    result = await executor.execute_many([(fs_read, {"path": "shot.PNG"})], context=context)
    assert result.error is not None
    assert "image is too large to show" in result.error.details["error"]


@pytest.mark.asyncio
async def test_bash_non_zero_exit_is_returned_as_tool_error(tmp_path) -> None:
    command = _python_shell("import sys; print('boom'); sys.exit(7)")
    executor = ToolExecutor()

    result = await executor.execute_many([(bash, {"command": command})], context=_tool_context(tmp_path))

    assert result.error is not None
    assert result.error.kind is ErrorKind.TOOL
    assert len(result.tool_results) == 1
    tool_result = result.tool_results[0]
    assert tool_result is result.error
    assert tool_result.message == "Tool 'bash' execution failed."
    assert tool_result.details is not None
    error_detail = tool_result.details["error"]
    assert "command exited with code 7" in error_detail
    assert "boom" in error_detail


@pytest.mark.asyncio
async def test_background_bash_exposes_output_via_bash_output(tmp_path) -> None:
    command = _python_shell(
        "import sys, time; print('start'); sys.stdout.flush(); time.sleep(0.2); print('done'); sys.stdout.flush()"
    )

    started = await bash.run(command=command, background=True, context=_tool_context(tmp_path))
    shell_id = _shell_id(started)

    await asyncio.sleep(0.35)
    output = await bash_output.run(shell_id=shell_id)

    assert output.startswith(f"id: {shell_id}\nstatus: exited\n")
    assert "exit_code: 0" in output
    assert "start" in output
    assert "done" in output


@pytest.mark.asyncio
async def test_bash_output_pages_through_a_finished_background_shell(tmp_path, monkeypatch) -> None:
    manager = ShellManager()
    monkeypatch.setattr(builtin_tools, "shell_manager", manager)
    started = await bash.run(
        command=_python_shell("print('first'); print('second')"), background=True, context=_tool_context(tmp_path)
    )
    shell_id = _shell_id(started)
    shell = manager.get(shell_id)
    async with asyncio.timeout(5):
        await shell.process.wait()
        await asyncio.gather(*shell.read_tasks)

    first = await bash_output.run(shell_id=shell_id, limit=6)
    assert first.endswith("range: 0-6/13\nnext_offset: 6\neof: false\noutput:\nfirst")
    rest = await bash_output.run(shell_id=shell_id, offset=6)
    assert "status: exited" in rest
    assert rest.endswith("range: 6-13/13\nnext_offset: 13\neof: true\noutput:\nsecond")
    assert manager._shells == {}


@pytest.mark.asyncio
async def test_kill_bash_terminates_background_process_and_releases_shell(tmp_path) -> None:
    started = await bash.run(
        command=_python_shell("import time; time.sleep(10)"),
        background=True,
        context=_tool_context(tmp_path),
    )
    shell_id = _shell_id(started)

    killed = await kill_bash.run(shell_id=shell_id)

    assert killed.startswith(f"id: {shell_id}\nstatus: exited\nexit_code: ")
    assert "exit_code: null" not in killed
    with pytest.raises(KeyError, match="unknown shell id"):
        await bash_output.run(shell_id=shell_id)


@pytest.mark.asyncio
async def test_kill_bash_returns_status_when_process_already_finished(tmp_path) -> None:
    started = await bash.run(
        command=_python_shell("print('done')"),
        background=True,
        context=_tool_context(tmp_path),
    )
    shell_id = _shell_id(started)

    await asyncio.sleep(0.1)
    result = await kill_bash.run(shell_id=shell_id)

    assert result == f"id: {shell_id}\nstatus: exited\nexit_code: 0"


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [True, False])
async def test_quit_tool_terminates_background_shells_for_current_session(tmp_path, monkeypatch, background) -> None:
    manager = ShellManager()
    monkeypatch.setattr(builtin_tools, "shell_manager", manager)

    target_started = await bash.run(
        command=_python_shell("import time; time.sleep(10)"),
        background=background,
        timeout_seconds=1,
        context=_tool_context(tmp_path, session_id="session:target"),
    )
    target_shell_id = _shell_id(target_started)
    other_started = await bash.run(
        command=_python_shell("import time; time.sleep(10)"),
        background=True,
        context=_tool_context(tmp_path, session_id="session:other"),
    )
    other_shell_id = _shell_id(other_started)

    class FakeFramework:
        def __init__(self) -> None:
            self.quit_sessions: list[str] = []

        async def quit_via_channel_router(self, session_id: str) -> None:
            self.quit_sessions.append(session_id)

    framework = FakeFramework()
    context = _tool_context(
        tmp_path,
        session_id="session:target",
        _runtime_agent=SimpleNamespace(framework=framework),
    )

    result = await quit_tool.run(context=context)

    assert result == "Session tasks stopped."
    assert framework.quit_sessions == ["session:target"]
    with pytest.raises(KeyError, match="unknown shell id"):
        await bash_output.run(shell_id=target_shell_id)
    assert manager.get(other_shell_id).returncode is None

    await kill_bash.run(shell_id=other_shell_id)


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_bash_cleanup_does_not_return_a_released_shell_id_or_mask_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    manager = ShellManager()
    monkeypatch.setattr(builtin_tools, "shell_manager", manager)
    monkeypatch.setattr(manager, "TERMINATE_TIMEOUT", 1.2)
    pid_file = tmp_path / "child.pid"
    child = _python_shell(
        "import os, signal, time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(30)"
    )
    wait_ready = _python_shell(
        f"import time; from pathlib import Path\nwhile not Path({str(pid_file)!r}).exists(): time.sleep(0.01)"
    )
    task = asyncio.create_task(
        bash.run(command=f"{child} >/dev/null 2>&1 & {wait_ready}", timeout_seconds=1, context=_tool_context(tmp_path))
    )
    try:
        if cancel:
            async with asyncio.timeout(5):
                while not manager._shells or not next(iter(manager._shells.values())).termination_task:
                    await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert await task == "(no output)"
        assert manager._shells == {}
    finally:
        if pid_file.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
        await asyncio.gather(task, return_exceptions=True)
        for shell_id in list(manager._shells):
            await manager.terminate(shell_id)
