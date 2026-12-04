# Launch Controls, Cross-Resource Interactions & 3-Model Architecture Comparison (2026-12-04)

## 1. Observed Incident (10-Core Apple Silicon, 24 GB Unified Memory)

- **Symptoms:** `load averages: 31.7 -> 66.7` on 10 cores; `vm.swapusage: 5.4 GiB / 6.1 GiB` used; desktop UI (`WindowServer`, `iTerm2`, `Google Chrome`) severely sluggish.
- **Scheduler state:** `agent-build --status` reported `memory 21–28% available (jobs start above 10%)` while holding `heavy` (50% CPU) + `light` (20% CPU) + 2× `gpu` (`font_maker` 50% + `the_bazaar_sim` 50%) + 1× `gpu-burst` (`loft-tools` 50%, pushing declared GPU to `150%/100%`) and 6–14 queued waiters.
- **Desktop cascade:** Chrome's GPU process crashed 3 times (`--gpu-recent-crash-count=3`) and permanently dropped into CPU software compositing (`--use-gl=disabled`, `--disable-gpu-compositing`), burning **~250% CPU** across Chrome + `WindowServer` until Chrome was manually restarted.
- **Background noise:** ~28 `codex` + 9 `agy` + 2 `claude` agent processes + `buddies` `dev-supervisor` + occasional unmanaged `cargo`/`python` processes ran outside `agent-build`.

---

## 2. How Resources Interact & Cascade on 24 GB Unified Memory

On Apple Silicon, CPU, Metal/MLX GPU, and macOS desktop compositing share **one 24 GB unified RAM pool and one SSD**. Failures rarely stay in a single resource:

```text
  2× MLX trainers + 1× gpu-burst (wired Metal buffers — unswappable, incompressible)
        + 25–50 live coding agents + buddies dev server (anonymous RAM)
                                    │
                                    ▼
       macOS RAM compressor fills → heavy SSD swap-out / swap-in (5.4 / 6.1 GiB)
       (agent-build:414 still reads "21–28% free" because it counts dirty `inactive` pages!)
                                    │
                                    ▼
       Swap I/O collides with cargo/pnpm/vitest SSD writes on the same NVMe controller
       → threads blocked on page-ins inflate macOS load average to 50–66
                                    │
                                    ▼
       Equal launch QoS (heavy/sim/gpu at default QoS & nice 0 = same tier as Chrome/WindowServer)
       + page-in stalls + non-preemptible MLX Metal command buffers
       → Chrome GpuWatchdog times out ×3
                                    │
                                    ▼
       STICKY FALLBACK: Chrome disables GPU compositing (`--disable-gpu-compositing`)
       → Chrome + WindowServer burn ~250% CPU at interactive priority
       → Feeds back into CPU + memory pressure until Chrome is manually restarted
```

**Core insight:** What *looked* like a GPU burst problem was primarily a **hidden unified-memory pressure + equal-QoS CPU/I/O contention incident**. Short GPU bursts alone only slow other GPU jobs; the desktop breaks when wired Metal RAM + swap thrashing + default-QoS build/test threads starve `WindowServer` and Chrome's GPU watchdog.

---

## 3. Launch-Time Controls vs. Dynamic Polling

### What belongs at Launch Time (deterministic, zero polling overhead, inherited across child trees)
1. **macOS QoS & I/O tier (`taskpolicy`), not just `nice`:**
   - `os.nice()` adjusts POSIX CPU weight, but on Apple Silicon macOS **QoS (`taskpolicy -c utility`)** is what governs core scheduling, propagates across XPC helpers (e.g., `MTLCompilerService`), and pairs with disk I/O priority (`-d utility` or `-d throttle`) so `target/` writes yield to swap-ins and desktop UI.
   - **Never use `taskpolicy -b` / `-c background` on `--heavy` or long GPU trainers:** that confines them to Efficiency cores and starves them into hitting time limits (`exit 75`). `-c utility` keeps full Performance-core speed when the desktop is idle while yielding immediately to User-Interactive/User-Initiated desktop work.
