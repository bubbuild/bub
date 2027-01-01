from __future__ import annotations

import asyncio
import os
import stat
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import pytest

import bub.builtin.tools as builtin_tools
from bub.builtin.environment import environment_from_state
from bub.builtin.shell_manager import ShellManager
from bub.core.store import AsyncTapeStoreAdapter, InMemoryTapeStore
from bub.core.tape import Tape, TapeContext
from bub.core.tools import ToolContext, ToolExecutor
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
        "wrote: /environment/work/notes/a.txt (2 lines, 7 bytes)"
    )
    assert await builtin_tools.fs_edit.run(path="notes/a.txt", old="two", new="three", context=context) == (
        "edited: /environment/work/notes/a.txt (1 replacement)\n@@ -1,2 +1,2 @@\n one\n-two\n+three"
    )
    assert await builtin_tools.fs_read.run(path="/environment/work/notes/a.txt", offset=1, context=context) == (
        "path: /environment/work/notes/a.txt\nlines: 1-1/2\neof: true\ncontent:\nthree"
    )
    assert environment.files == {"/environment/work/notes/a.txt": "one\nthree"}
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_fs_read_pagination_and_empty_ranges(tmp_path: Path) -> None:
    context = _context(tmp_path, LocalEnvironment(tmp_path))
    path = tmp_path / "notes.txt"
    path.write_text("  one  \n\n\tthree\n", encoding="utf-8")

    assert await builtin_tools.fs_read.run(path=path.name, offset=-1, limit=2, context=context) == (
        f"path: {path}\nlines: 0-1/3\nnext_offset: 2\neof: false\ncontent:\n  one  \n"
    )
    assert await builtin_tools.fs_read.run(path=path.name, offset=2, limit=2, context=context) == (
        f"path: {path}\nlines: 2-2/3\neof: true\ncontent:\n\tthree"
    )
    assert await builtin_tools.fs_read.run(path=path.name, offset=0, limit=0, context=context) == (
        f"path: {path}\nlines: empty (total: 3)\nnext_offset: 0\neof: false\ncontent:\n(empty)"
    )
    assert await builtin_tools.fs_read.run(path=path.name, offset=5, context=context) == (
        f"path: {path}\nlines: empty (total: 3)\neof: true\ncontent:\n(empty)"
    )
    (tmp_path / "empty.txt").write_text("", encoding="utf-8")
    assert await builtin_tools.fs_read.run(path="empty.txt", context=context) == (
        f"path: {tmp_path / 'empty.txt'}\nlines: empty (total: 0)\neof: true\ncontent:\n(empty)"
    )


@pytest.mark.asyncio
async def test_fs_write_reports_lines_and_utf8_bytes(tmp_path: Path) -> None:
    context = _context(tmp_path, MemoryEnvironment())

    assert await builtin_tools.fs_write.run(path="a.txt", content="", context=context) == (
        "wrote: /environment/work/a.txt (0 lines, 0 bytes)"
    )
    assert await builtin_tools.fs_write.run(path="b.txt", content="a", context=context) == (
        "wrote: /environment/work/b.txt (1 line, 1 byte)"
    )
    assert await builtin_tools.fs_write.run(path="c.txt", content="界\n", context=context) == (
        "wrote: /environment/work/c.txt (1 line, 4 bytes)"
    )


