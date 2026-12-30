"""Subagents: background child runs of a Bub agent, profiles, and lifecycle events."""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import AsyncGenerator, Collection, Iterable
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast

import republic
import yaml
from loguru import logger
from pydantic import BaseModel, Field

from bub.core.events import AgentEvent, EventBus, MessagesPending
from bub.core.tools import ToolContext, tool
from bub.streaming import StreamEvent
from bub.turn import TurnState
from bub.utils import finish_cleanup

if TYPE_CHECKING:
    from bub.builtin.agent import BubAgent
    from bub.core.tape import Tape

SubagentStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
TERMINAL_STATUSES: tuple[SubagentStatus, ...] = ("completed", "failed", "cancelled")
SUBAGENT_TOOL_NAME = SUBAGENT_CHANNEL = "subagent"
SUBAGENT_THREAD_PREFIX, SUBAGENT_INSTRUCTIONS_STATE_KEY = "subagent:", "_runtime_subagent_instructions"
PROFILES_DIR, DEFAULT_WAIT_TIMEOUT_SECONDS, MAX_RETAINED_TASKS = ".agents/agents", 60, 200
_PARENT_ONLY_KEYS = frozenset({
    "_runtime_thread_id",
    "_runtime_allowed_tools",
    "_runtime_tool_names",
    "_runtime_code_tools",
    "_runtime_tape",
    "allowed_skills",
    SUBAGENT_INSTRUCTIONS_STATE_KEY,
})


class SubAgentInput(BaseModel):
    prompt: str | list[dict] = Field(..., description="Task for the sub-agent (string or list of message parts).")
    agent: str | None = Field(None, description="Subagent profile name; its settings apply unless overridden.")
    description: str | None = Field(None, description="Short task label shown in task lists.")
    model: str | None = Field(None, description="Model for the sub-agent.")
    reasoning_effort: str | None = Field(None, description="Reasoning effort for the sub-agent's model.")
    session: str = Field("temp", description="'temp' (blank), 'fork' (copy current conversation), or a named session.")
    allowed_tools: list[str] | None = Field(None, description="Allowed tool names; defaults to parent's tools.")
    allowed_skills: list[str] | None = Field(None, description="Allowed skill names; defaults to parent's skills.")
    timeout_seconds: int | None = Field(None, gt=0, description="Stop the sub-agent after this many seconds.")


class SubAgentResult(TypedDict):
    task_id: str
    session_id: str
    status: SubagentStatus
    output: str
    errors: list[str]


@dataclass(frozen=True)
class SubagentProfile:
    name: str
    description: str
    instructions: str
    location: Path
    model: str | None = None
    tools: list[str] | None = None
    skills: list[str] | None = None
    reasoning_effort: str | None = None
    timeout_seconds: int | None = None


_EMPTY_PROFILE = SubagentProfile("", "", "", Path())


@dataclass(frozen=True)
class _RunConfig:
    agent: BubAgent
    model: str | None = None
    reasoning_effort: str | None = None
    allowed_tools: set[str] | None = None
    allowed_skills: list[str] | None = None
    instructions: str | None = None
    timeout_seconds: int | None = None


