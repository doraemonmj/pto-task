---
name: pto-task-operations
description: Use task-submit (pto-task) for NPU jobs, pto-filepin reuse, CPU-only weight staging with --prepare and --memory, device allocation, job status and usage.
---

# Choose the submission mode

Compile and install dependencies before submission. Inspect wrappers so that only
device work occupies cards. Collect results after the job returns.

- **Ordinary job** — prepare inputs first, then submit the device command.
- **Staged job** — if weights must stay in host memory while waiting for cards,
  read `task-submit --skill staging` for the host budget and the two entry points.

```bash
cmake --build build -j 8 &&
  task-submit --device auto --run './build/onboard_test --device "$TASK_DEVICE"'
```

Run hardware prechecks (`npu-smi`, DCMI, or ACL initialization) inside the same allocation as the test. If the runtime requires on-device JIT compilation, identify that step explicitly.

**Omit `--freq` by default**, including for benchmarks, profiling, debugging and CI.
Only use it when the user explicitly requests a frequency. Check the allowed MHz
values with `task-submit --list` and use the requested value only. Never carry a
frequency over to unrelated jobs or retry a rejected request at a different clock.

## Managed development containers

On a host with managed Docker and a provisioned workspace, open
`task-submit --dev IMAGE` for a CPU shell outside the queue. Work under
`/workspace`. Submit the hardware command from there with
`task-submit --device auto --run 'python test.py'`. The queue starts
a separate container using that image and the same workspace. Keep the
virtual environment in the workspace and use its interpreter explicitly.
The job releases its cards after cleanup and the development shell stays open.
Disconnecting the `--run` client cancels that job. Each host UID gets one
independent development session with no idle deadline. For long-lived work,
run the development client in `tmux` on the host and detach the terminal.

## Optional weight staging

**Check for resident weights on the execution host before loading or copying.**
Run `command -v pto-filepin && pto-filepin list` outside the device job.
Check the published path against the required model revision, index, shards and
layout. A group name alone cannot establish a match.

- If the loader can read the matching group directly, use its published path
  in an ordinary job. Avoid a second pin or `job.stage_file()` on that path.
  The latter copies the full input into a new memfd. Filepin saves a host
  copy only when reused directly. The NPU still needs its device transfer.
- If packing is required, read the resident files in the CPU parent and write
  the packed output directly into `job.shared_buffer()` when possible. Keep
  the mapping open through `ready_and_wait()`. A file path alone cannot be
  published as a staging buffer.
- If the tool or mount is unavailable, or the group is incomplete, use a
  verified source. Do not pin or release shared groups without authorization.

Check `task-submit --list` for the staging budget and available host memory.
The budget is shared by all parents. Staging defaults to enabled unless
`MEMORY_BUDGET=0`. Set `--memory` to the peak additional host memory needed,
including any simultaneous snapshots, packed outputs and temporary buffers.
If one job exceeds the total, submission fails. If it only exceeds the
remaining budget, it waits without a card. The scheduler totals reservations
and does not check live free memory. Never understate the request to fit.
If the peak is too large, reuse the published weights directly, reduce
temporary copies or choose a host with enough budget and available RAM.
Compile and install dependencies first.

One submission creates **one CPU parent and at most one device child**.
`--device-num N` assigns N cards to that same child. Never submit a nested job.

```bash
task-submit --memory 80GiB --prepare 'python replay.py prepare' \
  --device auto --run 'python replay.py run --device "$TASK_DEVICE"'
```

Implement both modes in `replay.py` using `import task_staging as job`.

1. **prepare** runs without a card. Do not query or initialize the NPU.
   For an unpinned file, inside `with job.stage_file(path) as weights:`, call
   `job.ready_and_wait({"buffers": {"weights": weights}})`. This queues the
   child and keeps the weights alive. Exiting early fails the job.
2. **run** receives the allocated device IDs in `TASK_DEVICE`. Use
   `with job.attach(job.manifest()["buffers"]["weights"]) as buf:`,
   upload from `buf` and wait for the upload to finish before leaving the block.

Without `--run` the command returns the parent ID. Use `--status ID` to see
both stages and `--wait ID` on the parent to include cleanup. Use `--cancel ID`
before device claim and `--kill ID` afterwards. See `examples/staged_weights.py`
in the source repository.

## Use the allocated cards

- `--device auto` requests one card. Add `--device-num N` for multiple cards. The queue locks them and sets `TASK_DEVICE` to their physical IDs, for example `3` or `2,3`.
- A simple auto command such as `bash run.sh` gets `--device <IDs>` appended to the **wrapper**. Have the program that opens the NPU read `TASK_DEVICE`, or pass it the value using its supported flag, as in the example above. Keep the submitted command single-quoted so the job expands the variable.
- You can also use a placeholder such as `--npu-id {}`. The queue skips the extra argument when it sees the placeholder, `$TASK_DEVICE`, an existing device flag, or a command chain. A hardcoded `--device 0` stays `0` even when the queue assigns card 3.

## Common commands

- Use `task-submit --why TASK_ID` for the latest scheduling decision. Copy the full ID. A stale snapshot cannot explain a current wait.
- The list details the first five pending jobs and shows three completions. Use `task-submit --list --all` to expand pending jobs and see up to 20 completions.
- Inspect jobs with `task-submit --list`, `--status TASK_ID`, or `--log TASK_ID`. Use `--cancel TASK_ID` for a pending task and `--kill TASK_ID` for a running task.
- The default requested runtime is 300 seconds. Check the host cap and scheduling policy in `--list` before choosing `--max-time`; a positive host cap also applies to `--max-time 0`.
- Use `--device-usage TASK_ID` or `--stats` for usage. See `task-submit --help` for other options and the repository’s `GUIDE_ZH.md` for scheduling, device pools, and administration.
