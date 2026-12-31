# Install and update

**Merge first. Deploy only from `pypto-tools/npu-taskqueue:main`.** Test locally
and merge through a PR. A merge alone does not request a deployment. When a
rollout is requested, prepare one clean checkout from the canonical repository
and record the full revision for the entire batch.

Before opening the queue to users, check [shared host permissions](administration.md#shared-host-permissions).
Neither installer revokes existing device or Docker access.

```bash
set -eu
git clone --single-branch --branch main https://github.com/pypto-tools/npu-taskqueue.git queue-release
cd queue-release
revision=$(git rev-parse refs/remotes/origin/main)
git switch --detach "$revision"
test -z "$(git status --porcelain)"
echo "$revision"
```

Use that same revision for every host, including offline installs. For offline
transfer, create a Git bundle from the freshly cloned `refs/heads/main`, clone
the bundle on each host and verify `git rev-parse HEAD` and a clean tree before
installation. Never ship a PR head, fork build or locally patched tree. For a
rollback, select a previously verified mainline revision. When introducing
short IDs, upgrade resource guards and other ID consumers first.

After activation, compare `task-submit --version` and `producer.version` from
a fresh `task-submit --monitor --json` snapshot with the recorded revision.
Resolve any mismatch before proceeding to the next host.

```bash
# Install, activate and verify the service on first install or manual update.
sudo bash deploy.sh

# Install code/configuration links without starting or restarting the daemon.
sudo bash setup.sh
```

`deploy.sh` replaces the former manual `daemon-reload`, config initialization,
service start, status, and `task-submit --list` sequence. It enables the daemon
at boot and keeps `taskqueue.service` as an alias of `pto-task.service`. A live-capable
daemon loads the installed scheduler between dispatch cycles, keeping the same
PID. Submissions stay open, pending tasks keep their age and order, and running
tasks keep their processes and device locks. For the first migration from a
legacy daemon, rerun the command once both pending and running queues are empty. A direct
`systemctl restart pto-task` still terminates running jobs.

The installer creates the initial configuration. You can pass common host
settings on the command line.

```bash
sudo bash deploy.sh --max-concurrent 8 --available-devices 0,1,2,3 \
  --ptoas-base /usr/local/ptoas --task-execution-mode HwHiAiUser
```

On a first install from an interactive terminal, the installer prompts for the
NPU card count and maximum concurrency. Press Enter to accept each default.
Use `--non-interactive` for unattended provisioning. Explicit command
line options always take precedence.

During migration, the installer detects a safe root-owned `/etc/taskqueue.conf`
and retains the legacy `BASE_DIR` queue state and `MAX_CONCURRENT` value.

## Installed files

The default layout is shown below.

```text
/home/pypto-tools/pto-task/
├── app/       # deployed programs and root-managed scheduler modules
├── config/    # local taskqueue.conf and pypto-env.conf (preserved on update)
├── state/     # pending, running, done, locks, FIFO, usage and daemon state
├── update/    # repository-controlled rollout sequence and staging markers
├── logs/      # task and daemon logs
└── tmp/       # temporary files
```

Deployment creates this complete tree up front. Re-running it preserves local
configuration and queue data while repairing the required sticky permissions
on shared state directories. Administrative directories and persistent lock
files are normalized to `root:root`. Shared directories use mode `1777` and
device locks use mode `0666`, so every local user can submit work without owning
or changing a lock file. Deployment pre-creates one lock per configured/detected
device, and tasks reuse those files instead of creating them on first use.

Use `--tools-root DIR` to install below another root, for example
`sudo bash deploy.sh --tools-root /srv/pypto-tools`. Deployment must be run as
root from an administrator-reviewed checkout. `/home/pypto-tools` is the
default tools root. Use `setup.sh` instead when only copying files and installing
system integration without starting or restarting the main daemon is desired.

`/usr/local/bin/task-submit` and `/usr/local/bin/pto-task` are symbolic links
to the same `<tools-root>/pto-task/app/task-submit` program. The installer also
links `/usr/local/bin/pypto-setup` to the environment helper in `app/`. No
`npu-lock` or daemon command alias is installed in `/usr/local/bin`.

The deployment script manages the systemd service. On hosts without systemd,
administrators can start the private daemon directly for diagnostics.

```bash
TOOLS_ROOT=/home/pypto-tools  # or the value passed to --tools-root
sudo "$TOOLS_ROOT/pto-task/app/task-daemon"
```

## Automatic updates

Automatic updates are **off by default** on both the host and the repository.
To enable scheduled checks on one host, run

```bash
sudo bash deploy.sh --enable-auto-update
```

Repeat the flag on manual upgrades to keep polling enabled. Running
`sudo bash deploy.sh` without the flag or with `--disable-auto-update` disables
the timer. Scheduled upgrades preserve the host's opt-in.

The timer checks daily at 03:37 `Asia/Shanghai` with up to 20 minutes of
random delay. Keep `REPO_AUTO_UPDATE_REPOSITORY` and `REPO_AUTO_UPDATE_BRANCH`
in `config/repo-auto-update.env` pointed at the canonical repository and `main`.
Use a fixed mainline target for a coordinated multi-host rollout.
Each check fetches the configured branch and
reads `update/rollout.json` from that snapshot. The shipped manifest sets
`enabled` to `false`, so even hosts with polling enabled skip deployment.
To resume rollout on those hosts, maintainers set `enabled` to `true`.
With `track_branch: true` and an empty `target`, the updater verifies and
installs that snapshot's exact commit. Later pushes are picked up on the
next check. Unchanged commits are skipped. Only fast-forward updates are
accepted. Routine merges need no manifest edit. The installer rechecks the
local revision under lock to avoid overwriting a newer manual deployment
during verification.

For a fixed release, set `track_branch` to `false`,
set `target` to a full commit ID on the configured branch and increase
`sequence`. Rolling back also requires `allow_rollback: true`. Older updaters
see the empty target and wait. Upgrade them manually once with the opt-in
flag to start following the branch.

Candidate tests run as the user configured in `config/repo-auto-update.env`
(default `daemon`). With live reload, dispatch pauses briefly while jobs keep
running and users can still submit. Legacy upgrades block submissions and
wait up to two hours for pending and running tasks to finish. Failed activation
can be retried. An inactive daemon stays inactive. Local configuration, queue
state, logs and rollout state are preserved. Fetches use root by default.
For a local egress proxy, configure `REPO_AUTO_UPDATE_FETCH_USER` and
`REPO_AUTO_UPDATE_FETCH_ALL_PROXY` in the same file.

Repository polling, manifest validation, ancestry checks, rollback control,
locking, and sequence markers live in the reusable
`modules/repo_auto_update/` package. [The verification adapter](../deploy/repo-auto-update-adapter.sh)
runs the candidate tests. [The deployment adapter](../deploy/repo-auto-update-deploy.sh) handles
installation and scheduler activation.

See [host configuration](administration.md) for queue policy and [troubleshooting](usage.md#submission-and-update-errors) for failed upgrades.
