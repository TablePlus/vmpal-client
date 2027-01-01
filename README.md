# VMPal SDKs

Start a sandbox from a Linux image or [clone an existing VM](#clone-an-existing-vm) with its software already installed. Run commands, copy out results and delete the sandbox when you finish.

[Download VMPal](https://vmpal.com/download) and use a version that supports sandboxes. The native clients have no third-party runtime dependencies.

On macOS or Linux, [build a local image from a Dockerfile](docs/api.md#build-a-local-image) and start a sandbox from the resulting image ID. You can stream the build output and inspect recent attempts.

[Run a test on multiple operating systems](docs/api.md#run-a-test-on-several-operating-systems), [build an image on Fleet](docs/api.md#build-on-a-fleet-computer) or [open a Web Terminal and request human help](docs/api.md#open-a-browser-terminal-or-ask-for-help).

Give an agent [temporary MCP access](docs/mcp.md) to a Linux sandbox or a VM clone’s desktop. [Watch the desktop in Live View](docs/mcp.md#open-live-view) or [save a recording when a test fails](docs/api.md#save-a-recording-only-when-a-desktop-test-fails). These features work locally and through Fleet.

See [Managing Agent Sandbox jobs](docs/advanced.md) to get a sandbox ID before startup finishes, find jobs, [stream live output](docs/advanced.md#follow-process-output-live), reconnect to shells, work with Git and files, or change network and secret access.

## Run a command on a real computer

[Set up a Fleet API token](docs/fleet.md) in **Account › AI Apps and API Tokens** and use **Copy Fleet UUID** on the computer. Pass the token explicitly to `FleetClient`. The sandbox client key only works with sandboxes.

| SDK | Choose one of several computers named Build Mac | Run as the signed-in user |
| --- | --- | --- |
| [Python](Examples/Fleet/example.py) | `fleet.computer("Build Mac", fleet_uuid=id)` | `host.exec(["whoami"])` |
| [JavaScript](Examples/Fleet/example.mjs) | `await fleet.computer("Build Mac", {fleetUUID: id})` | `await host.exec(["whoami"])` |
| [Go](Examples/Fleet/main.go) | `fleet.Computer(ctx, "Build Mac", vmpal.FleetComputerOptions{FleetUUID: id})` | `host.Exec(ctx, []string{"whoami"}, nil)` |

A read-only Fleet token can [list audit events](docs/fleet.md#read-fleet-audit-logs) by action. See [Fleet commands and scripts](docs/fleet.md) for setup, UUID lookup, scripts, timeouts and error handling. Host changes persist. Run untrusted code in a sandbox.

## Choose where to run

Select a target before starting your program. The [workspace CLI](#run-a-git-working-tree) uses the same settings as Python.

| Target | Client | Setup |
| --- | --- | --- |
| Local discovery on macOS or Linux | [Python](#python), [TypeScript](#typescript) or [Go](#go) | Start Containers in VMPal. Leave the sandbox URL and key unset. |
| Local client on Windows, macOS or Linux | Python, TypeScript and Go | In **Settings › Sandboxes**, allow programs to create sandboxes and choose **Add Client**. Set `VMPAL_V1_API_URL` to the displayed URL (usually `http://127.0.0.1:39868`) and `VMPAL_API_KEY` to the key VMPal shows once. |
| Fleet | Python, TypeScript and Go | In **Fleet › Sandboxes**, an administrator chooses **Add Client** and selects computers. Set `VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox` and `VMPAL_API_KEY` to the key from Fleet. Commands, files and output pass through the Fleet server. |

A Fleet client needs at least one assigned computer to create a sandbox. To assign one later, choose **Add Computer** on the client card. Confirm if prompted to turn on sandboxes. No client ID is required. **Rotate Key** immediately invalidates the old key. Copy the replacement once and update `VMPAL_API_KEY` in every program using this client.

For a client key, set both variables in the calling process. The SDKs reject incomplete pairs and ignore Daytona settings. Keep the key out of source code, shell history, logs and the sandbox. If you use a private environment file, load it with your runner. The SDKs read the process environment.

[Use two clients in one program](docs/api.md#use-local-and-fleet-together) to keep local and Fleet jobs separate. You can also [retry a create request](docs/api.md#retry-a-create-without-duplicating-the-sandbox), [run code with fresh variables](docs/api.md#run-code-with-fresh-variables) and [track or cancel transfers](docs/api.md#track-and-cancel-a-file-transfer).

See [updating older programs](docs/api.md#updating-older-programs) for configuration changes. Existing Daytona programs can use the separate [Daytona SDK examples](Examples/Daytona/).

## Clone an existing VM

The SDK can start a disposable copy of a **macOS, Windows or Linux guest**. Run it locally or through Fleet on a computer with the updated VMPal engine. macOS guests require a Mac.

| Computer running VMPal | Before cloning |
| --- | --- |
| Mac | Use a macOS, Windows or Linux source. A live copy requires a VM that supports live snapshots. |
| Linux | Open VMPal and enable KVM and vsock. Use a standalone VM disk. VMPal pauses a running source while copying it and then resumes it. |
| Windows | Update VMPal Service and shut down the source VM first. Use a local library. For a Linux guest desktop, install `scrot` and `xdotool` in the guest. |

**Linux guest on a Windows host.** Sign in to X11 on `:0`. Your agent can list windows, take screenshots, record the desktop and use the keyboard and pointer. Apps in this configuration do not expose individual buttons or text through the SDK. Use screen coordinates for clicks.

Only Mac hosts can grant a VM clone access to specific domains or service credentials. Linux and Windows hosts keep VM clones offline. A Linux **image** sandbox can use the HTTPS gateway on any host.

1. Choose a clean VM. **The clone can read the entire source disk**, including saved credentials and private files. Clones start offline. Shared folders, clipboard sharing and port forwarding stay disabled.
2. Install VMPal Tools in the guest and make sure a user signs in automatically when the guest starts.
3. In the source VM’s **Settings › AI Agents**, turn on **Allow agent control of this VM** and **Allow sandbox clones**. Shut down the VM unless it supports live cloning. A running source may pause briefly. Live snapshots with Apple’s Virtualization framework require an unlocked Mac. Use a shut-down source for unattended Fleet jobs.
4. Start Containers on the host. For local discovery on macOS or Linux, leave both variables unset. Windows needs a URL and key. For a local client or Fleet, [set the URL and matching key](#choose-where-to-run). Assign the computer to the Fleet client first.

Pass the VM name, UUID or absolute path to the `.vmpal` folder on the host. Install the SDK [from this checkout](#development) to try the examples. Each runs `whoami` in the copy and deletes it, including when the command fails.

| SDK | Create a clone | Run from this checkout with the SDK installed |
| --- | --- | --- |
| [Python](Examples/VMPal/clone.py) | `Sandbox.create_from_vm("Dev Mac")` | `python3 Examples/VMPal/clone.py "Dev Mac"` |
| [JavaScript / TypeScript](Examples/VMPal/clone.mjs) | `await Sandbox.createFromVM("Dev Mac")` | `node Examples/VMPal/clone.mjs "Dev Mac"` |
| [Go](Examples/VMPal/clone.go) | `client.CreateFromVM(ctx, "Dev Mac", nil)` | `(cd Go && go run ../Examples/VMPal/clone.go "Dev Mac")` |

Append `--desktop` after the VM name to wait for the display to settle and print its size, window count and number of accessible buttons. If a desktop step fails, the examples collect diagnostics before cleanup and print only the step history. Update VMPal on the host. To inspect controls, grant VMPal Tools accessibility access in the guest where supported.

To choose between VMs with the same name, specify the **source library folder**. To put the clone on another disk, set the **destination library folder**. Both must be absolute paths registered with VMPal on the host. On Fleet, `computer` selects an assigned computer by its unique display name or UUID. Omit it for local use. If you omit it on Fleet, exactly one connected, eligible computer must match. When two computers have the same VM, Fleet responds with HTTP 409. A clone always runs on the computer that owns the source disk.

```python
from vmpal import Sandbox

with Sandbox.create_from_vm("Dev Mac", source_location="/Volumes/VMs/Templates",
                            location="/Volumes/VMs/Scratch", computer="Build Mac") as box:
    print(box.exec(["whoami"], check=True).stdout.strip())
```

The [JavaScript](Examples/VMPal/clone.mjs) options are `sourceLocation`, `location` and `computer`. In [Go](Examples/VMPal/clone.go), use `&vmpal.CloneOptions{SourceLocation: "...", Location: "...", Computer: "Build Mac"}`.

Use argument lists for commands. For Windows shell commands, pass `["cmd.exe", "/c", "ver"]`. Clones run as the signed-in guest user and do not accept `stdin` or a custom `user`. File operations and `cwd` map `/workspace` to `/tmp/vmpal-workspace` on macOS and Linux or `C:\Users\Public\vmpal-workspace` on Windows. Each download is limited to 64 MiB. See the [clone API](docs/api.md#vm-clones) for cleanup and reconnection.

### Control the clone’s desktop

Update VMPal on the computer hosting the clone, whether you connect locally or through Fleet. This example opens Spotlight in a macOS clone and captures the search results. The input goes to the guest, so you can keep using your own mouse and keyboard.

```python
from pathlib import Path
from vmpal import Sandbox

with Sandbox.create_from_vm("Dev Mac") as box:
    box.computer.press("cmd+space")
    box.computer.wait_for_idle()
    box.computer.type("Calculator")
    box.computer.wait_for_text("Calculator")
    box.computer.wait_for_idle()
    Path("search.png").write_bytes(box.computer.screenshot())
```

When an app takes time to load, use `ui = box.computer`, then `ui.fill("Project name", "Demo")` and `ui.smart_click("Save", role="button")`. VMPal verifies the text and waits for the button to become enabled. On failure, call `ui.capture_failure()` before deleting the clone. See [the three SDK examples](docs/api.md#wait-for-a-control-and-verify-input).

Use `box.computer.find(name="Save", role="button")` to locate accessible controls. When there’s exactly one match, pass its `ref` to `box.computer.click_element(ref)` on the same handle. You can also [capture a cropped JPEG](docs/api.md#capture-a-smaller-image), [right-click or double-click](docs/api.md#use-the-pointer-and-keyboard), drag the pointer or hold keys. See the [Computer Use methods for Python, TypeScript and Go](docs/api.md#computer-use).

### Limit network access

With a [local or Fleet client key](#choose-where-to-run), allow commands to reach selected HTTP(S) domains. To call an authenticated service, first save the credential on each eligible host. Pass only its variable name to the SDK.

| SDK | Options for a Linux image or VM clone |
| --- | --- |
| Python | `allow_domains=["api.github.com"], secrets=["GITHUB_TOKEN"]` |
| JavaScript / TypeScript | `{ allowDomains: ["api.github.com"], secrets: ["GITHUB_TOKEN"] }` |
| Go | `AllowDomains: []string{"api.github.com"}, Secrets: []string{"GITHUB_TOKEN"}` in `CreateOptions` or `CloneOptions` |

Omit `secrets` for public endpoints. Keep local discovery offline for clones. See the [GitHub request example](docs/api.md#shared-service-credentials).

## Python

Use Python 3.10 or newer. In Bash or Zsh, run these commands to create a virtual environment and install the SDK.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install --upgrade vmpal
```

On Windows with PowerShell, activate the environment with `.\.venv\Scripts\Activate.ps1` after creating it. If your interpreter is named `python`, use it in place of `python3`.

Run the [Python example](Examples/VMPal/example.py) with `python3 Examples/VMPal/example.py` from the repository root.

```python
# On macOS or Linux, start Containers for local discovery without credentials.
# For a local client, set VMPAL_V1_API_URL to the URL in Settings (usually http://127.0.0.1:39868).
# For Fleet, use VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox
# In your environment, set VMPAL_API_KEY to the matching key from Add Client.

from vmpal import Sandbox

with Sandbox.create("python:3.12-slim") as box:
    result = box.exec(["python3", "-c", "print(6 * 7)"], check=True)
    print(result.stdout.strip())
```

## TypeScript

Use Node.js 20 or newer. The package includes TypeScript declarations.

```sh
npm install @tableplus/vmpal@latest
```

Run the [Node.js example](Examples/VMPal/example.mjs) with `node Examples/VMPal/example.mjs` from the repository root. You can also save the same code as `example.mts` and run `node example.mts` on Node.js 22.18 or later.

```js
// On macOS or Linux, start Containers for local discovery without credentials.
// For a local client, set VMPAL_V1_API_URL to the URL in Settings (usually http://127.0.0.1:39868).
// For Fleet, use VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox
// In your environment, set VMPAL_API_KEY to the matching key from Add Client.

import { Sandbox } from "@tableplus/vmpal";

const box = await Sandbox.create("node:24");
try {
  const result = await box.exec(["node", "-p", "6 * 7"], { check: true });
  console.log(result.stdout.trim());
} finally {
  await box.delete();
}
```

## Go

Use Go 1.24 or later. In your Go module, install the [native Go SDK](Go/).

```sh
go get github.com/TablePlus/vmpal-client/Go@latest
```

Save this as `main.go` and run `go run .`. For local discovery, run it on the VMPal host. For a local client or Fleet, [set the URL and key](#choose-where-to-run) before running it.

```go
package main

import (
    "context"
    "fmt"
    "log"

    vmpal "github.com/TablePlus/vmpal-client/Go"
)

func main() {
    if err := run(); err != nil {
        log.Fatal(err)
    }
}

func run() error {
    // Leave both variables unset for local discovery on macOS or Linux.
    // Local client: VMPAL_V1_API_URL=http://127.0.0.1:39868 (check Settings).
    // Fleet: VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox
    // Set VMPAL_API_KEY to the matching key from Add Client.
    ctx := context.Background()
    var client vmpal.Client
    box, err := client.Create(ctx, "python:3.12-slim", nil)
    if err != nil {
        return err
    }
    defer box.Delete(ctx)

    result, err := box.Exec(ctx, []string{"python3", "-c", "print(6 * 7)"}, &vmpal.ExecOptions{Check: true})
    if err != nil {
        return err
    }
    fmt.Print(result.Stdout)
    return nil
}
```

All three Linux image examples print `42`. The first run can take longer while VMPal downloads the image. These image sandboxes start offline. To enable internet access for an image, set `network="internet"` in Python, `{ network: "internet" }` in TypeScript or `&vmpal.CreateOptions{Network: "internet"}` in Go.

The Go SDK supports `client.Create` and `client.CreateFromVM` with local discovery, a Settings client key or a Fleet client key. If you already use the Daytona SDK, see the [Daytona Go example](Examples/Daytona/main.go).

<a id="javascript-and-go-image-tools"></a>

## Linux image tools

Set a local Settings or Fleet URL and its client key before creating the sandbox. Use an image with the runtime or Git executable you need.

| Task | Python | JavaScript / TypeScript | Go |
| --- | --- | --- | --- |
| Set a variable for new processes | `box.update_env({"STAGE": "test"})` | `await box.updateEnv({STAGE: "test"})` | `box.UpdateEnv(ctx, map[string]string{"STAGE": "test"}, nil)` |
| Read Git history | `box.git.history("repo")` | `await box.git.history("repo")` | `box.Git().History(ctx, "repo")` |
| Evaluate code | `box.run_code("6 * 7")` | `await box.runCode("6 * 7")` | `box.RunCode(ctx, "6 * 7", nil)` |
| Open a terminal | `box.pty.start()` | `await box.pty.start()` | `box.PTY().Start(ctx, nil)` |
| Sample resource usage | `box.metrics()` | `await box.metrics()` | `box.Metrics(ctx)` |
| Create with a persistent disk | `persistent=True` | `{persistent: true}` | `&vmpal.CreateOptions{Persistent: true}` |

Code execution defaults to Python. Use `boot` to start a stopped sandbox and `start` to run a command. A persistent disk survives a stop. Deleting the sandbox removes the disk.

Try [updating the environment and committing a file](docs/api.md#environment-updates-and-commits) with [Python](Examples/VMPal/git/example.py), [JavaScript](Examples/VMPal/git/example.mjs) or [Go](Examples/VMPal/git/main.go). Each example checks the new commit against Git history, then deletes its sandbox.

The [SDK reference](docs/api.md#linux-image-tools) covers file batches, directory watches, Git, code sessions, previews and lifecycle controls in all three languages. [Disk forks](docs/api.md#persistent-disks-and-lifecycle) can run through Fleet. Use local or Fleet keys for saved images. Use a local Settings key for disk volumes.

## Prepare sandboxes in advance

A warm pool creates fresh sandboxes before work arrives. Each acquisition transfers one to your code and starts its replacement. The next job never receives a previous job’s sandbox. The factory should create a new instance on every call. It can also [clone an approved VM](#clone-an-existing-vm).

Start with one idle instance. A pool can keep 1–8 instances in reserve. These consume host capacity in addition to the jobs in progress. Up to 32 callers can wait in the SDK. This queue lives in the calling program. Close the pool to remove unused instances, and delete each acquired instance separately.

### Python pool

```python
from vmpal import Sandbox, SandboxPool

with SandboxPool(lambda: Sandbox.create("alpine:3.24"), size=1) as pool:
    with pool.acquire(timeout=30) as box:
        print(box.exec(["whoami"], check=True).stdout)
```

### TypeScript pool

```ts
import { Sandbox, SandboxPool } from "@tableplus/vmpal";

const pool = await SandboxPool.create(() => Sandbox.create("alpine:3.24"), 1);
try {
  const box = await pool.acquire({ signal: AbortSignal.timeout(30_000) });
  try {
    console.log((await box.exec(["whoami"], { check: true })).stdout);
  } finally {
    await box.delete();
  }
} finally {
  await pool.close();
}
```

### Go pool

Use this function with the imports from the [Go example](#go).

```go
func runPooled(ctx context.Context, client *vmpal.Client) error {
    pool, err := vmpal.NewPool(ctx, 1, func(ctx context.Context) (*vmpal.Sandbox, error) {
        return client.Create(ctx, "alpine:3.24", nil)
    })
    if err != nil { return err }
    defer pool.Close(context.Background())

    box, err := pool.Acquire(ctx)
    if err != nil { return err }
    defer box.Delete(context.Background())
    out, err := box.Exec(ctx, []string{"whoami"}, &vmpal.ExecOptions{Check: true})
    if err != nil { return err }
    fmt.Print(out.Stdout)
    return nil
}
```

## Run a Git working tree

Installing the Python package also installs `vmpal-workspace`. From the root of a Git project, preview the files to be copied before running the job.

```sh
vmpal-workspace --dry-run --image python:3.12-slim -- python -m unittest
vmpal-workspace --image python:3.12-slim --output ../sandbox-result -- python -m unittest
```

The export includes uncommitted edits and nonignored untracked files. Check the preview for credentials and use `--exclude 'private/*'` for additional exclusions. Use a new output directory outside the project for each run. Review `results.json` and each job’s `run.log` and `changes.patch`. The tool checks the patch against your working tree and leaves it for you to apply.

- Add `--internet` before `--` to enable internet access for image jobs.
- To use a local client key or Fleet, [set the URL and key](#choose-where-to-run), add `--client` before `--` and choose an image with `tar`. The CLI requires explicit permission before it sends your files to a configured endpoint.
- On Mac, `--vm "CI Mac"` runs the job in a disposable clone with shared networking. Supply the VM's name, ID, or full `.vmpal` folder path in a registered VMPal library location.

The Mac CLI places each clone beside its source. If the VM supports live snapshots, it can be running or paused. Save your work first. VMPal may pause a running VM temporarily and then resume it. The clone boots from a copy of the disk, including any saved credentials. For repeatable CI, use a clean, shut-down VM.

## Development

To try the SDK from this checkout, run the commands for your language at the repository root. Use a Python virtual environment. The Go examples import the local module when you run them from `Go/`.

```sh
python3 -m pip install ./Python

npm --prefix TypeScript ci
npm --prefix TypeScript run build
npm install --no-save --package-lock=false ./TypeScript
```

The [native API reference](docs/api.md) covers endpoint discovery, authentication and sandbox lifetime. Run the offline suite on macOS or Linux with Git, tar, Python 3.10+, Node.js 22.18+ and Go 1.24+.

```sh
sh Tests/offline.sh
```

The offline suite uses a test server and temporary Git repositories. Integration tests create and delete sandboxes and require a [dedicated test engine](docs/api.md#integration-tests).
