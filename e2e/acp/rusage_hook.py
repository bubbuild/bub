"""Run Bub's stdio ACP server and write trial artifacts without touching stdout."""

from __future__ import annotations

import atexit
import json
import os
import resource
import signal
import sys
import time
from contextlib import suppress
from pathlib import Path
from types import FrameType

LOG_DIR = Path("/logs/agent")


def last_assistant_message(tape: Path) -> tuple[str, str] | None:
    """Read the last assistant message, ignoring tool calls and incomplete lines."""
    latest = None
    with tape.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict) or entry.get("kind") != "message":
                continue
            message = entry.get("payload")
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            # Tape.record_chat stores the final answer as a string, not the tool-call payload.
            content = message.get("content")
            date = entry.get("date", "")
            if isinstance(content, str) and content.strip() and isinstance(date, str):
                latest = date, content
    return latest


def export_final_answer(log_dir: Path, bub_home: Path) -> None:
    output = log_dir / "output.txt"
    if output.exists():
        return

    latest = None
    for tape in (bub_home / "tapes").glob("*.jsonl"):
        if "__sidecar__" in tape.stem:
            continue
        with suppress(OSError):
            message = last_assistant_message(tape)
            if message is not None and (latest is None or message[0] > latest[0]):
                latest = message
    if latest is not None:
        # Exclusive creation also preserves output created while reading the tape.
        with output.open("x", encoding="utf-8") as handle:
            handle.write(latest[1])


def write_artifacts(started_at: float) -> None:
    usage = resource.getrusage(resource.RUSAGE_SELF)
    metrics = {
        "maxrss_kb": usage.ru_maxrss,  # Linux reports this in KiB.
        "utime_s": usage.ru_utime,
        "stime_s": usage.ru_stime,
        "wall_s": time.monotonic() - started_at,
    }
    with suppress(OSError):
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        (LOG_DIR / "rusage.json").write_text(json.dumps(metrics) + "\n", encoding="utf-8")
    with suppress(OSError, UnicodeError):
        bub_home = Path(os.environ["BUB_HOME"]).expanduser() if "BUB_HOME" in os.environ else Path.home() / ".bub"
        export_final_answer(LOG_DIR, bub_home)


def exit_on_term(signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(128 + signum)


def main() -> None:
    atexit.register(write_artifacts, time.monotonic())
    signal.signal(signal.SIGTERM, exit_on_term)

    from bub.__main__ import main as bub_main

    sys.argv = ["bub", "acp"]
    bub_main()


if __name__ == "__main__":
    main()
