#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_ROOT="$(mktemp -d)"
DAEMON_PID=""
cleanup() {
    if [[ -n "$DAEMON_PID" ]]; then
        kill -TERM "$DAEMON_PID" 2>/dev/null || true
        wait "$DAEMON_PID" 2>/dev/null || true
    fi
    rm -rf "$TEST_ROOT"
}
trap cleanup EXIT

STATE_DIR="$TEST_ROOT/state"
LOGS_DIR="$TEST_ROOT/logs"
mkdir -p "$TEST_ROOT/config" "$LOGS_DIR" "$STATE_DIR"/{pending,running,done,kill,fifo}
cat > "$TEST_ROOT/config/taskqueue.conf" <<EOF
STATE_DIR="$STATE_DIR"
LOGS_DIR="$LOGS_DIR"
MAX_TIME_HARD_CAP=180
MAX_TIME_HARD_CAP_BY_USER="alice=3600,bob=0"
EOF
# Queue time is bounded and a timed-out pending task is canceled with its env.
queue_id=task_20260101_000001_1
touch "$STATE_DIR/pending/$queue_id" "$STATE_DIR/pending/$queue_id.env"
listed_running=task_20260101_000000_9
printf 'SUBMIT_USER=sample-user\nDEVICE=0\nCOMMAND=example\n' > "$STATE_DIR/running/$listed_running"
touch "$STATE_DIR/running/$listed_running.env"
done_id=task_20260101_000000_10
cat > "$STATE_DIR/done/$done_id" <<'EOF'
SUBMIT_TIME=2026-01-01T10:00:00Z
START_TIME=2026-01-01T10:30:00Z
FINISH_TIME=2026-01-01T10:30:18Z
EXIT_CODE=0
EOF
submitter=$(id -un)
TASKQUEUE_CONF="$TEST_ROOT/config/taskqueue.conf" bash "$REPO_DIR/task-submit.sh" --list > "$TEST_ROOT/list.out"
grep -Fxq '  运行时长 │ 默认上限：3 分钟' "$TEST_ROOT/list.out"
grep -Fxq '           │ 例外用户：alice（60 分钟）、bob（不限时）' "$TEST_ROOT/list.out"
grep -F "$queue_id" "$TEST_ROOT/list.out" | grep -Fq "  $submitter  "
grep -F "$listed_running" "$TEST_ROOT/list.out" | grep -Fq '  sample-user  '
grep -F "$done_id" "$TEST_ROOT/list.out" | grep -Eq '[[:space:]]18s[[:space:]]'
if grep -Fq -e "$queue_id.env" -e "$listed_running.env" "$TEST_ROOT/list.out"; then
    echo 'error: environment snapshot appeared as a task' >&2
    exit 1
fi
rm -- "$STATE_DIR/running/$listed_running" "$STATE_DIR/running/$listed_running.env"
if timeout 8 bash -c 'TASKQUEUE_CONF="$1" bash "$2" --timeout 1 --wait "$3"' \
    _ "$TEST_ROOT/config/taskqueue.conf" "$REPO_DIR/task-submit.sh" "$queue_id" \
    > "$TEST_ROOT/queue.out" 2>&1; then
    echo 'error: pending task did not time out' >&2
    exit 1
fi
grep -Fq "等待任务执行: $queue_id [user=$submitter]" "$TEST_ROOT/queue.out"
grep -Fq '排队等待超时 (1s)' "$TEST_ROOT/queue.out"
[[ ! -e "$STATE_DIR/pending/$queue_id" && ! -e "$STATE_DIR/pending/$queue_id.env" ]]

# A daemon claim during cancellation must keep the task's environment snapshot.
race_id=task_20260101_000004_4
race_bin="$TEST_ROOT/race-bin"
mkdir -p "$race_bin"
touch "$STATE_DIR/pending/$race_id" "$STATE_DIR/pending/$race_id.env"
cat > "$race_bin/rm" <<'EOF'
#!/usr/bin/env bash
if [[ "$1" == -f && "${2:-}" == "${DENIED_PENDING:-}" ]]; then
    echo 'rm: Operation not permitted' >&2
    exit 1
fi
if [[ "$1" == -f && "${2:-}" == "$RACE_PENDING" ]]; then
    mv "$RACE_PENDING" "$RACE_RUNNING"
