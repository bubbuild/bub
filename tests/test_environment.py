from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import pytest

import bub.builtin.tools as builtin_tools
from bub.builtin.environment import environment_from_state
from bub.builtin.shell_manager import ShellManager
from bub.core.store import AsyncTapeStoreAdapter, InMemoryTapeStore
from bub.core.tape import Tape, TapeContext
from bub.core.tools import ToolContext
from bub.environment import ENVIRONMENT_STATE_KEY, CallTool, Environment, LocalEnvironment, LocalProcess, Process
from bub.framework import BubFramework
from bub.hooks import hookimpl
from bub.program_resume import OSC7577_TOKEN_ENV


class MemoryEnvironment(Environment):
    """An environment whose files live in memory, at POSIX paths under /environment."""

    def __init__(self) -> None:
        self.workspace = "/environment/work"
        self.files: dict[str, str] = {}
        self.closed = False

    async def spawn(
        self, command: str | Sequence[str], *, cwd: str | None = None, env: Mapping[str, str] | None = None
    ) -> Process:
        raise NotImplementedError

    async def run_code(
        self, code: str, *, tools: Sequence[str], call_tool: CallTool, write: Callable[[str], None]
    ) -> None:
        raise NotImplementedError

    async def read_text(self, path: str) -> str:
        try:
            return self.files[path]
        except KeyError:
            raise FileNotFoundError(path) from None

    async def write_text(self, path: str, content: str) -> None:
        self.files[path] = content

    async def close(self) -> None:
        self.closed = True


class RecordingEnvironment(LocalEnvironment):
    def __init__(self, workspace: Path) -> None:
        super().__init__(workspace)
        self.spawned: list[tuple[str | Sequence[str], str | None]] = []

    async def spawn(
        self, command: str | Sequence[str], *, cwd: str | None = None, env: Mapping[str, str] | None = None
    ) -> LocalProcess:
        self.spawned.append((command, cwd))
        return await super().spawn(command, cwd=cwd, env=env)


def _context(tmp_path: Path, environment: Environment) -> ToolContext:
    tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext()).scoped("test-tape")
    return ToolContext(
        tape=tape, run_id="run", state={"_runtime_workspace": str(tmp_path), ENVIRONMENT_STATE_KEY: environment}
    )


@pytest.mark.asyncio
async def test_fs_tools_read_and_write_through_the_session_environment(tmp_path: Path) -> None:
    environment = MemoryEnvironment()
    context = _context(tmp_path, environment)

    assert await builtin_tools.fs_write.run(path="notes/a.txt", content="one\ntwo", context=context) == (
        "wrote: /environment/work/notes/a.txt"
    )
    assert await builtin_tools.fs_edit.run(path="notes/a.txt", old="two", new="three", context=context) == (
        "edited: /environment/work/notes/a.txt"
    )
    assert await builtin_tools.fs_read.run(path="/environment/work/notes/a.txt", offset=1, context=context) == "three"
    assert environment.files == {"/environment/work/notes/a.txt": "one\nthree"}
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_fs_edit_preserves_trailing_newline(tmp_path: Path) -> None:
    environment = MemoryEnvironment()
    context = _context(tmp_path, environment)

    await builtin_tools.fs_write.run(path="a.py", content="x = 1\ny = 2\n", context=context)
    await builtin_tools.fs_edit.run(path="a.py", old="y = 2", new="y = 3", start=1, context=context)

    assert environment.files == {"/environment/work/a.py": "x = 1\ny = 3\n"}


@pytest.mark.asyncio
async def test_fs_edit_matches_an_old_block_with_the_final_newline(tmp_path: Path) -> None:
    context = _context(tmp_path, LocalEnvironment(tmp_path))
    path = tmp_path / "a.py"
    path.write_text("y = 2\ny = 2\n", encoding="utf-8")

    await builtin_tools.fs_edit.run(path="a.py", old="y = 2\n", new="y = 3", start=1, context=context)

    assert path.read_text(encoding="utf-8") == "y = 2\ny = 3"


