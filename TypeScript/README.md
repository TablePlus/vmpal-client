# VMPal Agent Sandbox for Node.js

Run commands in disposable Linux image sandboxes or copies of existing VMs from TypeScript or JavaScript. Use Node.js 20 or later and ES modules.

```sh
npm install @tableplus/vmpal@latest
```

For TypeScript projects, install `typescript` and `@types/node` as development dependencies.

## Choose where to run

- **Local discovery on macOS or Linux.** Start Containers in [VMPal](https://vmpal.com/download) and leave the sandbox URL and key unset.
- **Local client on Windows, macOS or Linux.** Open **Settings › Sandboxes › Add Client**. Set `VMPAL_V1_API_URL` to the displayed URL (usually `http://127.0.0.1:39868`) and `VMPAL_API_KEY` to the key VMPal shows once.
- **Fleet.** In **Fleet › Sandboxes**, an administrator chooses **Add Client** and selects computers. Set `VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox` and `VMPAL_API_KEY` to the key from Fleet. No client ID is required.

A Fleet client needs at least one assigned computer to create a sandbox. Use **Add Computer** on its card to assign one later. **Rotate Key** invalidates the old key immediately. Copy the new key and update `VMPAL_API_KEY` in every program that uses it.

Set one matching pair in your program’s environment before it starts. The SDK rejects mixed or incomplete pairs. Keep the key out of code, logs and the sandbox.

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

With a Settings or Fleet key, use `box.files.list`, `readMany`, `writeMany` and `watchDir` for project files. Use `box.git.clone` in an image with Git, `box.runCode` with the selected runtime, or `box.startPTY` for an interactive terminal.

Pass `{persistent: true}` to keep the disk across `box.stop()` and `box.boot()`. Use `box.start(command)` to launch a process. Call `box.metrics()` to read current resource usage. HTTP previews in `box.ports` are private by default. Keep preview tokens and signed URLs out of logs.

Use `await box.updateEnv({STAGE: "test"})` for new processes and `await box.updateEnv({}, {unset: ["STAGE"]})` to remove the override. The [Git example](https://github.com/TablePlus/vmpal-client/blob/main/Examples/VMPal/git/example.mjs) uses `box.git.add`, `box.git.commit` and `box.git.history` to create and verify a local commit in the sandbox.

Code sessions default to Python. For a Node.js image, select `language: "javascript"` or `language: "typescript"`. See the [Linux image tools reference](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#linux-image-tools) for the JavaScript, Python and Go methods, timeout options and local storage requirements.

## Clone an existing VM

With SDK 0.3.0, use a Mac running VMPal 0.163 or later to clone a macOS, Windows or Linux guest. Use a clean source because the copy includes the complete disk and any saved credentials. The clone starts offline. Shared folders, clipboard sharing and port forwarding stay disabled.

Install VMPal Tools and set up automatic sign-in in the guest. In the VM’s **Settings › AI Agents**, enable **Allow agent control of this VM** and **Allow sandbox clones**. Shut down the source unless it supports live cloning. Use local discovery on that Mac or the local or Fleet URL and matching key above.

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

Use `box.computer.screenshot()` to get the desktop as PNG bytes. `box.computer.tree()` reads accessible controls in supported guests. Use `click`, `move`, `scroll`, `type` and `press` to interact with the copy. Await each call. See [Computer Use](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#computer-use).

With a local or Fleet client key, you can restrict HTTP(S) access to specific domains and request credentials stored on the host. Pass `{ allowDomains: ["api.github.com"], secrets: ["GITHUB_TOKEN"] }` when creating an image sandbox or VM clone. Use only the [secret name](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#shared-service-credentials) in your program. Keep the token on the host.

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
