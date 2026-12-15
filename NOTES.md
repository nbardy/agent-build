# Field notes

What happened on a real machine, why each rule was added, and what is still wrong. One entry per
problem, newest first. Write the observation before the fix, with the output that showed it, so
the next change can be judged against the same evidence.

The machine: one 24 GB Apple-silicon laptop, one user, 5 to 20 coding agents at a time across
several projects (Rust builds and test suites, GPU renders and training, long CPU simulations).

## 16 Dec 2026: every slot free, and the queue still stuck

**Seen.** Twelve jobs waited up to 71 minutes with all four slots free: memory 7-9% available, pressure
warning, GPU 74-97% busy. The cause was one MLX trainer an agent had started with plain `uv run`. It held
15 GiB, 10 of it compressed, so `ps` and an RSS sort showed it at about 150 MB, below Chrome. `top`'s MEM
column found it. Stopping it took available memory from 9% to 40% and the queue moved.

**Changed.** `--status` ends with the large processes agent-build did not start (over 2 GiB, 100% of a core
or 20% of the GPU) and the agent session each came from. Memory is the kernel's footprint, which counts
compressed pages; GPU time is per process from `AGXDeviceUserClient`. macOS only, this user's processes only.
It reports and never acts: admission already waits on memory, pressure and load.

## 10 Dec 2026: two forced resets from process-table stalls under memory pressure

**Seen.** 9 Dec 02:44 and 10 Dec 15:50, both ended by a held power button (`btn_rst` panic).
Before each, pressure sat at critical for 10+ minutes: ~11 GiB compressed, 9-15 GiB swap, <500 MB
free. At 15:50:36 every `proc_find` caller blocked uninterruptibly and never returned: the
`forceReset-full` panic log shows 11 tasks stuck ~160 s, `runningboardd` (via
`coalition_policy_set`) from the first second, which froze app management and so the UI. The only
task in exec transition was pid 78442, an agent-build child of `Python` becoming `sysctl`
(shown as `-78442`). The 9 Dec stall began 5 s after a `sysctl` spawn. Load was only ~7, so this
was memory, not CPU. Resident at the reset: 5 trainers ~1.5-2 GB each, 7 agy ~0.4-1.6 GB, a 2.6 GB
game, Chrome.

**Changed.** Waiters poll admission every <=0.5 s, and each poll forked `sysctl` twice and `vm_stat`
once, most often exactly when pressure was critical. Those reads are now in-process
(`sysctlbyname`, `host_statistics64`). Default swap ceilings drop from 16/8 GiB to 6/4 GiB: the
freezes happened between 9 and 15 GiB. Running jobs are still never paused; that is open.

## 4 Dec 2026: hidden unified-memory pressure, equal QoS, and Chrome falling back to software rendering

**Seen.** On a 10-core / 24 GB Apple Silicon Mac running 2× shared MLX trainers (`50% + 50% gpu`),
a `gpu-burst` render (`50%`, pushing declared GPU to `150%/100%`), `heavy` + `light` builds, and
25–40 coding agent processes:

- Load average climbed from `31.7` to `66.7`; `vm.swapusage` reached `5.4–11.3 GiB`; `Pages occupied by compressor` reached `7.8 GiB`.
- `agent-build --status` still printed `memory 21–28% available (jobs start above 10%)` while `sysctl -n kern.memorystatus_vm_pressure_level` was `2` (warning).
- Chrome's GPU process crashed three times (`--gpu-recent-crash-count=3`) and fell back permanently to `--disable-gpu-compositing`, burning ~250% CPU until manually restarted.

**Cause.** Four compounding gaps:

