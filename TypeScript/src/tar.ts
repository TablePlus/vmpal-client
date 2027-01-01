import { constants } from "node:fs";
import fs from "node:fs/promises";
import path from "node:path";
import { CHUNK, SandboxError, type Write } from "./client.ts";

const BLOCK = 512;

function octal(value: number, size: number): Buffer {
  const field = Buffer.alloc(size);
  const digits = value.toString(8);
  if (digits.length < size) {
    field.write(digits.padStart(size - 1, "0"));
  } else {
    // GNU's base-256 numbers, for files of 8 GB and more.
    let left = BigInt(value);
    for (let index = size - 1; index > 0; index--, left >>= 8n) field[index] = Number(left & 0xffn);
    field[0] = 0x80;
  }
  return field;
}

type Entry = { name: string; mode: number; size: number; time: number; type: string; link?: string };

function header(entry: Entry, ustar = false): Buffer {
  const blocks: Buffer[] = [];
  const name = Buffer.from(entry.name);
  const link = Buffer.from(entry.link ?? "");
  // Names that don't fit the header go before it, as GNU tar writes them.
  for (const [type, value] of [["K", link], ["L", name]] as const) {
    if (value.length > 100) {
      const data = Buffer.concat([value, Buffer.alloc(1)]);
      blocks.push(header({ name: "././@LongLink", mode: 0, size: data.length, time: 0, type }), data, padding(data.length));
    }
  }
  const block = Buffer.alloc(BLOCK);
  name.copy(block, 0, 0, 100);
  octal(entry.mode, 8).copy(block, 100);
  octal(0, 8).copy(block, 108);
  octal(0, 8).copy(block, 116);
  octal(entry.size, 12).copy(block, 124);
  octal(Math.max(0, Math.floor(entry.time)), 12).copy(block, 136);
  block.fill(" ", 148, 156);
  block.write(entry.type, 156);
  link.copy(block, 157, 0, 100);
  block.write(ustar ? "ustar\x0000" : "ustar  \0", 257);
  const sum = block.reduce((total, byte) => total + byte, 0);
  block.write(sum.toString(8).padStart(6, "0") + "\0 ", 148);
  blocks.push(block);
  return Buffer.concat(blocks);
}

function padding(size: number): Buffer {
  return Buffer.alloc((BLOCK - (size % BLOCK)) % BLOCK);
}

/** Only regular in-memory entries with validated USTAR names. No filesystem access. */
export function packBuild(files: ReadonlyMap<string, Buffer>): Buffer {
  const blocks: Buffer[] = [];
  for (const [name, data] of files) {
    blocks.push(header({ name, mode: 0o644, size: data.length, time: 0, type: "0" }, true), data, padding(data.length));
  }
  blocks.push(Buffer.alloc(BLOCK * 2));
  return Buffer.concat(blocks);
}

/** source as name, or with "" a folder's contents. Links stay links. */
export async function pack(source: string, name: string, write: Write): Promise<void> {
  const add = async (item: string, name: string): Promise<void> => {
    const info = await fs.lstat(item);
    const mode = info.mode & 0o7777;
    const time = info.mtimeMs / 1000;
    if (info.isDirectory()) {
      await write(header({ name: `${name}/`, mode, size: 0, time, type: "5" }));
      for (const child of (await fs.readdir(item)).sort()) await add(path.join(item, child), `${name}/${child}`);
    } else if (info.isSymbolicLink()) {
      await write(header({ name, mode, size: 0, time, type: "2", link: await fs.readlink(item) }));
    } else if (info.isFile()) {
      const file = await fs.open(item, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0));
      try {
        const { size } = await file.stat();
        await write(header({ name, mode, size, time, type: "0" }));
        let left = size;
        while (left > 0) {
          const { buffer, bytesRead } = await file.read(Buffer.allocUnsafe(Math.min(CHUNK, left)), 0, Math.min(CHUNK, left), null);
          if (!bytesRead) throw new SandboxError(`${item} got shorter while it was copied: nothing was written in the sandbox.`);
          await write(buffer.subarray(0, bytesRead));
          left -= bytesRead;
        }
        await write(padding(size));
      } finally {
        await file.close();
      }
    }
  };
  // Without an entry for the folder itself: it would give one that's there already, such as /etc, its owner and mode.
  if (name) await add(source, name);
  else for (const child of (await fs.readdir(source)).sort()) await add(path.join(source, child), child);
  await write(Buffer.alloc(BLOCK * 2));
}

