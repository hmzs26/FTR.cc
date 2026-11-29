"""ftr.py — FTR.cc reference implementation: single process, cooperative, stdlib only."""
from __future__ import annotations

import copy
import hashlib
import heapq
import json
import math
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

GENESIS = "0" * 16
MODULES = ("TO", "TX", "HM")


def canon(o: Any) -> str:
    return json.dumps(o, sort_keys=True, separators=(",", ":"))


def digest(o: Any) -> str:
    return hashlib.sha256(canon(o).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Params:
    wU: float = 1.0
    wR: float = 0.8
    wG: float = 0.6
    wN: float = 0.2
    wS: float = 0.3
    wF: float = 0.2
    wC: float = 0.5
    wX: float = 1.0
    theta_wake: float = 0.25       # Sleep if no proposal reaches this (fairness excluded)
    starvation_step: float = 0.05
    fixation_k: int = 3            # Consecutive no-progress quanta to reach full penalty
    cooldown: float = 5.0
    plan_nodes: int = 50           # Thread hmzs26 node budget per quantum
    snapshot_every: int = 25       # Log records between atomic snapshots
    consolidate_at: int = 64       # Episodic entries before consolidation


@dataclass
class Proposal:
    source: str
    action: dict
    utility: float = 0.0
    urgency: float = 0.0
    info_gain: float = 0.0
    novelty: float = 0.0
    confidence: float = 0.5
    cost: float = 0.0


def new_account() -> dict:
    return {
        "runtime": 0.0,
        "consecutive": 0,
        "no_progress": 0,
        "starvation_credit": 0.0,
        "cooldown_until": -1.0,
        "last_progress": 0.0,
    }


def initial_state(facts: Optional[dict] = None) -> dict:
    return {
        "tick": 0,
        "now": 0.0,
        "facts": dict(facts or {}),
        "experiences": [],
        "model": {},
        "timers": [],
        "last_event_id": 0,
        "idle": "ACTIVE",
        "spent": 0.0,
        "slept": 0.0,
        "noise": 0,
        "counts": {m: 0 for m in MODULES},
        "accounts": {m: new_account() for m in MODULES},
    }


# --- Pure state transition functions (Delta) ---

def apply_obs(state: dict, ev: dict, P: Params) -> dict:
    s = copy.deepcopy(state)
    s["last_event_id"] = max(s["last_event_id"], ev["id"])
    s["now"] = max(s["now"], ev["t"])
    s["spent"] += 0.001
    if ev["type"] == "noise":
        s["noise"] += 1
    elif ev["type"] == "fact":
        if s["facts"].get(ev["key"]) != ev["value"]:
            # Novel external information clears fixation and cooldowns
            for a in s["accounts"].values():
                a["no_progress"] = 0
                a["cooldown_until"] = -1.0
            s["facts"][ev["key"]] = ev["value"]
    return s


def apply_sleep(state: dict, until: float) -> dict:
    s = copy.deepcopy(state)
    s["slept"] += max(0.0, until - s["now"])
    s["idle"] = "LIGHT_IDLE" if until - s["now"] < 5.0 else "DEEP_IDLE"
    s["now"] = until
    due = [t for t in s["timers"] if t["t"] <= until]
    s["timers"] = [t for t in s["timers"] if t["t"] > until]
    for t in due:
        s["facts"]["timer:" + t["id"]] = True
    return s


def _posterior(hyps: dict, pred: dict, outcome: str, labels: int = 2) -> dict:
    post = {
        h: p * (0.9 if pred.get(h) == outcome else 0.1 / max(1, labels - 1))
        for h, p in hyps.items()
    }
    z = sum(post.values()) or 1.0
    return {h: v / z for h, v in post.items()}


def apply_result(state: dict, decision: dict, result: dict, P: Params) -> dict:
    s = copy.deepcopy(state)
    src, act, f = decision["source"], decision["action"], s["facts"]
    typ, progress = act["type"], bool(result.get("progress"))

    s["tick"] += 1
    s["idle"] = "ACTIVE"
    s["spent"] += result.get("cost", 0.0)
    s["now"] += result.get("dt", 0.1)
    s["counts"][src] += 1

    for m, a in s["accounts"].items():
        if m == src:
            a["runtime"] += result.get("cost", 0.0)
            a["consecutive"] += 1
            a["starvation_credit"] = 0.0
            if progress:
                a["no_progress"], a["last_progress"] = 0, s["now"]
            else:
                a["no_progress"] += 1
                if a["no_progress"] >= P.fixation_k:
                    a["cooldown_until"] = s["now"] + P.cooldown
        else:
            a["consecutive"] = 0
            a["starvation_credit"] = min(1.0, a["starvation_credit"] + P.starvation_step)

    if typ == "work":
        f["work_left"] = f.get("work_left", 0) - 1
    elif typ == "consume_result":
        f["result_consumed"] = True
    elif typ in ("poll", "scheduled_check") and result.get("ready"):
        f["result_ready"] = True
    elif typ == "set_timer":
        s["timers"].append({"id": act["id"], "t": act["at"]})
        s["timers"].sort(key=lambda x: (x["t"], x["id"]))
        f["eta_timer_set"] = True
    elif typ == "set_policy":
        f[act["key"]] = True
    elif typ == "experiment":
        spec = next(a for a in f["candidate_actions"] if a["name"] == act["name"])
        f["hyps"] = _posterior(f["hyps"], spec["pred"], result["outcome"])
        if max(f["hyps"].values()) >= 0.9:
            f["ambiguity_resolved"] = True

    s["experiences"].append((typ, int(progress)))
    if len(s["experiences"]) >= P.consolidate_at:
        for t, ok in s["experiences"]:
            n, k = s["model"].get(t, [0, 0])
            s["model"][t] = [n + 1, k + ok]
        s["experiences"] = []
    return s


# --- Three bounded proposal generators ---

def thread0(s: dict, P: Params) -> List[Proposal]:
    f, out = s["facts"], []
    if f.get("result_ready") and not f.get("result_consumed"):
        out.append(Proposal("TO", {"type": "consume_result"}, utility=1.0, urgency=0.5, cost=0.1, confidence=0.9))
    if f.get("work_left", 0) > 0:
        out.append(Proposal("TO", {"type": "work"}, utility=0.6, cost=0.1, confidence=0.8))
    eta = f.get("result_eta")
    if eta is not None and not f.get("result_ready") and not f.get("eta_timer_set"):
        out.append(Proposal("TO", {"type": "set_timer", "id": "eta", "at": eta}, utility=0.7, urgency=0.3, cost=0.05, confidence=0.9))
    if f.get("timer:eta") and not f.get("result_ready"):
        out.append(Proposal("TO", {"type": "scheduled_check"}, utility=0.8, urgency=0.5, cost=0.1, confidence=0.9))
    if f.get("broken"):
        out.append(Proposal("TO", {"type": "retry_fix"}, utility=0.6, urgency=0.2, cost=0.1, confidence=0.6))
    if f.get("tempted") and not f.get("avoid:poll") and not f.get("result_ready"):
        out.append(Proposal("TO", {"type": "poll"}, utility=0.3, cost=0.2, confidence=0.5))
    return out


def thread_x(s: dict, P: Params) -> List[Proposal]:
    stats: Dict[str, List[int]] = {}
    for t, ok in s["experiences"]:
        n, k = stats.get(t, [0, 0])
        stats[t] = [n + 1, k + ok]
    for t, (n, k) in s["model"].items():
        n0, k0 = stats.get(t, [0, 0])
        stats[t] = [n0 + n, k0 + k]

    out = []
    for t, (n, k) in sorted(stats.items()):
        if t == "poll" and n >= 3 and k == 0 and not s["facts"].get("avoid:poll"):
            out.append(
                Proposal(
                    "TX",
                    {"type": "set_policy", "key": "avoid:poll"},
                    utility=0.5,
                    novelty=0.5,
                    confidence=n / (n + 1),
                    cost=0.05,
                )
            )
    # Standing low-value filler proposal to test sleep-gate soundness
    out.append(Proposal("TX", {"type": "inspect_memory"}, utility=0.02, novelty=0.05, confidence=0.5, cost=0.05))
    return out


def _entropy(p: dict) -> float:
    return -sum(v * math.log2(v) for v in p.values() if v > 0)


def expected_utility(hyps: dict, a: dict) -> float:
    return sum(p * a["gain"].get(h, 0.0) for h, p in hyps.items())


def info_gain(hyps: dict, a: dict, labels=("x", "y")) -> float:
    exp_post = 0.0
    for o in labels:
        po = sum(p * (0.9 if a["pred"].get(h) == o else 0.1) for h, p in hyps.items())
        if po > 0:
            exp_post += po * _entropy(_posterior(hyps, a["pred"], o, len(labels)))
    return _entropy(hyps) - exp_post


def plan(
    hyps: dict,
    acts: List[dict],
    budget: int,
    horizon: int = 2,
    lam: float = 1.0,
    gamma: float = 0.9,
    stop: float = 0.9,
) -> Optional[dict]:
    """Budgeted best-first search over short action sequences (no posterior update inside rollout)."""
    if not hyps or max(hyps.values()) >= stop:
        return None
    frontier, tiebreak, nodes = [(0.0, 0, ())], 0, 0
    best_v, best_seq = -1e9, None
    byname = {a["name"]: a for a in acts}

    while frontier and nodes < budget:
        negv, _, seq = heapq.heappop(frontier)
        if len(seq) >= horizon:
            continue
        for a in acts:
            if a["name"] in seq:
                continue
            nodes += 1
            if nodes > budget:
                break
            v = -negv + (gamma ** len(seq)) * (
                expected_utility(hyps, a) + lam * info_gain(hyps, a) - a.get("cost", 0.0)
            )
            seq2 = seq + (a["name"],)
            if v > best_v:
                best_v, best_seq = v, seq2
            tiebreak += 1
            heapq.heappush(frontier, (-v, tiebreak, seq2))

    if best_seq is None:
        return None
    a0 = byname[best_seq[0]]
    return {
        "first": best_seq[0],
        "eu": expected_utility(hyps, a0),
        "ig": info_gain(hyps, a0),
        "nodes": nodes,
        "conf": max(hyps.values()),
    }


def thread_hm(s: dict, P: Params) -> List[Proposal]:
    f, out = s["facts"], []
    if f.get("hyps") and f.get("candidate_actions") and not f.get("ambiguity_resolved"):
        best = plan(f["hyps"], f["candidate_actions"], P.plan_nodes)
        if best:
            out.append(
                Proposal(
                    "HM",
                    {"type": "experiment", "name": best["first"]},
                    utility=best["eu"],
                    info_gain=best["ig"],
                    confidence=best["conf"],
                    cost=best["nodes"] * 0.001,
                )
            )
    out.append(Proposal("HM", {"type": "spawn_hypothesis"}, info_gain=0.02, confidence=0.4, cost=0.05))
    return out


def gather(s: dict, P: Params) -> List[Proposal]:
    return thread0(s, P) + thread_x(s, P) + thread_hm(s, P)


# --- Marginal-value scheduler ---

def fixation(acct: dict, P: Params) -> float:
    return min(1.0, acct["no_progress"] / P.fixation_k)


def base_score(p: Proposal, acct: dict, P: Params) -> float:
    return (
        P.wU * p.utility
        + P.wR * p.urgency
        + P.wG * p.info_gain
        + P.wN * p.novelty
        + P.wS * p.confidence
        - P.wC * p.cost
        - P.wX * fixation(acct, P)
    )


def select(props: List[Proposal], s: dict, P: Params) -> Optional[dict]:
    """Fairness may reorder work but never create it: the sleep gate excludes starvation credit."""
    best, best_key = None, None
    for p in props:
        a = s["accounts"][p.source]
        if a["cooldown_until"] > s["now"]:
            continue
        b = base_score(p, a, P)
        if b < P.theta_wake:
            continue
        full = b + P.wF * a["starvation_credit"]
        key = (round(full, 12), p.source, canon(p.action))
        if best_key is None or key > best_key:
            best_key = key
            best = {
                "source": p.source,
                "action": p.action,
                "score": round(full, 6),
                "tick": s["tick"],
                "key": digest({"tick": s["tick"], "source": p.source, "action": p.action}),
            }
    return best


# --- Hash-chained Write-Ahead Log (WAL) and Snapshots ---

class WAL:
    """Append-only, hash-chained, fsync'd log. A torn tail is truncated safely on open."""

    def __init__(self, path: str, sync: bool = True):
        self.path, self.sync, self.seq, self.prev = path, sync, 0, GENESIS
        for rec in self.records():
            self.seq, self.prev = rec["seq"], rec["hash"]

    def records(self) -> List[dict]:
        if not os.path.exists(self.path):
            return []
        with open(self.path, "rb") as fh:
            raw = fh.read()
        out, prev, good = [], GENESIS, 0
        for line in raw.splitlines(keepends=True):
            try:
                rec = json.loads(line)
                body = {k: rec[k] for k in ("seq", "kind", "body", "prev")}
                assert rec["prev"] == prev and rec["hash"] == digest(body) and line.endswith(b"\n")
            except Exception:
                break
            out.append(rec)
            prev = rec["hash"]
            good += len(line)
        if good < len(raw):
            with open(self.path, "r+b") as fh:
                fh.truncate(good)
        return out

    def append(self, kind: str, body: dict) -> dict:
        rec = {"seq": self.seq + 1, "kind": kind, "body": body, "prev": self.prev}
        rec["hash"] = digest({k: rec[k] for k in ("seq", "kind", "body", "prev")})
        with open(self.path, "ab") as fh:
            fh.write((canon(rec) + "\n").encode())
            fh.flush()
            if self.sync:
                os.fsync(fh.fileno())
        self.seq, self.prev = rec["seq"], rec["hash"]
        return rec


def save_snapshot(path: str, state: dict, seq: int) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump({"seq": seq, "state": state, "hash": digest(state)}, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load_snapshot(path: str):
    try:
        with open(path) as fh:
            d = json.load(fh)
        assert d["hash"] == digest(d["state"])
        return d["state"], d["seq"]
    except Exception:
        return None, 0


def fold(records: List[dict], state: dict, P: Params, after: int = 0):
    """Deterministic replay: fold WAL records into state. Returns (state, in_doubt_decision)."""
    pending = None
    for rec in records:
        if rec["seq"] <= after:
            continue
        k, b = rec["kind"], rec["body"]
        if k == "obs":
            state = apply_obs(state, b["event"], P)
        elif k == "sleep":
            state = apply_sleep(state, b["until"])
        elif k == "intent":
            pending = b["decision"]
        elif k == "result":
            state = apply_result(state, pending, b["result"], P)
            pending = None
        elif k == "hibernate":
            state = {**state, "idle": "HIBERNATE"}
    return state, pending


# --- Persistent Cooperative State Machine ---

class Crash(Exception):
    pass


class Machine:
    def __init__(
        self,
        workdir: str,
        env,
        P: Params = Params(),
        facts: Optional[dict] = None,
        crash=lambda point: None,
        sync: bool = True,
        idempotent: bool = True,
    ):
        os.makedirs(workdir, exist_ok=True)
        self.P, self.env, self.crash, self.idempotent = P, env, crash, idempotent
        self.wal = WAL(os.path.join(workdir, "wal.log"), sync)
        self.snap_path = os.path.join(workdir, "snapshot.json")
        self.snap_seq = 0
        self.state = initial_state(facts)
        self.recover()

    def recover(self) -> None:
        snap, seq = load_snapshot(self.snap_path)
        if snap is not None:
            self.state = snap
            self.snap_seq = seq
        self.state, pending = fold(self.wal.records(), self.state, self.P, after=seq)
        if pending is not None:
            # Intent logged without result: resolve via idempotency key
            d = pending if self.idempotent else {**pending, "key": pending["key"] + ":retry"}
            res = self.env.perform(d, self.state["now"])
            self.wal.append("result", {"result": res})
            self.state = apply_result(self.state, pending, res, self.P)

    def _next_wake(self, s: dict) -> Optional[float]:
        c = [t["t"] for t in s["timers"] if t["t"] > s["now"]]
        e = self.env.next_event_time()
        if e is not None:
            c.append(e)
        c += [a["cooldown_until"] for a in s["accounts"].values() if a["cooldown_until"] > s["now"]]
        return min(c) if c else None

    def step(self) -> str:
        s, P = self.state, self.P
        ev = self.env.poll_event(s["now"])
        if ev is not None:
            if ev["id"] > s["last_event_id"]:
                self.wal.append("obs", {"event": ev})
                self.crash("after_obs_log")
                self.state = apply_obs(s, ev, P)
            self.env.ack(ev["id"])
            return "obs"

        d = select(gather(s, P), s, P)
        if d is None:
            until = self._next_wake(s)
            if until is None:
                self.wal.append("hibernate", {})
                self.state = {**s, "idle": "HIBERNATE"}
                return "hibernate"
            self.wal.append("sleep", {"until": until})
            self.crash("after_sleep_log")
            self.state = apply_sleep(s, until)
            return "sleep"

        self.crash("before_intent")
        self.wal.append("intent", {"decision": d})
        self.crash("after_intent")
        res = self.env.perform(d, s["now"])
        self.crash("after_effect")
        self.wal.append("result", {"result": res})
        self.crash("after_result")
        self.state = apply_result(s, d, res, P)

        if self.wal.seq - self.snap_seq >= P.snapshot_every:
            save_snapshot(self.snap_path, self.state, self.wal.seq)
            self.snap_seq = self.wal.seq
        return "act"

    def run(self, max_steps: int = 100000) -> dict:
        for _ in range(max_steps):
            if self.step() == "hibernate":
                break
        return self.state


# --- Simulated External World ---

class Env:
    """Simulated external environment honoring idempotency keys."""

    def __init__(self, events=(), ready_at: float = 1e18, truth: Optional[dict] = None):
        self.script = sorted((dict(e) for e in events), key=lambda e: e["t"])
        for i, e in enumerate(self.script, 1):
            e["id"] = i
        self.acked, self.ledger, self.ready_at, self.truth = 0, {}, ready_at, truth or {}
        self.exec_ticks: List[int] = []

    def poll_event(self, now: float):
        for e in self.script:
            if e["id"] > self.acked:
                return e if e["t"] <= now else None
        return None

    def ack(self, eid: int) -> None:
        self.acked = max(self.acked, eid)

    def next_event_time(self):
        for e in self.script:
            if e["id"] > self.acked:
                return e["t"]
        return None

    def perform(self, d: dict, now: float) -> dict:
        if d["key"] in self.ledger:
            return self.ledger[d["key"]]
        a = d["action"]
        t = a["type"]
        res = {"cost": 1.0, "dt": 0.1, "progress": False}
        if t == "work":
            res.update(progress=True, dt=1.0)
        elif t == "consume_result":
            res.update(progress=True)
        elif t in ("poll", "scheduled_check"):
            ready = now >= self.ready_at
            res.update(progress=ready, ready=ready)
        elif t == "experiment":
            res.update(progress=True, outcome=self.truth[a["name"]])
        elif t in ("set_timer", "set_policy"):
            res.update(cost=0.0, progress=True)
        elif t == "inspect_memory":
            res.update(cost=0.1)
        elif t == "spawn_hypothesis":
            res.update(cost=0.5)
        self.exec_ticks.append(d["tick"])
        self.ledger[d["key"]] = res
        return res

    def duplicates(self) -> int:
        return len(self.exec_ticks) - len(set(self.exec_ticks))