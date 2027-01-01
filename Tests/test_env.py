"""Environment updates on keyed Linux image sandboxes."""

import json
import os
import unittest
from contextlib import ExitStack
from unittest import mock

from libraries import Server, scratch
from vmpal import Sandbox, SandboxError
from vmpal._client import Client, _ENV_PAIRS


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict(os.environ, {key: "" for pair in _ENV_PAIRS for key in pair}))
        self.server = Server(stack.enter_context(scratch()), self.handle, key="fake-environment-key")
        stack.callback(self.server.stop)
        self.url = self.server.asked()[1]["url"].removesuffix("/v1")
        os.environ.update(VMPAL_V1_API_URL=self.url, VMPAL_API_KEY=self.server.key)
        self.bodies = []

    def handle(self, request, _):
        self.bodies.append(json.loads(request.body()))
        return 204, b""

    def test_updates_stay_on_bound_key_and_origin(self):
        for prefix in ("", "/v1/sandbox"):
            with self.subTest(prefix=prefix):
                os.environ.update(VMPAL_V1_API_URL=self.url + prefix, VMPAL_API_KEY=self.server.key)
                box = Sandbox("box")
                os.environ.update(VMPAL_V1_API_URL=self.url + "/wrong", VMPAL_API_KEY="different")
                values = {"A": "", "LABEL_2": "Tiếng Việt\n2"}
                self.assertIsNone(box.update_env(values, unset=["OLD"]))
                box.update_env(unset=("A",))
                self.assertEqual(self.server.requests[-2:], ["POST " + prefix + "/toolbox/box/env"] * 2)
                self.assertEqual(self.bodies[-2:], [{"env": values, "unset": ["OLD"]}, {"env": {}, "unset": ["A"]}])

    def test_drop_never_replays(self):
        def drop(request, _):
            request.body()
            request.close_connection = True

        self.server.handle = drop
        with self.assertRaises(SandboxError):
            Sandbox("box").update_env({"A": "1"})
        self.assertEqual(self.server.requests, ["POST /toolbox/box/env"])

    def test_validation(self):
        box = Sandbox("box")
        for options in ({}, {"env": {}}, {"env": ["A"]}, {"env": {"VMPAL_API_KEY": "hidden"}},
                        {"env": {"A": "hidden\0"}}, {"env": {"A": None}}, {"env": {"A": "\ud800"}},
                        {"env": {"A": "1"}, "unset": ["A"]}, {"unset": "A"},
                        {"env": {"A": "à" * 65536}}, {"env": {"A" + str(i): "x" * 120000 for i in range(9)}}):
            with self.assertRaises(SandboxError) as error:
                box.update_env(**options)
            self.assertNotIn("hidden", str(error.exception))
        for name in ("", "1abc", "foo.bar", "\0", "A\n", "VMPAL_FOO", 42):
            self.assertRaises(SandboxError, box.update_env, {name: "1"})
            self.assertRaises(SandboxError, box.update_env, unset=[name])
        for instance in (Sandbox("vm_clone"), Sandbox("box", _bound=Client("/unused"))):
            self.assertRaisesRegex(SandboxError, "Linux image", instance.update_env, {"A": "1"})
        self.assertFalse(self.server.requests)


if __name__ == "__main__":
    unittest.main()
