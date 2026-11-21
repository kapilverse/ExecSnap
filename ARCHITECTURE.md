# 🏗️ ExecSnap Architecture

## 1. What ExecSnap is

ExecSnap is a **single-host Linux process checkpoint and restore platform** built on [CRIU](https://criu.org/). It captures a running application at a known point in time, stores that state safely, and later restores or branches the application from the same baseline.

Unlike a normal backup, ExecSnap preserves **live process state**: memory, execution position, and CRIU-managed kernel state. When application data is included, it also captures a content-addressed copy of the data directory. This makes it possible to create independent experiments from one shared checkpoint without modifying the original snapshot.

The first release is deliberately a **single-server architecture**. One Linux host owns one snapshot store, one CRIU runtime boundary, and one serialized control-plane worker. Multi-server storage and remote restore are future work.

---

## 2. System overview

```mermaid
flowchart TD
    User["Developer / Operator"] --> CLI["ExecSnap CLI"]
    User --> API["Authenticated local API"]
    CLI --> Engine["Checkpoint Engine"]
    API --> Control["Control Plane"]
    Control --> Ledger["SQLite Operation Ledger"]
    Control --> Engine
    Engine --> CRIU["CRIU dump / restore"]
    CRIU --> Process["Running Linux Process"]
    Engine --> Store["Content-Addressed Store"]
    Store --> Refs["Snapshot References"]
    Store --> Images["CRIU Image Objects"]
    Store --> Files["Filesystem Objects"]
    Store --> Deltas["Incremental Archives"]
    Store --> Backup["Verified Offline Backup"]
```

| Layer | Responsibility |
| --- | --- |
| CLI | Direct checkpoint, restore, verification, inspection, and lifecycle interface. |
| Control plane | Authenticates requests, records durable operations, serializes work, and exposes health/metrics. |
| Checkpoint engine | Validates inputs, invokes CRIU, creates immutable objects, publishes references, and restores state. |
| Content-addressed store | Holds immutable images, filesystem captures, references, operations, logs, and deltas. |
| CRIU | Performs the kernel-level dump and restore of a Linux process. |
| Operations layer | Systemd service, reverse proxy template, backup timer, validation scripts, CI, and recovery workflow. |

---

## 3. Checkpoint lifecycle

### Creating a checkpoint

```mermaid
sequenceDiagram
    participant O as Operator
    participant E as ExecSnap
    participant C as CRIU
    participant S as Snapshot Store
    O->>E: checkpoint PID NAME
    E->>E: Validate PID, name, Linux, and CRIU
    E->>C: Dump process images into staging directory
    C-->>E: CRIU image files
    E->>E: Require non-empty inventory.img
    E->>E: Hash image tree
    E->>S: Publish immutable image object
    E->>S: Publish named JSON reference atomically
    E-->>O: Snapshot name and object hash
```

The checkpoint command leaves the original workload running. CRIU images are written to a staging directory first. ExecSnap rejects an image set without a non-empty `inventory.img`, hashes the complete tree, and stores it under its SHA-256 identity.

### Restoring a checkpoint

```mermaid
sequenceDiagram
    participant O as Operator
    participant E as ExecSnap
    participant S as Snapshot Store
    participant C as CRIU
    O->>E: restore NAME
    E->>S: Read snapshot reference
    E->>E: Verify image and optional filesystem hashes
    E->>E: Create private writable image copy
    E->>C: Restore detached process
    C-->>E: Restored PID
    E-->>O: Restore diagnostics path and PID record
```

Restore never gives CRIU the immutable object directly. It creates a private writable image tree first, verifies that copy, and records CRIU diagnostics and the restored PID in an operation directory.

---

## 4. Content-addressed storage model

The store root defaults to `.execsnap/` and can be changed with `EXECSNAP_STORE`.

```text
.execsnap/
├── refs/          Named snapshot metadata files
├── objects/       Immutable CRIU image trees, keyed by SHA-256
├── files/         Immutable application-data trees, keyed by SHA-256
├── deltas/        Incremental checkpoint archives
├── workspaces/    Private writable branch data directories
├── runs/          Managed workload metadata
├── operations/    CRIU diagnostics, restore PID files, timing traces
├── logs/          Managed workload output logs
├── staging/       Incomplete work; never published as a snapshot
└── control.db     SQLite operation ledger for the service
```

### Snapshot references

A name such as `base` is a small JSON reference rather than a second full checkpoint:

```json
{
  "object": "sha256-of-criu-image-tree",
  "files_object": "v2-sha256-of-application-tree",
  "files_source": "/srv/my-app/data",
  "pid": 1234,
  "created_at": 1732200000.0,
  "branched_from": "base"
}
```

Many references can point to one immutable object. A branch is therefore cheap at creation time: it is a new reference to an already verified baseline.

### Object identity and publication

ExecSnap hashes image objects from each file's relative path, size, and contents. Filesystem objects use a versioned identity (`v2-...`) that additionally includes directory structure and Unix permission bits. Links and special files are rejected to avoid unsafe or ambiguous trees.

References are written to staging, flushed and `fsync`ed, then published with an atomic hard link. Readers see either a complete reference or no reference; duplicate names fail instead of silently overwriting an existing snapshot.

---

## 5. Application-data workspaces

CRIU restores process state; it does not recreate an arbitrary application data directory. ExecSnap therefore treats application data as a separate content-addressed object.

```mermaid
flowchart LR
    Source["Application data directory"] --> Capture["Filesystem capture"]
    Capture --> FileObject["Immutable files object"]
    FileObject --> WorkspaceA["Workspace A: private writable tree"]
    FileObject --> WorkspaceB["Workspace B: private writable tree"]
    WorkspaceA --> BranchA["Restored branch A"]
    WorkspaceB --> BranchB["Restored branch B"]
```

During capture, ExecSnap copies regular files and directories into staging, rejects symlinks and special files, hashes the result, and stores the immutable version only once. A workspace materializes a writable copy using reflinks where supported and verified byte copies otherwise.

After a branch restore, the workspace can be bind-mounted into its mount namespace. The workload should reopen data files after attachment because an already-open descriptor continues to point to its previous backing file.

---

## 6. Incremental checkpoint architecture

Incremental checkpoints are designed for a running branch that already has a verified parent snapshot and private workspace.

```mermaid
flowchart TD
    Parent["Parent snapshot"] --> Compare["Compare parent and child trees"]
    Child["New CRIU + workspace state"] --> Compare
    Compare --> Delta["Packed delta archive"]
    Delta --> Verify["Reconstruct + verify hashes"]
    Verify --> Restore["Restore child state"]
```

For every changed file, the delta writer compares bounded blocks with the parent. Unchanged ranges remain inherited during reconstruction. Changed ranges are packed into compressed archive members, reducing overhead when many memory pages change.

Before a delta is accepted or restored, ExecSnap validates parent identity, parent hashes, archive structure and patch offsets, then reconstructed child image and filesystem hashes. A delta is trusted only if it reconstructs the exact declared child state.

---

## 7. Control-plane service

The service is the production interface for one host. It is loopback-only and is intended to sit behind a TLS reverse proxy when remote access is required.

```mermaid
flowchart LR
    Client["Operator / automation"] --> Proxy["TLS reverse proxy"]
    Proxy --> Service["ExecSnap Service :8787"]
    Service --> Auth["Bearer token validation"]
    Auth --> Queue["Single serialized worker"]
    Queue --> DB["SQLite operation ledger"]
    Queue --> Engine["Checkpoint engine"]
```

### Durable operations

Every API request becomes an SQLite operation with a lifecycle:

```text
queued → running → succeeded
                 └→ failed
```

If the service restarts during an operation, the operation is marked failed rather than blindly replayed. A checkpoint or restore can have external side effects, so automatic replay would be unsafe.

### Serialization and idempotency

One worker owns mutations for one store. This prevents checkpoint, restore, and lifecycle actions from racing on the same filesystem metadata. Mutating clients send an `Idempotency-Key`; repeating the same key and request returns the existing operation instead of scheduling duplicate work.

| Endpoint | Purpose |
| --- | --- |
| `/healthz` | Lightweight health endpoint for a local load balancer. |
| `/readyz` | Authenticated CRIU and durable-store readiness check. |
| `/metrics` | Authenticated Prometheus-style operation and storage metrics. |
| `/v1/operations` | Create a durable asynchronous operation. |
| `/v1/operations/<id>` | Read operation state, result, or failure reason. |

---

## 8. Integrity, lifecycle, and recovery

### `fsck`

`fsck` audits references, CRIU objects, filesystem objects, and incremental archives. It detects malformed references, missing objects, bad hashes, and unreferenced immutable objects without deleting data.

### Snapshot lifecycle

Snapshot deletion and garbage collection are separate operations and dry-run by default. ExecSnap refuses to remove a snapshot with dependent branch references or incremental delta archives. Garbage collection only removes valid objects with no reachable reference, and refuses to run when the store is unhealthy.

### Backup and restore

Offline backup acquires the same single-owner store lock, runs `fsck`, and archives immutable snapshot data with a manifest of file hashes. Restore writes only to a new destination directory, rejects unsafe archive paths and links, validates the manifest, and publishes the recovered store only after validation succeeds.

The systemd backup timer runs this workflow daily. In a real deployment, the backup directory should be a separate encrypted volume or mounted backup disk.

---

## 9. Security model

ExecSnap is designed for a dedicated Linux host or VM because CRIU checkpoint and restore need powerful privileges.

| Boundary | Protection |
| --- | --- |
| API | Loopback binding, bearer token, optional mutual TLS at the reverse proxy, request limiting. |
| Snapshot store | Content addressing, path validation, symlink/special-file rejection, restricted service paths. |
| Mutations | Single service-owner lock, serialized worker, durable operation ledger, idempotency keys. |
| Backups | Offline creation, hash manifest, restore-to-new-directory policy. |
| Deployment | Systemd hardening, health/readiness checks, privileged-host acceptance script. |

Checkpoint images can include application secrets and memory. Treat the store, operation diagnostics, API token, and backups as sensitive production data.

---

## 10. Deployment topology

```mermaid
flowchart TD
    Internet["Approved operators"] --> TLS["Nginx: TLS, rate limits, optional mTLS"]
    TLS --> LocalAPI["ExecSnap API on 127.0.0.1:8787"]
    LocalAPI --> Service["systemd ExecSnap service"]
    Service --> Store["/var/lib/execsnap"]
    BackupTimer["Daily backup timer"] --> Backup["/srv/execsnap-backups"]
    BackupTimer --> Service
```

The deployment runbook is `deploy/OPERATIONS.md`. The host acceptance script validates CRIU, service state, permissions, health/readiness/metrics, store integrity, and in full mode the real restore/workspace integration suites.

---

## 11. Limits and future architecture

ExecSnap is not a replacement for every container runtime, hypervisor, or distributed orchestration platform. CRIU compatibility is workload and kernel dependent: not every process, socket, namespace arrangement, or open file descriptor can be restored on every host.

The current release does not provide distributed storage, remote restore, multi-host scheduling, or cluster-wide replication. Those are the next phase.

```mermaid
flowchart LR
    API["Cluster API"] --> Scheduler["Placement scheduler"]
    Scheduler --> NodeA["ExecSnap node A"]
    Scheduler --> NodeB["ExecSnap node B"]
    NodeA --> Metadata["Distributed metadata"]
    NodeB --> Metadata
    NodeA --> ObjectStore["Shared immutable object store"]
    NodeB --> ObjectStore
```

The single-host content-addressed model is the foundation for that future: objects are already immutable and hash-identified. The cluster phase adds replicated metadata, remote object transport, node capability discovery, scheduling, leases, and cross-node restore compatibility checks without changing the checkpoint object format.

---

## 12. Source map

| Location | Role |
| --- | --- |
| `execsnap.py` | Core CLI, snapshot store, CRIU invocation, verification, filesystem capture. |
| `incremental.py` | Packed delta generation and reconstruction. |
| `private_copy.py` | Reflink-aware private file copy abstraction. |
| `execsnap_service.py` | Authenticated local service, SQLite operation ledger, worker, and metrics. |
| `backup_store.py` | Verified offline store backup. |
| `restore_backup.py` | Manifest-verified restore into a new store location. |
| `deploy/` | Systemd units, backup timer, Nginx template, validation script, and runbook. |
| `tests/` | Portable tests plus privileged Linux CRIU integration checks. |

---

**In short:** ExecSnap turns a running Linux process into verified, branchable, restorable state—and packages the storage, control, safety, and operations layers required to run that capability on one real server.
