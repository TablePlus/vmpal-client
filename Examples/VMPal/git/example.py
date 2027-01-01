# Use a VMPal client key and URL in the calling program's environment.
# Local: VMPAL_V1_API_URL=http://127.0.0.1:39868 (or the URL in Settings)
# Fleet: VMPAL_V1_API_URL=https://vmpal.com/v1/sandbox
# Set VMPAL_API_KEY to the matching key from Add Client.
# The repository lives only in the disposable sandbox. No remote is used.

from vmpal import Sandbox

with Sandbox.create("node:24") as box:
    box.update_env({"STAGE": "test"})
    stage = box.exec(["printenv", "STAGE"], check=True).stdout.strip()
    box.update_env(unset=["STAGE"])

    box.git.init("repo")
    box.files.write("repo/README.md", f"Stage: {stage}\n")
    box.git.add("repo", ["README.md"])
    commit = box.git.commit("repo", "Record the stage", author="Sam", email="sam@example.com")
    history = box.git.history("repo")
    if not history or history[0].hash != commit.hash:
        raise RuntimeError("The new commit is missing from history.")
    print(history[0].hash, history[0].message)
