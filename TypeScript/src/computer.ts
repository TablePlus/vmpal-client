import { randomUUID } from "node:crypto";
import { Client, SandboxError } from "./client.ts";
import { validID } from "./fleet.ts";
import { recordOnFailure, type FailureRecordingOptions } from "./failure-recording.ts";
import { Recordings } from "./recordings.ts";
import type { Result } from "./sandbox.ts";

export interface ComputerPosition {
  x: number;
  y: number;
}

export interface ComputerDisplay {
  width: number;
  height: number;
}

export interface ClickOptions {
  button?: "left" | "right" | "middle";
  /** Only the left button supports more than one click. */
  count?: 1 | 2 | 3;
  modifiers?: readonly ("shift" | "ctrl" | "alt" | "cmd")[];
}

export interface ScreenshotOptions {
  /** Crop in default screenshot pixels before scaling down. */
  region?: readonly [left: number, top: number, right: number, bottom: number];
  /** Downscale to at most this width, from 1 to 8192 pixels. */
  maxWidth?: number;
  format?: "png" | "jpeg";
  /** JPEG only, from 1 to 100. */
  quality?: number;
  /** Mark the last pointer position sent by VMPal. */
  cursor?: boolean;
}

export interface ComputerElement extends ComputerPosition, ComputerDisplay {
  /** Opaque reference scoped to this Computer. */
  ref: string;
  role: string;
  name?: string;
  text?: string;
  value?: string;
  states?: string[];
  actions?: string[];
  url?: string;
}

export interface ComputerWindow {
  id: string;
  app: string;
  title: string;
  box?: [left: number, top: number, right: number, bottom: number];
  kind?: string;
  flags?: string[];
  url?: string;
  more?: string[];
  gap?: string;
  cut?: boolean;
  elements?: ComputerElement[];
}

export interface ComputerTree extends Record<string, unknown> {
  screen: ComputerDisplay;
  windows: ComputerWindow[];
  prompt?: { elements?: ComputerElement[]; [key: string]: unknown };
  shell?: ComputerElement[];
}

export interface ComputerFindOptions {
  name?: string;
  role?: string;
  /** Substring of the element's name. */
  contains?: string;
  /** Require this state, for example "editable". */
  state?: string;
  /** Exact window ID. Excludes prompts and the desktop shell. */
  windowId?: string;
}

export interface ComputerWaitOptions {
  /** How long to wait on the host in milliseconds, from 1 to 30,000. Defaults to 10,000. */
  timeoutMs?: number;
}

export interface ElementOptions extends ComputerWaitOptions {
  /** Restrict the name match to a specific role. */
  role?: string;
}

export interface TextWaitOptions extends ComputerWaitOptions {
  /** Wait until the text disappears. */
  gone?: boolean;
}

/** A completed desktop request. Arguments, return values and error details are excluded. */
export interface DesktopStep {
  action: "screenshot" | "tree" | "position" | "waitForElement" | "smartClick" | "fill" | "waitForText" |
    "waitForIdle" | "clickElement" | "focus" | "setValue" | "drag" | "mouseDown" | "mouseUp" |
    "click" | "move" | "scroll" | "type" | "press" | "holdKey" | "keyDown" | "keyUp" | "releaseInput";
  elapsedMs: number;
  /** Whether a valid reply arrived. A lost reply can follow a successful action. */
  ok: boolean;
}

/** In-memory diagnostics. Read the sensitive artifacts explicitly. Logging or
 * serializing this object by default only shows capturedAt, steps and unavailable. */
export class FailureDiagnostics {
  readonly capturedAt: string;
  /** The last 32 user requests on this Computer, in completion order. */
  readonly steps: DesktopStep[];
  readonly unavailable: readonly ("screenshot" | "tree")[];
  readonly #screenshot?: Buffer;
  readonly #tree?: ComputerTree;
  readonly #result?: Result;

  /** @internal */
  constructor(capturedAt: string, steps: DesktopStep[], screenshot?: Buffer, tree?: ComputerTree, result?: Result) {
    this.capturedAt = capturedAt;
    this.steps = steps;
    const unavailable: ("screenshot" | "tree")[] = [];
    if (!screenshot) unavailable.push("screenshot");
    if (!tree) unavailable.push("tree");
    this.unavailable = unavailable;
    this.#screenshot = screenshot;
    this.#tree = tree;
    this.#result = result;
  }

