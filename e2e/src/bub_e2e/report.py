"""Aggregate Harbor, ACP, Tape, profiler and proxy evidence without running a trial."""

import json
import math
import re
import shlex
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from itertools import repeat
from pathlib import Path
from statistics import fmean, median
from tempfile import NamedTemporaryFile
from typing import Any

from .config import CaseSpec
from .proxy import DEFAULT_UPSTREAM, is_chat_request


class CaseOutcome(StrEnum):
    PASSED = "passed"
    GRACEFUL_FAIL_OK = "graceful_fail_ok"
    UNSOLVED = "unsolved"
    RUNTIME_DEFECT = "runtime_defect"


def _write_text_atomic(path: Path, text: str) -> None:
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(text)
            stream.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def write_json(path: Path, value: object) -> None:
    _write_text_atomic(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def read_json(path: Path) -> dict[str, Any]:
    try:
        return _object(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _number(value: object) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _jsonl(path: Path) -> Iterator[dict[str, Any] | None]:
    """Yield None for unreadable or malformed records without buffering the file."""
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    yield None
                else:
                    yield entry if isinstance(entry, dict) else None
    except (OSError, UnicodeError):
        yield None


_AGENT_EXIT = "NonZeroAgentExitCodeError"


@dataclass(slots=True)
class HarborEvidence:
    trial_count: int = 0
    trial_dir: Path | None = None
    reward: float | None = None
    agent_wall_s: float | None = None
    issues: list[str] = field(default_factory=list)
    agent_exit_issues: list[str] = field(default_factory=list)
    exception_type: str | None = None
    exception_message: str | None = None


def _job_issues(job: dict[str, Any], evidence: HarborEvidence) -> None:
    stats = _object(job.get("stats"))
    for key, label, record in (("n_total_trials", "planned", job), ("n_completed_trials", "completed", stats)):
        if record.get(key) != 1:
            evidence.issues.append(f"Harbor {label} {record.get(key)} trials; expected 1")
    if "finished_at" in job and not job["finished_at"]:
        evidence.issues.append("Harbor job did not finish")
    for key in ("n_cancelled_trials", "n_running_trials", "n_pending_trials"):
        if stats.get(key):
            evidence.issues.append(f"Harbor {key}: {stats[key]}")
    if errors := stats.get("n_errored_trials"):
        exception_types = {
            name
            for entry in _object(stats.get("evals")).values()
            for name in _object(_object(entry).get("exception_stats"))
        }
        target = evidence.agent_exit_issues if exception_types == {_AGENT_EXIT} and errors == 1 else evidence.issues
        target.append(f"Harbor n_errored_trials: {errors}")


def _job_dir(harbor_dir: Path) -> Path | None:
    job_dir = harbor_dir / "run"
    if job_dir.is_dir():
        return job_dir
    if harbor_dir.is_dir():
        jobs = [path for path in harbor_dir.iterdir() if path.is_dir()]
        if len(jobs) == 1:
            return jobs[0]  # Older runs used a timestamped job directory.
    return None


def read_harbor(harbor_dir: Path) -> HarborEvidence:
    """Read one Harbor job and its one immediate trial, never downloaded artifacts."""
    evidence = HarborEvidence()
    if (job_dir := _job_dir(harbor_dir)) is None:
        evidence.issues.append("Expected one Harbor job directory")
        return evidence
    if job := read_json(job_dir / "result.json"):
        _job_issues(job, evidence)
    else:
        evidence.issues.append("Missing or invalid Harbor job result")
    trials = list(job_dir.glob("*/result.json"))
    evidence.trial_count = len(trials)
    if len(trials) != 1:
        evidence.issues.append(f"Expected 1 Harbor trial result, found {len(trials)}")
        return evidence
    trial_path = trials[0]
    trial = read_json(trial_path)
    if not trial.get("trial_name"):
        evidence.issues.append("Invalid Harbor trial result")
        return evidence
    evidence.trial_dir = trial_path.parent
    if error := trial.get("exception_info"):
        details = _object(error)
        evidence.exception_type = str(details.get("exception_type") or "unknown")
        message = details.get("exception_message")
        evidence.exception_message = message if isinstance(message, str) else None
        target = evidence.agent_exit_issues if evidence.exception_type == _AGENT_EXIT else evidence.issues
        target.append(f"Harbor exception: {evidence.exception_type}")
    if "finished_at" in trial and not trial["finished_at"]:
        evidence.issues.append("Harbor trial did not finish")
    rewards = _object(_object(trial.get("verifier_result")).get("rewards"))
    only_reward = next(iter(rewards.values())) if len(rewards) == 1 else None
    evidence.reward = _number(rewards.get("reward", only_reward))
    timing = _object(trial.get("agent_execution"))
    try:
        elapsed = datetime.fromisoformat(timing["finished_at"]) - datetime.fromisoformat(timing["started_at"])
    except (KeyError, TypeError, ValueError):
        pass
    else:
        evidence.agent_wall_s = max(0.0, elapsed.total_seconds())
    return evidence


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_EXCEPTION_LINE = re.compile(r"(?:\w+\.)*\w*(?:Error|Exception|Interrupt|Exit)(?::|$)")
_DOCKER_ERROR = re.compile(r"error response from daemon:|invalid (?:mount config|spec):", re.IGNORECASE)
_LOG_ERROR = re.compile(r"\b(?:ERROR|CRITICAL)(?:\s*[:|]|\s{2,})")


def _short_line(line: str, limit: int = 240) -> str:
    text = line.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _error_excerpt(lines: Iterable[str], exception_type: str | None = None) -> str | None:
    exception = log_error = None
    docker_details: list[str] = []
    for raw in lines:
        line = _ANSI_ESCAPE.sub("", raw).strip(" \r\n\t│")
        if _EXCEPTION_LINE.match(line) or (exception_type and line.startswith(f"{exception_type}:")):
            exception = _short_line(line)
            docker_details.clear()  # A chained traceback may have more than one exception.
            if "Docker compose command failed" in line:
                _, _, stderr = line.partition("Stderr:")
                if stderr.strip() not in {"", "."}:
                    exception = _short_line(stderr)
        if match := _DOCKER_ERROR.search(line):
            detail = _short_line(line[match.start() :])
            if len(docker_details) < 3 and detail not in docker_details:
                docker_details.append(detail)
        elif match := _LOG_ERROR.search(line):
            log_error = _short_line(line[match.start() :])
    return "\n".join(docker_details) or exception or log_error


def _file_error_excerpt(path: Path, exception_type: str | None) -> str | None:
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            return _error_excerpt(stream, exception_type)
    except OSError:
        return None


def _harbor_error_excerpt(case_dir: Path, harbor: HarborEvidence) -> str | None:
    if harbor.trial_dir is not None:
        paths = [harbor.trial_dir / "exception.txt"]
    else:
        job = _job_dir(case_dir / "harbor")
        paths = list(job.glob("*/exception.txt")) if job else []
    if len(paths) == 1 and (excerpt := _file_error_excerpt(paths[0], harbor.exception_type)):
        return excerpt
    if excerpt := _file_error_excerpt(case_dir / "harbor.log", harbor.exception_type):
        return excerpt
    if harbor.exception_message:
        lines = f"{harbor.exception_type}: {harbor.exception_message}".splitlines()
        return _error_excerpt(lines, harbor.exception_type) or _short_line(lines[0])
    return None


@dataclass(slots=True)
class AcpEvidence:
    event_count: int = 0
    turn_count: int = 0
    stop_reason: str | None = None
    errors: list[str] = field(default_factory=list)
    intact: bool = False


def _acp_summary(summary: dict[str, Any], evidence: AcpEvidence, issues: list[str], waivable: list[str]) -> None:
    stop = _object(summary.get("prompt_response")).get("stopReason")
    if isinstance(stop, str) and stop:
        evidence.stop_reason = stop
        evidence.turn_count = 1  # Harbor's runner issues a single prompt.
        if stop not in {"end_turn", "max_tokens", "max_turn_requests", "refusal"}:
            issues.append(f"ACP stop reason: {stop}")
    prompt_rejected = False
    for key in ("error", "protocol_error", "set_model_error"):
        if error := summary.get(key):
            fields = _object(error)
            kind, message = fields.get("type", "unknown"), fields.get("message")
            evidence.errors.append(f"{kind}: {message}" if message else str(kind))
            expected = key == "error" and kind == "RequestError" and message == "Internal error" and not stop
            prompt_rejected |= expected
            (waivable if expected else issues).append(f"ACP {key}: {kind}")
    if evidence.stop_reason is None:
        (waivable if prompt_rejected else issues).append("Missing ACP prompt completion")


def _acp_events(events_path: Path, evidence: AcpEvidence, issues: list[str]) -> bool:
    events_valid = True
    protocol_failure = False
    for entry in _jsonl(events_path):
        name = _object(entry).get("event_type")
        if not isinstance(name, str) or not name:
            events_valid = False
            continue
        evidence.event_count += 1
        if name == "terminal_output_error":
            payload = _object(entry.get("payload"))
            error = _object(payload.get("error"))
            details = f"{name} (terminal {payload.get('terminal_id', 'unknown')}): {error.get('type', 'unknown')}"
            evidence.errors.append(f"{details}: {error['message']}" if error.get("message") else details)
        elif any(word in name for word in ("error", "crash", "timeout")):
            evidence.errors.append(name)
            protocol_failure |= name == "unhandled_error" or any(
                word in name for word in ("protocol_error", "crash", "timeout")
            )
    if protocol_failure:
        issues.append("ACP events record a protocol crash or timeout")
    return events_valid and evidence.event_count > 0


def _acp_evidence(agent: Path, issues: list[str], waivable: list[str]) -> AcpEvidence:
    evidence = AcpEvidence()
    summary_path, events_path = agent / "acp-summary.json", agent / "acp-events.jsonl"
    summary = read_json(summary_path)
    _acp_summary(summary, evidence, issues, waivable)
    events_valid = _acp_events(events_path, evidence, issues)
    for path, valid in ((summary_path, bool(summary)), (events_path, events_valid)):
        if not valid:
            issues.append(f"{'Malformed or empty' if path.exists() else 'Missing'} ACP artifact: {path.name}")
    evidence.intact = bool(summary) and events_valid
    return evidence


@dataclass(slots=True)
class TapeEvidence:
    file_count: int = 0
    loop_steps: int = 0
    loop_finishes: int = 0
    failed_loops: int = 0
    tool_calls: int = 0
    errors: int = 0
    failed_tool_results: int = 0
    intact: bool = False


def _is_tool_error(result: object) -> bool:
    fields = _object(result)
    kinds = {"invalid_input", "config", "provider", "tool", "temporary", "not_found", "unknown"}
    return isinstance(fields.get("message"), str) and isinstance(kind := fields.get("kind"), str) and kind in kinds


def _count_tape_entry(entry: dict[str, Any], tape: TapeEvidence, issues: list[str]) -> bool:
    kind, payload = entry.get("kind"), entry.get("payload")
    if not isinstance(kind, str) or not kind or not isinstance(payload, dict):
        return False
    if kind == "event":
        name, data = payload.get("name"), payload.get("data")
        if not isinstance(name, str) or not isinstance(data, dict):
            return False
        status = data.get("status")
        failed = status == "error" or bool(data.get("error"))
        tape.loop_steps += name == "loop.step"
        tape.errors += failed
        if name == "loop.finish":
            tape.loop_finishes += 1
            if status in ("timeout", "timed_out", "cancelled"):
                issues.append(f"Tape records a {status} loop")
            else:
                tape.failed_loops += failed
            return isinstance(status, str) and bool(status)
    elif kind == "tool_call":
        tape.tool_calls += len(_list(payload.get("calls")))
    elif kind == "tool_result":
        # Tape serializes a failed call as BubError.as_dict().
        failures = sum(_is_tool_error(result) for result in _list(payload.get("results")))
        tape.failed_tool_results += failures
        tape.errors += failures
    elif kind == "error":
        tape.errors += 1
    return True


def _tape_evidence(path: Path, issues: list[str]) -> TapeEvidence:
    files = sorted(path.glob("*.jsonl"))
    tape = TapeEvidence(file_count=len(files), intact=bool(files))
    for file in files:
        seen, valid = False, True
        for entry in _jsonl(file):
            seen = True
            valid &= entry is not None and _count_tape_entry(entry, tape, issues)
        if not (seen and valid):
            tape.intact = False
            issues.append(f"Malformed or empty Tape JSONL: {file.name}")
    if not files:
        issues.append("Missing Tape JSONL")
    elif tape.loop_finishes == 0:
        tape.intact = False
        issues.append("Tape JSONL has no loop.finish")
    return tape


@dataclass(frozen=True, slots=True)
class Hotspot:
    name: str
    file: str | None
    line: int | None
    self_pct: float
    total_pct: float


type Frame = tuple[str, str | None, int | None]


def _frame(raw: object) -> Frame | None:
    frame = _object(raw)
    name, file, line = frame.get("name"), frame.get("file"), frame.get("line")
    if not isinstance(name, str):
        return None
    return name, file if isinstance(file, str) else None, line if type(line) is int else None


@dataclass(slots=True)
class CpuProfile:
    frames: list[Hotspot] = field(default_factory=list)
    bootstrap_pct: float | None = None

    hotspots: dict[str, list[Hotspot]] = field(init=False)

    def __post_init__(self) -> None:
        def order(frame: Hotspot, share: float) -> tuple[float, str, str, int, bool, bool]:
            return -share, frame.name, frame.file or "", frame.line or 0, frame.file is not None, frame.line is not None

        self.hotspots = {
            "self": sorted(self.frames, key=lambda frame: order(frame, frame.self_pct))[:10],
            "total": sorted(self.frames, key=lambda frame: order(frame, frame.total_pct))[:10],
        }


def _is_import_frame(frame: Frame) -> bool:
    name, source, _ = frame
    return (source or "").startswith("<frozen importlib") or name.startswith("<frozen importlib")


def _cpu_profile(path: Path) -> CpuProfile:
    data = read_json(path)
    frames = [_frame(raw) for raw in _list(_object(data.get("shared")).get("frames"))]
    self_counts: Counter[Frame] = Counter()
    total_counts: Counter[Frame] = Counter()
    denominator = bootstrap_weight = 0.0
    # py-spy emits one sampled profile per thread in the same file, with a common sampling unit.
    for profile in map(_object, _list(data.get("profiles"))):
        if profile.get("type") != "sampled":
            continue
        weights = profile.get("weights")
        sample_weights = repeat(1.0) if weights is None else _list(weights)
        for indices, raw_weight in zip(_list(profile.get("samples")), sample_weights, strict=False):
            weight = _number(raw_weight)
            if (
                weight is None
                or weight <= 0
                or not isinstance(indices, list)
                or not all(type(index) is int and 0 <= index < len(frames) for index in indices)
            ):
                continue
            denominator += weight
            stack = [frames[index] for index in indices]
            if stack and (leaf := stack[-1]) is not None:
                self_counts[leaf] += weight
                # The wrapper is below the whole Bub run; only its leaf samples count as bootstrap.
                wrapper_leaf = (leaf[1] or "").endswith("rusage_hook.py")
                if wrapper_leaf or any(_is_import_frame(frame) for frame in stack if frame is not None):
                    bootstrap_weight += weight
            for frame in set(stack):  # Recursive frames get charged once per sample.
                if frame is not None:
                    total_counts[frame] += weight
    if not total_counts:
        return CpuProfile()
    return CpuProfile(
        [
            Hotspot(*frame, 100 * self_counts[frame] / denominator, 100 * weight / denominator)
            for frame, weight in total_counts.items()
        ],
        100 * bootstrap_weight / denominator,
    )


@dataclass(slots=True)
class Latency:
    wall_s: float | None
    llm_total_ms: float
    avg_ttfb_ms: float | None
    first_ttfb_ms: float | None
    steady_ttfb_ms: float | None
    llm_request_count: int
    peak_rss_mb: float | None
    utime_s: float | None
    stime_s: float | None


def _latency(rusage: dict[str, Any], path: Path, fallback_wall: float | None) -> Latency:
    chat = [
        event
        for event in _jsonl(path)
        if event and isinstance(event.get("path"), str) and is_chat_request(event.get("method", ""), event["path"])
    ]
    chat.sort(key=lambda event: _number(event.get("seq")) or 0)
    ttfbs = [_number(event.get("ttfb_ms", event.get("ttft_ms"))) for event in chat]
    measured = [value for value in ttfbs if value is not None]
    steady = [value for value in ttfbs[1:] if value is not None]
    rss_kb, wall = _number(rusage.get("maxrss_kb")), _number(rusage.get("wall_s"))
    return Latency(
        wall if wall is not None else fallback_wall,
        sum((_number(event.get("total_ms")) or 0.0 for event in chat), 0.0),
        fmean(measured) if measured else None,
        ttfbs[0] if ttfbs else None,
        fmean(steady) if steady else None,
        len(chat),
        rss_kb / 1024 if rss_kb is not None else None,
        _number(rusage.get("utime_s")),
        _number(rusage.get("stime_s")),
    )


@dataclass(slots=True)
class CaseReport:
    case_id: str
    target_key: str
    policy: str
    status: CaseOutcome
    reward: float | None
    issues: list[str]
    notes: list[str]
    acp: AcpEvidence
    tape: TapeEvidence
    latency: Latency
    cpu_profile: CpuProfile
    memory_profiles: list[str]
    chaos_faults: list[Any]
    artifacts: dict[str, str]
    error_summary: str | None
    harbor_exception: bool

    @property
    def hotspots(self) -> dict[str, list[Hotspot]]:
        return self.cpu_profile.hotspots


def _classify(case: CaseSpec, reward: float | None, injected: bool, issues: list[str]) -> CaseOutcome:
    if (case.chaos != "none" or case.policy == "expect-graceful-fail") and not injected:
        issues.append("No fault was injected")
    if issues:
        return CaseOutcome.RUNTIME_DEFECT
    if case.policy == "expect-graceful-fail":
        if reward is not None and reward >= 1.0:
            issues.append("Verifier reported unexpected success")
            return CaseOutcome.RUNTIME_DEFECT
        return CaseOutcome.GRACEFUL_FAIL_OK
    if reward is None:
        issues.append("Missing numeric verifier reward")
    elif reward >= 1.0:
        return CaseOutcome.PASSED
    elif case.policy == "explore":
        return CaseOutcome.UNSOLVED
    else:
        issues.append(f"Runtime check failed (verifier reward: {reward:g})")
    return CaseOutcome.RUNTIME_DEFECT


def _add_exit_issues(case_dir: Path, issues: list[str]) -> None:
    exit_info = read_json(case_dir / "harbor-exit.json")
    if exit_info.get("returncode"):
        issues.append(f"Harbor exited with status {exit_info['returncode']}")
    if (error := exit_info.get("error")) == "CaseTimeoutError":
        issues.append(f"CaseTimeoutError: Harbor exceeded the {exit_info.get('timeout_sec')}s host deadline")
    elif error:
        issues.append(f"Harbor could not run: {error}")


def collect_case(case_dir: Path, case: CaseSpec) -> CaseReport:
    harbor = read_harbor(case_dir / "harbor")
    issues, waivable = harbor.issues, harbor.agent_exit_issues
    notes = [case.notes] if case.notes else []
    acp, tape, rusage = AcpEvidence(), TapeEvidence(), {}
    cpu_profile = CpuProfile()
    memory_profiles = []
    ledger = case_dir / "chaos-ledger.json"
    artifacts = {"Chaos ledger": ledger.name} if ledger.is_file() else {}
    if harbor.trial_dir is not None:
        agent = harbor.trial_dir / "agent"
        acp = _acp_evidence(agent, issues, waivable)
        tape = _tape_evidence(agent / "bub-home" / "tapes", issues)
        rusage = read_json(agent / "rusage.json")
        if (profile := agent / "profile.speedscope.json").is_file():
            cpu_profile = _cpu_profile(profile)
            artifacts["CPU profile (Speedscope)"] = profile.relative_to(case_dir).as_posix()
        if (memray := agent / "memray.bin").is_file():
            memory_profiles.append(memray.relative_to(case_dir).as_posix())
    faults = _list(read_json(ledger).get("faults"))
    expected = {"sse-drop-seeded": ("sse-drop",), "retry-seeded": ("http-429", "http-502", "http-503")}
    injected = any(_object(fault).get("fault") in expected.get(case.chaos, ()) for fault in faults)
    expected_failure = case.policy == "expect-graceful-fail" and injected
    if expected_failure and tape.failed_loops:
        notes.extend(waivable)
        notes.append(f"Tape recorded {tape.failed_loops} failed loop(s) after the injected fault")
    else:
        issues.extend(waivable)
        if tape.failed_loops:
            issues.append(f"Tape recorded {tape.failed_loops} failed loop(s)")
    if expected_failure:
        notes.append(
            "Verifier did not grade the trial" if harbor.reward is None else f"Verifier reward: {harbor.reward:g}"
        )
    _add_exit_issues(case_dir, issues)
    status = _classify(case, harbor.reward, injected, issues)
    error_summary = None
    if status is CaseOutcome.RUNTIME_DEFECT:
        error_summary = _harbor_error_excerpt(case_dir, harbor) or _short_line(issues[0])
    return CaseReport(
        case.id,
        f"e2e/{case.id}",
        case.policy,
        status,
        harbor.reward,
        issues,
        notes,
        acp,
        tape,
        _latency(rusage, case_dir / "proxy-events.jsonl", harbor.agent_wall_s),
        cpu_profile,
        memory_profiles,
        faults,
        artifacts,
        error_summary,
        harbor.exception_type is not None,
    )


def repro_command(case_id: str, seed: int, options: dict[str, Any]) -> str:
    args = ["uv", "run", "--project", "e2e", "bub-e2e", "run", "--case", case_id, "--chaos-seed", str(seed)]
    for name in ("model", "profile", "upstream_base", "env"):
        if (value := options.get(name)) and (name != "upstream_base" or value != DEFAULT_UPSTREAM):
            args.extend((f"--{name.replace('_', '-')}", str(value)))
    return shlex.join(args)


def _cell(value: object) -> str:
    text = "—" if value is None else f"{value:.2f}" if isinstance(value, float) else str(value)
    return text.replace("|", "&#124;").replace("\r", " ").replace("\n", " ")


def _row(*fields: object) -> str:
    return "| " + " | ".join(map(_cell, fields)) + " |"


def _code(text: str) -> str:
    ticks = "`" * (1 + max(map(len, re.findall(r"`+", text)), default=0))
    padding = " " if len(ticks) > 1 else ""
    return f"{ticks}{padding}{text}{padding}{ticks}"


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    return f"{seconds:.1f}s" if seconds >= 1 else f"{seconds * 1000:.0f}ms"


def _milliseconds(value: float | None) -> str:
    return _duration(None if value is None else value / 1000)


def _rss(value: float | None) -> str:
    return "—" if value is None else f"{value:.0f} MB"


def _defect_lines(report: CaseReport, repro: str) -> list[str]:
    lines = [f"- **{report.case_id}** (`{report.target_key}`)"]
    if report.error_summary:
        error, *details = report.error_summary.splitlines()
        lines.append(f"  - **Error:** {_code(error)}")
        lines.extend(f"    - {_code(detail)}" for detail in details)
    issues = [issue for issue in dict.fromkeys(report.issues) if issue != report.error_summary]
    if report.harbor_exception and report.acp.event_count == report.tape.file_count == 0:
        downstream = ("Missing ACP ", "Malformed or empty ACP artifact:", "Missing Tape JSONL")
        issues = [issue for issue in issues if not issue.startswith(downstream)]
        issues.insert(0, "No agent evidence (trial failed before agent start)")
    if issues:
        extra = f"; +{len(issues) - 2} more in summary.json" if len(issues) > 2 else ""
        lines.append(f"  - **Issues:** {'; '.join(_cell(_short_line(issue)) for issue in issues[:2])}{extra}")
    lines.append(f"  - **Reproduce:** {_code(repro)}")
    return lines


def _overview_row(report: CaseReport) -> str:
    latency, tape = report.latency, report.tape
    status = {CaseOutcome.RUNTIME_DEFECT: "defect", CaseOutcome.GRACEFUL_FAIL_OK: "graceful fail"}.get(
        report.status, report.status
    )
    tools = f"{tape.tool_calls} ({tape.failed_tool_results})" if tape.failed_tool_results else tape.tool_calls
    return _row(
        report.case_id,
        status,
        report.reward,
        _duration(latency.wall_s),
        _milliseconds(latency.llm_total_ms if latency.llm_request_count else None),
        _milliseconds(latency.avg_ttfb_ms),
        latency.llm_request_count,
        tools,
        _rss(latency.peak_rss_mb),
    )


_RUNTIME_PACKAGES = frozenset({
    "bub",
    "bub_acp_server",
    "republic",
    "acp",
    "pydantic",
    "pydantic_core",
    "aiohttp",
    "httpx",
    "httpcore",
    "asyncio",
    "anyio",
    "uvloop",
    "litellm",
    "loguru",
})
_FRAME_NOISE = frozenset({"rusage_hook.py", "typing.py", "ast.py", "dataclasses.py"})


def _runtime_source(frame: Hotspot) -> str | None:
    if not frame.file or frame.file.startswith(("<frozen ", "process ")) or frame.name.startswith("process "):
        return None
    parts = frame.file.split("/")
    if parts[-1] in _FRAME_NOISE:
        return None
    for index in range(len(parts) - 2, -1, -1):
        if parts[index] in _RUNTIME_PACKAGES:
            source = "/".join(parts[index:])
            return source if frame.line is None else f"{source}:{frame.line}"
    return None


def _median(values: Iterable[float | None]) -> float | None:
    known = [value for value in values if value is not None]
    return median(known) if known else None


def _profiling_lines(reports: list[CaseReport]) -> list[str]:
    sampled = [report for report in reports if report.cpu_profile.bootstrap_pct is not None]
    profiled = [report for report in reports if report.cpu_profile.bootstrap_pct is not None or report.memory_profiles]
    bootstrap = [share for report in sampled if (share := report.cpu_profile.bootstrap_pct) is not None]
    share = f"{fmean(bootstrap):.1f}% (mean of {len(sampled)} CPU profiles)" if bootstrap else "— (no CPU samples)"
    rss = _median(report.latency.peak_rss_mb for report in profiled)
    cpu = _median(report.latency.utime_s for report in profiled)
    lines = [
        "## Profiling",
        "",
        f"Import/bootstrap sample share: {share} · Median peak RSS: {_rss(rss)} · Median user CPU: {_duration(cpu)}",
    ]
    if not sampled:
        return lines
    # Each sampled case contributes equally, including zero share when a frame was absent.
    self_shares: Counter[tuple[str, str]] = Counter()
    total_shares: Counter[tuple[str, str]] = Counter()
    for report in sampled:
        for frame in report.cpu_profile.frames:
            if source := _runtime_source(frame):
                key = frame.name, source
                self_shares[key] += frame.self_pct
                total_shares[key] += frame.total_pct
    if not total_shares:
        return lines
    top = sorted(total_shares, key=lambda key: (-self_shares[key], -total_shares[key], key))[:8]
    lines.extend([
        "",
        "### Top Bub / runtime frames",
        "",
        "| Frame | Source | Avg self | Avg total |",
        "| --- | --- | ---: | ---: |",
    ])
    for name, source in top:
        key = name, source
        lines.append(
            _row(name, source, f"{self_shares[key] / len(sampled):.1f}%", f"{total_shares[key] / len(sampled):.1f}%")
        )
    return lines


def _chaos_observation(report: CaseReport, seed: int) -> str | None:
    if not report.chaos_faults:
        return None
    names = list(
        dict.fromkeys(
            name.removeprefix("http-")
            for fault in report.chaos_faults
            if isinstance(name := _object(fault).get("fault"), str)
        )
    )
    if len(names) > 1 and "latency-jitter" in names:
        names.remove("latency-jitter")
    faults = " + ".join(names) or f"{len(report.chaos_faults)} fault(s)"
    action = {CaseOutcome.PASSED: "recovered after", CaseOutcome.GRACEFUL_FAIL_OK: "failed gracefully after"}.get(
        report.status, "injected"
    )
    return f"{action} {faults} (seed {seed})"


def _observations(reports: list[CaseReport], seed: int) -> Iterator[str]:
    for report in reports:
        if report.status is CaseOutcome.RUNTIME_DEFECT:
            continue
        signals = []
        if report.status is CaseOutcome.UNSOLVED:
            signals.append(f"unsolved (reward {_cell(report.reward)})")
        if failures := report.tape.failed_tool_results:
            signals.append(f"failed Tape tool results: {failures}")
        if (wall := report.latency.wall_s) is not None and wall >= 120:
            signals.append(f"slow run ({_duration(wall)})")
        if chaos := _chaos_observation(report, seed):
            signals.append(chaos)
        if signals:
            yield f"- {report.case_id}: {'; '.join(map(_cell, signals))}"


def _markdown(
    reports: list[CaseReport], repros: dict[str, str], outcomes: Counter[CaseOutcome], seed: int, model: object
) -> str:
    defects = outcomes[CaseOutcome.RUNTIME_DEFECT]
    verdict = "defects detected" if defects else "clean"
    defect_count = f"{defects} {'defect' if defects == 1 else 'defects'}"
    lines = [
        "# Harbor E2E Report",
        f"**Runtime verdict: {verdict}** — {defect_count} · {outcomes[CaseOutcome.PASSED]} passed"
        f" · {outcomes[CaseOutcome.GRACEFUL_FAIL_OK]} graceful fail · {outcomes[CaseOutcome.UNSOLVED]} unsolved"
        f" · Model: {_code(_cell(model))} · Chaos seed: {seed}",
        "",
        "## Defects",
        "",
    ]
    if defects:
        for report in reports:
            if report.status is CaseOutcome.RUNTIME_DEFECT:
                lines.extend(_defect_lines(report, repros[report.case_id]))
    else:
        lines.append("None.")
    lines.extend([
        "",
        "## Overview",
        "",
        "| Case | Status | Reward | Wall | LLM | Avg TTFB | Reqs | Tools (err) | Peak RSS |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    lines.extend(map(_overview_row, reports))
    lines.extend(["", *_profiling_lines(reports)])
    if observations := list(_observations(reports, seed)):
        lines.extend(["", "## Observations", "", *observations])
    return "\n".join(lines) + "\n"


def render_report(output: Path, reports: list[CaseReport], seed: int, options: dict[str, Any]) -> bool:
    """Render a checkpoint or final report from already collected case evidence."""
    outcomes = Counter(report.status for report in reports)
    defects = [report.case_id for report in reports if report.status is CaseOutcome.RUNTIME_DEFECT]
    repros = {report.case_id: repro_command(report.case_id, seed, options) for report in reports}
    cases = [
        {
            "case_id": r.case_id,
            "target_key": r.target_key,
            "policy": r.policy,
            "status": r.status,
            "reward": r.reward,
            "issues": r.issues,
            "notes": r.notes,
            "repro_cmd": repros[r.case_id],
            "error_summary": r.error_summary,
            "acp": asdict(r.acp),
            "tape": asdict(r.tape),
            "latency": asdict(r.latency),
            "hotspots": {order: [asdict(frame) for frame in frames] for order, frames in r.hotspots.items()},
            "memory_profiles": r.memory_profiles,
            "chaos_fault_count": len(r.chaos_faults),
            "chaos_faults": r.chaos_faults,
            "artifacts": r.artifacts,
            "bootstrap_sample_pct": r.cpu_profile.bootstrap_pct,
        }
        for r in reports
    ]
    write_json(
        output / "summary.json",
        {
            "version": 1,
            "passed": not defects,
            "has_runtime_defects": bool(defects),
            "runtime_defect_cases": defects,
            "counts": {
                "total": len(reports),
                "passed": outcomes[CaseOutcome.PASSED],
                "graceful_fail_ok": outcomes[CaseOutcome.GRACEFUL_FAIL_OK],
                "unsolved": outcomes[CaseOutcome.UNSOLVED],
                "runtime_defects": len(defects),
            },
            "chaos_seed": seed,
            "cases": cases,
        },
    )
    _write_text_atomic(output / "report.md", _markdown(reports, repros, outcomes, seed, options.get("model")))
    return not defects


def write_report(output: Path, cases: list[CaseSpec], seed: int, options: dict[str, Any]) -> bool:
    return render_report(output, [collect_case(output / case.id, case) for case in cases], seed, options)
