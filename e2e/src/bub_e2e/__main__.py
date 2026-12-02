"""Build the ACP bundle, drive Harbor, or re-aggregate existing evidence."""

import argparse
import asyncio
import os
import shlex
import shutil
import signal
import subprocess
import sys
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from packaging.version import Version

from .config import E2E_DIR, CaseSpec, SuiteConfig, default_chaos_seed, select_cases
from .proxy import DEFAULT_UPSTREAM, Proxy, validate_upstream_base
from .report import (
    CaseOutcome,
    CaseReport,
    collect_case,
    read_harbor,
    read_json,
    render_report,
    write_json,
    write_report,
)

REPO_DIR = E2E_DIR.parent
REGISTRY_PATH = E2E_DIR / "registry.pinned.json"
ACP_DIR = E2E_DIR / "acp"
COMPOSE_PATH = E2E_DIR / "docker" / "compose.yaml"
PROXY_TOKEN_ENV = "BUB_E2E_PROXY_TOKEN"  # noqa: S105 - environment variable name
CONTAINER_ENVS = ("docker", "podman")
DEFAULT_CONCURRENCY = 4
HARBOR_TERMINATION_GRACE_SEC = 10
ORACLE = CaseSpec(
    "oracle", "hello-world@1.0", "hello-world", "smoke", ("smoke",), "runtime-check", agent_timeout_sec=120
)
SECRET_ENV_NAMES = {"DEEPSEEK_API_KEY", "BUB_DEEPSEEK_API_KEY", PROXY_TOKEN_ENV}


def _api_key() -> str:
    key = os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("BUB_DEEPSEEK_API_KEY")
    if not key:
        raise ValueError("Set DEEPSEEK_API_KEY in the host environment before running the suite")
    return key


def _host_child_env(real_api_key: str = "") -> dict[str, str]:
    # The real key stays with the proxy process, including when Harbor spawns Docker.
    # Suppress Podman's external compose banner, which Harbor merges into ACP platform probes.
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in SECRET_ENV_NAMES and (not real_api_key or real_api_key not in value)
    }
    env.setdefault("PODMAN_COMPOSE_WARNING_LOGS", "false")
    return env


def _harbor_executable() -> str:
    candidate = Path(sys.executable).with_name("harbor")
    if not candidate.is_file():
        raise ValueError("Harbor not found. Run using `uv run --project e2e bub-e2e`.")
    return str(candidate)


def _output_dir(path: Path | None, kind: str) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    output = (path or REPO_DIR / ".bub-e2e" / f"{kind}-{stamp}").resolve()
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError(f"Output directory is not empty: {output}. Choose a new directory to avoid mixing evidence.")
    return output


def _wheel(directory: Path, distribution: str) -> Path | None:
    candidates = sorted(directory.glob(f"{distribution}-*.whl"))
    if len(candidates) > 1:
        raise ValueError(f"Expected at most one {distribution} wheel in {directory}")
    return candidates[0] if candidates else None


def _build_command(args: list[str], cwd: Path, env: dict[str, str]) -> None:
    subprocess.run(args, cwd=cwd, env=env, check=True)


def _build_acp(wheels: Path, config: SuiteConfig, env: dict[str, str]) -> None:
    with TemporaryDirectory(dir=wheels.parent, prefix=".acp-checkout-") as checkout:
        root = Path(checkout)
        _build_command(["git", "init", "--quiet"], root, env)
        _build_command(
            ["git", "fetch", "--quiet", "--depth", "1", "--", config.bub_acp_server_repo, config.bub_acp_server_rev],
            root,
            env,
        )
        _build_command(["git", "checkout", "--quiet", "--detach", "FETCH_HEAD"], root, env)
        _build_command(["uv", "build", "--wheel", "--out-dir", str(wheels)], root / config.bub_acp_server_subdir, env)


def _build_bundle(output: Path, config: SuiteConfig, env: dict[str, str]) -> Path:
    bundle = output / "bundle"
    wheels = bundle / "wheels"
    wheels.mkdir(parents=True)
    # Build in the real worktree, not a source copy: Hatch-VCS needs Git history.
    _build_command(["uv", "build", "--wheel", "--out-dir", str(wheels)], REPO_DIR, env)
    bub_wheel = _wheel(wheels, "bub")
    if bub_wheel is None or Version(bub_wheel.name.split("-")[1]) < Version("0.6.0"):
        raise ValueError("Expected Bub wheel >= 0.6.0. Check that Git history and tags are available.")
    _build_acp(wheels, config, env)
    if _wheel(wheels, "bub_acp_server") is None:
        raise ValueError("ACP build did not produce a bub_acp_server wheel")
    for name in ("acp-start.sh", "rusage_hook.py", "runner-constraints.txt"):
        shutil.copy2(ACP_DIR / name, bundle)
    return bundle


