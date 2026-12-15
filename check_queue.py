#!/usr/bin/env python3
"""check_queue.py: can anything get stuck? Every state of a small queue, with the real ordering policy.

    ./check_queue.py              all scenarios
    ./check_queue.py incident     one scenario
    ./check_queue.py --self-test  deliberately broken policies; each must be caught
    ./check_queue.py --fuzz [N]   randomized state-machine fuzzer against the real admission gates

This checker calls `queue_block`, `gpu_admission_block`, `cpu_admission_block`,
`load_admission_block`, `memory_block`, and `blocked_on_for` from the agent-build file beside it.
It visits every reachable state of the small machine around those rules:

    a client is idle, waiting or running;
    an idle client may arrive at any time, behind everyone already waiting, and can come back for ever;
    the benchmark arrives once, so an infinite stream of higher-priority benchmarks is outside the model;
    a waiter tries at any time, in any order: it asks queue_block, then takes its slots all or none,
        and records what blocked it, exactly as the tool does (another waiter may read that record late);
    a running job may finish at any moment, and is stopped when its limit is reached;
    30 seconds pass only once every waiter has tried since the last start, finish or tick.

It checks four things and prints a counterexample trace for any that fails:

    STUCK      a settled state where jobs wait and nothing runs, or where the job at the head of the
               queue is blocked by the queue and not by a slot that something holds.
    STARVED    a cycle, with time passing, through states in which one client waits throughout: it
               could wait for ever while others keep running.
    OVERLAP    a burst runs alongside a benchmark or another burst.
    WORST WAIT the longest any client can wait, in minutes, over every behaviour of the others.
               Running ahead claims that no job's worst wait gets longer. The table shows it off and on.

Time moves in 30-second steps with fair polling and enforced hold limits. A hardware probe may
allow or deny an over-budget burst on each attempt. CPU and memory capacity are sufficient, and
foreign locks, benchmark settling, sleep, queue edits and wrapper failures are outside the model.
"""
import importlib.machinery
import importlib.util
import os
import random
import sys
from collections import deque
from functools import lru_cache
from typing import NamedTuple

HERE = os.path.dirname(os.path.abspath(__file__))
_loader = importlib.machinery.SourceFileLoader("agent_build", os.path.join(HERE, "agent-build"))
ab = importlib.util.module_from_spec(importlib.util.spec_from_loader("agent_build", _loader))
_loader.exec_module(ab)

# Time moves in steps of 30 seconds, which is also the tool's PASS_MARGIN_S. Whole minutes are too
# coarse: two one-minute jobs started in the same minute would always end together, and the checker
# would miss two short jobs taking turns in front of a waiter (the third broken policy below).
TICK, NOW = 30, 10 ** 9
STRICT_TICKS = 2
os.environ["AGENT_BUILD_STRICT_AFTER"] = str(STRICT_TICKS * TICK)  # a waiter reserves all its slots after a minute
H, L, G, S = ab.HEAVY, ab.LIGHT, ab.GPU, ab.SIM

os.environ["AGENT_BUILD_GPU_MAX_UTIL"] = "90"
os.environ["AGENT_BUILD_CPU_MAX_UTIL"] = "100"
os.environ["AGENT_BUILD_MAX_LOAD"] = "30"
os.environ["AGENT_BUILD_MIN_FREE_PCT"] = "10"
os.environ["AGENT_BUILD_GPU_SHARE_MIN_FREE_PCT"] = "20"
os.environ["AGENT_BUILD_MAX_MEM_PRESSURE"] = "1"


class Client(NamedTuple):
    slots: tuple
    limit_min: float
    priority: int = 0
    gpu_pct: float = 100.0
    mode: str = None
    repeat: bool = True
    cpu_pct: float = None


# At a 90% cap, a 90% trainer fills the budget and a 10% burst needs hardware headroom
# to join it. A lone burst also occupies enough declared budget to keep that trainer out.
BURSTS = {"burst-a": Client((G,), 1.5, gpu_pct=10, mode=ab.BURST),
          "burst-b": Client((G,), 1.5, gpu_pct=10, mode=ab.BURST)}
TRAIN = Client((G,), 4, gpu_pct=90)
BENCHMARK = Client(ab.SLOTS, 2, mode=ab.ZERO_CONTENTION, repeat=False)
SCENARIOS = {
    # 25 Nov: a build holds heavy, a heavy+gpu job waits on it, short and long gpu jobs queue behind.
    "incident": {"build": Client((H,), 4), "both": Client((H, G), 2),
                 "render": Client((G,), 1), "train": Client((G,), 3)},
    # Short jobs on both of the waiter's slots: can they take turns in front of it for ever?
    "two-lanes": {"build": Client((H,), 4), "check": Client((H,), 1),
                  "both": Client((H, G), 2), "render": Client((G,), 1)},
    # Two waiters for several slots that overlap on the gpu.
    "overlap": {"both": Client((H, G), 2), "gpusim": Client((G, S), 2),
                "build": Client((H,), 3), "render": Client((G,), 1)},
    # A fresh urgent job can always arrive. Aging must still give the low-priority client a turn.
    "priority": {"batch": Client((H,), 1, -1), "urgent": Client((H,), 1, 1), "next": Client((H,), 1, 1)},
    "burst-vs-zero-contention": {"train": TRAIN, "benchmark": BENCHMARK, **BURSTS},
    "burst-vs-batch": {"train": TRAIN, "batch": TRAIN._replace(limit_min=120), **BURSTS},
    # Disjoint slots competing for the 100% cooperative CPU budget: repeating light jobs must not
    # starve an aged heavy waiter that needs 50% CPU while sim holds 60%.
    "cpu-budget": {"sim": Client((S,), 2, cpu_pct=60),
                   "heavy": Client((H,), 2, cpu_pct=50),
                   "light-a": Client((L,), 1, cpu_pct=30),
                   "light-b": Client((G,), 1, gpu_pct=50, cpu_pct=30)},
}


