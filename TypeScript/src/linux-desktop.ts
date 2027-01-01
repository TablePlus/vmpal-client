import { type Client, SandboxError } from "./client.ts";

/** New processes inherit this X display while the Linux desktop is running. */
export interface DesktopStatus {
  running: boolean;
  display: string;
  width: number;
  height: number;
}

export async function desktopAction(client: Client, path: string,
  action: "startDesktop" | "desktopStatus" | "stopDesktop"): Promise<DesktopStatus> {
  if (!client.keyed || !/^\/sandboxes\/[a-f0-9]{12}$/.test(path)) {
    throw new SandboxError("Use a Linux image with a Settings or Fleet key.");
  }
  const data = await client.call<DesktopStatus>("POST", path + "/computer", { body: { action } });
  if (typeof data?.running !== "boolean" || (action === "startDesktop" && !data.running) ||
      (action === "stopDesktop" && data.running) || typeof data.display !== "string" ||
      !/^:[0-9]{1,5}$/.test(data.display) || [data.width, data.height].some(n => !Number.isInteger(n) || n < 1 || n > 65535)) {
    throw new SandboxError("Invalid Linux desktop status.");
  }
  const { running, display, width, height } = data;
  return { running, display, width, height };
}
