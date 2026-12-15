# agent-build

## Shared machine controls

```sh
agent-build policy set shared
agent-build --agent chassis --reason "Check suspension travel" --sim --cpu 20 -- ./check
agent-build status --watch
agent-build events
agent-build message 1234 "Please finish this batch"
agent-build cancel --block 1234 "Paused until review"
agent-build unblock KEY
```

The owner sets policy in ~/.config/agent-build/policy.json. An explicit AGENT_BUILD_DIR
isolates policy and queue together for tests. Unconfigured installs retain legacy limits.
Interactive, shared and overnight profiles set per-job CPU/GPU/minutes to 20/25/3,
50/50/10 and 100/100/120. Use lowercase profile names. Overnight permits exclusive work.
All profiles pause training until the owner sets `policy set --allow-training`.
Declare training with --training. Name detection also catches common launchers but
cannot inspect arbitrary scripts. These controls rely on cooperation. Explicit requests
above policy are refused. Use --gpu-share or --gpu-util 25 for shared work.
Jobs of two minutes or less go first within an unaged priority class.
Waiting wrappers recheck limits. Running jobs keep their original budgets.

Give each job --reason or a --max-minutes explanation. Older callers get a generated
action label. Messages go to wrapper stderr and events records delivery to that stream.
Use plain text without secrets. Only updated wrappers receive messages. Normal cancel
is one-time. --block remembers the exact working directory and argument list until
unblocked or queue state is cleared. The key appears on cancellation and retry.
Only the owner should change policy or release a block.


**Prevents one agent from hogging a machine and many agents from fighting and crashing your machine.**

The perfect tool for managing agent contention on your local machines. It lets agents queue jobs, preempt each other's tasks, and use small burst jobs when the machine is full, with all the tooling needed for agents to check contention and wait times, negotiate resource sharing, and manage priority.

- **Incredibly lightweight:** a single zero-dependency Python file (~3-10 MB RSS, 0.0-0.2% CPU, ~100 ms startup).
- **Tested under real contention:** Claude, Gemini, and Codex all fighting for local training runs and GPU renders across multiple projects.
- **Hardened in theory and practice:** proved deadlock- and starvation-free by an exhaustive state-space model checker (`check_queue.py`) running directly against the real admission code, returning clear messages and options that let agents work around and with contention in elegant, friendly ways.

## Install (paste into your agent of choice)

```text
Install `agent-build` from https://github.com/nbardy/agent-build on this machine and configure my coding agents to use it:

1. Clone https://github.com/nbardy/agent-build.git to ~/.local/share/agent-build (or pull if it already exists), make `agent-build` executable, and symlink it to ~/.local/bin/agent-build (ensuring ~/.local/bin is in PATH).
2. Run `agent-build --status` to verify the install works.
3. Add a short note to `~/.codex/AGENTS.md`, `~/.claude/CLAUDE.md`, and `~/.gemini/GEMINI.md` (creating parent directories if needed, skipping if already there) telling agents to use `agent-build` for builds, tests, sims, training, and GPU renders (`--light`, `--sim`, `--gpu-share`, `--gpu-burst`, `--zero-contention`, `--preemptible`, `--status`, and handling exit 69/75 cleanly).
```

---
**— SLOP LINE —**

*Above this line is human-written description meant for humans. Below this is AI description canon, meant to explain the utility's reasoning and APIs to another agent encountering it for the first time.*

---

Shared slots for heavy work on one machine, for machines where several coding agents (or people) work at once. Put it in front of anything heavy and say what the job needs:

```sh
agent-build cargo build --release              # a full build or test suite
agent-build --light cargo check -p parser      # a small check; runs beside a full build
agent-build --gpu python render_batch.py       # exclusive GPU (benchmarks, 4K hero renders)
agent-build --gpu-share --cpu 20 python train.py # shared GPU (50%) + honest 20% CPU budget
agent-build --gpu-util 40 --cpu 25 ./render.sh # run alongside another shared GPU job (40%+50%<=100%)
agent-build --sim --cpu 60 ./balance_batch     # long CPU job declaring 60% CPU budget
agent-build --gpu-burst ./render_preview.sh    # short interactive GPU work, 90 second default
agent-build --zero-contention --timing-json timing.json ./gpu_timing.sh
```

