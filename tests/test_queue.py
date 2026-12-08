"""Black-box queue checks using subprocess fixtures instead of a model or GPU."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

def verify_queue(entry):
    with tempfile.TemporaryDirectory(prefix='owen-queue-verify-') as name:
        root = Path(name)
        repo = root/'source'
        repo.mkdir()
        cfg = root/'config'
        cfg.mkdir()
        state = root/'benchmark-state'
        timeline = root/'timeline'
        release = root/'release'
        job = root/'fixture.py'
        command = [sys.executable, str(job), str(timeline)]
        env = dict(os.environ, OWEN_CONFIG_DIR=str(cfg),
                   OWEN_RESOURCE_LOCK=str(root/'resource.lock'),
                   OWEN_STATE_DIR=str(root/'normal-state'),
                   OWEN_TRANSCRIPTS=str(root/'transcripts'))
        env.pop('OWEN_RESOURCE_TOKEN',None)
        procs = []

        def git(*args):
            return subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null', '-C',str(repo),*args],text=True)

        def cli(*args):
            return [str(entry), '--state', str(state), *map(str,args)]

        def call(*args, deadline=25):
            process = subprocess.run(cli(*args),env=env,capture_output=True,text=True,timeout=deadline)
            if process.returncode and not (args[0]=='status' and process.returncode==1):
                raise RuntimeError(f'{args}: {process.stdout} {process.stderr}')
            return json.loads(process.stdout)

        def launch(*args):
            process = subprocess.Popen(cli(*args),env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
            procs.append(process)
            return process

        def event_rows():
            return timeline.read_text().splitlines() if timeline.exists() else []

        def until(check, timeout=12):
            deadline = time.monotonic()+timeout
            last = None
            while time.monotonic()<deadline:
                last = check()
                if last:
                    return last
                time.sleep(0.06)
            raise AssertionError(f'Condition not reached. Timeline: {event_rows()}, last: {last!r}')

        def accept(task):
            def waiting():
                return call('status',task)['status']=='waiting_for_resource'
            until(waiting)

        def benchmark(label, sync=False):
            profile=root/f'{label}.toml'
            profile.write_text('default="fixture"\n[profiles.fixture]\nmodel="fixture"\nharness="command"\n'
                               'external_url="http://127.0.0.1:1/v1"\ntimeout_s=20\n'
                               + 'command='+json.dumps([*command,label,'{workspace}'])+'\n')
            request=root/f'{label}.json'
            request.write_text(json.dumps({'goal':label,'checks':['git diff --check']}))
            args=['run' if sync else 'submit','--repo',repo,'--request',request,'--profile-file',profile]
            return launch(*args) if sync else call(*args)['id']

        def render(label, barrier='-', nested=False):
            args=[*command,label,'-',barrier]
            if nested:
                args += [str(entry)]
            return launch('resource','--label',label,'--',*args)

        def finish(process):
            out,err=process.communicate(timeout=18)
            assert process.returncode==0, (process.args,out,err)
            return out

        def can_read(id):
            value=call('status',id)
            return value['status'] if value.get('finalized') else None

        git('init','-q')
        (repo/'value.py').write_text('value = 1\n')
        git('add','value.py')
        git('-c','user.name=Queue Fixture','-c','user.email=queue@local','commit','-qm','Seed')
        job.write_text(textwrap.dedent('''
    from pathlib import Path
    import json
    import os
    import subprocess
    import sys
    import time

    timeline = Path(sys.argv[1])
    label, workspace = sys.argv[2:4]
    def note(state):
        fd = os.open(timeline, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        try:
            os.write(fd, f"{state} {label}\\n".encode())
        finally:
            os.close(fd)
    note("start")
    if len(sys.argv)>4 and sys.argv[4] != "-":
        deadline=time.monotonic()+25
        while not Path(sys.argv[4]).exists():
            assert time.monotonic()<deadline
            time.sleep(0.03)
    if len(sys.argv)>5:
        subprocess.run([sys.argv[5], "resource", "--label", "nested", "--", sys.executable,
                        __file__, str(timeline), "nested", "-"], timeout=4, check=True)
    if workspace != "-":
        (Path(workspace)/"value.py").write_text("value = 2\\n")
        print("OWEN_RESULT",json.dumps({"summary":"Fixture edit","questions":[]}))
    time.sleep(0.1)
    note("end")
    '''))

        try:
            holder=render('holder',release)
            def running():
                if holder.poll() is not None:
                    finish(holder)
                return 'start holder' in event_rows()
            until(running)
            first=benchmark('lab-first')
            accept(first)
            discarded=benchmark('lab-cancelled')
            accept(discarded)
            call('cancel',discarded)
            abandoned=render('abandoned')
            time.sleep(0.25)
            assert abandoned.poll() is None
            abandoned.kill()
            abandoned.communicate(timeout=4)
            one=render('render-first',nested=True)
            time.sleep(0.25)
            assert one.poll() is None
            two=render('render-second')
            sync=benchmark('lab-sync',sync=True)
            until(lambda:len(list((state/'tasks').glob('*/task.json')))==3)
            time.sleep(0.25)
            assert event_rows()==['start holder']
            release.touch()
            for p in (holder,one,two):
                finish(p)
            finished_sync=json.loads(finish(sync))
            assert finished_sync['status']=='awaiting_review',finished_sync
            assert until(lambda:can_read(first))=='awaiting_review'
            assert until(lambda:can_read(discarded))=='cancelled'
            expected = ['start holder','end holder','start render-first','start nested','end nested',
                        'end render-first','start render-second','end render-second','start lab-first',
                        'end lab-first','start lab-sync','end lab-sync']
            assert event_rows()==expected, event_rows()
            crash = subprocess.run(cli('resource','--label','exit-code','--',sys.executable,
                                       '-c','raise SystemExit(17)'),env=env,timeout=8)
            assert crash.returncode==17, crash
            assert call('resource-status')['busy'] is False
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
                for stream in (process.stdout, process.stderr):
                    stream.close()


class QueueTests(unittest.TestCase):
    def test_public_commands_share_the_ordered_resource_slot(self):
        verify_queue(Path(__file__).resolve().parents[1] / "bin/owen")