def _resolve_env(requested: str, env: dict[str, str]) -> str:
    if requested != "auto":
        return requested
    for runtime in CONTAINER_ENVS:
        try:
            subprocess.run(
                [runtime, "info"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=10
            )
        except (OSError, subprocess.SubprocessError):
            continue
        return runtime
    raise ValueError("No working container runtime found: both `docker info` and `podman info` failed")


def _write_harbor_config(
    case_dir: Path, case: CaseSpec, runtime: str, registry: Path, agent_env: dict[str, str] | None = None
) -> Path:
    name, _, version = case.dataset.partition("@")
    dataset = {
        "name": name,
        "task_names": [case.task],
        "registry_path": str(registry),
        # The two chaos cases download the same task. Do not race on Harbor's global cache.
        "download_dir": str(case_dir / "downloads"),
    }
    if version:
        dataset["version"] = version
    agent: dict[str, Any] = {
        "name": "oracle" if agent_env is None else "acp",
        "max_timeout_sec": case.agent_timeout_sec,
        "override_setup_timeout_sec": case.setup_timeout_sec,
    }
    environment: dict[str, Any] = {"type": runtime}
    if runtime == "docker":
        # Harbor 0.27 only exports legacy log mount variables with automounts.
        # Leave Podman Compose alone: it rejects duplicate log mount targets.
        environment["kwargs"] = {"auto_mounting": True}
    for name in ("override_cpus", "override_memory_mb"):
        if (value := getattr(case, name)) is not None:
            environment[name] = value
    if agent_env is not None:
        agent |= {
            "kwargs": {"registry_entry_path": str(ACP_DIR / "agent.json"), "auth_policy": "disabled"},
            "env": agent_env,
        }
        environment["extra_docker_compose"] = [str(COMPOSE_PATH)]
    path = case_dir / "harbor-job.json"
    write_json(
        path,
        {
            "job_name": "run",
            "quiet": True,
            "retry": {"max_retries": 0},
            "datasets": [dataset],
            "jobs_dir": str(case_dir / "harbor"),
            "n_concurrent_trials": 1,
            "environment": environment,
            "agents": [agent],
            "verifier": {"max_timeout_sec": case.verifier_timeout_sec},
        },
    )
    return path


async def _stop_harbor(process: asyncio.subprocess.Process) -> None:
    # Let Harbor unwind the trial and remove its containers before killing stuck children.
    with suppress(ProcessLookupError):
        process.terminate()
    with suppress(TimeoutError):
        await asyncio.wait_for(process.wait(), timeout=HARBOR_TERMINATION_GRACE_SEC)
    with suppress(ProcessLookupError):
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        elif process.returncode is None:
            process.kill()
    await process.wait()


async def _invoke_harbor(args: list[str], env: dict[str, str], case_dir: Path, timeout_sec: int) -> None:
    """Capture the host log and bound the entire Harbor invocation, including container startup."""
    exit_path = case_dir / "harbor-exit.json"
    with (case_dir / "harbor.log").open("wb") as log:
        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                cwd=REPO_DIR,
                env=env,
                stdout=log,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=os.name == "posix",
            )
        except OSError as exc:
            write_json(exit_path, {"error": type(exc).__name__})
            return
        try:
            code = await asyncio.wait_for(process.wait(), timeout=timeout_sec)
        except TimeoutError:
            write_json(exit_path, {"error": "CaseTimeoutError", "timeout_sec": timeout_sec})
            await _stop_harbor(process)
        except asyncio.CancelledError:
            await _stop_harbor(process)
            raise
        else:
            write_json(exit_path, {"returncode": code})


