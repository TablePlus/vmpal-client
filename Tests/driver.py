"""Runs the Python library's calls for libraries.py: a JSON line in, a JSON line out. driver.ts is its twin."""
import base64
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "Python" / "src"))
sys.dont_write_bytecode = True

import vmpal  # noqa: E402
from vmpal import _archive  # noqa: E402

boxes: dict = {}
commands: dict = {}


def options(given: dict) -> dict:
    snake = {re.sub(r"(?<=[a-z])(MB|GB|[A-Z])", lambda match: "_" + match[0].lower(), name): value for name, value in given.items()}
    return snake


def result(value: vmpal.Result) -> dict:
    return {"ok": value.ok, "exitCode": value.exit_code, "stdout": value.stdout, "stderr": value.stderr, "state": value.state,
            "reason": value.reason, "truncated": value.truncated}


def run(op: str, call: dict):
    box = boxes.get(call.get("box"))
    if op == "create":
        box = vmpal.Sandbox.create(call["image"], **options(call.get("options", {})))
        boxes[box.id] = box
        return box.id
    if op == "clone":
        box = vmpal.Sandbox.create_from_vm(call["vm"], **options(call.get("options", {})))
        boxes[box.id] = box
        return box.id
    if op == "connect":
        box = vmpal.Sandbox.connect(call["name"])
        boxes[box.id] = box
        return box.id
    if op == "list":
        return vmpal.Sandbox.list()
    if op == "screenshot":
        return base64.b64encode(box.computer.screenshot()).decode()
    if op == "tree":
        return box.computer.tree()
    if op == "display":
        return box.computer.display()
    if op == "windows":
        return box.computer.windows()
    if op == "find":
        return box.computer.find(name=call.get("name"), role=call.get("role"))
    if op == "position":
        return box.computer.position()
    if op == "clickElement":
        return box.computer.click_element(call["ref"])
    if op == "clickText":
        return box.computer.click_text(call["name"])
    if op == "focus":
        return box.computer.focus(call["ref"])
    if op == "setValue":
        return box.computer.set_value(call["ref"], call["value"])
    if op == "drag":
        duration = {"duration_ms": call["durationMs"]} if "durationMs" in call else {}
        return box.computer.drag(call["fromX"], call["fromY"], call["toX"], call["toY"], **duration)
    if op == "holdKey":
        return box.computer.hold_key(call["key"], call["durationMs"])
    if op == "keyDown":
        return box.computer.key_down(call["key"])
    if op == "keyUp":
        return box.computer.key_up(call["key"])
    if op == "mouseDown":
        return box.computer.mouse_down()
    if op == "mouseUp":
        return box.computer.mouse_up()
    if op == "releaseInput":
        return box.computer.release_input()
    if op == "click":
        return box.computer.click(call["x"], call["y"])
    if op == "move":
        return box.computer.move(call["x"], call["y"])
    if op == "scroll":
        return box.computer.scroll(call["x"], call["y"], call["deltaX"], call["deltaY"])
    if op == "type":
        return box.computer.type(call["text"])
    if op == "press":
        return box.computer.press(call["key"])
    if op == "info":
        return box.info()
    if op == "exec":
        given = options(call.get("options", {}))
        if not given.pop("stream", False):
            return result(box.exec(call["command"], **given))
        pieces: list = []
        ended = box.exec(call["command"], on_stdout=lambda text: pieces.append(["stdout", text]),
                         on_stderr=lambda text: pieces.append(["stderr", text]), **given)
        return {**result(ended), "pieces": pieces}
    if op == "start":
        command = box.start(call["command"], **options(call.get("options", {})))
        commands[command.id] = command
        return command.id
    if op == "running":
        return commands[call["id"]].running
    if op == "wait":
        return result(commands[call["id"]].wait())
    if op == "cancel":
        return result(commands[call["id"]].cancel())
    if op == "read":
        return base64.b64encode(box.files.read(call["path"])).decode()
    if op == "write":
        return box.files.write(call["path"], base64.b64decode(call["data"]))
    if op == "upload":
        return box.files.upload(call["from"], *([call["to"]] if "to" in call else []))
    if op == "download":
        return box.files.download(call["from"], call["to"])
    if op == "delete":
        return box.delete()
    if op == "pack":
        with open(call["archive"], "wb") as file:
            return _archive.pack(Path(call["from"]), call["name"], lambda data: file.write(data) and None)
    if op == "unpack":
        with open(call["archive"], "rb") as file:
            return _archive.unpack(iter(lambda: file.read(700), b""), Path(call["to"]))
    if op == "fork":
        child = os.fork()
        if child == 0:
            time.sleep(60)
            os._exit(0)
        return child
    raise ValueError(op)


print(json.dumps({"ready": os.getpid()}), flush=True)
say = threading.Lock()


def answer(call: dict) -> None:
    try:
        value = {"value": run(call["op"], call)}
    except Exception as error:
        value = {"error": str(error), "kind": type(error).__name__, "status": getattr(error, "status", None)}
        if isinstance(error, vmpal.CommandFailed):
            value["result"] = result(error.result)
    with say:
        print(json.dumps({"id": call["id_"], **value}), flush=True)


for line in sys.stdin:
    call = json.loads(line)
    if call["op"] == "exit":
        break  # Without deleting anything
    threading.Thread(target=answer, args=(call,), daemon=True).start()
