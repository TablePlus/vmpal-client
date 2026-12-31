# VMPal Agent Sandbox for Node.js

Run commands in disposable Linux VMs from TypeScript or JavaScript. Use Node.js 20 or later and ES modules.

```sh
npm install @tableplus/vmpal
```

For TypeScript projects, install `typescript` and `@types/node` as development dependencies. Save the following example as `example.mjs` and run `node example.mjs`.

```js
import { Sandbox } from "@tableplus/vmpal";

const box = await Sandbox.create("alpine:3.24");
try {
  const result = await box.exec(["sh", "-c", "echo $((6 * 7))"], { check: true });
  console.log(result.stdout.trim());
} finally {
  await box.delete();
}
```

## Choose where to run

For local use on macOS or Linux, start Containers in [VMPal](https://vmpal.com/download) and leave the sandbox credentials unset.

To run the same code through Fleet, set `DAYTONA_V2_API_URL=https://vmpal.com/v1/sandbox` and `DAYTONA_API_KEY` to the key from **Fleet › Sandboxes** in your process environment. Keep the key out of source code and the sandbox. Use the URL and key from **Settings › Sandboxes** instead for a local client on Mac, Windows or Linux.

The example prints `42` and deletes the sandbox. Networking is off by default. Directory transfers through a client-key endpoint need `tar` in the image.

[Connection guide](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#connect) · [Examples](https://github.com/TablePlus/vmpal-client)
