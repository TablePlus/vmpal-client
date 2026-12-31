#!/usr/bin/env python3
"""Test the sandbox API contract (docs/api.md) with api.py --disposable.

These tests create and delete sandboxes on a dedicated test engine.
Set VMPAL_SANDBOX_SOCKET or both VMPAL_SANDBOX_URL and VMPAL_SANDBOX_KEY.
"""
import http.client
import io
import json
import os
import socket
import sys
import tarfile
import threading
import time
import urllib.parse
from pathlib import Path

from checks import GONE_SECONDS, IMAGE, MEMORY_MB, check, run, until


def require_disposable_engine():
    if "--disposable" not in sys.argv[1:]:
        sys.exit("Integration tests create and delete sandboxes. Pass --disposable only for a dedicated test engine.")
    path = os.getenv("VMPAL_SANDBOX_SOCKET")
    url, key = os.getenv("VMPAL_SANDBOX_URL"), os.getenv("VMPAL_SANDBOX_KEY")
    client_vars = ("VMPAL_V1_API_URL", "VMPAL_API_KEY", "DAYTONA_V2_API_URL", "DAYTONA_API_KEY")
    if any(os.getenv(name) for name in client_vars) or (url or "").rstrip("/").endswith("/v1/sandbox"):
        sys.exit("Native integration tests need an isolated engine. Unset all client credentials first.")
    if path and not (url or key):
        if Path(path).resolve() == (Path.home() / ".vmpal" / "docker.sock").resolve():
            sys.exit("Refusing to test on the default VMPal socket.")
    elif not (url and key and not path):
        sys.exit("Set only VMPAL_SANDBOX_SOCKET or the pair VMPAL_SANDBOX_URL and VMPAL_SANDBOX_KEY.")


