#!/usr/bin/env bash
# Run as an ordinary user, or pass --systemd as root for an isolated transient
# service. All state, locks, workloads and install paths live in this fixture.
set -euo pipefail
repo=$(cd "$(dirname "$0")/.." && pwd)
root=$(mktemp -d)
tool=$root/tools/pto-task
app=$tool/app
state=$tool/state
unit=pto-reexec-test-$$.service
mode=${1:-standalone}
daemon=""
upgrade=""
cleanup() {
    touch "$root/release" "$root/finish-install" "$state/finish-startup" "$state/finish-preflight"
    if [[ -n "$upgrade" ]]; then wait "$upgrade" || true; fi
    if [[ "$mode" == --systemd ]]; then
        /usr/bin/systemctl stop "$unit" >/dev/null 2>&1 || true
    elif [[ -n "$daemon" ]]; then
        kill -TERM "$daemon" 2>/dev/null || true
        wait "$daemon" || true
    fi
    if (( $1 )); then tail -n 45 "$tool/logs/taskqueue.log" "$root/deploy.log" "$tool/logs/auto-update.log" >&2 || true; fi
    rm -rf -- "$root"
}
trap 'cleanup $?' EXIT
until_ok() {
    local end=$((SECONDS + 25))
    until "$@"; do (( SECONDS < end )) || { echo "timed out: $*" >&2; return 1; }; sleep 0.1; done
}
mkdir -p "$state"/{pending,running,done,locks,kill,fifo} "$tool"/{config,logs} "$app" \
    "$root"/{bin,candidate/deploy}
touch "$state/locks/update-reservation.lock"
chmod 666 "$state/locks/update-reservation.lock"
cp -r "$repo/src/schedulers" "$app/"
cp "$repo/src"/{npu_lock.sh,daemon_log.py,monitor.py,task_ids.py,task_identity.py,queue_list.py,queue_wait.py,staging.py,staging_store.py,task_history.py} "$app/"
cp "$repo/task-daemon.sh" "$app/task-daemon"
cp "$repo/task-submit.sh" "$app/task-submit"
ln -s "$app/task-submit" "$root/bin/task-submit"
cp "$repo"/{deploy.sh,pto-task.service} "$root/candidate/"
mkdir -p "$app/lib" "$tool/tmp"
cp "$repo/deploy/live-reload.sh" "$app/lib/"
cp "$repo/deploy/repo-auto-update-deploy.sh" "$app/pto-task-repo-update-deploy"
chmod 1777 "$state/locks" "$state/pending"
cp "$repo/deploy/live-reload.sh" "$root/candidate/deploy/"
printf '%s\n' old-revision > "$app/.pto-task-release"
cat > "$tool/config/taskqueue.conf" <<CONF
STATE_DIR=$state
LOGS_DIR=$tool/logs
AVAILABLE_DEVICES=913
MAX_CONCURRENT=1
TASK_EXECUTION_MODE=root
USAGE_SAMPLING_ENABLED=false
KILL_GRACE=4
AUTO_UPDATE_IDLE_WAIT_SECONDS=0
CONF
# Pause the real candidate at a deterministic point in either phase.
cat >> "$tool/config/taskqueue.conf" <<'CONF'
if [[ "${1:-}" == --live-reload-v3 && -n "${2:-}" && -f "$STATE_DIR/pause-startup" ]]; then
    touch "$STATE_DIR/in-startup"
    while [[ ! -e "$STATE_DIR/finish-startup" ]]; do sleep .05; done
elif [[ "${1:-}" == --check-live-reload && -f "$STATE_DIR/pause-preflight" ]]; then
    touch "$STATE_DIR/in-preflight"
    while [[ ! -e "$STATE_DIR/finish-preflight" ]]; do sleep .05; done
