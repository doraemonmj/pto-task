#!/usr/bin/env bash
# Priority ordering contract: granted users and aged ordinary tasks share the
# priority queue. Incomplete metadata pauses dispatch until the next tick.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf "$TEST_ROOT"' EXIT

PENDING_DIR="$TEST_ROOT/pending"
FAKE_BIN="$TEST_ROOT/fake-bin"
mkdir -p "$PENDING_DIR" "$FAKE_BIN" "$TEST_ROOT/running" "$TEST_ROOT/done"
LOG_FILE="$TEST_ROOT/scheduler.log"
PRIORITY_FILE="$TEST_ROOT/priority.conf"
PRIORITY_STAT_FIXTURE="$TEST_ROOT/stat.fixture"
PRIORITY_STAT_CALLS="$TEST_ROOT/stat.calls"
export PRIORITY_STAT_FIXTURE PRIORITY_STAT_CALLS

AVAILABLE_DEVICES="0,1,2,3,4"
RUNTIME_DEVICES=""
IN_USE_SET=","
CURRENT_JOBS=0
MAX_CONCURRENT=4
MAX_CONCURRENT_8_CARD_TASKS=0
RUNNING_8_CARD_TASKS=0
SCHEDULER_MODE=contract_test

fail() {
    echo "error: $*" >&2
    exit 1
}

assert_eq() {
    local expected="$1" actual="$2" label="$3"
    [[ "$actual" == "$expected" ]] ||
        fail "$label: expected '$expected', got '$actual'"
}

log() {
    printf '%s\n' "$*" >> "$LOG_FILE"
}

read_field() {
    local wanted="$1" file="$2" key value
    [[ -f "$file" ]] || return 1
    if [[ "$wanted" == DEVICE && "${file##*/}" == task_tail_* ]]; then
        printf '%s\n' "$file" >> "$TEST_ROOT/tail-device-reads"
    fi
    while IFS='=' read -r key value; do
        if [[ "$key" == "$wanted" ]]; then
            printf '%s' "$value"
            return 0
        fi
    done < "$file"
    return 1
}

device_request_count() {
    local -a ids
    case "$1" in
        ""|none) printf '0' ;;
        auto) printf '1' ;;
        auto:*) printf '%s' "${1#auto:}" ;;
        *) IFS=, read -ra ids <<< "$1"; printf '%s' "${#ids[@]}" ;;
    esac
}

# The ordering code reads owner and ctime through the external `stat` command,
# so the fixture can script any ownership/age combination without root or sleep.
cat > "$FAKE_BIN/stat" <<'EOF'
#!/usr/bin/env bash
if [[ "$1" == -c && "$2" == '%u:%a' && ( "$4" == "$PRIORITY_TEST_BOOST" || "$4" == "$EMERGENCY_TEST_FILE" ) ]]; then
    printf '%s\n' "${PRIORITY_TEST_MODE:-0:644}"
    exit 0
fi
if [[ "${1:-}" == '--printf=%U %.9Z %n\0' ]]; then
    printf 'called\n' >> "${PRIORITY_STAT_CALLS:?}"
    [[ "${PRIORITY_STAT_FAIL:-0}" == 1 ]] && exit 1
    [[ -r "${PRIORITY_STAT_FIXTURE:-}" ]] || exit 1
    [[ -z "${PRIORITY_CANCEL_DURING_STAT:-}" ]] || rm -f "$PRIORITY_CANCEL_DURING_STAT"
    cat "$PRIORITY_STAT_FIXTURE"
    exit 0
fi
exec /usr/bin/stat "$@"
EOF
chmod 755 "$FAKE_BIN/stat"
PATH="$FAKE_BIN:$PATH"

# shellcheck source=../src/schedulers/_core.sh
load_scheduler() { source "$REPO_DIR/src/schedulers/_core.sh"; }
load_scheduler

NOW="$(printf '%(%s)T' -1)"
FUTURE=$((NOW + 86400))
PAST=$((NOW - 86400))

make_task() {
    printf 'DEVICE=none\n' > "$PENDING_DIR/$1"
}

# add_entry <task_id> <owner> <age_seconds> [nine-digit fraction]
add_entry() {
    printf '%s %s.%s %s\0' "$2" "$((NOW - $3))" "${4:-000000000}" "$PENDING_DIR/$1" \
        >> "$PRIORITY_STAT_FIXTURE"
}

reset_case() {
    rm -f "$PENDING_DIR"/{task_*,$QUEUE_SHORT_GLOB}
    rm -f "$PRIORITY_TEST_BOOST"
    : > "$PRIORITY_STAT_FIXTURE"
    rm -f "$PRIORITY_STAT_CALLS"
    : > "$PRIORITY_FILE"
    CURRENT_JOBS=0
    PRIORITY_AGING_SECONDS=1800
    SCHEDULER_ORDERED_TASKS=()
    unset PRIORITY_STAT_FAIL PRIORITY_CANCEL_DURING_STAT
}