@pytest.mark.asyncio
async def test_fs_edit_preserves_leading_blank_line_when_start_is_one(tmp_path: Path) -> None:
    environment = MemoryEnvironment()
    context = _context(tmp_path, environment)

    await builtin_tools.fs_write.run(path="a.py", content="\ny = 2\n", context=context)
    await builtin_tools.fs_edit.run(path="a.py", old="y = 2", new="y = 3", start=1, context=context)

    assert environment.files == {"/environment/work/a.py": "\ny = 3\n"}


@pytest.mark.asyncio
async def test_fs_edit_rejects_negative_start(tmp_path: Path) -> None:
    environment = MemoryEnvironment()
    context = _context(tmp_path, environment)

    await builtin_tools.fs_write.run(path="a.py", content="x = 1\ny = 2\n", context=context)
    with pytest.raises(ValueError, match="non-negative"):
        await builtin_tools.fs_edit.run(path="a.py", old="y = 2", new="y = 3", start=-1, context=context)


@pytest.mark.asyncio
async def test_fs_edit_rejects_empty_old_text(tmp_path: Path) -> None:
    environment = MemoryEnvironment()
    context = _context(tmp_path, environment)

    await builtin_tools.fs_write.run(path="a.py", content="x = 1\ny = 2\n", context=context)
    with pytest.raises(ValueError, match="old must not be empty"):
        await builtin_tools.fs_edit.run(path="a.py", old="", new="import os\n", context=context)

    assert environment.files == {"/environment/work/a.py": "x = 1\ny = 2\n"}


@pytest.mark.asyncio
async def test_fs_edit_keeps_crlf_line_endings(tmp_path: Path) -> None:
    context = _context(tmp_path, LocalEnvironment(tmp_path))
    (tmp_path / "a.bat").write_bytes(b"x = 1\r\ny = 2\r\nz = 3\r\n")

    await builtin_tools.fs_edit.run(path="a.bat", old="y = 2", new="y = 3", context=context)

    assert (tmp_path / "a.bat").read_bytes() == b"x = 1\r\ny = 3\r\nz = 3\r\n"


@pytest.mark.asyncio
async def test_fs_edit_matches_lines_shown_by_fs_read_in_a_crlf_file(tmp_path: Path) -> None:
    context = _context(tmp_path, LocalEnvironment(tmp_path))
    (tmp_path / "a.bat").write_bytes(b"x = 1\r\ny = 2\r\nz = 3\r\n")

    shown = await builtin_tools.fs_read.run(path="a.bat", offset=1, limit=2, context=context)
    await builtin_tools.fs_edit.run(path="a.bat", old=shown, new="y = 4\nz = 5", context=context)

    assert (tmp_path / "a.bat").read_bytes() == b"x = 1\r\ny = 4\r\nz = 5\r\n"


@pytest.mark.asyncio
async def test_fs_edit_matches_lines_across_mixed_line_endings(tmp_path: Path) -> None:
    context = _context(tmp_path, LocalEnvironment(tmp_path))
    (tmp_path / "a.txt").write_bytes(b"x = 1\r\ny = 2\nz = 3\r\n")

    await builtin_tools.fs_edit.run(path="a.txt", old="x = 1\ny = 2", new="x = 0\ny = 0", context=context)

    assert (tmp_path / "a.txt").read_bytes() == b"x = 0\ny = 0\nz = 3\n"