def waiting_job(spec, st, order, i):
    since = NOW - st[i][1] * TICK
    return {"state": "waiting", "seq": 1 + order.index(i), "since": since,
            "priority": spec[i].priority, "mode": spec[i].mode, "strict_at": since + STRICT_TICKS * TICK}


def explore(clients):
    """The reachable graph: {state: [(label, next state)]}. A state is (per-client status, waiting order)."""
    names = list(clients)
    spec = [clients[n] for n in names]

    records = [{"pid": i + 1, "slots": [s for s in ab.SLOTS if s in c.slots],
                "limit_min": c.limit_min, "mode": c.mode, "gpu_pct": c.gpu_pct,
                "cpu_pct": ab.default_cpu_pct(c.slots) if c.cpu_pct is None else c.cpu_pct}
               for i, c in enumerate(spec)]

    @lru_cache(maxsize=None)
    def slot_results(i, running):
        """Distinct first blockers from the real GPU rule, over all possible probe results."""
        held = {s for k in running for s in spec[k].slots}
        running_gpu = [records[k] for k in running if G in spec[k].slots]
        denied_gpu = ()
        for slot in records[i]["slots"]:
            if slot == G:
                ceiling = 85 if spec[i].mode == ab.BURST else None
                results = {ab.gpu_admission_block(spec[i].gpu_pct, running_gpu, ceiling,
                                                  lambda: {"device_pct": pct}) for pct in (0, 100)}
                if None not in results:
                    return (G,)
                if len(results) > 1:
                    denied_gpu = (G,)  # Busy and unavailable telemetry publish the same blocker.
            elif slot in held:
                return denied_gpu + (slot,)
        return denied_gpu + ("go",)

    finished = [("idle",) if c.repeat else ("done",) for c in spec]

    def job(st, order, i):
        c = st[i]
        j = records[i].copy()
        if c[0] == "wait":
            j.update(waiting_job(spec, st, order, i))
            if c[2] != "unset":
                j["blocked_on"] = c[2]
        else:
            j.update(state="running", seq=0, since=NOW - c[1] * TICK)
        return j

    def stale(st):
        return tuple(("wait", c[1], c[2], False) if c[0] == "wait" else c for c in st)

    def steps(state):
        st, order = state
        live = {i: job(st, order, i) for i, c in enumerate(st) if c[0] in ("wait", "run")}
        running = tuple(i for i, c in enumerate(st) if c[0] == "run")
        running_jobs = [live[k] for k in running]
        out = []
        for i, c in enumerate(st):
            if c[0] == "idle":
                arrived = st[:i] + (("wait", 0, "unset", False),) + st[i + 1:]
                out.append(("arrive " + names[i], (arrived, order + (i,))))
            elif c[0] == "run":
                out.append(("finish " + names[i], (stale(st[:i] + (finished[i],) + st[i + 1:]), order)))
            elif c[0] == "wait" and not c[3]:
                others = [j for k, j in live.items() if k != i]
                waiter, _ = ab.queue_block(live[i], others, NOW)
                outcomes = (None,) if waiter is not None else slot_results(i, running)
                for on in outcomes:
                    if on == "go":
                        post = ab.cpu_admission_block(live[i], others, running_jobs, NOW)
                        if post is None:
                            started = st[:i] + (("run", 0),) + st[i + 1:]
                            out.append(("start " + names[i], (stale(started), tuple(k for k in order if k != i))))
                        else:
                            pub = ab.blocked_on_for(post)
                            tried = st[:i] + (("wait", c[1], pub, True),) + st[i + 1:]
                            out.append(("try " + names[i], (tried, order)))
                    else:
                        tried = st[:i] + (("wait", c[1], on, True),) + st[i + 1:]
                        # A record write does not open a slot. In the GPU queues both
                        # queue-blocked and GPU-blocked records reserve the same GPU slot.
                        out.append(("try " + names[i], (tried, order)))
        if all(c[3] for c in st if c[0] == "wait"):
            nxt = []
            for i, c in enumerate(st):
                if c[0] == "run":
                    nxt.append(finished[i] if (c[1] + 1) * TICK >= spec[i].limit_min * 60 else ("run", c[1] + 1))
                elif c[0] == "wait":
                    nxt.append(("wait", min(c[1] + 1, STRICT_TICKS), c[2], False))
                else:
                    nxt.append(c)
            out.append(("30s", (tuple(nxt), order)))
        return out

    start = (tuple(("idle",) for _ in spec), ())
    graph, parent, todo = {}, {start: None}, deque([start])
    while todo:
        state = todo.popleft()
        graph[state] = steps(state)
        for label, nxt in graph[state]:
            if nxt not in parent:
                parent[nxt] = (state, label)
                todo.append(nxt)
    return names, spec, graph, parent


