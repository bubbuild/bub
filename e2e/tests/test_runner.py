# ruff: noqa: S101

import asyncio
import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path

import pytest
from bub_e2e import __main__ as cli
from bub_e2e.config import CaseSpec, SuiteConfig
from bub_e2e.report import read_json
from harbor.models.job.config import JobConfig

_CASE = CaseSpec("case", "hello-world@1.0", "hello-world", "smoke", ("weekly",), "explore")


@pytest.mark.parametrize("working", ["docker", "podman", None])
def test_auto_detects_working_engine_in_priority_order(monkeypatch: pytest.MonkeyPatch, working: str | None) -> None:
    calls = []

    def info(args: list[str], **kwargs: object) -> None:
        calls.append(args)
        assert kwargs["env"] == {"PATH": "test"}
        if args[0] != working:
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(cli.subprocess, "run", info)
    if working is None:
        with pytest.raises(ValueError, match="No working container runtime"):
            cli._resolve_env("auto", {"PATH": "test"})
    else:
        assert cli._resolve_env("auto", {"PATH": "test"}) == working
    assert calls == ([["docker", "info"]] if working == "docker" else [["docker", "info"], ["podman", "info"]])
    calls.clear()
    assert cli._resolve_env("podman", {}) == "podman"
    assert not calls


def test_case_timeout_default_and_validation() -> None:
    assert _CASE.chaos == "none"
    assert _CASE.wall_timeout_sec == 1320
    assert replace(_CASE, agent_timeout_sec=120).wall_timeout_sec == 1140
    assert replace(_CASE, case_timeout_sec=1).wall_timeout_sec == 1
    for field in ("agent_timeout_sec", "verifier_timeout_sec", "setup_timeout_sec", "case_timeout_sec"):
        for bad in (0, -1, True, "300"):
            with pytest.raises(ValueError, match=field):
                replace(_CASE, **{field: bad})


