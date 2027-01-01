// Use a VMPal client key and URL in the calling program's environment.
// Local: VMPAL_V1_API_URL=http://127.0.0.1:39868 (or the URL in Settings)
// Fleet: VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox
// Set VMPAL_API_KEY to the matching key from Add Client.
// The repository lives only in the disposable sandbox. No remote is used.

import { Sandbox } from "@tableplus/vmpal";

const box = await Sandbox.create("node:24");
try {
  await box.updateEnv({ STAGE: "test" });
  const stage = await box.exec(["printenv", "STAGE"], { check: true });
  await box.updateEnv({}, { unset: ["STAGE"] });

  await box.git.init("repo");
  await box.files.write("repo/README.md", `Stage: ${stage.stdout.trim()}\n`);
  await box.git.add("repo", ["README.md"]);
  const commit = await box.git.commit("repo", "Record the stage", {
    author: "Sam", email: "sam@example.com",
  });
  const history = await box.git.history("repo");
  if (history[0]?.hash !== commit.hash) throw new Error("The new commit is missing from history.");
  console.log(history[0].hash, history[0].message);
} finally {
  await box.delete();
}