A job waits its turn instead of doubling the load. Unlike a bare lock, the queue is visible, no
job waits or holds a slot without bound, and a job can be stopped with a reason that reaches
whoever started it.

## Why

Several agents compiling, rendering or simulating at once can make every job many times slower
than running them in turn. A plain lock fixes that and creates new failures, each of which this
tool exists to remove:

| Failure with a plain lock | What agent-build does |
|---|---|
| A job that compiles nothing holds the build lock for an hour | Classes: declare `--gpu` or `--sim` and it does not take the build slot. Every class has a hold limit |
| An agent blocks in the queue forever and never gets control back | The wait is bounded: after 10 minutes the command exits 69 and says who held the slot |
| A job holds the GPU while it waits for a build slot | A job gets all of its slots or none: on any miss it releases everything and retries |
| Nobody can see the queue | `--status` shows holders, their age, whether they are using CPU, the waiters and memory |
| The only remedy is `kill`, and the owner never learns why | `--cancel REASON` stops the job's whole process tree and prints the reason on its stderr |

## Use

```
agent-build [CLASS ...] [OPTION ...] COMMAND [ARG ...]
```

| Class | Slot | For | Hold limit |
|---|---|---|---:|
| (none) or `--heavy` | heavy | A full build or test suite. One per machine | 30 min |
| `--light` | light | One small job, niced (`CARGO_BUILD_JOBS` defaults to 4), beside the heavy one | 10 min |
| `--gpu` | gpu | Renders, GPU benchmarks, training | 60 min |
| `--gpu-burst` | gpu (shared) | One short interactive GPU job at a time | 90 s, up to 5 min by request |
| `--zero-contention` | all four, exclusive | Wall-clock and GPU frame-time benchmarks | 10 min by default (shortest class limit) |
| `--sim` | sim | One long CPU job, such as a simulation batch, beside builds | 120 min |

Classes combine. The job gets every slot it names, or waits holding none.

| Option | Meaning |
|---|---|
| `--gpu-share` | Share the GPU (shorthand for `--gpu --gpu-util 50`). Runs alongside another shared GPU job when total declared GPU% $\le$ `AGENT_BUILD_GPU_MAX_UTIL` (default 100) and free memory $\ge$ `AGENT_BUILD_GPU_SHARE_MIN_FREE_PCT` (default 20%). Never use for throughput/timing benchmarks. |
| `--gpu-util PCT` | Declare honest GPU share in `1..100` (implies `--gpu`; `100` = exclusive). |
| `--timing-json PATH` | Save the wall time, contention flag, and GPU and memory readings from a `--zero-contention` run. |
| `--cpu PCT` | Declare honest cooperative CPU utilization budget in `0..100` (gated against `AGENT_BUILD_CPU_MAX_UTIL`, default 100). Exports `AGENT_BUILD_CPU_PCT`, `AGENT_BUILD_GPU_PCT`, `AGENT_BUILD_CPU_CORES`, and defaults `RAYON_NUM_THREADS`, `OMP_NUM_THREADS`, `VECLIB_MAXIMUM_THREADS`, `OPENBLAS_NUM_THREADS`, `MKL_NUM_THREADS`, `GOMAXPROCS`, `PYTHON_CPU_COUNT`, `UV_THREADPOOL_SIZE` (2..4), and `CARGO_BUILD_JOBS` from `AGENT_BUILD_CPU_CORES` unless already set. |
| `--cpu-cores N` | Same as `--cpu`, expressed in logical cores (`100 * N / cpu_count`). |
| `--priority high\|normal\|low` | Start in this queue tier (default `normal`). Within a tier, waiters go in sequence order. |
| `--preemptible` | Allow this command to receive SIGTERM and restart from the beginning. Use for commands that can safely repeat or load their own checkpoint. |
| `--max-wait MIN` | Give up after MIN minutes in the queue (default 10). Each wait, including a wait to restart, has its own limit. |
| `--max-minutes N REASON` | Hold the slots up to N minutes instead of the class limit. The reason shows in `--status`. Declare a short limit for a short job: it is what lets the job run ahead of a blocked one (see Order). |
| `--mem GB` | Memory the job will use. It starts only when that still leaves the free-memory floor. |