1. `memory()` on macOS summed `Pages free + Pages inactive + Pages speculative + Pages purgeable`. On macOS, `Pages inactive` includes dirty anonymous pages that must be compressed or swapped before reuse, overstating available RAM by 2× under pressure while ignoring `kern.memorystatus_vm_pressure_level`.
2. Non-light managed jobs ran at `nice 0` and default macOS QoS/I/O tier — the exact same scheduling class as `WindowServer`, Chrome, and terminal UI — so compiler threads and NVMe writes starved desktop compositing and swap page-ins.
3. `AGENT_BUILD_CPU_CORES` was exported but not wired into common thread-pool environment variables (`RAYON_NUM_THREADS`, `OMP_NUM_THREADS`, `VECLIB_MAXIMUM_THREADS`, `GOMAXPROCS`, `PYTHON_CPU_COUNT`, `UV_THREADPOOL_SIZE`).
4. No 1-minute load-average admission gate existed to absorb unmanaged background load during overload spikes.

**Change.** See [RESOURCE_INTERACTIONS_2026-12-04.md](RESOURCE_INTERACTIONS_2026-12-04.md) for the full cross-resource breakdown and 3-model design review:

- Fixed macOS `memory()` to count `Pages free + Pages purgeable + min(Pages inactive + Pages speculative, File-backed pages) // 2` (matching Linux `MemAvailable` semantics) and added a `kern.memorystatus_vm_pressure_level` gate (`AGENT_BUILD_MAX_MEM_PRESSURE`, default `1` = normal) that applies to all classes including `--gpu-burst`.
- Wrapped macOS managed commands with `taskpolicy -c utility -d utility` (`-d throttle` for `--light`) plus `nice 5` (`nice 10` for `--light`), leaving `--zero-contention` un-demoted for clean timing. Avoided `-b`/`-c background` on heavy/GPU jobs so P-core throughput stays full when the UI is idle.
- Defaulted thread-pool caps (`RAYON_NUM_THREADS`, `OMP_NUM_THREADS`, `VECLIB_MAXIMUM_THREADS`, `OPENBLAS_NUM_THREADS`, `MKL_NUM_THREADS`, `GOMAXPROCS`, `PYTHON_CPU_COUNT`, `UV_THREADPOOL_SIZE`, `CARGO_BUILD_JOBS`) from `AGENT_BUILD_CPU_CORES` when not already set by the caller.
- Added a 1-minute host load-average admission cap (`AGENT_BUILD_MAX_LOAD`, default `3.0 × cores`) for non-burst `heavy`/`sim` jobs, leaving `--gpu-burst` and `--light` able to slip through when memory pressure is normal.
- Extended the `--mem` warmup reservation window from 60s to 120s for GPU jobs.

**Follow-up audit & formal verification.** Reviewing the new gates against `check_queue.py`'s model exposed four concrete issues, all fixed and pulled under direct model-checker + fuzzer coverage:

1. Mapping `"load"` to `blocked_on="cpu"` caused an aged load-stalled `heavy`/`sim` waiter to block `--light` and `--gpu-burst` via the cross-slot CPU reservation rule. Extracted pure `cpu_admission_block`, `load_admission_block`, and `blocked_on_for` (`"load" -> "load"`), and mirrored `memory_waiters` recovery for `load_waiters` when load drops.
2. `memory_block()` assumed `job["memory_floors"]` existed (a `KeyError` risk against older live wrappers); defaulted safely via `.get(...)`.
3. `memory()` spawned `sysctl -n hw.memsize` on every poll and ran `vm_stat` even during pressure storms; switched total RAM to zero-subprocess `os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")` and short-circuited `vm_stat` when `memory_pressure() > cap`.
4. Removed redundant `AGENT_BUILD_IO_POLICY` (disk I/O policy now derives cleanly from `AGENT_BUILD_QOS` + `--light`).
5. Expanded `check_queue.py` with an exhaustive `cpu-budget` scenario (12,459 states), resource-gate checks (load isolation + kernel pressure), 3 new `--self-test` mutants (9 total, catching `"load" -> "cpu"`, CPU-waiter starvation, and burst pressure bypass), and a `--fuzz` randomized state-machine fuzzer covering bumps, demotes, preempts, load/pressure spikes, and full queue drain liveness.

## 25 Nov 2026: running ahead seen live, and a free slot it did not rescue