2. **Thread-pool enforcement from `AGENT_BUILD_CPU_CORES`:**
   - Currently `agent-build` exports `AGENT_BUILD_CPU_CORES`, nothing enforces it, and `~/.local/bin/agent-build` hardcodes `CARGO_BUILD_JOBS=2` (overriding `--light`'s default of 4).
   - Derive `RAYON_NUM_THREADS`, `OMP_NUM_THREADS`, `VECLIB_MAXIMUM_THREADS`, `UV_THREADPOOL_SIZE`, `GOMAXPROCS`, `MAKEFLAGS`, and `PYTHON_CPU_COUNT` (3.13+) from `AGENT_BUILD_CPU_CORES` (and wire `vitest`/`playwright` configs to read it).
3. **Real admission gates (measured kernel pressure, not just declared percentages):**
   - **Memory gate:** Replace `free + inactive + speculative + purgeable` (`agent-build:414`) with kernel pressure (`kern.memorystatus_vm_pressure_level` / `kern.memorystatus_level`), compressor occupancy, and swap-out growth. Also gate GPU jobs on `IOAccelerator`'s `In use system memory` (already read at `:430`, currently unused!) and hold `--mem` reservations longer than 60s.
   - **Burst admission:** `--gpu-burst` keeps its **queue bypass** (so short renders still slip through behind 3h trainers) and bypasses CPU load gates, **but must NOT bypass the real memory-pressure gate** (remove its `:750` exemption from the 20% shared-GPU floor).
   - **Load-average gate:** Gate new non-burst `heavy`/`sim` admission on `os.getloadavg()[0]` (calibrated around ~1.5–2× core count) to automatically absorb unmanaged/bypassed work without scanning PIDs.

### Why Dynamic Polling (`renice` loops / `SIGSTOP`) Mostly Fails Here
- **`SIGSTOP` on Metal/MLX jobs does NOT free wired GPU RAM**, keeps Cargo/registry locks held, misses `setsid` grandchildren (Playwright/esbuild), breaks test heartbeats, keeps `agent-build`'s wall-clock limit ticking, and causes swap-out → swap-in storms on `SIGCONT`.
- **Live `renice` loops** must walk process trees with `ps` (which itself stalls under load), don't touch GPU or memory, and are unnecessary when launch-time `taskpolicy -c utility` + `nice` is inherited automatically by every child.
- **Only process exit releases wired Metal memory:** If any live intervention is ever added, the only justified one is **triggering the existing `--preempt` (kill-and-requeue) path on bursts and `--preemptible` jobs at critical kernel memory pressure**.

---

## 4. Blind 3-Model Proposal Comparison

Both **Opus 5.5** (`claude-opus-5-5`) and **Fable 5.2** (`claude-fable-5-2`) were consulted independently against a clean pre-patch (`11eb913`) snapshot of `agent-build`, **completely blind** to Gemini 4 Neon's earlier `nice 5` (`e2353a1`) proposal.

| Dimension | Gemini 4 Neon (Initial Pass) | Opus 5.5 (Blind) | Fable 5.2 (Blind) |
| :--- | :--- | :--- | :--- |
| **Primary root cause identified** | `nice 0` on heavy/sim/gpu + 150% GPU burst crashing Chrome | **`agent-build:404` memory gate bug** (counting dirty `inactive` pages as free) + equal QoS → Chrome `GpuWatchdog` timeout | **Memory incident disguised as GPU** (`inactive` page bug + wired Metal + 25–50 agents + swap I/O → load 66 → Chrome watchdog) |
| **Launch CPU / I/O demotion** | `os.nice(5)` for non-light, `os.nice(10)` for light (shipped in `e2353a1`) | `taskpolicy -c utility -d throttle` (heavy/sim/tests), `-c background` (training CPU side & light); **bursts keep default QoS** | `taskpolicy -c utility -d utility` + **`nice 10` for all classes**; explicitly warns **never** use `-b`/`background` on heavy or time-limited jobs |
| **Memory gate redesign** | Raise `AGENT_BUILD_GPU_SHARE_MIN_FREE_PCT=25` | Replace with `kern.memorystatus_level < 30`, 30s swap-out delta, compressor > 15% RAM; require `--mem` for GPU jobs and hold until exit | Replace with `kern.memorystatus_vm_pressure_level`, `vm.swapusage`, swap-out delta; gate on `IOAccelerator` `In use system memory`; remove burst's 10% floor bypass |
| **CPU admission & thread caps** | `AGENT_BUILD_CPU_MAX_UTIL=85` in wrapper | GPU-only CPU default `5% -> 20%`; 1-min load gate at `1.5× cores`; export `RAYON`/`OMP`/`VECLIB`/`UV_THREADPOOL` | Keep declared model + export `CARGO`/`RAYON`/`OMP`/`MAKEFLAGS`/`GOMAXPROCS`/`PYTHON_CPU_COUNT` from `AGENT_BUILD_CPU_CORES`; 1-min load gate at `~2× cores`; remove unconditional `CARGO_BUILD_JOBS=2` in wrapper |
| **`--gpu-burst` policy** | Keep burst intact; optionally lower device ceiling `85 -> 75%` | Allow burst only when **≤1 long trainer** running (`≤50% + burst`), ceiling `~70%`, passes memory gate, bypasses CPU gate | Keep burst queue bypass; **remove memory-floor bypass** (20% floor + pressure gate + `In use system memory` cap) |
| **Dynamic / live intervention** | **None** (launch-time only) | Single-controller **live brake**: `taskpolicy -b -p PID` (reversible `-B`, 2–5s hysteresis) + demote bypassing processes after N CPU-min | **No `renice`/`SIGSTOP`/`taskpolicy -b` loop**; ONLY **kill-and-requeue** bursts & `--preemptible` jobs at critical pressure |
| **Anti-patterns flagged** | Avoid `taskpolicy -b` on heavy/GPU | Don't raise `iogpu.wired_limit_mb`; don't trust inactive pages or additive GPU %; don't rely on `nice` alone; don't `SIGSTOP` MLX; don't run `purge`/disable swap | Don't `SIGSTOP` Metal jobs; don't poll `ps`/`ioreg` from 14 waiters; don't use `taskpolicy -b` on heavy/timed jobs; don't let bursts bypass memory gate; don't mask Chrome watchdog |

---

## 5. Synthesized Action Plan (Best of All Three, Ranked by ROI)

1. **Fix the macOS memory gate in `agent-build` (Biggest Win — Opus + Fable #1):**
   - Stop treating `inactive` pages as free headroom (`agent-build:414`).
   - Gate admission on `kern.memorystatus_vm_pressure_level` (admit only at normal = `1`) + `kern.memorystatus_level` / swap-out delta, and expose `IOAccelerator` `In use system memory` as an optional ceiling.
   - Remove `--gpu-burst`'s exemption from the shared-GPU memory floor (`agent-build:750`): bursts bypass the **queue**, never the **memory-pressure gate**.
2. **Upgrade launch demotion from `nice`-only to `taskpolicy` QoS + I/O + `nice` (Opus + Fable #2, building on Neon's `e2353a1`):**
   - Wrap managed jobs on macOS with `taskpolicy -c utility -d utility` (or `-d throttle` for `--light`/builds) + `nice 5` (`nice 10` for `--light`). Do **not** use `-c background` / `-b` on heavy or MLX training jobs so P-core throughput stays full when the UI is idle.
3. **Enforce thread caps from `AGENT_BUILD_CPU_CORES` (Opus + Fable):**
   - Default `RAYON_NUM_THREADS`, `OMP_NUM_THREADS`, `VECLIB_MAXIMUM_THREADS`, `UV_THREADPOOL_SIZE`, `GOMAXPROCS`, `PYTHON_CPU_COUNT` from `AGENT_BUILD_CPU_CORES` in `agent-build` (and let `CARGO_BUILD_JOBS` follow class instead of being hardcoded to `2` in `local-wrapper.sh`).
4. **Add a calibrated 1-minute load-average admission gate (`~2× cores`) for non-burst `heavy`/`sim` jobs (Opus + Fable):**
   - Automatically absorbs unmanaged load / 30–50 concurrent agents without needing a PID-hunting daemon.
5. **Keep `--gpu-burst` slipping through, with optional critical-pressure preemption later (Fable):**
   - Bursts stay fast when memory is healthy (lower `AGENT_BUILD_GPU_BURST_MAX_DEVICE_PCT` slightly to `75` if needed, or cap burst at `≤1` long trainer if Chrome still trips).
   - If critical memory pressure still occurs mid-run, trigger the existing `--preempt` path on bursts/`--preemptible` jobs rather than `SIGSTOP` or a `renice` polling loop.
6. **Workflow hygiene:**
   - Restart Chrome immediately if `ps` ever shows `--disable-gpu-compositing` (sticky until restart).
   - Restart `buddies` (`dev-supervisor`) so commits `bb9bfbc`/`f8f8f91` take effect in memory.
