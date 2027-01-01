from __future__ import annotations

import asyncio
import contextlib
import difflib
import json
import os
import weakref
from collections.abc import Iterable, Mapping
from dataclasses import asdict
from itertools import islice
from pathlib import PurePath
from typing import TYPE_CHECKING, Any, TypedDict, cast, final

import republic
from pydantic import BaseModel, Field

from bub.builtin.environment import environment_from_state
from bub.builtin.settings import DEFAULT_BASH_TIMEOUT_SECONDS, load_settings, set_session_setting
from bub.builtin.shell_manager import shell_manager
from bub.builtin.subagents import SUBAGENT_TOOLS, subagent_manager
from bub.builtin.subagents import SubAgentInput as SubAgentInput
from bub.builtin.subagents import SubAgentResult as SubAgentResult
from bub.builtin.subagents import run_subagent as run_subagent
from bub.core.tools import Tool, ToolContext, content_result, tool
from bub.environment import Environment, LocalEnvironment
from bub.skills import discover_skills

if TYPE_CHECKING:
    from bub.builtin.agent import BubAgent
    from bub.core.tape import Tape

DEFAULT_COMMAND_TIMEOUT_SECONDS = DEFAULT_BASH_TIMEOUT_SECONDS
TIMEOUT_TAIL_LINES = 20
TIMEOUT_TAIL_CHARS = 2_000
DEFAULT_HEADERS = {"accept": "text/markdown"}
DEFAULT_REQUEST_TIMEOUT_SECONDS = 10
TOOL_DESCRIBE_TOOL_NAME = "tool.describe"
TOOL_LOADED_EVENT = "tool.loaded"
ALLOWED_TOOLS_STATE_KEY = "_runtime_allowed_tools"
IMAGE_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_DIFF_LINES = 60
MAX_DIFF_CHARS = 3_000


def _to_model_name(name: str) -> str:
    return name.replace(".", "_")


def _tool_name_index(all_names: Iterable[str]) -> dict[str, str]:
    names = tuple(all_names)
    real_names = {tool_name.casefold(): tool_name for tool_name in names}
    alias_names = {_to_model_name(tool_name).casefold(): tool_name for tool_name in names}
    return {**alias_names, **real_names}


def _resolve_explicit_tool_names(names: Iterable[str], index: dict[str, str]) -> tuple[set[str], set[str]]:
    resolved: set[str] = set()
    unknown: set[str] = set()
    for name in names:
        normalized_name = name.strip()
        if resolved_name := index.get(normalized_name.casefold()):
            resolved.add(resolved_name)
        else:
            unknown.add(normalized_name)
    return resolved, unknown


def _raise_unknown_tool_names(names: set[str]) -> None:
    formatted = ", ".join(sorted(repr(name) for name in names))
    raise ValueError(f"unknown tool name(s): {formatted}")


def resolve_tool_names(
    names: Iterable[str] | None = None, *, exclude: Iterable[str] = (), all_names: Iterable[str]
) -> set[str]:
    """Resolve tool names in ``all_names`` from either runtime names or model-facing aliases."""
    available = tuple(all_names)
    index = _tool_name_index(available)
    excluded, unknown_excluded = _resolve_explicit_tool_names(exclude, index)
    if unknown_excluded:
        _raise_unknown_tool_names(unknown_excluded)
    if names is None:
        return set(available) - excluded

    resolved, unknown = _resolve_explicit_tool_names(names, index)
    if unknown:
        _raise_unknown_tool_names(unknown)
    return resolved - excluded


def _tool_signature(tool_item: Tool) -> str:
    properties = tool_item.parameters.get("properties", {})
    if not isinstance(properties, dict) or not properties:
        return f"{_to_model_name(tool_item.name)}()"

    required = tool_item.parameters.get("required", [])
    required_names = set(required) if isinstance(required, list) else set()
    params = [name if name in required_names else f"{name}?" for name in properties]
    return f"{_to_model_name(tool_item.name)}({', '.join(params)})"


