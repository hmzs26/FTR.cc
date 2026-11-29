"""test_ftr.py — Automated verification tests for FTR.cc invariants and benchmarks."""
import os
import sys
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from experiments.run_experiments import (
    scenario_ambiguity,
    scenario_crash,
    scenario_gate_ablation,
    scenario_learning,
    scenario_long,
    scenario_noise,
    scenario_replay,
    scenario_stuck,
    scenario_wait,
)


class TestFTRInvariants(unittest.TestCase):
    def test_waiting_uses_timer_and_sleeps(self):
        res = scenario_wait()
        self.assertTrue(res["success"])
        self.assertEqual(res["polls"], 1)
        self.assertEqual(res["checks"], 1)
        self.assertGreater(res["idle_ratio"], 0.6)

    def test_stuck_loop_halts_deterministically(self):
        res = scenario_stuck()
        self.assertEqual(res["attempts"], 2)
        self.assertEqual(res["final_idle"], "HIBERNATE")

    def test_long_productive_task_not_truncated(self):
        res = scenario_long(200)
        self.assertTrue(res["completed"])
        self.assertEqual(res["work_done"], 200)
        self.assertEqual(res["spent"], 200.0)

    def test_noise_storm_never_triggers_filler_work(self):
        res = scenario_noise(5000)
        self.assertEqual(res["actions"], 0)
        self.assertEqual(res["idle_ratio"], 1.0)
        self.assertEqual(res["final_idle"], "HIBERNATE")

    def test_ambiguity_resolved_by_information_gain(self):
        res = scenario_ambiguity()
        self.assertTrue(res["resolved"])
        self.assertEqual(res["hm_actions"], 1)
        self.assertEqual(res["posterior"]["h1"], 0.9)

    def test_crash_recovery_all_six_protocol_points(self):
        _, _, rows = scenario_crash()
        for point in (
            "before_intent",
            "after_intent",
            "after_effect",
            "after_result",
            "after_obs_log",
            "after_sleep_log",
        ):
            self.assertGreater(rows[point]["crashes"], 0)
            self.assertEqual(rows[point]["crashes"], rows[point]["state_identical"])
            self.assertEqual(rows[point]["duplicate_effects"], 0)
        # Without idempotency keys, crashes after_effect cause duplicate external effects
        self.assertGreater(rows["after_effect (no idempotency key)"]["duplicate_effects"], 0)

    def test_deterministic_replay_and_torn_tail_truncation(self):
        res = scenario_replay()
        self.assertTrue(res["identical"])
        self.assertTrue(res["torn_tail_dropped"])

    def test_thread_x_consolidates_recurrence_into_policy(self):
        res = scenario_learning(12)
        self.assertEqual(res["polls_executed"], 3)
        self.assertTrue(res["rule_learned"])

    def test_sleep_gate_excludes_starvation_credit(self):
        res = scenario_gate_ablation(200)
        gate = res["gate (fairness excluded)"]
        naive = res["naive (fairness included)"]
        self.assertEqual(gate["TX"], 0)
        self.assertEqual(gate["HM"], 0)
        self.assertGreater(naive["TX"] + naive["HM"], 0)


if __name__ == "__main__":
    unittest.main()