#!/bin/bash
# service-down.sh — stop monado-service and all test clients plus their
# stdin-holder sleeps. Safe (and instant) when nothing is running.
set -u
source "$(dirname "$0")/lib.sh"

# Apps first so they don't race a dying service. NB: comm names are
# truncated to 15 chars, so -x cannot match "openxr-playground" (16); match
# the build-tree path instead. Bracket trick: -f would otherwise match the
# calling shell's own command line.
stop_procs 3 -x hello_xr
stop_procs 3 -f "openxr-simple-playground/build/openxr-playgroun[d]"
stop_procs 3 -f "/opt/lovr-bin/lov[r]"
# Stale wrappers from older manual runs (their clients are long dead).
stop_procs 1 -f "hello_xr-e2[e]|run_playgroun[d]|pg-stdin-holde[r]|hello-stdin-holde[r]"
# SIGTERM does a full compositor teardown, which can take a few seconds.
stop_procs 8 -x monado-service
if ! pgrep -x monado-service >/dev/null 2>&1; then
	# A SIGKILLed service leaves these behind; without libbsd the next bind fails.
	rm -f "$MONADO_PID_FILE" "$MONADO_SOCK"
fi

leftover=$(pgrep -c -x monado-service 2>/dev/null || true)
leftover_apps=$(pgrep -c -f "[o]penxr-playground|[h]ello_xr|/opt/lovr-bin/lov[r]" 2>/dev/null || true)
echo "service-down: monado-service=${leftover:-0} test-apps=${leftover_apps:-0}"
