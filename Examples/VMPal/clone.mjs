// Use a clean VM approved for sandbox clones. The clone can read the entire source disk.
// Start Containers. On macOS or Linux, leave both variables unset for local discovery.
// On Windows, update VMPal Service, shut down the source VM and set both variables.
// Local client: VMPAL_V1_API_URL=http://127.0.0.1:39868 (or the address shown in Settings).
// Fleet: VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox
// Set VMPAL_API_KEY in the same environment using the matching key from Add Client.

import { Sandbox } from "@tableplus/vmpal";

const vm = process.argv[2];
const desktop = process.argv.length === 4 && process.argv[3] === "--desktop";
if (!vm || vm === "--desktop" || (process.argv.length !== 3 && !desktop)) {
  console.error('Usage: node clone.mjs "Dev Mac" [--desktop]');
  process.exit(1);
}

const box = await Sandbox.createFromVM(vm, {
  // sourceLocation: "/Volumes/VMs/Templates",
  // location: "/Volumes/VMs/Scratch",
  // computer: "Build Mac", // Fleet only
  // Mac hosts only. Save the secret on that Mac and use a local or Fleet key.
  // allowDomains: ["api.github.com"],
  // secrets: ["GITHUB_TOKEN"],
});
try {
  // For a Windows shell command, pass an argument list such as ["cmd.exe", "/c", "ver"].
  const result = await box.exec(["whoami"], { check: true });
  console.log(result.stdout.trim());
  if (desktop) {
    const ui = box.computer;
    try {
      await ui.waitForIdle();
      const { width, height } = await ui.display();
      const windows = await ui.windows();
      const buttons = await ui.find({ role: "button" });
      console.log(`${width}x${height} pixels, windows=${windows.length}, accessible buttons=${buttons.length}`);
    } catch (error) {
      // Capture before cleanup. Keep the screenshot, tree and command output private.
      console.error((await ui.captureFailure(result)).steps);
      throw error;
    }
  }
} finally {
  await box.delete();
}
