// Use a clean VM approved for sandbox clones. The clone can read the entire source disk.
// On the host Mac, start Containers and leave both variables unset for local discovery.
// Local client: VMPAL_V1_API_URL=http://127.0.0.1:39868 (or the address shown in Settings).
// Fleet: VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox
// Set VMPAL_API_KEY in the same environment using the matching key from Add Client.

import { Sandbox } from "@tableplus/vmpal";

const vm = process.argv[2];
if (!vm || process.argv.length !== 3) {
  console.error('Usage: node clone.mjs "Dev Mac"');
  process.exit(1);
}

const box = await Sandbox.createFromVM(vm, {
  // sourceLocation: "/Volumes/VMs/Templates",
  // location: "/Volumes/VMs/Scratch",
  // computer: "Build Mac", // Fleet only
  // Local client or Fleet only. Save the named secret on the host first.
  // allowDomains: ["api.github.com"],
  // secrets: ["GITHUB_TOKEN"],
});
try {
  // For a Windows shell command, pass an argument list such as ["cmd.exe", "/c", "ver"].
  const result = await box.exec(["whoami"], { check: true });
  console.log(result.stdout.trim());
  // const png = await box.computer.screenshot(); // PNG bytes from the clone's desktop.
} finally {
  await box.delete();
}
