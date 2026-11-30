# Phase 7 multi-node coordination

ExecSnap now has a durable coordinator, authenticated Linux node agents and a scheduler for migration-compatible checkpoints. The coordinator records execution ownership in a local SQLite database. Agents restore assigned checkpoints through the existing isolated runtime.

## Coordinator setup

From the project directory, run these commands on the coordinator host. Protect its state directory and token.

```bash
sudo install -d -m 0700 /var/lib/execsnap-cluster
sudo python3 execsnap.py cluster-token-create /var/lib/execsnap-cluster/admin.token
sudo python3 coordinator_api.py   --database /var/lib/execsnap-cluster/control.db   --token-file /var/lib/execsnap-cluster/admin.token   --lease-seconds 20 --port 8790
```

The default listener is 127.0.0.1. For remote access, use an authenticated SSH tunnel or a TLS reverse proxy with network access controls. Clients accept plain HTTP for loopback origins and HTTPS for remote origins. They validate TLS certificates and reject redirects.

Enroll each node from another administrator terminal.

```bash
sudo python3 execsnap.py cluster-node-add node-a   --url http://127.0.0.1:8790   --token-file /var/lib/execsnap-cluster/admin.token   --node-token-file /var/lib/execsnap-cluster/node-a.token   --capacity 1 --labels '{"zone":"test"}'

sudo python3 execsnap.py cluster-node-add node-b   --url http://127.0.0.1:8790   --token-file /var/lib/execsnap-cluster/admin.token   --node-token-file /var/lib/execsnap-cluster/node-b.token   --capacity 1 --labels '{"zone":"test"}'
```

Enrollment generates a private token file if needed. Identical enrollment can be retried. Each node token authorizes that node's heartbeat and execution reports. Administrator credentials authorize enrollment, submission, status, drain, cancellation and fencing confirmation. The database stores hashes of node tokens.

Capacity counts concurrent assigned or running executions, including executions with uncertain ownership. Labels support placement constraints.

## Node setup

Install the project, CRIU and util-linux on each supported Linux node. Provision its node token securely as /etc/execsnap/node.token with mode 0600. Import the checkpoint using Phase 6's transfer workflow. Prepare the same canonical application path and runtime dependencies on each destination.

On node-a, establish a tunnel to the coordinator, keeping it open while the agent runs.

```bash
ssh -N -L 127.0.0.1:8790:127.0.0.1:8790 administrator@coordinator
```

In another terminal on node-a, run the agent as root.

```bash
sudo python3 node_agent.py --node node-a   --coordinator http://127.0.0.1:8790   --token-file /etc/execsnap/node.token   --store /var/lib/execsnap-node --interval 2
```

Repeat with node-b and its own credentials/store on the second host. Keep the same node name and state directory across agent restarts. One agent process owns each node's state directory.

Agents advertise up to 128 locally verified checkpoints. Admission checks verify the checkpoint images, captured files, destination dependencies and compatibility profile. The coordinator matches the snapshot name and identity, optional node selection and labels. The identity includes the memory object, filesystem object, application path and migration profile. Background catalog verification keeps the heartbeat loop responsive during large image scans. Startup revalidates the assigned identity under the store operation lock before restoring it. The private network namespace brings up loopback so a fresh CRIU kernel probe can run there.

Use migration-capture with --stop-source to prepare a migration-compatible checkpoint. Maintain its source fence during destination execution. A checkpoint can intentionally seed several separately named branches.

## Submit and inspect

Use an administrator store containing the checkpoint reference and objects. For example, import the Phase 6 transfer bundle before submitting.

```bash
export EXECSNAP_STORE=/var/lib/execsnap-admin
sudo -E python3 execsnap.py migration-import /srv/transfer/base.bundle

sudo -E python3 execsnap.py cluster-submit base experiment-a   --url http://127.0.0.1:8790   --token-file /var/lib/execsnap-cluster/admin.token   --key experiment-a --labels '{"zone":"test"}'

sudo python3 execsnap.py cluster-nodes   --url http://127.0.0.1:8790 --token-file /var/lib/execsnap-cluster/admin.token
sudo python3 execsnap.py cluster-jobs   --url http://127.0.0.1:8790 --token-file /var/lib/execsnap-cluster/admin.token
```

The submission returns a job ID. Repeating the same request key and payload returns the same job. A changed payload under that key is rejected. Run names are reserved for the lifetime of their execution history. Choose a fresh run name for a new attempt or branch.

