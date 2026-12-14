"""Real wrapper delivery, queue admission and retry controls using only sleep and true."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

ab = str(Path(__file__).with_name("agent-build").resolve())
with tempfile.TemporaryDirectory() as root:
    env = {k:v for k,v in os.environ.items() if not k.startswith("AGENT_BUILD")}
    env.update(AGENT_BUILD_DIR=root, AGENT_BUILD_TEST_LOAD="0", AGENT_BUILD_TEST_MEM_PRESSURE="1",
               AGENT_BUILD_MIN_FREE_PCT="0", AGENT_BUILD_TEST_SWAP_GB="0", AGENT_BUILD_TEST_FREE_DISK_GB="100")
    def call(*args, denied=False):
        r = subprocess.run([ab,*args], env=env, capture_output=True, text=True, timeout=5)
        assert (r.returncode != 0) == denied, r
        return r.stderr if denied else r.stdout

    def wait(read):
        for _ in range(100):
            if read():
                return
            time.sleep(.03)
        raise AssertionError("state transition timed out")

    call("policy","set","shared")
    for opts in (["--training"], ["--gpu"], ["--cpu","60"], ["--max-minutes","11","too long"], ["--zero-contention"]):
        call(*opts,"true",denied=True)
    assert "training is paused" in call("true","pretraining.compare_b200",denied=True)
    call("true","pretraining.eval")
    jobs = []
    try:
        for state in ("running","waiting"):
            proc = subprocess.Popen([ab,"--reason",state,"sleep","15" if not jobs else "14"],env=env,stderr=subprocess.PIPE,text=True)
            jobs.append(proc)
            pid = str(proc.pid)
            path = Path(root,"job."+pid)
            wait(lambda: path.exists() and json.loads(path.read_text())["state"] == state)
            call("message",pid,"hello "+state)
            wait(lambda: any(e["event"]=="delivered" and e["pid"]==proc.pid for e in map(json.loads,Path(root,"events.jsonl").read_text().splitlines())))
        call("policy","set","--max-cpu","25")
        assert jobs[1].wait(timeout=3)==2
        assert "hello waiting" in jobs[1].stderr.read()
        result = call("cancel","--block",str(jobs[0].pid),"pause for review")
        assert jobs[0].wait(timeout=3)==75
        err = jobs[0].stderr.read()
        assert "hello running" in err and "pause for review" in err
        assert "pause for review" in call("sleep","15",denied=True)
        call("unblock",result.split("unblock ")[1].split()[0])
        print("policy and live delivery passed")
    finally:
        for proc in jobs:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=4)
