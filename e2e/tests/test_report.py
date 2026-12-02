# ruff: noqa: S101

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from bub_e2e.config import CaseSpec, Policy, SuiteConfig
from bub_e2e.report import CaseOutcome, collect_case, read_harbor, read_json, write_json, write_report

_CASE = CaseSpec("test-case", "hello-world@1.0", "hello-world", "smoke", ("weekly",), "runtime-check")
_SEED = 202649


def _jsonl(path: Path, *entries: dict) -> None:
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))


def _make_trial(
    case_dir: Path, *, reward: float | None = 1.0, exception: str | None = None, job_name: str = "run"
) -> Path:
    job = case_dir / "harbor" / job_name
    trial = job / "hello-world__trial"
    agent = trial / "agent"
    tapes = agent / "bub-home" / "tapes"
    tapes.mkdir(parents=True)
    write_json(job / "result.json", {"n_total_trials": 1, "stats": {"n_completed_trials": 1}})
    write_json(
        trial / "result.json",
        {
            "trial_name": trial.name,
            "exception_info": {"exception_type": exception} if exception else None,
            "verifier_result": {"rewards": {"reward": reward}},
            "agent_execution": {"started_at": "2026-12-01T00:00:00Z", "finished_at": "2026-12-01T00:00:04Z"},
        },
    )
    write_json(agent / "acp-summary.json", {"prompt_response": {"stopReason": "end_turn"}})
    _jsonl(agent / "acp-events.jsonl", {"event_type": "on_connect"}, {"event_type": "session_update"})
    _jsonl(
        tapes / "session.jsonl",
        {"kind": "event", "payload": {"name": "loop.step", "data": {"status": "ok"}}},
        {"kind": "tool_call", "payload": {"calls": [{}, {}]}},
        {"kind": "event", "payload": {"name": "loop.finish", "data": {"status": "ok"}}},
    )
    write_json(case_dir / "harbor-exit.json", {"returncode": 0})
    return agent


@pytest.mark.parametrize(
    ("policy", "reward", "exception", "expected"),
    [
        ("runtime-check", 1.0, None, CaseOutcome.PASSED),
        ("explore", 1.1, None, CaseOutcome.PASSED),
        ("runtime-check", 0.8, None, CaseOutcome.RUNTIME_DEFECT),
        ("explore", 0.0, None, CaseOutcome.UNSOLVED),
        ("explore", 1.0, "AgentTimeoutError", CaseOutcome.RUNTIME_DEFECT),
        ("runtime-check", 0.0, "RuntimeError", CaseOutcome.RUNTIME_DEFECT),
        ("expect-graceful-fail", 0.0, None, CaseOutcome.GRACEFUL_FAIL_OK),
        ("expect-graceful-fail", None, None, CaseOutcome.GRACEFUL_FAIL_OK),
        ("expect-graceful-fail", 1.0, None, CaseOutcome.RUNTIME_DEFECT),
        ("expect-graceful-fail", 0.0, "AgentTimeoutError", CaseOutcome.RUNTIME_DEFECT),
    ],
)
def test_classifies_from_evidence_not_harbor_exit_code(
    tmp_path: Path, policy: Policy, reward: float | None, exception: str | None, expected: CaseOutcome
) -> None:
    _make_trial(tmp_path, reward=reward, exception=exception)
    case = replace(_CASE, policy=policy)
    if policy == "expect-graceful-fail":
        case = replace(case, chaos="sse-drop-seeded")
        write_json(tmp_path / "chaos-ledger.json", {"faults": [{"fault": "sse-drop", "seq": 1}]})
    result = collect_case(tmp_path, case)
    assert result.status is expected
    assert result.acp.event_count == 2
    assert result.acp.turn_count == 1
    assert result.acp.stop_reason == "end_turn"
    assert (result.tape.loop_steps, result.tape.loop_finishes, result.tape.tool_calls) == (1, 1, 2)


