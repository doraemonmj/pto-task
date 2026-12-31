# Queue implementation

The [client](task-submit.sh) records a job in `state/pending/`.
The [daemon](task-daemon.sh) asks the scheduler for a decision, claims the job
in `state/running/` and starts it under the configured identity. Completed
records move to `state/done/` before archival.

| Area | Source files |
| --- | --- |
| Submission and limits | [client](task-submit.sh), [limits](submit_limits.py), [errors](queue_errors.py), [environment](pypto-setup.sh) |
| Task records | [identifiers](task_ids.py), [ownership](task_identity.py), [history](task_history.py) |
| Dispatch | [daemon](task-daemon.sh), [scheduler core](schedulers/_core.sh), [policies](schedulers/), [priority grants](priority_boost.py), [daemon logging](daemon_log.py) |
| Device execution | [locks](npu_lock.sh), [frequency](aic_frequency.py), [sampling](device_usage.py) |
| Staged workloads | [commands](staging.py), [worker](staging_worker.py), [scheduling](staging_scheduler.py), [workload API](task_staging.py) |
| Containers | [job runner](task_docker.py), [development sessions](task_dev.py), [in-container client](task_dev_client.py) |
| Queue inspection | [listing](queue_list.py), [wait reasons](queue_wait.py), [snapshots](monitor.py) |
| Accounting | [statistics](pto-task-stats.sh), [card-hours](usage_monitor.py), [reports](usage_report.py) |

The installer keeps these files together in `app/` so isolated Python
entry points can import their siblings. For local configuration and tests,
see the [development guide](../docs/development.md).

## Scheduler module architecture

Scheduling uses a shared planning core plus independently selectable policy
modules. [`schedulers/_core.sh`](schedulers/_core.sh) owns pending-queue ordering, the per-task
resource snapshot, host admission limits, decision validation, and the final
call into the daemon's atomic claim/start path. It sources
[`schedulers/_priority.sh`](schedulers/_priority.sh) for the head-of-queue grants. With
`PRIORITY_AGING_SECONDS=0` the pending order is plain FIFO. A policy such as
`backfill.sh` or `pool_aware_reservation.sh` may only return `start`, `defer`,
or `stop` through the core decision helpers. The daemon moves queue files and
launches processes.
Every `start` is revalidated immediately before claim, including device count,
effective auto pool, current occupancy, and concurrency caps.

Policy modules implement API version 2, declare a matching
`SCHEDULER_MODULE_NAME`, and provide `scheduler_consider_task`. Optional hooks
are `scheduler_validate_config`, `scheduler_begin_tick`,
`scheduler_end_tick`, and `scheduler_task_started`. A device wait is reported
as `defer` with reason `device_in_use`, `no_free_device`, or
`reservation_created` to allow same-tick priority backfill. Safe lowercase identifiers
are resolved to root-managed `app/schedulers/<mode>.sh` files, so adding a policy
does not require changing a daemon-side name list. `setup.sh` installs all
repository scheduler files. The leading-underscore files (`_core.sh`,
`_priority.sh`) cannot be selected as a mode. Installed scheduler files and
their directory must remain root-owned and not group/world-writable.

## Staging lifecycle

[`staging.py`](staging.py) handles client commands and dispatches daemon operations. The daemon
advances parents in [`staging_scheduler.py`](staging_scheduler.py) before each device scheduling pass.
Only a validated, ready child enters the ordinary pending queue. The device
scheduler rechecks the handoff at claim time in a separate process that can
drop privileges.

- [`staging_store.py`](staging_store.py) owns queue paths, record recovery, allowed transitions and
  the pending definition shared by cancellation and submission limits.
- [`staging_worker.py`](staging_worker.py) manages the preparation process, manifest validation and
  reader leases. Releasing a device and retiring the last reader are separate
  events. The memory reservation lasts through worker cleanup.
- [`staging_preload.py`](staging_preload.py) uses the scheduler's priority and aging order to
  select parents for preparation. `admission_ranks` accepts a replacement
  for the `by_position` predictor. Memory and concurrency checks still apply.
- [`task_staging.py`](task_staging.py) is the standalone Python API for workloads.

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
