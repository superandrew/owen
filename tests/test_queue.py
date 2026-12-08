"""Queue checks: Owen runs one task at a time, in arrival order, regular tasks before waiting experiments.

Subprocess fixtures stand in for the model; no GPU is involved."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

FIXTURE = '''
from pathlib import Path
import json
import os
import sys
import time

timeline, request, workspace = sys.argv[1:4]
label, _, barrier = json.loads(Path(request).read_text())["goal"].partition("|")
def note(state):
    fd = os.open(timeline, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    try:
        os.write(fd, f"{state} {label}\\n".encode())
    finally:
        os.close(fd)
note("start")
deadline = time.monotonic() + 25
while barrier and not Path(barrier).exists():
    assert time.monotonic() < deadline
    time.sleep(0.03)
(Path(workspace) / "value.py").write_text("value = 2\\n")
print("OWEN_RESULT", json.dumps({"summary": "Fixture edit", "questions": []}))
time.sleep(0.1)
note("end")
'''


def verify_queue(entry):
    with tempfile.TemporaryDirectory(prefix='owen-queue-verify-') as name:
        root = Path(name)
        repo, cfg, state = root / 'source', root / 'config', root / 'state'
        repo.mkdir()
        cfg.mkdir()
        timeline, release, job = root / 'timeline', root / 'release', root / 'fixture.py'
        job.write_text(textwrap.dedent(FIXTURE))
        profile = ('default="fixture"\n[profiles.fixture]\nmodel="fixture"\nharness="command"\n'
                   'external_url="http://127.0.0.1:1/v1"\ntimeout_s=30\ncommand='
                   + json.dumps([sys.executable, str(job), str(timeline), '{request}', '{workspace}']) + '\n')
        experiment = root / 'experiment.toml'
        experiment.write_text(profile)
        env = dict(os.environ, OWEN_CONFIG_DIR=str(cfg), OWEN_QUEUE_LOCK=str(root / 'queue.lock'),
                   OWEN_STATE_DIR=str(state), OWEN_TRANSCRIPTS=str(root / 'transcripts'))
        procs = []

        def git(*args):
            return subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null', '-C', str(repo), *args], text=True)

        def cli(*args):
            return [str(entry), '--state', str(state), *map(str, args)]

        def call(*args, deadline=25):
            process = subprocess.run(cli(*args), env=env, capture_output=True, text=True, timeout=deadline)
            if process.returncode and not (args[0] == 'status' and process.returncode == 1):
                raise RuntimeError(f'{args}: {process.stdout} {process.stderr}')
            return json.loads(process.stdout)

        def rows():
            return timeline.read_text().splitlines() if timeline.exists() else []

        def until(check, timeout=15):
            deadline = time.monotonic() + timeout
            last = None
            while time.monotonic() < deadline:
                last = check()
                if last:
                    return last
                time.sleep(0.06)
            raise AssertionError(f'Condition not reached. Timeline: {rows()}, last: {last!r}')

        def task(label, barrier='', sync=False):
            request = root / f'{label}.json'
            request.write_text(json.dumps({'goal': f'{label}|{barrier}', 'checks': ['git diff --check']}))
            args = ['run' if sync else 'submit', '--repo', repo, '--request', request, '--profile-file', experiment]
            if sync:
                process = subprocess.Popen(cli(*args), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                procs.append(process)
                return process
            return call(*args)['id']

        def waiting(task_id):
            until(lambda: call('status', task_id)['status'] == 'waiting_for_turn')

        def final(task_id):
            value = call('status', task_id)
            return value['status'] if value.get('finalized') else None

        git('init', '-q')
        (repo / 'value.py').write_text('value = 1\n')
        git('add', 'value.py')
        git('-c', 'user.name=Queue Fixture', '-c', 'user.email=queue@local', 'commit', '-qm', 'Seed')
        try:
            holder = task('holder', barrier=release)
            until(lambda: 'start holder' in rows())
            first = task('first')
            waiting(first)
            discarded = task('cancelled')
            waiting(discarded)
            call('cancel', discarded)
            second = task('second')
            waiting(second)
            lab_sync = task('sync', sync=True)
            time.sleep(0.3)
            assert rows() == ['start holder'], rows()
            release.touch()
            out, err = lab_sync.communicate(timeout=40)
            assert lab_sync.returncode == 0, (out, err)
            assert json.loads(out)['status'] == 'awaiting_review', out
            for task_id in (holder, first, second):
                assert until(lambda: final(task_id), timeout=30) == 'awaiting_review'
            assert until(lambda: final(discarded)) == 'cancelled'
            expected = ['start holder', 'end holder', 'start first', 'end first', 'start second', 'end second',
                        'start sync', 'end sync']
            assert rows() == expected, rows()
        finally:
            release.touch(exist_ok=True)
            for process in procs:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.communicate(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate()


ROOT = Path(__file__).resolve().parents[1]
WAITER = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from owen import queue
slot, label, experimental, timeline = Path(sys.argv[2]), sys.argv[3], sys.argv[4] == "1", sys.argv[5]
handle = queue.acquire(slot, label, experimental, lambda: False)
with open(timeline, "a") as stream:
    stream.write(label + "\\n")
handle.close()
"""


class QueueTests(unittest.TestCase):
    def test_one_task_at_a_time_in_arrival_order(self):
        verify_queue(ROOT / "bin/owen")

    def test_regular_tasks_go_ahead_of_waiting_experiments(self):
        from owen import queue
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            slot, timeline = root / "queue.lock", root / "timeline"
            holder = queue.acquire(slot, "holder", False, lambda: False)
            procs = []
            try:
                for label, experimental in (("lab-1", "1"), ("regular-1", "0"), ("lab-2", "1"), ("regular-2", "0")):
                    procs.append(subprocess.Popen([sys.executable, "-B", "-c", WAITER, str(ROOT), str(slot), label,
                                                   experimental, str(timeline)]))
                    ticket = slot.with_name(slot.name + ".queue") / "tickets" / f"{label}.json"
                    deadline = time.monotonic() + 10
                    while not ticket.exists():
                        self.assertLess(time.monotonic(), deadline, label)
                        time.sleep(0.03)
                self.assertFalse(timeline.exists())
            finally:
                holder.close()
            for proc in procs:
                self.assertEqual(proc.wait(timeout=20), 0)
            self.assertEqual(timeline.read_text().split(), ["regular-1", "regular-2", "lab-1", "lab-2"])


if __name__ == "__main__":
    unittest.main()
