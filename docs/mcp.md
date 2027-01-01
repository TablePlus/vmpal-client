# Give an agent temporary access to one sandbox

Give an MCP client access to files and processes in a [Linux image](#get-a-linux-sandbox-endpoint) or to the desktop of a [running VM clone](#use-desktop-mcp). Your program keeps its VMPal client key. The MCP client receives a separate token for one sandbox that expires in at most an hour.

To watch the agent or take over the guest desktop in a browser, create a separate [Live View link](#open-live-view).

## Choose a connection

Use VMPal with Sandbox MCP support on the computer running the sandbox. Set both environment variables in your trusted program.

| Where the sandbox runs | `VMPAL_V1_API_URL` | Where to get `VMPAL_API_KEY` |
| --- | --- | --- |
| Local computer | The URL in Settings, normally `http://127.0.0.1:39868` | **Settings › Sandboxes › Add Client** |
| Fleet | `https://vmpal.com/v1/sandbox` | **Fleet › Sandboxes › Add Client**. Assign the computer that will run the sandbox. |

Use the client key that owns the sandbox. Local socket discovery and [Fleet host tokens](fleet.md) do not support delegation. Desktop access requires HTTPS or loopback HTTP. A loopback URL works only on the computer running VMPal.

## Get a Linux sandbox endpoint

The examples give a file editing agent ten minutes of access. Replace `sandbox-id` with the ID of a running Linux sandbox, or use the `box` returned by [creating one](../README.md#choose-where-to-run).

### Python

```python
from vmpal import Sandbox

box = Sandbox.connect("sandbox-id")
endpoint = box.mcp_endpoint(ttl_seconds=600, operations=["toolbox:fs"])
```

### JavaScript and TypeScript

```js
import { Sandbox } from "@tableplus/vmpal";

const box = await Sandbox.connect("sandbox-id");
const endpoint = await box.mcpEndpoint({ ttlSeconds: 600, operations: ["toolbox:fs"] });
```

### Go

```go
package agent

import (
    "context"
    "time"

    vmpal "github.com/TablePlus/vmpal-client/Go"
)

func filesEndpoint(ctx context.Context) (*vmpal.MCPEndpoint, error) {
    var client vmpal.Client
    box, err := client.Connect(ctx, "sandbox-id")
    if err != nil {
        return nil, err
    }
    return box.MCPEndpoint(ctx, &vmpal.MCPEndpointOptions{
        TTL: 10 * time.Minute,
        Operations: []string{"toolbox:fs"},
    })
}
```

## Use Desktop MCP

Start with a running VM clone from `create_from_vm`, `createFromVM` or `CreateFromVM`. You can also connect to an existing clone by its `vm_…` ID. The same endpoint method automatically selects desktop tools for a clone. For a [prepared Linux image](../Examples/VMPal/linux-desktop), start its desktop first and explicitly request desktop operations. The default Linux grant is for files and processes. See [Web Terminal and human takeover](api.md#open-a-browser-terminal-or-ask-for-help).

The following examples let an agent inspect the desktop for ten minutes. To let it click and type, omit the operations option or supply `["desktop:view", "desktop:input"]` in that order. Input access lets the agent use applications and accounts signed in on the guest, so limit it to trusted agents.

```python
endpoint = box.mcp_endpoint(ttl_seconds=600, operations=["desktop:view"])
```

```js
const endpoint = await box.mcpEndpoint({ ttlSeconds: 600, operations: ["desktop:view"] });
```

```go
endpoint, err := box.MCPEndpoint(ctx, &vmpal.MCPEndpointOptions{
    TTL: 10 * time.Minute,
    Operations: []string{"desktop:view"},
})
if err != nil {
    return err
}
```

| Permission | Desktop tools |
| --- | --- |
| `desktop:view` | `desktop_screenshot`, `desktop_tree`, `desktop_position` |
| `desktop:input` with `desktop:view` | `desktop_click`, `desktop_move`, `desktop_scroll`, `desktop_drag`, `desktop_press`, `desktop_type`, `desktop_click_element`, `desktop_focus`, `desktop_set_value`, `desktop_smart_click`, `desktop_fill` |

Ask for `desktop_tree` to find controls by name and refresh references after the UI changes. For pointer actions, use coordinates from the full-size screenshot. Desktop tokens grant no Linux toolbox, VM command or recording API access.

## Open Live View

With the same running clone, create a private link to open in a browser. The default link grants ten minutes of viewing. To allow keyboard and pointer input, explicitly enable control.

| SDK | View only | Allow control for five minutes |
| --- | --- | --- |
| Python | `link = box.live_view()` | `link = box.live_view(ttl_seconds=300, control=True)` |
| JavaScript / TypeScript | `const link = await box.liveView()` | `const link = await box.liveView({ ttlSeconds: 300, control: true })` |
| Go | `link, err := box.LiveView(ctx, nil)` | `link, err := box.LiveView(ctx, &vmpal.LiveViewOptions{TTL: 5 * time.Minute, Control: true})` |

Open `link.url` (`link.URL` in Go) in a trusted browser. Anyone with the full URL can use its permissions until `link.expires_at`, `link.expiresAt` or `link.ExpiresAt`. The token is in the URL fragment after `#`. Keep the link out of prompts, logs and public tickets. The SDK omits it when displaying the result object. A Live View token works only in Live View.

With a control link, choose **Take Control** to pause desktop input from the agent, then **Return Control** when done. If the tab disconnects, control is released automatically after the lease expires. Rotating the sandbox signing key revokes all its Live View links and MCP credentials.

## Connect the agent

Pass the URL and headers directly to a native **Streamable HTTP** MCP client. Send the headers on each request to that URL only. The SDK constructs the URL from the configured base plus `/toolbox/{id}/mcp`. It issues the credential without opening a connection.

| Connection detail | Python | JavaScript / TypeScript | Go |
| --- | --- | --- | --- |
| Server URL | `endpoint.url` | `endpoint.url` | `endpoint.URL` |
| Private HTTP headers | `endpoint.headers` | `endpoint.headers` | `endpoint.Headers` |
| Token expiry | `endpoint.expires_at` | `endpoint.expiresAt` | `endpoint.ExpiresAt` |
| Suggested per-call timeout | `endpoint.recommended_timeout_seconds` | `endpoint.recommendedTimeoutSeconds` | `endpoint.RecommendedTimeout` |

The timeout is 660 seconds, expressed as a `time.Duration` in Go. It allows time for commands that wait up to 600 seconds. Use a shorter wait when the task needs a quick response.

Keep the headers in memory. Do not put them in prompts, source files, logs or URLs. Use a client that supports custom headers and refuses redirects. The server accepts JSON-RPC POST requests and rejects browser requests with an `Origin` header.

## Choose Linux tools

| Operation | Tools returned by `tools/list` |
| --- | --- |
| `toolbox:fs` | `sandbox_list_files`, `sandbox_read_file`, `sandbox_write_file`, `sandbox_edit_file` |
| `toolbox:exec` | `sandbox_exec`, `sandbox_process_list`, `sandbox_process_logs`, `sandbox_process_kill` |

To enable all eight Linux tools for one hour, call `box.mcp_endpoint()`, `await box.mcpEndpoint()` or `box.MCPEndpoint(ctx, nil)`. Operations must contain one or both names, each at most once. The SDK always requests zero preview ports. Every path relative to the sandbox starts in `/workspace`.

These grants also authorize the corresponding sandbox toolbox APIs. File access includes writing. A shell command can read or change files even when the file tools are hidden. Set approval rules in your agent for commands, process termination and file changes.

## Expiry and revocation

MCP endpoints default to one hour and Live View links to ten minutes. Use a lifetime of 1–3600 whole seconds. Go treats a zero duration as the default. For longer tasks, request a fresh endpoint before expiry and update the agent's headers. To revoke access early, rotate the sandbox signing key with `box.rotate_signing_key()`, `await box.rotateSigningKey()` or `box.RotateSigningKey(ctx)`. This revokes **all** previously issued access tokens for that sandbox.

## Call Linux tools

After initialization, use `tools/list` to see what this token allows. For example, pass the following parameters to `tools/call` to inspect the working directory.

```json
{"name":"sandbox_list_files","arguments":{"path":"/workspace"}}
```

| Tool | Required arguments | Options and result |
| --- | --- | --- |
| `sandbox_list_files` | None | `path` defaults to `/workspace`. Returns up to 500 entries and a `truncated` flag. |
| `sandbox_read_file` | `path` | Returns UTF-8 text up to 1 MiB or a PNG, JPEG, GIF or WebP image up to 5 MiB. |
| `sandbox_write_file` | `path`, `content` | Creates or replaces a UTF-8 text file up to 1 MiB. |
| `sandbox_edit_file` | `path`, `old_string`, `new_string` | By default the match must be unique. Set `replace_all` to true to replace all non-overlapping matches. |
| `sandbox_exec` | `command` | Optionally set `cwd` and `wait_seconds` (0–600, default 10). The result includes `process.id` and a page of logs. |
| `sandbox_process_list` | None | Lists process IDs and states. |
| `sandbox_process_logs` | `process_id` | Pass the previous `logs.nextCursor` as a string in `cursor`. Set `wait_seconds` to wait for exit (0–600, default 0). |
| `sandbox_process_kill` | `process_id` | Sends TERM, then KILL after ten seconds if needed. |

For a long task, run `sandbox_exec` with `wait_seconds` set to zero. Save the process ID, then read logs until `logs.eof` is true. Check `process.exitCode` for command success. If a cursor expires, use `"0"` to retrieve the earliest output still available. A true `logs.truncatedHead` means some older output was discarded.

Treat file contents and command output as untrusted data. If an edit conflicts with another MCP writer, read the current file before applying the change again.