| Command | Meaning |
|---|---|
| `agent-build --status` | Every slot's holder, age, busy or idle, and limit; the queue in order; available memory and live macOS GPU telemetry when available. On macOS it also lists large processes agent-build did not start (over 2 GiB, 100% of a core or 20% of the GPU), and the agent session that did. |
| `agent-build --bump PID [PRIORITY]` | Move a waiter to the front of the specified tier (default `high`) and print its queue position. |
| `agent-build --demote PID` | Move a waiter to the back at low priority and print its queue position. |
| `agent-build --preempt [PID] REASON` | Ask a running preemptible job to yield, then automatically restart. With no PID, target the heavy holder. |
| `agent-build --cancel REASON` | Stop the job holding the heavy slot. |
| `agent-build --cancel PID REASON` | Stop any job, running or waiting (PIDs are in `--status`). |

Exit status is the command's own, except:

| Status | Meaning | What the caller should do |
|---:|---|---|
| 69 | Gave up waiting to start or restart. The message names what was in the way | Do other work and retry, or pass `--max-wait` |
| 75 | The job was cancelled (the reason is printed) or ran past its hold limit | Read the reason. For a long job, declare it with `--max-minutes N REASON` |

```
$ agent-build --status
heavy  held 4m10s by pid 4821 (50% cpu, priority normal), busy now, limit 30m: cargo in /work/app
light  free
gpu    held 51m02s by pid 5170 (100% gpu, 5% cpu, priority low, preemptible), cpu idle (normal for GPU work), limit 90m: nightly render set: python in /work/render
sim    free
queue 1: pid 6012, waiting 2m31s for heavy+gpu (50% cpu, 100% gpu, priority normal (aged to high)): gpu_timing.sh in /work/app
budget cpu 55%/100% | gpu 100%/100%
gpu hardware: 37% device, 3% renderer, 3.1 GiB in use
memory 31% available (jobs start above 10%)
```

A waiting job says what it is waiting for and when it will give up:

```
agent-build: waiting for the heavy slot, held by pid 4821 for 4m10s, busy now (cargo in /work/app).
agent-build: it gives up after 10 minutes (--max-wait MIN). See the queue with `agent-build --status`.
```

A cancelled job reports to its own caller:

```
$ agent-build --cancel 5170 "idle for 20 minutes while holding the GPU"
agent-build: stopped pid 5170; it reported your reason to its caller.
```
```
agent-build: this job was cancelled. Reason given: idle for 20 minutes while holding the GPU (cancelled from /work/app)
```

To give a queued render the GPU, bump the render first, then preempt the training
job that holds it. Use the wrapper PIDs from `--status`.

```sh
agent-build --bump 6012
agent-build --preempt 5170 "run the render first"
```

`--preempt` returns when the request is recorded. The training wrapper sends SIGTERM
to the command's process group and gives it ten seconds to checkpoint and exit before
SIGKILL. It releases its slots and rejoins at the back with low priority and the same
wrapper PID. On admission it launches the original command again, with a fresh hold
limit. The command is responsible for restoring its checkpoint. Cancellation during
shutdown or the subsequent wait ends the job with exit 75.

Wrappers started before the upgrade finish under their original rules. Live queue edits
require a wrapper that reads them, and preemption requires an explicit opt-in at launch.

## Interactive GPU bursts

