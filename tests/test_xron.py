#!/usr/bin/env python3
"""Tests for bin/xron: deterministic one-time scheduling of arbitrary commands.

Covers: one-time execution, missed-deadline catch-up, retry + dead-letter,
concurrent jobs, concurrency bound, idempotent add, cancel, reschedule,
prune, argv fidelity (quotes/spaces/$), per-job cwd, stale reclaim and its
dead-letter cap. Workers are stubs recording their argv; state lives in a
temp XRON_ROOT so the real queue is never touched.
"""
import json
import os
import subprocess
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
XRON = os.path.join(ROOT, "bin", "xron")

STUB_SH = """#!/usr/bin/env sh
for a in "$@"; do printf '%s\\n' "$a" >> "$XRON_TEST_LOG"; done
printf '%s\\n' '--EOL--' >> "$XRON_TEST_LOG"
case "$1" in
    fail) exit "${XRON_TEST_FAIL_RC:-1}" ;;
    slow) sleep "${XRON_TEST_SLEEP:-2}" ;;
esac
exit 0
"""


class XronTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="xron-test-")
        self.root = os.path.join(self.tmp, "w")  # fake workspace = XRON_ROOT
        os.makedirs(self.root)
        self.stub = os.path.join(self.tmp, "stub-worker")
        with open(self.stub, "w") as fh:
            fh.write(STUB_SH)
        os.chmod(self.stub, 0o755)
        self.log = os.path.join(self.tmp, "worker-calls.log")
        self.env = dict(
            os.environ,
            XRON_ROOT=self.root,
            XRON_BIN=XRON,
            XRON_MAX_CONCURRENT="3",
            XRON_BACKOFF_BASE="60",
            XRON_TICK_LOCK_SECS="0",
            XRON_JOB_TIMEOUT="3",
            XRON_NO_SYSTEMD_RUN="1",
            XRON_TEST_LOG=self.log,
        )
        self.jobs = os.path.join(self.root, "state", "xron")

    def tearDown(self):
        subprocess.run(["rm", "-rf", self.tmp], check=False)

    # -- helpers ---------------------------------------------------------
    def x(self, *args, **kw):
        return subprocess.run([XRON, *args], env=self.env,
                              capture_output=True, text=True, **kw)

    def state(self, name):
        d = os.path.join(self.jobs, name)
        return [f[:-5] for f in os.listdir(d) if f.endswith(".json")] if os.path.isdir(d) else []

    def job(self, state, jid):
        with open(os.path.join(self.jobs, state, jid + ".json")) as fh:
            return json.load(fh)

    def add(self, *args, cmd=None):
        r = self.x("add", *args, "--", *(cmd or (self.stub,)))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def calls(self):
        with open(self.log) as fh:
            return [c.split("\n")[:-1]
                    for c in fh.read().split("--EOL--\n")[:-1]]

    def wait_states(self, want, jid=None, timeout=15):
        """Poll until every running/ or queue/ job settles into `want`.

        A worker eaten by the environment's process reaper is reclaimed
        and re-dispatched by the stale-reclaim path on a later tick.
        """
        deadline = time.time() + timeout
        reticked = False
        while time.time() < deadline:
            busy = self.state("running") + [j for j in self.state("queue")
                                            if jid is None or j == jid]
            if all(j in want for j in busy):
                return True
            if not reticked and self.state("running") and time.time() > deadline - timeout / 3:
                self.x("tick")  # stale reclaim + redispatch
                reticked = True
            time.sleep(0.2)
        return False

    # -- 1. one-time execution at an exact timestamp ---------------------
    def test_one_time_execution(self):
        self.add("--epoch", str(int(time.time()) + 3600),
                 "--cwd", self.root, "--tag", "op=demo")
        jid = self.state("queue")[0]
        self.assertEqual(self.state("running"), [])
        r = self.x("tick")  # not due yet -> stays queued
        self.assertIn(jid, self.state("queue"))
        # fire exactly: run the claimed job (tick does claim+dispatch run-job)
        subprocess.run(["mv", os.path.join(self.jobs, "queue", jid + ".json"),
                        os.path.join(self.jobs, "running", jid + ".json")], check=True)
        r = self.x("run-job", jid)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(jid, self.state("done"))
        self.assertGreater(self.job("done", jid)["doneAt"], 0)
        self.assertEqual(self.calls(), [[]])

    # -- 2. missed deadline: due-in-past job fires on next tick ----------
    def test_missed_deadline_catchup(self):
        self.add("--epoch", str(int(time.time()) - 500))
        jid = self.state("queue")[0]
        r = self.x("tick")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.wait_states(["done"], jid),
                        f"job {jid} did not execute: {r.stdout} {r.stderr}")
        self.assertNotIn(jid, self.state("queue"))

    # -- 3. retries with backoff, then dead-letter -----------------------
    def test_retry_then_dead_letter(self):
        self.add("--delay", "0", "--max-attempts", "2", cmd=(self.stub, "fail"))
        jid = self.state("queue")[0]
        os.rename(os.path.join(self.jobs, "queue", jid + ".json"),
                  os.path.join(self.jobs, "running", jid + ".json"))
        r = self.x("run-job", jid)  # stub exits 1 -> retry
        self.assertEqual(r.returncode, 1)
        self.assertIn(jid, self.state("queue"))
        j = self.job("queue", jid)
        self.assertEqual(j["attempts"], 1)
        self.assertGreater(j["runAt"], int(time.time()) - 5)  # backoff applied
        # fast-forward the backoff deterministically
        r = self.x("reschedule", jid, "--epoch", str(int(time.time()) - 1))
        self.assertEqual(r.returncode, 0, r.stderr)
        os.rename(os.path.join(self.jobs, "queue", jid + ".json"),
                  os.path.join(self.jobs, "running", jid + ".json"))
        r = self.x("run-job", jid)  # final attempt fails -> dead letter
        self.assertEqual(r.returncode, 1)
        self.assertIn(jid, self.state("failed"))
        self.assertEqual(self.job("failed", jid)["attempts"], 2)
        self.assertTrue(self.job("failed", jid)["lastError"])

    # -- 4. concurrent jobs ----------------------------------------------
    def test_concurrent_jobs(self):
        for name in ("a", "b", "c"):
            self.add("--epoch", "1", cmd=(self.stub, name))
        r = self.x("tick")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.wait_states(["done"]),
                        f"not all jobs finished: {self.state('running')}")
        ran = sorted(c[0] for c in self.calls())
        self.assertEqual(ran, ["a", "b", "c"])

    # -- 5. concurrency bound: one worker slot per tick, rest deferred ----
    def test_concurrency_bound(self):
        self.env["XRON_MAX_CONCURRENT"] = "1"
        for i in range(2):
            self.add("--epoch", "1", "--id", f"b{i}")
        r = self.x("tick")
        self.assertEqual(len(self.state("running")) + len(self.state("done")), 1)
        self.assertEqual(len(self.state("queue")), 1)
        self.assertTrue(self.wait_states(["done"], "b0"))
        self.assertIn("b0", self.state("done"))
        # second slot fires on a later tick (no starvation)
        self.x("tick")
        self.assertTrue(self.wait_states(["done"], "b1"))
        self.assertIn("b1", self.state("done"))

    # -- 6. idempotent add: idem key dedups ------------------------------
    def test_idempotent_add(self):
        self.add("--delay", "600", "--idem", "dissolution follow-up")
        r = self.x("add", "--delay", "0", "--idem", "dissolution follow-up",
                   "--", self.stub)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("rescheduled", r.stdout)
        self.assertEqual(len(self.state("queue")), 1)
        self.assertLessEqual(self.job("queue", self.state("queue")[0])["runAt"],
                             int(time.time()))
        # executed idem -> duplicate add is a no-op
        jid = self.state("queue")[0]
        os.rename(os.path.join(self.jobs, "queue", jid + ".json"),
                  os.path.join(self.jobs, "running", jid + ".json"))
        self.x("run-job", jid)
        r = self.x("add", "--delay", "0", "--idem", "dissolution follow-up",
                   "--", self.stub)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("duplicate", r.stdout)
        self.assertEqual(len(self.state("queue")), 0)

    # -- 7. cancel: queued immediately, running at finalize ---------------
    def test_cancel_queued_and_running(self):
        self.add("--delay", "600", "--id", "c1")
        self.assertEqual(self.x("cancel", "c1").returncode, 0)
        self.assertIn("c1", self.state("cancelled"))
        # running job: cancel request honored by finalize even on success
        self.add("--delay", "600", "--id", "c2")
        os.rename(os.path.join(self.jobs, "queue", "c2.json"),
                  os.path.join(self.jobs, "running", "c2.json"))
        with open(os.path.join(self.jobs, "running", "c2.json")) as fh:
            j = json.load(fh)
        j["cancelRequested"] = "1"
        with open(os.path.join(self.jobs, "running", "c2.json"), "w") as fh:
            json.dump(j, fh)
        r = self.x("run-job", "c2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("c2", self.state("cancelled"))
        self.assertNotIn("c2", self.state("done"))

    # -- 8. reschedule a queued job ---------------------------------------
    def test_reschedule(self):
        self.add("--delay", "600", "--id", "r1")
        future = int(time.time()) + 9999
        self.assertEqual(self.x("reschedule", "r1", "--epoch", str(future)).returncode, 0)
        self.assertEqual(self.job("queue", "r1")["runAt"], future)
        r = self.x("tick")
        self.assertIn("r1", self.state("queue"))  # not due, untouched

    # -- 9. duplicate id, bad times, missing command rejected -------------
    def test_validation(self):
        self.add("--delay", "60", "--id", "dup")
        r = self.x("add", "--delay", "60", "--id", "dup", "--", self.stub)
        self.assertEqual(r.returncode, 67)
        r = self.x("add", "--delay", "60")  # no command
        self.assertEqual(r.returncode, 64)
        r = self.x("add", "--", self.stub)  # no time
        self.assertEqual(r.returncode, 64)
        r = self.x("add", "--at", "not-a-date", "--", self.stub)
        self.assertEqual(r.returncode, 64)
        r = self.x("add", "--delay", "60", "--cwd", "/no/such/dir", "--", self.stub)
        self.assertEqual(r.returncode, 64)
        r = self.x("add", "--bogus", "--", self.stub)
        self.assertEqual(r.returncode, 64)

    # -- 10. stale running job reclaimed by tick ---------------------------
    def test_stale_reclaim(self):
        self.env["XRON_JOB_TIMEOUT"] = "1"
        self.add("--delay", "0", "--id", "s1")
        os.rename(os.path.join(self.jobs, "queue", "s1.json"),
                  os.path.join(self.jobs, "running", "s1.json"))
        os.utime(os.path.join(self.jobs, "running", "s1.json"),
                 (time.time() - 10, time.time() - 10))
        r = self.x("tick")
        self.assertIn("requeued stale", r.stdout)
        # the same tick re-claims and re-dispatches the reclaimed job; with
        # the instant stub it settles in done/ (or running/ if the worker is
        # still mid-flight) — never lost, and the attempt was counted.
        locs = [s for s in ("done", "running", "queue") if "s1" in self.state(s)]
        self.assertTrue(locs, "s1 vanished after stale reclaim")
        self.assertEqual(self.job(locs[0], "s1")["attempts"], 1)

    def test_stale_reclaim_dead_letter(self):
        # a job that keeps going stale is dead-lettered, never requeued forever
        self.env["XRON_JOB_TIMEOUT"] = "1"
        self.add("--delay", "0", "--id", "z1", "--max-attempts", "3")
        j = os.path.join(self.jobs, "running", "z1.json")
        os.rename(os.path.join(self.jobs, "queue", "z1.json"), j)
        base = self.job("running", "z1")
        base["attempts"] = 2
        with open(j, "w") as fh:
            json.dump(base, fh)
        os.utime(j, (time.time() - 10, time.time() - 10))
        r = self.x("tick")
        self.assertIn("z1", self.state("failed"))
        self.assertIn("stale", self.job("failed", "z1")["lastError"])
        self.assertIn("FAILED z1", r.stdout)
        self.assertEqual(self.state("running"), [])

    # -- 11. argv fidelity: quoting survives the JSON round-trip ----------
    def test_exec_fidelity(self):
        args = ["hello world", "it's", 'say "hi"', "$HOME `id` $(reboot)", ""]
        self.add("--delay", "0", cmd=(self.stub, *args))
        self.x("tick")
        self.assertTrue(self.wait_states(["done"]))
        self.assertEqual(self.calls(), [args])

    def test_newline_in_args_rejected(self):
        r = self.x("add", "--delay", "0", "--", self.stub, "line1\nline2")
        self.assertEqual(r.returncode, 64)
        self.assertIn("newlines", r.stderr)

    # -- 12. per-job cwd honored -------------------------------------------
    def test_cwd_honored(self):
        marker = os.path.join(self.tmp, "cwd.txt")
        self.add("--delay", "0", "--cwd", self.root,
                 cmd=("sh", "-c", f"pwd > {marker}"))
        self.x("tick")
        self.assertTrue(self.wait_states(["done"]))
        with open(marker) as fh:
            self.assertEqual(fh.read().strip(), os.path.realpath(self.root))

    # -- 13. tag recorded and listed ---------------------------------------
    def test_tag_recorded_and_listed(self):
        self.add("--delay", "600", "--tag", "op=meridian", "--id", "t1")
        j = self.job("queue", "t1")
        self.assertEqual(j["tag"], "op=meridian")
        r = self.x("list")
        self.assertIn("op=meridian", r.stdout)
        r = self.x("show", "t1")
        self.assertEqual(json.loads(r.stdout)["id"], "t1")

    # -- 14. prune drops old done/cancelled only ---------------------------
    def test_prune(self):
        self.add("--delay", "600", "--id", "old")
        self.x("cancel", "old")
        jid = self.state("cancelled")[0]
        old = os.path.join(self.jobs, "cancelled", jid + ".json")
        past = time.time() - 20 * 86400
        os.utime(old, (past, past))
        r = self.x("prune", "--days", "14")
        self.assertIn("pruned", r.stdout)
        self.assertEqual(self.state("cancelled"), [])
        # fresh done jobs survive
        self.add("--delay", "600", "--id", "keep")
        self.x("cancel", "keep")
        r = self.x("prune", "--days", "14")
        self.assertIn("keep", self.state("cancelled"))

    # -- 15. usage/unknown command exits 64 ---------------------------------
    def test_usage_exit_64(self):
        self.assertEqual(self.x("help").returncode, 64)
        self.assertEqual(self.x("frobnicate").returncode, 64)
        r = self.x("list", "all")
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
