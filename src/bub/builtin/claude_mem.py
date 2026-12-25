"""Opt-in Claude-Mem persistent memory tools and pluggy plugin for Bub."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import Field
from pydantic_settings import SettingsConfigDict

from bub import Settings, config, ensure_config
from bub.core.tools import Tool, tool
from bub.hooks import hookimpl

DEFAULT_WORKER_URL = "http://127.0.0.1:37777"
USER_AGENT = "claude-mem-bub/0.1.0"
LOCAL_MCP_COMMAND = ("npx", "-y", "claude-mem@17.18.1", "mcp")
HOSTED_MCP_URL = "https://cmem.ai/api/mcp"

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_LIMIT = 50
_MAX_DEPTH = 25
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024

_PRIVATE_BLOCK_RE = re.compile(
    r"<private\b[^>]*>(?:(?!</?private\b).)*?</private\s*>",
    re.IGNORECASE | re.DOTALL,
)
_PRIVATE_UNCLOSED_RE = re.compile(r"<private\b[^>]*>[\s\S]*$", re.IGNORECASE)
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\bxox[bpas]-[A-Za-z0-9-]{10,}\b"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}\b"), "Bearer [REDACTED_TOKEN]"),
)
_HASH_ID_RE = re.compile(r"(?:^|[\s\-(])#(\d+)\b")


@config(name="claude_mem")
class ClaudeMemSettings(Settings):
    """Configuration owned by the builtin Claude-Mem memory integration."""

    model_config = SettingsConfigDict(env_prefix="BUB_CLAUDE_MEM_", extra="ignore", env_file=".env")

    enabled: bool = Field(
        default=False,
        description="Expose deferred Claude-Mem tools through the builtin plugin.",
    )
    base_url: str = Field(
        default=DEFAULT_WORKER_URL,
        description="Loopback base URL of the local Claude-Mem worker.",
    )
    token: str | None = Field(
        default=None,
        description="Optional token for authenticated local Claude-Mem worker routes.",
    )
    project: str | None = Field(
        default=None,
        description="Optional default project namespace when callers omit project.",
    )
    timeout_seconds: float = Field(
        default=5.0,
        gt=0,
        description="HTTP timeout in seconds for local Claude-Mem worker calls.",
    )


def validate_worker_url(raw_url: str | None) -> str:
    """Validate that the worker URL targets loopback HTTP(S) without path or userinfo."""
    url = (raw_url or DEFAULT_WORKER_URL).strip().rstrip("/")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("base_url must use http or https.")
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise ValueError("base_url host must be loopback (127.0.0.1, localhost, or ::1).")
    if parsed.username or parsed.password:
        raise ValueError("base_url must not contain userinfo.")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("base_url must not include a path, query, or fragment.")
    _ = parsed.port
    return url


def validate_token(raw_token: str | None) -> str | None:
    """Validate optional worker token to prevent header injection or placeholder leaks."""
    if raw_token is None or not raw_token:
        return None
    if (raw_token.startswith("<") and raw_token.endswith(">")) or any(not 33 <= ord(char) <= 126 for char in raw_token):
        raise ValueError("token must contain printable ASCII without whitespace.")
    return raw_token


def redact_sensitive(text: str) -> tuple[str, int]:
    """Strip nested <private> blocks iteratively and redact secret tokens."""
    redactions = 0
    cleaned = text
    while True:
        cleaned, count = _PRIVATE_BLOCK_RE.subn("", cleaned)
        if count == 0:
            break
        redactions += count
    cleaned, unclosed_count = _PRIVATE_UNCLOSED_RE.subn("", cleaned)
    redactions += unclosed_count
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned, sec_count = pattern.subn(replacement, cleaned)
        redactions += sec_count
    return cleaned, redactions


def redact_metadata(value: Any) -> tuple[Any, int]:
    """Recursively redact strings inside metadata dictionaries and lists."""
    if isinstance(value, str):
        return redact_sensitive(value)
    if isinstance(value, list):
        items: list[Any] = []
        total = 0
        for item in value:
            cleaned_item, count = redact_metadata(item)
            items.append(cleaned_item)
            total += count
        return items, total
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        total = 0
        for key, item in value.items():
            if isinstance(key, str):
                cleaned_key, k_count = redact_sensitive(key)
            else:
                cleaned_key, k_count = key, 0
            cleaned_val, v_count = redact_metadata(item)
            out[cleaned_key] = cleaned_val
            total += k_count + v_count
        return out, total
    return value, 0


def _parse_observation_ids(text: str) -> list[int]:
    seen: set[int] = set()
    ids: list[int] = []
    for match in _HASH_ID_RE.finditer(text):
        obs_id = int(match.group(1))
        if obs_id not in seen:
            seen.add(obs_id)
            ids.append(obs_id)
    return ids


def _filter_by_project(items: Any, project: str) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        return []
    filtered: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_project = item.get("project")
        if item_project is not None and item_project != project:
            continue
        filtered.append(item)
    return filtered


def _is_valid_int(value: Any, min_val: int, max_val: int) -> bool:
    return type(value) is int and min_val <= value <= max_val


class ClaudeMemClient:
    """Async HTTP client for the Claude-Mem local worker (:37777)."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        token: str | None = None,
        default_project: str | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        self._base_url = base_url
        self._token = token
        self._default_project = default_project
        self._timeout_seconds = timeout_seconds

    def _config(self) -> tuple[str, str | None, str | None, float]:
        settings = ensure_config(ClaudeMemSettings)
        raw_url = self._base_url if self._base_url is not None else settings.base_url
        raw_token = self._token if self._token is not None else settings.token
        raw_project = self._default_project if self._default_project is not None else settings.project
        timeout = self._timeout_seconds if self._timeout_seconds is not None else settings.timeout_seconds
        clean_project = raw_project.strip() if isinstance(raw_project, str) and raw_project.strip() else None
        return validate_worker_url(raw_url), validate_token(raw_token), clean_project, timeout

    def _resolve_project(self, project: str | None) -> str:
        if project is not None:
            cleaned = project.strip()
            if not cleaned:
                raise ValueError("project must be a nonempty string for strict project isolation.")
            return cleaned
        _, _, default_project, _ = self._config()
        if not default_project:
            raise ValueError("project must be a nonempty string for strict project isolation.")
        return default_project

    @staticmethod
    def _headers(auth_token: str | None) -> dict[str, str]:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        if auth_token is not None:
            headers["X-Claude-Mem-Token"] = auth_token
            headers["Authorization"] = f"Bearer {auth_token}"
        return headers

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> tuple[Any | None, dict[str, Any] | None]:
        try:
            base_url, auth_token, _, timeout = self._config()
        except ValueError as exc:
            return None, {"error": str(exc)}

        headers = self._headers(auth_token)
        try:
            async with httpx.AsyncClient(
                base_url=base_url,
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                response = await client.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
        except httpx.HTTPError:
            return None, {"offline": True, "error": "Claude-Mem worker is unreachable."}

        if not 200 <= response.status_code < 300:
            return None, {
                "offline": response.status_code >= 500,
                "status_code": response.status_code,
                "error": f"Claude-Mem worker returned HTTP {response.status_code}.",
            }
        if len(response.content) > _MAX_RESPONSE_BYTES:
            return None, {"error": "Claude-Mem response exceeded 2 MiB."}
        try:
            return json.loads(response.content), None
        except (ValueError, UnicodeDecodeError):
            return None, {"error": "Claude-Mem worker returned invalid JSON."}

    async def health(self) -> dict[str, Any]:
        data, err = await self._request_json("GET", "/api/health")
        if err is not None:
            return err
        if isinstance(data, dict):
            return {"offline": False, **data}
        return {"offline": False, "status": "ok"}

    async def _semantic_fallback(self, clean_query: str, resolved_project: str, limit: int) -> dict[str, Any] | None:
        if len(clean_query) < 3:
            return None
        sem_data, sem_err = await self._request_json(
            "POST",
            "/api/context/semantic",
            json_body={
                "q": clean_query,
                "project": resolved_project,
                "limit": limit,
                "format": "index",
            },
        )
        if sem_err is not None or not isinstance(sem_data, dict):
            return None
        context_text = sem_data.get("context") or ""
        if not isinstance(context_text, str) or not context_text.strip():
            return None
        parsed_ids = _parse_observation_ids(context_text)[:limit]
        return {
            "source": "semantic",
            "project": resolved_project,
            "query": clean_query,
            "context": context_text,
            "observation_ids": parsed_ids,
            "count": sem_data.get("count", len(parsed_ids)),
        }

    async def search(
        self,
        *,
        query: str,
        project: str | None = None,
        obs_type: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        try:
            resolved_project = self._resolve_project(project)
        except ValueError as exc:
            return {"error": str(exc)}
        if not query.strip():
            return {"error": "query must be a nonempty string."}
        if not _is_valid_int(limit, 1, _MAX_LIMIT):
            return {"error": f"limit must be an integer between 1 and {_MAX_LIMIT}."}

        clean_query = query.strip()
        params: dict[str, Any] = {
            "query": clean_query,
            "project": resolved_project,
            "limit": limit,
            "format": "json",
        }
        if obs_type is not None and obs_type.strip():
            params["type"] = obs_type.strip()

        data, err = await self._request_json("GET", "/api/search", params=params)
        if err is not None:
            return err
        if not isinstance(data, dict):
            return {"error": "Claude-Mem search returned an invalid payload."}

        observations = _filter_by_project(data.get("observations"), resolved_project)
        sessions = _filter_by_project(data.get("sessions"), resolved_project)
        prompts = _filter_by_project(data.get("prompts"), resolved_project)
        if observations or sessions or prompts:
            return {
                "source": "search",
                "project": resolved_project,
                "query": clean_query,
                "observations": observations[:limit],
                "sessions": sessions[:limit],
                "prompts": prompts[:limit],
                "totalResults": len(observations),
            }

        if semantic := await self._semantic_fallback(clean_query, resolved_project, limit):
            return semantic

        return {
            "source": "search",
            "project": resolved_project,
            "query": clean_query,
            "observations": [],
            "sessions": [],
            "prompts": [],
            "totalResults": 0,
        }

    @staticmethod
    def _timeline_params(
        resolved_project: str,
        anchor: int | None,
        query: str | None,
        depth_before: int,
        depth_after: int,
    ) -> tuple[dict[str, Any] | None, str | None]:
        has_anchor = anchor is not None
        has_query = isinstance(query, str) and bool(query.strip())
        if has_anchor == has_query:
            return None, "timeline requires exactly one of anchor or query (mutually exclusive)."
        if has_anchor and (type(anchor) is not int or anchor <= 0):
            return None, "anchor must be a positive integer."
        if not _is_valid_int(depth_before, 0, _MAX_DEPTH):
            return None, f"depth_before must be an integer between 0 and {_MAX_DEPTH}."
        if not _is_valid_int(depth_after, 0, _MAX_DEPTH):
            return None, f"depth_after must be an integer between 0 and {_MAX_DEPTH}."

        params: dict[str, Any] = {
            "project": resolved_project,
            "depth_before": depth_before,
            "depth_after": depth_after,
        }
        if has_anchor:
            params["anchor"] = anchor
        elif query is not None:
            params["query"] = query.strip()
        return params, None

    async def timeline(
        self,
        *,
        project: str | None = None,
        anchor: int | None = None,
        query: str | None = None,
        depth_before: int = 5,
        depth_after: int = 5,
    ) -> dict[str, Any]:
        try:
            resolved_project = self._resolve_project(project)
        except ValueError as exc:
            return {"error": str(exc)}

        params, err_msg = self._timeline_params(resolved_project, anchor, query, depth_before, depth_after)
        if err_msg is not None or params is None:
            return {"error": err_msg or "invalid timeline arguments."}

        data, err = await self._request_json("GET", "/api/timeline", params=params)
        if err is not None:
            return err
        if not isinstance(data, dict):
            return {"error": "Claude-Mem timeline returned an invalid payload."}

        content = data.get("content")
        parts = [
            block["text"]
            for block in (content if isinstance(content, list) else [])
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        timeline_text = "\n".join(parts)
        return {
            "source": "timeline",
            "project": resolved_project,
            "text": timeline_text,
            "observation_ids": _parse_observation_ids(timeline_text),
        }

    async def get_observations(
        self,
        *,
        ids: list[int],
        project: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        try:
            resolved_project = self._resolve_project(project)
        except ValueError as exc:
            return {"error": str(exc)}
        if not ids or any(type(item) is not int or item <= 0 for item in ids):
            return {"error": "ids must be a nonempty list of positive integers."}
        if not _is_valid_int(limit, 1, _MAX_LIMIT):
            return {"error": f"limit must be an integer between 1 and {_MAX_LIMIT}."}

        data, err = await self._request_json(
            "POST",
            "/api/observations/batch",
            json_body={
                "ids": ids,
                "project": resolved_project,
                "countAccess": False,
                "limit": limit,
            },
        )
        if err is not None:
            return err

        if isinstance(data, list):
            raw_observations = data
        elif isinstance(data, dict) and isinstance(data.get("observations"), list):
            raw_observations = data["observations"]
        else:
            return {"error": "Claude-Mem observations batch returned an invalid payload."}

        observations = _filter_by_project(raw_observations, resolved_project)[:limit]
        return {
            "source": "observations",
            "project": resolved_project,
            "observations": observations,
            "count": len(observations),
        }

    async def recall(
        self,
        *,
        query: str,
        project: str | None = None,
        obs_type: str | None = None,
        limit: int = 10,
        depth_before: int = 5,
        depth_after: int = 5,
    ) -> dict[str, Any]:
        search_res = await self.search(
            query=query,
            project=project,
            obs_type=obs_type,
            limit=limit,
        )
        if "error" in search_res:
            return search_res

        candidate_ids: list[int] = []
        if search_res.get("source") == "semantic":
            candidate_ids = list(search_res.get("observation_ids") or [])
        else:
            for item in search_res.get("observations") or []:
                obs_id = item.get("id")
                if type(obs_id) is int and obs_id > 0:
                    candidate_ids.append(obs_id)
        if not candidate_ids:
            return search_res

        timeline_res = await self.timeline(
            project=search_res["project"],
            anchor=candidate_ids[0],
            depth_before=depth_before,
            depth_after=depth_after,
        )
        obs_res = await self.get_observations(
            ids=candidate_ids[:limit],
            project=search_res["project"],
            limit=limit,
        )
        if "error" in obs_res:
            return obs_res

        return {
            "source": "recall",
            "project": search_res["project"],
            "query": search_res.get("query"),
            "timeline": timeline_res.get("text", "") if "error" not in timeline_res else "",
            "observations": obs_res.get("observations", []),
            "count": obs_res.get("count", 0),
        }

    @staticmethod
    def _build_save_payload(
        *,
        text: str,
        resolved_project: str,
        title: str | None,
        metadata: dict[str, Any] | None,
        cwd: str | None,
    ) -> tuple[dict[str, Any] | None, int]:
        clean_text, redactions = redact_sensitive(text)
        clean_title: str | None = None
        if title is not None:
            clean_title, title_redactions = redact_sensitive(title)
            redactions += title_redactions
        clean_metadata: dict[str, Any] | None = None
        if metadata is not None:
            clean_metadata, meta_redactions = redact_metadata(metadata)
            redactions += meta_redactions

        if not clean_text.strip():
            return None, redactions

        payload: dict[str, Any] = {"text": clean_text, "project": resolved_project}
        if clean_title is not None and clean_title.strip():
            payload["title"] = clean_title
        if clean_metadata is not None:
            payload["metadata"] = clean_metadata
        if cwd is not None and cwd.strip():
            payload["cwd"] = cwd.strip()
        return payload, redactions

    async def save(
        self,
        *,
        text: str,
        project: str | None = None,
        title: str | None = None,
        metadata: dict[str, Any] | None = None,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        try:
            resolved_project = self._resolve_project(project)
        except ValueError as exc:
            return {"error": str(exc)}
        if not text.strip():
            return {"error": "text must be a nonempty string."}

        payload, redactions = self._build_save_payload(
            text=text,
            resolved_project=resolved_project,
            title=title,
            metadata=metadata,
            cwd=cwd,
        )
        if payload is None:
            return {
                "saved": False,
                "skipped": True,
                "project": resolved_project,
                "redactions": redactions,
                "reason": "text is empty after <private>/secret redaction.",
            }

        data, err = await self._request_json("POST", "/api/memory/save", json_body=payload)
        if err is not None:
            return err
        result: dict[str, Any] = {"saved": True, "project": resolved_project, "redactions": redactions}
        if isinstance(data, dict):
            result["response"] = data
        return result


_DEFAULT_CLIENT = ClaudeMemClient()


@tool(name="claude_mem.health", deferred=True)
async def claude_mem_health() -> dict[str, Any]:
    """Check whether the local Claude-Mem worker (http://127.0.0.1:37777) is reachable."""
    return await _DEFAULT_CLIENT.health()


@tool(name="claude_mem.search", deferred=True)
async def claude_mem_search(
    query: str,
    project: str | None = None,
    obs_type: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Step 1 progressive-disclosure search across Claude-Mem observations (with >=3-char semantic fallback)."""
    return await _DEFAULT_CLIENT.search(query=query, project=project, obs_type=obs_type, limit=limit)


@tool(name="claude_mem.timeline", deferred=True)
async def claude_mem_timeline(
    project: str | None = None,
    anchor: int | None = None,
    query: str | None = None,
    depth_before: int = 5,
    depth_after: int = 5,
) -> dict[str, Any]:
    """Step 2 chronological context around an anchor observation ID or query (mutually exclusive)."""
    return await _DEFAULT_CLIENT.timeline(
        project=project,
        anchor=anchor,
        query=query,
        depth_before=depth_before,
        depth_after=depth_after,
    )


@tool(name="claude_mem.get_observations", deferred=True)
async def claude_mem_get_observations(
    ids: list[int],
    project: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Step 3 full observation fetch by IDs with countAccess=False and strict project filtering."""
    return await _DEFAULT_CLIENT.get_observations(ids=ids, project=project, limit=limit)


@tool(name="claude_mem.recall", deferred=True)
async def claude_mem_recall(
    query: str,
    project: str | None = None,
    obs_type: str | None = None,
    limit: int = 10,
    depth_before: int = 5,
    depth_after: int = 5,
) -> dict[str, Any]:
    """Run the full 3-step Claude-Mem progressive-disclosure recall pipeline (search -> timeline -> get_observations)."""
    return await _DEFAULT_CLIENT.recall(
        query=query,
        project=project,
        obs_type=obs_type,
        limit=limit,
        depth_before=depth_before,
        depth_after=depth_after,
    )


@tool(name="claude_mem.save", deferred=True)
async def claude_mem_save(
    text: str,
    project: str | None = None,
    title: str | None = None,
    metadata: dict[str, Any] | None = None,
    cwd: str | None = None,
) -> dict[str, Any]:
    """Opt-in durable memory save to Claude-Mem after stripping nested <private> blocks and secrets."""
    return await _DEFAULT_CLIENT.save(
        text=text,
        project=project,
        title=title,
        metadata=metadata,
        cwd=cwd,
    )


TOOLS: tuple[Tool, ...] = (
    claude_mem_health,
    claude_mem_search,
    claude_mem_timeline,
    claude_mem_get_observations,
    claude_mem_recall,
    claude_mem_save,
)


class ClaudeMemPlugin:
    """Pluggy plugin exposing Claude-Mem deferred tools to BubFramework."""

    def __init__(self, tools: tuple[Tool, ...] = TOOLS) -> None:
        self._tools = tools

    @hookimpl
    def provide_tools(self) -> list[Tool]:
        return list(self._tools)
