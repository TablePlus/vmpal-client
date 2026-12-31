# Run a VMPal sandbox with the Daytona SDK

Each example uses the official Daytona SDK 2.23.0 to create a Linux VM, print `42` and delete the VM. Run the commands in this directory.

## Connect to VMPal

- **Local** — In VMPal, open **Settings › Sandboxes**. Turn on Containers if prompted, allow programs to create sandboxes and choose **Add Client**.
- **Fleet** — In **Fleet › Sandboxes**, an administrator chooses **Add Client** and selects computers. Commands, files and output pass through the Fleet server.

A Fleet client needs at least one assigned computer to create a sandbox. Use **Add Computer** on its card to assign one later and confirm if prompted to turn on sandboxes. No client ID is required. **Rotate Key** invalidates the old key immediately. Copy the new key and update `DAYTONA_API_KEY` in every program using this client.

Set both Daytona variables in the example process. Use the URL and matching key issued by VMPal. The examples stop if either variable is missing.

| Variable | Value |
| --- | --- |
| `DAYTONA_V2_API_URL` | Use the local VMPal URL (usually `http://127.0.0.1:39868`) or `https://vmpal.com/v1/sandbox` for Fleet, without a trailing slash. |
| `DAYTONA_API_KEY` | The client key issued for that address. Use a secret manager or a hidden prompt. Keep the key out of source files, shell history and the sandbox. |

For a local client in Bash or Zsh, run these lines one at a time. For Fleet, replace the URL with `https://vmpal.com/v1/sandbox`. Paste the key when `read` waits for input and press Return.

```sh
export DAYTONA_V2_API_URL=http://127.0.0.1:39868
read -rs DAYTONA_API_KEY
export DAYTONA_API_KEY
```

## Python 3.10+

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install daytona==2.23.0
python3 example.py
```

## TypeScript with Node.js 22.18+

```sh
npm install --no-save @daytona/sdk@2.23.0
node example.mts
```

## Go 1.26+

Initialize the module once, then use `go run .` for subsequent runs.

```sh
go mod init example.com/vmpal-daytona
go get go.daytona.com/sdk/v2@v2.23.0
go run .
```
