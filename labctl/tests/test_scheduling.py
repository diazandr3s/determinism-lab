import unittest

from labctl.scheduling import (
    SCHEDULING_SCHEMA,
    default_scheduling,
    legacy_scheduling,
    normalize_scheduling,
    requires_preempt_rt,
    scheduling_summary,
)


class SchedulingContractTests(unittest.TestCase):
    def test_default_is_complete_and_non_rt(self):
        cfg = normalize_scheduling(default_scheduling())
        self.assertEqual(cfg["schema"], SCHEDULING_SCHEMA)
        self.assertEqual(cfg["scheduler"]["event_based"]["worker_threads"], 3)
        self.assertFalse(requires_preempt_rt(cfg))

    def test_legacy_k1_k2_meaning_is_preserved(self):
        cfg = normalize_scheduling(
            legacy_scheduling("k1,k2"), allow_legacy_equal_priority=True)
        self.assertEqual(cfg["dispatcher"], {"policy": "fifo", "priority": 80, "cpu": 5})
        self.assertEqual(cfg["roles"]["critical"], {
            "pool": "dedicated", "policy": "fifo", "priority": 80, "cpu_set": [7]})
        self.assertEqual(cfg["roles"]["ai"]["cpu_set"], [9])
        self.assertEqual(cfg["pm_qos_latency_us"], 0)

    def test_recommended_rt_configuration(self):
        cfg = default_scheduling()
        cfg["dispatcher"] = {"policy": "fifo", "priority": 99, "cpu": 5}
        cfg["roles"]["critical"] = {
            "pool": "dedicated", "policy": "fifo", "priority": 80, "cpu_set": [7]}
        cfg["roles"]["ai"] = {
            "pool": "dedicated", "policy": "other", "cpu_set": [9]}
        cfg["branch_flow"]["ai"] = {"mode": "keep_latest", "capacity": 1}
        normalized = normalize_scheduling(cfg)
        self.assertTrue(requires_preempt_rt(normalized))
        self.assertEqual(
            scheduling_summary(normalized),
            "EBS 3 workers · dispatcher FIFO 99@CPU5 · "
            "Critical dedicated FIFO 80@CPU7/backpressure · "
            "AI dedicated normal@CPU9/keep latest · PM-QoS off")

    def test_dispatcher_must_outrank_fifo_role(self):
        cfg = default_scheduling()
        cfg["dispatcher"] = {"policy": "fifo", "priority": 80, "cpu": 5}
        cfg["roles"]["critical"] = {
            "pool": "dedicated", "policy": "fifo", "priority": 80, "cpu_set": [7]}
        with self.assertRaisesRegex(ValueError, "greater"):
            normalize_scheduling(cfg)

    def test_deadline_invariants(self):
        cfg = default_scheduling()
        cfg["roles"]["critical"] = {
            "pool": "dedicated", "policy": "deadline", "cpu_set": [7],
            "deadline": {"runtime_us": 500, "deadline_us": 400, "period_us": 1000},
        }
        with self.assertRaisesRegex(ValueError, "runtime <= deadline <= period"):
            normalize_scheduling(cfg)

    def test_deadline_requires_dedicated_affinity(self):
        cfg = default_scheduling()
        cfg["roles"]["critical"] = {
            "pool": "shared", "policy": "deadline", "cpu_set": [],
            "deadline": {"runtime_us": 250, "deadline_us": 500, "period_us": 1000},
        }
        with self.assertRaisesRegex(ValueError, "dedicated pool"):
            normalize_scheduling(cfg)

    def test_dedicated_pool_may_remain_unpinned_but_shared_pool_cannot_claim_affinity(self):
        cfg = default_scheduling()
        cfg["roles"]["critical"]["pool"] = "dedicated"
        normalized = normalize_scheduling(cfg)
        self.assertEqual(normalized["roles"]["critical"]["cpu_set"], [])

        cfg["roles"]["critical"] = {
            "pool": "shared", "policy": "other", "cpu_set": [7]}
        with self.assertRaisesRegex(ValueError, "CPU affinity require a dedicated pool"):
            normalize_scheduling(cfg)

    def test_keep_latest_capacity_is_exactly_one(self):
        cfg = default_scheduling()
        cfg["branch_flow"]["ai"] = {"mode": "keep_latest", "capacity": 2}
        with self.assertRaisesRegex(ValueError, "must be 1"):
            normalize_scheduling(cfg)

    def test_greedy_rejects_thread_policy_controls(self):
        cfg = default_scheduling()
        cfg["scheduler"] = {"type": "greedy", "greedy": {"check_recession_period_ms": 1}}
        cfg["roles"]["critical"]["pool"] = "dedicated"
        cfg["roles"]["critical"]["cpu_set"] = [7]
        with self.assertRaisesRegex(ValueError, "unavailable with greedy"):
            normalize_scheduling(cfg)


if __name__ == "__main__":
    unittest.main()