  get screenshot(): Buffer | undefined { return this.#screenshot; }
  get tree(): ComputerTree | undefined { return this.#tree; }
  get result(): Result | undefined { return this.#result; }
}

function integer(value: number, field: string, low: number, high: number): number {
  if (!Number.isInteger(value) || value < low || value > high) {
    throw new SandboxError(`${field} must be an integer from ${low} to ${high}.`);
  }
  return value;
}

function required(value: string, field: string): string {
  if (typeof value !== "string" || !value.trim()) throw new SandboxError(`Specify a nonempty ${field}.`);
  if (/\p{Cs}/u.test(value)) throw new SandboxError(`Use valid Unicode for ${field}.`);
  return value;
}

function waitTimeout(ms = 10_000): number {
  return integer(ms, "timeoutMs", 1, 30_000);
}

function elementFields(name: string, { role, timeoutMs }: ElementOptions) {
  required(name, "element name");
  if (role !== undefined) required(role, "role");
  if (Buffer.byteLength(name) > 4096 || (role !== undefined && Buffer.byteLength(role) > 4096)) {
    throw new SandboxError("Use at most 4,096 UTF-8 bytes each for the element name and role.");
  }
  return { name, role, timeoutMs: waitTimeout(timeoutMs) };
}

function windowsOf(tree: ComputerTree): ComputerWindow[] {
  if (!Array.isArray(tree.windows) || tree.windows.some(w => !w || typeof w !== "object" || Array.isArray(w))) {
    throw new SandboxError("VMPal returned an invalid window list.");
  }
  return tree.windows;
}

function acknowledged(reply: { ok?: boolean } | null) {
  if (reply?.ok !== true) throw new SandboxError("VMPal could not apply the input.");
}

function screenshotOf(data: Buffer, jpeg = false): Buffer {
  const signature = Buffer.from(jpeg ? "ffd8ff" : "89504e470d0a1a0a", "hex");
  if (!Buffer.isBuffer(data) || !data.subarray(0, signature.length).equals(signature)) {
    throw new SandboxError("VMPal did not return a " + (jpeg ? "JPEG" : "PNG") + " screenshot.");
  }
  return data;
}

function checkOptions(options: object, keys: string[]): void {
  if (!options || typeof options !== "object" || Array.isArray(options) || Object.keys(options).some(key => !keys.includes(key))) {
    throw new SandboxError("Expected an options object with keys from " + keys.join(", ") + ".");
  }
}

function treeOf(tree: ComputerTree): ComputerTree {
  if (!tree || typeof tree !== "object" || Array.isArray(tree)) throw new SandboxError("VMPal returned an invalid accessibility tree.");
  return tree;
}

/**
 * Control a VM clone or a Linux display after startDesktop().
 * Coordinates are pixels in the screenshot. Keep the same Computer for
 * reading and using element refs and for both halves of a held gesture.
 * Release held input in a finally block. The host also releases it after
 * 15 seconds without further input.
 */
export class Computer {
  readonly recordings: Recordings;
  readonly #client: Client;
  readonly #path?: string;
  readonly #session?: string;
  readonly #steps: DesktopStep[] = [];

  constructor(sandboxID: string, client = new Client()) {
    this.#client = client;
    this.recordings = new Recordings(sandboxID, client);
    if (validID(sandboxID).startsWith("vm_") || (client.keyed && /^[0-9a-f]{12}$/.test(sandboxID))) {
      this.#path = "/sandboxes/" + encodeURIComponent(sandboxID) + "/computer";
      this.#session = randomUUID();
    }
  }

  async #request<T, R>(action: DesktopStep["action"], fields: Record<string, unknown>, decode: (reply: T) => R,
    record = true): Promise<R> {
    if (!this.#path) throw new SandboxError("Use a VM clone or a Linux image with a Settings or Fleet key and startDesktop().");
    // An input event can have taken effect even when its response was lost.
    const body = { action, session: this.#session, ...fields };
    const start = performance.now();
    let ok = false;
    try {
      const reply = await this.#client.call<T>("POST", this.#path, { body, raw: action === "screenshot" });
      const value = decode(reply);
      ok = true;
      return value;
    } finally {
      if (record) {
        if (this.#steps.length === 32) this.#steps.shift();
        this.#steps.push({ action, elapsedMs: Math.round(performance.now() - start), ok });
      }
    }
  }

  #call(action: DesktopStep["action"], fields: Record<string, unknown> = {}): Promise<void> {
    return this.#request(action, fields, acknowledged);
  }

  /** Return the guest display as PNG (default) or JPEG. Clicks always use full-size desktop pixels. */
  async screenshot(options: ScreenshotOptions = {}): Promise<Buffer> {
    checkOptions(options, ["region", "maxWidth", "format", "quality", "cursor"]);
    const { region, maxWidth, format, quality, cursor } = options;
    if (region !== undefined) {
      if (!Array.isArray(region) || region.length !== 4) throw new SandboxError("Use a region of [left, top, right, bottom].");
      for (const coord of region) integer(coord, "region coordinate", 0, 65535);
      if (region[0] >= region[2] || region[1] >= region[3]) {
        throw new SandboxError("The screenshot region must have positive width and height.");
      }
    }
    if (maxWidth !== undefined) integer(maxWidth, "maxWidth", 1, 8192);
    if (format !== undefined && format !== "png" && format !== "jpeg") {
      throw new SandboxError("The screenshot format must be png or jpeg.");
    }
    if (quality !== undefined) {
      if (format !== "jpeg") throw new SandboxError("Quality requires JPEG format.");
      integer(quality, "quality", 1, 100);
    }
    if (cursor !== undefined && typeof cursor !== "boolean") throw new SandboxError("cursor must be a boolean.");
    return this.#request("screenshot", { region, maxWidth, format, quality, cursor },
      (data: Buffer) => screenshotOf(data, format === "jpeg"));
  }

  /** Read the guest accessibility tree, where supported by VMPal Tools. */
  async tree(): Promise<ComputerTree> {
    return this.#request("tree", {}, treeOf);
  }

  /** Get the guest display's width and height in screenshot pixels. */
  async display(): Promise<ComputerDisplay> {
    return this.#request("tree", {}, (tree: ComputerTree) => {
      const { screen } = treeOf(tree);
      if (!Number.isInteger(screen?.width) || !Number.isInteger(screen?.height) || screen.width <= 0 || screen.height <= 0) {
        throw new SandboxError("VMPal returned an invalid display size.");
      }
      return screen;
    });
  }

  /** List guest windows from front to back. */
  async windows(): Promise<ComputerWindow[]> {
    return this.#request("tree", {}, (tree: ComputerTree) => windowsOf(treeOf(tree)));
  }

  /** Find elements in a fresh tree. All filters must match. Only windowId is case-sensitive. */
  async find({ name, role, contains, state, windowId }: ComputerFindOptions = {}): Promise<ComputerElement[]> {
    const wantedName = name === undefined ? undefined : required(name, "name").toLowerCase();
    const wantedRole = role === undefined ? undefined : required(role, "role").toLowerCase();
    const substring = contains === undefined ? undefined : required(contains, "contains").toLowerCase();
    const wantedState = state === undefined ? undefined : required(state, "state").toLowerCase();
    if (windowId !== undefined) required(windowId, "windowId");
    return this.#request("tree", {}, (reply: ComputerTree) => {
      const tree = treeOf(reply);
      if (tree.prompt != null && (typeof tree.prompt !== "object" || Array.isArray(tree.prompt))) {
        throw new SandboxError("VMPal returned an invalid prompt.");
      }
      const windows = windowsOf(tree);
      const groups = windowId === undefined
        ? [tree.prompt?.elements, ...windows.map(w => w.elements), tree.shell]
        : windows.filter(w => w.id === windowId).map(w => w.elements);
      if (groups.some(group => group !== undefined && !Array.isArray(group))) {
        throw new SandboxError("VMPal returned an invalid element list.");
      }
      return groups.flat().filter((e): e is ComputerElement => typeof e?.ref === "string" && !!e.ref.trim() &&
        (wantedName === undefined || (typeof e.name === "string" && e.name.toLowerCase() === wantedName)) &&
        (substring === undefined || (typeof e.name === "string" && e.name.toLowerCase().includes(substring))) &&
        (wantedState === undefined || (Array.isArray(e.states) &&
          e.states.some(s => typeof s === "string" && s.toLowerCase() === wantedState))) &&
        (wantedRole === undefined || (typeof e.role === "string" && e.role.toLowerCase() === wantedRole)));
    });
  }

  /** Wait on the host for a unique, actionable control in the guest. */
  async waitForElement(name: string, options: ElementOptions = {}): Promise<ComputerElement> {
    return this.#request("waitForElement", elementFields(name, options), (reply: { ok: boolean; element: ComputerElement }) => {
      acknowledged(reply);
      const { element } = reply;
      if (typeof element?.ref !== "string" || !element.ref.trim() ||
          typeof element.role !== "string" || !element.role.trim()) {
        throw new SandboxError("VMPal returned an invalid element.");
      }
      return element;
    });
  }

  /** Wait for a unique, enabled control and click it once on the host. */
  async smartClick(name: string, options: ElementOptions = {}): Promise<void> {
    await this.#call("smartClick", elementFields(name, options));
  }

  /** Replace a non-password field and verify the guest reports the requested value.
   * Use up to 159 UTF-16 code units or an empty string to clear the field.
   * A verification error can follow a successful edit. */
  async fill(name: string, value: string, options: ElementOptions = {}): Promise<void> {
    if (typeof value !== "string" || /[\p{Cc}\p{Cf}\p{Cs}\u2028\u2029]/u.test(value)) {
      throw new SandboxError("Use a single line of text without control characters.");
    }
    if (value.length > 159) {
      throw new SandboxError("Only 159 UTF-16 code units can be verified. Use setValue for longer, unverified input.");
    }
    await this.#call("fill", { ...elementFields(name, options), value });
  }

  /** Wait for text to appear on the screen, or disappear with gone: true. */
  async waitForText(text: string, { gone = false, timeoutMs }: TextWaitOptions = {}): Promise<void> {
    required(text, "text");
    if (text.length > 400 || [...text].length > 200) throw new SandboxError("Use up to 200 characters of text.");
    if (typeof gone !== "boolean") throw new SandboxError("gone must be a boolean.");
    await this.#call("waitForText", { text, gone: gone || undefined, timeoutMs: waitTimeout(timeoutMs) });
  }

  /** Wait for the guest display to settle. */
  async waitForIdle({ timeoutMs }: ComputerWaitOptions = {}): Promise<void> {
    await this.#call("waitForIdle", { timeoutMs: waitTimeout(timeoutMs) });
  }

  /** Record a desktop test. On failure, save private evidence under the supplied
   * local directory and rethrow the original error. Screenshots and videos can contain secrets. */
  recordOnFailure<T>(directory: string, run: () => T | Promise<T>, options: FailureRecordingOptions = {}): Promise<T> {
    return recordOnFailure(this, directory, run, options);
  }

  /** Collect diagnostics after a failure without writing files or running another command.
   * Pass the failed command's result to include its exit code and output. */
  async captureFailure(result?: Result): Promise<FailureDiagnostics> {
    const capturedAt = new Date().toISOString();
    const steps = this.#steps.map(step => ({ ...step }));
    // The host serializes actions. Try both reads in turn, excluding only these
    // requests from the history so concurrent user actions still appear later.
    const screenshot = await this.#request("screenshot", {}, screenshotOf, false).catch(() => undefined);
    const tree = await this.#request("tree", {}, treeOf, false).catch(() => undefined);
    return new FailureDiagnostics(capturedAt, steps, screenshot, tree, result);
  }

  /** Click an element by the ref from tree() or find(). */
  async clickElement(ref: string): Promise<void> {
    await this.#call("clickElement", { ref: required(ref, "ref") });
  }

  /** Click a uniquely named element. VMPal rejects ambiguous matches. */
  async clickText(name: string): Promise<void> {
    await this.#call("clickElement", { name: required(name, "name") });
  }

  /** Focus an editable field. Password fields are excluded. */
  async focus(ref: string): Promise<void> {
    await this.#call("focus", { ref: required(ref, "ref") });
  }

  /**
   * Replace up to 5,000 characters on one line after VMPal confirms focus.
   * An empty string clears the field. Password fields are excluded.
   */
  async setValue(ref: string, value: string): Promise<void> {
    if (typeof value !== "string") throw new SandboxError("The element value must be a string.");
    await this.#call("setValue", { ref: required(ref, "ref"), value });
  }

  /** Get the last pointer coordinates VMPal sent, in screenshot pixels. */
  async position(): Promise<ComputerPosition> {
    return this.#request("position", {}, (point: ComputerPosition) => {
      if (!Number.isInteger(point?.x) || !Number.isInteger(point?.y) || point.x < 0 || point.y < 0) {
        throw new SandboxError("VMPal returned an invalid pointer position.");
      }
      return point;
    });
  }

  /** Drag with the left mouse button over 50 to 5,000 milliseconds. */
  async drag(fromX: number, fromY: number, toX: number, toY: number, durationMs = 500): Promise<void> {
    await this.#call("drag", {
      fromX: integer(fromX, "fromX", 0, 65535), fromY: integer(fromY, "fromY", 0, 65535),
      toX: integer(toX, "toX", 0, 65535), toY: integer(toY, "toY", 0, 65535),
      durationMs: integer(durationMs, "durationMs", 50, 5000),
    });
  }

  /** Press the left button at the pointer. Call mouseUp() in a finally block. */
  async mouseDown(): Promise<void> {
    await this.#call("mouseDown");
  }

  /** Release the left mouse button. */
  async mouseUp(): Promise<void> {
    await this.#call("mouseUp");
  }

  /** Send the click gesture and modifiers together in one request. */
  async click(x: number, y: number, options: ClickOptions = {}): Promise<void> {
    checkOptions(options, ["button", "count", "modifiers"]);
    integer(x, "x", 0, 65535);
    integer(y, "y", 0, 65535);
    const { button, count, modifiers } = options;
    if (button !== undefined && !["left", "right", "middle"].includes(button)) {
      throw new SandboxError("button must be left, right or middle.");
    }
    if (count !== undefined) {
      integer(count, "count", 1, 3);
      if (count > 1 && button !== undefined && button !== "left") throw new SandboxError("Only left clicks can repeat.");
    }
    if (modifiers !== undefined && (!Array.isArray(modifiers) || modifiers.length > 4 ||
        new Set(modifiers).size !== modifiers.length || [...modifiers].some(key => !["shift", "ctrl", "alt", "cmd"].includes(key)))) {
      throw new SandboxError("Use each modifier at most once from shift, ctrl, alt and cmd.");
    }
    await this.#call("click", { x, y, button, count, modifiers });
  }

  async rightClick(x: number, y: number, options: Pick<ClickOptions, "modifiers"> = {}): Promise<void> {
    checkOptions(options, ["modifiers"]);
    await this.click(x, y, { button: "right", modifiers: options.modifiers });
  }

  async middleClick(x: number, y: number, options: Pick<ClickOptions, "modifiers"> = {}): Promise<void> {
    checkOptions(options, ["modifiers"]);
    await this.click(x, y, { button: "middle", modifiers: options.modifiers });
  }

  async doubleClick(x: number, y: number, options: Pick<ClickOptions, "modifiers"> = {}): Promise<void> {
    checkOptions(options, ["modifiers"]);
    await this.click(x, y, { count: 2, modifiers: options.modifiers });
  }

  async move(x: number, y: number): Promise<void> {
    await this.#call("move", { x, y });
  }

  /** Scroll at (x, y) in wheel notches. Positive values scroll right and down. */
  async scroll(x: number, y: number, deltaX: number, deltaY: number): Promise<void> {
    await this.#call("scroll", { x, y, deltaX, deltaY });
  }

  async type(text: string): Promise<void> {
    await this.#call("type", { text });
  }

  /** Press a key or chord, such as Enter or Ctrl+C. */
  async press(key: string): Promise<void> {
    await this.#call("press", { key });
  }

  /** Have VMPal hold and release a key over 1 to 30,000 milliseconds. */
  async holdKey(key: string, durationMs: number): Promise<void> {
    await this.#call("holdKey", { key: required(key, "key"), durationMs: integer(durationMs, "durationMs", 1, 30000) });
  }

  /** Hold a key until keyUp(). Release it in a finally block. */
  async keyDown(key: string): Promise<void> {
    await this.#call("keyDown", { key: required(key, "key") });
  }

  /** Release a held key. */
  async keyUp(key: string): Promise<void> {
    await this.#call("keyUp", { key: required(key, "key") });
  }

  /** Release all keys and buttons held by this Computer. */
  async releaseInput(): Promise<void> {
    await this.#call("releaseInput");
  }
}
