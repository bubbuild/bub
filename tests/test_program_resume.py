from __future__ import annotations

import asyncio
import base64
import os
import pty
import re
import select
import signal
import subprocess
import sys
import time
from hashlib import sha256
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from bub.channels.cli import CliChannel
from bub.program_resume import OSC7577_TOKEN_ENV, ProgramResume, bub_cli_argv

TOKEN = "dummy-token-replace-me"  # noqa: S105  # published test vector from the OSC 7577 specification


class TtyBuffer(StringIO):
    def isatty(self) -> bool:
        return True


def _frames(output: StringIO) -> list[dict[str, str]]:
    frames = re.findall(r"\x1b\]7577;([^\x1b\x07]*)(?:\x1b\\|\x07)", output.getvalue())
    return [dict(pair.split("=", 1) for pair in body.split(":")) for body in frames]


def _reporter(output: StringIO, *, token: str | None = TOKEN) -> ProgramResume:
    return ProgramResume(output, token=token, pid=74877, clock=lambda: 1795543200.0)


def test_report_matches_spec_neovim_vector() -> None:
    output = TtyBuffer()

    _reporter(output).report(
        ["nvim", "-S", "/home/user/.local/state/nvim/sessions/8f2c1d.vim"],
    )

    assert output.getvalue() == (
        "\x1b]7577;pid=74877:time=1795543200:"
        "argv=bnZpbQ==,LVM=,L2hvbWUvdXNlci8ubG9jYWwvc3RhdGUvbnZpbS9zZXNzaW9ucy84ZjJjMWQudmlt:"
        "mac=9dbb99bfb856749a87563839d7ce9062818d78cf25909db93f309e0cd3b1909b\x1b\\"
    )


def test_clear_matches_spec_neovim_vector() -> None:
    output = TtyBuffer()

    _reporter(output).clear()

    assert output.getvalue() == (
        "\x1b]7577;pid=74877:time=1795543200:clear=1:"
        "mac=c30603369f98fef581a4098be889175b0c74f0641e49f8b25f4326cb38f97c93\x1b\\"
    )


def test_report_matches_spec_lazygit_cwd_vector() -> None:
    output = TtyBuffer()

    _reporter(output).report(["lazygit"], cwd="/home/user/src/project")

    assert output.getvalue() == (
        "\x1b]7577;pid=74877:time=1795543200:argv=bGF6eWdpdA==:cwd=L2hvbWUvdXNlci9zcmMvcHJvamVjdA==:"
        "mac=35cb909805c380336efd3689a125acc774a9dec8422a1d21492ebec06ca758e1\x1b\\"
    )


def test_report_round_trips_arguments_with_spaces_unicode_and_empty_values() -> None:
    output = TtyBuffer()
    argv = ["/opt/my env/bin/bub", "chat", "--session-id", "日本語 session", ""]

    _reporter(output).report(argv)

    fields = _frames(output)[-1]
    decoded = [base64.b64decode(part).decode("utf-8") for part in fields["argv"].split(",")]
    assert decoded == argv
    assert TOKEN not in output.getvalue()


@pytest.mark.parametrize(
    "argv,cwd",
    [
        (["bub\n--evil"], None),
        (["bub", ""], "relative/path"),
        ([], None),
        (["", "chat"], None),
        (["bub"] * 65, None),
    ],
)
def test_unreportable_command_clears_previous_record(argv: list[str], cwd: str | None) -> None:
    output = TtyBuffer()
    reporter = _reporter(output)

    reporter.report(argv, cwd=cwd)

    assert [frame.get("clear") for frame in _frames(output)] == ["1"]


def test_oversized_report_clears_previous_record() -> None:
    output = TtyBuffer()

    _reporter(output).report(["bub", "x" * 3000])

    assert [frame.get("clear") for frame in _frames(output)] == ["1"]


def test_report_is_disabled_without_token_or_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(OSC7577_TOKEN_ENV, raising=False)
    tty = TtyBuffer()
    redirected = StringIO()

    ProgramResume(tty).report(["bub", "chat"])
    ProgramResume(tty).clear()
    _reporter(redirected).report(["bub", "chat"])
    _reporter(redirected).clear()
    ProgramResume(None, token=TOKEN).report(["bub", "chat"])

    assert tty.getvalue() == ""
    assert redirected.getvalue() == ""


def test_report_reads_token_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(OSC7577_TOKEN_ENV, TOKEN)
    output = TtyBuffer()

    ProgramResume(output, pid=74877, clock=lambda: 1795543200).clear()

    assert output.getvalue().endswith(
        "pid=74877:time=1795543200:clear=1:mac=c30603369f98fef581a4098be889175b0c74f0641e49f8b25f4326cb38f97c93\x1b\\"
    )


def test_report_suppresses_write_errors() -> None:
    class BrokenTty(TtyBuffer):
        def write(self, data: str) -> int:
            raise OSError("terminal gone")

    _reporter(BrokenTty()).report(["bub", "chat"])
    _reporter(BrokenTty()).clear()