def render_tools_prompt(tools: Iterable[Tool]) -> str:
    """Render a human-readable description of tools for builtin agent prompts."""
    agent_tools = [tool_item for tool_item in tools if tool_item.exposure in ("auto", "direct")]
    if not agent_tools:
        return ""
    lines = []
    for tool_item in agent_tools:
        line = f"- {_tool_signature(tool_item)}"
        if tool_item.description:
            line += f": {tool_item.description}"
        lines.append(line)
    return f"<available_tools>\n{'\n'.join(lines)}\n</available_tools>"


def render_deferred_tools_prompt(tools: Iterable[Tool]) -> str:
    """List deferred tools by model-facing name so the model knows what it can load."""
    names = "\n".join(f"- {name}" for name in sorted(_to_model_name(tool_item.name) for tool_item in tools))
    if not names:
        return ""
    return (
        "<deferred_tools>\n"
        f"These tools are loaded on demand: call {_to_model_name(TOOL_DESCRIBE_TOOL_NAME)} with their names to load "
        "their definitions. This list does not change as tools load. A tool stays loaded for the session once it "
        f"appears in your tool list or {_to_model_name(TOOL_DESCRIBE_TOOL_NAME)} has returned its definition; call it "
        "directly by name and do not load it again.\n"
        f"{names}\n</deferred_tools>"
    )


async def loaded_tool_names(tape: Tape) -> list[str]:
    """Return runtime names of tools loaded on this tape, in load order."""
    names: dict[str, None] = {}
    for entry in await tape.search(tape.query().kinds("event")):
        if entry.payload.get("name") != TOOL_LOADED_EVENT:
            continue
        data = entry.payload.get("data")
        if isinstance(data, Mapping):
            names.update(dict.fromkeys(str(name) for name in data.get("names") or ()))
    return list(names)


def _raise_for_failed_shell(returncode: int | None, output: str) -> None:
    if returncode in (None, 0):
        return

    body = output.strip() or "(no output)"
    raise RuntimeError(f"command exited with code {returncode}\noutput:\n{body}")


def _bash_timeout(timeout_seconds: int | None, context: ToolContext) -> int:
    if timeout_seconds is None:
        settings = getattr(context.state.get("_runtime_agent"), "settings", None)
        timeout_seconds = getattr(settings, "bash_timeout_seconds", DEFAULT_COMMAND_TIMEOUT_SECONDS)
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    return timeout_seconds


def _timeout_tail(output: str) -> str:
    # Include one extra character to identify the first line that crosses the limit.
    lines = output[-(TIMEOUT_TAIL_CHARS + 1) :].splitlines(keepends=True)
    if len(output) > TIMEOUT_TAIL_CHARS and len(lines) > 1:
        lines = lines[1:]
    return "".join(lines[-TIMEOUT_TAIL_LINES:])[-TIMEOUT_TAIL_CHARS:]


def _get_agent(context: ToolContext) -> BubAgent:
    if "_runtime_agent" not in context.state:
        raise RuntimeError("no runtime agent found in tool context")
    return cast("BubAgent", context.state["_runtime_agent"])


class SearchInput(BaseModel):
    query: str = Field(..., description="The search query string.")
    limit: int = Field(20, description="Maximum number of search results to return.")
    start: str | None = Field(None, description="Optional start date to filter entries (ISO format).")
    end: str | None = Field(None, description="Optional end date to filter entries (ISO format).")
    kinds: list[str] = Field(
        default=["message", "tool_result"],
        description="Optional list of entry kinds to filter search results. Can include 'event', 'anchor', 'system', 'message', 'tool_call', 'tool_result', 'error'.",
    )


@final
class SkillList(TypedDict):
    skills: list[str]


@final
class SkillContent(TypedDict):
    name: str
    location: str
    content: str


@final
class ToolFailure(TypedDict):
    """A recoverable failure reported to the caller instead of raising."""

    error: str


class ToolDefinition(TypedDict):
    name: str
    description: str
    parameters: dict[str, Any]