@pytest.mark.asyncio
async def test_fs_edit_unified_diff_caps_and_noop(tmp_path: Path) -> None:
    context = _context(tmp_path, LocalEnvironment(tmp_path))
    path = tmp_path / "notes.txt"
    path.write_text("old\n1\n2\n3\nold old\n5\n6\n7\n8\n", encoding="utf-8")
    result = await builtin_tools.fs_edit.run(path=path.name, old="old", new="new", start=4, context=context)
    assert result == f"edited: {path} (2 replacements)\n@@ -2,7 +2,7 @@\n 1\n 2\n 3\n-old old\n+new new\n 5\n 6\n 7"

    # Large diff stays within 60 lines / 3,000 chars on whole-line boundaries.
    path.write_text("\n".join(f"old {i}" for i in range(50)), encoding="utf-8")
    capped = await builtin_tools.fs_edit.run(path=path.name, old="old", new="new", context=context)
    _, diff = capped.split("\n", 1)
    assert len(diff.splitlines()) <= 60
    assert len(diff) <= 3_000
    assert "diff lines omitted) ..." in diff

    # Zero-change edit does not rewrite mixed line endings.
    mixed = tmp_path / "mixed.txt"
    mixed.write_bytes(b"a\r\nb\n")
    assert await builtin_tools.fs_edit.run(path=mixed.name, old="a", new="a", context=context) == (
        f"edited: {mixed} (0 changes)"
    )
    assert mixed.read_bytes() == b"a\r\nb\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "old", "start", "reason"),
    [
        ("", "missing", 0, " from line 0 (file is empty)"),
        ("one\ntwo\n", "one", 2, ": start line 2 exceeds file length (2 lines)"),
        ("one\ntwo\n", "one", 1, " from line 1 (found earlier before line 1)"),
        ("one\ntwo\n", "missing", 1, " from line 1"),
    ],
)
async def test_fs_edit_explains_missing_match(tmp_path: Path, content: str, old: str, start: int, reason: str) -> None:
    context = _context(tmp_path, LocalEnvironment(tmp_path))
    path = tmp_path / "notes.txt"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(ValueError) as error:
        await builtin_tools.fs_edit.run(path=path.name, old=old, new="new", start=start, context=context)

    assert str(error.value) == f"'{old}' not found in {path}{reason}"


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
    body = shown.split("content:\n", 1)[1]
    result = await builtin_tools.fs_edit.run(path="a.bat", old=body, new="y = 4\nz = 5", context=context)

    assert result == (
        f"edited: {tmp_path / 'a.bat'} (1 replacement)\n@@ -1,3 +1,3 @@\n x = 1\n-y = 2\n-z = 3\n+y = 4\n+z = 5"
    )

    assert (tmp_path / "a.bat").read_bytes() == b"x = 1\r\ny = 4\r\nz = 5\r\n"


@pytest.mark.asyncio
async def test_fs_edit_matches_lines_across_mixed_line_endings(tmp_path: Path) -> None:
    context = _context(tmp_path, LocalEnvironment(tmp_path))
    (tmp_path / "a.txt").write_bytes(b"x = 1\r\ny = 2\nz = 3\r\n")

    await builtin_tools.fs_edit.run(path="a.txt", old="x = 1\ny = 2", new="x = 0\ny = 0", context=context)

    assert (tmp_path / "a.txt").read_bytes() == b"x = 0\ny = 0\nz = 3\n"


@pytest.mark.asyncio
async def test_fs_edit_keeps_all_disjoint_edits_in_one_batch(tmp_path: Path) -> None:
    context = _context(tmp_path, LocalEnvironment(tmp_path))
    path = tmp_path / "notes.txt"
    words = [f"item-{i:02}" for i in range(16)]
    path.write_text("\n".join(words), encoding="utf-8")

    result = await ToolExecutor().execute_many(
        [(builtin_tools.fs_edit, {"path": path.name, "old": word, "new": word.upper()}) for word in words],
        context=context,
    )

    assert result.error is None
    assert path.read_text(encoding="utf-8") == "\n".join(words).upper()


