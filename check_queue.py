#!/usr/bin/env python3
"""check_queue.py: can anything get stuck? Every state of a small queue, with the real ordering policy.

    ./check_queue.py              all scenarios (under a minute)
    ./check_queue.py incident     one scenario
    ./check_queue.py --self-test  deliberately broken policies; each must be caught

This is a model checker for agent-build's queue. It does not model the policy: it imports
`queue_block` from the agent-build file beside it and calls it. What it models is the world around
that function, as a small machine whose every reachable state it visits:

    a client is idle, waiting or running;
    an idle client may arrive at any time, behind everyone already waiting, and comes back for ever;
    a waiter tries at any time, in any order: it asks queue_block, then takes its slots all or none,
        and records what blocked it, exactly as the tool does (another waiter may read that record late);
    a running job may finish at any moment, and is stopped when its limit is reached;
    30 seconds pass only once every waiter has tried since the last change (waiters poll twice a second).

It checks three things and prints a counterexample trace for any that fails:

    STUCK      a settled state where jobs wait and nothing runs, or where the job at the head of the
               queue is blocked by the queue and not by a slot that something holds.
    STARVED    a cycle, with time passing, through states in which one client waits throughout: it
               could wait for ever while others keep running.
    WORST WAIT the longest any client can wait, in minutes, over every behaviour of the others.
               Running ahead claims that no job's worst wait gets longer. The table shows it off and on.

Time moves in 30 second steps and limits are a few minutes, so the space is small; the policy only
compares ages and remaining times, so the shapes are the same at real sizes. Memory, foreign locks,
sleep and a killed wrapper are outside the model.
"""
import importlib.machinery
import importlib.util
import os
import sys
from collections import deque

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
H, G, S = ab.HEAVY, ab.GPU, ab.SIM

# name -> (slots, limit in minutes[, priority]). A limit of 1 is a short job.
SCENARIOS = {
    # 25 Nov: a build holds heavy, a heavy+gpu job waits on it, short and long gpu jobs queue behind.
    "incident": {"build": ((H,), 4), "both": ((H, G), 2), "render": ((G,), 1), "train": ((G,), 3)},
    # Short jobs on both of the waiter's slots: can they take turns in front of it for ever?
    "two-lanes": {"build": ((H,), 4), "check": ((H,), 1), "both": ((H, G), 2), "render": ((G,), 1)},
    # Two waiters for several slots that overlap on the gpu.
    "overlap": {"both": ((H, G), 2), "gpusim": ((G, S), 2), "build": ((H,), 3), "render": ((G,), 1)},
    # A fresh urgent job can always arrive. Aging must still give the low-priority client a turn.
    "priority": {"batch": ((H,), 1, -1), "urgent": ((H,), 1, 1), "next": ((H,), 1, 1)},
}


def waiting_job(spec, st, order, i):
    since = NOW - st[i][1] * TICK
    return {"state": "waiting", "seq": 1 + order.index(i), "since": since,
            "priority": spec[i][2] if len(spec[i]) > 2 else 0, "strict_at": since + STRICT_TICKS * TICK}


