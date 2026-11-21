# Execsnap prototype

## Production single-host deployment (in progress)

The CRIU engine is being promoted into a single-host service before any
distributed-cluster work begins. `execsnap_service.py` supplies the control
plane: a loopback-only authenticated HTTP API, a SQLite operation ledger that
survives restarts, a single-owner store lock, rotating structured logs, and
health/readiness endpoints. The service currently exposes asynchronous
operations (`verify`, `fsck`, `checkpoint`, `restore`, `branch`, and `stop`).
Every accepted operation receives a durable ID and is serialized through the
single worker. Poll `GET /v1/operations/<id>` for its result. Checkpoint and
restore naturally remain workload- and kernel-dependent because CRIU is.

For any mutating request, send an `Idempotency-Key` header (1-128 letters,
digits, `_`, or `-`). Repeating the same key and request returns the original
operation instead of submitting another checkpoint, restore, branch, or stop.
Reusing a key for different request data is rejected.

Use the `prune_operations` API operation to manage the SQLite control-plane
ledger. It is a dry run unless `"apply": true` is supplied and removes only
old succeeded/failed operation records; it never deletes snapshots, objects,
deltas, workspaces, or backups. For example:

```json
{"kind":"prune_operations","retain_days":30,"apply":false}
```

Snapshot deletion and immutable-object garbage collection are separate,
explicit CLI maintenance operations. Both dry-run by default. A snapshot with
branch or incremental-delta dependents cannot be deleted. After deleting only
unneeded leaf snapshot references, inspect `gc` output and rerun with `--apply`
to remove unreferenced verified objects:

```bash
python3 execsnap.py delete-snapshot obsolete-release
python3 execsnap.py delete-snapshot obsolete-release --apply
python3 execsnap.py gc
python3 execsnap.py gc --apply
```

`GET /healthz` is unauthenticated for a local load balancer. Authenticated
`GET /readyz` checks that CRIU exists and that the store can create and fsync a
file. Authenticated `GET /metrics` emits Prometheus text metrics for durable
operation states and the store filesystem's capacity. Do not expose any of
these endpoints directly to the internet; the service only accepts loopback
binds, so place a hardened TLS reverse proxy in front of it.

### Offline disaster-recovery backup

Stop the ExecSnap service, then run the backup tool. It acquires the same
single-owner store lock, runs `fsck`, and refuses a corrupt store. A new
compressed archive is written atomically with a manifest of every backed-up
file and its hash. It backs up immutable engine data (`refs`, `objects`,
`files`, and `deltas`), not transient operation logs, runtime PIDs, or live
workspaces.

```bash
sudo EXECSNAP_STORE=/var/lib/execsnap python3 backup_store.py /srv/backups/execsnap-$(date +%F).tar.gz
```

Restore only into a new, empty store path. The restore command rejects unsafe
archive paths, links, unexpected files, and any byte or hash that differs from
the signed-in-manifest data before atomically publishing the recovered store.

```bash
sudo python3 restore_backup.py /srv/backups/execsnap-2026-11-21.tar.gz /var/lib/execsnap-restored
sudo EXECSNAP_STORE=/var/lib/execsnap-restored python3 execsnap.py fsck
```

The GitHub Actions workflow runs the portable unit suite on supported Linux
Python versions for every pull request and commit to `main`. Live CRIU restore
tests still need a privileged Linux runner and are not claimed by that CI job.
The separately triggered `Privileged CRIU integration` workflow runs those
tests only on a disposable self-hosted runner carrying the `execsnap-criu`
label. See [deploy/OPERATIONS.md](deploy/OPERATIONS.md) for host setup,
security boundaries, backup/restore, and incident response.

The service must remain loopback-only. Use the provided
[`deploy/nginx-execsnap.conf.example`](deploy/nginx-execsnap.conf.example) to
terminate TLS, limit abusive traffic, and optionally require client
certificates before requests reach the bearer-token API.

For the final deployment gate on the actual Linux CRIU host, run
[`deploy/validate_host.sh`](deploy/validate_host.sh), followed by its `--full`
mode before admitting workloads.

For automated offline backups, install
`deploy/execsnap-backup.service` and `deploy/execsnap-backup.timer`; the full
setup and recovery expectations are in `deploy/OPERATIONS.md`.

## Installation and releases

ExecSnap is packaged as a Python project for controlled installation. On the
Linux host, install a pinned released wheel rather than copying individual
scripts: `python3 -m pip install execsnap-0.1.0-py3-none-any.whl`. This
installs `execsnap`, `execsnap-service`, `execsnap-backup`, and
`execsnap-restore` commands. The release workflow builds distributable
artifacts on version-tag pushes such as `v0.1.0`; publishing them to a package
registry is intentionally a separate, credentialed release decision.

