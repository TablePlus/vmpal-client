"""Client metadata, scoped sandbox tokens, conditional policy updates and local secret provisioning."""

from __future__ import annotations

import ipaddress
import re
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from ._client import Client, SandboxError


@dataclass(frozen=True)
class APIKeyInfo:
    id: str
    name: str
    key_prefix: str
    key_suffix: str
    project_id: str
    project_permissions: list[str]
    created_at: str
    expires_at: str | None
    last_used_at: str | None
    context: dict[str, str]


@dataclass(frozen=True)
class AccessToken:
    access_token: str = field(repr=False)
    token_type: str
    expires_at: str
    operations: list[str]
    ports: list[int] | None


class MCPEndpoint:
    """Streamable HTTP connection details. Keep the Authorization header private."""

    __slots__ = ("url", "expires_at", "_token")
    recommended_timeout_seconds = 660

    def __init__(self, url: str, grant: AccessToken) -> None:
        self.url = url
        self.expires_at = grant.expires_at
        self._token = grant.access_token

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer " + self._token}

    def __repr__(self) -> str:
        return f"MCPEndpoint(expires_at={self.expires_at!r})"


class LiveView:
    """Private browser access to one sandbox. The URL contains a bearer token."""

    __slots__ = ("url", "expires_at")

    def __init__(self, url: str, expires_at: str) -> None:
        self.url = url
        self.expires_at = expires_at

    def __repr__(self) -> str:
        return f"LiveView(expires_at={self.expires_at!r})"


_MCP_OPERATIONS = ("toolbox:exec", "toolbox:fs")
_DESKTOP_OPERATIONS = ("desktop:view", "desktop:input")
# Omission chooses a default based on the sandbox class. Explicit [] and None must fail.
_DEFAULT_OPERATIONS = cast(Sequence[str], object())
_DESKTOP_PATH = re.compile(r"/sandboxes/(vm_[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}|[a-f0-9]{12})", re.I)


def _access_token(d: dict[str, Any]) -> AccessToken:
    if not isinstance(d, dict) or not isinstance(d.get("access_token"), str) or not d["access_token"]:
        raise SandboxError("VMPal returned no access token.")
    if not all(name in d for name in ("token_type", "expires_at", "operations")):
        raise SandboxError("Incomplete VMPal token response.")
    return AccessToken(d["access_token"], d["token_type"], d["expires_at"], d["operations"], d.get("ports"))


def _valid_grant(grant: AccessToken, ops: list[str], ttl: int) -> bool:
    if (grant.token_type != "Bearer" or not re.fullmatch(r"vmpal_sb_[a-zA-Z0-9_.-]+", grant.access_token)
            or grant.ports != [] or not isinstance(grant.operations, list)
            or len(grant.operations) != len(ops) or not all(op in grant.operations for op in ops)
            or not isinstance(grant.expires_at, str)):
        return False
    try:
        expiry = datetime.fromisoformat(grant.expires_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    now = datetime.now(timezone.utc)
    return expiry.tzinfo is not None and now < expiry <= now + timedelta(seconds=ttl)


@dataclass(frozen=True)
class NetworkPolicy:
    block_all: bool
    allow_domains: Sequence[str] | None = None
    allow_cidrs: Sequence[str] | None = None


@dataclass(frozen=True)
class _Revision:
    etag: str
    desired_revision: int
    applied_revision: int
    status: str


@dataclass(frozen=True)
class NetworkPolicyState(_Revision):
    desired: NetworkPolicy | None
    applied: NetworkPolicy | None


@dataclass(frozen=True)
class SecretBinding:
    name: str
    env: str | None = None


@dataclass(frozen=True)
class SecretBindings(_Revision):
    secrets: list[str]
    bindings: list[SecretBinding]


@dataclass(frozen=True)
class ProjectSecret:
    """Metadata only. Values are write-only."""

    name: str
    kind: str
    allowed_domains: list[str]
    description: str | None
    created_at: str
    updated_at: str


def _local(client: Client) -> Client:
    if not client.local_settings:
        raise SandboxError("Use the local Settings URL with a numeric loopback address and its client key.")
    return client


def _name(name: str) -> str:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name):
        raise SandboxError("Use an environment variable name for the secret.")
    return name


def _list(values: Sequence[Any]) -> list[Any]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise SandboxError("Pass a list of values.")
    return list(values)


def _tag(value: str | None) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'"[\x21\x23-\x7e]+"', value):
        raise SandboxError("Read the resource first and supply its quoted ETag.")
    return value


def _request(client: Client, method: str, path: str, **opts: Any) -> dict[str, Any]:
    if not client.keyed:
        raise SandboxError("Use a Settings or Fleet client key.")
    # Keep the status, never an error body that might echo the credentials.
    try:
        return client.call(method, path, **opts)
    except SandboxError as error:
        status = error.status
    except (ValueError, TypeError):
        status = 0
    message = "Revision changed. Read the resource again." if status == 412 else (
        f"VMPal credential or policy request failed (HTTP {status})." if status else "VMPal credential or policy request failed.")
    raise SandboxError(message, status)


