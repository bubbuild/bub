"""Events emitted by the agent loop, their payloads, and the bus delivering them to handlers."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, TypeVar, overload

import republic

from bub.errors import BubError
from bub.prompt import UserContent
from bub.streaming import StreamState
from bub.turn import TurnState

if TYPE_CHECKING:
    from bub.core.tape import Tape
    from bub.core.tools import ToolContext


@dataclass(frozen=True)
class LLMCallRequest:
    """Outgoing agent-loop LLM request exposed to interception hooks.

    Hooks may return a modified copy (``dataclasses.replace``) to change the
    model or messages (``republic.Message`` objects) for this call. Tool objects are not exposed;
    ``tool_names`` is observational and altering the toolset is out of scope.
    """

    run_id: str
    model: str
    messages: list[republic.Message]
    tool_names: tuple[str, ...] = ()
    max_tokens: int | None = None


@dataclass(frozen=True)
class LLMCallResult:
    """Terminal outcome of one LLM call exposed to interception hooks.

    For streaming completions this is the fully accumulated final state, not
    a per-chunk view. ``error`` is the original raised exception (and other
    fields are best effort) when the call failed. Cancellation and consumer
    close are not observed.
    """

    run_id: str
    text: str | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] | None = None
    error: Exception | None = None
    duration_ms: int = 0


@dataclass(frozen=True)
class LLMCallDecision:
    """Short-circuit verdict returned by a ``before_llm_call`` hook."""

    action: Literal["finish"] = "finish"
    text: str = ""

    @classmethod
    def finish(cls, text: str) -> LLMCallDecision:
        """Skip the provider call and emit ``text`` as its final output."""

        return cls(action="finish", text=text)


@dataclass(frozen=True)
class ToolCall:
    """One tool invocation exposed to interception hooks.

    ``context`` is the ``ToolContext`` the call runs with, when one is available; for
    example, ``context.code_mode`` marks calls made from model-written code (``run_code``).
    """

    run_id: str
    tool: str
    arguments: dict[str, Any]
    context: ToolContext | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class ToolCallDecision:
    """Verdict returned by a ``before_tool_call`` hook.

    ``proceed`` continues with optional argument changes. ``replace`` skips
    the handler and uses the supplied result. ``deny`` skips the handler and
    surfaces the supplied message as a tool error.
    """

    action: Literal["proceed", "replace", "deny"] = "proceed"
    arguments: dict[str, Any] | None = None
    result: Any = None
    message: str | None = None

    @classmethod
    def proceed(cls, arguments: dict[str, Any] | None = None) -> ToolCallDecision:
        return cls(action="proceed", arguments=arguments)

    @classmethod
    def replace(cls, result: Any) -> ToolCallDecision:
        return cls(action="replace", result=result)

    @classmethod
    def deny(cls, message: str) -> ToolCallDecision:
        return cls(action="deny", message=message)


@dataclass
class ToolCallResult:
    """Terminal outcome exposed to hooks; model-facing results may be replaced in place."""

    run_id: str
    tool: str
    arguments: dict[str, Any]
    result: Any = None
    error: Exception | None = None
    duration_ms: int = 0


# Agent events carry the turn ``state``; loop events also carry the run's ``tape``. ``Before*``
# events are mutable: handlers may replace the request or call, or set a decision, which stops delivery.


class Event:
    """Base event shared by publishers using the event bus."""

    @property
    def stopped(self) -> bool:
        """Whether delivery to the remaining handlers stops."""
        return False


@dataclass(kw_only=True)
class AgentEvent(Event):
    """Base class of agent-loop events; a handler for it receives every agent event."""

    state: TurnState


@dataclass(kw_only=True)
class TapeEvent(AgentEvent):
    """An event of a run, carrying the run's tape (whose ``context.state`` is ``state``)."""

    tape: Tape


@dataclass(kw_only=True)
class RunStarted(TapeEvent):
    """A run began; ``metadata`` is caller-supplied context recorded with it."""

    model: str
    prompt: list[UserContent]
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(kw_only=True)
class RunFinished(TapeEvent):
    """A run ended after ``steps`` model steps, with ``status`` ``ok``, ``error`` or ``cancelled``.

    Every ``RunStarted`` is followed by one ``RunFinished`` when the run's stream closes:
    ``cancelled`` when it closes before the run ends, including before it is iterated.
    """

    status: str
    steps: int
    elapsed_ms: int
    error: str | None = None


@dataclass(kw_only=True)
class StepStarted(TapeEvent):
    """A model step began; ``prompt`` is None when the step continues the conversation."""

    step: int
    prompt: list[UserContent] | None


@dataclass(kw_only=True)
class StepFinished(TapeEvent):
    """A model step ended with ``status`` ``ok``, ``continue``, ``error`` or ``auto_handoff``.

    ``continue`` means the run takes another step: this one made tool calls, or
    ``MessagesPending`` handlers supplied messages when it ended. Handlers may then set
    ``next_prompt``, the next step's user message; None continues the conversation as
    is. ``prompt`` is this step's prompt and ``stream`` the run's stream state, holding
    the latest usage.
    """

    step: int
    status: str
    elapsed_ms: int
    error: str | None = None
    prompt: list[UserContent] | None = None
    stream: StreamState = field(default_factory=StreamState)
    next_prompt: list[UserContent] | None = None


