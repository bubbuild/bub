"""Execution environments for tools that run processes or touch files.

A :class:`Environment` provides a few low-level capabilities — spawn a process,
read and write text files, resolve paths, run Python code — and tools such as
``bash``, ``fs.*`` and ``run_code`` run on top of it. Tool semantics (background shells, timeouts,
rendering, hooks) stay on the host; only execution moves into the environment.
Plugins provide one per session through the ``provide_environment`` hook; Bub's
builtin hooks provide :class:`LocalEnvironment`, which runs everything on the host.
"""

from __future__ import annotations

import abc
import asyncio
import contextlib
import os
import shutil
import signal
import stat
import sys
import tempfile
import threading
import weakref
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from bub.program_resume import OSC7577_TOKEN_ENV

ENVIRONMENT_STATE_KEY = "_runtime_environment"

CallTool = Callable[[str, dict[str, Any]], Awaitable[Any]]
"""Call a Bub tool by its code-facing name with keyword arguments; returns its structured result or raises."""


class CodeFailed(Exception):
    """Code passed to ``Environment.run_code`` raised an exception."""

    def __init__(self, error: str, traceback: str = "") -> None:
        super().__init__(error)
        self.error = error
        """The exception as ``"<Type>: <message>"``."""
        self.traceback = traceback
        """The formatted traceback, limited to frames of the code itself."""


class Process(abc.ABC):
    """A process started by an environment, with piped stdin, stdout and stderr."""

    @property
    @abc.abstractmethod
    def stdout(self) -> asyncio.StreamReader:
        """The process's standard output."""

    @property
    @abc.abstractmethod
    def stderr(self) -> asyncio.StreamReader:
        """The process's standard error."""

    @property
    @abc.abstractmethod
    def returncode(self) -> int | None:
        """The exit code, or ``None`` while the process is running."""

    @abc.abstractmethod
    async def wait(self) -> int:
        """Wait for the process to exit and return its exit code."""

    @abc.abstractmethod
    async def write_stdin(self, data: bytes) -> None:
        """Write to the process's standard input and wait until it is flushed."""

    @abc.abstractmethod
    def close_stdin(self) -> None:
        """Close the process's standard input."""

    @abc.abstractmethod
    def signal(self, *, kill: bool) -> None:
        """Ask the process and its descendants to stop, or kill them when ``kill`` is true.

        Must not raise when the processes have already exited.
        """

    def is_running(self) -> bool:
        """Whether the process or any descendant it started is still alive.

        A shell can exit before the children it started; the default only checks the process itself.
        """
        return self.returncode is None