def test_requires_trial_result_and_clean_acp_completion_even_for_explore_cases(tmp_path: Path) -> None:
    case = replace(_CASE, policy="explore")
    agent = _make_trial(tmp_path, reward=0.0)
    write_json(agent / "acp-summary.json", {"error": {"type": "ConnectionError"}})
    result = collect_case(tmp_path, case)
    assert result.status is CaseOutcome.RUNTIME_DEFECT
    assert "ACP error: ConnectionError" in result.issues
    (agent.parent / "result.json").unlink()
    result = collect_case(tmp_path, case)
    assert result.status is CaseOutcome.RUNTIME_DEFECT
    assert read_harbor(tmp_path / "harbor").trial_count == 0


def test_expected_failure_requires_real_fault_and_intact_evidence(tmp_path: Path) -> None:
    case = replace(_CASE, policy="expect-graceful-fail", chaos="sse-drop-seeded")
    agent = _make_trial(tmp_path, reward=0.0)
    result = collect_case(tmp_path, case)
    assert result.status is CaseOutcome.RUNTIME_DEFECT
    assert result.issues == ["No fault was injected"]
    write_json(tmp_path / "chaos-ledger.json", {"faults": [{"seq": 1, "fault": "sse-drop"}]})
    (agent / "bub-home" / "tapes" / "session.jsonl").write_text('{"incomplete":')
    result = collect_case(tmp_path, case)
    assert result.status is CaseOutcome.RUNTIME_DEFECT
    assert not result.tape.intact


def test_reads_latency_and_rusage_and_orders_first_request_by_sequence(tmp_path: Path) -> None:
    agent = _make_trial(tmp_path)
    write_json(agent / "rusage.json", {"maxrss_kb": 3072, "utime_s": 0.7, "stime_s": 0.1, "wall_s": 3.5})
    _jsonl(
        tmp_path / "proxy-events.jsonl",
        {"seq": 1, "method": "GET", "path": "/models", "ttfb_ms": 500, "total_ms": 1000},
        {"seq": 3, "method": "POST", "path": "/v1/chat/completions", "ttft_ms": 100, "total_ms": 500},
        {"seq": 2, "method": "POST", "path": "/chat/completions", "ttfb_ms": 50, "total_ms": 450},
        {"seq": 4, "method": "POST", "path": "/chat/completions", "ttfb_ms": None, "total_ms": 50},
    )
    result = collect_case(tmp_path, _CASE)
    latency = result.latency
    assert latency.peak_rss_mb == 3.0
    assert (latency.utime_s, latency.stime_s, latency.wall_s) == (0.7, 0.1, 3.5)
    assert latency.llm_request_count == 3
    assert latency.llm_total_ms == 1000
    assert latency.avg_ttfb_ms == 75
    assert latency.first_ttfb_ms == 50
    assert latency.steady_ttfb_ms == 100


def test_speedscope_hotspots_use_weighted_self_and_inclusive_stacks(tmp_path: Path) -> None:
    agent = _make_trial(tmp_path)
    profile = agent / "profile.speedscope.json"
    write_json(
        profile,
        {
            "shared": {
                "frames": [{"name": "run", "file": "runner.py", "line": 20}, {"name": "tool"}, {"name": "poll"}]
            },
            "profiles": [
                {"type": "sampled", "samples": [[0, 1, 1], [0], [0, 2], [0, 99]], "weights": [3, 1, 2, 90]},
                {"type": "sampled", "samples": [[0, 1], [0, 2]], "weights": [1, 3]},
            ],
        },
    )
    hotspots = collect_case(tmp_path, _CASE).hotspots
    assert [(f.name, f.self_pct, f.total_pct) for f in hotspots["self"]] == [
        ("poll", 50.0, 50.0),
        ("tool", 40.0, 40.0),
        ("run", 10.0, 100.0),
    ]
    assert hotspots["total"][0] == hotspots["self"][2]
    write_json(profile, {"profiles": [{"unit": []}, {}]})
    assert collect_case(tmp_path, _CASE).hotspots == {"self": [], "total": []}
    profile.unlink()
    assert collect_case(tmp_path, _CASE).hotspots == {"self": [], "total": []}


