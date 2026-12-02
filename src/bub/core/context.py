"""Tape context helpers."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

import republic

from bub.core.tape import TapeContext, TapeEntry, to_message
from bub.core.tools import result_content

INTERRUPTED_TOOL_RESULT = "[interrupted: the run stopped before this tool call returned a result]"


def default_tape_context() -> TapeContext:
    """Return a context that replays the chat recorded by the agent loop, tool calls included, since the last anchor."""

    return TapeContext(select=_select_messages)


def _select_messages(entries: Iterable[TapeEntry], _context: TapeContext) -> list[republic.Message]:
    # Each group holds the messages of one entry. A tool call's results get the group
    # after its call, wherever their entry is: runs on one tape may interleave entries.
    groups: list[list[republic.Message]] = []
    calls: dict[str, republic.ToolCall] = {}
    pending: dict[Any, _PendingCalls] = {}

    for entry in entries:
        match entry.kind:
            case "anchor":
                groups.append([_anchor_message(entry)])
            case "message":
                if isinstance(entry.payload, dict):
                    groups.append([to_message(entry.payload, calls)])
            case "tool_call":
                run_id = entry.meta.get("run_id")
                _interrupt(pending.pop(run_id, None))
                if (message := _tool_call_message(calls, entry)) is not None:
                    results: list[republic.Message] = []
                    groups += [[message], results]
                    pending[run_id] = (list(message.tool_calls), results)
            case "tool_result":
                if (answered := pending.pop(entry.meta.get("run_id"), None)) is not None:
                    _append_tool_result_entry(answered[1], answered[0], entry)
    for unanswered in pending.values():
        _interrupt(unanswered)
    return [message for group in groups for message in group]


type _PendingCalls = tuple[list[republic.ToolCall], list[republic.Message]]


def _interrupt(pending: _PendingCalls | None) -> None:
    """Answer calls whose results were never recorded, as when the process died mid-step."""
    if pending is not None:
        calls, results = pending
        results.extend(republic.tool(call, INTERRUPTED_TOOL_RESULT, is_error=True) for call in calls)


def _anchor_message(entry: TapeEntry) -> republic.Message:
    payload = entry.payload
    content = f"[Anchor created: {payload.get('name')}]: {json.dumps(payload.get('state'), ensure_ascii=False)}"
    return republic.assistant(content)


def _tool_call_message(calls: dict[str, republic.ToolCall], entry: TapeEntry) -> republic.Message | None:
    raw_calls = entry.payload.get("calls")
    if not isinstance(raw_calls, list) or not (tool_calls := [item for item in raw_calls if isinstance(item, dict)]):
        return None
    fields: dict[str, Any] = {key: entry.payload[key] for key in ("reasoning", "provider_data") if key in entry.payload}
    return to_message(
        {"role": "assistant", "content": entry.payload.get("content") or "", "tool_calls": tool_calls, **fields},
        calls,
    )


def _append_tool_result_entry(
    messages: list[republic.Message], pending_calls: list[republic.ToolCall], entry: TapeEntry
) -> None:
    results: Any = entry.payload.get("results")
    if not isinstance(results, list):
        return
    # Results without a recorded call cannot be expressed as tool messages.
    for call, result in zip(pending_calls, results, strict=False):
        messages.append(republic.tool(call, *result_content(result)))