def trace(parent, state):
    path = []
    while parent[state] is not None:
        state, label = parent[state]
        path.append(label)
    return " > ".join(reversed(path)) or "(the start)"


def stuck(names, spec, graph, parent):
    for st, order in graph:
        if order and all(c[3] for c in st if c[0] == "wait"):
            if not any(c[0] == "run" for c in st):
                return "jobs wait and nothing runs after: " + trace(parent, (st, order))
            first = min(order, key=lambda i: ab.queue_key(waiting_job(spec, st, order, i), NOW))
            if st[first][2] is None:
                return "%s is first in the queue and blocked by the queue after: %s" % (names[first], trace(parent, (st, order)))
    return None


def burst_overlap(names, spec, graph, parent):
    for state in graph:
        running = [i for i, c in enumerate(state[0]) if c[0] == "run"]
        bursts = [names[i] for i in running if spec[i].mode == ab.BURST]
        benches = [names[i] for i in running if spec[i].mode == ab.ZERO_CONTENTION]
        if bursts and len(bursts + benches) > 1:
            return "%s run together after: %s" % (" and ".join(bursts + benches), trace(parent, state))
    return None


def components(nodes, edges):
    """Strongly connected components of the subgraph, in reverse topological order (Tarjan, iterative)."""
    index, low, on_stack, stack, out, n = {}, {}, set(), [], [], 0
    for root in nodes:
        if root in index:
            continue
        work = [(root, iter(edges(root)))]
        index[root] = low[root] = n
        n += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            v, it = work[-1]
            for w in it:
                if w not in index:
                    index[w] = low[w] = n
                    n += 1
                    stack.append(w)
                    on_stack.add(w)
                    work.append((w, iter(edges(w))))
                    break
                if w in on_stack:
                    low[v] = min(low[v], index[w])
            else:
                work.pop()
                if work:
                    low[work[-1][0]] = min(low[work[-1][0]], low[v])
                if low[v] == index[v]:
                    comp = []
                    while True:
                        w = stack.pop()
                        on_stack.discard(w)
                        comp.append(w)
                        if w == v:
                            break
                    out.append(comp)
    return out


def cycle_trace(graph, origin, tick_target, component):
    """Close the positive-time edge with a path back to its source inside the SCC."""
    todo = deque([tick_target])
    parent = {tick_target: None}
    while origin not in parent:
        state = todo.popleft()
        for label, nxt in graph[state]:
            if nxt in component and nxt not in parent:
                parent[nxt] = state, label
                todo.append(nxt)
    tail = trace(parent, origin)
    return "30s" if origin == tick_target else "30s > " + tail


def waits(names, graph, parent):
    """Per client: ('starved', trace) or ('max', minutes), over the states in which it is waiting."""
    result = {}
    for i, name in enumerate(names):
        inside = {s for s in graph if s[0][i][0] == "wait"}
        comps = components(inside, lambda s: [t for _, t in graph[s] if t in inside])
        of = {s: k for k, comp in enumerate(comps) for s in comp}
        longest, starved = [0] * len(comps), None
        for k, comp in enumerate(comps):  # reverse topological: every component reachable from k is already done
            best = 0
            for s in comp:
                for label, t in graph[s]:
                    if t not in inside:
                        continue
                    cost = TICK if label == "30s" else 0
                    if of[t] == k:
                        if cost:
                            starved = (s, t, set(comp))
                            break
                    else:
                        best = max(best, cost + longest[of[t]])
                if starved:
                    break
            if starved:
                break
            longest[k] = best
        if starved:
            origin, tick_target, component = starved
            result[name] = ("starved", "%s still waiting after: %s | repeat: %s"
                            % (name, trace(parent, origin), cycle_trace(graph, origin, tick_target, component)))
        else:
            result[name] = ("max", max((longest[of[s]] for s in inside if s[0][i][1:3] == (0, "unset")), default=0) / 60)
    return result