@pytest.mark.asyncio
async def test_fs_edit_serializes_path_aliases_across_local_environments(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("one two three", encoding="utf-8")
    (tmp_path / "sub").mkdir()

    async def edit(alias: str, word: str) -> None:
        context = _context(tmp_path, LocalEnvironment(tmp_path))
        await builtin_tools.fs_edit.run(path=alias, old=word, new=word.upper(), context=context)

    await asyncio.gather(
        edit(path.name, "one"),
        edit(str(tmp_path / "sub" / ".." / path.name), "two"),
        edit(str(path), "three"),
    )

    assert path.read_text(encoding="utf-8") == "ONE TWO THREE"


@pytest.mark.asyncio
async def test_fs_edit_only_one_competing_replacement_succeeds(tmp_path: Path) -> None:
    context = _context(tmp_path, LocalEnvironment(tmp_path))
    path = tmp_path / "notes.txt"
    path.write_text("original", encoding="utf-8")

    results = await asyncio.gather(
        builtin_tools.fs_edit.run(path=path.name, old="original", new="one", context=context),
        builtin_tools.fs_edit.run(path=path.name, old="original", new="two", context=context),
        return_exceptions=True,
    )

    winner = path.read_text(encoding="utf-8")
    assert results.count(f"edited: {path} (1 replacement)\n@@ -1 +1 @@\n-original\n+{winner}") == 1
    assert any(isinstance(result, ValueError) and "not found" in str(result) for result in results)
    assert winner in {"one", "two"}


@pytest.mark.asyncio
async def test_fs_write_publishes_only_complete_files_to_external_readers(tmp_path: Path) -> None:
    context = _context(tmp_path, LocalEnvironment(tmp_path))
    path = tmp_path / "notes.txt"
    versions = [char * 65536 for char in "abc"]
    path.write_text(versions[0], encoding="utf-8")

    async def write_repeatedly(content: str) -> None:
        for _ in range(16):
            await builtin_tools.fs_write.run(path=path.name, content=content, context=context)

    writes = asyncio.gather(write_repeatedly(versions[1]), write_repeatedly(versions[2]))
    try:
        while not writes.done():
            content = path.read_text(encoding="utf-8")
            assert content in versions, f"observed an incomplete write ({len(content)} characters)"
            await asyncio.sleep(0)
    finally:
        await writes


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX modes and symlinks")
@pytest.mark.asyncio
async def test_fs_edit_and_write_follow_symlinks_and_preserve_modes(tmp_path: Path) -> None:
    context = _context(tmp_path, LocalEnvironment(tmp_path))
    reference = tmp_path / "reference.txt"
    reference.write_text("ref", encoding="utf-8")
    created = tmp_path / "created.txt"
    await builtin_tools.fs_write.run(path=created.name, content="fresh", context=context)
    assert stat.S_IMODE(created.stat().st_mode) == stat.S_IMODE(reference.stat().st_mode)

    target = tmp_path / "script"
    target.write_text("one", encoding="utf-8")
    target.chmod(0o755)
    link = tmp_path / "link"
    link.symlink_to(target.name)

    await builtin_tools.fs_edit.run(path=str(link), old="one", new="two", context=context)
    assert link.is_symlink()
    assert target.read_text(encoding="utf-8") == "two"
    assert stat.S_IMODE(target.stat().st_mode) == 0o755

    await builtin_tools.fs_write.run(path=str(link), content="three", context=context)
    assert link.is_symlink()
    assert target.read_text(encoding="utf-8") == "three"
    assert stat.S_IMODE(target.stat().st_mode) == 0o755

    dangling = tmp_path / "dangling"
    dangling_target = tmp_path / "later.txt"
    dangling.symlink_to(dangling_target.name)
    await builtin_tools.fs_write.run(path=str(dangling), content="created via link", context=context)
    assert dangling.is_symlink()
    assert dangling_target.read_text(encoding="utf-8") == "created via link"
    assert list(tmp_path.glob(".*.tmp")) == []


@pytest.mark.asyncio
async def test_fs_edit_serializes_updates_in_custom_environment(tmp_path: Path) -> None:
    class YieldingEnvironment(MemoryEnvironment):
        __slots__ = ()

        async def read_text(self, path: str) -> str:
            text = await super().read_text(path)
            await asyncio.sleep(0)
            return text

    context = _context(tmp_path, YieldingEnvironment())
    await builtin_tools.fs_write.run(path="notes.txt", content="one two", context=context)
    await asyncio.gather(
        builtin_tools.fs_edit.run(path="notes.txt", old="one", new="ONE", context=context),
        builtin_tools.fs_edit.run(path="notes.txt", old="two", new="TWO", context=context),
    )

    assert await builtin_tools.fs_read.run(path="notes.txt", context=context) == (
        "path: /environment/work/notes.txt\nlines: 0-0/1\neof: true\ncontent:\nONE TWO"
    )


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
@pytest.mark.parametrize("timeout_seconds", [0, -1])
async def test_bash_rejects_nonpositive_timeout_before_spawning(tmp_path: Path, timeout_seconds: int) -> None:
    environment = RecordingEnvironment(tmp_path)
    context = _context(tmp_path, environment)

    with pytest.raises(ValueError, match="timeout_seconds must be positive"):
        await builtin_tools.bash.run(command="pwd", timeout_seconds=timeout_seconds, context=context)

    assert environment.spawned == []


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
