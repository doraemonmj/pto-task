#!/usr/bin/env bash
# One-command first install/update, activation, and verification.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/scripts/live-reload.sh"
TOOLS_ROOT="/home/pypto-tools"
BIN_DIR="/usr/local/bin"

# setup.sh owns option validation; this pass only locates the installed config
# needed for a safe restart check.
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
    case "${args[$i]}" in
        --help|-h) exec bash "$SCRIPT_DIR/setup.sh" "$@" ;;
    esac
    [[ $((i + 1)) -lt ${#args[@]} ]] || continue
    case "${args[$i]}" in
        --tools-root) TOOLS_ROOT="${args[$((i + 1))]}" ;;
        --bin-dir) BIN_DIR="${args[$((i + 1))]}" ;;
    esac
done
CONFIG_FILE="${TOOLS_ROOT%/}/pto-task/config/taskqueue.conf"
maintenance_file=""
deployment_set_maintenance=false
upgrade_guard_active=false
reservation_fd=""
live_pid=""

cleanup() {
    if [[ "$deployment_set_maintenance" == true && -n "$maintenance_file" ]]; then
        rm -f "$maintenance_file"
    fi
}
trap cleanup EXIT

start_upgrade_guard() {
    local reservation_lock
    state_dir="$1"
    reservation_lock="$state_dir/locks/update-reservation.lock"
    if [[ -L "$reservation_lock" || ! -f "$reservation_lock" ||
          "$(stat -c %h "$reservation_lock" 2>/dev/null || true)" != 1 ]]; then
        echo "error: unsafe or missing update reservation lock: $reservation_lock" >&2
        exit 1
    fi
    exec {reservation_fd}>>"$reservation_lock"
    if live_pid=$(live_scheduler_pid); then
        # Compatible upgrades coexist with submitting clients. The second
        # lock serializes installers and waits for any in-flight dispatch.
        flock -s -w 60 "$reservation_fd" || {
            echo "error: failed to acquire shared update lock: $reservation_lock" >&2
            exit 1
        }
        exec {dispatch_fd}<"$state_dir/running/.dispatch-lock.env"
        flock -x -w 60 "$dispatch_fd" || {
            echo "error: failed to acquire dispatch lock: $state_dir/running/.dispatch-lock.env" >&2
            exit 1
        }
        lock_scheduler_install "$state_dir/running" || {
            echo "error: failed to prepare scheduler reload in $state_dir/running" >&2
            exit 1
        }
        upgrade_guard_active=true
        return
    fi
    if ! flock -x -w 60 "$reservation_fd"; then
        echo "error: failed to acquire exclusive update lock, check active submissions and deployments: $reservation_lock" >&2
        exit 1
    fi
    # No new submissions can arrive. Inspect pending FIRST: a legacy daemon
    # already inside a tick can still rename a pending task into running.
    local queued
    queued=$(find "$state_dir/pending" "$state_dir/running" -maxdepth 1 -type f ! -name '*.env' -print -quit) || exit 1
    if [[ -n "$queued" ]]; then
        echo 'Legacy scheduler is busy. Retry deployment after pending and running tasks finish.' >&2
        exit 3
    fi
    maintenance_file="$state_dir/maintenance"
    if [[ ! -e "$maintenance_file" ]]; then
        printf '%s\n' 'deploying pto-task update' > "$maintenance_file"
        deployment_set_maintenance=true
    fi
    upgrade_guard_active=true
}

if [[ "$(id -u)" -ne 0 ]]; then
    echo "error: deployment requires root; run: sudo bash deploy.sh" >&2
    exit 1
fi

# Remember whether this is an upgrade before setup installs the compatibility
# alias and reloads systemd.
daemon_was_active=false
if systemctl is-active --quiet pto-task.service || systemctl is-active --quiet taskqueue.service; then
    daemon_was_active=true
fi

# Pause dispatch before replacing files. Legacy daemons also require blocking
# submissions. Installations without a config take their guard after migration.
if [[ "$daemon_was_active" == true && -f "$CONFIG_FILE" ]]; then
    state_dir="$(bash -c 'source "$1"; printf "%s" "${STATE_DIR:-${BASE_DIR:-}}"' _ "$CONFIG_FILE")"
    [[ -n "$state_dir" ]] || state_dir="${TOOLS_ROOT%/}/pto-task/state"
    start_upgrade_guard "$state_dir"
fi

# setup.sh initializes only a missing config and preserves an existing one.
bash "$SCRIPT_DIR/setup.sh" "$@"

if [[ ! -f "$CONFIG_FILE" ]]; then
    echo "error: configuration was not initialized: $CONFIG_FILE" >&2
    exit 1
fi

systemctl enable pto-task.service

if [[ "$daemon_was_active" == true && "$upgrade_guard_active" == false ]]; then
    state_dir="$(bash -c 'source "$1"; printf "%s" "${STATE_DIR:-${BASE_DIR:-}}"' _ "$CONFIG_FILE")"
    [[ -n "$state_dir" ]] || state_dir="${TOOLS_ROOT%/}/pto-task/state"
    start_upgrade_guard "$state_dir"
fi

if [[ -n "$live_pid" ]]; then
    reload_installed_scheduler "$state_dir/running" "$live_pid" || {
        echo "error: scheduler reload failed, check journalctl -u pto-task.service and $state_dir/running" >&2
        exit 1
    }
elif [[ "$daemon_was_active" == true ]]; then
    echo 'Restarting pto-task.service to activate the updated daemon...'
    # On the first migration the active process may still belong to the old
    # canonical taskqueue.service unit loaded before its alias was installed.
    # Stopping the compatibility name is also safe on later deployments, when
    # it resolves to pto-task.service.
    if systemctl is-active --quiet taskqueue.service; then
        systemctl stop taskqueue.service
    fi
    systemctl restart pto-task.service
    cleanup
    deployment_set_maintenance=false
    exec {reservation_fd}>&-
    reservation_fd=""
    upgrade_guard_active=false
else
    echo 'Starting pto-task.service...'
    systemctl start pto-task.service
fi

echo 'Verifying deployment...'
if ! systemctl is-active --quiet pto-task.service; then
    systemctl status pto-task.service --no-pager || true
    echo 'error: pto-task.service did not become active' >&2
    exit 1
fi
systemctl status pto-task.service --no-pager
"${BIN_DIR%/}/task-submit" --list
rm -f "${TOOLS_ROOT%/}/pto-task/app/.pto-task-restart-required" \
    "${TOOLS_ROOT%/}/pto-task/app/.pto-task-activation-retry"

echo 'Deployment complete. taskqueue.service remains available as a compatibility alias.'
