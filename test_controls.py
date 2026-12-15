#!/usr/bin/env python3
"""Exercise scheduling controls with real wrappers in private queues."""
import fcntl
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
import os
from pathlib import Path
import plistlib
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

AB = Path(__file__).resolve().with_name("agent-build")
loader = SourceFileLoader("agent_build", str(AB))
ab = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(ab)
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
        self.env.update(AGENT_BUILD_DIR=tmp.name, AGENT_BUILD_MIN_FREE_PCT="0",
                        AGENT_BUILD_TEST_GPU_HW="device=2,renderer=1,tiler=1,in_use_gb=3.2",
                        AGENT_BUILD_TEST_MEM_PRESSURE="1", AGENT_BUILD_TEST_LOAD="0",
                        # The host's real swap leaked in: three memory tests failed whenever the
                        # machine had swapped past the ceiling (7.8 GiB, 2026-12-15). Swap tests set their own.
                        AGENT_BUILD_TEST_SWAP_GB="0")
        self.command = [sys.executable, AB]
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
        proc = subprocess.Popen([*self.command, *args], cwd=self.d, env=self.env,
                                stderr=subprocess.PIPE, text=True)
        self.children.append(proc)
        return proc

    def ctl(self, *args, code=0):
        result = subprocess.run([*self.command, *map(str, args)], cwd=self.d, env=self.env,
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

    def hold(self, name, *args):
        proc = self.start(*args, sys.executable, "-c", HOLD, name)
        self.ready(name)
        return proc

    def release(self, name, proc):
        (self.d / (name + ".done")).touch()
        self.assertEqual(proc.wait(timeout=20), 0, proc.stderr.read() if proc.poll() is not None else "")

    def fill_shared_gpu(self):
        self.env["AGENT_BUILD_GPU_SHARE_MIN_FREE_PCT"] = "0"
        self.hold("train-a", "--gpu-share")
        self.hold("train-b", "--gpu-share")

    def test_gpu_telemetry(self):
        self.env["AGENT_BUILD_TEST_GPU_HW"] = "device=37,renderer=3,tiler=4,in_use_gb=3.2"
        self.assertIn("gpu hardware: 37% device, 3% renderer, 3.2 GiB in use", self.ctl("--status"))
        data = {"Device Utilization %": 83, "Renderer Utilization %": 20,
                "Tiler Utilization %": 29, "In use system memory": 8192}
        payload = plistlib.dumps([{}, {"PerformanceStatistics": dict(data, **{"Device Utilization %": 2})},
                                  {"PerformanceStatistics": data}])
        with patch.dict(os.environ, {}, clear=True), patch.object(ab.sys, "platform", "darwin"):
            with patch.object(ab.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=payload)) as probe:
                self.assertEqual(ab.gpu_hw_stats(), {"device_pct": 83, "renderer_pct": 20,
                                                   "tiler_pct": 29, "in_use_bytes": 8192})
                self.assertEqual(probe.call_args.args[0], ["ioreg", "-a", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"])
            with patch.object(ab.subprocess, "run", side_effect=FileNotFoundError):
                self.assertIsNone(ab.gpu_hw_stats())
            with patch.object(ab.subprocess, "run", side_effect=subprocess.TimeoutExpired("ioreg", .25)):
                self.assertIsNone(ab.gpu_hw_stats())
            with patch.object(ab.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=b"<plist>")):
                self.assertIsNone(ab.gpu_hw_stats())
        with patch.dict(os.environ, {}, clear=True), patch.object(ab.sys, "platform", "linux"):
            self.assertIsNone(ab.gpu_hw_stats())

    def test_burst_uses_hardware_headroom_ahead_of_aged_training(self):
        self.env.update(AGENT_BUILD_STRICT_AFTER="0", AGENT_BUILD_TEST_GPU_HW="device=37")
        self.fill_shared_gpu()
        queued = self.start("--gpu-share", "true")
        until(lambda: self.record(queued, "waiting").get("blocked_on") == "gpu")
        burst = self.hold("render", "--gpu-burst", "--max-wait", "0")
        self.assertEqual(self.record(burst, "running")["limit_min"], 1.5)
        status = self.ctl("--status")
        self.assertIn("gpu 110%/100%", status)
        self.assertIn("priority normal (aged to high)", status)
        self.release("render", burst)

    def test_burst_waits_for_busy_or_unavailable_hardware_at_full_budget(self):
        self.fill_shared_gpu()
        self.env["AGENT_BUILD_TEST_GPU_HW"] = "device=96"
        self.assertIn("gpu hardware busy: 96% device util > 85% burst ceiling",
                      self.ctl("--gpu-burst", "--max-wait", "0", "true", code=69))
        self.env["AGENT_BUILD_GPU_BURST_MAX_DEVICE_PCT"] = "96"
        self.ctl("--gpu-burst", "--max-wait", "0", "true")
        self.env["AGENT_BUILD_TEST_GPU_HW"] = ""
        self.assertIn("gpu hardware telemetry unavailable",
                      self.ctl("--gpu-burst", "--max-wait", "0", "true", code=69))

    def test_burst_with_declared_headroom_skips_hardware_gate(self):
        self.env["AGENT_BUILD_TEST_GPU_HW"] = "device=96"
        self.hold("train", "--gpu-util", "80")
        self.ctl("--gpu-burst", "--max-wait", "0", "true")
        self.ctl("--gpu-burst", "--gpu-util", "25", "--max-wait", "0", "true", code=69)

    def test_burst_enforces_memory_floor_and_reservations(self):
        self.fill_shared_gpu()
        self.env["AGENT_BUILD_MIN_FREE_PCT"] = "101"
        self.assertIn("memory:", self.ctl("--gpu-burst", "--max-wait", "0", "true", code=69))
        self.env["AGENT_BUILD_MIN_FREE_PCT"] = "0"
        self.assertIn("memory:", self.ctl("--gpu-burst", "--mem", "1000000", "--max-wait", "0", "true", code=69))

    def test_burst_passes_aged_waiter_only_while_memory_stalls_it(self):
        self.command = [sys.executable, "-c", """
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
import sys

loader = SourceFileLoader("agent_build", sys.argv[1])
ab = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(ab)
ab.memory = lambda: (int(Path("free-memory").read_text()) * ab.GIB, 100 * ab.GIB)
sys.exit(ab.main(sys.argv[2:]))
""", AB]
        self.env.update(AGENT_BUILD_MIN_FREE_PCT="10", AGENT_BUILD_GPU_SHARE_MIN_FREE_PCT="20",
                        AGENT_BUILD_TEST_GPU_HW="device=62", AGENT_BUILD_STRICT_AFTER="0")
        free_memory = self.d / "free-memory"
        free_memory.write_text("15")
        trainer = self.hold("trainer", "--gpu-share")
        queued = self.start("--gpu-share", sys.executable, "-c", HOLD, "queued-trainer")
        until(lambda: self.record(queued, "waiting").get("blocked_on") == "memory")
        self.ctl("--gpu-burst", "--max-wait", "0", "true")
        self.assertIn("memory:", self.ctl("--gpu-burst", "--mem", "6", "--max-wait", "0", "true", code=69))

        # Freeze the waiter's last observation so a fresh burst sees the old queue record.
        with ab.budget_guard(self.d):
            queued.send_signal(signal.SIGSTOP)
            os.waitpid(queued.pid, os.WUNTRACED)
        try:
            bench = self.start("--zero-contention", "true")
            self.record(bench, "waiting")
            self.assertIn("pid %d, which is ahead" % bench.pid,
                          self.ctl("--gpu-burst", "--max-wait", "0", "true", code=69))
            self.ctl("--cancel", bench.pid, "regression check complete")
            self.assertEqual(bench.wait(timeout=20), 75)

            free_memory.write_text("20")
            self.assertEqual(self.record(queued, "waiting")["blocked_on"], "memory")
            self.assertIn("pid %d, which is ahead" % queued.pid,
                          self.ctl("--gpu-burst", "--max-wait", "0", "true", code=69))
        finally:
            queued.send_signal(signal.SIGCONT)
        self.ready("queued-trainer")
        self.release("queued-trainer", queued)
        self.release("trainer", trainer)

    def test_burst_waits_for_exclusive_gpu(self):
        self.hold("exclusive", "--gpu")
        self.assertIn("gpu slot", self.ctl("--gpu-burst", "--max-wait", "0", "true", code=69))

    def test_bursts_serialize_and_block_exclusive_gpu(self):
        first = self.hold("first", "--gpu-burst")
        second = self.start("--gpu-burst", sys.executable, "-c", HOLD, "second")
        until(lambda: self.record(second, "waiting").get("blocked_on") == "gpu")
        self.assertFalse((self.d / "second.ready").exists())
        self.ctl("--gpu", "--max-wait", "0", "true", code=69)
        self.release("first", first)
        self.ready("second")
        self.release("second", second)

    def test_burst_hold_limit(self):
        self.assertIn("up to 5", self.ctl("--gpu-burst", "--max-minutes", "5.1", "too long", "true", code=2))
        self.assertIn("its limit", self.ctl("--gpu-burst", "--max-minutes", ".003", "short",
                                           "sleep", "10", code=75))

    def test_zero_contention_excludes_every_class_and_records_wall_time(self):
        self.env["AGENT_BUILD_GPU_SETTLE_S"] = "0"
        path = self.d / "timing.json"
        bench = self.hold("bench", "--zero-contention", "--timing-json", str(path))
        job = self.record(bench, "running")
        self.assertEqual(set(job["slots"]), {"0", "light", "sim", "gpu"})
        self.assertEqual(job["gpu_pct"], 100)
        started = time.monotonic()
        for opt in ("--heavy", "--light", "--sim", "--gpu", "--gpu-share", "--gpu-burst", "--zero-contention"):
            with self.subTest(option=opt):
                self.ctl(opt, "--max-wait", "0", "true", code=69)
        elapsed = time.monotonic() - started
        (self.d / "bench.done").touch()
        self.assertEqual(bench.wait(timeout=20), 0)
        self.assertIn("contended=false hw_gpu_before=2% hw_gpu_after=2%", bench.stderr.read())
        timing = json.loads(path.read_text())
        self.assertGreaterEqual(timing["wall_s"], elapsed)
        self.assertLess(timing["wall_s"], time.monotonic() - started + 3)
        self.assertFalse(timing["contended"])
        self.assertEqual(timing["external_gpu_before_pct"], 2)
        self.assertEqual(timing["overlapping_pids"], [])
        for phase in ("before", "after"):
            self.assertEqual(timing[phase]["gpu"]["device_pct"], 2)
            self.assertGreater(timing[phase]["memory"]["total_bytes"], 0)
            self.assertGreaterEqual(timing[phase]["memory"]["available_bytes"], 0)

    def test_waiting_zero_contention_drains_slots_ahead_of_burst(self):
        first = self.hold("first", "--gpu")
        burst = self.start("--gpu-burst", "--priority", "high", "true")
        self.record(burst, "waiting")
        bench = self.start("--zero-contention", "--priority", "low", sys.executable, "-c", HOLD, "bench")
        self.record(bench, "waiting")
        self.ctl("--light", "--priority", "high", "--max-wait", "0", "true", code=69)
        self.release("first", first)
        self.ready("bench")
        self.record(burst, "waiting")
        self.release("bench", bench)
        self.assertEqual(burst.wait(timeout=20), 0)

    def test_zero_contention_reports_pre_start_load_and_unavailable_telemetry(self):
        self.env.update(AGENT_BUILD_TEST_GPU_HW="device=31", AGENT_BUILD_GPU_SETTLE_S=".15")
        started = time.monotonic()
        result = self.ctl("--zero-contention", "--timing-json", "timing.json", "true")
        self.assertGreaterEqual(time.monotonic() - started, .15)
        self.assertIn("contended=true hw_gpu_before=31% hw_gpu_after=31%", result)
        timing = json.loads((self.d / "timing.json").read_text())
        self.assertTrue(timing["contended"])
        self.assertEqual(timing["external_gpu_before_pct"], 31)
        self.env["AGENT_BUILD_TEST_GPU_HW"] = ""
        self.assertIn("hw_gpu_before=unavailable hw_gpu_after=unavailable", self.ctl("--zero-contention", "true"))

    def test_zero_contention_reports_observed_overlap(self):
        bench = self.hold("bench", "--zero-contention", "--timing-json", "timing.json")
        # Simulate a live holder that bypassed slot locking, to exercise the measurement check.
        (self.d / ("job.%d" % os.getpid())).write_text(json.dumps({"pid": os.getpid(), "state": "running"}))
        self.release("bench", bench)
        timing = json.loads((self.d / "timing.json").read_text())
        self.assertTrue(timing["contended"])
        self.assertEqual(timing["overlapping_pids"], [os.getpid()])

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

    def test_background_niceness(self):
        probe = "import os; print(os.getpriority(os.PRIO_PROCESS, 0))"
        cur = os.getpriority(os.PRIO_PROCESS, 0)
        heavy = self.ctl(sys.executable, "-c", probe)
        self.assertGreaterEqual(int(heavy.strip()), max(cur, 5))
        light = self.ctl("--light", sys.executable, "-c", probe)
        self.assertGreaterEqual(int(light.strip()), max(cur, 10))
        env = dict(self.env, AGENT_BUILD_NICE="0")
        un_niced = subprocess.run([str(AB), sys.executable, "-c", probe], env=env, cwd=self.d,
                                  capture_output=True, text=True, timeout=15)
        self.assertEqual(un_niced.returncode, 0, un_niced.stderr)
        self.assertEqual(int(un_niced.stdout.strip()), cur)
        bench = self.ctl("--zero-contention", sys.executable, "-c", probe)
        self.assertEqual(int(bench.splitlines()[0].strip()), cur)

    def test_macos_memory_excludes_dirty_inactive_pages(self):
        # Raw kernel counts: vm_stat would print "Pages free: 100000" (free minus speculative).
        vm = ab._VmStats64(free=104000, active=300000, inactive=400000, speculative=4000,
                           purgeable=1000, external=100000, internal=604000)
        total = 24 * ab.GIB
        page = 16384
        def fake_sysconf(name):
            return total // page if name == "SC_PHYS_PAGES" else page
        with (patch.object(ab.sys, "platform", "darwin"),
              patch.object(ab.os, "sysconf", side_effect=fake_sysconf),
              patch.object(ab, "_vm_stats", return_value=vm)):
            avail, tot = ab.memory()
        self.assertEqual(tot, total)
        # free (100000) + purgeable (1000) + 80% of min(404000, 100000) = 181000 pages (not 505000).
        self.assertEqual(avail, 181000 * page)

    def test_memory_pressure_blocks_all_classes_including_burst(self):
        self.env["AGENT_BUILD_MIN_FREE_PCT"] = "1"
        self.env["AGENT_BUILD_TEST_MEM_PRESSURE"] = "2"
        self.assertIn("memory pressure: warning (level 2 > 1 max)",
                      self.ctl("--max-wait", "0", "true", code=69))
        self.assertIn("memory pressure: warning (level 2 > 1 max)",
                      self.ctl("--gpu-burst", "--max-wait", "0", "true", code=69))
        self.assertIn("pressure warning", self.ctl("--status"))
        self.env["AGENT_BUILD_MAX_MEM_PRESSURE"] = "2"
        self.ctl("--gpu-burst", "--max-wait", "0", "true")
        self.env["AGENT_BUILD_TEST_MEM_PRESSURE"] = "4"
        self.assertIn("memory pressure: critical (level 4 > 2 max)",
                      self.ctl("--gpu-burst", "--max-wait", "0", "true", code=69))

    def test_host_load_gate_blocks_heavy_sim_not_burst_or_light(self):
        self.env["AGENT_BUILD_MAX_LOAD"] = "20"
        self.env["AGENT_BUILD_TEST_LOAD"] = "25.5"
        self.assertIn("host load: 1m load 25.5 exceeds 20.0 limit",
                      self.ctl("--max-wait", "0", "true", code=69))
        self.assertIn("host load: 1m load 25.5 exceeds 20.0 limit",
                      self.ctl("--sim", "--max-wait", "0", "true", code=69))
        self.ctl("--light", "--max-wait", "0", "true")
        self.ctl("--gpu-burst", "--max-wait", "0", "true")
        # An aged heavy waiter blocked on host load must NOT block --light or --gpu-burst via CPU budget.
        self.env["AGENT_BUILD_STRICT_AFTER"] = "0"
        heavy = self.start("--heavy", "true")
        until(lambda: self.record(heavy, "waiting").get("blocked_on") == "load")
        self.ctl("--light", "--max-wait", "0", "true")
        self.ctl("--gpu-burst", "--max-wait", "0", "true")
        self.ctl("--cancel", heavy.pid, "load test done")
        self.assertEqual(heavy.wait(timeout=20), 75)
        self.assertIn("host load 25.5 (1m) (heavy/sim start below 20.0)", self.ctl("--status"))
        self.env["AGENT_BUILD_MAX_LOAD"] = "0"
        self.ctl("--max-wait", "0", "true")

    def test_taskpolicy_launch_prefix_and_missing_command(self):
        with patch.object(ab.sys, "platform", "darwin"), patch.object(ab.os.path, "exists", return_value=True):
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(ab.launch_prefix(False, None),
                                 [ab.TASKPOLICY, "-c", "utility", "-d", "utility", "--"])
                self.assertEqual(ab.launch_prefix(True, None),
                                 [ab.TASKPOLICY, "-c", "utility", "-d", "throttle", "--"])
                self.assertEqual(ab.launch_prefix(False, ab.ZERO_CONTENTION), [])
            with patch.dict(os.environ, {"AGENT_BUILD_QOS": "off"}, clear=True):
                self.assertEqual(ab.launch_prefix(False, None), [])
        self.assertIn("cannot run", self.ctl("no-such-command-xyz-999", code=127))

    def test_thread_pool_defaults_from_cpu_cores(self):
        for var in ("RAYON_NUM_THREADS", "OMP_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
                    "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "GOMAXPROCS",
                    "PYTHON_CPU_COUNT", "UV_THREADPOOL_SIZE", "CARGO_BUILD_JOBS"):
            self.env.pop(var, None)
        probe = ("import json, os; keys = ['AGENT_BUILD_CPU_CORES', 'RAYON_NUM_THREADS', "
                 "'OMP_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS', 'GOMAXPROCS', 'PYTHON_CPU_COUNT', "
                 "'UV_THREADPOOL_SIZE', 'CARGO_BUILD_JOBS']; "
                 "print(json.dumps({k: os.environ.get(k) for k in keys}))")
        out = json.loads(self.ctl("--cpu-cores", "3", sys.executable, "-c", probe))
        self.assertEqual(out["AGENT_BUILD_CPU_CORES"], "3")
        for k in ("RAYON_NUM_THREADS", "OMP_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
                  "GOMAXPROCS", "PYTHON_CPU_COUNT", "CARGO_BUILD_JOBS"):
            self.assertEqual(out[k], "3", k)
        self.assertEqual(out["UV_THREADPOOL_SIZE"], "3")
        # Explicit caller overrides are preserved.
        self.env["OMP_NUM_THREADS"] = "7"
        self.env["CARGO_BUILD_JOBS"] = "2"
        out2 = json.loads(self.ctl("--cpu-cores", "3", sys.executable, "-c", probe))
        self.assertEqual(out2["OMP_NUM_THREADS"], "7")
        self.assertEqual(out2["CARGO_BUILD_JOBS"], "2")

    def test_swap_gate_blocks_general_and_stricter_gpu_share(self):
        self.env["AGENT_BUILD_MIN_FREE_PCT"] = "1"
        self.env["AGENT_BUILD_TEST_FREE_DISK_GB"] = "100"
        self.env["AGENT_BUILD_MAX_SWAP_GB"] = "16"
        self.env["AGENT_BUILD_GPU_SHARE_MAX_SWAP_GB"] = "8"
        self.env["AGENT_BUILD_TEST_SWAP_GB"] = "17.5"
        self.assertIn("swap: 17.5 GiB used exceeds 16.0 GiB limit",
                      self.ctl("--max-wait", "0", "true", code=69))
        # At 9.5 GiB swap, first --gpu-share job starts, but stacking a second --gpu-share job is blocked.
        self.env["AGENT_BUILD_TEST_SWAP_GB"] = "9.5"
        holder = self.start("--gpu-share", "sleep", "30")
        until(lambda: self.record(holder, "running") is not None)
        self.assertIn("swap: 9.5 GiB used exceeds 8.0 GiB limit",
                      self.ctl("--gpu-share", "--max-wait", "0", "true", code=69))
        self.ctl("--cancel", holder.pid, "swap test done")
        self.assertEqual(holder.wait(timeout=20), 75)
        self.assertIn("swap 9.5 GiB used", self.ctl("--status"))

    def test_status_names_large_work_outside_agent_build(self):
        # Fix-guard (2026-12-16): every slot read "free" while a 15 GiB trainer run straight from an
        # agent starved the queue, and nothing in --status pointed at it.
        table = {1: (0, 1, "/sbin/launchd"), 50: (1, 50, "agy -r session"), 51: (50, 50, "uv run python -m train.run"),
                 52: (51, 50, "/repo/.venv/bin/python3 -m train.run --api-key SECRET"),
                 60: (1, 60, "python3 agent-build --gpu x"), 61: (60, 61, "/bin/render"), 62: (1, 61, "/bin/orphan"),
                 70: (1, 70, "/usr/bin/small")}
        usage = lambda t: {51: (0, ab.GIB // 10), 52: (t, 15 * ab.GIB), 61: (t, 9 * ab.GIB), 62: (t, 9 * ab.GIB),
                           70: (0, ab.GIB)}
        rows = ab.outside_work(table, {60}, (usage(0), {52: 1.0}), (usage(2), {52: 2.0}), 2.0)
        # The job's own tree and its orphan (same process group) are not "outside"; secrets are not shown.
        self.assertEqual(rows, [(52, 15.0, 100.0, 50.0, "python3 -m train.run", "agy pid 50")])

    @unittest.skipUnless(sys.platform == "darwin", "macOS process accounting")
    def test_process_usage_counts_memory_and_cpu(self):
        child = subprocess.Popen([sys.executable, "-c",
                                  "import time; b = bytearray(b'x') * (300 << 20); t = time.process_time()\n"
                                  "while time.process_time() - t < 0.5: pass\n"
                                  "print('ready', flush=True); time.sleep(30)"], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "ready")
            cpu, footprint = ab.process_usage()[child.pid]
            self.assertGreater(footprint, 300 << 20)
            self.assertTrue(0.5 <= cpu < 10, cpu)  # the timebase: ticks read as ns would give ~0.01
        finally:
            child.kill()
            child.wait()
            child.stdout.close()

    def test_swap_gate_ignores_idle_swap(self):
        # Fix-guard (2026-12-15): idle swap over the ceiling (pressure normal, not growing) held
        # the whole queue for ~3 h. Over the ceiling, only ACTIVE swap blocks.
        self.env["AGENT_BUILD_MIN_FREE_PCT"] = "1"
        self.env["AGENT_BUILD_TEST_FREE_DISK_GB"] = "100"
        self.env["AGENT_BUILD_MAX_SWAP_GB"] = "6"
        self.env["AGENT_BUILD_TEST_MEM_PRESSURE"] = "1"
        self.env["AGENT_BUILD_TEST_SWAP_GB"] = "8.1"
        self.env["AGENT_BUILD_TEST_SWAPOUT_MIB_S"] = "0.5"
        self.ctl("--max-wait", "0", "true")  # idle: admitted
        self.env["AGENT_BUILD_TEST_SWAPOUT_MIB_S"] = "40"
        self.assertIn("swap: 8.1 GiB used exceeds 6.0 GiB limit and is active",
                      self.ctl("--max-wait", "0", "true", code=69))  # growing: blocked
        self.env["AGENT_BUILD_TEST_SWAPOUT_MIB_S"] = "0.5"
        self.env["AGENT_BUILD_TEST_MEM_PRESSURE"] = "2"
        self.ctl("--max-wait", "0", "true", code=69)  # pressure warning: blocked
        self.env["AGENT_BUILD_TEST_MEM_PRESSURE"] = "1"
        self.env["AGENT_BUILD_TEST_SWAP_GB"] = "12.5"
        self.ctl("--max-wait", "0", "true", code=69)  # past the 2x hard ceiling: blocked even idle

    def test_disk_gate_blocks_heavy_allows_light_until_emergency(self):
        self.env["AGENT_BUILD_MIN_FREE_PCT"] = "1"
        self.env["AGENT_BUILD_TEST_SWAP_GB"] = "0"
        self.env["AGENT_BUILD_MIN_FREE_DISK_GB"] = "20"
        self.env["AGENT_BUILD_TEST_FREE_DISK_GB"] = "12.0"
        self.assertIn("disk: 12.0 GiB free is below 20.0 GiB floor",
                      self.ctl("--heavy", "--max-wait", "0", "true", code=69))
        # Light jobs stay allowed above the 5 GiB emergency floor so cleanup tools can run.
        self.ctl("--light", "--max-wait", "0", "true")
        self.env["AGENT_BUILD_TEST_FREE_DISK_GB"] = "3.0"
        self.assertIn("disk: 3.0 GiB free is below 5.0 GiB floor",
                      self.ctl("--light", "--max-wait", "0", "true", code=69))
        self.assertIn("disk 3.0 GiB free", self.ctl("--status"))

    def test_gpu_share_default_mem_when_omitted(self):
        # 24 GiB total, 7 GiB available (29%): above 20% share floor, but omitting --mem
        # adds the 4 GiB conservative default (leaving 3 GiB = 12.5% < 20% -> blocked).
        # Explicit --mem 0 overrides the default and admits cleanly.
        mem = (7 * ab.GIB, 24 * ab.GIB)
        running_gpu = [{"pid": 1, "slots": [ab.GPU], "state": "running"}]
        job_omitted = {"slots": [ab.GPU], "mem_gb": None, "memory_floors": (10.0, 20.0)}
        job_explicit_zero = {"slots": [ab.GPU], "mem_gb": 0.0, "memory_floors": (10.0, 20.0)}
        with patch.dict(os.environ, {"AGENT_BUILD_MIN_FREE_PCT": "10", "AGENT_BUILD_GPU_SHARE_DEFAULT_MEM_GB": "4"}, clear=False):
            self.assertEqual(ab.memory_block(job_omitted, mem, 0, running_gpu, pressure=1, swap_gb=0.0, disk_gb=100.0)[0], "memory")
            self.assertIsNone(ab.memory_block(job_explicit_zero, mem, 0, running_gpu, pressure=1, swap_gb=0.0, disk_gb=100.0))

    def test_events_ledger_records_admit_and_finish(self):
        self.env["AGENT_BUILD_MIN_FREE_PCT"] = "0"
        self.ctl("--light", "true")
        ev_path = os.path.join(self.env["AGENT_BUILD_DIR"], "events.jsonl")
        self.assertTrue(os.path.exists(ev_path))
        with open(ev_path) as f:
            events = [json.loads(line) for line in f]
        kinds = [e["event"] for e in events]
        self.assertIn("admit", kinds)
        self.assertIn("finish", kinds)
        admit = next(e for e in events if e["event"] == "admit")
        self.assertEqual(admit["slots"], ["light"])
        self.assertIn("true", admit["cmd"])


if __name__ == "__main__":
    unittest.main()