@dataclass(eq=False)
class SubagentTask:
    task_id: str
    session_id: str
    parent_session_id: str
    description: str
    model: str | None = None
    profile: str | None = None
    persistent: bool = False
    parent_call_id: str | None = None
    status: SubagentStatus = "queued"
    output: str = ""
    errors: list[str] = field(default_factory=list)
    usage: dict[str, Any] | None = None
    steps: int = 0
    tool_calls: int = 0
    last_tool: str | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    ended_at: float | None = None
    delivered: bool = False
    _parent_thread_id: str = field(default="", repr=False)
    _config: _RunConfig | None = field(default=None, repr=False)
    _events: EventBus | None = field(default=None, repr=False)
    _parent_state: TurnState = field(default_factory=dict, repr=False)
    _runner: asyncio.Task[None] | None = field(default=None, repr=False)
    _settlement: asyncio.Task[None] | None = field(default=None, repr=False)
    _done: asyncio.Event = field(default_factory=asyncio.Event, repr=False)

    @property
    def done(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @property
    def thread_id(self) -> str:
        return f"{SUBAGENT_THREAD_PREFIX}{self.task_id}"

    def result(self) -> SubAgentResult:
        return {
            "task_id": self.task_id,
            "session_id": self.session_id,
            "status": self.status,
            "output": self.output,
            "errors": list(self.errors),
        }

    async def wait(self) -> None:
        await self._done.wait()


@dataclass(kw_only=True)
class SubagentEvent(AgentEvent):
    task: SubagentTask


@dataclass(kw_only=True)
class SubagentStarted(SubagentEvent):
    pass


@dataclass(kw_only=True)
class SubagentOutput(SubagentEvent):
    event: StreamEvent


@dataclass(kw_only=True)
class SubagentFinished(SubagentEvent):
    pass


class SubagentManager:
    def __init__(self) -> None:
        self._tasks: dict[str, SubagentTask] = {}
        self._slots: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None
        self._reserved: dict[str, int] = {}

    @contextlib.asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None, None]:
        try:
            yield
        finally:
            await self._cancel_tasks([t for t in self._tasks.values() if not t._done.is_set()])

    def get(self, task_id: str) -> SubagentTask:
        if (task := self._tasks.get(task_id.strip())) is None:
            raise ValueError(f"unknown subagent task: {task_id}")
        return task

    def tasks(self, parent_session_id: str | None = None) -> list[SubagentTask]:
        return [
            t for t in self._tasks.values() if parent_session_id is None or t.parent_session_id == parent_session_id
        ]

    def unread(self, state: TurnState) -> list[SubagentTask]:
        return [
            t
            for t in self._tasks.values()
            if t._parent_state is state and not t.delivered and _matches_parent(t, state)
        ]

    async def start(
        self,
        config: _RunConfig,
        prompt: str | list[dict],
        context: ToolContext,
        *,
        session: str = "temp",
        description: str | None = None,
        profile: str | None = None,
        fork_from: Tape | None = None,
    ) -> SubagentTask:
        tid, persistent = f"sub-{uuid.uuid4().hex[:8]}", session not in ("temp", "fork")
        text = (
            prompt
            if isinstance(prompt, str)
            else next((str(p.get("text", "")) for p in prompt if p.get("type") == "text"), "")
        )
        desc = description or next((s for line in text.splitlines() if (s := line.strip())), "")[:120]
        task = SubagentTask(
            task_id=tid,
            session_id=session if persistent else f"temp/{tid}",
            parent_session_id=str(context.state.get("session_id") or ""),
            description=desc,
            model=config.model,
            profile=profile,
            persistent=persistent,
            parent_call_id=getattr(context, "call_id", None),
            _parent_thread_id=str(context.state.get("_runtime_thread_id") or ""),
            _config=config,
            _events=getattr(context, "events", None),
            _parent_state=context.state,
        )
        for old in [t for t in self._tasks.values() if t.done and t.delivered][
            : max(0, len(self._tasks) - MAX_RETAINED_TASKS + 1)
        ]:
            self._tasks.pop(old.task_id, None)
        self._tasks[tid] = task
        task._runner = asyncio.create_task(
            self._run(task, prompt, dict(context.state), fork_from), name=f"subagent {tid}"
        )
        return task

    @contextlib.asynccontextmanager
    async def _reserve(self, tasks: Iterable[SubagentTask]) -> AsyncGenerator[None, None]:
        ids = [t.task_id for t in tasks]
        for tid in ids:
            self._reserved[tid] = self._reserved.get(tid, 0) + 1
        try:
            yield
        finally:
            for tid in ids:
                if (count := self._reserved.get(tid, 0) - 1) > 0:
                    self._reserved[tid] = count
                else:
                    self._reserved.pop(tid, None)

    def collect_notifications(self, state: TurnState) -> list[SubagentTask]:
        ready = [
            t
            for t in self._tasks.values()
            if not t.delivered and t._done.is_set() and t.task_id not in self._reserved and _matches_parent(t, state)
        ]
        for task in ready:
            task.delivered = True
        return ready

    async def wait(
        self,
        tasks: Iterable[SubagentTask],
        timeout: float | None,
        *,
        any_task: bool = False,
        mark_delivered: bool = True,
    ) -> None:
        if not (task_list := list(tasks)):
            return
        async with self._reserve(task_list if mark_delivered else ()):
            waiters = [asyncio.create_task(t.wait()) for t in task_list]
            try:
                await asyncio.wait(
                    waiters,
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED if any_task else asyncio.ALL_COMPLETED,
                )
                if mark_delivered:
                    for t in task_list:
                        if t.done:
                            t.delivered = True
            finally:
                for w in waiters:
                    w.cancel()

    async def cancel(self, task_id: str) -> SubagentTask:
        task = self.get(task_id)
        async with self._reserve([task]):
            await self._cancel_tasks([task])
            task.delivered = True
        return task

    async def cancel_session(self, parent_session_id: str) -> int:
        running = [t for t in self.tasks(parent_session_id) if not t.done]
        await self._cancel_tasks(running)
        return len(running)

    async def steer(self, task: SubagentTask, message: str) -> bool:
        from bub.channels.message import ChannelMessage

        if task.done or task._config is None or (fw := getattr(task._config.agent, "framework", None)) is None:
            return False
        msg = ChannelMessage(
            session_id=task.session_id, channel=SUBAGENT_CHANNEL, chat_id=task.task_id, content=message
        )
        key: TurnState = {"session_id": task.session_id, "_runtime_thread_id": task.thread_id}
        return bool(await fw.steer_message(message=msg, session_id=task.session_id, state=key))

    async def _cancel_tasks(self, tasks: list[SubagentTask]) -> None:
        if not tasks:
            return
        runners = [t._runner for t in tasks if not t.done and t._runner is not None and not t._runner.done()]
        for r in runners:
            r.cancel()

        async def settle() -> None:
            await asyncio.gather(*runners, return_exceptions=True)
            await asyncio.gather(*(self._settle_once(t) for t in tasks))

        await finish_cleanup(asyncio.create_task(settle()))

    async def _emit(self, task: SubagentTask, event: SubagentEvent) -> None:
        if task._events is None:
            return
        try:
            await task._events.emit(event)
        except Exception:
            logger.exception("subagent.event_handler_failed event={}", type(event).__name__)

    async def _consume(self, task: SubagentTask, stream: Any) -> None:
        pending: list[str] = []
        try:
            async with aclosing(stream):
                async for ev in stream:
                    if ev.kind == "text":
                        pending.append(str(ev.data.get("delta", "")))
                    elif ev.kind == "tool_call":
                        calls = ev.data.get("tool_calls") or []
                        task.tool_calls += len(calls)
                        if calls and isinstance(calls[-1], dict):
                            task.last_tool = str(
                                calls[-1].get("name") or (calls[-1].get("function") or {}).get("name") or ""
                            )
                    elif ev.kind == "error":
                        task.errors.append(str(ev.data.get("message") or ev.data.get("error") or "unknown error"))
                    elif ev.kind == "final":
                        task.steps += 1
                        if not (ev.data.get("tool_calls") or ev.data.get("tool_results")):
                            task.output = "".join(pending)
                        pending.clear()
                    await self._emit(task, SubagentOutput(state=task._parent_state, task=task, event=ev))
            task.usage = getattr(stream, "usage", None)
        finally:
            if not task.output and pending:
                task.output = "".join(pending)

    async def _run(
        self, task: SubagentTask, prompt: str | list[dict], base_state: TurnState, fork_from: Tape | None
    ) -> None:
        config = cast("_RunConfig", task._config)
        try:
            from bub.builtin.settings import load_settings

            state = {k: v for k, v in base_state.items() if k not in _PARENT_ONLY_KEYS}
            state.update(session_id=task.session_id, _runtime_thread_id=task.thread_id)
            if config.instructions:
                if fork_from is None:
                    state[SUBAGENT_INSTRUCTIONS_STATE_KEY] = config.instructions
                else:
                    # Put profile instructions in the user prompt on forked runs so the parent prefix stays cacheable.
                    block = f"<subagent-instructions>\n{config.instructions}\n</subagent-instructions>"
                    if isinstance(prompt, str):
                        prompt = f"{block}\n\n{prompt}" if prompt else block
                    else:
                        prompt = [{"type": "text", "text": block}, *prompt]
            loop = asyncio.get_running_loop()
            if self._slots is None or self._slots[0] is not loop:
                self._slots = (loop, asyncio.Semaphore(load_settings().subagent_max_concurrency))
            async with self._slots[1]:
                task.status = "running"
                task.started_at = time.time()
                await self._emit(task, SubagentStarted(state=task._parent_state, task=task))
                async with asyncio.timeout(config.timeout_seconds):
                    stream = await config.agent.run_stream(
                        session_id=task.session_id,
                        prompt=prompt,
                        state=state,
                        model=config.model,
                        allowed_tools=config.allowed_tools,
                        allowed_skills=config.allowed_skills,
                        reasoning_effort=config.reasoning_effort,
                        fork_from=fork_from,
                    )
                    await self._consume(task, stream)
            task.status = "failed" if task.errors and not task.output else "completed"
        except asyncio.CancelledError:
            task.status = "cancelled"
            raise
        except TimeoutError:
            task.status = "failed"
            task.errors.append(f"timed out after {config.timeout_seconds} seconds")
        except Exception as exc:
            logger.opt(exception=exc).warning("subagent.failed task_id={}", task.task_id)
            task.status = "failed"
            task.errors.append(str(exc) or type(exc).__name__)
        finally:
            await finish_cleanup(self._settle_once(task))

    def _settle_once(self, task: SubagentTask) -> asyncio.Task[None]:
        if task._settlement is None:
            if not task.done:
                task.status = "cancelled"
            if task.ended_at is None:
                task.ended_at = time.time()
            task._settlement = asyncio.create_task(self._settle(task), name=f"subagent-settle {task.task_id}")
        return task._settlement

    async def _settle(self, task: SubagentTask) -> None:
        try:
            fw = getattr(task._config.agent, "framework", None) if task._config is not None else None
            inbox = fw.get_steering_inbox() if fw is not None else None
            key: TurnState = {"session_id": task.session_id, "_runtime_thread_id": task.thread_id}
            if inbox is not None:
                try:
                    if undelivered := await inbox.drain_messages(key):
                        task.errors.append(f"{len(undelivered)} message(s) sent to the task arrived after it finished")
                except Exception as exc:
                    logger.opt(exception=exc).warning("subagent.drain_failed task_id={}", task.task_id)
                    task.errors.append(f"cleanup failed while draining messages: {str(exc) or type(exc).__name__}")
            if not task.persistent:
                from bub.builtin.shell_manager import shell_manager

                try:
                    await shell_manager.terminate_session(task.session_id)
                except Exception as exc:
                    logger.opt(exception=exc).warning("subagent.shell_cleanup_failed task_id={}", task.task_id)
                    task.errors.append(f"cleanup failed while stopping shells: {str(exc) or type(exc).__name__}")
        finally:
            task._done.set()
        await self._emit(task, SubagentFinished(state=task._parent_state, task=task))


