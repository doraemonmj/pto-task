# Configuration and security

`config/taskqueue.conf` is Bash-style `KEY=value` configuration. Keep it
administrator-writable and never place passwords, access tokens, or other
credentials in it. The software does not store or print credentials.

## Host settings

| Key | Default | Meaning |
|---|---:|---|
| `MEMORY_BUDGET` | `auto` | Shared staging budget. Auto uses 1/8 of physical RAM up to 256 GiB. A fixed size such as `80GiB` overrides auto. Set `0` to disable staging. Upgrades preserve explicit values, including zero. |
| `MAX_STAGING_CONCURRENT` | `2` | Concurrent preparations, excluding parents holding ready data. Zero disables this count limit |
| `STAGING_LOOKAHEAD` | `3` | Number of pending device requests considered for preloading across all card counts and pools. Zero restores eager preparation. Reload with SIGHUP. |
| `MAX_CONCURRENT` | `10` | Maximum simultaneously running jobs |
| `SCHEDULER_MODE` | `backfill` | `backfill` for opportunistic throughput, or `pool_aware_reservation` for pool-aware multi-device reservation |
| `POOL_AWARE_RESERVATION_MIN_DEVICES` | `2` | Minimum request size that creates a reservation in `pool_aware_reservation` |
| `MAX_CONCURRENT_8_CARD_TASKS` | `0` | Optional per-host limit for exactly eight-card jobs. Set `0` to disable it |
| `PRIORITY_AGING_SECONDS` | `1800` | Wait after which an ordinary task joins the priority head bucket. Set `0` to disable priority ordering |
| `MAX_TIME_HARD_CAP` | `0` | Server maximum task duration. Use `0` for unlimited time |
| `MAX_TIME_HARD_CAP_BY_USER` | empty | Per-owner caps in seconds, e.g. `"alice=3600,bob=0"`. Listed publicly by `--list`. Reload with SIGHUP for subsequent starts. |
| `KILL_GRACE` | `5` | Seconds from SIGTERM to SIGKILL |
| `PREPARE_CLEANUP_GRACE` | `30` | Seconds for the CPU parent to exit after a successful device job and the last reader release. The device is already free. Memory stays reserved until cleanup finishes. Set a positive integer and reload with SIGHUP. Cancellation and failures keep their existing deadlines. |
| `PTOAS_BASE` | `/usr/local/ptoas` | Default root containing installed PTOAS versions. The submitter’s environment takes precedence |
| `TASK_EXECUTION_MODE` | `HwHiAiUser` | Run as the submitter with the NPU group or as `root` |
| `DOCKER_IMAGES` | empty | Exact comma-separated local image references. Empty disables managed Docker. |
| `DOCKER_WORKSPACE_ROOT` | empty | Bind the submitter-owned `<root>/<username>` to `/workspace`. The root and its ancestors must be root-owned and protected from group and other writes. Required for `--dev`. |
| `DOCKER_MAX_TIME_HARD_CAP` | 3600 | Positive seconds for NPU containers. Reload with SIGHUP for new tasks. |
| `DOCKER_ONLY` | `false` | Require managed containers for all jobs, using the first image by default. Drain before switching. |
| `AVAILABLE_DEVICES` | empty | Comma-separated automatic device pool. Leave empty to detect devices |

`STATE_DIR` and `LOGS_DIR` are set by the installer to the unified deployment
tree. Do not point them at `/data` or a user home directory.

## Submission limits

Limits are off on installation. Administrators can edit
[`config/submit-limits.toml`](../config/submit-limits.toml) alongside the installed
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

## Scheduling and reservations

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

See the [scheduler implementation](../src/README.md#scheduler-module-architecture) and [staging lifecycle](../src/README.md#staging-lifecycle) for the admission and dispatch rules.

## Task history and retention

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

## Priority queue

### Emergency queue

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

### Individual task boosts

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

[`priority_boost.py`](../src/priority_boost.py) atomically updates `config/taskqueue-priority-boost.conf`
and logs successful changes to syslog under `pto-task`. Each row identifies a
pending publication by task ID and ctime in nanoseconds, followed by its expiry
in Unix nanoseconds. The scheduler ignores stale rows immediately. The next
administrative change drops them from the file.

### User grants and aging

Administrators can grant temporary priority to individual users.

```bash
sudo task-submit --priority grant alice              # 14 days
sudo task-submit --priority grant alice --days 3
task-submit --priority list                          # any local user
sudo task-submit --priority revoke alice
```

Grants live in `config/taskqueue-priority.conf` next to the queue
configuration, one `<user> <expiry_epoch> <granted_epoch>` line each, and are
read on every scheduling tick. Grants take effect and expire without a daemon
restart. The default and maximum duration is `PRIORITY_GRANT_MAX_DAYS` (14).
To renew a grant, revoke it or wait for it to expire before granting again.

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
Subsequent arrivals and device releases cause the scheduler to retry the head.
They do not open another backfill pass while it waits. A long backfill job may
therefore delay the head until it finishes. With no pending priority tasks,
the configured ordinary scheduling policy applies immediately.

The daemon rejects a priority request that exceeds its fixed device pool or
group capacity and records the reason in the task log. A temporary reduction
in the host allowlist leaves the request pending. Set
`PRIORITY_AGING_SECONDS=0` to disable both grants and aging for dispatch.

## Task execution identity

The daemon itself must run as root to schedule work. By default,
`TASK_EXECUTION_MODE="HwHiAiUser"` runs a normal user's task as that submitting
user with the `HwHiAiUser` NPU device group. Setting `TASK_EXECUTION_MODE="root"`
gives every queued command root privileges. Use this setting only when every
queue submitter is trusted. Restart the daemon after changing this setting.

## Shared host permissions

If all NPU use must go through the queue, restrict access on the host.
`setup.sh` and `deploy.sh` leave existing user privileges in place.

- Remove ordinary submitters from `HwHiAiUser`. Keep the group so the daemon
  can grant access to jobs. Check device node ownership, permissions and ACLs
  for other grants of direct NPU access.
- Restrict root access, unrestricted `sudo` and control of the host Docker
  daemon (including the `docker` group and socket) to administrators.
- Limit write access to installed programs, configuration and systemd units
  to administrators. Preserve the [shared directory and lock modes](deployment.md#installed-files).

Verify group changes in a fresh login session. Existing processes may retain
their previous groups.

In the default `HwHiAiUser` mode, native jobs receive the NPU group even with
`--no-device`. Queue locks coordinate scheduling but cannot enforce per-device
access. `DOCKER_ONLY=true` applies only to jobs submitted through the queue.
