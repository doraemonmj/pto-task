# NPU TaskQueue

[中文使用指南](GUIDE_ZH.md) · [Command reference](docs/usage.md) · [Installation](docs/deployment.md) · [Development](docs/development.md)

NPU TaskQueue schedules jobs on a shared Ascend host. It assigns and locks
devices for each job, runs the command as the submitting user by default and
releases the devices when the job finishes. `task-submit` and `pto-task` are
two names for the same client.

## Usage

On a host with the queue installed, check the queue and run a job on the
next available device.

```bash
task-submit --list
task-submit --device auto --run 'python train.py --device "$TASK_DEVICE"'
```

Single quotes let the job shell expand `$TASK_DEVICE` after allocation.
Use `--device-num 2` with `--device auto` for a pair of cards. Omit
`--device` for CPU work. The default limits are 600 seconds in the queue
and 300 seconds of execution.

To submit in the background, omit `--run` and save the returned task ID.

```bash
id=$(task-submit --device auto 'python train.py --device "$TASK_DEVICE"')
task-submit --status "$id"
task-submit --why "$id"
task-submit --log "$id"
```

| I want to… | Guide |
| --- | --- |
| Run a job | [Commands and timeouts](docs/usage.md) · [Interactive mode](docs/interactive-mode.md) · [Docker](docs/usage.md#develop-without-holding-cards) |
| Prepare data before allocation | [Staged workloads](docs/usage.md#stage-weights-before-requesting-devices) · [Python example](examples/staged_weights.py) |
| Manage a shared host | [Configuration](docs/administration.md) · [Submission limits](docs/administration.md#submission-limits) · [Priority queue](docs/administration.md#priority-queue) |
| Inspect usage | [Statistics and reports](docs/monitoring.md) · [Queue API](docs/task-submit-monitor-api.md) · [Card-hour API](docs/task-submit-usage-monitor-api.md) |
| Diagnose a problem | [Submission and update errors](docs/usage.md#submission-and-update-errors) · [中文排错指南](GUIDE_ZH.md#提交与更新排错) |

## Install and update

On shared hosts, [review NPU access permissions](docs/administration.md#shared-host-permissions)
before deployment. Users with direct device access can bypass the queue.

Deploy only a verified commit from **`pypto-tools/npu-taskqueue:main`**.
Follow the [installation procedure](docs/deployment.md) to prepare a clean
checkout, record the full commit ID and verify the client and daemon on
each host. A merge alone does not authorize deployment.

- [`deploy.sh`](deploy.sh) installs, activates and verifies the service.
- [`setup.sh`](setup.sh) installs files without starting or restarting the main daemon.
- [Automatic updates](docs/deployment.md#automatic-updates) are off by default.

## Repository layout

| Directory | Contents |
| --- | --- |
| [`src/`](src/) | [Client](src/task-submit.sh), [daemon](src/task-daemon.sh), [schedulers](src/schedulers/) and [runtime modules](src/README.md) |
| [`deploy/`](deploy/) | Live reload and update scripts, [systemd units](deploy/systemd/) and [cron template](deploy/cron/) |
| [`config/`](config/) | Host defaults, policy templates and configuration examples |
| [`modules/`](modules/) and [`update/`](update/) | Reusable updater and rollout manifest |
| [`docs/`](docs/), [`examples/`](examples/) and [`skills/`](skills/) | Guides, example workloads and the instructions printed by `task-submit --skill` |
| [`tests/`](tests/) | Isolated queue tests and update verification |

Run `python3 -B tests/run_local.py -j 5` as an ordinary user for local CPU
tests. See [development and testing](docs/development.md) for source checkout
paths and the test workflow.
