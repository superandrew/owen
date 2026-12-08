"""A stop never discards work: verified review, checkpoint, safe boundary, continue (owen-review.md, 8 Dec)."""
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

from llmdev import engine, harnesses, store
from llmdev.process import StopRequested, TimedOut, execute
from tests import test_engine as base
from tests.test_engine import engine_events


def log_line(sid="ses_A", kind="step_finish"):
    return json.dumps({"type": kind, "sessionID": sid, "part": {"type": kind.replace("_", "-"),
                       "tokens": {"input": 3, "output": 1}}}) + "\n"




def current_session(folder):
    return store.read(folder / "task.json")["session_id"]


def make_session_db(folder, session, directory=None):
    import sqlite3
    db = folder / "worker-home/.local/share/opencode/opencode.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE IF NOT EXISTS session_v2 (id TEXT PRIMARY KEY, directory TEXT NOT NULL)")
    con.execute("INSERT OR REPLACE INTO session_v2 VALUES (?, ?)", (session, str(directory or folder / "workspace")))
    con.commit()
    con.close()


class ReliabilityTests(unittest.TestCase):
    setUp = base.EngineTests.setUp
    submit = base.EngineTests.submit
    worker = base.EngineTests.worker
    work = base.EngineTests.work

    def stopped_worker(self, value=None, exc=TimedOut("Wall time budget exceeded"), sid="ses_A", extra=None):
        def worker(profile, prompt, folder, cancel):
            if value is not None:
                (folder / "workspace/module.py").write_text(f"value = {value}\n")
            if extra:
                extra(folder)
            (folder / "worker.log").write_text(log_line(sid))
            raise exc
        return worker

    def as_opencode(self, task):
        folder = engine.task_dir(task["id"], self.state)
        store.atomic(folder / "profile.json", dict(store.read(folder / "profile.json"), harness="opencode"))
        return folder

    def opencode_work(self, task, worker):
        with patch("llmdev.engine.runtimes.start", return_value=None), \
                patch("llmdev.engine.harnesses.identity", return_value={}):
            return self.work(task, worker)

    # T1
    def test_budget_stop_with_valid_patch_goes_to_review_after_clean_verification(self):
        task = self.submit()
        result = self.work(task, self.stopped_worker(2))
        self.assertEqual(result["status"], "awaiting_review")
        self.assertEqual(result["stop_reason"], "time_budget")
        self.assertTrue(result["verified_clean_clone"])
        self.assertTrue(result["checks_passed"])
        folder = engine.task_dir(task["id"], self.state)
        self.assertEqual(result["patch_sha256"], engine.sha256_file(folder / "diff.patch"))
        self.assertTrue(Path(result["checks"][0]["log"]).name.startswith("verify-check-"))
        engine.review(task["id"], "approve", "verified candidate", self.state)
        engine.apply(task["id"], self.state)
        self.assertEqual((self.repo / "module.py").read_text(), "value = 2\n")

    # T2
    def test_budget_stop_with_failing_patch_is_a_checkpoint_with_the_patch(self):
        task = self.submit()
        result = self.work(task, self.stopped_worker(5))
        self.assertEqual(result["status"], "checkpoint")
        self.assertTrue(result["patch_available"])
        self.assertFalse(result["verification"]["passed"])
        self.assertIn("Checks failed", result["verification"]["note"])
        self.assertIn("+value = 5", Path(result["artifacts"]["patch"]).read_text())
        with self.assertRaises(ValueError):
            engine.review(task["id"], "approve", "no", self.state)

    # T3
    def test_stops_without_patch_are_checkpoints_not_failures(self):
        result = self.work(self.submit(), self.stopped_worker())
        self.assertEqual((result["status"], result["stop_reason"]), ("checkpoint", "time_budget"))
        self.assertIsNone(result.get("failure_code"))
        result = self.work(self.submit(), self.stopped_worker(exc=StopRequested("Checkpoint requested")))
        self.assertEqual((result["status"], result["stop_reason"]), ("checkpoint", "requested"))

    # T4
    def test_policy_violations_still_fail_at_a_stop(self):
        def outside(folder):
            (folder / "workspace/other.py").write_text("x = 1\n")
        result = self.work(self.submit(allowed_paths=["module.py"]), self.stopped_worker(2, extra=outside))
        self.assertEqual((result["status"], result["failure_code"]), ("failed", "policy_violation"))

        def commit(folder):
            ws = folder / "workspace"
            engine.git(ws, "add", "--all")
            engine.git(ws, "-c", "user.name=W", "-c", "user.email=w@local", "commit", "-qm", "worker")
        result = self.work(self.submit(), self.stopped_worker(2, extra=commit))
        self.assertEqual((result["status"], result["failure_code"]), ("failed", "policy_violation"))
        self.assertTrue(result["worker_committed"])

    # T5
    def test_cancel_keeps_artifacts_and_is_not_verified(self):
        from llmdev.process import Cancelled
        result = self.work(self.submit(), self.stopped_worker(2, exc=Cancelled("Task cancelled")))
        self.assertEqual(result["status"], "cancelled")
        self.assertTrue(result["patch_available"])
        self.assertFalse((Path(result["artifacts"]["workspace"]).parent / "verify").exists())

    # Codex: the approvable bytes are the verified bytes
    def test_a_check_that_changes_the_tree_does_not_verify_the_candidate(self):
        task = self.submit(checks=["python3 -B -c 'from module import value; assert value == 2' && echo junk > made.txt"])
        result = self.work(task, self.stopped_worker(2))
        self.assertEqual(result["status"], "checkpoint")
        self.assertIn("changed the candidate", result["verification"]["note"])

    def test_review_and_apply_refuse_a_patch_changed_after_verification(self):
        task = self.submit()
        self.work(task, self.stopped_worker(2))
        folder = engine.task_dir(task["id"], self.state)
        (folder / "diff.patch").write_bytes((folder / "diff.patch").read_bytes() + b"\n")
        with self.assertRaises(ValueError):
            engine.review(task["id"], "approve", "x", self.state)

    # T7
    def test_budget_stop_waits_for_the_step_boundary_then_grace(self):
        log = self.root / "step.log"
        start, finish = json.dumps({"type": "step_start"}), json.dumps({"type": "step_finish"})
        script = (f"import time,sys; print({start!r}, flush=True); time.sleep(1.5); "
                  f"print({finish!r}, flush=True); time.sleep(30)")
        began = time.monotonic()
        with self.assertRaises(TimedOut):
            execute([sys.executable, "-c", script], str(self.root), {}, log, 0.3,
                    at_boundary=harnesses.step_boundary(log), grace=20)
        waited = time.monotonic() - began
        self.assertGreater(waited, 1.4)
        self.assertLess(waited, 6)
        never = f"import time; print({start!r}, flush=True); time.sleep(30)"
        began = time.monotonic()
        with self.assertRaises(TimedOut):
            execute([sys.executable, "-c", never], str(self.root), {}, log, 0.2,
                    at_boundary=harnesses.step_boundary(log), grace=1)
        self.assertLess(time.monotonic() - began, 5)
        flag = self.root / "stop"
        flag.touch()
        with self.assertRaises(StopRequested):
            execute([sys.executable, "-c", "import time; time.sleep(30)"], str(self.root), {}, log, 60,
                    stop_requested=flag.exists, at_boundary=harnesses.step_boundary(log), grace=5)

    # T8
    def test_continue_resumes_the_same_session_with_the_note(self):
        task = self.submit()
        folder = self.as_opencode(task)

        def partial(folder):
            (folder / "workspace/notes.txt").write_text("partial\n")
        result = self.opencode_work(task, self.stopped_worker(extra=partial))
        self.assertEqual(result["status"], "checkpoint")
        self.assertEqual(result["session_id"], "ses_A")
        with self.assertRaises(ValueError):
            engine.continue_task(task["id"], "go", self.state, background=False)  # no session database yet
        make_session_db(folder, current_session(folder))
        result = engine.continue_task(task["id"], "Look at module.py, value is the public setting.",
                                      self.state, background=False)
        self.assertEqual(result["status"], "queued")
        seen = {}

        def resumed(profile, prompt, folder, cancel, **kw):
            seen.update(kw, prompt=prompt, partial=(folder / "workspace/notes.txt").read_text())
            (folder / "workspace/module.py").write_text("value = 2\n")
            (folder / "worker.log").write_text(log_line("ses_A") +
                                               'LLMDEV_RESULT {"summary":"done","questions":[]}\n')
            return 0, {"availability": "unavailable"}

        with patch("llmdev.engine.runtimes.start", return_value=None), \
                patch("llmdev.engine.harnesses.identity", return_value={}), \
                patch("llmdev.engine.harnesses.run", side_effect=resumed):
            result = engine.work(task["id"], self.state)
        self.assertEqual(seen["session"], "ses_A")
        self.assertIn("Look at module.py", seen["prompt"])
        self.assertEqual(seen["partial"], "partial\n")
        self.assertEqual(result["status"], "awaiting_review")
        self.assertEqual([a["attempt"] for a in result["attempts"]], [1, 2])
        self.assertTrue((folder / "worker-1.log").exists())
        self.assertEqual(result["guidance"][0]["note"], "Look at module.py, value is the public setting.")
        self.assertIn("guidance", [e["kind"] for e in engine_events(folder)])
        with self.assertRaises(ValueError):
            engine.continue_task(task["id"], None, self.state, background=False)

    def test_continue_detects_a_new_session_instead_of_the_recorded_one(self):
        task = self.submit()
        folder = self.as_opencode(task)
        self.opencode_work(task, self.stopped_worker())
        make_session_db(folder, current_session(folder))
        engine.continue_task(task["id"], None, self.state, background=False)

        def fresh(profile, prompt, folder, cancel, **kw):
            (folder / "worker.log").write_text(log_line("ses_B"))
            return 0, {"availability": "unavailable"}

        with patch("llmdev.engine.runtimes.start", return_value=None), \
                patch("llmdev.engine.harnesses.identity", return_value={}), \
                patch("llmdev.engine.harnesses.run", side_effect=fresh):
            result = engine.work(task["id"], self.state)
        self.assertEqual((result["status"], result["stop_reason"]), ("checkpoint", "session_mismatch"))

    def test_needs_input_is_answered_through_continue(self):
        task = self.submit()
        folder = self.as_opencode(task)

        def ask(profile, prompt, folder, cancel):
            (folder / "worker.log").write_text(log_line("ses_Q") +
                                               'LLMDEV_RESULT {"summary":"blocked","questions":["Which value?"]}\n')
            return 0, {"availability": "unavailable"}
        result = self.opencode_work(task, ask)
        self.assertEqual(result["status"], "needs_input")
        make_session_db(folder, current_session(folder))
        with self.assertRaises(ValueError):
            engine.continue_task(task["id"], "", self.state, background=False)
        self.assertEqual(engine.continue_task(task["id"], "Two.", self.state, background=False)["status"], "queued")

    def test_session_record_must_match_id_and_workspace(self):
        task = self.submit()
        folder = self.as_opencode(task)
        self.opencode_work(task, self.stopped_worker())
        make_session_db(folder, "ses_A", directory=self.root / "elsewhere")
        with self.assertRaises(ValueError):
            engine.continue_task(task["id"], None, self.state, background=False)
        make_session_db(folder, "ses_A")
        self.assertEqual(engine.continue_task(task["id"], None, self.state, background=False)["status"], "queued")

    def test_mismatch_keeps_the_expected_session_and_missing_identity_is_unconfirmed(self):
        for observed, reason in (("ses_B", "session_mismatch"), (None, "session_unconfirmed")):
            task = self.submit()
            folder = self.as_opencode(task)
            self.opencode_work(task, self.stopped_worker())
            make_session_db(folder, "ses_A")
            engine.continue_task(task["id"], None, self.state, background=False)

            def run(profile, prompt, folder, cancel, **kw):
                (folder / "worker.log").write_text(log_line(observed) if observed else "plain text\n")
                return 0, {"availability": "unavailable"}

            with patch("llmdev.engine.runtimes.start", return_value=None), \
                    patch("llmdev.engine.harnesses.identity", return_value={}), \
                    patch("llmdev.engine.harnesses.run", side_effect=run):
                result = engine.work(task["id"], self.state)
            self.assertEqual((result["status"], result["stop_reason"]), ("checkpoint", reason))
            self.assertEqual(result["session_id"], "ses_A")
            self.assertEqual(result.get("observed_session_id"), observed)

    def test_requested_checkpoint_with_green_patch_stays_resumable_and_reviewable(self):
        task = self.submit()
        result = self.work(task, self.stopped_worker(2, exc=StopRequested("Checkpoint requested")))
        self.assertEqual((result["status"], result["stop_reason"]), ("checkpoint", "requested"))
        self.assertTrue(result["verification"]["passed"])
        self.assertTrue(result["verified_clean_clone"])
        engine.review(task["id"], "approve", "good as is", self.state)
        engine.apply(task["id"], self.state)
        self.assertEqual((self.repo / "module.py").read_text(), "value = 2\n")

    def test_step_boundary_keeps_state_across_very_long_lines(self):
        log = self.root / "long.log"
        at = harnesses.step_boundary(log)
        with log.open("w") as stream:
            stream.write(json.dumps({"type": "step_start"}) + "\n")
            stream.write(json.dumps({"type": "tool_use", "part": {"output": "x" * (3 << 20)}}) + "\n")
        self.assertFalse(at())
        with log.open("a") as stream:
            stream.write(json.dumps({"type": "step_fin"}))  # incomplete line: not decisive yet
        self.assertFalse(at())
        with log.open("a") as stream:
            stream.write("\n" + json.dumps({"type": "step_finish"}) + "\n")
        self.assertTrue(at())

    def test_checkpoint_request_only_for_active_tasks(self):
        task = self.submit()
        folder = engine.task_dir(task["id"], self.state)
        engine.request_checkpoint(task["id"], self.state)
        self.assertTrue((folder / "checkpoint").exists())
        self.work(task)
        with self.assertRaises(ValueError):
            engine.request_checkpoint(task["id"], self.state)


