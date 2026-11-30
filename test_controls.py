#!/usr/bin/env python3
"""Exercise live queue edits and preemption with real wrappers in a private queue."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

AB = Path(__file__).resolve().with_name("agent-build")
HOLD = """
from pathlib import Path
import sys, time
name = sys.argv[1]
Path(name + '.ready').touch()
while not Path(name + '.done').exists():
    time.sleep(.02)
"""
TRAIN = """
from pathlib import Path
import signal, sys, time
checkpoint = Path('checkpoint')
if checkpoint.exists():
    with open('events', 'a') as f:
        print('restored', checkpoint.read_text(), file=f)
    sys.exit(23)
def save(sig, frame):
    checkpoint.write_text('step-17')
    with open('events', 'a') as f:
        print('saved', file=f)
    while Path('delay-exit').exists():
        time.sleep(.02)
    sys.exit(0)
signal.signal(signal.SIGTERM, save)
Path('training.ready').touch()
while True:
    signal.pause()
"""


def until(read):
    end = time.monotonic() + 25
    while time.monotonic() < end:
        value = read()
        if value:
            return value
        time.sleep(.02)
    raise AssertionError("timed out waiting for " + str(read))


class Controls(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BUILD")}
        self.env.update(AGENT_BUILD_DIR=tmp.name, AGENT_BUILD_MIN_FREE_PCT="0")
        self.children = []
        self.addCleanup(self.stop_children)

    def stop_children(self):
        for proc in self.children:
            if proc.poll() is None:
                proc.terminate()
        for proc in self.children:
            proc.wait(timeout=20)
            proc.stderr.close()

    def start(self, *args):
        proc = subprocess.Popen([sys.executable, AB, *args], cwd=self.d, env=self.env,
                                stderr=subprocess.PIPE, text=True)
        self.children.append(proc)
        return proc

    def ctl(self, *args, code=0):
        result = subprocess.run([sys.executable, AB, *map(str, args)], cwd=self.d, env=self.env,
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def record(self, proc, state):
        def read():
            self.assertIsNone(proc.poll(), "wrapper exited before reaching " + state)
            path = self.d / ("job.%d" % proc.pid)
            try:
                job = json.loads(path.read_text())
            except FileNotFoundError:
                return None
            return job if job["state"] == state else None
        return until(read)

    def ready(self, name):
        until((self.d / (name + ".ready")).exists)

    def test_reorder(self):
        holder = self.start(sys.executable, "-c", HOLD, "holder")
        self.ready("holder")
        waiters = {}
        for name, priority in [("batch", "low"), ("one", "normal"), ("urgent", "high"),
                               ("two", "normal"), ("next", "high")]:
            args = [] if priority == "normal" else ["--priority", priority]
            p = self.start(*args, "--preemptible", "sh", "-c", 'echo "$1" >> order', "sh", name)
            waiters[name] = p
            j = self.record(p, "waiting")
            self.assertEqual(j["priority"], {"high": 1, "normal": 0, "low": -1}[priority])
        def check_order(*names):
            lines = [s for s in self.ctl("--status").splitlines() if s.startswith("queue ")]
            self.assertEqual([int(s.split()[3].rstrip(",")) for s in lines], [waiters[n].pid for n in names])
            self.assertTrue(all("preemptible" in s for s in lines))
        check_order("urgent", "next", "one", "two", "batch")
        self.assertIn("queue 1:", self.ctl("--bump", waiters["batch"].pid))
        self.assertIn("queue 5:", self.ctl("--demote", waiters["urgent"].pid))
        self.assertIn("queue 3:", self.ctl("--bump", waiters["two"].pid, "normal"))
        check_order("batch", "next", "two", "one", "urgent")
        self.assertIn("not waiting", self.ctl("--bump", holder.pid, code=1))
        self.assertIn("must be running", self.ctl("--preempt", waiters["two"].pid, "test", code=1))
        refused = self.ctl("--preempt", holder.pid, "test", code=1)
        self.assertIn("--cancel", refused)
        self.assertIn("--preemptible", refused)
        self.assertFalse(list(self.d.glob("preempt.*")))
        (self.d / "holder.done").touch()
        for p in [holder, *waiters.values()]:
            self.assertEqual(p.wait(timeout=20), 0)
        self.assertEqual((self.d / "order").read_text().split(), ["batch", "next", "two", "one", "urgent"])

    def test_checkpoint_and_resume(self):
        train = self.start("--gpu", "--heavy", "--preemptible", "--priority", "high", sys.executable, "-c", TRAIN)
        self.ready("training")
        original = self.record(train, "running")
        urgent = self.start("--gpu", sys.executable, "-c", HOLD + "\nopen('events', 'a').write('urgent finished\\n')", "render")
        waiting = self.record(urgent, "waiting")
        self.ctl("--bump", urgent.pid)
        self.ctl("--preempt", "render first")  # PID omitted: target the heavy holder
        self.ready("render")
        resumed = self.record(train, "waiting")
        self.assertGreater(resumed["seq"], max(original["seq"], waiting["seq"]))
        self.assertEqual(resumed["priority"], -1)
        self.assertFalse((self.d / ("preempt.%d" % train.pid)).exists())
        self.assertIn("heavy  free", self.ctl("--status"))
        self.assertEqual((self.d / "events").read_text(), "saved\n")
        (self.d / "render.done").touch()
        self.assertEqual(urgent.wait(timeout=20), 0)
        self.assertEqual(train.wait(timeout=20), 23)
        self.assertIn("preempted (render first); re-queueing", train.stderr.read())
        self.assertEqual((self.d / "events").read_text().splitlines(), ["saved", "urgent finished", "restored step-17"])
        self.assertFalse(list(self.d.glob("job.*")))

    def test_aged_reservation_still_requires_a_bound(self):
        self.env["AGENT_BUILD_STRICT_AFTER"] = "0"
        holder = self.start("--max-minutes", "4", "build", sys.executable, "-c", HOLD, "build")
        self.ready("build")
        both = self.start("--gpu", "--heavy", "--priority", "low", "true")
        until(lambda: self.record(both, "waiting").get("blocked_on") == "0")
        self.assertIn("priority low (aged to high)", self.ctl("--status"))
        # Even a high-priority job must fit inside the other holder's remaining bound.
        self.ctl("--gpu", "--priority", "high", "--max-wait", "0", "--max-minutes", "4", "too long", "true", code=69)
        passed = self.ctl("--gpu", "--priority", "high", "--max-minutes", "1", "short", "true")
        self.assertIn("running ahead of pid %d" % both.pid, passed)
        (self.d / "build.done").touch()
        self.assertEqual(holder.wait(timeout=20), 0)
        self.assertEqual(both.wait(timeout=20), 0)

    def test_yield_cpu_across_disjoint_slots(self):
        train = self.start("--sim", "--cpu", "100", "--preemptible", sys.executable, "-c", TRAIN)
        self.ready("training")
        build = self.start("--light", "--cpu", "100", "sh", "-c", "echo built >> events")
        until(lambda: self.record(build, "waiting").get("blocked_on") == "cpu")
        self.ctl("--bump", build.pid)
        self.ctl("--preempt", train.pid, "build first")
        self.assertEqual(build.wait(timeout=20), 0)
        self.assertEqual(train.wait(timeout=20), 23)
        self.assertEqual((self.d / "events").read_text().splitlines(), ["saved", "built", "restored step-17"])

    def test_cancel_during_preempt(self):
        (self.d / "delay-exit").touch()
        train = self.start("--preemptible", sys.executable, "-c", TRAIN)
        self.ready("training")
        self.ctl("--preempt", train.pid, "first request")
        until((self.d / "checkpoint").exists)
        self.ctl("--preempt", train.pid, "repeat request")
        self.assertEqual((self.d / ("preempt.%d" % train.pid)).read_text().strip(), "first request")
        cancel = self.start("--cancel", str(train.pid), "stop for good")
        until((self.d / ("cancel.%d" % train.pid)).exists)
        (self.d / "delay-exit").unlink()
        self.assertEqual(train.wait(timeout=20), 75)
        self.assertEqual(cancel.wait(timeout=20), 0)
        self.assertIn("stop for good", train.stderr.read())
        self.assertEqual((self.d / "events").read_text(), "saved\n")
        self.assertFalse(list(self.d.glob("preempt.*")))

    def test_escalate_after_leader_exits(self):
        # The worker holds a separate flock and ignores TERM. A premature restart cannot take it.
        worker = """
import fcntl, signal
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
signal.alarm(35)  # a broken wrapper must not leave this fixture running after the test
with open('worker.lock', 'w') as f:
    fcntl.flock(f, fcntl.LOCK_EX)
    Path('worker.ready').touch()
    signal.pause()
"""
        leader = """
import fcntl, signal, subprocess, sys
from pathlib import Path
if Path('worker.ready').exists():
    with open('worker.lock') as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    sys.exit(19)
subprocess.Popen([sys.executable, '-c', sys.argv[1]])
signal.pause()
"""
        job = self.start("--preemptible", sys.executable, "-c", leader, worker)
        self.ready("worker")
        self.ctl("--preempt", job.pid, "drain workers")
        self.assertEqual(job.wait(timeout=25), 19, job.stderr.read())
        with (self.d / "worker.lock").open() as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_invalid_controls(self):
        for args in [("--priority", "urgent", "true"), ("--preempt", "1"), ("--bump",),
                     ("--bump", "1", "urgent"), ("--demote", "0"), ("--demote", "1", "high")]:
            self.ctl(*args, code=2)


if __name__ == "__main__":
    unittest.main()
