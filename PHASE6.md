# Phase 6 migration

The CLI supports an offline transfer workflow for a trusted single-process, single-thread x86-64 Linux workload. Native cross-host acceptance passed between two separate QEMU/KVM Ubuntu guests over SSH.

Capture on the source with a live PID, one application directory and standard streams redirected to /dev/null.

```bash
export EXECSNAP_STORE=/var/lib/execsnap
python3 execsnap.py migration-capture "$PID" migration-base --files /srv/app/data --stop-source
python3 execsnap.py migration-export migration-base /srv/transfer/migration.zip
scp /srv/transfer/migration.zip destination:/srv/transfer/migration.zip
```

Capture leaves the source stopped and records its boot identity, start ticks and state under migrations/NAME.json. Use migration-source-status NAME to inspect that source generation. Maintain this fence throughout destination startup. On capture failure inspect the process state and CRIU diagnostics before retrying or explicitly resuming the source. After confirming that the destination execution has stopped, migration-resume NAME --destination-stopped resumes the same recorded source generation using a pidfd. A recycled PID is rejected. Failed captures retain a recovery record and diagnostics. Destination restore retries return the existing matching live execution. A failed or stopped destination attempt requires a fresh run name.

Prepare the same application path, executable, libraries and working directory on the destination, then run there.

```bash
export EXECSNAP_STORE=/var/lib/execsnap
python3 execsnap.py migration-import /srv/transfer/migration.zip
python3 execsnap.py migration-check migration-base
python3 execsnap.py migration-restore migration-base migrated-run
python3 execsnap.py status
python3 execsnap.py stop migrated-run
```

Import carries snapshot ancestry and immutable filesystem/image objects and verifies their content identities. Exact imports can be retried. Name conflicts are rejected. Transfer bundles contain process memory and should travel over authenticated encrypted channels. Import is for trusted checkpoint producers. Serialize imports/exports with maintenance and other store writers.

Compatibility admission requires matching architecture, kernel release, CPU model/features, page size and CRIU version, plus hashes of executable and mapped dependencies. The profile is captured in the frozen hook and bound to the checkpoint images. Resource checks reject additional processes/threads, external descriptors, shared writable mappings and different source namespaces.

The destination uses the existing isolated branch supervisor and a private application-data copy. Files opened later outside that directory still refer to destination host paths. Prepare application dependencies that are opened by name. The source and destination require compatible privileged Linux environments. Docker snapshot migration is outside the implemented profile.

Native acceptance used two independently booted Ubuntu 24.04 QEMU/KVM guests with kernel 6.8.0-147-generic and CRIU 4.2. It transferred the bundle over SCP, restored via SSH, checked a fresh challenge against the preserved memory token, retried import and restore, stopped the destination, and resumed the original source. These guests share a physical machine and provide separate kernels, filesystems and boot identities. Acceptance on separate physical machines and other kernel/runtime combinations remains environment-specific.

Run the reproducible test from the source host as root. Install the same project and runtime dependencies at /opt/execsnap on both hosts first, and configure authenticated SSH and known host keys. The test creates only a unique /tmp/execsnap-migration-* directory on each host. It leaves those diagnostic directories for inspection and stops its test processes.

```bash
python3 tests/linux_migration_smoke.py --destination root@destination --remote-project /opt/execsnap
# A local-store run is also available.
python3 tests/linux_migration_smoke.py
```

Source fencing here is an operator-controlled stopped process. Keep that process stopped while the destination runs and preserve the source recovery record. Automatic fencing across host reboot or external process managers belongs to multi-node coordination. Native Phase 3 validation remains deferred.
