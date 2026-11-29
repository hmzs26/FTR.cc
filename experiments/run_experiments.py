"""run_experiments.py — Synthetic evaluation harness for the FTR.cc reference implementation."""
from __future__ import annotations

import json
import os
import random
import sys
import tempfile

# Allow direct execution via `python3 experiments/run_experiments.py` from repo root
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from src import ftr
from src.ftr import Crash, Env, Machine, Params, WAL, digest, fold, initial_state

P = Params()


def fresh(prefix="ftr_"):
    return tempfile.mkdtemp(prefix=prefix)


# --- Baselines: naive fixed-cap loops ---

def baseline_wait(cap: int, ready_at: float) -> dict:
    for i in range(1, cap + 1):
        if i >= ready_at:
            return {"success": True, "calls": i, "wasted": i - 1}
    return {"success": False, "calls": cap, "wasted": cap}


def baseline_stuck(cap: int) -> dict:
    return {"success": False, "calls": cap, "wasted": cap}


def baseline_long(cap: int, units: int) -> dict:
    done = min(cap, units)
    return {"success": done == units, "calls": done, "wasted": 0}


# --- Scenarios A–I ---

def scenario_wait(ready_at: float = 60.0, work: int = 20) -> dict:
    m = Machine(
        fresh(),
        Env(ready_at=ready_at),
        P,
        sync=False,
        facts={"result_eta": ready_at, "work_left": work, "tempted": True},
    )
    s = m.run()
    return {
        "success": bool(s["facts"].get("result_consumed")),
        "polls": s["model"].get("poll", [0])[0] + sum(1 for t, _ in s["experiences"] if t == "poll"),
        "checks": sum(1 for t, _ in s["experiences"] if t == "scheduled_check"),
        "spent": round(s["spent"], 2),
        "idle_ratio": round(s["slept"] / s["now"], 3),
    }


def scenario_stuck() -> dict:
    s = Machine(fresh(), Env(), P, sync=False, facts={"broken": True}).run()
    return {
        "attempts": sum(1 for t, _ in s["experiences"] if t == "retry_fix"),
        "final_idle": s["idle"],
        "spent": round(s["spent"], 2),
    }


def scenario_long(units: int = 200) -> dict:
    s = Machine(fresh(), Env(), P, sync=False, facts={"work_left": units}).run()
    return {
        "completed": s["facts"]["work_left"] == 0,
        "work_done": s["counts"]["TO"],
        "spent": round(s["spent"], 2),
    }


def scenario_noise(n: int = 5000) -> dict:
    ev = [{"type": "noise", "t": float(i)} for i in range(1, n + 1)]
    s = Machine(fresh(), Env(ev), P, sync=False).run()
    return {
        "events": s["noise"],
        "actions": sum(s["counts"].values()),
        "idle_ratio": round(s["slept"] / s["now"], 3),
        "spent": round(s["spent"], 2),
        "final_idle": s["idle"],
    }


def scenario_ambiguity() -> dict:
    acts = [
        {"name": "ask_role", "pred": {"h1": "x", "h2": "y"}, "gain": {"h1": 0.1, "h2": 0.1}, "cost": 0.05},
        {"name": "tutorial", "pred": {"h1": "x", "h2": "x"}, "gain": {"h1": 0.3, "h2": 0.3}, "cost": 0.05},
    ]
    m = Machine(
        fresh(),
        Env(truth={"ask_role": "x", "tutorial": "x"}),
        P,
        sync=False,
        facts={"hyps": {"h1": 0.5, "h2": 0.5}, "candidate_actions": acts},
    )
    s = m.run()
    return {
        "resolved": bool(s["facts"].get("ambiguity_resolved")),
        "hm_actions": s["counts"]["HM"],
        "posterior": {k: round(v, 3) for k, v in s["facts"]["hyps"].items()},
    }


def mixed_facts() -> dict:
    return {"result_eta": 40.0, "work_left": 30, "tempted": True, "broken": False}


def mixed_env() -> Env:
    return Env([{"type": "noise", "t": float(i)} for i in range(5, 70, 5)], ready_at=40.0)


def run_reference():
    m = Machine(fresh(), mixed_env(), P, facts=mixed_facts(), sync=False)
    return digest(m.run()), len(m.wal.records())


def run_with_crash(point: str, nth: int, idempotent: bool = True):
    d, env, counter = fresh(), mixed_env(), {"n": 0}

    def hook(p: str):
        if p == point:
            counter["n"] += 1
            if counter["n"] == nth:
                raise Crash(p)

    try:
        Machine(d, env, P, facts=mixed_facts(), crash=hook, sync=False, idempotent=idempotent).run()
        crashed = False
    except Crash:
        crashed = True

    final = Machine(d, env, P, facts=mixed_facts(), sync=False, idempotent=idempotent).run()
    return crashed, digest(final), env.duplicates()


