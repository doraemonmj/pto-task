# Repository Auto Update Module

This directory is self-contained and may be copied into another tool. It
provides repository polling, a strict rollout manifest, commit de-duplication,
branch ancestry checks, locking, unprivileged verification, deployment, and
installed-version markers. It deliberately contains no tool-specific
installation logic.

The adopting tool supplies:

1. A root-owned configuration based on `example.env`.
   Repository fetches run as root by default. Hosts whose root service has no
   direct egress may set `REPO_AUTO_UPDATE_FETCH_USER` and
   `REPO_AUTO_UPDATE_FETCH_ALL_PROXY`; the proxy URL should not contain a
   credential because the configuration is intentionally non-secret.
2. An executable adapter. The module calls it as an unprivileged user for
   verification, then as root for application:

   ```text
   adapter CHECKOUT TARGET SCRATCH_DIR
   ```

   Use separate paths for `REPO_AUTO_UPDATE_VERIFY` and
   `REPO_AUTO_UPDATE_APPLY` when the two operations need different programs.
3. A repository manifest with schema:

   ```json
   {"schema":1,"enabled":false,"target":"","track_branch":true,
    "activation":"automatic","sequence":2,"allow_rollback":false}
   ```

Copy `updater.sh`, `manifest.py`, and the two systemd templates together.
The host installer controls timer activation. The example manifest pauses
deployment even when polling is active. Set `enabled` to `true` to resume
rollout on hosts that have opted in.

| `enabled` | `track_branch` | `target` | Result |
| --- | --- | --- | --- |
| `false` | either | valid for mode | Pause rollout |
| `true` | `true` | empty | Follow the fetched branch tip |
| `true` | `false` or omitted | empty | Poll without deploying |
| `true` | `false` or omitted | full commit ID | Verify and apply that commit |

Tracking resolves the remote branch once per poll. The manifest, verification
and installation use the same commit. The sequence must be positive and may
stay constant for fast-forwards. The updater rejects older sequences, missing
ancestry and rewritten history. Older clients ignore `track_branch` and see
an empty target, so existing installations need a manual upgrade to track.

For a pin, choose a commit reachable from the configured branch and increase
`sequence` when changing targets. Only a pin may set `allow_rollback` to
`true` to deploy an older commit. The apply adapter receives that decision
in `REPO_AUTO_UPDATE_ALLOW_ROLLBACK` so it can recheck the installed version
under its installation lock. An apply exit code of 75 defers deployment and
preserves both installed markers. The next poll resolves the target again.

The adopting adapter and installer must be safe inside the service's
`ProtectSystem=strict` sandbox. List every mutable production path in
`ReadWritePaths`, but do not grant broad access merely to refresh an unchanged
global entrypoint. Prefer an idempotent installer that skips an existing correct
symlink such as `/usr/local/bin/tool -> /opt/tool/app/bin/tool`.

Successful application writes `installed-revision` and `installed-sequence`
below the configured state directory only after the adapter has deployed and
handled activation of the target successfully.
