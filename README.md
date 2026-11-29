# FTR.cc — Restraint as Architecture


**A Single-Process Cooperative Runtime for Bounded, Recoverable, and Replayable Autonomous Agents**


> *"The machine may run forever, but no individual thought process gets an infinite budget."*


[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![Dependencies](https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen.svg)](#quickstart)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)


* **Compiler:** Hamza Sulyman
* **AI Usage:** 99% (ChatGPT, Gemini, Claude)
* **Genesis:** 14.08.2026 | **Gns:** 28th November, 2026


---


## Overview


Autonomous LLM agents are commonly implemented as unconstrained `while` loops around a model and a toolset. In production, that design fails in three recurring ways:


1. **Runaway Loops & Idle Polling:** Agents re-issue failing diagnostics or busy-poll unchanged endpoints, burning tokens without progress.
2. **Amnesia on Restart:** Process crashes or timeouts wipe out active subproblems, remaining budgets, and hypotheses in flight—while coarse transcript restarts risk re-executing non-idempotent side effects.
3. **Unstructured Concurrency:** Unsynchronized background workers mutate shared memory concurrently, causing lost updates and non-reproducible execution traces.


**FTR.cc** (*"Three Problems. Three Threads. One Process."*) treats these failures as **operating-system problems** rather than prompt-engineering problems. It implements a persistent, single-process, cooperative state machine $\mathcal{F} = (S, E, M, H, Q, A, \Pi, \Delta, L)$ with zero external dependencies.


---


## Architecture


```text
  external events (durable source, ack on consume)
         │
         ▼
    [ OBSERVE ] ──► log(obs) ──► S = ApplyObs(S, e) ──► ack(e.id)
         │
         ▼
  ┌──────────────┬──────────────┬────────────────┐
  │   Thread 0   │   Thread X   │ Thread hmzs26  │  Pure, bounded
  │  (Present)   │    (Past)    │    (Future)    │  proposal generators
  └──────┬───────┴──────┬───────┴───────┬────────┘
         └──────────────┼───────────────┘
                        ▼
               [ MARGINAL-VALUE ]
               [   SCHEDULER    ]
                 │            │
     max(base) >= θ_wake      │ max(base) < θ_wake
                 │            │
                 ▼            ▼
           log(intent)   log(sleep) / log(hibernate)
                 │            │
                 ▼            ▼
          Perform(d.key)  Wait for event / timer / cooldown
                 │
                 ▼
           log(result) ──► S = ApplyResult(S, d, r) ──► Snapshot every N records
```


### Core Components


* **Three Bounded Temporal Modules (Pure Proposal Generators):**
  * **Thread 0 (Present):** Reactive event loop and timer controller. Schedules future checks instead of busy-polling.
  * **Thread X (Past):** Dyna-style episodic memory and consolidation engine. Compresses repeated failures into policy rules (`avoid:<action>`).
  * **Thread hmzs26 (Future):** Model Predictive Control (MPC) style Bayesian hypothesis tracker and bounded best-first planner that selects high-information-gain experiments.
* **Marginal-Value Scheduler & True Idle ($\theta_{\text{wake}}$):** Scores proposals using expected utility, urgency, information gain, novelty, confidence, cost, and a fixation penalty for stalled modules. If no proposal clears $\theta_{\text{wake}}$ (evaluated *before* starvation credit so fairness never invents unrequested work), the runtime persists state and enters `LIGHT_IDLE`, `DEEP_IDLE`, or `HIBERNATE`.
* **Hash-Chained Write-Ahead Log (WAL) & Atomic Snapshots:** Logs `intent` before external side effects and `result` afterward, paired with deterministic idempotency keys `digest(tick, source, action)` and torn-tail truncation on crash recovery.


---


## Repository Structure


```text
FTR.cc/
├── README.md                          # Project overview, benchmarks, and quickstart
├── paper/
│   └── FTR_cc_Unified_Paper.md        # Complete unified research paper & formal specification
├── src/
│   ├── __init__.py
│   └── ftr.py                         # ~465-line stdlib-only reference runtime
├── experiments/
│   └── run_experiments.py             # Reproducible synthetic benchmark & ablation harness
└── tests/
    └── test_ftr.py                    # Unit & fault-injection test suite (unittest)
```


---


## Quickstart


Requires **Python 3.10+** (standard library only; no `pip install` needed).


```bash
# 1. Clone the repository
git clone https://github.com/hmzs26/FTR.cc.git
cd FTR.cc 


# 2. Run the automated unit & crash-recovery test suite
python3 -m unittest discover -s tests -v


# 3. Run all 9 synthetic benchmarks and ablations (outputs JSON)
python3 experiments/run_experiments.py
```


### Minimal Usage Example


```python
import tempfile
from src.ftr import Machine, Env, Params


# Task: result arrives at t=60, 20 units of productive work exist, and a tempting poll is available
machine = Machine(
    workdir=tempfile.mkdtemp(),
    env=Env(ready_at=60.0),
    P=Params(),
    sync=False,
    facts={"result_eta": 60.0, "work_left": 20, "tempted": True},
)


final_state = machine.run()
print({
    "result_consumed": final_state["facts"]["result_consumed"],  # True
    "final_idle_state": final_state["idle"],                     # "HIBERNATE"
    "idle_ratio": round(final_state["slept"] / final_state["now"], 2),  # 0.66
})
```


---


## Benchmark Summary (Synthetic Evaluation)


Running `python3 experiments/run_experiments.py` reproduces all results reported in Section 10 of `paper/FTR_cc_Unified_Paper.md`:


| Benchmark Scenario | Fixed-Cap Loop Baseline | FTR.cc Reference Runtime |
| :--- | :--- | :--- |
| **Wait for result ($t=60$) + 20 work units** | `Cap 10`: fails (`10` wasted calls)<br>`Cap 100`: `59` wasted polls | **Succeeds:** `1` poll, `1` scheduled check, idle ratio `0.66`, cost `23.0` |
| **Unfixable tool error** | `Cap 50`: `50` failed attempts | **Halts after `2` attempts** via fixation penalty, then `HIBERNATE` |
| **Long productive task (`200` units)** | `Cap 50`: truncated at `50/200` | **Completes `200/200`** with `0` wasted calls (cost `200.0`) |
| **Adversarial noise storm (`5,000` events)** | Acts on every noise event | **`0` actions** executed; idle ratio `1.0`; enters `HIBERNATE` |
| **Crash injection (6 WAL protocol points)** | State lost or side effects repeated | **`41/41` identical state hashes**, **`0` duplicate side effects** |
| **Replay & torn-tail recovery** | Non-deterministic interleaving | **Bit-identical state hashes** across folds; torn tail truncated |
| **Sleep-gate ablation (`starvation_credit`)** | Naive gate triggers unrequested work | Excluding fairness from gate yields **`0` unrequested actions** |


---


## Scope & Honest Limitations


* **Simulated Evaluation:** Current benchmarks validate runtime mechanics in a deterministic simulated environment. Integrating live stochastic LLM adapters (with content-addressed response caching) and measuring end-to-end API token savings is the next milestone.
* **Restraint vs. Alignment:** FTR.cc is an execution kernel for operational restraint (bounding loops, preserving state, preventing race conditions); it must be paired with application-level policy guardrails for semantic goal safety.