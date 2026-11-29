import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import execsnap
import process_tree


class ProcessTreeTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "requires Linux procfs")
    def test_frozen_hook_records_children_and_incremental_revision(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(execsnap, "ROOT", Path(tmp) / "store"):
            root = Path(tmp)
            ready = root / "ready"
            data = root / "data"
            data.mkdir()
            (data / "value").write_text("base")
            code = """import os,sys,time
from pathlib import Path
child=os.fork()
if child:
    Path(sys.argv[1]).write_text(str(child))
time.sleep(30)
"""
            worker = subprocess.Popen([sys.executable, "-c", code, str(ready)], start_new_session=True)
            try:
                import time
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(ready.exists())
                self.assertEqual(process_tree.describe(worker.pid)["process_count"], 2)
                def backend(*args):
                    images = Path(args[args.index("-D") + 1])
                    (images / "inventory.img").write_bytes(b"fixture")
                    hook = args[args.index("--action-script") + 1]
                    subprocess.run(["/bin/sh", "-c", hook], check=True,
                                   env=dict(os.environ, CRTOOLS_SCRIPT_ACTION="post-dump"))
                with patch.object(execsnap.shutil, "which", return_value="criu"), patch.object(execsnap, "command", side_effect=backend):
                    execsnap.checkpoint(SimpleNamespace(pid=worker.pid, name="base", tree=True,
                                                        branch_files=str(data)))
                    ref = execsnap.read_ref("base")
                    self.assertEqual(ref["process_tree"]["process_count"], 2)
                    (data / "value").write_text("next")
                    execsnap.checkpoint(SimpleNamespace(pid=worker.pid, name="next", tree=True,
                                                        branch_files=str(data), parent="base"))
                    result = execsnap.check_delta("next")
                    self.assertEqual(result["parent"], "base")
            finally:
                os.killpg(worker.pid, 15)
                worker.wait(timeout=5)
