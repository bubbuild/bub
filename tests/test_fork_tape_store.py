from __future__ import annotations

import asyncio
import threading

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
@pytest.mark.parametrize("query", ['"ship it"', "C:\\Users\\me", "one\ntwo"])
async def test_fork_tape_text_search_matches_text_that_json_escapes(query: str) -> None:
    tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext()).scoped("test-tape")

    async with tape.fork_tape(merge_back=False) as forked:
        await forked.store.append(forked.name, TapeEntry.message({"content": f"before {query} after"}))
        await forked.store.append(forked.name, TapeEntry.message({"content": "unrelated"}))

        found = await forked.search(forked.query().query(query))

    assert [entry.payload["content"] for entry in found] == [f"before {query} after"]


@pytest.mark.asyncio
async def test_fork_without_write_through_never_writes_to_parent() -> None:
    parent = InMemoryTapeStore()
    store = ForkTapeStore(AsyncTapeStoreAdapter(parent), "test-tape")

    await store.append("test-tape", TapeEntry.event(name="step", data={"x": 1}))
    await store.flush()

    assert not parent.read("test-tape")


@pytest.mark.asyncio
async def test_fork_reset_without_write_through_preserves_parent_entries() -> None:
    parent = InMemoryTapeStore()
    store = ForkTapeStore(AsyncTapeStoreAdapter(parent), "test-tape")
    parent.append("test-tape", TapeEntry.event(name="before", data={"x": 1}))

    await store.reset("test-tape")
    await store.append("test-tape", TapeEntry.event(name="inside", data={"x": 2}))
    await store.flush()

    entries = parent.read("test-tape")
    assert entries is not None
    assert [entry.payload["name"] for entry in entries] == ["before"]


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

    await store.flush()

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
async def test_write_through_fork_flush_raises_when_main_tape_still_fails() -> None:
    flaky = _FlakyStore(InMemoryTapeStore())
    store = ForkTapeStore(flaky, "test-tape", write_through=True)
    flaky.failing = True
    await store.append("test-tape", TapeEntry.event(name="first"))

    with pytest.raises(OSError, match="disk full"):
        await store.flush()


@pytest.mark.asyncio
async def test_fork_reads_another_forks_entries_only_after_that_fork_is_flushed() -> None:
    parent = AsyncTapeStoreAdapter(InMemoryTapeStore())
    first = ForkTapeStore(parent, "test-tape", write_through=True)
    second = ForkTapeStore(parent, "test-tape", write_through=True)
    await first.append("test-tape", TapeEntry.event(name="first"))
    await second.append("test-tape", TapeEntry.event(name="second"))
    query = TapeQuery(tape="test-tape", store=second)

    assert _names(list(await second.fetch_all(query))) == ["second"]

    await first.flush()

    assert _names(list(await second.fetch_all(query))) == ["first", "second"]


@pytest.mark.asyncio
async def test_keyed_fork_reads_copies_an_earlier_fork_wrote_under_the_same_key() -> None:
    backing = InMemoryTapeStore()
    parent = AsyncTapeStoreAdapter(backing)
    earlier = ForkTapeStore(parent, "test-tape", write_through=True, key="thread-1")
    await earlier.append("test-tape", TapeEntry.event(name="earlier"))
    await earlier.flush()
    later = ForkTapeStore(parent, "test-tape", write_through=True, key="thread-1")
    await later.append("test-tape", TapeEntry.event(name="later"))
    other = ForkTapeStore(parent, "test-tape", write_through=True, key="thread-2")

    assert _names(list(await later.fetch_all(TapeQuery(tape="test-tape", store=later)))) == ["earlier", "later"]
    assert _names(list(await other.fetch_all(TapeQuery(tape="test-tape", store=other)))) == ["earlier"]
    assert [entry.meta["fork_id"] for entry in backing.read("test-tape") or []] == ["thread-1", "thread-1"]