class ToolDescriptions(TypedDict):
    tools: list[ToolDefinition]
    unknown: list[str]
    already_loaded: list[str]
    """Deferred tools loaded earlier in the session, left out of ``tools``; the model calls them directly."""


class TapeInfoResult(TypedDict):
    name: str
    entries: int
    anchors: int
    last_anchor: str | None
    entries_since_last_anchor: int
    last_token_usage: int | None
    last_token_cache_hit_rate: float | None


class TapeSearchMatch(TypedDict):
    date: str
    content: dict[str, Any]


class TapeSearchResult(TypedDict):
    matches: list[TapeSearchMatch]
    filtered: int


class WebFetchResult(TypedDict):
    url: str
    status: int
    content_type: str
    content: str


def _render_skill(result: SkillList | SkillContent | ToolFailure) -> str:
    if "error" in result:
        return f"({result['error']})"
    if "skills" in result:
        return "Available skills:\n" + "\n".join(f"- {name}" for name in cast(SkillList, result)["skills"])
    return f"Location: {result['location']}\n---\n{result['content'] or '(no content)'}"


def _render_tape_info(result: TapeInfoResult) -> str:
    hit_rate = result["last_token_cache_hit_rate"]
    cache_hit_rate = f"{hit_rate:.2%}" if hit_rate is not None else "None"
    return (
        f"name: {result['name']}\n"
        f"entries: {result['entries']}\n"
        f"anchors: {result['anchors']}\n"
        f"last_anchor: {result['last_anchor']}\n"
        f"entries_since_last_anchor: {result['entries_since_last_anchor']}\n"
        f"last_token_usage: {result['last_token_usage']}\n"
        f"last_token_cache_hit_rate: {cache_hit_rate}"
    )


def _render_tape_search(result: TapeSearchResult) -> str:
    matches = result["matches"]
    return f"[tape.search]: {len(matches)} matches ({result['filtered']} filtered)" + "".join(
        f"\n{json.dumps(match)}" for match in matches
    )


def _render_anchors(result: dict[str, list[str]]) -> str:
    if not result["anchors"]:
        return "(no anchors)"
    return "\n".join(f"- {name}" for name in result["anchors"])


@tool(context=True, exposure="direct")
async def bash(
    command: str,
    cwd: str | None = None,
    timeout_seconds: int | None = None,
    background: bool = False,
    *,
    context: ToolContext,
) -> str:
    """Run a shell command. Set background=true to return a shell ID immediately (ignores timeout_seconds).

    Set timeout_seconds to override the foreground timeout (default: 120 seconds).
    On timeout the command continues in the background and returns a shell ID with any recent output.
    Use bash.output to read more or bash.kill to stop it.
    """
    effective_timeout = None if background else _bash_timeout(timeout_seconds, context)

    environment = environment_from_state(context.state)
    target_cwd = environment.resolve_path(cwd) if cwd else None
    raw_session_id = context.state.get("session_id")
    session_id = str(raw_session_id) if raw_session_id is not None else None
    shell = await shell_manager.start(cmd=command, cwd=target_cwd, session_id=session_id, environment=environment)
    if background:
        return f"Shell started, shell_id: {shell.shell_id}\nRetrieve the output with bash_output or terminate it with bash_kill."
    try:
        async with asyncio.timeout(effective_timeout):
            shell = await shell_manager.wait_closed(shell.shell_id)
    except asyncio.CancelledError:
        with contextlib.suppress(KeyError):
            await shell_manager.terminate(shell.shell_id)
        raise
    except TimeoutError:
        # Cancellation during descendant cleanup waits for termination to finish.
        # A released shell must not be advertised as a running background command.
        if shell.termination_task is None or not shell.termination_task.done():
            result = (
                f"command timed out after {effective_timeout} seconds; continuing in background\n"
                f"shell_id: {shell.shell_id}"
            )
            if output := shell.output:
                result += f"\noutput_chars: {len(output)}\noutput_tail:\n{_timeout_tail(output)}"
            return result
    _raise_for_failed_shell(shell.returncode, shell.output)
    return shell.output.strip() or "(no output)"


