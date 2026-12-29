#!/usr/bin/env bash
# Exercise real Git fetches and updater state without root or a network.
set -euo pipefail
if (( EUID != 0 )); then
    if ! unshare --user --map-root-user true 2>/dev/null; then
        echo 'branch polling test skipped (user namespaces unavailable)'
        exit 0
    fi
    exec unshare --user --map-root-user bash "$0"
fi

repo=$(cd "$(dirname "$0")/.." && pwd)
root=$(mktemp -d)
trap 'rm -rf -- "$root"' EXIT
umask 022
mkdir "$root"/{bin,tmp,remote,update}
cd "$root"
cp "$repo"/modules/repo_auto_update/{manifest.py,updater.sh} bin/
export PATH="$root/bin:$PATH" HOME="$root" GIT_CONFIG_NOSYSTEM=1 GIT_ALLOW_PROTOCOL=file
export GIT_CONFIG_GLOBAL="$root/.gitconfig"
url=https://example.invalid/queue.git
git config --file "$GIT_CONFIG_GLOBAL" "url.file://$root/remote.insteadOf" "$url"
git config --file "$GIT_CONFIG_GLOBAL" user.name Test
git config --file "$GIT_CONFIG_GLOBAL" user.email test@example.invalid
git -C remote init -q -b main
cat > remote/rollout.json <<'JSON'
{"schema":1,"enabled":false,"target":"","track_branch":true,
 "activation":"automatic","sequence":2,"allow_rollback":false}
JSON

# The namespace has a single uid. Both adapters only inspect fixture files.
cat > bin/runuser <<'SH'
#!/usr/bin/env bash
set -eu
[[ "$1 $2 $3" == "-u daemon --" ]]
shift 3
exec "$@"
SH
cat > bin/adapter <<'SH'
#!/usr/bin/env bash
set -eu
[[ $(git -C "$1" rev-parse HEAD) == "$2" ]]
if [[ "$REPO_AUTO_UPDATE_ADAPTER_MODE" == apply ]]; then
    [[ "$REPO_AUTO_UPDATE_ALLOW_ROLLBACK" == "${EXPECT_ROLLBACK:-false}" ]]
fi
printf '%s %s\n' "$REPO_AUTO_UPDATE_ADAPTER_MODE" "$2" >> "$REPO_AUTO_UPDATE_STATE_DIR/calls"
if [[ "$REPO_AUTO_UPDATE_ADAPTER_MODE" == apply && -e "$REPO_AUTO_UPDATE_STATE_DIR/busy" ]]; then
    exit 75
fi
SH
chmod 755 bin/{runuser,adapter}
cat > config <<CONF
REPO_AUTO_UPDATE_NAME=test
REPO_AUTO_UPDATE_REPOSITORY=$url
REPO_AUTO_UPDATE_BRANCH=main
REPO_AUTO_UPDATE_MANIFEST=rollout.json
REPO_AUTO_UPDATE_STATE_DIR=$root/update
REPO_AUTO_UPDATE_TMP_DIR=$root/tmp
REPO_AUTO_UPDATE_TEST_USER=daemon
REPO_AUTO_UPDATE_FETCH_USER=root
REPO_AUTO_UPDATE_FETCH_ALL_PROXY=
REPO_AUTO_UPDATE_VERIFY=$root/bin/adapter
REPO_AUTO_UPDATE_APPLY=$root/bin/adapter
REPO_AUTO_UPDATE_LOCK_FILE=$root/lock
CONF

poll() { bash bin/updater.sh "$root/config"; }
commit() {
    git -C remote add rollout.json
    git -C remote commit -qm "$1" --allow-empty
    git -C remote rev-parse HEAD
}
commit paused-at-install >/dev/null
poll
[[ ! -e update/calls && ! -e update/installed-revision && ! -e update/installed-sequence ]]
sed -i 's/"enabled":false/"enabled":true/' remote/rollout.json
first=$(commit enable)
poll
[[ $(<update/calls) == "$(printf 'verify %s\napply %s' "$first" "$first")" ]]
[[ $(<update/installed-revision) == "$first" ]]
: > update/calls
poll
[[ ! -s update/calls ]]

# No sequence bump between ordinary commits, even after a deferred attempt.
second=$(commit next)
touch update/busy
poll
[[ $(<update/installed-revision) == "$first" ]]
rm update/busy
third=$(commit newer)
poll
[[ $(<update/installed-revision) == "$third" ]]
: > update/calls
git -C remote reset -q --hard "$second"
if poll >result 2>&1; then exit 1; fi
grep -Fq 'does not advance' result
[[ ! -s update/calls && $(<update/installed-revision) == "$third" ]]

# Pinned rollouts still need a new sequence and explicit rollback permission.
git -C remote reset -q --hard "$third"
sequence=$(<update/installed-sequence)
pin() {
    printf '{"schema":1,"enabled":true,"target":"%s","activation":"automatic","sequence":%s,"allow_rollback":%s}\n' \
        "$first" "$1" "$2" > remote/rollout.json
    commit pin >/dev/null
}
pin "$sequence" true
if poll >result 2>&1; then exit 1; fi
grep -Fq 'reused' result
pin "$((sequence + 1))" false
if poll >result 2>&1; then exit 1; fi
grep -Fq 'explicit rollback' result
[[ ! -s update/calls ]]
pin "$((sequence + 1))" true
EXPECT_ROLLBACK=true poll
[[ $(<update/installed-revision) == "$first" ]]

# Pausing still takes precedence, even on a branch with new commits.
: > update/calls
cat > remote/rollout.json <<'JSON'
{"schema":1,"enabled":false,"target":"","track_branch":true,
 "activation":"automatic","sequence":4,"allow_rollback":false}
JSON
commit paused >/dev/null
poll
[[ ! -s update/calls && $(<update/installed-revision) == "$first" ]]
echo 'branch polling tests passed'