@dataclass(kw_only=True)
class MessagesPending(TapeEvent):
    """Handlers add user messages that arrived during the run.

    Emitted when a model step builds its request, and when a step ends without tool
    calls; messages supplied then continue the run for another step. Append each
    message's content to ``messages``. They are sent in order before the next step's
    prompt and recorded with it. ``prompt`` is the building step's prompt; it is None
    when the step continues the conversation and when a step ends. ``step_ended`` tells
    the two emissions apart: it is true when a step ended without tool calls, where
    handlers may wait for messages that would continue the run.
    """

    prompt: list[UserContent] | None
    messages: list[list[UserContent]] = field(default_factory=list)
    step_ended: bool = False


@dataclass(kw_only=True)
class CommandFinished(TapeEvent):
    """A command prompt ran (see ``Agent.run_command``), with ``status`` ``ok`` or ``error``.

    ``line`` is the command without its prefix, ``name`` the command name, and ``output``
    the rendered result or the error message.
    """

    line: str
    name: str
    status: str
    elapsed_ms: int
    output: str


@dataclass(kw_only=True)
class LLMCallStarted(TapeEvent):
    """An LLM call is about to be sent.

    Handlers may replace ``request`` (``dataclasses.replace``) or set ``decision`` to
    finish without calling the model; setting a decision stops delivery.
    """

    request: LLMCallRequest
    decision: LLMCallDecision | None = None

    @property
    def stopped(self) -> bool:
        return self.decision is not None


@dataclass(kw_only=True)
class LLMCallFinished(TapeEvent):
    """An LLM call completed or failed with an ``Exception``; cancellation is not observed."""

    request: LLMCallRequest
    result: LLMCallResult


@dataclass(kw_only=True)
class ToolCallStarted(AgentEvent):
    """A tool call is about to run.

    Handlers may replace ``call`` to change its arguments, or set ``decision`` to
    ``ToolCallDecision.replace(result)`` or ``deny(message)``, which stops delivery.
    """

    call: ToolCall
    decision: ToolCallDecision = field(default_factory=lambda: ToolCallDecision.proceed())

    @property
    def stopped(self) -> bool:
        return self.decision.action != "proceed"


@dataclass(kw_only=True)
class ToolCallFinished(AgentEvent):
    """A tool call ended (success, failure, denial or replacement); assign ``result.result`` to change it."""

    call: ToolCall
    result: ToolCallResult


@dataclass(kw_only=True)
class ChatFinished(TapeEvent):
    """One model step's exchange is complete and ready to be recorded.

    Also emitted when the step fails before calling the model (``context_error``), when it
    fails after the model answered (``error``), or when a ``before_llm_call`` decision finishes it.
    """

    run_id: str
    model: str
    system_prompt: str | None
    new_messages: list[republic.Message]
    response_text: str | None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_results: list[Any] | None = None
    usage: dict[str, Any] | None = None
    provider: str | None = None
    finish_reason: str | None = None
    """Why the model stopped, such as ``length`` when it reached the output token limit."""
    assistant_fields: dict[str, Any] = field(default_factory=dict)
    error: BubError | None = None
    context_error: BubError | None = None
    tool_definitions: list[dict[str, Any]] | None = None


E = TypeVar("E", bound=Event)
EventHandler = Callable[[E], object]
"""A sync or async function of an event; its result is awaited if awaitable, then ignored."""


class EventBus:
    """Deliver events to handlers registered by event type, in registration order.

    A handler registered for a base class receives its subclasses. Handler exceptions
    propagate to the publisher.
    """

    def __init__(self) -> None:
        self._handlers: list[tuple[type[Event], EventHandler[Any]]] = []

    @overload
    def on(self, event_type: type[E]) -> Callable[[EventHandler[E]], EventHandler[E]]: ...

    @overload
    def on(self, event_type: type[E], handler: EventHandler[E]) -> EventHandler[E]: ...

    def on(self, event_type: type[E], handler: EventHandler[E] | None = None) -> Any:
        """Register ``handler`` for ``event_type`` and return it.

        Without ``handler``, return a decorator registering the decorated function::

            @events.on(ToolCallStarted)
            def guard(event: ToolCallStarted) -> None: ...
        """
        if handler is None:
            return lambda handler: self.on(event_type, handler)
        self._handlers.append((event_type, handler))
        return handler

    def off(self, event_type: type[E], handler: EventHandler[E]) -> None:
        """Remove a handler registered for ``event_type``; do nothing if it is not registered."""
        with suppress(ValueError):
            self._handlers.remove((event_type, handler))

    async def emit(self, event: E) -> E:
        """Deliver ``event`` and return it, as modified by the handlers."""
        for event_type, handler in list(self._handlers):
            if event.stopped:
                break
            if isinstance(event, event_type):
                result = handler(event)
                if inspect.isawaitable(result):
                    await result
        return event