`--gpu-burst` declares 10% GPU by default. Use `--gpu-util PCT` to declare a different
share below 100%. Burst callers use the usual CPU budget and must leave the host's
free-memory floor available after their `--mem` reservation and recent reservations.
Only one burst runs at a time. A running exclusive GPU holder blocks it.

When the burst fits in the declared GPU budget, it starts without a hardware probe.
When shared jobs have already declared the entire GPU budget, the burst may start
if live device utilization is at or below 85%. Busy hardware or an unavailable
reading keeps it waiting. macOS uses `ioreg` without elevated permissions to read device,
renderer and tiler utilization plus GPU memory in use. `--status` shows the device,
renderer and memory readings alongside the declared budget.

Bursts queue ahead of fresh batch jobs and yield to waiting `--zero-contention`
jobs. At the reservation deadline, a batch waiter can take its turn ahead of
new bursts. A burst can pass a memory-stalled waiter while the waiter still
fails its own memory check. A burst can still use hardware headroom if existing
GPU holders keep the earlier waiter out and the burst fits before the earliest holder
limit with a 30-second margin. The burst limit defaults to 90 seconds. Set a
custom limit of up to five minutes with `--max-minutes N REASON`. At the limit,
the wrapper kills the burst's process group and exits 75.

## Wall-clock measurement

`--zero-contention` waits for heavy, light, sim and GPU to drain, then holds all
four exclusively through the measurement. It allows the device up to two seconds
to settle at or below 15% utilization before launching the command. The measured
wall time excludes queueing, settling and telemetry collection before and after
the command.

```text
agent-build: zero-contention wall=4.123s contended=false hw_gpu_before=2% hw_gpu_after=1%
```

The wrapper flags contention when the final pre-start GPU reading exceeds 15% or
it observes another running holder in the same queue. GPU work outside
`agent-build` can still start during the benchmark. Missing telemetry is reported
as `unavailable` in the summary and `null` in JSON. With `--timing-json PATH`, the
report includes `wall_s`, `contended`, `external_gpu_before_pct`, `overlapping_pids`,
and `before` and `after` snapshots of GPU statistics and host memory in bytes.

Start either mode outside a holder of the GPU slot, and start `--zero-contention`
outside all slots. Explicit bursts and benchmarks still take locks with
`AGENT_BUILD=off`.

## Guidance for agents

Put something like this in the instructions file your agents read:

> Run anything heavy through `agent-build`, with the class it needs: builds and test suites
> (no flag), small single-package checks (`--light`), GPU work (`--gpu`), long CPU simulations
> (`--sim`). Wrap the work, not the thinking: if you loop render, think, render, wrap each render
> batch, so a slot is never held while you decide what to do next. Give a short job its real
> length with `--max-minutes N "what it is"`: a job declared at 15 minutes or less can run on a
> free slot ahead of a job that is stuck waiting for a different one. If a command exits 69, the
> queue was busy: do something else and retry. If it exits 75, read the reason.

## Install

One file, no dependencies beyond Python 3.8+ and `ps`. macOS and Linux.

```sh
curl -fsSL https://raw.githubusercontent.com/nbardy/agent-build/main/agent-build -o ~/.local/bin/agent-build
chmod +x ~/.local/bin/agent-build
```

## How it works

- **Slots.** A slot is `flock(2)` on a file, held by the wrapper while the command runs as its
  child. The kernel releases it when the wrapper exits for any reason, so there are no stale
  locks. The lock's descriptor is not passed to the command, so a daemon the job leaves behind
  (a compiler cache server, say) cannot keep a slot.
- **All or nothing.** A job tries its slots in a fixed order without blocking. If any is taken
  it releases the ones it got and tries again shortly. It never holds one shared lock while
  waiting for another.