def test_report_suppresses_isatty_errors() -> None:
    class ClosedTty(TtyBuffer):
        def isatty(self) -> bool:
            raise OSError("bad file descriptor")

    _reporter(ClosedTty()).report(["bub", "chat"])
    _reporter(ClosedTty()).clear()


def test_bub_cli_argv_uses_python_module_for_module_invocation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["/repo/src/bub/__main__.py", "chat"])

    assert bub_cli_argv() == [sys.executable, "-m", "bub"]


def test_bub_cli_argv_resolves_bare_command_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    executable = tmp_path / "bub"
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["bub", "chat"])

    assert bub_cli_argv() == [str(executable.resolve())]


def test_bub_cli_argv_resolves_script_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    executable = bin_dir / "bub"
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [str(executable), "chat"])

    assert bub_cli_argv() == [str(executable)]


class _ImmediatePresenter:
    async def write(self, function):
        function()


class _FakePrompt:
    def __init__(self, inputs: list[str]) -> None:
        from prompt_toolkit.history import InMemoryHistory

        self.history = InMemoryHistory()
        self._inputs = iter(inputs)

    async def prompt_async(self, message):
        try:
            return next(self._inputs)
        except StopIteration:
            raise EOFError from None


def _make_channel(output: StringIO, inputs: list[str], tmp_path: Path) -> CliChannel:
    channel = CliChannel.__new__(CliChannel)
    channel._stop_event = asyncio.Event()
    channel._message_template = {"chat_id": "cli_chat", "channel": "cli", "session_id": "cli_session"}
    channel._agent = SimpleNamespace(settings=SimpleNamespace(model="test-model"), command_prefix=",")
    channel._workspace = tmp_path
    channel._mode = "agent"
    channel._llm_loop_running = False
    channel._prompt = _FakePrompt(inputs)
    channel._presenter = _ImmediatePresenter()
    channel._renderer = SimpleNamespace(welcome=lambda **kwargs: None, info=lambda message: None)
    channel._refresh_tape_info = _async_noop
    channel._resume_reporter = _reporter(output)
    channel._resume_command = ["/usr/local/bin/bub"]
    channel._resume_workspace_explicit = False
    return channel


async def _async_noop(*args, **kwargs) -> None:
    return None


