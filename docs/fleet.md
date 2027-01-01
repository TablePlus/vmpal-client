# Run commands and read Fleet activity

`FleetClient` runs a program on the real computer as its signed-in user. Your changes persist. Use a [sandbox](api.md) to test untrusted code. For the app's agent guide, run `vmpal help fleet`.

## Set up access

1. In the [Fleet dashboard](https://vmpal.com/dashboard), open **Account › AI Apps and API Tokens › New API Token**. Choose the organization. Select **View only** for activity and computer lists, or **View and make changes** to run commands. Use a passkey if required. Choose **Create Token** and save it in your secret manager.
2. Give your program the token as `VMPAL_FLEET_TOKEN`. The examples pass it explicitly to the client. The client connects to `https://vmpal.com/v1/fleet/mcp`. It never reads `VMPAL_API_KEY`, `VMPAL_V1_API_URL` or the sandbox discovery socket.
3. To run a command, open **Computers** and choose **Copy Fleet UUID** on the intended computer. Set `VMPAL_FLEET_UUID` to that value. The computer must be online with host command access enabled.

Keep tokens out of source code, command arguments, remote environment variables and logs. Only let trusted code use the Fleet token. Never concatenate issue text or user input into shell scripts.

## Read Fleet audit logs

Use a Fleet API token with **View only** to see the same activity your account can see in that organization. You can read history even when the computers are offline. Sandbox client keys cannot access Fleet activity.

### Find a filter

Fleet lists all supported action names, including actions with no recorded events. Each group has a target type such as `host` and a list of full names such as `host.online`. Pass a full name unchanged to the history filter. The catalog contains no activity data and grants no new permissions.

| SDK | Get the catalog | Read a group |
| --- | --- | --- |
| Python | `catalog = fleet.list_audit_actions()` | `group.target_type`, `group.actions` in `catalog.targets` |
| JavaScript / TypeScript | `const catalog = await fleet.listAuditActions()` | `group.targetType`, `group.actions` in `catalog.targets` |
| Go | `catalog, err := fleet.ListAuditActions(ctx)` | Check `err`, then read `group.TargetType`, `group.Actions` in `catalog.Targets` |

For example, print the available computer actions.

```python
import os
from vmpal import FleetClient

fleet = FleetClient(os.environ["VMPAL_FLEET_TOKEN"])
for group in fleet.list_audit_actions().targets:
    if group.target_type == "host":
        print(*group.actions, sep="\n")
```

The catalog requires a Fleet server with the `fleet_list_audit_actions` MCP tool. You can still pass a known action directly to a server that supports activity summaries.

### Read matching events

| SDK | Latest activity | Filter by exact action and continue from a cursor |
| --- | --- | --- |
| Python | `fleet.list_audit_logs()` | `fleet.list_audit_logs(action="agent.tool", before=cursor)` |
| JavaScript / TypeScript | `await fleet.listAuditLogs()` | `await fleet.listAuditLogs({ action: "agent.tool", before: cursor })` |
| Go | `fleet.ListAuditLogs(ctx, nil)` | `fleet.ListAuditLogs(ctx, &vmpal.FleetAuditOptions{Action: "agent.tool", Before: cursor})` |

For example, list recorded agent tool calls on visible computers, newest first.

```python
import os
from vmpal import FleetClient

fleet = FleetClient(os.environ["VMPAL_FLEET_TOKEN"])
cursor = ""
while True:
    page = fleet.list_audit_logs(action="agent.tool", before=cursor)
    for event in page.events:
        if event.host_id:
            print(event.at, event.host_id, event.tool, event.outcome)
    cursor = page.next_before
    if not cursor:
        break
```

Each page contains up to 50 events. Keep the same action filter while paging. Pass the returned string cursor unchanged (`next_before`, `nextBefore` or `NextBefore`) and stop when it is empty. Other exact actions include `host.online` and `command.queue`.

Each event includes its ID, timestamp, actor kind, actor, action and the computer's name and Fleet UUID when visible. A member can still see their own past actions after losing access to a computer. Its name and UUID are then empty. For known agent tools on visible computers, the outcome is `answered`, `failed` or `unanswered`. An answer confirms the tool replied. Check a command's exit code separately.

These summaries omit raw event details, targets, scripts and arguments. They require a Fleet server with summary support for `fleet_activity`. If only full activity is available the SDK raises `FleetError`.

## Try a script

Install the SDK for your language or [use the local checkout](../README.md#development). The first command lists computers with their UUIDs, names, models, groups and online states. The second checks the specified name against `VMPAL_FLEET_UUID` and runs a read-only script. Replace `Build Mac` with your computer's name.

| SDK | List computers | Run the script |
| --- | --- | --- |
| [Python](../Examples/Fleet/example.py) | `python3 Examples/Fleet/example.py` | `python3 Examples/Fleet/example.py "Build Mac"` |
| [JavaScript](../Examples/Fleet/example.mjs) | `node Examples/Fleet/example.mjs` | `node Examples/Fleet/example.mjs "Build Mac"` |
| [Go](../Examples/Fleet/main.go), from `Go/` | `go run ../Examples/Fleet/main.go` | `go run ../Examples/Fleet/main.go "Build Mac"` |

## Select a computer

An exact name works when unique, ignoring case. Offline computers count. For a scheduled job, prefer the full UUID. It keeps working after a rename. A UUID only matches an ID, so if the computer is removed, the lookup fails even if another computer uses its old ID as a name. A new enrollment can have a new ID.

| Action | Python | JavaScript / TypeScript | Go |
| --- | --- | --- | --- |
| Create client | `FleetClient(token)` | `new FleetClient(token)` | `vmpal.NewFleetClient(token)` |
| List | `fleet.list_computers()` | `await fleet.listComputers()` | `fleet.ListComputers(ctx)` |
| Select by name | `fleet.computer(name)` | `await fleet.computer(name)` | `fleet.Computer(ctx, name)` |
| Select by UUID | `fleet.computer(fleet_uuid=id)` | `await fleet.computer({fleetUUID: id})` | `fleet.Computer(ctx, id)` |
| Require both | `fleet.computer(name, fleet_uuid=id)` | `await fleet.computer(name, {fleetUUID: id})` | `fleet.Computer(ctx, name, vmpal.FleetComputerOptions{FleetUUID: id})` |
| Check readiness | `host.status()` | `await host.status()` | `host.Status(ctx)` |
| Run a command | `host.exec(["whoami"])` | `await host.exec(["whoami"])` | `host.Exec(ctx, []string{"whoami"}, nil)` |

When both name and UUID are supplied, the SDK checks both. A missing match or an ambiguous name stops the request. The returned handle keeps the resolved ID. If a computer was offline when you looked it up, repeat the lookup after it connects.

## Write a script and handle errors

Pass an array of strings. Each argument is literal. To run a script that's already on a Mac, use `["/bin/zsh", "/Users/Shared/check-build.sh"]`. To run several commands, pass a fixed script to a shell. See the [complete examples](https://vmpal.com/docs/remote-control/fleet#run-commands-on-a-fleet-computer).

```python
import os
from vmpal import FleetClient, FleetCommandFailed

fleet = FleetClient(os.environ["VMPAL_FLEET_TOKEN"])
host = fleet.computer(fleet_uuid=os.environ["VMPAL_FLEET_UUID"])
try:
    result = host.exec(["/bin/sh", "-c", "set -eu\nuname -s\nwhoami"],
                       cwd="/tmp", env={"LANG": "C"}, timeout_seconds=60, check=True)
except FleetCommandFailed as error:
    print(error.result.exit_code, error.result.stderr)
    raise
print(result.stdout, end="")
```

On Windows, pass `["powershell.exe", "-NoProfile", "-Command", "whoami.exe"]`. No command requests administrator elevation.

- The host timeout is 30 seconds by default. Set `timeout_seconds`, `timeoutSeconds` or `FleetExecOptions.TimeoutSeconds` from 1 to 86400 seconds. Older hosts may cap this at 600 seconds or lack environment overrides.
- By default inspect `ok`, exit code, stdout, stderr, timeout, cancellation and truncation on the result. Go fields are exported, for example `result.OK` and `result.ExitCode`. Long output may contain only the retained tail.
- Set `check` (Go `Check`) to raise `FleetCommandFailed` or return it alongside the result in Go. Configuration and tool errors are separate from a program's exit status.
- The SDK checks the real host with `vmpal_status`, starts `vmpal_exec` once and polls `vmpal_exec_result` for long jobs. It never falls back to a VM, a sandbox or an administrator script. Losing the connection or cancelling a local wait may leave a job running. Check its effects before retrying.