def test_summary_has_stable_target_and_repro_command_and_runtime_verdict(tmp_path: Path) -> None:
    _make_trial(tmp_path / _CASE.id, reward=0.0)
    explore = replace(_CASE, id="explore", policy="explore")
    _make_trial(tmp_path / explore.id, reward=0.0)
    options = {"model": "deepseek:example", "profile": "none"}
    assert not write_report(tmp_path, [_CASE, explore], _SEED, options)
    summary = read_json(tmp_path / "summary.json")
    first = summary["cases"][0]
    assert not summary["passed"]
    assert summary["has_runtime_defects"] is True
    assert summary["runtime_defect_cases"] == [_CASE.id]
    assert summary["counts"] == {"total": 2, "passed": 0, "graceful_fail_ok": 0, "unsolved": 1, "runtime_defects": 1}
    assert first["status"] == CaseOutcome.RUNTIME_DEFECT
    assert first["target_key"] == "e2e/test-case"
    assert summary["chaos_seed"] == _SEED
    assert set(first) >= {
        "case_id",
        "target_key",
        "policy",
        "status",
        "reward",
        "issues",
        "notes",
        "repro_cmd",
        "acp",
        "tape",
        "latency",
        "hotspots",
        "memory_profiles",
        "chaos_fault_count",
    }
    assert "issues" not in first["acp"] and "issues" not in first["tape"]
    assert first["repro_cmd"] == (
        "uv run --project e2e bub-e2e run --case test-case --chaos-seed 202649 --model deepseek:example --profile none"
    )
    markdown = (tmp_path / "report.md").read_text()
    assert "| test-case | defect |" in markdown
    assert first["error_summary"] == "Runtime check failed (verifier reward: 0)"
    assert first["repro_cmd"] in markdown
    assert write_report(tmp_path, [explore], _SEED, options)
    clean = read_json(tmp_path / "summary.json")
    assert clean["has_runtime_defects"] is False
    assert clean["runtime_defect_cases"] == []
    assert clean["cases"][0]["status"] == CaseOutcome.UNSOLVED
    assert clean["cases"][0]["error_summary"] is None
    assert "## Defects\n\nNone." in (tmp_path / "report.md").read_text()


def test_single_trial_ignores_nested_results_and_reads_legacy_job_dir(tmp_path: Path) -> None:
    agent = _make_trial(tmp_path, job_name="2026-12-01__00-00-00")
    nested = agent / "artifacts"
    nested.mkdir()
    write_json(nested / "result.json", {"trial_name": "fake", "exception_info": {"exception_type": "RuntimeError"}})
    assert collect_case(tmp_path, _CASE).status is CaseOutcome.PASSED
    sibling = agent.parent.parent / "extra-trial"
    sibling.mkdir()
    write_json(sibling / "result.json", {"trial_name": sibling.name})
    report = collect_case(tmp_path, _CASE)
    assert report.status is CaseOutcome.RUNTIME_DEFECT
    assert "Expected 1 Harbor trial result, found 2" in report.issues


