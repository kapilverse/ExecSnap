import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import execsnap


class HistoryTests(unittest.TestCase):
    def test_follows_names_even_when_objects_are_shared(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(execsnap, "ROOT", Path(tmp)):
            for name, parent, key in [("base", None, "a"), ("a", "base", "a"),
                                      ("generation-2", "a", "b"), ("c", "generation-2", "b")]:
                ref = {"object": key * 64}
                if parent:
                    ref["branched_from"] = parent
                execsnap.publish_ref(name, ref)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                execsnap.history(SimpleNamespace(name="c"))
            self.assertEqual([r["name"] for r in json.loads(output.getvalue())],
                             ["c", "generation-2", "a", "base"])

    def test_broken_history(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(execsnap, "ROOT", Path(tmp)):
            for name, parent, message in [("loop", "loop", "cycle"), ("broken", "absent", "missing")]:
                execsnap.publish_ref(name, {"object": "a" * 64, "branched_from": parent})
                with self.assertRaisesRegex(ValueError, message):
                    execsnap.history(SimpleNamespace(name=name))
