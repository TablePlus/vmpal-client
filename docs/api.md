# VMPal sandbox API v1

The Python, TypeScript and Go libraries use the native API below for local engines on macOS and Linux. Python and TypeScript also speak VMPal's Daytona-compatible protocol. Go programs can use the [Daytona Go example](../Examples/Daytona/main.go) for a client created in Settings or Fleet.

## Connect

With VMPal SDK 0.2.0 or later, [Python](../Examples/VMPal/example.py) and [TypeScript](../Examples/VMPal/example.mjs) programs use the same code for local and Fleet sandboxes. Pick one configuration before starting the program and keep it unchanged until all sandboxes are closed.

| Target | Environment |
| --- | --- |
| Local discovery on macOS or Linux | Start Containers in VMPal. Leave sandbox URLs and keys unset. |
| Local client on Windows, macOS or Linux | Open **Settings › Sandboxes › Add Client**. Set `VMPAL_V1_API_URL` to the URL shown there (usually `http://127.0.0.1:39868`) and `VMPAL_API_KEY` to the key from VMPal. |
| Fleet | In **Fleet › Sandboxes**, an administrator chooses **Add Client** and selects computers. Set `VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox` and `VMPAL_API_KEY` to the Fleet client key. |

Set the URL and key in the calling process. VMPal shows the key once. Keep it out of logs, shell history, source code and the sandbox. The SDKs reject mixed or incomplete pairs. A connection failure never falls back to local discovery.

Use Python’s `with` block or a TypeScript `finally` block to delete each sandbox. Client-key sessions have no native hold connection. If the caller crashes, the sandbox stays until its idle or lifetime limit. Copying directories through a client-key endpoint requires `tar` in the sandbox image. The toolbox manages its own log limit, so omit `output_limit` or `outputLimit`.

For `vmpal-workspace`, pass `--client` to send files to a configured local or Fleet client. Review the [working tree export](../README.md#run-a-git-working-tree) before sending any files.

### Fleet computers and keys

Fleet chooses one assigned computer per sandbox. You can create a client without computers, but it cannot create sandboxes until you assign one. Choose **Add Computer** on its card and confirm if prompted to turn on sandboxes. Your program needs only the URL and key. No client ID is required.

**Rotate Key** immediately revokes the old key, including for queued requests. Copy the new key before closing the dialog. Update `VMPAL_API_KEY` in each calling program or `DAYTONA_API_KEY` for the official Daytona SDK. Assigned computers and running sandboxes stay in place.

When all eligible computers are at capacity, Fleet queues a create request for up to 30 seconds. A shorter request timeout can end the wait sooner. If capacity is still unavailable or the queue is full, Fleet returns `HTTP 429`. Invalid authentication, missing secrets and offline computers alone do not trigger a wait.

### Shared service credentials

An administrator saves each secret once per computer, with a variable name, value and one exact HTTPS domain. Any local or Fleet client authorized on that computer can request the secret by name. Keep the service token on the host and the VMPal client key in the calling program.

The Python and TypeScript `Sandbox.create` methods have no `secrets` option. Use the [client-key HTTP API](https://vmpal.com/docs/containers/sandboxes#use-a-service-credential) to request a secret explicitly. For example, include these fields with your image in `POST /sandboxes` at `VMPAL_V1_API_URL`.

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

Keep the original variables for a temporary native `/v1` endpoint from `vmpal sandbox api`. The [native Go SDK](#go-sdk) and [official Daytona SDK examples](../Examples/Daytona/) also keep their existing configuration.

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
| `GET /v1/sandboxes/{id}?wait=25` | Current state of a sandbox by ID or name |
| `DELETE /v1/sandboxes/{id}` | Remove the sandbox |
| `GET /v1/sandboxes/{id}/hold` | Keep a sandbox created with `hold` alive |

A create request accepts `image`, `name`, `platform`, `cpus`, `memoryMB`, `diskGB`, `network`, `idleSeconds`, `lifetimeSeconds` and `hold`. The native clients use `network: "off"` by default. Set it to `"internet"` to enable network access. States are `creating`, `ready`, `failed` and `deleted`.

A held sandbox ends five seconds after its last hold connection closes, including after a client crash. A hold connection emits a newline every 15 seconds and an end event when the sandbox ends. A sandbox created with `hold` and no idle timeout stays active while held.

## Commands and files

These paths are relative to `/v1/sandboxes/{id}`.

| Request | Result |
| --- | --- |
| `POST /exec?wait=25` | Start a command |
| `GET /exec/{job}?wait=25&stdout=0&stderr=0` | Read output from the given offsets and check status |
| `POST /exec/{job}/cancel` | Cancel a command |
| `PUT /file?path=…` or `GET /file?path=…` | Write or read the bytes of one file |
| `PUT /archive?path=…` or `GET /archive?path=…` | Transfer a directory as a PAX or GNU tar stream |

The command body takes an argument array in `command` and accepts `cwd`, `env`, `user`, `stdin`, `timeoutSeconds`, `outputLimit` and `idempotencyKey`. Reuse the same idempotency key to recover a job after a dropped connection.

## Go SDK

[Install the native Go module](../README.md#go). A zero-value `vmpal.Client` uses `VMPAL_SANDBOX_URL` and `VMPAL_SANDBOX_KEY` or the local socket above. For an explicit endpoint, set the client’s `URL` and `Key` together. Leave them empty to use `Socket`. A client can be shared between goroutines.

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