@pytest.mark.parametrize("reward", [None, 0.0, 1.0])
def test_classifies_sse_drop_with_recorded_acp_request_error(tmp_path: Path, reward: float | None) -> None:
    case = replace(_CASE, policy="expect-graceful-fail", chaos="sse-drop-seeded")
    agent = _make_trial(tmp_path, reward=reward)
    write_json(agent / "acp-summary.json", {"error": {"type": "RequestError", "message": "Internal error"}})
    _jsonl(
        agent / "acp-events.jsonl",
        {"event_type": "on_connect", "payload": {"connection": "ClientSideConnection"}},
        {"event_type": "session_update", "payload": {"update": {"sessionUpdate": "agent_message_chunk"}}},
    )
    _jsonl(
        agent / "bub-home" / "tapes" / "session.jsonl",
        {
            "kind": "event",
            "payload": {"name": "loop.finish", "data": {"status": "error", "error": "Provider connection failed"}},
        },
    )
    write_json(tmp_path / "chaos-ledger.json", {"faults": [{"seq": 1, "fault": "sse-drop", "events_sent": 2}]})

    result = collect_case(tmp_path, case)
    expected = CaseOutcome.RUNTIME_DEFECT if reward == 1.0 else CaseOutcome.GRACEFUL_FAIL_OK
    assert result.status is expected
    assert result.reward == reward
    assert result.acp.intact and result.tape.intact
    assert result.tape.errors == 1
    assert result.acp.errors == ["RequestError: Internal error"]
    assert result.acp.stop_reason is None
    assert "Missing ACP prompt completion" in result.notes
    assert ("Verifier did not grade the trial" if reward is None else f"Verifier reward: {reward:g}") in result.notes
    for policy in ("runtime-check", "explore"):
        result = collect_case(tmp_path, replace(case, policy=policy))
        assert result.status is CaseOutcome.RUNTIME_DEFECT
        assert "ACP error: RequestError" in result.issues

    trial_result = agent.parent / "result.json"
    record = read_json(trial_result)
    for exception in ("AgentTimeoutError", "EnvironmentStartError"):
        write_json(trial_result, record | {"exception_info": {"exception_type": exception}})
        assert collect_case(tmp_path, case).status is CaseOutcome.RUNTIME_DEFECT
    trial_result.unlink()
    assert collect_case(tmp_path, case).status is CaseOutcome.RUNTIME_DEFECT


@pytest.mark.parametrize(
    ("artifact", "replacement", "issue"),
    [
        ("acp-events.jsonl", None, "Missing ACP artifact"),
        ("acp-events.jsonl", "{", "Malformed or empty ACP artifact"),
        ("acp-events.jsonl", "{}\n", "Malformed or empty ACP artifact"),
        ("acp-summary.json", "[]", "Malformed or empty ACP artifact"),
        ("bub-home/tapes/session.jsonl", None, "Missing Tape JSONL"),
        ("bub-home/tapes/session.jsonl", "{", "Malformed or empty Tape JSONL"),
        ("bub-home/tapes/session.jsonl", '{"kind":"message","payload":{}}\n', "Tape JSONL has no loop.finish"),
    ],
)
def test_explore_requires_intact_acp_and_tape_evidence(
    tmp_path: Path, artifact: str, replacement: str | None, issue: str
) -> None:
    agent = _make_trial(tmp_path, reward=0.0)
    path = agent / artifact
    if replacement is None:
        path.unlink()
    else:
        path.write_text(replacement)
    report = collect_case(tmp_path, replace(_CASE, policy="explore"))
    assert report.status is CaseOutcome.RUNTIME_DEFECT
    assert any(message.startswith(issue) for message in report.issues)


def test_report_surfaces_memray_and_agent_diagnostics(tmp_path: Path) -> None:
    case_dir = tmp_path / _CASE.id
    agent = _make_trial(case_dir)
    memray = agent / "memray.bin"
    memray.write_bytes(b"profile")
    _jsonl(
        agent / "acp-events.jsonl",
        {"event_type": "on_connect"},
        {
            "event_type": "terminal_output_error",
            "payload": {"terminal_id": "term-1", "error": {"type": "OSError", "message": "unable to read"}},
        },
    )
    tape = agent / "bub-home" / "tapes" / "session.jsonl"
    with tape.open("a") as stream:
        result = {"kind": "tool_result", "payload": {"results": ["success", {"kind": "tool", "message": "failed"}]}}
        stream.write(json.dumps(result) + "\n")
    assert write_report(tmp_path, [_CASE], _SEED, {"profile": "memray"})
    report = read_json(tmp_path / "summary.json")["cases"][0]
    assert report["memory_profiles"] == [str(memray.relative_to(case_dir))]
    assert report["acp"]["errors"] == ["terminal_output_error (terminal term-1): OSError: unable to read"]
    assert report["tape"]["errors"] == report["tape"]["failed_tool_results"] == 1
    markdown = (tmp_path / "report.md").read_text()
    assert "memray.bin" not in markdown
    assert "## Observations\n\n- test-case: failed Tape tool results: 1" in markdown
    assert "## Profiling\n\nImport/bootstrap sample share: — (no CPU samples)" in markdown


