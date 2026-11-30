# FTR.cc — Restraint as Architecture


**A Single-Process Cooperative Runtime for Bounded, Recoverable, and Replayable Autonomous Agents**


**Compiler:** Hamza Sulyman  
**AI Usage:** 99% (ChatGPT, Gemini, Claude)  
**Genesis:** 14.08.2026 | **Gns:** 28th November, 2026


---


## Abstract


Autonomous LLM agents are usually built as an unconstrained loop around a model and a set of tools. In production, this design fails in three recurring ways: it keeps running when it should stop (runaway loops and idle polling that burn tokens), it forgets what it was doing when the process dies (amnesia on restart), and it behaves differently from run to run when several workers mutate shared state (unstructured concurrency). Current remedies, such as static iteration caps, chat-log checkpoints, and prompt-level guardrails, treat symptoms rather than root causes.


This paper does two things. First, it grounds the three problems in published failure taxonomies, incident reports, and the documentation of modern agent and durable-execution infrastructure. Second, it presents **FTR.cc** (*"Three Problems. Three Threads. One Process."*) as a systems-level answer: one persistent, single-process, cooperative state machine in which three bounded modules (**Thread 0** for the present, **Thread X** for memory and learning, and **Thread hmzs26** for model-based planning) propose actions, a marginal-value scheduler decides which proposal runs or whether the machine should enter true sleep, and a write-ahead log (WAL) makes every transition recoverable and replayable.

Field evidence also mandates concrete runtime refinements: determinism must be engineered around model non-determinism via content-addressed logging, write-ahead logging provides *at-least-once* rather than *exact-once* side effects unless paired with idempotency keys and reconciliation, I/O must remain non-blocking while state commits are serialized, and operational restraint must be explicitly separated from goal-level alignment.

The paper includes formal algorithms and a complete, stdlib-only Python reference implementation (~465 lines) that passes synthetic benchmarks for loop restraint, true idle behavior, crash recovery across six protocol points, and deterministic replay.


---


## 1. Introduction


The move from stateless prompt-and-response interactions to long-running autonomous agents has fundamentally changed what can go wrong in software execution. A chat completion either returns or fails; an autonomous agent can run for hours, spend real money, invoke tools with irreversible external side effects, and be killed halfway through a state transition.


The standard industry response has been to layer rules onto the prompt or orchestration wrapper: cap the iterations, serialize the conversation transcript, or instruct multiple agents to coordinate. FTR.cc takes a different position. These failures are not prompt-engineering problems. They are **operating-system problems**—specifically **scheduling, persistence, and concurrency control**—and operating systems solved them decades ago using scheduler quanta, power-saving idle states, write-ahead logs, and single-writer state machines.


The guiding architectural invariant can be stated in one line:


> **The machine may run forever, but no individual thought process gets an infinite budget.**


By treating restraint—the capacity to bound computation, defer work, and enter true idle states when marginal utility drops—as a first-class systems property, FTR.cc transforms brittle, runaway agent scripts into deterministic, crash-resilient local daemons.


---


## 2. Three Structural Pathologies and Field Evidence


### 2.1 Runaway Loops and Wasted Tokens (Unbounded Execution)


* **The Problem:** An agent facing an ambiguous goal, a failing tool, or an unchanged environment tends to repeat itself: re-running the same diagnostic, re-issuing identical queries, or busy-polling a resource whose state has not changed.
* **Field Evidence:**
  * The **MAST study** of multi-agent LLM systems (UC Berkeley and collaborators) annotated $1,642$ execution traces across seven frameworks and identified $14$ failure modes grouped into three clusters: specification issues, inter-agent misalignment, and task verification and termination [1]. Termination and verification failures are structural, not merely model-quality defects, requiring better system design rather than larger models alone.
  * Practitioner failure catalogs document acute cost leaks, including a sub-agent that repeatedly executed an installation command hundreds of times over several hours (consuming $\approx 27\text{M}$ tokens) and a graph-based agent that executed thousands of redundant iterations at substantial financial cost for a trivial task [2]. Static-analysis tooling for LLM cost leaks similarly flags unbounded iteration settings as high severity [3].
  * **Idle waiting** represents a distinct, less visible form of waste. One measured case study observed a parent agent lacking an event-driven wake mechanism polling with 60-second waits; most waits timed out and re-read the entire conversation context, proving that a prompt rule stating *"do not poll"* cannot override a polling loop architecture [6]. Multi-agent lifecycle design records reach the same conclusion: agents waiting with no runnable work burn tokens on status chatter, meaning orchestration must live in deterministic runtime code rather than inside an LLM [7].
* **Why Current Mitigations Fall Short:** A hard cap such as `max_iterations` does not measure whether computation is producing progress. It abruptly truncates valid long-horizon workflows while still permitting every wasted iteration up to the cap [4]. Newer guard layers move toward progress-aware halting by draining an effort budget faster when no environment progress occurs [5]—the exact principle FTR.cc formalizes at the scheduler level.


### 2.2 Amnesia on Restart (Volatile State Management)


