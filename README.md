# VMPal Agent Sandbox

Run a command in a disposable Linux VM, copy out the results and delete the VM. The Python and TypeScript packages use the same code locally and through Fleet.

[Download VMPal](https://vmpal.com/download) and use a version that supports sandboxes. The native clients have no third-party runtime dependencies.

## Choose where to run

Select a target before starting your program. The [workspace CLI](#run-a-git-working-tree) uses the same settings as Python.

| Target | Client | Setup |
| --- | --- | --- |
| Local discovery on macOS or Linux | [Python](#python), [TypeScript](#typescript) or [Go](#go) | Start Containers in VMPal. Leave the sandbox URL and key unset. |
| Local client on Windows, macOS or Linux | Python or TypeScript | In **Settings › Sandboxes**, allow programs to create sandboxes and choose **Add Client**. Set `VMPAL_V1_API_URL` to the displayed URL (usually `http://127.0.0.1:39868`) and `VMPAL_API_KEY` to the key VMPal shows once. |
| Fleet | Python or TypeScript | In **Fleet › Sandboxes**, an administrator chooses **Add Client** and selects computers. Set `VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox` and `VMPAL_API_KEY` to the key from Fleet. Commands, files and output pass through the Fleet server. |

A Fleet client needs at least one assigned computer to create a sandbox. To assign one later, choose **Add Computer** on the client card. Confirm if prompted to turn on sandboxes. No client ID is required. **Rotate Key** immediately invalidates the old key. Copy the replacement once and update `VMPAL_API_KEY` in every program using this client.

For a client key, set both variables in the calling process. Mixed or incomplete pairs are rejected. Keep the key out of source code, shell history, logs and the sandbox. If you use a private environment file, load it with your runner. The SDKs read the process environment.

See the [connection guide](docs/api.md#connect) for migration from 0.1.0 and the separate [Daytona SDK examples](Examples/Daytona/) for existing Daytona programs.

## Python

Use Python 3.10 or newer. In Bash or Zsh, run these commands to create a virtual environment and install the SDK.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install vmpal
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
npm install @tableplus/vmpal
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

Save this as `main.go` and run `go run .` on the computer running VMPal.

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

All three examples print `42`. The first run can take longer while VMPal downloads the image. Native sandboxes start offline. To enable internet access, set `network="internet"` in Python, `{ network: "internet" }` in TypeScript or `&vmpal.CreateOptions{Network: "internet"}` in Go.

For a client key from **Settings › Sandboxes** or **Fleet › Sandboxes**, use the [Daytona Go example](Examples/Daytona/main.go). The native Go module uses VMPal’s local sandbox API.

## Run a Git working tree

Installing the Python package also installs `vmpal-workspace`. From the root of a Git project, preview the files to be copied before running the job.

```sh
vmpal-workspace --dry-run --image python:3.12-slim -- python -m unittest
vmpal-workspace --image python:3.12-slim --output ../sandbox-result -- python -m unittest
```

The export includes uncommitted edits and nonignored untracked files. Check the preview for credentials and use `--exclude 'private/*'` for additional exclusions. Use a new output directory outside the project for each run. Review `results.json` and each job’s `run.log` and `changes.patch`. The tool checks the patch against your working tree and leaves it for you to apply.

- Add `--internet` before `--` to enable internet access for image jobs.
- To use a local client key or Fleet, [set the URL and key](#choose-where-to-run), add `--client` before `--` and choose an image with `tar`. The CLI requires explicit permission before it sends your files to a configured endpoint. The older `--daytona` flag is still accepted.
- On Mac, `--vm "CI Mac"` runs the job in a clone of a shut-down VM using the VMPal CLI. VM clones use shared networking.

## Development

To build from a checkout, run `python3 -m pip install ./Python` in a virtual environment, or run `npm --prefix TypeScript ci` followed by `npm --prefix TypeScript run build` from the repository root.

The [native API reference](docs/api.md) covers endpoint discovery, authentication and sandbox lifetime. Run the offline suite on macOS or Linux with Git, tar, Python 3.10+, Node.js 22.18+ and Go 1.24+.

```sh
sh Tests/offline.sh
```

The offline suite uses a test server and temporary Git repositories. Integration tests create and delete sandboxes and require a [dedicated test engine](docs/api.md#integration-tests).