def test_equal_weight_hotspots_are_ordered_by_name_file_and_line_across_hash_seeds(tmp_path: Path) -> None:
    profile = _make_trial(tmp_path) / "profile.speedscope.json"
    write_json(
        profile,
        {
            "shared": {
                "frames": [
                    {"name": "repeat", "file": "z.py", "line": 1},
                    {"name": "repeat", "file": "a.py", "line": 8},
                    {"name": "repeat", "file": "a.py", "line": 3},
                    {"name": "alpha"},
                    {"name": "repeat"},
                    {"name": "repeat", "file": "a.py"},
                ]
            },
            "profiles": [{"type": "sampled", "samples": [[0, 1, 2, 3, 4, 5]]}],
        },
    )
    code = """import json, sys
from bub_e2e.config import CaseSpec
from bub_e2e.report import collect_case
from pathlib import Path
case = CaseSpec("test-case", "hello-world@1.0", "hello-world", "smoke", ("weekly",), "runtime-check")
print(json.dumps([(f.name, f.file, f.line) for f in collect_case(Path(sys.argv[1]), case).hotspots["total"]]))
"""
    expected = [
        ["alpha", None, None],
        ["repeat", None, None],
        ["repeat", "a.py", None],
        ["repeat", "a.py", 3],
        ["repeat", "a.py", 8],
        ["repeat", "z.py", 1],
    ]
    for seed in ("1", "11", "123"):
        result = subprocess.run(
            [sys.executable, "-c", code, str(tmp_path)],
            check=True,
            capture_output=True,
            env=os.environ | {"PYTHONHASHSEED": seed},
        )
        assert json.loads(result.stdout) == expected


@pytest.mark.parametrize(
    ("fault", "reward", "expected"),
    [
        ("http-429", 1.0, CaseOutcome.PASSED),
        ("http-429", 0.0, CaseOutcome.RUNTIME_DEFECT),
        ("sse-drop", 1.0, CaseOutcome.RUNTIME_DEFECT),
        (None, 1.0, CaseOutcome.RUNTIME_DEFECT),
    ],
)
def test_retry_smoke_needs_fault_injection_and_workspace_success(
    tmp_path: Path, fault: str | None, reward: float, expected: CaseOutcome
) -> None:
    _make_trial(tmp_path, reward=reward)
    if fault:
        write_json(tmp_path / "chaos-ledger.json", {"faults": [{"fault": fault}]})
    result = collect_case(tmp_path, replace(_CASE, chaos="retry-seeded"))
    assert result.status is expected


def test_injected_sse_drop_does_not_mask_rpc_protocol_errors(tmp_path: Path) -> None:
    case = replace(_CASE, policy="expect-graceful-fail", chaos="sse-drop-seeded")
    agent = _make_trial(tmp_path, reward=0.0)
    write_json(agent / "acp-summary.json", {"error": {"type": "RequestError", "message": "Invalid request"}})
    write_json(tmp_path / "chaos-ledger.json", {"faults": [{"fault": "sse-drop"}]})
    assert collect_case(tmp_path, case).status is CaseOutcome.RUNTIME_DEFECT


def test_unsolved_explore_case_with_failed_tape_loop_is_a_runtime_defect(tmp_path: Path) -> None:
    case = replace(_CASE, policy="explore")
    agent = _make_trial(tmp_path, reward=0.0)
    _jsonl(
        agent / "bub-home" / "tapes" / "session.jsonl",
        {"kind": "event", "payload": {"name": "loop.finish", "data": {"status": "error", "error": "crash"}}},
    )
    result = collect_case(tmp_path, case)
    assert result.status is CaseOutcome.RUNTIME_DEFECT
    assert "Tape recorded 1 failed loop(s)" in result.issues