fi
exec /usr/bin/rm "$@"
EOF
chmod 755 "$race_bin/rm"
(
    while [[ ! -f "$STATE_DIR/running/$race_id" ]]; do sleep 0.05; done
    mv "$STATE_DIR/pending/$race_id.env" "$STATE_DIR/running/$race_id.env"
    printf 'task started\n' > "$LOGS_DIR/$race_id.log"
    printf 'EXIT_CODE=0\n' > "$STATE_DIR/done/$race_id"
) &
transition_pid=$!
timeout 8 env TASKQUEUE_CONF="$TEST_ROOT/config/taskqueue.conf" \
    RACE_PENDING="$STATE_DIR/pending/$race_id" \
    RACE_RUNNING="$STATE_DIR/running/$race_id" PATH="$race_bin:$PATH" \
    bash "$REPO_DIR/task-submit.sh" --timeout 1 --wait "$race_id" \
    > "$TEST_ROOT/race.out" 2>&1
wait "$transition_pid"
[[ -f "$STATE_DIR/running/$race_id.env" ]] || {
    echo 'error: daemon claim lost the environment snapshot' >&2
    exit 1
}

# A failed pending removal must retain both files and report the actual error.
kill_id=task_20260101_000005_5
pending="$STATE_DIR/pending/$kill_id"
touch "$pending" "$pending.env"
kill_test=(env TASKQUEUE_CONF="$TEST_ROOT/config/taskqueue.conf" PATH="$race_bin:$PATH")
if "${kill_test[@]}" DENIED_PENDING="$pending" bash "$REPO_DIR/task-submit.sh" --kill "$kill_id" \
    > "$TEST_ROOT/kill.out" 2>&1; then
    echo 'error: --kill succeeded after a denied removal' >&2
    exit 1
fi
grep -Fq 'Operation not permitted' "$TEST_ROOT/kill.out"
grep -Fq "无法取消排队任务: $kill_id" "$TEST_ROOT/kill.out"
if grep -Fq '任务不存在' "$TEST_ROOT/kill.out"; then exit 1; fi
[[ -f "$pending" && -f "$pending.env" && ! -e "$STATE_DIR/kill/$kill_id" ]]

# A kill marker published between the daemon's kill scan and claim prevents launch.
(
    source "$REPO_DIR/src/schedulers/_core.sh"
    KILL_DIR="$STATE_DIR/kill"
    RUNNING_DIR="$STATE_DIR/running"
    touch "$KILL_DIR/$kill_id"
    if scheduler_claim_pending "$pending" "$kill_id"; then exit 1; fi
    [[ -f "$pending" && -f "$pending.env" && ! -e "$RUNNING_DIR/$kill_id" ]]
    rm "$KILL_DIR/$kill_id"
)

# An older daemon can finish the task during that same removal attempt.
"${kill_test[@]}" RACE_PENDING="$pending" RACE_RUNNING="$STATE_DIR/done/$kill_id" \
    bash "$REPO_DIR/task-submit.sh" --kill "$kill_id" > "$TEST_ROOT/kill.out" 2>&1
grep -Fq '任务已完成，无需终止' "$TEST_ROOT/kill.out"
[[ ! -e "$STATE_DIR/kill/$kill_id" ]]

# A queued task starts before its queue deadline, then runs beyond that deadline.
running_id=task_20260101_000002_2
touch "$STATE_DIR/pending/$running_id"
(
    sleep 0.4
    mv "$STATE_DIR/pending/$running_id" "$STATE_DIR/running/$running_id"
    printf 'task started\n' > "$LOGS_DIR/$running_id.log"
    sleep 1.2
    printf 'EXIT_CODE=0\n' > "$STATE_DIR/done/$running_id"
    rm "$STATE_DIR/running/$running_id"
) &
transition_pid=$!
timeout 8 bash -c 'TASKQUEUE_CONF="$1" bash "$2" --timeout 1 --wait "$3"' \
    _ "$TEST_ROOT/config/taskqueue.conf" "$REPO_DIR/task-submit.sh" "$running_id" \
    > "$TEST_ROOT/running.out" 2>&1
wait "$transition_pid"
grep -Fq '任务完成 (exit=0)' "$TEST_ROOT/running.out"
if grep -Fq '排队等待超时' "$TEST_ROOT/running.out"; then
    echo 'error: running task consumed queue timeout' >&2
    exit 1
fi

# Reconnecting to a running task has no queue budget; its exit code survives.
reconnect_id=task_20260101_000003_3
touch "$STATE_DIR/running/$reconnect_id"
printf 'task started\n' > "$LOGS_DIR/$reconnect_id.log"
(
    sleep 1.2
    printf 'EXIT_CODE=7\n' > "$STATE_DIR/done/$reconnect_id"
    rm "$STATE_DIR/running/$reconnect_id"
) &
transition_pid=$!
set +e
timeout 8 bash -c 'TASKQUEUE_CONF="$1" bash "$2" --timeout 1 --wait "$3"' \
    _ "$TEST_ROOT/config/taskqueue.conf" "$REPO_DIR/task-submit.sh" "$reconnect_id" \
    > "$TEST_ROOT/reconnect.out" 2>&1
