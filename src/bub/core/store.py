from __future__ import annotations

import asyncio
import inspect
import itertools
import json
import threading
import uuid
import weakref
from collections import deque
from collections.abc import Callable, Coroutine, Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, time
from datetime import date as date_type
from pathlib import Path
from typing import Any, Literal, NoReturn, Protocol, Self, overload

from loguru import logger
from typing_extensions import TypeIs

from bub.core.tape import TapeEntry
from bub.errors import BubError, ErrorKind


class TapeStore(Protocol):
    """Append-only tape storage interface."""

    def list_tapes(self) -> list[str]: ...

    def reset(self, tape: str) -> None: ...

    def fetch_all(self, query: TapeQuery) -> Iterable[TapeEntry]: ...

    def append(self, tape: str, entry: TapeEntry) -> None: ...


class AsyncTapeStore(Protocol):
    """Async append-only tape storage interface."""

    async def list_tapes(self) -> list[str]: ...

    async def reset(self, tape: str) -> None: ...

    async def fetch_all(self, query: TapeQuery) -> Iterable[TapeEntry]: ...

    async def append(self, tape: str, entry: TapeEntry) -> None: ...


def is_async_tape_store(store: TapeStore | AsyncTapeStore) -> TypeIs[AsyncTapeStore]:
    return hasattr(store, "append") and inspect.iscoroutinefunction(store.append)


@dataclass(frozen=True)
class TapeQuery[T: TapeStore | AsyncTapeStore]:
    tape: str
    store: T
    _query: str | None = None
    _after_anchor: str | None = None
    _after_last: bool = False
    _between_anchors: tuple[str, str] | None = None
    _between_dates: tuple[str | None, str | None] | None = None
    _kinds: tuple[str, ...] = field(default_factory=tuple)
    _limit: int | None = None

    def query(self, value: str) -> Self:
        return replace(self, _query=value)

    def after_anchor(self, name: str) -> Self:
        if not name:
            return replace(self, _after_anchor=None, _after_last=False)
        return replace(self, _after_anchor=name, _after_last=False)

    def last_anchor(self) -> Self:
        return replace(self, _after_anchor=None, _after_last=True)

    def between_anchors(self, start: str, end: str) -> Self:
        return replace(self, _between_anchors=(start, end))

    def between_dates(self, start: str | date_type | None, end: str | date_type | None) -> Self:
        """Filter by inclusive date bounds, using None for an open end."""
        if start is None and end is None:
            return replace(self, _between_dates=None)
        start_value = start.isoformat() if isinstance(start, date_type) else start
        end_value = end.isoformat() if isinstance(end, date_type) else end
        return replace(self, _between_dates=(start_value, end_value))

    def kinds(self, *kinds: str) -> Self:
        return replace(self, _kinds=kinds)

    def limit(self, value: int) -> Self:
        return replace(self, _limit=value)

    @overload
    def all(self: TapeQuery[TapeStore]) -> Iterable[TapeEntry]: ...

    @overload
    async def all(self: TapeQuery[AsyncTapeStore]) -> Iterable[TapeEntry]: ...

    def all(self) -> Iterable[TapeEntry] | Coroutine[None, None, Iterable[TapeEntry]]:
        return self.store.fetch_all(self)


def _anchor_index(
    entries: Sequence[TapeEntry],
    name: str | None,
    *,
    default: int,
    forward: bool,
    start: int = 0,
) -> int:
    rng = range(start, len(entries)) if forward else range(len(entries) - 1, start - 1, -1)
    for idx in rng:
        entry = entries[idx]
        if entry.kind != "anchor":
            continue
        if name is not None and entry.payload.get("name") != name:
            continue
        return idx
    return default