ordered_basenames() {
    local file out=""
    scheduler_order_pending_tasks
    for file in "${SCHEDULER_ORDERED_TASKS[@]}"; do
        out+="${out:+ }$(basename "$file")"
    done
    printf '%s' "$out"
}

grant() {
    printf '%s %s %s\n' "$1" "$2" "${3:-$PAST}" > "$PRIORITY_FILE"
}

OLD=task_20260101_000001_101
NEW=task_20260101_000002_102
export PRIORITY_TEST_BOOST="${PRIORITY_FILE%.conf}-boost.conf"
export EMERGENCY_TEST_FILE="${PRIORITY_FILE%.conf}-emergency.conf"

# Baseline: below the aging threshold and without a grant, glob order stands.
reset_case
make_task "$OLD"
make_task "$NEW"
add_entry "$OLD" alice 100
add_entry "$NEW" bob 10
assert_eq "$OLD $NEW" "$(ordered_basenames)" "plain FIFO baseline"

# An unexpired grant moves its owner's task into the head bucket.
grant bob "$FUTURE"
assert_eq "$NEW $OLD" "$(ordered_basenames)" "granted owner takes the head"

# An expired grant grants nothing; the ledger needs no cleanup for that.
grant bob "$PAST"
assert_eq "$OLD $NEW" "$(ordered_basenames)" "expired grant is ignored"

# Aging: an ordinary task past the threshold joins the head bucket and keeps
# FIFO order inside it, so a grant can only reorder younger tasks.
reset_case
T1=task_20260101_000001_201
T2=task_20260101_000002_202
T3=task_20260101_000003_203
make_task "$T1"
make_task "$T2"
make_task "$T3"
add_entry "$T1" carol 60
add_entry "$T2" dave 5000
add_entry "$T3" bob 5
grant bob "$FUTURE"
assert_eq "$T2 $T3 $T1" "$(ordered_basenames)" "aged task joins the head bucket"

