"""Aggregate Harbor, ACP, Tape, profiler and proxy evidence without running a trial."""

import json
import math
import shlex
from collections import Counter
from collections.abc import Iterator
from dataclasses import asdict, astuple, dataclass, field
from datetime import datetime
from enum import StrEnum
from itertools import repeat
from pathlib import Path
from statistics import fmean
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import quote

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
        kind = _object(error).get("exception_type") or "unknown"
        target = evidence.agent_exit_issues if kind == _AGENT_EXIT else evidence.issues
        target.append(f"Harbor exception: {kind}")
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


def _hotspots(path: Path) -> dict[str, list[Hotspot]]:
    data = read_json(path)
    frames = [_frame(raw) for raw in _list(_object(data.get("shared")).get("frames"))]
    self_counts: Counter[Frame] = Counter()
    total_counts: Counter[Frame] = Counter()
    denominator = 0.0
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
            for frame in set(stack):  # Recursive frames get charged once per sample.
                if frame is not None:
                    total_counts[frame] += weight
    hotspots = [
        Hotspot(*frame, 100 * self_counts[frame] / denominator, 100 * weight / denominator)
        for frame, weight in total_counts.items()
    ]

    def by_share(frame: Hotspot, share: float) -> tuple[float, str, str, int, bool, bool]:
        return -share, frame.name, frame.file or "", frame.line or 0, frame.file is not None, frame.line is not None

    return {
        "self": sorted(hotspots, key=lambda frame: by_share(frame, frame.self_pct))[:10],
        "total": sorted(hotspots, key=lambda frame: by_share(frame, frame.total_pct))[:10],
    }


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
    hotspots: dict[str, list[Hotspot]]
    memory_profiles: list[str]
    chaos_fault_count: int
    artifacts: dict[str, str]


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


def collect_case(case_dir: Path, case: CaseSpec) -> CaseReport:
    harbor = read_harbor(case_dir / "harbor")
    issues, waivable = harbor.issues, harbor.agent_exit_issues
    notes = [case.notes] if case.notes else []
    acp, tape, rusage = AcpEvidence(), TapeEvidence(), {}
    hotspots: dict[str, list[Hotspot]] = {"self": [], "total": []}
    memory_profiles = []
    ledger = case_dir / "chaos-ledger.json"
    artifacts = {"Chaos ledger": ledger.name} if ledger.is_file() else {}
    if harbor.trial_dir is not None:
        agent = harbor.trial_dir / "agent"
        acp = _acp_evidence(agent, issues, waivable)
        tape = _tape_evidence(agent / "bub-home" / "tapes", issues)
        rusage = read_json(agent / "rusage.json")
        if (profile := agent / "profile.speedscope.json").is_file():
            hotspots = _hotspots(profile)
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
    exit_info = read_json(case_dir / "harbor-exit.json")
    if exit_info.get("returncode"):
        issues.append(f"Harbor exited with status {exit_info['returncode']}")
    if (error := exit_info.get("error")) == "CaseTimeoutError":
        issues.append(f"CaseTimeoutError: Harbor exceeded the {exit_info.get('timeout_sec')}s host deadline")
    elif error:
        issues.append(f"Harbor could not run: {error}")
    return CaseReport(
        case.id,
        f"e2e/{case.id}",
        case.policy,
        _classify(case, harbor.reward, injected, issues),
        harbor.reward,
        issues,
        notes,
        acp,
        tape,
        _latency(rusage, case_dir / "proxy-events.jsonl", harbor.agent_wall_s),
        hotspots,
        memory_profiles,
        len(faults),
        artifacts,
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


def _markdown(reports: list[CaseReport], repros: dict[str, str], passed: bool) -> str:
    verdict = "clean" if passed else "defects detected"
    lines = [f"# Harbor E2E report\n\n**Runtime verdict: {verdict}**\n"]
    lines += ["| Case | Policy | Status | Reward | ACP stop | ACP errors |", "| --- | --- | --- | ---: | --- | ---: |"]
    lines += [_row(r.case_id, r.policy, r.status, r.reward, r.acp.stop_reason, len(r.acp.errors)) for r in reports]
    lines.append("\n## Latency and resource usage\n\nTTFB = time to first response body byte.\n")
    # Column order matches Latency's serialized fields.
    lines.append(
        "| Case | Wall s | LLM total ms | Avg TTFB ms | First TTFB ms | Steady TTFB ms | Chat requests |"
        " Peak RSS MB | User s | System s |"
    )
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    lines += [_row(r.case_id, *astuple(r.latency)) for r in reports]
    for report in reports:
        lines.extend(_case_markdown(report, repros[report.case_id]))
    return "\n".join(lines) + "\n"


def _case_markdown(report: CaseReport, repro: str) -> list[str]:
    lines = [f"\n## {report.case_id}\n\nTarget: `{report.target_key}`\n"]
    lines.extend(f"- {_cell(text)}" for text in report.issues + report.notes)
    lines.extend(f"- ACP diagnostic: {_cell(error)}" for error in report.acp.errors)
    tape = report.tape
    lines.append(f"- Tape steps / tools / errors: {tape.loop_steps} / {tape.tool_calls} / {tape.errors}")
    if tape.failed_tool_results:
        lines.append(f"- Failed Tape tool results: {tape.failed_tool_results}")
    for order, frames in report.hotspots.items():
        if not frames:
            continue
        lines.append(f"\n### Top CPU hotspots by {order} share\n")
        lines += ["| Frame | Source | Self % | Total % |", "| --- | --- | ---: | ---: |"]
        for frame in frames:
            source = f"{frame.file}:{frame.line}" if frame.file and frame.line is not None else frame.file
            lines.append(_row(frame.name, source, frame.self_pct, frame.total_pct))
    links = [*report.artifacts.items(), *(("Memory profile (Memray)", path) for path in report.memory_profiles)]
    if links:
        lines.append("\n### Raw evidence\n")
        lines.extend(f"- [{label}]({quote(f'{report.case_id}/{path}')})" for label, path in links)
    lines.append(f"\n### Reproduce\n\n```sh\n{repro}\n```")
    return lines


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
            "acp": asdict(r.acp),
            "tape": asdict(r.tape),
            "latency": asdict(r.latency),
            "hotspots": {order: [asdict(frame) for frame in frames] for order, frames in r.hotspots.items()},
            "memory_profiles": r.memory_profiles,
            "chaos_fault_count": r.chaos_fault_count,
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
    _write_text_atomic(output / "report.md", _markdown(reports, repros, not defects))
    return not defects


def write_report(output: Path, cases: list[CaseSpec], seed: int, options: dict[str, Any]) -> bool:
    return render_report(output, [collect_case(output / case.id, case) for case in cases], seed, options)