subagent_manager = SubagentManager()


def render_notification(task: SubagentTask) -> str:
    body, errs = task.output.strip() or "(no output)", "".join(f"\n[Error: {m}]" for m in task.errors)
    return f'<subagent-notification task_id="{task.task_id}" status="{task.status}">\n{body}{errs}\n</subagent-notification>'


def _render_result(result: SubAgentResult | str) -> str:
    if isinstance(result, str):
        return result
    if result["status"] in ("queued", "running"):
        return (
            f"Subagent task {result['task_id']} is running in the background (session {result['session_id']}). "
            "Its result arrives as a <subagent-notification> message before this turn ends, so keep working "
            "or finish your reply; use subagent.wait to get it sooner, subagent.send to message the task, "
            "or subagent.cancel to stop it."
        )
    if result["status"] == "cancelled":
        partial = f"\nPartial output:\n{result['output']}" if result["output"] else ""
        return f"Subagent task {result['task_id']} was cancelled.{partial}"
    return result["output"] + "".join(f"[Error: {m}]" for m in result["errors"])


def _render_task_list(results: list[SubAgentResult]) -> str:
    return (
        "\n\n".join(
            f"[{r['task_id']}] status: {r['status']} session: {r['session_id']}"
            + (f"\n{_render_result(r)}" if r["status"] in TERMINAL_STATUSES else "")
            for r in results
        )
        or "(no subagent tasks)"
    )


