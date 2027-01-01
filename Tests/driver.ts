// Runs the TypeScript library's calls for libraries.py: a JSON line in, a JSON line out. driver.py is its twin.
import { createReadStream, createWriteStream } from "node:fs";
import { once } from "node:events";
import { createInterface } from "node:readline";
import { Command, CommandFailed, Sandbox } from "../TypeScript/src/index.ts";
import { pack, unpack } from "../TypeScript/src/tar.ts";

const boxes = new Map<string, Sandbox>();
const commands = new Map<string, Command>();

async function run(op: string, call: any): Promise<unknown> {
  const box = boxes.get(call.box)!;
  switch (op) {
    case "create": {
      const made = await Sandbox.create(call.image, call.options);
      boxes.set(made.id, made);
      return made.id;
    }
    case "clone": {
      const made = await Sandbox.createFromVM(call.vm, call.options);
      boxes.set(made.id, made);
      return made.id;
    }
    case "connect": {
      const found = await Sandbox.connect(call.name);
      boxes.set(found.id, found);
      return found.id;
    }
    case "list":
      return Sandbox.list();
    case "screenshot":
      return (await box.computer.screenshot()).toString("base64");
    case "tree":
      return box.computer.tree();
    case "display":
      return box.computer.display();
    case "windows":
      return box.computer.windows();
    case "find":
      return box.computer.find({ name: call.name, role: call.role });
    case "position":
      return box.computer.position();
    case "clickElement":
      return box.computer.clickElement(call.ref);
    case "clickText":
      return box.computer.clickText(call.name);
    case "focus":
      return box.computer.focus(call.ref);
    case "setValue":
      return box.computer.setValue(call.ref, call.value);
    case "drag":
      return box.computer.drag(call.fromX, call.fromY, call.toX, call.toY, call.durationMs);
    case "holdKey":
      return box.computer.holdKey(call.key, call.durationMs);
    case "keyDown":
      return box.computer.keyDown(call.key);
    case "keyUp":
      return box.computer.keyUp(call.key);
    case "mouseDown":
      return box.computer.mouseDown();
    case "mouseUp":
      return box.computer.mouseUp();
    case "releaseInput":
      return box.computer.releaseInput();
    case "click":
      return box.computer.click(call.x, call.y);
    case "move":
      return box.computer.move(call.x, call.y);
    case "scroll":
      return box.computer.scroll(call.x, call.y, call.deltaX, call.deltaY);
    case "type":
      return box.computer.type(call.text);
    case "press":
      return box.computer.press(call.key);
    case "info":
      return box.info();
    case "exec": {
      const { stream, ...options } = call.options ?? {};
      if (!stream) return box.exec(call.command, options);
      const pieces: [string, string][] = [];
      const ended = await box.exec(call.command, {
        ...options,
        onStdout: (text) => pieces.push(["stdout", text]),
        onStderr: (text) => pieces.push(["stderr", text]),
      });
      return { ...ended, pieces };
    }
    case "start": {
      const command = await box.start(call.command, call.options);
      commands.set(command.id, command);
      return command.id;
    }
    case "running":
      return commands.get(call.id)!.running();
    case "wait":
      return commands.get(call.id)!.wait();
    case "cancel":
      return commands.get(call.id)!.cancel();
    case "read":
      return (await box.files.read(call.path)).toString("base64");
    case "write":
      return box.files.write(call.path, Buffer.from(call.data, "base64"));
    case "upload":
      return box.files.upload(call.from, call.to);
    case "download":
      return box.files.download(call.from, call.to);
    case "delete":
      return box.delete();
    case "pack": {
      const file = createWriteStream(call.archive);
      await pack(call.from, call.name, async (data) => void file.write(data));
      file.end();
      await once(file, "close");
      return null;
    }
    case "unpack":
      return unpack(createReadStream(call.archive, { highWaterMark: 700 }) as AsyncIterable<Buffer>, call.to);
    default:
      throw new Error(op);
  }
}

console.log(JSON.stringify({ ready: process.pid }));
for await (const line of createInterface({ input: process.stdin })) {
  const call = JSON.parse(line);
  if (call.op === "exit") break; // Without deleting anything
  run(call.op, call).then(
    (value) => console.log(JSON.stringify({ id: call.id_, value: value ?? null })),
    (error) => {
      const result = error instanceof CommandFailed ? { result: error.result } : {};
      console.log(JSON.stringify({ id: call.id_, error: error.message, kind: error.name, status: error.status ?? null, ...result }));
    },
  );
}
process.stdin.destroy();