exit_code=$?
set -e
wait "$transition_pid"
[[ "$exit_code" -eq 7 ]] || { echo "error: running task returned $exit_code instead of 7" >&2; exit 1; }
grep -Fq '任务失败 (exit=7)' "$TEST_ROOT/reconnect.out"

# The daemon still enforces --max-time on a CPU-only task after it starts.
daemon_root="$TEST_ROOT/daemon"
daemon_state="$daemon_root/state"
daemon_logs="$daemon_root/logs"
daemon_config="$daemon_root/config/taskqueue.conf"
fake_bin="$daemon_root/fake-bin"
mkdir -p "$daemon_root/config" "$daemon_logs" "$fake_bin" \
    "$daemon_state"/{pending,running,done,locks,kill,fifo,usage}
chmod 1777 "$daemon_state"/{pending,locks,kill,fifo}
cat > "$daemon_config" <<EOF
STATE_DIR="$daemon_state"
LOGS_DIR="$daemon_logs"
MAX_CONCURRENT=1
SCHEDULER_MODE=backfill
TASK_EXECUTION_MODE=root
AVAILABLE_DEVICES="0"
EOF
cat > "$fake_bin/id" <<'EOF'
#!/usr/bin/env bash
if [[ "$#" -eq 1 && "$1" == -u ]]; then
    printf '0\n'
else
    exec /usr/bin/id "$@"
fi
EOF
cat > "$fake_bin/stat" <<'EOF'
#!/usr/bin/env bash
if [[ "$1" == -c && "$2" == %u ]] &&
   [[ "$3" == "$QUEUE_TIMEOUT_CONFIG_DIR" || "$3" == "$QUEUE_TIMEOUT_CONFIG" ]]; then
    printf '0\n'
else
    exec /usr/bin/stat "$@"
fi
EOF
chmod 755 "$fake_bin"/{id,stat}
QUEUE_TIMEOUT_CONFIG_DIR="$daemon_root/config" \
QUEUE_TIMEOUT_CONFIG="$daemon_config" TASKQUEUE_ALLOW_USER=1 \
TASKQUEUE_CONF="$daemon_config" PATH="$fake_bin:$PATH" \
    bash "$REPO_DIR/task-daemon.sh" &
DAEMON_PID=$!
touch "$daemon_state/maintenance"
daemon_kill_id=task_20260101_000006_6
daemon_pending="$daemon_state/pending/$daemon_kill_id"
touch "$daemon_pending" "$daemon_pending.env"
# The shared kill directory accepts task IDs only, never metadata suffixes.
touch "$daemon_state/kill/$daemon_kill_id.env"
for ((i=0; i<100; i++)); do
    [[ -e "$daemon_state/kill/$daemon_kill_id.env" ]] || break
    sleep .05
done
[[ ! -e "$daemon_state/kill/$daemon_kill_id.env" && -f "$daemon_pending.env" ]]
if (( EUID == 0 )) && command -v setpriv >/dev/null && id nobody >/dev/null 2>&1; then
    # Run the public client without access to the private source checkout.
    chmod 755 "$TEST_ROOT"
    cp "$REPO_DIR/task-submit.sh" "$daemon_root/client.sh"
    mkdir -p "$daemon_root/schedulers"
    cp "$REPO_DIR/src/schedulers/_task_ids.sh" "$daemon_root/schedulers/"
    TASKQUEUE_CONF="$daemon_config" setpriv --reuid=nobody --regid="$(id -g nobody)" --clear-groups \
        bash "$daemon_root/client.sh" --kill "$daemon_kill_id" > "$TEST_ROOT/foreign-kill.out"
    grep -Fq "已取消 (pending): $daemon_kill_id" "$TEST_ROOT/foreign-kill.out"
else
    touch "$daemon_state/kill/$daemon_kill_id"
fi
for ((i=0; i<100; i++)); do
    [[ -e "$daemon_state/kill/$daemon_kill_id" ]] || break
    sleep .05
done
[[ ! -e "$daemon_state/kill/$daemon_kill_id" && ! -e "$daemon_pending" && ! -e "$daemon_pending.env" ]]
[[ ! -e "$daemon_state/running/$daemon_kill_id" && ! -e "$daemon_logs/$daemon_kill_id.log" ]]
rm "$daemon_state/maintenance"
set +e
timeout 10 env TASKQUEUE_CONF="$daemon_config" bash "$REPO_DIR/task-submit.sh" \
    --timeout 1 --max-time 1 --run 'sleep 3' > "$TEST_ROOT/max-time.out" 2>&1
