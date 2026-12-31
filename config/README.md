# Installed configuration

See [host settings](../docs/administration.md#host-settings) for common defaults.
The installer creates the following file if it is missing.

```text
/home/pypto-tools/pto-task/config/taskqueue.conf
```

The administrator-owned [submit-limits.toml](submit-limits.toml) beside this
file controls per-user submission rates and task counts. Limits start off.
When enabled, `max_pending` includes running jobs by default. Set
`include_running = false` globally or per user to count queued jobs only.
See [the configuration guide](../GUIDE_ZH.md#提交限流) for examples.

The administrator-owned [aic-frequencies.conf](aic-frequencies.conf) lists
discrete AI Core MHz levels for `--freq`, for example `1500,1550`. Keep an
empty file to disable the option. The CLI and daemon read changes on each
request and device acquisition. Existing jobs keep their settings. Jobs
without `--freq` always use the normal driver policy.
Optionally add a single `users=alice,bob` line to restrict frequency selection.
Omit the line to allow every account, or leave `users=` empty to allow none.
The CLI uses the calling UID and the daemon checks the claimed task owner.
The restriction applies only to explicit requests. Any pending restore is
handled under the next allocation even if the policy has since been disabled.

It also creates `pypto-env.conf` in the same directory. That file configures
the paths reported and exported by `pypto-setup`; like `taskqueue.conf`, it is
host-local and preserved across updates. Users can override it with exported
environment variables or `~/.config/pypto-env.conf`.

It is local machine configuration and is never copied or overwritten during an
update. Set `MAX_CONCURRENT`, `MAX_TIME_HARD_CAP`, `KILL_GRACE`, and
`AVAILABLE_DEVICES` there. `TASK_EXECUTION_MODE` defaults to `HwHiAiUser`: a
task keeps its submitting user's UID and gains the `HwHiAiUser` NPU group. Set
it to `root` only for a fully trusted queue; every submitted command will then
run with root privileges. `STATE_DIR` and `LOGS_DIR` normally remain the paths
written by the installer.

`SCHEDULER_MODE` selects a root-managed scheduler module. `backfill` is the
default and preserves the historical behavior: a blocked task is skipped so
later runnable tasks may use otherwise idle resources.
`pool_aware_reservation` prevents multi-device starvation by stopping younger
device jobs when the oldest
satisfiable multi-device request is waiting for cards. Its effective
`DEVICE_POOL` is protected while released cards accumulate; younger jobs may
still use enough free devices outside that range, including disjoint pools from
other repositories' `task-submit.conf` files. Device-free work may continue
while a concurrency slot is reserved. `POOL_AWARE_RESERVATION_MIN_DEVICES`
controls the minimum reservation size and defaults to `2`. Unknown modes and
invalid module settings are rejected instead of silently falling back. The
mode is read when the daemon starts; change it only while the queue is idle,
then restart the service.

The two policies share `app/schedulers/_core.sh`, which sources
`app/schedulers/_priority.sh` for the priority ledger. The core owns queue
ordering, host admission, allocation validation, and atomic execution;
selectable API-v2 modules only return scheduling decisions. `SCHEDULER_MODE` is
a safe lowercase identifier resolved to a root-managed
`app/schedulers/<mode>.sh`, not an arbitrary path. A new module in [`src/schedulers/`](../src/schedulers/) is
installed automatically by `setup.sh`. The leading-underscore files cannot be
selected as policies.

`DEVICE_GROUPS` describes which cards share a communication domain (HCCS plane)
on this host, as semicolon-separated groups of comma-separated card ids, for
example `DEVICE_GROUPS="0,1;2,3"`. It is per-machine hardware truth, so it
belongs here rather than in a repository's `task-submit.conf`, which travels to
hosts with a different topology. A card may appear in at most one group, and a
card left out of every group is treated as sharing a plane with nothing else, so
it can only ever satisfy a single-card request.

Empty is the default and means the topology is unknown, which is not the same as
every card sharing one plane: a host that really is single-plane declares that
with one all-inclusive group. A repository that has not opted in is unaffected
by an empty value, but a repository that opted in has its multi-card requests
refused until the host declares its groups, because guessing "fully connected"
is wrong exactly on the multi-plane hosts the constraint exists for, and being
wrong there costs a card until the platform resets it.

A repository opts in per task with `DEVICE_GROUP_AFFINITY=1` in its
`task-submit.conf`. Every multi-card task from that repository is then confined
to one group: `--device auto --device-num N` is allocated from a single group
that has `N` free cards and otherwise waits, while an explicit `--device` list
or a `DEVICE_SEQ_N` sequence that spans groups is refused at submission. The
scheduler core, not the selected policy, owns this rule, and it revalidates the
devices immediately before locking them, so no policy can allocate across
planes. `--ignore-group-affinity` (or `TASKQUEUE_IGNORE_GROUP_AFFINITY=1`) turns
the constraint off for loads that genuinely cross planes, such as pure HCCL
collectives with `HCCL_INTRA_ROCE_ENABLE=1`. The rule exists because pypto and
simpler build their data plane on ACL VMM Fabric handles, which cannot be
established across planes: the collective does not return an error, it hangs,
and the cards stay unusable until the platform resets them out of band.

For scheduling-only partitions, a repository can put semicolon-separated pools
in its existing `DEVICE_WHITELIST`, for example
`DEVICE_WHITELIST="0,1,2,3;4,5,6,7"`. A comma-only whitelist retains its old
behavior. With semicolons, an auto four-card request takes all four cards from
one available pool; two partially free pools are never combined. Each pool is
intersected with the global auto list and the repository blacklist. A request
larger than every effective pool fails at submission; a pool with enough total
cards but too few currently free cards makes the request wait. Explicit card
lists and `DEVICE_SEQ_N` must also fit in one pool. A card may occur in only
one pool. `--ignore-whitelist` is refused for grouped whitelists, so it cannot
disable the boundary. This policy is independent of `DEVICE_GROUPS`; when both
are active, a request must fit within both one logical pool and one hardware
group. The scheduler checks the boundary again immediately before locking.

`MAX_CONCURRENT_8_CARD_TASKS` defaults to `0`, which preserves the historical
scheduler behavior. Set it to `1` only in a host's local configuration when
that server should keep additional eight-card jobs pending without blocking
later smaller jobs. Automatic updates preserve the local configuration and do
not enable this policy elsewhere.

`USAGE_SAMPLING_ENABLED` defaults to `false`. Set it to `true` and reload
the daemon to enable [sampling inside allocated device jobs](../docs/monitoring.md#npu-usage-statistics).
The standalone sampling timer is retired.

Automatic updates default to off. Pass `--enable-auto-update` on each manual
deployment to enable polling. The installer preserves `config/repo-auto-update.env`.
The shipped `update/rollout.json` also sets `enabled` to `false`. Until maintainers
enable rollout, polling hosts skip deployment. Once enabled, each poll selects
the latest commit on `REPO_AUTO_UPDATE_BRANCH` (default `main`). Tracking only
accepts fast-forwards. The manifest can also pin a specific commit. Candidate tests
run as `REPO_AUTO_UPDATE_TEST_USER` before the verified commit is installed.
Optional `REPO_AUTO_UPDATE_FETCH_USER` and
`REPO_AUTO_UPDATE_FETCH_ALL_PROXY` settings support hosts where the root service
has no direct repository egress.

For a source checkout, put equivalent local configuration in the ignored
`runtime/config/taskqueue.conf`; source execution uses `runtime/state` and
`runtime/logs` by default.


Card-hour monitoring uses `USAGE_MONITOR_ENABLED=true` and
`USAGE_MONITOR_TIMEZONE="UTC"` by default. It publishes only task accounting
summaries through `task-submit --usage-monitor --json` every 30 seconds.
Set the same timezone on all hosts; daily report settings remain independent.
Disable the timer with `USAGE_MONITOR_ENABLED=false` and rerun setup.
