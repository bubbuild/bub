import asyncio
from collections.abc import AsyncIterator, Coroutine, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

from bub.core.tape import TapeEntry
from bub.turn import TurnState


def exclude_none(d: dict[str, Any]) -> dict[str, Any]:
    """Exclude None values from a dictionary."""
    return {k: v for k, v in d.items() if v is not None}


async def finish_cleanup[T](task: asyncio.Task[T]) -> T:
    """Finish cleanup before propagating cancellation, including repeated cancellation."""
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if task.cancelled():
                raise
            cancelled = exc
    result = task.result()
    if cancelled is not None:
        raise cancelled
    return result


async def wait_until_stopped[T](coro: Coroutine[None, None, T], stop_event: asyncio.Event) -> T:
    """Run a coroutine until a stop event is set."""
    task = asyncio.create_task(coro)
    waiter = asyncio.create_task(stop_event.wait())
    try:
        _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if stop_event.is_set():
            task.cancel()
            await task
            raise asyncio.CancelledError("Operation cancelled due to stop event")
        return task.result()
    finally:
        task.cancel()
        waiter.cancel()
        await asyncio.gather(task, waiter, return_exceptions=True)


def workspace_from_state(state: TurnState) -> Path:
    raw = state.get("_runtime_workspace")
    if isinstance(raw, str) and raw.strip():
        return Path(raw).expanduser().resolve()
    return Path.cwd().resolve()


def get_entry_text(entry: TapeEntry) -> str:
    import yaml

    return yaml.safe_dump(entry.payload, allow_unicode=True)


async def maybe_context_manager(obj: Any, stack: AsyncExitStack) -> Any:
    """Enter the context manager if the obj is any kind of iterator, otherwise return the obj as is."""
    if isinstance(obj, AsyncIterator):
        obj = await stack.enter_async_context(asynccontextmanager(lambda: obj)())
    elif isinstance(obj, Iterator):
        obj = stack.enter_context(contextmanager(lambda: obj)())
    return obj
