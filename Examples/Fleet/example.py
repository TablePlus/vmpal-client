"""List computers, or pass one name and set VMPAL_FLEET_UUID to run a read-only script."""

import os
import sys

from vmpal import FleetClient, FleetCommandFailed


def main() -> None:
    fleet = FleetClient(os.environ["VMPAL_FLEET_TOKEN"])
    if len(sys.argv) == 1:
        for host in fleet.list_computers():
            print(host.id, host.name, host.model, host.group, f"online={host.online}", sep="\t")
        return
    if len(sys.argv) != 2:
        raise SystemExit("Expected one computer name or no arguments")
    host = fleet.computer(sys.argv[1], fleet_uuid=os.environ["VMPAL_FLEET_UUID"])

    # This script runs on the real computer as its signed-in user.
    argv = ["/bin/sh", "-c", "set -eu\nuname -s\nwhoami"]
    if host.system == "windows":
        argv = ["powershell.exe", "-NoProfile", "-Command", "$PSVersionTable.PSVersion.ToString(); whoami.exe"]
    try:
        result = host.exec(argv, timeout_seconds=60, check=True)
    except FleetCommandFailed as exc:
        sys.stderr.write(exc.result.stderr)
        raise SystemExit(str(exc)) from None
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)


if __name__ == "__main__":
    main()