@pytest.mark.parametrize("runtime", ["docker", "podman"])
def test_harbor_027_print_config_preserves_mount_options_time_caps_and_template(tmp_path: Path, runtime: str) -> None:
    case = replace(
        _CASE,
        agent_timeout_sec=420,
        verifier_timeout_sec=360,
        setup_timeout_sec=210,
        override_cpus=2.5,
        override_memory_mb=4096,
    )
    env = os.environ | {cli.PROXY_TOKEN_ENV: "sensitive-test-token"}
    template = "${BUB_E2E_PROXY_TOKEN}"
    job_file = cli._write_harbor_config(tmp_path, case, runtime, cli.REGISTRY_PATH, {"BUB_DEEPSEEK_API_KEY": template})
    assert "sensitive-test-token" not in job_file.read_text()
    expected_kwargs = {"auto_mounting": True} if runtime == "docker" else {}
    environment = read_json(job_file)["environment"]
    if runtime == "docker":
        assert environment["kwargs"] == expected_kwargs
    else:
        assert "kwargs" not in environment
    args = [cli._harbor_executable(), "run", "--config", str(job_file)]
    result = subprocess.run([*args, "--print-config"], env=env, check=True, capture_output=True, text=True)
    assert "sensitive-test-token" not in result.stdout
    config = JobConfig.model_validate_json(result.stdout)
    assert config.job_name == "run"
    assert config.quiet
    assert config.retry.max_retries == 0
    assert config.environment.type == runtime
    assert config.environment.kwargs == expected_kwargs
    assert config.environment.override_cpus == 2.5
    assert config.environment.override_memory_mb == 4096
    assert config.environment.extra_docker_compose == [cli.COMPOSE_PATH]
    assert config.jobs_dir == tmp_path / "harbor"
    assert config.datasets[0].registry_path == cli.REGISTRY_PATH
    assert config.datasets[0].download_dir == tmp_path / "downloads"
    assert config.datasets[0].task_names == [case.task]
    assert config.agents[0].kwargs == {
        "registry_entry_path": str(cli.ACP_DIR / "agent.json"),
        "auth_policy": "disabled",
    }
    assert config.agents[0].max_timeout_sec == case.agent_timeout_sec
    assert config.agents[0].override_setup_timeout_sec == case.setup_timeout_sec
    assert config.agents[0].env["BUB_DEEPSEEK_API_KEY"] == template
    assert config.verifier.max_timeout_sec == case.verifier_timeout_sec


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="SIGTERM handling is POSIX-specific")
async def test_host_timeout_kills_harbor_when_it_ignores_termination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "HARBOR_TERMINATION_GRACE_SEC", 0.1)
    command = [
        sys.executable,
        "-c",
        "import os,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print(os.getpid(), flush=True); time.sleep(60)",
    ]
    await asyncio.wait_for(cli._invoke_harbor(command, dict(os.environ), tmp_path, 1), timeout=4)
    assert read_json(tmp_path / "harbor-exit.json") == {"error": "CaseTimeoutError", "timeout_sec": 1}
    pid = int((tmp_path / "harbor.log").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.asyncio
async def test_three_parallel_slots_serial_isolation_and_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch = [replace(_CASE, id=f"parallel-{i}") for i in range(4)]
    serial = [replace(_CASE, id=f"serial-{i}", serial=True) for i in range(2)]
    cases = [serial[0], *batch, serial[1]]
    args = cli._parser().parse_args(["run", "--concurrency", "3"])
    options = {
        "concurrency": args.concurrency,
        "env": "podman",
        "upstream_base": "http://127.0.0.1:1",
        "model": "deepseek:example",
        "profile": "none",
    }
    active: set[str] = set()
    started: list[str] = []
    seen_tokens: set[str] = set()
    active_ports: set[str] = set()
    full = asyncio.Event()
    release = asyncio.Event()

    async def invoke(args: list[str], env: dict[str, str], case_dir: Path, timeout_sec: int) -> None:
        case_id = case_dir.name
        job = read_json(case_dir / "harbor-job.json")
        address = job["agents"][0]["env"]["BUB_DEEPSEEK_API_BASE"]
        assert address not in active_ports
        active_ports.add(address)
        token = env[cli.PROXY_TOKEN_ENV]
        assert token not in seen_tokens
        seen_tokens.add(token)
        assert args == ["harbor", "run", "--config", str(case_dir / "harbor-job.json")]
        assert job["jobs_dir"] == str(case_dir / "harbor")
        assert job["environment"]["type"] == "podman"
        assert job["agents"][0]["env"]["BUB_DEEPSEEK_API_KEY"] == "${BUB_E2E_PROXY_TOKEN}"
        assert "BUB_E2E_CASE_ID" not in job["agents"][0]["env"]
        assert token not in json.dumps(job)
        assert timeout_sec == 1320
        started.append(case_id)
        if case_id.startswith("serial"):
            assert not active
            checkpoint = read_json(tmp_path / "summary.json")
            assert checkpoint["counts"]["runtime_defects"] == len(started) - 1
        active.add(case_id)
        if len(active) == 3:
            full.set()
        try:
            await release.wait()
            if case_id == batch[0].id:
                raise OSError("simulated runner failure")
        finally:
            active.remove(case_id)
            active_ports.remove(address)

    collected: list[str] = []
    collect_case = cli.collect_case

    def collect(case_dir: Path, case: CaseSpec) -> cli.CaseReport:
        collected.append(case.id)
        return collect_case(case_dir, case)

    monkeypatch.setattr(cli, "collect_case", collect)
    monkeypatch.setattr(cli, "_invoke_harbor", invoke)
    runner = asyncio.create_task(cli._run_suite(tmp_path, cases, 1, options, "key", "harbor", {}))
    try:
        await asyncio.wait_for(full.wait(), timeout=5)
        assert started == [case.id for case in batch[:3]]
    finally:
        release.set()
        await asyncio.wait_for(runner, timeout=5)
    assert started == [case.id for case in (*batch, *serial)]
    assert collected == started
    report = read_json(tmp_path / "summary.json")
    assert report["has_runtime_defects"] is True
    assert report["runtime_defect_cases"] == [case.id for case in cases]
    assert "Runner (OSError)" in json.dumps(report)


@pytest.mark.parametrize(("flags", "exit_code"), [([], 0), (["--strict"], 1)])
def test_run_still_writes_reports_when_all_cases_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str], exit_code: int
) -> None:
    monkeypatch.setattr(cli, "_api_key", lambda: "test-key")
    monkeypatch.setattr(cli, "_harbor_executable", lambda *_: "harbor")
    monkeypatch.setattr(cli, "_build_bundle", lambda output, *_: output / "bundle")
    attempts = []

    async def fail_before_trial(args: list[str], env: dict[str, str], case_dir: Path, timeout_sec: int) -> None:
        attempts.append(case_dir.name)
        cli.write_json(case_dir / "harbor-exit.json", {"returncode": 1})
        (case_dir / "harbor.log").write_text("Original failed launch evidence")

    monkeypatch.setattr(cli, "_invoke_harbor", fail_before_trial)
    cases = ["hello-world-chaos-retry", "hello-world-chaos-sse-drop"]
    assert (
        cli.main(["run", "--env", "docker", "--case", ",".join(cases), "--output-dir", str(tmp_path), *flags])
        == exit_code
    )
    assert sorted(attempts) == sorted(cases)
    for case in cases:
        assert (tmp_path / case / "harbor.log").read_text() == "Original failed launch evidence"
        assert not (tmp_path / case / "attempts").exists()
    summary = read_json(tmp_path / "summary.json")
    assert summary["has_runtime_defects"] is True
    assert summary["runtime_defect_cases"] == cases
    assert "Harbor exited with status 1" in (tmp_path / "report.md").read_text()


