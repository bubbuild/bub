#!/bin/sh
# Harbor bootstraps agent-client-protocol without a version, so E2E pins it in
# runner-constraints.txt. Keep that runner constraint out of Bub's venv.
unset UV_CONSTRAINT
set -eu

bundle=/opt/bub-e2e
uv=/opt/harbor-acp-tools/uv
venv=/tmp/bub-acp-venv
python=$venv/bin/python
hook=$bundle/rusage_hook.py
logs=/logs/agent
profile=${BUB_E2E_PROFILE:-py-spy}

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

case "$profile" in
    py-spy|memray|none) ;;
    *) fail "Unknown BUB_E2E_PROFILE: $profile (expected py-spy, memray, or none)" ;;
esac

set -- "$bundle"/wheels/bub-*.whl
[ "$#" -eq 1 ] && [ -f "$1" ] || fail "Expected one Bub wheel in $bundle/wheels"
bub_wheel=$1
set -- "$bundle"/wheels/bub_acp_server-*.whl
[ "$#" -eq 1 ] && [ -f "$1" ] || fail "Expected one Bub ACP server wheel in $bundle/wheels"
acp_wheel=$1

mkdir -p "$logs" >&2
"$uv" venv --python /opt/harbor-acp-venv/bin/python "$venv" >&2
set -- "${bub_wheel}[app,trace]" "$acp_wheel"
case "$profile" in
    py-spy|memray) set -- "$@" "$profile" ;;
esac
"$uv" pip install --python "$python" "$@" >&2

case "$profile" in
    py-spy)
        pyspy=$venv/bin/py-spy
        # Check ptrace against a disposable child before giving the profiler ACP stdin.
        # Never retry the ACP child: it may already have consumed a client's request.
        if "$pyspy" record -o /dev/null -f raw --idle -- \
            "$python" -c 'import time; time.sleep(0.5)' </dev/null >/dev/null 2>&1; then
            # Only Bub gets the original stdout, via fd 3; py-spy's output goes to stderr.
            exec "$pyspy" record -o "$logs/profile.speedscope.json" -f speedscope --subprocesses -- \
                sh -c 'exec "$@" 1>&3 3>&-' wrapped "$python" "$hook" 3>&1 1>&2
        fi
        printf '%s\n' 'py-spy unavailable or unable to profile a child; starting Bub without profiling' >&2
        ;;
    memray)
        exec "$python" -m memray run -q -f -o "$logs/memray.bin" "$hook"
        ;;
esac

exec "$python" "$hook"