* **The Problem:** Agent operational state typically resides in volatile process memory (RAM). When the host process crashes, times out, or redeploys, the active task queue, current subproblem, remaining budget, and hypotheses under test vanish.
* **Field Evidence:**
  * Durable execution engineering analyses emphasize that in-process graph checkpoints are not durable execution: if the host process dies, active runtime execution dies with it [8].
  * Comparative evaluations of durable agent frameworks identify the dominant pattern as *"checkpoint and re-execute"*: state is saved at coarse step boundaries, and upon resume the in-flight step re-runs from its first line [9, 10]. Neither coarse checkpointing nor raw journal replay automatically makes side-effecting tool calls safe; asynchronous checkpoint writes also risk losing the latest state on sudden termination [9].
  * Runtimes built for crash safety highlight the concrete operational harm: re-executing non-idempotent tool calls can double-charge payment APIs or corrupt external records [11], while restarting from a cold transcript re-spends token budgets [12].
* **Why Current Mitigations Fall Short:** Serializing a chat transcript preserves *what was said*, not *what was being computed*, which subproblem was active, or which external side effect was in flight.


### 2.3 Unpredictable Behavior from Unstructured Concurrency


* **The Problem:** To achieve responsiveness or parallelism, systems spawn parallel workers or uncoordinated asynchronous tasks that mutate a shared scratchpad or memory store. Execution outcomes then depend on timing interleavings.
* **Field Evidence:**
  * Systems analyses of multi-agent tool sharing document classic **lost updates**: two concurrent agents read the same task record, each completes a subtask and writes back an incremented count, and one completion silently vanishes without an error or log entry [13]. A model cannot reason its way out of a race condition occurring in the milliseconds between read and write; ordering must be enforced below the model in the state layer [13].
  * Concurrency-control research on parallel coding agents identifies four failure classes specific to concurrent agents—*stale generation*, *phantom tool*, *causal cascade*, and *tool-effect reordering*—and notes that traditional database locking and rollback behave poorly for slow LLM workloads [14, 15]. Specialized coordination libraries now exist purely to prevent shared-key overwrites across agents [19].
* **Why Current Mitigations Fall Short:** Prompt instructions cannot enforce memory-ordering invariants. Every concurrent writer multiplies possible execution interleavings and makes bugs non-reproducible.


### 2.4 Summary of Pathologies and Architectural Responses


| Pathology | Typical Industry Response | What Field Evidence Shows | FTR.cc Architectural Response |
| :--- | :--- | :--- | :--- |
| **Runaway loops & idle polling** | Static iteration caps (`max_iter`), output string checks | Caps are blunt; polling by an idle agent is a structural loop defect | Marginal-value scheduler, fixation penalty, event-driven true idle ($\theta_{\text{wake}}$) |
| **Amnesia on restart** | Transcript or coarse node-boundary checkpoints | In-flight steps still re-run; external side effects may repeat | Write-ahead intent & result log (WAL), atomic snapshots, idempotent replay |
| **Unpredictable concurrency** | Parallel workers plus prompt coordination rules | Lost updates, stale state, unreproducible execution traces | Single-process cooperative loop, serialized state transitions, one authoritative state |


---


## 3. Positioning Against Existing Work


FTR.cc does not claim that durable or deterministic agent infrastructure is unprecedented. Several complementary mechanisms exist in modern systems engineering:


* **Durable execution engines** (such as Temporal, DBOS, Inngest, and durable workflow wrappers) journal completed steps so a crash loses at most the step in flight [8, 9, 10].
* **Event-sourced agent runtimes** (such as ActiveGraph) treat an append-only log as the single source of truth, supporting deterministic replay, branching, and lineage, while noting that replay latency grows with log length unless paired with compaction and idempotency controls [16]. Replay debuggers likewise record model/tool events for time-travel inspection [18].
* **Deterministic execution layers** advocate a single-threaded deterministic core, logical clocks, and idempotency keys derived from session, turn, and tool event identifiers [17].
* **Progress-aware harnesses** meter effort budgets against external stagnation rather than raw iteration counts [5].


The contribution of FTR.cc is **architectural integration and restraint-first scheduling**. Rather than treating loop termination, crash recovery, and state synchronization as separate add-on libraries, FTR.cc unifies the scheduler, episodic/consolidated memory, bounded model-based planner, true idle policy, and hash-chained write-ahead log inside a single cooperative state machine—and elevates **doing nothing** (entering sleep when marginal value is below threshold) into a formal scheduling decision.


---


## 4. The FTR.cc Architecture


### 4.1 Formal State Machine Specification


FTR.cc is defined as a persistent state machine:


$$\mathcal{F} = (S, E, M, H, Q, A, \Pi, \Delta, L)$$


where:
* $S$: Current world and process state.
* $E$: Incoming observations and external events.
* $M$: Episodic and consolidated memory structures.
* $H$: Active hypotheses and competing world models.
* $Q$: Pending events, tasks, timers, and scheduled reviews.
* $A$: Available actions and tool interfaces.
* $\Pi$: Scheduler and marginal-value decision policy.
* $\Delta$: Pure state-transition function.
* $L$: Durable, hash-chained append-only write-ahead log.


A single state transition is governed purely by:


$$(S_{t+1}, M_{t+1}, H_{t+1}, Q_{t+1}) = \Delta(S_t, M_t, H_t, Q_t, a_t, o_t)$$


While the machine's operational lifetime is conceptually unbounded ($\text{Lifetime} \to \infty$), every individual scheduler episode is strictly bounded by a compute/cost budget $B$:


$$\text{EpisodeCost} \le B$$


FTR.cc therefore guarantees **local yield points** rather than global halting: no single reasoning module can monopolize the process indefinitely.


### 4.2 Three Bounded Temporal Modules


