import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

from llmdev.process import TimedOut, execute


class ProcessGroupTests(unittest.TestCase):
    def test_timeout_stops_children_when_the_leader_exits_first(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "worker.py"
            fixture.write_text(
                'import os, signal, time\n'
                'read_end, write_end = os.pipe()\n'
                'if os.fork() == 0:\n'
                '    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                '    os.write(write_end, b"x")\n'
                '    time.sleep(1.3)\n'
                '    open("survived", "w").close()\n'
                '    os._exit(0)\n'
                'os.read(read_end, 1)\n'
                'print("child ready", flush=True)\n'
                'time.sleep(10)\n'
            )
            log = root / "worker.log"
            with self.assertRaises(TimedOut):
                execute([sys.executable, str(fixture)], directory, os.environ, log, 1)
            self.assertIn("child ready", log.read_text())
            time.sleep(0.6)
            self.assertFalse((root / "survived").exists())