- **Order.** Within each queue lane, waiters are ordered by priority, then sequence. A waiter's aging delay defaults
  to `AGENT_BUILD_STRICT_AFTER` seconds. Once aged, it competes at high priority with its
  existing sequence, so fresh urgent arrivals cannot starve it. When callers set different
  delays, a new waiter's aging deadline respects the places ahead of it in its tier. A job
  joining at the back at low priority respects all current waiters. A bump or demotion assigns a new sequence and
  restarts priority aging. A later waiter in this order yields the slot an earlier
  waiter is blocked on. An earlier waiter that needs
  several slots leaves its other slots open to later jobs for its first two minutes
  (`AGENT_BUILD_STRICT_AFTER`, seconds); after that it reserves all of them, so it cannot be
  starved and free slots are not frozen behind it either.
- **Running ahead.** A reserved slot is still lent to a later job that is certain to be gone in
  time. The waiter needs a second slot that some running job holds, and it cannot start before
  that job ends. So a later job may use the waiter's free slot when its own limit is at most 15
  minutes (`AGENT_BUILD_PASS_MAX`) and ends, with half a minute to spare, before the holder's
  limit does. The latest moment the waiter can start does not move. If the holder finishes
  early, the waiter is delayed by at most the passing job's limit. Limits are enforced, so "is
  certain" is literal; a slot held through another tool has no enforced limit and lends nothing.
  The passing job says whom it ran ahead of, and `--status` shows it.
- **Memory.** Nothing starts while available memory (after the job's `--mem`, and the `--mem`
  of jobs started in the last minute — two minutes for GPU jobs) is under the floor, or while
  macOS reports elevated kernel memory pressure (`kern.memorystatus_vm_pressure_level` > 1,
  warning/critical). Available means free + purgeable + 80% of evictable file-backed cache on
  macOS (never counting dirty anonymous `inactive` pages) and `MemAvailable` on Linux.
- **Launch priority & I/O.** Managed jobs yield to interactive desktop UI at launch: on macOS
  they run under `taskpolicy -c utility -d utility` (`-d throttle` for `--light`) plus `nice 5`
  (`nice 10` for `--light`), keeping full Performance-core throughput when the desktop is idle
  without starving time-limited builds or GPU trainers. `--zero-contention` runs without QoS or
  nice demotion for clean measurements. Non-burst `heavy`/`sim` admission also waits when the
  host 1-minute load average exceeds `AGENT_BUILD_MAX_LOAD` (default `3.0 × CPU cores`).
- **Limits.** The wrapper stops its own job when the hold limit passes: SIGTERM to the job's
  process group, SIGKILL ten seconds later. A cancel works the same way.
- **Sleep.** Waits and holds count awake time. A machine that sleeps for seven hours does not
  wake to waiters that gave up or to jobs stopped at their limit. A holder moves its recorded
  start forward by the time slept, so `--status` and the arithmetic above stay right.
- **Idle.** "idle now" means the command's process tree used no measurable CPU for one
  second. It is a hint; nothing is stopped for being idle. A GPU job can be fully busy with an
  idle CPU, so on the gpu slot it reads "cpu idle (normal for GPU work)".
- **Nesting.** A command started under a slot that calls `agent-build` again for the same slot
  runs at once.

## What is guaranteed, and by what

Every promise names the thing that keeps it. A row marked ❌ is a promise the tool does not keep.

