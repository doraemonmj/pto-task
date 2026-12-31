# Using task-submit

`task-submit` and `pto-task` invoke the same client. For interactive programs, see [interactive mode](interactive-mode.md).

## Common commands

```bash
task-submit --device auto --run "python train.py"
task-submit --device auto --device-num 2 --run 'python train.py --devices "$TASK_DEVICE"'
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

## Task IDs and queue order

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

## Development environment

`pypto-setup` reports the configured locations of shared pypto development
components and whether each path exists. The second command loads those paths
into the current shell.

```bash
pypto-setup
eval "$(pypto-setup --export)"
```

The host configuration is
`<tools-root>/pto-task/config/pypto-env.conf`. It is created on first install
and preserved on updates. Existing exported variables take precedence, and a
user may override the host defaults in `~/.config/pypto-env.conf` without root
access. `PTOAS_ROOT`, `ASCEND_HOME_PATH`, `GCC15_ROOT`, `CLANG_FORMAT`, and
`MODELS_ROOT` are supported. `GCC15_ROOT` is optional and unset by default.
Legacy root-owned `/etc/pypto-env.conf` is imported on first install when safe.

## Execution and timeouts

Pass the command as a single quoted argument on one line. Put a multiline
workload in a script and submit the script invocation. A CPU-only job has no
`TASK_DEVICE`, even if it was set in the submitting shell.

Use nonnegative whole seconds for both timeouts. `--max-time` defaults to
300 seconds and limits execution after the task starts. A job that catches
the timeout signal and exits successfully is reported as terminated (143).
`--timeout` defaults to 600 seconds and limits only the pending queue wait.
Once the task starts, the client waits for the daemon's result. Project-local
`task-submit.conf` device policies and the existing `TASKQUEUE_DEVICE_*`
environment controls continue to work.

## GitHub Actions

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
`--wait` observes the original task without changing client ownership.
The daemon monitors local processes. If Actions marks a job canceled but its waiting
client remains alive, the daemon cannot infer the platform state. `--max-time`
continues to provide the execution limit. Update both the client and daemon to enable
this behavior for new submissions.

## Device selection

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
the host declares its groups. A single-plane host declares one
all-inclusive group. `--ignore-group-affinity` turns the constraint off for
loads that do work across planes. Runtime
`state/available_devices` overrides configured `AVAILABLE_DEVICES`, which in
turn overrides device detection.

## PTOAS versions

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

## Submission and update errors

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
[troubleshooting guide](../GUIDE_ZH.md#提交与更新排错).

## Request an A5 AI Core frequency

Omit `--freq` for normal operation. For a clock-specific experiment, check
`task-submit --list` and choose one listed value in MHz.

```bash
task-submit --device auto --freq 1500 --run './bench --device "$TASK_DEVICE"'
```

The root daemon rechecks [the host allowlist](../config/aic-frequencies.conf)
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

## Develop without holding cards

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
See the [operator guide](../GUIDE_ZH.md#开发容器按需用卡).

## Stage weights before requesting devices

For jobs that must keep host weights alive across device queueing, use
`--prepare` and `--memory` with a device request. The CPU parent consumes a
memory reservation. Only the ready child enters device scheduling. See the
[Python example](../examples/staged_weights.py) and [handoff guide](../GUIDE_ZH.md#先准备权重再排卡).
Staging is available by default. Budget for peak host usage,
including temporary packing buffers. The reservation does not cap process RSS.

## Assistant instructions

An assistant with shell access can read the operating instructions for the installed client.

```bash
task-submit --skill
```

It prints the
[skills/pto-task-operations/SKILL.md](../skills/pto-task-operations/SKILL.md) that
ships with the deployed revision, so Claude Code, Codex and other agents see
instructions matching the installed client — including the rule that builds and
other preparation happen outside the card allocation. Assistants with a skill
directory may also link it for automatic discovery.

```bash
mkdir -p ~/.codex/skills ~/.claude/skills
ln -s /absolute/path/to/npu-taskqueue/skills/pto-task-operations ~/.codex/skills/pto-task-operations
ln -s /absolute/path/to/npu-taskqueue/skills/pto-task-operations ~/.claude/skills/pto-task-operations
```

If a shared host has a canonical skills directory, keep the skill there and link
the assistant-specific entries to it instead. Installation does not overwrite an
existing skill or edit user-specific assistant configuration. Assistants without
a skill discovery mechanism can read `SKILL.md` directly.
