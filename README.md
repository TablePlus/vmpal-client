# VMPal Agent Sandbox

Run a command in a disposable Linux VM, copy out the results and delete the VM. The Python and TypeScript packages use the same code locally and through Fleet.

| Where the sandbox runs | Client | Setup |
| --- | --- | --- |
| Local Mac or Linux computer | [Python](#python), [TypeScript](#typescript) or [Go](#go) | Start Containers in VMPal. The client finds the local engine automatically. |
| Local Mac, Windows or Linux computer with a client key | [Python](#python), [TypeScript](#typescript) or [Daytona examples](Examples/Daytona/) | Open **Settings › Sandboxes** in VMPal and add a client. |
| Computer managed by Fleet | [Python](#python), [TypeScript](#typescript), [workspace CLI](#run-a-git-working-tree) or [Daytona examples](Examples/Daytona/) | Enable a host in **Fleet › Sandboxes** and add a client there. |

[Download VMPal](https://vmpal.com/download) and use a version that supports sandboxes. The native clients have no third-party runtime dependencies.

## Choose where to run

On a Mac or Linux host, leave the sandbox URL and key unset to discover the local engine. For Fleet, [set the client URL and key](Examples/Daytona/#connect-to-vmpal) before starting Python or Node.js. The same examples below run on the selected host.

If you already have a private environment file with `DAYTONA_V2_API_URL` and `DAYTONA_API_KEY`, load it with your runner. For example, use `node --env-file=/path/to/.env example.mjs` (Node 20.6+) or `uv run --env-file /path/to/.env python example.py` in your Python environment. The libraries read the process environment and never search for files with credentials.

Use only one URL and key pair per process. The [connection guide](docs/api.md#connect) explains the alternative variable names, cleanup and file transfers.

## Python

Use Python 3.10 or newer in a virtual environment.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install vmpal
```

```python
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

Save this example as `example.mjs` in your project and run `node example.mjs`.

```js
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
- To send a working tree through Fleet, add `--daytona`, [set the client URL and key](Examples/Daytona/#connect-to-vmpal) and choose an image with `tar`. The CLI requires this flag before sending files to a configured endpoint. Files, commands and output pass through the Fleet server.
- On Mac, `--vm "CI Mac"` runs the job in a clone of a shut-down VM using the VMPal CLI. VM clones use shared networking.

## Development

To build from a checkout, run `python3 -m pip install ./Python` in a virtual environment, or run `npm --prefix TypeScript ci` followed by `npm --prefix TypeScript run build` from the repository root.

The [native API reference](docs/api.md) covers endpoint discovery, authentication and sandbox lifetime. Run the offline suite on macOS or Linux with Git, tar, Python 3.10+, Node.js 22.18+ and Go 1.24+.

```sh
sh Tests/offline.sh
```

The offline suite uses a test server and temporary Git repositories. Integration tests create and delete sandboxes and require a [dedicated test engine](docs/api.md#integration-tests).