@tool(name="bash.output", exposure="direct")
async def bash_output(shell_id: str, offset: int = 0, limit: int | None = None) -> str:
    """Read buffered shell output by character offset and limit. Resume at next_offset until eof is true."""
    shell = shell_manager.get(shell_id)
    if shell.returncode is not None:
        # Keep the shell until its output has been read to the end, so later pages stay available.
        shell = await shell_manager.wait_closed(shell_id, release=False)
    output = shell.output
    total = len(output)
    start = max(0, min(offset, total))
    end = total if limit is None else min(total, start + max(0, limit))
    eof = shell.returncode is not None and end == total
    if eof:
        shell_manager.release(shell_id)
    chunk = output[start:end].rstrip()
    exit_code = "null" if shell.returncode is None else str(shell.returncode)
    body = chunk or "(no output)"
    return (
        f"id: {shell.shell_id}\nstatus: {shell.status}\nexit_code: {exit_code}\n"
        f"range: {start}-{end}/{total}\nnext_offset: {end}\neof: {str(eof).lower()}\noutput:\n{body}"
    )


@tool(name="bash.kill", exposure="direct")
async def kill_bash(shell_id: str) -> str:
    """Terminate a background shell process."""
    shell = await shell_manager.terminate(shell_id)
    return f"id: {shell.shell_id}\nstatus: {shell.status}\nexit_code: {shell.returncode}"


@tool(context=True, name="fs.read", exposure="direct")
async def fs_read(
    path: str, offset: int = 0, limit: int | None = None, *, context: ToolContext
) -> str | dict[str, Any]:
    """Read a text file with a zero-based line offset and optional limit. Copy text after `content:` for fs.edit.

    PNG, JPEG, WebP and GIF files are returned as images instead of text.
    """
    environment = environment_from_state(context.state)
    resolved_path = environment.resolve_path(path)
    media_type = IMAGE_MEDIA_TYPES.get(PurePath(resolved_path).suffix.lower())
    if media_type is not None:
        data = await environment.read_bytes(resolved_path)
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError(
                f"image is too large to show: {resolved_path} ({len(data)} bytes, limit {MAX_IMAGE_BYTES})"
            )
        return content_result([
            f"Image {PurePath(resolved_path).name} ({media_type}, {len(data)} bytes):",
            republic.image(data, media_type=media_type),
        ])
    text = await environment.read_text(resolved_path)
    lines = text.splitlines()
    total = len(lines)
    start = max(0, min(offset, total))
    end = total if limit is None else min(total, start + max(0, limit))
    eof = end >= total
    lines_range = f"{start}-{end - 1}/{total}" if end > start else f"empty (total: {total})"
    header = [f"path: {resolved_path}", f"lines: {lines_range}"]
    if not eof:
        header.append(f"next_offset: {end}")
    header.extend([f"eof: {str(eof).lower()}", "content:"])
    body = lines[start:end] if end > start else ["(empty)"]
    return "\n".join(header + body)


@tool(context=True, name="fs.write", exposure="direct")
async def fs_write(path: str, content: str, *, context: ToolContext) -> str:
    """Write a text file and report its line and UTF-8 byte counts."""
    environment = environment_from_state(context.state)
    resolved_path = environment.resolve_path(path)
    await environment.write_text(resolved_path, content)
    line_count = len(content.splitlines())
    byte_count = len(content.encode("utf-8"))
    line_unit = "line" if line_count == 1 else "lines"
    byte_unit = "byte" if byte_count == 1 else "bytes"
    return f"wrote: {resolved_path} ({line_count} {line_unit}, {byte_count:,} {byte_unit})"


_FS_EDIT_LOCKS: weakref.WeakValueDictionary[tuple[str | int, str], asyncio.Lock] = weakref.WeakValueDictionary()


def _fs_edit_lock(environment: Environment, resolved_path: str) -> asyncio.Lock:
    if isinstance(environment, LocalEnvironment):
        return _FS_EDIT_LOCKS.setdefault(("local", os.path.normcase(os.path.realpath(resolved_path))), asyncio.Lock())
    return _FS_EDIT_LOCKS.setdefault((id(environment), resolved_path), asyncio.Lock())