# Exercise the actual CLI with the same ledger and stat records as dispatch.
list_conf="$TEST_ROOT/taskqueue.conf"
printf 'STATE_DIR="%s"\n' "$TEST_ROOT" > "$list_conf"
ln -s "$PRIORITY_FILE" "$TEST_ROOT/taskqueue-priority.conf"
list_pending_rows() {
    TASKQUEUE_CONF="$list_conf" bash "$REPO_DIR/task-submit.sh" --list "$@" |
        awk '/^排队中$/{pending=1;next} /^最近完成$/{pending=0}
             pending && $1 ~ /^#[0-9]+$/ {
                 rank = match($0, /\[优先 #[0-9]+\]/) ? substr($0, RSTART, RLENGTH) : "-"
                 print $2, rank
             }'
}
assert_eq "$(printf '%s\n' "$T2 [优先 #1]" "$T3 [优先 #2]" "$T1 -")" \
    "$(list_pending_rows)" "list ranks aged and granted tasks in dispatch order"
printf 'PRIORITY_AGING_SECONDS=0\n' >> "$list_conf"
assert_eq "$(printf '%s\n' "$T1 -" "$T2 -" "$T3 -")" \
    "$(list_pending_rows)" "list honors disabled priority"
sed -i '/^PRIORITY_AGING_SECONDS=/d' "$list_conf"
failed_list=$(PRIORITY_STAT_FAIL=1 TASKQUEUE_CONF="$list_conf" bash "$REPO_DIR/task-submit.sh" --list)
[[ "$failed_list" == *优先队列顺序暂不可用* && "$failed_list" == *"$T2"* && "$failed_list" != *'[优先 #'* ]] ||
    fail "unavailable ordering must preserve task visibility without guessing ranks"

# A granted task enters first, then an ordinary task ages in, then another
# granted task arrives. The oldest submission must occupy the middle.
reset_case
make_task "$T1"
make_task "$T2"
make_task "$T3"
add_entry "$T1" carol 1860
add_entry "$T2" bob 600
add_entry "$T3" bob 5
grant bob "$FUTURE"
assert_eq "$T2 $T1 $T3" "$(ordered_basenames)" "aging appends behind existing priority tasks"

# A new grant admits existing tasks at grant time. Tasks that had already
# aged in retain their earlier eligibility timestamp.
reset_case
make_task "$T1"
make_task "$T2"
make_task "$T3"
add_entry "$T1" bob 1500
add_entry "$T2" carol 2000
add_entry "$T3" bob 2100
grant bob "$FUTURE" "$((NOW - 60))"
assert_eq "$T3 $T2 $T1" "$(ordered_basenames)" "late grant respects prior aging"

# Keep the scheduler, the five detailed entries and the compact tail in
# agreement across a late grant, prior aging and both ID formats.
add_entry 0101ee000004 bob 70
add_entry 0101ee000005 bob 65
add_entry 0101ee000006 bob 30
add_entry 0101ee000007 carol 10
for id in 0101ee00000{4..7}; do make_task "$id"; done
expected_order="$T3 $T2 $T1 0101ee000004 0101ee000005 0101ee000006 0101ee000007"
assert_eq "$expected_order" "$(ordered_basenames)" "mixed IDs preserve entry order"
expected_rows=$(printf '%s\n' "$T3 [优先 #1]" "$T2 [优先 #2]" "$T1 [优先 #3]" \
    "0101ee000004 [优先 #4]" "0101ee000005 [优先 #5]" "0101ee000006 [优先 #6]" "0101ee000007 -")
assert_eq "$expected_rows" "$(list_pending_rows)" "priority order across the compact boundary"
assert_eq "$expected_rows" "$(list_pending_rows --all)" "expanded queue preserves ranks"

# Aging disabled: the mechanism is off entirely, including grant evaluation,
# so no file metadata is read at all.
reset_case
make_task "$T1"
make_task "$T2"
make_task "$T3"
add_entry "$T1" carol 60
add_entry "$T2" dave 5000
add_entry "$T3" bob 5
grant bob "$FUTURE"
PRIORITY_AGING_SECONDS=0
assert_eq "$T1 $T2 $T3" "$(ordered_basenames)" "aging 0 restores plain FIFO"
[[ ! -e "$PRIORITY_STAT_CALLS" ]] || fail "aging 0 still read file metadata"

# A non-numeric threshold (core default when the daemon did not vet it) is
# also treated as disabled rather than as "age everything".
PRIORITY_AGING_SECONDS=abc
assert_eq "$T1 $T2 $T3" "$(ordered_basenames)" "invalid threshold disables ordering"

# Malformed and unknown-user lines grant nothing; the valid line still counts.
reset_case
make_task "$OLD"
make_task "$NEW"
add_entry "$OLD" alice 100
add_entry "$NEW" bob 10
cat > "$PRIORITY_FILE" <<EOF
# user expiry_epoch granted_epoch
garbage
alice notanumber $NOW
!bad user $FUTURE $NOW
bob $PAST $PAST
bob $FUTURE $NOW
EOF
assert_eq "$NEW $OLD" "$(ordered_basenames)" "malformed ledger lines are ignored"

# A missing ledger is not an error.
reset_case
make_task "$OLD"
make_task "$NEW"
add_entry "$OLD" alice 100
add_entry "$NEW" bob 10
PRIORITY_FILE="$TEST_ROOT/absent.conf"
assert_eq "$OLD $NEW" "$(ordered_basenames)" "missing ledger keeps FIFO"
PRIORITY_FILE="$TEST_ROOT/priority.conf"

# Environment sidecars are not tasks and must not occupy a queue slot.
reset_case
make_task "$OLD"
printf 'K=V\n' > "$PENDING_DIR/$OLD.env"
add_entry "$OLD" alice 100
assert_eq "$OLD" "$(ordered_basenames)" "env sidecar is excluded"

# Dispatch using the shipped backfill policy with an in-memory occupancy set
# and a successful claim modelled by removing the pending file.
source "$REPO_DIR/src/schedulers/backfill.sh"
any_device_in_use() { scheduler_devices_intersect "$1" "$BUSY_DEVICES"; }
resolve_device_request() {
    scheduler_find_free_devices "$(device_request_count "$3")" "$4"
}
start_pending_task() {
    rm "$1"
    STARTED+="${STARTED:+ }$2"
    BUSY_DEVICES+=",${3}"
    CURRENT_JOBS=$((CURRENT_JOBS + 1))
}

# The older, larger priority task has the lexically later ID. One nanosecond
# must decide their order even at modern (ten-digit) epoch times.
reset_case
EARLIER=task_20260101_000001_999
LATER=task_20260101_000001_111
printf 'DEVICE=auto:4\nDEVICE_POOL=0,1,2,3\n' > "$PENDING_DIR/$EARLIER"
make_task "$LATER"
add_entry "$LATER" bob 10 900000002
add_entry "$EARLIER" bob 10 900000001
grant bob "$FUTURE"
BUSY_DEVICES=2
STARTED=""
scheduler_schedule_tick
assert_eq "" "$STARTED" "younger task in same second cannot pass blocked head"
BUSY_DEVICES=""
scheduler_schedule_tick
assert_eq "$EARLIER $LATER" "$STARTED" "subsecond FIFO"

reset_case
make_task "$EARLIER"
make_task "$LATER"
add_entry "$EARLIER" bob 10 900000001
add_entry "$LATER" alice 10 900000001
grant bob "$FUTURE"
printf 'alice %s %s\n' "$FUTURE" "$PAST" >> "$PRIORITY_FILE"
assert_eq "$LATER $EARLIER" "$(ordered_basenames)" "equal timestamps use task ID"

# Mixed queues use one metadata batch, even when IDs are in reverse order.
reset_case
SHORT_FIRST=1231ffffffff
SHORT_LAST=010100000000
make_task "$SHORT_FIRST"
make_task "$SHORT_LAST"
make_task "$OLD"
add_entry "$SHORT_LAST" alice 10 900000002
add_entry "$OLD" alice 10 900000001
add_entry "$SHORT_FIRST" bob 10 900000001
assert_eq "$SHORT_FIRST $OLD $SHORT_LAST" "$(ordered_basenames)" "mixed FIFO and exact ties"
assert_eq "called" "$(cat "$PRIORITY_STAT_CALLS")" "mixed FIFO reuses the priority stat batch"
grant alice "$FUTURE"
assert_eq "$OLD $SHORT_LAST $SHORT_FIRST" "$(ordered_basenames)" "mixed priority FIFO"

# Emergency access overrides a per-ID boost without losing its original rank.
printf '%s %s900000001 %s000000000\n' "$SHORT_FIRST" "$((NOW-10))" "$FUTURE" > "$PRIORITY_TEST_BOOST"
printf 'alice %s %s\n' "$NOW" "$((NOW+300))" > "$EMERGENCY_TEST_FILE"
scheduler_order_pending_tasks
assert_eq "2 1 3" "$SCHEDULER_EMERGENCY_COUNT $SCHEDULER_BOOST_COUNT $SCHEDULER_PRIORITY_COUNT" "mixed emergency counts"
assert_eq "$OLD $SHORT_LAST $SHORT_FIRST" "$(ordered_basenames)" "mixed emergency FIFO ahead of boost"
rm -f "$EMERGENCY_TEST_FILE"
assert_eq "$SHORT_FIRST $OLD $SHORT_LAST" "$(ordered_basenames)" "mixed boost restored after revocation"

# Already ordered IDs with a shared ctime need no external sort.
reset_case
make_task "$SHORT_FIRST"
make_task "$SHORT_LAST"
add_entry "$SHORT_FIRST" bob 10 900000001
add_entry "$SHORT_LAST" bob 10 900000001
(
    sort() { return 1; }
    scheduler_order_pending_tasks || fail "ordered short IDs invoked sort"
    assert_eq "$PENDING_DIR/$SHORT_LAST $PENDING_DIR/$SHORT_FIRST" "${SCHEDULER_ORDERED_TASKS[*]}" "ordered short IDs"
)

# Check both total and partial stat failure through dispatch. The known task
# is runnable, but the unread task may outrank it.
reset_case
make_task "$T1"
make_task "$T2"
add_entry "$T2" bob 5
grant bob "$FUTURE"
STARTED=""
export PRIORITY_STAT_FAIL=1
if scheduler_schedule_tick; then fail "total metadata failure went undetected"; fi
assert_eq "" "$STARTED" "no dispatch after total stat failure"
unset PRIORITY_STAT_FAIL
if scheduler_schedule_tick; then fail "partial metadata failure went undetected"; fi
assert_eq "" "$STARTED" "no dispatch after partial stat failure"
add_entry "$T1" alice 5000
scheduler_schedule_tick
assert_eq "$T1 $T2" "$STARTED" "retry starts the previously unread aged head first"

reset_case
make_task "$T1"
make_task "$T2"
add_entry "$T2" bob 5
export PRIORITY_CANCEL_DURING_STAT="$PENDING_DIR/$T1"
STARTED=""
scheduler_schedule_tick
assert_eq "$T2" "$STARTED" "missing metadata for a cancelled file does not stall dispatch"

# A submitted request with or without a task-local pool survives a temporary
# runtime restriction and still precedes ordinary work when cards return.
for task_pool in '' '0,1,2,3'; do
    reset_case
    printf 'DEVICE=auto:4\nDEVICE_POOL=%s\n' "$task_pool" > "$PENDING_DIR/$T1"
    make_task "$T2"
    add_entry "$T1" bob 10
    add_entry "$T2" alice 5
    grant bob "$FUTURE"
    RUNTIME_DEVICES="0,1"
    BUSY_DEVICES=""
    STARTED=""
    scheduler_schedule_tick
    [[ -f "$PENDING_DIR/$T1" ]] || fail "runtime pool shrink removed the priority head"
    assert_eq "" "$STARTED" "temporarily narrowed pool blocks later starts"
    RUNTIME_DEVICES=""
    scheduler_schedule_tick
    assert_eq "$T1 $T2" "$STARTED" "restoring capacity unblocks the original request"
done

reset_case
make_task "$T1"
printf 'DEVICE=auto:4\nDEVICE_POOL=0,1,2,3\n' > "$PENDING_DIR/$T2"
printf 'DEVICE=4\n' > "$PENDING_DIR/$T3"
add_entry "$T1" alice 5
add_entry "$T2" bob 10
add_entry "$T3" bob 5
grant bob "$FUTURE"
BUSY_DEVICES=1
STARTED=""
scheduler_schedule_tick
assert_eq "" "$STARTED" "waiting priority head blocks a younger priority job and ordinary CPU work"
BUSY_DEVICES=""
scheduler_schedule_tick
assert_eq "$T2 $T3 $T1" "$STARTED" "freeing last card drains priority and resumes backfill in the same tick"

reset_case
printf 'DEVICE=0,1,2,3,4,5,6,7\n' > "$PENDING_DIR/$T1"
make_task "$T2"
add_entry "$T1" alice 5000
add_entry "$T2" bob 10
grant bob "$FUTURE"
MAX_CONCURRENT_8_CARD_TASKS=1
RUNNING_8_CARD_TASKS=1
STARTED=""
scheduler_schedule_tick
assert_eq "" "$STARTED" "aged ordinary head waiting on eight-card cap blocks granted user"
rm "$PENDING_DIR/$T1"
scheduler_schedule_tick
assert_eq "$T2" "$STARTED" "cancelling the capped head unblocks dispatch"
MAX_CONCURRENT_8_CARD_TASKS=0
RUNNING_8_CARD_TASKS=0

reset_case
printf 'DEVICE=0,1\n' > "$PENDING_DIR/$T1"
make_task "$T2"
add_entry "$T1" bob 10
add_entry "$T2" alice 5
grant bob "$FUTURE"
BUSY_DEVICES=1
STARTED=""
scheduler_schedule_tick
assert_eq "" "$STARTED" "active grant blocks ordinary backfill"
[[ "$SCHEDULER_WAIT_ROWS" == *"$T1 device_in_use - -"* ]] || fail "missing head reason"
[[ "$SCHEDULER_WAIT_ROWS" == *"$T2 priority $T1 -"* ]] || fail "missing blocking priority task"
grant bob "$PAST"
scheduler_schedule_tick
assert_eq "$T2" "$STARTED" "expired grant restores ordinary backfill"

# One start-triggered pass over the original snapshot. Use real grant/aging
# metadata and the shipped policies. Give each case independent host state.
add_job() {
    local id=$1 request=$2 owner=$3 age=$4 pool=${5:-}
    printf 'DEVICE=%s\nDEVICE_POOL=%s\n' "$request" "$pool" > "$PENDING_DIR/$id"
    add_entry "$id" "$owner" "$age"
}

(
    AVAILABLE_DEVICES=0,1,2,3,4,5,6,7
    MAX_CONCURRENT=8
    nodes="$TEST_ROOT/device-nodes"
    mkdir "$nodes"
    touch "$nodes"/davinci{0..7} "$nodes/davinci0_aux"
    next_case() {
        reset_case
        STARTED=""
        BUSY_DEVICES=""
        grant bob "$FUTURE"
    }

    next_case
    add_job task_A auto:4 bob 500
    add_job task_B auto:8 alice 2200  # aged into priority 400 seconds ago
    add_job task_C 0,1 bob 300         # overlaps A
    add_job task_D auto:2 bob 200
    add_job task_E auto:2 alice 50
    add_job task_F none alice 30
    scheduler_schedule_tick "$nodes"
    assert_eq "task_A task_D task_E" "$STARTED" "single pass fills all four spare cards in priority order"
    add_job task_G auto alice 1
    BUSY_DEVICES=0,1,2,3
    CURRENT_JOBS=1
    scheduler_schedule_tick "$nodes"
    assert_eq "task_A task_D task_E" "$STARTED" "completion and a later submission cannot reopen the pass"
    BUSY_DEVICES=""
    CURRENT_JOBS=0
    scheduler_schedule_tick "$nodes"
    assert_eq "task_A task_D task_E task_B" "$STARTED" "waiting eight-card task starts when all cards return"

    next_case
    add_job task_A 0 bob 500
    add_job task_B 1 bob 400
    add_job task_C 0,1 bob 300
    add_job task_D 2,3 bob 200
    add_job task_E 4,5,6 alice 100
    add_job task_F none alice 90
    add_job task_G 7 alice 80
    scheduler_schedule_tick "$nodes"
    assert_eq "task_A task_B task_G" "$STARTED" "runnable heads go first; fixed blocked head only admits smaller device jobs"

    next_case
    MAX_CONCURRENT=2
    add_job task_A 0,1,2,3 bob 400
    add_job task_B auto:8 bob 300
    add_job task_C 4 bob 200
    add_job task_D 5 alice 100
    scheduler_schedule_tick "$nodes"
    assert_eq "task_A task_C" "$STARTED" "backfill stops at the concurrency limit"
    MAX_CONCURRENT=8

    next_case
    MAX_CONCURRENT_8_CARD_TASKS=1
    RUNNING_8_CARD_TASKS=1
    add_job task_A 0 bob 300
    add_job task_B auto:8 bob 200
    add_job task_C 7 alice 100
    scheduler_schedule_tick "$nodes"
    assert_eq "task_A" "$STARTED" "eight-card admission cap does not open backfill"
    MAX_CONCURRENT_8_CARD_TASKS=0
    RUNNING_8_CARD_TASKS=0

    next_case
    add_job task_A auto:3 bob 300 0,1  # structurally impossible head is rejected
    add_job task_B 0,1 bob 200
    add_job task_C 7 alice 100
    RUNNING_DIR="$TEST_ROOT/rejected"
    mkdir -p "$RUNNING_DIR"
    parse_task_file() { :; }
    write_reject() { :; }
    BUSY_DEVICES=0
    scheduler_schedule_tick "$nodes"
    assert_eq "" "$STARTED" "rejecting a head does not open backfill"
    [[ -e "$RUNNING_DIR/task_A" ]] || fail "invalid head was not claimed for rejection"

    next_case
    add_job task_A auto:8 alice 100
    add_job task_B auto:2 alice 50
    BUSY_DEVICES=0
    scheduler_schedule_tick "$nodes"
    assert_eq "task_B" "$STARTED" "ordinary-only queue still backfills without a priority start"

    (
        next_case
        add_job task_A 0 bob 300
        add_job task_B 0,1 bob 200
        scheduler_task_started() {
            if [[ "$1" == task_A ]]; then add_job task_C 2 alice 100; fi
        }
        scheduler_schedule_tick "$nodes"
        scheduler_schedule_tick "$nodes"
        assert_eq "task_A" "$STARTED" "an arrival during the triggering tick misses its snapshot"
    )

    (
        next_case
        add_job task_A 0 bob 300
        add_job task_B 1,2 bob 200
        add_job task_C 3 alice 100
        start_pending_task() {
            if [[ "$2" == task_B ]]; then return 1; fi
            rm "$1"
            STARTED+="${STARTED:+ }$2"
            BUSY_DEVICES+=",$3"
        }
        scheduler_schedule_tick "$nodes"
        assert_eq "task_A" "$STARTED" "a failed claim of the next head is not a device wait"
    )

    (
        next_case
        add_job task_A 0 bob 500
        add_job task_B 0,1 bob 400
        add_job task_C 0,3 bob 300
        add_job task_D 2 alice 200
        add_job task_E 3,4 alice 100
        scheduler_task_started() {
            if [[ "$1" == task_D ]]; then rm "$PENDING_DIR/task_B"; fi
        }
        scheduler_schedule_tick "$nodes"
        assert_eq "task_A task_D" "$STARTED" "cancelling the barrier ends this pass before a later job can jump the new head"
        scheduler_schedule_tick "$nodes"
        assert_eq "task_A task_D" "$STARTED" "new head keeps the later job pending while its card is occupied"
        BUSY_DEVICES=2
        CURRENT_JOBS=1
        scheduler_schedule_tick "$nodes"
        assert_eq "task_A task_D task_C" "$STARTED" "new head claims its cards first after release"
    )

    (
        next_case
        add_job task_A 0 bob 300
        add_job task_B 0,1 bob 200
        add_job task_D 2 alice 100
        scheduler_consider_task() {
            if any_device_in_use "$3"; then
                scheduler_plan_defer device_in_use
            else
                if [[ "$2" == task_D ]]; then rm "$PENDING_DIR/task_B"; fi
                scheduler_plan_start "$3" runnable
            fi
        }
        scheduler_schedule_tick "$nodes"
        assert_eq "task_A" "$STARTED" "cancellation during planning is checked before the backfill claim"
    )

    for first in 8 4; do
        next_case
        add_job task_A "auto:$first" bob 300
        add_job task_B auto:8 bob 200
        expected=task_A
        if (( first == 4 )); then
            add_job task_C 4,5,6,7 alice 100
            expected="task_A task_C"
        fi
        for (( i=0; i<150; i++ )); do add_job "task_tail_$i" auto alice 10; done
        scheduler_schedule_tick "$nodes"
        assert_eq "$expected" "$STARTED" "full inventory stops the backfill pass"
        [[ ! -e "$TEST_ROOT/tail-device-reads" ]] || fail "full host still inspected a tail request"
    done

    next_case
    add_job task_A auto:8 bob 500
    add_job task_B none bob 400
    add_job task_C none alice 100
    scheduler_schedule_tick "$nodes"
    assert_eq "task_A task_B task_C" "$STARTED" "full devices do not prevent CPU work without a waiting head"

    # Neither a saturated auto allowlist nor an unknown inventory proves that
    # explicit requests cannot run. A physical inventory can have gaps.
    (
        AVAILABLE_DEVICES=0
        sparse="$TEST_ROOT/sparse-devices"
        empty="$TEST_ROOT/unknown-devices"
        mkdir "$sparse" "$empty"
        touch "$sparse"/davinci{0,9} "$empty/davinci_manager"
        for inventory in "$sparse" "$empty"; do
            next_case
            add_job task_A 0 bob 300
            add_job task_B 0,9 bob 200
            add_job task_C 9 alice 100
            scheduler_schedule_tick "$inventory"
            assert_eq "task_A task_C" "$STARTED" "explicit card outside the auto pool stays eligible"
        done
    )

    next_case
    source "$REPO_DIR/src/schedulers/pool_aware_reservation.sh"
    add_job task_A 0 bob 400
    add_job task_B auto:4 bob 300 0,1,2,3
    add_job task_C 1,2 bob 200
    add_job task_D auto:2 alice 100 4,5
    scheduler_schedule_tick "$nodes"
    assert_eq "task_A task_D" "$STARTED" "backfill respects the waiting head's reserved pool"
)

# Exercise the real CLI and claim boundary together. Hold a backfill between
# its barrier check and rename, then start cancellation from another process.
(
    reset_case
    RUNNING_DIR="$TEST_ROOT/running"
    mkdir -p "$RUNNING_DIR"
    head=task_20260101_100000_301
    small=task_20260101_100001_302
    make_task "$head"
    make_task "$small"
    mv() {
        touch "$TEST_ROOT/inside-claim"
        for ((i=0; i<200; i++)); do
            [[ -e "$TEST_ROOT/allow-claim" ]] && break
            sleep .03
        done
        [[ -e "$TEST_ROOT/allow-claim" ]] && command mv "$@"
    }
    scheduler_claim_pending "$PENDING_DIR/$small" "$small" "$PENDING_DIR/$head" &
    claim=$!
    for ((i=0; i<200; i++)); do [[ -e "$TEST_ROOT/inside-claim" ]] && break; sleep .03; done
    [[ -e "$TEST_ROOT/inside-claim" ]]
    cat > "$FAKE_BIN/flock" <<'SH'
#!/bin/bash
if [[ $1 == -x ]]; then touch "$CANCEL_STARTED"; fi
exec /usr/bin/flock "$@"
SH
    chmod +x "$FAKE_BIN/flock"
    CANCEL_STARTED="$TEST_ROOT/cancelling" TASKQUEUE_CONF="$list_conf" \
        bash "$REPO_DIR/task-submit.sh" --cancel "$head" >/dev/null &
    cancel=$!
    for ((i=0; i<200; i++)); do [[ -e "$TEST_ROOT/cancelling" ]] && break; sleep .03; done
    [[ -e "$TEST_ROOT/cancelling" && -f "$PENDING_DIR/$head" ]]
    touch "$TEST_ROOT/allow-claim"
    wait "$claim"
    wait "$cancel"
    [[ ! -e "$PENDING_DIR/$head" && -e "$RUNNING_DIR/$small" ]]
    make_task "$small"
    if scheduler_claim_pending "$PENDING_DIR/$small" "$small" "$PENDING_DIR/$head"; then
        fail "a previously cancelled head allowed a backfill start"
    fi
    rm "$FAKE_BIN/flock"
)

# A batch outranks both user grants and aged jobs. When the first member
# starts, a blocked second member must not open same-tick backfill.
(
    reset_case
    AVAILABLE_DEVICES=0,1,2,3,4,5,6,7
    MAX_CONCURRENT=8
    BUSY_DEVICES=""
    STARTED=""
    T4=task_20260101_000004_204
    grant bob "$FUTURE"
    add_job "$T1" auto alice 2100
    add_job "$T2" auto:2 bob 120
    add_job "$T3" auto:8 carol 80
    add_job "$T4" auto:2 carol 40
    printf '%s %s000000000 %s000000000\n' \
        "$T4" "$((NOW-40))" "$FUTURE" "$T3" "$((NOW-80))" "$FUTURE" > "$PRIORITY_TEST_BOOST"
    priority_load_boosts "$((FUTURE * 1000000000 - 1))"
    assert_eq 2 "${#PRIORITY_BOOST_RANK[@]}" "last nanosecond before expiry"
    priority_load_boosts "$((FUTURE * 1000000000))"
    assert_eq 0 "${#PRIORITY_BOOST_RANK[@]}" "deadline is exclusive"
    assert_eq "$T4 $T3 $T1 $T2" "$(ordered_basenames)" "emergency batch ahead of aging and grants"
    assert_eq "$T1 $T2 $T3 $T4" "$(PRIORITY_AGING_SECONDS=0 ordered_basenames)" "disabled boosts"
    assert_eq "$T1 $T2 $T3 $T4" "$(PRIORITY_TEST_MODE=1001:644 ordered_basenames)" "non-root ledger"
    assert_eq "$T1 $T2 $T3 $T4" "$(PRIORITY_TEST_MODE=0:664 ordered_basenames)" "writable ledger"
    (
        source "$REPO_DIR/src/schedulers/pool_aware_reservation.sh"
        scheduler_schedule_tick
        assert_eq "$T4" "$STARTED" "reservations also respect the emergency barrier"
        printf 'DEVICE=auto:2\n' > "$PENDING_DIR/$T4"
    )
    scheduler_schedule_tick
    assert_eq "$T4" "$STARTED" "no backfill past the next boosted request"
    : > "$PRIORITY_STAT_FIXTURE"
    add_entry "$T1" alice 2100
    add_entry "$T2" bob 120
    add_entry "$T3" carol 80
    scheduler_schedule_tick
    assert_eq "$T4" "$STARTED" "boost still blocks on subsequent ticks"
    BUSY_DEVICES=""
    CURRENT_JOBS=0
    scheduler_schedule_tick
    assert_eq "$T4 $T3" "$STARTED" "next boost receives all eight cards"
    : > "$PRIORITY_STAT_FIXTURE"
    add_entry "$T1" alice 2100
    add_entry "$T2" bob 120
    assert_eq "$T1 $T2" "$(ordered_basenames)" "resumes original priority order"

    # Expiring a boost does not discard the independent aging qualification.
    printf '%s %s000000000 %s000000000\n' \
        "$T2" "$((NOW-120))" "$PAST" "$T1" "$((NOW-2100))" "$PAST" > "$PRIORITY_TEST_BOOST"
    scheduler_order_pending_tasks
    assert_eq 0 "$SCHEDULER_BOOST_COUNT" "no expired boosts"
    assert_eq 2 "$SCHEDULER_PRIORITY_COUNT" "aging and grants survive expiry"
    assert_eq "$T1 $T2" "$(ordered_basenames)" "expired boost follows original entry time"
)

# Emergency grants outrank manual boosts, aging and ordinary grants. Classify
# by publication owner even if the request's SUBMIT_USER says otherwise.
(
    reset_case
    AVAILABLE_DEVICES=0,1,2,3,4,5,6,7
    MAX_CONCURRENT=8
    BUSY_DEVICES=""
    STARTED=""
    T4=task_20260101_000004_204
    T5=task_20260101_000005_205
    grant bob "$FUTURE"
    add_job "$T1" auto alice 2300
    add_job "$T2" auto bob 300
    add_job "$T3" auto george 100
    add_job "$T4" auto:8 carol 10
    add_job "$T5" auto:2 carol 20
    echo "SUBMIT_USER=carol" >> "$PENDING_DIR/$T1"
    printf '%s %s000000000 %s000000000\n' "$T3" "$((NOW-100))" "$FUTURE" > "$PRIORITY_TEST_BOOST"
    printf 'carol %s %s\n' "$NOW" "$((NOW+43200))" > "$EMERGENCY_TEST_FILE"
    priority_load_emergency "$((NOW+43199))"
    assert_eq "$((NOW+43200))" "${EMERGENCY_UNTIL[carol]:-}" "last second of a 12-hour grant"
    priority_load_emergency "$((NOW+43200))"
    assert_eq "" "${EMERGENCY_UNTIL[carol]:-}" "grant expires exactly at 12 hours"
    assert_eq "$T5 $T4 $T3 $T1 $T2" "$(ordered_basenames)" "highest tier, FIFO by publication"
    assert_eq "$T1 $T2 $T3 $T4 $T5" "$(PRIORITY_AGING_SECONDS=0 ordered_basenames)" "all priority disabled"
    assert_eq "$T1 $T2 $T3 $T4 $T5" "$(PRIORITY_TEST_MODE=0:666 ordered_basenames)" "unsafe ledgers ignored"
    for policy in backfill pool_aware_reservation; do
        source "$REPO_DIR/src/schedulers/$policy.sh"
        scheduler_schedule_tick
        assert_eq "$T5" "$STARTED" "$policy keeps the next emergency head ahead of smaller jobs"
        printf 'DEVICE=auto:2\n' > "$PENDING_DIR/$T5"
        STARTED="" BUSY_DEVICES="" CURRENT_JOBS=0
    done
    # A waiting prepare parent has the same head position in the preload pass.
    mv "$PENDING_DIR/$T5" "$PENDING_DIR/stage_$T5"
    sed -i "s|pending/$T5|pending/stage_$T5|g" "$PRIORITY_STAT_FIXTURE"
    scheduler_order_pending_tasks log preload
    assert_eq "stage_$T5" "${SCHEDULER_ORDERED_TASKS[0]##*/}" "emergency preload order"
    mv "$PENDING_DIR/stage_$T5" "$PENDING_DIR/$T5"
    sed -i "s|pending/stage_$T5|pending/$T5|g" "$PRIORITY_STAT_FIXTURE"
    printf 'carol %s %s\n' "$((NOW-60))" "$NOW" "$NOW" "$((NOW+43201))" "$FUTURE" "$((FUTURE+60))" > "$EMERGENCY_TEST_FILE"
    assert_eq "$T3 $T1 $T2 $T4 $T5" "$(ordered_basenames)" "expired, oversized and future grants ignored"
    rm -f "$EMERGENCY_TEST_FILE"
)

# Ledger query helpers: only unexpired grants are visible.
reset_case
grant alice "$FUTURE"
printf 'bob %s %s\n' "$PAST" "$PAST" >> "$PRIORITY_FILE"
assert_eq "$FUTURE" "$(priority_expiry_of alice)" "active grant expiry"
if priority_expiry_of bob >/dev/null; then
    fail "expired grant was reported as active"
fi
if priority_expiry_of nobody >/dev/null; then
    fail "ungranted user was reported as active"
fi

echo 'priority queue tests passed'