def _parse_datetime_boundary(value: str, *, is_end: bool) -> datetime:
    if "T" not in value and " " not in value:
        try:
            parsed_date = date_type.fromisoformat(value)
        except ValueError:
            pass
        else:
            boundary_time = time.max if is_end else time.min
            return datetime.combine(parsed_date, boundary_time, tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        try:
            parsed_date = date_type.fromisoformat(value)
        except ValueError as exc:
            raise BubError(ErrorKind.INVALID_INPUT, f"Invalid ISO date or datetime: '{value}'.") from exc
        boundary_time = time.max if is_end else time.min
        parsed = datetime.combine(parsed_date, boundary_time, tzinfo=UTC)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_datetime_range(start: str | None, end: str | None) -> tuple[datetime, datetime]:
    start_dt = _parse_datetime_boundary(start, is_end=False) if start is not None else datetime.min.replace(tzinfo=UTC)
    end_dt = _parse_datetime_boundary(end, is_end=True) if end is not None else datetime.max.replace(tzinfo=UTC)
    if start_dt > end_dt:
        raise BubError(ErrorKind.INVALID_INPUT, "Start date must be earlier than or equal to end date.")
    return start_dt, end_dt


def _entry_in_datetime_range(entry: TapeEntry, start_dt: datetime, end_dt: datetime) -> bool:
    entry_dt = _parse_datetime_boundary(entry.date, is_end=False)
    return start_dt <= entry_dt <= end_dt


def _entry_matches_query(entry: TapeEntry, query: str) -> bool:
    needle = query.casefold()
    haystack = json.dumps(
        {
            "kind": entry.kind,
            "date": entry.date,
            "payload": entry.payload,
            "meta": entry.meta,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    ).casefold()
    # Quotes, backslashes and newlines in the text are escaped in the JSON.
    escaped = json.dumps(query, ensure_ascii=False)[1:-1].casefold()
    return needle in haystack or escaped in haystack


class InMemoryQueryMixin:
    """Mixin to implement in-memory query support for simple stores."""

    def read(self, tape: str) -> list[TapeEntry] | None:
        raise NotImplementedError("InMemoryQueryMixin requires a read() method to be implemented.")

    def fetch_all(self, query: TapeQuery) -> Iterable[TapeEntry]:
        return _apply_query(self.read(query.tape) or [], query)


def _apply_query(entries: Sequence[TapeEntry], query: TapeQuery) -> list[TapeEntry]:  # noqa: C901
    """Return the entries of one tape that ``query`` selects."""
    start_index = 0
    end_index: int | None = None

    if query._between_anchors is not None:
        start_name, end_name = query._between_anchors
        start_idx = _anchor_index(entries, start_name, default=-1, forward=False)
        if start_idx < 0:
            raise BubError(ErrorKind.NOT_FOUND, f"Anchor '{start_name}' was not found.")
        end_idx = _anchor_index(entries, end_name, default=-1, forward=True, start=start_idx + 1)
        if end_idx < 0:
            raise BubError(ErrorKind.NOT_FOUND, f"Anchor '{end_name}' was not found.")
        start_index = min(start_idx + 1, len(entries))
        end_index = min(max(start_index, end_idx), len(entries))
    elif query._after_last:
        anchor_index = _anchor_index(entries, None, default=-1, forward=False)
        if anchor_index < 0:
            raise BubError(ErrorKind.NOT_FOUND, "No anchors found in tape.")
        start_index = min(anchor_index + 1, len(entries))
    elif query._after_anchor is not None:
        anchor_index = _anchor_index(entries, query._after_anchor, default=-1, forward=False)
        if anchor_index < 0:
            raise BubError(ErrorKind.NOT_FOUND, f"Anchor '{query._after_anchor}' was not found.")
        start_index = min(anchor_index + 1, len(entries))

    sliced = list(entries[start_index:end_index])
    if query._between_dates is not None:
        bounds = _parse_datetime_range(*query._between_dates)
        sliced = [entry for entry in sliced if _entry_in_datetime_range(entry, *bounds)]
    if query._query:
        sliced = [entry for entry in sliced if _entry_matches_query(entry, query._query)]
    if query._kinds:
        sliced = [entry for entry in sliced if entry.kind in query._kinds]
    if query._limit is not None:
        sliced = sliced[: query._limit]
    return sliced


class InMemoryTapeStore(InMemoryQueryMixin):
    """In-memory tape storage."""

    def __init__(self) -> None:
        self._tapes: dict[str, list[TapeEntry]] = {}
        self._next_id: dict[str, int] = {}

    def list_tapes(self) -> list[str]:
        return sorted(self._tapes.keys())

    def reset(self, tape: str) -> None:
        self._tapes.pop(tape, None)
        self._next_id.pop(tape, None)

    def read(self, tape: str, start: int = 0) -> list[TapeEntry] | None:
        """Return copies of the tape's entries, skipping the first ``start``."""
        entries = self._tapes.get(tape)
        if entries is None:
            return None
        return [entry.copy() for entry in entries[start:]]

    def append(self, tape: str, entry: TapeEntry) -> None:
        next_id = self._next_id.get(tape, 1)
        self._next_id[tape] = next_id + 1
        stored = TapeEntry(next_id, entry.kind, dict(entry.payload), dict(entry.meta), entry.date)
        self._tapes.setdefault(tape, []).append(stored)


@dataclass(slots=True)
class _DetachedOp:
    """A thread-backed write or reset left running after its caller was cancelled."""

    task: asyncio.Task[None]
    kind: Literal["append", "reset"]
    entry: TapeEntry | None = None


class AsyncTapeStoreAdapter:
    """Adapt a sync TapeStore to AsyncTapeStore.

    Thread-backed mutations cannot be interrupted once started, so cancellation
    detaches the in-flight worker task via ``asyncio.shield`` and propagates
    immediately. Subsequent operations on the same tape wait for the detached
    task to settle and skip repeating an ``append`` or ``reset`` that already
    succeeded.
    """

    def __init__(self, store: TapeStore) -> None:
        self._store = store
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._inflight: dict[str, _DetachedOp] = {}
        self._unclaimed_appends: dict[str, deque[TapeEntry]] = {}
        self._unclaimed_resets: set[str] = set()

    @staticmethod
    def _ignore_unretrieved_exception(task: asyncio.Task[None]) -> None:
        if not task.cancelled():
            task.exception()

    def _tape_lock(self, tape: str) -> asyncio.Lock:
        lock = self._locks.get(tape)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[tape] = lock
        return lock

    async def _settle_inflight(self, tape: str) -> None:
        inflight = self._inflight.get(tape)
        if inflight is None:
            return
        try:
            await asyncio.shield(inflight.task)
        except asyncio.CancelledError:
            if inflight.task.cancelled():
                self._inflight.pop(tape, None)
            raise
        except Exception:
            self._inflight.pop(tape, None)
            return
        self._inflight.pop(tape, None)
        if inflight.kind == "reset":
            self._unclaimed_appends.pop(tape, None)
            self._unclaimed_resets.add(tape)
        elif inflight.entry is not None:
            self._unclaimed_resets.discard(tape)
            self._unclaimed_appends.setdefault(tape, deque(maxlen=64)).append(inflight.entry)

    async def _run_detached(
        self,
        tape: str,
        kind: Literal["append", "reset"],
        func: Callable[..., None],
        *args: Any,
        entry: TapeEntry | None = None,
    ) -> None:
        task = asyncio.create_task(asyncio.to_thread(func, *args))
        task.add_done_callback(self._ignore_unretrieved_exception)
        self._inflight[tape] = _DetachedOp(task=task, kind=kind, entry=entry)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                self._inflight.pop(tape, None)
            raise
        except Exception:
            self._inflight.pop(tape, None)
            raise
        self._inflight.pop(tape, None)

    async def list_tapes(self) -> list[str]:
        return await asyncio.to_thread(self._store.list_tapes)

    async def reset(self, tape: str) -> None:
        async with self._tape_lock(tape):
            await self._settle_inflight(tape)
            if tape in self._unclaimed_resets:
                self._unclaimed_resets.discard(tape)
                return
            self._unclaimed_appends.pop(tape, None)
            await self._run_detached(tape, "reset", self._store.reset, tape)

    async def fetch_all(self, query: TapeQuery) -> Iterable[TapeEntry]:
        async with self._tape_lock(query.tape):
            await self._settle_inflight(query.tape)
            return await asyncio.to_thread(self._store.fetch_all, query)

    async def append(self, tape: str, entry: TapeEntry) -> None:
        async with self._tape_lock(tape):
            await self._settle_inflight(tape)
            if unclaimed := self._unclaimed_appends.get(tape):
                try:
                    unclaimed.remove(entry)
                except ValueError:
                    pass
                else:
                    if not unclaimed:
                        self._unclaimed_appends.pop(tape, None)
                    return
            self._unclaimed_resets.discard(tape)
            await self._run_detached(tape, "append", self._store.append, tape, entry, entry=entry.copy())


class UnavailableTapeStore:
    """Sync TapeStore sentinel that always fails with a clear message."""

    def __init__(self, message: str) -> None:
        self._message = message

    def _raise(self) -> NoReturn:
        raise BubError(ErrorKind.INVALID_INPUT, self._message)

    def list_tapes(self) -> list[str]:
        self._raise()

    def reset(self, tape: str) -> None:
        self._raise()

    def fetch_all(self, query: TapeQuery) -> Iterable[TapeEntry]:
        self._raise()

    def append(self, tape: str, entry: TapeEntry) -> None:
        self._raise()


FORK_META_KEY = "fork_id"

# Forks that write through and have not been flushed.
_LIVE_FORKS: weakref.WeakSet[ForkTapeStore] = weakref.WeakSet()


class ForkTapeStore:
    """An overlay on ``parent`` for one tape and its sidecar tapes.

    Entries appended to those tapes are kept in memory as written, so reads return them
    with their media content. The parent gets a copy holding only the text parts.

    With ``write_through``, each entry is copied to the parent as it is appended, so a
    run's records survive the process. A copy that fails to write is retried, in order,
    by the next append and by :meth:`flush`. Without it, nothing reaches the parent.

    Copies in the parent carry the fork's ID in ``meta["fork_id"]``: ``key``, or a random
    ID without one. The fork skips the copies it wrote when it reads the parent, and
    returns its own entries instead. It also skips the copies written by other forks in
    this process that have not been flushed yet, so a fork reads another's entries only
    once that fork is done. Copies that earlier forks wrote under the same ``key`` are read
    like any other parent entry.
    """

    def __init__(
        self,
        parent: AsyncTapeStore,
        tape: str,
        *,
        sidecars: Iterable[str] = (),
        write_through: bool = False,
        key: str | None = None,
    ) -> None:
        self._parent = parent
        self._store = InMemoryTapeStore()
        self._tape = tape
        self._sidecars = tuple(dict.fromkeys(sidecars))
        self._managed_tapes = {tape, *self._sidecars}
        self._write_through = write_through
        self._fork_id = key or uuid.uuid4().hex[:12]
        # With a key, other forks write copies under the same ID; the dates tell this fork's apart.
        self._copied_dates: dict[str, set[str]] | None = {} if key else None
        self._reset_tapes: set[str] = set()
        self._pending_resets: set[str] = set()
        self._flushed: dict[str, int] = {}
        self._flush_failed: set[str] = set()
        self._flush_lock = asyncio.Lock()
        if write_through:
            _LIVE_FORKS.add(self)

    def _other_live_forks(self, tape: str) -> list[ForkTapeStore]:
        return [fork for fork in list(_LIVE_FORKS) if fork is not self and tape in fork._managed_tapes]

    def _wrote(self, tape: str, entry: TapeEntry) -> bool:
        """Whether ``entry`` is a copy this fork wrote to the parent."""
        if entry.meta.get(FORK_META_KEY) != self._fork_id:
            return False
        return self._copied_dates is None or entry.date in self._copied_dates.get(tape, ())

    @staticmethod
    def _written_by(forks: Iterable[ForkTapeStore], tape: str, entry: TapeEntry) -> bool:
        return any(fork._wrote(tape, entry) for fork in forks)

    async def list_tapes(self) -> list[str]:
        return await self._parent.list_tapes()

    async def reset(self, tape: str) -> None:
        if tape not in self._managed_tapes:
            await self._parent.reset(tape)
            return
        async with self._flush_lock:
            self._store.reset(tape)
            self._reset_tapes.add(tape)
            self._pending_resets.add(tape)
            self._flushed.pop(tape, None)
            if self._copied_dates is not None:
                self._copied_dates.pop(tape, None)
        if self._write_through:
            await self._write_through_flush(tape)

    async def fetch_all(self, query: TapeQuery[AsyncTapeStore]) -> Iterable[TapeEntry]:
        if query.tape not in self._managed_tapes:
            return await self._parent.fetch_all(query)

        others = self._other_live_forks(query.tape)
        if query._between_anchors is not None:
            # Either anchor may be in the parent or in this fork.
            return await self._fetch_without(others, query)
        parent_entries = await self._fetch_parent(query, others)
        # Checked after the fetch, so an anchor added meanwhile is seen.
        if others and await self._anchored_by(others, query):
            return await self._fetch_without(others, query)
        this_entries, after_own_anchor = self._fetch_local(query, others)
        entries = itertools.chain([] if after_own_anchor else parent_entries, this_entries)
        return itertools.islice(entries, query._limit) if query._limit is not None else entries

    def _fetch_local(
        self, query: TapeQuery[AsyncTapeStore], others: list[ForkTapeStore]
    ) -> tuple[list[TapeEntry], bool]:
        """Return the fork's entries that ``query`` selects, and whether one of its anchors bounds them."""
        bounds = _parse_datetime_range(*query._between_dates) if query._between_dates is not None else None
        entries: list[TapeEntry] = []
        after_anchor = False
        for entry in self._store.read(query.tape) or []:
            if self._written_by(others, query.tape, entry):
                continue
            if entry.kind == "anchor":  # noqa: SIM102
                if query._after_last or (query._after_anchor and entry.payload.get("name") == query._after_anchor):
                    entries.clear()
                    after_anchor = True
                    continue
            if bounds is not None and not _entry_in_datetime_range(entry, *bounds):
                continue
            if query._kinds and entry.kind not in query._kinds:
                continue
            if query._query and not _entry_matches_query(entry, query._query):
                continue
            entries.append(entry)
        return entries, after_anchor

    async def _fetch_parent(self, query: TapeQuery[AsyncTapeStore], others: list[ForkTapeStore]) -> Iterable[TapeEntry]:
        """Answer ``query`` from the parent, without the copies of this fork and the ``others`` forks."""
        if query.tape in self._reset_tapes:
            return []
        # The parent counts the copies left out here toward a limit, so the caller applies the limit.
        parent_query = replace(query, _limit=None) if others or self._flushed.get(query.tape) else query
        try:
            fetched = await self._parent.fetch_all(parent_query)
        except Exception:
            return []
        return (entry for entry in fetched if not self._written_by([self, *others], query.tape, entry))

    async def _anchored_by(self, others: list[ForkTapeStore], query: TapeQuery[AsyncTapeStore]) -> bool:
        """Whether the parent may have applied ``query`` from an anchor of the ``others`` forks."""
        if query.tape in self._reset_tapes:
            return False
        if not (query._after_last or query._after_anchor or query._between_anchors):
            return False
        try:
            anchors = await self._parent.fetch_all(TapeQuery(tape=query.tape, store=query.store, _kinds=("anchor",)))
        except Exception:
            return False
        return any(self._written_by(others, query.tape, entry) for entry in anchors)

    async def _fetch_without(
        self, others: list[ForkTapeStore], query: TapeQuery[AsyncTapeStore]
    ) -> Iterable[TapeEntry]:
        """Answer ``query`` over the whole tape without the entries of the ``others`` forks.

        For when the parent cannot apply the query: it would start from an anchor one of
        those forks added, or it lacks the anchors this fork added.
        """
        fetched: Iterable[TapeEntry] = []
        if query.tape not in self._reset_tapes:
            try:
                fetched = await self._parent.fetch_all(TapeQuery(tape=query.tape, store=query.store))
            except Exception:
                fetched = []
        visible = [entry for entry in fetched if not self._written_by([self, *others], query.tape, entry)]
        local = [e for e in self._store.read(query.tape) or [] if not self._written_by(others, query.tape, e)]
        return _apply_query([*visible, *local], query)

    @staticmethod
    def _redact_prompt(prompt: list[dict]) -> Any:
        if not isinstance(prompt, list):
            return prompt
        new_prompt = []
        for part in prompt:
            if part.get("type") == "text":
                new_prompt.append(part)
        return new_prompt

    @staticmethod
    def _redact_payload(payload: dict) -> None:
        if "content" in payload:
            payload["content"] = ForkTapeStore._redact_prompt(payload["content"])
        elif "prompt" in payload:
            payload["prompt"] = ForkTapeStore._redact_prompt(payload["prompt"])

    async def append(self, tape: str, entry: TapeEntry) -> None:
        if tape not in self._managed_tapes:
            redacted = entry.copy()
            self._redact_payload(redacted.payload)
            await self._parent.append(tape, redacted)
            return
        self._store.append(tape, entry)
        if self._write_through:
            await self._write_through_flush(tape)

    async def _flush_tape(self, tape: str) -> int:
        """Copy the tape's entries that the parent does not hold yet, and return how many."""
        async with self._flush_lock:
            if tape in self._pending_resets:
                await self._parent.reset(tape)
                self._pending_resets.discard(tape)
            start = self._flushed.get(tape, 0)
            entries = self._store.read(tape, start) or []
            for offset, entry in enumerate(entries, start=1):
                self._redact_payload(entry.payload)
                entry.meta[FORK_META_KEY] = self._fork_id
                if self._copied_dates is not None:
                    self._copied_dates.setdefault(tape, set()).add(entry.date)
                await self._parent.append(tape, entry)
                self._flushed[tape] = start + offset
            return len(entries)

    async def _write_through_flush(self, tape: str) -> None:
        try:
            await self._flush_tape(tape)
        except Exception as exc:
            if tape not in self._flush_failed:
                self._flush_failed.add(tape)
                logger.warning('Failed to write tape "{}" through its fork, will retry: {}', tape, exc)
        else:
            self._flush_failed.discard(tape)

    async def flush(self) -> None:
        """Retry the copies that failed to write, and let other forks read this fork's entries.

        A main tape failure is raised. Does nothing without ``write_through``.
        """
        if not self._write_through:
            return
        try:
            await self._flush_pending()
        finally:
            _LIVE_FORKS.discard(self)

    async def _flush_pending(self) -> None:
        total = 0
        for sidecar in self._sidecars:
            try:
                total += await self._flush_tape(sidecar)
            except Exception as exc:
                logger.warning('Failed to merge sidecar "{}" into tape "{}": {}', sidecar, self._tape, exc)
                self._store.append(
                    self._tape,
                    TapeEntry.event(
                        "sidecar.merge",
                        {"tape": sidecar, "status": "error", "error": str(exc)},
                        context=False,
                    ),
                )

        total += await self._flush_tape(self._tape)
        if total:
            logger.info('Flushed {} pending entries of tape fork "{}"', total, self._tape)


class FileTapeStore(InMemoryQueryMixin):
    """TapeStore implementation that persists tapes as JSONL files under a directory."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._directory.mkdir(parents=True, exist_ok=True)
        self._tape_files: dict[str, TapeFile] = {}

    def _tape_file(self, tape: str) -> TapeFile:
        if tape not in self._tape_files:
            self._tape_files[tape] = TapeFile(self._directory / f"{tape}.jsonl")
        return self._tape_files[tape]

    def list_tapes(self) -> list[str]:
        return sorted(file.stem for file in self._directory.glob("*.jsonl") if file.stem.count("__") == 1)

    def reset(self, tape: str) -> None:
        self._tape_file(tape).reset()

    def append(self, tape: str, entry: TapeEntry) -> None:
        self._tape_file(tape).append(entry)

    def read(self, tape: str) -> list[TapeEntry] | None:
        return self._tape_file(tape).read()


class TapeFile:
    """Helper for one tape file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._read_entries: list[TapeEntry] = []
        self._read_offset = 0
        self._needs_newline = False

    def _next_id(self) -> int:
        if self._read_entries:
            return self._read_entries[-1].id + 1
        return 1

    def _reset(self) -> None:
        self._read_entries = []
        self._read_offset = 0
        self._needs_newline = False

    def reset(self) -> None:
        with self._lock:
            if self.path.exists():
                self.path.unlink()
            self._reset()

    def read(self) -> list[TapeEntry]:
        with self._lock:
            return self._read_locked()

    def _read_locked(self) -> list[TapeEntry]:
        if not self.path.exists():
            self._reset()
            return []

        file_size = self.path.stat().st_size
        if file_size < self._read_offset:
            # The file was truncated or replaced, so cached entries are stale.
            self._reset()

        with self.path.open("r", encoding="utf-8") as handle:
            handle.seek(self._read_offset)
            for raw_line in handle:
                self._needs_newline = not raw_line.endswith("\n")
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                entry = self.entry_from_payload(payload)
                if entry is not None:
                    self._read_entries.append(entry)
            self._read_offset = handle.tell()

        return list(self._read_entries)

    @staticmethod
    def entry_from_payload(payload: object) -> TapeEntry | None:
        if not isinstance(payload, dict):
            return None
        entry_id = payload.get("id")
        kind = payload.get("kind")
        entry_payload = payload.get("payload")
        meta = payload.get("meta")
        if not isinstance(entry_id, int):
            return None
        if not isinstance(kind, str):
            return None
        if not isinstance(entry_payload, dict):
            return None
        if not isinstance(meta, dict):
            meta = {}
        if "date" in payload:
            date = payload["date"]
        else:
            date = datetime.fromtimestamp(payload.get("timestamp", 0.0), tz=UTC).isoformat()
        return TapeEntry(entry_id, kind, dict(entry_payload), dict(meta), date)

    def append(self, entry: TapeEntry) -> None:
        with self._lock:
            # Keep cache and offset in sync before allocating new IDs.
            self._read_locked()
            with self.path.open("a", encoding="utf-8") as handle:
                next_id = self._next_id()
                stored = TapeEntry(next_id, entry.kind, dict(entry.payload), dict(entry.meta), entry.date)
                prefix = "\n" if self._needs_newline else ""
                handle.write(prefix + json.dumps(asdict(stored), ensure_ascii=False) + "\n")
                self._needs_newline = False
                self._read_entries.append(stored)
                self._read_offset = handle.tell()