The three "threads" in FTR.cc are **bounded proposal generators** invoked cooperatively by the scheduler—not preemptive OS threads mutating shared memory. None owns the machine.


| Module | Temporal Role | Computational Analogue | Core Data Structures | Typical Failure Modes | Resource & Failure Controls |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Thread 0** | **Present** | Reactive event loop & controller (`asyncio`-style) | Current state snapshot, priority event queue, timer heap, feasible actions | Busy-waiting, action churn, starvation of reflection | Callback budget, cooldowns, fixation penalty, event-triggered wake |
| **Thread X** | **Past** | Episodic memory + adaptive learner (Dyna-style) | Append-only experience log, retrieval indices, semantic statistics, policy cache, exception register | Historical overfitting, stale rules, unbounded memory growth | Retrieval cap, recency/confidence decay, counterexample tracking, consolidation |
| **Thread hmzs26** | **Future** | Bounded model-based planner & hypothesis manager (MPC-style) | Competing hypotheses, posterior probabilities, action transition models, search frontier | Unbounded search ($`O(b^d)`$), analysis paralysis, model fantasy | Depth & node budgets, stopping confidence threshold, short-horizon replanning |


* **Thread 0 (Present):** Observes incoming events, dispatches immediate feasible actions, schedules timers for pending external results, and yields to sleep when no runnable work clears the utility threshold.  
  *Principle:* **Remain indefinitely available; do not remain indefinitely busy.**
* **Thread X (Past):** Records $(s_t, a_t, o_t, \text{progress})$ experiences in an episodic store and periodically consolidates repeated encounters into compact rules—separating raw *redundancy* (repetition that bloats context) from *consolidation* (structural rules such as policy overrides and exception registers).  
  *Principle:* **Remember enough to learn; forget enough to remain adaptable.**
* **Thread hmzs26 (Future):** Maintains competing interpretations $h \in H$ of ambiguous situations, updates posteriors via Bayes' rule $P(h \mid o) \propto P(h) L(o \mid h)$, and evaluates short-horizon action sequences by expected utility plus expected information gain minus cost. Like Model Predictive Control (MPC), it executes only the first step of a plan before re-observing reality so model errors do not compound over long imagined rollouts.  
  *Principle:* **Question until further questioning is worth less than acting.**


### 4.3 Marginal-Value Scheduler and True Idle


Each module emits candidate `Proposal` objects scored by an integrated marginal-value rule:


$$\text{Score}_i = w_U U_i + w_R R_i + w_G G_i + w_N N_i + w_S C^{\text{conf}}_i + w_F F_i - w_C K_i - w_X X_i$$


where:
* $U_i$: Expected utility of the action.
* $R_i$: Urgency / deadline pressure.
* $G_i$: Expected information gain (entropy reduction over $H$).
* $N_i$: Novelty relative to recent actions/states.
* $C^{\text{conf}}_i$: Model or rule confidence.
* $F_i$: Starvation credit (fairness term inspired by Linux CFS / EEVDF virtual runtime accounting).
* $K_i$: Estimated compute, token, or tool cost.
* $X_i$: Fixation penalty, which increases monotonically when a module consumes consecutive quanta without producing external progress.


The weights $(w_U, w_R, w_G, w_N, w_S, w_F, w_C, w_X)$ are configurable domain hyperparameters calibrated empirically rather than fixed universal constants.


**True Idle and Sleep States.** If no eligible proposal clears the wake threshold $\theta_{\text{wake}}$ (evaluated *before* adding starvation credit; see Section 5.7) and no urgent deadline requires immediate execution, the runtime persists its state and enters true sleep:


$$\max_i \text{BaseScore}_i < \theta_{\text{wake}} \implies \text{Persist State} \implies \text{Sleep}$$


Mirroring CPU idle governors (`cpuidle`), FTR.cc supports four operational power/activity states:
1. **`ACTIVE`**: Immediate execution of selected proposals.
2. **`LIGHT_IDLE`**: Short-duration sleep with a scheduled periodic review timer.
3. **`DEEP_IDLE`**: Long-duration sleep; wakes strictly on external event arrival, timer expiration, or cooldown expiry.
4. **`HIBERNATE`**: All wake sources exhausted; state is durably persisted and the process exits cleanly until an external restart or event trigger occurs.


### 4.4 Write-Ahead Logging (WAL) and Crash Recovery


Persistence follows database recovery discipline (analogous to PostgreSQL/SQLite WAL):
1. **Intent Phase:** Before executing any external action, the runtime appends an `intent` record containing the serialized decision and deterministic idempotency key to the append-only, hash-chained log and flushes (`fsync`) to disk.
2. **Execution Phase:** The runtime performs the action within its allocated budget.
3. **Result Phase:** Once the outcome is observed, the runtime appends a `result` record and applies the pure transition function $\Delta$ to advance $S$.


Periodic atomic snapshots (`snapshot.json`) bound recovery time. On startup or crash recovery, FTR.cc loads the latest verified snapshot, truncates any torn trailing log line, and deterministically folds subsequent log records forward.


### 4.5 Determinism Through Single-Process Cooperation


FTR.cc executes inside a single cooperative event loop with one authoritative state object $S$ and immutable event records. Because proposal generators are pure functions of $S$ that yield at explicit step boundaries and never mutate state directly, memory race conditions and lost updates are eliminated by construction.


---


## 5. Production Refinements Demanded by Field Evidence


Comparing the initial architectural concept against production failure reports and building the reference implementation exposed eight critical systems boundaries that must be enforced in practice:


