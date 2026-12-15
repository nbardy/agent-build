#!/bin/bash
# Smoke test in a private state directory. Each check names the bug it catches.
set -u
here="$(cd "$(dirname "$0")" && pwd)"
ab="$here/agent-build"
T="$(mktemp -d "${TMPDIR:-/tmp}/agent-build-test.XXXXXX")"
export AGENT_BUILD_DIR="$T" AGENT_BUILD_MIN_FREE_PCT=0 AGENT_BUILD_GPU_SHARE_MIN_FREE_PCT=0
export AGENT_BUILD_TEST_MEM_PRESSURE=1 AGENT_BUILD_TEST_LOAD=0 AGENT_BUILD_TEST_SWAP_GB=0  # never the host's real swap
unset AGENT_BUILD_HELD AGENT_BUILD_ENV AGENT_BUILD_GPU_PIDFILE AGENT_BUILD_GPU_ENV AGENT_BUILD_LIMITS AGENT_BUILD_MAX_WAIT
unset AGENT_BUILD_STRICT_AFTER AGENT_BUILD_PASS_MAX AGENT_BUILD_MAX_MEM_PRESSURE AGENT_BUILD_MAX_LOAD
unset AGENT_BUILD_QOS AGENT_BUILD_NICE
fail=0
check() { if [[ "$2" == "$3" ]]; then echo "ok   $1"; else echo "FAIL $1: got '$2', want '$3'"; fail=1; fi; }
has() { if [[ "$2" == *"$3"* ]]; then echo "ok   $1"; else echo "FAIL $1: '$2' lacks '$3'"; fail=1; fi; }

# Wait for the published state, so a slow process start cannot reorder the fixture.
job_is() {
    python3 - "$T/job.$1" "$2" "$3" <<'PY' || exit 1
import json, sys, time
end = time.monotonic() + 20
while time.monotonic() < end:
    try:
        with open(sys.argv[1]) as f:
            if json.load(f).get(sys.argv[2]) == sys.argv[3]:
                break
    except FileNotFoundError:
        pass
    time.sleep(.03)
else:
    sys.exit("timed out waiting for %s %s=%s" % tuple(sys.argv[1:]))
PY
}
hold() { "$ab" "$@" sleep 60 & holder=$!; job_is "$holder" state running; }
release() { kill -TERM "$holder"; wait; }

# Catches: the wrapper swallowing or rewriting the command's exit status.
"$ab" sh -c 'exit 3'; check "exit status passes through" "$?" 3
"$ab" no-such-command-xyz 2>/dev/null; check "missing command is 127" "$?" 127

# Catches: two heavy jobs running at once (no mutual exclusion).
"$ab" sh -c 'echo start-a; sleep 3; echo end-a' >"$T/log" 2>&1 &
sleep 0.7
"$ab" sh -c 'echo start-b' >>"$T/log" 2>"$T/wait.err"
wait
check "second job starts after the first ends" "$(grep -E '^(start|end)-' "$T/log" | tr '\n' ' ')" "start-a end-a start-b "
has "a waiter is told who holds the slot" "$(cat "$T/wait.err")" "waiting for the heavy slot, held by pid"

# Catches: one class waiting behind another (light, gpu and sim are independent of heavy).
hold
"$ab" --light --max-wait 0 true && "$ab" --gpu --max-wait 0 true && "$ab" --sim --max-wait 0 true
check "light, gpu and sim do not wait for heavy" "$?" 0

# Catches: status hiding the queue. One holder (sleeping, so idle) and one waiter.
"$ab" true 2>/dev/null &
job_is "$!" blocked_on 0
st="$("$ab" --status)"
has "status shows the holder and its limit" "$st" "heavy  held"
has "status shows the class limit" "$st" "limit 30m"
has "status says the holder is idle" "$st" "idle now"
has "status lists the queue" "$st" "queue 1: pid"
release

