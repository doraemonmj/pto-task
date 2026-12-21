---
name: pto-task-operations
description: Use task-submit (pto-task) to run only the on-device stage of NPU jobs, pass allocated card IDs to workloads, and check task status and usage.
---

# Submit only the on-device stage

**Build, install dependencies, and prepare inputs before calling `task-submit`. Submit only the command that runs on the NPU.** Collect logs and summarize results after the job returns. If the entry point is a script, check what it launches so the card stays allocated only for the device work.

```bash
cmake --build build -j 8 &&
  task-submit --device auto --run './build/onboard_test --device "$TASK_DEVICE"'
```

Run hardware prechecks (`npu-smi`, DCMI, or ACL initialization) inside the same allocation as the test. If the runtime requires on-device JIT compilation, identify that step explicitly.

## Optional weight staging

On a host with `MEMORY_BUDGET` enabled, a workload using `task_staging` can
submit once with `--memory SIZE --prepare 'python replay.py prepare' --device auto --run 'python replay.py run --device "$TASK_DEVICE"'`.
Keep compilation outside this submission. The preparation command is CPU-only.
Publish the completed buffers with `ready_and_wait()` and map them with `attach()`
in the device command. Only the ready child queues for cards. Wait on the
parent ID for full cleanup. See the repository's `examples/staged_weights.py`.

## Use the allocated cards

- `--device auto` requests one card. Add `--device-num N` for multiple cards. The queue locks them and sets `TASK_DEVICE` to their physical IDs, for example `3` or `2,3`.
- A simple auto command such as `bash run.sh` gets `--device <IDs>` appended to the **wrapper**. Have the program that opens the NPU read `TASK_DEVICE`, or pass it the value using its supported flag, as in the example above. Keep the submitted command single-quoted so the job expands the variable.
- You can also use a placeholder such as `--npu-id {}`. The queue skips the extra argument when it sees the placeholder, `$TASK_DEVICE`, an existing device flag, or a command chain. A hardcoded `--device 0` stays `0` even when the queue assigns card 3.

## Common commands

- Inspect jobs with `task-submit --list`, `--status TASK_ID`, or `--log TASK_ID`. Use `--cancel TASK_ID` for a pending task and `--kill TASK_ID` for a running task.
- The default requested runtime is 300 seconds. Check the host cap and scheduling policy in `--list` before choosing `--max-time`; a positive host cap also applies to `--max-time 0`.
- Use `--device-usage TASK_ID` or `--stats` for usage. See `task-submit --help` for other options and the repository’s `GUIDE_ZH.md` for scheduling, device pools, and administration.