1. **Determinism is a Property of the Runtime, Not the Model:** Scheduler decisions and state transitions are 100% deterministic, whereas LLM completions and external API calls are stochastic. FTR.cc must record every model response and tool payload in content-addressed log entries and serve those recorded outputs during replay, paired with a logical clock and deterministic identifiers [12, 16, 17].
2. **Write-Ahead Logging Yields At-Least-Once, Not Exact-Once, Side Effects:** If a crash occurs *after* an external tool mutates the world (`after_effect`) but *before* the `result` record is flushed to disk, recovery will see an unresolved `intent` and re-issue the action [9, 10]. Therefore, every decision carries a deterministic idempotency key `hash(tick, source, action)`, and external tools must be classified into three tiers:
   * *Retry-Safe (Read-Only):* Safe to re-execute directly.
   * *Reconcilable:* Query the external system first to verify whether the effect already committed before retrying [11].
   * *Unsafe (Non-Idempotent & Non-Reconcilable):* Require explicit human-in-the-loop approval before execution.
3. **Single-Threaded State Commits Must Not Mean Blocking I/O:** Synchronously blocking the event loop on a 15-second LLM API call stalls responsiveness. In production, model and tool I/O should execute asynchronously (`asyncio`), while state mutations and WAL appends remain strictly serialized in commit order.
4. **Versioned State for External Sub-Workers:** Where external parallel workers are unavoidable, shared records must use optimistic concurrency control (compare-and-swap version checks) rather than blind overwrites so stale writes fail explicitly [13].
5. **Log Compaction is a Correctness Requirement:** Because replay time grows linearly with log length $O(|L|)$ [16], periodic snapshotting and Thread X memory consolidation are mandatory to prevent unbounded disk and context growth.
6. **External Grounding for Progress Signals:** The fixation penalty $X_i$ must be driven by objective external progress signals (new fact observed, unit test passed, goal predicate satisfied, external work unit completed)—never by an LLM's self-assessment of whether it is making progress [5].
7. **Fairness May Reorder Work, Never Create It:** Building and ablating the reference implementation revealed a subtle scheduling bug: if `starvation_credit` ($w_F F_i$) is added *before* testing against $\theta_{\text{wake}}$, a module sitting idle during a long productive task eventually accumulates enough credit to push a trivial filler proposal (e.g., `inspect_memory`) above $\theta_{\text{wake}}$, causing the machine to perform unrequested work instead of sleeping. **Fix:** The sleep gate $`\max_i \text{BaseScore}_i \ge \theta_{\text{wake}}`$ must exclude fairness credit; starvation credit only orders proposals that have already cleared the gate.
8. **Separation of Operational Restraint and Goal Alignment:** FTR.cc acts as an *operating system kernel for execution restraint*—guaranteeing bounded loops, crash durability, and race-free memory. However, runtime reliability does not equate to goal safety: a well-behaved daemon can execute a misaligned objective with high efficiency. Kernel restraint must therefore be paired with external application-level policy and permission guardrails.


---


## 6. Formal Specification and Algorithms


### 6.1 Data Model


All runtime state is represented as a single JSON-serializable structure so it can be deterministically hashed (`SHA-256`), snapshotted, and compared byte-for-byte.


| Object | Fields | Architectural Invariant |
| :--- | :--- | :--- |
| **State $S$** | `tick`, `now`, `facts`, `experiences`, `model`, `timers`, `last_event_id`, `idle`, `spent`, `slept`, `noise`, `counts`, `accounts` | Immutable in place; only pure transition functions $\Delta$ return a new $S'$. |
| **Event $e$** | `id`, `type`, `t`, `key`, `value` | Monotonically increasing `id`; redelivered until acknowledged (`ack`). |
| **Proposal $p$** | `source`, `action`, `utility`, `urgency`, `info_gain`, `novelty`, `confidence`, `cost` | Emitted by pure, side-effect-free generators (`TO`, `TX`, `HM`). |
| **Decision $d$** | `source`, `action`, `score`, `tick`, `key` | `key = digest(tick, source, action)` serves as the external idempotency key. |
| **Account $a$** | `runtime`, `consecutive`, `no_progress`, `starvation_credit`, `cooldown_until`, `last_progress` | Maintained per module (`TO`, `TX`, `HM`) to track fixation and fairness. |


### 6.2 WAL Record Types and Hash Chain


Each log record carries a sequence number `seq`, record `kind`, `body`, the `prev` record hash (starting from `GENESIS = "0"*16`), and its own `hash = digest(seq, kind, body, prev)`:


| Record `kind` | Written When | Replay Effect (`fold`) |
| :--- | :--- | :--- |
| `obs` | An external event is consumed (before state update) | $S \leftarrow \text{ApplyObs}(S, \text{event})$ |
| `sleep` | No proposal clears $\theta_{\text{wake}}$, wake time $u$ exists | $S \leftarrow \text{ApplySleep}(S, u)$ (advances clock, fires due timers) |
| `intent` | A proposal $d$ is selected (before external execution) | Sets `pending = d` |
| `result` | The external outcome $r$ is received | $S \leftarrow \text{ApplyResult}(S, \text{pending}, r)$; clears `pending` |
| `hibernate` | No proposal clears $\theta_{\text{wake}}$ and no wake sources remain | Sets `S.idle = "HIBERNATE"` |


### 6.3 Six Core Algorithms


