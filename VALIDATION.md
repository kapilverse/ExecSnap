# Native validation of phases 4–6

These results were obtained on 29 November 2026 against the original project directory. The changes were tested in place.

## Regression suite

```bash
python -m unittest discover -s tests
# Linux equivalent
python3 -m unittest discover -s tests
```

Windows Python 3.10 ran 87 tests, with 82 passing and five platform-dependent skips. Ubuntu 24.04 under WSL2, Python 3.12, ran 87 tests, with 86 passing and one skip.

The regression suite checks legacy delta compatibility, shared-block corruption, backup and reconstruction, garbage-collection retention, concurrent CLI serialization, container checkpoint placement and host configuration comparison, migration compatibility rejection, failed source capture records, source PID reuse and unsafe transfer members.

## Phase 4 native execution

```bash
sudo python3 tests/linux_incremental_smoke.py
```

Passed using upstream CRIU 4.2 on WSL2 kernel 6.18.58.1-microsoft-standard-WSL2. The test captured a live memory worker through multiple pre-copy rounds, captured a subsequent delta, repacked two archives into shared store blocks, verified reuse, reconstructed a full revision and restored its preserved memory token and progressing counter.

Version 4 thin archives depend on the blocks directory in their store. Backups include this directory. Repack without --shared-blocks to make a portable version 3 delta. Whole-snapshot migration export is self-contained after expanding a delta into a full revision.

## Phase 5 native execution

```bash
sudo python3 tests/linux_process_tree_smoke.py
sudo python3 tests/linux_threads_smoke.py
sudo EXECSNAP_DOCKER_HOST=unix:///run/execsnap-docker27.sock   PATH=/var/tmp/execsnap-docker27:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin   python3 tests/linux_container_smoke.py --image python:3.12-slim
```

All passed on the WSL2 host with CRIU 4.2.

- The process-tree test restored three generations, their memory tokens, process relationships and queued pipe data.
- The thread test restored all worker counters and their memory token.
- The container test restored a parent and child process with preserved tokens and filesystem reports, then captured a descendant revision and verified lineage and the store.

The successful container environment used Docker Engine 27.5.1, containerd 2.2.1, runc 1.2.4, overlay2 and an isolated experimental local daemon. The Python image digest was sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016.

A Docker 29.1.3/containerd 2.2.1/runc 1.3.4 environment failed container restore while binding /proc/0/ns/net. The tested profile uses the successful versions above. ExecSnap now uses Docker's default per-container restore directory, after verifying a private copy, because Docker rejects custom restore directories.

## Phase 6 native execution across hosts

```bash
# On a source Linux host with the same project installed on the SSH destination.
sudo python3 tests/linux_migration_smoke.py   --destination root@destination --remote-project /opt/execsnap
```

Passed over SSH/SCP between two separately booted QEMU/KVM Ubuntu 24.04 guests. Both used kernel 6.8.0-147-generic and CRIU 4.2. Each guest had its own writable disk, kernel and boot identity. The guests ran on one physical WSL2 machine.

The test checked the source stopped state, transferred and verified a checkpoint, retried import and restore, issued a fresh challenge to the restored workload and verified the response using its preserved in-memory token. It then stopped the destination and used the recorded source identity to resume the source. The harness rejects a destination with the source's boot identity for the cross-host test.

A separate local-store native migration test also passed.

Source fencing is operator-controlled. External process managers and host reboot require operational coordination. CPU/kernel/runtime compatibility and workload restrictions are listed in PHASE6.md. These tests establish the documented profiles. Other machines and workloads require acceptance on their target environments.

## Environment changes and cleanup

CRIU 4.2 was built from upstream tag v4.2, commit 3c7d4fa013297b431da48eff821db7f2e8b90c27. Its binary and criu-ns wrapper were installed under /usr/local/bin in the Ubuntu WSL distribution. Build dependencies and Docker packages were installed there for validation. The successful Docker 27 binaries and disposable VM disks are under /var/tmp.

Test containers were removed by the acceptance harness. The test daemons and VMs were stopped after validation. Diagnostic stores and logs remain outside the repository. No project release archive was produced during this work.

The standalone Phase 3 acceptance test remains deferred.


## Phase 7 multi-node coordination

The coordinator/agent implementation passed the native coordination acceptance test with CRIU 4.2. The final cross-host run used two QEMU/KVM Ubuntu 24.04 guests with kernel 6.8.0-147-generic, separate boot identities and writable disks on one physical host. The coordinator and node-a ran on the source guest. Node-b communicated through an SSH tunnel from the second guest.

```bash
sudo python3 tests/linux_coordination_smoke.py
# On the source of two prepared Linux hosts, with the project on both.
sudo python3 tests/linux_coordination_smoke.py   --remote-node root@destination --remote-project /opt/execsnap
```

The native tests verified three separately owned restored executions with preserved memory, independent cancellation, agent-loss fencing, same-boot agent restart, coordinator restart and coordinator-outage fencing. Unknown ownership stayed reserved until reconciliation. Cancellation, normal exit and lease expiry have distinct terminal outcomes. The cross-host run exposed and verified a fix for loopback initialization during a fresh CRIU kernel probe.

Portable tests cover concurrent scheduling claims, idempotent requests, placement/capacity checks, stale and foreign ownership reports, explicit fencing confirmation, coordinator identity persistence, token scoping, CLI enrollment/submission/cancellation, and supervisor lease/outcome failure handling. See PHASE7.md for operational commands and scope.

The native tests used separate local diagnostic stores. Test workloads and agents were stopped, and the disposable VMs were shut down after the run. The Phase 3 standalone acceptance test remains deferred.

The final Phase 7 regression suite ran 108 tests per platform. Windows passed 103 with five platform-dependent skips. WSL2 Linux passed 107 with one skip. No test failures remained. The agent tests also verified that a slow catalog scan leaves heartbeats responsive, changed checkpoint identities are rejected before launch, and lease expiry tears down the namespace even when recording diagnostics fails.
