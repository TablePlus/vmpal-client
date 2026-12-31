# For local VMPal, use DAYTONA_V2_API_URL from Settings › Sandboxes (usually http://127.0.0.1:39868).
# For Fleet, use DAYTONA_V2_API_URL=https://vmpal.com/v1/sandbox
# Set DAYTONA_API_KEY to the matching key from Add Client in VMPal or Fleet.

import os


def run():
    from daytona import Daytona

    with Daytona() as root:
        box = root.v2.create("python:3.12-slim")
        try:
            if box.state != "started":
                box.wait(timeout=240)
            result = box.exec("python3 -c 'print(6 * 7)'")
            if result.exit_code != 0:
                raise RuntimeError("The command failed.")
            print(result.stdout.strip())
        finally:
            box.delete()


if __name__ == "__main__":
    for name in ("DAYTONA_V2_API_URL", "DAYTONA_API_KEY"):
        if not os.getenv(name, "").strip():
            raise SystemExit(f"Set {name} before running this example.")
    try:
        run()
    except Exception as error:
        raise SystemExit(f"Sandbox example failed ({type(error).__name__}).") from None