#### Algorithm 1: Main Cooperative Loop
```text
loop:
    e <- source.poll(S.now)
    if e is not None:
        if e.id > S.last_event_id:
            LOG("obs", e)
            S <- ApplyObs(S, e)
        source.ack(e.id)
        continue


    P <- Thread0(S) ++ ThreadX(S) ++ ThreadHM(S)
    d <- Select(P, S)                        # Algorithm 2


    if d is None:
        u <- NextWake(S)                     # min(timers, next_event, cooldown_ends)
        if u is None:
            LOG("hibernate", {})
            S.idle <- "HIBERNATE"
            stop
        LOG("sleep", u)
        S <- ApplySleep(S, u)
        continue


    LOG("intent", d)                         # Write-ahead intent
    r <- Perform(d)                          # Idempotent under d.key
    LOG("result", r)
    S <- ApplyResult(S, d, r)                # Algorithm 3 (includes consolidation)


    if records_since_last_snapshot >= N:
        SaveSnapshot(S)
```


#### Algorithm 2: Marginal-Value Selection with Sleep Gate
```text
Select(P, S):
    best <- None
    best_key <- None
    for p in P:
        a <- S.accounts[p.source]
        if a.cooldown_until > S.now:
            continue
        fix <- min(1.0, a.no_progress / fixation_k)
        b <- wU*p.utility + wR*p.urgency + wG*p.info_gain + wN*p.novelty
             + wS*p.confidence - wC*p.cost - wX*fix
        if b < theta_wake:                   # Sleep gate excludes starvation_credit
            continue
        full <- b + wF * a.starvation_credit # Fairness orders only qualifying work
        key <- (round(full, 12), p.source, canon(p.action))
        if best_key is None or key > best_key:
            best_key <- key
            best <- Decision(p.source, p.action, full, S.tick, digest(S.tick, p.source, p.action))
    return best
```


#### Algorithm 3: Accounting, Fixation, Cooldown, and Novelty Reset
```text
ApplyResult(S, d, r):
    S.tick += 1; S.now += r.dt; S.spent += r.cost; S.counts[d.source] += 1
    for m, a in S.accounts:
        if m == d.source:
            a.runtime += r.cost; a.consecutive += 1; a.starvation_credit <- 0
            if r.progress:
                a.no_progress <- 0; a.last_progress <- S.now
            else:
                a.no_progress += 1
                if a.no_progress >= fixation_k:
                    a.cooldown_until <- S.now + cooldown
        else:
            a.consecutive <- 0
            a.starvation_credit <- min(1.0, a.starvation_credit + starvation_step)
    apply d.action state updates to S.facts and S.timers
    append (d.action.type, int(r.progress)) to S.experiences
    if len(S.experiences) >= consolidate_at:
        Consolidate(S)                       # Algorithm 6
    return S


ApplyObs(S, e):
    if e.type == "fact" and S.facts.get(e.key) != e.value:
        for a in S.accounts.values():
            a.no_progress <- 0; a.cooldown_until <- -1.0   # New world info clears fixation
        S.facts[e.key] <- e.value
    return S
```


#### Algorithm 4: Crash Recovery and Log Folding
```text
Recover():
    S, s0 <- LoadSnapshot() or (InitialState(), 0)
    pending <- None
    for rec in WAL.records() where rec.seq > s0:   # Verified hash chain; torn tail truncated
        match rec.kind:
            "obs":       S <- ApplyObs(S, rec.body.event)
            "sleep":     S <- ApplySleep(S, rec.body.until)
            "intent":    pending <- rec.body.decision
            "result":    S <- ApplyResult(S, pending, rec.body.result); pending <- None
            "hibernate": S.idle <- "HIBERNATE"
    if pending is not None:                        # In-doubt action: intent logged, result missing
        r <- Perform(pending)                      # Re-invoked with identical idempotency key
        LOG("result", r)
        S <- ApplyResult(S, pending, r)
```


#### Algorithm 5: Bounded Model-Based Planning (`Thread hmzs26`)
```text
Plan(H, A, budget, horizon, lambda, gamma, stop):
    if not H or max(H.values()) >= stop:
        return None                                # Confident enough: stop questioning
    frontier <- [(0.0, 0, ())]                     # Max-heap by cumulative discounted value
    nodes <- 0; best <- (-inf, None)
    while frontier and nodes < budget:
        (v, _, seq) <- pop_max(frontier)
        if len(seq) >= horizon:
            continue
        for a in A where a.name not in seq:
            nodes += 1
            if nodes > budget: break
            v_next <- v + (gamma ** len(seq)) * (EU(a | H) + lambda * IG(a | H) - a.cost)
            push(frontier, (v_next, tiebreak, seq + (a.name,)))
            best <- max(best, (v_next, seq + (a.name,)))
    return first action of best.seq (with EU, IG, nodes, max(H))
```


where expected utility and expected information gain are:


$$\text{EU}(a \mid H) = \sum_{h \in H} P(h) \cdot \text{gain}(a, h), \qquad \text{IG}(a \mid H) = \mathcal{H}(H) - \sum_{o} P(o \mid a) \mathcal{H}(H \mid o)$$


