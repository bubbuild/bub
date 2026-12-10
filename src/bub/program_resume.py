"""Report how to resume the current CLI session to a supporting terminal (OSC 7577)."""

from __future__ import annotations

import base64
import os
import shutil
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from hashlib import sha256
from pathlib import Path
from typing import TextIO

OSC7577_TOKEN_ENV = "OSC7577_TOKEN"  # noqa: S105  # environment variable name, not a secret

_MAX_SEQUENCE_BYTES = 2048
_MAX_ARGV_ELEMENTS = 64


def _encode_field(value: str) -> str:
    if any(ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F for char in value):
        raise ValueError("OSC 7577 fields cannot contain control characters")
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def bub_cli_argv() -> list[str]:
    """Return an argv prefix that invokes the same Bub CLI installation."""
    if sys.argv and (argv0 := sys.argv[0]):
        path = Path(argv0)
        if path.name not in {"__main__.py", "-c", "-m"}:
            if path.is_absolute() or path.parent != Path("."):
                candidate = path.resolve()
                if candidate.is_file():
                    return [str(candidate)]
            elif found := shutil.which(argv0):
                return [str(Path(found).resolve())]
    return [sys.executable, "-m", "bub"]


class ProgramResume:
    """Emit OSC 7577 resume records when the terminal provides ``OSC7577_TOKEN``."""

    def __init__(
        self,
        output: TextIO | None,
        *,
        token: str | None = None,
        pid: int | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.output = output
        self.token = os.environ.get(OSC7577_TOKEN_ENV) if token is None else token
        self.pid = os.getpid() if pid is None else pid
        self.clock = clock

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    def report(self, argv: Sequence[str], *, cwd: str | None = None) -> None:
        """Report ``argv`` as the command that resumes this session."""
        if not self.enabled or not self._is_terminal():
            return
        fields = self._report_fields(argv, cwd)
        if fields is None:
            # An unreportable command must not leave an earlier resume record behind.
            self.clear()
            return
        sequence = self._sequence(fields)
        if len(sequence.encode("utf-8")) > _MAX_SEQUENCE_BYTES:
            self.clear()
            return
        self._write(sequence)

    def clear(self) -> None:
        """Remove the resume record for this process after a user-initiated exit."""
        if not self.enabled or not self._is_terminal():
            return
        self._write(self._sequence(f"pid={self.pid}:time={int(self.clock())}:clear=1"))

    def _is_terminal(self) -> bool:
        with suppress(OSError):
            return self.output is not None and self.output.isatty()
        return False

    def _report_fields(self, argv: Sequence[str], cwd: str | None) -> str | None:
        try:
            if not argv or len(argv) > _MAX_ARGV_ELEMENTS or not argv[0]:
                return None
            encoded = [_encode_field(arg) for arg in argv]
            fields = f"pid={self.pid}:time={int(self.clock())}:argv={','.join(encoded)}"
            if cwd is not None:
                if not os.path.isabs(cwd):
                    return None
                fields += f":cwd={_encode_field(cwd)}"
        except (ValueError, UnicodeEncodeError):
            return None
        return fields

    def _sequence(self, fields: str) -> str:
        mac = sha256(f"{fields}:{self.token}".encode()).hexdigest()
        return f"\x1b]7577;{fields}:mac={mac}\x1b\\"

    def _write(self, sequence: str) -> None:
        with suppress(OSError):
            if self.output is not None:
                self.output.write(sequence)
                self.output.flush()
