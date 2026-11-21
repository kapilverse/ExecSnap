# Execsnap prototype

Use `python3 execsnap.py inspect base` to view verified snapshot metadata, file hashes, and byte counts. Use `python3 execsnap.py fsck` to audit all stored objects and references. The audit reports malformed references, missing objects, corruption, and unreferenced objects without deleting anything. Integrity errors produce a nonzero exit status. Run the audit while the store is idle; it is not a transactional view of concurrent writers.

Run `sudo python3 execsnap.py doctor` on Linux before checkpointing. It checks CRIU availability and kernel prerequisites. A passing check does not guarantee that a particular workload is supported.

Dump and restore diagnostics are retained in `.execsnap/operations/`. Restore uses a private full copy of the stored images, protecting the original from backend writes. This costs additional disk space and copy time; it is not copy-on-write branching. The restored PID is recorded in the operation directory's `pid` file. Operation directories are retained for diagnosis and require manual cleanup after their restored processes have stopped.

Content addressed CRIU checkpoints for Linux processes. This is an early prototype: branching creates another reference to the same frozen state; it does not duplicate a running process. `diff` reports added, removed, and changed CRIU image files and total byte counts. It does not interpret application variables or memory pages.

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

For a snapshot captured with `--files`, `workspace SNAPSHOT NAME` creates a private writable full copy. After `branch-run SNAPSHOT NAME`, use `attach-workspace NAME NAME` as root to bind that copy over the original captured directory inside the branch's mount namespace. This applies to future path lookups; existing open file descriptors continue pointing at their previous files. Use a workload that reopens its application data files. The original path must still exist, and the branch may run briefly before attachment, so quiesce its writes until attached. `sudo python3 tests/linux_workspace_smoke.py` runs a finite stateful integration check for two restored branches that write independently.
Use `python3 execsnap.py verify-delta NAME` to check an incremental archive before restoring it. Verification reads the parent, reconstructs the child in the system temporary directory, and checks both the memory image and filesystem hashes. Allow temporary disk space for one full reconstruction. The store-wide `fsck` command does the same for each delta and reports failures by archive name.

Run `python3 execsnap.py benchmark-delta NAME --runs 5` to measure verified reconstruction. The JSON reports each sample's parent validation, file reconstruction, child validation, and total time in milliseconds. It also reports median total time and archive and reconstructed payload sizes. Each sample uses a fresh temporary directory on the store filesystem. Repeated runs may benefit from the OS page cache. The timer excludes temporary-directory cleanup and CRIU process startup.