For a Linux host, create a dedicated `execsnap` account, make the store owned
by that account, and create `/etc/execsnap/api.token` containing a random token
of at least 32 characters with mode `0600`. Deploy
`deploy/execsnap.service`, then put TLS, network access control, and rate
limits at a local reverse proxy. The daemon refuses to bind to a non-loopback
address itself. Set the environment variables in
`deploy/execsnap.env.example` through systemd before starting it.

Use `python3 execsnap.py inspect base` to view verified snapshot metadata, file hashes, and byte counts. Use `python3 execsnap.py fsck` to audit all stored objects and references. The audit reports malformed references, missing objects, corruption, and unreferenced objects without deleting anything. Integrity errors produce a nonzero exit status. Run the audit while the store is idle; it is not a transactional view of concurrent writers.

Run `sudo python3 execsnap.py doctor` on Linux before checkpointing. It checks CRIU availability and kernel prerequisites. A passing check does not guarantee that a particular workload is supported.

Dump and restore diagnostics are retained in `.execsnap/operations/`. Restore gives CRIU private writable image files. On hosts where Python exposes Linux FICLONE and the filesystem accepts it, these files initially share disk blocks with the stored images. Other hosts copy the file contents. The restored PID is recorded in the operation directory's `pid` file. Operation directories are retained for diagnosis and require manual cleanup after their restored processes have stopped.

Content-addressed CRIU checkpoints for Linux processes. ExecSnap is a functional prototype: the checkpoint, restore, incremental-delta, verification, workspace, and branching workflows are implemented and covered by tests. Branching creates another reference to the same frozen state; it does not duplicate a running process. `diff` reports added, removed, and changed CRIU image files and total byte counts. It does not interpret application variables or memory pages.

References are published as complete files using an atomic hard link, and duplicate names fail without overwriting existing references. The store must be on one filesystem with hard-link support. This protects readers from partial JSON publication; full power-loss durability is not guaranteed. Branching validates the source snapshot and records its parent name. Failed dumps publish no reference; diagnostic operation directories are retained.

Requires Linux, Python 3.9+, CRIU, and sufficient permissions for CRIU dump and restore. Run in a disposable VM first. Snapshot references and images live under `.execsnap/` (or `EXECSNAP_STORE`).

To include an application data directory, use `checkpoint PID base --files /absolute/path/to/data`. Its files are captured into a separate content-addressed object; `diff` includes file changes and `fsck` validates the object. `checkout base /new/empty/path` materializes it at a new path and refuses to overwrite an existing directory. Point the restored workload at that path through your own configuration. CRIU restore does not automatically remap absolute file paths, and copying a directory while a process writes to it does not guarantee a consistent filesystem snapshot. Quiesce writes before capture. This is a full copy, not copy-on-write.

New filesystem objects use a versioned `v2-` hash that includes empty directories and Unix permission bits as well as file paths and contents. Existing filesystem objects with 64-character hashes remain readable. `diff` lists file changes; it does not list empty-directory or permission-only changes, though those changes affect object identity and `fsck` verification.

```bash
python3 execsnap.py run --checkpointable demo -- python3 examples/memory_worker.py /tmp/state.json
python3 execsnap.py checkpoint-run demo base
python3 execsnap.py run --isolated isolated-demo -- python3 examples/memory_worker.py /tmp/state.json
python3 execsnap.py checkpoint <pid-from-run> base
python3 execsnap.py list
python3 execsnap.py branch base experiment
python3 execsnap.py diff base experiment
python3 execsnap.py verify base
python3 execsnap.py restore experiment
python3 execsnap.py status
python3 execsnap.py stop demo
```

Run store tests with `python3 -m unittest discover -s tests`. Restore checks snapshot integrity before invoking CRIU.

Checkpoint publication requires a nonempty CRIU inventory image. Existing objects are checked before reuse, and restore verifies its private copy before invoking CRIU. Image symlinks and special files are rejected during hashing. These checks establish byte integrity, not semantic correctness of CRIU images or workload compatibility. `diff` also verifies both snapshots before reporting changes.

On a Linux test VM with CRIU installed, run the real integration test:

```bash
sudo python3 tests/linux_smoke.py
```

It creates its own finite worker, checkpoints memory, lets the original advance, stops that worker, then restores the checkpoint. Success requires the random token to survive, the counter to rewind, and execution to progress. It also verifies the original snapshot after restore. Temporary artifacts and CRIU diagnostics are retained at the printed path. The restored worker exits automatically within 20 seconds. This integration test has not yet been validated on a Linux host; the portable unit tests use a simulated CRIU backend.

