# NPU TaskQueue

Refer to [the development guide](docs/development.md) for file placement,
source checkout paths and the local test workflow.

## Development and deployment

- Test locally in isolated queues. Parallelize independent tests. Run fixtures
  that reuse process markers sequentially because they share the host's process table.
- Merge tested changes through a pull request into `pypto-tools/npu-taskqueue:main`
  first. A merge alone does not authorize a server rollout.
- For every host and every installation path, deploy only commits from the
  canonical `main` branch. This includes hotfixes, offline bundles, automatic
  updates and rollbacks. Never deploy a fork, PR head, local patch or dirty tree.
- Fetch the canonical branch, record one full commit ID for the batch and use
  that exact revision on all hosts. Verify both the installed client and the
  running daemon against it. Stop the rollout on a mismatch.
- See [Install and update](docs/deployment.md) and
  [管理员部署](GUIDE_ZH.md#管理员部署) for the operator procedure.
