# Time-limited priority queue ledger.
#
# The ledger is stored beside the queue configuration as
# <taskqueue.conf without its .conf suffix>-priority.conf, so it inherits that
# directory's root ownership and update rules. Each data line is
#
#   <user> <expiry_epoch> <granted_epoch>
#
# The scheduler compares expiry on every tick, so a grant takes effect and
# lapses without a timer or daemon restart. Malformed, expired and superseded
# lines grant nothing. Only the root-only `task-submit --priority` command
# writes this file; the daemon's configuration-directory ownership check makes
# that directory unavailable to ordinary users.

# shellcheck source=_task_ids.sh
source "${BASH_SOURCE[0]%/*}/_task_ids.sh" || return 1

PRIORITY_GRANT_MAX_DAYS=14

# The daemon sources this module inside load_scheduler(). Keep username keys
# associative after that function returns.
declare -gA PRIORITY_GRANT_UNTIL=() PRIORITY_GRANTED_AT=()

# Populate PRIORITY_GRANT_UNTIL[user]=expiry_epoch with unexpired grants.
priority_load_grants() {
    local line user expiry granted now
    PRIORITY_GRANT_UNTIL=()
    PRIORITY_GRANTED_AT=()
    [[ -n "${PRIORITY_FILE:-}" && -r "$PRIORITY_FILE" ]] || return 0
    printf -v now '%(%s)T' -1
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line#"${line%%[![:space:]]*}"}"
        [[ -n "$line" && "$line" != \#* ]] || continue
        read -r user expiry granted _ <<< "$line"
        [[ "$user" =~ ^[A-Za-z0-9._-]+$ && "$expiry" =~ ^[0-9]+$ ]] || continue
        (( expiry > now )) || continue
        # Older ledgers without a start date grant priority from submission.
        granted=${granted:-0}
        [[ "$granted" =~ ^[0-9]+$ ]] && (( granted <= now )) || continue
        PRIORITY_GRANT_UNTIL["$user"]="$expiry"
        PRIORITY_GRANTED_AT["$user"]="$granted"
    done < "$PRIORITY_FILE"
    return 0
}

# Print a user's unexpired expiry, or fail when no grant is active.
priority_expiry_of() {
    local user="$1"
    priority_load_grants
    [[ -n "${PRIORITY_GRANT_UNTIL[$user]:-}" ]] || return 1
    printf '%s' "${PRIORITY_GRANT_UNTIL[$user]}"
}

priority_ledger_dir() {
    local dir="${PRIORITY_FILE%/*}"
    [[ "$dir" != "$PRIORITY_FILE" ]] || dir="."
    printf '%s' "$dir"
}

# Replace the ledger atomically, keeping every other user's line. The caller is
# root, which is also what makes the chown to root:root meaningful.
priority_write_grant() {
    local user="$1" expiry="$2" granted="$3"
    local dir tmp line first
    [[ -n "${PRIORITY_FILE:-}" ]] || return 1
    dir=$(priority_ledger_dir)
    (
        flock -x 9 || exit 1
        tmp=$(mktemp "$dir/.priority.XXXXXX") || exit 1
        {
            printf '# user expiry_epoch granted_epoch\n'
            if [[ -r "$PRIORITY_FILE" ]]; then
                while IFS= read -r line || [[ -n "$line" ]]; do
                    [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
                    read -r first _ <<< "$line"
                    [[ "$first" == "$user" ]] && continue
                    printf '%s\n' "$line"
                done < "$PRIORITY_FILE"
            fi
            printf '%s %s %s\n' "$user" "$expiry" "$granted"
        } > "$tmp" || { rm -f "$tmp"; exit 1; }
        chmod 0644 "$tmp" && chown 0:0 "$tmp" && mv -f "$tmp" "$PRIORITY_FILE" || {
            rm -f "$tmp"
            exit 1
        }
    ) 9>>"$dir/.priority.lock"
}

# Remove a user's line. Returns non-zero when the ledger held no such user.
priority_remove_grant() {
    local user="$1"
    local dir tmp line first found=0
    [[ -n "${PRIORITY_FILE:-}" && -r "$PRIORITY_FILE" ]] || return 1
    dir=$(priority_ledger_dir)
    (
        flock -x 9 || exit 1
        tmp=$(mktemp "$dir/.priority.XXXXXX") || exit 1
        {
            printf '# user expiry_epoch granted_epoch\n'
            while IFS= read -r line || [[ -n "$line" ]]; do
                [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
                read -r first _ <<< "$line"
                if [[ "$first" == "$user" ]]; then
                    found=1
                    continue
                fi
                printf '%s\n' "$line"
            done < "$PRIORITY_FILE"
        } > "$tmp" || { rm -f "$tmp"; exit 1; }
        if (( found == 0 )); then
            rm -f "$tmp"
            exit 1
        fi
        chmod 0644 "$tmp" && chown 0:0 "$tmp" && mv -f "$tmp" "$PRIORITY_FILE" || {
            rm -f "$tmp"
            exit 1
        }
    ) 9>>"$dir/.priority.lock"
}

# Emergency access is a separate, normally absent ledger. Never promote an
# aging task or a regular grant into this tier. Use the same constraints as
# priority_boost.py, including the maximum lifetime even for hand-edited files.
declare -gA EMERGENCY_UNTIL=()
priority_load_emergency() {
    local now=$1 ledger line user start expiry
    EMERGENCY_UNTIL=()
    [[ -n "${PRIORITY_FILE:-}" && "${PRIORITY_AGING_SECONDS:-1800}" != 0 ]] || return 0
    ledger="${PRIORITY_FILE%.conf}-emergency.conf"
    [[ -f "$ledger" && ! -L "$ledger" && -r "$ledger" ]] || return 0
    [[ $(stat -c '%u:%a' -- "$ledger" 2>/dev/null) =~ ^0:[0-7][0145][0145]$ ]] || return 0
    local pattern='^([A-Za-z0-9_][A-Za-z0-9_.-]*) ([1-9][0-9]{9}) ([1-9][0-9]{9})$'
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ "$line" =~ $pattern ]] || continue
        user=${BASH_REMATCH[1]} start=${BASH_REMATCH[2]} expiry=${BASH_REMATCH[3]}
        (( start <= now && now < expiry && expiry - start <= 12 * 60 * 60 )) || continue
        EMERGENCY_UNTIL["$user"]=$expiry
    done < "$ledger"
    return 0
}

# The administrator publishes an ordered batch separately from user grants.
# Record format: task_id publication_ctime_ns expiry_ns. Expired or replaced
# requests lose their position without a write by the daemon or a timer.
declare -gA PRIORITY_BOOST_RANK=()
priority_load_boosts() {
    local now_ns=$1 ledger id stamp expiry extra rank=0 state="${PENDING_DIR%/*}" parent
    PRIORITY_BOOST_RANK=()
    [[ -n "${PRIORITY_FILE:-}" ]] || return 0
    ledger="${PRIORITY_FILE%.conf}-boost.conf"
    [[ -f "$ledger" && ! -L "$ledger" && -r "$ledger" ]] || return 0
    # A writable or user-owned file must never confer administrator priority.
    [[ $(stat -c '%u:%a' -- "$ledger" 2>/dev/null) =~ ^0:[0-7][0145][0145]$ ]] || return 0
    while read -r id stamp expiry extra; do
        [[ $id =~ ^${QUEUE_TASK_ID_PATTERN}$ && -z "$extra" &&
           $stamp =~ ^[1-9][0-9]{18}$ && $expiry =~ ^[1-9][0-9]{18}$ ]] || continue
        (( expiry > now_ns )) || continue
        [[ ! -f "$state/kill/$id" ]] || continue
        if [[ -f "$state/staging/children/$id" ]]; then
            parent=$(<"$state/staging/children/$id") || continue
            [[ "$parent" =~ ^${QUEUE_TASK_ID_PATTERN}$ &&
               ! -f "$state/kill/cancel_$parent" && ! -f "$state/kill/stage_$parent" ]] || continue
        fi
        PRIORITY_BOOST_RANK["$id $stamp"]=$((rank++))
    done < "$ledger"
    return 0
}

# --- Priority ordering ------------------------------------------------------
#
# Head-of-queue grants are evaluated on every tick, so they need no timer and
# expire on their own. A task joins the head bucket when its owner holds an
# unexpired grant or when it has waited PRIORITY_AGING_SECONDS. Both buckets
# keep FIFO order.
#
# Order the priority queue by when each task became eligible. A grant takes
# effect at the later of publication and grant time. Aging takes effect only
# after the full wait. Publication ctime provides a submitter-independent clock.
#
# PRIORITY_AGING_SECONDS=0 disables the mechanism and restores plain FIFO.

SCHEDULER_ORDERED_TASKS=()
SCHEDULER_PRIORITY_COUNT=0
SCHEDULER_BOOST_COUNT=0
SCHEDULER_EMERGENCY_COUNT=0

scheduler_order_pending_tasks() {
    local LC_ALL=C
    local report_error="${1:-log}"
    local file owner ctime rest record now_ns threshold submitted_ns entry_ns grant_ns key
    local -a priority_records=() boosted=()
    local -a files=() normal=()
    local -A classified=()
    local order_by_time=0 name last_ns=0 last_file="" sort_normal=0 emergency_count=0

    SCHEDULER_PRIORITY_COUNT=0
    SCHEDULER_BOOST_COUNT=0
    SCHEDULER_EMERGENCY_COUNT=0
    SCHEDULER_ORDERED_TASKS=()
    for file in "$PENDING_DIR"/{task_*,$QUEUE_SHORT_GLOB}; do
        [[ "$file" != *.env && -f "$file" ]] || continue
        files+=("$file")
        if [[ "${file##*/}" != task_* || -f "${PENDING_DIR%/*}/staging/children/${file##*/}" ]]; then
            order_by_time=1
        fi
    done
    # Only the read-only preload snapshot includes parents. Dispatch and
    # --list still see device requests strictly from child publication onward.
    if [[ "${2:-}" == preload ]]; then
        for file in "$PENDING_DIR"/stage_*; do
            name=${file##*/}
            [[ "${name#stage_}" =~ ^${QUEUE_TASK_ID_PATTERN}$ && -f "$file" ]] || continue
            files+=("$file")
            order_by_time=1
        done
    fi
    (( ${#files[@]} )) || return 0

    # Short IDs are random and a child may be allocated before publication.
    # Use enqueue ctime for mixed queues, reusing the priority stat batch below.
    threshold="${PRIORITY_AGING_SECONDS:-0}"
    if [[ ! "$threshold" =~ ^[0-9]+$ ]] || (( threshold == 0 )); then
        if (( order_by_time && ${#files[@]} > 1 )); then
            while IFS= read -r -d '' record; do
                SCHEDULER_ORDERED_TASKS+=("${record#* }")
            done < <(printf '%s\0' "${files[@]}" |
                LC_ALL=C xargs -0 -r stat --printf='%.9Z %n\0' -- 2>/dev/null |
                LC_ALL=C sort -z -k1,1n -k2)
            (( ${#SCHEDULER_ORDERED_TASKS[@]} == ${#files[@]} )) || return 1
        else
            SCHEDULER_ORDERED_TASKS=("${files[@]}")
        fi
        return 0
    fi

    priority_load_grants || return 1
    now_ns=$(date +%s%N) || return 1
    priority_load_emergency "$((now_ns / 1000000000))" || return 1
    priority_load_boosts "$now_ns" || return 1

    # Publication renames the pending file and sets its ctime.
    # Batch stat inputs to stay below ARG_MAX even on a backed-up queue.
    while IFS= read -r -d '' record; do
        owner=${record%% *}
        rest=${record#* }
        ctime=${rest%% *}
        file=${rest#* }
        [[ -n "$owner" && "$ctime" =~ ^[0-9]+\.[0-9]{9}$ && -n "$file" ]] || continue
        submitted_ns=${ctime/./}
        if [[ -n "${EMERGENCY_UNTIL[$owner]:-}" ]]; then
            # A zero sort key precedes every regular eligibility timestamp.
            # Within the emergency queue use publication time, then task ID.
            priority_records+=("0 $submitted_ns $file")
            emergency_count=$((emergency_count + 1))
            classified["$file"]=priority
            continue
        fi
        key="${file##*/} $submitted_ns"
        if [[ -n "${PRIORITY_BOOST_RANK[$key]+set}" ]]; then
            boosted[${PRIORITY_BOOST_RANK[$key]}]="$file"
            classified["$file"]=priority
            continue
        fi
        entry_ns=""
        if (( (now_ns - submitted_ns) / 1000000000 >= threshold )); then
            entry_ns=$((submitted_ns + threshold * 1000000000))
        fi
        if [[ -n "${PRIORITY_GRANTED_AT[$owner]:-}" ]]; then
            grant_ns=$((PRIORITY_GRANTED_AT[$owner] * 1000000000))
            (( grant_ns < submitted_ns )) && grant_ns=$submitted_ns
            if [[ -z "$entry_ns" ]] || (( grant_ns < entry_ns )); then
                entry_ns=$grant_ns
            fi
        fi
        if [[ -n "$entry_ns" ]]; then
            priority_records+=("$entry_ns $submitted_ns $file")
            classified["$file"]=priority
        else
            classified["$file"]=$submitted_ns
        fi
    done < <(printf '%s\0' "${files[@]}" |
        LC_ALL=C xargs -0 -r stat --printf='%U %.9Z %n\0' -- 2>/dev/null)

    # A cancellation can legitimately leave a stat record missing. Any live
    # task without metadata could be the priority head: retry the whole tick.
    for file in "${files[@]}"; do
        [[ -f "$file" ]] || continue
        case "${classified[$file]:-}" in
            priority) ;;
            [0-9]*)
                submitted_ns=${classified[$file]}
                # Skip sort when the glob is already in enqueue order, even
                # on filesystems where adjacent publications share a ctime.
                if (( submitted_ns < last_ns )) ||
                   { (( submitted_ns == last_ns )) && [[ "$file" < "$last_file" ]]; }; then
                    sort_normal=1
                fi
                last_ns=$submitted_ns
                last_file=$file
                normal+=("$submitted_ns $file") ;;
            *) "$report_error" "defer dispatch: priority metadata unavailable for $file"; return 1 ;;
        esac
    done
    SCHEDULER_PRIORITY_COUNT=${#priority_records[@]}
    if (( SCHEDULER_PRIORITY_COUNT )); then
        # Tasks admitted by the same grant keep submission order, then task ID.
        while IFS= read -r -d '' record; do
            rest=${record#* }
            SCHEDULER_ORDERED_TASKS+=("${rest#* }")
        done < <(printf '%s\0' "${priority_records[@]}" | LC_ALL=C sort -z -k1,1n -k2,2n -k3)
        if (( ${#SCHEDULER_ORDERED_TASKS[@]} != SCHEDULER_PRIORITY_COUNT )); then
            SCHEDULER_ORDERED_TASKS=()
            "$report_error" "defer dispatch: incomplete priority ordering"
            return 1
        fi
    fi
    SCHEDULER_EMERGENCY_COUNT=$emergency_count
    SCHEDULER_BOOST_COUNT=${#boosted[@]}
    if (( SCHEDULER_BOOST_COUNT )); then
        SCHEDULER_ORDERED_TASKS=("${SCHEDULER_ORDERED_TASKS[@]:0:SCHEDULER_EMERGENCY_COUNT}"
            "${boosted[@]}" "${SCHEDULER_ORDERED_TASKS[@]:SCHEDULER_EMERGENCY_COUNT}")
        SCHEDULER_PRIORITY_COUNT=$((SCHEDULER_PRIORITY_COUNT + SCHEDULER_BOOST_COUNT))
    fi
    if (( order_by_time && sort_normal )); then
        local count=${#normal[@]}
        mapfile -d '' -t normal < <(printf '%s\0' "${normal[@]}" | LC_ALL=C sort -z -k1,1n -k2)
        (( ${#normal[@]} == count )) || return 1
    fi
    SCHEDULER_ORDERED_TASKS+=("${normal[@]#* }")
}
