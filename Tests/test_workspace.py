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


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {name: "" for name in (
            "VMPAL_V1_API_URL", "VMPAL_API_KEY", "VMPAL_SANDBOX_URL", "VMPAL_SANDBOX_KEY",
            "DAYTONA_V2_API_URL", "DAYTONA_API_KEY")})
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
        with mock.patch.dict(os.environ, VMPAL_V1_API_URL="https://example.invalid/v1/sandbox", VMPAL_API_KEY="sensitive"), \
                mock.patch.object(ws, "SandboxClient") as client, contextlib.redirect_stderr(io.StringIO()) as error:
            with self.assertRaises(SystemExit):
                self.run_job(self.target)
            client.assert_not_called()
            self.assertIn("--client", error.getvalue())
            self.assertNotIn("sensitive", error.getvalue())
            self.assertFalse(self.output.exists())

    def test_client_only_accepts_vmpal_credentials(self):
        url = "http://127.0.0.1:39868"
        cases = [{}, {"DAYTONA_V2_API_URL": url, "DAYTONA_API_KEY": "test"},
                 {"VMPAL_SANDBOX_URL": url + "/v1/sandbox", "VMPAL_SANDBOX_KEY": "test"},
                 {"VMPAL_V1_API_URL": url}, {"VMPAL_API_KEY": "test"}]
        for i, env in enumerate(cases):
            with self.subTest(case=i), mock.patch.dict(os.environ, env), mock.patch.object(ws, "SandboxClient") as client, \
                    contextlib.redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit):
                    self.run_job(["--client", *self.target])
                client.assert_not_called()
                self.assertIn("VMPAL_V1_API_URL and VMPAL_API_KEY", error.getvalue())

    def test_remote_jobs_share_configured_client(self):
        url = "http://127.0.0.1:39868"
        with mock.patch.dict(os.environ, VMPAL_V1_API_URL=url, VMPAL_API_KEY="test",
                             DAYTONA_V2_API_URL="https://other.invalid", DAYTONA_API_KEY="unused"), \
                mock.patch.object(ws, "SandboxClient") as client:
            client.return_value.create.side_effect = ValueError("Reached the configured client")
            _, report = self.run_job(["--client", "--image", "alpine", *self.target])
            client.assert_called_once_with(url=url, api_key="test")
            self.assertEqual(client.return_value.create.call_count, 2)
            self.assertEqual(len(report["results"]), 2)
            for job in report["results"]:
                self.assertIn("Reached the configured client", job["error"])

    def test_removed_transport_does_not_submit_a_job(self):
        with mock.patch.object(ws, "SandboxClient") as client, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.run_job(["--daytona", *self.target])
            client.assert_not_called()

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
