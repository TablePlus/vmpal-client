# VMPal for Python

Run commands in disposable Linux image sandboxes or copies of existing VMs with Python 3.10 or later.

```sh
python3 -m pip install --upgrade vmpal
```

On macOS or Linux, [build a local image from a Dockerfile](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#build-a-local-image) and start a sandbox from the resulting image ID. You can stream the build output and inspect recent attempts.

[Run a test on multiple operating systems](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#run-a-test-on-several-operating-systems), [build an image on Fleet](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#build-on-a-fleet-computer) or [open a Web Terminal and request human help](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#open-a-browser-terminal-or-ask-for-help).

Give an agent [temporary MCP access](https://github.com/TablePlus/vmpal-client/blob/main/docs/mcp.md) to a Linux sandbox or a VM clone’s desktop. [Watch the desktop in Live View](https://github.com/TablePlus/vmpal-client/blob/main/docs/mcp.md#open-live-view) or [save a recording when a test fails](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#save-a-recording-only-when-a-desktop-test-fails). These features work locally and through Fleet.

See [Managing Agent Sandbox jobs](https://github.com/TablePlus/vmpal-client/blob/main/docs/advanced.md) to get a sandbox ID before startup finishes, find jobs, [stream live output](https://github.com/TablePlus/vmpal-client/blob/main/docs/advanced.md#follow-process-output-live), reconnect to shells, work with Git and files, or change network and secret access.

## Run a command on a Fleet computer

Open **Fleet › Account › AI Apps and API Tokens** and create a token with **View and make changes**. Supply it as `VMPAL_FLEET_TOKEN`. Choose **Copy Fleet UUID** on the target computer and set `VMPAL_FLEET_UUID`. Replace `Build Mac` with its name. Both must match. The command runs on the real computer as its signed-in user.

```python
import os
from vmpal import FleetClient

fleet = FleetClient(os.environ["VMPAL_FLEET_TOKEN"])
host = fleet.computer("Build Mac", fleet_uuid=os.environ["VMPAL_FLEET_UUID"])
result = host.exec(["whoami"], check=True)
print(result.stdout, end="")
```

A read-only Fleet token can [list audit events](https://github.com/TablePlus/vmpal-client/blob/main/docs/fleet.md#read-fleet-audit-logs) by action. See [Fleet commands and scripts](https://github.com/TablePlus/vmpal-client/blob/main/docs/fleet.md) for UUID-only lookup, listing computers and scripts. Sandbox keys and URLs are separate.

## Choose where to run

- **Local discovery on macOS or Linux.** Start Containers in [VMPal](https://vmpal.com/download) and leave the sandbox URL and key unset.
- **Local client on Windows, macOS or Linux.** Open **Settings › Sandboxes › Add Client**. Set `VMPAL_V1_API_URL` to the displayed URL (usually `http://127.0.0.1:39868`) and `VMPAL_API_KEY` to the key VMPal shows once.
- **Fleet.** In **Fleet › Sandboxes**, an administrator chooses **Add Client** and selects computers. Set `VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox` and `VMPAL_API_KEY` to the key from Fleet. No client ID is required.

A Fleet client needs at least one assigned computer to create a sandbox. Use **Add Computer** on its card to assign one later. **Rotate Key** invalidates the old key immediately. Copy the new key and update `VMPAL_API_KEY` in every program that uses it.

Set one matching pair in your program’s environment before it starts. The SDK rejects incomplete pairs and ignores Daytona settings. Keep the key out of code, logs and the sandbox.

For simultaneous local and Fleet jobs, use `from vmpal import SandboxClient` and `client = SandboxClient(url=url, api_key=key)`. Each client keeps its own connection and build history. See [examples for concurrent clients, retry keys, isolated code and transfer progress](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#use-local-and-fleet-together).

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

Use the SDK with a local Settings or Fleet URL and matching key. These methods require a Linux image sandbox. For local discovery and VM clones, use `box.exec` to run a command.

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

Without a `session_id`, calls share an interpreter for each language. Choose `language="javascript"` or `language="typescript"` with a Node.js image such as `node:24`. Open a terminal with `box.pty.start(argv=["sh"])` for interactive commands.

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

Clone a VM locally or through Fleet on an updated Mac, Linux or Windows host. macOS guests require a Mac. Use a clean source because the copy includes the complete disk and any saved credentials. The clone starts offline. Shared folders, clipboard sharing and port forwarding stay disabled.

Install VMPal Tools and set up automatic sign-in in the guest. In the VM’s **Settings › AI Agents**, enable **Allow agent control of this VM** and **Allow sandbox clones**. Shut down the source before cloning on Windows and install the current VMPal Service. Use local discovery on Mac or Linux, or set the matching URL and key on any host. Windows and Linux hosts run VM clones offline.

```python
from vmpal import Sandbox

with Sandbox.create_from_vm("Dev Mac") as box:
    print(box.exec(["whoami"], check=True).stdout.strip())
```

Use a VM name, UUID or absolute `.vmpal` path. The [runnable example](https://github.com/TablePlus/vmpal-client/blob/main/Examples/VMPal/clone.py) shows the optional `source_location`, `location` and `computer` settings for registered library locations and Fleet host selection. For Windows shell commands pass `["cmd.exe", "/c", "ver"]`. See the [clone guide](https://github.com/TablePlus/vmpal-client#clone-an-existing-vm) for workspace paths and transfer limits.

To [wait for desktop controls and verify edits](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#wait-for-a-control-and-verify-input), use `ui.fill("Project name", "Demo")` and `ui.smart_click("Save", role="button")`. If a step fails, call `ui.capture_failure()` before deleting the clone. Review the screenshot and tree for sensitive content before sharing.

For desktop control, update VMPal on the computer hosting the clone. Inside the `with` block, use `ui = box.computer`. Read `ui.windows()`, capture PNG bytes with `ui.screenshot()` or click a uniquely named button with `ui.click_text("Save")`. Use `ui.find(name="Search")` to locate an editable field and `ui.set_value(ref, "VMPal")` with its reference on the same handle. Use `ui.right_click(x, y)` to open a context menu. You can [capture a smaller JPEG](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#capture-a-smaller-image), drag the pointer and hold keys. See [Computer Use](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#computer-use) for local and Fleet examples.

With a local or Fleet client key, you can restrict HTTP(S) access to specific domains and request credentials stored on the host. Pass `allow_domains=["api.github.com"], secrets=["GITHUB_TOKEN"]` when creating an image sandbox or a VM clone hosted on a Mac. Use only the [secret name](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#shared-service-credentials) in your program. Keep the token on the host.

[Connection guide](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#connect) · [Examples](https://github.com/TablePlus/vmpal-client/tree/main/Examples/VMPal)