fi
CONF
echo "913" > "$state/available_devices"
echo "$(id -un) $(( $(date +%s)+3600 )) 1" > "$tool/config/taskqueue-priority.conf"
# Only the daemon's root checks are simulated in standalone mode. systemd
# mode runs its actual daemon with the real uid, stat and process manager.
cat > "$root/bin/id" <<'SH'
#!/bin/bash
if [[ "$*" == -u ]]; then echo 0; else exec /usr/bin/id "$@"; fi
SH
cat > "$root/bin/stat" <<'SH'
#!/bin/bash
if [[ "$1" == -c && "$2" == %u && "$3" == "$TEST_ROOT"/* ]]; then echo 0; else exec /usr/bin/stat "$@"; fi
SH
if (( EUID != 0 )); then
    # An unprivileged fixture already owns its files.
    printf '%s\n' '#!/bin/bash' '[[ "$1" == root:root && "$2" == "$TEST_ROOT"/* ]]' > "$root/bin/chown"
    chmod +x "$root/bin/chown"
fi
cat > "$root/bin/systemctl" <<'SH'
#!/bin/bash
case "$1" in
    show) cat "$TEST_ROOT/daemon-pid" ;;
    enable|status|is-active) exit 0 ;;
    *) echo "unexpected service operation: $*" >&2; exit 1 ;;
esac
SH
# Simulate a cleanup write failing after exec. Readiness must still be
# observable without mutating an acknowledgment file.
cat > "$root/bin/rm" <<'SH'
#!/bin/bash
if [[ ${!#} == *.claimed.env && $# == 3 && -f "$TEST_ROOT/fail-cleanup" ]]; then
    /usr/bin/mv "$TEST_ROOT/fail-cleanup" "$TEST_ROOT/cleanup-failed"
    exit 1
fi
exec /usr/bin/rm "$@"
SH
cat > "$root/bin/sleep" <<'SH'
#!/bin/bash
if [[ $1 == 29 ]]; then echo "$$" >> "$TEST_ROOT/timer-pids"; fi
exec /usr/bin/sleep "$@"
SH
chmod +x "$root/bin/rm" "$root/bin/sleep"
cat > "$root/candidate/setup.sh" <<'SH'
#!/bin/bash
set -eu
app=$TEST_ROOT/tools/pto-task/app
touch "$TEST_ROOT/installing"
while [[ ! -f "$TEST_ROOT/finish-install" ]]; do sleep .1; done
# The replacement executable has observable new behavior independently of
# the version file (which also changes during an install without activation).
sed 's/log "scheduler loaded:/log "new scheduler loaded:/' "$app/task-daemon" > "$app/.candidate"
chmod 755 "$app/.candidate"
mv -T "$app/.candidate" "$app/task-daemon"
echo "${PTO_TASK_UPDATE_TARGET:-new-revision}" > "$app/.pto-task-release"
touch "$app/.pto-task-restart-required"
SH
chmod +x "$root"/bin/{id,stat,systemctl}
export TEST_ROOT=$root TASKQUEUE_CONF=$tool/config/taskqueue.conf
if [[ "$mode" == --systemd ]]; then
    systemd-run --quiet --collect --unit="$unit" --setenv="TASKQUEUE_CONF=$TASKQUEUE_CONF" \
        /bin/bash "$app/task-daemon" --live-reload-v3
    daemon=$(/usr/bin/systemctl show "$unit" -p MainPID --value)
    export PATH="$root/bin:$PATH"
else
    export PATH="$root/bin:$PATH"
    bash "$app/task-daemon" --live-reload-v3 >"$root/daemon.out" 2>&1 &
    daemon=$!
fi
echo "$daemon" > "$root/daemon-pid"
cd "$root"
until_ok test -f "$state/running/.dispatch-lock.env"
submit() { timeout 5 task-submit --max-time 90 --device 913 "$1" | tail -1; }
first=$(NPU_LOCKED_DEVICE=913 submit 'echo $$ > first.pid; (trap "" TERM; exec sleep 300) >/dev/null 2>&1 & while [[ ! -f release ]]; do sleep .1; done; exit 17 # log npu-lock')
until_ok test -s first.pid
payload=$(cat first.pid)
second=$(submit 'echo second >> order')
pending_stat=$(stat -c '%i %z' "$state/pending/$second")
args=(--bin-dir "$root/bin" --tools-root "$root/tools")
bash "$root/candidate/deploy.sh" "${args[@]}" > "$root/deploy.log" 2>&1 &
upgrade=$!
until_ok test -f "$root/installing"
until_ok python3 -c 'import json, sys
try:
    state = json.load(open(sys.argv[1]))["scheduler"]
except FileNotFoundError:
    sys.exit(1)
sys.exit(0 if state["accepting_submissions"] and not state["dispatching"]
         and state["reason"] == "scheduler_upgrade" else 1)' "$state/monitor.json"
third=$(submit 'echo third >> order')
[[ -e "$state/pending/$third" ]]
task-submit --list > "$root/list"
grep -F "$second" "$root/list" | grep -Fq '[优先 #1]'
grep -F "$third" "$root/list" | grep -Fq '[优先 #2]'
touch "$state/pause-startup" "$root/finish-install"
until_ok test -f "$state/in-startup"
task-submit --devices 913,914 > "$root/devices.log" &
notify_pid=$!
until_ok grep -qx '913,914' "$state/available_devices"
kill -0 "$notify_pid"
touch "$state/finish-startup"
wait "$upgrade"
wait "$notify_pid"
until_ok grep -q 'config reloaded:' "$tool/logs/taskqueue.log"
grep -q 'loaded runtime devices: 913,914' "$tool/logs/taskqueue.log"
upgrade=""
grep -q 'new scheduler loaded:' "$tool/logs/taskqueue.log"
[[ $(cat "$state/task-daemon.pid") == "$daemon" ]]
if [[ "$mode" == --systemd ]]; then
    [[ $(/usr/bin/systemctl show "$unit" -p MainPID --value) == "$daemon" ]]
fi
kill -0 "$payload"
[[ $(stat -c '%i %z' "$state/pending/$second") == "$pending_stat" ]]
if flock -xn "$state/locks/npu_device_913.lock" true; then echo 'lost device lock' >&2; exit 1; fi
# Exercise the actual auto-update adapter with a queued successor and a live
# worker. Its candidate checkout and installer are private to this fixture.
git -C "$root/candidate" init -q
git -C "$root/candidate" add .
git -C "$root/candidate" -c user.name=test -c user.email=test@example.invalid -c commit.gpgsign=false commit -qm candidate
target=$(git -C "$root/candidate" rev-parse HEAD)
PTO_TASK_UPDATE_CHECKOUT="$root/candidate" PTO_TASK_UPDATE_TARGET="$target" bash "$app/pto-task-repo-update-deploy"
grep -Fq "activated revision ${target:0:12} in place" "$tool/logs/auto-update.log"
[[ -f "$state/pending/$third" ]]
kill -0 "$payload"
# An invalid candidate must leave the loaded scheduler and task running.
cp "$app/task-daemon" "$app/.good"
printf 'if (\n' > "$app/.bad"
mv -T "$app/.bad" "$app/task-daemon"
source "$repo/deploy/live-reload.sh"
test_reload() (
    exec {guard}<"$state/running/.dispatch-lock.env"
    flock -x "$guard"
    lock_scheduler_install "$state/running"
    reload_installed_scheduler "$state/running" "$daemon" "$@"
)
if test_reload; then exit 1; fi
kill -0 "$payload"
mv -T "$app/.good" "$app/task-daemon"
# Missing module and missing entry point must both fail before replacing the
# scheduler. The first task and pending successors span both attempts.
mv "$app/schedulers/_priority.sh" "$root/priority.saved"
before=$(grep -c 'activating installed scheduler' "$tool/logs/taskqueue.log")
if test_reload; then exit 1; fi
printf '%s\n' 'priority_load_grants() { :; }' > "$app/schedulers/_priority.sh"
if test_reload; then exit 1; fi
mv -T "$root/priority.saved" "$app/schedulers/_priority.sh"

# Cancel while the old scheduler is still checking the candidate. Submit a
# fresh request before releasing it: the abandoned check cannot claim either.
touch "$state/pause-preflight"
test_reload 3 > "$root/cancel.log" 2>&1 &
upgrade=$!
until_ok test -f "$state/in-preflight"
if wait "$upgrade"; then exit 1; fi
upgrade=""
grep -q 'cancelled before activation' "$root/cancel.log"
test_reload &
upgrade=$!
until_ok compgen -G "$state/running/.reload-$daemon-*.pending.env" > /dev/null
touch "$state/finish-preflight"
wait "$upgrade"
upgrade=""
after=$(grep -c 'activating installed scheduler' "$tool/logs/taskqueue.log")
(( after == before + 1 ))

# If exec has already committed, reaching the cancellation deadline must
# keep the installer waiting with its lock. Release the paused startup last.
rm "$state/in-startup" "$state/finish-startup"
test_reload 4 &
upgrade=$!
until_ok test -e "$state/in-startup"
sleep 5
kill -0 "$upgrade"
if flock -sn "$state/running/.dispatch-lock.env" true; then echo 'lost install lock' >&2; exit 1; fi
touch "$state/finish-startup"
wait "$upgrade"
upgrade=""
kill -0 "$payload"
[[ -f "$state/pending/$third" ]]
touch release
until_ok grep -Fq "sweep: $first leftover" "$tool/logs/taskqueue.log"
test_reload
until_ok grep -qsx EXIT_CODE=17 "$state/done/$first"
until_ok grep -qsx EXIT_CODE=0 "$state/done/$third"
[[ $(cat order) == $'second\nthird' ]]
# A running job remains cancellable while a slow candidate is preflighted.
rm "$state/finish-preflight" "$state/in-preflight"
victim=$(task-submit --max-time 29 --device 913 'touch victim-started; exec sleep 60' | tail -1)
until_ok test -e victim-started
before=$(grep -c 'activating installed scheduler' "$tool/logs/taskqueue.log")
start_test_installer() {
    bash -c '
        source "$1"
        exec {dispatch_fd}<"$2/.dispatch-lock.env"
        flock -x "$dispatch_fd"
        lock_scheduler_install "$2"
        reload_installed_scheduler "$2" "$3"
    ' _ "$repo/deploy/live-reload.sh" "$state/running" "$daemon" &
    upgrade=$!
}
start_test_installer
until_ok test -f "$state/in-preflight"
task-submit --kill "$victim" >/dev/null
until_ok test -s "$state/done/$victim"
[[ ! -e "$state/finish-preflight" ]]
kill -KILL "$upgrade"
wait "$upgrade" 2>/dev/null || true
upgrade=""
until_ok flock -xn "$state/running/.dispatch-lock.env" true
touch "$state/finish-preflight"
until_ok bash -c '! compgen -G "$1/.reload-*.pending.env" >/dev/null' _ "$state/running"
[[ $(grep -c 'activating installed scheduler' "$tool/logs/taskqueue.log") == "$before" ]]
if [[ "$mode" == standalone ]]; then touch "$root/fail-cleanup"; fi
test_reload
if [[ "$mode" == standalone ]]; then [[ -e "$root/cleanup-failed" ]]; fi
[[ $(grep -c 'activating installed scheduler' "$tool/logs/taskqueue.log") == "$((before+1))" ]]

# A crash *after* commit must keep candidate files and HUP serialized until
# the new shell finishes initializing, even though the dispatch lock is free.
rm "$state/in-startup" "$state/finish-startup"
start_test_installer
until_ok test -e "$state/in-startup"
kill -KILL "$upgrade"
wait "$upgrade" 2>/dev/null || true
upgrade=""
until_ok flock -xn "$state/running/.dispatch-lock.env" true
if flock -xn "$state/running/.activation-lock.env" true; then exit 1; fi
task-submit --devices 913 > "$root/post-crash-devices.log" &
notify_pid=$!
until_ok grep -qx 913 "$state/available_devices"
kill -0 "$notify_pid"
touch "$state/finish-startup"
wait "$notify_pid"
test_reload
kill -0 "$daemon"

# Legacy nested locks retain their reentrant behavior. Short jobs leave no
# live watchdog timers behind and their card is immediately available.
for n in 1 2 3; do
    id=$(task-submit --max-time 29 --device 913 "'$app/npu_lock.sh' 913 -- true" | tail -1)
    until_ok grep -qsx EXIT_CODE=0 "$state/done/$id"
done
if [[ -f "$root/timer-pids" ]]; then
    while read -r timer; do
        if kill -0 "$timer" 2>/dev/null; then echo 'orphaned task timer' >&2; exit 1; fi
    done < "$root/timer-pids"
fi
flock -xn "$state/locks/npu_device_913.lock" true
echo 'PASS: in-place upgrade, same PID and lock, submissions during install, priority order, exit codes, concurrent device updates, preflight rejection and timeout cancellation'
