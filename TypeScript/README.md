# VMPal Agent Sandbox for Node.js

Run commands in disposable Linux VMs from TypeScript or JavaScript. Use Node.js 20 or later and ES modules.

```sh
npm install @tableplus/vmpal
```

For TypeScript projects, install `typescript` and `@types/node` as development dependencies.

## Choose where to run

- **Local discovery on macOS or Linux.** Start Containers in [VMPal](https://vmpal.com/download) and leave the sandbox URL and key unset.
- **Local client on Windows, macOS or Linux.** Open **Settings › Sandboxes › Add Client**. Set `VMPAL_V1_API_URL` to the displayed URL (usually `http://127.0.0.1:39868`) and `VMPAL_API_KEY` to the key VMPal shows once.
- **Fleet.** In **Fleet › Sandboxes**, an administrator chooses **Add Client** and selects computers. Set `VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox` and `VMPAL_API_KEY` to the key from Fleet. No client ID is required.

A Fleet client needs at least one assigned computer to create a sandbox. Use **Add Computer** on its card to assign one later. **Rotate Key** invalidates the old key immediately. Copy the new key and update `VMPAL_API_KEY` in every program that uses it.

Set one matching pair in your program’s environment before it starts. The SDK rejects mixed or incomplete pairs. Keep the key out of code, logs and the sandbox.

## Run the example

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

[Connection guide](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#connect) · [Examples](https://github.com/TablePlus/vmpal-client/tree/main/Examples/VMPal)
