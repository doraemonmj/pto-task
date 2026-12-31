# Monitoring and usage reports

## Local read-only monitoring

`task-submit --monitor --json` and `pto-task --monitor --json` return the same
machine-wide resource snapshot for ordinary monitoring accounts, including all
submitters, active allocations, overlapping reservation pools, scheduler state
and counts. The daemon publishes a sanitized atomic snapshot about every two
seconds. The CLI ignores project configuration and device-pool environment
variables. Stopped daemons, stale data and read failures never appear as an
empty, free machine. No HTTP service or hardware probe is added.

See the [monitor API and safe deployment instructions](task-submit-monitor-api.md)
and [JSON example](task-submit-monitor.example.json). Activate through the
existing guarded deployment process once the legacy queue drains. Installing new
files alone does not add monitoring to an already running older daemon.

## NPU usage statistics

Run `task-submit --stats [--days N]` or `pto-task --stats` to see task counts,
card-hours and legacy utilization samples. The accounting window includes
overlapping tasks. The separate telemetry table selects jobs by start time.
Ordinary users see their own telemetry and root can see all users.

The following metrics appear in `--stats`, `--device-usage` and `--usage-ranking`.

| Metric | How to read it |
| --- | --- |
| Valid samples | Each successful per-card query counts once. Failed queries count only as attempts. The default interval is 15 seconds. |
| Actual card-use hours | Card-seconds with observed computation divided by 3600. Compilation, initialization and idle time are excluded. |
| Card-active-time ratio | Card-seconds with observed computation divided by recorded card-seconds, capped at 100%. |
| Suspected idle | By default, 60 consecutive seconds of valid samples showing zero computation. |
| Sampling completeness | Valid sampled card-seconds divided by recorded card-seconds. The first and last intervals and any gaps count only toward the denominator. |

The active-time ratio cannot exceed sampling completeness. These measurements
are advisory. Card-hour accounting uses the allocation history.

### Enable sampling

Administrators can enable sampling in the host configuration.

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
timer. Its compatibility entry point performs no hardware queries. Old CSV samples
remain readable by `--stats`.

```bash
task-submit --device-usage TASK_ID
task-submit --device-usage TASK_ID --json
task-submit --list
```

Each card is marked **suspected idle** once it has 60 continuous seconds of
successful zero-computation samples, counted from the moment the job holds all
its cards. Administrators may set a startup grace period with `USAGE_IDLE_GRACE`
(default 0). Any nonzero compute metric closes the event. HBM occupancy alone
cannot establish computation. Invalid or missing data, timeouts and sampling
gaps close the event at the last confirmed observation and produce an unknown
state. Short jobs may finish before an idle event is recorded.

The `--list` field `曾疑似占卡空闲 DEV=Ns；当前：<state>` retains accumulated idle
seconds per card even after activity resumes. A kernel can run between samples.
Submitters can modify their own telemetry. The scheduler never kills tasks or
releases allocations on the basis of these observations.

The sampler supports up to 64 devices in one allocation. Larger allocations run
normally with telemetry disabled. Telemetry availability does not change the
workload's exit code.

Queries are polled without blocking the workload, with at most two probes per
job, a per-query deadline (2 seconds by default, at most 5), a one-second SIGTERM
allowance before SIGKILL, and a round deadline (6 seconds by default, at most 10).
Failed devices back off up to 300 seconds. A probe stuck in uninterruptible driver
sleep can survive a kill request and retain its probe slot. Task completion
never waits indefinitely for it. A separate shared probe guard also prevents later
jobs from spawning replacements while a stuck query still holds that guard.
Probes inherit no scheduler device-lock descriptors. Captured stdout is limited
to 64 KiB through nonblocking reads. Driver log files are not size-limited by
the sampler.

