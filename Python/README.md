# VMPal Agent Sandbox for Python

Run commands in disposable Linux image sandboxes or copies of existing VMs with Python 3.10 or later.

```sh
python3 -m pip install --upgrade vmpal
```

## Choose where to run

- **Local discovery on macOS or Linux.** Start Containers in [VMPal](https://vmpal.com/download) and leave the sandbox URL and key unset.
- **Local client on Windows, macOS or Linux.** Open **Settings › Sandboxes › Add Client**. Set `VMPAL_V1_API_URL` to the displayed URL (usually `http://127.0.0.1:39868`) and `VMPAL_API_KEY` to the key VMPal shows once.
- **Fleet.** In **Fleet › Sandboxes**, an administrator chooses **Add Client** and selects computers. Set `VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox` and `VMPAL_API_KEY` to the key from Fleet. No client ID is required.

A Fleet client needs at least one assigned computer to create a sandbox. Use **Add Computer** on its card to assign one later. **Rotate Key** invalidates the old key immediately. Copy the new key and update `VMPAL_API_KEY` in every program that uses it.

Set one matching pair in your program’s environment before it starts. The SDK rejects mixed or incomplete pairs. Keep the key out of code, logs and the sandbox.

## Run a Linux image

Save this as `example.py` and run `python3 example.py`.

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

The example prints `42` and deletes the sandbox. Networking is off by default. Directory transfers through a client-key endpoint need `tar` in the image.

## Linux image tools

Use SDK 0.3.0 with a local Settings or Fleet URL and matching key. These methods require a Linux image sandbox. For local discovery and VM clones, use `box.exec` to run a command.

This example keeps a Python variable across two evaluations. The second call returns the last expression as a MIME bundle.

```python
from vmpal import Sandbox

with Sandbox.create("python:3.12-slim") as box:
    session = box.create_code_session(language="python")
    try:
        for code in ("x = 21", "x * 2"):
            result = box.run_code(code, session_id=session.id, timeout=30)
            if not result.ok:
                raise RuntimeError(result.errors[0].ename if result.errors else result.reason)
        print(result.outputs[-1].data["text/plain"])  # 42
    finally:
        box.delete_code_session(session.id)
```

Without a `session_id`, calls share an interpreter for each language. Choose `language="javascript"` or `language="typescript"` with a Node.js image such as `node:24`. Open a terminal with `box.start_pty(argv=["sh"])` for interactive commands.

- Set variables for new processes with `box.update_env({"STAGE": "test"})` and remove overrides with `box.update_env(unset=["STAGE"])`.
- Use `box.git.add`, `box.git.commit` and `box.git.history` to [commit a file and check its hash](https://github.com/TablePlus/vmpal-client/blob/main/Examples/VMPal/git/example.py) in the sandbox.
- Use `box.files.list`, `read_many`, `write_many` and `watch_dir` to work with project files. Use `box.git.clone` in an image that includes Git.
- Pass `persistent=True` to `Sandbox.create` to retain the disk across `box.stop()` and `box.boot()`. A `with` block deletes the sandbox and its disk on exit.
- Read CPU, memory and disk usage with `box.metrics()`. HTTP previews in `box.ports` are private by default. Keep tokens and signed URLs out of logs.

See the [Linux image tools reference](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#linux-image-tools) for all three SDKs, including terminal input and output, timeout options, disk forks and local volumes.

## Keep a sandbox ready

A Python `SandboxPool` prepares fresh sandboxes in the background. For example, warm two Linux sandboxes and use a separate one for each command.

```python
from vmpal import Sandbox, SandboxPool

def new_box():
    return Sandbox.create("python:3.12-slim")

with SandboxPool(new_box, size=2) as pool:
    for expression in ("6 * 7", "2 ** 10"):
        with pool.acquire(timeout=30) as box:
            print(box.exec(["python3", "-c", f"print({expression})"], check=True).stdout.strip())
    print(pool.stats)
```

The outer context waits for the first batch. Each acquisition verifies the sandbox is ready, transfers ownership to you and schedules a fresh replacement. The inner context deletes your sandbox. The pool never hands a used sandbox to another caller. Closing the pool waits for pending creation and removes only unclaimed copies.

Use a thread-safe factory that creates a new sandbox on every call. For VM clones, use `lambda: Sandbox.create_from_vm("Dev Mac")`. Each warm sandbox uses real host resources and can expire while idle. Choose `size` from 1 to 8 and leave room for the copies you take out.

`pool.stats` reports `ready`, `creating` and `waiting`. At most 32 callers can wait per pool. `acquire(timeout=30)` raises `TimeoutError` after 30 seconds. Pass a `threading.Event` as `cancel=` to cancel a wait with `concurrent.futures.CancelledError`. A creation failure is surfaced to the caller without an automatic retry loop. For manual use, call `pool.warm()` before the first acquisition and `pool.close()` in a `finally` block.

## Clone an existing VM

With SDK 0.3.0, use a Mac running VMPal 0.163 or later to clone a macOS, Windows or Linux guest. Use a clean source because the copy includes the complete disk and any saved credentials. The clone starts offline. Shared folders, clipboard sharing and port forwarding stay disabled.

Install VMPal Tools and set up automatic sign-in in the guest. In the VM’s **Settings › AI Agents**, enable **Allow agent control of this VM** and **Allow sandbox clones**. Shut down the source unless it supports live cloning. Use local discovery on that Mac or the local or Fleet URL and matching key above.

```python
from vmpal import Sandbox

with Sandbox.create_from_vm("Dev Mac") as box:
    print(box.exec(["whoami"], check=True).stdout.strip())
```

Use a VM name, UUID or absolute `.vmpal` path. The [runnable example](https://github.com/TablePlus/vmpal-client/blob/main/Examples/VMPal/clone.py) shows the optional `source_location`, `location` and `computer` settings for registered library locations and Fleet host selection. For Windows shell commands pass `["cmd.exe", "/c", "ver"]`. See the [clone guide](https://github.com/TablePlus/vmpal-client#clone-an-existing-vm) for workspace paths and transfer limits.

Use `box.computer.screenshot()` to get the desktop as PNG bytes. `box.computer.tree()` reads accessible controls in supported guests. Use `click`, `move`, `scroll`, `type` and `press` to interact with the copy. See [Computer Use](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#computer-use).

With a local or Fleet client key, you can restrict HTTP(S) access to specific domains and request credentials stored on the host. Pass `allow_domains=["api.github.com"], secrets=["GITHUB_TOKEN"]` when creating an image sandbox or VM clone. Use only the [secret name](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#shared-service-credentials) in your program. Keep the token on the host.

[Connection guide](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#connect) · [Examples](https://github.com/TablePlus/vmpal-client/tree/main/Examples/VMPal)