def scenario_crash(trials: int = 40, seed: int = 7):
    ref, nrec = run_reference()
    rnd = random.Random(seed)
    points = [
        "before_intent",
        "after_intent",
        "after_effect",
        "after_result",
        "after_obs_log",
        "after_sleep_log",
    ]
    rows = {}
    for p in points:
        ok = dup = n = 0
        for _ in range(trials // len(points) + 1):
            crashed, dg, dups = run_with_crash(p, rnd.randint(1, 8))
            if crashed:
                n += 1
                ok += dg == ref
                dup += dups
        rows[p] = {"crashes": n, "state_identical": ok, "duplicate_effects": dup}

    n = dup = same = 0
    for k in range(1, 9):
        crashed, dg, dups = run_with_crash("after_effect", k, idempotent=False)
        if crashed:
            n += 1
            dup += dups
            same += dg == ref
    rows["after_effect (no idempotency key)"] = {
        "crashes": n,
        "state_identical": same,
        "duplicate_effects": dup,
    }
    return ref, nrec, rows


def scenario_replay() -> dict:
    d = fresh()
    m = Machine(d, mixed_env(), P, facts=mixed_facts(), sync=False)
    final = digest(m.run())
    recs = WAL(d + "/wal.log").records()
    s1, _ = fold(recs, initial_state(mixed_facts()), P)
    s2, _ = fold(recs, initial_state(mixed_facts()), P)
    with open(d + "/wal.log", "ab") as fh:
        fh.write(b'{"seq": 999, "kind": "inte')  # Simulate a torn trailing write
    return {
        "identical": final == digest(s1) == digest(s2),
        "records": len(recs),
        "torn_tail_dropped": len(WAL(d + "/wal.log").records()) == len(recs),
    }


def scenario_learning(episodes: int = 12) -> dict:
    ev = [{"type": "fact", "key": "status", "value": i, "t": 10.0 * i} for i in range(1, episodes + 1)]
    s = Machine(fresh(), Env(ev, ready_at=1e18), P, sync=False, facts={"tempted": True}).run()
    polls = sum(1 for t, _ in s["experiences"] if t == "poll") + s["model"].get("poll", [0])[0]
    return {
        "episodes": episodes,
        "polls_executed": polls,
        "rule_learned": bool(s["facts"].get("avoid:poll")),
        "tx_actions": s["counts"]["TX"],
    }


def scenario_gate_ablation(units: int = 200) -> dict:
    def naive_select(props, s, P):
        best, best_key = None, None
        for p in props:
            a = s["accounts"][p.source]
            if a["cooldown_until"] > s["now"]:
                continue
            full = ftr.base_score(p, a, P) + P.wF * a["starvation_credit"]  # Fairness added BEFORE gate
            if full < P.theta_wake:
                continue
            key = (round(full, 12), p.source, ftr.canon(p.action))
            if best_key is None or key > best_key:
                best_key = key
                best = {
                    "source": p.source,
                    "action": p.action,
                    "score": round(full, 6),
                    "tick": s["tick"],
                    "key": ftr.digest({"tick": s["tick"], "source": p.source, "action": p.action}),
                }
        return best

    rows, original = {}, ftr.select
    for name, fn in (("gate (fairness excluded)", original), ("naive (fairness included)", naive_select)):
        ftr.select = fn
        try:
            s = Machine(fresh(), Env(), P, sync=False, facts={"work_left": units}).run(max_steps=3000)
        finally:
            ftr.select = original
        rows[name] = {
            "TO": s["counts"]["TO"],
            "TX": s["counts"]["TX"],
            "HM": s["counts"]["HM"],
            "spent": round(s["spent"], 1),
        }
    return rows


def run_all() -> dict:
    out = {
        "wait": scenario_wait(),
        "wait_baseline_cap10": baseline_wait(10, 60),
        "wait_baseline_cap100": baseline_wait(100, 60),
        "stuck": scenario_stuck(),
        "stuck_baseline_cap50": baseline_stuck(50),
        "long": scenario_long(),
        "long_baseline_cap10": baseline_long(10, 200),
        "long_baseline_cap50": baseline_long(50, 200),
        "noise": scenario_noise(),
        "ambiguity": scenario_ambiguity(),
    }
    ref, nrec, rows = scenario_crash()
    out["crash"] = {"reference": ref, "log_records": nrec, "by_point": rows}
    out["replay"] = scenario_replay()
    out["learning"] = scenario_learning()
    out["gate_ablation"] = scenario_gate_ablation()
    return out


if __name__ == "__main__":
    print(json.dumps(run_all(), indent=2))