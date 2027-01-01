"""Offline local/Fleet token, policy and secret provisioning contracts."""
import contextlib
import json
import os
import unittest
from unittest import mock

from libraries import Server, scratch
from vmpal import NetworkPolicy, Sandbox, SandboxError, SecretBinding
from vmpal._client import _ENV_PAIRS


class PolicyTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict(os.environ, {key: "" for pair in _ENV_PAIRS for key in pair}))
        self.calls = []
        self.server = Server(stack.enter_context(scratch()), self.handle, key="original")
        stack.callback(self.server.stop)
        self.url = self.server.asked()[1]["url"].removesuffix("/v1")
        self.use()

    def use(self, prefix=""):
        os.environ.update(VMPAL_V1_API_URL=self.url + prefix, VMPAL_API_KEY="original")

    def handle(self, req, route):
        tag = req.headers.get("If-Match")
        self.calls.append((req.path, req.body(), tag))
        route = route.replace(" /sandbox/", " /", 1)
        if route == "GET /api-keys/current":
            return 200, dict(id="client", name="test", project_id="project", created_at="", key_prefix="x",
                             key_suffix="z", project_permissions=[], context=dict(project_name="", org_id="", org_name=""),
                             api_key="never-log")
        if route == "POST /sandboxes/b/access-token":
            return 201, dict(access_token="never-log", token_type="Bearer", expires_at="", operations=[], ports=[])
        if route in ("POST /sandboxes/b/signing-key/rotate", "DELETE /secrets/A"):
            return 204, b""
        if route == "PUT /secrets/B":
            req.send_response(307)
            req.send_header("Location", "/unexpected")
            req.send_header("Content-Length", "0")
            req.end_headers()
            return
        meta = dict(kind="secret", name="A", allowed_domains=["api.example.com"], created_at="", updated_at="", value="never-log")
        if route in ("PUT /secrets/A", "GET /secrets/A"):
            return 200, meta
        if route == "GET /secrets":
            if "cursor=A" in req.path:
                return 200, {"secrets": [{**meta, "name": "B"}], "next_cursor": None}
            return 200, {"secrets": [meta], "next_cursor": "A"}
        if tag == '"network-0"':
            return 412, {"message": "never-log"}
        if route.endswith("/b/network-policy"):
            resource = "network"
            payload = dict(desired=dict(block_all=True, allow_domains=["api.example.com"]), applied=None)
        elif route.endswith("/b/secrets"):
            resource = "secrets"
            payload = dict(bindings=[dict(name="A", env="OTHER")], secrets=["A"])
        else:
            return 400, {"message": "never-log"}
        rev = 1 if tag is None else 2
        data = json.dumps({**payload, "desired_revision": rev, "applied_revision": rev, "status": "applied"}).encode()
        req.send_response(200)
        for tag in getattr(self, "tags", [f'"{resource}-{rev}"']):
            req.send_header("ETag", tag)
        req.send_header("Content-Length", str(len(data)))
        req.end_headers()
        req.wfile.write(data)

    def test_settings_and_fleet(self):
        for prefix in ("", "/v1/sandbox"):
            self.use(prefix)
            key = Sandbox.current_api_key()
            self.assertEqual(key.id, "client")
            self.assertNotIn("never-log", repr(key))
            box = Sandbox("b")
            os.environ.update(VMPAL_API_KEY="different", VMPAL_V1_API_URL=self.url + "/wrong")
            token = box.create_access_token(ttl_seconds=600, operations=[], ports=[])
            self.assertEqual(token.access_token, "never-log")
            self.assertNotIn("never-log", repr(token))
            self.assertEqual(json.loads(self.calls[-1][1]), dict(ttl_seconds=600, operations=[], ports=[]))
            self.assertEqual(self.calls[-1][0], prefix + "/sandboxes/b/access-token")
            box.rotate_signing_key()
            state = box.get_network_policy()
            self.assertTrue(state.desired.block_all)
            updated = box.update_network_policy(NetworkPolicy(True, []), if_match=state.etag)
            self.assertEqual(self.calls[-1][2], '"network-1"')
            self.assertEqual(json.loads(self.calls[-1][1]), {"block_all": True, "allow_domains": []})
            box.reset_network_policy(if_match=updated.etag)
            self.assertEqual(self.calls[-1][1:], (b"null", '"network-2"'))
            count = len(self.calls)
            with self.assertRaises(SandboxError) as caught:
                box.reset_network_policy(if_match='"network-0"')
            self.assertEqual(caught.exception.status, 412)
            self.assertNotIn("never-log", str(caught.exception))
            self.assertEqual(len(self.calls), count + 1)
            bindings = box.get_secrets()
            self.assertEqual(bindings.bindings[0], SecretBinding("A", "OTHER"))
            updated = box.replace_secrets(["A", SecretBinding("B", "ALIAS")], if_match=bindings.etag)
            self.assertEqual(self.calls[-1][2], '"secrets-1"')
            self.assertEqual(json.loads(self.calls[-1][1]), {"secrets": ["A", {"name": "B", "env": "ALIAS"}]})
            box.replace_secrets([], if_match=updated.etag)
            self.assertEqual(json.loads(self.calls[-1][1]), {"secrets": []})

    def test_reject_missing_or_duplicate_response_revision(self):
        for self.tags in ([], ['"network-1"', '"network-2"']):
            with self.assertRaises(SandboxError):
                Sandbox("b").get_network_policy()

    def test_project_secrets(self):
        meta = Sandbox.set_project_secret("A", "never-log", allowed_domains=["api.example.com"])
        self.assertEqual(json.loads(self.calls[-1][1]), dict(value="never-log", allowed_domains=["api.example.com"]))
        self.assertEqual(Sandbox.get_project_secret("A"), meta)
        self.assertNotIn("never-log", repr(meta))
        self.assertEqual([s.name for s in Sandbox.list_project_secrets()], ["A", "B"])
        Sandbox.delete_project_secret("A")
        with self.assertRaises(SandboxError) as caught:
            Sandbox.set_project_secret("B", "never-log", allowed_domains=["api.example.com"])
        self.assertEqual(caught.exception.status, 307)
        self.assertEqual(len(self.calls), 6)

    def test_reject_before_request(self):
        box = Sandbox("b")
        for tag in ("", "*", '"a"\r\nAuth: test', 'W/"abc"', '"a", "b"'):
            with self.assertRaises(SandboxError):
                box.reset_network_policy(if_match=tag)
        with self.assertRaises(SandboxError):
            box.create_access_token(ttl_seconds=0)
        with self.assertRaises(SandboxError):
            box.create_access_token(ports=[False])
        with self.assertRaises(SandboxError):
            Sandbox("vm_a").rotate_signing_key()
        with self.assertRaises(SandboxError):
            Sandbox.delete_project_secret("../A")
        for url in [self.url + "/v1/sandbox", self.url + "/other", "https://fleet.invalid"]:
            os.environ["VMPAL_V1_API_URL"] = url
            with self.assertRaises(SandboxError):
                Sandbox.set_project_secret("TOKEN", "never-log", allowed_domains=["api.example.com"])
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