#### Algorithm 6: Episodic Consolidation and Policy Induction (`Thread X`)
```text
Consolidate(S):
    for (act_type, ok) in S.experiences:
        S.model[act_type].n += 1
        S.model[act_type].k += ok
    S.experiences <- []


ThreadX(S):
    aggregate (n, k) counts across S.experiences and S.model
    for each act_type with n >= 3 and k == 0 and not S.facts.get("avoid:" + act_type):
        emit Proposal("TX", {"type": "set_policy", "key": "avoid:" + act_type},
                      utility=0.5, novelty=0.5, confidence=n/(n+1), cost=0.05)
    always emit Proposal("TX", {"type": "inspect_memory"},
                         utility=0.02, novelty=0.05, confidence=0.5, cost=0.05)
```


### 6.4 Formal Properties & Asymptotic Complexity


* **P1 (Bounded Episode):** Every step executes at most one external action and performs bounded internal computation ($`O(\vert F \vert + \vert M_{\text{ep}} \vert)`$ for Thread 0/X and $`O(\text{plan}_{\text{nodes}} \times \vert H \vert)`$ for Thread `hmzs26`).
* **P2 (Sleep Soundness):** No action is executed unless at least one eligible proposal satisfies $\text{BaseScore}(p) \ge \theta_{\text{wake}}$.
* **P3 (Replay Equivalence):** Folding a valid WAL prefix from a verified snapshot reconstructs the exact bit-identical state hash of an uninterrupted execution, provided proposal generators and $\Delta$ are pure functions of $S$ and `Perform` is idempotent under `decision.key`.
* **P4 (Bounded Repetition):** Given a repeated unproductive action with initial fairness-free score $s_0$, fixation weight $w_X$, and fixation horizon $k$, the module halts once $s_0 - w_X \min(1, m/k) < \theta_{\text{wake}}$, which occurs after:


$$m = \left\lfloor \frac{k \cdot (s_0 - \theta_{\text{wake}})}{w_X} \right\rfloor + 1 \quad \text{consecutive failures}$$


*(assuming $`s_0 - w_X < \theta_{\text{wake}}`$; production deployments additionally enforce an absolute stagnation circuit-breaker that hibernates after two expired cooldowns without progress).*


| Runtime Operation | Asymptotic Cost per Step |
| :--- | :--- |
| Gather Proposals | $`O(\vert F \vert + \vert M_{\text{ep}} \vert) + O(\text{plan}_{\text{nodes}} \times \vert H \vert)`$ |
| Scheduler Selection | $`O(\vert P \vert)`$ |
| State Transition $\Delta$ | $`O(\vert S \vert)`$ (via deep copy in reference implementation; $`O(\log \vert S \vert)`$ with persistent trees) |
| WAL Append | $`O(1)`$ amortized + 1 `fsync` |
| Crash Recovery | $`O(\vert \text{Snapshot} \vert + \vert \text{WAL}_{\text{tail}} \vert)`$ |


---


## 7. Complete Reference Implementation (`ftr.py`)


The following ~465-line Python 3.10+ implementation uses **only the Python standard library** and realizes every algorithm in Section 6.


```python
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
```


---


## 8. Worked Scenarios


The following scenarios illustrate conditional module activation across distinct problem structures:


1. **Waiting for an External Result:** A student submits an exam whose result releases tomorrow at `09:00`, while other study tasks are available. **Thread 0** schedules one timer at the release timestamp and executes available study work now; **Thread X** notes that pre-release portal checks rarely yield new state; **Thread hmzs26** confirms the problem definition is already unambiguous. The machine does not busy-poll and does not halt—it puts the waiting subproblem to sleep until the scheduled timer fires.
2. **Recurring Failure Consolidation:** Three study plans demanding 2–3 hours/day fail against a 45-minute/day availability constraint. **Thread X** consolidates the repeated failures into an explicit rule (`oversized_baseline`), **Thread hmzs26** runs a brief verification check to ensure a 30–45 minute block still satisfies the objective, and **Thread 0** executes today's block. Redundancy is compressed into policy rather than repeated failure.
3. **Ambiguous Objective Exploration:** Given an underspecified career goal (*"backend, cloud, or security"*), **Thread hmzs26** scores highest by formulating competing hypotheses and proposing a low-cost discriminating experiment, **Thread X** cross-references past engagement, and **Thread 0** executes a bounded two-week experiment before replanning from observed outcomes.


---


## 9. Evaluation Plan and Falsifiable Claims


To evaluate FTR.cc rigorously as a computational runtime before deploying against stochastic LLM APIs, the architecture is tested against three falsifiable claims:


1. **Token / Cost Restraint:** At equal task completion, FTR.cc incurs strictly lower execution cost than a fixed-cap loop on tasks containing waiting intervals, unfixable tool errors, or high-volume low-value noise, without prematurely truncating long productive tasks.
2. **Crash & Idempotency Safety:** Under fault injection across all six WAL protocol points (`before_intent`, `after_intent`, `after_effect`, `after_result`, `after_obs_log`, `after_sleep_log`), recovery reproduces bit-identical state hashes and zero duplicate side effects when actions honor idempotency keys.
3. **Replay Determinism:** Folding a recorded WAL twice from the initial state produces identical state hashes matching the uninterrupted run, and safely truncates torn trailing writes.


---


## 10. Experimental Results & Reproducible Test Harness


The synthetic evaluation suite (`experiments.py`) executes nine scenarios comparing FTR.cc against fixed-cap baselines and ablations. *Note: These measurements validate the deterministic runtime mechanisms in a simulated environment; measuring end-to-end token savings on live LLM workloads remains future work.*


### 10.1 Loop Restraint vs. Fixed-Cap Baselines


