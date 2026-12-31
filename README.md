# VMPal Agent Sandbox

Run a command in a disposable Linux VM, copy out the results and delete the VM. Use the native Python and TypeScript clients locally, or connect an official Daytona SDK to VMPal on your computer or through Fleet.

| Where the sandbox runs | Client | Setup |
| --- | --- | --- |
| Local Mac or Linux computer | [Python](#python) or [TypeScript](#typescript) | Start Containers in VMPal. The client finds the local engine automatically. |
| Local Mac, Windows or Linux computer | [Daytona examples](Examples/Daytona/) in Python, TypeScript and Go | Open **Settings › Sandboxes** in VMPal and add a client. |
| Computer managed by Fleet | [Daytona examples](Examples/Daytona/) or [workspace CLI](#run-a-git-working-tree) | Enable a host in **Fleet › Sandboxes** and add a client there. |

[Download VMPal](https://vmpal.com/download) and use a version that supports sandboxes. The native clients have no third-party runtime dependencies. The commands below start in the root of this repository.

## Python

Use Python 3.10 or newer in a virtual environment.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install ./Python
```

```python
from vmpal import Sandbox

with Sandbox.create("python:3.12-slim") as box:
    result = box.exec(["python3", "-c", "print(6 * 7)"], check=True)
    print(result.stdout.strip())
```

## TypeScript

Use Node.js 20 or newer. Build the ESM package and its TypeScript declarations.

```sh
npm --prefix TypeScript ci
npm --prefix TypeScript run build
```

Save this example as `example.mjs` in the repository root and run `node example.mjs`.

```js
import { Sandbox } from "./TypeScript/dist/index.js";

const box = await Sandbox.create("node:24");
try {
  const result = await box.exec(["node", "-p", "6 * 7"], { check: true });
  console.log(result.stdout.trim());
} finally {
  await box.delete();
}
```

Both examples print `42`. The first run can take longer while VMPal downloads the image. Native sandboxes start with networking off. Use `network="internet"` in Python or `{ network: "internet" }` in TypeScript if a task needs internet access.

## Run a Git working tree

Installing the Python package also installs `vmpal-workspace`. From the root of a Git project, preview the files to be copied before running the job.

```sh
vmpal-workspace --dry-run --image python:3.12-slim -- python -m unittest
vmpal-workspace --image python:3.12-slim --output ../sandbox-result -- python -m unittest
```

The export includes uncommitted edits and nonignored untracked files. Check the preview for credentials and use `--exclude 'private/*'` for additional exclusions. Use a new output directory outside the project for each run. Review `results.json` and each job’s `run.log` and `changes.patch`. The tool checks the patch against your working tree and leaves it for you to apply.

- Add `--internet` before `--` to enable internet access for image jobs.
- Add `--daytona` for a VMPal Daytona endpoint. Install `daytona==2.23.0` in the same environment, [set the client URL and key](Examples/Daytona/#connect-to-vmpal) and choose an image with `tar`. With Fleet, the files, commands and output pass through the Fleet server.
- On Mac, `--vm "CI Mac"` runs the job in a clone of a shut-down VM using the VMPal CLI. VM clones use shared networking.

## Development

The [native API reference](docs/api.md) covers endpoint discovery, authentication and sandbox lifetime. Run the offline suite on macOS or Linux with Git, tar, Python 3.10+ and Node.js 22.18+.

```sh
sh Tests/offline.sh
```

The offline suite uses a test server and temporary Git repositories. Integration tests create and delete sandboxes and require a [dedicated test engine](docs/api.md#integration-tests).
