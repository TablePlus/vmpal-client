import { inspect } from "node:util";
import { Client, SandboxError } from "./client.ts";
import { toolbox } from "./fleet.ts";

export interface SystemMetrics {
  timestamp: string;
  cpuCount: number;
  /** Fraction of all CPU cores, in [0, 1]. */
  cpuUtilization: number;
  memoryUsageBytes: number;
  memoryTotalBytes: number;
  diskUsageBytes: number;
  diskTotalBytes: number;
}

export interface PreviewEndpoint {
  port: number;
  url: string;
  public: boolean;
  createdAt: string;
}

type Endpoint = Omit<PreviewEndpoint, "createdAt"> & { created_at: string };
function endpoint({ port, url, public: visible, created_at }: Endpoint): PreviewEndpoint {
  return { port, url, public: visible, createdAt: created_at };
}

export interface PreviewLink {
  url: string;
  token: string;
}

export interface SignedPreviewLink extends PreviewLink {
  expiresAt: string;
}

function sensitive<T extends PreviewLink>(link: T): T {
  return Object.defineProperty(link, inspect.custom, { value: () => "PreviewLink { redacted }" });
}

function check(enabled: boolean): void {
  if (!enabled) throw new SandboxError("Use a Linux image sandbox with a Settings or Fleet key for metrics and previews.");
}

export async function getMetrics(client: Client, path: string, enabled: boolean): Promise<SystemMetrics> {
  check(enabled);
  return client.call("GET", toolbox(path) + "/system/metrics", { again: true });
}

export class Ports {
  readonly #client: Client;
  readonly #path: string;
  readonly #enabled: boolean;

  /** @internal */
  constructor(client: Client, path: string, enabled: boolean) {
    this.#client = client;
    this.#path = path;
    this.#enabled = enabled;
  }

  #port(port: number): string {
    check(this.#enabled);
    if (!Number.isInteger(port) || port < 1 || port > 65535) throw new SandboxError("Port must be between 1 and 65535.");
    return this.#path + "/ports/" + port;
  }

  /** A private preview by default, including when changing a public port back to private. */
  async expose(port: number, options: { public?: boolean } = {}): Promise<PreviewEndpoint> {
    const { public: visible = false } = options;
    if (typeof visible !== "boolean") throw new SandboxError("public must be a boolean.");
    return endpoint(await this.#client.call("PUT", this.#port(port), { body: { public: visible } }));
  }

  async list(): Promise<PreviewEndpoint[]> {
    check(this.#enabled);
    const page = await this.#client.call<{ ports: Endpoint[] }>("GET", this.#path + "/ports", { again: true });
    return page.ports.map(endpoint);
  }

  /** List TCP listeners, including services without preview mappings. */
  async listListening(): Promise<number[]> {
    check(this.#enabled);
    const page = await this.#client.call<{ ports: number[] }>("GET", toolbox(this.#path) + "/port", { again: true });
    if (!Array.isArray(page?.ports) || page.ports.some(p => !Number.isInteger(p) || p < 1 || p > 65535)) {
      throw new SandboxError("Invalid listening port list.");
    }
    return page.ports;
  }

  async isInUse(port: number): Promise<boolean> {
    this.#port(port);
    const path = toolbox(this.#path) + "/port/" + port + "/in-use";
    const data = await this.#client.call<{ isInUse: boolean }>("GET", path, { again: true });
    if (typeof data?.isInUse !== "boolean") throw new SandboxError("Invalid listening port response.");
    return data.isInUse;
  }

  async get(port: number): Promise<PreviewEndpoint> {
    return endpoint(await this.#client.call("GET", this.#port(port), { again: true }));
  }

  /** Removes the mapping. Use revokeSignedPreviewLinks to invalidate signed URLs. */
  async unexpose(port: number): Promise<void> {
    await this.#client.call("DELETE", this.#port(port));
  }

  /** Send token as x-daytona-preview-token. Existing public ports remain public. */
  async previewLink(port: number): Promise<PreviewLink> {
    const { url, token } = await this.#client.call<PreviewLink>("POST", this.#port(port) + "/preview-url");
    return sensitive({ url, token });
  }

  /** A bearer URL valid for 60 seconds by default. Keep it private. */
  async signedPreviewLink(port: number, { expiresInSeconds = 60 }: { expiresInSeconds?: number } = {}): Promise<SignedPreviewLink> {
    if (!Number.isInteger(expiresInSeconds) || expiresInSeconds < 1 || expiresInSeconds > 604800) {
      throw new SandboxError("Preview lifetime must be 1 to 604800 whole seconds.");
    }
    const { url, token, expires_at } = await this.#client.call<PreviewLink & { expires_at: string }>(
      "POST", this.#port(port) + "/signed-preview-urls", { body: { expires_in_seconds: expiresInSeconds } },
    );
    return sensitive({ url, token, expiresAt: expires_at });
  }

  /** Invalidate all signed preview URLs for this sandbox. */
  async revokeSignedPreviewLinks(): Promise<void> {
    check(this.#enabled);
    await this.#client.call("POST", this.#path + "/signed-preview-urls/revoke");
  }
}