def explore(clients):
    """The reachable graph: {state: [(label, next state)]}. A state is (per-client status, waiting order)."""
    names = list(clients)
    spec = [clients[n] for n in names]

    def job(st, order, i):
        c = st[i]
        j = {"pid": i + 1, "slots": [s for s in ab.SLOTS if s in spec[i][0]], "limit_min": spec[i][1]}
        if c[0] == "wait":
            j.update(waiting_job(spec, st, order, i))
            if c[2] != "unset":
                j["blocked_on"] = c[2]
        else:
            j.update(state="running", seq=0, since=NOW - c[1] * TICK)
        return j

    def stale(st, but=None):
        return tuple(("wait", c[1], c[2], False) if c[0] == "wait" and k != but else c for k, c in enumerate(st))

    def steps(state):
        st, order = state
        live = [job(st, order, i) for i in range(len(st)) if st[i][0] != "idle"]
        held = {s for i, c in enumerate(st) if c[0] == "run" for s in spec[i][0]}
        out = []
        for i, c in enumerate(st):
            if c[0] == "idle":
                out.append(("arrive " + names[i], (st[:i] + (("wait", 0, "unset", False),) + st[i + 1:], order + (i,))))
            elif c[0] == "run":
                out.append(("finish " + names[i], (stale(st[:i] + (("idle",),) + st[i + 1:]), order)))
            elif not c[3]:
                waiter, _ = ab.queue_block(job(st, order, i), live, NOW)
                on = None if waiter is not None else next((s for s in ab.SLOTS if s in spec[i][0] and s in held), "go")
                if on == "go":
                    out.append(("start " + names[i], (stale(st[:i] + (("run", 0),) + st[i + 1:]), tuple(k for k in order if k != i))))
                else:
                    out.append(("try " + names[i], (st[:i] + (("wait", c[1], on, True),) + st[i + 1:], order)))
        if all(c[3] for c in st if c[0] == "wait"):
            nxt = []
            for i, c in enumerate(st):
                if c[0] == "run":
                    nxt.append(("idle",) if (c[1] + 1) * TICK >= spec[i][1] * 60 else ("run", c[1] + 1))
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
    for (st, order), edges in graph.items():
        if order and all(c[3] for c in st if c[0] == "wait"):
            if not any(c[0] == "run" for c in st):
                return "jobs wait and nothing runs after: " + trace(parent, (st, order))
            first = min(order, key=lambda i: ab.queue_key(waiting_job(spec, st, order, i), NOW))
            if st[first][2] is None:
                return "%s is first in the queue and blocked by the queue after: %s" % (names[first], trace(parent, (st, order)))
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
                            starved = (s, label)
                    else:
                        best = max(best, cost + longest[of[t]])
            longest[k] = best
        if starved:
            result[name] = ("starved", "time passes and the queue is back where it was, %s still waiting, after: %s"
                            % (name, trace(parent, starved[0])))
        else:
            result[name] = ("max", max((longest[of[s]] for s in inside if s[0][i][1:3] == (0, "unset")), default=0) / 60)
    return result


def check(which, show=True):
    """Explore the scenarios; print the tables when `show`; return the problems found."""
    problems = []
    say = print if show else (lambda *a: None)
    for title in which:
        clients = SCENARIOS[title]
        say("%s: %s" % (title, ", ".join("%s=%s/%dm" % (n, ab.names(c[0]), c[1]) for n, c in clients.items())))
        rows = {}
        for pass_max in ("0", "1", "2"):
            os.environ["AGENT_BUILD_PASS_MAX"] = pass_max
            names, spec, graph, parent = explore(clients)
            problem = stuck(names, spec, graph, parent)
            rows[pass_max] = (len(graph), waits(names, graph, parent))
            if problem:
                problems.append("STUCK in %s with PASS_MAX=%s: %s" % (title, pass_max, problem))
            problems += ["STARVED in %s with PASS_MAX=%s: %s" % (title, pass_max, what)
                         for kind, what in rows[pass_max][1].values() if kind == "starved"]
        say("  %-12s%s      states" % ("PASS_MAX", "".join("%10s" % n for n in clients)))
        for pass_max, (count, w) in rows.items():
            cells = "".join("%10s" % ("%g" % v if k == "max" else "for ever") for k, v in (w[n] for n in clients))
            say("  %-12s%s %11d" % (pass_max + " min" + (" (off)" if pass_max == "0" else ""), cells, count))
        for pass_max in ("1", "2"):
            for n in clients:
                a, b = rows["0"][1][n], rows[pass_max][1][n]
                if a[0] == "max" and b[0] == "max" and b[1] > a[1]:
                    problems.append("LONGER WAIT in %s with PASS_MAX=%s: %s can wait %g minutes, %g without running ahead"
                                    % (title, pass_max, n, b[1], a[1]))
    return problems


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


MUTANTS = [
    ("a later job may overtake on the same slot", "queue_block", _no_order, "STARVED"),
    ("a waiter for several slots reserves nothing", "queue_block", _no_reservation, "STARVED"),
    ("running ahead ignores when the holder must end", "bound_for_pass", _pass_without_end, "STARVED"),
    ("later urgent jobs always outrank an old waiter", "queue_key", _no_aging, "STARVED"),
]


def self_test():
    failed = False
    for what, name, broken, expect in MUTANTS:
        real = getattr(ab, name)
        setattr(ab, name, broken)
        try:
            found = check(["priority"] if name == "queue_key" else list(SCENARIOS), show=False)
        finally:
            setattr(ab, name, real)
        hit = [p for p in found if p.startswith(expect)]
        print("%s  if %s: %s" % ("ok  " if hit else "MISS", what, (hit or found or ["nothing found"])[0][:230]))
        failed |= not hit
    return failed


def main(args):
    if args == ["--self-test"]:
        return 1 if self_test() else 0
    problems = check(args or list(SCENARIOS))
    for p in problems:
        print(p)
    print("PROBLEMS FOUND (above)" if problems else "no stuck state, no starvation, no longer worst wait")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
