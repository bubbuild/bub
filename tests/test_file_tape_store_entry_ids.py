from __future__ import annotations

from pathlib import Path

import pytest

from bub.core.sidecars import sidecar_tape_name
from bub.core.store import AsyncTapeStoreAdapter, FileTapeStore, ForkTapeStore
from bub.core.tape import TapeEntry


@pytest.mark.asyncio
async def test_file_tape_store_assigns_monotonic_ids_to_entries_written_through_forks(tmp_path) -> None:
    parent = FileTapeStore(directory=tmp_path)
    store = ForkTapeStore(AsyncTapeStoreAdapter(parent), "tape", write_through=True)
    await store.append("tape", TapeEntry.event(name="first", data={"n": 1}))

    store = ForkTapeStore(AsyncTapeStoreAdapter(parent), "tape", write_through=True)
    await store.append("tape", TapeEntry.event(name="second", data={"n": 2}))

    entries = parent.read("tape") or []
    assert [entry.id for entry in entries] == [1, 2]
    assert [entry.payload.get("name") for entry in entries] == ["first", "second"]


def test_append_preserves_last_record_without_trailing_newline(tmp_path: Path) -> None:
    path = tmp_path / "tape.jsonl"
    path.write_bytes(b'{"id":1,"kind":"event","payload":{"name":"first"}}')

    store = FileTapeStore(tmp_path)
    store.append("tape", TapeEntry.event(name="second"))

    entries = FileTapeStore(tmp_path).read("tape") or []
    assert [(entry.id, entry.payload["name"]) for entry in entries] == [(1, "first"), (2, "second")]


def test_file_tape_store_excludes_sidecar_tapes(tmp_path) -> None:
    store = FileTapeStore(directory=tmp_path)
    sidecar = sidecar_tape_name("session__id", "spill")
    store.append("session__id", TapeEntry.event(name="main"))
    store.append(sidecar, TapeEntry.event(name="spill"))

    assert store.list_tapes() == ["session__id"]