@pytest.mark.parametrize(
    ("chat_id", "session_id", "explicit_workspace", "expected"),
    [
        ("local", "cli_session", False, ["/usr/local/bin/bub", "chat", "--session-id", "cli_session"]),
        (
            "room",
            "custom",
            True,
            [
                "/usr/local/bin/bub",
                "--workspace",
                "WORKSPACE",
                "chat",
                "--session-id",
                "custom",
                "--chat-id",
                "room",
            ],
        ),
    ],
)
@pytest.mark.asyncio
async def test_chat_reports_resume_command_on_start_and_clears_on_quit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chat_id: str,
    session_id: str,
    explicit_workspace: bool,
    expected: list[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    output = TtyBuffer()
    channel = _make_channel(output, [",quit"], tmp_path)
    channel.set_metadata(chat_id=chat_id, session_id=session_id, workspace_explicit=explicit_workspace)

    await asyncio.wait_for(channel._main_loop(), timeout=2)

    expected = [str(tmp_path) if part == "WORKSPACE" else part for part in expected]
    frames = _frames(output)
    assert [base64.b64decode(part).decode() for part in frames[0]["argv"].split(",")] == expected
    assert base64.b64decode(frames[0]["cwd"]).decode() == str(tmp_path)
    assert frames[-1]["clear"] == "1"
    assert "clear" not in frames[0]


def test_sequential_set_metadata_keeps_explicit_workspace(tmp_path: Path) -> None:
    channel = _make_channel(TtyBuffer(), [], tmp_path)

    channel.set_metadata(chat_id="local", session_id="custom", workspace_explicit=True)
    channel.set_metadata(initial_prompt="hello")

    assert channel._resume_argv() == [
        "/usr/local/bin/bub",
        "--workspace",
        str(tmp_path),
        "chat",
        "--session-id",
        "custom",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_input", [None, ",exit"])
async def test_chat_clears_resume_record_on_exit_and_eof(tmp_path: Path, exit_input: str | None) -> None:
    output = TtyBuffer()
    inputs = [exit_input] if exit_input else []
    channel = _make_channel(output, inputs, tmp_path)

    await asyncio.wait_for(channel._main_loop(), timeout=2)

    assert "clear" in _frames(output)[-1]


@pytest.mark.asyncio
async def test_chat_does_not_clear_resume_record_when_stopped_externally(tmp_path: Path) -> None:
    output = TtyBuffer()
    channel = _make_channel(output, [], tmp_path)
    channel._stop_event.set()

    await asyncio.wait_for(channel._main_loop(), timeout=2)

    assert all("clear" not in frame for frame in _frames(output))


def _read_pty_until_exit(master_fd: int, process: subprocess.Popen[bytes], *, timeout: float = 10.0) -> bytes:
    chunks: list[bytes] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        ready, _, _ = select.select([master_fd], [], [], 0.1)
        if not ready:
            continue
        try:
            data = os.read(master_fd, 4096)
        except OSError:
            break
        if not data:
            break
        chunks.append(data)
    while True:
        try:
            data = os.read(master_fd, 4096)
        except OSError:
            break
        if not data:
            break
        chunks.append(data)
    return b"".join(chunks)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY test")
def test_chat_emits_verifiable_resume_record_and_never_leaks_token(tmp_path: Path) -> None:
    token = "pty-secret-token-0123456789abcdef"  # noqa: S105
    script = (
        "import sys\n"
        "from bub.framework import BubFramework\n"
        "framework = BubFramework()\n"
        "framework.load_builtin_hooks()\n"
        "app = framework.create_cli_app()\n"
        "app(['--workspace', sys.argv[1], 'chat', '--session-id', 'resume-pty'], standalone_mode=False)\n"
    )
    master_fd, slave_fd = pty.openpty()
    env = {**os.environ, OSC7577_TOKEN_ENV: token, "BUB_HOME": str(tmp_path / "bub-home")}
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path)],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=tmp_path,
        env=env,
    )
    os.close(slave_fd)
    try:
        deadline = time.monotonic() + 10
        buffer = b""
        while b"\x1b]7577;" not in buffer and time.monotonic() < deadline:
            ready, _, _ = select.select([master_fd], [], [], 0.1)
            if ready:
                buffer += os.read(master_fd, 4096)
        assert b"\x1b]7577;" in buffer, buffer.decode(errors="replace")
        os.write(master_fd, b",quit\n")
        raw = buffer + _read_pty_until_exit(master_fd, process)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        os.close(master_fd)

    assert process.returncode == 0, raw.decode(errors="replace")
    assert token.encode() not in raw
    bodies = [match.group(1).decode() for match in re.finditer(rb"\x1b\]7577;([^\x1b\x07]*)(?:\x1b\\|\x07)", raw)]
    assert len(bodies) == 2
    for body in bodies:
        prefix, mac = body.rsplit(":mac=", 1)
        assert re.fullmatch(r"[0-9a-f]{64}", mac)
        assert sha256(f"{prefix}:{token}".encode()).hexdigest() == mac

    fields = dict(pair.split("=", 1) for pair in bodies[0].split(":"))
    assert int(fields["pid"]) == process.pid
    assert [base64.b64decode(part).decode() for part in fields["argv"].split(",")] == [
        sys.executable,
        "-m",
        "bub",
        "--workspace",
        str(tmp_path),
        "chat",
        "--session-id",
        "resume-pty",
    ]
    assert base64.b64decode(fields["cwd"]).decode() == str(tmp_path)
    assert "clear=1" in bodies[1]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY test")
def test_sigterm_keeps_resume_record_for_terminal_restart(tmp_path: Path) -> None:
    token = "sigterm-secret-token-0123456789abcde"  # noqa: S105
    script = (
        "from bub.framework import BubFramework\n"
        "framework = BubFramework()\n"
        "framework.load_builtin_hooks()\n"
        "framework.create_cli_app()(['chat'])\n"
    )
    master_fd, slave_fd = pty.openpty()
    env = {**os.environ, OSC7577_TOKEN_ENV: token, "BUB_HOME": str(tmp_path / "bub-home")}
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=tmp_path,
        env=env,
    )
    os.close(slave_fd)
    try:
        deadline = time.monotonic() + 10
        buffer = b""
        while b"\x1b]7577;" not in buffer and time.monotonic() < deadline:
            ready, _, _ = select.select([master_fd], [], [], 0.1)
            if ready:
                buffer += os.read(master_fd, 4096)
        assert b"\x1b]7577;" in buffer, buffer.decode(errors="replace")
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=5)
        while True:
            ready, _, _ = select.select([master_fd], [], [], 0.1)
            if not ready:
                break
            try:
                data = os.read(master_fd, 4096)
            except OSError:
                break
            if not data:
                break
            buffer += data
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master_fd)

    assert process.returncode == -signal.SIGTERM
    assert b"clear=1" not in buffer


def test_redirected_chat_writes_no_resume_sequences(tmp_path: Path) -> None:
    env = {**os.environ, OSC7577_TOKEN_ENV: TOKEN, "BUB_HOME": str(tmp_path / "bub-home")}
    result = subprocess.run(
        [sys.executable, "-m", "bub", "chat", "--session-id", "redirected"],
        input=",quit\n",
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
        timeout=15,
    )

    assert result.returncode == 0, result.stderr
    assert "\x1b]7577;" not in result.stdout + result.stderr
