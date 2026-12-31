# Bub Harbor E2E Harness

Weekly end-to-end runtime verification for Bub built on Harbor `0.32.0` and `bub acp`.

## Architecture

`e2e/` is an independent Python project (`e2e/pyproject.toml`, `e2e/uv.lock`) isolated from the root package dependencies.

1. **Bundle:** builds the current checkout's `bub[app,trace]` wheel and the pinned `bub-acp-server` wheel, mounted read-only at `/opt/bub-e2e` via `e2e/docker/compose.yaml` (`host.docker.internal:host-gateway`, `SYS_PTRACE`).
2. **Scheduling:** runs non-serial cases concurrently (`--concurrency 4` locally, `2` in CI), followed by `serial: true` cases sequentially.
3. **Host proxy & seeded chaos (`proxy.py`):** runs one ephemeral reverse proxy per case so `DEEPSEEK_API_KEY` stays on the host. Harbor receives a per-case `${BUB_E2E_PROXY_TOKEN}` template; the proxy allowlists `GET /models` and `POST /chat/completions` (32 MiB cap), records TTFB/total request timings, and injects deterministic faults from `--chaos-seed` (default: ISO year-week `YYYYWW`):
   - `retry-seeded`: `429 Retry-After`, `502`/`503`, and latency jitter on `POST /chat/completions`.
   - `sse-drop-seeded`: closes the SSE stream after a seeded number of complete events before `[DONE]`.
4. **Harbor ACP & profiling:** runs Harbor's built-in `--agent acp` (`e2e/acp/agent.json`, `auth_policy: disabled`, `quiet: true`) with per-case phase timeout caps and a host deadline (`CaseTimeoutError`).
   - `e2e/acp/runner-constraints.txt` pins Harbor's ACP runner bootstrap to `agent-client-protocol==0.12.1` (Harbor's runner still requires `<1.0`); `e2e/acp/acp-start.sh` unsets `UV_CONSTRAINT` so Bub's isolated venv uses its own SDK.
   - Every task captures FD-3 stdio-safe `py-spy` CPU profiles (`--profile py-spy`, or `--profile memray` for allocation profiling), `getrusage(RUSAGE_SELF)` (`rusage.json`), Bub Tape (`BUB_HOME=/logs/agent/bub-home`), and UTF-8 final-answer export to `/logs/agent/output.txt`.
5. **Reporting (`report.py`):** checkpoints a defect-first `report.md` and a detailed `summary.json` after each case, separating `unsolved` (clean Bub + ACP run with verifier reward `< 1.0`) from `runtime_defect` (crashes, ACP errors, timeouts, incomplete evidence, or chaos-check failures).

## Cases & Policies

Case definitions live in [`e2e/suites.yaml`](suites.yaml), pinned to full commit SHAs in [`e2e/registry.pinned.json`](registry.pinned.json).

- `runtime-check`: workspace + retry-chaos check; verifier failure or runtime/evidence issues record `runtime_defect`.
- `expect-graceful-fail`: must inject the stream-drop fault, exit cleanly without false-passing, and preserve intact ACP and Tape evidence (`graceful_fail_ok`).
- `explore`: clean completion with reward `< 1.0` records `unsolved`; crashes, protocol errors, timeouts, or broken evidence record `runtime_defect`.

Harbor's stock `acp` runner sends one `session/new` and one `session/prompt` per trial.

## Usage

Requires Python 3.12+, `uv`, Docker Engine + Compose or Podman + `podman-compose` (`--env auto`), and `DEEPSEEK_API_KEY` for `bub-e2e run`.

```bash
# Offline unit tests
make e2e-test

# Secretless container + Harbor oracle check
make e2e-oracle

# Smoke suite (exits 0 after writing reports; pass --strict to fail on runtime defects)
DEEPSEEK_API_KEY=... make e2e-run

# Full weekly suite with explicit concurrency and chaos seed
DEEPSEEK_API_KEY=... uv run --project e2e bub-e2e run \
  --suite weekly \
  --concurrency 4 \
  --model deepseek:deepseek-flash \
  --chaos-seed 202649

# Allocation profiling for a single case
DEEPSEEK_API_KEY=... uv run --project e2e bub-e2e run --case labbench-figqa --profile memray

# Offline report re-aggregation (requires run.json)
uv run --project e2e bub-e2e report --output-dir .bub-e2e/run-<timestamp>
```

## Weekly CI

[`.github/workflows/e2e-weekly.yml`](../.github/workflows/e2e-weekly.yml) runs Mondays at `03:30 UTC` and supports `workflow_dispatch` overrides (`suite`, `case`, `model`, `chaos_seed`, `profile`, `concurrency`):

- **`e2e`**: runs the secret-free `oracle` step, then the `bubbuild/bub`-gated `suite` step (`concurrency: 2`, using `DEEPSEEK_API_KEY` or falling back to `LANDING_API_KEY`), publishes `report.md` to `$GITHUB_STEP_SUMMARY`, and uploads `oracle` and `e2e-weekly-report` artifacts. Missing reports set `has_runtime_defects=true`.
- **`triage`**: runs on the default branch only when `oracle` failed or `has_runtime_defects == 'true'` and `LANDING_MODEL` is configured. Uses pinned `bubbuild/landing` (`command: triage`, `issues: write`) to ignore `unsolved` cases, group `runtime_defect`s by root cause, and open at most 2 `ci/e2e-weekly` issues per run.

Repository configuration: `DEEPSEEK_API_KEY` (or `LANDING_API_KEY`) secret; optional `LANDING_MODEL` / `LANDING_API_BASE` / `LANDING_COMPLETION_ARGS` / `LANDING_TRUST` variables for `triage`.
