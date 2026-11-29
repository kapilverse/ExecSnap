import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import container_runtime as runtime
import execsnap


def record():
    return {"Id": "source-id", "Config": {"Labels": {runtime.LABEL: "1"}},
            "HostConfig": {"NetworkMode": "none", "IpcMode": "private", "RestartPolicy": {"Name": "no"}},
            "Mounts": [], "State": {"Running": True}}


class ContainerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        setting = patch.object(execsnap, "ROOT", Path(self.temp.name) / "store")
        setting.start()
        self.addCleanup(setting.stop)
        self.host = {"id": "daemon", "version": "test"}

    def test_rejects_external_resources(self):
        for part, key, value in [("Config", "Tty", True), ("Config", "Volumes", {"/data": {}}),
                                 ("HostConfig", "NetworkMode", "host"), ("HostConfig", "PidMode", "host"),
                                 ("HostConfig", "IpcMode", "host"), ("HostConfig", "Privileged", True),
                                 ("HostConfig", "Devices", ["gpu"]), ("HostConfig", "AutoRemove", True),
                                 ("HostConfig", "RestartPolicy", {"Name": "always"})]:
            candidate = record()
            candidate[part][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                runtime.validate(candidate)
        candidate = record()
        candidate["Mounts"] = [{"Type": "bind"}]
        with self.assertRaises(ValueError):
            runtime.validate(candidate)

    @unittest.skipUnless(__import__("os").name == "posix", "Linux file locking")
    def test_capture_restore_and_private_images(self):
        source = record()
        config = source["Config"]
        calls = []
        def docker(*args):
            calls.append(args)
            if args[:2] == ("checkpoint", "create"):
                work = Path(args[3])
                images = work / "checkpoint"
                images.mkdir()
                (images / "inventory.img").write_bytes(b"checkpoint")
                source["State"]["Running"] = False
                return ""
            if args[0] == "inspect":
                return json.dumps([source])
            if args[0] == "commit":
                return "sha256:fixture"
            if args[:2] == ("image", "save"):
                Path(args[3]).write_bytes(b"rootfs archive")
                return ""
            if args[:2] == ("image", "inspect"):
                return json.dumps([{"Config": config}])
            if args[0] == "create":
                source["Id"] = "restored-id"
                return "restored-id"
            if args[0] == "start":
                work = next((execsnap.ROOT / "operations").glob("container-restore-*"))
                self.assertEqual((work / "checkpoint/inventory.img").read_bytes(), b"checkpoint")
                (work / "checkpoint/inventory.img").write_bytes(b"backend changed private copy")
                source["State"]["Running"] = True
                return ""
            return ""
        with patch.object(runtime, "daemon", return_value=self.host), patch.object(runtime, "docker", side_effect=docker), patch.object(runtime, "install_checkpoint"):
            runtime.checkpoint(SimpleNamespace(container="source", name="base"), execsnap)
            ref = execsnap.read_ref("base")
            self.assertEqual(ref["backend"], "docker")
            runtime.restore(SimpleNamespace(snapshot="base", name="copy"), execsnap)
            self.assertEqual(execsnap.digest(execsnap.ROOT / "objects" / ref["object"]), ref["object"])
            self.assertTrue(execsnap.audit_store()["ok"])
            with self.assertRaises(FileExistsError):
                runtime.checkpoint(SimpleNamespace(container="source", name="base"), execsnap)

    @unittest.skipUnless(__import__("os").name == "posix", "Linux file locking")
    def test_failed_capture_retains_recovery_record_without_reference(self):
        source = record()
        def failed(*args):
            if args[0] == "inspect":
                return json.dumps([source])
            raise RuntimeError("injected Docker failure")
        with patch.object(runtime, "daemon", return_value=self.host), patch.object(runtime, "docker", side_effect=failed):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                runtime.checkpoint(SimpleNamespace(container="source", name="base"), execsnap)
        self.assertFalse(execsnap.snapshot_path("base").exists())
        operation, = (execsnap.ROOT / "operations").glob("*/operation.json")
        self.assertEqual(json.loads(operation.read_text())["state"], "failed")

    def test_wrong_daemon_rejected_before_load(self):
        execsnap.publish_ref("container", {"object": "a" * 64, "backend": "docker", "daemon": self.host})
        with patch.object(runtime, "daemon", return_value={"id": "other"}), patch.object(runtime, "docker") as docker:
            with self.assertRaisesRegex(ValueError, "original Docker"):
                runtime.restore(SimpleNamespace(snapshot="container", name="copy"), execsnap)
            docker.assert_not_called()

    def test_generic_restore_rejects_container_checkpoint(self):
        execsnap.publish_ref("container", {"object": "a" * 64, "backend": "docker"})
        with patch.object(execsnap.sys, "platform", "linux"):
            with self.assertRaisesRegex(ValueError, "container-restore"):
                execsnap.restore(SimpleNamespace(name="container"))