A3 tables with an explicit physical-ID column use that mapping directly. Older
logic-only tables require a verified physical-ID remap. Both use `usages -i N -c C`.
Ascend 950/A5 physical-ID tables use their explicit `Chip Phy-ID` mapping and
`usages -i N` without `-c`. Logic IDs are never assumed to be physical IDs, and
unrecognized hardware/driver formats remain unknown. These output formats are
covered with fixtures. A new platform still requires validation against its
actual driver output. See Huawei's [physical-ID remap reference](https://www.hiascend.com/document/detail/zh/Atlas%20200I%20A2/253RC1/re/npu/npusmi_059.html)
and the [950 mapping/query implementation in SwanLab](https://github.com/SwanHubX/SwanLab/blob/main/swanlab/sdk/internal/probe_python/hardware_vendor/accelerator/huawei.py).

Real-device checks on Ascend950DT / 9581 (board-reported software
`25.6.rc2.b023`) confirmed the A5 layout above and successful `usages -i N`
queries. Adding `-c 0` returned exit code 215 with
`This device does not support input parameter of -c.` The A5 `phyid-remap`
response uses `Chip Phy-ID` and also omits a logic ID. The sampler uses the
explicit physical-ID table. Queries on that host intermittently exceeded both
2-second and 5-second deadlines, including calls without a probe guard. A
bounded sampling run recorded four valid samples and an idle event, then
correctly transitioned to unknown on timeout. Keep query deadlines and backoff.
A timeout provides no zero-utilization evidence.

Records live in `state/usage/tasks/TASK_ID.json`, with task/user/device identity,
timestamps, per-card totals and the most recent 16 events per card. Event counts
and cumulative durations include older events too. Records survive normal task
cleanup. The administrator command `--clean` removes telemetry older than 35 days. Interrupted
or crashed samplers may leave incomplete records. Live samples expire after two
sampling intervals instead of claiming continued activity or idle time.

### User sampling rankings

Ordinary users can read aggregate rankings without root or a device allocation.

```bash
task-submit --usage-ranking
task-submit --usage-ranking --days 7 --sort coverage --limit 20
task-submit --usage-ranking --days 7 --sort utilization --json
```

The default is the top 20 users over two days, sorted by lowest card-active-time
ratio first. Tasks held for 30 seconds or less overall are excluded from the
ranking and counted in the `short_tasks_excluded` output field. A sampled
interval counts as active only when its closing sample shows a nonzero
compute metric and that sample follows the previous
one within twice the sampling interval. Gaps remain unassigned.
`--sort coverage` selects sampling completeness. `--limit` accepts 1–100 and
`--days 0` includes all retained records. Both metrics, valid/total sample counts,
recorded card-seconds, suspected idle card-seconds and task/event counts appear in
JSON. Each valid sample uses the maximum recognized AI Core, AI vector, AI CPU, AI
cube or NPU utilization percentage. HBM occupancy and control-CPU usage are
excluded. A user with no valid sample has an unknown ratio and is unranked, never
zero. Tasks are selected by
start time, as in the telemetry table. Rankings cover readable samples.
Unreadable or incomplete records count as skipped.
Malformed records, invalid event timestamps and excessive JSON nesting are
skipped without preventing other users' records from being ranked.

The interface reads stored telemetry and publishes user aggregates.
The output excludes task IDs, commands, environments, individual events and
login information. `--stats` retains its existing own-user restriction for ordinary
callers. Rankings remain advisory because submitters can modify their own
telemetry. JSON uses `schema_version: 1`, reports completeness with `status`,
and returns the rows in `ranking`.

### Public card-hour monitoring (development preview)

`task-submit --usage-monitor --json` provides per-user card usage for today,
the last 7 and the last 30 calendar days. An independent publisher combines
archived tasks with verified running allocations. Final records replace
provisional values. Unknown end times freeze instead of continuing to charge.
Cleanup archives completed tasks before removing them. Completed records are
imported incrementally into daily aggregates. Each sample overlays only live
allocations. Ordinary samples skip unchanged records. Directory changes trigger
metadata reconciliation. A five-minute content check catches same-timestamp edits.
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
Known conflicting UIDs are reported for review. Deploy the
updated daemon through the existing safe upgrade procedure to activate this
behavior for newly claimed tasks. The pto-btop protocol is unchanged.

The focused identity tests are included in `test_monitor*.py` and `test_usage*.py`.
`tests/test_monitor_identity.py` additionally exercises an ordinary submitter and
a real root daemon when run in an isolated root container. Ordinary-user runs
skip that case. It covers short tasks, nonzero exits, timeouts, termination and
startup recovery without NPU hardware or host services.

Setup installs the independent 30-second timer, enabled by default. Set
`USAGE_MONITOR_ENABLED=false` to disable it. Use the same IANA
`USAGE_MONITOR_TIMEZONE` on all nodes (default UTC). The existing daily-report
timezone and Feishu publisher remain separate. Only summaries are public.
The ledger stays private. Missing history and collector gaps are explicit.

See the [interface contract](task-submit-usage-monitor-api.md).
Validate with the usage Python tests and `bash tests/test_usage_install.sh`.
Use `python3 tests/benchmark_usage_monitor.py --history-tasks 50000 --done-files 1000`
for an isolated synthetic benchmark, including process startup and reconciliation.

### Archived server usage and Feishu daily reports

`task-submit --usage status` shows whether the independent collector is
enabled. `sudo task-submit --usage day --date YYYY-MM-DD` reads a local daily
report. The archive is administrator-only because it contains user sessions.
The collector archives completed task metadata and `wtmp` login sessions in
`state/usage-report/usage.sqlite3`. It does not query NPU devices. Card-hours
equal the task running interval within the day multiplied by assigned cards.
Login hours measure the union of known sessions, including idle time.
Local task, session, and collection records are retained for 30 days by
default (`USAGE_RETENTION_DAYS`, allowed range 7–90). SQLite reclaims deleted
pages automatically. Published daily summaries remain in Feishu.

The feature is **off by default**. Ask the administrator whether to enable it
before using the following settings in `config/taskqueue.conf`.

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
publisher timers. The daemon needs no restart. The publisher creates a usage
index, one index per server, and weekly documents containing multiple days.
Each Feishu day is one server-wide summary without usernames. Detailed user
records stay in the administrator-only local SQLite archive.
New documents are readable by members of the Feishu tenant who have the link.
It updates a date on retry and catches up after downtime. Credentials remain
in the 0600 Feishu config. The hub server writes a document ID to
`usage-index.json`, read by the performance tracker's report hub. Deploy a
tracker version with this integration before enabling publication.
