#!/usr/bin/env bash
# Exercise the real root installer without exposing host units or hardware.
set -euo pipefail
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
bwrap="$(command -v bwrap || true)"
if [[ -z "$bwrap" ]] ||
   ! "$bwrap" --unshare-all --uid 0 --gid 0 --ro-bind / / /bin/true 2>/dev/null; then
    echo 'requires bubblewrap and user namespaces'
    exit 77
fi

env -i "$bwrap" --unshare-all --uid 0 --gid 0 --setenv PATH /tmp/bin:/usr/bin:/bin \
    --ro-bind /usr /usr --ro-bind /bin /bin --ro-bind-try /lib /lib --ro-bind-try /lib64 /lib64 \
    --proc /proc --dev /dev --tmpfs /tmp --tmpfs /etc \
    --ro-bind /etc/passwd /etc/passwd --ro-bind /etc/group /etc/group \
    --ro-bind "$REPO_DIR" /repo --chdir /repo bash -euo pipefail <<'SANDBOX'
mkdir /tmp/bin
ln -s /bin/false /tmp/bin/npu-smi
cat > /tmp/bin/systemctl <<'STUB'
#!/bin/bash
echo "$*" >> /tmp/actions
case "$1" in
    is-active|is-enabled) exit 1 ;;
esac
STUB
chmod +x /tmp/bin/systemctl

units=/etc/systemd/system
app=/tmp/tools/pto-task/app
mkdir -p "$units/multi-user.target.wants"
ln -s "$app/pto-task.service" "$units/multi-user.target.wants/pto-task.service"
bash setup.sh --non-interactive --tools-root /tmp/tools --bin-dir /tmp/bin --sbin-dir /tmp/sbin
for unit in pto-task.service pto-task-clean.{service,timer}; do
    [[ -f "$units/$unit" && ! -L "$units/$unit" ]]
    cmp "$app/$unit" "$units/$unit"
done
grep -Fxq "RequiresMountsFor=$app" "$units/pto-task.service"
for link in taskqueue.service multi-user.target.wants/pto-task.service; do
    [[ "$(readlink "$units/$link")" == "$units/pto-task.service" ]]
done
grep -Fxq daemon-reload /tmp/actions
[[ -f "$app/.pto-task-release" ]]
SANDBOX
