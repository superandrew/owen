"""Queue checks: Owen runs up to max_concurrent_tasks tasks at once (one by default), in priority
order — regular tasks before waiting experiments, first-in first-out within each class — a
cancelled or dead task leaves no ticket or slot behind, the limit is one global value from the
active production profile (an experimental profile can never raise it), and a slot whose holder
died stays taken until its worker child exits or is stopped.

Subprocess fixtures stand in for the model; no GPU is involved."""
import json
import os
import signal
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
# The worker runs inside the OS sandbox: the only writable place is its own task folder,
# so each task keeps its timeline there and the test merges them by timestamp.
timeline = Path(workspace).parent / "timeline"
def note(state):
    fd = os.open(timeline, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    try:
        os.write(fd, f"{time.monotonic():.6f} {state} {label}\\n".encode())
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


def merged_rows(state):
    """Every task's sandbox-written timeline, merged into one globally ordered sequence."""
    entries = []
    for path in Path(state).glob("tasks/*/timeline"):
        for line in path.read_text().splitlines():
            stamp, _, rest = line.partition(" ")
            entries.append((float(stamp), rest))
    return [rest for _, rest in sorted(entries)]


def fixture_profile(limit=None):
    """A command-harness fixture profile; limit None leaves max_concurrent_tasks unset (default 1)."""
    return ('default="fixture"\n[profiles.fixture]\nmodel="fixture"\nharness="command"\n'
            'external_url="http://127.0.0.1:1/v1"\n'
            + (f"max_concurrent_tasks={limit}\n" if limit is not None else "")
            + "timeout_s=30\ncommand="
            + json.dumps([sys.executable, "__JOB__", "__TIMELINE__", "{request}", "{workspace}"]) + "\n")


def verify_queue(entry):
    with tempfile.TemporaryDirectory(prefix='owen-queue-verify-') as name:
        root = Path(name)
        repo, cfg, state = root / 'source', root / 'config', root / 'state'
        repo.mkdir()
        cfg.mkdir()
        timeline, release, job = root / 'timeline', root / 'release', root / 'fixture.py'
        job.write_text(textwrap.dedent(FIXTURE))
        # No production profile is configured: the limit falls back to one, as before.
        experiment = root / 'experiment.toml'
        experiment.write_text(fixture_profile().replace('__JOB__', str(job)).replace('__TIMELINE__', str(timeline)))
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
            return merged_rows(state)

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


def verify_concurrent_queue(entry):
    """With the production profile at max_concurrent_tasks=3, three tasks run at once and the
    fourth waits until one of them ends.

    The tasks' own experimental profile leaves the limit unset (its default 1), so the three
    running tasks prove the limit comes from the production profile. A waiting task cancelled
    before its turn leaves no ticket or slot behind."""
    with tempfile.TemporaryDirectory(prefix='owen-queue-n3-') as name:
        root = Path(name)
        repo, cfg, state = root / 'source', root / 'config', root / 'state'
        repo.mkdir()
        cfg.mkdir()
        timeline, release, job = root / 'timeline', root / 'release', root / 'fixture.py'
        job.write_text(textwrap.dedent(FIXTURE))
        (cfg / 'profiles.toml').write_text(fixture_profile(3).replace('__JOB__', str(job)).replace('__TIMELINE__', str(timeline)))
        experiment = root / 'experiment.toml'
        experiment.write_text(fixture_profile().replace('__JOB__', str(job)).replace('__TIMELINE__', str(timeline)))
        env = dict(os.environ, OWEN_CONFIG_DIR=str(cfg), OWEN_QUEUE_LOCK=str(root / 'queue.lock'),
                   OWEN_STATE_DIR=str(state), OWEN_TRANSCRIPTS=str(root / 'transcripts'))
        queue_dir = root / 'queue.lock.queue'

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
            return merged_rows(state)

        def until(check, timeout=15):
            deadline = time.monotonic() + timeout
            last = None
            while time.monotonic() < deadline:
                last = check()
                if last:
                    return last
                time.sleep(0.06)
            raise AssertionError(f'Condition not reached. Timeline: {rows()}, last: {last!r}')

        def task(label, barrier=''):
            request = root / f'{label}.json'
            request.write_text(json.dumps({'goal': f'{label}|{barrier}', 'checks': ['git diff --check']}))
            return call('submit', '--repo', repo, '--request', request, '--profile-file', experiment)['id']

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
            # Three barrier tasks fill the slots and block; a fourth waits for one to end.
            running = [task(label, barrier=release) for label in ('a', 'b', 'c')]
            until(lambda: len({line.split()[1] for line in rows() if line.startswith('start ')}) == 3)
            fourth = task('d')
            waiting(fourth)
            fifth = task('e')
            waiting(fifth)
            call('cancel', fifth)
            until(lambda: final(fifth) == 'cancelled')
            time.sleep(0.3)
            assert len([line for line in rows() if line.startswith('start ')]) == 3, rows()
            release.touch()
            for task_id in [*running, fourth]:
                assert until(lambda: final(task_id), timeout=40) == 'awaiting_review'
            lines = rows()
            assert 'start e' not in lines, lines
            # The fourth starts only once one of the three has fully ended (its slot freed).
            assert lines.index('start d') > min(i for i, line in enumerate(lines) if line.startswith('end ')), lines
            # No ticket or slot is left behind.
            assert until(lambda: not any(queue_dir.glob('tickets/*.json'))
                         and not any(queue_dir.glob('running/*.json'))), rows()
        finally:
            release.touch(exist_ok=True)


def verify_production_limit(entry):
    """The limit is one global value from the production profile.

    With a production limit of 1 and a regular task running, an experimental task whose own
    profile says max_concurrent_tasks=3 still waits for the free slot."""
    with tempfile.TemporaryDirectory(prefix='owen-queue-prod-') as name:
        root = Path(name)
        repo, cfg, state = root / 'source', root / 'config', root / 'state'
        repo.mkdir()
        cfg.mkdir()
        timeline, release, job = root / 'timeline', root / 'release', root / 'fixture.py'
        job.write_text(textwrap.dedent(FIXTURE))
        # Production: no max_concurrent_tasks, so the limit is the default 1.
        (cfg / 'profiles.toml').write_text(fixture_profile().replace('__JOB__', str(job)).replace('__TIMELINE__', str(timeline)))
        experiment = root / 'experiment.toml'
        experiment.write_text(fixture_profile(3).replace('__JOB__', str(job)).replace('__TIMELINE__', str(timeline)))
        env = dict(os.environ, OWEN_CONFIG_DIR=str(cfg), OWEN_QUEUE_LOCK=str(root / 'queue.lock'),
                   OWEN_STATE_DIR=str(state), OWEN_TRANSCRIPTS=str(root / 'transcripts'))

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
            return merged_rows(state)

        def until(check, timeout=15):
            deadline = time.monotonic() + timeout
            last = None
            while time.monotonic() < deadline:
                last = check()
                if last:
                    return last
                time.sleep(0.06)
            raise AssertionError(f'Condition not reached. Timeline: {rows()}, last: {last!r}')

        def task(label, barrier=''):
            request = root / f'{label}.json'
            request.write_text(json.dumps({'goal': f'{label}|{barrier}', 'checks': ['git diff --check']}))
            return call('submit', '--repo', repo, '--request', request, '--profile-file', experiment)['id']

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
            runner = task('runner', barrier=release)
            until(lambda: 'start runner' in rows())
            greedy = task('greedy')  # its own profile asks for 3 concurrent tasks
            waiting(greedy)
            time.sleep(0.4)
            assert rows() == ['start runner'], rows()
            release.touch()
            assert until(lambda: final(runner), timeout=40) == 'awaiting_review'
            assert until(lambda: final(greedy), timeout=40) == 'awaiting_review'
            assert rows() == ['start runner', 'end runner', 'start greedy', 'end greedy'], rows()
        finally:
            release.touch(exist_ok=True)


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

# A queue worker with an explicit slot limit: it takes a slot when its turn comes, records the
# start, optionally holds the slot until the release file appears, and reports cancellation.
WORKER = """
import sys
import time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from owen import queue
from owen.process import Cancelled
slot, label = Path(sys.argv[2]), sys.argv[3]
experimental, limit = sys.argv[4] == "1", int(sys.argv[5])
timeline, release = Path(sys.argv[6]), Path(sys.argv[7])
hold, cancel = sys.argv[8] == "1", Path(sys.argv[9])
def note(state):
    with open(timeline, "a") as stream:
        stream.write(state + " " + label + "\\n")
try:
    handle = queue.acquire(slot, label, experimental, lambda: cancel.exists(), limit)
except Cancelled:
    note("cancelled")
    sys.exit(0)
note("start")
if hold:
    deadline = time.monotonic() + 60
    while not release.exists():
        assert time.monotonic() < deadline
        time.sleep(0.03)
handle.close()
note("end")
"""

# A long-lived worker child, like the harness of a real task: it runs until the release file
# appears, recording when it starts and ends.
CHILD = """
import sys
import time
from pathlib import Path
timeline, label, release = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
def note(state):
    with open(timeline, "a") as stream:
        stream.write(state + " " + label + "\\n")
note("child-start")
deadline = time.monotonic() + 30
while not release.exists():
    assert time.monotonic() < deadline
    time.sleep(0.03)
note("child-end")
"""

# A slot holder that runs a tracked worker child (through process.execute with its lease) and
# then waits to be killed: this is the dead-holder-with-live-child scenario.
HOLDER = """
import sys
import time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from owen import process, queue
root, slot, label, timeline, child_code = Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], Path(sys.argv[5]), sys.argv[6]
handle = queue.acquire(slot, label, False, lambda: False, 1)
process.execute([sys.executable, "-B", "-c", child_code, str(timeline), label, str(root / "release")],
                str(root), {}, root / ("holder-" + label + ".log"), 60, lease=handle.path)
while True:
    time.sleep(0.05)
"""


# A waiter that only sweeps: it takes the scheduler lock and runs the queue's sweep pass in a
# loop until its deadline, hammering the same lease files the releaser gives back.
SWEEPER = """
import sys
import time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from owen import queue, store
directory, seconds = Path(sys.argv[2]), float(sys.argv[3])
deadline = time.monotonic() + seconds
while time.monotonic() < deadline:
    with store.lock(directory / "scheduler.lock"):
        queue._sweep(directory)
"""

# A task that repeatedly takes a slot and gives it straight back, until its deadline.
RELEASER = """
import sys
import time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from owen import queue
slot, label, seconds = Path(sys.argv[2]), sys.argv[3], float(sys.argv[4])
deadline = time.monotonic() + seconds
count = 0
while time.monotonic() < deadline:
    handle = queue.acquire(slot, f"{label}-{count}", False, lambda: False, 1)
    handle.close()
    count += 1
print(count)
"""


def ticket_path(slot, label):
    return slot.with_name(slot.name + ".queue") / "tickets" / f"{label}.json"


def launch_worker(root, slot, label, timeline, release, limit=3, experimental=False, hold=True):
    # argv[1] is the repository root the worker imports owen from; root only holds the cancel file.
    return subprocess.Popen([sys.executable, "-B", "-c", WORKER, str(ROOT), str(slot), label,
                             "1" if experimental else "0", str(limit), str(timeline), str(release),
                             "1" if hold else "0", str(root / f"cancel-{label}")])


def wait_ticket(test, slot, label):
    path = ticket_path(slot, label)
    deadline = time.monotonic() + 10
    while not path.exists():
        test.assertLess(time.monotonic(), deadline, label)
        time.sleep(0.03)


def wait_lines(test, path, expected, timeout=15):
    deadline = time.monotonic() + timeout
    lines = []
    while time.monotonic() < deadline:
        lines = path.read_text().splitlines() if path.exists() else []
        if lines == expected:
            return lines
        time.sleep(0.05)
    test.fail(f"timeline {expected!r} not reached, last: {lines!r}")


def wait_contains(test, path, expected, timeout=15):
    deadline = time.monotonic() + timeout
    lines = []
    while time.monotonic() < deadline:
        lines = path.read_text().splitlines() if path.exists() else []
        if expected in lines:
            return lines
        time.sleep(0.05)
    test.fail(f"timeline {expected!r} not reached, last: {lines!r}")


def launch_holder(root, slot, label, timeline):
    return subprocess.Popen([sys.executable, "-B", "-c", HOLDER, str(ROOT), str(root), str(slot), label,
                             str(timeline), CHILD])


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

    def test_three_tasks_run_at_once_and_waiting_tasks_keep_their_order(self):
        from owen import queue
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            slot, timeline, release = root / "queue.lock", root / "timeline", root / "release"
            queue_dir = slot.with_name(slot.name + ".queue")
            # Three slots are filled; waiters keep their place until a slot frees.
            holders = [queue.acquire(slot, f"holder-{i}", False, lambda: False, 3) for i in range(3)]
            procs = []
            try:
                order = [("r-0", False), ("r-1", False), ("x-0", True), ("x-1", True)]
                for label, experimental in order:
                    procs.append(launch_worker(root, slot, label, timeline, release,
                                               experimental=experimental))
                    wait_ticket(self, slot, label)
                time.sleep(0.5)
                self.assertFalse(timeline.exists(), "no task may start while three slots are busy")
                for index in range(3):
                    holders[index].close()
                    # Each freed slot lets exactly the highest-priority waiter in, in order.
                    expected = [f"start {label}" for label, _ in order[:index + 1]]
                    wait_lines(self, timeline, expected)
                    time.sleep(0.4)
                    self.assertEqual(timeline.read_text().splitlines(), expected)
                release.touch()
                for proc in procs:
                    self.assertEqual(proc.wait(timeout=30), 0)
                lines = timeline.read_text().splitlines()
                self.assertEqual(lines[:3], ["start r-0", "start r-1", "start x-0"])
                self.assertIn("start x-1", lines)
                self.assertEqual(sorted(lines), sorted([f"{state} {label}" for label, _ in order
                                                        for state in ("start", "end")]))
                self.assertFalse(list((queue_dir / "tickets").glob("*.json")))
                self.assertFalse(list((queue_dir / "running").glob("*.json")))
            finally:
                release.touch(exist_ok=True)
                for proc in procs:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                for holder in holders:
                    holder.close()

    def test_cancelled_waiter_leaves_no_ticket_or_slot(self):
        from owen import queue
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            slot, timeline, release = root / "queue.lock", root / "timeline", root / "release"
            queue_dir = slot.with_name(slot.name + ".queue")
            holders = [queue.acquire(slot, f"holder-{i}", False, lambda: False, 3) for i in range(3)]
            procs = []
            try:
                for label in ("kept", "dropped"):
                    procs.append(launch_worker(root, slot, label, timeline, release))
                    wait_ticket(self, slot, label)
                (root / "cancel-dropped").touch()
                deadline = time.monotonic() + 10
                while ticket_path(slot, "dropped").exists():
                    self.assertLess(time.monotonic(), deadline, "dropped ticket")
                    time.sleep(0.03)
                release.touch()
                for holder in holders:
                    holder.close()
                for proc in procs:
                    self.assertEqual(proc.wait(timeout=30), 0)
                lines = timeline.read_text().splitlines()
                self.assertIn("cancelled dropped", lines)
                self.assertIn("start kept", lines)
                self.assertNotIn("start dropped", lines)
                self.assertFalse(list((queue_dir / "tickets").glob("*.json")))
                self.assertFalse(list((queue_dir / "running").glob("*.json")))
            finally:
                release.touch(exist_ok=True)
                for proc in procs:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                for holder in holders:
                    holder.close()

    def test_dead_worker_releases_its_slot_and_dead_waiter_leaves_no_ticket(self):
        from owen import queue
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            slot, timeline, release = root / "queue.lock", root / "timeline", root / "release"
            queue_dir = slot.with_name(slot.name + ".queue")
            holders = [queue.acquire(slot, f"holder-{i}", False, lambda: False, 2) for i in range(2)]
            procs = {}
            try:
                # Two slots busy: run-0 takes the free one at once, the rest wait.
                procs["run-0"] = launch_worker(root, slot, "run-0", timeline, release)
                wait_lines(self, timeline, ["start run-0"])
                for label in ("wait-1", "wait-2", "watch-3"):
                    procs[label] = launch_worker(root, slot, label, timeline, release)
                    wait_ticket(self, slot, label)
                time.sleep(0.4)
                self.assertEqual(timeline.read_text().splitlines(), ["start run-0"])
                # A killed running task leaves no slot: the next waiter takes it.
                procs["run-0"].kill()
                procs["run-0"].wait(timeout=5)
                wait_lines(self, timeline, ["start run-0", "start wait-1"])
                self.assertFalse((queue_dir / "running" / "run-0.json").exists())
                # A killed waiting task leaves no ticket; watch-3 sweeps it and keeps its place.
                procs["wait-2"].kill()
                procs["wait-2"].wait(timeout=5)
                deadline = time.monotonic() + 10
                while ticket_path(slot, "wait-2").exists():
                    self.assertLess(time.monotonic(), deadline, "wait-2 ticket")
                    time.sleep(0.03)
                # Killing the running task again lets the last waiter in.
                procs["wait-1"].kill()
                procs["wait-1"].wait(timeout=5)
                wait_lines(self, timeline, ["start run-0", "start wait-1", "start watch-3"])
                self.assertFalse((queue_dir / "running" / "wait-1.json").exists())
                self.assertNotIn("start wait-2", timeline.read_text().splitlines())
                release.touch()
                for holder in holders:
                    holder.close()
                self.assertEqual(procs["watch-3"].wait(timeout=30), 0)
                self.assertFalse(list((queue_dir / "tickets").glob("*.json")))
                self.assertFalse(list((queue_dir / "running").glob("*.json")))
            finally:
                release.touch(exist_ok=True)
                for proc in procs.values():
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                for holder in holders:
                    holder.close()

    def test_dead_holder_keeps_its_slot_until_its_child_exits(self):
        """A slot holder killed while its worker child runs keeps the slot taken until the
        child exits on its own; only then does the next task start."""
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            slot, timeline, release = root / "queue.lock", root / "timeline", root / "release"
            queue_dir = slot.with_name(slot.name + ".queue")
            lease = queue_dir / "running" / "holder.json"
            holder = launch_holder(root, slot, "holder", timeline)
            procs = []
            try:
                wait_contains(self, timeline, "child-start holder")
                entry = json.loads(lease.read_text())
                self.assertEqual(entry["pid"], holder.pid)
                self.assertTrue(entry["children"], "the running child must be tracked in the lease")
                holder.kill()
                holder.wait(timeout=5)
                procs.append(launch_worker(root, slot, "waiter", timeline, release, limit=1, hold=False))
                time.sleep(0.6)
                self.assertNotIn("start waiter", timeline.read_text().splitlines(),
                                 "the slot must stay taken while the child runs")
                self.assertTrue(lease.exists(), "the slot record must stay while the child runs")
                release.touch()
                wait_contains(self, timeline, "child-end holder")
                wait_contains(self, timeline, "start waiter")
                self.assertEqual(procs[-1].wait(timeout=15), 0)
                self.assertFalse(list((queue_dir / "tickets").glob("*.json")))
                self.assertFalse(list((queue_dir / "running").glob("*.json")))
            finally:
                release.touch(exist_ok=True)
                for proc in [holder, *procs]:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)

    def test_stopping_the_child_of_a_dead_holder_frees_its_slot(self):
        """Stopping the live child of a dead holder frees the slot just like exiting does."""
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            slot, timeline, release = root / "queue.lock", root / "timeline", root / "release"
            queue_dir = slot.with_name(slot.name + ".queue")
            lease = queue_dir / "running" / "holder.json"
            holder = launch_holder(root, slot, "holder", timeline)
            procs = []
            try:
                wait_contains(self, timeline, "child-start holder")
                entry = json.loads(lease.read_text())
                self.assertTrue(entry["children"])
                holder.kill()
                holder.wait(timeout=5)
                procs.append(launch_worker(root, slot, "waiter", timeline, release, limit=1, hold=False))
                time.sleep(0.6)
                self.assertNotIn("start waiter", timeline.read_text().splitlines())
                os.kill(entry["children"][0], signal.SIGKILL)
                wait_contains(self, timeline, "start waiter")
                self.assertNotIn("child-end holder", timeline.read_text().splitlines(),
                                 "the child was stopped, it did not finish")
                self.assertEqual(procs[-1].wait(timeout=15), 0)
                self.assertFalse(list((queue_dir / "tickets").glob("*.json")))
                self.assertFalse(list((queue_dir / "running").glob("*.json")))
            finally:
                release.touch(exist_ok=True)
                for proc in [holder, *procs]:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)

    def test_release_between_listing_and_reading_a_lease_never_breaks_a_waiter(self):
        """A slot given back between a sweep listing the leases and reading one is freed.

        The sweep must not crash, must not leave an empty or partial record behind (the old
        lock helper created the vanished file empty, so the waiter died on an empty JSON and
        the slot stayed counted as taken forever), and the queue must admit the next task."""
        from owen import queue, store
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            slot = root / "queue.lock"
            queue_dir = slot.with_name(slot.name + ".queue")
            holder = queue.acquire(slot, "holder", False, lambda: False, 1)
            original_glob = Path.glob

            def release_between_list_and_read(self, pattern):
                listed = list(original_glob(self, pattern))
                if listed and self.name == "running":
                    holder.close()  # the slot is given back at exactly this moment
                return listed

            Path.glob = release_between_list_and_read
            try:
                with store.lock(queue_dir / "scheduler.lock"):
                    queue._sweep(queue_dir)
            finally:
                Path.glob = original_glob
            self.assertFalse(list((queue_dir / "running").glob("*.json")),
                             "a released slot leaves no empty or partial record behind")

            # A record whose lock is gone and whose content is unreadable counts as freed.
            stale = queue._lease(queue_dir, "stale")
            stale.write_text("{ truncated")
            with store.lock(queue_dir / "scheduler.lock"):
                queue._sweep(queue_dir)
            self.assertFalse(stale.exists())

            # A live holder keeps its slot even while its record cannot be read; the queue
            # still admits it after the race above.
            deadline = time.monotonic() + 10
            keeper = queue.acquire(slot, "keeper", False,
                                   lambda: time.monotonic() > deadline, 1)
            try:
                keeper.path.write_text("{ not json")
                with store.lock(queue_dir / "scheduler.lock"):
                    queue._sweep(queue_dir)
                self.assertTrue(keeper.path.exists(), "a live holder keeps its slot")
            finally:
                keeper.close()
            self.assertFalse(list((queue_dir / "running").glob("*.json")))

    def test_repeated_releases_while_waiters_sweep_stay_safe(self):
        """Slots given back while several waiter processes sweep never crash them and never
        wedge the queue: every process exits cleanly and no record is left behind."""
        from owen import queue, store
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            slot = root / "queue.lock"
            queue_dir = slot.with_name(slot.name + ".queue")
            seconds = "3"
            sweepers = [subprocess.Popen([sys.executable, "-B", "-c", SWEEPER, str(ROOT),
                                          str(queue_dir), seconds], stderr=subprocess.PIPE)
                        for _ in range(3)]
            releaser = subprocess.Popen([sys.executable, "-B", "-c", RELEASER, str(ROOT),
                                         str(slot), "rel", seconds],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                out, err = releaser.communicate(timeout=30)
                self.assertEqual(releaser.returncode, 0, err)
                self.assertGreaterEqual(int(out), 20, "the releaser must exercise many rounds")
                for sweeper in sweepers:
                    sweper_err = sweeper.communicate(timeout=15)[1]
                    self.assertEqual(sweeper.returncode, 0, sweper_err.decode())
            finally:
                for process in [*sweepers, releaser]:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=5)
            with store.lock(queue_dir / "scheduler.lock"):
                queue._sweep(queue_dir)
            self.assertFalse(list((queue_dir / "running").glob("*.json")),
                             "no slot stays counted as taken after its holder gave it back")
            self.assertFalse(list((queue_dir / "tickets").glob("*.json")))

    def test_limit_is_one_global_value_from_the_production_profile(self):
        from owen import config, queue
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            original = config.ROOT
            try:
                config.ROOT = root
                (root / "profiles.toml").write_text(fixture_profile(3))
                self.assertEqual(queue.limit(), 3)
                (root / "profiles.toml").write_text(fixture_profile())
                self.assertEqual(queue.limit(), 1)
                config.ROOT = root / "missing"
                self.assertEqual(queue.limit(), 1, "an unreadable production profile keeps the historical limit")
            finally:
                config.ROOT = original

    def test_up_to_n_tasks_at_once_through_the_public_contract(self):
        verify_concurrent_queue(ROOT / "bin/owen")

    def test_experimental_profile_cannot_raise_the_production_limit(self):
        verify_production_limit(ROOT / "bin/owen")


if __name__ == "__main__":
    unittest.main()