| Scenario | Fixed-Cap Loop Baseline | FTR.cc Reference Runtime |
| :--- | :--- | :--- |
| **Wait for result at $t = 60$** (with 20 units of other work & tempting poll) | `Cap 10`: fails after 10 wasted calls.<br>`Cap 100`: succeeds after **59 wasted polls**. | **Succeeds:** 1 poll (suppressed by fixation), 1 scheduled check, idle ratio `0.66`, total cost `23.0` units. |
| **Stuck tool fix** (action never succeeds) | `Cap 50`: **50 failed attempts**. | **2 failed attempts**, then enters `HIBERNATE` (matches Property P4: $\lfloor 3 \times 0.64 / 1.0 \rfloor + 1 = 2$). Total cost `2.0` units. |
| **Long productive task** (200 work units) | `Cap 10`: truncated at 10/200.<br>`Cap 50`: truncated at 50/200. | **Completes 200/200** with 0 wasted calls; total cost `200.0` units. |
| **Adversarial noise storm** (5,000 low-value events + standing filler proposals) | Naive polling loop acts on every event. | **0 actions** across 5,000 wake cycles; idle ratio `1.0`; enters `HIBERNATE`. |


### 10.2 Learning, Planning, Crash Recovery, Replay, and Gate Ablation


| Experiment | Setup | Observed Result |
| :--- | :--- | :--- |
| **Recurrence to Rule (`Thread X`)** | 12 episodes where a tempting poll yields no progress; new facts clear fixation | **3 polls** executed, then `Thread X` induced `avoid:poll`; **0 polls** in the remaining 9 episodes. |
| **Ambiguity Resolution (`hmzs26`)** | Two hypotheses at $0.5$ each; one discriminating action, one non-discriminating | **1 experiment** executed; posterior shifted to `0.9` vs. `0.1`, halting further planning. |
| **Crash Injection** | 41 crashes injected across all 6 WAL protocol points | **41 / 41** recovered to identical state hashes with **0 duplicate external effects**. |
| **Ablation: No Idempotency Key** | 8 crashes injected `after_effect` (before `result`) with fresh retry keys | **8 / 8** produced a duplicate external effect—confirming Section 5.2. |
| **Deterministic Replay & Torn Tail** | 89-record WAL folded twice + corrupted trailing bytes appended | All three state hashes matched identically; torn trailing line cleanly truncated. |
| **Sleep-Gate Ablation** | 200-unit task run with vs. without `starvation_credit` inside the sleep gate | Gate excluding fairness: `0` filler actions (`200.0` cost). Naive gate: `2` unrequested filler actions (`200.6` cost). |


### 10.3 Synthetic Benchmark Suite (`experiments.py`)


```python
"""experiments.py — Synthetic evaluation harness for the FTR.cc reference implementation."""
import json
import random
import tempfile


import ftr
from ftr import Crash, Env, Machine, Params, WAL, digest, fold, initial_state


P = Params()




def fresh(prefix="ftr_"):
    return tempfile.mkdtemp(prefix=prefix)




# --- Baselines: naive fixed-cap loops ---


def baseline_wait(cap, ready_at):
    for i in range(1, cap + 1):
        if i >= ready_at:
            return {"success": True, "calls": i, "wasted": i - 1}
    return {"success": False, "calls": cap, "wasted": cap}




def baseline_stuck(cap):
    return {"success": False, "calls": cap, "wasted": cap}




def baseline_long(cap, units):
    done = min(cap, units)
    return {"success": done == units, "calls": done, "wasted": 0}




# --- Scenarios A–I ---


def scenario_wait(ready_at=60.0, work=20):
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




def scenario_stuck():
    s = Machine(fresh(), Env(), P, sync=False, facts={"broken": True}).run()
    return {
        "attempts": sum(1 for t, _ in s["experiences"] if t == "retry_fix"),
        "final_idle": s["idle"],
        "spent": round(s["spent"], 2),
    }




def scenario_long(units=200):
    s = Machine(fresh(), Env(), P, sync=False, facts={"work_left": units}).run()
    return {
        "completed": s["facts"]["work_left"] == 0,
        "work_done": s["counts"]["TO"],
        "spent": round(s["spent"], 2),
    }




def scenario_noise(n=5000):
    ev = [{"type": "noise", "t": float(i)} for i in range(1, n + 1)]
    s = Machine(fresh(), Env(ev), P, sync=False).run()
    return {
        "events": s["noise"],
        "actions": sum(s["counts"].values()),
        "idle_ratio": round(s["slept"] / s["now"], 3),
        "spent": round(s["spent"], 2),
        "final_idle": s["idle"],
    }




def scenario_ambiguity():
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




def mixed_facts():
    return {"result_eta": 40.0, "work_left": 30, "tempted": True, "broken": False}




def mixed_env():
    return Env([{"type": "noise", "t": float(i)} for i in range(5, 70, 5)], ready_at=40.0)




def run_reference():
    m = Machine(fresh(), mixed_env(), P, facts=mixed_facts(), sync=False)
    return digest(m.run()), len(m.wal.records())




def run_with_crash(point, nth, idempotent=True):
    d, env, counter = fresh(), mixed_env(), {"n": 0}


    def hook(p):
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




def scenario_crash(trials=40, seed=7):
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




def scenario_replay():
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




def scenario_learning(episodes=12):
    ev = [{"type": "fact", "key": "status", "value": i, "t": 10.0 * i} for i in range(1, episodes + 1)]
    s = Machine(fresh(), Env(ev, ready_at=1e18), P, sync=False, facts={"tempted": True}).run()
    polls = sum(1 for t, _ in s["experiences"] if t == "poll") + s["model"].get("poll", [0])[0]
    return {
        "episodes": episodes,
        "polls_executed": polls,
        "rule_learned": bool(s["facts"].get("avoid:poll")),
        "tx_actions": s["counts"]["TX"],
    }




def scenario_gate_ablation(units=200):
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




if __name__ == "__main__":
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
    print(json.dumps(out, indent=2))
```