@pytest.mark.asyncio
async def test_fork_keeps_its_context_when_an_unflushed_fork_adds_an_anchor() -> None:
    root = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext()).scoped("test-tape")
    await root.handoff(name="first")
    await root.append_event("before", {})

    async with root.fork_tape() as other, root.fork_tape() as fork:
        await other.handoff(name="second")
        await fork.append_event("inside", {})

        assert _names(await fork.search(fork.query().last_anchor())) == ["handoff", "before", "inside"]


class _RecordingStore(AsyncTapeStoreAdapter):
    """A parent store that records the queries it answers."""

    def __init__(self, store: InMemoryTapeStore) -> None:
        super().__init__(store)
        self.queries: list[TapeQuery] = []

    async def fetch_all(self, query: TapeQuery) -> list[TapeEntry]:
        self.queries.append(query)
        return list(await super().fetch_all(query))


@pytest.mark.asyncio
async def test_fork_reads_whole_parent_tape_only_when_an_unflushed_fork_added_an_anchor() -> None:
    parent = _RecordingStore(InMemoryTapeStore())
    root = Tape(parent, TapeContext()).scoped("test-tape")
    await root.handoff(name="first")
    await root.append_event("before", {})

    def whole_tape_reads() -> int:
        return sum(1 for query in parent.queries if not query._after_last and not query._kinds)

    async with root.fork_tape() as other, root.fork_tape() as fork:
        await other.append_event("hidden", {})
        await fork.append_event("inside", {})
        parent.queries.clear()

        assert _names(await fork.search(fork.query().last_anchor())) == ["handoff", "before", "inside"]
        assert whole_tape_reads() == 0

        await other.handoff(name="second")

        assert _names(await fork.search(fork.query().last_anchor())) == ["handoff", "before", "inside"]
        assert whole_tape_reads() == 1


@pytest.mark.asyncio
async def test_fork_reads_between_anchors_that_it_added_itself() -> None:
    root = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext()).scoped("test-tape")
    await root.append_event("before", {})

    async with root.fork_tape() as fork:
        await fork.handoff(name="first")
        await fork.append_event("inside", {})
        await fork.handoff(name="second")
        await fork.append_event("after", {})

        assert _names(await fork.search(fork.query().between_anchors("first", "second"))) == ["handoff", "inside"]


class _GatedSyncStore(InMemoryTapeStore):
    """Sync TapeStore whose first append or reset blocks its worker thread on an event."""

    def __init__(self, *, gate_reset: bool = False, fail_first: bool = False) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()
        self.gate_reset = gate_reset
        self.fail_first = fail_first
        self.reset_calls = 0
        self._gated = False

    def append(self, tape: str, entry: TapeEntry) -> None:
        if not self.gate_reset and not self._gated:
            self._gated = True
            self.started.set()
            assert self.release.wait(timeout=5)
            if self.fail_first:
                raise OSError("disk full")
        super().append(tape, entry)

    def reset(self, tape: str) -> None:
        self.reset_calls += 1
        if self.gate_reset and not self._gated:
            self._gated = True
            self.started.set()
            assert self.release.wait(timeout=5)
        super().reset(tape)


class _NativeAsyncStore:
    """Native AsyncTapeStore whose first append awaits an asyncio.Event and can be cancelled."""

    def __init__(self) -> None:
        self._backing = InMemoryTapeStore()
        self.started = asyncio.Event()
        self.cancelled = False
        self._gated = False

    async def list_tapes(self) -> list[str]:
        return self._backing.list_tapes()

    async def reset(self, tape: str) -> None:
        self._backing.reset(tape)

    async def fetch_all(self, query: TapeQuery) -> list[TapeEntry]:
        return list(self._backing.fetch_all(query))

    async def append(self, tape: str, entry: TapeEntry) -> None:
        if not self._gated:
            self._gated = True
            self.started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        self._backing.append(tape, entry)

    def read(self, tape: str) -> list[TapeEntry] | None:
        return self._backing.read(tape)


