# vmpal-client

Use Python, JavaScript, TypeScript or Go to run code in a Linux sandbox, control a cloned VM or run commands on a [Fleet computer](docs/fleet.md).

**The best way to get started with `vmpal-client` is to ask your AI agent.**

[Download VMPal](https://vmpal.com/download) and [connect your agent](https://vmpal.com/docs/command-line#ask-your-ai-agent) in **Settings › AI Agents**. Restart the agent, then try this prompt.

> Use `vmpal-client` to run this project's tests in a fresh Linux sandbox on my computer. Explain any failures, then delete the sandbox.

## Install an SDK

| Language | Install | First example |
| --- | --- | --- |
| <a name="python"></a>Python 3.10+ | `python3 -m pip install --upgrade vmpal` | [Python](Examples/VMPal/example.py) |
| <a name="typescript"></a>JavaScript / TypeScript (Node.js 20+) | `npm install @tableplus/vmpal@latest` | [JavaScript](Examples/VMPal/example.mjs) |
| <a name="go"></a>Go 1.24+ | `go get github.com/TablePlus/vmpal-client/Go@latest` | [Go](docs/examples.md#go) |

## Run your first sandbox

For local use on macOS or Linux, turn on **Containers** in VMPal Settings and leave the URL and key unset. On Windows or through Fleet, [set the URL and key](docs/api.md#connect) first.

This Python example prints `42` and deletes the sandbox automatically.

```python
from vmpal import Sandbox

with Sandbox.create("python:3.12-slim") as box:
    result = box.exec(["python3", "-c", "print(6 * 7)"], check=True)
    print(result.stdout.strip())
```

## Compatible with Daytona

Keep your Daytona SDK code. To run sandboxes on your own hardware, just change the API endpoint and key.

Set `DAYTONA_V2_API_URL` to your local address (usually `http://127.0.0.1:39868`) or `https://vmpal.com/v1/sandbox` for Fleet. Set `DAYTONA_API_KEY` to the matching key from **Add Client** in VMPal or Fleet.

[See Daytona examples for Python, TypeScript and Go](Examples/Daytona/)

## More examples

- <a name="run-a-git-working-tree"></a>[Test your working tree](docs/examples.md#run-a-git-working-tree) or [run tests across operating systems](docs/api.md#run-a-test-on-several-operating-systems).
- <a name="clone-an-existing-vm"></a>[Clone a macOS, Windows or Linux VM](docs/examples.md#clone-an-existing-vm) and [control its desktop](docs/api.md#computer-use).
- [Give an agent temporary access with MCP](docs/mcp.md) and [watch it work in Live View](docs/mcp.md#open-live-view).
- <a name="prepare-sandboxes-in-advance"></a>[Keep sandboxes ready for incoming jobs](docs/examples.md#prepare-sandboxes-in-advance).

[All examples](docs/examples.md) · [API reference](docs/api.md) · [Development](docs/examples.md#development)