**Seen.** The first job to run ahead in real use, a light static check declared at 8 minutes:

```
agent-build: waiting for pid 56849, which is ahead in the queue for light+gpu (dev.sh in .../loft-perf).
agent-build: light acquired after 1h02m.
agent-build: running ahead of pid 4136, which is waiting for heavy held by pid 77883. This job is stopped at
its limit of 8 minutes, before that one's.
```

So the rule works as written: it passed a waiter that was blocked on heavy. But it first waited an hour for
the light slot, which for most of that hour was free and reserved by a job waiting for `light+gpu`.

**Why it did not pass that one.** That waiter was blocked on the GPU, and the GPU is held by a rotation of short
jobs (5 to 12 minute limits). A job may pass only if it ends half a minute before the holder's limit, so an
8 minute job needs a holder with more than 8.5 minutes left, which a 10 minute holder has for its first 90
seconds only. Against long holders (a 50 minute build) the rule opens often; against short ones it almost never
does, and the waiter's free slot stays frozen.

**Not changed.** Two candidate fixes were on the table: lend the slot on the cap alone, or declare very short
limits for jobs that are short (this check does its work in three or four minutes).

**The first candidate is unsafe, and the checker already says so.** "Lend on the cap alone" is the third broken
rule in `check_queue.py --self-test` (running ahead that ignores when the holder must end). It starves: two
short jobs on the waiter's two slots take turns in front of it for ever. My note above said the waiter would be
delayed "by at most the cap, once"; that is wrong, because after the first pass ends the other slot's short
holder licenses the next. A safe version needs memory: a waiter that has been passed once may not be passed
again until it has run. That is new state in the job file and a new rule to check, so it is not a quick fix.

**A second lesson, about limits.** The same job was then stopped at its 8 minute limit with its last step
still running: the limit was the caller's guess, made low so the job could run ahead. A limit low enough to
pass and a limit high enough to finish pull against each other, and the caller has no data for either. The
record of declared against actual hold times (open questions) would fix both guesses.

## 25 Nov 2026: a checker for "can anything get stuck?"

**Why.** The ordering rule grew a third interacting part the same day (first come per slot, the
two-minute window, running ahead), tested on three hand-picked cases. The owner asked for
something like TLA+ so we would know that jobs do not get stuck. There is no Java on the machine,
and a TLA+ model would be a second copy of the rule that can drift from the code. So the rule
was pulled out as a pure function (`queue_block`) and `check_queue.py` explores every reachable
state of small queues by calling that same function. About 20,000 states per queue, 9 seconds.

**Result on the rule as shipped.** No stuck state, no starvation, and no client's worst wait is
longer with running ahead than without, in three queues: the incident above, short jobs on both
of a waiter's slots, and two overlapping multi-slot waiters. Worst waits in minutes (model limits
are 1 to 4 minutes), running ahead off then on:

| queue | clients | off | on |
|---|---|---|---|
| incident | build, both, render, train | 6, 4.5, 9, 7 | 6, 4.5, 9, 6.5 |
| two-lanes | build, check, both, render | 4, 7, 5, 7 | 4, 7, 5, 4 |
| overlap | both, gpusim, build, render | 3.5, 6, 5, 7 | 3.5, 5.5, 5, 7 |

**What that says about running ahead.** It never lengthens a worst wait, which was the claim.
It does not always shorten one either: in the incident queue the short render's worst case is 9
minutes both ways, because its worst case is sitting behind a long GPU job, which no rule here
fixes. The gain shows where the alternative was waiting for nothing (7 to 4 in two-lanes).

**The checker was checked.** Three deliberately broken rules must each be caught
(`--self-test`): a later job overtaking on the same slot, a multi-slot waiter reserving
nothing, and running ahead that ignores when the holder must end. All three produce a
starvation trace.

