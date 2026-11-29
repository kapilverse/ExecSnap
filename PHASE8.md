# Phase 8 consistent checkpoint sets

Phase 8 coordinates checkpoint capture across selected Phase 7 executions. It produces an immutable group manifest after all participants pass a freeze barrier and prepare verified memory/filesystem snapshots.

The supported consistency profile is a group of isolated, self-contained workloads with private application data. Admission checks reject sockets, pipes, open files, extra processes or threads, and writable or anonymous shared mappings. Dependencies outside the captured data directory must remain stable, and external writers must be quiescent.

## Create a checkpoint set

Start the coordinator and node agents as described in PHASE7.md. Use the same current project version on every participant node. Select job IDs that are running with confirmed ownership.

```bash
sudo python3 execsnap.py cluster-jobs   --url http://127.0.0.1:8790   --token-file /var/lib/execsnap-cluster/admin.token

sudo python3 execsnap.py cluster-checkpoint save-001 "$JOB_A" "$JOB_B"   --key save-001 --timeout 120   --url http://127.0.0.1:8790   --token-file /var/lib/execsnap-cluster/admin.token
```

The command returns a checkpoint ID. It accepts 1–32 distinct running jobs and a timeout of 5–3600 seconds. Repeating the same key and request returns the same checkpoint set. A changed request under that key is rejected. A job can participate in one unreleased barrier at a time.

```bash
sudo python3 execsnap.py cluster-checkpoint-status "$CHECKPOINT_ID"   --url http://127.0.0.1:8790   --token-file /var/lib/execsnap-cluster/admin.token

sudo python3 execsnap.py cluster-checkpoints   --url http://127.0.0.1:8790   --token-file /var/lib/execsnap-cluster/admin.token
```

Status includes the global state, each participant's progress, immutable artifact identities, errors, and a released flag.

## Barrier and commit protocol

1. The coordinator reserves the selected job generations transactionally. It pins each member's node, session and fencing token.
2. Each node journals its intent before sending SIGSTOP through a pidfd. It verifies the stopped generation, resource profile, namespace membership and private workspace.
3. The coordinator waits for every frozen acknowledgement before allowing captures.
4. Nodes use CRIU with --leave-stopped and copy application files from the frozen post-dump hook. All participants remain paused through this stage.
5. Each capture binds a barrier proof to its content-addressed images and reference. The node verifies memory/filesystem hashes and creates a retention pin before acknowledging preparation.
6. Once every participant is prepared, the coordinator publishes the complete manifest in one SQLite transaction.
7. Nodes receive the committed decision, resume their still-owned participants and acknowledge release.

The consistent cut exists in the interval after the last participant freezes and before the first participant resumes. The supported resource profile excludes inter-participant communication channels. In-flight network channel recording requires a broader protocol.

Coordinator heartbeats and ownership renewal continue during capture. Checkpoint work runs outside the agent's heartbeat loop.

## Export the committed manifest

```bash
sudo python3 execsnap.py cluster-checkpoint-manifest "$CHECKPOINT_ID"   --output /srv/checkpoints/save-001.json   --url http://127.0.0.1:8790   --token-file /var/lib/execsnap-cluster/admin.token
```

The exported JSON includes the manifest and its SHA-256. It records the group identity and every participant's node, job generation, local snapshot reference, memory object and filesystem object.

Manifest export requires a committed decision and refuses to overwrite an existing file. The participant images remain in their node stores. Preserve those stores or their verified backups with the coordinator database and exported manifest.

A committed decision stays immutable. The released flag separately indicates whether all nodes have finished local release. A committed set can therefore be valid while a node still needs release reconciliation.

## Abort and failure handling

```bash
sudo python3 execsnap.py cluster-checkpoint-abort "$CHECKPOINT_ID"   --url http://127.0.0.1:8790   --token-file /var/lib/execsnap-cluster/admin.token
```

An operator abort, deadline, failed participant or lost execution ownership aborts an open barrier. An aborted set has no complete manifest. Already prepared local snapshots remain available for diagnostics.

Nodes resume only their own recorded generation with a valid execution lease. If ownership is lost, the Phase 7 supervisor tears down the namespace. Uncertain interrupted dumps also cause execution fencing before release. Released acknowledgements wait for older local actions to finish, so a delayed freeze cannot run after its release was acknowledged.

A coordinator restart recovers its decision and participant state from SQLite. Agents recover their local journals and reuse a verified prepared artifact when appropriate. A late preparation cannot turn an aborted set into a commit. A late capture cannot reopen a released local barrier.

Abort status and release status have distinct meanings. An abort decision can be durable while a capture is still winding down. Inspect released before starting another barrier on the same jobs. A lost node or unrecoverable local state follows the explicit ownership reconciliation procedure in PHASE7.md.

## Retention and backup

Prepared artifacts have local retention pins under checkpoint_pins. Snapshot deletion refuses pinned references. fsck validates pin metadata against the referenced artifact, and offline backup/restore includes the pins.

Committed pins preserve the snapshots required by the global manifest. Aborted pins are removed after safe local release, allowing normal diagnostic cleanup with delete-snapshot and gc. Keep the coordinator's global decision available when reconciling retention on an unavailable node.

The internal group-capture command is used by node agents with their durable journal. Administrative requests use the cluster-checkpoint commands above.

## Validation and scope

```bash
python3 -m unittest discover -s tests

# Native acceptance on one Linux host with two independent agents/stores.
sudo python3 tests/linux_coordination_smoke.py --checkpoint-test

# Native acceptance across two prepared SSH-connected Linux hosts.
sudo python3 tests/linux_coordination_smoke.py --checkpoint-test   --remote-node root@destination --remote-project /opt/execsnap
```

The native test verifies a committed group, its memory/filesystem identities and retention pins, workload progress after release, unsupported-IPC rejection with healthy-participant recovery, and coordinator restart while one participant is frozen. It also exercises Phase 7 agent-loss and coordinator-outage fencing.

This phase uses one durable coordinator and the current isolated single-process Linux execution profile. See PHASE9.md for coordinated distributed rollback and branching. New captures also bind a migration compatibility profile and execution identity for group recovery; older sets remain readable but require a new capture to use Phase 9. The standalone Phase 3 native trial remains deferred.