---


## 11. Limitations and Scope


* **Synthetic Benchmarks Only:** All results in Section 10 come from a deterministic simulated world with hand-calibrated weights. Empirical evaluation on live LLM models and real external tools—where utility, urgency, and information-gain estimates are noisy—is the required next step.
* **Threshold & Weight Calibration:** Marginal-value scheduling relies on well-calibrated estimates; poorly tuned weights or $\theta_{\text{wake}}$ thresholds can cause premature sleep or unnecessary wake cycles.
* **Throughput vs. Debuggability Trade-Off:** A single authoritative state loop prioritizes determinism and crash recoverability over raw parallel throughput. High-concurrency workloads require the async I/O / serialized-commit pattern (Section 5.3) or sharded state machines.
* **Reference Implementation Simplifications:** State transitions use `copy.deepcopy` (which scales as $`O(\vert S \vert)`$), log compaction across snapshots is not yet implemented, fixation is tracked per module rather than per `(module, action)` pair, and proposal generators are domain-specific rather than LLM-backed.
* **Kernel Restraint vs. Application Alignment:** As noted in Section 5.8, FTR.cc guarantees bounded, crash-safe execution, not semantic alignment of user goals.


---


## 12. Conclusion


Runaway loops, restart amnesia, and unpredictable concurrency are not three isolated bugs; they are three consequences of building autonomous agents as unbounded, volatile, loosely coordinated scripts. Independent field evidence across failure taxonomies, practitioner post-mortems, and durable-execution engines converges on the same systems-level remedies: bound every compute episode, journal intent and outcome via write-ahead logging with idempotency keys, serialize state transitions inside a single cooperative loop, and elevate event-driven sleep into a first-class scheduling decision. **FTR.cc** integrates these primitives into a single coherent runtime—establishing **restraint as an architectural property**.


---


## References


1. Cemri et al., *"Why Do Multi-Agent LLM Systems Fail?"* `arXiv:2503.13657`.
2. AgentWiki, *"Common Agent Failure Modes."* `https://agentwiki.org/common_agent_failure_modes`
3. `llmdoctor` (Static analyzer for LLM cost leaks), PyPI. `https://pypi.org/project/llmdoctor/`
4. LangChain Forum, *"How are you handling runaway agent costs?"*
5. `agentharnessengine` (Progress-aware agent harness), PyPI. `https://pypi.org/project/agentharnessengine/`
6. *"The idle-parent trap on LLM agents,"* DEV Community.
7. Bernstein, *ADR-001: Agent Lifecycle Model.*
8. Temporal Engineering, *"LangGraph in production: Temporal's LangGraph Plugin adds Durable Execution."*
9. Developers Digest, *"Durable AI Agent Frameworks Compared: One Run, Four Stacks,"* 2026.
10. Developers Digest, *"Durable Execution for AI Agents: Checkpoints, Retries and Resume,"* 2026.
11. `anchor-runtime` (Durable execution engine), PyPI. `https://pypi.org/project/anchor-runtime/`
12. Tianpan Tech, *"Write-Ahead Logging for AI Agents: Borrowing Database Recovery Patterns for Crash-Safe Execution,"* 2026.
13. Tianpan Tech, *"When Two Agents Share a Tool: Concurrency Bugs in Multi-Agent Systems,"* 2026.
14. Augment Code, *"Debug Parallel AI Agents."*
15. *"CoAgent concurrency control for multi-agent coding"* (summarizing `arXiv:2606.17182`), 2026.
16. *"ActiveGraph: event-sourced architecture for agentic systems,"* `arXiv:2605.21997`.
17. Enterprise Context Management, *"The Determinism Problem: Why Agent Systems Need a Deterministic Execution Layer."*
18. `timewarp-llm` (Deterministic replay and time-travel debugger), PyPI. `https://pypi.org/project/timewarp-llm/`
19. `agentdiff-coordination` (Multi-agent state coordination library), PyPI. `https://pypi.org/project/agentdiff-coordination/`
20. Python Software Foundation, *Python 3 `asyncio` Event Loop Documentation.*
21. Linux Kernel Documentation, *CPU Idle Time Management (`cpuidle`).*
22. Linux Kernel Documentation, *CFS Scheduler Design.*
23. Linux Kernel Documentation, *EEVDF Scheduler Design.*
24. PostgreSQL Global Development Group, *PostgreSQL 16 Documentation: Chapter 30 — Write-Ahead Logging (WAL).*
25. Sutton et al., *"Dyna-style planning with linear function approximation and prioritized sweeping,"* 2008.
26. Amos et al., *"Differentiable MPC for End-to-end Planning and Control,"* NeurIPS 2018.
27. Janner et al., *"When to Trust Your Model: Model-Based Policy Optimization,"* NeurIPS 2019.
28. Lamport, *"The Part-Time Parliament"* (State-machine replication formulation).