def check(which, show=True):
    """Explore the scenarios; print the tables when `show`; return the problems found."""
    problems = []
    say = print if show else (lambda *a: None)
    for title in which:
        clients = SCENARIOS[title]
        say("%s: %s" % (title, ", ".join("%s=%s/%gm" % (n, c.mode or ab.names(c.slots), c.limit_min) for n, c in clients.items())))
        rows = {}
        gpu_modes = any(c.mode for c in clients.values())
        cpu_only = title == "cpu-budget"
        # The GPU-only waiters share the same slot and a benchmark reserves all slots
        # immediately. Neither can lend a slot through the legacy PASS_MAX policy.
        for pass_max in ("0",) if gpu_modes or cpu_only else ("0", "1", "2"):
            os.environ["AGENT_BUILD_PASS_MAX"] = pass_max
            names, spec, graph, parent = explore(clients)
            problem = stuck(names, spec, graph, parent)
            if problem:
                problems.append("STUCK in %s with PASS_MAX=%s: %s" % (title, pass_max, problem))
            if gpu_modes:
                problem = burst_overlap(names, spec, graph, parent)
                if problem:
                    problems.append("OVERLAP in %s: %s" % (title, problem))
                train = names.index("train")
                burst_starts = {"start " + n for n, c in clients.items() if c.mode == ab.BURST}
                batch = names.index("batch") if "batch" in names else None
                if not any(st[train][0] == "run" and (batch is None or st[batch][:2] == ("wait", STRICT_TICKS))
                           and any(label in burst_starts for label, _ in edges)
                           for (st, _), edges in graph.items()):
                    problems.append("NO BURST AHEAD in %s: no burst shares with training in the expected queue" % title)
            rows[pass_max] = (len(graph), waits(names, graph, parent))
            problems += ["STARVED in %s with PASS_MAX=%s: %s" % (title, pass_max, what)
                         for kind, what in rows[pass_max][1].values() if kind == "starved"]
        say("  %-12s%s      states" % ("PASS_MAX", "".join("%10s" % n for n in clients)))
        for pass_max, (count, w) in rows.items():
            cells = "".join("%10s" % ("%g" % v if k == "max" else "for ever") for k, v in (w[n] for n in clients))
            say("  %-12s%s %11d" % (pass_max + " min" + (" (off)" if pass_max == "0" else ""), cells, count))
        for pass_max in list(rows)[1:]:
            for n in clients:
                a, b = rows["0"][1][n], rows[pass_max][1][n]
                if a[0] == "max" and b[0] == "max" and b[1] > a[1]:
                    problems.append("LONGER WAIT in %s with PASS_MAX=%s: %s can wait %g minutes, %g without running ahead"
                                    % (title, pass_max, n, b[1], a[1]))
    return problems


def check_resource_gates():
    """Verify host-load isolation and kernel memory-pressure gates directly against real admission."""
    problems = []
    # 1. An aged heavy waiter stalled on host load must NOT block --light or --gpu-burst,
    #    while still blocking itself at high load and starting once load recovers.
    heavy = {"pid": 1, "slots": [H], "state": "waiting", "seq": 1, "since": NOW - STRICT_TICKS * TICK,
             "strict_at": NOW, "priority": 0, "cpu_pct": 50.0, "gpu_pct": 0.0, "limit_min": 30.0,
             "memory_floors": (10.0, 10.0)}
    load_blk = ab.load_admission_block(heavy, 40.0)
    if load_blk is None:
        problems.append("LOAD_VIOLATION: heavy was admitted at 1m load 40.0 > 30.0")
    else:
        heavy["blocked_on"] = ab.blocked_on_for(load_blk)
    light = {"pid": 2, "slots": [L], "state": "waiting", "seq": 2, "since": NOW,
             "strict_at": NOW + STRICT_TICKS * TICK, "priority": 0, "cpu_pct": 30.0, "gpu_pct": 0.0,
             "limit_min": 10.0, "memory_floors": (10.0, 10.0)}
    burst = {"pid": 3, "slots": [G], "state": "waiting", "seq": 3, "since": NOW,
             "strict_at": NOW + STRICT_TICKS * TICK, "priority": 0, "cpu_pct": 5.0, "gpu_pct": 10.0,
             "mode": ab.BURST, "limit_min": 1.5, "memory_floors": (10.0, 10.0)}
    for name, candidate in (("light", light), ("burst", burst)):
        if ab.queue_block(candidate, [heavy], NOW)[0] is not None:
            problems.append("LOAD_ISOLATION: %s blocked in queue_block by load-stalled heavy" % name)
        if ab.cpu_admission_block(candidate, [heavy], [], NOW) is not None:
            problems.append("LOAD_ISOLATION: %s blocked in cpu_admission_block by aged load-stalled heavy" % name)
        if ab.load_admission_block(candidate, 40.0) is not None:
            problems.append("LOAD_ISOLATION: %s blocked directly by load_admission_block at load 40.0" % name)
    if ab.load_admission_block(heavy, 15.0) is not None:
        problems.append("LOAD_RECOVERY: heavy still blocked after load recovered to 15.0")

    # 2. Kernel memory pressure (warning/critical) must block EVERY class including --gpu-burst,
    #    while at normal pressure + 15% free RAM a burst passes a 20%-floor shared waiter and yields at 25%.
    train = {"pid": 10, "slots": [G], "state": "running", "seq": 0, "since": NOW - 60,
             "gpu_pct": 50.0, "cpu_pct": 5.0, "limit_min": 60.0}
    share = {"pid": 11, "slots": [G], "state": "waiting", "seq": 1, "since": NOW - STRICT_TICKS * TICK,
             "strict_at": NOW, "priority": 0, "gpu_pct": 50.0, "cpu_pct": 5.0, "limit_min": 60.0,
             "memory_floors": (10.0, 20.0), "blocked_on": "memory"}
    for pressure in (2, 4):
        for name, candidate in (("heavy", heavy), ("share", share), ("burst", burst)):
            if ab.memory_block(candidate, (50 * ab.GIB, 100 * ab.GIB), 0, [train], pressure=pressure) is None:
                problems.append("PRESSURE_VIOLATION: %s admitted at pressure level %d" % (name, pressure))
    if ab.memory_block(share, (15 * ab.GIB, 100 * ab.GIB), 0, [train], pressure=1) is None:
        problems.append("MEMORY_FLOOR: shared gpu waiter admitted at 15% < 20% share floor")
    if ab.memory_block(burst, (15 * ab.GIB, 100 * ab.GIB), 0, [train], pressure=1) is not None:
        problems.append("BURST_HEADROOM: burst blocked at 15% free and normal pressure")
    if ab.memory_block(share, (25 * ab.GIB, 100 * ab.GIB), 0, [train], pressure=1) is not None:
        problems.append("MEMORY_RECOVERY: shared gpu waiter still blocked at 25% free and normal pressure")
    problems += check_swap_gate(heavy, light, burst, share, train)
    return problems


