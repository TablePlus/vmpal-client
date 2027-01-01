# VMPal sandbox API v1

For commands on a real computer, use the [Fleet client](fleet.md) with a separate Fleet API token.

The Python, TypeScript and Go SDKs use the native API below for local discovery on macOS and Linux. From SDK 0.3.0, all three run Linux images and [VM clones](#vm-clones) with either a local or Fleet key. Keyed Linux image requests use VMPal’s Daytona-compatible API. VM clones use VMPal’s own commands, files and [Computer Use](#computer-use) routes on every endpoint.

For deferred startup, search, live process logs, process and terminal recovery, Git operations, signed file links, ports, scoped access tokens and conditional updates to network policy and secrets, see [Managing Agent Sandbox jobs](advanced.md).

## Connect

Use the same [Python](../Examples/VMPal/example.py), [JavaScript](../Examples/VMPal/example.mjs) or [Go](../README.md#go) code locally or through Fleet. The `Sandbox` shortcuts in Python and JavaScript and the zero-value Go client read the environment on each top-level call. Each returned sandbox keeps its original credentials or discovery socket. Use [explicit clients](#use-local-and-fleet-together) to work with multiple endpoints concurrently.

| Target | Environment |
| --- | --- |
| Local discovery on macOS or Linux | Start Containers in VMPal. Leave sandbox URLs and keys unset. |
| Local client on Windows, macOS or Linux | Open **Settings › Sandboxes › Add Client**. Set `VMPAL_V1_API_URL` to the URL shown there (usually `http://127.0.0.1:39868`) and `VMPAL_API_KEY` to the key from VMPal. |
| Fleet | In **Fleet › Sandboxes**, an administrator chooses **Add Client** and selects computers. Set `VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox` and `VMPAL_API_KEY` to the Fleet client key. |

Set the URL and key in the calling process. VMPal shows the key once. Keep it out of logs, shell history, source code and the sandbox. The SDKs reject incomplete pairs and ignore Daytona settings. A connection failure never falls back to local discovery.

Use a Python context manager, a JavaScript `finally` block or a Go `defer` to delete each sandbox. Client-key sessions have no native hold connection. If the caller crashes, the sandbox stays until its idle or lifetime limit. When uploading one file, use `/workspace` as the destination to keep its original name, or specify a full file path to rename it. Uploading a directory copies its contents. Copying directories through a client-key endpoint requires `tar` in the sandbox image. The toolbox manages its own log limit, so omit `output_limit` or `outputLimit`.

For `vmpal-workspace`, pass `--client` to send image jobs to the configured VMPal endpoint. Omit the flag and unset both VMPal variables to run locally with discovery. Review the [working tree export](../README.md#run-a-git-working-tree) before sending files.

### Use local and Fleet together

Use one client for each URL and key pair. For example, a CI worker can test on this computer and a Fleet computer at the same time. The following examples list the sandboxes visible to each client. Store the two keys in your program’s secret store. Here the program reads them from `LOCAL_KEY` and `FLEET_KEY`. Substitute the address shown in Settings if you changed the local port.

```python
import os
from vmpal import SandboxClient

local = SandboxClient(url="http://127.0.0.1:39868", api_key=os.environ["LOCAL_KEY"])
fleet = SandboxClient(url="https://vmpal.com/v1/sandbox", api_key=os.environ["FLEET_KEY"])
print(len(local.list()), len(fleet.list()))
```

```js
import { SandboxClient } from "@tableplus/vmpal";

const local = new SandboxClient({ url: "http://127.0.0.1:39868", apiKey: process.env.LOCAL_KEY });
const fleet = new SandboxClient({ url: "https://vmpal.com/v1/sandbox", apiKey: process.env.FLEET_KEY });
const [onThisComputer, onFleet] = await Promise.all([local.list(), fleet.list()]);
console.log(onThisComputer.length, onFleet.length);
```

In Go, use `context`, `fmt`, `os` and `github.com/TablePlus/vmpal-client/Go` (imported as `vmpal`).

```go
func counts(ctx context.Context) error {
    local := &vmpal.Client{URL: "http://127.0.0.1:39868", Key: os.Getenv("LOCAL_KEY")}
    fleet := &vmpal.Client{URL: "https://vmpal.com/v1/sandbox", Key: os.Getenv("FLEET_KEY")}
    a, err := local.List(ctx)
    if err != nil { return err }
    b, err := fleet.List(ctx)
    if err != nil { return err }
    fmt.Println(len(a), len(b))
    return nil
}
```

Use the same client to create, list and reconnect. For a warm pool, call the chosen client’s create method in its factory. For native discovery on macOS or Linux, pass the absolute path to the engine socket with `SandboxClient(socket=path)`, `new SandboxClient({socket: path})` or `&vmpal.Client{Socket: path}`.

### Retry a create without duplicating the sandbox

Save a unique request ID with the job **before** sending the first request. If the response is lost, send the same options and ID to the same client. A UUID works for both images and VM clones. Two callers can receive the same sandbox. Give one caller responsibility for deleting it.

| Task | Python | JavaScript | Go |
| --- | --- | --- | --- |
| Create from an image | `client.create(image, idempotency_key=job_id)` | `await client.create(image, {idempotencyKey: jobId})` | `client.Create(ctx, image, &vmpal.CreateOptions{IdempotencyKey: jobID})` |
| Clone a VM | `client.create_from_vm(vm, idempotency_key=job_id)` | `await client.createFromVM(vm, {idempotencyKey: jobId})` | `client.CreateFromVM(ctx, vm, &vmpal.CloneOptions{IdempotencyKey: jobID})` |

- Image creation accepts 1–512 visible ASCII characters without spaces and requires a Settings or Fleet key for this option. Clones accept a hyphenated UUID, including with native discovery on macOS and Linux.
- Omit the ID for a new request. Use a new ID when changing the inputs. A reused ID with different inputs can return HTTP 409.
- For a local build, pass the ID in the sandbox creation options. The build itself can run again. To avoid rebuilding, keep the image ID and retry creation from that ID.

### Fleet computers and keys

Fleet chooses one assigned computer per sandbox. You can create a client without computers, but it cannot create sandboxes until you assign one. Choose **Add Computer** on its card and confirm if prompted to turn on sandboxes. Your program needs only the URL and key. No client ID is required.

**Smart Host Selection** runs automatically on Fleet. For Linux images, specify `platform` (`Platform` in Go) when architecture matters, for example `linux/amd64`. Fleet considers only assigned, online computers that support it. It checks CPU and memory fit and host slot limits, then prefers native execution and adequate disk space. It compares projected CPU, memory and slot usage, giving a small preference to a computer where this client recently used the same image. These estimates use the last reported inventory. The computer checks actual capacity. A repeated request with an existing reservation, a disk fork or a VM clone stays on the original computer.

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

### Updating older programs

- For VMPal clients, replace `VMPAL_SANDBOX_URL` and `VMPAL_SANDBOX_KEY` with `VMPAL_V1_API_URL` and `VMPAL_API_KEY` from Settings or Fleet. For a temporary native `/v1` address, use socket discovery instead. Old VMPal names alone cause a configuration error.
- Keep `DAYTONA_V2_API_URL` and `DAYTONA_API_KEY` for the [Daytona SDK](../Examples/Daytona/). A VMPal program with only these variables uses local discovery. To send work to Fleet, configure the VMPal pair explicitly.
- Replace `vmpal-workspace --daytona` with `vmpal-workspace --client` and the VMPal pair. The workspace CLI now uses the VMPal SDK for all image jobs.
- Move terminal calls from `box.start_pty()`, `box.startPTY()` or `box.StartPTY(ctx, nil)` to `box.pty.start()` in Python and JavaScript or `box.PTY().Start(ctx, nil)` in Go.
- Replace the shell helpers `get_session` and `delete_session` (and their JavaScript and Go equivalents) with a [reconnected shell](advanced.md#reconnect-to-a-process-shell-or-terminal). Call `get` and `delete` on that handle.

## Native API

With Containers running, the local client sends `POST /_vmpal/sandbox-api` to the Unix socket in `VMPAL_SANDBOX_SOCKET`, which defaults to `~/.vmpal/docker.sock`. The response contains a loopback `url` ending in `/v1`, a temporary `key` and `api` set to 1. The port and key change when the engine restarts. Clients using automatic discovery can refresh the connection after a refusal or a 401.

For direct HTTP clients, `vmpal sandbox api --json` prints the temporary native URL and key. Keep that response private. The Settings endpoint uses its own client key.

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

## Run a test on several operating systems

Use a Linux image and the names of two VMs you have already set up on a Mac. This example checks Python on all three systems. Each job gets a fresh sandbox. A failed command leaves the other jobs running.

```python
from vmpal import MatrixTarget, Sandbox

jobs = [
    MatrixTarget("Linux", image="python:3.12-slim"),
    MatrixTarget("macOS", vm="Dev Mac"),
    MatrixTarget("Windows", vm="Windows 11", command=["py", "--version"]),
]
rows = Sandbox.run_matrix(["python3", "--version"], jobs, parallelism=3)
for row in rows:
    print(row.name, row.ok, row.result.exit_code if row.result else "could not run")
if not all(row.ok for row in rows):
    raise SystemExit(1)
```

```js
import { Sandbox } from "@tableplus/vmpal"

const rows = await Sandbox.runMatrix(["python3", "--version"], [
  {name: "Linux", image: "python:3.12-slim"},
  {name: "macOS", vm: "Dev Mac"},
  {name: "Windows", vm: "Windows 11", command: ["py", "--version"]},
])
if (rows.some(row => !row.ok)) process.exitCode = 1
```

```go
rows, err := client.RunMatrix(ctx, []string{"python3", "--version"}, []vmpal.MatrixTarget{
    {Name: "Linux", Image: "python:3.12-slim"},
    {Name: "macOS", VM: "Dev Mac"},
    {Name: "Windows", VM: "Windows 11", Command: []string{"py", "--version"}},
}, &vmpal.MatrixOptions{Parallelism: 3})
if err != nil {
    return err
}
for _, row := range rows {
    if !row.OK() {
        return fmt.Errorf("%s failed", row.Name)
    }
}
```

Supply an argument list and a unique label per target. Prepare your test files in the image or VM first. No local project files are uploaded automatically. To disambiguate a VM, set `computer` to its Fleet computer and `source_location` to its library folder (`sourceLocation` in JavaScript, `Computer` and `SourceLocation` in Go). Set `cwd` or `Cwd` for the guest working directory.

Up to three targets run at once by default. Choose 1–16 workers to fit your hardware. Results stay in input order. Each includes a sandbox ID when available, command output and any setup or cleanup error. The SDK requests deletion after every job. Capture any output you need in the command result.

## Open a browser terminal or ask for help

Start with a **Settings** or **Fleet** sandbox client key. Use a trusted private channel to send links to the operator. Anyone with the full link can use its permissions. Keep it out of prompts, logs and issue trackers. Links default to ten minutes and expire after at most one hour. A local address works only on that computer.

| Task | Python | JavaScript | Go |
| --- | --- | --- | --- |
| Open a Linux shell | `box.web_terminal()` | `await box.webTerminal()` | `box.WebTerminal(ctx, nil)` |
| Start a Linux desktop | `box.start_desktop()` | `await box.startDesktop()` | `box.StartDesktop(ctx)` |
| Check the desktop | `box.desktop_status()` | `await box.desktopStatus()` | `box.DesktopStatus(ctx)` |
| Stop the desktop | `box.stop_desktop()` | `await box.stopDesktop()` | `box.StopDesktop(ctx)` |
| Wait for a person | `box.request_handoff(on_link=share)` | `await box.requestHandoff({onLink: share})` | `box.RequestHandoff(ctx, &vmpal.HandoffOptions{OnLink: share})` |

**Web Terminal** gives the operator a single shell in `/workspace` on a running Linux image. Share `link.url` (`link.URL` in Go) once. This is a plain-text PTY. Disconnect to close the shell. Generate a new link to reconnect.

**Linux Desktop** starts an X11 display inside a prepared Linux image. Use the [example Dockerfile and test](https://github.com/TablePlus/vmpal-client/tree/main/Examples/VMPal/linux-desktop) for Xvfb, Openbox, xdotool, scrot and xterm. Then use Computer Use to take screenshots, click or type, and Live View to watch. For desktop MCP on Linux, explicitly request `desktop:view` and optionally `desktop:input`. VM accessibility trees and recording tools are separate.

**Human takeover** works on a running VM desktop or a Linux image after desktop startup. When a test needs a login, have your callback deliver the link privately and return promptly. In Go, `share` takes a `*vmpal.LiveView` and returns an error. The operator chooses **Take Control**, finishes the step and clicks **Return Control**. The waiting call resumes only after that confirmation. Losing the tab releases input without confirming completion. Handle timeout or cancellation as an unfinished step. The wait pauses the calling workflow. Other commands can still run.

## Build a local image

Start Containers in VMPal on macOS or Linux. Use local discovery or the URL and key from **Settings › Sandboxes** on that computer. Your program also needs access to the local VMPal Docker socket. The SDK sends the build to the socket and starts the sandbox by the full image ID. For remote builds, see [Fleet](#build-on-a-fleet-computer).

### Build and run

The following example copies one file into the build, converts its contents to uppercase, and prints `HELLO FROM VMPAL!` from the resulting sandbox. See the complete examples for [Python](../Examples/VMPal/build/example.py), [JavaScript](../Examples/VMPal/build/example.mjs) and [Go](../Examples/VMPal/build/main.go).

```python
from vmpal import Sandbox

dockerfile = """FROM alpine:3.24
COPY input.txt /input.txt
RUN tr '[:lower:]' '[:upper:]' < /input.txt > /message.txt
"""
with Sandbox.create_from_build(dockerfile, files={"input.txt": "Hello from VMPal!"}) as box:
    print(box.exec(["cat", "/message.txt"], check=True).stdout.strip())
```

| Task | Python | JavaScript / TypeScript | Go |
| --- | --- | --- | --- |
| Build an image | `Sandbox.build_image(text, files=files)` | `await Sandbox.buildImage(text, {files})` | `client.BuildImage(ctx, text, &vmpal.BuildOptions{Files: files})` |
| Build and start a sandbox | `Sandbox.create_from_build(text, files=files)` | `await Sandbox.createFromBuild(text, {files}, options)` | `client.CreateFromBuild(ctx, text, build, options)` |
| Reuse an image | `Sandbox.create(result.image_id)` | `await Sandbox.create(result.imageID)` | `client.Create(ctx, result.ImageID, nil)` |
| Read the original handle’s build output | `box.build_logs()` | `box.buildLogs()` | `box.BuildLogs()` |
| List recent builds | `Sandbox.list_builds()` | `Sandbox.listBuilds()` | `client.ListBuilds("")` |
| Forget build history | `Sandbox.clear_builds()` | `Sandbox.clearBuilds()` | `client.ClearBuilds()` |

Pass Dockerfile text and an explicit map of relative file paths. The SDK never adds your working directory. Python accepts text or bytes, JavaScript accepts text or `Uint8Array`, and Go accepts `map[string][]byte`. Paths use forward slashes, up to 100 UTF-8 bytes per path. Include at most 1,024 files. The Dockerfile can use up to 1 MiB and the total input up to 16 MiB. Files are regular files with mode `0644`. Use `RUN chmod` in the Dockerfile for an executable.

### Build options and logs

- Use a Dockerfile you trust. The build runs in the local container engine before the sandbox exists. Keep secrets out of the Dockerfile, files and logs.
- Build steps default to `networkmode=none`. Pulling a base image can still require registry access. For package installs, explicitly allow `"internet"` in the build options. In Python use `build_network` with `create_from_build` or `network` with `build_image`. In JavaScript and Go use `network` or `Network` on the build options. The new sandbox has its own network setting.
- Use `linux/arm64` or `linux/amd64` to select the target platform. Build and startup have separate timeouts. Builds default to ten minutes. Python uses `build_timeout` on `create_from_build` and `timeout` on `build_image`. JavaScript takes `timeout` in seconds, and Go takes `Timeout` as a duration.
- Set `on_log`, `onLog` or `OnLog` to receive output as it arrives. On a build error, inspect the newest history entry for details. A failed build starts no sandbox. Build and startup are separate operations, so startup can still fail after a successful build.
- History keeps the last 20 completed attempts in memory, newest first, for each explicit client. The `Sandbox` shortcuts share a default history within the Python process or JavaScript module. Pass a full image ID to filter successful builds. Each record includes a build ID, image ID on success, status (`ready` or `failed`), start time, duration, the last 64 KiB of output and a truncation flag. The handle returned by build and start keeps its own copy of the log.
- Deleting the sandbox or clearing the history leaves the local Docker image available for reuse. A built image is separate from a [saved sandbox disk](#local-disk-images-and-volumes).

### Build on a Fleet computer

Assign a Mac, Linux or Windows computer to your sandbox client. To enable remote builds, start the **host** sandbox helper with `VMPAL_FLEET_BUILDS=1` in its environment. This gives assigned clients permission to run build steps. Leave it unset on hosts that should only start existing images.

Use the Fleet URL (`https://vmpal.com/v1/sandbox`) and your Fleet sandbox client key. Give each build a unique name. This explicitly allows the SDK to upload the Dockerfile and the files you specify. Without a Fleet name, the SDK expects a local build.

```python
from uuid import uuid4
from vmpal import Sandbox

image = Sandbox.build_image(
    "FROM alpine:3.24\nCOPY message /message\nRUN cp /message /ready",
    files={"message": "ready"},
    fleet_name="ci-" + uuid4().hex,
)
try:
    with Sandbox.create(image.image_id) as box:
        assert box.exec(["cat", "/ready"], check=True).stdout == "ready"
finally:
    Sandbox.delete_image(image.image_id)
```

JavaScript uses `await client.buildImage(text, {files, fleetName: name})`. Go uses `client.BuildImage(ctx, text, &vmpal.BuildOptions{Files: files, FleetName: name})`. The same build options work with `create_from_build`, `createFromBuild` and `CreateFromBuild`.

Fleet supports one official Docker Hub base image, `WORKDIR`, `COPY` and shell-form `RUN`. The temporary builder runs offline. Pulling the base image may still need registry access. Only disk changes persist. Use explicit paths in tests. Build logs contain step summaries. The build deadline is ten minutes. If a proxy times out first, check the image by name before retrying.

Fleet can also capture a compatible persistent disk with `box.capture_image(name)`, `box.captureImage(name)` or `box.CaptureImage(ctx, name)`. Use the same client to list, inspect, launch and delete saved images. Each image stays on the computer that created it. Keep that computer assigned and online. Deleting a sandbox leaves its saved image available.

### Route jobs with secrets

For a new Linux image job, Fleet checks the requested secret names against each candidate host and any explicit allowed domains before reserving a slot. It skips hosts that cannot supply all the requested bindings. Only the next eligible host is queried. The actual credentials stay on the host. The HTTPS gateway still verifies the destination when a request is sent. A VM clone, fork or saved disk stays on its original computer. Provision its credentials there.

### Follow sandbox activity in Fleet

Open **Fleet › Sandboxes** and expand **Agent activity** under a client. Admins can see its latest 100 actions in seven days, including the computer, sandbox ID, time and HTTP status for API requests. Reopen to refresh. A successful command submission does not tell you the exit code. Read the SDK result for that. The timeline omits command text, file contents, keystrokes, credentials and screen images.

Under **Webhooks**, choose **Add Webhook** and select **Sandboxes**. Choose JSON, Slack or Teams. Fleet sends `sandbox.created` when it records the new ID, `sandbox.failed` on a failed start, `sandbox.ended` when the sandbox ends and `sandbox.lost` when Fleet marks it lost. Wait for the sandbox to be ready before using it.

For JSON, save the signing key when you create the webhook. Check `X-VMPal-Signature` against the raw request body. The header contains `t=<Unix seconds>,v1=<hex digest>`. Compute HMAC-SHA256 with the signing key over the timestamp, a period and the raw body. Compare in constant time and reject stale timestamps. Use `X-VMPal-Delivery` to deduplicate retries. The payload includes `type`, `occurredAt`, `sandbox.id`, `sandbox.clientId` and `computer.id`. Return a 2xx response after accepting the event.

## VM clones

[Prepare the source VM](../README.md#clone-an-existing-vm) on a host with the updated sandbox engine. An approved macOS, Windows or Linux VM supplies the entire guest disk. Use a clean source free of credentials. VM clones run offline. Only Mac hosts can enable [specific domains](#shared-service-credentials) for a clone with a client key. Shared folders, clipboard sharing and port forwarding stay disabled.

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

- `vm` accepts a name, UUID or absolute `.vmpal` path on the host. Both library locations are optional. Use registered absolute folder paths such as `D:\VMs` on Windows or `/mnt/vms` on Linux. Shut down a Windows host’s source VM first.
- `computer` is optional and Fleet-only. Use an assigned computer’s unique name or UUID. When omitted, Fleet checks the connected, eligible computers assigned to this client. If two computers match, the request fails with HTTP 409 before cloning. If the source computer is full, Fleet queues the request on that computer. Specify the computer ID to keep the source fixed even if other computers go offline.
- Generate a fresh UUID for `idempotency_key` for each clone. Reuse it only to retry the same request after losing its response. The SDKs handle this automatically.

The response includes the clone’s `id` and `state`. While `state` is `creating`, call `GET /sandboxes/{id}?wait=25` at the same endpoint. Continue when `ready`. If `failed`, inspect `error`. Reconnect using the returned clone ID, including its `vm_` prefix. To discard the copy, send `DELETE /sandboxes/{id}`. Clones have no `/hold` connection and expire after inactivity.

Use argument lists for commands, including `["cmd.exe", "/c", "ver"]` for a Windows shell. The guest runs commands as the signed-in user. Leave `stdin` and `user` unset. File paths and `cwd` map `/workspace` to `/tmp/vmpal-workspace` on macOS and Linux or `C:\Users\Public\vmpal-workspace` on Windows. A single download, including a whole archive, is limited to 64 MiB.

## Computer Use

Update VMPal on the **computer hosting the [VM clone](#vm-clones)**. You can control a macOS, Windows or Linux desktop from a program on that computer or [through Fleet](#connect). Input stays inside the clone. For a Linux image, [start an X11 desktop](#open-a-browser-terminal-or-ask-for-help).

For a Linux VM on a Windows host, sign in to X11 on `:0` with `xdotool` and `scrot` installed. You can use screenshots, recordings, window bounds and coordinate input. Element lookup returns no controls. Text waits and actions on controls are unavailable.

Use `ui = box.computer` in Python, `const ui = box.computer` in JavaScript or `ui := box.Computer` in Go. Keep that handle for the whole interaction. Each connection to the clone starts a new desktop session with its own element references and held input. Run actions one at a time.

### Wait for a control and verify input

Suppose a test app opens a form with a **Project name** field and a **Save** button. The button starts disabled. VMPal waits on the computer hosting the clone, so even over Fleet the script sends just one request per step. Use the names and roles shown by the guest's accessibility tree. For Chromium forms in a Linux guest, update VMPal Tools inside the VM and confirm the field shows the `editable` state.

```python
ui = box.computer
try:
    ui.fill("Project name", "Demo")
    ui.smart_click("Save", role="button")
    ui.wait_for_text("Project saved", timeout_ms=15000)
except Exception:
    report = ui.capture_failure()
    print(report.steps)
    raise
```

```js
const ui = box.computer;
try {
  await ui.fill("Project name", "Demo");
  await ui.smartClick("Save", { role: "button" });
  await ui.waitForText("Project saved", { timeoutMs: 15000 });
} catch (error) {
  const report = await ui.captureFailure();
  console.error(report.steps);
  throw error;
}
```

```go
func saveProject(ctx context.Context, box *vmpal.Sandbox) (err error) {
    ui := box.Computer
    defer func() {
        if err != nil {
            capture, cancel := context.WithTimeout(context.Background(), 5*time.Second)
            defer cancel()
            report := ui.CaptureFailure(capture, nil)
            log.Print(report.Steps)
        }
    }()
    if err = ui.Fill(ctx, "Project name", "Demo"); err != nil {
        return err
    }
    if err = ui.SmartClick(ctx, "Save", vmpal.ElementOptions{Role: "button"}); err != nil {
        return err
    }
    return ui.WaitForText(ctx, "Project saved", vmpal.TextWaitOptions{Timeout: 15*time.Second})
}
```

| Python | JavaScript / TypeScript | Go |
| --- | --- | --- |
| `ui.wait_for_element("Save")` | `await ui.waitForElement("Save")` | `ui.WaitForElement(ctx, "Save")` |
| `ui.smart_click("Save")` | `await ui.smartClick("Save")` | `ui.SmartClick(ctx, "Save")` |
| `ui.fill("Project name", "Demo")` | `await ui.fill("Project name", "Demo")` | `ui.Fill(ctx, "Project name", "Demo")` |
| `ui.wait_for_text("Saving", gone=True)` | `await ui.waitForText("Saving", {gone: true})` | `ui.WaitForText(ctx, "Saving", vmpal.TextWaitOptions{Gone: true})` |
| `ui.wait_for_idle()` | `await ui.waitForIdle()` | `ui.WaitForIdle(ctx)` |
| `ui.capture_failure(result)` | `await ui.captureFailure(result)` | `ui.CaptureFailure(ctx, result)` |

- **Wait for an element** returns the unique enabled control. Smart Click and Fill also wait for its position to stabilize. Names and optional roles match exactly, ignoring case. Multiple matches fail immediately. Use `find` and inspect their references.
- **Fill** checks focus, replaces the text once, then reads the field back. It requires an editable, non-password field. Use `""` to clear. The guest clips long values, so verification accepts one line of up to 159 UTF-16 code units. If a field hides or reformats its value, verification can fail after the edit. Inspect the guest before trying again. For longer input use `set_value`, `setValue` or `SetValue` with a reference and check the result separately.
- **Wait for text** uses screen text recognition. **Wait for idle** checks that the display has settled for 300 ms. To confirm a task finished, wait for a specific result. Each wait defaults to 10 seconds and accepts 1–30,000 ms. Pass `timeout_ms` in Python or `{timeoutMs: 15000}` in JavaScript. In Go, use `ElementOptions.Timeout`, `TextWaitOptions.Timeout` or a duration directly for `WaitForIdle`.
- **Capture failure** before deleting the clone. The SDK keeps the last 32 desktop requests on this handle in memory. Each step records the action, elapsed milliseconds and whether the reply confirmed success. No arguments, field values or error messages appear in the timeline. An unconfirmed click may still have happened.
- Capture reads the screenshot and tree independently. Check `unavailable` (`Unavailable` in Go) for missing items. Pass a command result to include its exit code and output, or omit it (`nil` in Go). The raw screenshot, tree and result can contain secrets. Review them before sharing. The SDK saves no files automatically.

### Inspect the desktop and use controls

| Python | JavaScript / TypeScript | Go |
| --- | --- | --- |
| `ui.screenshot()` | `await ui.screenshot()` | `ui.Screenshot(ctx)` |
| `ui.position()` | `await ui.position()` | `ui.Position(ctx)` |
| `ui.tree()` | `await ui.tree()` | `ui.Tree(ctx)` |
| `ui.display()` | `await ui.display()` | `ui.Display(ctx)` |
| `ui.windows()` | `await ui.windows()` | `ui.Windows(ctx)` |
| `ui.find(name="Save", role="button")` | `await ui.find({ name: "Save", role: "button" })` | `ui.Find(ctx, &vmpal.FindOptions{Name: "Save", Role: "button"})` |
| `ui.click_text("Save")` | `await ui.clickText("Save")` | `ui.ClickText(ctx, "Save")` |
| `ui.click_element(ref)` | `await ui.clickElement(ref)` | `ui.ClickElement(ctx, ref)` |
| `ui.focus(ref)` | `await ui.focus(ref)` | `ui.Focus(ctx, ref)` |
| `ui.set_value(ref, "VMPal")` | `await ui.setValue(ref, "VMPal")` | `ui.SetValue(ctx, ref, "VMPal")` |

A screenshot returns PNG bytes by default. `position` reports the last pointer coordinates VMPal sent, in pixels from the top left of the image. It does not track subsequent pointer movement inside the guest. Each call to `display`, `windows` or `find` reads a fresh accessibility tree. The tree reports the screen width and height, windows from front to back and the controls exposed by the guest. Availability depends on VMPal Tools and accessibility permissions in the guest.

Use `find` to search the active prompt, windows and desktop shell, in that order. The optional name and role filters each require a full, case-insensitive match. Use `contains` for part of a name, `state` for a state such as `editable` and `window_id` to restrict results to a window returned by the guest. In JavaScript use `contains`, `state`, `windowId`. In Go use `Contains`, `State`, `WindowID`. All filters must match. Only window IDs are case-sensitive. Omit all filters (`nil` in Go) to list all elements with a reference. Each result includes an opaque `ref` (`Ref` in Go). Clicking by name requires exactly one match. For duplicate names, inspect the matches and use the intended element’s reference. If the UI changes or you reconnect, find the control again.

For example, replace the contents of a Search field in the foreground app. Use the actual name and role returned by the guest.

```python
ui = box.computer
fields = ui.find(name="Search", role="text field")
if len(fields) != 1:
    raise RuntimeError("Expected one Search field")
ui.set_value(fields[0]["ref"], "VMPal")
```

```js
const ui = box.computer;
const fields = await ui.find({ name: "Search", role: "text field" });
if (fields.length !== 1) throw new Error("Expected one Search field");
await ui.setValue(fields[0].ref, "VMPal");
```

```go
func fillSearch(ctx context.Context, box *vmpal.Sandbox) error {
    ui := box.Computer
    fields, err := ui.Find(ctx, &vmpal.FindOptions{Name: "Search", Role: "text field"})
    if err != nil {
        return err
    }
    if len(fields) != 1 {
        return errors.New("expected one Search field")
    }
    return ui.SetValue(ctx, fields[0].Ref, "VMPal")
}
```

Both `focus` and `setValue` require an editable field. VMPal verifies focus before entering text and rejects password fields. To clear a field, pass `""`. Use at most 5,000 characters on one line without control characters. Release held keys and buttons before acting on an element.

### Capture a smaller image

Use `ui = box.computer` in Python, `const ui = box.computer` in JavaScript or `ui := box.Computer` in Go. This example takes a 600 × 400 region of the original screenshot and returns a 300 × 200 JPEG with a crosshair at the last pointer position VMPal sent, if it falls inside the region.

```python
image = ui.screenshot(region=(100, 50, 700, 450), max_width=300,
                      format="jpeg", quality=80, cursor=True)
```

```js
const image = await ui.screenshot({
  region: [100, 50, 700, 450], maxWidth: 300, format: "jpeg", quality: 80, cursor: true
})
```

```go
image, err := ui.Screenshot(ctx, vmpal.ScreenshotOptions{
    Region: []int{100, 50, 700, 450}, MaxWidth: 300, Format: "jpeg", Quality: 80, Cursor: true,
})
if err != nil { return err }
```

Use `[left, top, right, bottom]` in pixels from the top left of a default screenshot (up to 1280 pixels wide). The region must fit inside it. The right and bottom edges are exclusive. The host crops first, then scales down to the requested maximum width (1–8192 pixels), preserving the aspect ratio. Omit the region to resize the whole image. Set quality (1–100) only for JPEG.

Release a held left button before a left click or drag. Clicks always use the original screenshot coordinates. In this example, the center of the preview at (150, 100) corresponds to (400, 250) on the desktop. Multiply each preview coordinate by two, then add the region's left and top offsets.

### Record the guest desktop

Capture an MP4 while your agent tests the desktop. Use a VM clone on an updated Mac, Linux or Windows host, locally or through Fleet. Keep private information off the screen while recording. Download the video before deleting the sandbox.

On Windows and Linux, VMPal saves the guest screen as Motion JPEG in an MP4 container. Use a player with Motion JPEG support. These recordings are temporary. Download them before the helper restarts or the clone ends.

In Python, `clips = box.computer.recordings`. In JavaScript, `const clips = box.computer.recordings`. In Go, `clips := box.Computer.Recordings()`. Use the recording ID returned by start. It stays valid when you reconnect to the same clone.

| Operation | Python | JavaScript / TypeScript | Go |
| --- | --- | --- | --- |
| Start | `clip = clips.start(fps=5, max_seconds=60)` | `const clip = await clips.start({fps: 5, maxSeconds: 60})` | `clip, err := clips.Start(ctx, &vmpal.RecordingOptions{FPS: 5, MaxSeconds: 60})` |
| List recordings | `clips.list()` | `await clips.list()` | `clips.List(ctx)` |
| Check status | `clips.get(clip.id)` | `await clips.get(clip.id)` | `clips.Get(ctx, clip.ID)` |
| Stop | `clips.stop(clip.id)` | `await clips.stop(clip.id)` | `clips.Stop(ctx, clip.ID)` |
| Download MP4 bytes | `video = clips.download(clip.id)` | `const video = await clips.download(clip.id)` | `video, err := clips.Download(ctx, clip.ID)` |
| Delete recording | `clips.delete(clip.id)` | `await clips.delete(clip.id)` | `clips.Delete(ctx, clip.ID)` |

The default is 5 frames per second, up to 600 seconds, with the cursor visible. Choose 1–12 FPS and 1–600 seconds. To hide the cursor, pass `cursor=False` in Python, `cursor: false` in JavaScript, or set `show := false` and pass `Cursor: &show` in Go. Use `nil` for the default Go options.

Each clone holds up to four recordings, with one active at a time. Capture stops automatically at the time or size limit (32 MiB). Calling stop again returns the final state. Download when the state is `ready`. If it is `failed`, inspect the error field. Downloading or deleting an active recording returns HTTP 409. If a start request loses its connection, list recordings before trying again.

### Save a recording only when a desktop test fails

Wrap the steps you want to inspect. Use a VM clone and an existing private directory on the computer running the SDK. In these examples, create `./artifacts` before running the test.

```python
ui = box.computer
with ui.record_on_failure("./artifacts", fps=6):
    ui.smart_click("Save")
    ui.wait_for_text("Saved")
```

```js
const ui = box.computer;
await ui.recordOnFailure("./artifacts", async () => {
  await ui.smartClick("Save");
  await ui.waitForText("Saved");
}, { fps: 6 });
```

```go
ui := box.Computer
err := ui.RecordOnFailure(ctx, "./artifacts", &vmpal.FailureRecordingOptions{FPS: 6}, func() error {
    if err := ui.SmartClick(ctx, "Save"); err != nil {
        return err
    }
    return ui.WaitForText(ctx, "Saved")
})
```

The test starts once recording begins. On success the SDK discards the recording without downloading it. On an exception, rejected promise, Go error or panic, the SDK tries to save the following files in a new `vmpal-failure-*` directory, then propagates the original failure.

- `recording.mp4` shows the steps leading up to the failure, subject to the recording limits above.
- `screenshot.png` shows the guest screen at failure.
- `diagnostics.json` contains the capture time, the last 32 desktop actions on this handle, their timings and outcomes, and any unavailable artifacts. It omits arguments, error messages and command output.
- Optional `tree.json` contains screen dimensions, window and control geometry and common control roles. It omits labels, URLs and field values. Enable it with `include_tree=True`, `includeTree: true` or `IncludeTree: true`.

Keep the destination private and review images and video before sharing. Visible secrets can appear in both. On POSIX the SDK creates directories with mode `0700` and files with `0600`. On Windows use a directory restricted to your account. The SDK attempts to delete the host copy even if capture fails. If cleanup fails after a successful test, it reports a cleanup error. After any connection loss, check the clone’s recordings.

### Use the pointer and keyboard

| Python | JavaScript / TypeScript | Go |
| --- | --- | --- |
| `ui.click(x, y)` | `await ui.click(x, y)` | `ui.Click(ctx, x, y)` |
| `ui.right_click(x, y)` | `await ui.rightClick(x, y)` | `ui.RightClick(ctx, x, y)` |
| `ui.middle_click(x, y)` | `await ui.middleClick(x, y)` | `ui.MiddleClick(ctx, x, y)` |
| `ui.double_click(x, y, modifiers=["shift"])` | `await ui.doubleClick(x, y, {modifiers: ["shift"]})` | `ui.DoubleClick(ctx, x, y, "shift")` |
| `ui.click(x, y, count=3)` | `await ui.click(x, y, {count: 3})` | `ui.Click(ctx, x, y, vmpal.ClickOptions{Count: 3})` |
| `ui.move(x, y)` | `await ui.move(x, y)` | `ui.Move(ctx, x, y)` |
| `ui.scroll(x, y, dx, dy)` | `await ui.scroll(x, y, dx, dy)` | `ui.Scroll(ctx, x, y, dx, dy)` |
| `ui.drag(x1, y1, x2, y2)` | `await ui.drag(x1, y1, x2, y2)` | `ui.Drag(ctx, x1, y1, x2, y2)` |
| `ui.mouse_down()` | `await ui.mouseDown()` | `ui.MouseDown(ctx)` |
| `ui.mouse_up()` | `await ui.mouseUp()` | `ui.MouseUp(ctx)` |
| `ui.type("Hello")` | `await ui.type("Hello")` | `ui.Type(ctx, "Hello")` |
| `ui.press("Enter")` | `await ui.press("Enter")` | `ui.Press(ctx, "Enter")` |
| `ui.hold_key("Down", 300)` | `await ui.holdKey("Down", 300)` | `ui.HoldKey(ctx, "Down", 300*time.Millisecond)` |
| `ui.key_down("Shift")` | `await ui.keyDown("Shift")` | `ui.KeyDown(ctx, "Shift")` |
| `ui.key_up("Shift")` | `await ui.keyUp("Shift")` | `ui.KeyUp(ctx, "Shift")` |
| `ui.release_input()` | `await ui.releaseInput()` | `ui.ReleaseInput(ctx)` |

- A click supports `left` (default), `right` or `middle`. Only left clicks accept a count of 2 or 3. Pass any combination of `shift`, `ctrl`, `alt` and `cmd` once each. The guest receives the click and its modifiers together.
- Use integer screenshot coordinates. Scroll deltas are wheel steps from −100 to 100. Positive values move right and down. At least one delta must be nonzero.
- A drag holds the left mouse button for 500 ms by default. Pass a final argument from 50 to 5,000 ms to change the duration. A timed key hold lasts 1 to 30,000 ms and releases the key automatically. Use whole milliseconds in Python and JavaScript and a `time.Duration` in Go.
- `type` enters 1–5,000 characters. `press` sends a single key or shortcut such as `Ctrl+C` or `cmd+s`.

For a gesture spanning multiple calls, press the left mouse button at the current position or hold a key. Pair each down event with an up event on the same handle. Always release remaining input in `finally` or with a Go `defer` and a live cleanup context.

```js
const ui = box.computer;
try {
  await ui.keyDown("Shift");
  await ui.click(320, 450);
  await ui.keyUp("Shift");
} finally {
  await ui.releaseInput();
}
```

Other sessions can receive HTTP 409 while input is held. The host releases held input after 15 seconds without further input. The SDKs send each action once. If the connection drops, inspect the desktop before trying the action again.

### Direct HTTP

Send one action per `POST /sandboxes/{id}/computer` using the clone’s original [endpoint and key](#connect). Generate a fresh UUID per desktop session and reuse it for that session’s calls. This UUID groups input and element references. You still need the endpoint’s bearer key.

```json
{"session":"72a9748c-b68a-4d89-a65a-bfd05ea0dac7","action":"clickElement","name":"Save"}
```

| Action | Additional JSON fields |
| --- | --- |
| `tree`, `position`, `mouseDown`, `mouseUp`, `releaseInput` | None |
| `screenshot` | Optional `region`, `maxWidth`, `format` (`png` or `jpeg`), `quality` (JPEG only) and `cursor` (boolean) |
| `click` | `x`, `y`, optional `button`, `count` and `modifiers` (array) |
| `move` | `x`, `y` |
| `scroll` | `x`, `y`, `deltaX`, `deltaY` |
| `drag` | `fromX`, `fromY`, `toX`, `toY`, `durationMs` |
| `type` | `text` |
| `press`, `keyDown`, `keyUp` | `key` |
| `holdKey` | `key`, `durationMs` |
| `clickElement` | Either `name` or `ref` |
| `focus` | `ref` |
| `setValue` | `ref`, `value` |
| `waitForElement`, `smartClick` | `name`, `timeoutMs`, optional `role` |
| `fill` | `name`, `value`, `timeoutMs`, optional `role` |
| `waitForText` | `text` (1–200 characters), `timeoutMs`, optional `gone` (boolean) |
| `waitForIdle` | `timeoutMs` |

The HTTP actions above that take `timeoutMs` require an integer from 1 to 30,000. A successful `waitForElement` returns `ok: true` and an `element` object with a session-scoped reference. Diagnostics and the action timeline live in the SDK.

A screenshot returns `image/png` by default or `image/jpeg` for JPEG. The tree returns JSON, the position returns `{"x":320,"y":450}` and successful input returns `{"ok":true}`. To inspect the display, list windows or search elements over HTTP, use `tree` and read the `screen`, `windows`, `prompt` and `shell` fields.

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

Use the latest SDK with a [local Settings or Fleet client](#connect). Before creating a Linux image sandbox, set `VMPAL_V1_API_URL` to the local URL shown in Settings (usually `http://127.0.0.1:39868`) or `https://vmpal.com/v1/sandbox`. Set `VMPAL_API_KEY` to the key issued for that address. Local socket discovery and VM clones still support commands and file transfers through their own routes.

In these tables, `b` is a Linux image sandbox, `p` is a terminal and `client` is a Go client. Await asynchronous JavaScript calls and check each Go error before using the result.

### Run code with fresh variables

Use a Linux image with the runtime installed and a Settings or Fleet key. By default, calls share interpreter variables for each language. For a single independent evaluation, use a temporary interpreter. The SDK closes it after the run, including when evaluation fails. The sandbox and its files are still shared. Omit the session ID for these calls.

| Python | JavaScript | Go |
| --- | --- | --- |
| `box.run_code("print(42)", isolated=True)` | `await box.runCode("print(42)", {isolated: true})` | `box.RunCode(ctx, "print(42)", &vmpal.CodeOptions{Isolated: true})` |

### Track and cancel a file transfer

The callback receives a cumulative byte count. Archive transfers include tar metadata. Multipart boundaries are excluded. Use the same options for uploads.

| SDK | Download a file | Cancel |
| --- | --- | --- |
| Python | `box.files.download(src, dst, on_progress=print, cancel=stop.is_set)` | Create `stop = threading.Event()` and call `stop.set()`. Catch `concurrent.futures.CancelledError`. |
| JavaScript | `await box.files.download(src, dst, {onProgress: console.log, signal: controller.signal})` | Create `const controller = new AbortController()` and call `controller.abort()`. |
| Go | `box.Download(ctx, src, dst, vmpal.TransferOptions{OnProgress: func(n int64) { fmt.Println(n) }})` | Use `ctx, cancel := context.WithCancel(parent)` and call `cancel()`. |

Cancel during transfer to discard the staged download. Python checks between chunks, so a blocked read can delay cancellation. A directory merge can finish if it has already started. Check the destination in the guest after an interrupted upload.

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
| Open a terminal | `b.pty.start(cols=100, rows=32)` | `b.pty.start({cols: 100, rows: 32})` | `b.PTY().Start(ctx, &vmpal.PTYOptions{Cols: 100, Rows: 32})` |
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
    p = b.pty.start(argv=["sh"], timeout=30)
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
| Save a disk image | `b.capture_image("clean")` | `b.captureImage("clean")` | `b.CaptureImage(ctx, "clean")` |

Use `start` to run a command. Pausing keeps memory while the engine runs. Stop and restart keep disk contents. Time limits still apply. Python accepts `timeout=` in seconds and JavaScript accepts `{timeout, signal}` for lifecycle waits. Cancelling the wait leaves an accepted transition in progress. If a create or fork loses its response before returning an ID, check the sandbox list for the requested name before trying again.

In Python, `Sandbox.create` and `b.set_lifecycle` accept `idle_seconds`, `lifetime_seconds`, `on_idle_timeout`, `on_timeout` and `wake_on_request`. A timeout action can be `"delete"`, `"stop"` or `"pause"`. Stopping, pausing and automatic wake require persistence. To disable idle expiry, set `idle_seconds=-1`. Creation also accepts `labels`, `user` and `env`. Use [host secrets](#shared-service-credentials) for credentials.

Fork and capture require a persistent sandbox on a Mac, Linux or Windows host without a volume, secrets or an explicit network policy. The SDK’s default offline setting sends a block-all policy. Only fork or capture a source that can have internet access. Set `network="internet"` in Python, `network: "internet"` in JavaScript or `Network: "internet"` in Go at creation. A fork copies disk contents, including files saved by programs. It starts if the source was running and stays stopped otherwise. A Fleet fork stays on the same host. Delete the fork separately. If Hyper-V locks a live disk on Windows, stop the source sandbox before copying.

### Local disk images and volumes

Use a Settings key on macOS, Linux or Windows for disk images and named volumes. Fleet keys also support disk images. Saved data stays on the original host after you delete a sandbox.

| Task | Python | JavaScript / TypeScript | Go |
| --- | --- | --- | --- |
| List images | `Sandbox.list_images()` | `Sandbox.listImages()` | `client.ListImages(ctx)` |
| Inspect or delete an image | `Sandbox.get_image(id)`, `Sandbox.delete_image(id)` | `Sandbox.getImage(id)`, `Sandbox.deleteImage(id)` | `client.GetImage(ctx, id)`, `client.DeleteImage(ctx, id)` |
| Create a 1 GiB disk | `Sandbox.create_volume("cache", size_gib=1)` | `Sandbox.createVolume("cache", 1)` | `client.CreateVolume(ctx, "cache", 1)` |
| List volumes | `Sandbox.list_volumes()` | `Sandbox.listVolumes()` | `client.ListVolumes(ctx)` |
| Inspect or delete a volume | `Sandbox.get_volume(id)`, `Sandbox.delete_volume(id)` | `Sandbox.getVolume(id)`, `Sandbox.deleteVolume(id)` | `client.GetVolume(ctx, id)`, `client.DeleteVolume(ctx, id)` |

Pass a saved image’s ID as the image argument to create. To mount a disk, use Python `volumes=[{"volume": disk.id, "mount_path": "/mnt/data"}]`, JavaScript `volumes: [{volume: disk.id, mountPath: "/mnt/data"}]` or Go `Volumes: []vmpal.VolumeMount{{Volume: disk.ID, MountPath: "/mnt/data"}}`.

Choose a disk size of 1–512 GiB and a mount path under `/mnt/<name>`, except `/mnt/scratch`. A sandbox can have one writable volume, and the volume can be attached to only one sandbox at a time. A mounted sandbox can stop but cannot pause.

To reuse a volume, call `box.delete()` in Python, `await box.delete()` in JavaScript or `box.Delete(ctx)` in Go. After the call succeeds, you can mount the volume in a new sandbox immediately. Deleting the volume itself permanently removes the saved data.

With a Settings or Fleet key, the SDK waits up to 60 seconds for deletion. A shorter Go context deadline takes precedence. If the wait times out, cleanup can still finish in the background. You can safely retry deletion with the same sandbox ID. If Fleet has already marked a sandbox as lost, the host cleans it up when it reconnects.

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
- `client.Create(ctx, image, opts)` waits for a ready sandbox by default. Pass `NoWait: true` and call `box.Wait(ctx, nil)` to get the ID first. The default timeout is ten minutes. Call `box.Delete(ctx)` when done. If your task has a deadline, use a separate cleanup context so you can still delete the sandbox after the deadline.
- To reconnect later, create with `&vmpal.CreateOptions{Name: "build", Keep: true}` and use `client.Connect(ctx, "build")`. Time limits still apply. Use `client.List(ctx)` to find IDs and `box.Info(ctx)` to check state and command history.
- `box.Exec(ctx, []string{"go", "test", "./..."}, opts)` waits for completion. The image must include the executable. Pass `[]string{"sh", "-c", script}` for shell syntax. `ExecOptions` accepts `Cwd`, `Env`, `User`, `Stdin`, `TimeoutSeconds`, `OutputLimit`, `OnStdout` and `OnStderr`. Use `Check: true` to return a `*vmpal.CommandFailed` on an unsuccessful exit. Otherwise inspect `result.OK`, `result.State` and `result.ExitCode`.
- `box.Start(ctx, argv, opts)` returns a command with `Running(ctx)`, `Wait(ctx)` and `Cancel(ctx)`. Cancelling a wait leaves the command running. You can wait again.
- `box.WriteFile(ctx, "input.txt", data)` and `box.ReadFile(ctx, "output.txt")` work with bytes. `box.Upload(ctx, "./src", "/workspace")` copies a directory’s contents. `box.Download(ctx, "/workspace/out", "./results")` merges into a local directory and can replace files. Use a fresh destination and review files before running them.

Run `go test -race ./...` in `Go/` for the native tests. Run `python3 Tests/libraries.py --offline go` from the repository root to check the Go SDK against the same test engine as the Python and TypeScript clients.

## Integration tests

Use only a disposable engine. Set `VMPAL_SANDBOX_SOCKET` to its dedicated socket and unset all VMPal URL and key variables. Both commands create and delete sandboxes.

```sh
python3 Tests/api.py --disposable
python3 Tests/libraries.py --disposable
```
