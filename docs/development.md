# Development

Run commands from the repository root. See the [source map](../src/README.md)
for the client, daemon, scheduler and Python modules.

## Where changes belong

| Change | Location | What to check |
| --- | --- | --- |
| Commands and runtime modules | [`src/`](../src/) | Register new files in [`setup.sh`](../setup.sh) with their installed names and modes. Install dependencies before their callers. |
| Scheduling policies | [`src/schedulers/`](../src/schedulers/) | Use a lowercase policy name. Reserve leading underscores for shared code. |
| Installation and live updates | [`deploy/`](../deploy/) | Keep service and timer templates in [`systemd/`](../deploy/systemd/) and cron entries in [`cron/`](../deploy/cron/). Check custom installation paths. |
| Configuration and limits | [`config/`](../config/) | Update the defaults and [configuration reference](administration.md). Preserve host settings on upgrade. |
| Reusable updater | [`modules/repo_auto_update/`](../modules/repo_auto_update/) | Keep queue-specific activation in `deploy/`. The manifest path is [`update/rollout.json`](../update/rollout.json). |
| Tests and examples | [`tests/`](../tests/), [`examples/`](../examples/) | Use isolated queues and fake device interfaces. Put local state under `runtime/`. |
| Usage and operations | [`docs/`](./), [Chinese guide](../GUIDE_ZH.md), [client skill](../skills/pto-task-operations/SKILL.md) | Link new guides from the [homepage](../README.md). |

Keep the top level for installation, navigation and existing entry points.
The root shell links resolve to the scripts in `src/`. Older installed updaters
read [`pto-task.service`](../deploy/systemd/pto-task.service) from the checkout
root to detect live reload support. Keep the relative link there when moving
templates. The installer reads the templates directly from `deploy/systemd/`.

## Source checkout mode

The client, daemon and lock helper read `runtime/config/taskqueue.conf`
when run from a checkout. The commands below create the local directories
and copy the configuration template if it is missing.

```bash
mkdir -p runtime/config runtime/state runtime/logs runtime/tmp
cp -n config/default.conf runtime/config/taskqueue.conf
./task-submit.sh --help
```

Git ignores `runtime/`. The installer leaves these local files in place.
Staged jobs receive the Python API path automatically. For a standalone
import from this checkout, run `PYTHONPATH=src python3 -c 'import task_staging'`.

## Parallel local regression tests

From a Git checkout, run `python3 -B tests/run_local.py -j 5` as an ordinary
user. Use `-j 1` for serial execution. The runner copies tracked working files
into private temporary trees, including local edits and staged additions.
Stage new source and test files before running it. Ignored runtime data stays
in place. Each failure prints its output and makes the overall command fail.

Independent Python suites and staging cases run in parallel. The shell scripts
run sequentially in one worker because several use identical task IDs and
process cleanup checks the host's process table. Run one instance per host.
The runner invokes `test_layout.sh --layout-only` because it already discovers
the other suites that the standalone script runs. It also checks local Markdown
links and heading anchors. Run that check alone with
`python3 -B -m unittest discover -s tests -p 'test_docs.py'`.

With Bubblewrap (`bwrap`) and user namespaces available, the runner also tests
the root installer with a private `/etc`, isolated devices and a fake `systemctl`.
It reports this test as skipped on hosts without those capabilities. The local
runner leaves the automatic update verification procedure intact.

Python fixtures can import `SRC` and `REPO` from [`queue_paths`](../tests/queue_paths.py)
to locate runtime files and repository files respectively. To run one group,
use a pattern such as `python3 -B -m unittest discover -s tests -p 'test_monitor*.py'`.

The [update candidate checks](../tests/verify_update_candidate.sh) also run
on unprivileged hosts. Keep their coverage in sync when adding tests.
Submit tested changes through a pull request. See the [deployment procedure](deployment.md)
for the separate mainline release process.