def check_swap_gate(heavy, light, burst, share, train):
    """Every combination of swap level, swap-out rate, pressure and job class, against the rule:
    swap over a job's ceiling blocks exactly when it is active (growing, rate unknown, pressure
    above normal, or past the hard ceiling). SWAP_STUCK is the 2026-12-15 incident: idle swap
    held the whole queue for ~3 h."""
    problems = []
    saved = {k: os.environ.pop(k, None) for k in ("AGENT_BUILD_MAX_SWAP_GB", "AGENT_BUILD_GPU_SHARE_MAX_SWAP_GB",
                                                   "AGENT_BUILD_HARD_MAX_SWAP_GB", "AGENT_BUILD_MAX_SWAPOUT_MIB_S",
                                                   "AGENT_BUILD_MIN_FREE_PCT", "AGENT_BUILD_MAX_MEM_PRESSURE",
                                                   "AGENT_BUILD_TEST_SWAP_GB", "AGENT_BUILD_TEST_SWAPOUT_MIB_S")}
    try:
        rate_cap, hard = ab.max_swapout_mib_s(), 2 * ab.max_swap_gb()  # the spec's own ceiling, not the code's
        mem = (90 * ab.GIB, 100 * ab.GIB)
        for name, job, running_gpu in (("heavy", heavy, []), ("light", light, []), ("burst", burst, [train]),
                                       ("share", share, [train])):
            cap = ab.gpu_share_max_swap_gb() if name == "share" else ab.max_swap_gb()
            for swap in [x / 2 for x in range(0, 41)]:
                for rate in (None, 0.0, rate_cap, rate_cap + 0.5, 40.0):
                    for pressure in (1, 2, 4):
                        if pressure > 1 and name == "burst":
                            continue  # pressure blocks bursts before swap is read (PRESSURE_VIOLATION covers it)
                        blk = ab.memory_block(job, mem, 0, running_gpu, pressure=pressure, swap_gb=swap,
                                              swap_rate=rate)
                        idle = rate is not None and rate <= rate_cap and pressure == 1 and swap <= hard
                        state = "%s swap=%.1f cap=%.1f rate=%s pressure=%d" % (name, swap, cap, rate, pressure)
                        if swap > cap and not idle and blk is None:
                            problems.append("SWAP_VIOLATION: active swap admitted: " + state)
                        if (swap <= cap or idle) and pressure == 1 and blk is not None:
                            problems.append("SWAP_STUCK: idle swap blocked (%s): %s" % (blk[0], state))
        # The rate is unknown only until the next poll: two samples a second apart give a number.
        clock, outs = [1000.0], [0]
        real_mono, real_vm = ab.time.monotonic, ab._vm_stats
        ab.time.monotonic = lambda: clock[0]
        ab._vm_stats = lambda: type("V", (), {"swapouts": outs[0]})()
        ab._SWAPOUT_SAMPLE = None
        try:
            if sys.platform == "darwin":
                first = ab.swapout_rate()
                clock[0] += 1.5
                second = ab.swapout_rate()
                if first is not None or second is None or second != 0.0:
                    problems.append("SWAP_RATE: rate %r then %r over two idle polls, expected None then 0.0"
                                    % (first, second))
        finally:
            ab.time.monotonic, ab._vm_stats, ab._SWAPOUT_SAMPLE = real_mono, real_vm, None
    finally:
        os.environ.update({k: v for k, v in saved.items() if v is not None})
    return problems