if __name__ == "__main__":
    unittest.main()


class CleanCloneTests(unittest.TestCase):
    """Every patch that reaches review passed in a clean clone, also without a stop (8 Dec, after R1)."""
    setUp = base.EngineTests.setUp
    submit = base.EngineTests.submit
    worker = base.EngineTests.worker
    work = base.EngineTests.work

    def test_ordinary_finish_is_verified_in_a_clean_clone(self):
        task = self.submit()
        result = self.work(task)
        self.assertEqual(result["status"], "awaiting_review")
        self.assertTrue(result["verified_clean_clone"])
        folder = engine.task_dir(task["id"], self.state)
        self.assertEqual(result["patch_sha256"], engine.sha256_file(folder / "diff.patch"))
        self.assertTrue((folder / "verify-check-0.log").is_file())
        self.assertIn("verified", [e["kind"] for e in engine_events(folder)])

    def test_green_only_in_the_workspace_becomes_a_checkpoint_not_review(self):
        # The check passes in the workspace thanks to a file that the patch does not carry.
        (self.repo / ".gitignore").write_text("local.flag\n")
        engine.git(self.repo, "add", "--all")
        engine.git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-qm", "ignore")
        task = self.submit(checks=["test -e local.flag"])

        def worker(profile, prompt, folder, cancel):
            (folder / "workspace/local.flag").write_text("only here\n")
            return self.worker(profile, prompt, folder, cancel)

        result = self.work(task, worker)
        self.assertEqual(result["status"], "checkpoint")
        self.assertEqual(result["stop_reason"], "clean_clone_failed")
        self.assertFalse(result["verified_clean_clone"])
        self.assertIn("test -e local.flag", result["verification"]["note"])
        with self.assertRaises(Exception):
            engine.review(task["id"], "approve", "should not pass", self.state)

    def test_setup_outputs_stay_out_of_the_patch(self):
        engine.configure_project(self.repo, setup=["mkdir -p .venv && touch .venv/marker runtime-data"])
        task = self.submit(checks=["test -e runtime-data", "python3 -B -c 'from module import value; assert value == 2'"])
        result = self.work(task)
        self.assertEqual(result["status"], "awaiting_review")
        self.assertEqual(result["changed_paths"], ["module.py"])
        self.assertEqual(sorted(result["setup_outputs"]), [".venv/", "runtime-data"])
        folder = engine.task_dir(task["id"], self.state)
        self.assertNotIn(b"runtime-data", (folder / "diff.patch").read_bytes())
