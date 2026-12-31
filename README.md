# NPU TaskQueue

Shared Ascend NPU task queue. The daemon allocates and locks NPU devices, then
runs submitted work as the submitting user. The command-line options and task
workflow of `task-submit` are unchanged. `task-submit` remains supported for
existing users, and `pto-task` is the pypto-tools entry point.

## Install and update

**Merge first. Deploy only from `pypto-tools/npu-taskqueue:main`.** Test locally
and merge through a PR. A merge alone does not request a deployment. When a
rollout is requested, prepare one clean checkout from the canonical repository
and record the full revision for the entire batch.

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
# First install or manual update: install, activate, and verify everything.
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

The initial configuration is created automatically. Common host settings can
be supplied without editing a file:

```bash
sudo bash deploy.sh --max-concurrent 8 --available-devices 0,1,2,3 \
  --ptoas-base /usr/local/ptoas --task-execution-mode HwHiAiUser
```

On a first install from an interactive terminal, the installer prompts for the
NPU card count and maximum concurrency; Enter accepts the detected/recommended
value. Use `--non-interactive` for unattended provisioning. Explicit command
line options always take precedence.

On migration, a safe root-owned `/etc/taskqueue.conf` is detected automatically;
its legacy `BASE_DIR` queue state and `MAX_CONCURRENT` value are retained.

The default installation is:

```text
/home/pypto-tools/pto-task/
├── app/       # deployed programs and root-managed scheduler modules
├── config/    # local taskqueue.conf and pypto-env.conf; never overwritten
├── state/     # pending, running, done, locks, FIFO, usage and daemon state
├── update/    # repository-controlled rollout sequence and staging markers
├── logs/      # task and daemon logs
└── tmp/       # temporary files
```

Deployment creates this complete tree up front. Re-running it preserves local
configuration and queue data while repairing the required sticky permissions
on shared state directories. Administrative directories and persistent lock
files are normalized to `root:root`; shared directories use mode `1777` and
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

The one-command deployment manages the systemd service. For diagnostics, the
private daemon can also be run directly when systemd is intentionally not used:

```bash
TOOLS_ROOT=/home/pypto-tools  # or the value passed to --tools-root
sudo "$TOOLS_ROOT/pto-task/app/task-daemon"
```

## Usage

Both commands are equivalent; existing users can keep using `task-submit`.
Every option and argument pattern is retained.

```bash
task-submit --device auto --run "python train.py"
task-submit --device auto --device-num 2 --run "python train.py --devices 0,1"
task-submit --ptoas 0.54 --device auto --run "python train.py"
pto-task --device 3 --run "python train.py --device 3"
pto-task --version
task-submit --run "pytest tests/"
task-submit --list
task-submit --list --all
pto-task --status <task-id>
task-submit --log <task-id>
task-submit --wait <task-id>
task-submit --cancel <task-id>
task-submit --kill <task-id>       # Any queue user can stop a pending or running task.
pto-task --stats --days 7
task-submit --devices status
```

New task IDs have 12 characters, for example `1229a7f3c92b`. The local
month and day precede four hex digits from the allocator PID and four random
hex digits. Ordinary jobs, staging parents and device children each get
their own ID. Copy the full ID from submission, `--list` or `--find` into
`--kill`, `--log`, `--wait` or `--status`. Existing `task_...` IDs remain valid.
Use the submission timestamp for the year and `--list` for queue order.
IDs can be reused after records expire.

`--list` keeps the scheduler's order and shows running commands on their own
line. Remaining time uses the limit applied at launch when available. The
first five pending jobs include the latest wait reason and a separate
command line. Later jobs stay visible on one line each. Use `--list --all`
to expand them. Queue positions are for display only. Use `--find` for
scripts, since the list abbreviates long commands.

Run `task-submit --why <full-id>` to inspect the latest dispatch decision.
The daemon records up to 128 waiting tasks per snapshot, including the
blocking priority or reservation ID and the free capacity seen by the
allocator. For staging jobs, either the parent or child ID works. The command
reports missing, stale or unevaluated decisions and gives no estimated start
time. The public `--monitor --json` response is unchanged.

`pypto-setup` reports the configured locations of shared pypto development
components and whether each path exists. To load those paths into the current
shell, use:

```bash
pypto-setup
eval "$(pypto-setup --export)"
```

The host configuration is
`<tools-root>/pto-task/config/pypto-env.conf`. It is created on first install
and preserved on updates. Existing exported variables take precedence, and a
user may override the host defaults in `~/.config/pypto-env.conf` without root
access. `PTOAS_ROOT`, `ASCEND_HOME_PATH`, `GCC15_ROOT`, `CLANG_FORMAT`, and
`MODELS_ROOT` are supported; `GCC15_ROOT` is optional and unset by default.
Legacy root-owned `/etc/pypto-env.conf` is imported on first install when safe.

Pass the command as a single quoted argument on one line. Put a multiline
workload in a script and submit the script invocation. A CPU-only job has no
`TASK_DEVICE`, even if it was set in the submitting shell.

Use nonnegative whole seconds for both timeouts. `--max-time` defaults to
300 seconds and limits execution after the task starts. A job that catches
the timeout signal and exits successfully is reported as terminated (143).
`--timeout` defaults to 600 seconds and limits only the pending queue wait;
once the task starts, the client waits for the daemon's result. Project-local
`task-submit.conf` device policies and the existing `TASKQUEUE_DEVICE_*`
environment controls continue to work.