/** Reads exact amounts from chunks. */
class Reader {
  readonly #chunks: AsyncIterator<Buffer>;
  #held: Buffer = Buffer.alloc(0);

  constructor(chunks: AsyncIterable<Buffer>) {
    this.#chunks = chunks[Symbol.asyncIterator]();
  }

  /** Up to max bytes, or undefined at the end. */
  async some(max: number): Promise<Buffer | undefined> {
    while (!this.#held.length) {
      const next = await this.#chunks.next();
      if (next.done) return undefined;
      this.#held = next.value;
    }
    const part = this.#held.subarray(0, max);
    this.#held = this.#held.subarray(part.length);
    return part;
  }

  async exactly(size: number): Promise<Buffer> {
    const parts: Buffer[] = [];
    for (let left = size; left > 0; ) {
      const part = await this.some(left);
      if (!part) throw damaged("it ended early");
      parts.push(part);
      left -= part.length;
    }
    return parts.length === 1 ? parts[0]! : Buffer.concat(parts);
  }

  async rest(): Promise<void> {
    while (await this.some(CHUNK)) {}
  }

  async close(): Promise<void> {
    await this.#chunks.return?.();
  }
}

function damaged(why: string): SandboxError {
  return new SandboxError(`The sandbox's archive was damaged: ${why}. Nothing was copied.`);
}

function refuse(name: string): SandboxError {
  return new SandboxError(`The sandbox's archive has a name that leads outside it: ${JSON.stringify(name)}. Nothing was copied.`);
}

function text(field: Buffer): string {
  const end = field.indexOf(0);
  return field.subarray(0, end < 0 ? field.length : end).toString();
}

function number(field: Buffer): number {
  if (field[0]! & 0x80) {
    let value = BigInt(field[0]! & 0x7f);
    for (const byte of field.subarray(1)) value = (value << 8n) | BigInt(byte);
    if (value > BigInt(Number.MAX_SAFE_INTEGER)) throw damaged("a size is impossible");
    return Number(value);
  }
  const digits = text(field).trim();
  if (!/^[0-7]*$/.test(digits)) throw damaged("a number isn't one");
  return digits ? parseInt(digits, 8) : 0;
}

/** A PAX header's records: "<length> <key>=<value>\n". */
function records(data: Buffer): Map<string, string> {
  const found = new Map<string, string>();
  for (let at = 0; at < data.length; ) {
    const space = data.indexOf(" ", at);
    const length = Number(data.subarray(at, space).toString());
    if (space < at || !Number.isInteger(length) || length <= space - at || at + length > data.length) throw damaged("a header is wrong");
    const record = data.subarray(space + 1, at + length - 1).toString();
    const equals = record.indexOf("=");
    found.set(record.slice(0, equals), record.slice(equals + 1));
    at += length;
  }
  return found;
}

/** Where name goes under folder, its folders made, never through a link. */
async function place(folder: string, name: string): Promise<string> {
  const parts = name.split("/").filter((part) => part !== "" && part !== ".");
  if (name.startsWith("/") || parts.some((part) => part === ".." || part.includes(path.sep) || part.includes("\0"))) throw refuse(name);
  let found = folder;
  for (const part of parts.slice(0, -1)) {
    found = path.join(found, part);
    const info = await fs.lstat(found).catch(missing);
    if (!info) await fs.mkdir(found);
    else if (!info.isDirectory()) throw refuse(name);
  }
  return parts.length ? path.join(found, parts.at(-1)!) : found;
}

function missing(error: NodeJS.ErrnoException): undefined {
  if (error.code !== "ENOENT") throw error;
}

