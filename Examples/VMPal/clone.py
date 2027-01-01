# Use a clean VM approved for sandbox clones. The clone can read the entire source disk.
# On the host Mac, start Containers and leave both variables unset for local discovery.
# Local client: VMPAL_V1_API_URL=http://127.0.0.1:39868 (or the address shown in Settings).
# Fleet: VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox
# Set VMPAL_API_KEY in the same environment using the matching key from Add Client.

import argparse

from vmpal import Sandbox

parser = argparse.ArgumentParser(description="Print the signed-in user of a disposable VM clone.")
parser.add_argument("vm", help="VM name, UUID or absolute .vmpal path on the host Mac")
args = parser.parse_args()

with Sandbox.create_from_vm(
    args.vm,
    # source_location="/Volumes/VMs/Templates",
    # location="/Volumes/VMs/Scratch",
    # computer="Build Mac",  # Fleet only
    # Local client or Fleet only. Save the named secret on the host first.
    # allow_domains=["api.github.com"],
    # secrets=["GITHUB_TOKEN"],
) as box:
    # For a Windows shell command, pass an argument list such as ["cmd.exe", "/c", "ver"].
    result = box.exec(["whoami"], check=True)
    print(result.stdout.strip())
    # png = box.computer.screenshot()  # PNG bytes from the clone's desktop.
