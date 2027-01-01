"""Workspace transport and patch checks. No VM, server or credentials required."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tarfile
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

from vmpal import workspace as ws
from vmpal._client import _ENV_PAIRS


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {name: "" for pair in _ENV_PAIRS for name in pair})
        env.start()
        self.addCleanup(env.stop)
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.temp = Path(work.name).resolve()
        self.project = self.temp / "project name"
        self.project.mkdir()
        self.output = self.temp / "results"
        self.args = ["--project", str(self.project), "--output", str(self.output)]
        self.target = ["--image", "python:3.12-slim", "--", "echo", "argument with spaces"]
        ws._git(self.project, "init", "-q", "--template=")
        self.original = self.project / "file"
        self.original.write_text("staged\n")
        (self.project / "removed").write_text("removed\n")
        (self.project / ".env").write_text("excluded")
        ws._git(self.project, "add", "-f", "file", "removed", ".env")
        self.original.write_text("unsaved\n")
        (self.project / "new").write_text("untracked")
        (self.project / ".gitignore").write_text("ignored\n")
        (self.project / "ignored").write_text("ignored")

    def run_job(self, args, output=None):
        with contextlib.redirect_stdout(io.StringIO()) as captured:
            options = self.args if output is None else ["--project", str(self.project), "--output", str(output)]
            result = ws.main(options + args)
        return result, json.loads(captured.getvalue())

    def test_remote_workspace_needs_explicit_opt_in(self):
        for url, key in _ENV_PAIRS:
            with self.subTest(url=url), mock.patch.dict(os.environ, {url: "https://example.invalid/v1/sandbox", key: "test"}), \
                    mock.patch.object(ws.Sandbox, "create") as create:
                status, report = self.run_job(self.target, self.temp / url)
                create.assert_not_called()
                self.assertNotEqual(status, 0)
                self.assertIn("--client", report["results"][0]["error"])

    def test_client_only_accepts_vmpal_credentials(self):
        url = "http://127.0.0.1:39868"
        cases = [{}, {"DAYTONA_V2_API_URL": url, "DAYTONA_API_KEY": "test"},
                 {"VMPAL_SANDBOX_URL": url + "/v1/sandbox", "VMPAL_SANDBOX_KEY": "test"}]
        for i, env in enumerate(cases):
            with self.subTest(case=i), mock.patch.dict(os.environ, env), mock.patch.object(ws.Sandbox, "create") as create:
                status, report = self.run_job(["--client", *self.target], self.temp / str(i))
                create.assert_not_called()
                self.assertNotEqual(status, 0)
                self.assertIn("VMPAL_V1_API_URL and VMPAL_API_KEY", report["results"][0]["error"])

    def test_client_uses_configured_endpoint(self):
        with mock.patch.dict(os.environ, VMPAL_V1_API_URL="http://127.0.0.1:39868", VMPAL_API_KEY="test"), \
                mock.patch.object(ws.Sandbox, "create") as create:
            create.side_effect = ValueError("Reached the configured client")
            _, report = self.run_job(["--client", *self.target])
            create.assert_called_once()
            self.assertIn("Reached the configured client", report["results"][0]["error"])

    def test_daytona_sdk_requires_its_own_unambiguous_endpoint(self):
        daytona = mock.MagicMock()
        url = "http://127.0.0.1:39868"
        cases = [
            ({}, "DAYTONA_V2_API_URL"),
            ({"VMPAL_V1_API_URL": url, "VMPAL_API_KEY": "key"}, "DAYTONA_V2_API_URL"),
            ({"DAYTONA_V2_API_URL": url}, "DAYTONA_API_KEY"),
            ({"DAYTONA_V2_API_URL": "  ", "DAYTONA_API_KEY": "key"}, "DAYTONA_V2_API_URL"),
            ({"DAYTONA_V2_API_URL": "/", "DAYTONA_API_KEY": "key"}, "Invalid"),
            ({"DAYTONA_V2_API_URL": url, "DAYTONA_API_KEY": "key",
              "VMPAL_V1_API_URL": url, "VMPAL_API_KEY": "other"}, "only one"),
        ]
        with mock.patch.dict(sys.modules, daytona=daytona), mock.patch.object(ws.Sandbox, "create") as create:
            for i, (env, message) in enumerate(cases):
                with self.subTest(case=i), mock.patch.dict(os.environ, env):
                    code, report = self.run_job(["--daytona", *self.target], self.temp / str(i))
                    self.assertNotEqual(code, 0)
                    self.assertIn(message, report["results"][0]["error"])
            daytona.Daytona.assert_not_called()
            create.assert_not_called()

    def test_daytona_sdk_is_optional_and_mutually_exclusive(self):
        with mock.patch.dict(os.environ, DAYTONA_V2_API_URL="http://127.0.0.1:39868", DAYTONA_API_KEY="key"), \
                mock.patch.dict(sys.modules, daytona=None), mock.patch.object(ws.Sandbox, "create") as create:
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.run_job(["--client", "--daytona", *self.target])
            code, report = self.run_job(["--daytona", *self.target])
            self.assertNotEqual(code, 0)
            self.assertIn("pip install", report["results"][0]["error"])
            create.assert_not_called()

    def test_daytona_sdk_sends_filtered_tree_and_collects_changes(self):
        sdk = mock.MagicMock()
        client = sdk.Daytona.return_value.__enter__.return_value
        box = client.v2.create.return_value
        box.state = "starting"
        result = SimpleNamespace(exit_code=0, stdout="output", stderr="diagnostic")
        box.exec.return_value = result
        sent = {}

        def upload(path, destination):
            self.assertEqual(destination, "/tmp/in.tar")
            with tarfile.open(path) as archive:
                for item in archive:
                    sent[item.name] = archive.extractfile(item).read()

        def download(source, path):
            self.assertEqual(source, "/tmp/out.tar")
            with tarfile.open(path, "w") as archive:
                for name, data in {**sent, "file": b"updated\n"}.items():
                    entry = tarfile.TarInfo(name)
                    entry.size = len(data)
                    archive.addfile(entry, io.BytesIO(data))

        box.fs.upload_file.side_effect = upload
        box.fs.download_file.side_effect = download
        with mock.patch.dict(os.environ, DAYTONA_V2_API_URL="https://example.invalid/v1/sandbox", DAYTONA_API_KEY="explicit"), \
                mock.patch.dict(sys.modules, daytona=sdk), mock.patch.object(ws.Sandbox, "create") as create:
            code, report = self.run_job(["--daytona", *self.target])
            self.assertEqual(code, 0, report)
            create.assert_not_called()
        sdk.DaytonaConfig.assert_called_once_with(api_key="explicit")
        client.v2.create.assert_called_once_with("python:3.12-slim", network_policy={"block_all": True})
        box.wait.assert_called_once_with(timeout=240)
        box.fs.mkdir.assert_called_once_with("/workspace/project")
        box.exec.assert_any_call(argv=["echo", "argument with spaces"], cwd="/workspace/project", execution_timeout=600)
        box.delete.assert_called_once_with()
        self.assertEqual(set(sent), {".gitignore", "file", "new", "removed"})
        self.assertEqual(sent["file"], b"unsaved\n")
        self.assertEqual(self.original.read_bytes(), b"unsaved\n")
        self.assertIn(b"+updated", (self.output / "image-1/changes.patch").read_bytes())
        self.assertEqual((self.output / "image-1/run.log").read_bytes(), b"outputdiagnostic")

    def test_daytona_sdk_always_cleans_up_and_redacts_failures(self):
        sdk = mock.MagicMock()
        client = sdk.Daytona.return_value.__enter__.return_value
        box = client.v2.create.return_value
        box.state = "started"
        box.fs.upload_file.side_effect = RuntimeError("Authorization: Bearer fake-sensitive-key")
        with mock.patch.dict(os.environ, DAYTONA_V2_API_URL="http://127.0.0.1:39868", DAYTONA_API_KEY="fake-sensitive-key"), \
                mock.patch.dict(sys.modules, daytona=sdk), mock.patch.object(ws.Sandbox, "create") as create:
            code, report = self.run_job(["--daytona", "--internet", *self.target])
            self.assertNotEqual(code, 0)
            self.assertNotIn("fake-sensitive-key", json.dumps(report))
            self.assertIn("[key]", report["results"][0]["error"])
            create.assert_not_called()
        client.v2.create.assert_called_once_with("python:3.12-slim")
        box.wait.assert_not_called()
        box.delete.assert_called_once_with()

    def test_daytona_sdk_refuses_destination_change(self):
        sdk = mock.MagicMock()
        client = sdk.Daytona.return_value.__enter__.return_value

        def replaced_endpoint():
            os.environ["DAYTONA_V2_API_URL"] = "https://other.invalid/v1/sandbox"
            return client

        sdk.Daytona.return_value.__enter__.side_effect = replaced_endpoint
        with mock.patch.dict(os.environ, DAYTONA_V2_API_URL="http://127.0.0.1:39868", DAYTONA_API_KEY="original"), \
                mock.patch.dict(sys.modules, daytona=sdk):
            code, report = self.run_job(["--daytona", *self.target])
        self.assertNotEqual(code, 0)
        self.assertIn("changed", report["results"][0]["error"])
        client.v2.create.assert_not_called()

    def test_preview(self):
        for name in [".env.dev", "user.key", "id_rsa", ".npmrc", "skip.txt"]:
            (self.project / name).write_text("excluded")
        with mock.patch.object(ws, "_run") as runner:
            result, report = self.run_job(["--dry-run", "--exclude", "*.txt", *self.target])
            runner.assert_not_called()
        self.assertEqual(result, 0)
        self.assertEqual(report["files"], [".gitignore", "file", "new", "removed"])
        self.assertFalse(self.output.exists())

    def test_patch_does_not_modify_worktree_or_index(self):
        def execute(job, source, returned, log, options):
            self.assertEqual(job.command, ("echo", "argument with spaces"))
            self.assertEqual((source / "file").read_text(), "unsaved\n")
            self.assertFalse((source / ".env").exists())
            self.assertFalse((source / ".git").exists())
            shutil.copytree(source, returned)
            (returned / "file").write_text("from agent\n")
            (returned / "removed").unlink()
            (returned / "binary").write_bytes(bytes(range(256)))
            (returned / ".env").write_text("hidden")
            (returned / ".git").mkdir()
            (returned / ".git/config").write_text("untrusted")
            (returned / "ignored").write_text("generated")
            log.write(b"job done")
            return 0

        initial = ws._git(self.project, "ls-files", "--stage")
        with mock.patch.object(ws, "_image", execute):
            code, report = self.run_job(self.target)
        self.assertEqual(code, 0, report)
        self.assertTrue(report["results"][0]["applies"])
        self.assertEqual(ws._git(self.project, "ls-files", "--stage"), initial)
        self.assertEqual(self.original.read_text(), "unsaved\n")
        self.assertTrue((self.project / "removed").exists())
        dest = self.output / "image-1"
        patch = (dest / "changes.patch").read_bytes()
        for skip in [b".git/config", b"ignored", b".env"]:
            self.assertNotIn(skip, patch)
        self.assertEqual((dest / "run.log").read_bytes(), b"job done")
        ws._git(self.project, "apply", "--binary", "-", data=patch)
        self.assertEqual((self.project / "binary").read_bytes(), bytes(range(256)))
        self.assertEqual(self.original.read_text(), "from agent\n")
        self.assertFalse((self.project / "removed").exists())

    def test_conflict(self):
        def execute(job, source, returned, log, options):
            shutil.copytree(source, returned)
            (returned / "file").write_text("agent\n")
            self.original.write_text("concurrent edit\n")
            return 0

        with mock.patch.object(ws, "_image", execute):
            code, report = self.run_job(self.target)
        self.assertEqual(code, 1)
        self.assertFalse(report["results"][0]["applies"])
        self.assertEqual(self.original.read_text(), "concurrent edit\n")

    def test_links_stay_in_the_tree(self):
        link = self.project / "link"
        link.symlink_to("../outside")
        with self.assertRaises(ValueError):
            ws._source(self.project, [])
        tree = self.temp / "returned"
        tree.mkdir()
        (tree / "link").symlink_to(self.original)
        with self.assertRaises(ValueError):
            ws._check_output(tree, [])

    def test_matrix(self):
        spec = self.temp / "jobs.json"
        config = {"ubuntu": {"image": "node:24", "command": ["npm", "test"]},
                  "desktop": {"vm": "CI Windows", "command": ["cmd", "/c", "echo hello"]}}
        spec.write_text(json.dumps(config))
        code, report = self.run_job(["--matrix", str(spec), "--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual([job["name"] for job in report["jobs"]], ["ubuntu", "desktop"])
        with mock.patch.object(ws.sys, "platform", "darwin"):
            cmd = ws._vm_args(ws.Job("desktop", ("cmd", "/c", "echo hello"), vm="CI Windows"),
                              self.project, self.output, 60)
        self.assertEqual(cmd[:5], ["vmpal", "run", "CI Windows", "--isolated", "--in-background"])
        self.assertEqual(cmd[-4:], ["--", "cmd", "/c", "echo hello"])
        self.assertIn("--copy-out", cmd)
        self.assertIn("60s", cmd)

    def test_invalid_input(self):
        spec = self.temp / "jobs.json"
        spec.write_text(json.dumps({"../../oops": {"vm": "CI", "command": ["test"]}}))
        self.output.mkdir()
        for args in [["--matrix", str(spec)], ["--jobs", "0", *self.target], self.target,
                     ["--output", str(self.project / "out"), *self.target]]:
            with self.subTest(args=args), self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.run_job(args)
        self.assertFalse((self.project / "out").exists())


if __name__ == "__main__":
    unittest.main()