def try_admit(job, others, now, hw_pct, load1, mem_pct, pressure):
    """Mirror run().try_all() using the exact pure admission primitives in agent-build."""
    running = [j for j in others if j["state"] == "running"]
    running_gpu = [j for j in running if G in j["slots"]]
    mem = (int(mem_pct * ab.GIB), 100 * ab.GIB)
    recent_gb = sum(max(0.0, j.get("mem_gb") or 0.0) for j in running
                    if now - j["since"] < (120 if G in j["slots"] else 60))
    if job.get("mode") == ab.BURST:
        recovered_mem = {j["pid"] for j in others if j["state"] == "waiting" and j.get("blocked_on") == "memory"
                         and ab.memory_block(j, mem, recent_gb, running_gpu, pressure) is None}
        recovered_load = {j["pid"] for j in others if j["state"] == "waiting" and j.get("blocked_on") == "load"
                          and ab.load_admission_block(j, load1) is None}
        recovered = recovered_mem | recovered_load
        if recovered:
            others = [dict(j, blocked_on=None) if j["pid"] in recovered else j for j in others]
    waiter, _ = ab.queue_block(job, others, now)
    if waiter is not None:
        return ("queue", waiter)
    blk = ab.memory_block(job, mem, recent_gb, running_gpu, pressure)
    if blk is not None:
        return blk
    held = {s for r in running for s in r["slots"] if s != G}
    for s in job["slots"]:
        if s == G:
            ceiling = 85.0 if job.get("mode") == ab.BURST else None
            blk = ab.gpu_admission_block(job["gpu_pct"], running_gpu, ceiling, lambda: {"device_pct": hw_pct})
            if blk is not None:
                return blk
        elif s in held:
            return ("slot", s)
    return ab.cpu_admission_block(job, others, running, now) or ab.load_admission_block(job, load1)