def _opt_str(value: Any) -> str | None:
    return str(value).strip() or None if value is not None else None


def _opt_names(value: Any) -> list[str] | None:
    if not isinstance(value, str | list):
        return None
    return [s for item in (value.split(",") if isinstance(value, str) else value) if (s := str(item).strip())]


def _read_profile(path: Path) -> SubagentProfile | None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    if not lines or lines[0].strip() != "---":
        return None
    end = next((i for i, line in enumerate(lines[1:], start=1) if line.strip() == "---"), None)
    if end is None:
        return None
    try:
        meta = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError:
        logger.warning("subagent.profile_invalid path={}", path)
        return None
    if not isinstance(meta, dict) or not isinstance(meta.get("description"), str):
        logger.warning("subagent.profile_invalid path={} reason=missing description", path)
        return None
    timeout = meta.get("timeout_seconds")
    return SubagentProfile(
        name=str(meta.get("name") or path.stem).strip(),
        description=meta["description"].strip(),
        instructions="\n".join(lines[end + 1 :]).strip(),
        location=path.resolve(),
        model=_opt_str(meta.get("model")),
        tools=_opt_names(meta.get("tools")),
        skills=_opt_names(meta.get("skills")),
        reasoning_effort=_opt_str(meta.get("reasoning_effort")),
        timeout_seconds=timeout if isinstance(timeout, int) and not isinstance(timeout, bool) and timeout > 0 else None,
    )