def _rules(data: dict[str, Any] | None) -> NetworkPolicy | None:
    if data is None:
        return None
    return NetworkPolicy(data["block_all"], data.get("allow_domains"), data.get("allow_cidrs"))


def _metadata(data: dict[str, Any]) -> ProjectSecret:
    return ProjectSecret(data["name"], data["kind"], data["allowed_domains"], data.get("description"),
                         data["created_at"], data["updated_at"])


class PolicyMixin:
    _client: Client
    _path: str
    _toolbox: str | None

    def _policy_request(self, method: str, suffix: str, **kwargs: Any) -> dict[str, Any]:
        if not self._toolbox:
            raise SandboxError("Use a Linux image with a Settings or Fleet key.")
        return _request(self._client, method, self._path + suffix, **kwargs)

    def create_access_token(self, *, ttl_seconds: int = 3600, operations: Sequence[str] | None = None,
                            ports: Sequence[int] | None = None) -> AccessToken:
        """Omit operations or ports to allow all. Pass [] to allow none."""
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 86400:
            raise SandboxError("Use a TTL from 1 to 86400 seconds.")
        body: dict[str, Any] = {"ttl_seconds": ttl_seconds}
        if operations is not None:
            body["operations"] = _list(operations)
            if not all(isinstance(op, str) for op in body["operations"]):
                raise SandboxError("Use a list of operation names.")
        if ports is not None:
            body["ports"] = _list(ports)
            if len(body["ports"]) > 128 or any(type(p) is not int or not 1 <= p <= 65535 for p in body["ports"]):
                raise SandboxError("Use at most 128 ports between 1 and 65535.")
        d = self._policy_request("POST", "/access-token", body=body)
        return _access_token(d)

    def _desktop_id(self) -> str:
        match = _DESKTOP_PATH.fullmatch(self._path)
        if not self._client.keyed or not match:
            raise SandboxError("Use a Linux desktop or VM clone with a Settings or Fleet key.")
        url, _ = self._client._address()
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" and parts.hostname != "localhost":
            try:
                loopback = ipaddress.ip_address(parts.hostname or "").is_loopback
            except ValueError:
                loopback = False
            if not loopback:
                raise SandboxError("Use HTTPS or loopback HTTP for desktop access.")
        if "?" in url or "#" in url:
            raise SandboxError("Use a base URL without a query or fragment.")
        return match[1]

    def _scoped_token(self, ttl: int, ops: list[str]) -> tuple[str, AccessToken]:
        if type(ttl) is not int or not 1 <= ttl <= 3600:
            raise SandboxError("Token TTL must be 1–3600 whole seconds.")
        url, key = self._client._address()
        if self._toolbox and ops[0] not in ("desktop:view", "live:view"):
            grant = self.create_access_token(ttl_seconds=ttl, operations=ops, ports=[])
        else:
            grant = _access_token(_request(self._client, "POST", self._path + "/desktop-token",
                                           body={"ttl_seconds": ttl, "operations": ops}))
        if grant.access_token == key or not _valid_grant(grant, ops, ttl):
            raise SandboxError("Invalid VMPal token grant.")
        return url, grant

    def mcp_endpoint(self, *, ttl_seconds: int = 3600, operations: Sequence[str] = _DEFAULT_OPERATIONS) -> MCPEndpoint:
        """Delegate Linux tools or desktop access. Pass ["desktop:view"] for observation only."""
        defaults = _MCP_OPERATIONS if self._toolbox else _DESKTOP_OPERATIONS
        ops = list(defaults) if operations is _DEFAULT_OPERATIONS else _list(operations)
        if self._toolbox and ops[:1] != ["desktop:view"]:
            if (not ops or not all(isinstance(op, str) and op in _MCP_OPERATIONS for op in ops)
                    or len(set(ops)) != len(ops)):
                raise SandboxError("Choose toolbox:exec, toolbox:fs or both for MCP.")
        else:
            self._desktop_id()
            if ops not in (["desktop:view"], list(_DESKTOP_OPERATIONS)):
                raise SandboxError("Choose desktop:view, optionally followed by desktop:input.")
        url, grant = self._scoped_token(ttl_seconds, ops)
        return MCPEndpoint(url + self._path.replace("/sandboxes/", "/toolbox/", 1) + "/mcp", grant)

    def live_view(self, *, ttl_seconds: int = 600, control: bool = False) -> LiveView:
        """Create a private browser link to this desktop. Defaults to view only for ten minutes."""
        identifier = self._desktop_id()
        if type(control) is not bool:
            raise SandboxError("Set control to True or False.")
        ops = ["live:view", "live:control"] if control else ["live:view"]
        url, grant = self._scoped_token(ttl_seconds, ops)
        return LiveView(url + "/live#" + identifier + "/" + grant.access_token, grant.expires_at)

    def rotate_signing_key(self) -> None:
        """Invalidate previously issued tokens for this sandbox, including Live View links."""
        if not self._toolbox:
            self._desktop_id()
        _request(self._client, "POST", self._path + "/signing-key/rotate")

    def _revision(self, method: str, suffix: str, body: Any = None,
                  if_match: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        tags: list[str] = []
        data = self._policy_request(method, suffix, body=body, if_match=_tag(if_match) if method == "PUT" else None,
                                    etags=tags)
        revision = {k: data[k] for k in ("desired_revision", "applied_revision", "status")}
        revision["etag"] = _tag(tags[0] if len(tags) == 1 else None)
        return data, revision

    def _network(self, method: str, body: Any = None, if_match: str | None = None) -> NetworkPolicyState:
        data, revision = self._revision(method, "/network-policy", body, if_match)
        return NetworkPolicyState(**revision, desired=_rules(data["desired"]), applied=_rules(data["applied"]))

    def get_network_policy(self) -> NetworkPolicyState:
        return self._network("GET")

    def update_network_policy(self, network_policy: NetworkPolicy | Mapping[str, Any], *, if_match: str) -> NetworkPolicyState:
        if isinstance(network_policy, Mapping):
            if set(network_policy) - {"block_all", "allow_domains", "allow_cidrs"} or "block_all" not in network_policy:
                raise SandboxError("Specify block_all and optional allow_domains and allow_cidrs.")
            network_policy = NetworkPolicy(**network_policy)
        if not isinstance(network_policy, NetworkPolicy) or not isinstance(network_policy.block_all, bool):
            raise SandboxError("Specify a boolean block_all.")
        body: dict[str, Any] = {"block_all": network_policy.block_all}
        if network_policy.allow_domains is not None:
            body["allow_domains"] = _list(network_policy.allow_domains)
        if network_policy.allow_cidrs is not None:
            body["allow_cidrs"] = _list(network_policy.allow_cidrs)
        return self._network("PUT", body, if_match)

    def reset_network_policy(self, *, if_match: str) -> NetworkPolicyState:
        """Restore default public internet access. Existing bindings remain attached."""
        return self._network("PUT", None, if_match)

    def _bindings(self, method: str, body: Any = None, if_match: str | None = None) -> SecretBindings:
        data, revision = self._revision(method, "/secrets", body, if_match)
        bindings = [SecretBinding(b["name"], b["env"]) for b in data["bindings"]]
        return SecretBindings(**revision, secrets=data["secrets"], bindings=bindings)

    def get_secrets(self) -> SecretBindings:
        return self._bindings("GET")

    def replace_secrets(self, secrets: Sequence[str | SecretBinding], *, if_match: str) -> SecretBindings:
        """Replace all bindings. An explicit empty list detaches all."""
        refs: list[Any] = []
        for ref in _list(secrets):
            if isinstance(ref, SecretBinding):
                refs.append({"name": _name(ref.name), **({"env": _name(ref.env)} if ref.env is not None else {})})
            else:
                refs.append(_name(ref))
        return self._bindings("PUT", {"secrets": refs}, if_match)


class ProjectOperations:
    __slots__ = ()
    _client: Client

    def current_api_key(self) -> APIKeyInfo:
        """Return metadata for the configured Settings or Fleet client."""
        d = _request(self._client, "GET", "/api-keys/current")
        context = {k: d["context"][k] for k in ("project_name", "org_id", "org_name")}
        return APIKeyInfo(d["id"], d["name"], d["key_prefix"], d["key_suffix"], d["project_id"],
                          d["project_permissions"], d["created_at"], d.get("expires_at"), d.get("last_used_at"), context)

    def list_project_secrets(self) -> list[ProjectSecret]:
        client = _local(self._client)
        result: list[ProjectSecret] = []
        cursor = ""
        while True:
            page = _request(client, "GET", "/secrets", query={"cursor": cursor} if cursor else {})
            result.extend(_metadata(d) for d in page["secrets"])
            if page.get("next_cursor") is None:
                return result
            if _name(page["next_cursor"]) <= cursor:
                raise SandboxError("Invalid secret cursor.")
            cursor = page["next_cursor"]

    def get_project_secret(self, name: str) -> ProjectSecret:
        return _metadata(_request(_local(self._client), "GET", "/secrets/" + _name(name)))

    def set_project_secret(self, name: str, value: str, *, allowed_domains: Sequence[str], description: str | None = None) -> ProjectSecret:
        """Provision a service credential only on this computer using a Settings key."""
        domains = _list(allowed_domains)
        if (not isinstance(value, str) or not value or re.search(r"[\0\r\n\uD800-\uDFFF]", value)
                or len(value.encode("utf-8")) > 16384 or not domains
                or any(not isinstance(d, str) or not d or "*" in d for d in domains)):
            raise SandboxError("Provide a single-line secret and at least one exact HTTPS domain.")
        body: dict[str, Any] = {"value": value, "allowed_domains": domains}
        if description is not None:
            body["description"] = description
        return _metadata(_request(_local(self._client), "PUT", "/secrets/" + _name(name), body=body))

    def delete_project_secret(self, name: str) -> None:
        _request(_local(self._client), "DELETE", "/secrets/" + _name(name))