def fuzz(traces=500, seed=1):
    """Randomized state-machine fuzzer over all classes, priorities, bumps, preempts, load & pressure."""
    rng = random.Random(seed)
    profiles = [
        ((H,), 4.0, 50.0, 0.0, None),
        ((L,), 2.0, 20.0, 0.0, None),
        ((S,), 4.0, 60.0, 0.0, None),
        ((G,), 4.0, 5.0, 100.0, None),
        ((G,), 4.0, 5.0, 50.0, None),
        ((H, G), 3.0, 50.0, 100.0, None),
        ((G,), 1.5, 5.0, 10.0, ab.BURST),
        (ab.SLOTS, 2.0, 95.0, 100.0, ab.ZERO_CONTENTION),
    ]
    for t in range(traces):
        n_clients = rng.randint(4, 7)
        now, seq = float(NOW), 0
        clients = []
        for idx in range(n_clients):
            slots, lim, cpu_pct, gpu_pct, mode = rng.choice(profiles)
            share_floor = 20.0 if mode != ab.BURST and G in slots and gpu_pct < 100 else 10.0
            clients.append({
                "pid": idx + 1, "slots": list(slots), "limit_min": lim, "mode": mode,
                "cpu_pct": cpu_pct, "gpu_pct": gpu_pct, "mem_gb": rng.choice([0.0, 0.0, 4.0]),
                "memory_floors": (10.0, share_floor), "state": "idle", "seq": 0, "since": now,
                "strict_at": now, "priority": 0, "blocked_on": None,
            })

        def check_safety(admitted=None, pressure=1, load1=0.0):
            running = [c for c in clients if c["state"] == "running"]
            for s in (H, L, S):
                holders = [c["pid"] for c in running if s in c["slots"]]
                if len(holders) > 1:
                    return "trace %d: slot %s held concurrently by %s" % (t, s, holders)
            benches = [c["pid"] for c in running if c["mode"] == ab.ZERO_CONTENTION]
            if benches and len(running) > 1:
                return "trace %d: zero-contention %s overlapped with %s" % (t, benches, [c["pid"] for c in running])
            rgpu = [c for c in running if G in c["slots"]]
            if len([c for c in rgpu if c["mode"] == ab.BURST]) > 1:
                return "trace %d: overlapping bursts" % t
            if any(c["gpu_pct"] >= 100.0 for c in rgpu) and len(rgpu) > 1:
                return "trace %d: exclusive gpu overlapped with %s" % (t, [c["pid"] for c in rgpu])
            if admitted is not None:
                if pressure > 1:
                    return "trace %d: job %d admitted under pressure %d" % (t, admitted["pid"], pressure)
                if (admitted["mode"] not in (ab.BURST, ab.ZERO_CONTENTION)
                        and (H in admitted["slots"] or S in admitted["slots"]) and load1 > 30.0):
                    return "trace %d: job %d admitted at host load %.1f" % (t, admitted["pid"], load1)
                if len(running) > 1 and admitted["cpu_pct"] > 0:
                    used = sum(c["cpu_pct"] for c in running)
                    if used > 100.0 + 1e-6:
                        return "trace %d: cpu budget exceeded (%.1f%%)" % (t, used)
            return None

        hw_pct, load1, mem_pct, pressure = 10.0, 5.0, 50.0, 1
        for _step in range(80):
            op = rng.choice(["arrive", "poll", "poll", "poll", "finish", "tick", "env", "reorder", "preempt"])
            if op == "env":
                hw_pct = rng.choice([10.0, 60.0, 95.0])
                load1 = rng.choice([5.0, 20.0, 40.0])
                mem_pct = rng.choice([8.0, 15.0, 35.0, 60.0])
                pressure = rng.choice([1, 1, 1, 2, 4])
            elif op == "arrive":
                idle = [c for c in clients if c["state"] == "idle"]
                if idle:
                    c = rng.choice(idle)
                    rank = rng.choice([-1, 0, 0, 1])
                    peers = [j for j in clients if j["state"] == "waiting" and (rank == -1 or j["priority"] == rank)]
                    seq += 1
                    c.update(state="waiting", priority=rank, seq=seq, since=now,
                             strict_at=ab.aging_deadline(peers, now), blocked_on=None)
            elif op == "finish":
                running = [c for c in clients if c["state"] == "running"]
                if running:
                    rng.choice(running).update(state="idle", blocked_on=None)
            elif op == "reorder":
                waiting = [c for c in clients if c["state"] == "waiting"]
                if waiting:
                    c = rng.choice(waiting)
                    bump = rng.choice([True, False])
                    rank = 1 if bump else -1
                    peers = [j for j in waiting if j is not c and (not bump or j["priority"] == rank)]
                    if bump:
                        new_seq = min(j["seq"] for j in waiting) - 1
                    else:
                        seq += 1
                        new_seq = seq
                    c.update(priority=rank, seq=new_seq, strict_at=ab.aging_deadline(peers, now, front=bump))
            elif op == "preempt":
                running = [c for c in clients if c["state"] == "running" and c["mode"] != ab.ZERO_CONTENTION]
                if running:
                    c = rng.choice(running)
                    peers = [j for j in clients if j["state"] == "waiting"]
                    seq += 1
                    c.update(state="waiting", priority=-1, seq=seq, since=now,
                             strict_at=ab.aging_deadline(peers, now), blocked_on=None)
            elif op == "tick":
                now += TICK
                for c in clients:
                    if c["state"] == "running" and now - c["since"] >= c["limit_min"] * 60:
                        c.update(state="idle", blocked_on=None)
            elif op == "poll":
                waiting = [c for c in clients if c["state"] == "waiting"]
                if waiting:
                    c = rng.choice(waiting)
                    others = [j for j in clients if j is not c and j["state"] in ("waiting", "running")]
                    blk = try_admit(c, others, now, hw_pct, load1, mem_pct, pressure)
                    if blk is None:
                        c.update(state="running", since=now, blocked_on=None)
                        err = check_safety(admitted=c, pressure=pressure, load1=load1)
                        if err:
                            return err
                    else:
                        c["blocked_on"] = ab.blocked_on_for(blk)
            err = check_safety()
            if err:
                return err

        # Drain liveness check: once external resources recover and arrivals stop, every queued job must finish.
        for _drain in range(400):
            active = [c for c in clients if c["state"] != "idle"]
            if not active:
                break
            progressed = False
            for c in sorted((j for j in clients if j["state"] == "waiting"), key=lambda j: ab.queue_key(j, now)):
                others = [j for j in clients if j is not c and j["state"] in ("waiting", "running")]
                blk = try_admit(c, others, now, hw_pct=0.0, load1=0.0, mem_pct=80.0, pressure=1)
                if blk is None:
                    c.update(state="running", since=now, blocked_on=None)
                    err = check_safety(admitted=c, pressure=1, load1=0.0)
                    if err:
                        return err
                    progressed = True
                else:
                    c["blocked_on"] = ab.blocked_on_for(blk)
            if not progressed:
                running = [c for c in clients if c["state"] == "running"]
                if not running:
                    # One extra poll round clears any stale blocked_on records before declaring deadlock.
                    for c in [j for j in clients if j["state"] == "waiting"]:
                        others = [j for j in clients if j is not c and j["state"] in ("waiting", "running")]
                        blk = try_admit(c, others, now, hw_pct=0.0, load1=0.0, mem_pct=80.0, pressure=1)
                        if blk is None:
                            c.update(state="running", since=now, blocked_on=None)
                            progressed = True
                        else:
                            c["blocked_on"] = ab.blocked_on_for(blk)
                    if not progressed:
                        return "trace %d: STUCK during drain with waiters %s" % (
                            t, [(c["pid"], c["slots"], c["blocked_on"]) for c in clients if c["state"] == "waiting"])
                else:
                    now += TICK
                    for c in running:
                        if now - c["since"] >= c["limit_min"] * 60:
                            c.update(state="idle", blocked_on=None)
        else:
            return "trace %d: failed to drain within 400 steps" % t
    return None


# Broken policies the checker must catch. If one of these passes, the checker is blind there and its
# "no problems" on the real policy means nothing.
def _no_order(job, others, now):
    return None, {}


def _no_aging(job, now):
    return -job.get("priority", 0), job["seq"]


def _no_reservation(job, others, now):
    for j in others:
        if (j["state"] == "waiting" and j.get("seq", 0) < job["seq"] and set(j["slots"]) & set(job["slots"])
                and j.get("blocked_on") in job["slots"]):
            return j, {}
    return None, {}


def _pass_without_end(job, waiter, others, now):
    if job["limit_min"] > ab.pass_max_min():
        return None
    blocking = set(waiter["slots"]) - set(job["slots"])
    return next((r for r in others if r["state"] == "running" and set(r["slots"]) & blocking), None)


