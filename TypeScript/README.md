# VMPal for Node.js

Run commands in disposable Linux image sandboxes or copies of existing VMs from TypeScript or JavaScript. Use Node.js 20 or later and ES modules.

```sh
npm install @tableplus/vmpal@latest
```

For TypeScript projects, install `typescript` and `@types/node` as development dependencies.

On macOS or Linux, [build a local image from a Dockerfile](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#build-a-local-image) and start a sandbox from the resulting image ID. You can stream the build output and inspect recent attempts.

[Run a test on multiple operating systems](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#run-a-test-on-several-operating-systems), [build an image on Fleet](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#build-on-a-fleet-computer) or [open a Web Terminal and request human help](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#open-a-browser-terminal-or-ask-for-help).

Give an agent [temporary MCP access](https://github.com/TablePlus/vmpal-client/blob/main/docs/mcp.md) to a Linux sandbox or a VM clone’s desktop. [Watch the desktop in Live View](https://github.com/TablePlus/vmpal-client/blob/main/docs/mcp.md#open-live-view) or [save a recording when a test fails](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#save-a-recording-only-when-a-desktop-test-fails). These features work locally and through Fleet.

See [Managing Agent Sandbox jobs](https://github.com/TablePlus/vmpal-client/blob/main/docs/advanced.md) to get a sandbox ID before startup finishes, find jobs, [stream live output](https://github.com/TablePlus/vmpal-client/blob/main/docs/advanced.md#follow-process-output-live), reconnect to shells, work with Git and files, or change network and secret access.

## Run a command on a Fleet computer

Open **Fleet › Account › AI Apps and API Tokens** and create a token with **View and make changes**. Supply it as `VMPAL_FLEET_TOKEN`. Choose **Copy Fleet UUID** on the target computer and set `VMPAL_FLEET_UUID`. Replace `Build Mac` with its name. Both must match. The command runs on the real computer as its signed-in user.

```js
import { FleetClient } from "@tableplus/vmpal";

const fleet = new FleetClient(process.env.VMPAL_FLEET_TOKEN);
const host = await fleet.computer("Build Mac", {
  fleetUUID: process.env.VMPAL_FLEET_UUID,
});
const result = await host.exec(["whoami"], { check: true });
process.stdout.write(result.stdout);
```

A read-only Fleet token can [list audit events](https://github.com/TablePlus/vmpal-client/blob/main/docs/fleet.md#read-fleet-audit-logs) by action. See [Fleet commands and scripts](https://github.com/TablePlus/vmpal-client/blob/main/docs/fleet.md) for UUID-only lookup, listing computers and scripts. Sandbox keys and URLs are separate.

## Choose where to run

- **Local discovery on macOS or Linux.** Start Containers in [VMPal](https://vmpal.com/download) and leave the sandbox URL and key unset.
- **Local client on Windows, macOS or Linux.** Open **Settings › Sandboxes › Add Client**. Set `VMPAL_V1_API_URL` to the displayed URL (usually `http://127.0.0.1:39868`) and `VMPAL_API_KEY` to the key VMPal shows once.
- **Fleet.** In **Fleet › Sandboxes**, an administrator chooses **Add Client** and selects computers. Set `VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox` and `VMPAL_API_KEY` to the key from Fleet. No client ID is required.

A Fleet client needs at least one assigned computer to create a sandbox. Use **Add Computer** on its card to assign one later. **Rotate Key** invalidates the old key immediately. Copy the new key and update `VMPAL_API_KEY` in every program that uses it.

Set one matching pair in your program’s environment before it starts. The SDK rejects incomplete pairs and ignores Daytona settings. Keep the key out of code, logs and the sandbox.

For simultaneous local and Fleet jobs, use `import { SandboxClient } from "@tableplus/vmpal"` and `const client = new SandboxClient({ url, apiKey })`. Each client keeps its own connection and build history. See [examples for concurrent clients, retry keys, isolated code and transfer progress](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#use-local-and-fleet-together).

## Run a Linux image

Save this as `example.mjs` and run `node example.mjs`.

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

The example prints `42` and deletes the sandbox. Networking is off by default. Directory transfers through a client-key endpoint need `tar` in the image.

## Linux image tools

With a Settings or Fleet key, use `box.files.list`, `readMany`, `writeMany` and `watchDir` for project files. Use `box.git.clone` in an image with Git, `box.runCode` with the selected runtime, or `box.pty.start` for an interactive terminal.

Pass `{persistent: true}` to keep the disk across `box.stop()` and `box.boot()`. Use `box.start(command)` to launch a process. Call `box.metrics()` to read current resource usage. HTTP previews in `box.ports` are private by default. Keep preview tokens and signed URLs out of logs.

Use `await box.updateEnv({STAGE: "test"})` for new processes and `await box.updateEnv({}, {unset: ["STAGE"]})` to remove the override. The [Git example](https://github.com/TablePlus/vmpal-client/blob/main/Examples/VMPal/git/example.mjs) uses `box.git.add`, `box.git.commit` and `box.git.history` to create and verify a local commit in the sandbox.

Code sessions default to Python. For a Node.js image, select `language: "javascript"` or `language: "typescript"`. See the [Linux image tools reference](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#linux-image-tools) for the JavaScript, Python and Go methods, timeout options and local storage requirements.

## Clone an existing VM

Clone a VM locally or through Fleet on an updated Mac, Linux or Windows host. macOS guests require a Mac. Use a clean source because the copy includes the complete disk and any saved credentials. The clone starts offline. Shared folders, clipboard sharing and port forwarding stay disabled.

Install VMPal Tools and set up automatic sign-in in the guest. In the VM’s **Settings › AI Agents**, enable **Allow agent control of this VM** and **Allow sandbox clones**. Shut down the source before cloning on Windows and install the current VMPal Service. Use local discovery on Mac or Linux, or set the matching URL and key on any host. Windows and Linux hosts run VM clones offline.

```js
import { Sandbox } from "@tableplus/vmpal";

const box = await Sandbox.createFromVM("Dev Mac");
try {
  const result = await box.exec(["whoami"], { check: true });
  console.log(result.stdout.trim());
} finally {
  await box.delete();
}
```

Use a VM name, UUID or absolute `.vmpal` path. The [runnable example](https://github.com/TablePlus/vmpal-client/blob/main/Examples/VMPal/clone.mjs) shows the optional `sourceLocation`, `location` and `computer` settings for registered library locations and Fleet host selection. For Windows shell commands pass `["cmd.exe", "/c", "ver"]`. See the [clone guide](https://github.com/TablePlus/vmpal-client#clone-an-existing-vm) for workspace paths and transfer limits.

To [wait for desktop controls and verify edits](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#wait-for-a-control-and-verify-input), use `await ui.fill("Project name", "Demo")` and `await ui.smartClick("Save", {role: "button"})`. If a step fails, call `await ui.captureFailure()` before deleting the clone. Review the screenshot and tree for sensitive content before sharing.

For desktop control, update VMPal on the computer hosting the clone. Inside the `try` block, use `const ui = box.computer`. Read `await ui.windows()`, capture PNG bytes with `await ui.screenshot()` or click a uniquely named button with `await ui.clickText("Save")`. Use `await ui.find({ name: "Search" })` to locate an editable field and `await ui.setValue(ref, "VMPal")` with its reference on the same handle. Use `await ui.rightClick(x, y)` to open a context menu. You can [capture a smaller JPEG](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#capture-a-smaller-image), drag the pointer and hold keys. See [Computer Use](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#computer-use) for local and Fleet examples.

With a local or Fleet client key, you can restrict HTTP(S) access to specific domains and request credentials stored on the host. Pass `{ allowDomains: ["api.github.com"], secrets: ["GITHUB_TOKEN"] }` when creating an image sandbox or a VM clone hosted on a Mac. Use only the [secret name](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#shared-service-credentials) in your program. Keep the token on the host.

## Keep sandboxes ready for the next job

For a long-running worker, prepare a small reserve once at startup. The pool works with both local and Fleet sandboxes. Each call to the factory must create a fresh sandbox. You can use `Sandbox.createFromVM("Dev Mac")` in place of `Sandbox.create("node:24")`.

```js
import { Sandbox, SandboxPool } from "@tableplus/vmpal";

const pool = await SandboxPool.create(() => Sandbox.create("node:24"), 2);
try {
  for (const expression of ["6 * 7", "10 + 5"]) {
    const box = await pool.acquire({ signal: AbortSignal.timeout(30_000) });
    try {
      const result = await box.exec(["node", "-p", expression], { check: true });
      console.log(result.stdout.trim());
    } finally {
      await box.delete();
    }
  }
} finally {
  await pool.close();
}
```

The reserve defaults to one sandbox and can hold up to eight. Each checkout verifies that the sandbox is ready and starts a fresh replacement in the background. Warm sandboxes use host capacity alongside your jobs. An expired sandbox gets one replacement attempt. After a background creation fails, the next call that finds the reserve empty receives the error.

Use `pool.stats()` to see `ready`, `creating` and `waiting`. Up to 32 callers can wait at once. The signal cancels only that caller’s wait. Closing rejects pending calls, waits for in-flight creations and deletes unused sandboxes. You own each sandbox you acquire and must delete it yourself.

[Connection guide](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#connect) · [Examples](https://github.com/TablePlus/vmpal-client/tree/main/Examples/VMPal)