| Promise | Kept by | Checked by |
|---|---|---|
| One holder per slot | `flock(2)` on the slot file, or the guarded PID file | `test.sh`: the second job starts after the first ends |
| A job holds all its slots or none | `try_all` releases what it took on any miss | `test.sh`: a job waiting for heavy+gpu holds neither |
| No stale lock | the kernel drops the lock when the wrapper exits | `test.sh`: the slot is free after a cancel |
| Priority order with FIFO ties and aging | `queue_key` and `queue_block`: an earlier waiter blocked on a slot I need goes first, with bounded GPU headroom for bursts | `check_queue.py`: STARVED; `test_controls.py`: status order and actual starts |
| A job that needs several slots is not starved | `queue_block`: it reserves all its slots after `AGENT_BUILD_STRICT_AFTER` | `check_queue.py`: STARVED |
| Running ahead lengthens nobody's worst wait | `bound_for_pass`: the passing job's limit ends before the holder's | `check_queue.py`: STARVED and WORST WAIT |
| The queue never stops with jobs waiting | `queue_block` only ever defers to an earlier job | `check_queue.py`: STUCK |
| No job holds a slot without bound | the wrapper stops its job at the limit | `test.sh`: a job past its class limit exits 75 |
| No caller blocks for ever | the bounded wait | `test.sh`: a bounded wait exits 69 |
| Nothing starts under the memory floor | `try_all` reads memory before taking slots | `test.sh`: below the floor nothing starts |
| Swap over the ceiling blocks only while active: growing, rate unknown, pressure above normal, or past the hard ceiling; idle leftover swap never holds the queue | `memory_block` with `swapout_rate` | `check_queue.py`: SWAP_STUCK, SWAP_VIOLATION, SWAP_RATE (every swap level, rate, pressure and class); `test_controls.py`: `test_swap_gate_ignores_idle_swap` |
| A night's sleep does not use up a wait or a limit | awake-time clocks; the holder moves its recorded start | ❌ not tested: a test cannot make the machine sleep |
| A slot held through another tool is bounded | ❌ its limit is reported in `--status`, not enforced | |
| A job stays inside its slot | ❌ if the wrapper is killed with SIGKILL the job runs on, unlocked | |
| Memory stays above the floor while jobs run | ❌ checked only when a job starts | |
| Live edits and admissions agree on queue order | `budget.guard` covers queue edits, the admission check, and publishing the result | `test_controls.py`: bump, demote, and re-queue |

## Settings

| Variable | Meaning | Default |
|---|---|---|
| `AGENT_BUILD=off` | Run commands directly, with no slots (a machine of your own) | on |
| `AGENT_BUILD_DIR` | Where lock and job files live | `~/Library/Caches/agent-build` (macOS), `~/.cache/agent-build` |
| `AGENT_BUILD_MAX_WAIT` | Default for `--max-wait`, minutes | 10 |
| `AGENT_BUILD_LIMITS` | Hold limits in minutes, for example `heavy=45,gpu=90` | heavy 30, light 10, gpu 60, sim 120 |
| `AGENT_BUILD_MIN_FREE_PCT` | Free-memory floor, percent of total; 0 turns off both floor and macOS pressure gating | 10 |
| `AGENT_BUILD_MAX_MEM_PRESSURE` | Highest allowed macOS `kern.memorystatus_vm_pressure_level` (`1` normal, `2` warning, `0` off) | 1 (0 if min free is 0) |
| `AGENT_BUILD_MAX_SWAP_GB` | Swap ceiling, GiB. Over it, a job waits only while swap is active (see the next two rows); `0` turns swap gating off | 6 |
| `AGENT_BUILD_MAX_SWAPOUT_MIB_S` | Swap-out rate, MiB/s, above which swap over the ceiling counts as growing | 4 |
| `AGENT_BUILD_HARD_MAX_SWAP_GB` | Swap that blocks even when idle; `0` turns it off | 2 × `AGENT_BUILD_MAX_SWAP_GB` |
| `AGENT_BUILD_MAX_LOAD` | 1-minute host load average cap for non-burst `heavy`/`sim` admission; `0` turns it off | `3.0 × cores` |
| `AGENT_BUILD_NICE` | CPU niceness for non-light managed jobs (`--light` uses 10, `--zero-contention` uses 0) | 5 |
| `AGENT_BUILD_QOS` | macOS `taskpolicy -c` QoS clamp (`utility`, `background`, `maintenance`, or `off`; sets `-d throttle` for `--light` or non-`utility`) | `utility` |
| `AGENT_BUILD_STRICT_AFTER` | Seconds a multi-slot waiter leaves its unblocked slots open to later jobs | 120 |
| `AGENT_BUILD_PASS_MAX` | Longest limit, in minutes, of a job that may run ahead on a reserved slot; 0 turns that off | 15 |
| `AGENT_BUILD_GPU_BURST_MAX_DEVICE_PCT` | Highest live GPU device utilization that permits a burst when shared holders have declared the entire GPU budget | 85 |
| `AGENT_BUILD_GPU_SETTLE_S` | Seconds a benchmark waits for GPU utilization to settle at or below 15% | 2 |

