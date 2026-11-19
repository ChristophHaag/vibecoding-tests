#!/bin/bash
# service-up.sh — start monado-service detached in its own session and wait
# until both the remote-driver port and the IPC socket are up.
#
# Usage: bash scripts/service-up.sh [logfile]
# Env:   P_OVERRIDE_ACTIVE_CONFIG (default remote), XRT_COMPOSITOR_COMPUTE
#        (default 1), XRT_LOG (default warn). Everything else is inherited
#        (e.g. XDG_DATA_HOME for render model assets).
# Exit non-zero if the service does not come up within 30 s.
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
source "$ROOT/scripts/lib.sh"
LOG="${1:-/tmp/monado-service.log}"
ACTIVE="${P_OVERRIDE_ACTIVE_CONFIG:-remote}"

# service-down polls until the old service (which holds port 4242) is gone.
bash "$ROOT/scripts/service-down.sh" >/dev/null 2>&1 || true
if pgrep -x monado-service >/dev/null 2>&1; then
	echo "service-up: old monado-service refuses to die" >&2
	exit 1
fi
: > "$LOG"

setsid -f env P_OVERRIDE_ACTIVE_CONFIG="$ACTIVE" \
	XRT_COMPOSITOR_FORCE_XCB=1 \
	XRT_NO_STDIN=1 \
	"XRT_COMPOSITOR_COMPUTE=${XRT_COMPOSITOR_COMPUTE:-1}" \
	"XRT_LOG=${XRT_LOG:-warn}" \
	stdbuf -oL -eL "$ROOT/monado/build/src/xrt/targets/service/monado-service" \
	> "$LOG" 2>&1 < /dev/null

# The remote port is opened during device probing, the IPC socket afterwards;
# clients need the socket. Non-remote configs have no port line.
for _ in $(seq 1 300); do
	if [ -S "$MONADO_SOCK" ] &&
		{ [ "$ACTIVE" != remote ] || grep -q "Listening on port '4242'" "$LOG"; }; then
		echo "service up (config: $ACTIVE, log: $LOG)"
		exit 0
	fi
	if ! pgrep -x monado-service >/dev/null 2>&1; then
		echo "service-up: monado-service exited (log: $LOG)" >&2
		tail -5 "$LOG" >&2
		exit 1
	fi
	sleep 0.1
done
echo "service-up: timed out (log: $LOG)" >&2
tail -5 "$LOG" >&2 || true
exit 1
