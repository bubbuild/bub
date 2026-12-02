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


class _FlakyStore(AsyncTapeStoreAdapter):
    """A parent store whose appends fail while ``failing`` is set."""

    failing = False

    async def append(self, tape: str, entry: TapeEntry) -> None:
        if self.failing:
            raise OSError("disk full")
        await super().append(tape, entry)


def _names(entries: list[TapeEntry] | None) -> list[str]:
    return [entry.payload["name"] for entry in entries or []]


@pytest.mark.asyncio
async def test_write_through_fork_persists_text_only_copy_while_reads_keep_media() -> None:
    parent = InMemoryTapeStore()
    store = ForkTapeStore(AsyncTapeStoreAdapter(parent), "test-tape", write_through=True)
    media_content = [
        {"type": "text", "text": "describe this"},
        {"type": "image", "media_type": "image/png", "url": "data:image/png;base64,AAAA"},
    ]

    await store.append("test-tape", TapeEntry.message({"role": "user", "content": media_content}))

    persisted = parent.read("test-tape") or []
    assert [entry.payload["content"] for entry in persisted] == [[{"type": "text", "text": "describe this"}]]
    in_run = list(await store.fetch_all(TapeQuery(tape="test-tape", store=store)))
    assert [entry.payload["content"] for entry in in_run] == [media_content]

    await store.merge_back()

    assert len(parent.read("test-tape") or []) == 1


@pytest.mark.asyncio
async def test_write_through_fork_limit_counts_parent_entries_written_by_others() -> None:
    parent = InMemoryTapeStore()
    store = ForkTapeStore(AsyncTapeStoreAdapter(parent), "test-tape", write_through=True)
    parent.append("test-tape", TapeEntry.event(name="before"))
    await store.append("test-tape", TapeEntry.event(name="inside"))
    parent.append("test-tape", TapeEntry.event(name="other"))

    entries = list(await store.fetch_all(TapeQuery(tape="test-tape", store=store).limit(2)))

    assert _names(entries) == ["before", "other"]


@pytest.mark.asyncio
async def test_write_through_fork_reads_only_entries_after_its_own_anchor() -> None:
    parent = InMemoryTapeStore()
    root = Tape(AsyncTapeStoreAdapter(parent), TapeContext()).scoped("test-tape")
    await root.handoff(name="first")
    await root.append_event("before", {})

    async with root.fork_tape() as fork:
        await fork.handoff(name="second")
        await fork.append_event("inside", {})

        assert _names(await fork.search(fork.query().last_anchor())) == ["handoff", "inside"]


@pytest.mark.asyncio
async def test_write_through_fork_reset_replaces_parent_entries_at_once() -> None:
    parent = InMemoryTapeStore()
    store = ForkTapeStore(AsyncTapeStoreAdapter(parent), "test-tape", write_through=True)
    parent.append("test-tape", TapeEntry.event(name="before"))

    await store.reset("test-tape")
    assert not parent.read("test-tape")

    await store.append("test-tape", TapeEntry.event(name="inside"))
    assert _names(parent.read("test-tape")) == ["inside"]


@pytest.mark.asyncio
async def test_write_through_fork_retries_failed_writes_in_order() -> None:
    parent = InMemoryTapeStore()
    flaky = _FlakyStore(parent)
    store = ForkTapeStore(flaky, "test-tape", write_through=True)

    flaky.failing = True
    await store.append("test-tape", TapeEntry.event(name="first"))
    assert not parent.read("test-tape")

    flaky.failing = False
    await store.append("test-tape", TapeEntry.event(name="second"))
    assert _names(parent.read("test-tape")) == ["first", "second"]


@pytest.mark.asyncio
async def test_write_through_fork_merge_back_raises_when_main_tape_still_fails() -> None:
    flaky = _FlakyStore(InMemoryTapeStore())
    store = ForkTapeStore(flaky, "test-tape", write_through=True)
    flaky.failing = True
    await store.append("test-tape", TapeEntry.event(name="first"))

    with pytest.raises(OSError, match="disk full"):
        await store.merge_back()
