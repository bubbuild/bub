from __future__ import annotations

import pytest

from bub.core.store import AsyncTapeStoreAdapter, ForkTapeStore, InMemoryTapeStore, TapeQuery
from bub.core.tape import Tape, TapeContext, TapeEntry
from bub.errors import BubError, ErrorKind


@pytest.mark.asyncio
async def test_fork_tape_text_search_filters_both_parent_and_fork_entries() -> None:
    parent = InMemoryTapeStore()
    tape = Tape(AsyncTapeStoreAdapter(parent), TapeContext()).scoped("test-tape")
    parent.append(tape.name, TapeEntry.message({"content": "parent match"}))
    parent.append(tape.name, TapeEntry.message({"content": "parent unrelated"}))

    async with tape.fork_tape(merge_back=False) as forked:
        await forked.store.append(forked.name, TapeEntry.message({"content": "fork unrelated"}))
        await forked.store.append(forked.name, TapeEntry.message({"content": "fork MATCH"}))
        query = forked.query().query("match").kinds("message").limit(2)

        assert [entry.payload["content"] for entry in await forked.search(query)] == ["parent match", "fork MATCH"]
        assert await forked.search(query.query("absent")) == []


@pytest.mark.asyncio
async def test_fork_merge_back_true_merges_entries() -> None:
    """With merge_back=True (default), forked entries are merged into the parent."""
    parent = InMemoryTapeStore()
    store = ForkTapeStore(AsyncTapeStoreAdapter(parent), "test-tape")

    await store.append("test-tape", TapeEntry.event(name="step", data={"x": 1}))
    await store.append("test-tape", TapeEntry.event(name="step", data={"x": 2}))
    await store.merge_back()

    entries = parent.read("test-tape")
    assert entries is not None
    assert len(entries) == 2


@pytest.mark.asyncio
async def test_fork_merge_back_false_discards_entries() -> None:
    """With merge_back=False, forked entries are NOT merged into the parent."""
    parent = InMemoryTapeStore()
    store = ForkTapeStore(AsyncTapeStoreAdapter(parent), "test-tape")

    await store.append("test-tape", TapeEntry.event(name="step", data={"x": 1}))

    entries = parent.read("test-tape")
    # No entries should have been merged
    assert entries is None or len(entries) == 0


@pytest.mark.asyncio
async def test_merge_back_can_be_called_without_entries() -> None:
    parent = InMemoryTapeStore()
    store = ForkTapeStore(AsyncTapeStoreAdapter(parent), "test-tape")

    await store.merge_back()

    entries = parent.read("test-tape")
    assert entries is None or len(entries) == 0


@pytest.mark.asyncio
async def test_fork_reset_with_merge_back_false_preserves_parent_entries() -> None:
    parent = InMemoryTapeStore()
    store = ForkTapeStore(AsyncTapeStoreAdapter(parent), "test-tape")
    parent.append("test-tape", TapeEntry.event(name="before", data={"x": 1}))

    await store.reset("test-tape")
    await store.append("test-tape", TapeEntry.event(name="inside", data={"x": 2}))

    entries = parent.read("test-tape")
    assert entries is not None
    assert [entry.payload["name"] for entry in entries] == ["before"]


@pytest.mark.asyncio
async def test_fork_reset_with_merge_back_true_replaces_parent_entries() -> None:
    parent = InMemoryTapeStore()
    store = ForkTapeStore(AsyncTapeStoreAdapter(parent), "test-tape")
    parent.append("test-tape", TapeEntry.event(name="before", data={"x": 1}))

    await store.reset("test-tape")
    await store.append("test-tape", TapeEntry.event(name="inside", data={"x": 2}))
    await store.merge_back()

    entries = parent.read("test-tape")
    assert entries is not None
    assert [entry.payload["name"] for entry in entries] == ["inside"]


@pytest.mark.asyncio
async def test_fork_reset_hides_parent_entries_during_fetch() -> None:
    parent = InMemoryTapeStore()
    store = ForkTapeStore(AsyncTapeStoreAdapter(parent), "test-tape")
    parent.append("test-tape", TapeEntry.event(name="before", data={"x": 1}))

    await store.reset("test-tape")
    await store.append("test-tape", TapeEntry.event(name="inside", data={"x": 2}))

    query = TapeQuery(tape="test-tape", store=store)
    entries = list(await store.fetch_all(query))

    assert [entry.payload["name"] for entry in entries] == ["inside"]


@pytest.mark.asyncio
async def test_reset_for_unbound_tape_resets_parent_immediately() -> None:
    parent = InMemoryTapeStore()
    store = ForkTapeStore(AsyncTapeStoreAdapter(parent), "other-tape")
    parent.append("test-tape", TapeEntry.event(name="before", data={"x": 1}))

    await store.reset("test-tape")

    entries = parent.read("test-tape")
    assert entries is None


@pytest.mark.asyncio
async def test_fork_store_preserves_multimodal_content_during_run_and_redacts_on_merge_back() -> None:
    parent = InMemoryTapeStore()
    store = ForkTapeStore(AsyncTapeStoreAdapter(parent), "test-tape")
    media_content = [
        {"type": "text", "text": "describe this"},
        {"type": "image", "media_type": "image/png", "url": "data:image/png;base64,AAAA"},
    ]

    await store.append("test-tape", TapeEntry.message({"role": "user", "content": media_content}))

    in_run = list(await store.fetch_all(TapeQuery(tape="test-tape", store=store)))
    assert len(in_run) == 1
    assert in_run[0].payload["content"] == media_content

    await store.merge_back()

    persisted = parent.read("test-tape")
    assert persisted is not None
    assert persisted[0].payload["content"] == [{"type": "text", "text": "describe this"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(("start", "end"), [("not-a-date", None), ("2026-01-03", "2026-01-02")])
async def test_fork_tape_rejects_invalid_date_bounds(start: str, end: str | None) -> None:
    root = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext()).scoped("session")
    async with root.fork_tape(merge_back=False) as fork:
        await fork.append_event("example", {})
        with pytest.raises(BubError) as caught:
            await fork.search(fork.query().between_dates(start, end))
        assert caught.value.kind is ErrorKind.INVALID_INPUT