**A lesson about the model.** With time in whole minutes the third broken rule was not reported
as starvation, only as a slightly longer wait. Two one-minute jobs started in the same minute
always ended together, so they could never take turns in front of a waiter. At 30 second steps
they can, and the starvation appears. A model's step has to be finer than the shortest job, or it
hides exactly the interleavings that matter.

**The two-minute window, measured.** With the window removed (`AGENT_BUILD_STRICT_AFTER=0`) and
running ahead on, no worst wait gets longer and four get half a minute shorter (both 4.5 to 4 and
3.5 to 3, train 6.5 to 6, gpusim 5.5 to 5). So in the worst case the window only costs. What it
buys is not a worst case: it lets a long job use a free slot behind a blocked waiter, which was
the complaint of 23 Nov. Whether that is worth the delay is a throughput question the checker
does not answer; it would take the record of real hold times listed under open questions.

**Outside the model.** Memory, slots held through other tools, sleep, a killed wrapper, and the
gap between reading the job files and taking the locks (treated as one step).

**Why not Quint.** The owner's Buddies project checks its designs with Quint, a TLA+ dialect
(`buddies/docs/design-specs.md`). Its own rule is "a proof covers the model, not the code: drive
the real implementation with the model's transitions". Here the rule is forty lines, so the
checker drives the real function directly and no second copy exists. Quint's simulator samples
traces and its full check (Apalache) needs a JVM this machine lacks; starvation is a property of
infinite runs, which an exhaustive search of a small graph settles outright. If the tool grows
state that is not this easy to enumerate (several users, priorities, preemption), write the Quint
model then. The README's table of promises follows that guide's other rule: every invariant
names its guard, and a missing guard is written ❌.

## 25 Nov 2026: the GPU sat free while GPU-only jobs queued behind jobs waiting for the build slot

**Seen.** `agent-build --status` at 11:12:

```
heavy  held 7m56s by pid 95190, busy now, limit 50m: Final integrated exact-car Rust suite
gpu    free
queue 1: pid 95382, waiting 18m57s for heavy
queue 2: pid 6862,  waiting 15m19s for heavy
queue 3: pid 7346,  waiting 15m08s for heavy+gpu
queue 4: pid 12553, waiting 13m46s for heavy+gpu
queue 5: pid 15018, waiting 13m09s for gpu        <- a 20 second still render
queue 7: pid 19854, waiting 11m58s for gpu        <- another
queue 11, 13, 14, 15: waiting 1 to 9 minutes for gpu
```

Three character-building agents each rendered a sheet of stills (about 20 seconds of GPU) and
then waited 10 to 25 minutes for the next. Over two hours most of their wall time was queue.
The car project lost hours the night before to the same thing.

**Cause.** The rule of 23 Nov (below): a waiter for several slots leaves its unblocked slots
open for its first two minutes and reserves them all after that. Jobs 3 and 4 had waited more
than two minutes, so they reserved the GPU, and they could not start for as long as the build
slot was held: up to 42 more minutes by its limit.

**Change.** Running ahead (README, Order). A later job may use a reserved slot when its limit
is at most `AGENT_BUILD_PASS_MAX` (15 minutes) and ends before the limit of the job holding the
slot the waiter is really waiting for. Two bounds, for two different harms:

- *Ends before the holder's limit*: the waiter's latest possible start does not move, so the
  "cannot be starved" promise of 23 Nov still holds.
- *At most 15 minutes*: holders declare long limits and finish early (a 50 minute suite that
  takes 12). Without a cap, a 40 minute render could pass and then stand in the waiter's way
  for half an hour after the build slot freed. The cap bounds that delay.

**What it costs.** When the holder finishes early, the waiter waits for the passing job, and
the slot the waiter was blocked on idles meanwhile (at most 15 minutes). That is the price of
using the GPU during the 42.

**What it does not fix.**

- A job with no declared limit has its class limit (gpu 60 minutes here) and never passes.
  Short jobs must say they are short. Callers that wrap renders should declare a real length.