async def _run_case(
    case_dir: Path,
    case: CaseSpec,
    seed: int,
    options: dict[str, Any],
    real_api_key: str,
    executable: str,
    env: dict[str, str],
) -> None:
    proxy = Proxy(
        case_dir,
        case_id=case.id,
        real_api_key=real_api_key,
        chaos_seed=seed,
        mode=case.chaos,
        upstream_base=options["upstream_base"],
    )
    async with proxy:
        agent_env = {
            "UV_CONSTRAINT": "/opt/bub-e2e/runner-constraints.txt",
            "BUB_HOME": "/logs/agent/bub-home",
            "BUB_MODEL": options["model"],
            "BUB_DEEPSEEK_API_BASE": f"http://host.docker.internal:{proxy.port}",
            # Harbor 0.27.0 resolves agent env at runtime and persists the template.
            "BUB_DEEPSEEK_API_KEY": f"${{{PROXY_TOKEN_ENV}}}",
            "BUB_E2E_PROFILE": options["profile"],
        }
        runtime = options["env"]
        config = _write_harbor_config(case_dir, case, runtime, REGISTRY_PATH, agent_env)
        args = [executable, "run", "--config", str(config)]
        try:
            await _invoke_harbor(args, env | {PROXY_TOKEN_ENV: proxy.proxy_token}, case_dir, case.wall_timeout_sec)
        finally:
            # The registry snapshot is not trial evidence and may contain large inputs.
            shutil.rmtree(case_dir / "downloads", ignore_errors=True)


async def _run_suite(
    output: Path,
    cases: list[CaseSpec],
    seed: int,
    options: dict[str, Any],
    real_api_key: str,
    executable: str,
    env: dict[str, str],
) -> bool:
    slots = asyncio.Semaphore(options["concurrency"])
    completed: dict[str, CaseReport] = {}
    passed = True

    async def run(case: CaseSpec) -> None:
        nonlocal passed
        async with slots:
            print(f"Running {case.id}", flush=True)
            case_dir = output / case.id
            case_dir.mkdir()
            try:
                await _run_case(case_dir, case, seed, options, real_api_key, executable, env)
            except Exception as exc:
                # A case-local runner error must not cancel siblings or suppress its report.
                error = type(exc).__name__
                print(f"Runner failed for {case.id}: {error}", file=sys.stderr, flush=True)
                write_json(case_dir / "harbor-exit.json", {"error": f"Runner ({error})"})
            completed[case.id] = collect_case(case_dir, case)
            # No await between updating the cache and writing the checkpoint.
            ordered = [completed[item.id] for item in cases if item.id in completed]
            passed = render_report(output, ordered, seed, options)

    async with asyncio.TaskGroup() as parallel:
        for case in cases:
            if not case.serial:
                parallel.create_task(run(case))
    for case in cases:
        if case.serial:
            await run(case)
    return passed


def _run(args: argparse.Namespace) -> int:
    config = SuiteConfig.load()
    ids = [case_id for group in args.case for case_id in group.replace(",", " ").split()]
    cases = select_cases(config, args.suite, ids)
    seed = args.chaos_seed if args.chaos_seed is not None else default_chaos_seed()
    # Reject invalid URLs (including credentials) before recording run.json.
    validate_upstream_base(args.upstream_base)
    output = _output_dir(args.output_dir, "run")
    options = {
        "suite": args.suite,
        "model": args.model or config.default_model,
        "profile": args.profile,
        "upstream_base": args.upstream_base,
        "env": args.env,
        "concurrency": args.concurrency,
    }
    bundle = None
    try:
        real_api_key = _api_key()
        env = _host_child_env(real_api_key)
        options["env"] = _resolve_env(args.env, env)
        executable = _harbor_executable()
        bundle = _build_bundle(output, config, env)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Bundle/Harbor setup failed: {exc}", file=sys.stderr)
        for case in cases:
            case_dir = output / case.id
            case_dir.mkdir()
            write_json(case_dir / "harbor-exit.json", {"error": f"Runner setup ({type(exc).__name__})"})
    write_json(
        output / "run.json",
        {"version": 1, "cases": [asdict(case) for case in cases], "chaos_seed": seed, "options": options},
    )
    if bundle is not None:
        env["BUB_E2E_BUNDLE_DIR"] = str(bundle)
        passed = asyncio.run(_run_suite(output, cases, seed, options, real_api_key, executable, env))
    else:
        passed = write_report(output, cases, seed, options)
    return _finish_report(output, passed, strict=args.strict)


