# Phases 4 and 5

## Incremental snapshots and deduplication

Run on a compatible Linux CRIU host with a live workload PID and one application directory. Quiesce external writers before capture.

```bash
export EXECSNAP_STORE=/var/lib/execsnap
python3 execsnap.py checkpoint "$PID" base --branch-files /srv/app/data
python3 execsnap.py checkpoint "$PID" delta-1 --branch-files /srv/app/data --parent base
python3 execsnap.py verify-delta delta-1
python3 execsnap.py expand-checkpoint delta-1 revision-1
python3 execsnap.py checkpoint "$PID" delta-2 --branch-files /srv/app/data --parent revision-1
python3 execsnap.py repack-delta delta-1 shared-delta --shared-blocks
python3 execsnap.py storage-stats
```

Expand each delta before using it as the next parent. A post-dump hook copies application files while CRIU holds the workload frozen. Each archive pins its parent's image and filesystem hashes. Publication reconstructs and verifies the child before publishing the archive.

Version 3 archives name packed payloads by SHA-256 and reuse identical payloads across files within the archive. Unchanged ranges come from the verified parent. Version 1 and 2 archives remain readable. Whole memory and filesystem trees are also shared by content hash across references. The v3 block hashes detect payload corruption before patching.

The default archive remains portable version 3. Version 4 archives can share hashed payloads across archives in the same store. Use repack-delta with --shared-blocks to convert a verified delta. fsck validates the shared blocks, gc retains referenced blocks, and offline backup/restore includes them. Keep version 4 archives with their store's blocks directory, or repack without --shared-blocks for a self-contained version 3 archive.

Use --pre-dump-rounds 1 (up to 8) on checkpoint or checkpoint-tree for CRIU dirty-page pre-copy. Each round tracks memory changes while the process continues. The final dump captures the remaining state. Parent images are materialized as ordinary nested directories before publication, making the stored object independent of temporary paths. Pre-copy currently requires a host-namespace workload. It uses extra temporary disk space and its latency benefit depends on workload write rate.

```bash
python3 execsnap.py repack-delta delta-1 delta-1-packed
python3 execsnap.py benchmark-delta delta-1 --compare delta-1-packed --runs 3
python3 execsnap.py restore-delta delta-1
```

storage-stats reports logical referenced bytes, unique immutable object bytes and compressed delta archive bytes. Existing fsck, dependency-aware deletion, backup and garbage collection apply.

## Process trees and threads

```bash
python3 execsnap.py checkpoint-tree "$ROOT_PID" tree-base --branch-files /srv/app/data
python3 execsnap.py inspect tree-base
python3 execsnap.py verify tree-base
# Restore after the original tree exits and its PIDs are available.
python3 execsnap.py restore tree-base
```

CRIU captures descendants and threads from the root. The frozen hook adds a process-tree manifest to the immutable images and full snapshot metadata, with process IDs, parents, start ticks and thread IDs. It follows children of every thread. The same --parent option supports process-tree deltas.

Use host-namespace workloads with CRIU-compatible resources. The native tests cover three generations with private memory and queued pipe data, plus threads. CRIU rejects unsupported resources. Ordinary restore uses the original application paths. Coordinate application files before restoring. Phase 3 independent branch startup retains its single-process restrictions.

## Managed Docker containers

Use a local Linux Docker Engine with experimental checkpoint support and CRIU. The image must already be installed. Docker Desktop, remote engines and rootless Docker are outside this release's supported scope.

```bash
export EXECSNAP_STORE=/var/lib/execsnap
python3 execsnap.py container-run demo python:3.12-slim -- python3 -c 'import time; time.sleep(3600)'
python3 execsnap.py container-status demo
python3 execsnap.py container-checkpoint demo container-base
python3 execsnap.py verify container-base
python3 execsnap.py container-restore container-base demo-restored
python3 execsnap.py container-status demo-restored
python3 execsnap.py container-checkpoint demo-restored container-child
python3 execsnap.py history container-child
```

