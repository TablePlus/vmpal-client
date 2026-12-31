"""Workspace transport and patch checks. No VM, server or credentials required."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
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

    def test_explicit_remote_never_falls_back_to_local(self):
        for flag in ("--client", "--daytona"):
            with self.subTest(flag=flag), mock.patch.object(ws.Sandbox, "create") as create:
                status, report = self.run_job([flag, *self.target], self.temp / flag)
                create.assert_not_called()
                self.assertNotEqual(status, 0)
                self.assertIn("URL and key", report["results"][0]["error"])

    def test_client_and_legacy_flag_accept_a_configured_client(self):
        for flag in ("--client", "--daytona"):
            with self.subTest(flag=flag), mock.patch.dict(os.environ, VMPAL_V1_API_URL="http://127.0.0.1:39868",
                                                          VMPAL_API_KEY="test"), mock.patch.object(ws.Sandbox, "create") as create:
                create.side_effect = ValueError("Reached the configured client")
                _, report = self.run_job([flag, *self.target], self.temp / flag)
                create.assert_called_once()
                self.assertIn("Reached the configured client", report["results"][0]["error"])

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
