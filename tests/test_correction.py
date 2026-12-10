"""One local correction on near-misses: the failing checks' output, one further attempt, both patches kept.

A profile with max_attempts = 2 lets a delivered patch that fails its acceptance checks get exactly
one further attempt with the failing checks' relevant output, the same goal and rules, the same base
commit, a fresh worker session in the same workspace and the task's remaining worker time budget.
Cancel, a requested checkpoint, a policy violation, a setup or infrastructure error, a check that
timed out and an exhausted budget start no second attempt. The default max_attempts = 1 keeps
today's behaviour. The shared-budget tests drive the engine clock with a fake, so they are
deterministic and independent of machine load. All workers are local fixtures; no model or network.
"""
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from owen import config, engine, harnesses, store
from owen.process import Limited, TimedOut
from tests import test_engine as base
from tests.test_engine import engine_events
from tests.test_reliability import log_line, make_session_db


class FakeClock:
    """Deterministic stand-in for the engine's clock: monotonic() only moves when a fixture worker
    says so, so budget assertions never depend on machine load."""

    def __init__(self):
        self.now = 1_000_000.0

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class CorrectionTests(unittest.TestCase):
    setUp = base.EngineTests.setUp
    submit = base.EngineTests.submit
    work = base.EngineTests.work

    def profile_with(self, **fields):
        """The fixture command-harness profile with correction fields set."""
        options = {"max_attempts": 2, "timeout_s": 10}
        options.update(fields)
        lines = ['default="test"', "[profiles.test]", 'model="fixture"', 'harness="command"',
                 'external_url="http://127.0.0.1:1/v1"', 'command=["true"]']
        lines += [f"{key}={json.dumps(value)}" for key, value in options.items()]
        self.profile.write_text("\n".join(lines) + "\n")

    def attempt_worker(self, values, prompts=None):
        """A fixture worker: attempt n writes values[n] (repeating the last) and records each prompt."""
        calls = {"n": 0}

        def worker(profile, prompt, folder, cancel):
            n = min(calls["n"], len(values) - 1)
            calls["n"] += 1
            if prompts is not None:
                prompts.append(prompt)
            (folder / "workspace/module.py").write_text(f"value = {values[n]}\n")
            (folder / "worker.log").write_text(f'OWEN_RESULT {{"summary":"attempt {n + 1}","questions":[]}}\n')
            return 0, {"availability": "unavailable"}

        return worker

    # The near-miss that the correction exists for.
    def test_correction_gets_the_failing_output_and_a_green_patch_reaches_review(self):
        self.profile_with()
        task = self.submit()
        folder = engine.task_dir(task["id"], self.state)
        prompts = []
        result = self.work(task, self.attempt_worker([3, 2], prompts))
        self.assertEqual(result["status"], "awaiting_review")
        self.assertTrue(result["local_correction"])
        self.assertEqual([a["attempt"] for a in result["attempts"]], [1, 2])
        self.assertTrue(result["verified_clean_clone"])
        self.assertEqual(result["patch_sha256"], engine.sha256_file(folder / "diff.patch"))
        self.assertIn("value = 2", Path(result["artifacts"]["patch"]).read_text())
        # The correction prompt keeps the same goal and rules and adds the failing check's output.
        self.assertNotIn("one local correction", prompts[0])
        self.assertIn("one local correction", prompts[1])
        self.assertIn("Change the public value to two", prompts[1])
        self.assertIn("assert value == 2", prompts[1])
        self.assertIn("AssertionError", prompts[1])
        self.assertIn("Exit code: 1", prompts[1])
        self.assertIn("check-1-0.log", prompts[1])
        # The correction runs in a fresh session, not a resume of the failed attempt.
        started = [e for e in engine_events(folder) if e["kind"] == "attempt_started"]
        self.assertNotIn("resumed_session", started[1])
        self.assertTrue(started[1]["local_correction"])
        self.assertLessEqual(started[1]["worker_budget_s"], 10)
        # The first attempt's patch stays inspectable next to the verified one.
        self.assertIn("value = 3", (folder / "patch-attempt-1.patch").read_text())
        correction = next(e for e in engine_events(folder) if e["kind"] == "local_correction")
        self.assertEqual(correction["attempt"], 1)
        self.assertEqual(correction["patch"], str((folder / "patch-attempt-1.patch").resolve()))
        self.assertEqual(correction["failed_checks"],
                         ["python3 -B -c 'from module import value; assert value == 2'"])
        engine.review(task["id"], "approve", "corrected patch reviewed", self.state)
        self.assertTrue(engine.apply(task["id"], self.state)["applied"])
        self.assertEqual((self.repo / "module.py").read_text(), "value = 2\n")

    def test_correction_runs_through_the_real_command_harness(self):
        fixture = self.root / "worker.py"
        fixture.write_text(
            "import sys\nfrom pathlib import Path\n"
            "workspace = Path(sys.argv[1])\n"
            "marker = workspace.parent / 'attempt-marker'\n"
            "value = 3 if not marker.exists() else 2\n"
            "marker.write_text('x')\n"
            "(workspace / 'module.py').write_text(f'value = {value}\\n')\n"
            "print('OWEN_RESULT {\"summary\":\"fixture\",\"questions\":[]}')\n")
        self.profile.write_text(
            'default="test"\n[profiles.test]\nmodel="fixture"\nharness="command"\n'
            'external_url="http://127.0.0.1:1/v1"\ncommand=' +
            json.dumps([sys.executable, str(fixture), "{workspace}"]) + '\ntimeout_s=10\nmax_attempts=2\n')
        task = self.submit()
        result = engine.work(task["id"], self.state)  # no run_harness: the real harnesses.run path
        self.assertEqual(result["status"], "awaiting_review")
        self.assertTrue(result["local_correction"])
        self.assertEqual([a["attempt"] for a in result["attempts"]], [1, 2])
        self.assertIn("value = 2", Path(result["artifacts"]["patch"]).read_text())

    # The correction fails again: the task ends with the diagnosis, both versions inspectable.
    def test_correction_fails_again_and_both_versions_stay_inspectable(self):
        self.profile_with()
        task = self.submit()
        folder = engine.task_dir(task["id"], self.state)
        result = self.work(task, self.attempt_worker([3, 4]))
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["checks_passed"])
        self.assertTrue(result["local_correction"])
        self.assertEqual([a["attempt"] for a in result["attempts"]], [1, 2])
        self.assertIn("local correction", result["reason"])
        self.assertIn("value = 3", (folder / "patch-attempt-1.patch").read_text())
        self.assertIn("value = 4", Path(result["artifacts"]["patch"]).read_text())
        self.assertNotEqual((folder / "patch-attempt-1.patch").read_bytes(),
                            Path(result["artifacts"]["patch"]).read_bytes())
        self.assertTrue((folder / "check-1-0.log").is_file())
        self.assertTrue((folder / "check-2-0.log").is_file())
        self.assertTrue((folder / "worker-1.log").is_file())  # the first attempt's conversation
        self.assertTrue((folder / "worker.log").is_file())    # the correction attempt's conversation
        self.assertEqual([c["returncode"] for c in result["checks"]], [1])
        self.assertIn("check-2-0.log", result["checks"][0]["log"])
        with self.assertRaises(ValueError):
            engine.review(task["id"], "approve", "a failed task", self.state)
        with self.assertRaises(ValueError):
            engine.apply(task["id"], self.state)

    # Nothing starts a second attempt after these.
    def test_cancel_starts_no_second_attempt(self):
        self.profile_with()
        task = self.submit()
        folder = engine.task_dir(task["id"], self.state)

        def worker(profile, prompt, f, cancel):
            (f / "workspace/module.py").write_text("value = 3\n")
            (f / "cancel").touch()
            (f / "worker.log").write_text('OWEN_RESULT {"summary":"cancelled mid-run","questions":[]}\n')
            return 0, {"availability": "unavailable"}

        result = self.work(task, worker)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(len(result["attempts"]), 1)
        self.assertFalse(result.get("local_correction"))
        self.assertFalse((folder / "patch-attempt-1.patch").exists())

    def test_requested_checkpoint_starts_no_correction(self):
        self.profile_with()
        task = self.submit()
        folder = engine.task_dir(task["id"], self.state)

        def worker(profile, prompt, f, cancel):
            (f / "workspace/module.py").write_text("value = 3\n")
            (f / "checkpoint").touch()
            (f / "worker.log").write_text('OWEN_RESULT {"summary":"stopped for guidance","questions":[]}\n')
            return 0, {"availability": "unavailable"}

        result = self.work(task, worker)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "acceptance_or_policy_failed")
        self.assertEqual(len(result["attempts"]), 1)
        self.assertFalse(result.get("local_correction"))
        self.assertFalse((folder / "patch-attempt-1.patch").exists())

    def test_setup_error_starts_no_worker_and_no_correction(self):
        self.profile_with()

        def worker(*args):
            self.fail("Setup failed before invoking the worker")

        result = self.work(self.submit(setup=["printf 'missing verifier\\n'; exit 3"]), worker)
        self.assertEqual(result["failure_code"], "setup_failed")
        self.assertEqual(result["attempts"], [])
        self.assertFalse(result.get("local_correction"))

    def test_policy_violations_start_no_correction(self):
        self.profile_with()
        task = self.submit(allowed_paths=["module.py"])
        folder = engine.task_dir(task["id"], self.state)

        def strayed(profile, prompt, f, cancel):
            (f / "workspace/module.py").write_text("value = 3\n")
            (f / "workspace/other.py").write_text("x = 1\n")
            (f / "worker.log").write_text('OWEN_RESULT {"summary":"strayed","questions":[]}\n')
            return 0, {"availability": "unavailable"}

        result = self.work(task, strayed)
        self.assertEqual(result["status"], "failed")
        self.assertIn("other.py", result["forbidden_paths"])
        self.assertEqual(len(result["attempts"]), 1)
        self.assertFalse(result.get("local_correction"))
        self.assertFalse((folder / "patch-attempt-1.patch").exists())

        task = self.submit()
        folder = engine.task_dir(task["id"], self.state)

        def committer(profile, prompt, f, cancel):
            (f / "workspace/module.py").write_text("value = 3\n")
            engine.git(f / "workspace", "add", "--all")
            engine.git(f / "workspace", "-c", "user.name=W", "-c", "user.email=w@local", "commit", "-qm", "worker")
            (f / "worker.log").write_text('OWEN_RESULT {"summary":"committed","questions":[]}\n')
            return 0, {"availability": "unavailable"}

        result = self.work(task, committer)
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["worker_committed"])
        self.assertEqual(len(result["attempts"]), 1)
        self.assertFalse(result.get("local_correction"))
        self.assertFalse((folder / "patch-attempt-1.patch").exists())

    def test_infrastructure_error_starts_no_correction(self):
        self.profile_with()
        task = self.submit()

        def worker(profile, prompt, f, cancel):
            (f / "workspace/module.py").write_text("value = 3\n")
            raise Limited("Log size budget exceeded")

        result = self.work(task, worker)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["attempts"][-1]["status"], "interrupted")
        self.assertEqual(len(result["attempts"]), 1)
        self.assertFalse(result.get("local_correction"))

    def test_a_check_that_timed_out_starts_no_correction(self):
        # Only a check that ran and failed can trigger the correction; a timed-out check ends the task.
        self.profile_with(check_timeout_s=1)
        task = self.submit(checks=["sleep 5"])
        folder = engine.task_dir(task["id"], self.state)
        result = self.work(task, self.attempt_worker([3]))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_code"], "check_timeout")
        self.assertEqual(len(result["attempts"]), 1)
        self.assertFalse(result.get("local_correction"))
        self.assertFalse((folder / "patch-attempt-1.patch").exists())

    # The correction shares the task's worker time budget with the attempt before it.
    def test_second_attempt_receives_only_the_remaining_budget(self):
        self.profile_with(timeout_s=10)
        task = self.submit()
        folder = engine.task_dir(task["id"], self.state)
        clock = FakeClock()
        recorded = []

        def worker(profile, prompt, f, cancel, **kwargs):
            recorded.append(kwargs.get("timeout"))
            clock.advance(4.0)  # the first attempt consumes exactly four of the ten seconds
            value = 3 if len(recorded) == 1 else 2
            (f / "workspace/module.py").write_text(f"value = {value}\n")
            (f / "worker.log").write_text('OWEN_RESULT {"summary":"attempt","questions":[]}\n')
            return 0, {"availability": "unavailable"}

        with patch.object(engine, "time", clock), patch("owen.engine.harnesses.run", side_effect=worker):
            result = engine.work(task["id"], self.state)
        self.assertEqual(result["status"], "awaiting_review")
        self.assertEqual(recorded, [None, 6.0])  # the correction runs with only what is left
        started = [e for e in engine_events(folder) if e["kind"] == "attempt_started"]
        self.assertNotIn("worker_budget_s", started[0])
        self.assertTrue(started[1]["local_correction"])
        self.assertEqual(started[1]["worker_budget_s"], 6.0)

    def test_exhausted_worker_budget_starts_no_worker_process(self):
        self.profile_with(timeout_s=2)
        task = self.submit()
        folder = engine.task_dir(task["id"], self.state)
        clock = FakeClock()
        calls = []

        def worker(profile, prompt, f, cancel):
            calls.append(len(calls) + 1)
            (f / "workspace/module.py").write_text("value = 3\n")
            clock.advance(2.5)  # more than the whole task budget
            (f / "worker.log").write_text('OWEN_RESULT {"summary":"attempt","questions":[]}\n')
            return 0, {"availability": "unavailable"}

        with patch.object(engine, "time", clock):
            result = self.work(task, worker)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "acceptance_or_policy_failed")
        self.assertEqual(len(calls), 1)  # no second worker process is started
        self.assertEqual(len(result["attempts"]), 1)
        self.assertFalse(result.get("local_correction"))
        self.assertFalse(list(folder.glob("patch-attempt-*.patch")))
        self.assertEqual(len([e for e in engine_events(folder) if e["kind"] == "attempt_started"]), 1)

    # A correction attempt that stops at a checkpoint stays resumable and keeps both attempts.
    def test_correction_attempt_checkpoint_continues_and_keeps_both_attempts(self):
        self.profile_with()
        task = self.submit()
        folder = engine.task_dir(task["id"], self.state)
        prompts = []

        def worker(profile, prompt, f, cancel):
            prompts.append(prompt)
            if len(prompts) == 2:
                # the correction attempt runs past its remaining budget and stops mid-work
                (f / "worker.log").write_text("partial correction conversation\n")
                raise TimedOut("Wall time budget exceeded")
            (f / "workspace/module.py").write_text("value = 2\n" if len(prompts) == 3 else "value = 3\n")
            (f / "worker.log").write_text('OWEN_RESULT {"summary":"fixture","questions":[]}\n')
            return 0, {"availability": "unavailable"}

        result = self.work(task, worker)
        self.assertEqual(result["status"], "checkpoint")
        self.assertEqual(result["stop_reason"], "time_budget")
        self.assertTrue(result["local_correction"])
        self.assertEqual([a["attempt"] for a in result["attempts"]], [1, 2])
        self.assertIn("one local correction", prompts[1])
        self.assertEqual((folder / "workspace/module.py").read_text(), "value = 3\n")  # failed patch still present
        self.assertTrue((folder / "patch-attempt-1.patch").is_file())
        self.assertTrue((folder / "worker-1.log").is_file())

        self.assertEqual(engine.continue_task(task["id"], "Finish the correction",
                                              self.state, background=False)["status"], "queued")
        result = self.work(task, worker)
        self.assertEqual(result["status"], "awaiting_review")
        self.assertTrue(result["local_correction"])
        self.assertEqual([a["attempt"] for a in result["attempts"]], [1, 2, 3])
        self.assertIn("resumed this session after a checkpoint", prompts[2])
        self.assertIn("Finish the correction", prompts[2])
        self.assertIn("value = 2", Path(result["artifacts"]["patch"]).read_text())
        self.assertTrue((folder / "patch-attempt-1.patch").is_file())
        self.assertTrue((folder / "worker-1.log").is_file())
        self.assertTrue((folder / "worker-2.log").is_file())

    def test_correction_opens_a_fresh_session_and_continue_resumes_the_second_one(self):
        self.profile_with()
        task = self.submit()
        folder = engine.task_dir(task["id"], self.state)
        store.atomic(folder / "profile.json",
                     dict(store.read(folder / "profile.json"), harness="opencode"))
        seen = []

        def attempt(profile, prompt, f, cancel, **kwargs):
            seen.append(kwargs)
            if len(seen) == 2:
                # the correction attempt runs past its remaining budget mid-conversation
                (f / "worker.log").write_text(log_line("ses_B"))
                raise TimedOut("Wall time budget exceeded")
            (f / "workspace/module.py").write_text("value = 2\n" if len(seen) == 3 else "value = 3\n")
            (f / "worker.log").write_text(log_line("ses_A" if len(seen) == 1 else "ses_B") +
                                          'OWEN_RESULT {"summary":"fixture","questions":[]}\n')
            return 0, {"availability": "unavailable"}

        with patch("owen.engine.runtimes.start", return_value=None), \
                patch("owen.engine.harnesses.identity", return_value={}), \
                patch("owen.engine.harnesses.run", side_effect=attempt):
            result = engine.work(task["id"], self.state)
        self.assertEqual(result["status"], "checkpoint")
        self.assertTrue(result["local_correction"])
        self.assertEqual([kw.get("session") for kw in seen], [None, None])  # a fresh session, not a resume
        self.assertEqual(result["session_id"], "ses_B")  # the correction's session is the recorded one
        make_session_db(folder, "ses_B")
        engine.continue_task(task["id"], "Finish the correction", self.state, background=False)
        with patch("owen.engine.runtimes.start", return_value=None), \
                patch("owen.engine.harnesses.identity", return_value={}), \
                patch("owen.engine.harnesses.run", side_effect=attempt):
            result = engine.work(task["id"], self.state)
        self.assertEqual(result["status"], "awaiting_review")
        self.assertEqual([kw.get("session") for kw in seen], [None, None, "ses_B"])
        self.assertTrue(result["local_correction"])
        self.assertEqual([a["attempt"] for a in result["attempts"]], [1, 2, 3])

    # The correction is visible through the public CLI.
    def test_status_output_shows_that_a_local_correction_happened(self):
        self.profile_with()
        task = self.submit()
        result = self.work(task, self.attempt_worker([3, 2]))
        self.assertEqual(result["status"], "awaiting_review")
        cli = config.ROOT / "bin/owen"
        reply = subprocess.run([str(cli), "--state", str(self.state), "status", task["id"]],
                               capture_output=True, text=True, timeout=10)
        self.assertEqual(reply.returncode, 0, reply.stdout + reply.stderr)
        self.assertTrue(json.loads(reply.stdout)["local_correction"])

    # With the correction off (the default max_attempts = 1) behaviour is exactly today's.
    def test_correction_disabled_behaviour_is_unchanged(self):
        task = self.submit()
        folder = engine.task_dir(task["id"], self.state)
        result = self.work(task, self.attempt_worker([3]))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "acceptance_or_policy_failed")
        self.assertFalse(result["checks_passed"])
        self.assertEqual(len(result["attempts"]), 1)
        self.assertFalse(result.get("local_correction"))
        self.assertFalse(list(folder.glob("patch-attempt-*.patch")))

    # Plumbing: the worker-phase timeout override and the profile field bounds.
    def test_run_timeout_override_bounds_the_worker_phase(self):
        profile = {"harness": "command", "command": [sys.executable, "-c", "import time; time.sleep(30)"],
                   "timeout_s": 60, "max_log_bytes": 1 << 20, "base_url": "http://127.0.0.1:1/v1",
                   "model_spec": {"model": "fixture", "name": "Fixture", "ctx": 100, "args": []}}
        folder = self.root / "run-folder"
        (folder / "workspace").mkdir(parents=True)
        began = time.monotonic()
        with self.assertRaises(TimedOut):
            harnesses.run(profile, "goal", folder, lambda: False, timeout=0.3)
        self.assertLess(time.monotonic() - began, 5)

    def test_max_attempts_is_a_bounded_profile_field(self):
        template = ('default="test"\n[profiles.test]\nmodel="fixture"\nharness="command"\n'
                    'external_url="http://127.0.0.1:1/v1"\ncommand=["true"]\n')
        for value in ("0", "3", "true", "1.5"):
            self.profile.write_text(template + f"max_attempts={value}\n")
            with self.assertRaises(ValueError, msg=value):
                config.resolve(config=self.profile)
        self.profile.write_text(template + "max_attempts=2\n")
        self.assertEqual(config.resolve(config=self.profile)["max_attempts"], 2)


if __name__ == "__main__":
    unittest.main()