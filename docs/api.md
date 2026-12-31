# VMPal sandbox API v1

The native Python and TypeScript libraries use this API on macOS and Linux. For a client created in Settings or the Fleet dashboard, follow the [Daytona examples](../Examples/Daytona/).

## Connect

With Containers running, the local client sends `POST /_vmpal/sandbox-api` to the Unix socket in `VMPAL_SANDBOX_SOCKET`, which defaults to `~/.vmpal/docker.sock`. The response contains a loopback `url` ending in `/v1`, a temporary `key` and `api` set to 1. The port and key change when the engine restarts. Clients using automatic discovery can refresh the connection after a refusal or a 401.

To specify a native endpoint, set both `VMPAL_SANDBOX_URL` and `VMPAL_SANDBOX_KEY`. The command `vmpal sandbox api` displays the local values. Keep the key out of logs, source control and the sandbox itself.

Send `Authorization: Bearer <key>` with each request. Error responses contain a JSON `message`. Paths are absolute or relative to `/workspace` and cannot include `..` components or line breaks. The `wait` parameter is the maximum time in seconds to wait for a state change.

## Sandboxes

| Request | Result |
| --- | --- |
| `GET /v1` | Engine name, API version and build |
| `GET /v1/sandboxes` | Sandboxes, including those that ended in the past hour unless explicitly deleted |
| `POST /v1/sandboxes?wait=25` | Create a sandbox from an image |
| `GET /v1/sandboxes/{id}?wait=25` | Current state of a sandbox by ID or name |
| `DELETE /v1/sandboxes/{id}` | Remove the sandbox |
| `GET /v1/sandboxes/{id}/hold` | Keep a sandbox created with `hold` alive |

A create request accepts `image`, `name`, `platform`, `cpus`, `memoryMB`, `diskGB`, `network`, `idleSeconds`, `lifetimeSeconds` and `hold`. The native clients use `network: "off"` by default. Set it to `"internet"` to enable network access. States are `creating`, `ready`, `failed` and `deleted`.

A held sandbox ends five seconds after its last hold connection closes, including after a client crash. A hold connection emits a newline every 15 seconds and an end event when the sandbox ends. A sandbox created with `hold` and no idle timeout stays active while held.

## Commands and files

These paths are relative to `/v1/sandboxes/{id}`.

| Request | Result |
| --- | --- |
| `POST /exec?wait=25` | Start a command |
| `GET /exec/{job}?wait=25&stdout=0&stderr=0` | Read output from the given offsets and check status |
| `POST /exec/{job}/cancel` | Cancel a command |
| `PUT /file?path=…` or `GET /file?path=…` | Write or read the bytes of one file |
| `PUT /archive?path=…` or `GET /archive?path=…` | Transfer a directory as a PAX or GNU tar stream |

The command body takes an argument array in `command` and accepts `cwd`, `env`, `user`, `stdin`, `timeoutSeconds`, `outputLimit` and `idempotencyKey`. Reuse the same idempotency key to recover a job after a dropped connection.

## Integration tests

Use only a disposable engine. Set `VMPAL_SANDBOX_SOCKET` to its dedicated socket, or supply its native URL and key together. Choose one method and unset the other variables. Both commands create and delete sandboxes.

```sh
python3 Tests/api.py --disposable
python3 Tests/libraries.py --disposable
```