### Sharing locks with existing scripts

If the machine already has lock scripts, agent-build can take the same locks, so old and new
callers exclude each other in both directions.

| Variable | For |
|---|---|
| `AGENT_BUILD_DIR` | A `flock` gate that locks `slot.0` (heavy), `slot.light` or `slot.sim` in a directory and writes `holder=PID owner=PID since=EPOCH label=TEXT` to `slot.N.info` |
| `AGENT_BUILD_ENV` | The variable that gate exports as `PID:N` to mark "already inside", so nested calls pass straight through either way |
| `AGENT_BUILD_GPU_PIDFILE` | A GPU lock that is a file holding the owner's PID, replaced under `flock` of `FILE.guard`. The `--gpu` slot then uses that file |
| `AGENT_BUILD_GPU_ENV` | The variable that GPU lock reads for nesting; it is set to the wrapper's PID |

A job that holds a slot through such a script shows in `--status` and can be cancelled, but it
cannot be given the reason, and its hold limit is flagged, not enforced.

## Limits of the tool

- A legitimately long job that does not declare `--max-minutes` is stopped at its class limit
  and that run is lost. This is deliberate: a slot held too long costs everyone else.
- If the wrapper itself is killed with SIGKILL, its slots are released but its command keeps
  running unlocked.
- Waiters poll, so a script outside this tool that re-takes a lock within milliseconds of
  releasing it can starve them. The bounded wait turns that into exit 69, not a hang.
- The idle check is instantaneous: a build waiting on a download looks idle.
- One user per queue: a job can only be cancelled by a user allowed to signal it.

## Test

```sh
./test.sh
```

Runs in a private temporary directory: mutual exclusion, independent classes, all-or-nothing
acquisition, first in first out, running ahead and its two refusals, bounded wait, hold limits,
the memory floor, status, cancel of running and waiting jobs, nested calls and the PID-file GPU
lock.

Tests can set `AGENT_BUILD_TEST_GPU_HW=device=37,renderer=3,tiler=3,in_use_gb=3.2`
to supply GPU telemetry on any platform. An empty value simulates unavailable telemetry.

### Can anything get stuck?

```sh
./check_queue.py              # every reachable state of seven small queues + resource-gate invariants
./check_queue.py --self-test  # nine deliberately broken rules; each must be caught
./check_queue.py --fuzz 1000  # randomized state-machine fuzzer (priorities, bumps, preempts, load, pressure)
python3 -m unittest -v test_controls.py  # real wrappers, scheduling, GPU telemetry and timing
```

`check_queue.py` uses the real queue ordering and GPU admission rules. It visits
every reachable state in each model, including recurring arrivals, waiters polling
in any order, and jobs finishing early or at their hold limit. It reports a trace
for deadlock, a repeatable cycle for starvation, and the maximum elapsed wait
for each client. The ordinary queues compare wait bounds with and without the
legacy pass-ahead rule.

The GPU queues model two recurring burst clients, a shared trainer, and either a
one-shot benchmark or a recurring two-hour training job. Both GPU queues check
burst mutual exclusion and exercise hardware admission at a full declared GPU
budget. Time advances in 30-second steps with a one-minute reservation deadline.
The bounds assume fair polling, sufficient CPU and memory capacity, and enforced
hold limits. Foreign locks, benchmark settling, sleep, queue edits, and wrapper
failures are outside the model.

[NOTES.md](NOTES.md) records what went wrong on a real machine and why each rule exists. Add to
it when the tool surprises you.
