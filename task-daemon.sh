#!/bin/bash
# task-daemon: root task queue daemon

# Defer configuration signals until configuration and scheduler initialization finish.
startup_hup=0
trap 'startup_hup=1' HUP
DAEMON_SCRIPT=$(readlink -f "${BASH_SOURCE[0]}")
SCRIPT_DIR=$(dirname "$DAEMON_SCRIPT")
if [[ -n "${TASKQUEUE_CONF:-}" ]]; then
    CONF_FILE="$TASKQUEUE_CONF"
elif [[ -f "$SCRIPT_DIR/../config/taskqueue.conf" ]]; then
    CONF_FILE="$SCRIPT_DIR/../config/taskqueue.conf"
else
    CONF_FILE="$SCRIPT_DIR/runtime/config/taskqueue.conf"
fi
if [ ! -f "$CONF_FILE" ]; then
    echo "error: $CONF_FILE not found; run setup.sh or set TASKQUEUE_CONF" >&2
    exit 1
fi
if [[ "$(id -u)" -ne 0 ]]; then
    echo "error: task-daemon must run as root (including TASK_EXECUTION_MODE=HwHiAiUser)" >&2
    exit 1
fi
CONFIG_DIR="$(dirname "$CONF_FILE")"
if [[ -L "$CONFIG_DIR" || -L "$CONF_FILE" ||
      "$(stat -c %u "$CONFIG_DIR")" -ne 0 || "$(stat -c %u "$CONF_FILE")" -ne 0 ||
      $((8#$(stat -c %a "$CONFIG_DIR") & 8#022)) -ne 0 ||
      $((8#$(stat -c %a "$CONF_FILE") & 8#022)) -ne 0 ]]; then
    echo "error: $CONF_FILE and its parent must be root-owned, non-symlink, and not group/world-writable" >&2
    exit 1
fi
unset MAX_TIME_HARD_CAP_BY_USER MEMORY_BUDGET MAX_STAGING_CONCURRENT STAGING_LOOKAHEAD
unset DOCKER_IMAGES DOCKER_WORKSPACE_ROOT DOCKER_ONLY DOCKER_MAX_TIME_HARD_CAP
DOCKER_MAX_TIME_HARD_CAP=3600
MEMORY_BUDGET=auto
PREPARE_CLEANUP_GRACE=30
source "$CONF_FILE"
case "${DOCKER_ONLY-false}" in
    true)
        /usr/bin/python3 -I -B -S "$SCRIPT_DIR/task_docker.py" check \
            "${DOCKER_IMAGES%%,*}" "${DOCKER_IMAGES:-}" || exit 1 ;;
    false) ;;
    *) echo "error: DOCKER_ONLY must be true or false" >&2; exit 1 ;;
esac
STATE_DIR="${STATE_DIR:-${BASE_DIR:-}}"
if [[ -z "$STATE_DIR" ]]; then
    if [[ -f "$SCRIPT_DIR/../config/taskqueue.conf" ]]; then STATE_DIR="$SCRIPT_DIR/../state"; else STATE_DIR="$SCRIPT_DIR/runtime/state"; fi
fi
LOGS_DIR="${LOGS_DIR:-${STATE_DIR%/state}/logs}"
PENDING_DIR="$STATE_DIR/pending"
SUBMIT_LIMITS_FILE="$CONFIG_DIR/submit-limits.toml"
RUNNING_DIR="$STATE_DIR/running"
DONE_DIR="$STATE_DIR/done"
KILL_DIR="$STATE_DIR/kill"
FIFO_DIR="$STATE_DIR/fifo"
LOG_FILE="$LOGS_DIR/taskqueue.log"
POLL_INTERVAL=0.2
KILL_GRACE=${KILL_GRACE:-5}   # --kill 后等待 SIGTERM 优雅退出的宽限期(秒)，超时升级到 SIGKILL
MAX_CONCURRENT=${MAX_CONCURRENT:-1}
SCHEDULER_MODE=${SCHEDULER_MODE:-backfill}
# Head-of-queue aging: an ordinary task that has waited this long competes with
# granted users instead of being postponed indefinitely. 0 disables priority
# ordering entirely. The ledger lives beside the queue configuration and is
# written only by `sudo task-submit --priority`.
PRIORITY_AGING_SECONDS=${PRIORITY_AGING_SECONDS:-1800}
if [[ ! "$PRIORITY_AGING_SECONDS" =~ ^[0-9]+$ ]]; then
    echo "error: PRIORITY_AGING_SECONDS must be a non-negative integer" >&2
    exit 1
fi
PRIORITY_FILE="${CONF_FILE%.conf}-priority.conf"
# Optional per-host admission limit for jobs that request exactly eight cards.
# Zero keeps historical scheduling behavior, so code updates do not enable the
# policy on hosts whose preserved local configuration does not opt in.
MAX_CONCURRENT_8_CARD_TASKS=${MAX_CONCURRENT_8_CARD_TASKS:-0}
if [[ ! "$MAX_CONCURRENT_8_CARD_TASKS" =~ ^[0-9]+$ ]]; then
    echo "error: MAX_CONCURRENT_8_CARD_TASKS must be a non-negative integer" >&2
    exit 1
fi
# 用户可请求更短超时，但不能绕过服务器硬上限。0 表示服务器不设硬上限。
MAX_TIME_HARD_CAP=${MAX_TIME_HARD_CAP:-0}
TASK_EXECUTION_MODE="${TASK_EXECUTION_MODE:-HwHiAiUser}"
case "$TASK_EXECUTION_MODE" in
    HwHiAiUser|root) ;;
    *) echo "error: TASK_EXECUTION_MODE must be HwHiAiUser or root" >&2; exit 1 ;;
esac
if [[ "$TASK_EXECUTION_MODE" == HwHiAiUser ]]; then
    command -v setpriv >/dev/null 2>&1 || {
        echo "error: TASK_EXECUTION_MODE=HwHiAiUser requires setpriv" >&2
        exit 1
    }
    getent group HwHiAiUser >/dev/null 2>&1 || {
        echo "error: required group HwHiAiUser does not exist" >&2
        exit 1
    }
fi
MAINT_FILE="$STATE_DIR/maintenance"
CURRENT_JOBS=0
STAGE_DIR="$STATE_DIR/staging"
MEMORY_BUDGET=${MEMORY_BUDGET:-0}
valid_memory_budget() {
    [[ "$1" =~ ^(auto|0|[1-9][0-9]{0,18}([kKmMgGtT])?([iI]?[bB])?)$ ]]
}
MAX_STAGING_CONCURRENT=${MAX_STAGING_CONCURRENT:-2}
DEFAULT_STAGING_LOOKAHEAD=3
STAGING_LOOKAHEAD=${STAGING_LOOKAHEAD:-$DEFAULT_STAGING_LOOKAHEAD}
valid_lookahead() {
    [[ "$1" =~ ^(0|[1-9][0-9]{0,8})$ ]]
}
if ! valid_lookahead "$STAGING_LOOKAHEAD"; then
    echo "error: STAGING_LOOKAHEAD must be a nonnegative integer up to 999999999" >&2
    exit 1
fi
valid_cleanup_grace() {
    [[ "$1" =~ ^[1-9][0-9]{0,8}$ ]]
}
if ! valid_cleanup_grace "$PREPARE_CLEANUP_GRACE"; then
    echo "error: PREPARE_CLEANUP_GRACE must be a positive integer up to 999999999 seconds" >&2
    exit 1
fi
if ! valid_memory_budget "$MEMORY_BUDGET" || [[ ! "$MAX_STAGING_CONCURRENT" =~ ^[0-9]+$ ]]; then
    echo "error: invalid MEMORY_BUDGET or MAX_STAGING_CONCURRENT" >&2
    exit 1
fi

stage_daemon() {
    command -p python3 -I -B "$SCRIPT_DIR/staging.py" "$STATE_DIR" "$LOGS_DIR" "$@"
}

stage_preload_order() {
    # Run in a subshell. Never put a preparation request in the dispatch list.
    local file name limit now
    if [[ "$STAGING_LOOKAHEAD" == 0 ]]; then
        # Avoid sorting the whole queue for expired grants on an unlimited host.
        printf -v now '%(%s)T' -1
        priority_load_emergency "$now" || return 1
        (( ${#EMERGENCY_UNTIL[@]} )) || return 0
    fi
    scheduler_order_pending_tasks log preload || return 1
    limit=${#SCHEDULER_ORDERED_TASKS[@]}
    if [[ "$STAGING_LOOKAHEAD" == 0 ]]; then limit=$SCHEDULER_EMERGENCY_COUNT; fi
    for file in "${SCHEDULER_ORDERED_TASKS[@]:0:limit}"; do
        name=${file##*/}
        [[ "${name#stage_}" =~ ^${QUEUE_TASK_ID_PATTERN}$ ]] || continue
        printf '%s\n' "$name"
    done
}

stage_tick() {
    if ! compgen -G "$PENDING_DIR/stage_*" >/dev/null &&
       ! compgen -G "$STAGE_DIR/active/*" >/dev/null; then return 0; fi
    local -a flags=()
    if [[ "$DOCKER_ONLY" == true ]]; then flags+=(--docker-only); fi
    local order=""
    if [[ -e "$MAINT_FILE" || "${1:-}" == paused ]]; then
        flags+=(--paused)
    elif [[ "$STAGING_LOOKAHEAD" != 0 || -s "${PRIORITY_FILE%.conf}-emergency.conf" ]]; then
        if order=$(stage_preload_order); then
            if [[ "$STAGING_LOOKAHEAD" == 0 ]]; then
                flags+=(--emergency-order)
            else
                flags+=(--lookahead "$STAGING_LOOKAHEAD")
            fi
        else
            # A missing queue record must not stall releases and cancellations.
            flags+=(--paused)
        fi
    fi
    stage_daemon tick --budget "$MEMORY_BUDGET" --slots "$MAX_STAGING_CONCURRENT" \
        --submit-limits "$SUBMIT_LIMITS_FILE" \
        --mode "$TASK_EXECUTION_MODE" --grace "$KILL_GRACE" \
        --cleanup-grace "$PREPARE_CLEANUP_GRACE" "${flags[@]}" <<<"$order" 2>&4
}
IFS= read -r HOST_BOOT_ID < /proc/sys/kernel/random/boot_id || exit 1

parse_task_file() {
    local file="$1" line key value
    SUBMIT_USER=""
    SUBMIT_UID=""
    SUBMIT_TIME=""
    WORK_DIR=""
    COMMAND=""
    DOCKER_IMAGE=""
    DEVICE=""
    FREQ_MHZ=""
    DEVICE_AUTO=0
    DEVICE_POOL=""
    DEVICE_REQUEST_RAW=""
    DEVICE_REQUEST_ORIGIN=""
    DEVICE_SEQUENCE_SOURCE=""
    DEVICE_POLICY_CONF=""
    DEVICE_POLICY_WHITELIST=""
    DEVICE_POLICY_BLACKLIST=""
    DEVICE_POLICY_IGNORE_WHITELIST=""
    DEVICE_POLICY_ENV_POOL=""
    DEVICE_GLOBAL_POOL=""
    DEVICE_GLOBAL_POOL_SOURCE=""
    DEVICE_GROUP_AFFINITY=0
    MAX_TIME=300
    INTERACTIVE=0
    # read with IFS='=' loses a trailing delimiter, e.g. COMMAND=echo x=.
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ "$line" == *=* ]] || continue
        key=${line%%=*}
        value=${line#*=}
        case "$key" in
            SUBMIT_USER) SUBMIT_USER="$value" ;;
            SUBMIT_UID) SUBMIT_UID="$value" ;;
            SUBMIT_TIME) SUBMIT_TIME="$value" ;;
            WORK_DIR)    WORK_DIR="$value" ;;
            COMMAND)     COMMAND="$value" ;;
            DOCKER_IMAGE) DOCKER_IMAGE="$value" ;;
            DEVICE)      DEVICE="$value" ;;
            FREQ_MHZ)    FREQ_MHZ="$value" ;;
            DEVICE_AUTO) DEVICE_AUTO="$value" ;;
            DEVICE_POOL) DEVICE_POOL="$value" ;;
            DEVICE_REQUEST_RAW) DEVICE_REQUEST_RAW="$value" ;;
            DEVICE_REQUEST_ORIGIN) DEVICE_REQUEST_ORIGIN="$value" ;;
            DEVICE_SEQUENCE_SOURCE) DEVICE_SEQUENCE_SOURCE="$value" ;;
            DEVICE_POLICY_CONF) DEVICE_POLICY_CONF="$value" ;;
            DEVICE_POLICY_WHITELIST) DEVICE_POLICY_WHITELIST="$value" ;;
            DEVICE_POLICY_BLACKLIST) DEVICE_POLICY_BLACKLIST="$value" ;;
            DEVICE_POLICY_IGNORE_WHITELIST) DEVICE_POLICY_IGNORE_WHITELIST="$value" ;;
            DEVICE_POLICY_ENV_POOL) DEVICE_POLICY_ENV_POOL="$value" ;;
            DEVICE_GLOBAL_POOL) DEVICE_GLOBAL_POOL="$value" ;;
            DEVICE_GLOBAL_POOL_SOURCE) DEVICE_GLOBAL_POOL_SOURCE="$value" ;;
            DEVICE_GROUP_AFFINITY) DEVICE_GROUP_AFFINITY="$value" ;;
            MAX_TIME)    MAX_TIME="$value" ;;
            INTERACTIVE) INTERACTIVE="$value" ;;
        esac
    done < "$file" 2>/dev/null
}