@pytest.mark.asyncio
async def test_bash_spawns_in_the_session_environment_with_cwd_resolved_there(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(builtin_tools, "shell_manager", ShellManager())
    (tmp_path / "sub").mkdir()
    environment = RecordingEnvironment(tmp_path)
    context = _context(tmp_path, environment)

    assert await builtin_tools.bash.run(command="pwd", cwd="sub", context=context) == str(tmp_path / "sub")
    assert await builtin_tools.bash.run(command="pwd", context=context) == str(tmp_path)
    assert environment.spawned == [("pwd", str(tmp_path / "sub")), ("pwd", None)]


@pytest.mark.asyncio
async def test_bash_commands_get_eof_on_stdin(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(builtin_tools, "shell_manager", ShellManager())
    context = _context(tmp_path, LocalEnvironment(tmp_path))

    assert await builtin_tools.bash.run(command="cat; echo done", timeout_seconds=5, context=context) == "done"


@pytest.mark.asyncio
async def test_local_environment_strips_resume_token_from_child_processes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(OSC7577_TOKEN_ENV, "super-secret-terminal-token")
    environment = LocalEnvironment(tmp_path)
    process = await environment.spawn([
        environment.python,
        "-c",
        "import os; print(os.environ.get('OSC7577_TOKEN', 'missing'))",
    ])
    process.close_stdin()
    stdout, stderr = await asyncio.gather(process.stdout.read(), process.stderr.read())

    assert await process.wait() == 0, stderr.decode()
    assert stdout.decode().strip() == "missing"


def test_environment_from_state_falls_back_to_a_host_environment_for_the_workspace(tmp_path: Path) -> None:
    environment = environment_from_state({"_runtime_workspace": str(tmp_path)})

    assert isinstance(environment, LocalEnvironment)
    assert environment.resolve_path("a/../b.txt") == str(tmp_path / "b.txt")
    with pytest.raises(ValueError, match="without a workspace"):
        environment_from_state({}).resolve_path("b.txt")


def test_default_path_resolution_uses_posix_paths_inside_the_environment() -> None:
    environment = MemoryEnvironment()

    assert environment.resolve_path("a/../b.txt") == "/environment/work/b.txt"
    assert environment.resolve_path("/etc/hosts") == "/etc/hosts"


@pytest.mark.asyncio
async def test_framework_caches_provided_environment_per_session_and_closes_it(tmp_path: Path) -> None:
    framework = BubFramework(config_file=tmp_path / "config.yml")
    framework.load_builtin_hooks()
    provided: list[tuple[str, Path, MemoryEnvironment]] = []

    class EnvironmentPlugin:
        @hookimpl
        def provide_environment(self, session_id: str, workspace: Path) -> Environment:
            environment = MemoryEnvironment()
            provided.append((session_id, workspace, environment))
            return environment

    framework.plugin_manager.register(EnvironmentPlugin(), name="environment")
    async with framework.running():
        first = await framework.build_state({"content": "hi"}, "session-a")
        again = await framework.build_state({"content": "hi"}, "session-a")
        other = await framework.build_state({"content": "hi"}, "session-b")

        assert first[ENVIRONMENT_STATE_KEY] is again[ENVIRONMENT_STATE_KEY] is provided[0][2]
        assert other[ENVIRONMENT_STATE_KEY] is provided[1][2]
        assert [(session_id, workspace) for session_id, workspace, _ in provided] == [
            ("session-a", framework.workspace),
            ("session-b", framework.workspace),
        ]
        assert not any(environment.closed for _, _, environment in provided)
    assert all(environment.closed for _, _, environment in provided)


@pytest.mark.asyncio
async def test_builtin_hooks_provide_a_host_environment_for_the_workspace(tmp_path: Path) -> None:
    framework = BubFramework(config_file=tmp_path / "config.yml")
    framework.load_builtin_hooks()

    state = await framework.build_state({"content": "hi"}, "session")

    environment = state[ENVIRONMENT_STATE_KEY]
    assert isinstance(environment, LocalEnvironment)
    assert environment.workspace == str(framework.workspace)


@pytest.mark.asyncio
async def test_framework_has_no_environment_without_a_provider(tmp_path: Path) -> None:
    framework = BubFramework(config_file=tmp_path / "config.yml")

    state = await framework.build_state({"content": "hi"}, "session")

    assert await framework.get_environment("session") is None
    assert ENVIRONMENT_STATE_KEY not in state


@pytest.mark.asyncio
async def test_default_read_bytes_reads_files_through_the_environment_python(tmp_path: Path) -> None:
    class SpawnOnlyEnvironment(RecordingEnvironment):
        async def read_bytes(self, path: str) -> bytes:
            return await Environment.read_bytes(self, path)

    environment = SpawnOnlyEnvironment(tmp_path)
    (tmp_path / "blob.bin").write_bytes(b"\x00\xffbinary")

    assert await environment.read_bytes(str(tmp_path / "blob.bin")) == b"\x00\xffbinary"
    assert len(environment.spawned) == 1
    with pytest.raises(OSError, match="FileNotFoundError"):
        await environment.read_bytes(str(tmp_path / "missing.bin"))
