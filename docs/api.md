# VMPal sandbox API v1

The Python, TypeScript and Go SDKs use the native API below for local discovery on macOS and Linux. From SDK 0.3.0, all three run Linux images and [VM clones](#vm-clones) with either a local or Fleet key. Keyed Linux image requests use VMPal’s Daytona-compatible API. VM clones use VMPal’s own commands, files and [Computer Use](#computer-use) routes on every endpoint.

## Connect

Use the same [Python](../Examples/VMPal/example.py), [TypeScript](../Examples/VMPal/example.mjs) or [Go](../README.md#go) code locally and through Fleet. Each create, connect or list call reads the current configuration once. An existing sandbox keeps its original endpoint and credentials or local discovery socket. Changing the environment affects new calls, including pool refills. Keep each pool on one configuration. To use local and Fleet connections concurrently in Go, create separate clients with explicit URL and key pairs.

| Target | Environment |
| --- | --- |
| Local discovery on macOS or Linux | Start Containers in VMPal. Leave sandbox URLs and keys unset. |
| Local client on Windows, macOS or Linux | Open **Settings › Sandboxes › Add Client**. Set `VMPAL_V1_API_URL` to the URL shown there (usually `http://127.0.0.1:39868`) and `VMPAL_API_KEY` to the key from VMPal. |
| Fleet | In **Fleet › Sandboxes**, an administrator chooses **Add Client** and selects computers. Set `VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox` and `VMPAL_API_KEY` to the Fleet client key. |

Set the URL and key in the calling process. VMPal shows the key once. Keep it out of logs, shell history, source code and the sandbox. The SDKs reject mixed or incomplete pairs. A connection failure never falls back to local discovery.

Use a Python context manager, a JavaScript `finally` block or a Go `defer` to delete each sandbox. Client-key sessions have no native hold connection. If the caller crashes, the sandbox stays until its idle or lifetime limit. When uploading one file, use `/workspace` as the destination to keep its original name, or specify a full file path to rename it. Uploading a directory copies its contents. Copying directories through a client-key endpoint requires `tar` in the sandbox image. The toolbox manages its own log limit, so omit `output_limit` or `outputLimit`.

For `vmpal-workspace`, choose `--client` with `VMPAL_V1_API_URL` and `VMPAL_API_KEY`, or `--daytona` with the optional Daytona SDK, `DAYTONA_V2_API_URL` and `DAYTONA_API_KEY`. Use only the pair for the selected SDK. Omit both flags and unset the URL and key to run image jobs on the local engine. Review the [working tree export](../README.md#run-a-git-working-tree) before sending any files.

### Fleet computers and keys

Fleet chooses one assigned computer per sandbox. You can create a client without computers, but it cannot create sandboxes until you assign one. Choose **Add Computer** on its card and confirm if prompted to turn on sandboxes. Your program needs only the URL and key. No client ID is required.

**Rotate Key** immediately revokes the old key, including for queued requests. Copy the new key before closing the dialog. Update `VMPAL_API_KEY` in each calling program or `DAYTONA_API_KEY` for the official Daytona SDK. Assigned computers and running sandboxes stay in place.

When all eligible computers are at capacity, Fleet queues a create request for up to 30 seconds. A shorter request timeout can end the wait sooner. If capacity is still unavailable or the queue is full, Fleet returns `HTTP 429`. Invalid authentication, missing secrets and offline computers alone do not trigger a wait.

### Shared service credentials

An administrator saves each secret once per computer, with a variable name, value and one exact HTTPS domain. Any local or Fleet client authorized on that computer can request the secret by name. Keep the service token on the host and the VMPal client key in the calling program.

For example, [save `GITHUB_TOKEN` for `api.github.com`](https://vmpal.com/docs/containers/sandboxes#use-a-service-credential) on the host. Set the URL and key above. This example requires a Linux or macOS guest with `sh` and `curl`.

```python
from vmpal import Sandbox

with Sandbox.create_from_vm("Dev Mac", allow_domains=["api.github.com"],
                            secrets=["GITHUB_TOKEN"]) as box:
    result = box.exec(["/bin/sh", "-c",
        'curl -fsS -o /dev/null -w "%{http_code}" -H "Authorization: Bearer $GITHUB_TOKEN" '
        '"$SANDBOX_HTTPS_GATEWAY/api.github.com/user"'], check=True)
    print(result.stdout)  # 200 for a valid token
```

The same [options](../README.md#limit-network-access) work with image sandboxes. Commands receive `HTTP_PROXY` and `HTTPS_PROXY` for clients that support them. Use `SANDBOX_HTTPS_GATEWAY` for authenticated requests as shown above. A VM clone’s desktop applications do not automatically inherit a command’s proxy settings.

The SDK requires a local or Fleet client key and a nonempty domain list to request credentials. Pass only variable names in `secrets`. To allow selected domains without credentials, omit `secrets`. For Linux images, choose either a domain list or `network="internet"`. Clones support the domain list only.

For direct HTTP, include these fields in `POST /sandboxes` or `POST /sandboxes/from-vm` at `VMPAL_V1_API_URL`.

```json
{
  "network_policy": {"block_all": true, "allow_domains": ["api.github.com"]},
  "secrets": ["GITHUB_TOKEN"]
}
```

The sandbox receives a placeholder in `GITHUB_TOKEN`. The HTTPS gateway substitutes the token only when the destination matches the saved domain and the sandbox’s network policy allows it.

### Migrating from 0.1.0

Replace both variables in your Python or TypeScript program’s environment and keep their values. Remove the old names before launching the program. The 0.1.0 pairs still work on their own.

| Previous client configuration | Current configuration |
| --- | --- |
| `DAYTONA_V2_API_URL` and `DAYTONA_API_KEY` for a local or Fleet client | `VMPAL_V1_API_URL` and `VMPAL_API_KEY` |
| `VMPAL_SANDBOX_URL` ending in `/v1/sandbox` and `VMPAL_SANDBOX_KEY` for Fleet | `VMPAL_V1_API_URL` and `VMPAL_API_KEY` |

Keep the original variables for a temporary native `/v1` endpoint from `vmpal sandbox api`. For the [official Daytona SDK examples](../Examples/Daytona/), keep the Daytona variables.

## Native API

With Containers running, the local client sends `POST /_vmpal/sandbox-api` to the Unix socket in `VMPAL_SANDBOX_SOCKET`, which defaults to `~/.vmpal/docker.sock`. The response contains a loopback `url` ending in `/v1`, a temporary `key` and `api` set to 1. The port and key change when the engine restarts. Clients using automatic discovery can refresh the connection after a refusal or a 401.

To specify a temporary native endpoint, set `VMPAL_SANDBOX_URL` to the URL ending in `/v1` and `VMPAL_SANDBOX_KEY` to its matching key. The command `vmpal sandbox api` displays the local values. Keep the key out of logs, source control and the sandbox itself.

Send `Authorization: Bearer <key>` with each request. Error responses contain a JSON `message`. Paths are absolute or relative to `/workspace` and cannot include `..` components or line breaks. The `wait` parameter is the maximum time in seconds to wait for a state change.

## Sandboxes

| Request | Result |
| --- | --- |
| `GET /v1` | Engine name, API version and build |
| `GET /v1/sandboxes` | Sandboxes, including those that ended in the past hour unless explicitly deleted |
| `POST /v1/sandboxes?wait=25` | Create a sandbox from an image |
| `POST /v1/sandboxes/from-vm` | [Clone an approved VM](#vm-clones) |
| `GET /v1/sandboxes/{id}?wait=25` | Current state of a sandbox by ID or name |
| `DELETE /v1/sandboxes/{id}` | Remove the sandbox |
| `GET /v1/sandboxes/{id}/hold` | Keep a sandbox created with `hold` alive |

An image create request accepts `image`, `name`, `platform`, `cpus`, `memoryMB`, `diskGB`, `network`, `idleSeconds`, `lifetimeSeconds` and `hold`. The native clients use `network: "off"` by default. Set it to `"internet"` to enable network access. States are `creating`, `ready`, `failed` and `deleted`.

A held sandbox ends five seconds after its last hold connection closes, including after a client crash. A hold connection emits a newline every 15 seconds and an end event when the sandbox ends. A sandbox created with `hold` and no idle timeout stays active while held.

## VM clones

[Prepare the source VM](../README.md#clone-an-existing-vm) on a Mac running VMPal 0.163 or later. An approved macOS, Windows or Linux VM supplies the entire guest disk. Use a clean source free of credentials. The clone starts offline unless you request [specific domains](#shared-service-credentials) with a client key. Shared folders, clipboard sharing and port forwarding stay disabled.

Use `Sandbox.create_from_vm` in [Python](../Examples/VMPal/clone.py), `Sandbox.createFromVM` in [JavaScript](../Examples/VMPal/clone.mjs) or `client.CreateFromVM` in [Go](../Examples/VMPal/clone.go). These methods wait for startup, with a default timeout of ten minutes.

For direct HTTP use, append `/sandboxes/from-vm` to the discovered URL (including `/v1`) or to `VMPAL_V1_API_URL`. Send a bearer key for that endpoint with `Content-Type: application/json`. For example, this request targets one assigned Mac through Fleet.

```json
{
  "vm": "Dev Mac",
  "sourceLocation": "/Volumes/VMs/Templates",
  "location": "/Volumes/VMs/Scratch",
  "computer": "Build Mac",
  "idempotency_key": "a8a4825b-b2c1-4a95-92b9-bcdb0a820201"
}
```

- `vm` accepts a name, UUID or absolute `.vmpal` path on the host. Both library locations are optional. Use registered absolute folder paths.
- `computer` is optional and Fleet-only. Use an assigned Mac’s unique name or UUID. When omitted, Fleet checks the connected, eligible Macs assigned to this client. If two Macs match, the request fails with HTTP 409 before cloning. If the source Mac is full, Fleet queues the request for that Mac only. Specify the computer ID to keep the source fixed even if other Macs go offline.
- Generate a fresh UUID for `idempotency_key` for each clone. Reuse it only to retry the same request after losing its response. The SDKs handle this automatically.

The response includes the clone’s `id` and `state`. While `state` is `creating`, call `GET /sandboxes/{id}?wait=25` at the same endpoint. Continue when `ready`. If `failed`, inspect `error`. Reconnect using the returned clone ID, including its `vm_` prefix. To discard the copy, send `DELETE /sandboxes/{id}`. Clones have no `/hold` connection and expire after inactivity.

Use argument lists for commands, including `["cmd.exe", "/c", "ver"]` for a Windows shell. The guest runs commands as the signed-in user. Leave `stdin` and `user` unset. File paths and `cwd` map `/workspace` to `/tmp/vmpal-workspace` on macOS and Linux or `C:\Users\Public\vmpal-workspace` on Windows. A single download, including a whole archive, is limited to 64 MiB.

## Computer Use

These operations control the desktop inside a running VM clone. Use the clone returned by `create_from_vm`, `createFromVM` or `CreateFromVM`, or reconnect with the clone ID. Linux image sandboxes have no desktop.

| Python | JavaScript / TypeScript | Go |
| --- | --- | --- |
| `box.computer.screenshot()` | `await box.computer.screenshot()` | `box.Computer.Screenshot(ctx)` |
| `box.computer.tree()` | `await box.computer.tree()` | `box.Computer.Tree(ctx)` |
| `box.computer.click(x, y)` | `await box.computer.click(x, y)` | `box.Computer.Click(ctx, x, y)` |
| `box.computer.move(x, y)` | `await box.computer.move(x, y)` | `box.Computer.Move(ctx, x, y)` |
| `box.computer.scroll(x, y, dx, dy)` | `await box.computer.scroll(x, y, dx, dy)` | `box.Computer.Scroll(ctx, x, y, dx, dy)` |
| `box.computer.type("Hello")` | `await box.computer.type("Hello")` | `box.Computer.Type(ctx, "Hello")` |
| `box.computer.press("Enter")` | `await box.computer.press("Enter")` | `box.Computer.Press(ctx, "Enter")` |

- `screenshot` returns PNG bytes. Use integer pixel coordinates from that image, measured from its top left.
- `tree` returns a JSON object with screen and accessibility information. Available elements depend on VMPal Tools, the guest OS and its accessibility permissions.
- Scroll deltas are integer wheel steps from −100 to 100. Positive values move right and down. At least one delta must be nonzero.
- `type` enters 1–5,000 characters using the guest keyboard. `press` sends one key or shortcut such as `Ctrl+C` or `cmd+s`.
- Input events are sent once. If the connection drops, inspect the screen before trying the action again.

For HTTP, send `POST /sandboxes/{id}/computer` with JSON such as `{"action":"click","x":320,"y":450}`. Each request has one `action`. `screenshot` and `tree` take no other fields. `move` and `click` take `x` and `y`. `scroll` also takes `deltaX` and `deltaY`. Use `text` for `type` and `key` for `press`. A screenshot returns `image/png`, a tree returns JSON, and successful input returns `{"ok":true}`.

## Warm pools

[Create a pool](../README.md#prepare-sandboxes-in-advance) with a factory that returns a fresh, ready image sandbox or VM clone. The SDK checks the state before handing it to a caller and attempts one replacement if a prepared instance expired. Use one pool per trust boundary and configuration. The number of ready instances is a reserve, not a limit on the total number of jobs.

| Operation | Python | TypeScript | Go |
| --- | --- | --- | --- |
| Prepare | `with SandboxPool(factory, size=1) as pool:` | `await SandboxPool.create(factory, 1)` | `vmpal.NewPool(ctx, 1, factory)` |
| Take one | `pool.acquire(timeout=30)` | `await pool.acquire({ signal })` | `pool.Acquire(ctx)` |
| Inspect ready, creating and waiting counts | `pool.stats` | `pool.stats()` | `pool.Stats()` |
| Release unused instances | `pool.close()` | `await pool.close()` | `pool.Close(ctx)` |

Up to 32 callers can wait in this process. The reserve uses 1–8 sandbox slots while idle. The factory may run concurrently and should use a consistent endpoint and key throughout the pool’s lifetime. Close the pool on shutdown and clean up acquired sandboxes separately. If a factory fails after creating a resource, the factory must clean it up before returning the error.

## Commands and files

These paths are relative to `/sandboxes/{id}` at the native engine URL or at a VM clone’s local or Fleet client URL.

| Request | Result |
| --- | --- |
| `POST /exec?wait=25` | Start a command |
| `GET /exec/{job}?wait=25&stdout=0&stderr=0` | Read output from the given offsets and check status |
| `POST /exec/{job}/cancel` | Cancel a command |
| `PUT /file?path=…` or `GET /file?path=…` | Write or read the bytes of one file |
| `PUT /archive?path=…` or `GET /archive?path=…` | Transfer a directory as a PAX or GNU tar stream |

The command body takes an argument array in `command` and accepts `cwd`, `env`, `user`, `stdin`, `timeoutSeconds`, `outputLimit` and `idempotencyKey`. Reuse the same idempotency key to recover a job after a dropped connection.

<a id="linux-image-tools-in-javascript-and-go"></a>

## Linux image tools

Use SDK 0.3.0 with a [local Settings or Fleet client](#connect). Before creating a Linux image sandbox, set `VMPAL_V1_API_URL` to the local URL shown in Settings (usually `http://127.0.0.1:39868`) or `https://vmpal.com/v1/sandbox`. Set `VMPAL_API_KEY` to the key issued for that address. Local socket discovery and VM clones still support commands and file transfers through their own routes.

In these tables, `b` is a Linux image sandbox, `p` is a terminal and `client` is a Go client. Await asynchronous JavaScript calls and check each Go error before using the result.

### Files and Git

| Task | Python | JavaScript / TypeScript | Go |
| --- | --- | --- | --- |
| List direct children | `b.files.list("src", depth=1)` | `b.files.list("src", {depth: 1})` | `b.ListFiles(ctx, "src", 1)` |
| Inspect an entry | `b.files.stat(path)` | `b.files.stat(path)` | `b.Stat(ctx, path)` |
| Make a directory | `b.files.mkdir(path)` | `b.files.mkdir(path)` | `b.Mkdir(ctx, path)` |
| Rename | `b.files.move(src, dst)` | `b.files.move(src, dst)` | `b.Move(ctx, src, dst)` |
| Delete a file | `b.files.remove(path)` | `b.files.remove(path)` | `b.Remove(ctx, path, false)` |
| Search text | `b.files.grep(dir, "TODO")` | `b.files.grep(dir, "TODO")` | `b.Grep(ctx, dir, "TODO")` |
| Find files | `b.files.glob(dir, "*.go")` | `b.files.glob(dir, "*.go")` | `b.Glob(ctx, dir, "*.go")` |
| Watch changes | `b.files.watch_dir(dir, on_event, recursive=True)` | `b.files.watchDir(dir, onEvent, {recursive: true})` | `b.Watch(ctx, dir, true, onEvent)` |
| Read a batch | `b.files.read_many(paths)` | `b.files.readMany(paths)` | `b.ReadMany(ctx, paths)` |
| Write a batch | `b.files.write_many({"a.txt": "ok"})` | `b.files.writeMany({"a.txt": "ok"})` | `b.WriteMany(ctx, map[string][]byte{"a.txt": []byte("ok")})` |
| Initialize Git | `b.git.init(dir)` | `b.git.init(dir)` | `b.Git().Init(ctx, dir)` |
| Clone a repository | `b.git.clone(url, dir, depth=1)` | `b.git.clone(url, {path: dir, depth: 1})` | `b.Git().Clone(ctx, url, dir, &vmpal.GitCloneOptions{Depth: 1})` |
| Read Git status | `b.git.status(dir)` | `b.git.status(dir)` | `b.Git().Status(ctx, dir)` |

Relative paths start at `/workspace`. A list depth of 1 returns immediate children. Use a depth of 1–256. To delete an entire directory, pass Python `recursive=True`, JavaScript `{recursive: true}` or Go `true`. The text search matches a literal substring. Glob matches file names recursively. Check `skipped` for files omitted from a search.

Each batch accepts 1–128 distinct files and up to 16 MiB combined. Writes replace each file atomically. A batch can partially succeed, so check both `files` and `errors`. A Python read returns a dictionary of bytes keyed by absolute sandbox path in `result.files`. Use upload and download for large transfers.

Keep the returned watch open while changes are needed. In Python, use `with b.files.watch_dir(dir, on_event) as watch:` or call `watch.stop()` and `watch.wait_for_exit()`. In JavaScript use `await watch.stop()` and `await watch.waitForExit()`. In Go use `watch.Stop()` and `watch.Wait()`. Refresh the directory listing on overflow.

Git requires the Git executable in the image. Clone an existing sandbox repository or supply a URL reachable under the sandbox’s network policy. Keep credentials out of Git URLs. In Python, select a branch with `branch=` or a specific commit with `commit_id=`. Choose one. Use a positive `depth` for a shallow clone.

### Environment updates and commits

These calls use a Linux image sandbox with a Settings or Fleet client key. Install Git in the image for repository operations. The examples use a new repository in the sandbox and never push to a remote.

| Task | Python | JavaScript / TypeScript | Go |
| --- | --- | --- | --- |
| Set a variable | `b.update_env({"STAGE": "test"})` | `b.updateEnv({STAGE: "test"})` | `b.UpdateEnv(ctx, map[string]string{"STAGE": "test"}, nil)` |
| Remove an override | `b.update_env(unset=["STAGE"])` | `b.updateEnv({}, {unset: ["STAGE"]})` | `b.UpdateEnv(ctx, nil, []string{"STAGE"})` |
| Stage files | `b.git.add("repo", ["README.md"])` | `b.git.add("repo", ["README.md"])` | `b.Git().Add(ctx, "repo", []string{"README.md"})` |
| Commit staged changes | `b.git.commit("repo", message, author=name, email=email)` | `b.git.commit("repo", message, {author: name, email})` | `b.Git().Commit(ctx, "repo", message, &vmpal.GitCommitOptions{Author: name, Email: email})` |
| Read commit history | `b.git.history("repo")` | `b.git.history("repo")` | `b.Git().History(ctx, "repo")` |

**Environment.** Updates affect programs launched afterwards. Existing processes and running interpreters keep their environment. A command's own `env` takes precedence. Removing an override can reveal the image's original value. Use an empty string to set an empty value. You can set and unset different names in one call. Use portable names such as `BUILD_ID` and keep the `VMPAL_` prefix reserved. Store credentials as [shared service credentials](#shared-service-credentials).

**Git.** The repository path is relative to `/workspace` unless absolute. The paths passed to add are relative to that repository. Stage a file named `repo/README.md` with `["README.md"]`. A commit includes everything already staged. A commit without changes requires `allow_empty=True` in Python, `allowEmpty: true` in JavaScript or `AllowEmpty: true` in Go.

A successful commit returns a `GitCommitResult` with `hash` (`Hash` in Go). History returns a list of `GitCommit` records from the current HEAD, newest first, with hash, author, email, timestamp and message. The message is the Git subject line. After an interrupted commit, inspect history and status before retrying.

[Install the SDK from this checkout](../README.md#development) and [set the URL and matching key](#connect). Run one of these examples from the repository root. Each creates a file, stages it, commits it and checks the hash in history before deleting the sandbox.

| Example | Command |
| --- | --- |
| [Python](../Examples/VMPal/git/example.py) | `python3 Examples/VMPal/git/example.py` |
| [JavaScript](../Examples/VMPal/git/example.mjs) | `node Examples/VMPal/git/example.mjs` |
| [Go](../Examples/VMPal/git/main.go) | `(cd Go && go run ../Examples/VMPal/git/main.go)` |

### Code sessions and interactive terminals

| Task | Python | JavaScript / TypeScript | Go |
| --- | --- | --- | --- |
| Run Python | `b.run_code("print(6 * 7)")` | `b.runCode("print(6 * 7)")` | `b.RunCode(ctx, "print(6 * 7)", nil)` |
| Open an interpreter | `b.create_code_session(language="python")` | `b.createCodeSession({language: "python"})` | `b.CreateCodeSession(ctx, &vmpal.CodeSessionOptions{Language: "python"})` |
| Use the same interpreter | `b.run_code(code, session_id=session.id)` | `b.runCode(code, {sessionId: session.id})` | `b.RunCode(ctx, code, &vmpal.CodeOptions{SessionID: session.ID})` |
| List sessions | `b.list_code_sessions()` | `b.listCodeSessions()` | `b.ListCodeSessions(ctx)` |
| End a session | `b.delete_code_session(session.id)` | `b.deleteCodeSession(session.id)` | `b.DeleteCodeSession(ctx, session.ID)` |
| Open a terminal | `b.start_pty(cols=100, rows=32)` | `b.startPTY({cols: 100, rows: 32})` | `b.StartPTY(ctx, &vmpal.PTYOptions{Cols: 100, Rows: 32})` |
| Send input | `p.write("pwd\n")` | `p.write("pwd\n")` | `p.Write(ctx, []byte("pwd\n"))` |
| Resize | `p.resize(120, 40)` | `p.resize(120, 40)` | `p.Resize(ctx, 120, 40)` |
| Read output | `p.read(timeout=10)` | `p.read(signal)` | `p.Read(ctx)` |
| Stop or wait | `p.cancel()`, `p.wait(timeout=10)` | `p.cancel()`, `p.wait()` | `p.Cancel(ctx)`, `p.Wait(ctx)` |

Choose an image that has Python for `python` (the default), Node.js for `javascript` or Node.js 22.13+ for `typescript`. By default, calls share one interpreter per language in the sandbox. Each interpreter keeps its variables, initial directory (`cwd`) and environment (`env`). Create a session for an independent task and delete it when finished.

In Python, check `result.ok`, `result.exit_code`, `result.stdout`, `result.stderr` and `result.truncated`. Each entry in `result.outputs` has a `channel` (`display` or `execute_result`) and a `data` dictionary keyed by MIME type. Interpreter exceptions appear in `result.errors` with `ename`, `evalue` and `traceback`. API failures raise `SandboxError`. See the [Python session example](../Python/README.md#linux-image-tools).

A terminal starts the guest’s interactive shell at 80 columns by 24 rows. Pass an argument list to `argv` to start a program directly. You can also set `cwd`, `user`, `env` and `timeout`. Code runs have a default timeout of 600 seconds. A terminal has no process timeout by default. Python and JavaScript take seconds. Go uses `Timeout time.Duration` for both calls and `ExecOptions.TimeoutSeconds` for command execution.

This Python example sends a line to a shell and reads every output chunk, including the final one.

```python
from vmpal import Sandbox

with Sandbox.create("alpine:3.24") as b:
    p = b.start_pty(argv=["sh"], timeout=30)
    p.write("pwd\nexit\n")
    while True:
        chunk = p.read(timeout=10)
        if chunk.truncated:
            print("Some terminal output was dropped.")
        print(chunk.data.decode(errors="replace"), end="")
        if chunk.eof:
            break
    print(p.wait(timeout=10).exit_code)
```

Terminal output contains raw control bytes. Waiting for exit leaves unread output available. In Python, a timeout on `read` or `wait` raises `TimeoutError` and the command keeps running. Call `cancel()` to terminate the process.

### Persistent disks and lifecycle

To retain a disk across stops, pass Python `persistent=True`, JavaScript `{persistent: true}` or Go `&vmpal.CreateOptions{Persistent: true}`. Save the sandbox ID. Use `Sandbox.connect(id)` or `client.Connect(ctx, id)` later to get a handle, then call `boot` on a stopped sandbox or `resume` on a paused one. A Python `with` block deletes the sandbox on exit, including a persistent disk. Keep the handle outside a `with` block when you need the disk later.

| Task | Python | JavaScript / TypeScript | Go |
| --- | --- | --- | --- |
| Stop and keep the disk | `b.stop()` | `b.stop()` | `b.Stop(ctx)` |
| Start a stopped machine | `b.boot()` | `b.boot()` | `b.Boot(ctx)` |
| Restart | `b.restart()` | `b.restart()` | `b.Restart(ctx)` |
| Pause and resume | `b.pause()`, `b.resume()` | `b.pause()`, `b.resume()` | `b.Pause(ctx)`, `b.Resume(ctx)` |
| Change idle policy | `b.set_lifecycle(idle_seconds=600, on_idle_timeout="stop")` | `b.setLifecycle({idleSeconds: 600, onIdleTimeout: "stop"})` | `b.SetLifecycle(ctx, vmpal.LifecyclePolicy{IdleSeconds: 600, OnIdleTimeout: "stop"})` |
| Reset idle timer | `b.reset_idle_timer()` | `b.resetIdleTimer()` | `b.ResetIdleTimer(ctx)` |
| Replace labels | `b.set_labels({"stage": "ci"})` | `b.setLabels({stage: "ci"})` | `b.SetLabels(ctx, map[string]string{"stage": "ci"})` |
| Fork an independent disk | `b.fork("copy")` | `b.fork("copy")` | `b.Fork(ctx, "copy")` |
| Save a local image | `b.capture_image("clean")` | `b.captureImage("clean")` | `b.CaptureImage(ctx, "clean")` |

Use `start` to run a command. Pausing keeps memory while the engine runs. Stop and restart keep disk contents. Time limits still apply. Python accepts `timeout=` in seconds and JavaScript accepts `{timeout, signal}` for lifecycle waits. Cancelling the wait leaves an accepted transition in progress. If a create or fork loses its response before returning an ID, check the sandbox list for the requested name before trying again.

In Python, `Sandbox.create` and `b.set_lifecycle` accept `idle_seconds`, `lifetime_seconds`, `on_idle_timeout`, `on_timeout` and `wake_on_request`. A timeout action can be `"delete"`, `"stop"` or `"pause"`. Stopping, pausing and automatic wake require persistence. To disable idle expiry, set `idle_seconds=-1`. Creation also accepts `labels`, `user` and `env`. Use [host secrets](#shared-service-credentials) for credentials.

Fork and capture require a persistent sandbox on a Mac or Linux host without a volume, secrets or an explicit network policy. The SDK’s default offline setting sends a block-all policy. Only fork or capture a source that can have internet access. Set `network="internet"` in Python, `network: "internet"` in JavaScript or `Network: "internet"` in Go at creation. A fork copies disk contents, including files saved by programs. It starts if the source was running and stays stopped otherwise. A Fleet fork stays on the same host. Delete the fork separately.

### Local disk images and volumes

Use a Settings key on a Mac or Linux host for these operations. Saved images and volumes stay on that host and outlive individual sandboxes.

| Task | Python | JavaScript / TypeScript | Go |
| --- | --- | --- | --- |
| List images | `Sandbox.list_images()` | `Sandbox.listImages()` | `client.ListImages(ctx)` |
| Inspect or delete an image | `Sandbox.get_image(id)`, `Sandbox.delete_image(id)` | `Sandbox.getImage(id)`, `Sandbox.deleteImage(id)` | `client.GetImage(ctx, id)`, `client.DeleteImage(ctx, id)` |
| Create a 1 GiB disk | `Sandbox.create_volume("cache", size_gib=1)` | `Sandbox.createVolume("cache", 1)` | `client.CreateVolume(ctx, "cache", 1)` |
| List volumes | `Sandbox.list_volumes()` | `Sandbox.listVolumes()` | `client.ListVolumes(ctx)` |
| Inspect or delete a volume | `Sandbox.get_volume(id)`, `Sandbox.delete_volume(id)` | `Sandbox.getVolume(id)`, `Sandbox.deleteVolume(id)` | `client.GetVolume(ctx, id)`, `client.DeleteVolume(ctx, id)` |

Pass a saved image’s ID as the image argument to create. To mount a disk, use Python `volumes=[{"volume": disk.id, "mount_path": "/mnt/data"}]`, JavaScript `volumes: [{volume: disk.id, mountPath: "/mnt/data"}]` or Go `Volumes: []vmpal.VolumeMount{{Volume: disk.ID, MountPath: "/mnt/data"}}`.

Choose a disk size of 1–512 GiB and a mount path under `/mnt/<name>`, except `/mnt/scratch`. A sandbox can have one writable volume, and the volume can be attached to only one sandbox at a time. A mounted sandbox can stop but cannot pause. Delete the sandbox to release the volume before mounting it elsewhere. Deleting the volume permanently removes the saved data.

### HTTP previews and metrics

Start your application in the guest before opening its port. Fleet previews need a configured wildcard preview domain.

| Task | Python | JavaScript / TypeScript | Go |
| --- | --- | --- | --- |
| Expose privately | `b.ports.expose(3000)` | `b.ports.expose(3000)` | `b.Ports().Expose(ctx, 3000, nil)` |
| Inspect or list | `b.ports.get(3000)`, `b.ports.list()` | `b.ports.get(3000)`, `b.ports.list()` | `b.Ports().Get(ctx, 3000)`, `b.Ports().List(ctx)` |
| Request a port token | `b.ports.preview_link(3000)` | `b.ports.previewLink(3000)` | `b.Ports().PreviewLink(ctx, 3000)` |
| Create a five-minute link | `b.ports.signed_preview_link(3000, expires_in_seconds=300)` | `b.ports.signedPreviewLink(3000, {expiresInSeconds: 300})` | `b.Ports().SignedPreviewLink(ctx, 3000, &vmpal.SignedPreviewLinkOptions{ExpiresIn: 5*time.Minute})` |
| Revoke all signed links | `b.ports.revoke_signed_preview_links()` | `b.ports.revokeSignedPreviewLinks()` | `b.Ports().RevokeSignedPreviewLinks(ctx)` |
| Remove the port mapping | `b.ports.unexpose(3000)` | `b.ports.unexpose(3000)` | `b.Ports().Unexpose(ctx, 3000)` |
| Get a resource sample | `b.metrics()` | `b.metrics()` | `b.Metrics(ctx)` |

Send the private link’s `token` to its `url` in the `x-daytona-preview-token` header. Keep your VMPal API key out of guest application requests. A signed URL grants access on its own. Its default lifetime is 60 seconds, with a range of 1–604800 whole seconds. Keep private tokens and signed URLs out of logs. Revoke signed URLs separately from removing port mappings.

Ports range from 1 to 65535. Exposure is private by default. Use Python `public=True` or JavaScript `{public: true}` only when anyone should be able to reach the service. Requesting a token for an existing public port leaves it public. Call `expose` again with private settings to restrict access.

Metrics include a timestamp, CPU count and utilization from 0 to 1, plus used and total memory and disk bytes. For example, `b.metrics().memory_usage_bytes` reads current memory use in Python.

## Go SDK

[Install the native Go module](../README.md#go). A zero-value `vmpal.Client` reads `VMPAL_V1_API_URL` and `VMPAL_API_KEY` or discovers the local engine when unset. To configure a client explicitly, set `URL` and `Key` together. An explicit URL ending in `/v1` selects the native API. Set `Socket` alone to force local discovery. A client can be shared between goroutines.

- `client.CreateFromVM(ctx, "Dev Mac", nil)` creates a VM clone. Use `client.Connect(ctx, box.ID)` to reconnect to a clone. See [VM clones](#vm-clones) for restrictions.
- `client.Create(ctx, image, opts)` waits for a ready sandbox. The default timeout is ten minutes. Call `box.Delete(ctx)` when done. If your task has a deadline, use a separate cleanup context so you can still delete the sandbox after the deadline.
- To reconnect later, create with `&vmpal.CreateOptions{Name: "build", Keep: true}` and use `client.Connect(ctx, "build")`. Time limits still apply. Use `client.List(ctx)` to find IDs and `box.Info(ctx)` to check state and command history.
- `box.Exec(ctx, []string{"go", "test", "./..."}, opts)` waits for completion. The image must include the executable. Pass `[]string{"sh", "-c", script}` for shell syntax. `ExecOptions` accepts `Cwd`, `Env`, `User`, `Stdin`, `TimeoutSeconds`, `OutputLimit`, `OnStdout` and `OnStderr`. Use `Check: true` to return a `*vmpal.CommandFailed` on an unsuccessful exit. Otherwise inspect `result.OK`, `result.State` and `result.ExitCode`.
- `box.Start(ctx, argv, opts)` returns a command with `Running(ctx)`, `Wait(ctx)` and `Cancel(ctx)`. Cancelling a wait leaves the command running. You can wait again.
- `box.WriteFile(ctx, "input.txt", data)` and `box.ReadFile(ctx, "output.txt")` work with bytes. `box.Upload(ctx, "./src", "/workspace")` copies a directory’s contents. `box.Download(ctx, "/workspace/out", "./results")` merges into a local directory and can replace files. Use a fresh destination and review files before running them.

Run `go test -race ./...` in `Go/` for the native tests. Run `python3 Tests/libraries.py --offline go` from the repository root to check the Go SDK against the same test engine as the Python and TypeScript clients.

## Integration tests

Use only a disposable engine. Set `VMPAL_SANDBOX_SOCKET` to its dedicated socket, or supply its native URL and key together. Choose one method and unset the other variables. Both commands create and delete sandboxes.

```sh
python3 Tests/api.py --disposable
python3 Tests/libraries.py --disposable
```