def discover_subagent_profiles(workspace: Path) -> dict[str, SubagentProfile]:
    profiles: dict[str, SubagentProfile] = {}
    for root in (workspace / PROFILES_DIR, Path.home() / PROFILES_DIR):
        for path in sorted(root.glob("*.md")) if root.is_dir() else ():
            if (profile := _read_profile(path)) is not None:
                profiles.setdefault(profile.name.casefold(), profile)
    return profiles


def render_profiles_prompt(profiles: Collection[SubagentProfile]) -> str:
    if not profiles:
        return ""
    lines = "\n".join(f"- {p.name}: {p.description}" for p in sorted(profiles, key=lambda p: p.name.casefold()))
    return f"<available_subagents>\nPass one as `agent` to the subagent tool.\n{lines}\n</available_subagents>"


def _reject_nested(context: ToolContext) -> None:
    if str(context.state.get("_runtime_thread_id") or "").startswith(SUBAGENT_THREAD_PREFIX):
        raise RuntimeError("subagents cannot start or manage nested subagents")


def _matches_parent(task: SubagentTask, state: TurnState) -> bool:
    if session_id := str(state.get("session_id") or ""):
        return task.parent_session_id == session_id and task._parent_thread_id == str(
            state.get("_runtime_thread_id") or ""
        )
    return task._parent_state is state


def _child_tools(
    agent: BubAgent, state: TurnState, requested: list[str] | None, *, inherit: bool = False
) -> set[str] | None:
    from bub.builtin.tools import ALLOWED_TOOLS_STATE_KEY, resolve_tool_names

    parent_allowed = state.get(ALLOWED_TOOLS_STATE_KEY)
    # Keep the parent's exact tool definitions on forked runs so the provider prompt prefix stays cacheable.
    if inherit and not requested:
        return None if parent_allowed is None else set(parent_allowed)
    available = [n for n in agent.tools if parent_allowed is None or n in parent_allowed]
    excluded = [n for n in available if n == SUBAGENT_TOOL_NAME or n.startswith("subagent.")]
    return resolve_tool_names(requested or None, exclude=excluded, all_names=available)


def _child_skills(state: TurnState, requested: list[str] | None) -> list[str] | None:
    parent_skills = state.get("allowed_skills")
    if requested is None:
        return None if parent_skills is None else list(parent_skills)
    return [s for x in requested if (s := x.casefold()) and (parent_skills is None or s in parent_skills)]


async def snapshot_tape(tape: Tape, step_messages: Iterable[republic.Message] = ()) -> Tape:
    from bub.core.sidecars import sidecar_tape_name
    from bub.core.store import AsyncTapeStoreAdapter, InMemoryTapeStore
    from bub.core.tape import TapeEntry

    store = InMemoryTapeStore()
    for name in (tape.name, *(sidecar_tape_name(tape.name, s.name) for s in tape.sidecars)):
        for entry in await tape.store.fetch_all(tape.scoped(name).query()):
            store.append(name, entry.copy())
    for message in step_messages:
        store.append(tape.name, TapeEntry.message(message.to_dict()))
    return replace(tape, store=AsyncTapeStoreAdapter(store))


async def deliver_subagent_results(event: MessagesPending) -> None:
    if str(event.state.get("_runtime_thread_id") or "").startswith(SUBAGENT_THREAD_PREFIX):
        return

    def collect() -> None:
        for task in subagent_manager.collect_notifications(event.state):
            event.messages.append([render_notification(task)])

    collect()
    while event.step_ended and not event.messages:
        # A concurrent wait or cancel can claim the result that woke us.
        # Wait for the remaining children, skipping settled but reserved results.
        pending = [task for task in subagent_manager.unread(event.state) if not task._done.is_set()]
        if not pending:
            break
        await subagent_manager.wait(pending, None, any_task=True, mark_delivered=False)
        collect()


