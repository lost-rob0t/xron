#!/usr/bin/env python3
"""Tests for xron harness runners (runners/<name>).

Each runner must: resolve its harness binary (override env var or PATH),
translate --model into the harness's flag (or forward it verbatim when
the harness's --model means something else), pass the prompt through,
propagate the harness exit status, and fail closed with exit 69 when the
binary is missing so xron retry/dead-letter applies.
"""
import os
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RUNNERS = os.path.join(ROOT, "runners")

STUB_SH = """#!/usr/bin/env sh
for a in "$@"; do printf '%s\\n' "$a" >> "$XR_RUNNER_LOG"; done
printf '%s\\n' '--EOL--' >> "$XR_RUNNER_LOG"
exit "${XR_RUNNER_RC:-0}"
"""

# runner file -> (override env var, expected harness argv prefix for a
# plain prompt, expected argv when --model M is given)
CASES = {
    "pi": ("PI_BIN", ["--print"], ["--print", "--model", "M"]),
    "opencode": ("OPENCODE_BIN", ["run"], ["run", "--model", "M"]),
    "claude": ("CLAUDE_BIN", ["-p"], ["-p", "--model", "M"]),
    "codex": ("CODEX_BIN", ["exec"], ["exec", "-m", "M"]),
    # zara's --model is STT; the adapter must forward it verbatim
    "zara": ("ZARA_BIN", ["--agent"], ["--agent", "--model", "M"]),
    # agentProlog's CLI is evolving; forward everything verbatim
    "agent-prolog": ("AGENTPROLOG_BIN", [], ["--model", "M"]),
}


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="xron-runners-test-")
        self.stub = os.path.join(self.tmp, "stub-harness")
        with open(self.stub, "w") as fh:
            fh.write(STUB_SH)
        os.chmod(self.stub, 0o755)
        self.log = os.path.join(self.tmp, "harness-calls.log")

    def tearDown(self):
        subprocess.run(["rm", "-rf", self.tmp], check=False)

    def run_runner(self, name, *args, **env_extra):
        env = dict(os.environ, XR_RUNNER_LOG=self.log)
        env.update(env_extra)
        return subprocess.run([os.path.join(RUNNERS, name), *args],
                              env=env, capture_output=True, text=True)

    def calls(self):
        with open(self.log) as fh:
            return [c.split("\n")[:-1]
                    for c in fh.read().split("--EOL--\n")[:-1]]

    def test_prompts_and_model_translation(self):
        for name, (var, plain, with_model) in CASES.items():
            with self.subTest(runner=name):
                r = self.run_runner(name, "do the thing",
                                    **{var: self.stub})
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(self.calls()[-1], plain + ["do the thing"])
                r = self.run_runner(name, "--model", "M", "do the thing",
                                    **{var: self.stub})
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(self.calls()[-1],
                                 with_model + ["do the thing"])

    def test_extra_args_forwarded(self):
        # unattended permission flags etc. ride through verbatim
        r = self.run_runner("claude", "fix it", "--dangerously-skip-permissions",
                            **{"CLAUDE_BIN": self.stub})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls()[-1],
                         ["-p", "fix it", "--dangerously-skip-permissions"])

    def test_exit_status_propagates(self):
        r = self.run_runner("pi", "prompt", PI_BIN=self.stub,
                            XR_RUNNER_RC="7")
        self.assertEqual(r.returncode, 7)

    def test_missing_binary_fails_closed_69(self):
        # no override, and a PATH that cannot contain the harness
        env_path = "/usr/bin:/bin"
        name, (var, _, _) = "opencode", CASES["opencode"]
        r = self.run_runner(name, "prompt", PATH=env_path, **{var: ""})
        self.assertEqual(r.returncode, 69, r.stderr)
        self.assertIn("not found", r.stderr)
        # a broken override fails closed too
        r = self.run_runner(name, "prompt", **{var: "/no/such/binary"})
        self.assertEqual(r.returncode, 69, r.stderr)

    def test_model_requires_value(self):
        r = self.run_runner("pi", "--model", PI_BIN=self.stub)
        self.assertEqual(r.returncode, 64)
        self.assertIn("--model needs a value", r.stderr)

    def test_runners_syntax(self):
        import glob
        for script in sorted(glob.glob(os.path.join(RUNNERS, "*"))):
            if os.path.basename(script) == "lib.sh":
                continue
            r = subprocess.run(["sh", "-n", script], capture_output=True)
            self.assertEqual(r.returncode, 0, f"{script}: {r.stderr}")
            r = subprocess.run(["sh", "-n", os.path.join(RUNNERS, "lib.sh")],
                               capture_output=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            break  # one lib check is enough


if __name__ == "__main__":
    unittest.main()
