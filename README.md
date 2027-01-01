# VMPal Agent Sandbox

Start a sandbox from a Linux image or [clone an existing VM](#clone-an-existing-vm) with its software already installed. Run commands, copy out results and delete the sandbox when you finish.

[Download VMPal](https://vmpal.com/download) and use a version that supports sandboxes. The native clients have no third-party runtime dependencies.

## Choose where to run

Select a target before starting your program. The [workspace CLI](#run-a-git-working-tree) uses the same settings as Python.

| Target | Client | Setup |
| --- | --- | --- |
| Local discovery on macOS or Linux | [Python](#python), [TypeScript](#typescript) or [Go](#go) | Start Containers in VMPal. Leave the sandbox URL and key unset. |
| Local client on Windows, macOS or Linux | Python, TypeScript and Go | In **Settings › Sandboxes**, allow programs to create sandboxes and choose **Add Client**. Set `VMPAL_V1_API_URL` to the displayed URL (usually `http://127.0.0.1:39868`) and `VMPAL_API_KEY` to the key VMPal shows once. |
| Fleet | Python, TypeScript and Go | In **Fleet › Sandboxes**, an administrator chooses **Add Client** and selects computers. Set `VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox` and `VMPAL_API_KEY` to the key from Fleet. Commands, files and output pass through the Fleet server. |

A Fleet client needs at least one assigned computer to create a sandbox. To assign one later, choose **Add Computer** on the client card. Confirm if prompted to turn on sandboxes. No client ID is required. **Rotate Key** immediately invalidates the old key. Copy the replacement once and update `VMPAL_API_KEY` in every program using this client.

For a client key, set both variables in the calling process. Mixed or incomplete pairs are rejected. Keep the key out of source code, shell history, logs and the sandbox. If you use a private environment file, load it with your runner. The SDKs read the process environment.

See the [connection guide](docs/api.md#connect) for migration from 0.1.0 and the separate [Daytona SDK examples](Examples/Daytona/) for existing Daytona programs.

## Clone an existing VM

SDK 0.3.0 can start a disposable copy of a **macOS, Windows or Linux guest**. The host must be a Mac running VMPal 0.163 or later. Your program can run on that Mac or connect to it through Fleet.

1. Choose a clean VM. **The clone can read the entire source disk**, including saved credentials and private files. Clones start offline. Shared folders, clipboard sharing and port forwarding stay disabled.
2. Install VMPal Tools in the guest and make sure a user signs in automatically when the guest starts.
3. In the source VM’s **Settings › AI Agents**, turn on **Allow agent control of this VM** and **Allow sandbox clones**. Shut down the VM unless it supports live cloning. A running source may pause briefly. Live snapshots with Apple’s Virtualization framework require an unlocked Mac. Use a shut-down source for unattended Fleet jobs.
4. Start Containers on the host. For local discovery, leave both variables unset. For a local client or Fleet, [set the URL and matching key](#choose-where-to-run). Assign the Mac to the Fleet client first.

Pass the VM name, UUID or absolute path to the `.vmpal` folder on the Mac. Install SDK 0.3.0 [from this checkout](#development) to try the examples. Each runs `whoami` in the copy and deletes it, including when the command fails.

| SDK | Create a clone | Run from this checkout with the SDK installed |
| --- | --- | --- |
| [Python](Examples/VMPal/clone.py) | `Sandbox.create_from_vm("Dev Mac")` | `python3 Examples/VMPal/clone.py "Dev Mac"` |
| [JavaScript / TypeScript](Examples/VMPal/clone.mjs) | `await Sandbox.createFromVM("Dev Mac")` | `node Examples/VMPal/clone.mjs "Dev Mac"` |
| [Go](Examples/VMPal/clone.go) | `client.CreateFromVM(ctx, "Dev Mac", nil)` | `(cd Go && go run ../Examples/VMPal/clone.go "Dev Mac")` |

To choose between VMs with the same name, specify the **source library folder**. To put the clone on another disk, set the **destination library folder**. Both must be absolute paths registered with VMPal on the host. On Fleet, `computer` selects an assigned Mac by its unique display name or UUID. Omit it for local use. If you omit it on Fleet, exactly one connected, eligible Mac must match. When two Macs have the same VM, Fleet responds with HTTP 409. A clone always runs on the Mac that owns the source disk.

```python
from vmpal import Sandbox

with Sandbox.create_from_vm("Dev Mac", source_location="/Volumes/VMs/Templates",
                            location="/Volumes/VMs/Scratch", computer="Build Mac") as box:
    print(box.exec(["whoami"], check=True).stdout.strip())
```

The [JavaScript](Examples/VMPal/clone.mjs) options are `sourceLocation`, `location` and `computer`. In [Go](Examples/VMPal/clone.go), use `&vmpal.CloneOptions{SourceLocation: "...", Location: "...", Computer: "Build Mac"}`.

Use argument lists for commands. For Windows shell commands, pass `["cmd.exe", "/c", "ver"]`. Clones run as the signed-in guest user and do not accept `stdin` or a custom `user`. File operations and `cwd` map `/workspace` to `/tmp/vmpal-workspace` on macOS and Linux or `C:\Users\Public\vmpal-workspace` on Windows. Each download is limited to 64 MiB. See the [clone API](docs/api.md#vm-clones) for cleanup and reconnection.

### Control the clone’s desktop

For example, open Spotlight in a macOS clone and capture the search results. The input goes to the guest, so you can keep using your own mouse and keyboard.

```python
from pathlib import Path
from time import sleep
from vmpal import Sandbox

with Sandbox.create_from_vm("Dev Mac") as box:
    box.computer.press("cmd+space")
    sleep(1)
    box.computer.type("Calculator")
    sleep(1)
    Path("search.png").write_bytes(box.computer.screenshot())
```

Use `box.computer.tree()` to find accessible controls on supported guests, then `box.computer.click(x, y)` to select one. See the [Computer Use methods for Python, TypeScript and Go](docs/api.md#computer-use).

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

Go SDK 0.3.0 supports `client.Create` and `client.CreateFromVM` with local discovery, a Settings client key or a Fleet client key. If you already use the Daytona SDK, see the [Daytona Go example](Examples/Daytona/main.go).

<a id="javascript-and-go-image-tools"></a>

## Linux image tools

Set a local Settings or Fleet URL and its client key before creating the sandbox. Use an image with the runtime or Git executable you need.

| Task | Python | JavaScript / TypeScript | Go |
| --- | --- | --- | --- |
| Set a variable for new processes | `box.update_env({"STAGE": "test"})` | `await box.updateEnv({STAGE: "test"})` | `box.UpdateEnv(ctx, map[string]string{"STAGE": "test"}, nil)` |
| Read Git history | `box.git.history("repo")` | `await box.git.history("repo")` | `box.Git().History(ctx, "repo")` |
| Evaluate code | `box.run_code("6 * 7")` | `await box.runCode("6 * 7")` | `box.RunCode(ctx, "6 * 7", nil)` |
| Open a terminal | `box.start_pty()` | `await box.startPTY()` | `box.StartPTY(ctx, nil)` |
| Sample resource usage | `box.metrics()` | `await box.metrics()` | `box.Metrics(ctx)` |
| Create with a persistent disk | `persistent=True` | `{persistent: true}` | `&vmpal.CreateOptions{Persistent: true}` |

Code execution defaults to Python. Use `boot` to start a stopped sandbox and `start` to run a command. A persistent disk survives a stop. Deleting the sandbox removes the disk.

Try [updating the environment and committing a file](docs/api.md#environment-updates-and-commits) with [Python](Examples/VMPal/git/example.py), [JavaScript](Examples/VMPal/git/example.mjs) or [Go](Examples/VMPal/git/main.go). Each example checks the new commit against Git history, then deletes its sandbox.

The [SDK reference](docs/api.md#linux-image-tools) covers file batches, directory watches, Git, code sessions, previews and lifecycle controls in all three languages. [Disk forks](docs/api.md#persistent-disks-and-lifecycle) can run through Fleet. Saved images and disk volumes require a local Settings key on a Mac or Linux host.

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
- To use the optional Daytona SDK for image jobs, install it with `python3 -m pip install --upgrade daytona` and pass `--daytona` before `--`. Set both `DAYTONA_V2_API_URL` and `DAYTONA_API_KEY` to the VMPal address and matching key. Leave the other URL and key pairs unset. The image needs `tar`.
- On Mac, `--vm "CI Mac"` runs the job in a disposable clone with shared networking. Supply the VM's name, ID, or full `.vmpal` folder path in a registered VMPal library location.

The Mac CLI places each clone beside its source. If the VM supports live snapshots, it can be running or paused. Save your work first. VMPal may pause a running VM temporarily and then resume it. The clone boots from a copy of the disk, including any saved credentials. For repeatable CI, use a clean, shut-down VM.

## Development

To try SDK 0.3.0 from this checkout, run the commands for your language at the repository root. Use a Python virtual environment. The Go examples import the local module when you run them from `Go/`.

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