@tool(name=SUBAGENT_TOOL_NAME, context=True, model=SubAgentInput, renderer=_render_result)
async def run_subagent(param: SubAgentInput, *, context: ToolContext) -> SubAgentResult:
    """Delegate a task to a sub-agent running in the background with this agent's tools.

    Returns a task ID at once; the answer arrives later as a <subagent-notification> message.
    The sub-agent only sees `prompt` (plus current conversation with session='fork').
    """
    from bub.builtin.settings import load_settings
    from bub.utils import workspace_from_state

    _reject_nested(context)
    if "_runtime_agent" not in context.state:
        raise RuntimeError("no runtime agent found in tool context")
    agent, profile = cast("BubAgent", context.state["_runtime_agent"]), _EMPTY_PROFILE
    if param.agent:
        profiles = discover_subagent_profiles(workspace_from_state(context.state))
        if (found := profiles.get(param.agent.strip().casefold())) is None:
            known = ", ".join(sorted(p.name for p in profiles.values())) or "none"
            raise ValueError(f"unknown subagent profile {param.agent!r}; available: {known}")
        profile = found
    session, fork_from = param.session.strip() or "temp", None
    if session in ("fork", "inherit"):
        fork_from = await snapshot_tape(context.tape, context.step_messages) if context.tape else None
        session = "fork" if fork_from else "temp"
    req_skills = profile.skills if param.allowed_skills is None else param.allowed_skills
    config = _RunConfig(
        agent=agent,
        model=param.model or profile.model,
        reasoning_effort=param.reasoning_effort or profile.reasoning_effort,
        allowed_tools=_child_tools(
            agent, context.state, param.allowed_tools or profile.tools, inherit=fork_from is not None
        ),
        allowed_skills=_child_skills(context.state, req_skills),
        instructions=profile.instructions or None,
        timeout_seconds=param.timeout_seconds or profile.timeout_seconds or load_settings().subagent_timeout_seconds,
    )
    task = await subagent_manager.start(
        config,
        param.prompt,
        context,
        session=session,
        description=param.description,
        profile=profile.name or None,
        fork_from=fork_from,
    )
    return task.result()


@tool(name="subagent.wait", context=True, renderer=_render_task_list)
async def subagent_wait(
    task_ids: list[str] | None = None, timeout_seconds: int = DEFAULT_WAIT_TIMEOUT_SECONDS, *, context: ToolContext
) -> list[SubAgentResult]:
    """Wait up to timeout_seconds for subagent tasks (0 checks without waiting); defaults to unread session tasks."""
    _reject_nested(context)
    sid = str(context.state.get("session_id") or "")
    tasks = (
        [subagent_manager.get(i) for i in task_ids]
        if task_ids
        else [t for t in subagent_manager.tasks(sid) if not t.delivered]
    )
    await subagent_manager.wait(tasks, max(0, timeout_seconds))
    return [t.result() for t in tasks]


@tool(name="subagent.cancel", context=True, renderer=_render_task_list)
async def subagent_cancel(task_id: str, *, context: ToolContext) -> list[SubAgentResult]:
    """Stop a running subagent task."""
    _reject_nested(context)
    task = await subagent_manager.cancel(task_id)
    return [task.result()]


@tool(name="subagent.send", context=True, renderer=_render_result)
async def subagent_send(task_id: str, message: str, *, context: ToolContext) -> SubAgentResult | str:
    """Send a message to a running subagent, or continue a finished named session as a new background task."""
    _reject_nested(context)
    task = subagent_manager.get(task_id)
    if not task.done:
        if not await subagent_manager.steer(task, message):
            raise RuntimeError(f"cannot deliver messages to subagent task {task.task_id}")
        return f"Message queued for subagent task {task.task_id}; it reads the message before its next step."
    if not task.persistent or task._config is None:
        raise ValueError(
            f"subagent task {task.task_id} has finished and its temporary session is gone; "
            "start a new subagent, and give it a named `session` to keep a conversation you can continue"
        )
    cur_tools = _child_tools(task._config.agent, context.state, None)
    prev_tools = task._config.allowed_tools
    allowed_tools = prev_tools if cur_tools is None else (cur_tools if prev_tools is None else prev_tools & cur_tools)
    continued = await subagent_manager.start(
        replace(
            task._config,
            allowed_tools=allowed_tools,
            allowed_skills=_child_skills(context.state, task._config.allowed_skills),
        ),
        message,
        context,
        session=task.session_id,
        description=task.description,
        profile=task.profile,
    )
    return continued.result()


SUBAGENT_TOOLS = (run_subagent, subagent_wait, subagent_cancel, subagent_send)