def _edit_diff(before: str, after: str) -> str:
    diff = difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=3)
    lines = list(islice(diff, 2, None))  # The receipt already identifies the file.
    if len(lines) <= MAX_DIFF_LINES and sum(map(len, lines)) + len(lines) - 1 <= MAX_DIFF_CHARS:
        return "\n".join(lines)

    # Reserve a line for the marker, then grow both ends without splitting any line.
    remaining = MAX_DIFF_CHARS - len(f"... ({len(lines)} diff lines omitted) ...")
    head, tail = 0, len(lines)
    for _ in range(min(len(lines), MAX_DIFF_LINES) - 1):
        first, last = len(lines[head]) + 1, len(lines[tail - 1]) + 1
        if first <= remaining and (head <= len(lines) - tail or last > remaining):
            remaining -= first
            head += 1
        elif last <= remaining:
            remaining -= last
            tail -= 1
        else:
            break
    omitted = tail - head
    marker = f"... ({omitted} diff {'line' if omitted == 1 else 'lines'} omitted) ..."
    return "\n".join([*lines[:head], marker, *lines[tail:]])


@tool(context=True, name="fs.edit", exposure="direct")
async def fs_edit(path: str, old: str, new: str, start: int = 0, *, context: ToolContext) -> str:
    """Replace all occurrences of old text from the zero-based start line and return a unified diff."""
    if start < 0:
        raise ValueError("start must be non-negative")
    if not old:
        raise ValueError("old must not be empty")
    environment = environment_from_state(context.state)
    resolved_path = environment.resolve_path(path)
    async with _fs_edit_lock(environment, resolved_path):
        text = await environment.read_text(resolved_path)
        # fs.read shows lines joined with "\n", so match a CRLF file in that form and write CRLF back.
        crlf = "\r\n" in text and text.count("\r\n") == text.count("\n")
        if crlf:
            text, old, new = (value.replace("\r\n", "\n") for value in (text, old, new))
        else:
            text = text.replace("\r\n", "\n").replace("\r", "\n")
        lines = text.splitlines(keepends=True)
        prefix, to_replace = "".join(lines[:start]), "".join(lines[start:])
        replacements = to_replace.count(old)
        if not replacements:
            message = f"'{old}' not found in {resolved_path}"
            if not lines and start == 0:
                raise ValueError(f"{message} from line 0 (file is empty)")
            if start > 0 and start >= len(lines):
                raise ValueError(f"{message}: start line {start} exceeds file length ({len(lines)} lines)")
            if start > 0 and old in prefix:
                raise ValueError(f"{message} from line {start} (found earlier before line {start})")
            raise ValueError(f"{message} from line {start}")
        edited = prefix + to_replace.replace(old, new)
        if text == edited:
            return f"edited: {resolved_path} (0 changes)"
        await environment.write_text(resolved_path, edited.replace("\n", "\r\n") if crlf else edited)

    unit = "replacement" if replacements == 1 else "replacements"
    header = f"edited: {resolved_path} ({replacements} {unit})"
    diff = _edit_diff(text, edited)
    return f"{header}\n{diff}" if diff else header


@tool(context=True, name="skill", renderer=_render_skill)
def skill_describe(name: str | None = None, *, context: ToolContext) -> SkillList | SkillContent | ToolFailure:
    """Load the skill content by name. Return the location and skill content.
    If name is not provided, list all available skills in the current workspace.
    """
    from bub.utils import workspace_from_state

    agent = _get_agent(context)
    allowed_skills = context.state.get("allowed_skills")
    if allowed_skills is not None and name and name.casefold() not in allowed_skills:
        return {"error": f"skill '{name}' is not allowed in this context"}

    workspace = workspace_from_state(context.state)
    skill_index = {skill.name: skill for skill in discover_skills(workspace, skill_dirs=agent.skill_dirs)}
    if name is None:
        return {"skills": list(skill_index)}
    if name.casefold() not in skill_index:
        return {"error": "no such skill"}
    skill = skill_index[name.casefold()]
    return {"name": skill.name, "location": str(skill.location), "content": skill.body() or ""}