_UPDATE_LOCKS: weakref.WeakKeyDictionary[Environment, weakref.WeakValueDictionary[str, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


class Environment(abc.ABC):
    """An environment where tools run processes and access files.

    Paths passed to an environment are paths inside the environment; ``workspace`` is the
    working directory that relative paths resolve against.
    """

    workspace: str | None = None
    """The default working directory inside the environment, if any."""

    python: str = "python3"
    """The Python executable inside the environment."""

    @abc.abstractmethod
    async def spawn(
        self, command: str | Sequence[str], *, cwd: str | None = None, env: Mapping[str, str] | None = None
    ) -> Process:
        """Start a process: a string runs through the shell, a sequence runs as an argument vector.

        ``cwd`` defaults to ``workspace``; ``env`` adds to the environment's default environment.
        """

    @abc.abstractmethod
    async def read_text(self, path: str) -> str:
        """Read a UTF-8 text file."""

    async def read_bytes(self, path: str) -> bytes:
        """Read a file as bytes.

        The default runs ``python`` in the environment to print the file; override it with direct access.
        """
        script = "import sys; sys.stdout.buffer.write(open(sys.argv[1], 'rb').read())"
        process = await self.spawn([self.python, "-c", script, path])
        process.close_stdin()
        data, error = await asyncio.gather(process.stdout.read(), process.stderr.read())
        if await process.wait() != 0:
            raise OSError(error.decode("utf-8", errors="replace").strip() or f"cannot read {path}")
        return data

    @abc.abstractmethod
    async def write_text(self, path: str, content: str) -> None:
        """Write a UTF-8 text file, creating missing parent directories."""

    async def update_text(self, path: str, transform: Callable[[str], str]) -> None:
        """Read, transform and write a file, serializing updates to the same path in this environment."""
        locks = _UPDATE_LOCKS.get(self)
        if locks is None:
            locks = weakref.WeakValueDictionary()
            _UPDATE_LOCKS[self] = locks
        lock = locks.get(path)
        if lock is None:
            lock = asyncio.Lock()
            locks[path] = lock
        async with lock:
            text = await self.read_text(path)
            await self.write_text(path, transform(text))

    def resolve_path(self, path: str) -> str:
        """Resolve ``path`` against ``workspace``; relative paths require a workspace."""
        import posixpath

        if posixpath.isabs(path):
            return path
        if self.workspace is None:
            raise ValueError(f"relative path '{path}' is not allowed without a workspace")
        return posixpath.normpath(posixpath.join(self.workspace, path))

    @abc.abstractmethod
    async def run_code(
        self, code: str, *, tools: Sequence[str], call_tool: CallTool, write: Callable[[str], None]
    ) -> None:
        """Run Python ``code`` and return when it finishes.

        The code may use top-level ``await``. For each name in ``tools``, ``tools.<name>(**kwargs)``
        must be an async function that returns ``await call_tool(name, kwargs)``; errors from
        ``call_tool`` surface in the code as exceptions. The code may also call ``call_tool`` with names
        prefixed ``republic.``; ``bub.core.codemode.runner_child`` shows the ``republic`` module
        that makes those calls. Pass everything the code writes to stdout
        to ``write`` as it happens, so output survives a timeout. Raise :class:`CodeFailed` when the
        code raises; any other exception reports that the runtime itself failed. When cancelled
        (for example on timeout), stop the code before returning.

        How the code runs is up to the environment: a Python process, an embedded interpreter or a
        remote code interpreter. ``bub.core.codemode.runner.run_code_in_subprocess`` implements it
        on top of :meth:`spawn` for environments that have a Python interpreter.
        """

    async def close(self) -> None:  # noqa: B027
        """Release the environment's resources. Called when the framework stops."""


class LocalProcess(Process):
    """A host process in its own session, so signals reach the whole process group."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process

    @property
    def pid(self) -> int:
        return self.process.pid

    @property
    def stdout(self) -> asyncio.StreamReader:
        assert self.process.stdout is not None  # noqa: S101
        return self.process.stdout

    @property
    def stderr(self) -> asyncio.StreamReader:
        assert self.process.stderr is not None  # noqa: S101
        return self.process.stderr

    @property
    def returncode(self) -> int | None:
        return self.process.returncode

    async def wait(self) -> int:
        return await self.process.wait()

    async def write_stdin(self, data: bytes) -> None:
        assert self.process.stdin is not None  # noqa: S101
        self.process.stdin.write(data)
        await self.process.stdin.drain()

    def close_stdin(self) -> None:
        if self.process.stdin is not None:
            self.process.stdin.close()

    def signal(self, *, kill: bool) -> None:
        with contextlib.suppress(ProcessLookupError):
            if os.name != "nt":
                os.killpg(self.process.pid, signal.SIGKILL if kill else signal.SIGTERM)
            elif self.returncode is None:
                if kill:
                    self.process.kill()
                else:
                    self.process.terminate()

    def is_running(self) -> bool:
        if os.name == "nt":
            return self.returncode is None
        try:
            os.killpg(self.process.pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            # EPERM does not establish that the group is gone (in particular
            # while its leader is exiting on macOS).
            return True
        return True


_LOCAL_FILE_LOCKS: weakref.WeakValueDictionary[str, threading.Lock] = weakref.WeakValueDictionary()
_LOCAL_FILE_LOCKS_GUARD = threading.Lock()


def _local_file_lock(path: str) -> threading.Lock:
    key = os.path.normcase(os.path.realpath(path))
    with _LOCAL_FILE_LOCKS_GUARD:
        lock = _LOCAL_FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCAL_FILE_LOCKS[key] = lock
        return lock


def _published_file_mode(target: Path) -> int:
    try:
        return stat.S_IMODE(target.stat().st_mode)
    except OSError:
        # Match a normal file creation rather than publishing mkstemp's 0o600.
        with _LOCAL_FILE_LOCKS_GUARD:
            mask = os.umask(0o077)
            os.umask(mask)
        return 0o666 & ~mask


def _read_text(path: str) -> str:
    # Keep line endings as they are on disk, so an edit can write them back unchanged.
    with open(path, encoding="utf-8", newline="") as file:
        return file.read()


def _write_text(path: str, content: str) -> None:
    raw = Path(path)
    target = raw.resolve() if raw.is_symlink() else raw
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as file:
            file.write(content)
        with contextlib.suppress(OSError):
            os.chmod(name, _published_file_mode(target))
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)


class LocalEnvironment(Environment):
    """Run processes and access files directly on the host."""

    SHELL = shutil.which("bash") or shutil.which("sh") if os.name != "nt" else None

    def __init__(self, workspace: str | Path | None = None) -> None:
        self.workspace = str(workspace) if workspace is not None else None
        self.python = sys.executable

    async def spawn(
        self, command: str | Sequence[str], *, cwd: str | None = None, env: Mapping[str, str] | None = None
    ) -> LocalProcess:
        # A reporting program must not let child processes overwrite its terminal resume record.
        child_env = {key: value for key, value in os.environ.items() if key != OSC7577_TOKEN_ENV}
        if env:
            child_env.update(env)
        options: dict[str, Any] = {
            "cwd": cwd or self.workspace,
            "env": child_env,
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "start_new_session": os.name != "nt",
        }
        if isinstance(command, str):
            process = await asyncio.create_subprocess_shell(command, executable=self.SHELL, **options)
        else:
            process = await asyncio.create_subprocess_exec(*command, **options)
        return LocalProcess(process)

    async def read_text(self, path: str) -> str:
        def read() -> str:
            with _local_file_lock(path):
                return _read_text(path)

        return await asyncio.to_thread(read)

    async def read_bytes(self, path: str) -> bytes:
        def read() -> bytes:
            with _local_file_lock(path):
                return Path(path).read_bytes()

        return await asyncio.to_thread(read)

    async def write_text(self, path: str, content: str) -> None:
        def write() -> None:
            with _local_file_lock(path):
                _write_text(path, content)

        await asyncio.to_thread(write)

    async def update_text(self, path: str, transform: Callable[[str], str]) -> None:
        def update() -> None:
            with _local_file_lock(path):
                text = _read_text(path)
                _write_text(path, transform(text))

        await asyncio.to_thread(update)

    async def run_code(
        self, code: str, *, tools: Sequence[str], call_tool: CallTool, write: Callable[[str], None]
    ) -> None:
        from bub.core.codemode.runner import run_code_in_subprocess

        await run_code_in_subprocess(self, code, tools=tools, call_tool=call_tool, write=write)

    def resolve_path(self, path: str) -> str:
        expanded = Path(path).expanduser()
        if expanded.is_absolute():
            return str(expanded)
        if self.workspace is None:
            raise ValueError(f"relative path '{path}' is not allowed without a workspace")
        return str((Path(self.workspace) / expanded).resolve())