def test_real_harbor_nonzero_agent_exit_is_graceful_fail_only_for_expected_chaos(tmp_path: Path) -> None:
    agent = _make_trial(tmp_path, reward=0.0, exception="NonZeroAgentExitCodeError")
    write_json(
        tmp_path / "harbor" / "run" / "result.json",
        {
            "n_total_trials": 1,
            "finished_at": "2026-12-02T09:08:16Z",
            "stats": {
                "n_completed_trials": 1,
                "n_errored_trials": 1,
                "evals": {
                    "bub-local__hello-world": {
                        "n_trials": 1,
                        "n_errors": 1,
                        "exception_stats": {"NonZeroAgentExitCodeError": ["trial-1"]},
                    }
                },
            },
        },
    )
    write_json(agent / "acp-summary.json", {"error": {"type": "RequestError", "message": "Internal error"}})
    _jsonl(
        agent / "bub-home" / "tapes" / "session.jsonl",
        {"kind": "event", "payload": {"name": "loop.finish", "data": {"status": "error", "error": "drop"}}},
    )
    write_json(tmp_path / "chaos-ledger.json", {"faults": [{"fault": "sse-drop"}]})

    graceful = collect_case(tmp_path, replace(_CASE, policy="expect-graceful-fail", chaos="sse-drop-seeded"))
    assert graceful.status is CaseOutcome.GRACEFUL_FAIL_OK
    assert graceful.issues == []
    assert any("NonZeroAgentExitCodeError" in note for note in graceful.notes)

    explore = collect_case(tmp_path, replace(_CASE, policy="explore", chaos="none"))
    assert explore.status is CaseOutcome.RUNTIME_DEFECT
    assert any("NonZeroAgentExitCodeError" in issue for issue in explore.issues)


@pytest.mark.parametrize("source", ["exception.txt", "harbor.log"])
def test_defect_excerpt_prefers_root_error_and_collapses_missing_agent_evidence(tmp_path: Path, source: str) -> None:
    case_dir = tmp_path / _CASE.id
    agent = _make_trial(case_dir, reward=None, exception="RuntimeError")
    (agent / "acp-summary.json").unlink()
    (agent / "acp-events.jsonl").unlink()
    (agent / "bub-home" / "tapes" / "session.jsonl").unlink()
    compose_error = 'Error response from daemon: invalid mount config for type "bind"'
    trace = (
        "Traceback (most recent call last):\n"
        '  File "/opt/harbor/docker.py", line 809, in _run_docker_compose\n'
        "    raise RuntimeError(\n"
        "RuntimeError: Docker compose command failed. Command: docker compose up. Stderr: \n"
        f"{compose_error}\n"
        "Results written to /opt/harbor/result.json\n"
    )
    expected = compose_error if source == "exception.txt" else "RuntimeError: Docker is not available"
    (case_dir / "harbor.log").write_text("\x1b[31mRuntimeError: Docker is not available\x1b[0m\n")
    if source == "exception.txt":
        (agent.parent / source).write_text(trace)

    assert not write_report(tmp_path, [_CASE], _SEED, {})

    case = read_json(tmp_path / "summary.json")["cases"][0]
    assert case["error_summary"] == expected
    assert "Missing Tape JSONL" in case["issues"]
    assert "Missing ACP artifact: acp-summary.json" in case["issues"]
    markdown = (tmp_path / "report.md").read_text()
    assert f"**Error:** `{expected}`" in markdown
    assert markdown.count("No agent evidence (trial failed before agent start)") == 1
    assert "**Reproduce:**" in markdown
    for noise in ("Missing ACP", "Missing Tape", "Traceback", "/opt/harbor/docker.py", "Results written"):
        assert noise not in markdown
    assert "## Observations" not in markdown


def test_defect_recovers_bounded_excerpt_before_harbor_writes_trial_result(tmp_path: Path) -> None:
    case_dir = tmp_path / _CASE.id
    trial = case_dir / "harbor" / "run" / "incomplete__trial"
    trial.mkdir(parents=True)
    (trial / "exception.txt").write_text(
        "Traceback (most recent call last):\n"
        "RuntimeError: Docker compose command failed. Stderr:\n"
        "Error response from daemon: invalid mount config\n"
        "invalid spec: missing verifier host path\n"
        f"invalid spec: {'x' * 1000}\n"
        "invalid spec: extra detail\n"
    )

    assert not write_report(tmp_path, [_CASE], _SEED, {})

    case = read_json(tmp_path / "summary.json")["cases"][0]
    lines = case["error_summary"].splitlines()
    assert lines[:2] == ["Error response from daemon: invalid mount config", "invalid spec: missing verifier host path"]
    assert len(lines) == 3
    assert len(lines[2]) == 240 and lines[2].endswith("…")


