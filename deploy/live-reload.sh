# Only the argv of the running service establishes protocol compatibility.
live_scheduler_pid() {
    local pid
    pid=$(systemctl show pto-task.service -p MainPID --value) || return 1
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] && grep -zFxq -- --live-reload-v3 "/proc/$pid/cmdline" || return 1
    printf '%s\n' "$pid"
}

# Lock order: dispatch lock, then activation lock. The latter protects
# candidate files, including a committed exec whose installer has since died.
lock_scheduler_install() {
    exec {activation_fd}<"$1/.activation-lock.env" && flock -x -w 60 "$activation_fd" || return 1
    # Any request left by a previous installer is now unowned. Both locks
    # exclude a live publisher and an already committed startup.
    rm -f -- "$1"/.reload-*.{lease,pending,claimed,rejected}.env
}

wait_for_scheduler_reload() {
    local pid=$1 request=$2 nonce=$3 deadline=$((SECONDS + $4))
    while kill -0 "$pid" 2>/dev/null; do
        # exec changes argv before startup finishes. Only the new daemon can
        # release its activation lock, after initialization and HUP setup.
        if flock -sn "${request%/*}/.activation-lock.env" grep -zFxq -- "$nonce" "/proc/$pid/cmdline"; then
            return 0
        fi
        if [[ -e "$request.rejected.env" ]]; then
            echo 'Scheduler rejected the candidate; inspect the taskqueue log.' >&2
            return 1
        fi
        if (( SECONDS >= deadline )); then
            if rm -- "$request.pending.env" 2>/dev/null; then
                echo 'Scheduler reload timed out and was cancelled before activation.' >&2
                return 1
            fi
            # A committed startup retains the activation lock independently of
            # the installer; a later installer must acquire it before writing.
            if (( SECONDS >= deadline + 60 )); then
                echo 'Scheduler has not confirmed startup; activation remains pending.' >&2
                return 1
            fi
        fi
        sleep 0.1 {lease_fd}<&-
    done
    echo 'Scheduler exited before it confirmed activation.' >&2
    return 1
}

reload_installed_scheduler() {
    local running=$1 pid=$2 nonce request lease_fd rc=0
    read -r nonce < /proc/sys/kernel/random/uuid || return 1
    request="$running/.reload-$pid-$nonce"
    # Publish only after the installer itself holds the lease. A crashed
    # installer releases it in the kernel, even when no EXIT trap could run.
    (umask 077; : > "$request.lease.env") || return 1
    exec {lease_fd}<"$request.lease.env" || return 1
    if flock -x "$lease_fd" && mv -T -- "$request.lease.env" "$request.pending.env" &&
       flock -u "$activation_fd"; then
        wait_for_scheduler_reload "$pid" "$request" "$nonce" "${3:-60}" || rc=$?
    else
        rc=1
    fi
    exec {lease_fd}<&-
    rm -f -- "$request".{lease,pending,claimed,rejected}.env
    return "$rc"
}