`run` launches a process in a new session and logs output to `.execsnap/logs/`; it does not create a container. Stop the original process before restoring to avoid PID or port conflicts. Restore may fail when original PIDs, namespaces, sockets, or files conflict with the current host. The prototype does not isolate workloads, virtualize network connections, copy filesystem state, or promise fast restore. CRIU leaves the original process running during checkpoint. CRIU images may contain secrets; protect the store accordingly.

`run --isolated NAME -- COMMAND` uses Linux `unshare` to create mount, PID, and network namespaces and a private `/proc`. It is a sandbox mode: on the current EC2/CRIU configuration, nested PID namespaces cannot be checkpointed. The network namespace starts disconnected. Root launches avoid a user namespace because hardened cloud images commonly disable unprivileged user namespaces.

`run --checkpointable NAME -- COMMAND` is the CRIU-compatible execution mode. It records the workload PID and works with `checkpoint-run NAME SNAPSHOT`; it intentionally does not create a nested PID namespace. Cgroup limits can be requested with `--memory-max`, `--pids-max`, and `--cpu-max`, and require a writable cgroup v2 hierarchy (normally root). This mode is the supported path for the end-to-end run, checkpoint, restore, and branch workflow.

`restore NAME --sandbox` restores an image inside a fresh PID and mount namespace, avoiding host PID collisions. `branch-run SOURCE NAME` uses that sandboxed restore path and records the returned host PID as a managed run. This is the basis for concurrent branches; it is Linux/CRIU dependent and must be validated on the target kernel. `status` reports recorded runs, and `stop NAME` sends `SIGTERM` only to that run's recorded workload PID.

For a snapshot captured with `--files`, `workspace SNAPSHOT NAME` creates a private writable directory using the same per-file clone or copy policy as restore. Its workspace.json records how many files used each method. After `branch-run SNAPSHOT NAME`, use `attach-workspace NAME NAME` as root to bind that copy over the original captured directory inside the branch's mount namespace. This applies to future path lookups; existing open file descriptors continue pointing at their previous files. Use a workload that reopens its application data files. The original path must still exist, and the branch may run briefly before attachment, so quiesce its writes until attached. `sudo python3 tests/linux_workspace_smoke.py` runs a finite stateful integration check for two restored branches that write independently.
Use `python3 execsnap.py verify-delta NAME` to check an incremental archive before restoring it. Verification reads the parent, reconstructs the child in the system temporary directory, and checks both the memory image and filesystem hashes. Allow temporary disk space for one full reconstruction. The store-wide `fsck` command does the same for each delta and reports failures by archive name.

Run `python3 execsnap.py benchmark-delta NAME --runs 5` to measure verified reconstruction. The JSON reports each sample's parent validation, file reconstruction, child validation, and total time in milliseconds. It also reports median total time and archive and reconstructed payload sizes. Each sample uses a fresh temporary directory on the store filesystem. Repeated runs may benefit from the OS page cache. The timer excludes temporary-directory cleanup and CRIU process startup.


Delta reconstruction also tries to reflink each available parent file before applying changed blocks. It still verifies both trees before launch. In `benchmark-delta` and `tests/linux_workspace_smoke.py --ready-runs 5`, each sample's `parent_file_copies` counts successful reflinks and byte copies of parent files. Files created entirely from the archive have no parent copy to count. A positive reflink count confirms that the filesystem accepted the operation. These counts describe on-disk files. CRIU still handles process memory restore.

### Packed incremental checkpoints

`checkpoint-branch RUN NAME --incremental` writes version 2 archives. For each file, it packs up to 1 MiB of changed data per compressed ZIP member and records the destination offsets. Unchanged gaps come from the parent. This reduces the number of small members the reader must open when many memory pages change. The updated reader handles both versions. `verify-delta` reports the version, payload member count, and uncompressed changed bytes.

To compare the two layouts for a saved checkpoint, use the store containing the original delta and choose an unused name for the packed copy.

```bash
python3 execsnap.py repack-delta generation-2-delta generation-2-packed
python3 execsnap.py benchmark-delta generation-2-delta --compare generation-2-packed --runs 6
```

Repacking reconstructs and verifies the source, writes a separate archive, then reconstructs and verifies that archive before publishing its name. Allow temporary space for one full reconstruction plus the packed archive.

The comparison verifies the parent and child hashes of both archives and alternates which archive runs first in each pair. Compare `archive_layout.payload_members`, `archive_bytes`, and `median_reconstruct_ms` under `baseline` and `candidate`. The benchmark computes the time saved in each pair by subtracting the candidate reconstruction time from the baseline and reports the median saving. For end-to-end timing through the worker's first fresh write, run `sudo python3 tests/linux_workspace_smoke.py --ready-runs 5` on the CRIU host.