def _finish_report(output: Path, passed: bool, *, strict: bool = True) -> int:
    print(f"{'Clean runtime' if passed else 'Runtime defects detected'}: {output / 'report.md'}")
    return int(strict and not passed)


def _report(args: argparse.Namespace) -> int:
    output = args.output_dir.resolve()
    run = read_json(output / "run.json")
    if not run:
        raise ValueError(f"Missing or invalid run manifest: {output / 'run.json'}")
    cases = [CaseSpec(**case) for case in run["cases"]]
    return _finish_report(output, write_report(output, cases, run["chaos_seed"], run["options"]))


def _oracle(args: argparse.Namespace) -> int:
    output = _output_dir(args.output_dir, "oracle")
    registry = args.registry_path.resolve()
    env = _host_child_env(os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("BUB_DEEPSEEK_API_KEY", ""))
    issues = []
    evidence = read_harbor(output / "harbor")
    runtime = args.env
    try:
        runtime = _resolve_env(runtime, env)
        executable = _harbor_executable()
        job_config = _write_harbor_config(output, ORACLE, runtime, registry)
        command = [executable, "run", "--config", str(job_config)]
        asyncio.run(_invoke_harbor(command, env, output, ORACLE.wall_timeout_sec))
        evidence = read_harbor(output / "harbor")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        issues.append(str(exc))
    issues.extend(evidence.issues)
    issues.extend(evidence.agent_exit_issues)
    exit_info = read_json(output / "harbor-exit.json")
    if exit_info.get("returncode") or exit_info.get("error"):
        issues.append(
            f"Harbor oracle command failed ({exit_info.get('error') or exit_info['returncode']}); see harbor.log"
        )
    if evidence.reward != 1.0:
        issues.append(f"Expected oracle reward 1.0, got {evidence.reward}")
    status = CaseOutcome.RUNTIME_DEFECT if issues else CaseOutcome.PASSED
    repro = ["uv", "run", "--project", "e2e", "bub-e2e", "oracle", "--env", runtime]
    if registry != REGISTRY_PATH:
        repro.extend(("--registry-path", str(registry)))
    write_json(
        output / "summary.json",
        {
            "version": 1,
            "passed": not issues,
            "has_runtime_defects": bool(issues),
            "runtime_defect_cases": [ORACLE.id] if issues else [],
            "counts": {
                "total": 1,
                "passed": int(not issues),
                "graceful_fail_ok": 0,
                "unsolved": 0,
                "runtime_defects": int(bool(issues)),
            },
            "cases": [
                {
                    "case_id": ORACLE.id,
                    "target_key": "oracle",
                    "status": status,
                    "reward": evidence.reward,
                    "trial_count": evidence.trial_count,
                    "issues": issues,
                    "repro_cmd": shlex.join(repro),
                }
            ],
        },
    )
    print(f"{'PASS' if not issues else 'FAIL'}: {output / 'summary.json'}")
    return int(bool(issues))


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bub-e2e", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    oracle = commands.add_parser("oracle", help="Check the pinned hello-world task with Harbor's oracle")
    oracle.add_argument("--output-dir", type=Path)
    oracle.add_argument("--registry-path", type=Path, default=REGISTRY_PATH)
    run = commands.add_parser("run", help="Build the ACP bundle and run a suite or individual cases")
    run.add_argument("--suite", default="weekly")
    run.add_argument(
        "--case", action="append", default=[], help="Case ID (repeatable, also accepts comma-separated IDs)"
    )
    run.add_argument("--model")
    run.add_argument("--chaos-seed", type=int)
    run.add_argument("--profile", choices=("py-spy", "memray", "none"), default="py-spy")
    run.add_argument("--output-dir", type=Path)
    run.add_argument("--upstream-base", default=DEFAULT_UPSTREAM)
    for command in (oracle, run):
        command.add_argument("--env", choices=("auto", *CONTAINER_ENVS), default="auto")
    run.add_argument("--concurrency", type=_positive_int, default=DEFAULT_CONCURRENCY, help="Parallel non-serial cases")
    run.add_argument("--strict", action="store_true", help="Exit nonzero if the report contains runtime defects")
    report = commands.add_parser("report", help="Regenerate a report from on-disk trial evidence")
    report.add_argument("--output-dir", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    commands = {"run": _run, "oracle": _oracle, "report": _report}
    try:
        return commands[args.command](args)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"bub-e2e: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