In GitHub Actions (`GITHUB_ACTIONS=true`), `--run` automatically binds a task
to the waiting task-submit process. No workflow changes, tokens or API calls
are required. The daemon checks the client's PID, process start time and host
boot ID on each queue pass, including while all slots are occupied or the queue
is in maintenance. A missing, zombie or replaced client cancels pending work
without starting it, or terminates running work through the existing TERM/KILL
and descendant-cleanup path. Results record `CANCEL_REASON=client_lost`.
Cancellation requests persist across pending-to-running transitions, and retries
do not extend the kill grace period. Slots remain occupied through task cleanup.
Ordinary terminal submissions, asynchronous submissions without `--run`, and
old tasks without client metadata retain their previous lifetime. A later
`--wait` observes the original task; it does not transfer client ownership.
This is local process monitoring: if Actions marks a job canceled but its waiting
client remains alive, the daemon cannot infer the platform state. `--max-time`
continues to provide the execution limit. Update both the client and daemon to enable
this behavior for new submissions.

`task-submit --devices status` reports every auto-pool source, the discovered
project policy, the effective intersection used by the daemon, and conflicts
such as fixed sequences outside the global auto pool. Malformed lists,
duplicate device IDs, sequence-size mismatches, and blacklist violations are
reported at the configuration source instead of being included in a computed
candidate pool. Submitted task metadata preserves the original project
whitelist/blacklist, environment pool, and `--ignore-whitelist` state through
completion for later diagnosis.

Hosts whose cards are split across HCCS planes declare the partition once in
`config/taskqueue.conf` as `DEVICE_GROUPS`, for example `"0,1;2,3"`. A project
sets `DEVICE_GROUP_AFFINITY=1` in its `task-submit.conf` to require that all of
a task's cards come from one group. `--device auto --device-num N` then waits
for a single group with `N` free cards instead of being handed a cross-plane
pair, and an explicit `--device` list or `DEVICE_SEQ_N` sequence that spans
groups is refused at submission with the groups named. `task-submit --devices
status` shows the topology and the largest number of cards a single request can
receive. An unset `DEVICE_GROUPS` means the topology is unknown rather than
fully connected, so an opted-in project's multi-card requests are refused until
the host declares its groups; a genuinely single-plane host declares one
all-inclusive group. `--ignore-group-affinity` turns the constraint off for
loads that do work across planes. Runtime
`state/available_devices` overrides configured `AVAILABLE_DEVICES`, which in
turn overrides device detection.
`--ptoas VERSION` validates `PTOAS_BASE/VERSION`, sets `PTOAS_ROOT`, and
prepends both the version root and its `bin` directory to the submitted `PATH`.
The root takes precedence so legacy wrapper scripts can configure their
matching libraries. `PTOAS_BASE` is a
server-side default (`/usr/local/ptoas`) that a submitter may explicitly
override in their environment for a host with a separately installed tree.
Without `--ptoas`, the submitter's existing `PTOAS_ROOT` and `PATH` are
preserved unchanged. A non-empty exported `PTOAS_ROOT` also takes precedence
over a conflicting `--ptoas` option, leaving both `PTOAS_ROOT` and `PATH`
unchanged for that task.

### Submission and update errors

Diagnostics go to stderr. Detached submissions still print only a task ID to
stdout on success. A client waiting for the update lock resumes automatically.
If the lock could not be opened, the task was never submitted. Check the path
and the system error. A read-only mount, insufficient permissions and a full
filesystem require different fixes. If only a sandbox fails, check its write
authorization. After a failed cancellation, check `task-submit --status <task-id>`
before resubmitting.

