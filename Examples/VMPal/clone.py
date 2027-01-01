# Use a clean VM approved for sandbox clones. The clone can read the entire source disk.
# Start Containers. On macOS or Linux, leave both variables unset for local discovery.
# On Windows, update VMPal Service, shut down the source VM and set both variables.
# Local client: VMPAL_V1_API_URL=http://127.0.0.1:39868 (or the address shown in Settings).
# Fleet: VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox
# Set VMPAL_API_KEY in the same environment using the matching key from Add Client.

import argparse
import sys

from vmpal import Sandbox

parser = argparse.ArgumentParser(description="Print the signed-in user of a disposable VM clone.")
parser.add_argument("vm", help="VM name, UUID or absolute .vmpal path on the host")
parser.add_argument("--desktop", action="store_true", help="Inspect the guest desktop with VMPal Tools")
args = parser.parse_args()

with Sandbox.create_from_vm(
    args.vm,
    # source_location="/Volumes/VMs/Templates",
    # location="/Volumes/VMs/Scratch",
    # computer="Build Mac",  # Fleet only
    # Mac hosts only. Save the secret on that Mac and use a local or Fleet key.
    # allow_domains=["api.github.com"],
    # secrets=["GITHUB_TOKEN"],
) as box:
    # For a Windows shell command, pass an argument list such as ["cmd.exe", "/c", "ver"].
    result = box.exec(["whoami"], check=True)
    print(result.stdout.strip())
    if args.desktop:
        ui = box.computer
        try:
            ui.wait_for_idle()
            screen = ui.display()
            windows = ui.windows()
            buttons = ui.find(role="button")
            print(f"{screen['width']}x{screen['height']} pixels, windows={len(windows)}, accessible buttons={len(buttons)}")
        except Exception:
            # Capture before cleanup. Keep the screenshot, tree and command output private.
            print(ui.capture_failure(result).steps, file=sys.stderr)
            raise