def test_defect_keeps_missing_evidence_diagnostics_if_the_agent_started(tmp_path: Path) -> None:
    agent = _make_trial(tmp_path / _CASE.id, reward=None, exception="AgentTimeoutError")
    (agent / "bub-home" / "tapes" / "session.jsonl").unlink()
    assert not write_report(tmp_path, [_CASE], _SEED, {})
    markdown = (tmp_path / "report.md").read_text()
    assert "Missing Tape JSONL" in markdown
    assert "trial failed before agent start" not in markdown


_NOISE_FRAMES = [
    ("_find_and_load", "<frozen importlib._bootstrap>"),
    ("process 813", None),
    ("main", "/opt/e2e/rusage_hook.py"),
    ("_type_check", "/opt/stdlib/typing.py"),
    ("parse", "/opt/stdlib/ast.py"),
    ("_init_fn", "/opt/stdlib/dataclasses.py"),
    ("join", "<frozen posixpath>"),
    ("exists", "<frozen genericpath>"),
    ("register", "<frozen abc>"),
]
_RUNTIME_FRAMES = [
    ("run_turn", "bub/core/agent.py"),
    ("stream_reply", "bub_acp_server/connection.py"),
    ("chat", "republic/clients.py"),
    ("model_validate", "pydantic/main.py"),
    ("request", "httpx/_client.py"),
    ("_run_once", "asyncio/base_events.py"),
    ("read", "aiohttp/streams.py"),
    ("receive", "anyio/streams/memory.py"),
    ("_log", "loguru/_logger.py"),
]


def _make_sample_profile(agent: Path, index: int) -> None:
    prefix = f"/opt/venv-{index}/lib/python3.12/site-packages/"
    frames = [*_NOISE_FRAMES, *((name, prefix + path) for name, path in _RUNTIME_FRAMES)]
    first_runtime = len(_NOISE_FRAMES)
    write_json(
        agent / "profile.speedscope.json",
        {
            "shared": {
                "frames": [{"name": name, "file": source, "line": 123} for name, source in frames],
            },
            "profiles": [
                {
                    "type": "sampled",
                    "samples": [
                        [1, 2, 0, *range(3, first_runtime)],
                        *[[1, 2, n] for n in range(first_runtime, len(frames))],
                    ],
                    "weights": [50, 10 + index, 9, 8, 7, 6, 5, 4, 3, 1],
                },
            ],
        },
    )


def _render_sample(output: Path) -> None:
    config = SuiteConfig.load()
    cases = [case for case in config.cases if "weekly" in case.suites]
    for index, case in enumerate(cases):
        case_dir = output / case.id
        if case.id == "kumo-controlenv":
            trial = case_dir / "harbor" / "run" / "controlenv__trial"
            trial.mkdir(parents=True)
            write_json(trial.parent / "result.json", {"n_total_trials": 1, "stats": {"n_completed_trials": 1}})
            write_json(
                trial / "result.json", {"trial_name": trial.name, "exception_info": {"exception_type": "RuntimeError"}}
            )
            (trial / "exception.txt").write_text(
                "Traceback (most recent call last):\n"
                '  File "/opt/harbor/docker.py", line 809, in _run_docker_compose\n'
                "RuntimeError: Docker compose command failed. Stderr: invalid spec: :/logs/verifier: empty section between colons\n"
            )
            continue
        reward = 0.0 if case.id in {"labbench-figqa", "satbench-0"} else 1.0
        agent = _make_trial(case_dir, reward=None if case.policy == "expect-graceful-fail" else reward)
        _make_sample_profile(agent, index)
        wall = 124.5 if case.id == "spreadsheet-formula" else 10.3 + index * 2
        write_json(
            agent / "rusage.json", {"maxrss_kb": (158 + index) * 1024, "utime_s": 1.2 + index / 10, "wall_s": wall}
        )
        _jsonl(
            case_dir / "proxy-events.jsonl",
            {
                "seq": 1,
                "method": "POST",
                "path": "/v1/chat/completions",
                "ttfb_ms": 505,
                "total_ms": 2400 + index * 1000,
            },
        )
        if case.id == "binary-audit-r2":
            tape = agent / "bub-home" / "tapes" / "session.jsonl"
            _jsonl(
                tape,
                {"kind": "tool_call", "payload": {"calls": [{}] * 17}},
                {"kind": "tool_result", "payload": {"results": [{"kind": "tool", "message": "failed"}] * 3}},
                {"kind": "event", "payload": {"name": "loop.finish", "data": {"status": "ok"}}},
            )
        if case.chaos != "none":
            retry_faults = [{"fault": "http-429"}, {"fault": "http-503"}, {"fault": "latency-jitter"}]
            faults = retry_faults if case.chaos == "retry-seeded" else [{"fault": "sse-drop"}]
            write_json(case_dir / "chaos-ledger.json", {"faults": faults})
    assert not write_report(output, cases, _SEED, {"model": config.default_model, "profile": "py-spy", "env": "docker"})