@pytest.mark.asyncio
async def test_cancelled_write_through_propagates_immediately_and_preserves_order() -> None:
    parent = _GatedSyncStore()
    fork = ForkTapeStore(AsyncTapeStoreAdapter(parent), "test-tape", write_through=True)

    write = asyncio.create_task(fork.append("test-tape", TapeEntry.event(name="first")))
    await asyncio.to_thread(parent.started.wait, 5)
    write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await write

    assert not parent.read("test-tape")
    parent.release.set()

    await fork.append("test-tape", TapeEntry.event(name="second"))
    await fork.flush()
    assert _names(parent.read("test-tape")) == ["first", "second"]


@pytest.mark.asyncio
async def test_cancelled_write_through_retries_entry_when_detached_write_fails() -> None:
    parent = _GatedSyncStore(fail_first=True)
    fork = ForkTapeStore(AsyncTapeStoreAdapter(parent), "test-tape", write_through=True)

    write = asyncio.create_task(fork.append("test-tape", TapeEntry.event(name="first")))
    await asyncio.to_thread(parent.started.wait, 5)
    write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await write

    parent.release.set()
    await fork.flush()
    assert _names(parent.read("test-tape")) == ["first"]


@pytest.mark.asyncio
async def test_reset_waits_for_cancelled_write_before_resetting_parent() -> None:
    parent = _GatedSyncStore()
    fork = ForkTapeStore(AsyncTapeStoreAdapter(parent), "test-tape", write_through=True)

    write = asyncio.create_task(fork.append("test-tape", TapeEntry.event(name="stale")))
    await asyncio.to_thread(parent.started.wait, 5)
    write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await write

    reset_task = asyncio.create_task(fork.reset("test-tape"))
    await asyncio.sleep(0)
    parent.release.set()
    await reset_task
    assert not parent.read("test-tape")

    await fork.append("test-tape", TapeEntry.event(name="fresh"))
    await fork.flush()
    assert _names(parent.read("test-tape")) == ["fresh"]


@pytest.mark.asyncio
async def test_cancelled_reset_is_not_replayed_after_parent_reset_succeeds() -> None:
    parent = _GatedSyncStore(gate_reset=True)
    parent.append("test-tape", TapeEntry.event(name="before"))
    fork = ForkTapeStore(AsyncTapeStoreAdapter(parent), "test-tape", write_through=True)

    reset_task = asyncio.create_task(fork.reset("test-tape"))
    await asyncio.to_thread(parent.started.wait, 5)
    reset_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reset_task

    assert _names(parent.read("test-tape")) == ["before"]
    parent.release.set()
    await fork.append("test-tape", TapeEntry.event(name="after"))
    await fork.flush()
    assert parent.reset_calls == 1
    assert _names(parent.read("test-tape")) == ["after"]


@pytest.mark.asyncio
async def test_cancelled_write_in_one_fork_is_not_duplicated_when_another_fork_writes_first() -> None:
    parent = _GatedSyncStore()
    adapter = AsyncTapeStoreAdapter(parent)
    first = ForkTapeStore(adapter, "test-tape", write_through=True)
    second = ForkTapeStore(adapter, "test-tape", write_through=True)

    write = asyncio.create_task(first.append("test-tape", TapeEntry.event(name="first")))
    await asyncio.to_thread(parent.started.wait, 5)
    write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await write

    parent.release.set()
    await second.append("test-tape", TapeEntry.event(name="second"))
    await first.flush()
    await second.flush()
    assert _names(parent.read("test-tape")) == ["first", "second"]


@pytest.mark.asyncio
async def test_native_async_store_cancels_directly_and_retries_on_flush() -> None:
    parent = _NativeAsyncStore()
    fork = ForkTapeStore(parent, "test-tape", write_through=True)

    write = asyncio.create_task(fork.append("test-tape", TapeEntry.event(name="first")))
    await parent.started.wait()
    write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await write

    assert parent.cancelled
    assert not parent.read("test-tape")

    await fork.append("test-tape", TapeEntry.event(name="second"))
    await fork.flush()
    assert _names(parent.read("test-tape")) == ["first", "second"]
