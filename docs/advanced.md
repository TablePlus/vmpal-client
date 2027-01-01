# Managing Agent Sandbox jobs

Use these operations with the VMPal Python, JavaScript and Go SDKs starting in 0.4.0. The examples use a sandbox client key. For a script that runs on a host computer itself, see the [Fleet client](fleet.md).

| Target | Get the client key | Set `VMPAL_V1_API_URL` |
| --- | --- | --- |
| Local | Settings › Sandboxes › Add Client | The URL shown in Settings, usually `http://127.0.0.1:39868` |
| Fleet | Fleet › Sandboxes › Add Client, then select computers | `https://vmpal.com/v1/sandbox` |

Set `VMPAL_API_KEY` to the key for that URL in the **calling program's environment**. Keep it out of code, guest environment variables and logs. A sandbox keeps its original connection. New client operations read the current configuration.

## Get the ID before startup finishes

By default, creation waits until the sandbox is ready. To record the ID sooner, request an early return. This still waits for the host to accept the request, including any capacity queue. Call `wait` before sending work. The same option works with [VM clones](api.md#vm-clones) and local discovery.

### Python

```python
from vmpal import Sandbox

with Sandbox.create("alpine:3.24", wait=False) as box:
    print(box.id)
    box.wait(timeout=120)
    print(box.exec(["uname", "-s"]).stdout)
```

### JavaScript

```js
import { Sandbox } from "@tableplus/vmpal";

const box = await Sandbox.create("alpine:3.24", { wait: false });
try {
  console.log(box.id);
  await box.wait({ timeout: 120 });
  console.log((await box.exec(["uname", "-s"])).stdout);
} finally {
  await box.delete();
}
```

### Go

```go
package main

import (
    "context"
    "fmt"
    "log"
    "time"

    vmpal "github.com/TablePlus/vmpal-client/Go"
)

func run(ctx context.Context) error {
    client := &vmpal.Client{}
    box, err := client.Create(ctx, "alpine:3.24", &vmpal.CreateOptions{NoWait: true})
    if err != nil { return err }
    defer box.Delete(context.Background())
    fmt.Println(box.ID)
    _, err = box.Wait(ctx, &vmpal.WaitOptions{Timeout: 120*time.Second})
    if err != nil { return err }
    result, err := box.Exec(ctx, []string{"uname", "-s"}, nil)
    if err != nil { return err }
    fmt.Print(result.Stdout)
    return nil
}

func main() {
    if err := run(context.Background()); err != nil { log.Fatal(err) }
}
```

A single wait defaults to 600 seconds. A timeout or cancellation after you receive the handle leaves cleanup to you. With local discovery, you can wait for readiness. With a client key, you can also choose a target such as `paused` or `stopped` with `until` (`Until` in Go).

## Handle API errors

Catch `SandboxError` or one of its subclasses in Python and JavaScript. In Go, use `errors.Is` to check the category and `errors.As` to read the `*vmpal.SandboxError`. Existing HTTP status checks still work.

| Condition | Python and JavaScript | Go |
| --- | --- | --- |
| 400 or 422 | `BadRequestError` | `vmpal.ErrBadRequest` |
| 401 or 403 | `AuthenticationError` or `ForbiddenError` | `vmpal.ErrAuthentication` or `vmpal.ErrForbidden` |
| 404 or 409 | `NotFoundError` or `ConflictError` | `vmpal.ErrNotFound` or `vmpal.ErrConflict` |
| 408 or 504 | `RequestTimeoutError` | `vmpal.ErrRequestTimeout` |
| 429 | `RateLimitError` | `vmpal.ErrRateLimit` |
| 429 with a temporary capacity refusal | `CapacityError` | `vmpal.ErrCapacity` |
| 503 | `ServiceUnavailableError` | `vmpal.ErrServiceUnavailable` |

Capacity errors also match the broader rate limit category. To diagnose a failure, use the server’s code, trace ID and retry delay when present. Python exposes `status`, `code`, `trace_id`, `retry_after` and `retryable`. JavaScript uses `status`, `code`, `traceId`, `retryAfter` and `retryable`. Both report the delay in seconds. Go uses `Status`, `Code`, `TraceID`, `RetryAfter` (a duration), `HasRetryAfter` and `Retryable`. Credential and policy operations deliberately omit response details that could contain secrets.

## Retry when all sandbox slots are busy

The host or Fleet can already queue a create for up to 30 seconds. To wait longer, set a retry window when creating a Linux sandbox or a VM clone with a Settings or Fleet key. The default is zero. Native discovery does not support this option.

```python
from vmpal import Sandbox, CapacityError

try:
    box = Sandbox.create("alpine", capacity_retry=60, timeout=180)
except CapacityError as error:
    print("Still busy", error.trace_id)
    raise
```

```js
import { Sandbox, CapacityError } from "@tableplus/vmpal"

const box = await Sandbox.create("alpine", {capacityRetry: 60, timeout: 180}).catch(error => {
  if (error instanceof CapacityError) console.warn("Still busy", error.traceId)
  throw error
})
```

```go
box, err := client.Create(ctx, "alpine", &vmpal.CreateOptions{
    CapacityRetry: time.Minute, Timeout: 3 * time.Minute,
})
if err != nil {
    var failure *vmpal.SandboxError
    if errors.Is(err, vmpal.ErrCapacity) && errors.As(err, &failure) {
        fmt.Println("Still busy", failure.TraceID)
    }
    return err
}
defer box.Delete(context.Background())
```

Use the same option with `Sandbox.create_from_vm`, `Sandbox.createFromVM` or `client.CreateFromVM` and `vmpal.CloneOptions`. Delete the sandbox after use.

The retry window starts with the first explicit capacity refusal. The SDK honors `Retry-After`, or waits 1, 2, 4 and then 8 seconds between attempts. If the next delay would exceed the window or startup timeout, you receive the last capacity error immediately. An attempt already sent can finish within the original startup timeout. Each attempt uses the same request and idempotency key.

The capacity policy does not retry quotas, ambiguous rate limits, network errors or other failures. The initial idempotent request keeps its existing one-time transport recovery. To cancel during backoff, use the Go context, a JavaScript `signal`, or pass a Python `threading.Event` as `retry_cancel` and set it to stop further retries. The Python event returns the last capacity error and leaves in-flight requests alone.

## Find jobs and wait for the next result

Search and batch waits need a local or Fleet client key. In the tables below, `box` is your sandbox, `client` is a Go client and `ids` contains sandbox IDs. Await JavaScript promises and check each Go error.

| Operation | Python | JavaScript | Go |
| --- | --- | --- | --- |
| Find running jobs | `Sandbox.search(q="ci", status="ready")` | `Sandbox.search({q: "ci", status: "ready"})` | `client.Search(ctx, &vmpal.SearchOptions{Q: "ci", Status: []string{"ready"}})` |
| Find all exact matches | `Sandbox.find_by_name("build")` | `Sandbox.findByName("build")` | `client.FindByName(ctx, "build")` |
| Iterate over every page | `Sandbox.search_all(limit=25)` | `Sandbox.searchAll({limit: 25})` | `client.SearchAll(ctx, &vmpal.SearchOptions{Limit: 25})` |
| Wait for a group | `Sandbox.batch_wait(ids, timeout=10)` | `Sandbox.batchWait(ids, {timeout: 10})` | `client.BatchWait(ctx, ids, &vmpal.WaitOptions{Timeout: 10*time.Second})` |
| Wait for a stop | `box.wait("stopped")` | `box.wait({until: "stopped"})` | `box.Wait(ctx, &vmpal.WaitOptions{Until: "stopped"})` |

Search matches part of a name or image, or a full ID. Use `name` for an exact name. Filter by labels, persistence, classes (`linux` or `vm`) and status. `creating` includes queued, pending, assigned and booting jobs. `ready` means running. Sort by `created_at`, `updated_at`, `last_activity_at`, `name`, `cores`, `memory_mib` or `disk_mib` in ascending (`asc`) or descending (`desc`) order.

Names can repeat. The name helper returns a list of all case-sensitive matches, excluding sandboxes being deleted or already deleted. Check the IDs before choosing a sandbox. An empty list means no match.

A page contains up to 200 sandboxes, a total and a cursor. To fetch one page at a time, pass the returned `next_cursor`, `nextCursor` or `NextCursor` as `cursor` (`Cursor` in Go) with the same filters. Stop when the cursor is empty.

For automatic pagination, use the iterator below. It keeps the original client and filters, fetches pages on demand and reports a repeated cursor as an error. The limit sets the page size. Break early to skip the remaining pages.

```python
for item in Sandbox.search_all(labels={"job": "build"}, persistent=False, limit=25):
    print(item["id"], item["state"])
```

```ts
for await (const item of Sandbox.searchAll({labels: {job: "build"}, persistent: false, limit: 25})) {
  console.log(item.id, item.state);
}
```

```go
for item, err := range client.SearchAll(ctx, &vmpal.SearchOptions{Limit: 25}) {
    if err != nil { return err }
    fmt.Println(item.ID, item.State)
}
```

**Batch wait returns a snapshot.** Pass 1–200 distinct IDs from the same client. A single poll returns as soon as any sandbox matches, ends or goes missing, or the poll times out (25 seconds by default, 60 maximum). The response includes all visible records in input order. Inspect each state, account for omitted IDs and wait again only for pending jobs.

## Git, files and ports

Use a Linux image with Git installed. Here `g` is `box.git` in Python and JavaScript or `box.Git()` in Go. The examples assume an existing checkout at `repo`. Choose only the operations your job needs.

| Task | Python | JavaScript | Go |
| --- | --- | --- | --- |
| List branches | `g.list_branches(repo)` | `g.listBranches(repo)` | `g.ListBranches(ctx, repo)` |
| Create a branch | `g.create_branch(repo, "review")` | `g.createBranch(repo, "review")` | `g.CreateBranch(ctx, repo, "review")` |
| Switch branches | `g.checkout_branch(repo, "review")` | `g.checkoutBranch(repo, "review")` | `g.CheckoutBranch(ctx, repo, "review")` |
| Delete a merged branch | `g.delete_branch(repo, "review")` | `g.deleteBranch(repo, "review")` | `g.DeleteBranch(ctx, repo, "review", nil)` |
| List remotes | `g.list_remotes(repo)` | `g.listRemotes(repo)` | `g.ListRemotes(ctx, repo)` |
| Add a remote | `g.add_remote(repo, "origin", url)` | `g.addRemote(repo, "origin", url)` | `g.AddRemote(ctx, repo, "origin", url)` |
| Pull (fast-forward only) | `g.pull(repo)` | `g.pull(repo)` | `g.Pull(ctx, repo, nil)` |
| Push to the upstream | `g.push(repo)` | `g.push(repo)` | `g.Push(ctx, repo, nil)` |
| Reset the index | `g.reset(repo)` | `g.reset(repo)` | `g.Reset(ctx, repo, nil)` |
| Restore a file | `g.restore(repo, ["README.md"])` | `g.restore(repo, ["README.md"])` | `g.Restore(ctx, repo, []string{"README.md"}, nil)` |
| Read local config | `g.get_config("user.name", path=repo)` | `g.getConfig("user.name", {path: repo})` | `g.GetConfig(ctx, "user.name", &vmpal.GitConfigOptions{Path: repo})` |
| Set local config | `g.set_config("user.name", "Alex", path=repo)` | `g.setConfig("user.name", "Alex", {path: repo})` | `g.SetConfig(ctx, "user.name", "Alex", &vmpal.GitConfigOptions{Path: repo})` |

Git config defaults to the sandbox user's global config if you omit the repository. Pull and push accept a remote and branch. Push can set the upstream. Check the destination before sending credentials or pushing changes. Review the working tree before reset or restore.

| Task | Python | JavaScript | Go |
| --- | --- | --- | --- |
| Make a file executable | `box.files.chmod(path, mode="755")` | `box.files.chmod(path, {mode: "755"})` | `box.Chmod(ctx, path, &vmpal.FilePermissionsOptions{Mode: "755"})` |
| Replace literal text | `box.files.replace(paths, "old", "new")` | `box.files.replace(paths, "old", "new")` | `box.Replace(ctx, paths, "old", "new")` |
| Sign a download | `box.files.presigned_download_url(path)` | `box.files.presignedDownloadUrl(path)` | `box.PresignedDownloadURL(ctx, path, nil)` |
| Sign an upload | `box.files.presigned_upload_url(path)` | `box.files.presignedUploadUrl(path)` | `box.PresignedUploadURL(ctx, path, nil)` |
| List listening TCP ports | `box.ports.list_listening()` | `box.ports.listListening()` | `box.Ports().ListListening(ctx)` |
| Check one port | `box.ports.is_in_use(3000)` | `box.ports.isInUse(3000)` | `box.Ports().IsInUse(ctx, 3000)` |

`chmod` also accepts owner and group. Check each replacement result for errors. Up to 128 unique paths can be changed in one call. Anyone with a signed file link can use it until expiry (60 seconds by default). Download with GET, or upload with POST using the multipart field `file`. Keep these URLs private. Listening ports are separate from [HTTP preview mappings](api.md#http-previews-and-metrics).

## Reconnect to a process, shell or terminal

Use a Linux image with a local Settings or Fleet client key. Handles stay bound to that sandbox. Save process IDs and log cursors to resume after reconnecting to the same sandbox. The default stdin is closed. Log reads return immediately and report truncated output when the cursor expires. Deleting a process stops it and drops its logs.

For a command that only needs its output, use `box.exec` or `box.Exec`. Use `box.start` or `box.Start` to get a command handle and wait or cancel later. These work with native discovery and VM clones too. For a Linux job you need to find by ID after your program exits, use `box.process.start` or `box.Process().Start` with a client key.

Use a shell session ID to inspect or delete it after reconnecting. Both operations check that the ID belongs to a shell before proceeding. Code interpreter sessions have their own API.

| Operation | Python | JavaScript | Go |
| --- | --- | --- | --- |
| Reconnect to a shell | `shell = box.process.connect_session(id)` | `const shell = box.process.connectSession(id)` | `shell, err := box.Process().ConnectSession(id)` |
| Inspect the shell | `shell.get()` | `await shell.get()` | `shell.Get(ctx)` |
| Stop the shell and discard its logs | `shell.delete()` | `await shell.delete()` | `shell.Delete(ctx)` |

### Python process example

```python
p = box.process.start(["cat"], tag="demo", stdin="open")
p.write_stdin("hello\n")
p.close_stdin()
p = box.process.connect(p.id)
result = p.wait()
page = p.logs()
more = p.logs(cursor=page.next_cursor)
box.process.list(tag="demo")
box.process.get(p.id)
p.delete()
shell = box.process.create_session()
try:
    shell.run("cd /tmp")
    print(box.process.connect_session(shell.id).run("pwd").stdout)
finally:
    shell.delete()
term = box.pty.start(["sh"], timeout=30)
term.write("pwd\n")
term.read(timeout=10)
resumed = box.pty.connect(term.id, cursor=term.cursor)
resumed.delete()
```
For a running command, use `p.kill(signal="TERM", escalate_after=5)` or `box.process.kill_all(tag="demo")`. List terminals with `box.pty.list()`. Use `shell.start("...")` for a nonblocking command.

### TypeScript process example

```ts
const p = await box.process.start(["cat"], { tag: "demo", stdin: "open" });
await p.writeStdin("hello\n");
await p.closeStdin();
const result = await box.process.connect(p.id).wait();
const page = await p.logs();
const more = await p.logs({ cursor: page.nextCursor });
await box.process.list({ tag: "demo" });
await box.process.get(p.id);
await p.delete();
const shell = await box.process.createSession();
try {
  await shell.run("cd /tmp");
  console.log((await box.process.connectSession(shell.id).run("pwd")).stdout);
} finally {
  await shell.delete();
}
const term = await box.pty.start({ argv: ["sh"], timeout: 30 });
await term.write("pwd\n");
await term.read(AbortSignal.timeout(10_000));
const resumed = await box.pty.connect(term.id, { cursor: term.cursor });
await resumed.delete();
```
For a running command, use `await p.kill({ signal: "TERM", escalateAfter: 5 })` or `await box.process.killAll({ tag: "demo" })`. List terminals with `await box.pty.list()`. Use `await shell.start("...")` for a nonblocking command.

### Go process example

```go
func demo(ctx context.Context, box *vmpal.Sandbox) error {
    p, err := box.Process().Start(ctx, []string{"cat"}, &vmpal.ProcessOptions{Tag: "demo", Stdin: "open"})
    if err != nil { return err }
    if err = p.Write(ctx, []byte("hello\n")); err != nil { return err }
    if err = p.CloseStdin(ctx); err != nil { return err }
    p, err = box.Process().Connect(p.ID)
    if err != nil { return err }
    result, err := p.Wait(ctx)
    if err != nil { return err }
    fmt.Print(result.Stdout)
    page, err := p.Logs(ctx, nil)
    if err != nil { return err }
    if _, err = p.Logs(ctx, &vmpal.ProcessLogOptions{Cursor: page.NextCursor}); err != nil { return err }
    if _, err = box.Process().List(ctx, &vmpal.ProcessListOptions{Tag: "demo"}); err != nil { return err }
    if _, err = box.Process().Get(ctx, p.ID); err != nil { return err }
    if err = p.Delete(ctx); err != nil { return err }
    shell, err := box.Process().CreateSession(ctx, nil)
    if err != nil { return err }
    defer shell.Delete(ctx)
    if _, err = shell.Run(ctx, "cd /tmp", nil); err != nil { return err }
    shell, err = box.Process().ConnectSession(shell.ID)
    if err != nil { return err }
    out, err := shell.Run(ctx, "pwd", nil)
    if err != nil { return err }
    fmt.Print(out.Stdout)
    term, err := box.PTY().Start(ctx, &vmpal.PTYOptions{Argv: []string{"sh"}, Timeout: 30*time.Second})
    if err != nil { return err }
    if err = term.Write(ctx, []byte("pwd\n")); err != nil { return err }
    chunk, err := term.Read(ctx)
    if err != nil { return err }
    resumed, err := box.PTY().Connect(ctx, term.ID, chunk.NextCursor)
    if err != nil { return err }
    return resumed.Delete(ctx)
}
```
For a running command, use `p.Kill(ctx, &vmpal.ProcessKillOptions{Signal:"TERM", EscalateAfter:5*time.Second})` or `box.Process().KillAll(ctx, "demo", nil)`. List terminals with `box.PTY().List(ctx)`. Use `shell.Start(ctx, "...", nil)` for a nonblocking command.

### Follow process output live

Use a Linux image sandbox and a client key from Settings or Fleet. The examples below attach to an existing process `p`. Start with cursor `"0"` to read the oldest retained output, or pass the cursor you saved after handling a frame. Each `log` event carries one frame with its channel, data and timestamp. A `warning` means some earlier output is no longer available. The stream continues with the oldest available frame. Check the final `state` for the exit code and reason. A clean stream ends with `eof` even if the command failed.

**Python**

```python
cursor = "0"
with p.stream_logs(cursor=cursor) as events:
    for event in events:
        if event.type == "log":
            print(event.frame.data, end="", flush=True)
        elif event.type == "warning":
            print(event.message)
        elif event.type == "state":
            print(event.state.reason, event.state.exit_code)
        cursor = event.cursor
```

**JavaScript and TypeScript**

```ts
let cursor = "0";
for await (const event of p.streamLogs({ cursor })) {
  if (event.type === "log") process.stdout.write(event.frame.data);
  if (event.type === "warning") console.warn(event.message);
  if (event.type === "state") console.log(event.state.reason, event.state.exitCode);
  cursor = event.cursor;
}
```

**Go**

```go
func follow(ctx context.Context, p *vmpal.ProcessHandle, cursor string) (string, error) {
    for event, err := range p.StreamLogs(ctx, &vmpal.ProcessLogOptions{Cursor: cursor}) {
        if err != nil { return cursor, err }
        switch event.Type {
        case "log":
            fmt.Print(event.Frame.Data)
        case "warning":
            fmt.Println(event.Message)
        case "state":
            fmt.Println(event.State.Reason)
            if event.State.ExitCode != nil { fmt.Println(*event.State.ExitCode) }
        }
        cursor = event.Cursor
    }
    return cursor, nil
}
```

For binary output, choose `encoding="base64"` in Python, `encoding: "base64"` in JavaScript or `Encoding: "base64"` in Go. Decode each frame separately. The Go `Limit` option applies only to paged `Logs` calls.

If the connection drops, the SDK retries the log read up to twice from the last cursor. It skips replayed frames and never restarts the command. To stop following, break the loop. To interrupt a blocked read, call `events.close()` from another Python thread, pass an `AbortSignal` as `signal` in JavaScript, or cancel the Go context. The process keeps running.

## Access, network policy and secrets

Use a Settings or Fleet client key and a Linux image sandbox. Policy changes require a running sandbox created with a network policy, for example with an allowlist. Read the resource first. If a write returns HTTP 412, read the new revision and review it before trying again. Network rules and secret bindings each have their own ETag.

The following examples assume a running sandbox named `box` with no bindings. Replacing bindings overwrites the whole list. Provision `SERVICE_TOKEN` beforehand on each eligible host. Keep the returned bearer token private. Omitting operations or ports grants all of them. An empty list grants none.

```python
from vmpal import Sandbox, NetworkPolicy

info = Sandbox.current_api_key()
token = box.create_access_token(ttl_seconds=600, operations=["toolbox:fs"], ports=[])
policy = box.get_network_policy()
updated = box.update_network_policy(NetworkPolicy(block_all=True, allow_domains=["api.example.com"]), if_match=policy.etag)
bindings = box.get_secrets()
attached = box.replace_secrets(["SERVICE_TOKEN"], if_match=bindings.etag)
```

```ts
const info = await Sandbox.currentApiKey();
const token = await box.createAccessToken({ ttlSeconds: 600, operations: ["toolbox:fs"], ports: [] });
const policy = await box.getNetworkPolicy();
const updated = await box.updateNetworkPolicy({ blockAll: true, allowDomains: ["api.example.com"] }, { ifMatch: policy.etag });
const bindings = await box.getSecrets();
const attached = await box.replaceSecrets(["SERVICE_TOKEN"], { ifMatch: bindings.etag });
```

```go
_, err := client.CurrentAPIKey(ctx)
if err != nil { return err }
_, err = box.CreateAccessToken(ctx, &vmpal.AccessTokenOptions{
    TTLSeconds: 600, Operations: []string{"toolbox:fs"}, Ports: []int{},
})
if err != nil { return err }
policy, err := box.GetNetworkPolicy(ctx)
if err != nil { return err }
_, err = box.UpdateNetworkPolicy(ctx, vmpal.NetworkPolicy{
    BlockAll: true, AllowDomains: []string{"api.example.com"},
}, &vmpal.RevisionOptions{IfMatch: policy.ETag})
if err != nil { return err }
bindings, err := box.GetSecrets(ctx)
if err != nil { return err }
_, err = box.ReplaceSecrets(ctx, []string{"SERVICE_TOKEN"}, &vmpal.RevisionOptions{IfMatch: bindings.ETag})
return err
```

Read the token with `token.access_token`, `token.accessToken` or `token.AccessToken`. Rotate the signing key to invalidate previously issued sandbox tokens. Resetting network policy restores default public internet access and retains secret bindings. Pass an explicit empty list to detach all bindings.

| Python | TypeScript | Go |
| --- | --- | --- |
| `box.rotate_signing_key()` | `box.rotateSigningKey()` | `box.RotateSigningKey(ctx)` |
| `box.reset_network_policy(if_match=updated.etag)` | `box.resetNetworkPolicy({ ifMatch: updated.etag })` | `box.ResetNetworkPolicy(ctx, &vmpal.RevisionOptions{IfMatch: updated.ETag})` |
| `Sandbox.list_project_secrets()` | `Sandbox.listProjectSecrets()` | `client.ListProjectSecrets(ctx)` |
| `Sandbox.get_project_secret(name)` | `Sandbox.getProjectSecret(name)` | `client.GetProjectSecret(ctx, name)` |
| `Sandbox.set_project_secret(name, value, allowed_domains=domains)` | `Sandbox.setProjectSecret(name, value, { allowedDomains: domains })` | `client.SetProjectSecret(ctx, name, value, &vmpal.ProjectSecretOptions{AllowedDomains: domains})` |
| `Sandbox.delete_project_secret(name)` | `Sandbox.deleteProjectSecret(name)` | `client.DeleteProjectSecret(ctx, name)` |

Project secrets are local to a Settings client. Use a numeric loopback URL such as `http://127.0.0.1:39868`, plus its local key. Supply exact HTTPS hostnames and load the value from a trusted secret store. Reads return metadata only. For Fleet, configure shared secrets separately in VMPal on each eligible computer. Send only binding names through Fleet.