def test_weekly_report_is_compact_and_keeps_per_case_evidence_in_json(tmp_path: Path) -> None:
    _render_sample(tmp_path)
    markdown = (tmp_path / "report.md").read_text()
    lines = markdown.splitlines()
    assert 45 <= len(lines) <= 75
    assert lines[:2] == [
        "# Harbor E2E Report",
        "**Runtime verdict: defects detected** — 1 defect · 6 passed · 1 graceful fail · 2 unsolved"
        " · Model: `deepseek:deepseek-flash` · Chaos seed: 202649",
    ]
    assert [line for line in lines if line.startswith("## ")] == [
        "## Defects",
        "## Overview",
        "## Profiling",
        "## Observations",
    ]
    defects, overview = markdown.split("## Overview", maxsplit=1)
    assert "kumo-controlenv** (`e2e/kumo-controlenv`)" in defects
    overview, profiling = overview.split("## Profiling", maxsplit=1)
    assert overview.count("\n|") == 12  # One header and separator, one row per case.
    assert "| Case | Status | Reward | Wall | LLM | Avg TTFB | Reqs | Tools (err) | Peak RSS |" in overview
    assert "10.3s | 2.4s | 505ms | 1 | 2 | 158 MB" in overview
    assert "| 17 (3) |" in overview
    profiling, observations = profiling.split("## Observations", maxsplit=1)
    assert profiling.count("\n|") == 10  # The aggregated table is capped at eight frames.
    assert "(mean of 9 CPU profiles) · Median peak RSS: 162 MB · Median user CPU: 1.6s" in profiling
    assert "| run_turn | bub/core/agent.py:123 | 13.0% | 13.0% |" in profiling
    assert "| stream_reply | bub_acp_server/connection.py:123 |" in profiling
    assert "/opt/" not in profiling
    assert "site-packages" not in profiling
    for name, _ in _NOISE_FRAMES:
        assert f"| {name} |" not in profiling
    assert "[CPU profile" not in markdown
    assert "- hello-world-chaos-retry: recovered after 429 + 503 (seed 202649)" in observations
    assert "- hello-world-chaos-sse-drop: failed gracefully after sse-drop (seed 202649)" in observations
    assert "- labbench-figqa: unsolved (reward 0.00)" in observations
    assert "- spreadsheet-formula: slow run (124.5s)" in observations
    assert "- binary-audit-r2: failed Tape tool results: 3" in observations
    assert "kumo-controlenv" not in observations
    retry = read_json(tmp_path / "summary.json")["cases"][0]
    assert retry["chaos_fault_count"] == 3
    assert retry["chaos_faults"][1] == {"fault": "http-503"}
    assert retry["bootstrap_sample_pct"] == 100 * 50 / 103
    assert any(frame["file"] == "<frozen importlib._bootstrap>" for frame in retry["hotspots"]["total"])
    assert retry["artifacts"]["CPU profile (Speedscope)"].endswith("profile.speedscope.json")
