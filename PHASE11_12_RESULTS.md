# Phase 11/12 implementation and local acceptance — 30 November 2026

## Delivered scope

The original checkout now contains an opt-in replicated coordinator, offline
migration and recovery tooling, credential rotation, bounded request handling,
monitoring counts, and reproducible failure tests. SQLite deployments remain
compatible. Docker was not changed.

The supported profile is a bounded small cluster with a three-member etcd
authority, TLS/token authorization, at most 32 MiB of coordinator state, and
maintenance-window upgrades. It is not an unlimited-scale system or a claim
of universal production readiness.

## Recorded results

| Check | Observed result |
|---|---|
| Linux portable suite | 207 tests, OK, two skips |
| Windows portable suite | 206 tests, OK, six skips; subsequent 14-test replicated suite also passed |
| Real etcd leader loss and quorum loss | Passed on 3.4.30 and 3.6.16 |
| Three independent guest kernels | Passed using local KVM overlays |
| Leader network partition, minority refusal, rejoin | Passed on three VMs with etcd 3.6.16 |
| Suspended etcd member and resumed catch-up | Passed |
| Mutual TLS and role authorization | Passed; valid token accepted, absent/invalid tokens rejected |
| Native CRIU recovery with replicated authority | Passed on WSL with etcd 3.6.16: paused preparation, coordinator restart, partial-restore abort, fenced rollback |
| Concurrent HA stress, etcd 3.4.30 | 1,500 commits, 1,580 conflict retries, 361.02 seconds; no duplicate jobs |
| Concurrent HA stress, etcd 3.6.16 | 300 commits, 276 conflict retries, 51.11 seconds; no duplicate jobs |
| Multi-megabyte state | More than 2 MiB published/reconstructed; corruption rejected |
| Migration and recovery | SQLite import, live replicated export, empty-authority import, identity and request-key preservation passed |
| Unsafe recovery | Active/unresolved ownership and existing destination rejected |
| HTTP hardening | Connection cap, slow-client total deadline and failed-commit HTTP 503 tests passed |

The deliberate readiness/database errors printed by negative tests are expected;
the recorded suite outcomes are `OK`. The native evidence applies to WSL's
tested workloads. The guest network tests exercised the authority directly;
they did not exercise a production load balancer or deploy the user's EC2 fleet.

## Reproduce

From the project directory in Linux:

```bash
python3 -m unittest discover -s tests -q
python3 tests/linux_ha_smoke.py --native-recovery --stress-rounds 100
sudo python3 tests/linux_ha_vm.py \
  --image /var/tmp/execsnap-vms/source.qcow2 \
  --ssh-key /var/tmp/execsnap-vms/id_ed25519 \
  --etcd-bin-dir /var/tmp/execsnap-etcd-3.6.16
```

Put the chosen etcd/etcdctl directory first on PATH for the process/native smoke.
The 3.6.16 archive was downloaded from the official etcd release and verified
against its published SHA256SUMS before use. The VM harness creates fresh
overlays and never writes to the supplied backing image. It removes its guest
processes, private bridge/taps and narrowly scoped forwarding rule on exit.
Backing images and SSH credentials are prerequisites, not bundled artifacts.

Successful VM diagnostics: `/var/tmp/execsnap-ha-vm-5pe3imk3/result.json` and
per-member logs in that directory. Native diagnostics for etcd 3.6.16:
`/tmp/execsnap-cluster-mlv72wch`.

## Security and failure review findings addressed

- Authority reads require quorum; writes compare the current revision. No local
  file is an authority fallback. Partial uploads cannot publish partial state.
- Content hashes detect missing/corrupt chunks. Existing state cannot silently
  recreate missing ownership tables or a lost cluster identity.
- Read-only polls no longer republish unchanged state; local operations are
  serialized to prevent polling from starving agent heartbeats.
- Remote authority connections require TLS. Redirects are refused. Etcd token
  files reject symlinks, unsafe permissions, nonregular files and header content;
  they are reread for rotation. Token contents are not audit events.
- A gateway client certificate must have no CN when etcd authentication is on.
  Peer/server identities remain independently verified through CA and SANs.
- Recovery never clears uncertain execution ownership merely to make progress.
  Import requires quiescent state and an empty authority.

## Operational limits

All three VMs share one physical host. Tests here cover minutes, not days of
soak, and do not replace workload-specific capacity planning. The authority
still evaluates operations using whole SQLite copies; monitor latency and
conflict rates. Orphan chunks are retained deliberately: monitor etcd quota and
use the documented offline export/import procedure to reclaim an authority.
Never garbage-collect live chunks manually. Use a health-checked ingress for
API replica routing; automatic ingress provisioning is not included.

Administrator credential changes require coordinated API restarts. Etcd token
renewal is externally managed with atomic file replacement. Rolling mixed-version
upgrades and importing backups with active ownership are unsupported and must
not be treated as accepted production workflows.

Deployment commands and recovery procedures: [PHASE11_12.md](PHASE11_12.md) and
[OPERATIONS.md](OPERATIONS.md). These results establish the documented local
acceptance profile, not a blanket production certification.
