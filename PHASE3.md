# Phase 3 independent execution branches

## Run two branches

From the project root in one root Bash shell on a dedicated Linux host, use Python 3.10+ with pidfd support, util-linux unshare and nsenter, mount, procfs, and a compatible CRIU with stopped restore and action scripts. Keep the application and store on a local Linux filesystem.

```bash
set -eu
python3 execsnap.py doctor
demo=$(mktemp -d /tmp/execsnap-demo-XXXXXXXX)
export EXECSNAP_STORE="$demo/store"
mkdir "$demo/data"
echo hold > "$demo/data/mode.txt"
setsid python3 examples/branch_worker.py "$demo/data" </dev/null >/dev/null 2>&1 &
original=$!
sleep 1
python3 execsnap.py checkpoint "$original" base --branch-files "$demo/data"
python3 execsnap.py fork base experiment-a
python3 execsnap.py fork base experiment-b
python3 execsnap.py start experiment-a
python3 execsnap.py start experiment-b
python3 execsnap.py status

# Release each worker from its initial hold using its private input.
for name in experiment-a experiment-b
do
  dir=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["workspace_path"])' "$EXECSNAP_STORE/runs/$name.json")
  echo "$name" > "$dir/mode.txt"
done

python3 execsnap.py checkpoint-branch experiment-a a-next
python3 execsnap.py verify a-next
python3 execsnap.py history a-next
python3 execsnap.py stop experiment-a
python3 execsnap.py status
python3 execsnap.py stop experiment-b
kill "$original"
```

The example worker has a 90-second lifetime. Keep its original data directory at the same canonical absolute path during restore. The integration commands below provide assertions and cleanup.

## Runtime and lineage

- Fork verifies the immutable memory and filesystem objects and publishes a new reference pointing to both. The immediate parent of a-next is experiment-a, whose parent is base. Fork a-next under a fresh name to continue that revision.
- Start reserves its run name exclusively. Each execution gets private copies of the images and captured data under a unique operations directory. Its record under `runs/<name>.json` holds the host PID, boot ID, process start ticks, namespace identities and workspace path. Status reports ready, starting, running, stopped or failed.
- A supervisor runs as PID 1 in new PID, mount, network and IPC namespaces. It binds the data copy at the application path before restore. The supervisor checks the stopped workload's resources, and the launcher persists its identity before authorizing resume. A rejected restore causes the supervisor to exit and Linux tears down the namespace. Logs remain alongside the workspace.
- Stop signals the identified process through a pidfd. A worker can handle or ignore SIGTERM. Each reserved name gets one execution attempt. Retry a failed execution by forking a fresh name. A prerequisite failure before reservation allows retrying the same name.
- Existing references with captured files and an original path can be forked without conversion. The existing branch, branch-run, restore and workspace commands keep their existing semantics. The new fork/start path is CLI-only. Offline backups include immutable checkpoints and references. Live runtime records and uncheckpointed edits stay on the host.

## Workload limits

Use trusted, single-process, single-thread workers that write only under one captured directory. Keep binaries and dependencies at the same paths. The writable application directory is private. Paths outside it still resolve on the host filesystem. The supervisor checks restored resources at startup and does not sandbox future path opens.

Open descriptors at restore must refer to /dev/null or a regular file in the private workspace with matching file identity. Terminals, pipes, sockets, external log descriptors, additional tasks, writable shared mappings and anonymous shared mappings are rejected. Redirect standard streams to /dev/null. Use ordinary files and directories. Avoid dependencies on hard-link topology, ownership, extended attributes, external writers, devices or network sessions.

Use --branch-files for a new base. Its post-dump hook copies the data while CRIU holds the process frozen. Quiesce external writers. A legacy --files capture can contain filesystem changes made after its process resumed. Fork preserves the consistency of the supplied checkpoint. Checkpoint-branch enters the branch namespaces and captures private files in the frozen hook. Serialize store maintenance with CLI operations.

## Verification

```bash
python3 -m unittest discover -s tests
sudo python3 tests/linux_independent_smoke.py --fixture
sudo python3 tests/linux_independent_smoke.py
```

Fixture mode substitutes the image backend and uses real namespace creation, private mounts, signals and nsenter. It checks that concurrent starts have one winner, an external descriptor is rejected, two branches write independently, a child revision can start, and stopping one branch leaves its sibling progressing. Errors from intentionally rejected starts are expected. Native mode checks memory-token continuity across both branches and their child revision. Both modes print a temporary directory with diagnostics.

On this revision Windows ran 66 tests with two skips. WSL2 Ubuntu 24.04 ran 66 with one skip. The Linux fixture integration passed. The native command stopped at the missing CRIU prerequisite.