# 纯 bash 提取单个 KEY=VALUE 字段，避免 grep+cut 的 fork 开销。
# 用法: val=$(read_field DEVICE /path/to/task_file)
read_field() {
    local key="$1" file="$2" line
    # 轮询期间另一个调度路径可能刚把 pending 文件移到 running。
    # 消失是正常竞态，静默返回未命中即可。
    [ -f "$file" ] || return 1
    while IFS= read -r line; do
        if [[ "$line" == "$key="* ]]; then
            printf '%s' "${line#*=}"
            return 0
        fi
    done < "$file" 2>/dev/null
    return 1
}

# GitHub Actions and development sessions bind --run to the waiter. An old/unbound
# task keeps its detached lifetime. Read /proc rather than kill -0 so zombie
# clients and PID reuse cannot keep an abandoned allocation alive.
ci_client_alive() {
    local file="$1" key value metadata pid="" ticks="" boot="" parent="" proc_stat
    local -a proc_fields
    # Skip the per-field loop for ordinary jobs on a busy queue.
    { metadata=$(<"$file"); } 2>/dev/null || return 0
    [[ $'\n'"$metadata"$'\n' == *$'\nCI_CLIENT_BOUND=1\n'* ]] || return 0
    while IFS='=' read -r key value; do
        case "$key" in
            CI_CLIENT_PID) pid="$value" ;;
            CI_CLIENT_PARENT_PID) parent="$value" ;;
            CI_CLIENT_START_TICKS) ticks="$value" ;;
            CI_CLIENT_BOOT_ID) boot="$value" ;;
        esac
    done <<< "$metadata"
    [[ "$pid" =~ ^[1-9][0-9]*$ && "$ticks" =~ ^[0-9]+$ && "$boot" == "$HOST_BOOT_ID" ]] || return 1
    { IFS= read -r proc_stat < "/proc/$pid/stat"; } 2>/dev/null || return 1
    read -ra proc_fields <<< "${proc_stat##*) }"
    [[ "${proc_fields[19]:-}" == "$ticks" &&
       ( -z "$parent" || "${proc_fields[1]:-}" == "$parent" ) &&
       "${proc_fields[0]:-Z}" != Z && "${proc_fields[0]:-X}" != X ]]
}

request_task_cancel() {
    local task_id="$1" reason="$2"
    if printf 'CANCEL_REASON=%s\n' "$reason" | dd of="$KILL_DIR/$task_id" conv=excl status=none 2>/dev/null; then
        log "cancel: $task_id ($reason)"
    else
        [[ -f "$KILL_DIR/$task_id" ]]
    fi
}

task_cancelled() {
    local file="$1" task_id="$2"
    # The waiting client may exit as soon as done is published, before the
    # supervisor removes running/. That normal completion is not client loss.
    [[ -f "$DONE_DIR/$task_id" ]] && return 1
    [[ -f "$KILL_DIR/$task_id" ]] && return 0
    if [[ -f "$STAGE_DIR/children/$task_id" ]]; then
        local parent
        IFS= read -r parent < "$STAGE_DIR/children/$task_id" || :
        if [[ -f "$KILL_DIR/stage_$parent" ]]; then
            request_task_cancel "$task_id" user_cancel
            return 0
        fi
    fi
    if ! ci_client_alive "$file"; then
        request_task_cancel "$task_id" client_lost
        return 0
    fi
    return 1
}

# Preserve the identity and cancellation reason after the running file goes
# away, including early cancellation and recovery after a daemon restart.
append_lifecycle_result() {
    local task_id="$1" result="$2" key value reason
    while IFS='=' read -r key value; do
        case "$key" in
            DOCKER_IMAGE|FREQ_MHZ|CI_CLIENT_BOUND|CI_CLIENT_PID|CI_CLIENT_PARENT_PID|CI_CLIENT_START_TICKS|CI_CLIENT_BOOT_ID|STAGE_CLAIM|STAGE_MAX_TIME)
                printf '%s=%s\n' "$key" "$value" >> "$result" || return 1 ;;
        esac
    done < "$RUNNING_DIR/$task_id" || return 1
    if [[ -f "$KILL_DIR/$task_id" ]]; then
        reason=$(read_field CANCEL_REASON "$KILL_DIR/$task_id" || true)
        case "$reason" in client_lost|signal|user_cancel|device_timeout|supervisor_lost) ;; *) reason=user_cancel ;; esac
        printf 'CANCEL_REASON=%s\n' "$reason" >> "$result"
    fi
}

# write reject result
write_reject() {
    local task_id="$1"
    local reason="$2"
    local result_file="$DONE_DIR/.${task_id}.${BASHPID}.tmp"
    cat > "$result_file" <<EOF || return 1
SUBMIT_USER=$SUBMIT_USER
SUBMIT_UID=$SUBMIT_UID
SUBMIT_TIME=$SUBMIT_TIME
COMMAND=$COMMAND
DEVICE=$DEVICE
DEVICE_REQUEST_RAW=$DEVICE_REQUEST_RAW
DEVICE_REQUEST_ORIGIN=$DEVICE_REQUEST_ORIGIN
DEVICE_SEQUENCE_SOURCE=$DEVICE_SEQUENCE_SOURCE
DEVICE_POLICY_CONF=$DEVICE_POLICY_CONF
DEVICE_POLICY_WHITELIST=$DEVICE_POLICY_WHITELIST
DEVICE_POLICY_BLACKLIST=$DEVICE_POLICY_BLACKLIST
DEVICE_POLICY_IGNORE_WHITELIST=$DEVICE_POLICY_IGNORE_WHITELIST
DEVICE_POLICY_ENV_POOL=$DEVICE_POLICY_ENV_POOL
DEVICE_GLOBAL_POOL=$DEVICE_GLOBAL_POOL
DEVICE_GLOBAL_POOL_SOURCE=$DEVICE_GLOBAL_POOL_SOURCE
FINISH_TIME=$(date -Iseconds)
EXIT_CODE=${3:-126}
ACCOUNTING_STATE=not_started
EOF
    append_lifecycle_result "$task_id" "$result_file" || return 1
    echo "$reason" > "$LOGS_DIR/${task_id}.log"
    chmod 644 "$LOGS_DIR/${task_id}.log"
    # done/ is the client completion notification. Publish a fully written,
    # readable result with one rename, including its lifecycle metadata.
    chmod 644 "$result_file" && mv -f "$result_file" "$DONE_DIR/$task_id" || return 1
    # .env 必须与状态文件一起删：此路径在 run_task 读取环境快照之前早退，
    # 状态文件一消失就没人再认领这个 .env（finalize_interrupted 会直接 return）。
    rm -f "$RUNNING_DIR/$task_id" "$RUNNING_DIR/${task_id}.env"
}

# IN_USE_SET 是逗号包裹的"运行中设备号"快照（如 ",4,7,9,"），由 update_in_use_set
# 在主循环开头刷新；调度循环里每分配一张卡就追加一次，使本轮后续的 any_device_in_use
# 立刻能看到新占用，避免同一轮把同一张卡分给两个任务。
IN_USE_SET=","
RUNNING_8_CARD_TASKS=0