Administrators can check `task-submit --version`, the `pto-task.service` journal
and `taskqueue.log` in the configured log directory. For automatic updates, also
check the `pto-task-auto-update.service` journal and `auto-update.log`. See the
[troubleshooting guide](GUIDE_ZH.md#提交与更新排错).

### Request an A5 AI Core frequency

Omit `--freq` for normal operation. For a clock-specific experiment, check
`task-submit --list` and choose one listed value in MHz.

```bash
task-submit --device auto --freq 1500 --run './bench --device "$TASK_DEVICE"'
```

The root daemon rechecks [the host allowlist](config/aic-frequencies.conf)
after locking all assigned devices. It holds an ACL context on each card while
the workload runs under the configured execution identity. The controller
restores the driver policy before unlocking. A rejected setting prevents the
workload from starting. `TASK_FREQ_MHZ` reports the requested level, and idle
or thermal controls can still reduce the measured clock. This feature targets
Ascend 950DT and 950PR with the A5 HAL and CANN under `/usr/local/Ascend`.

An optional `users=alice,bob` line limits clock requests to those accounts.
Omitting it preserves access for all users. An empty `users=` denies everyone.
The controller restores all allocated clocks before releasing ACL contexts.
If a restore is interrupted, the next task using that device must restore the
default policy under its lock before starting, even when it omits `--freq`.
Docker auto-allocation prefers cards without pending restores. If recovery
is required, the host controller finishes it before starting telemetry or
the container. Failure leaves the marker in place and aborts the launch.

### Develop without holding cards

On a host configured for managed Docker, open a CPU-only shell from the host.
Run the second command in that shell from a project under `/workspace`.

```bash
task-submit --dev my-image:v1
task-submit --device auto --run 'python test.py'
```

The shell takes no device or queue slot. An explicit submission goes through
the host queue as the original user. Only after allocation does the daemon
start a separate container with the same image reference, project directory
and requested devices. Logs and exit status return to the shell. A disconnected
`--run` waiter cancels the job. Submit without `--run` for a detached job.
Each host UID can have one development session. Different users can open
the same image concurrently, with separate workspaces and containers.
There is no idle or overall deadline for this CPU shell. Use a host-side
`tmux` session to keep the client alive across SSH disconnects. An in-place
scheduler upgrade preserves established sessions. Exiting the shell, losing
the client or completely stopping the daemon ends the session. A restarted
listener checks for abandoned containers and retries cleanup.

Keep code, build outputs and virtual environments under `/workspace`. Both
containers use that directory as `HOME`. For example, run `.venv/bin/python`
explicitly in the job. Shell variables, processes and changes to the rest
of the filesystem stay local to each container. Both run offline with the
submitter's numeric UID and primary GID. The development image needs
`/bin/bash` and `/usr/bin/python3`. The session client accepts ordinary device
requests, `--max-time`, `--timeout`, `--env KEY=VALUE`, `--run`, `--no-device`,
`--list`, `--devices` and per-job status, log, wait, why, cancel and kill commands.

For a one-shot job from the host, use `task-submit --docker my-image:v1
--device auto --run 'python test.py'`. Host submissions also support
`-i --run` and `--env-file`. Explicit environment variables only. The
`ASCEND_`, `DOCKER_`, `NPU_`, `TASK_` and `TASKQUEUE_` prefixes are reserved.
Use `$TASK_DEVICE` for the physical assignment when needed. Container jobs
do not append device arguments or support `--prepare`, `--freq` or `--ptoas`.

The daemon uses local images, `runc` for CPU work and the `ascend` runtime
for device jobs. It holds the reservation through container cleanup, including
after a timeout or a daemon restart. An engine outage can delay reuse.
An idle NPU command still holds the cards. Docker jobs default to 300 seconds.
NPU jobs in Docker always obey the shortest positive job, user, server and
Docker limit, even for `--max-time 0`. Timed jobs need GNU `/usr/bin/timeout`
in the image and the host's boot clock via `/proc/uptime`. The container
enforces the remaining time independently if the host workers disappear.
The queue must still confirm removal before reassigning a card.
See the [operator guide](GUIDE_ZH.md#开发容器按需用卡).

### Stage weights before requesting devices

For jobs that must keep host weights alive across device queueing, use
`--prepare` and `--memory` with a device request. The CPU parent consumes a
memory reservation. Only the ready child enters device scheduling. See the
[Python example](examples/staged_weights.py) and [handoff guide](GUIDE_ZH.md#先准备权重再排卡).
Staging is available by default. Budget for peak host usage,
including temporary packing buffers. The reservation does not cap process RSS.

## Configuration and security

`config/taskqueue.conf` is Bash-style `KEY=value` configuration. Keep it
administrator-writable and never place passwords, access tokens, or other
credentials in it. The software does not store or print credentials.

| Key | Default | Meaning |
|---|---:|---|
| `MEMORY_BUDGET` | `auto` | Shared staging budget. Auto uses 1/8 of physical RAM up to 256 GiB. A fixed size such as `80GiB` overrides auto. Set `0` to disable staging. Upgrades preserve explicit values, including zero. |
| `MAX_STAGING_CONCURRENT` | `2` | Concurrent preparations, excluding parents holding ready data. Zero disables this count limit |
| `STAGING_LOOKAHEAD` | `3` | Number of pending device requests considered for preloading across all card counts and pools. Zero restores eager preparation. Reload with SIGHUP. |
| `MAX_CONCURRENT` | `10` | Maximum simultaneously running jobs |
| `SCHEDULER_MODE` | `backfill` | `backfill` for opportunistic throughput, or `pool_aware_reservation` for pool-aware multi-device reservation |
| `POOL_AWARE_RESERVATION_MIN_DEVICES` | `2` | Minimum request size that creates a reservation in `pool_aware_reservation` |
| `MAX_CONCURRENT_8_CARD_TASKS` | `0` | Optional per-host limit for exactly eight-card jobs; `0` disables it |
| `PRIORITY_AGING_SECONDS` | `1800` | Wait after which an ordinary task joins the priority head bucket; `0` disables priority ordering |
| `MAX_TIME_HARD_CAP` | `0` | Server maximum task duration; `0` means unlimited |
| `MAX_TIME_HARD_CAP_BY_USER` | empty | Per-owner caps in seconds, e.g. `"alice=3600,bob=0"`. Listed publicly by `--list`; reload with SIGHUP for subsequent starts. |
| `KILL_GRACE` | `5` | Seconds from SIGTERM to SIGKILL |
| `PREPARE_CLEANUP_GRACE` | `30` | Seconds for the CPU parent to exit after a successful device job and the last reader release. The device is already free. Memory stays reserved until cleanup finishes. Set a positive integer and reload with SIGHUP. Cancellation and failures keep their existing deadlines. |
| `PTOAS_BASE` | `/usr/local/ptoas` | Default root containing installed PTOAS versions; submitter environment takes precedence |
| `TASK_EXECUTION_MODE` | `HwHiAiUser` | Task identity: submitter with NPU group, or `root` |
| `DOCKER_IMAGES` | empty | Exact comma-separated local image references. Empty disables managed Docker. |
| `DOCKER_WORKSPACE_ROOT` | empty | Bind the submitter-owned `<root>/<username>` to `/workspace`. The root and its ancestors must be root-owned and protected from group and other writes. Required for `--dev`. |
| `DOCKER_MAX_TIME_HARD_CAP` | 3600 | Positive seconds for NPU containers. Reload with SIGHUP for new tasks. |
| `DOCKER_ONLY` | `false` | Require managed containers for all jobs, using the first image by default. Drain before switching. |
| `AVAILABLE_DEVICES` | empty | Comma-separated automatic device pool; empty detects devices |

`STATE_DIR` and `LOGS_DIR` are set by the installer to the unified deployment
tree. Do not point them at `/data` or a user home directory.

**Submission limits** are off on installation. Administrators can edit
[`config/submit-limits.toml`](config/submit-limits.toml) alongside the installed
`taskqueue.conf`. Setup preserves edits and sets mode `0644` so every client
can read the policy. The next submission or `--list` reads the file.
Set `enabled = true` in `[default]` or just in `[users.alice]`.
Each user inherits omitted fields. Set `enabled = false` to exempt a user or
set either numeric limit to zero to disable only that check.
With limits enabled, setting either numeric field to `-1` denies all new
submissions for the account. For an allowlist, deny by default and set
`enabled = false` for exempt users, or override the negative field with a
nonnegative value to keep the other limit. Other negative values are invalid.

Both CLI aliases count all jobs per UID, including CPU jobs.
`max_submits_per_minute` counts accepted submissions over a rolling 60 seconds
using a monotonic clock. The window resets on host reboot.
`max_pending` caps queued and running jobs together. This also applies to
existing policies that omit `include_running`. Set `include_running = false`
globally or per user to count only queued jobs. The next submission uses
the current policy, including for jobs already in the queue or running.
A staged parent and its device child share one slot through device execution.
Finishing or cancelling a job frees its slot and leaves the submission in
the rolling window. A refusal prints
the reason on stderr and exits 75 without a task ID. Positive quotas are
client checks. The daemon also enforces explicit denials using the queue
file owner before dispatch and during staging. A denied pending task can
therefore finish with exit 75, including while preparing or waiting for
a device. Running ordinary jobs and running device children continue.

`MAX_CONCURRENT_8_CARD_TASKS` is deliberately disabled by default. A host may
set it to `1` in its preserved local `config/taskqueue.conf` to keep a second
eight-card job pending while the daemon continues scheduling later smaller
jobs. Code-only and automatic updates do not enable the policy on other hosts.

`pool_aware_reservation` retains FIFO order for multi-device reservations. When
the oldest satisfiable request at or above
`POOL_AWARE_RESERVATION_MIN_DEVICES` is blocked by current allocations, its
effective `DEVICE_POOL` becomes protected until enough cards have accumulated.
Younger jobs still run when their own effective pool contains enough free
devices outside that protected range. Device-free jobs may continue while one
concurrency slot is reserved. Existing running jobs are never preempted, and
impossible `auto:N` requests do not become queue barriers. Select the mode in
the preserved local configuration and restart the daemon while the queue is
idle.

### Scheduler module architecture

Scheduling uses a shared planning core plus independently selectable policy
modules. `schedulers/_core.sh` owns pending-queue ordering, the per-task
resource snapshot, host admission limits, decision validation, and the final
call into the daemon's atomic claim/start path. It sources
`schedulers/_priority.sh` for the head-of-queue grants; with
`PRIORITY_AGING_SECONDS=0` the pending order is plain FIFO. A policy such as
`backfill.sh` or `pool_aware_reservation.sh` may only return `start`, `defer`,
or `stop` through
the core decision helpers; it does not move queue files or launch processes.
Every `start` is revalidated immediately before claim, including device count,
effective auto pool, current occupancy, and concurrency caps.

Policy modules implement API version 2, declare a matching
`SCHEDULER_MODULE_NAME`, and provide `scheduler_consider_task`. Optional hooks
are `scheduler_validate_config`, `scheduler_begin_tick`,
`scheduler_end_tick`, and `scheduler_task_started`. A device wait is reported
as `defer` with reason `device_in_use`, `no_free_device`, or
`reservation_created` to allow same-tick priority backfill. Safe lowercase identifiers
are resolved to root-managed `schedulers/<mode>.sh` files, so adding a policy
does not require changing a daemon-side name list; `setup.sh` installs all
repository scheduler files. The leading-underscore files (`_core.sh`,
`_priority.sh`) cannot be selected as a mode. Installed scheduler files and
their directory must remain root-owned and not group/world-writable.

### Staging lifecycle

`staging.py` handles client commands and dispatches daemon operations. The daemon
advances parents in `staging_scheduler.py` before each device scheduling pass.
Only a validated, ready child enters the ordinary pending queue. The device
scheduler rechecks the handoff at claim time in a separate process that can
drop privileges.

- `staging_store.py` owns queue paths, record recovery, allowed transitions and
  the pending definition shared by cancellation and submission limits.
- `staging_worker.py` manages the preparation process, manifest validation and
  reader leases. Releasing a device and retiring the last reader are separate
  events. The memory reservation lasts through worker cleanup.
- `staging_preload.py` uses the scheduler's priority and aging order to
  select parents for preparation. `admission_ranks` accepts a replacement
  for the `by_position` predictor. Memory and concurrency checks still apply.
- `task_staging.py` is the standalone Python API for workloads.

With the default `STAGING_LOOKAHEAD=3`, all card counts and pools share
one preload window. Each pending device request takes one position. A
staged job counts once from parent submission until its child is claimed.
CPU-only jobs and running jobs take no positions. For example, a four-card
parent behind a single-card and a two-card request can apply for memory.
A new request in fourth place waits without reserving memory.
With `STAGING_LOOKAHEAD=0`, all waiting parents remain eligible. Emergency
parents get first access to available memory and preparation slots, and
other parents keep their previous order.

Each pass checks eligible parents in queue order against the remaining
memory budget and preparation slots. A later priority submission can move
ahead of waiting parents. Existing preparations keep their reservations
through cleanup. Ready children can still run when memory is exhausted.
Planning does not reserve cards or change device scheduling. Device queue
time starts when the child is published. Waiting for a preload turn counts
toward `--memory-timeout`. On timeout, `--status` and `--wait` report the
last wait reason along with the existing `memory_timeout` result and exit code 124.

When adding a parent phase, update `TRANSITIONS`, its handler in `advance`,
and the reservation accounting in `tick`. Check restart and cancellation at
the new boundary with `tests/test_staging*.py`.

### Task history and retention

Root setup enables `pto-task-clean.timer` at 03:17 local time daily with catch-up
after downtime. An existing administrator cleanup cron takes precedence. Set
`AUTO_CLEAN_ENABLED=false` before setup to manage scheduling externally.
Set `TASK_RETENTION_DAYS` in `config/taskqueue.conf` to change the default of
seven days. `sudo task-submit --clean --days N` overrides it for one run.
Zero removes all eligible completed tasks immediately.

Cleanup moves previous days’ completed results and logs to
`state/archive/MMDD/` for new IDs and `state/archive/YYYYMMDD/` for legacy IDs
on the same filesystem. The date in the ID determines the directory.
Retention uses the publication time of the final result in 24-hour
intervals, including for jobs that cross midnight. A staged job stays together
until its parent finishes. Expiration removes matching logs, results and empty
day directories. Pending and running work stays in place. Failed accounting
leaves the task available for a retry. The independent usage sampling retention
is unchanged.

`--list` shows the last three local completions on one line each.
`--list --all` shows up to 20. Neither scans archives.
`--status`, `--wait` and `--log` resolve archived IDs directly. Use
`systemctl list-timers pto-task-clean.timer` to see the next run and
`journalctl -u pto-task-clean.service` for results.

### Priority queue

#### Emergency queue

Reserve this queue for emergencies. No account has access by default. Only
root can grant or revoke access. The default is five minutes, adjustable
with `--minutes N` from 1 to 720 (12 hours). Active grants cannot be extended.

```bash
sudo task-submit --emergency grant alice
task-submit --emergency list
sudo task-submit --emergency revoke alice
```

Existing and new pending requests from the account automatically take the
front positions in publication order. The scheduler checks file ownership
and re-reads `config/taskqueue-priority-emergency.conf` each tick. Rows contain
`user granted_epoch expiry_epoch`. Changes are logged under `pto-task`.
Regular priority grants and aging never confer emergency access.

`--list` shows emergency ranks such as `[紧急 #1]` before individual boosts,
regular priority and ordinary requests. Preload planning honors the same tier.
An emergency head waiting for cards blocks backfill. Running work continues
and all admission and resource limits still apply. Expiry or revocation
restores the original queue eligibility. `PRIORITY_AGING_SECONDS=0` disables
all priority ordering and prevents new emergency grants.

#### Individual task boosts

Only root can move one or more pending requests to the front or undo that move.
Copy IDs from the queue section (`排队中` or `后续排队`) of `task-submit --list`. For a staged job,
use the published device child's ID.

```bash
sudo task-submit --priority boost <task-id-1> <task-id-2>
task-submit --priority list
sudo task-submit --priority unboost <task-id-1>
```

Each batch follows the emergency queue in argument order for 30 minutes.
Boosting again moves only the selected requests and refreshes their deadlines.
Duplicate, invalid or non-pending IDs reject the entire batch. All IDs in an
`unboost` request must have an active boost. Any user can check expiry times
with `--priority list` and see `[应急置顶]` beside boosted entries in `--list`.

A waiting boosted request blocks later dispatch, including same-tick backfill.
Running jobs continue normally. Device pools, concurrency limits, runtime caps
and admission checks still apply. A boost ends on start or cancellation.
Expiry and manual removal restore the original ordering, including any
priority earned through aging or a user grant. Setting `PRIORITY_AGING_SECONDS=0`
disables boosts and rejects new ones.

`priority_boost.py` atomically updates `config/taskqueue-priority-boost.conf`
and logs successful changes to syslog under `pto-task`. Each row identifies a
pending publication by task ID and ctime in nanoseconds, followed by its expiry
in Unix nanoseconds. The scheduler ignores stale rows immediately. The next
administrative change drops them from the file.

#### User grants and aging

An administrator can give a user time-limited head-of-queue ordering:

```bash
sudo task-submit --priority grant alice              # 14 days
sudo task-submit --priority grant alice --days 3
task-submit --priority list                          # any local user
sudo task-submit --priority revoke alice
```

Grants live in `config/taskqueue-priority.conf` next to the queue
configuration, one `<user> <expiry_epoch> <granted_epoch>` line each, and are
read on every scheduling tick: a grant takes effect and lapses without a daemon
restart. The duration defaults to and is capped at `PRIORITY_GRANT_MAX_DAYS`
(14). An active grant cannot be extended — revoke it, or grant again after it
expires; that is what keeps the permission a renewable, explicit decision
rather than a permanent one.

Granted users' pending tasks and ordinary tasks that have waited
`PRIORITY_AGING_SECONDS` (default 1800 seconds) share one priority queue.
The queue orders tasks by when they became eligible. An ordinary task joins
after its full wait. A granted task joins at submission or when its grant
starts, whichever is later. When both qualify, the earlier entry time wins.
Ties use submission time and then task ID. If metadata for a pending
task cannot be read, dispatch retries on the next tick. After boosted tasks,
the scheduler tries priority heads in FIFO order. If it starts a head and the next
unboosted head has to wait for devices, it can use the remaining cards for one pass over
the rest of that tick's queue snapshot. Eligible jobs request at least one
card and fewer cards than the waiting head. Priority jobs are considered before
ordinary jobs, and pool reservations and admission limits still apply.
Subsequent arrivals and device releases cause the scheduler to retry the head;
they do not open another backfill pass while it waits. A long backfill job may
therefore delay the head until it finishes. With no pending priority tasks,
the configured ordinary scheduling policy applies immediately.

The daemon rejects a priority request that exceeds its fixed device pool or
group capacity and records the reason in the task log. A temporary reduction
in the host allowlist leaves the request pending. Set
`PRIORITY_AGING_SECONDS=0` to disable both grants and aging for dispatch.

### Task execution identity

The daemon itself must run as root to schedule work. By default,
`TASK_EXECUTION_MODE="HwHiAiUser"` runs a normal user's task as that submitting
user with the `HwHiAiUser` NPU device group; it does **not** run the task as
root. Set `TASK_EXECUTION_MODE="root"` in the installed configuration only
when every queue submitter is trusted: it makes every queued command root
privileged. Restart the daemon after changing this setting.

## NPU usage statistics

`pto-task --stats [--days N]` (or `task-submit --stats`) reports task count,
card-hours and legacy sampled utilization, plus a separate in-task telemetry
table: actual card-use hours, card-active-time ratio, suspected idle card-hours,
sampling completeness and valid samples. The telemetry table selects tasks by
their start time; original task accounting retains its
overlapping-time-window rules. Ordinary users see their own telemetry; root
sees all users.

`--stats`, `--device-usage` and `--usage-ranking` share one vocabulary: **valid
samples** count successful per-card queries (cards are sampled every 15 seconds),
so they scale with cards × duration and failed queries count only as attempts;
**actual card-use hours** is card-seconds with observed computation / 3600
(compile, initialization and idle time are excluded);
**card-active-time ratio** is card-seconds with observed computation / recorded
card-seconds, capped at 100%; **suspected idle** needs 60 continuous seconds of
valid zero-computation samples; **sampling completeness** is valid sampled
card-seconds / recorded card-seconds and measures how much of the held card time
the sampler actually observed, not how busy the cards were — its first and last
intervals and any sampling gap are excluded from the numerator but remain in the
denominator, so it is normally below 100% and the active-time ratio can never
exceed it. `--usage-ranking` also excludes tasks whose
overall wall-clock hold is 30 seconds or less: shorter than two sampling
intervals, they have too few samples to rank fairly. All of these are advisory,
not authoritative card-time accounting.

Sampling is opt-in in the administrator-owned local configuration:

```bash
# /home/pypto-tools/pto-task/config/taskqueue.conf
USAGE_SAMPLING_ENABLED=true
USAGE_SAMPLE_INTERVAL=15
USAGE_SAMPLE_TIMEOUT=2
USAGE_SAMPLE_ROUND_TIMEOUT=6
USAGE_IDLE_GRACE=0
USAGE_IDLE_SECONDS=60
```

Deploy the updated code through the normal deployment procedure. The daemon
reads sampling configuration on startup/reload, and new jobs use those settings.
Sampling now runs **inside each device job after acquiring its locks**, only for
allocated cards. CPU-only jobs never start a probe. Setup retires the old standalone
timer; its compatibility entry point performs no hardware queries. Old CSV samples
remain readable by `--stats`.

```bash
task-submit --device-usage TASK_ID
task-submit --device-usage TASK_ID --json
task-submit --list
```

Each card is marked **suspected idle** once it has 60 continuous seconds of
successful zero-computation samples, counted from the moment the job holds all
its cards (`USAGE_IDLE_GRACE=0` by default; administrators may add a startup
grace). A single nonzero compute metric prevents the mark. HBM occupancy is
auxiliary, not proof of active computation. Activity closes the event; missing/invalid data, timeouts and sampling
gaps also close it at the last confirmed observation and become unknown. Short
jobs need not produce an idle event. Once a card has recorded idle time, the
`--list` line keeps it: it reads `曾疑似占卡空闲 DEV=Ns；当前：<state>` with the
accumulated idle seconds per card, so a card that resumes computing still shows
its history next to the current state. These are sampled observations, not proof
that no kernel ran between samples. No task is killed and no allocation released
based on telemetry. Submitters can modify their own advisory telemetry; it is
separate from authoritative card-time accounting and scheduling.
The sampler supports up to 64 devices in one allocation. Larger allocations run
normally with telemetry disabled; telemetry availability does not change the
workload's exit code.

Queries are polled without blocking the workload, with at most two probes per
job, a per-query deadline (2 seconds by default, at most 5), a one-second SIGTERM
allowance before SIGKILL, and a round deadline (6 seconds by default, at most 10).
Failed devices back off up to 300 seconds. A probe stuck in uninterruptible driver
sleep cannot be guaranteed to die: it retains its probe slot, and task completion
never waits indefinitely for it. A separate shared probe guard also prevents later
jobs from spawning replacements while a stuck query still holds that guard.
Probes inherit no scheduler device-lock descriptors. Captured stdout is limited
to 64 KiB through nonblocking reads; driver log files are not size-limited by
the sampler.

A3 tables with an explicit physical-ID column use that mapping directly. Older
logic-only tables require a verified physical-ID remap; both use `usages -i N -c C`.
Ascend 950/A5 physical-ID tables use their explicit `Chip Phy-ID` mapping and
`usages -i N` without `-c`. Logic IDs are never assumed to be physical IDs, and
unrecognized hardware/driver formats remain unknown. These output formats are
covered with fixtures; a new platform still requires validation against its
actual driver output. See Huawei's [physical-ID remap reference](https://www.hiascend.com/document/detail/zh/Atlas%20200I%20A2/253RC1/re/npu/npusmi_059.html)
and the [950 mapping/query implementation in SwanLab](https://github.com/SwanHubX/SwanLab/blob/main/swanlab/sdk/internal/probe_python/hardware_vendor/accelerator/huawei.py).

Real-device checks on Ascend950DT / 9581 (board-reported software
`25.6.rc2.b023`) confirmed the A5 layout above and successful `usages -i N`
queries. Adding `-c 0` returned exit code 215 with
`This device does not support input parameter of -c.` The A5 `phyid-remap`
response uses `Chip Phy-ID` and also omits a logic ID; the sampler uses the
explicit physical-ID table. Queries on that host intermittently exceeded both
2-second and 5-second deadlines, including calls without a probe guard. A
bounded sampling run recorded four valid samples and an idle event, then
correctly transitioned to unknown on timeout. Keep query deadlines and backoff;
a timeout provides no zero-utilization evidence.

Records live in `state/usage/tasks/TASK_ID.json`, with task/user/device identity,
timestamps, per-card totals and the most recent 16 events per card. Event counts
and cumulative durations include older events too. Records survive normal task
cleanup; administrator `--clean` removes telemetry older than 35 days. Interrupted
or crashed samplers may leave incomplete records; live samples expire after two
sampling intervals instead of claiming continued activity or idle time.

### User sampling rankings

Ordinary users can read aggregate rankings without root or a device allocation:

```bash
task-submit --usage-ranking
task-submit --usage-ranking --days 7 --sort coverage --limit 20
task-submit --usage-ranking --days 7 --sort utilization --json
```

The default is the top 20 users over two days, sorted by lowest card-active-time
ratio first. Tasks held for 30 seconds or less overall are excluded from the
ranking and counted in the `short_tasks_excluded` output field. A sampled interval counts as active only when the sample that closes
it shows a nonzero compute metric, and only if that sample follows the previous
one within twice the sampling interval; gaps are attributed to no sample.
`--sort coverage` selects sampling completeness; `--limit` accepts 1–100 and
`--days 0` includes all retained records. Both metrics, valid/total sample counts,
recorded card-seconds, suspected idle card-seconds and task/event counts appear in
JSON. Each valid sample uses the maximum recognized AI Core, AI vector, AI CPU, AI
cube or NPU utilization percentage. HBM occupancy and control-CPU usage are
excluded. A user with no valid sample has an unknown ratio and is unranked, never
zero. Tasks are selected by
start time, as in the telemetry table. This summarizes sampled, readable records, not every
allocation on the host; unreadable/incomplete records are counted as skipped.
Malformed records, invalid event timestamps and excessive JSON nesting are
skipped without preventing other users' records from being ranked.

The interface only reads stored telemetry and publishes user aggregates; no
task IDs, commands, environments, individual events or login information are
included. `--stats` retains its existing own-user restriction for ordinary
callers. Rankings remain advisory because submitters can modify their own
telemetry. JSON uses `schema_version: 1`, reports completeness with `status`,
and returns the rows in `ranking`.

### Public card-hour monitoring (development preview)

`task-submit --usage-monitor --json` provides per-user card usage for today,
the last 7 and the last 30 calendar days. An independent publisher combines
archived tasks with verified running allocations; final records replace
provisional values. Unknown end times freeze instead of continuing to charge.
Cleanup archives completed tasks before removing them. Completed records are
imported incrementally into daily aggregates; each sample overlays only live
allocations. Ordinary samples skip unchanged records. Directory changes trigger
metadata reconciliation; a five-minute content check catches same-timestamp edits.
Fixed-size SQLite headers detect archive changes. Initial backfill, archive changes
and timezone changes can take longer than ordinary refreshes.

The card-hour and device monitors support Python 3.9+ using standard-library modules.

Task submission now records `SUBMIT_UID`. At claim time the daemon checks the
username and UID against the original file owner, freezes the metadata in a
daemon-owned file, and carries that identity through completion and recovery.
Root execution still charges the submitting account. Short tasks retain their
UID even if no live sample observed them. The optional archive collector also
preserves UID and migrates older databases with a nullable column. Legacy tasks
with unknown identity remain separate unless a trusted record of the same task
provides the missing UID. This backfill changes attribution without adding card-hours.
Known conflicting UIDs are reported instead of silently reassigned. Deploy the
updated daemon through the existing safe upgrade procedure to activate this
behavior for newly claimed tasks. The pto-btop protocol is unchanged.

The focused identity tests are included in `test_monitor*.py` and `test_usage*.py`.
`tests/test_monitor_identity.py` additionally exercises an ordinary submitter and
a real root daemon when run in an isolated root container. Ordinary-user runs
skip that case. It covers short tasks, nonzero exits, timeouts, termination and
startup recovery without NPU hardware or host services.

Setup installs the independent 30-second timer, enabled by default. Set
`USAGE_MONITOR_ENABLED=false` to disable it. Use the same IANA
`USAGE_MONITOR_TIMEZONE` on all nodes (default UTC); the existing daily-report
timezone and Feishu publisher remain separate. Only summaries are public;
the ledger stays private. Missing history and collector gaps are explicit.

See the [interface contract](docs/task-submit-usage-monitor-api.md).
Validate with the usage Python tests and `bash tests/test_usage_install.sh`.
Use `python3 tests/benchmark_usage_monitor.py --history-tasks 50000 --done-files 1000`
for an isolated synthetic benchmark, including process startup and reconciliation.

### Archived server usage and Feishu daily reports

`task-submit --usage status` shows whether the independent collector is
enabled. `sudo task-submit --usage day --date YYYY-MM-DD` reads a local daily
report; the archive is administrator-only because it contains user sessions.
The collector archives completed task metadata and `wtmp` login sessions in
`state/usage-report/usage.sqlite3`; it does not query NPU devices. Card-hours
equal the task running interval within the day multiplied by assigned cards.
Login hours are the union of known sessions, not active working time.
Local task, session, and collection records are retained for 30 days by
default (`USAGE_RETENTION_DAYS`, allowed range 7–90); SQLite reclaims deleted
pages automatically. Published daily summaries remain in Feishu.

The feature is **off by default**. Ask the administrator whether to enable it
before setting `USAGE_REPORT_ENABLED=true` in `config/taskqueue.conf`:

```bash
USAGE_REPORT_ENABLED=true
USAGE_SERVER_LABEL="686"
USAGE_RETENTION_DAYS=30
USAGE_TIMEZONE="Asia/Shanghai" # 按服务器实际时区填写；本机为 America/Los_Angeles
USAGE_FEISHU_CONFIG="/home/pypto-tools/pto-simpler-perf-tracker/config/perf-tracker.env"
USAGE_INDEX_DOCX_TOKEN=""  # other servers use the first server's index ID
USAGE_HUB_STATE_FILE="/home/pypto-tools/pto-simpler-perf-tracker/state/usage-index.json" # hub server only
```

Run `sudo bash setup.sh` to install/enable the hourly collector and daily
publisher timers; the daemon needs no restart. The publisher creates a usage
index, one index per server, and weekly documents containing multiple days.
Each Feishu day is one server-wide summary without usernames; detailed user
records stay in the administrator-only local SQLite archive.
New documents are readable by members of the Feishu tenant who have the link.
It updates a date on retry and catches up after downtime. Credentials remain
in the 0600 Feishu config. The hub server writes a document ID to
`usage-index.json`, read by the performance tracker's report hub. Deploy a
tracker version with this integration before enabling publication.

## Local read-only monitoring

`task-submit --monitor --json` and `pto-task --monitor --json` return the same
machine-wide resource snapshot for ordinary monitoring accounts, including all
submitters, active allocations, overlapping reservation pools, scheduler state
and counts. The daemon publishes a sanitized atomic snapshot about every two
seconds; the CLI ignores project configuration and device-pool environment
variables. Stopped daemons, stale data and read failures never appear as an
empty, free machine. No HTTP service or hardware probe is added.

See the [monitor API and safe deployment instructions](docs/task-submit-monitor-api.md)
and [JSON example](docs/task-submit-monitor.example.json). Activate through the
existing guarded deployment process once the legacy queue drains; installing new
files alone does not add monitoring to an already running older daemon.

## Source checkout mode

The Git checkout remains source only. Running `task-submit.sh`,
`task-daemon.sh`, or `npu_lock.sh` directly resolves configuration at the
ignored `runtime/config/taskqueue.conf`, and uses `runtime/state`,
`runtime/logs`, and `runtime/tmp`. Create that local configuration from the
template when needed:

```bash
mkdir -p runtime/config runtime/state runtime/logs runtime/tmp
cp config/default.conf runtime/config/taskqueue.conf
./task-submit.sh --help
```

`runtime/` is intentionally git-ignored. It keeps local test state out of both
Git and deployed installations.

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
`modules/repo_auto_update/` package. `scripts/repo-auto-update-adapter.sh`
contains the pto-task verification bridge; `repo-auto-update-deploy.sh` owns
installation and scheduler activation.

For a concise Chinese usage guide, see [GUIDE_ZH.md](GUIDE_ZH.md). Any assistant
that can run commands can read the card-use operating rules straight from the
installed client, with no per-tool setup:

```bash
task-submit --skill
```

It prints the
[skills/pto-task-operations/SKILL.md](skills/pto-task-operations/SKILL.md) that
ships with the deployed revision, so Claude Code, Codex and other agents see
instructions matching the installed client — including the rule that builds and
other preparation happen outside the card allocation. Assistants with a skill
directory may also link it for automatic discovery, for example:

```bash
mkdir -p ~/.codex/skills ~/.claude/skills
ln -s /absolute/path/to/npu-taskqueue/skills/pto-task-operations ~/.codex/skills/pto-task-operations
ln -s /absolute/path/to/npu-taskqueue/skills/pto-task-operations ~/.claude/skills/pto-task-operations
```

If a shared host has a canonical skills directory, keep the skill there and link
the assistant-specific entries to it instead. Installation does not overwrite an
existing skill or edit user-specific assistant configuration. Assistants without
a skill discovery mechanism can read `SKILL.md` directly.

## Parallel local regression tests

From a Git checkout, run `python3 -B tests/run_local.py -j 5` as an ordinary
user. Use `-j 1` for serial execution. The runner copies tracked working files
into private temporary trees, including local edits and staged additions.
Stage new source and test files before running it. Ignored runtime data stays
in place. Each failure prints its output and makes the overall command fail.

Independent Python suites and staging cases run in parallel. The shell scripts
run sequentially in one worker because several use identical task IDs and
process cleanup checks the host's process table. Run one instance per host.
This local runner leaves the automatic update verification procedure intact.
