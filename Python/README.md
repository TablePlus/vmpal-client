# VMPal Agent Sandbox for Python

Run commands in disposable Linux VMs with Python 3.10 or later.

```sh
python3 -m pip install vmpal
```

## Choose where to run

- **Local discovery on macOS or Linux.** Start Containers in [VMPal](https://vmpal.com/download) and leave the sandbox URL and key unset.
- **Local client on Windows, macOS or Linux.** Open **Settings › Sandboxes › Add Client**. Set `VMPAL_V1_API_URL` to the displayed URL (usually `http://127.0.0.1:39868`) and `VMPAL_API_KEY` to the key VMPal shows once.
- **Fleet.** In **Fleet › Sandboxes**, an administrator chooses **Add Client** and selects computers. Set `VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox` and `VMPAL_API_KEY` to the key from Fleet. No client ID is required.

A Fleet client needs at least one assigned computer to create a sandbox. Use **Add Computer** on its card to assign one later. **Rotate Key** invalidates the old key immediately. Copy the new key and update `VMPAL_API_KEY` in every program that uses it.

Set one matching pair in your program’s environment before it starts. The SDK rejects mixed or incomplete pairs. Keep the key out of code, logs and the sandbox.

## Run the example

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

[Connection guide](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#connect) · [Examples](https://github.com/TablePlus/vmpal-client/tree/main/Examples/VMPal)