# Catches: a cancelled job dying silently, and its children surviving it.
"$ab" sh -c 'sleep 60 & echo $! >"$AGENT_BUILD_DIR/grandchild"; wait' 2>"$T/cancel.err" &
job=$!
sleep 0.7
"$ab" --cancel "render loop does not compile; run it with --gpu" >/dev/null
wait "$job"; check "cancelled job exits 75" "$?" 75
has "the job's owner reads the reason" "$(cat "$T/cancel.err")" "render loop does not compile"
sleep 0.3
kill -0 "$(cat "$T/grandchild")" 2>/dev/null; check "the job's children are stopped too" "$?" 1
check "slot is free after a cancel" "$("$ab" --status | head -1 | tr -s ' ')" "heavy free"

# Catches: a build script that calls the wrapper again deadlocking on its own parent's slot.
out="$("$ab" "$ab" --max-wait 0 echo nested)"; check "nested call runs at once" "$out $?" "nested 0"

# Catches: a waiting job that cannot be cancelled.
"$ab" sleep 4 &
sleep 0.5
"$ab" true 2>"$T/w.err" &
waiter=$!
sleep 0.7
"$ab" --cancel "$waiter" "not needed any more" >/dev/null
wait "$waiter"; check "cancelled waiter exits 75" "$?" 75
has "the waiter's owner reads the reason" "$(cat "$T/w.err")" "not needed any more"
wait

# Catches: a job blocking forever in the queue (the caller never gets control back).
"$ab" sleep 4 &
sleep 0.5
"$ab" --max-wait 0.02 echo should-not-run >"$T/mw.out" 2>"$T/mw.err"; code=$?
check "a bounded wait exits 69" "$code" 69
check "nothing ran after giving up" "$(cat "$T/mw.out")" ""
has "the caller is told who held the slot" "$(cat "$T/mw.err")" "gave up after"
wait

# Catches: a job holding a slot without limit, with and without a declared longer limit.
AGENT_BUILD_LIMITS=heavy=0.02 "$ab" sleep 30 2>"$T/lim.err"; check "a job past its class limit is stopped with 75" "$?" 75
has "its owner is told about the limit" "$(cat "$T/lim.err")" "its limit"
AGENT_BUILD_LIMITS=heavy=0.02 "$ab" --max-minutes 1 "full release build" sleep 2; check "a declared longer limit lets it finish" "$?" 0

# The waiter needs heavy+gpu and is blocked on heavy. Keep that state fixed and ask once
# (--max-wait 0): exit 0 means admitted on the first try, 69 means refused.
hold --max-minutes 4 "holder with a known limit"
"$ab" --gpu --heavy true 2>/dev/null &
job_is "$!" blocked_on 0
has "a job waiting for heavy+gpu holds neither" "$("$ab" --status)" "gpu    free"
"$ab" --gpu --max-wait 0 true
check "a later gpu job runs while an earlier heavy+gpu job waits on heavy" "$?" 0
AGENT_BUILD_STRICT_AFTER=0 "$ab" --gpu --max-wait 0 true 2>/dev/null
check "once the earlier job reserves its slots, it goes first" "$?" 69
AGENT_BUILD_STRICT_AFTER=0 "$ab" --gpu --max-wait 0 --max-minutes 1 "short render" true 2>"$T/pass.err"
check "a short gpu job runs ahead of a waiter that is blocked on heavy" "$?" 0
has "and says whom it ran ahead of" "$(cat "$T/pass.err")" "running ahead of pid"
AGENT_BUILD_STRICT_AFTER=0 "$ab" --gpu --max-wait 0 --max-minutes 4 "long render" true 2>/dev/null
check "but not when it could outlast the holder's limit" "$?" 69
AGENT_BUILD_PASS_MAX=0 AGENT_BUILD_STRICT_AFTER=0 "$ab" --gpu --max-wait 0 --max-minutes 1 "short render" true 2>/dev/null
check "and not when AGENT_BUILD_PASS_MAX is 0" "$?" 69
release

# Catches: a later job overtaking an earlier one for the same slot.
hold
for label in first second third; do
    "$ab" sh -c 'echo "$1"' sh "$label" >>"$T/fifo" 2>/dev/null &
    job_is "$!" state waiting
done
release
check "waiters run first in, first out" "$(tr '\n' ' ' <"$T/fifo")" "first second third "