@tool(context=True, name=TOOL_DESCRIBE_TOOL_NAME, exposure="direct")
async def tool_describe(names: list[str], *, context: ToolContext) -> ToolDescriptions:
    """Load tools by name and return their definitions. Deferred tools become callable from the next step.

    Deferred tools loaded earlier in the session are listed under ``already_loaded`` instead of being described again.
    """
    agent = _get_agent(context)
    allowed_tools = context.state.get(ALLOWED_TOOLS_STATE_KEY)
    available = {
        name: tool_item
        for name, tool_item in agent.tools.items()
        if tool_item.exposure in ("auto", "direct") and (allowed_tools is None or name in allowed_tools)
    }
    index = _tool_name_index(available)
    loaded = set(await loaded_tool_names(context.tape))
    definitions: list[ToolDefinition] = []
    unknown: list[str] = []
    already_loaded: list[str] = []
    newly_loaded: list[str] = []
    for name in names:
        resolved = index.get(name.strip().casefold())
        if resolved is None:
            unknown.append(name)
            continue
        tool_item = available[resolved]
        if tool_item.deferred and resolved in loaded:
            if resolved not in newly_loaded and (model_name := _to_model_name(resolved)) not in already_loaded:
                already_loaded.append(model_name)
            continue
        definitions.append({
            "name": _to_model_name(resolved),
            "description": tool_item.description,
            "parameters": tool_item.parameters,
        })
        if tool_item.deferred and resolved not in loaded:
            loaded.add(resolved)
            newly_loaded.append(resolved)
    if newly_loaded:
        await context.tape.append_event(TOOL_LOADED_EVENT, {"names": newly_loaded})
    return {"tools": definitions, "unknown": unknown, "already_loaded": already_loaded}


@tool(context=True, name="tape.info", renderer=_render_tape_info)
async def tape_info(context: ToolContext) -> TapeInfoResult:
    """Get information about the current tape, such as number of entries and anchors."""
    return cast(TapeInfoResult, asdict(await context.tape.info()))


@tool(context=True, name="tape.search", model=SearchInput, renderer=_render_tape_search)
async def tape_search(param: SearchInput, *, context: ToolContext) -> TapeSearchResult:
    """Search for entries in the current tape that match the query. Returns a list of matching entries."""
    query = context.tape.query().query(param.query).kinds(*param.kinds).limit(param.limit)
    if param.start is not None or param.end is not None:
        query = query.between_dates(param.start, param.end)

    entries = await context.tape.search(query)
    matches: list[TapeSearchMatch] = []
    for entry in entries:
        match: TapeSearchMatch = {"date": entry.date, "content": entry.payload}
        if "[tape.search]" in json.dumps(match):
            continue
        matches.append(match)
    return {"matches": matches, "filtered": len(entries) - len(matches)}


@tool(context=True, name="tape.reset", renderer=lambda result: result["message"])
async def tape_reset(archive: bool = False, *, context: ToolContext) -> dict[str, str]:
    """Reset the current tape, optionally archiving it."""
    from bub.builtin.archive import archive_dir, reset_tape

    return {"message": await reset_tape(context.tape, archive_to=archive_dir() if archive else None)}


@tool(context=True, name="tape.handoff", renderer=lambda result: f"anchor added: {result['anchor']}")
async def tape_handoff(name: str = "handoff", summary: str = "", *, context: ToolContext) -> dict[str, str]:
    """Add a handoff anchor to the current tape."""
    await context.tape.handoff(name=name, state={"summary": summary})
    return {"anchor": name}


@tool(context=True, name="tape.anchors", renderer=_render_anchors)
async def tape_anchors(*, context: ToolContext) -> dict[str, list[str]]:
    """List anchors in the current tape."""
    anchors = await context.tape.anchors()
    return {"anchors": [anchor.name for anchor in anchors]}


