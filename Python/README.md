# VMPal Agent Sandbox for Python

Run commands in disposable Linux VMs with Python 3.10 or later.

```sh
python -m pip install vmpal
```

```python
from vmpal import Sandbox

with Sandbox.create("alpine:3.24") as box:
    result = box.exec(["sh", "-c", "echo $((6 * 7))"], check=True)
    print(result.stdout.strip())
```

## Choose where to run

For local use on macOS or Linux, start Containers in [VMPal](https://vmpal.com/download) and leave the sandbox credentials unset.

To run the same code through Fleet, set `DAYTONA_V2_API_URL=https://vmpal.com/v1/sandbox` and `DAYTONA_API_KEY` to the key from **Fleet › Sandboxes** in your process environment. Keep the key out of source code and the sandbox. Use the URL and key from **Settings › Sandboxes** instead for a local client on Mac, Windows or Linux.

The example prints `42` and deletes the sandbox. Networking is off by default. Directory transfers through a client-key endpoint need `tar` in the image.

[Connection guide](https://github.com/TablePlus/vmpal-client/blob/main/docs/api.md#connect) · [Examples](https://github.com/TablePlus/vmpal-client)