class Engine(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(os.environ["VMPAL_SANDBOX_SOCKET"])


def address():
    if url := os.environ.get("VMPAL_SANDBOX_URL"):
        return url, os.environ["VMPAL_SANDBOX_KEY"]
    connection = Engine("localhost")
    connection.request("POST", "/_vmpal/sandbox-api")
    given = json.loads(connection.getresponse().read())
    return given["url"], given["key"]


def connect(timeout=90):
    kind = http.client.HTTPSConnection if PARTS.scheme == "https" else http.client.HTTPConnection
    return kind(PARTS.hostname, PARTS.port, timeout=timeout)


def send(method, path, body=None, key=..., base=None, headers=None):
    if key is ...:
        key = KEY
    connection = connect()
    data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
    given = {"Authorization": f"Bearer {key}"} if key else {}
    connection.request(method, (PARTS.path if base is None else base) + path, body=data, headers={**given, **(headers or {})})
    response = connection.getresponse()
    answer = response.read()
    connection.close()
    return response, answer


def call(method, path, body=None, **options):
    response, answer = send(method, path, body, **options)
    try:
        return response.status, json.loads(answer)
    except ValueError:
        return response.status, answer


def make(**options):
    status, box = call("POST", "/sandboxes?wait=60", {"image": IMAGE, "memoryMB": MEMORY_MB, **options})
    check(status == 201 and box["state"] == "ready", f"a sandbox is made: {options}", box)
    return box["id"]


def execute(box, command, wait=30, **options):
    request = {"command": ["sh", "-c", command] if isinstance(command, str) else command, **options}
    return call("POST", f"/sandboxes/{box}/exec?wait={wait}", request)[1]


def quoted(path):
    return urllib.parse.quote(path, safe="")


def the_key():
    for name, key in (("none", None), ("a wrong one", "vmpal_wrong"), ("an empty one", ""), ("the start of it", KEY[:-1])):
        status, answer = call("GET", "/sandboxes", key=key)
        check(status == 401 and "key" in answer["message"], f"key: {name} is refused", (status, answer))
    status, _ = call("POST", "/sandboxes", {"image": IMAGE}, key=None)
    check(status == 401, "key: nothing is made without it", status)
    status, _ = call("GET", "/sandboxes", key=None, headers={"Authorization": f"Basic {KEY}"})
    check(status == 401, "key: only as Bearer", status)
    status, _ = call("GET", f"/sandboxes?key={KEY}", key=None)
    check(status == 401, "key: never in the address", status)


def only_sandboxes():
    status, answer = call("GET", "")
    check(status == 200 and answer["api"] == 1 and answer["name"] == "VMPal", "the address says what it is", answer)
    response, _ = send("GET", "/sandboxes")
    check("Docker" not in str(response.headers), "answers don't call themselves Docker's", str(response.headers))
    for method, base, path in (("GET", "", "/containers/json"), ("GET", "/v1.52", "/containers/json"), ("GET", "/v1", "/containers/json"),
                               ("GET", "/v1", "/images/json"), ("POST", "/v1", "/containers/create"), ("GET", "", "/_ping"),
                               ("GET", "", "/_vmpal/sandboxes"), ("GET", "/v1", "/_vmpal/sandboxes"), ("POST", "", "/_vmpal/sandbox-api"),
                               ("GET", "/v2", "/sandboxes"), ("GET", "", "/sandboxes")):
        if IS_LOCAL:
            status, answer = call(method, path, base=base)
            check(status == 404, f"nothing else is there: {method} {base}{path}", (status, answer))


def strangers():
    """Connections that never show the key end, and don't keep others out."""
    if not IS_LOCAL:
        return
    waiting = [socket.create_connection((PARTS.hostname, PARTS.port)) for _ in range(31)]
    start = time.monotonic()
    status, _ = call("GET", "/sandboxes")
    check(status == 200, "strangers: others are answered beside them", status)
    slow = waiting[0]
    slow.sendall(b"GET /v1/sandboxes HTTP/1.1\r\n")
    slow.settimeout(20)
    check(slow.recv(1) == b"" and time.monotonic() - start < 15, "strangers: a connection without a key ends", time.monotonic() - start)
    for each in waiting:
        each.close()
    endless = socket.create_connection((PARTS.hostname, PARTS.port))
    endless.settimeout(20)
    try:
        for _ in range(200):
            endless.sendall(b"X-Long: " + b"a" * 1000 + b"\r\n")
        ended = endless.recv(1) == b""
    except (BrokenPipeError, ConnectionResetError):
        ended = True
    check(ended, "strangers: headers have a limit")


def many_at_once():
    answers = []
    threads = [threading.Thread(target=lambda: answers.append(call("GET", "/sandboxes")[0])) for _ in range(150)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check(answers == [200] * 150, "150 calls at once are all answered", sorted(set(answers)))


def making():
    for body, name in (({}, "no image"), ({"image": IMAGE, "colour": "red"}, "an unknown option"), ({"image": IMAGE, "network": "lan"}, "an unknown network"),
                       ({"image": IMAGE, "hold": "yes"}, "hold isn't true or false"), ({"image": IMAGE, "cpus": 0}, "no CPUs")):
        status, answer = call("POST", "/sandboxes", body)
        check(status == 400 and answer["message"], f"making: refused with {name}", (status, answer))
    status, box = call("POST", "/sandboxes", {"image": IMAGE, "memoryMB": MEMORY_MB, "name": "api-check"})
    check(status == 201 and box["state"] in ("creating", "ready"), "making: answered at once without wait", box)
    check("journal" not in box, "making: no path on this computer in the answer", box)
    status, ready = call("GET", "/sandboxes/api-check?wait=60")
    check(ready["state"] == "ready" and ready["id"] == box["id"], "making: found by name, ready after a wait", ready)
    check(any(each["id"] == box["id"] for each in call("GET", "/sandboxes")[1]), "making: listed")
    check(call("GET", f"/sandboxes/{box['id']}/hold")[0] == 409, "making: one without hold can't be held")
    status, _ = call("DELETE", f"/sandboxes/{box['id']}")
    check(status == 200, "making: deleted", status)
    check(call("GET", f"/sandboxes/{box['id']}")[0] == 404, "making: gone")
    check(call("DELETE", f"/sandboxes/{box['id']}")[0] == 404, "making: deleting it again finds nothing")


def running():
    box = make()
    ended = execute(box, "echo served | nc -l -p 8080 & sleep 0.2; nc 127.0.0.1 8080 </dev/null")
    check(ended["stdout"] == "served\n", "running: localhost works at once, without a network too", ended)
    ended = execute(box, "echo out; echo err >&2; exit 7")
    check((ended["state"], ended["exitCode"], ended["stdout"], ended["stderr"]) == ("failed", 7, "out\n", "err\n"), "running: status and output", ended)
    ended = execute(box, ["cat"], stdin="caf\u00e9")
    check(ended["state"] == "succeeded" and ended["stdout"] == "caf\u00e9", "running: input", ended)
    ended = execute(box, "pwd; echo $GREETING; id -un", cwd="/tmp", env={"GREETING": "hi there"}, user="nobody")
    check(ended["stdout"] == "/tmp\nhi there\nnobody\n", "running: folder, variables and user", ended)
    ended = execute(box, "sleep 30", timeoutSeconds=1)
    check(ended["state"] == "timedOut", "running: its time limit", ended)
    ended = execute(box, ["no-such-program"])
    check(ended["state"] in ("failed", "denied") and ended["exitCode"] not in (0,), "running: a program that isn't there", ended)
    status, refused = call("POST", f"/sandboxes/{box}/exec", {"command": []})
    check(status == 400, "running: no command is refused", (status, refused))

    started = execute(box, "sleep 30", wait=0)
    check(started["state"] in ("starting", "running"), "running: answered at once without wait", started)
    ended = call("POST", f"/sandboxes/{box}/exec/{started['jobId']}/cancel?wait=20")[1]
    check(ended["state"] == "cancelled", "running: cancelled", ended)

    first = execute(box, "echo x >> /tmp/runs; echo done", idempotencyKey="once")
    second = execute(box, "echo x >> /tmp/runs; echo done", idempotencyKey="once")
    check(first["jobId"] == second["jobId"] and second["stdout"] == "done\n", "running: the same key is the same command", (first, second))
    check(execute(box, "wc -l < /tmp/runs")["stdout"].strip() == "1", "running: it ran once")

    started = execute(box, "for i in 1 2 3; do echo $i; sleep 0.3; done", wait=0)
    text, offset, state, calls = "", 0, "running", 0
    while state in ("starting", "running") and calls < 50:
        answer = call("GET", f"/sandboxes/{box}/exec/{started['jobId']}?wait=20&stdout={offset}")[1]
        text, offset, state, calls = text + answer["stdout"], answer["stdoutOffset"], answer["state"], calls + 1
    check(text == "1\n2\n3\n" and calls >= 3, "running: output as it comes, from an offset", (text, calls))
    check(call("GET", f"/sandboxes/{box}/exec/none")[0] == 404, "running: an unknown command")
    call("DELETE", f"/sandboxes/{box}")


def single_files():
    box = make()
    at = f"/sandboxes/{box}/file?path="
    data = os.urandom(3 << 20)
    for path, content in (("a.bin", data), ("/srv/deep/er/empty", b""), ("caf\u00e9 \u65e5\u672c 'quoted' \"$HOME\" `id`.txt", b"name"), ("x" * 200, b"long"),
                          ("-n", b"dash"), ("tail", b"\n#EXIT 7\n"), ("newlines", b"\n\n\n")):
        status, answer = call("PUT", at + quoted(path), content)
        check(status == 200 and answer["bytes"] == len(content), f"file: written: {path[:40]}", answer)
        status, answer = send("GET", at + quoted(path))
        check(status.status == 200 and answer == content and int(status.headers["Content-Length"]) == len(content), f"file: read back: {path[:40]}",
              answer[:200])
    check(execute(box, "stat -c %U:%a /workspace/a.bin")["stdout"] == "root:644\n", "file: its owner and mode")
    status, answer = call("GET", at + "missing")
    check(status == 404 and "/workspace/missing" in answer["message"], "file: one that isn't there", (status, answer))
    check(call("GET", at + quoted("/etc"))[0] == 409, "file: a folder isn't read as one")
    check(call("PUT", at + quoted("/etc"), b"x")[0] == 409, "file: nor written over")
    check(call("PUT", at + quoted("a.bin/child"), b"x")[0] >= 400, "file: no folder inside a file")
    check(call("PUT", at + quoted("../etc/x"), b"x")[0] == 400, "file: no ..")
    check(call("GET", f"/sandboxes/{box}/file")[0] == 400, "file: a path is needed")
    execute(box, "ln -s /etc/hostname /workspace/link; echo before > /workspace/kept; chmod 700 /workspace/kept")
    check(call("PUT", at + "kept", b"after")[0] == 200 and execute(box, "stat -c %a kept; cat kept")["stdout"] == "700\nafter", "file: writing keeps the mode")
    check(call("GET", at + "link")[0] == 200, "file: read through a link in the sandbox")

    cut = connect()
    cut.putrequest("PUT", PARTS.path + at + "kept")
    cut.putheader("Authorization", f"Bearer {KEY}")
    cut.putheader("Content-Length", "1000")
    cut.endheaders()
    cut.send(b"half")
    cut.close()
    time.sleep(1)
    check(send("GET", at + "kept")[1] == b"after", "file: a cut upload changes nothing")
    call("DELETE", f"/sandboxes/{box}")


def broken_archives():
    def entry(kind, size, body=b""):
        header = bytearray(tarfile.TarInfo("broken").tobuf(tarfile.USTAR_FORMAT))
        header[156] = ord(kind)
        header[124:136] = size
        header[148:156] = b" " * 8
        header[148:156] = b"%06o\0 " % sum(header)
        return bytes(header) + body.ljust((len(body) + 511) // 512 * 512, b"\0")

    def records(body):
        return entry("x", b"%011o\0" % len(body), body) + entry("0", b"%011o\0" % 0)

    most = str(2**63 - 1).encode()
    return {"a record shorter than itself": records(b"2 a"), "a record past the end": records(b"8 a=bcd\n" + most + b" a=b\n"),
            "a file of 8 exabytes": entry("0", b"\x80\0\0\0" + (2**63 - 257).to_bytes(8, "big")),
            "a larger one": entry("0", b"\x80\0\0\0" + b"\xff" * 8), "records of 1 GB": entry("x", b"%011o\0" % 2**30, b"8 a=bcd\n")}


def archives():
    box = make()
    packed = io.BytesIO()
    long = "/".join(["n" * 90] * 3)
    with tarfile.open(fileobj=packed, mode="w", format=tarfile.GNU_FORMAT) as archive:
        for name, content, mode in (("run.sh", b"#!/bin/sh\necho ran\n", 0o755), (f"{long}/caf\u00e9", b"deep", 0o600)):
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode, entry.uid, entry.uname = len(content), mode, 501, "someone"
            archive.addfile(entry, io.BytesIO(content))
        entry = tarfile.TarInfo("link")
        entry.type, entry.linkname = tarfile.SYMTYPE, "run.sh"
        archive.addfile(entry)
    before = execute(box, "stat -c '%n %U:%G %a' /etc /etc/shadow /usr/bin/passwd /bin/busybox 2>/dev/null")["stdout"]
    for folder in ("/workspace", "/etc", "/new/folder", "/"):
        status, answer = call("PUT", f"/sandboxes/{box}/archive?path={quoted(folder)}", packed.getvalue())
        check(status == 200, f"archive: unpacked in {folder}", answer)
        ended = execute(box, f"./run.sh; readlink link; cat {long}/caf\u00e9; stat -c ' %U:%a' run.sh {long}/caf\u00e9", cwd=folder)
        check(ended["stdout"] == "ran\nrun.sh\ndeep root:755\n root:600\n", f"archive: as it was, the sandbox user's: {folder}", ended)
    after = execute(box, "stat -c '%n %U:%G %a' /etc /etc/shadow /usr/bin/passwd /bin/busybox 2>/dev/null")["stdout"]
    check(before == after and "shadow" in before, "archive: what was in the folder keeps its owner and mode", (before, after))
    response, back = send("GET", f"/sandboxes/{box}/archive?path=" + quoted("/new/folder"))
    with tarfile.open(fileobj=io.BytesIO(back)) as archive:
        names = {name.removeprefix("folder/") for name in archive.getnames()}
        check({"run.sh", "link", f"{long}/caf\u00e9"} <= names, "archive: a folder comes back whole", sorted(names)[:6])
    check(send("GET", f"/sandboxes/{box}/archive?path=none")[0].status == 404, "archive: nothing there")
    status, answer = call("PUT", f"/sandboxes/{box}/archive?path=bad", b"not an archive" * 100)
    check(status == 400, "archive: something else is refused", (status, answer))
    for name, broken in broken_archives().items():
        status, answer = call("PUT", f"/sandboxes/{box}/archive?path=bad", broken)
        check(status in (200, 400, 500) and call("GET", "")[0] == 200, f"archive: {name}: the engine goes on", (status, answer))
    box_user = make()
    check(execute(box_user, "adduser -D someone && mkdir -p /srv/theirs && chown someone /srv/theirs && echo x > /srv/theirs/file && chown someone /srv/theirs/file")
          ["state"] == "succeeded", "archive: another user's folder")
    call("PUT", f"/sandboxes/{box_user}/archive?path={quoted('/srv/theirs')}", packed.getvalue())
    check(execute(box_user, "stat -c %U /srv/theirs /srv/theirs/file")["stdout"] == "someone\nsomeone\n", "archive: another user's files stay theirs")
    for each in (box, box_user):
        call("DELETE", f"/sandboxes/{each}")


def alive(box):
    return call("GET", "/sandboxes")[1].__str__().find(f"'{box}'") >= 0 and call("GET", f"/sandboxes/{box}")[1].get("state") in ("creating", "ready")


def hold(box):
    connection = connect()
    connection.request("GET", f"{PARTS.path}/sandboxes/{box}/hold", headers={"Authorization": f"Bearer {KEY}"})
    connection.sock.settimeout(40)
    return connection, connection.getresponse()


def held():
    box = make(hold=True)
    connection, response = hold(box)
    check(response.status == 200, "hold: taken", response.status)
    time.sleep(GONE_SECONDS)
    check(alive(box), "hold: it stays while it's held")
    connection.sock.shutdown(socket.SHUT_RDWR) if connection.sock else response.close()
    response.close()
    connection.close()
    time.sleep(2)
    connection, response = hold(box)
    check(response.status == 200, "hold: taken again after a drop", response.status)
    time.sleep(6)
    check(alive(box), "hold: a short drop changes nothing")
    second, again = hold(box)
    response.close()
    connection.close()
    time.sleep(7)
    check(alive(box), "hold: another holder is enough")
    again.close()
    second.close()
    gone = until(GONE_SECONDS, lambda: not alive(box))
    check(gone is not None, "hold: gone once nobody holds it", gone)
    status, answer = call("GET", f"/sandboxes/{box}")
    check(status == 404 or answer["state"] == "deleted", "hold: and it says so", answer)
    check(call("GET", f"/sandboxes/{box}/hold")[0] in (404, 410), "hold: one that's gone can't be held")


def talkative():
    box = make(hold=True)
    connection = connect()
    connection.request("GET", f"{PARTS.path}/sandboxes/{box}/hold", body=b"{}", headers={"Authorization": f"Bearer {KEY}"})
    response = connection.getresponse()
    connection.sock.sendall(b"more")
    time.sleep(1)
    response.close()
    connection.close()
    gone = until(GONE_SECONDS, lambda: not alive(box))
    check(gone is not None, "hold: the end of one that sent more than its request is seen as well", gone)


def never_held():
    box = make(hold=True)
    gone = until(GONE_SECONDS, lambda: not alive(box))
    check(gone is not None and gone > 2, "hold: one nobody takes goes by itself", gone)
    status, answer = call("POST", f"/sandboxes/{box}/exec", {"command": ["true"]})
    check(status in (404, 409, 410), "hold: no commands in one that's gone", (status, answer))


def ended_while_held():
    box = make(hold=True)
    connection, response = hold(box)
    call("DELETE", f"/sandboxes/{box}")
    check(b"ended" in response.read(), "hold: it says when the sandbox ends")
    connection.close()


if __name__ == "__main__":
    require_disposable_engine()
    URL, KEY = address()
    PARTS = urllib.parse.urlsplit(URL)
    IS_LOCAL = PARTS.hostname == "127.0.0.1"
    make_ready = call("POST", "/sandboxes?wait=120", {"image": IMAGE, "memoryMB": MEMORY_MB, "hold": True})[1]
    if make_ready.get("state") != "ready":
        sys.exit(f"No sandbox can be made there: {make_ready}")
    call("DELETE", f"/sandboxes/{make_ready['id']}")
    many_at_once()
    run({"the key": the_key, "only sandboxes": only_sandboxes, "making": making, "running": running, "single files": single_files, "archives": archives,
         "held": held, "talkative": talkative, "never held": never_held, "ended while held": ended_while_held, "strangers": strangers}, at_once=10)
