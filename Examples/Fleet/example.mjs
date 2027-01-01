// List computers, or pass one name and set VMPAL_FLEET_UUID to run a read-only script.
import { FleetClient, FleetCommandFailed } from "@tableplus/vmpal";

const fleet = new FleetClient(process.env.VMPAL_FLEET_TOKEN);
if (process.argv.length === 2) {
  for (const host of await fleet.listComputers()) {
    console.log([host.id, host.name, host.model, host.group, "online=" + host.online].join("\t"));
  }
} else {
  if (process.argv.length !== 3) throw new Error("Expected one computer name or no arguments");
  const host = await fleet.computer(process.argv[2], { fleetUUID: process.env.VMPAL_FLEET_UUID });

  // This script runs on the real computer as its signed-in user.
  const argv = host.system === "windows"
    ? ["powershell.exe", "-NoProfile", "-Command", "$PSVersionTable.PSVersion.ToString(); whoami.exe"]
    : ["/bin/sh", "-c", "set -eu\nuname -s\nwhoami"];
  try {
    const result = await host.exec(argv, { timeoutSeconds: 60, check: true });
    process.stdout.write(result.stdout);
    process.stderr.write(result.stderr);
  } catch (error) {
    if (error instanceof FleetCommandFailed) process.stderr.write(error.result.stderr);
    throw error;
  }
}