_queue_block = ab.queue_block
_gpu_admission_block = ab.gpu_admission_block
_cpu_admission_block = ab.cpu_admission_block
_memory_block = ab.memory_block
_blocked_on_for = ab.blocked_on_for


def _burst_ignores_benchmark(job, others, now):
    if job.get("mode") == ab.BURST:
        others = [j for j in others if not (j["state"] == "waiting" and j.get("mode") == ab.ZERO_CONTENTION)]
    return _queue_block(job, others, now)


def _overlapping_bursts(gpu_pct, running_gpu, ceiling, read_hw):
    if ceiling is not None:
        running_gpu = [dict(j, mode=None) if j.get("mode") == ab.BURST else j for j in running_gpu]
    return _gpu_admission_block(gpu_pct, running_gpu, ceiling, read_hw)


def _cpu_ignores_aged_waiter(job, others, running, now):
    return _cpu_admission_block(job, [], running, now)


def _load_mapped_to_cpu(block):
    return "cpu" if block[0] == "load" else _blocked_on_for(block)


def _sticky_swap(job, mem, recent_gb, running_gpu, pressure=None, swap_gb=None, disk_gb=None, swap_rate=None):
    return _memory_block(job, mem, recent_gb, running_gpu, pressure, swap_gb, disk_gb, None)


def _swap_ignores_rate(job, mem, recent_gb, running_gpu, pressure=None, swap_gb=None, disk_gb=None, swap_rate=None):
    return _memory_block(job, mem, recent_gb, running_gpu, pressure, swap_gb, disk_gb, 0.0)


def _burst_ignores_pressure(job, mem, recent_gb, running_gpu, pressure=None, swap_gb=None, disk_gb=None,
                            swap_rate=None):
    return _memory_block(job, mem, recent_gb, running_gpu, None if job.get("mode") == ab.BURST else pressure,
                         swap_gb, disk_gb, swap_rate)


MUTANTS = [
    ("priority", "a later job may overtake on the same slot", "queue_block", _no_order, "STARVED"),
    ("two-lanes", "a waiter for several slots reserves nothing", "queue_block", _no_reservation, "STARVED"),
    ("two-lanes", "running ahead ignores when the holder must end", "bound_for_pass", _pass_without_end, "STARVED"),
    ("priority", "later urgent jobs always outrank an old waiter", "queue_key", _no_aging, "STARVED"),
    ("burst-vs-zero-contention", "bursts ignore a waiting benchmark", "queue_block", _burst_ignores_benchmark,
     "benchmark still waiting"),
    ("burst-vs-zero-contention", "two bursts may share the GPU", "gpu_admission_block", _overlapping_bursts, "OVERLAP"),
    ("cpu-budget", "CPU budget ignores an aged CPU-blocked waiter", "cpu_admission_block", _cpu_ignores_aged_waiter,
     "STARVED"),
    ("resource-gates", "host-load blocker is published as cpu", "blocked_on_for", _load_mapped_to_cpu,
     "LOAD_ISOLATION"),
    ("resource-gates", "bursts ignore kernel memory pressure", "memory_block", _burst_ignores_pressure,
     "PRESSURE_VIOLATION"),
    ("resource-gates", "swap over the ceiling blocks even when idle", "memory_block", _sticky_swap, "SWAP_STUCK"),
    ("resource-gates", "swap ignores its growth rate", "memory_block", _swap_ignores_rate, "SWAP_VIOLATION"),
    ("resource-gates", "swap has no hard ceiling", "hard_max_swap_gb", lambda: 0.0, "SWAP_VIOLATION"),
]


def self_test():
    failed = False
    for scenario, what, name, broken, expect in MUTANTS:
        real = getattr(ab, name)
        setattr(ab, name, broken)
        try:
            found = check_resource_gates() if scenario == "resource-gates" else check([scenario], show=False)
        finally:
            setattr(ab, name, real)
        hit = [p for p in found if p.startswith(expect) or p.startswith("STARVED") and expect in p]
        print("%s  if %s: %s" % ("ok  " if hit else "MISS", what, (hit or found or ["nothing found"])[0][:230]))
        failed |= not hit
    return failed


def main(args):
    if args == ["--self-test"]:
        return 1 if self_test() else 0
    if args and args[0] == "--fuzz":
        traces = int(args[1]) if len(args) > 1 and args[1].isdigit() else 500
        seed = int(args[args.index("--seed") + 1]) if "--seed" in args else 1
        problem = fuzz(traces=traces, seed=seed)
        if problem:
            print("FUZZ FAILED: " + problem)
            return 1
        print("fuzz ok: %d randomized traces (seed %d), zero safety or liveness violations" % (traces, seed))
        return 0
    problems = check(args or list(SCENARIOS))
    if not args:
        problems += check_resource_gates()
    for p in problems:
        print(p)
    print("PROBLEMS FOUND (above)" if problems else "no stuck state, no starvation, no burst overlap, no gate violations, no longer worst wait with PASS_MAX")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