/** Into folder, which is new and empty. The archive comes from the sandbox: nothing in it is trusted. */
export async function unpack(chunks: AsyncIterable<Buffer>, folder: string): Promise<void> {
  const reader = new Reader(chunks);
  const folders: [string, number][] = [];
  let longName: string | undefined;
  let longLink: string | undefined;
  let longSize: number | undefined;
  try {
    for (;;) {
      const block = await reader.exactly(BLOCK);
      if (block.every((byte) => byte === 0)) break;
      const sum = block.reduce((total, byte, index) => total + (index >= 148 && index < 156 ? 32 : byte), 0);
      if (sum !== number(block.subarray(148, 156))) throw damaged("a header's checksum is wrong");
      const type = String.fromCharCode(block[156]!);
      let size = number(block.subarray(124, 136));
      if (type === "L" || type === "K" || type === "x" || type === "g") {
        if (size > 1 << 20) throw damaged("a name is too long");
        const data = await reader.exactly(size);
        await reader.exactly(padding(size).length);
        if (type === "L") longName = text(data);
        if (type === "K") longLink = text(data);
        if (type === "x") {
          const given = records(data);
          longName = given.get("path") ?? longName;
          longLink = given.get("linkpath") ?? longLink;
          if (given.has("size")) longSize = Number(given.get("size"));
        }
        continue;
      }
      const prefix = block.subarray(257, 263).toString() === "ustar\0" ? text(block.subarray(345, 500)) : "";
      const name = longName ?? (prefix ? `${prefix}/` : "") + text(block.subarray(0, 100));
      const link = longLink ?? text(block.subarray(157, 257));
      size = longSize ?? size;
      if (!Number.isSafeInteger(size) || size < 0) throw damaged("a size is impossible");
      longName = longLink = longSize = undefined;
      const mode = number(block.subarray(100, 108)) & 0o777;
      const time = number(block.subarray(136, 148));
      const target = await place(folder, name);
      try {
        if (type === "5") {
          const info = await fs.lstat(target).catch(missing);
          if (!info?.isDirectory()) await fs.mkdir(target);
          folders.push([target, mode]);
        } else if (type === "2") {
          await fs.symlink(link, target);
        } else if (type === "1") {
          const source = await place(folder, link);
          if (!(await fs.lstat(source)).isFile()) throw refuse(link);
          await fs.copyFile(source, target, constants.COPYFILE_EXCL);
        } else if (type === "0" || type === "\0" || type === "7") {
          const file = await fs.open(target, "wx");
          try {
            for (let left = size; left > 0; ) {
              const part = await reader.some(left);
              if (!part) throw damaged("it ended early");
              await file.writeFile(part);
              left -= part.length;
            }
            await file.chmod(mode);
            await file.utimes(time, time);
          } finally {
            await file.close();
          }
          await reader.exactly(padding(size).length);
          continue;
        }
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code !== "EEXIST") throw error;
        throw new SandboxError(
          `${name} differs only in case from another name, and this drive doesn't tell them apart: nothing was copied.`,
          0,
          { cause: error },
        );
      }
      await reader.exactly(size + padding(size).length);
    }
    await reader.rest(); // Past the archive's end, so a cut answer is found out
  } finally {
    await reader.close();
  }
  for (const [target, mode] of folders.reverse()) await fs.chmod(target, mode | 0o700);
}

async function kind(item: string): Promise<"folder" | "link" | "file" | undefined> {
  const info = await fs.lstat(item).catch(missing);
  return info && (info.isDirectory() ? "folder" : info.isSymbolicLink() ? "link" : "file");
}

async function check(item: string, target: string): Promise<void> {
  const [ours, theirs] = [await kind(item), await kind(target)];
  if (ours === "folder" && theirs === "folder") {
    for (const child of await fs.readdir(item)) await check(path.join(item, child), path.join(target, child));
  } else if (theirs && (ours === "folder" || theirs === "folder")) {
    // A link there could be an earlier download's, leading anywhere on this computer.
    throw new SandboxError(`${target} is a ${theirs} on this computer, and a ${ours} in the sandbox: nothing was copied.`);
  }
}

async function move(item: string, target: string): Promise<void> {
  if ((await kind(item)) === "folder" && (await kind(target)) === "folder") {
    for (const child of await fs.readdir(item)) await move(path.join(item, child), path.join(target, child));
  } else {
    await fs.rename(item, target);
  }
}

/** Moves item to target: folders are merged, files and links replaced, nothing else removed. */
export async function merge(item: string, target: string, signal?: AbortSignal): Promise<void> {
  signal?.throwIfAborted();
  await check(item, target);
  // Finish an in-progress merge to avoid a partially replaced directory.
  signal?.throwIfAborted();
  await move(item, target);
}