# Return the number of distinct devices represented by a task DEVICE field.
# Pending auto:N requests have not been resolved yet; running tasks contain the
# concrete comma-separated allocation. Invalid values return zero and are left
# to the existing daemon-side task validation/execution path.
device_request_count() {
    local request="$1" id
    local -a ids
    local -A seen=()
    case "$request" in
        ""|none) printf '0' ;;
        auto) printf '1' ;;
        auto:*)
            if [[ "$request" =~ ^auto:([1-9][0-9]*)$ ]]; then
                printf '%s' "${BASH_REMATCH[1]}"
            else
                printf '0'
            fi
            ;;
        *)
            if [[ ! "$request" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
                printf '0'
                return
            fi
            IFS=',' read -ra ids <<< "$request"
            for id in "${ids[@]}"; do
                seen["$id"]=1
            done
            printf '%s' "${#seen[@]}"
            ;;
    esac
}

update_in_use_set() {
    IN_USE_SET=","
    RUNNING_8_CARD_TASKS=0
    local rf dev d device_count marker task
    local -a _devs
    for rf in "$RUNNING_DIR"/{task_*,$QUEUE_SHORT_GLOB}; do
        [ -f "$rf" ] || continue
        case "$rf" in *.env) continue;; esac
        dev=$(read_field DEVICE "$rf") || continue
        [[ -z "$dev" || "$dev" == "none" ]] && continue
        # 未被 sed -i 改写的 auto 标记跳过（窗口极短）
        [[ "$dev" == "auto" || "$dev" == auto:* ]] && continue
        device_count=$(device_request_count "$dev")
        if [[ "$device_count" -eq 8 ]]; then
            RUNNING_8_CARD_TASKS=$((RUNNING_8_CARD_TASKS + 1))
        fi
        # 支持多卡任务："5,7" 拆开各自落入集合
        IFS=',' read -ra _devs <<< "$dev"
        for d in "${_devs[@]}"; do
            [[ -n "$d" ]] && IN_USE_SET="$IN_USE_SET$d,"
        done
    done
    # Even if the running record was lost, a Docker lease still reserves
    # its devices until recovery verifies that the container is gone.
    for marker in "$RUNNING_DIR"/.docker-*.env; do
        [[ -f "$marker" ]] || continue
        task=${marker##*/.docker-}
        task=${task%.env}
        [[ "$task" =~ ^${QUEUE_TASK_ID_PATTERN}$ && ! -f "$RUNNING_DIR/$task" ]] || continue
        if IFS= read -r dev < "$marker" && [[ "$dev" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
            IN_USE_SET+="$dev,"
        fi
        reap_docker "$task"
    done
}

# 检查设备列表（逗号分隔）是否与任何 running 任务有交集
# 参数: devices (如 "0" 或 "0,3,5")
# 返回: 0=有冲突, 1=无冲突
# 依赖 IN_USE_SET 已被调用方刷新（主循环每 tick 刷一次 + 分配后增量追加）
any_device_in_use() {
    local pending_devs="$1" p
    local -a _p_arr
    [[ -z "$pending_devs" || "$pending_devs" == "none" ]] && return 1
    IFS=',' read -ra _p_arr <<< "$pending_devs"
    for p in "${_p_arr[@]}"; do
        [[ -n "$p" ]] && [[ "$IN_USE_SET" == *",$p,"* ]] && return 0
    done
    return 1
}

# 自动发现 NPU 设备数量（基于 /dev/davinci*，不依赖 npu-smi）
detect_device_count() {
    local count
    count=$(ls -1 /dev/davinci[0-9]* 2>/dev/null | wc -l)
    [[ "$count" =~ ^[0-9]+$ ]] || count=0
    [[ $count -lt 1 ]] && count=2
    echo "$count"
}

# 解析设备请求:
# - auto / auto:N -> 分配具体设备并写回任务文件
# - none / 空 / 具体设备号 -> 原样返回
resolve_device_request() {
    local task_file="$1"
    local task_id="$2"
    local device_request="$3"
    local device_pool="$4"   # 任务卡组：收窄 auto 分配范围（与全局白名单取交集）

    if [[ "$device_request" != "auto" && "$device_request" != auto:* ]]; then
        echo "$device_request"
        return 0
    fi

    local request_count=1
    if [[ "$device_request" =~ ^auto:([1-9][0-9]*)$ ]]; then
        request_count="${BASH_REMATCH[1]}"
    elif [[ "$device_request" != "auto" ]]; then
        log "reject $task_id: invalid auto device request '$device_request'"
        return 1
    fi

    local assigned
    assigned=$(find_free_devices "$request_count" "$device_pool") || {
        if [[ ${SCHEDULER_REPORT_FREE:-0} == 1 ]]; then printf '%s' "$assigned"; fi
        log "defer $task_id: no free device for auto:$request_count${device_pool:+ in pool [$device_pool]}"
        return 1
    }

    if [[ -n "$task_file" && -f "$task_file" ]]; then
        sed -i "s/^DEVICE=.*/DEVICE=$assigned/" "$task_file"
    fi
    log "assign $task_id: $device_request -> $assigned"
    echo "$assigned"
    return 0
}

# 找 N 个空闲设备（使用内存中的 RUNTIME_DEVICES，由 load_runtime_devices 维护）
# 第二参数 pool：任务卡组，与全局候选取交集，使 auto 只在卡组内分配（白名单为硬上限）
find_free_devices() {
    local need="${1:-1}"
    local pool="${2:-}"
    scheduler_find_free_devices "$need" "$pool" ""
}

# 加载运行时设备白名单到内存（启动时和收到 SIGHUP 时调用）
load_runtime_devices() {
    local runtime_file="$STATE_DIR/available_devices"
    if [[ -f "$runtime_file" ]]; then
        RUNTIME_DEVICES=$(tr -d '[:space:]' < "$runtime_file" 2>/dev/null)
        log "loaded runtime devices: ${RUNTIME_DEVICES:-<empty>}"
    else
        RUNTIME_DEVICES=""
        log "no runtime device whitelist (using AVAILABLE_DEVICES or auto-detect)"
    fi
}

# SIGHUP 热加载不会改变 BASE_DIR；目录迁移仍需要停服。
reload_runtime_config() {
    local old_state="$STATE_DIR"
    local new_max new_cap new_user_caps new_grace new_cleanup_grace new_priority new_budget new_slots new_lookahead

    # 配置由 root 管理。只在信号路径读取明确支持热更新的键，不执行 shell。
    read_hot_key() {
        local wanted="$1" line value="${2-}"
        while IFS= read -r line || [[ -n "$line" ]]; do
            line=${line#"${line%%[![:blank:]]*}"}
            case "$line" in
                "$wanted"=*) value="${line#*=}" ;;
            esac
        done < "$CONF_FILE" || return 1
        value="${value%%[[:space:]]#*}"
        value="${value%"${value##*[![:space:]]}"}"
        value="${value%\"}"; value="${value#\"}"
        value="${value%\'}"; value="${value#\'}"
        printf '%s' "$value"
    }
    new_max=$(read_hot_key MAX_CONCURRENT)
    if ! new_user_caps=$(read_hot_key MAX_TIME_HARD_CAP_BY_USER) ||
       ! parse_user_runtime_caps "$new_user_caps"; then
        log "invalid MAX_TIME_HARD_CAP_BY_USER or unreadable config; keeping previous user runtime caps"
    fi
    new_cap=$(read_hot_key MAX_TIME_HARD_CAP)
    local docker_cap
    if docker_cap=$(read_hot_key DOCKER_MAX_TIME_HARD_CAP 3600) && valid_docker_cap "$docker_cap"; then
        DOCKER_MAX_TIME_HARD_CAP="$docker_cap"
    else
        log "invalid DOCKER_MAX_TIME_HARD_CAP; keeping previous Docker runtime cap"
    fi
    new_grace=$(read_hot_key KILL_GRACE)
    if new_cleanup_grace=$(read_hot_key PREPARE_CLEANUP_GRACE 30) && valid_cleanup_grace "$new_cleanup_grace"; then
        PREPARE_CLEANUP_GRACE="$new_cleanup_grace"
    else
        log "invalid PREPARE_CLEANUP_GRACE or unreadable config; keeping previous cleanup grace"
    fi
    new_priority=$(read_hot_key PRIORITY_AGING_SECONDS)
    if new_budget=$(read_hot_key MEMORY_BUDGET auto) && valid_memory_budget "${new_budget:-0}"; then
        MEMORY_BUDGET=${new_budget:-0}
    else
        log "invalid MEMORY_BUDGET or unreadable config; keeping previous staging budget"
    fi
    new_slots=$(read_hot_key MAX_STAGING_CONCURRENT)
    [[ "$new_slots" =~ ^[0-9]+$ ]] && MAX_STAGING_CONCURRENT="$new_slots"
    if new_lookahead=$(read_hot_key STAGING_LOOKAHEAD "$DEFAULT_STAGING_LOOKAHEAD") && valid_lookahead "$new_lookahead"; then
        STAGING_LOOKAHEAD=$new_lookahead
    else
        log "invalid STAGING_LOOKAHEAD or unreadable config; keeping previous lookahead"
    fi

    [[ "$new_max" =~ ^[1-9][0-9]*$ ]] && MAX_CONCURRENT="$new_max"
    if valid_runtime_seconds "$new_cap"; then
        MAX_TIME_HARD_CAP="$new_cap"
    elif [[ -n "$new_cap" ]]; then
        log "invalid MAX_TIME_HARD_CAP; keeping previous runtime cap"
    fi
    [[ "$new_grace" =~ ^[0-9]+$ ]] && KILL_GRACE="$new_grace"
    [[ "$new_priority" =~ ^[0-9]+$ ]] && PRIORITY_AGING_SECONDS="$new_priority"
    local sample_key sample_value
    sample_value=$(read_hot_key USAGE_SAMPLING_ENABLED)
    case "$sample_value" in
        1|true|TRUE|yes|YES|on|ON|0|false|FALSE|no|NO|off|OFF)
            USAGE_SAMPLING_ENABLED="$sample_value" ;;
    esac
    for sample_key in USAGE_SAMPLE_INTERVAL USAGE_SAMPLE_TIMEOUT USAGE_SAMPLE_ROUND_TIMEOUT \
                      USAGE_IDLE_GRACE USAGE_IDLE_SECONDS; do
        sample_value=$(read_hot_key "$sample_key")
        [[ "$sample_value" =~ ^[0-9]+([.][0-9]+)?$ ]] && printf -v "$sample_key" '%s' "$sample_value"
    done
    STATE_DIR="$old_state"
    load_runtime_devices
    log "config reloaded: max_concurrent=$MAX_CONCURRENT hard_cap=$MAX_TIME_HARD_CAP kill_grace=$KILL_GRACE priority_aging=$PRIORITY_AGING_SECONDS prepare_cleanup_grace=$PREPARE_CLEANUP_GRACE"
}

# 列出某 session 内仍存活的所有进程。任务经 setsid 启动，SID==TASK_PID，
# 即便后代被 reparent 到 init（PPID=1）其 session id 不变，故能可靠捞全。
# 纯 bash 读 /proc/<pid>/stat，避免每个 pid 都 fork cat / 子 shell —— 在 5000+
# 进程的机器上，原实现一次扫描要 10+ 秒，会把主循环吞掉数分钟。
# comm 字段可能含空格/括号，故先剥到最后一个 ") " 为止，
# 剩下从 state 开始：state(1) ppid(2) pgrp(3) session(4) ...
session_pids() {
    local sid="$1" p line
    [[ "$sid" =~ ^[1-9][0-9]*$ ]] || return 0
    for p in /proc/[0-9]*; do
        { read -r line < "$p/stat"; } 2>/dev/null || continue
        line="${line##*) }"
        set -- $line
        [[ "$4" == "$sid" && "$1" != Z && "$1" != X ]] && printf '%s ' "${p#/proc/}"
        set --
    done
}

# 向整个 session 发送一次信号（非阻塞）。返回 0 表示当时确有存活进程。
signal_session() {
    local sig="$1" sid="$2" pids
    pids=$(session_pids "$sid")
    [ -z "$pids" ] && return 1
    kill "-$sig" $pids 2>/dev/null
    return 0
}

# 列出 environ 里带本任务 marker 的所有进程。
#
# session_pids 的不变量（"后代即便 reparent 到 init，session id 不变"）只在后代
# 不主动改换门庭时成立。一个进程只要自己调 setsid()，SID 就变成它自己，从此
# 逃出 session_pids 的视野 —— 进程组同理。pytest 用 start_new_session=True 起
# 的推理引擎正是这样跑掉的：任务被 kill 后它活得好好的，攒到 4 个孤儿时吃掉了
# ~800 GiB 共享内存和 8 张卡，队列因无卡可分而饿死。
#
# environ 则不然：它在 fork/exec 时被继承，setsid 不会改写它。marker 是后代
# 无论怎么改换门庭都甩不掉的标记，也就是唯一可靠的归属证据。
#
# 一次 grep 扫完所有 /proc/*/environ。别改成逐个 pid fork 一次 grep —— 在 5000+
# 进程的机器上那要十几秒（session_pids 上面已经栽过一次同样的跟头）。
marked_pids() {
    local task_id="$1" f p out=""
    # 只有完整任务 ID 或旧版数字标记才能参与进程匹配。
    [[ "$task_id" =~ ^${QUEUE_TASK_ID_PATTERN}$ || "$task_id" =~ ^task_[0-9_]+$ ]] || return 0
    for f in $(grep -lFzx -- "TASKQUEUE_TASK_ID=$task_id" /proc/[0-9]*/environ 2>/dev/null); do
        # Task IDs are local to a queue. Check the forced state path only
        # for matching processes, keeping the full /proc scan batched.
        grep -qFzx -- "TASKQUEUE_LOCK_STATE_DIR=$STATE_DIR" "$f" 2>/dev/null || continue
        p="${f#/proc/}"
        p="${p%/environ}"
        [ "$p" = "$$" ] && continue   # daemon 自己不带 marker，纯属防御
        out="$out $p"
    done
    printf '%s' "${out# }"
}

# 一个任务"仍然活着的进程"的权威定义：session 内的 ∪ 带 marker 的。
# 两个视角缺一不可：marker 捞得到 setsid 逃逸的后代，session 捞得到 marker 之前
# 提交、环境里还没有 TASKQUEUE_TASK_ID 的老任务（daemon 升级时正在跑的那些）。
task_pids() {
    local task_id="$1" tpid="$2" p
    local -A seen=()
    for p in $(session_pids "$tpid") $(marked_pids "$task_id"); do
        seen["$p"]=1
    done
    printf '%s ' "${!seen[@]}"
}

# 清扫一个任务残留的全部进程：SIGTERM → 宽限 KILL_GRACE 秒 → SIGKILL。
sweep_task() {
    local task_id="$1" tpid="$2" tag="${3:-sweep}" leftover i
    leftover=$(task_pids "$task_id" "$tpid")
    [ -z "${leftover// /}" ] && return 0
    log "$tag: $task_id leftover: $leftover (SIGTERM)"
    kill -TERM $leftover 2>/dev/null
    for i in $(seq 1 "$KILL_GRACE"); do
        sleep 1
        leftover=$(task_pids "$task_id" "$tpid")
        [ -z "${leftover// /}" ] && return 0
    done
    log "$tag: $task_id survivors ignored SIGTERM, SIGKILL: $leftover"
    kill -KILL $leftover 2>/dev/null
}

# A killed Docker client does not prove the container has stopped. Retain
# running/ across retries and daemon restarts. Never wait on Docker in a tick.
recover_docker() {
    /usr/bin/env -i PATH=/usr/bin:/bin /usr/bin/python3 -I -B -S \
        "$SCRIPT_DIR/task_docker.py" recover "$STATE_DIR" "$1" >> "$LOGS_DIR/$1.log" 2>&1
}

declare -A DOCKER_REAP_PID
reap_docker() {
    local id=$1 pid=${DOCKER_REAP_PID[$1]:-}
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then return; fi
    (recover_docker "$id" || sleep 3) &
    DOCKER_REAP_PID[$id]=$!
}

# 将中断任务写入 done，确认容器已清理后再删除 running 记录并释放卡。
finalize_interrupted() {
    local task_id="$1"
    local exit_code="${2:-137}"
    local rf="$RUNNING_DIR/$task_id"
    local result_file="$DONE_DIR/.${task_id}.${BASHPID}.tmp"
    [ -f "$rf" ] || return 0
    if [[ -f "$RUNNING_DIR/.docker-$task_id.env" ]]; then
        reap_docker "$task_id"
        return 1
    fi
    unset 'DOCKER_REAP_PID[$task_id]'
    # A crash just after the atomic done rename leaves only metadata to clean.
    if [[ -f "$DONE_DIR/$task_id" ]]; then
        rm -f "$rf" "$RUNNING_DIR/${task_id}.env" "$FIFO_DIR/$task_id" "$LOGS_DIR/${task_id}.sh"
        return
    fi
    local submit_user submit_uid submit_time command device start_time request_raw request_origin
    local sequence_source policy_conf policy_whitelist policy_blacklist policy_ignore_whitelist policy_env_pool
    local global_pool global_pool_source
    submit_user=$(read_field SUBMIT_USER "$rf" || true)
    # A restart can interrupt the claim before the verified snapshot exists.
    submit_uid=""
    if [[ $(stat -c %u -- "$rf" 2>/dev/null) == "$EUID" ]]; then
        submit_uid=$(read_field SUBMIT_UID "$rf" || true)
    fi
    submit_time=$(read_field SUBMIT_TIME "$rf" || true)
    command=$(read_field COMMAND "$rf" || true)
    device=$(read_field DEVICE "$rf" || true)
    start_time=$(read_field START_TIME "$rf" || true)
    request_raw=$(read_field DEVICE_REQUEST_RAW "$rf" || true)
    request_origin=$(read_field DEVICE_REQUEST_ORIGIN "$rf" || true)
    sequence_source=$(read_field DEVICE_SEQUENCE_SOURCE "$rf" || true)
    policy_conf=$(read_field DEVICE_POLICY_CONF "$rf" || true)
    policy_whitelist=$(read_field DEVICE_POLICY_WHITELIST "$rf" || true)
    policy_blacklist=$(read_field DEVICE_POLICY_BLACKLIST "$rf" || true)
    policy_ignore_whitelist=$(read_field DEVICE_POLICY_IGNORE_WHITELIST "$rf" || true)
    policy_env_pool=$(read_field DEVICE_POLICY_ENV_POOL "$rf" || true)
    global_pool=$(read_field DEVICE_GLOBAL_POOL "$rf" || true)
    global_pool_source=$(read_field DEVICE_GLOBAL_POOL_SOURCE "$rf" || true)
    cat > "$result_file" <<EOF || return 1
SUBMIT_USER=$submit_user
SUBMIT_UID=$submit_uid
SUBMIT_TIME=$submit_time
COMMAND=$command
DEVICE=$device
DEVICE_REQUEST_RAW=$request_raw
DEVICE_REQUEST_ORIGIN=$request_origin
DEVICE_SEQUENCE_SOURCE=$sequence_source
DEVICE_POLICY_CONF=$policy_conf
DEVICE_POLICY_WHITELIST=$policy_whitelist
DEVICE_POLICY_BLACKLIST=$policy_blacklist
DEVICE_POLICY_IGNORE_WHITELIST=$policy_ignore_whitelist
DEVICE_POLICY_ENV_POOL=$policy_env_pool
DEVICE_GLOBAL_POOL=$global_pool
DEVICE_GLOBAL_POOL_SOURCE=$global_pool_source
START_TIME=$start_time
FINISH_TIME=$(date -Iseconds)
EXIT_CODE=$exit_code
EOF
    append_lifecycle_result "$task_id" "$result_file" || return 1
    [ -f "$LOGS_DIR/${task_id}.log" ] && echo "[taskqueue] 任务被中断（监管进程已退出）" >> "$LOGS_DIR/${task_id}.log"
    chmod 644 "$result_file" && mv -f "$result_file" "$DONE_DIR/$task_id" || return 1
    rm -f "$rf" "$RUNNING_DIR/${task_id}.env" "$FIFO_DIR/${task_id}" "$LOGS_DIR/${task_id}.sh"
}

# A supervisor can outlive the previous daemon while sweeping workers or
# committing the result. Authenticate reparented processes across restart.
owner_alive() {
    local pid="$1" rf="$2" line metadata
    local -a fields
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
    { IFS= read -r line < "/proc/$pid/stat"; } 2>/dev/null || return 1
    read -ra fields <<< "${line##*) }"
    [[ "${fields[0]:-Z}" != Z && "${fields[0]:-X}" != X ]] || return 1
    # This is on the polling path for every allocation. Read both fields
    # without forking a pair of command substitutions per task and tick.
    { metadata=$(<"$rf"); } 2>/dev/null || return 1
    metadata=$'\n'"$metadata"$'\n'
    if [[ "$metadata" != *$'\nRUN_TASK_START_TICKS='* ]]; then
        # Compatibility with supervisors started before identity tracking.
        [[ "${fields[1]:-}" == "$$" ]]
        return
    fi
    [[ -n "${fields[19]:-}" &&
       "$metadata" == *$'\nRUN_TASK_START_TICKS='"${fields[19]}"$'\n'* &&
       "$metadata" == *$'\nRUN_TASK_BOOT_ID='"$HOST_BOOT_ID"$'\n'* ]]
}

# A session may still have workers after its leader exits. Keep its SID
# unless the boot changed or the leader PID now belongs to another process.
task_session() {
    local rf="$1" pid boot ticks line
    local -a fields
    # A daemon crash can leave an unsealed submitter-owned claim. Only a
    # daemon-owned record can authorize signalling an entire session.
    [[ -O "$rf" && ! -L "$rf" ]] || return 1
    pid=$(read_field TASK_PID "$rf") || return 1
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
    boot=$(read_field RUN_TASK_BOOT_ID "$rf")
    [[ -z "$boot" || "$boot" == "$HOST_BOOT_ID" ]] || return 1
    ticks=$(read_field TASK_START_TICKS "$rf")
    if [[ -n "$ticks" ]] && { IFS= read -r line < "/proc/$pid/stat"; } 2>/dev/null; then
        read -ra fields <<< "${line##*) }"
        [[ "${fields[19]:-}" == "$ticks" ]] || return 1
    fi
    printf '%s' "$pid"
}

leader_alive() {
    local pid="$1" ticks="${2:-}" line
    local -a fields
    [[ -n "$pid" ]] && { IFS= read -r line < "/proc/$pid/stat"; } 2>/dev/null || return 1
    read -ra fields <<< "${line##*) }"
    [[ "${fields[0]:-Z}" != Z && "${fields[0]:-X}" != X &&
       ( -z "$ticks" || "${fields[19]:-}" == "$ticks" ) ]]
}

reconcile_running() {
    for rf in "$RUNNING_DIR"/{task_*,$QUEUE_SHORT_GLOB}; do
        [ -f "$rf" ] || continue
        [[ "$rf" == *.env ]] && continue
        local task_id tpid owner
        task_id=$(basename "$rf")
        owner=$(read_field RUN_TASK_PID "$rf")
        if owner_alive "$owner" "$rf"; then
            log "reconcile: $task_id supervisor $owner still active"
            continue
        fi
        tpid=$(task_session "$rf")
        if leader_alive "$tpid"; then
            [[ -z "$owner" ]] || request_task_cancel "$task_id" supervisor_lost
            log "reconcile: $task_id still alive (pid=$tpid)"
        else
            log "reconcile: $task_id orphaned (pid=${tpid:-none} dead), sweeping + finalizing"
            sweep_task "$task_id" "${tpid:-0}" reconcile
            finalize_interrupted "$task_id" 137
        fi
    done
}

# Uses the per-task locals of run_task, including the original exit code.
publish_finished_task() {
    local result_file="$DONE_DIR/.${task_id}.${BASHPID}.tmp"
    cat > "$result_file" <<EOF || return 1
SUBMIT_USER=$SUBMIT_USER
SUBMIT_UID=$SUBMIT_UID
SUBMIT_TIME=$SUBMIT_TIME
COMMAND=$COMMAND
DEVICE=$DEVICE
DEVICE_REQUEST_RAW=$DEVICE_REQUEST_RAW
DEVICE_REQUEST_ORIGIN=$DEVICE_REQUEST_ORIGIN
DEVICE_SEQUENCE_SOURCE=$DEVICE_SEQUENCE_SOURCE
DEVICE_POLICY_CONF=$DEVICE_POLICY_CONF
DEVICE_POLICY_WHITELIST=$DEVICE_POLICY_WHITELIST
DEVICE_POLICY_BLACKLIST=$DEVICE_POLICY_BLACKLIST
DEVICE_POLICY_IGNORE_WHITELIST=$DEVICE_POLICY_IGNORE_WHITELIST
DEVICE_POLICY_ENV_POOL=$DEVICE_POLICY_ENV_POOL
DEVICE_GLOBAL_POOL=$DEVICE_GLOBAL_POOL
DEVICE_GLOBAL_POOL_SOURCE=$DEVICE_GLOBAL_POOL_SOURCE
START_TIME=$start_iso
FINISH_TIME=$finish_iso
EXIT_CODE=$exit_code
LOG_FILE=$task_log
EOF
    append_lifecycle_result "$task_id" "$result_file" || return 1
    chmod 644 "$result_file" && mv -f "$result_file" "$DONE_DIR/$task_id" || return 1
}

# run one task
run_task() {
    local log_dropped=0
    local task_id="$1" hard_cap="$2"
    if [[ -n "${dispatch_fd:-}" ]]; then exec {dispatch_fd}<&-; fi

    # 监管进程（本函数所在的后台 fork）的 pid，供 reap_orphans 判断"任务是否正在
    # 正常收尾"。必须用 $BASHPID 而非 $$：`run_task ... &` 是子 shell，$$ 在其中
    # 仍是 daemon 自己的 pid，写进去会让每个任务都被判成"有活的监管进程"，孤儿
    # 回收将彻底失效、设备永久泄漏。
    #
    # 写在函数第一行而不是与 TASK_PID 并排：这样连"run_task 在 exec 出 leader
    # 之前就挂掉"的窗口也被覆盖——那种 running 文件没有 TASK_PID，旧逻辑会永远
    # 跳过它，设备再也回不来。
    # A recycled PID must not authenticate an allocation.
    # /proc stat's comm field can contain spaces/parentheses; split after it.
    local monitor_proc_stat monitor_proc_fields
    if ! IFS= read -r monitor_proc_stat < "/proc/$BASHPID/stat" ||
       ! read -ra monitor_proc_fields <<< "${monitor_proc_stat##*) }" ||
       ! printf 'RUN_TASK_START_TICKS=%s\nRUN_TASK_BOOT_ID=%s\nRUN_TASK_PID=%s\n' \
         "${monitor_proc_fields[19]}" "$HOST_BOOT_ID" "$BASHPID" >> "$RUNNING_DIR/$task_id"; then
        log "cannot register supervisor for $task_id, refusing launch"
        return 1
    fi

    parse_task_file "$RUNNING_DIR/$task_id"
    # Check against the claimed inode owner and the scheduler's actual grant.
    # Neither the request fields nor the submitted environment are trusted.
    local launch_mode="$TASK_EXECUTION_MODE"
    local docker_devices="${4:-}"
    if [[ "$DOCKER_ONLY" == true && -z "$DOCKER_IMAGE" ]]; then
        write_reject "$task_id" "error: DOCKER_ONLY requires a managed container. Resubmit with the current client."
        return 0
    fi
    if [[ -n "$DOCKER_IMAGE" ]]; then
        [[ "$docker_devices" != none ]] || docker_devices=""
        if [[ -n "$FREQ_MHZ" || -f "$STAGE_DIR/children/$task_id" ||
              ",${DOCKER_IMAGES:-}," != *",$DOCKER_IMAGE,"* ||
              ( "$DEVICE" != "$docker_devices" && !( "$DEVICE" == none && -z "$docker_devices" ) ) ||
              ( -n "$docker_devices" && ! "$docker_devices" =~ ^[0-9]+(,[0-9]+)*$ ) ]]; then
            write_reject "$task_id" "error: Docker image, device grant, staging or frequency policy rejected"
            return 0
        fi
        launch_mode=docker
    elif [[ -n "$FREQ_MHZ" || "${5:-}" == recover ]]; then
        if [[ ! "$FREQ_MHZ" =~ ^([1-9][0-9]{0,4})?$ || -z "${3:-}" || "$SUBMIT_USER" != "${3:-}" ||
              "$DEVICE" != "${4:-}" || ! "$DEVICE" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
            write_reject "$task_id" "error: invalid --freq request, owner or device allocation"
            return 0
        fi
        launch_mode=frequency
    fi
    if task_cancelled "$RUNNING_DIR/$task_id" "$task_id"; then
        write_reject "$task_id" '[taskqueue] 任务在执行前已取消' 143
        return 0
    fi

    # 兜底: 避免 auto / auto:N 直接传给 npu-lock
    if [[ "$DEVICE" == "auto" || "$DEVICE" == auto:* ]]; then
        local resolved_device
        # This fallback runs outside a scheduler tick, so the task's own plane
        # affinity has to be re-established instead of inheriting whatever the
        # previous tick left in the shared snapshot variable.
        SCHEDULER_TASK_GROUP_AFFINITY=$(scheduler_task_group_affinity "$RUNNING_DIR/$task_id")
        SCHEDULER_TASK_ALLOCATION_POOLS=$(read_field DEVICE_ALLOCATION_POOLS "$RUNNING_DIR/$task_id" || true)
        resolved_device=$(resolve_device_request "$RUNNING_DIR/$task_id" "$task_id" "$DEVICE" "$DEVICE_POOL")
        local resolve_status=$?
        SCHEDULER_TASK_GROUP_AFFINITY=0
        SCHEDULER_TASK_ALLOCATION_POOLS=""
        if (( resolve_status != 0 )); then
            write_reject "$task_id" "error: failed to resolve device request '$DEVICE'"
            return 0
        fi
        DEVICE="$resolved_device"
    fi
    # Recheck the logical partition against the concrete device list at the
    # execution boundary, including the fallback path above.
    local allocation_pools
    allocation_pools=$(read_field DEVICE_ALLOCATION_POOLS "$RUNNING_DIR/$task_id" || true)
    if [[ -n "$allocation_pools" ]]; then
        if ! scheduler_allocation_pools_valid "$allocation_pools"; then
            write_reject "$task_id" "error: malformed DEVICE_ALLOCATION_POOLS"
            return 0
        fi
        SCHEDULER_TASK_ALLOCATION_POOLS="$allocation_pools"
        if [[ -n "$DEVICE" && "$DEVICE" != none ]] &&
           ! scheduler_devices_same_allocation_pool "$DEVICE"; then
            SCHEDULER_TASK_ALLOCATION_POOLS=""
            write_reject "$task_id" "error: device allocation spans logical whitelist pools"
            return 0
        fi
        SCHEDULER_TASK_ALLOCATION_POOLS=""
    fi

    # Resolve before launch. Oversized requests may be clamped to a host
    # cap, but must never wrap to zero and disable the watchdog.
    local effective_max_time="$MAX_TIME"
    [[ "$effective_max_time" =~ ^[0-9]+$ ]] || effective_max_time=300
    effective_max_time=${effective_max_time#"${effective_max_time%%[!0]*}"}
    effective_max_time=${effective_max_time:-0}
    hard_cap=$((10#$hard_cap))
    if [[ "$launch_mode" == docker && -n "$docker_devices" ]]; then
        # Even a per-user exemption cannot grant an unbounded NPU shell.
        local limit
        for limit in "$MAX_TIME_HARD_CAP" "$DOCKER_MAX_TIME_HARD_CAP"; do
            if (( 10#$limit > 0 && (hard_cap == 0 || 10#$limit < hard_cap) )); then
                hard_cap=$((10#$limit))
            fi
        done
    fi
    if ! valid_runtime_seconds "$effective_max_time"; then
        if (( hard_cap == 0 )); then
            write_reject "$task_id" "error: --max-time exceeds the supported range"
            return 0
        fi
        effective_max_time=$hard_cap
    elif (( hard_cap > 0 && (effective_max_time == 0 || effective_max_time > hard_cap) )); then
        effective_max_time=$hard_cap
    fi

    log "exec: [$SUBMIT_USER] $COMMAND"

    # 从 .env 快照加载用户完整环境
    # Only the scheduler and frequency controller may advertise an assignment.
    unset TASK_DEVICE TASK_FREQ_MHZ
    local -a env_args=()
    local env_file="$RUNNING_DIR/${task_id}.env"
    if [[ "$launch_mode" != docker && -f "$env_file" ]]; then
        while IFS= read -r -d '' line; do
            [[ "$line" != TASK_DEVICE=* && "$line" != TASK_FREQ_MHZ=* ]] || continue
            env_args+=("$line")
        done < "$env_file"
        rm -f "$env_file"
    fi

    # 强制覆盖（优先级最高）
    env_args+=(TASKQUEUE_INSIDE=1 NPU_LOCKED_DEVICE=)
    # 归属 marker：任务的每个后代都继承它，包括 setsid 出去、SID/PGID 都不再指向
    # 本任务的那些。清扫时靠它认人（见 marked_pids）。
    env_args+=(TASKQUEUE_TASK_ID="$task_id")
    env_args+=(TASKQUEUE_LOCK_STATE_DIR="$STATE_DIR")

    # 设备环境变量注入
    # 设备互斥靠 npu-lock 保证，设备选择靠自动追加 --device 参数
    if [[ -n "$DEVICE" && "$DEVICE" != "none" ]]; then
        env_args+=(TASK_DEVICE="$DEVICE")
    fi

    # {} 占位符替换（支持双引号命令，替换后跳过自动注入）
    local placeholder_used=false
    if [[ "$launch_mode" != docker && -n "$DEVICE" && "$DEVICE" != "none" && "$COMMAND" == *'{}'* ]]; then
        COMMAND="${COMMAND//\{\}/$DEVICE}"
        placeholder_used=true
        log "placeholder: {} -> $DEVICE"
    fi

    # 自动注入 --device 参数（仅 --device auto 时，手动指定卡号不注入）
    # 跳过条件：
    #   1. 非 auto 分配（用户手动指定了卡号）
    #   2. 使用了 {} 占位符（已替换完成）
    #   3. 使用了 $TASK_DEVICE 占位符（用户自己处理设备号）
    #   4. 命令已含 --device/--devices（用户已显式指定）
    #   5. 命令已含 -d <数字>（用户已显式指定设备号）
    #   6. 命令含管道/链式符号（追加到末尾会作用于错误的子命令）
    if [[ "$launch_mode" != docker && -n "$DEVICE" && "$DEVICE" != "none" && "${DEVICE_AUTO:-0}" == "1" ]]; then
        if [[ "$placeholder_used" == "true" ]]; then
            log "placeholder {} used, skip auto-inject"
        elif [[ "$COMMAND" == *'$TASK_DEVICE'* || "$COMMAND" == *'${TASK_DEVICE}'* ]]; then
            log "user uses \$TASK_DEVICE, skip auto-inject"
        elif [[ "$COMMAND" =~ (^|[[:space:]])(--devices?)(([[:space:]]+|=)|$) ]]; then
            log "user-specified: ${BASH_REMATCH[2]}, skip auto-inject"
        elif [[ "$COMMAND" =~ (^|[[:space:]])-d[[:space:]]+[0-9] ]]; then
            log "user-specified: -d <number>, skip auto-inject"
        elif [[ "$COMMAND" == *"|"* || "$COMMAND" == *"&&"* || "$COMMAND" == *"||"* || "$COMMAND" == *";"* ]]; then
            log "compound command detected, skip auto-inject (use \$TASK_DEVICE)"
        else
            COMMAND="$COMMAND --device $DEVICE"
            log "auto-inject: --device $DEVICE"
        fi
    fi

    if task_cancelled "$RUNNING_DIR/$task_id" "$task_id"; then
        write_reject "$task_id" '[taskqueue] 任务在执行前已取消' 143
        return 0
    fi

    # 构建执行脚本（避免多层 bash -c 引号嵌套）
    local task_script="$LOGS_DIR/${task_id}.sh"
    local script_text=$'#!/bin/bash\n' work_line
    if [[ -n "$WORK_DIR" ]]; then
        printf -v work_line 'cd -- %q || exit 125\n' "$WORK_DIR"
        script_text+="$work_line"
    fi
    if [[ -f "$STAGE_DIR/children/$task_id" ]]; then
        script_text+=$'touch "$TASK_STAGE_DIR/locked" || exit 125\n'
    fi
    # Never run a truncated command if a write or close failed.
    if [[ "$launch_mode" != docker ]] &&
       { ! cat > "$task_script" <<< "$script_text$COMMAND" || ! chmod 644 "$task_script"; }; then
        rm -f -- "$task_script"
        write_reject "$task_id" "error: cannot write task script"
        return 1
    fi

    # The outer lock owns the allocation. Legacy nested calls inherit it.
    local exec_cmd="bash '$task_script'"
    local -a sampler=() docker_command=()
    local cann=/usr/local/Ascend/cann driver=/usr/local/Ascend/driver/lib64
    local -a frequency_controller=(
        /usr/bin/env ASCEND_HOME_PATH="$cann" ASCEND_OPP_PATH="$cann/opp" ASCEND_AICPU_PATH="$cann"
        LD_LIBRARY_PATH="$cann/lib64:$cann/lib64/plugin/opskernel:$cann/lib64/plugin/nnengine:$driver:$driver/common:$driver/driver"
        /usr/bin/python3 -I -B -S "$SCRIPT_DIR/aic_frequency.py")
    if [[ "$launch_mode" == docker ]]; then
        docker_command=(/usr/bin/python3 -I -B -S "$SCRIPT_DIR/task_docker.py" run
            "$STATE_DIR" "$task_id" "$docker_devices" "$DOCKER_IMAGES" "${DOCKER_WORKSPACE_ROOT:-}")
    fi
    if [[ -n "$DEVICE" && "$DEVICE" != "none" ]]; then
        local sample_cmd="" sample_user="$SUBMIT_USER"
        [[ "$TASK_EXECUTION_MODE" != root && "$launch_mode" != docker ]] || sample_user=root
        case "${USAGE_SAMPLING_ENABLED:-false}" in
            1|true|TRUE|yes|YES|on|ON)
                # Only the allocated job probes hardware, after npu_lock has
                # acquired the cards and closed lock FDs in its child.
                if python3 -I "$SCRIPT_DIR/device_usage.py" prepare "$STATE_DIR" "$task_id" "$sample_user" "$DEVICE"; then
                    sampler=(python3 -I "$SCRIPT_DIR/device_usage.py" run
                        --output "$STATE_DIR/usage/tasks/$task_id.json"
                        --task-id "$task_id" --user "$SUBMIT_USER" --devices "$DEVICE"
                        --interval "${USAGE_SAMPLE_INTERVAL:-15}" --timeout "${USAGE_SAMPLE_TIMEOUT:-2}"
                        --grace "${USAGE_IDLE_GRACE:-0}" --threshold "${USAGE_IDLE_SECONDS:-60}"
                        --round-timeout "${USAGE_SAMPLE_ROUND_TIMEOUT:-6}" --)
                    printf -v sample_cmd '%q ' "${sampler[@]}" bash "$task_script"
                else
                    log "warning: device telemetry preparation failed for $task_id"
                fi ;;
        esac
        if [[ "$launch_mode" == docker ]]; then
            local -a docker_lock=(/bin/bash "$SCRIPT_DIR/npu_lock.sh" "$docker_devices" --timeout 0 --)
            if [[ "${5:-}" == recover ]]; then
                # As with a native recovery, only the controller may enter a
                # marked lock. Restore before the sampler or Docker can start.
                docker_lock=(/usr/bin/env -u TASKQUEUE_INSIDE "${docker_lock[@]}"
                    "${frequency_controller[@]}" recover-for-docker "$docker_devices")
            fi
            docker_command=("${docker_lock[@]}" "${sampler[@]}" "${docker_command[@]}")
        elif [[ "$launch_mode" == frequency ]]; then
            # The privileged wrapper takes the lock before starting the sampler.
            exec_cmd="${sample_cmd:-$exec_cmd}"
        elif [[ -n "$sample_cmd" ]]; then
            exec_cmd="'$SCRIPT_DIR/npu_lock.sh' $DEVICE --timeout 0 -- $sample_cmd"
        else
            exec_cmd="'$SCRIPT_DIR/npu_lock.sh' $DEVICE --timeout 0 -- bash '$task_script'"
        fi
    fi

    local task_log="$LOGS_DIR/${task_id}.log"
    # Truncate once. The watchdog and workload write through independent
    # descriptors, so every writer must append, including TERM handlers.
    if ! : > "$task_log" || ! chmod 644 "$task_log"; then
        rm -f -- "$task_script"
        write_reject "$task_id" "error: cannot create task log"
        return 1
    fi

    # Linux allows opening a FIFO read/write. Keep its writer alive through
    # stdin itself, so no sleep process can outlive a killed supervisor.
    local fifo_path="$FIFO_DIR/$task_id"
    if [[ "$INTERACTIVE" == "1" ]]; then
        if ! mkfifo -m 666 "$fifo_path" || ! exec 0<>"$fifo_path"; then
            rm -f -- "$task_script"
            write_reject "$task_id" "error: cannot open interactive FIFO"
            return 1
        fi
        log "interactive: fifo=$fifo_path"
    else
        exec 0</dev/null
    fi

    local start_iso; start_iso=$(date -Iseconds)
    local docker_deadline=0 uptime
    case "$launch_mode" in
        docker)
            # Use one boot-relative deadline, including lock wait and Docker
            # startup. The in-container guard survives loss of the host workers.
            if (( effective_max_time )); then
                if ! read -r uptime _ < /proc/uptime || [[ ! "$uptime" =~ ^[0-9]+\.[0-9]{2}$ ]]; then
                    write_reject "$task_id" "error: cannot establish Docker deadline"
                    return 1
                fi
                docker_deadline=$((10#${uptime/./} + 100 * effective_max_time))
            fi
            # No submitted variables or shell text enter the host Docker client.
            setsid /usr/bin/env -i PATH=/usr/bin:/bin TASKQUEUE_INSIDE=1 \
                TASKQUEUE_LOCK_STATE_DIR="$STATE_DIR" TASKQUEUE_TASK_ID="$task_id" TASK_DEVICE="$docker_devices" \
                "${docker_command[@]}" "$docker_deadline" <&0 >> "$task_log" 2>&1 4>&- 5<&- &
            ;;
        frequency)
            # The daemon's lock and HAL process receive only trusted settings.
            # Pass the workload separately on fd 3, leaving interactive stdin intact.
            local stage_role=""
            [[ ! -f "$STAGE_DIR/children/$task_id" ]] || stage_role=device
            setsid /usr/bin/env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/root \
                TASKQUEUE_LOCK_STATE_DIR="$STATE_DIR" TASKQUEUE_TASK_ID="$task_id" TASK_STAGE_ROLE="$stage_role" \
                /bin/bash "$SCRIPT_DIR/npu_lock.sh" "$DEVICE" --timeout 0 -- \
                "${frequency_controller[@]}" run "$CONFIG_DIR/aic-frequencies.conf" \
                "$FREQ_MHZ" "$DEVICE" "$SUBMIT_USER" "$TASK_EXECUTION_MODE" \
                3< <(printf '%s\0' "$exec_cmd" "${env_args[@]}") <&0 >> "$task_log" 2>&1 4>&- 5<&- &
            ;;
        HwHiAiUser)
            # 保留提交用户 UID，HwHiAiUser 只提供 NPU 访问权限。
            if [ -n "$SUBMIT_USER" ] && [ "$SUBMIT_USER" != root ] && [ "$(id -u)" -eq 0 ]; then
                local primary_gid user_groups hw_gid group_csv
                primary_gid=$(id -g "$SUBMIT_USER" 2>/dev/null) || {
                    write_reject "$task_id" "error: submit user '$SUBMIT_USER' does not exist"
                    return 0
                }
                user_groups=$(id -G "$SUBMIT_USER")
                hw_gid=$(getent group HwHiAiUser | cut -d: -f3)
                case " $user_groups " in
                    *" $hw_gid "*) ;;
                    *) user_groups="$user_groups $hw_gid" ;;
                esac
                group_csv="${user_groups// /,}"
                setsid setpriv --reuid "$SUBMIT_USER" --regid "$primary_gid" \
                    --groups "$group_csv" -- env "${env_args[@]}" /bin/bash -c "$exec_cmd" \
                    <&0 >> "$task_log" 2>&1 4>&- 5<&- &
            else
                setsid env "${env_args[@]}" /bin/bash -c "$exec_cmd" <&0 >> "$task_log" 2>&1 4>&- 5<&- &
            fi
            ;;
        root)
            log "exec: $task_id configured for root execution (submitted by $SUBMIT_USER)"
            setsid env "${env_args[@]}" /bin/bash -c "$exec_cmd" <&0 >> "$task_log" 2>&1 4>&- 5<&- &
            ;;
    esac
    local task_pid=$!
    exec 0</dev/null
    local leader_stat
    local -a leader_fields=()
    if { IFS= read -r leader_stat < "/proc/$task_pid/stat"; } 2>/dev/null; then
        read -ra leader_fields <<< "${leader_stat##*) }"
    fi
    printf 'TASK_START_TICKS=%s\nTASK_PID=%s\nSTART_TIME=%s\n' \
        "${leader_fields[19]:-}" "$task_pid" "$start_iso" >> "$RUNNING_DIR/$task_id"

    # A later config reload must not change the deadline shown for a live task.
    printf 'EFFECTIVE_MAX_TIME=%s\n' "$effective_max_time" >> "$RUNNING_DIR/$task_id"
    if [[ -f "$STAGE_DIR/children/$task_id" ]]; then
        printf 'STAGE_MAX_TIME=%s\n' "$effective_max_time" >> "$RUNNING_DIR/$task_id"
    fi
    log "exec: pid=$task_pid (max_time=${effective_max_time}s)"

    # 超时看门狗：超过 MAX_TIME 自动 kill（0=不限时）
    local watchdog_pid=""
    if (( effective_max_time > 0 )); then
        # The coprocess reads its private pipe. EOF means the supervisor
        # exited; read timeout (>128) means the actual deadline expired.
        coproc TASK_TIMER {
            IFS= read -r -t "$effective_max_time"
            (( $? > 128 )) || exit 0
            if leader_alive "$task_pid" "${leader_fields[19]:-}"; then
                request_task_cancel "$task_id" device_timeout
                echo "[taskqueue] 任务超时 (${effective_max_time}s)，已自动终止" >> "$task_log"
                kill -TERM -- -"$task_pid" 2>/dev/null
                IFS= read -r -t 3
                (( $? > 128 )) || exit 0
                leader_alive "$task_pid" "${leader_fields[19]:-}" && kill -KILL -- -"$task_pid" 2>/dev/null
            fi
        }
        watchdog_pid=$!
    fi

    wait $task_pid
    local exit_code=$?
    # The container can reach its deadline just before our timer fires.
    if (( docker_deadline && (exit_code == 124 || exit_code == 137) )) &&
       read -r uptime _ < /proc/uptime && (( 10#${uptime/./} >= docker_deadline )); then
        request_task_cancel "$task_id" device_timeout
    fi
    # A handler can catch TERM, clean up and return zero. Do not report a
    # cancelled or timed-out run as a successful test. Preserve nonzero exits.
    if [[ "$exit_code" == 0 && -f "$KILL_DIR/$task_id" ]]; then
        exit_code=143
    fi

    # 取消看门狗
    if [[ -n "$watchdog_pid" ]]; then
        kill "$watchdog_pid" 2>/dev/null
        wait "$watchdog_pid" 2>/dev/null
    fi

    # leader 退出后清扫：python/tee 等后代可能脱离 leader（reparent 到 init）仍在占用
    # NPU。不清扫就会把卡泄漏给已"完成"的任务，调度器误判空闲后引发双占卡。
    #
    # 这里是所有终止路径的必经之地 —— 正常结束、超时看门狗、--kill，最后都会走到
    # 上面的 wait 返回。session ∪ marker 的并集扫，能捞到自己 setsid 出去的后代。
    sweep_task "$task_id" "$task_pid" sweep

    if [[ "$launch_mode" == docker ]]; then
        rm -f -- "$env_file"
        while [[ -f "$RUNNING_DIR/.docker-$task_id.env" ]]; do
            recover_docker "$task_id" && break
            log "Docker cleanup pending for $task_id, retaining allocation"
            sleep 3
        done
    fi

    rm -f "$fifo_path"
    rm -f "$task_script"

    log "done: $task_id (exit=$exit_code)"

    # The supervisor owns this allocation until its exact result is visible.
    # Retry here, never in the dispatch loop. Preserve the real finish time.
    local finish_iso delay=1
    finish_iso=$(date -Iseconds)
    until publish_finished_task; do
        log "result write failed for $task_id, retrying in ${delay}s"
        sleep "$delay"
        if (( delay < 8 )); then delay=$((delay * 2)); fi
    done
    rm -f "$RUNNING_DIR/$task_id"
    CURRENT_JOBS=$((CURRENT_JOBS - 1))
}

# Only daemon diagnostics may be dropped. fd 4 is the nonblocking write end
# of a bounded pipe. Keep a spare reader on fd 5 so a dead logger cannot
# deliver SIGPIPE to the scheduler or to an existing task supervisor.
start_logger() {
    exec 4> >(exec /usr/bin/python3 -I -B -S "$SCRIPT_DIR/daemon_log.py" "$LOG_FILE" 7<&-)
    logger_pid=$!
    if ! exec 5</proc/self/fd/4 ||
       ! /usr/bin/python3 -I -B -S -c 'import os; os.set_blocking(1, False)' >&4; then
        exec 4>/dev/null 5</dev/null
        echo "warning: daemon diagnostics unavailable" >&2
    fi
    logger_retry=$((SECONDS + 5))
}

log() {
    # Keep each record below Linux PIPE_BUF, even for four-byte UTF-8 text.
    local message="$*" prefix="" stamp
    if (( log_dropped )); then prefix="[logger] dropped $log_dropped records (pipe full) "; fi
    if (( $# == 0 && log_dropped == 0 )); then return 0; fi
    if (( ${#message} > 960 )); then message="${message:0:957}..."; fi
    printf -v stamp '%(%Y-%m-%dT%H:%M:%S%z)T' -1
    if printf '[%s:%s] %s%s\n' "${stamp:0:-2}" "${stamp: -2}" "$prefix" "$message" 2>/dev/null >&4; then
        log_dropped=0
    elif (( $# )); then
        log_dropped=$((log_dropped + 1))
    fi
    return 0
}

# Claim and launch a task selected by the active scheduler. Policy modules do
# not move queue files or start processes directly; this keeps the atomic state
# transition and the in-tick resource accounting in daemon core.
start_pending_task() {
    local task_file="$1"
    local task_id="$2"
    local pending_dev="$3"
    local pending_device_count="$4"

    if [[ -f "$STAGE_DIR/children/$task_id" ]]; then
        # A timeout or cancellation is settled by the next serial stage tick.
        # A broken handoff cannot be retried by reading weights on a device.
        stage_daemon check "$task_id" 2>&4 || {
            if (( $? == 2 )); then
                scheduler_reject_pending_task "$task_file" "$task_id" "invalid staging manifest"
            fi
            return 1
        }
    fi
    log "processing: $task_id"

    if ! scheduler_claim_pending "$task_file" "$task_id" "${5:-}"; then
        log "skip $task_id (claim did not complete)"
        return 1
    fi
    if [[ -f "$STAGE_DIR/children/$task_id" ]]; then
        local claimed_time
        IFS=' ' read -r claimed_time _ < /proc/uptime
        printf 'STAGE_CLAIM=%s\n' "$claimed_time" >> "$RUNNING_DIR/$task_id"
    fi
    # The claim preserves the submitter's file ownership. Capture it before
    # rewriting DEVICE, which can replace the inode. Ignore client-supplied names.
    local hard_cap=$MAX_TIME_HARD_CAP owner="" entry claimed="$RUNNING_DIR/$task_id"
    # Only the explicit deny can affect dispatch. Avoid a Python process for
    # ordinary quota-only policies. Check before rewriting the claimed file.
    if [[ -f "$SUBMIT_LIMITS_FILE" && $(<"$SUBMIT_LIMITS_FILE") =~ =[[:blank:]]*-1([[:space:]#]|$) ]]; then
        local rejection
        if ! rejection=$(command -p python3 -I -B "$SCRIPT_DIR/submit_limits.py" check \
                "$SUBMIT_LIMITS_FILE" "$claimed" 2>&1); then
            parse_task_file "$claimed"
            write_reject "$task_id" "$rejection" 75
            return 1
        fi
    fi
    # Recovery is lazy. Never touch a device at daemon startup or outside
    # an allocation. The helper rechecks the markers once it holds the locks.
    local recovery="" dev
    local -a assigned_ids=()
    IFS=, read -ra assigned_ids <<< "$pending_dev"
    for dev in "${assigned_ids[@]}"; do
        if [[ "$dev" =~ ^[0-9]+$ ]] &&
           [[ -e "$STATE_DIR/locks/aic-frequency/.aic-restore-$dev" ||
              -L "$STATE_DIR/locks/aic-frequency/.aic-restore-$dev" ]]; then
            recovery=recover
            break
        fi
    done
    if (( ${#USER_RUNTIME_CAPS[@]} )) || [[ -n "$recovery" || $(<"$claimed") =~ (^|$'\n')FREQ_MHZ=[0-9] ]]; then
        if [[ -L "$claimed" ]] || ! owner=$(stat -c '%h:%U' -- "$claimed") ||
           [[ "$owner" != 1:* || "$owner" == 1:UNKNOWN ]]; then
            parse_task_file /dev/null
            write_reject "$task_id" "error: cannot verify task owner for runtime limit or --freq"
            return 1
        fi
        owner=${owner#1:}
        for entry in "${USER_RUNTIME_CAPS[@]}"; do
            if [[ "${entry%%=*}" == "$owner" ]]; then
                hard_cap=${entry#*=}
                break
            fi
        done
    fi
    # Check owner-based policy on the original inode, then seal a new
    # daemon-owned record containing the verified UID and resolved devices.
    if ! /usr/bin/python3 -I -B -S "$SCRIPT_DIR/task_identity.py" freeze "$claimed" "$pending_dev" 2>&4; then
        parse_task_file /dev/null
        rm -f -- "$PENDING_DIR/$task_id.env" "$RUNNING_DIR/$task_id.env"
        write_reject "$task_id" "error: invalid submitter identity or task metadata"
        return 1
    fi

    if task_cancelled "$RUNNING_DIR/$task_id" "$task_id"; then
        parse_task_file "$RUNNING_DIR/$task_id"
        write_reject "$task_id" '[taskqueue] 任务在调度时已取消' 143
        return 1
    fi

    # Count the assignment only after the identity check succeeds.
    if [[ -n "$pending_dev" && "$pending_dev" != "none" ]]; then
        IN_USE_SET="$IN_USE_SET$pending_dev,"
    fi

    run_task "$task_id" "$hard_cap" "$owner" "$pending_dev" "$recovery" &
    JOB_PIDS+=($!)
    CURRENT_JOBS=$((CURRENT_JOBS + 1))
    if [[ "$pending_device_count" -eq 8 ]]; then
        RUNNING_8_CARD_TASKS=$((RUNNING_8_CARD_TASKS + 1))
    fi
}

load_scheduler() {
    local scheduler_dir="$SCRIPT_DIR/schedulers"
    local scheduler_core="$scheduler_dir/_core.sh"
    local scheduler_module path
    local priority_module="$scheduler_dir/_priority.sh"
    local caps_module="$scheduler_dir/_runtime_caps.sh"

    # A mode is an identifier, never a path. The leading-underscore core file
    # therefore cannot be selected, while adding a policy no longer requires a
    # daemon case statement change.
    if [[ ! "$SCHEDULER_MODE" =~ ^[a-z][a-z0-9_]*$ ]]; then
        echo "error: unsupported SCHEDULER_MODE '$SCHEDULER_MODE'" >&2
        return 1
    fi
    scheduler_module="$scheduler_dir/$SCHEDULER_MODE.sh"

    if [[ -L "$scheduler_dir" || ! -d "$scheduler_dir" ]]; then
        echo "error: scheduler module directory is missing or unsafe: $scheduler_dir" >&2
        return 1
    fi
    for path in "$caps_module" "$scheduler_dir/_task_ids.sh" "$priority_module" "$scheduler_core" "$scheduler_module"; do
        if [[ -L "$path" || ! -f "$path" ]]; then
            echo "error: unsupported SCHEDULER_MODE '$SCHEDULER_MODE'" >&2
            return 1
        fi
    done

    # Installed modules are executed by a root daemon and must be protected
    # like the installed app. Source-checkout tests use a separate runtime
    # layout and are intentionally not subject to installed-tree ownership.
    if [[ -f "$SCRIPT_DIR/../config/taskqueue.conf" && -z "${TASKQUEUE_ALLOW_USER:-}" ]]; then
        if [[ "$(stat -c %u "$scheduler_dir")" -ne 0 ||
              $((8#$(stat -c %a "$scheduler_dir") & 8#022)) -ne 0 ]]; then
            echo "error: scheduler module and its parent must be root-owned and not group/world-writable" >&2
            return 1
        fi
        for path in "$caps_module" "$scheduler_dir/_task_ids.sh" "$priority_module" "$scheduler_core" "$scheduler_module"; do
            if [[ "$(stat -c %u "$path")" -ne 0 ||
                  $((8#$(stat -c %a "$path") & 8#022)) -ne 0 ]]; then
                echo "error: scheduler module and its parent must be root-owned and not group/world-writable" >&2
                return 1
            fi
        done
    fi

    source "$caps_module" || return 1
    valid_docker_cap "$DOCKER_MAX_TIME_HARD_CAP" || {
        echo "error: DOCKER_MAX_TIME_HARD_CAP must be positive" >&2
        return 1
    }
    valid_runtime_seconds "$MAX_TIME_HARD_CAP" || {
        echo "error: invalid MAX_TIME_HARD_CAP" >&2
        return 1
    }
    parse_user_runtime_caps "${MAX_TIME_HARD_CAP_BY_USER:-}" || {
        echo "error: invalid MAX_TIME_HARD_CAP_BY_USER" >&2
        return 1
    }
    unset SCHEDULER_CORE_API_VERSION
    # shellcheck source=schedulers/_core.sh
    source "$scheduler_core" || return 1
    if [[ "${SCHEDULER_CORE_API_VERSION:-}" != 1 ]] ||
       ! declare -F priority_load_grants >/dev/null ||
       ! declare -F scheduler_order_pending_tasks >/dev/null ||
       ! declare -F scheduler_schedule_tick >/dev/null ||
       ! declare -F scheduler_plan_start >/dev/null; then
        echo "error: scheduler core does not implement API version 1" >&2
        return 1
    fi

    unset -f scheduler_validate_config scheduler_begin_tick scheduler_consider_task scheduler_end_tick \
        scheduler_task_started 2>/dev/null || true
    unset SCHEDULER_MODULE_API_VERSION SCHEDULER_MODULE_NAME
    # shellcheck source=/dev/null
    source "$scheduler_module" || return 1
    if [[ "${SCHEDULER_MODULE_API_VERSION:-}" != 2 ]] ||
       [[ "${SCHEDULER_MODULE_NAME:-}" != "$SCHEDULER_MODE" ]] ||
       ! declare -F scheduler_consider_task >/dev/null; then
        echo "error: scheduler '$SCHEDULER_MODE' does not implement API version 2" >&2
        return 1
    fi
    if declare -F scheduler_validate_config >/dev/null && ! scheduler_validate_config; then
        return 1
    fi
}

load_scheduler || exit 1

# HCCS plane topology for this host, e.g. DEVICE_GROUPS="0,1;2,3". Empty keeps
# the historical ungrouped behaviour; a repository opts in per task through
# DEVICE_GROUP_AFFINITY in its task-submit.conf.
DEVICE_GROUPS="${DEVICE_GROUPS:-}"
DEVICE_GROUPS="${DEVICE_GROUPS//[[:space:]]/}"
if ! scheduler_device_groups_valid "$DEVICE_GROUPS"; then
    echo "error: DEVICE_GROUPS must be semicolon-separated groups of comma-separated card ids with no card in two groups, e.g. \"0,1;2,3\"" >&2
    exit 1
fi

# must run as root (或显式允许普通用户，用于本地测试)
if [ "$(id -u)" -ne 0 ] && [ -z "${TASKQUEUE_ALLOW_USER:-}" ]; then
    echo "error: must run as root (set TASKQUEUE_ALLOW_USER=1 to run as current user)" >&2
    exit 1
fi

# A separate process checks the candidate before the live shell execs it.
if [[ "${1:-}" == --check-live-reload ]]; then
    [[ "$STATE_DIR" == "$2" && "$LOGS_DIR" == "$3" ]] || {
        echo "in-place reload cannot move the active state or logs directory" >&2
        exit 1
    }
    exit 0
fi
live_reload=false
reload_nonce=""
inherited_workers=()
if [[ "${1:-}" == --live-reload-v3 ]]; then
    live_reload=true
    shift
    reload_nonce=${1:-}
    if [[ -n "$reload_nonce" ]]; then
        [[ "$reload_nonce" =~ ^[0-9a-f-]{36}$ ]] || exit 2
        shift
        inherited_workers=("$@")
    fi
    (umask 077; : >> "$RUNNING_DIR/.activation-lock.env" && : >> "$RUNNING_DIR/.dispatch-lock.env") || exit 1
    exec {dispatch_fd}<"$RUNNING_DIR/.dispatch-lock.env" || exit 1
fi

# Serialize the PID check and publication, including replacement of stale
# records. The directory inode survives restarts. Release the lock before
# forking any long-lived process so a supervisor cannot block recovery.
PID_FILE="$STATE_DIR/task-daemon.pid"
{
    flock -x -w 1 6 || { echo "error: cannot acquire daemon startup lock" >&2; exit 1; }
    if [[ -f "$PID_FILE" ]]; then
        old_pid=$(cat "$PID_FILE") || exit 1
        if [[ "$old_pid" =~ ^[1-9][0-9]*$ && "$old_pid" != "$$" ]] && kill -0 "$old_pid" 2>/dev/null; then
            echo "error: task-daemon already running (pid=$old_pid)" >&2
            exit 1
        fi
    fi
    if ! echo $$ > "$PID_FILE.tmp.$$" || ! mv -T -- "$PID_FILE.tmp.$$" "$PID_FILE"; then
        rm -f -- "$PID_FILE.tmp.$$"
        exit 1
    fi
} 6<"$RUNNING_DIR" || exit 1

mkdir -p "$FIFO_DIR"
chmod 1777 "$FIFO_DIR" 2>/dev/null

log_dropped=0
logger_retry=0
logger_pid=$PTO_INHERITED_LOGGER
unset PTO_INHERITED_LOGGER
if [[ -z "$reload_nonce" || ! "$logger_pid" =~ ^[0-9]+$ || ! -p /proc/self/fd/4 || ! -p /proc/self/fd/5 ]]; then
    start_logger
fi
log "task-daemon started (pid=$$)"
log "scheduler loaded: mode=$SCHEDULER_MODE api=$SCHEDULER_MODULE_API_VERSION priority_aging=$PRIORITY_AGING_SECONDS"
log "device groups: ${DEVICE_GROUPS:-<none>}"

RUNNING=true
dev_pid=""
dev_retry=0
stop_dev_service() {
    if [[ -n "$dev_pid" ]]; then
        kill -TERM "$dev_pid" 2>/dev/null || :
        dev_pid=""
    fi
}

cleanup() {
    RUNNING=false
    stop_dev_service
    if [[ -n "${preflight_pid:-}" ]]; then kill -TERM "$preflight_pid" 2>/dev/null; fi
    log "stopping, killing running jobs"
    # Kill setsid'd task process groups (read TASK_PID from running files)。
    # 只发 SIGTERM 不等：systemd 的 stop timeout 有限，宽限交给下次启动的 reconcile。
    # 除进程组外还按 marker 扫一遍，捞回自己 setsid 出去的后代（见 marked_pids）。
    for task_file in "$RUNNING_DIR"/{task_*,$QUEUE_SHORT_GLOB}; do
        [ -f "$task_file" ] || continue
        case "$task_file" in *.env) continue;; esac
        local tpid task_id
        task_id=$(basename "$task_file")
        tpid=$(task_session "$task_file")
        [ -n "$tpid" ] && kill -TERM -- -"$tpid" 2>/dev/null
        kill -TERM $(task_pids "$task_id" "$tpid") 2>/dev/null
    done
    # Also kill subshell PIDs
    for pid in "${JOB_PIDS[@]}"; do
        kill -TERM -- -"$pid" 2>/dev/null
    done
}
trap cleanup SIGTERM SIGINT
trap 'reload_runtime_config' SIGHUP
if (( startup_hup )); then reload_runtime_config; fi

# 启动时加载一次设备白名单到内存
load_runtime_devices

# Capture the running revision and startup identity once, before later installs
# can replace the release marker. Monitoring failure never stops queue work.
MONITOR_IDENTITY=$(python3 -I "$SCRIPT_DIR/monitor.py" identity "$$" 2>/dev/null) || MONITOR_IDENTITY=""
MONITOR_VERSION=$(cat "$SCRIPT_DIR/.pto-task-release" 2>/dev/null || true)
if [[ -z "$MONITOR_VERSION" ]]; then
    MONITOR_VERSION=$(git -C "$SCRIPT_DIR" rev-parse HEAD 2>/dev/null || true)
fi
MONITOR_VERSION=${MONITOR_VERSION:-unknown}
MONITOR_SEQ=0
MONITOR_LAST_SECONDS=-2
MONITOR_LAST_POLICY=""
MONITOR_PID=""
MONITOR_FAILED=0
DISPATCH_PAUSED=0

# A tmpfs heartbeat is independent of the snapshot's backing filesystem.
# The boot UUID changes on every daemon start, including in-place upgrades.
HEARTBEAT=""
if [[ "$MONITOR_IDENTITY" =~ \"boot_id\":[[:space:]]*\"([a-f0-9-]{36})\" ]]; then
    heartbeat_dir="/dev/shm/pto-task-${BASH_REMATCH[1]}"
    if mkdir -m 755 -- "$heartbeat_dir" 2>/dev/null; then
        HEARTBEAT="$heartbeat_dir/tick"
        (umask 022; : > "$HEARTBEAT") || HEARTBEAT=""
    fi
fi

drop_heartbeat() {
    if [[ -n "$HEARTBEAT" ]]; then
        rm -f -- "$HEARTBEAT"
        rmdir -- "${HEARTBEAT%/*}" 2>/dev/null || :
        HEARTBEAT=""
    fi
}

record_tick() {
    local uptime
    [[ -n "$HEARTBEAT" ]] || return 0
    IFS=' ' read -r uptime _ < /proc/uptime &&
        printf '%s %s\n' "$$" "$uptime" > "$HEARTBEAT" || drop_heartbeat
}

publish_monitor() {
    [[ -n "$MONITOR_IDENTITY" ]] || return 0
    if [[ -n "$MONITOR_PID" ]]; then
        # One outstanding publication, even during uninterruptible I/O.
        kill -0 "$MONITOR_PID" 2>/dev/null && return 0
        wait "$MONITOR_PID" || log "warning: monitor snapshot publication failed"
        MONITOR_PID=""
    fi
    local maintenance=0 reserved_task="" reserved_devices="" policy output monitor_pool
    [[ -f "$MAINT_FILE" ]] && maintenance=1
    if [[ "$maintenance" == 0 && "$DISPATCH_PAUSED" == 0 && "${POOL_AWARE_RESERVATION_ACTIVE:-0}" == 1 ]]; then
        reserved_task="$POOL_AWARE_RESERVATION_RESERVED_TASK"
        reserved_devices="$POOL_AWARE_RESERVATION_DEVICES"
    fi
    policy="$maintenance|$DISPATCH_PAUSED|$reserved_task|$reserved_devices|${RUNTIME_DEVICES:-}|$IN_USE_SET|$MONITOR_FAILED"
    if [[ "${SCRIPT_DIR##*/}" == app ]]; then
        output="$SCRIPT_DIR/../state/monitor.json"
    else
        output="$STATE_DIR/monitor.json"
    fi
    # Directory timestamps notice submit/cancel/reap; the periodic refresh also
    # catches task metadata updates. Do not fork a collector every 200ms tick.
    if (( SECONDS - MONITOR_LAST_SECONDS < 2 )) && [[ "$policy" == "$MONITOR_LAST_POLICY" &&
          ! "$PENDING_DIR" -nt "$output" && ! "$RUNNING_DIR" -nt "$output" ]]; then
        return 0
    fi
    MONITOR_SEQ=$((MONITOR_SEQ + 1))
    MONITOR_LAST_SECONDS=$SECONDS
    MONITOR_LAST_POLICY="$policy"
    # Export the daemon's actual global pool, including its legacy auto-detect
    # fallback. The monitor independently enumerates physical node IDs and can
    # flag a mismatch; it must not silently repair scheduler policy here.
    monitor_pool=$(scheduler_effective_pool "")
    TASKQUEUE_HEARTBEAT="$HEARTBEAT" TASKQUEUE_WAIT_ROWS="${SCHEDULER_WAIT_ROWS:-}" python3 -I "$SCRIPT_DIR/monitor.py" publish "$MONITOR_IDENTITY" \
        "$STATE_DIR" "$MONITOR_VERSION" "$MONITOR_SEQ" "$SCHEDULER_MODE" "$MAX_CONCURRENT" \
        "$monitor_pool" "$DEVICE_GROUPS" \
        "$reserved_task" "$reserved_devices" "$maintenance" "$MONITOR_FAILED" "$DISPATCH_PAUSED" \
        >/dev/null 2>&4 4>&- 5<&- &
    MONITOR_PID=$!
    return 0
}

# 回收上次遗留的 running 任务，释放被永久占用的设备
if [[ -z "$reload_nonce" ]]; then reconcile_running; fi

reap_jobs() {
    local new_pids=()
    for pid in "${JOB_PIDS[@]}"; do
        if kill -0 "$pid" 2>/dev/null; then
            new_pids+=("$pid")
        else
            wait "$pid" 2>/dev/null
        fi
    done
    JOB_PIDS=("${new_pids[@]}")
}

# 权威的并发计数：扫 running/，包含本 daemon 启动的任务和上一次 reconcile 留下的任务。
# 仅靠 ${#JOB_PIDS[@]} 会漏算 reconciled tasks，重启后短时间内可能超出 MAX_CONCURRENT。
count_running_tasks() {
    local n=0 rf
    for rf in "$RUNNING_DIR"/{task_*,$QUEUE_SHORT_GLOB}; do
        case "$rf" in *.env) continue;; esac
        [ -f "$rf" ] && n=$((n+1))
    done
    echo "$n"
}

JOB_PIDS=("${inherited_workers[@]}")  # Supervisors still have the same parent after exec.
declare -A REAP_SEEN   # task_id -> 连续观察到 leader 已死的轮数

# 周期回收：扫描 running/，没人收尾的任务（监管它的 run_task 已消失，例如 daemon
# 曾被 systemd cgroup 整组杀过）→ 扫会话 + 收尾，释放调度槽和 NPU。
#
# 判据是"监管进程死活"，不是"leader 死活"。leader 正常退出后，run_task 还要在
# sweep_task 里清扫脱离出去的后代，有残留时最长卡 KILL_GRACE 秒（另加一次全 /proc
# 扫描），期间 running 文件仍在。只看 leader 的话，这段收尾窗口会被当成孤儿：任务
# 被写「任务被中断」、running 文件被提前删除——卡在残留进程还没清完时就被判为空闲，
# 随后 run_task 再用 exit=0 覆盖 done 记录，留下"PASS 却标记中断"的矛盾现场。
reap_orphans() {
    local rf task_id tpid owner
    for rf in "$RUNNING_DIR"/{task_*,$QUEUE_SHORT_GLOB}; do
        [ -f "$rf" ] || continue
        case "$rf" in *.env) continue;; esac
        task_id=$(basename "$rf")
        owner=$(read_field RUN_TASK_PID "$rf")
        if owner_alive "$owner" "$rf"; then
            unset 'REAP_SEEN[$task_id]'            # 有人在管，收尾中或运行中
            continue
        fi
        # owner 为空 = 旧 daemon 写下的 running 文件，退回只看 leader 的旧判据。
        tpid=$(task_session "$rf")
        if leader_alive "$tpid"; then
            # The supervisor owns the timeout pipe for every launch mode.
            if [[ -n "$owner" && ! -f "$KILL_DIR/$task_id" ]]; then
                request_task_cancel "$task_id" supervisor_lost
            fi
            unset 'REAP_SEEN[$task_id]'
            continue
        fi
        REAP_SEEN[$task_id]=$(( ${REAP_SEEN[$task_id]:-0} + 1 ))
        # 宽限若干轮，避开 mv 进 running/ 与 run_task 写下 RUN_TASK_PID 之间的空档。
        [ "${REAP_SEEN[$task_id]}" -lt 5 ] && continue
        log "reap: $task_id leader ${tpid:-none} dead with no owner, sweeping + finalizing"
        sweep_task "$task_id" "${tpid:-0}" reap
        finalize_interrupted "$task_id" 137
        unset 'REAP_SEEN[$task_id]'
    done
    # 清除已消失任务的计数标记
    local k
    for k in "${!REAP_SEEN[@]}"; do
        [ -f "$RUNNING_DIR/$k" ] || unset 'REAP_SEEN[$k]'
    done
}

# 兜底：清理没有状态文件的孤儿 .env 环境快照。
# reap_orphans 按 TASK_PID 判活，但 .env 里没有 pid，它一律跳过 *.env；而
# finalize_interrupted 开头是 [ -f "$rf" ] || return 0，状态文件先没了它就撒手不管。
# 于是任何"删状态文件却漏删 .env"的路径都会在 running/ 里留下永久垃圾。
# 判据安全性：入队时状态文件先 mv 落地、.env 后 mv（见调度循环），故"有 .env 无状态
# 文件"不是合法中间态；仍留 60s 宽限以避开任何未预见的竞态。
reap_orphan_envs() {
    local ef task_id mt now=""
    for ef in "$RUNNING_DIR"/{task_*,$QUEUE_SHORT_GLOB}.env; do
        [ -f "$ef" ] || continue
        task_id=$(basename "$ef" .env)
        [ -f "$RUNNING_DIR/$task_id" ] && continue    # 状态文件在 → 任务正常，勿动
        [ -z "$now" ] && now=$(date +%s)              # 仅在有候选时才 fork
        mt=$(stat -c %Y "$ef" 2>/dev/null) || continue
        [ $(( now - mt )) -lt 60 ] && continue
        rm -f "$ef"
        log "reap: removed orphan env snapshot ${task_id}.env"
    done
}

# Run even in maintenance and when all slots are occupied: abandoned pending
# tasks must not wait for a scheduler opportunity to be canceled.
process_client_losses() {
    local file task_id
    for file in "$PENDING_DIR"/{task_*,$QUEUE_SHORT_GLOB} "$RUNNING_DIR"/{task_*,$QUEUE_SHORT_GLOB}; do
        [[ -f "$file" && ! -L "$file" && "$file" != *.env ]] || continue
        task_id=${file##*/}
        task_cancelled "$file" "$task_id" || true
    done
}

process_kills() {
    local now
    now=$(date +%s)
    for kill_file in "$KILL_DIR"/{task_*,$QUEUE_SHORT_GLOB}; do
        [ -f "$kill_file" ] || continue
        local task_id
        task_id=${kill_file##*/}
        if [[ ! "$task_id" =~ ^${QUEUE_TASK_ID_PATTERN}$ ]]; then
            rm -f -- "$kill_file"
            continue
        fi

        # Dispatch and this handler run serially in the daemon. If dispatch
        # won the race, the running-task path below retains the marker.
        if [[ -f "$PENDING_DIR/$task_id" ]]; then
            if [[ $(read_field CANCEL_REASON "$kill_file") == client_lost ]]; then
                # Claim under the same lock as dispatch, without launching work.
                scheduler_claim_pending "$PENDING_DIR/$task_id" "$task_id" "" cancel || continue
                parse_task_file "$RUNNING_DIR/$task_id"
                write_reject "$task_id" '[taskqueue] 排队任务已取消' 143 || continue
            else
                # Keep both the task and the request visible until cleanup succeeds.
                rm -f -- "$PENDING_DIR/$task_id.env" && rm -f -- "$PENDING_DIR/$task_id" || continue
            fi
            rm -f -- "$kill_file"
            log "kill: cancelled pending $task_id"
            continue
        fi

        if [ ! -f "$RUNNING_DIR/$task_id" ]; then
            rm -f "$kill_file"
            log "kill: $task_id not in running/ (stale marker removed)"
            continue
        fi

        local task_pid
        task_pid=$(task_session "$RUNNING_DIR/$task_id")

        if [ -z "$task_pid" ]; then
            log "kill: $task_id has no TASK_PID yet, will retry"
            continue
        fi

        # Keep the reason until run_task finishes sweeping descendants and
        # writes done. Removing it when the leader exits loses that reason.
        if ! leader_alive "$task_pid"; then
            continue
        fi

        # 保留 kill 标记直到进程真正退出，按标记 mtime（即请求时间）计算时长：
        # 宽限期内每轮重发 SIGTERM，超过 KILL_GRACE 升级到 SIGKILL，杜绝忽略 SIGTERM 的任务杀不掉。
        local req_time age
        req_time=$(stat -c %Y "$kill_file" 2>/dev/null || echo "$now")
        age=$((now - req_time))
        # 按 session ∪ marker 杀，而非只打 leader 的进程组。
        # 这里原先只按 session 杀，注释还写着"覆盖重 setsid 的后代"—— 并没有：后代
        # 一旦自己 setsid，SID 就不再是 TASK_PID，session_pids 根本看不见它。marker
        # 才真正覆盖这种逃逸（见 marked_pids）。
        local victims
        victims=$(task_pids "$task_id" "$task_pid")
        if [ "$age" -lt "$KILL_GRACE" ]; then
            log "kill: SIGTERM $task_id (pids=$victims age=${age}s)"
            kill -TERM $victims 2>/dev/null
        else
            log "kill: SIGKILL $task_id (pids=$victims age=${age}s, grace expired)"
            kill -KILL $victims 2>/dev/null
        fi
    done
}

# Only the installer holds the request inode exclusively. Open it read-only:
# a cancelled request must never be recreated by the liveness probe.
reload_owner_alive() {
    local rc=0
    flock -xn -E 75 6 6<"$1" 2>/dev/null || rc=$?
    [[ $rc == 75 ]]
}

reload_between_ticks() {
    local request nonce
    if [[ -z "$preflight_pid" ]]; then
        for request in "$RUNNING_DIR"/.reload-"$$"-*.pending.env; do
            [[ -f "$request" ]] || continue
            nonce=${request##*/.reload-$$-}
            nonce=${nonce%.pending.env}
            if [[ ! "$nonce" =~ ^[0-9a-f-]{36}$ ]] || ! reload_owner_alive "$request"; then
                rm -f -- "$request"
                continue
            fi
            preflight_request=$request
            timeout -k 2s 50s /bin/bash -c '
                /bin/bash -n "$1" && exec /bin/bash "$1" --check-live-reload "$2" "$3"
            ' _ "$DAEMON_SCRIPT" "$STATE_DIR" "$LOGS_DIR" >&4 2>&1 &
            preflight_pid=$!
            break
        done
        return
    fi
    request=$preflight_request
    if [[ ! -f "$request" ]] || ! reload_owner_alive "$request"; then
        kill -TERM "$preflight_pid" 2>/dev/null
        rm -f -- "$request"
    fi
    kill -0 "$preflight_pid" 2>/dev/null && return
    local rc=0
    wait "$preflight_pid" || rc=$?
    preflight_pid=""
    [[ -f "$request" ]] || return
    if (( rc )); then
        log "candidate failed preflight; continuing with the loaded scheduler"
        mv -T -- "$request" "${request%.pending.env}.rejected.env" 2>/dev/null
        return
    fi

    # The installer releases this lock only after publishing its lease.
    # Recheck that lease under the lock before committing. Keep fd 7 across
    # exec so another installer cannot replace files during startup.
    exec 7<"$RUNNING_DIR/.activation-lock.env" || return
    local claimed=${request%.pending.env}.claimed.env
    if "$RUNNING" && flock -xn 7 && mv -T -- "$request" "$claimed" && reload_owner_alive "$claimed"; then
        nonce=${request##*/.reload-$$-}
        nonce=${nonce%.pending.env}
        log "activating installed scheduler in place (pid=$$)"
        stop_dev_service
        exec {dispatch_fd}<&-
        drop_heartbeat
        export PTO_INHERITED_LOGGER="$logger_pid"
        exec /bin/bash "$DAEMON_SCRIPT" --live-reload-v3 "$nonce" "${JOB_PIDS[@]}"
    fi
    exec 7<&-
}

preflight_pid=""
if [[ -n "$reload_nonce" ]]; then
    # Readiness is observable even when the filesystem cannot write an ACK.
    rm -f -- "$RUNNING_DIR/.reload-$$-$reload_nonce.claimed.env"
    exec 7<&-
fi
while $RUNNING; do
    record_tick
    # CPU-only development shells never enter running/ or consume a task slot.
    if [[ -n "${DOCKER_IMAGES:-}" && -n "${DOCKER_WORKSPACE_ROOT:-}" ]] && (( SECONDS >= dev_retry )); then
        dev_retry=$((SECONDS + 3))
        if [[ -z "$dev_pid" ]] || ! kill -0 "$dev_pid" 2>/dev/null; then
            /usr/bin/python3 -I -B -S "$SCRIPT_DIR/task_dev.py" serve "$STATE_DIR" "$$" \
                "$DOCKER_IMAGES" "$DOCKER_WORKSPACE_ROOT" </dev/null 4>&- 5<&- &
            dev_pid=$!
        fi
    fi
    if (( SECONDS >= logger_retry )); then
        logger_retry=$((SECONDS + 5))
        if ! kill -0 "$logger_pid" 2>/dev/null; then
            start_logger
            log "diagnostic writer restarted"
        fi
    fi
    if (( log_dropped )); then log; fi
    if [[ "$live_reload" == true ]]; then reload_between_ticks; fi
    reap_jobs
    process_client_losses
    process_kills
    reap_orphans
    reap_orphan_envs

    # 权威并发数：扫 running/，正确包含 reconciled tasks
    CURRENT_JOBS=$(count_running_tasks)

    # 刷新本轮的"设备占用快照"，调度 for-loop 内 O(1) 查询
    update_in_use_set

    # 维护模式：跳过调度，但继续处理 kill 和 reap
    DISPATCH_PAUSED=0
    SCHEDULER_WAIT_ROWS=""
    MONITOR_FAILED=0
    "$RUNNING" || break
    if [ -f "$MAINT_FILE" ]; then
        stage_tick paused || log "staging: maintenance tick failed"
        publish_monitor
        sleep "$POLL_INTERVAL"
        continue
    fi

    if [[ "$live_reload" == false ]] || flock -sn "$dispatch_fd"; then
        stage_tick || log "staging: tick failed"
        scheduler_schedule_tick || MONITOR_FAILED=1
        if [[ "$live_reload" == true ]]; then flock -u "$dispatch_fd"; fi
    else
        stage_tick paused || log "staging: paused tick failed"
        DISPATCH_PAUSED=1
    fi
    publish_monitor

    sleep "$POLL_INTERVAL"
done
drop_heartbeat

# 等待子进程退出（最多 5s，之后 SIGKILL）
for pid in "${JOB_PIDS[@]}"; do
    if kill -0 "$pid" 2>/dev/null; then
        for i in {1..5}; do
            kill -0 "$pid" 2>/dev/null || break
            sleep 1
        done
        kill -9 -- -"$pid" 2>/dev/null
    fi
done
# Also SIGKILL setsid'd tasks that survived
for task_file in "$RUNNING_DIR"/{task_*,$QUEUE_SHORT_GLOB}; do
    [ -f "$task_file" ] || continue
    case "$task_file" in *.env) continue;; esac
    tpid=$(task_session "$task_file")
    leader_alive "$tpid" && kill -9 -- -"$tpid" 2>/dev/null
done

log "task-daemon stopped"
rm -f -- "$PID_FILE"
