from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from owen import engine, config, harnesses, store
from owen.process import Cancelled, ExplorationLimit, execute, Limited

def engine_events(folder):
    return [json.loads(line) for line in (folder / "events.jsonl").read_text().splitlines()]


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "source"; self.repo.mkdir()
        engine.git(self.repo, "init", "-q")
        (self.repo / "module.py").write_text("value = 1\n")
        (self.repo / "AGENTS.md").write_text("Project rules\n")
        engine.git(self.repo, "add", "--all")
        engine.git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-qm", "seed")
        self.profile = self.root / "profile.toml"
        self.profile.write_text('default="test"\n[profiles.test]\nmodel="fixture"\nharness="command"\nexternal_url="http://127.0.0.1:1/v1"\ncommand=["true"]\ntimeout_s=10\n')
        self.state = self.root / "state"
        self.env = patch.dict(os.environ, {"OWEN_QUEUE_LOCK": str(self.root / "queue.lock"), "OWEN_PROJECTS_DIR": str(self.root / "project-settings"),
                                          "OWEN_TRANSCRIPTS": str(self.root / "transcripts")})
        self.env.start(); self.addCleanup(self.env.stop)

    def submit(self, **kw):
        req = dict(goal="Change the public value to two", checks=["python3 -B -c 'from module import value; assert value == 2'"])
        req.update(kw)
        return engine.submit(self.repo, req, profile_file=self.profile, root=self.state, background=False)

    def run(self, result=None):
        # unittest calls run(result); keep normal TestCase execution.
        return super().run(result)

    def worker(self, profile, prompt, folder, cancel):
        (folder / "workspace/module.py").write_text("value = 2\n")
        (folder / "worker.log").write_text('OWEN_RESULT {"summary":"Changed value","questions":[]}\n')
        return 0, {"availability":"parsed","input_tokens":10,"output_tokens":5}

    def work(self, task, worker=None):
        return engine.work(task["id"], self.state, run_harness=worker or self.worker)

    def test_end_to_end_review_and_apply(self):
        task=self.submit(); result=self.work(task)
        self.assertEqual(result["status"],"awaiting_review")
        self.assertFalse(result["approved"])
        self.assertEqual((self.repo/"module.py").read_text(),"value = 1\n")
        self.assertIn("value = 2",Path(result["artifacts"]["patch"]).read_text())
        engine.review(task["id"],"approve","Reviewed diff and acceptance",self.state)
        self.assertTrue(engine.apply(task["id"],self.state)["applied"])
        self.assertEqual((self.repo/"module.py").read_text(),"value = 2\n")

    def test_staged_changes_are_exported(self):
        def worker(p,prompt,f,c):
            result=self.worker(p,prompt,f,c)
            engine.git(f/"workspace","add","module.py")
            return result
        r=self.work(self.submit(),worker)
        self.assertIn("value = 2",Path(r["artifacts"]["patch"]).read_text())

    def test_changed_source_refuses_apply(self):
        task=self.submit();self.work(task)
        engine.review(task["id"],"approve","reviewed",self.state)
        (self.repo/"module.py").write_text("user change\n")
        with self.assertRaises(ValueError):engine.apply(task["id"],self.state)
        self.assertEqual((self.repo/"module.py").read_text(),"user change\n")

    def commit(self, name):
        engine.git(self.repo,"-c","user.name=Test","-c","user.email=test@local","commit","-qam",name)
        return engine.git(self.repo,"rev-parse","HEAD").decode().strip()

    def approved(self):
        task=self.submit();self.work(task)
        engine.review(task["id"],"approve","reviewed",self.state)
        return task

    def test_apply_onto_moved_head_records_the_commit(self):
        task=self.approved()
        (self.repo/"other.py").write_text("unrelated later work\n")
        engine.git(self.repo,"add","--all")
        head=self.commit("moved on")
        result=engine.apply(task["id"],self.state)
        self.assertTrue(result["applied"])
        self.assertEqual(result["applied_onto"],head)
        self.assertEqual((self.repo/"module.py").read_text(),"value = 2\n")
        self.assertEqual((self.repo/"other.py").read_text(),"unrelated later work\n")

    def test_apply_refuses_a_patch_that_no_longer_applies(self):
        task=self.approved()
        (self.repo/"module.py").write_text("value = 99\n")
        self.commit("conflicting change")
        with self.assertRaisesRegex(ValueError,"no longer applies cleanly"):
            engine.apply(task["id"],self.state)
        self.assertEqual((self.repo/"module.py").read_text(),"value = 99\n")
        self.assertEqual(engine.git(self.repo,"status","--porcelain"),b"")

    def test_apply_refuses_a_diverged_source_even_when_the_patch_would_fit(self):
        task=self.approved()
        engine.git(self.repo,"checkout","--orphan","fresh")
        self.commit("unrelated history")
        with self.assertRaisesRegex(ValueError,"Source changed"):
            engine.apply(task["id"],self.state)
        self.assertEqual((self.repo/"module.py").read_text(),"value = 1\n")

    def test_apply_at_the_base_commit_unchanged(self):
        task=self.approved()
        result=engine.apply(task["id"],self.state)
        self.assertTrue(result["applied"])
        self.assertNotIn("applied_onto",result)
        self.assertEqual((self.repo/"module.py").read_text(),"value = 2\n")

    def test_no_apply_before_review(self):
        t=self.submit();self.work(t)
        with self.assertRaises(ValueError):engine.apply(t["id"],self.state)

    def test_dirty_source_refused(self):
        (self.repo/"module.py").write_text("dirty")
        with self.assertRaises(ValueError):self.submit()

    def test_empty_and_blank_checks_refused(self):
        for checks in ([],[""],["   "],[1]):
            with self.assertRaises(ValueError):self.submit(checks=checks)

    def test_task_ids_and_outside_paths_refused(self):
        for value in ("../escape","a/b",""):
            with self.assertRaises(ValueError):engine.task_dir(value,self.state)
        with self.assertRaises(ValueError):self.submit(allowed_paths=["../x"])

    def test_protected_file_written_by_check_fails(self):
        r=self.work(self.submit(checks=["echo changed > AGENTS.md"]))
        self.assertEqual(r["status"],"failed")
        self.assertIn("AGENTS.md",r["forbidden_paths"])

    def test_check_failure_is_not_green(self):
        r=self.work(self.submit(checks=["false"]))
        self.assertEqual(r["status"],"failed")
        self.assertFalse(r["checks_passed"])

    def test_patch_required_by_default_even_with_green_checks(self):
        task = self.submit(checks=["true"])
        result = engine.work(task["id"], self.state)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_code"], "no_changes")
        self.assertTrue(result["checks_passed"])
        self.assertFalse(result["patch_available"])
        with self.assertRaises(ValueError):
            engine.review(task["id"], "approve", "No patch to review", self.state)
        cli = config.ROOT / "bin/owen"
        reply = subprocess.run([str(cli), "--state", str(self.state), "status", task["id"]],
                               capture_output=True, text=True, timeout=10)
        self.assertEqual(reply.returncode, 1, reply.stdout + reply.stderr)
        status = json.loads(reply.stdout)
        self.assertEqual(status["failure_code"], "no_changes")
        self.assertFalse(status["patch_available"])

    def test_verification_only_task_can_complete_without_patch(self):
        with self.assertRaisesRegex(ValueError, "allow_empty must be a boolean"):
            self.submit(allow_empty="true")
        task = self.submit(checks=["true"], allow_empty=True)
        result = engine.work(task["id"], self.state)
        self.assertEqual(result["status"], "awaiting_review")
        self.assertTrue(result["empty_diff"])
        self.assertFalse(result["patch_available"])

    def test_opencode_vision_rejection_explains_the_failure(self):
        task = self.submit(checks=["true"])
        folder = engine.task_dir(task["id"], self.state)
        profile = store.read(folder / "profile.json")
        store.atomic(folder / "profile.json", dict(profile, harness="opencode"))

        def worker(profile, prompt, folder, cancel):
            error = {"type": "provider.invalid-request",
                     "message": "image input is not supported: this model is serving without vision",
                     "status": 400}
            (folder / "worker.log").write_text(json.dumps({"type": "error", "error": error}) + "\n")
            return 0, {"availability": "unavailable"}

        with patch("owen.engine.runtimes.start", return_value=None), patch("owen.engine.harnesses.identity", return_value={}):
            result = self.work(task, worker)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_code"], "vision_unavailable")
        self.assertFalse(result["patch_available"])
        self.assertEqual(result["checks"], [])

    def test_text_profile_uses_opencode_read_permissions(self):
        profile = {"harness": "opencode", "model_spec": {"model": "fixture", "name": "Fixture", "ctx": 4096,
                   "args": ["--language-only"]}, "base_url": "http://127.0.0.1:1/v1", "timeout_s": 10,
                   "max_output_tokens": 1024}
        cmd, env = harnesses.command(profile, "Goal", self.root, opencode_version="opencode v2.2.5")
        rules = json.loads(env["OPENCODE_CONFIG_CONTENT"])["permissions"]
        self.assertIn({"action": "read", "resource": "*.jpg", "effect": "deny"}, rules)
        self.assertIn({"action": "read", "resource": "*.Jpg", "effect": "deny"}, rules)
        self.assertIn("accepts text only", cmd[-1])
        _, env = harnesses.command(profile, "Goal", self.root, opencode_version="1.2.0")
        self.assertEqual(json.loads(env["OPENCODE_CONFIG_CONTENT"])["permission"]["read"]["*.jpg"], "deny")
        profile["model_spec"]["args"] = []
        _, env = harnesses.command(profile, "Goal", self.root, opencode_version="2.2.5")
        self.assertNotIn("permissions", json.loads(env["OPENCODE_CONFIG_CONTENT"]))

    def test_exploration_guard_needs_time_tool_calls_and_no_patch(self):
        log = self.root / "worker.log"
        completed = {"type": "tool_use", "part": {"tool": "read", "state": {"status": "completed"}}}
        write_events = lambda count: log.write_text((json.dumps(completed) + "\n") * count)
        guard = harnesses.exploration_guard(log, 480, lambda: False)
        write_events(18)
        guard(479)
        write_events(17)
        guard(480)
        write_events(18)
        with self.assertRaises(ExplorationLimit):
            guard(482)
        with_patch = harnesses.exploration_guard(log, 480, lambda: True)
        with_patch(480)
        with_patch(960)

    def test_exploration_limit_is_reported_with_partial_usage(self):
        task = self.submit()
        folder = engine.task_dir(task["id"], self.state)
        profile = store.read(folder / "profile.json")
        store.atomic(folder / "profile.json", dict(profile, harness="opencode"))

        def worker(profile, prompt, folder, cancel):
            event = {"type": "step_finish", "part": {"type": "step-finish",
                     "tokens": {"input": 41, "output": 5}}}
            (folder / "worker.log").write_text(json.dumps(event) + "\n")
            raise ExplorationLimit("No workspace changes")

        with patch("owen.engine.runtimes.start", return_value=None), patch("owen.engine.harnesses.identity", return_value={}):
            result = self.work(task, worker)
        self.assertEqual(result["status"], "checkpoint")
        self.assertEqual(result["stop_reason"], "exploration_limit")
        self.assertEqual(result["failure_phase"], "running")
        self.assertFalse(result["patch_available"])
        self.assertEqual(result["usage"]["observed_input_tokens"], 41)
        self.assertIn("duration_s", result["attempts"][0])

    def test_setup_failure_has_log_and_worker_does_not_start(self):
        def worker(*args):
            self.fail("Setup failed before invoking the worker")

        result = self.work(self.submit(setup=["printf 'missing verifier\\n'; exit 3"]), worker)
        self.assertEqual(result["failure_code"], "setup_failed")
        self.assertEqual(result["failure_phase"], "preparing")
        self.assertEqual(result["attempts"], [])
        self.assertEqual(Path(result["artifacts"]["setup_logs"][0]).read_text(), "missing verifier\n")

    def test_exploration_threshold_is_a_signal_and_the_budget_ends_in_checkpoint(self):
        task = self.submit()
        folder = engine.task_dir(task["id"], self.state)
        profile = store.read(folder / "profile.json")
        store.atomic(folder / "profile.json", dict(profile, harness="opencode", exploration_timeout_s=1, timeout_s=3))
        event = {"type": "tool_use", "part": {"tool": "read", "state": {"status": "completed"}}}
        fixture = f"import time; print({json.dumps(event)!r} + '\\n' + ({json.dumps(event)!r} + '\\n') * 17, flush=True); time.sleep(20)"
        with patch("owen.engine.runtimes.start", return_value=None), \
                patch("owen.engine.harnesses.identity", return_value={}), \
                patch("owen.engine.harnesses.command", return_value=([sys.executable, "-c", fixture], {})):
            result = engine.work(task["id"], self.state)
        kinds = [e["kind"] for e in engine_events(folder)]
        self.assertIn("exploration_threshold", kinds)
        self.assertEqual(result["status"], "checkpoint")
        self.assertEqual(result["stop_reason"], "time_budget")
        self.assertGreaterEqual(result["attempts"][0]["duration_s"], 3)
        self.assertLess(result["attempts"][0]["duration_s"], 10)

    def test_questions_are_returned(self):
        def worker(p,prompt,f,c):
            (f/"worker.log").write_text('OWEN_RESULT {"summary":"Requirement unclear","questions":["Which behavior is intended?"]}\n')
            return 0,{"availability":"unavailable"}
        r=self.work(self.submit(checks=["true"]),worker)
        self.assertEqual(r["status"],"needs_input")
        self.assertTrue(r["questions"])
        self.assertFalse(list(engine.task_dir(r["id"],self.state).glob("check-*.log")))

    def test_patch_with_independent_review_checks_can_be_verified_and_applied(self):
        manual = "Compare the two frames at the same timecode."
        original = "Verify that both rails are visible."

        def worker(profile, prompt, folder, cancel):
            self.worker(profile, prompt, folder, cancel)
            report = {"summary": "Updated floor", "questions": [], "review_checks": [manual, original]}
            (folder / "worker.log").write_text("OWEN_RESULT " + json.dumps(report) + "\n")
            return 0, {"availability": "unavailable"}

        task = self.submit(review_checks=[original])
        result = self.work(task, worker)
        self.assertEqual(result["status"], "awaiting_review")
        self.assertTrue(result["checks_passed"])
        self.assertEqual(result["review_checks"], [original, manual])
        with self.assertRaisesRegex(ValueError, "--checks-verified"):
            engine.review(task["id"], "approve", "Finished the comparison", self.state)
        cli = config.ROOT / "bin/owen"
        verified = subprocess.check_output(
            [str(cli), "--state", str(self.state), "review", task["id"], "--decision", "approve",
             "--checks-verified", "--note", "Compared the original and updated frames"], timeout=10)
        self.assertTrue(json.loads(verified)["review_checks_verified"])
        self.assertTrue(engine.apply(task["id"], self.state)["applied"])

    def test_blocking_question_still_prevents_approval_even_with_a_patch(self):
        def worker(profile, prompt, folder, cancel):
            self.worker(profile, prompt, folder, cancel)
            report = {"summary": "Partial fix", "questions": ["Which camera should change?"],
                      "review_checks": "invalid optional field"}
            (folder / "worker.log").write_text("OWEN_RESULT " + json.dumps(report) + "\n")
            return 0, {"availability": "unavailable"}

        task = self.submit(review_checks=["Review the image."])
        result = self.work(task, worker)
        self.assertEqual(result["status"], "needs_input")
        self.assertTrue(result["patch_available"])
        self.assertEqual(result["questions"], ["Which camera should change?"])
        with self.assertRaises(ValueError):
            engine.review(task["id"], "approve", "No decision yet", self.state, checks_verified=True)

    def test_independent_review_cannot_bypass_a_failed_automated_check(self):
        result = self.work(self.submit(checks=["false"], review_checks=["Review the frame."]))
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["checks_passed"])

    def test_project_setup_can_be_configured_separately_and_is_inherited(self):
        engine.configure_project(self.repo, setup=["touch runtime-data"])
        engine.configure_project(self.repo, checks=["test -e runtime-data"])
        task = engine.submit(self.repo, {"goal": "Change the value"}, profile_file=self.profile,
                             root=self.state, background=False)

        def worker(profile, prompt, folder, cancel):
            self.assertTrue((folder / "workspace/runtime-data").is_file())
            self.assertIn("Owen completed the configured project setup", prompt)
            self.assertNotIn("touch runtime-data", prompt)
            return self.worker(profile, prompt, folder, cancel)

        self.assertEqual(self.work(task, worker)["status"], "awaiting_review")
        self.assertFalse((self.repo / "runtime-data").exists())

    def test_cancel_before_start(self):
        t=self.submit();engine.cancel(t["id"],self.state)
        r=self.work(t)
        self.assertEqual(r["status"],"cancelled")
        self.assertFalse(r["patch_available"])

    def test_status_accepts_a_live_worker_outside_process_permissions(self):
        task = self.submit()
        store.update(engine.task_dir(task["id"], self.state), status="waiting_for_turn", worker_pid=1234)
        with patch("owen.engine.os.kill", side_effect=PermissionError):
            self.assertEqual(engine.status(task["id"], self.state)["status"], "waiting_for_turn")

    def test_cancel_during_worker_reports_the_partial_patch(self):
        def worker(profile, prompt, folder, cancel):
            (folder / "workspace/module.py").write_text("value = 7\n")
            raise Cancelled("Task cancelled")

        result = self.work(self.submit(), worker)
        self.assertEqual(result["status"], "cancelled")
        self.assertTrue(result["patch_available"])
        self.assertEqual(result["changed_paths"], ["module.py"])
        self.assertEqual(result["failure_phase"], "running")

    def test_worker_failure_keeps_artifacts(self):
        def worker(p,prompt,f,c):
            (f/"workspace/module.py").write_text("partial work\n")
            raise Limited("budget exhausted")
        r=self.work(self.submit(),worker)
        self.assertEqual(r["status"],"failed")
        self.assertEqual(r["attempts"][0]["status"],"interrupted")
        self.assertIn("partial work",Path(r["artifacts"]["patch"]).read_text())

    def test_check_timeout_keeps_the_candidate_and_does_not_revalidate(self):
        self.profile.write_text(self.profile.read_text().replace("timeout_s=10", "timeout_s=10\ncheck_timeout_s=1"))
        task = self.submit(checks=["printf 'value = 3\\n' > module.py && exec sleep 10"])
        result = self.work(task)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_code"], "check_timeout")
        self.assertEqual(result["failure_phase"], "checking")
        self.assertFalse((engine.task_dir(task["id"], self.state) / "verify").exists())
        self.assertTrue(result["patch_available"])
        self.assertIsNone(result["checks_passed"])
        self.assertIn("+value = 3", Path(result["artifacts"]["patch"]).read_text())
        with self.assertRaises(ValueError):
            engine.apply(task["id"], self.state)
        self.assertEqual((self.repo / "module.py").read_text(), "value = 1\n")

    def test_git_failure_is_error(self):
        with self.assertRaises(RuntimeError):engine.git(self.root,"status")

    def test_worker_config_has_no_cloud_credentials(self):
        with patch.dict(os.environ,{"OPENAI_API_KEY":"secret","ANTHROPIC_API_KEY":"secret"}):
            env=harnesses.environment(self.root/"isolated")
        self.assertNotIn("OPENAI_API_KEY",env)
        self.assertNotIn("ANTHROPIC_API_KEY",env)
        self.assertEqual(env["HOME"],str(self.root/"isolated"))

    def test_local_model_health_checks_identity(self):
        from owen import runtimes
        import io
        with patch("urllib.request.urlopen",return_value=io.BytesIO(b'{"data":[{"id":"other"}]}')):
            self.assertFalse(runtimes.healthy({"base_url":"http://unused","model_spec":{"model":"wanted"}}))

    def test_output_limits_and_cancellation(self):
        with self.assertRaises(Limited):
            execute([sys.executable,"-c","print('x'*2048)"],str(self.root),os.environ,
                    self.root/"limit.log",2,max_log_bytes=1024)
        from owen.process import Cancelled
        with self.assertRaises(Cancelled):
            execute([sys.executable,"-c","import time;time.sleep(5)"],str(self.root),
                    os.environ,self.root/"cancel.log",2,cancelled=lambda:True)

    def test_production_profile_cannot_use_test_command(self):
        from owen.engine import adopt
        with self.assertRaises(ValueError):adopt(self.profile,self.root/"production.toml")

    def test_adoption_and_rollback_preserve_catalog(self):
        catalog=self.root/"models.toml"
        catalog.write_text('[models.one]\nbackend="mlx"\nmodel="/weights"\nctx=100\nport=8000\n')
        a=self.root/"a.toml";b=self.root/"b.toml";target=self.root/"production.toml"
        a.write_text('default="a"\ncatalog="models.toml"\n[profiles.a]\nmodel="one"\nharness="opencode"\n')
        b.write_text('default="b"\ncatalog="models.toml"\n[profiles.b]\nmodel="one"\nharness="qwen"\n')
        engine.adopt(a,target);engine.adopt(b,target)
        self.assertEqual(config.resolve(config=target)["name"],"b")
        engine.adopt(target.with_suffix(".previous.toml"),target)
        self.assertEqual(config.resolve(config=target)["name"],"a")

    def test_structured_usage_and_unknowns(self):
        rows=[{"part":{"type":"step-finish","id":"a","tokens":{"input":10,"output":2,"cache":{"read":3}}}}]*2
        u=harnesses.structured_usage("\n".join(map(json.dumps,rows)),"opencode")
        self.assertEqual(u["observed_input_tokens"],10)
        self.assertEqual(u["observed_cache_read_tokens"],3)
        self.assertIsNone(harnesses.structured_usage("no usage","qwen")["input_tokens"])

    def test_repeat_work_is_idempotent(self):
        t=self.submit();one=self.work(t)
        def fail(*a):raise AssertionError("must not rerun")
        two=self.work(t,fail)
        self.assertEqual(one["attempts"],two["attempts"])
        self.assertEqual(one["execution_s"],two["execution_s"])

    def test_submitted_profile_is_frozen(self):
        t=self.submit()
        self.profile.write_text("changed")
        self.assertEqual(self.work(t)["status"],"awaiting_review")

    def test_background_public_cli_contract(self):
        fixture=self.root/"worker.py"
        fixture.write_text('import sys\nfrom pathlib import Path\np=Path(sys.argv[1])\n(p/"module.py").write_text("value = 2\\n")\nprint(\'OWEN_RESULT {"summary":"Fixture completed","questions":[]}\')\n')
        self.profile.write_text('default="test"\n[profiles.test]\nmodel="fixture"\nharness="command"\nexternal_url="http://127.0.0.1:1/v1"\ncommand='+json.dumps([sys.executable,str(fixture),"{workspace}"])+'\ntimeout_s=10\n')
        req=self.root/"request.json";req.write_text(json.dumps({"goal":"Test fixture","checks":["python3 -B -c 'from module import value; assert value == 2'"]}))
        cli=config.ROOT/"bin/owen"
        p=subprocess.run([str(cli),"--state",str(self.state),"submit","--repo",str(self.repo),
                          "--request",str(req),"--profile-file",str(self.profile)],
                         capture_output=True,text=True,timeout=10)
        self.assertEqual(p.returncode,0,p.stdout+p.stderr)
        task=json.loads(p.stdout)
        p=subprocess.run([str(cli),"--state",str(self.state),"wait",task["id"],"--timeout","10"],
                         capture_output=True,text=True,timeout=15)
        self.assertEqual(json.loads(p.stdout)["status"],"awaiting_review",p.stdout+p.stderr)
        self.assertTrue(json.loads(p.stdout)["finalized"])
        self.assertIn("execution_s",json.loads(p.stdout))

    def test_project_checks_can_be_configured_once(self):
        before=engine.git(self.repo, "status", "--porcelain")
        engine.configure_project(self.repo, ["true"])
        self.assertEqual(engine.git(self.repo, "status", "--porcelain"), before)
        names = "\n".join(p.name for p in self.repo.iterdir())
        self.assertNotIn("llm-dev", names)
        self.assertNotIn("owen", names)
        task=engine.submit(self.repo,{"goal":"A goal without internals"},profile_file=self.profile,
                           root=self.state,background=False)
        self.assertEqual(self.work(task)["status"],"awaiting_review")

    def test_all_attempts_are_in_usage_total(self):
        result=engine.total_usage([
            {"usage":{"availability":"parsed","input_tokens":10,"output_tokens":5}},
            {"usage":{"availability":"parsed","input_tokens":20,"output_tokens":7}}])
        self.assertEqual(result["input_tokens"],30)
        self.assertEqual(result["output_tokens"],12)
        partial=engine.total_usage([{"usage":{"availability":"unavailable"}},
                                   {"usage":{"availability":"parsed","input_tokens":20,"output_tokens":7}}])
        self.assertIsNone(partial["input_tokens"])
        self.assertEqual(partial["observed_input_tokens"],20)

    def test_splash_native_metrics_are_not_invented(self):
        from owen import runtimes
        folder=self.root/"observation";folder.mkdir()
        (folder/"server.log").write_text("Started · request 1\nDone · request 1 · input 1,000 · cached 400 · output 20 · TTFT 0.9s · 128.0 tok/s\n")
        r=runtimes.observations(folder,{"model_spec":{"backend":"splash"}})
        self.assertEqual(r["decode_tps"],[128.0])
        self.assertEqual(r["ttft_s"],[0.9])
        self.assertTrue(r["request_coverage"]["complete"])
        self.assertEqual(r["requests"][0]["prompt_tokens"],1000)
        self.assertEqual(r["totals"],{"prompt_tokens":1000,"cached_prompt_tokens":400,
                                      "completion_tokens":20,"uncached_prompt_tokens":600})
        self.assertIsNone(runtimes.observations(folder,{"model_spec":{"backend":"external"}})["decode_tps"])

    def test_terminal_state_is_not_visible_before_final_metrics(self):
        task=self.submit()
        folder=engine.task_dir(task["id"],self.state)
        store.update(folder,status="awaiting_review",worker_pid=os.getpid(),finalized=False)
        self.assertEqual(engine.status(task["id"],self.state)["status"],"finalizing")
        store.update(folder,finalized=True)
        self.assertEqual(engine.status(task["id"],self.state)["status"],"awaiting_review")

    def test_external_profile_rejects_non_http(self):
        self.profile.write_text('default="test"\n[profiles.test]\nmodel="fixture"\nharness="command"\nexternal_url="file://localhost/private"\ncommand=["true"]\n')
        with self.assertRaises(ValueError):config.resolve(config=self.profile)

    def test_existing_runtime_requires_explicit_unmanaged_profile(self):
        from owen import runtimes
        with patch("owen.runtimes.healthy",return_value=True):
            with self.assertRaises(RuntimeError):
                runtimes.start({"harness":"opencode","manage_server":True},self.root,lambda:False)
            self.assertIsNone(runtimes.start({"harness":"opencode","manage_server":False},self.root,lambda:False))

    def test_instruction_boundaries_cannot_be_removed_by_request(self):
        def worker(p,prompt,f,c):
            result=self.worker(p,prompt,f,c)
            (f/"workspace/nested").mkdir()
            (f/"workspace/nested/AGENTS.md").write_text("New instructions")
            return result
        r=self.work(self.submit(protected_paths=[]),worker)
        self.assertEqual(r["status"],"failed")
        self.assertIn("nested/AGENTS.md",r["forbidden_paths"])

    def test_requests_cannot_override_engine_or_lab_policy(self):
        for key in ("system_prompt", "model", "harness", "instructions_file"):
            with self.assertRaises(ValueError):
                self.submit(**{key:"override"})

    # Monitor: read-only human views; they report what was observed and never invent consumption.

    def test_list_watch_waits_for_new_tasks_and_prints_each_change_once(self):
        from owen import cli

        output = StringIO()
        ticks = 0

        def tick(interval):
            nonlocal ticks
            self.assertEqual(interval, 3)
            ticks += 1
            if ticks == 2:
                self.submit(goal="New task after an idle period")
            if ticks == 4:
                raise KeyboardInterrupt

        with redirect_stdout(output), patch("owen.monitor.time.sleep", side_effect=tick):
            self.assertEqual(cli.main(["--state", str(self.state), "list", "--watch"]), 0)
        self.assertEqual(output.getvalue().count("No tasks yet"), 1)
        self.assertEqual(output.getvalue().count("New task after an idle period"), 1)
        self.assertNotIn("\x1b[", output.getvalue())

    def test_stats_and_watch_on_finished_task(self):
        from owen import monitor
        task=self.submit()
        def worker(p,prompt,f,c):
            (f/"worker.log").write_text(json.dumps({"type":"tool_use","timestamp":1_000_000,
                "part":{"tool":"edit","state":{"status":"completed","input":{"filePath":str(f/"workspace/module.py")}}}})+"\n")
            return self.worker(p,prompt,f,c)
        self.work(task,worker)
        data=monitor.stats(self.state)
        self.assertEqual(data["summary"]["tasks"],1)
        self.assertEqual(data["summary"]["checks_passed"],1)
        self.assertIsNone(data["tasks"][0]["local_tokens"])
        self.assertIsNone(data["summary"]["supervisor_tokens"])
        self.assertIn("No savings",monitor.render_stats(data))
        self.assertEqual(monitor.pick(self.state),task["id"])
        self.assertEqual(monitor.resolve(task["id"][:8],self.state),task["id"])
        waiting=self.submit()
        store.update(engine.task_dir(waiting["id"],self.state),status="waiting_for_turn")
        self.assertEqual(monitor.pick(self.state),waiting["id"])
        text,_=monitor.render(waiting["id"],self.state)
        self.assertIn("QUEUED",text)
        self.assertEqual(monitor.newest(self.state),waiting["id"])
        listing=monitor.render_list(self.state)
        self.assertIn(task["id"][:8],listing);self.assertIn("queued",listing)
        text,active=monitor.render(task["id"],self.state)
        self.assertFalse(active)
        self.assertIn("AWAITING_REVIEW",text)
        self.assertIn("not observable",text)

    def test_watch_reads_live_worker_and_server_logs(self):
        from owen import monitor
        task=self.submit()
        folder=engine.task_dir(task["id"],self.state)
        store.update(folder,status="running",attempts=[{"attempt":1,"status":"running"}])
        profile=store.read(folder/"profile.json");profile["model_spec"]["backend"]="splash"
        store.atomic(folder/"profile.json",profile)
        (folder/"server.log").write_text("Started · request 1\nDone · request 1 · input 2,000 · cached 500 · output 30 · TTFT 1.0s · 90.0 tok/s\n")
        (folder/"worker.log").write_text(json.dumps({"type":"tool_use","timestamp":1_000_000,
            "part":{"tool":"read","state":{"status":"completed","input":{"filePath":str(folder/"workspace/module.py")}}}})+"\nplain line\n")
        text,active=monitor.render(task["id"],self.state)
        self.assertTrue(active)
        self.assertIn("read   module.py",text)
        self.assertIn("plain line",text)
        self.assertIn("-- local model tokens (server-reported)",text)
        self.assertIn("prompt 2,000 (cached 500, new 1,500)  output 30",text)
        self.assertEqual(monitor.stats(self.state)["summary"]["local_tokens"]["uncached_prompt_tokens"],1500)

    # The same token line for tasks on the shared managed server: exclusive spans show
    # figures, concurrent tasks make them ambiguous, and anything else shows a reason.

    def shared_runtime_fixture(self,port=9999):
        """A shared managed server log directory; task profiles then point at its port."""
        from owen import runtimes
        runtime=self.root/"shared-runtime"/str(port);runtime.mkdir(parents=True)
        environ=patch.dict(os.environ,{"OWEN_RUNTIME_DIR":str(self.root/"shared-runtime")})
        environ.start();self.addCleanup(environ.stop)
        return runtimes,runtime

    def to_shared_profile(self,folder,port=9999):
        profile=store.read(folder/"profile.json")
        profile["model_spec"]["backend"]="splash"
        profile["model_spec"]["port"]=port
        store.atomic(folder/"profile.json",profile)

    def splash_log(self,runtime,count,prompt=1000,cached=400,out=20):
        with (runtime/"server.log").open("a") as stream:
            for n in range(1,count+1):
                stream.write(f"Started · request {n}\n")
                stream.write(f"Done · request {n} · input {prompt:,} · cached {cached:,}"
                             f" · output {out} · TTFT 0.9s · 128.0 tok/s\n")

    def test_watch_shows_shared_server_metrics_scoped_to_the_task(self):
        from owen import monitor
        task=self.submit()
        folder=engine.task_dir(task["id"],self.state)
        runtimes,runtime=self.shared_runtime_fixture()
        self.to_shared_profile(folder)
        runtimes._mark_usage(runtime,folder)
        self.splash_log(runtime,2)
        runtimes._close_span(runtime,runtimes._usage_path(runtime,folder))
        text,_=monitor.render(task["id"],self.state)
        self.assertIn("-- local model tokens (server-reported)",text)
        self.assertIn("requests 2  prompt 2,000 (cached 800, new 1,200)  output 40  last 128.0 tok/s",text)
        self.assertNotIn("not observable",text)
        self.assertEqual(monitor.stats(self.state)["summary"]["local_tokens"]["uncached_prompt_tokens"],1200)

    def test_watch_shows_ambiguous_shared_metrics_and_names_concurrent_tasks(self):
        from owen import monitor
        a=self.submit();b=self.submit()
        a_dir=engine.task_dir(a["id"],self.state);b_dir=engine.task_dir(b["id"],self.state)
        runtimes,runtime=self.shared_runtime_fixture()
        self.to_shared_profile(a_dir);self.to_shared_profile(b_dir)
        runtimes._mark_usage(runtime,a_dir)
        self.splash_log(runtime,1)
        runtimes._mark_usage(runtime,b_dir)  # while a still holds the server: they overlap
        self.splash_log(runtime,1)
        runtimes._close_span(runtime,runtimes._usage_path(runtime,b_dir))
        for task,other in ((a,b),(b,a)):
            text,_=monitor.render(task["id"],self.state)
            self.assertIn("-- local model tokens (ambiguous on the shared server)",text)
            self.assertIn(other["id"][:8],text)  # the concurrent task is named
            self.assertNotIn("prompt 1,000",text)  # no mixed totals presented as this task's own
            self.assertNotIn("not observable",text)
        self.assertIsNone(monitor.stats(self.state)["summary"]["local_tokens"])

    def test_watch_shows_the_reason_when_shared_metrics_are_unavailable(self):
        from owen import monitor
        task=self.submit()
        folder=engine.task_dir(task["id"],self.state)
        runtimes,runtime=self.shared_runtime_fixture()
        self.to_shared_profile(folder)
        self.splash_log(runtime,2)  # a shared log this task never recorded a span on
        text,_=monitor.render(task["id"],self.state)
        self.assertIn("-- local model tokens",text)
        self.assertIn("did not record a span",text)  # the reason, not the old fixed message
        self.assertNotIn("not observable",text)
        # A span that no longer fits the (truncated) shared log reports its own reason.
        runtimes._mark_usage(runtime,folder)
        self.splash_log(runtime,1)
        runtimes._close_span(runtime,runtimes._usage_path(runtime,folder))
        (runtime/"server.log").write_text("Started · request 1\n")
        text,_=monitor.render(task["id"],self.state)
        self.assertIn("no longer fit",text)
        self.assertNotIn("not observable",text)

    # Frontier attribution from local transcripts.
    def transcript(self, name, rows):
        path=self.root/"transcripts"/name;path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text("".join(json.dumps(r)+"\n" for r in rows))
        return path

    def claude_reply(self, mid, text, read, out=10):
        return {"type":"assistant","timestamp":"2026-12-05T10:00:00Z","message":{"id":mid,"content":[{"type":"text","text":text}],
                "usage":{"input_tokens":1,"cache_read_input_tokens":read,"cache_creation_input_tokens":5,"output_tokens":out}}}

    def test_frontier_window_claude_and_review(self):
        from owen import frontier, monitor
        a=self.submit();b=self.submit()
        self.transcript("proj/s.jsonl",[
            {"type":"user","message":{"content":"earlier unrelated work"}},
            self.claude_reply("m0","unrelated",999),
            {"type":"user","message":{"content":"please delegate both"}},
            self.claude_reply("m1","writing requests",100),
            self.claude_reply("m1","writing requests",100),   # streamed duplicate: counted once
            {"type":"user","message":{"content":[{"type":"tool_result","content":a["id"]+" "+b["id"]}]}},
            self.claude_reply("m2","waiting "+a["id"],200),
            self.claude_reply("m3","review "+b["id"],300),
            self.claude_reply("m4","later work",5000)])
        r=frontier.attribute([a,b])
        self.assertEqual(r[a["id"]]["responses"],2)          # m1, m2
        self.assertEqual(r[a["id"]]["cache_read_tokens"],300)
        self.assertEqual(r[b["id"]]["cache_read_tokens"],600) # m1, m2, m3
        self.assertEqual(r[a["id"]]["shared_with"],[b["id"]])
        self.assertEqual(frontier.summary(r.values())["cache_read_tokens"],600)
        self.work(a)
        reviewed=engine.review(a["id"],"approve","ok",self.state)
        self.assertEqual(reviewed["supervisor_usage"]["availability"],"attributed")
        data=monitor.stats(self.state)
        self.assertEqual(data["summary"]["supervisor_tokens"]["responses"],3)
        self.assertIn("frontier (2 tasks",monitor.render_stats(data))

    def test_frontier_codex_and_unavailable(self):
        from owen import frontier
        a=self.submit();c=self.submit()
        rec=lambda rid,inp,cached,out:{"type":"token_usage_record","timestamp":"2026-12-05T10:00:00Z","payload":{
            "response_id":rid,"usage":{"input_tokens":inp,"cached_input_tokens":cached,"output_tokens":out}}}
        self.transcript("2026/12/05/rollout-x.jsonl",[
            {"type":"event_msg","payload":{"type":"task_started"}},
            rec("r1",1000,800,20),
            {"type":"response_item","payload":{"type":"function_call_output","output":a["id"]}},
            rec("r2",1100,1000,30)])
        r=frontier.attribute([a,c])
        self.assertEqual(r[a["id"]]["provider"],"codex")
        self.assertEqual(r[a["id"]]["input_tokens"],200)
        self.assertEqual(r[a["id"]]["cache_read_tokens"],800)
        self.assertEqual(r[c["id"]]["availability"],"unavailable")

