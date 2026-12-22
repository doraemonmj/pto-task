---
name: pto-task-operations
description: Use task-submit (pto-task) to minimize NPU allocation time, reuse pinned weights and stage data in host memory.
---

# Reserve cards only for device work

Install dependencies, build and prepare inputs **before** requesting cards.
Check wrappers and submit only the step that needs the NPU. Run hardware checks
(`npu-smi`, DCMI, ACL) in the same allocation as the test. Collect results **after** releasing the cards.

- Avoid `/tmp` for job data. Use a per-job directory on a data disk with enough space. Set `TMPDIR` there if needed.
- Release unused host and device memory promptly. Close mappings after the last read and stop this job's idle workers.
- On success, failure or cancellation, remove only this job's disposable files after their last use. Keep results, shared caches and other users' data.

## Ordinary job

```bash
task-submit --device auto --run 'python test.py --device "$TASK_DEVICE"'
```

Add `--device-num N` for multiple cards. Pass `TASK_DEVICE` through wrappers to the program that opens the devices. Avoid hardcoded IDs.

## Optional weight staging

Check `command -v pto-filepin && pto-filepin list` on the execution host first.
If the revision, shards and layout match, load directly from the published path.
`job.stage_file()` would duplicate the weights in RAM. Never unpin shared weights without authorization.

Check available RAM and the shared budget with `task-submit --list`. `MEMORY_BUDGET=0` disables staging. Request peak additional RAM, including temporary copies. Requests above the total budget fail. Others wait for space without holding a card.

One submission creates one CPU parent and at most one device child. Never nest submissions.

```bash
task-submit --memory 80GiB --prepare 'python replay.py prepare' \
  --device auto --run 'python replay.py run --device "$TASK_DEVICE"'
```

Use `import task_staging as job` in both modes.

1. **prepare** runs without NPU access. For unpinned weights, call `job.ready_and_wait({"buffers": {"weights": w}})` inside `with job.stage_file(path) as w:`. For packed data, write directly into `job.shared_buffer()` and keep the mapping open through the wait.
2. **run** uploads inside `with job.attach(job.manifest()["buffers"]["weights"]) as buf:`. Wait for the transfer to finish before exiting the block.

Without `--run`, use `--wait PARENT_ID` to include cleanup. See `examples/staged_weights.py`.

## Job controls

- Check `--list` for host limits. `--max-time` defaults to 300 seconds. Setting it to 0 still respects the host cap.
- Use `--status ID` or `--log ID` to inspect a job, `--cancel ID` while queued and `--kill ID` once running.
