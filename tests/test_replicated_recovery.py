"""Run existing recovery failure scenarios with a fresh replica per operation."""
import unittest
import test_distributed_recovery as scenarios
from replicated_coordinator import ReplicatedCoordinator, FORMAT
from test_replicated_coordinator import MemoryAuthority


class PerOperationReplica:
    def __init__(self, store, clock, manager=None):
        self.store, self.clock, self.manager = store, clock, manager

    def __getattr__(self, name):
        if name in ('checkpoints', 'recoveries'):
            return PerOperationReplica(self.store, self.clock, name)
        def invoke(*args, **kwargs):
            with ReplicatedCoordinator(self.store, clock=self.clock).operation() as c:
                target = getattr(c, self.manager) if self.manager else c
                return getattr(target, name)(*args, **kwargs)
        return invoke


class ReplicatedRecoveryTests(unittest.TestCase):
    def test_recovery_failure_and_fencing_scenarios_across_replicas(self):
        for scenario in (
                'test_rollback_fences_all_originals_before_any_assignment',
                'test_partial_restore_failure_cancels_peers_without_release',
                'test_deadline_cancels_staged_jobs_and_preserves_sources',
                'test_lost_prepared_node_never_releases_and_keeps_ownership',
                'test_group_cancellation_keeps_committed_decision_and_waits_for_stops'):
            with self.subTest(scenario=scenario):
                case = scenarios.RecoveryTests(scenario)
                case.setUp()
                try:
                    store = MemoryAuthority()
                    with case.c.connect() as connection:
                        connection.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                    store.publish(0, FORMAT + case.database.read_bytes())
                    case.c = PerOperationReplica(store, lambda: case.now)
                    getattr(case, scenario)()
                finally:
                    case.doCleanups()