def test_concurrency_must_be_positive() -> None:
    with pytest.raises(SystemExit, match="2"):
        cli.main(["run", "--concurrency", "0"])


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("override_cpus", 0),
        ("override_cpus", -1.0),
        ("override_cpus", True),
        ("override_cpus", "2"),
        ("override_cpus", float("nan")),
        ("override_cpus", float("inf")),
        ("override_memory_mb", 0),
        ("override_memory_mb", -1),
        ("override_memory_mb", 2.5),
        ("override_memory_mb", True),
    ],
)
def test_resource_overrides_must_be_positive(field: str, bad: object) -> None:
    with pytest.raises(ValueError, match=field):
        replace(_CASE, **{field: bad})


@pytest.mark.parametrize("policy", ["gate", "probe"])
def test_case_does_not_accept_old_policy_aliases(policy: str) -> None:
    with pytest.raises(ValueError, match="unknown policy"):
        replace(_CASE, policy=policy)


@pytest.mark.asyncio
async def test_every_manifest_case_resolves_to_one_git_commit(tmp_path: Path) -> None:
    for case in SuiteConfig.load().cases:
        job_path = cli._write_harbor_config(tmp_path, case, "docker", cli.REGISTRY_PATH)
        job = JobConfig.model_validate_json(job_path.read_text())
        # Harbor's public resolver uses its local JSON registry client without any downloads.
        tasks = await job.datasets[0].get_task_configs()
        assert len(tasks) == 1, case.id
        assert tasks[0].path.name == case.task, case.id
        assert tasks[0].git_url and re.fullmatch(r"[0-9a-f]{40}", tasks[0].git_commit_id or ""), case.id


def test_report_requires_run_manifest_and_keeps_its_seed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["report", "--output-dir", str(tmp_path)]
    assert cli.main(argv) == 1
    assert "run.json" in capsys.readouterr().err
    assert not (tmp_path / "summary.json").exists()
    cli.write_json(tmp_path / "run.json", {"chaos_seed": 74, "cases": [asdict(_CASE)], "options": {}})
    assert cli.main(argv) == 1  # Evidence is missing, not the manifest.
    assert read_json(tmp_path / "summary.json")["chaos_seed"] == 74


def test_upstream_credentials_are_rejected_before_recording_run(tmp_path: Path) -> None:
    assert cli.main(["run", "--output-dir", str(tmp_path), "--upstream-base", "https://sensitive@example.test"]) == 1
    assert not (tmp_path / "run.json").exists()


def test_host_child_env_excludes_secrets_and_suppresses_podman_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PODMAN_COMPOSE_WARNING_LOGS", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret-value")
    monkeypatch.setenv("OTHER_ENV", "contains-secret-value")
    monkeypatch.setenv(cli.PROXY_TOKEN_ENV, "stale-token")
    env = cli._host_child_env("secret-value")
    assert env["PODMAN_COMPOSE_WARNING_LOGS"] == "false"
    assert not {"DEEPSEEK_API_KEY", "OTHER_ENV", cli.PROXY_TOKEN_ENV}.intersection(env)
