# Field notes

What happened on a real machine, why each rule was added, and what is still wrong. One entry per
problem, newest first. Write the observation before the fix, with the output that showed it, so
the next change can be judged against the same evidence.

The machine: one 24 GB Apple-silicon laptop, one user, 5 to 20 coding agents at a time across
several projects (Rust builds and test suites, GPU renders and training, long CPU simulations).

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

- Should the two-minute window of 23 Nov be removed now that running ahead exists?
- Should a job be able to pass when the waiter is blocked on a slot held through another tool,
  given only the cap and no known end? It would delay the waiter by at most 15 minutes, once.
- Limits are guesses by the caller. A record of declared against actual hold times per label
  would show how far off they are and whether 15 minutes is the right cap.
- The queue has no notion of a job that is cheap to delay (a nightly batch) against one a
  person is waiting on.
- The memory floor is checked once, when a job starts. Should a running job that drives the
  machine under the floor be reported in `--status`, or stopped?