@tool(name="web.fetch", renderer=lambda result: result["content"])
async def web_fetch(url: str, headers: dict | None = None, timeout: int | None = None) -> WebFetchResult:
    """Fetch(GET) the content of a web page, returning markdown if possible."""
    import aiohttp

    headers = {**DEFAULT_HEADERS, **(headers or {})}
    timeout = timeout or DEFAULT_REQUEST_TIMEOUT_SECONDS

    async with (
        aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=timeout)) as session,
        session.get(url) as response,
    ):
        response.raise_for_status()
        return {
            "url": str(response.url),
            "status": response.status,
            "content_type": response.content_type,
            "content": await response.text(),
        }


@tool(name="help", context=True, exposure="command")
def show_help(*, context: ToolContext | None = None) -> str:
    """Show a help message."""
    agent = context.state.get("_runtime_agent") if context is not None else None
    prefix = agent.command_prefix if agent is not None else load_settings().command_prefix
    return (
        f"Commands use '{prefix}' at line start.\n"
        "Known internal commands:\n"
        f"  {prefix}help\n"
        f"  {prefix}skill name=foo\n"
        f"  {prefix}tape.info\n"
        f"  {prefix}tape.search query=error\n"
        f"  {prefix}tape.handoff name=phase-1 summary='done'\n"
        f"  {prefix}tape.anchors\n"
        f"  {prefix}fs.read path=README.md\n"
        f"  {prefix}fs.write path=tmp.txt content='hello'\n"
        f"  {prefix}fs.edit path=tmp.txt old=hello new=world\n"
        f"  {prefix}bash command='sleep 5' background=true\n"
        f"  {prefix}bash.output shell_id=bsh-12345678\n"
        f"  {prefix}bash.kill shell_id=bsh-12345678\n"
        f"  {prefix}code_mode enable=true\n"
        f"  {prefix}quit\n"
        f"Any unknown command after '{prefix}' is executed as shell via bash."
    )


@tool(name="quit", context=True, exposure="command")
async def quit_tool(*, context: ToolContext) -> str:
    """Abort the tasks of the current session. DO NOT use it in a normal workflow."""
    agent = _get_agent(context)
    session_id = str(context.state.get("session_id", "temp/unknown"))
    await subagent_manager.cancel_session(session_id)
    await shell_manager.terminate_session(session_id)
    await agent.framework.quit_via_channel_router(session_id)
    return "Session tasks stopped."


@tool(name="model", context=True, exposure="command")
async def set_model(model_id: str, *, context: ToolContext) -> str:
    """Switch the model for THIS session. Invoke as the `,model <model_id>` command.

    Takes effect on the NEXT turn and persists across restarts. Pass any
    ``provider:model`` string (for example ``openai:gpt-4o`` or
    ``openrouter:openrouter/free``). An invalid model surfaces as an error on the
    next turn — run `,model <valid_id>` again to recover.
    """
    await set_session_setting(context, "model", model_id)
    return f"Session model set to {model_id} (applies from the next turn)."


@tool(name="reasoning_effort", context=True, exposure="command")
async def set_reasoning_effort(reasoning_effort: str, *, context: ToolContext) -> str:
    """Set the reasoning effort for this session starting from the next turn."""
    reasoning_effort = reasoning_effort.strip()
    if not reasoning_effort:
        raise ValueError("reasoning_effort must not be empty")
    await set_session_setting(context, "reasoning_effort", reasoning_effort)
    return f"Session reasoning effort set to {reasoning_effort} (applies from the next turn)."


TOOLS: tuple[Tool, ...] = (
    bash,
    bash_output,
    kill_bash,
    fs_read,
    fs_write,
    fs_edit,
    skill_describe,
    tool_describe,
    tape_info,
    tape_search,
    tape_reset,
    tape_handoff,
    tape_anchors,
    web_fetch,
    *SUBAGENT_TOOLS,
    show_help,
    quit_tool,
    set_model,
    set_reasoning_effort,
)
"""Tools the builtin plugin provides, besides code mode and spill tools."""