# Catches: starting a job when memory is short.
AGENT_BUILD_MIN_FREE_PCT=100 "$ab" --max-wait 0.02 true 2>"$T/mem.err"; check "below the memory floor nothing starts" "$?" 69
has "and the caller is told it was memory" "$(cat "$T/mem.err")" "memory"

# Catches: the gpu class ignoring a PID-file GPU lock that other tools use.
export AGENT_BUILD_GPU_PIDFILE="$T/gpu.pid" AGENT_BUILD_GPU_ENV=TEST_GPU_HOLDER
"$ab" --gpu sh -c 'echo "$(cat "$AGENT_BUILD_GPU_PIDFILE") $TEST_GPU_HOLDER $PPID"' >"$T/pid.out"
read -r in_file in_env parent <"$T/pid.out"
check "the PID file names the wrapper while the job runs" "$in_file $in_env" "$parent $parent"
check "and is removed afterwards" "$([[ -e "$T/gpu.pid" ]] && echo present || echo gone)" "gone"
sh -c 'echo $$ >"$0"; exec sleep 3' "$T/gpu.pid" &
sleep 0.4
"$ab" --gpu --max-wait 0.02 true 2>/dev/null; check "a live foreign PID in the file holds the gpu slot" "$?" 69
wait
"$ab" --gpu true; check "a dead PID in the file does not" "$?" 0

# Catches: shared GPU jobs blocking each other or failing to exclude/wait for exclusive GPU jobs.
unset AGENT_BUILD_GPU_PIDFILE AGENT_BUILD_GPU_ENV
hold --gpu-share
"$ab" --gpu-share --max-wait 0 true; check "two --gpu-share (50%+50%) jobs run concurrently" "$?" 0
"$ab" --gpu --max-wait 0.02 true 2>/dev/null; check "exclusive --gpu waits while --gpu-share is running" "$?" 69
"$ab" --gpu-util 60 --max-wait 0.02 true 2>/dev/null; check "50%+60% gpu exceeds 100% max util" "$?" 69
st="$("$ab" --status)"
has "status shows shared gpu and cpu budget" "$st" "budget cpu"
has "status shows gpu share percentage" "$st" "50% gpu"
release

hold --gpu
"$ab" --gpu-share --max-wait 0.02 true 2>/dev/null; check "--gpu-share waits while exclusive --gpu is running" "$?" 69
release

# Catches: honest cooperative --cpu budget failing to gate over-committed CPU or blocking within-budget jobs.
hold --sim --cpu 60
"$ab" --light --cpu 40 --max-wait 0 true; check "60%+40% cpu runs concurrently within 100% budget" "$?" 0
"$ab" --heavy --cpu 50 --max-wait 0.02 true 2>"$T/cpu.err"; check "60%+50% cpu waits when over 100% budget" "$?" 69
has "cpu waiter is told it was cpu budget" "$(cat "$T/cpu.err")" "cpu budget"
out="$("$ab" --light --cpu 35 sh -c 'echo "$AGENT_BUILD_CPU_PCT:$AGENT_BUILD_GPU_PCT"')"
check "child env receives honest declared cpu/gpu pct" "$out" "35:0"
release

# Catches: an ordering rule under which some job can wait for ever or the queue can stop, in any
# small queue (check_queue.py visits every state), and a checker that would not notice one.
python3 "$here/check_queue.py" >"$T/model.out" 2>&1; check "no small queue gets stuck, starves a job or lengthens a worst wait" "$?" 0
python3 "$here/check_queue.py" --self-test >"$T/mutants.out" 2>&1; check "the checker catches the broken ordering rules" "$?" 0
python3 "$here/check_queue.py" --fuzz 500 --seed 1 >"$T/fuzz.out" 2>&1; check "randomized state-machine fuzzing finds zero safety or liveness violations" "$?" 0
python3 "$here/test_controls.py"; check "priority, live reordering and cooperative preemption" "$?" 0

[[ $fail == 0 ]] && echo "all checks passed" || echo "SOME CHECKS FAILED"
exit $fail