Node status includes its verified checkpoint catalog, configured capacity, occupied slots, boot identity, session and heartbeat status. A queued job waits until a matching enabled node has a free slot. Execution history records ownership and state transitions.

```bash
sudo python3 execsnap.py cluster-history JOB_ID   --url http://127.0.0.1:8790 --token-file /var/lib/execsnap-cluster/admin.token
sudo python3 execsnap.py cluster-cancel JOB_ID   --url http://127.0.0.1:8790 --token-file /var/lib/execsnap-cluster/admin.token
sudo python3 execsnap.py cluster-drain node-a   --url http://127.0.0.1:8790 --token-file /var/lib/execsnap-cluster/admin.token
sudo python3 execsnap.py cluster-enable node-a   --url http://127.0.0.1:8790 --token-file /var/lib/execsnap-cluster/admin.token
```

Draining lets existing executions finish and excludes the node from new assignments. Cancellation ends a queued job immediately. For assigned executions it requests a stop, with ownership retained until the agent reports termination.

## Ownership and recovery

Assignments carry a persisted node session and unique fencing token. Claims, capacity accounting and state changes are transactional. A node can report only its own session's assignments with the matching token. Coordinator restart retains its identity, nodes, assignments and event history.

Each restored workload's PID-namespace supervisor watches a local ownership lease. The agent renews it only after a successful coordinator heartbeat. Agent loss, coordinator outage, expired lease, wrong boot identity or a malformed lease ends that namespace and its tasks. Cancellation also expires the local lease. The supervisor records its exit reason atomically. A normal zero exit is completed, a nonzero exit or expired lease is failed, and confirmed cancellation is cancelled. Missing outcome metadata keeps ownership unresolved. The watchdog runs in the supervisor independently of the agent process.

A missed heartbeat marks ownership unknown and keeps its slot reserved. The scheduler retains the assignment while its outcome is uncertain. An agent restarting on the same boot reconciles durable runtime identities and reports the outcome. A changed agent session or host boot with unresolved assignments requires operator reconciliation.

After stopping the owning agent and verifying that the execution has terminated, an administrator can record that confirmation.

```bash
sudo python3 execsnap.py cluster-fence JOB_ID --confirmed-stopped   --url http://127.0.0.1:8790 --token-file /var/lib/execsnap-cluster/admin.token
```

This confirmation ends the old assignment and changes its fencing token. Later reports with the old token are rejected. Submit a fresh run name for a replacement execution.

Preserve the coordinator database, including SQLite WAL state, and each agent's session/tasks directory. Use SQLite's backup API or stop the coordinator for a consistent database backup. The existing immutable-checkpoint backup covers the node's snapshot objects. Coordinator state and runtime ownership records have their own lifecycle.

An online coordinator database backup can be created without copying a live WAL:

```bash
python3 coordinator_backup.py /var/lib/execsnap-cluster/control.db /secure/backups/control-backup.db
```

The command uses SQLite's online backup API, verifies database integrity and the
cluster identity, and refuses to overwrite a destination. Protect the backup: it
contains coordinator state and credential hashes. This is a point-in-time backup,
not replicated state or automatic failover. Keep node stores and ownership records
separately, and reconcile running workloads before restoring coordinator state.

## Scope

The coordinator runs as one service with a local SQLite database. Nodes are trusted privileged Linux hosts. Placement uses per-node execution slots and labels. Checkpoints are provisioned onto nodes through the Phase 6 import workflow. Keep executable paths, dependencies and application data paths compatible with that checkpoint.

Node execution currently uses the single-process migration profile. Consistent checkpoint sets are described in PHASE8.md, group recovery in PHASE9.md, and Kubernetes request/deployment integration in PHASE10.md. Coordinator high availability remains later roadmap work.

## Verification

```bash
python3 -m unittest discover -s tests
sudo python3 tests/linux_coordination_smoke.py

# Run on the source of two compatible SSH-connected Linux hosts.
# Install this project on both hosts at /opt/execsnap.
sudo python3 tests/linux_coordination_smoke.py   --remote-node root@destination --remote-project /opt/execsnap
```

The native test creates a unique temporary store, coordinator and two agents. It verifies restored memory, independent cancellation, agent-loss fencing, same-boot agent restart, coordinator restart and outage fencing. Remote mode runs the second node over an SSH tunnel and verifies that the hosts have different boot identities. It stops its test agents and source process, leaving the printed diagnostics directory.

The portable tests cover concurrent claims, idempotent submission, capacity and label matching, stale and foreign reports, partitions, drain, cancellation, explicit fencing, coordinator persistence, scoped authentication and ownership lease validation.