container-checkpoint stops the source using Docker checkpoint create, then commits its stopped filesystem and saves the image alongside the process checkpoint. The source remains stopped. container-restore loads that saved image, creates a new container and restores from private checkpoint copies. Descendant captures record the parent reference. Use container-stop NAME to stop a managed container.

Docker restores from the engine's default per-container checkpoint directory. ExecSnap installs a verified private copy there before starting the destination, because Docker rejects custom restore directories. Set EXECSNAP_DOCKER_HOST to select another local unix:/// socket for a dedicated test daemon. Docker commands report daemon stderr when they fail.

The managed configuration has private PID and IPC namespaces, networking disabled, a fixed hostname and seccomp unconfined for CRIU compatibility. Use trusted workloads on a dedicated host. Volumes, bind mounts, tmpfs, devices, terminals, interactive stdin, automatic restarts, shared host namespaces and privileged containers are rejected. Images declaring volumes are rejected before creation. Restore checks the original daemon identity and version, image configuration, and host configuration before starting. Docker OomKillDisable values null and false are treated as the same unset default. Kernel, runtime, storage-driver and CRIU compatibility must also hold.

Ordinary restore rejects Docker snapshots. Generic verify, history, fsck and offline backup apply to the immutable objects. Docker images created or loaded by the backend remain in the daemon until explicitly removed. Failed operations retain operation.json and diagnostics under the store's operations directory. A source stopped by a failed capture may need recovery from the retained checkpoint.

```bash
# Inspect operation.json and Docker state first. Substitute its work directory and container ID.
docker --host unix:///var/run/docker.sock start --checkpoint checkpoint --checkpoint-dir "$WORK" "$CONTAINER_ID"
```

A failed dump may leave an incomplete checkpoint. Serialize external Docker mutations and store maintenance with ExecSnap operations. CLI commands, service operations and backups share an operation lock. The Docker backend also serializes its own mutations. Runtime operation records are excluded from immutable-store backups. Container snapshots save full Docker images. Process delta encoding is not applied to Docker archives.

## Verification

```bash
python3 -m unittest discover -s tests
sudo python3 tests/linux_process_tree_smoke.py
sudo python3 tests/linux_threads_smoke.py
sudo python3 tests/linux_container_smoke.py --image python:3.12-slim
```

The unit suite checks delta reconstruction, deduplication, legacy formats, corrupt payloads, failed publication, container configuration rejection, failed capture records and private restore copies. Linux fixture tests exercise a real parent/child tree and the capture hook with a substituted image backend.

The native container acceptance test requires an installed Python image. It checks parent and child memory tokens, filesystem state, progress after restore, and a subsequent snapshot. It removes its test containers and retains store diagnostics.

Native acceptance now passed on Ubuntu 24.04 under WSL2 with upstream CRIU 4.2. The incremental test exercised two pre-copy rounds, shared-block reuse across two archives, reconstruction and restored memory progress. The process-tree and thread tests passed with memory tokens, ancestry and queued pipe data preserved. Docker acceptance passed with Docker 27.5.1, containerd 2.2.1 and runc 1.2.4, the overlay2 driver and an experimental isolated daemon. It checked both parent and child memory and a subsequent checkpoint.

Docker 29.1.3 with containerd 2.2.1 reached a restore failure involving /proc/0/ns/net in this environment. That combination remains unsupported by the validated runtime profile. Volumes, network sessions and other configurations outside the managed profile retain the checks described above. Native Phase 3 branching acceptance remains deferred.

The portable suite and the native commands cover separate assertions. See VALIDATION.md for the current commands and results.

The Docker backend follows the documented [checkpoint](https://docs.docker.com/reference/cli/docker/checkpoint/), [start](https://docs.docker.com/reference/cli/docker/container/start/) and [commit](https://docs.docker.com/reference/cli/docker/container/commit/) interfaces.
