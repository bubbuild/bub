from __future__ import annotations

from dataclasses import dataclass

import pytest

import bub.builtin.tools as builtin_tools
from bub.builtin.tools import tape_search
from bub.core.store import AsyncTapeStoreAdapter, InMemoryTapeStore
from bub.core.tape import Tape, TapeContext, TapeEntry
from bub.core.tools import ToolContext


@dataclass(frozen=True)
class _FakeEntry:
    date: str
    payload: object


class _FakeTapes:
    def __init__(self, entries: list[_FakeEntry]) -> None:
        self._entries = entries

    def scoped(self, _tape: str) -> _FakeTapes:
        return self

    def query(self) -> _FakeQuery:
        return _FakeQuery()

    async def search(self, _query: object) -> list[_FakeEntry]:
        return list(self._entries)


class _FakeQuery:
    def query(self, _value: str) -> _FakeQuery:
        return self

    def kinds(self, *_kinds: str) -> _FakeQuery:
        return self

    def limit(self, _value: int) -> _FakeQuery:
        return self

    def between_dates(self, _start: str | None, _end: str | None) -> _FakeQuery:
        return self


class _FakeAgent:
    def __init__(self, entries: list[_FakeEntry]) -> None:
        self.tapes = _FakeTapes(entries)


@pytest.mark.asyncio
async def test_tape_search_reports_shown_matches_and_filtered_count(monkeypatch) -> None:
    entries = [
        _FakeEntry(date="2026-01-01T00:00:00Z", payload={"content": "ok"}),
        _FakeEntry(date="2026-01-01T00:00:01Z", payload={"content": "[tape.search]: 1 matches"}),
    ]
    monkeypatch.setattr(builtin_tools, "_get_agent", lambda _context: _FakeAgent(entries))

    output = await tape_search.run(query="x", context=ToolContext(tape=_FakeTapes(entries), run_id="run", state={}))

    assert output == {"matches": [{"date": "2026-01-01T00:00:00Z", "content": {"content": "ok"}}], "filtered": 1}
    assert tape_search.render(output).splitlines()[0] == "[tape.search]: 1 matches (1 filtered)"


@pytest.mark.asyncio
async def test_tape_search_reports_zero_filtered_explicitly(monkeypatch) -> None:
    entries = [
        _FakeEntry(date="2026-01-01T00:00:00Z", payload={"content": "a"}),
        _FakeEntry(date="2026-01-01T00:00:01Z", payload={"content": "b"}),
    ]
    monkeypatch.setattr(builtin_tools, "_get_agent", lambda _context: _FakeAgent(entries))

    output = await tape_search.run(query="x", context=ToolContext(tape=_FakeTapes(entries), run_id="run", state={}))

    assert tape_search.render(output).splitlines()[0] == "[tape.search]: 2 matches (0 filtered)"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start", "end", "limit", "wanted"),
    [
        ("2026-01-02", "2026-01-02", 2, ["parent match", "fork match"]),
        ("2026-01-02", None, 10, ["parent match", "fork match", "fork after"]),
        (None, "2026-01-02", 10, ["parent match", "fork before", "fork match"]),
    ],
)
async def test_tape_search_filters_fork_entries_by_date(
    start: str | None, end: str | None, limit: int, wanted: list[str]
) -> None:
    async def search(tape: Tape) -> list[str]:
        result = await tape_search.run(
            query="",
            start=start,
            end=end,
            limit=limit,
            context=ToolContext(tape=tape, run_id="run", state={}),
        )
        return [entry["content"]["content"] for entry in result["matches"]]

    root = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext()).scoped("session")
    await root.store.append(
        root.name, TapeEntry(0, "message", {"content": "parent match"}, date="2026-01-02T00:00:00Z")
    )
    async with root.fork_tape() as fork:
        for content, ts in (
            ("fork before", "2026-01-01T23:59:59Z"),
            ("fork match", "2026-01-03T00:59:59+01:00"),
            ("fork after", "2026-01-03T00:00:00Z"),
        ):
            await fork.store.append(fork.name, TapeEntry(0, "message", {"content": content}, date=ts))

        assert await search(fork) == wanted

    assert await search(root) == wanted