exit_code=$?
set -e
[[ "$exit_code" -eq 143 ]] || {
    echo "error: execution watchdog returned $exit_code instead of 143" >&2
    cat "$TEST_ROOT/max-time.out" >&2
    exit 1
}
grep -Fq '任务超时 (1s)' "$TEST_ROOT/max-time.out"
if grep -Fq '排队等待超时' "$TEST_ROOT/max-time.out"; then
    echo 'error: execution timeout was reported as queue timeout' >&2
    exit 1
fi

# A queued task gets its file owner's limit at dispatch. Use a short global
# cap, and then grant that owner enough time to finish the very same workload.
owner=$(id -un)
source "$REPO_DIR/src/schedulers/_runtime_caps.sh"
parse_user_runtime_caps 'alice=3600,bob=0'
valid_runtime_seconds 0008
valid_runtime_seconds 0
valid_runtime_seconds 4294967295
if valid_runtime_seconds 4294967296; then echo "accepted wrapped timer" >&2; exit 1; fi
if valid_runtime_seconds 18446744073709551616; then echo "accepted overflowing cap" >&2; exit 1; fi
for invalid in 'alice=-1' 'alice=0,alice=3' 'alice=1,' 'alice=18446744073709551616'; do
    if parse_user_runtime_caps "$invalid"; then echo "accepted invalid cap: $invalid" >&2; exit 1; fi
    [[ "${USER_RUNTIME_CAPS[*]}" == 'alice=3600 bob=0' ]]
done

cp "$daemon_config" "$daemon_config.base"
reload_caps() {
    # Append the assignment verbatim to exercise whitespace and EOF handling.
    cp "$daemon_config.base" "$daemon_config.new"
    printf 'MAX_TIME_HARD_CAP=1\n%s' "$1" >> "$daemon_config.new"
    mv "$daemon_config.new" "$daemon_config"
    local reloads
    reloads=$(grep -c 'config reloaded:' "$daemon_logs/taskqueue.log" || true)
    kill -HUP "$DAEMON_PID"
    for ((i=0; i<50; i++)); do
        if (( $(grep -c 'config reloaded:' "$daemon_logs/taskqueue.log" || true) > reloads )); then return 0; fi
        sleep .1
    done
    return 1
}
cap_test() {
    TASKQUEUE_CONF="$daemon_config" timeout 12 bash "$REPO_DIR/task-submit.sh" \
        --no-device --max-time "$1" --run 'sleep 2' > "$TEST_ROOT/cap.out" 2>&1
}
reload_caps "  MAX_TIME_HARD_CAP_BY_USER='$owner=5'"$'\n'
cap_test 0
grep -Fq '(max_time=5s)' "$daemon_logs/taskqueue.log"
TASKQUEUE_CONF="$daemon_config" bash "$REPO_DIR/task-submit.sh" --list > "$TEST_ROOT/list.out"
grep -Fxq "           │ 例外用户：$owner（5 秒）" "$TEST_ROOT/list.out"

# Invalid overrides retain the last valid caps, while the independent runtime
# device whitelist must still pick up a removal in the same SIGHUP.
printf '1\n' > "$daemon_state/available_devices"
reload_caps "MAX_TIME_HARD_CAP_BY_USER='$owner=0,$owner=1'"
grep -Fq 'invalid MAX_TIME_HARD_CAP_BY_USER' "$daemon_logs/taskqueue.log"
grep -Fq 'loaded runtime devices: 1' "$daemon_logs/taskqueue.log"
cap_test 0
[[ $(grep -Fc '(max_time=5s)' "$daemon_logs/taskqueue.log") -eq 2 ]]

# The final assignment is valid shell configuration without a trailing LF.
reload_caps "MAX_TIME_HARD_CAP_BY_USER='$owner=0'"
cap_test 0
grep -Fq '(max_time=0s)' "$daemon_logs/taskqueue.log"
TASKQUEUE_CONF="$daemon_config" bash "$REPO_DIR/task-submit.sh" --list > "$TEST_ROOT/list.out"
grep -Fxq "           │ 例外用户：$owner（不限时）" "$TEST_ROOT/list.out"

# An invalid global cap must not silently disable a previously valid limit.
reload_caps 'MAX_TIME_HARD_CAP=18446744073709551616'
grep -Fq 'invalid MAX_TIME_HARD_CAP;' "$daemon_logs/taskqueue.log"
grep 'config reloaded:' "$daemon_logs/taskqueue.log" | tail -1 | grep -Fq 'hard_cap=1 '
TASKQUEUE_CONF="$daemon_config" bash "$REPO_DIR/task-submit.sh" --list > "$TEST_ROOT/list.out"
grep -Fq "默认上限配置异常" "$TEST_ROOT/list.out"

reload_caps ""
if cap_test 18446744073709551616; then echo 'expected host cap to expire' >&2; exit 1; fi
grep -Fq '任务超时 (1s)' "$TEST_ROOT/cap.out"

echo 'queue timeout tests passed'