- A slot held through another tool (Loft's `tools/dev.sh`, `tools/gpu_lock.sh`) has no job
  record and no enforced limit, so nothing passes a waiter blocked on it.
- GPU-only jobs still run one at a time in arrival order. Twenty jobs for one GPU is a
  capacity problem that ordering cannot solve.

**How to tell if it worked.** In `--status` a running job shows `(ahead of pid N)`. The queue
should no longer show `gpu free` above waiters for `gpu` alone unless their limits are long.

## 25 Nov 2026: a night's sleep counted against waits and limits

**Seen.** The laptop slept from about 02:00 to 09:00 with agents running. From one agent's log:

```
agent-build: gpu acquired after 1h42m.
a_otter                    33.1 ms  ok
agent-build: this job was stopped after holding the gpu slot for 20 minutes, its limit.
```

The job had rendered one 33 ms frame. Its 20 minutes were spent asleep. The round was lost and
the agent, which had a three-hour budget of its own, lost the rest of its turn to requeueing.

**Cause.** Waits and holds were measured with the wall clock.

**Change.** Both use the monotonic clock, which stops during sleep on macOS and Linux. A holder
also moves its recorded start forward by the time slept (detected as wall time running ahead of
awake time by more than 5 seconds), because other processes compute its end as start plus limit:
`--status` would otherwise report it "OVER its limit", and the running-ahead arithmetic would
use an end that is too early.

**Not fixed.** A waiter's recorded `since` is still wall time, so after a sleep `--status` shows
"waiting 7h" for a job that has waited ten awake minutes. It only makes the waiter count as
strict sooner. Not tested: there is no way to make a test machine sleep; the logic was checked
by reading.

## 23 Nov 2026: earlier changes, from their commit messages

These entries were written on 25 Nov from the commit log and from another project's notes, not
by whoever saw the problems. Treat the "seen" parts as second-hand.

- **An idle CPU is not an idle GPU job** (984561d). `--status` judged a holder idle from one
  second of CPU time. A GPU job can be fully busy with an idle CPU, so the gpu slot now reads
  "cpu idle (normal for GPU work)". The word "idle" invites a cancel.
- **Free slots frozen behind a multi-slot waiter** (38a76c9). A job waiting for `heavy+gpu`
  blocked every later `gpu` job though it held nothing. The fix gave later jobs its unblocked
  slots for its first two minutes (`AGENT_BUILD_STRICT_AFTER`) and reserved them after, so it
  could not be overtaken forever. That traded one freeze for a delayed one: see 25 Nov above.
  The two-minute window is still there. It is the only way past a waiter blocked on a slot
  held through another tool, and it is unbounded: a 60 minute job can slip in during it.
- **One lock for everything** (aef2956, then fe338e0 sixteen minutes later). The first version
  had one build slot. The Loft project's notes for that day record a render loop that compiled
  nothing holding it for 35 minutes while another session waited. Hence classes, a bounded wait
  (exit 69), hold limits (exit 75), all-or-nothing acquisition and the memory floor.
- **A hard reset the floor did not prevent.** At 16:48 the same day, three hours after the
  memory floor went in, the machine reset after a nine-minute kernel stall with about 100 MB of
  24 GB free, with builds, tests and a GPU render running beside a game. It is not recorded
  which of those ran through this tool. The floor only delays jobs that are started through it,
  and it checks memory at the start of a job, not while it runs.

## Open questions

- Should the two-minute window of 23 Nov be removed now that running ahead exists? The checker
  says it only lengthens worst waits; what it buys is throughput for long jobs (see the checker
  entry). Needs real hold-time data.
- Should a job be able to pass when the waiter is blocked on a slot held through another tool,
  given only the cap and no known end? It would delay the waiter by at most 15 minutes, once.
- Limits are guesses by the caller. A record of declared against actual hold times per label
  would show how far off they are and whether 15 minutes is the right cap.
- The queue has no notion of a job that is cheap to delay (a nightly batch) against one a
  person is waiting on.
- The memory floor is checked once, when a job starts. Should a running job that drives the
  machine under the floor be reported in `--status`, or stopped?
