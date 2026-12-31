# Shared by the client, scheduler and staged child allocator. Keep the ID
# grammar in sync with task_ids.py. Locale-dependent ranges such as [a-f]
# also accept accented letters in some locales. Use literal ASCII sets.
QUEUE_TASK_ID_PATTERN='(task_[0123456789]{8}_[0123456789]{6}_[0123456789]+|[0123456789]{4}[0123456789abcdef]{8})'
QUEUE_SHORT_GLOB='[0123456789][0123456789][0123456789][0123456789]'
QUEUE_SHORT_GLOB+='[0123456789abcdef][0123456789abcdef][0123456789abcdef][0123456789abcdef]'
QUEUE_SHORT_GLOB+='[0123456789abcdef][0123456789abcdef][0123456789abcdef][0123456789abcdef]'

queue_new_id() {
    # The PID may be reused or exceed 16 bits. The exclusive claim below
    # decides uniqueness. Bash RANDOM supplies 15 bits per draw.
    printf -v candidate '%(%m%d)T%04x%04x' -1 "$((BASHPID & 65535))" "$((RANDOM << 1 | RANDOM & 1))"
}

queue_reserve_id() {
    local state=$1 logs=$2 candidate marker path i
    local pending="$1/pending"
    # Always called in command substitution or as a script, so these options
    # stay local to allocation. Reuse the client's temporary metadata file.
    umask 077
    set -o noclobber
    for ((i=0; i<4; i++)); do
        queue_new_id || return 1
        marker="$pending/.$candidate.task.tmp"
        # noclobber creates a missing file exclusively. No queue-wide lock.
        [[ ! -e "$marker" && ! -L "$marker" ]] || continue
        if ! : 2>/dev/null > "$marker"; then
            [[ -e "$marker" || -L "$marker" ]] && continue
            if declare -F queue_write_error >/dev/null; then
                queue_write_error "无法写入任务文件，任务未提交" "$marker"
            else
                echo "无法写入任务文件 $marker" >&2
            fi
            return 1
        fi
        # Follow the publication order so a concurrent rename cannot hide an
        # existing ID. Probe exact paths only, including archived logs.
        for path in "$pending/.$candidate.env.tmp" \
            "$pending/stage_$candidate"{,.env} \
            "$state/staging/"{active,history,children,jobs}"/$candidate" \
            "$state/"{pending,running}"/$candidate"{,.env} \
            "$state/running/.docker-$candidate.env" \
            "$state/done/$candidate"{,.env} "$state/kill/"{,stage_,cancel_}"$candidate" \
            "$state/fifo/$candidate" "$state/usage/tasks/$candidate.json" \
            "$logs/$candidate."{log,sh} "$state/archive/${candidate:0:4}/$candidate"{,.log,.parent,.child}; do
            if [[ -e "$path" || -L "$path" ]]; then
                rm -f -- "$marker" || return 1
                continue 2
            fi
        done
        printf '%s\n' "$candidate"
        return 0
    done
    echo "无法在 $pending 中分配唯一任务 ID" >&2
    return 1
}

# Staged children use the same reservation until their reverse link exists.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    queue_reserve_id "$@"
fi
