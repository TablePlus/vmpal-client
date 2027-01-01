#!/usr/bin/env python3
"""The same checks for the Python, TypeScript and Go clients.

libraries.py (--offline | --disposable) [python] [typescript] [go]. Offline checks need no VMPal.
Integration checks create and delete sandboxes on a test engine configured as in api.py.
NODE names a Node.js that runs TypeScript (22.18 and newer)."""
import base64
import contextlib
import hashlib
import http.server
import io
import json
import os
import queue
import signal
import socketserver
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from checks import GONE_SECONDS, IMAGE, MEMORY_MB, check, run, until

HERE = Path(__file__).resolve().parent
COMMANDS = {"python": [sys.executable, str(HERE / "driver.py")],
            "typescript": [os.environ.get("NODE", "node"), "--disable-warning=ExperimentalWarning", str(HERE / "driver.ts")],
            "go": []}


class Failed(Exception):
    def __init__(self, answer):
        super().__init__(answer["error"])
        self.kind, self.status, self.result = answer["kind"], answer["status"], answer.get("result")


class Program:
    """A program that uses the library, which the checks can kill."""

    def __init__(self, language, **environment):
        given = os.environ.copy()
        if environment:  # Its own server's, not the real engine's
            for name in tuple(given):
                if name.startswith("DAYTONA_") or name in ("VMPAL_V1_API_URL", "VMPAL_API_KEY", "VMPAL_SANDBOX_URL",
                                                          "VMPAL_SANDBOX_KEY", "VMPAL_SANDBOX_SOCKET"):
                    del given[name]
            given.update(environment)
        self.process = subprocess.Popen(COMMANDS[language], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=given)
        self.pid = json.loads(self.process.stdout.readline())["ready"]
        self.answers, self.count, self.lock, self.ended = {}, 0, threading.Lock(), False
        self.crash = {"error": f"the {language} program ended", "kind": "Crash", "status": None}
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            answer = json.loads(line)
            self.answers[answer["id"]].put(answer)
        with self.lock:
            self.ended = True
            for waiting in self.answers.values():
                waiting.put(self.crash)

    def begin(self, op, **call):
        with self.lock:
            self.count += 1
            number = self.count
            self.answers[number] = queue.Queue()
            if self.ended:
                self.answers[number].put(self.crash)
                return self.answers[number]
            self.process.stdin.write(json.dumps({"op": op, "id_": number, **call}) + "\n")
            self.process.stdin.flush()
        return self.answers[number]

    def __call__(self, op, seconds=90, **call):
        answer = self.begin(op, **call).get(timeout=seconds)
        if "error" in answer:
            raise Failed(answer)
        return answer["value"]

    def fails(self, op, **call):
        try:
            self(op, **call)
        except Failed as failed:
            if failed.kind == "Crash":
                raise
            return failed
        return None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.process.kill()
        self.process.wait()


def tree(folder):
    """What's in a folder: each path's kind, mode, and contents or link."""
    found = {}
    for path in sorted(Path(folder).rglob("*")):
        info = path.lstat()
        name = str(path.relative_to(folder))
        if stat.S_ISLNK(info.st_mode):
            found[name] = ("link", os.readlink(path))
        elif stat.S_ISDIR(info.st_mode):
            found[name] = ("folder", stat.S_IMODE(info.st_mode))
        else:
            found[name] = ("file", stat.S_IMODE(info.st_mode), hashlib.sha256(path.read_bytes()).hexdigest(), int(info.st_mtime))
    return found


def differences(one, other):
    return {name: (one.get(name), other.get(name)) for name in one.keys() | other.keys() if one.get(name) != other.get(name)}


def make_tree(folder):
    folder = Path(folder)
    deep = folder / ("d" * 80) / ("e" * 80) / ("f" * 80)
    deep.mkdir(parents=True)
    (deep / "deep.txt").write_text("deep")
    (folder / ("n" * 180)).write_text("long name")
    (folder / "exactly-a-hundred".ljust(100, "x")).write_text("100")
    (folder / "caf\u00e9 \u65e5\u672c \U0001f600.txt").write_text("name")
    (folder / "a\nb 'c' \"d\" $e").write_text("odd name")
    (folder / "empty").write_bytes(b"")
    (folder / "empty folder").mkdir()
    (folder / "big.bin").write_bytes(os.urandom(3_000_001))
    (folder / "run.sh").write_text("#!/bin/sh\necho ran\n")
    (folder / "run.sh").chmod(0o755)
    (folder / "private").write_text("private")
    (folder / "private").chmod(0o600)
    (folder / "to-file").symlink_to("run.sh")
    (folder / "to-nothing").symlink_to("not/there")
    (folder / "to-outside").symlink_to("/etc/hostname")
    (folder / "to-long").symlink_to("l" * 150)
    for number, path in enumerate(folder.rglob("*")):  # Whole seconds: formats round the rest differently
        os.utime(path, (1_600_000_000 + number, 1_600_000_000 + number), follow_symlinks=False)
    return folder


@contextlib.contextmanager
def scratch():
    with tempfile.TemporaryDirectory(prefix="vmpal sdk ") as folder:
        yield Path(os.path.realpath(folder))


# With an engine

def commands(language):
    with Program(language) as program:
        box = program("create", image=IMAGE, options={"memoryMB": MEMORY_MB})
        ended = program("exec", box=box, command="echo out; echo err >&2; exit 7")
        check((ended["ok"], ended["exitCode"], ended["stdout"], ended["stderr"], ended["state"]) == (False, 7, "out\n", "err\n", "failed"),
              f"{language}: a command's status and output", ended)
        ended = program("exec", box=box, command=["printf", "%s|", "a b", "$HOME", "c'd"])
        check(ended["ok"] and ended["stdout"] == "a b|$HOME|c'd|", f"{language}: a list isn't read by a shell", ended)
        ended = program("exec", box=box, command="pwd; echo $WHO; cat", options={"cwd": "/tmp", "env": {"WHO": "caf\u00e9"}, "stdin": "in"})
        check(ended["stdout"] == "/tmp\ncaf\u00e9\nin", f"{language}: folder, variables and input", ended)
        ended = program("exec", box=box, command="echo a; sleep 0.4; echo b >&2; sleep 0.4; echo c", options={"stream": True})
        check(ended["pieces"] == [["stdout", "a\n"], ["stderr", "b\n"], ["stdout", "c\n"]] and ended["stdout"] == "a\nc\n",
              f"{language}: output as it comes", ended)
        ended = program("exec", box=box, command="sleep 30", options={"timeout": 1})
        check(ended["state"] == "timedOut" and not ended["ok"], f"{language}: its time limit", ended)
        ended = program("exec", box=box, command="sleep 27; echo late")
        check(ended["stdout"] == "late\n", f"{language}: a command longer than one wait", ended)
        ended = program("exec", box=box, command="yes | head -c 3000000 | tr -d '\\n' | wc -c; yes 0123456789 | head -n 60000")
        check(ended["ok"] and len(ended["stdout"]) == 8 + 660_000 and not ended["truncated"], f"{language}: long output is whole",
              (len(ended["stdout"]), ended["truncated"]))
        failed = program.fails("exec", box=box, command="echo why >&2; exit 3", options={"check": True})
        check(failed and failed.kind == "CommandFailed" and "why" in str(failed) and failed.result["exitCode"] == 3, f"{language}: check", failed)

        command = program("start", box=box, command="echo started; sleep 60")
        check(program("running", id=command) is True, f"{language}: started, and running")
        ended = program("cancel", id=command)
        check(ended["state"] == "cancelled" and ended["stdout"] == "started\n", f"{language}: cancelled", ended)
        check(program("running", id=command) is False and program("wait", id=command) == ended, f"{language}: it stays ended")

        waiting = [program.begin("exec", box=box, command=f"sleep 1; echo {number}") for number in range(20)]
        start = time.monotonic()
        outputs = [each.get(timeout=60)["value"]["stdout"] for each in waiting]
        check(outputs == [f"{number}\n" for number in range(20)] and time.monotonic() - start < 15, f"{language}: 20 commands at once", outputs)

        program("delete", box=box)
        program("delete", box=box)
        check(all(each["id"] != box for each in program("list")), f"{language}: deleted, twice without an error")
        failed = program.fails("exec", box=box, command="true")
        check(failed and failed.kind == "NotFoundError" and failed.status == 404, f"{language}: a command in one that's gone", failed)
        failed = program.fails("create", image="alpine:no-such-tag-here")
        check(failed and failed.kind == "SandboxError" and len(str(failed)) > 20, f"{language}: an image that isn't there", failed)
        failed = program.fails("create", image=IMAGE, options={"cpus": 9999})
        check(failed and failed.status == 400, f"{language}: more CPUs than allowed", failed)


def files(language):
    with Program(language) as program, scratch() as folder:
        box = program("create", image=IMAGE, options={"memoryMB": MEMORY_MB})
        source = make_tree(folder / "source")
        program("upload", box=box, **{"from": str(source)})
        names = program("exec", box=box, command="find . -mindepth 1 -print0 | sort -z | tr '\\0' '\\001'", options={"cwd": "/workspace"})["stdout"]
        check(set(names.split("\1")) - {""} == {f"./{name}" for name in tree(source)}, f"{language}: every name arrives as it is",
              set(names.split("\1")) ^ {f"./{name}" for name in tree(source)})
        check(program("exec", box=box, command="./run.sh && ./to-file")["stdout"] == "ran\nran\n", f"{language}: programs still run")
        program("download", box=box, **{"from": "/workspace", "to": str(folder / "made" / "back")})
        check(tree(source) == tree(folder / "made" / "back"), f"{language}: a folder there and back is the same",
              differences(tree(source), tree(folder / "made" / "back")))

        target = folder / "target"
        (target / "empty folder").mkdir(parents=True)
        (target / "empty folder" / "mine").write_text("mine")
        (target / "run.sh").write_text("old")
        program("download", box=box, **{"from": "/workspace", "to": str(target)})
        check((target / "empty folder" / "mine").read_text() == "mine" and "ran" in (target / "run.sh").read_text(),
              f"{language}: a download joins what's there, and replaces files")
        (target / "outside").symlink_to(folder / "source")
        program("exec", box=box, command="mkdir -p /srv/tricky/outside && echo owned > /srv/tricky/outside/run.sh && echo x > /srv/tricky/first")
        before = tree(target)
        failed = program.fails("download", box=box, **{"from": "/srv/tricky", "to": str(target)})
        check(failed and "nothing was copied" in str(failed) and tree(target) == before and "ran" in (source / "run.sh").read_text(),
              f"{language}: a download never goes through a link on this computer", failed)
        program("exec", box=box, command="mkdir -p /srv/clash && cd /srv/clash && echo 1 > Same && echo 2 > same")
        failed = program.fails("download", box=box, **{"from": "/srv/clash", "to": str(folder / "clash")})
        if (folder / "SOURCE").exists():
            check(failed and "case" in str(failed) and not (folder / "clash").exists(), f"{language}: names that differ only in case", failed)
        else:
            check(failed is None and len(tree(folder / "clash")) == 2, f"{language}: names that differ only in case", failed)

        for to, place in (("one.sh", "/workspace/one.sh"), ("/opt/tools/two.sh", "/opt/tools/two.sh"), ("/opt/tools/", "/opt/tools/run.sh")):
            program("upload", box=box, to=to, **{"from": str(source / "to-file" if to == "one.sh" else source / "run.sh")})
            check(program("exec", box=box, command=[place])["stdout"] == "ran\n", f"{language}: a file as {to}")
        program("download", box=box, **{"from": "one.sh", "to": str(folder / "new" / "renamed.sh")})
        check((folder / "new" / "renamed.sh").read_bytes() == (source / "run.sh").read_bytes(), f"{language}: a file comes back under another name")
        (folder / "nothing").mkdir()
        program("upload", box=box, to="/srv/nothing", **{"from": str(folder / "nothing")})
        check(program("exec", box=box, command="ls -A /srv/nothing")["ok"], f"{language}: an empty folder")

        data = os.urandom(1_000_000)
        program("write", box=box, path="a/b/\u65e5\u672c.bin", data=base64.b64encode(data).decode())
        check(base64.b64decode(program("read", box=box, path="/workspace/a/b/\u65e5\u672c.bin")) == data, f"{language}: a file written and read")
        failed = program.fails("read", box=box, path="none")
        check(failed and failed.status == 404, f"{language}: reading nothing", failed)
        check(program.fails("upload", box=box, to="/x", **{"from": str(folder / "none")}), f"{language}: uploading nothing")
        failed = program.fails("download", box=box, **{"from": "none", "to": str(folder / "none")})
        check(failed and failed.status == 404 and not (folder / "none").exists(), f"{language}: downloading nothing", failed)
        check(not list(folder.rglob(".vmpal-copy-*")), f"{language}: nothing is left beside a download")
        program("delete", box=box)


def state(watcher, box):
    return next((each["state"] for each in watcher("list") if each["id"] == box), "gone")


def life(language):
    with Program(language) as watcher, Program(language) as killed, Program(language) as ended, Program(language) as stopped, Program(language) as kept:
        small = {"memoryMB": MEMORY_MB}
        boxes = {name: program("create", image=IMAGE, options=small) for name, program in (("killed", killed), ("ended", ended), ("stopped", stopped))}
        kept_name = f"kept-{language}-{os.getpid()}"
        kept_box = kept("create", image=IMAGE, options={**small, "keep": True, "name": kept_name, "idleSeconds": 600})
        info = watcher("list")
        check(any(each["id"] == boxes["killed"] and each["idleSeconds"] == each["lifetimeSeconds"] for each in info), f"{language}: one in use never goes idle")
        busy = killed("start", box=boxes["killed"], command="sleep 600")
        child = killed("fork") if language == "python" else None
        check(busy, f"{language}: busy as its program is killed")

        os.kill(stopped.pid, signal.SIGSTOP)  # As in a debugger
        os.kill(killed.pid, signal.SIGKILL)
        kept.process.kill()
        ended.process.stdin.write('{"op": "exit"}\n')
        ended.process.stdin.flush()
        check(ended.process.wait(timeout=5) == 0, f"{language}: a program ends though it holds a sandbox", ended.process.returncode)
        start = time.monotonic()
        for name in ("killed", "ended"):
            check(until(GONE_SECONDS - (time.monotonic() - start), lambda: state(watcher, boxes[name]) not in ("creating", "ready")) is not None,
                  f"{language}: gone within {GONE_SECONDS} s of its program ({name})", state(watcher, boxes[name]))
        if child:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child, 0)
                os.kill(child, signal.SIGKILL)
        time.sleep(max(0, GONE_SECONDS + 2 - (time.monotonic() - start)))
        check(state(watcher, boxes["stopped"]) == "ready", f"{language}: a stopped program keeps its sandbox")
        os.kill(stopped.pid, signal.SIGCONT)
        check(stopped("exec", box=boxes["stopped"], command="echo on")["stdout"] == "on\n", f"{language}: and goes on with it")
        stopped("delete", box=boxes["stopped"])
        check(state(watcher, kept_box) == "ready", f"{language}: keep outlives its program")
        found = watcher("connect", name=kept_name)
        check(found == kept_box and watcher("exec", box=found, command="echo here")["ok"], f"{language}: found again by its name")
        watcher("delete", box=found)
        check(state(watcher, kept_box) == "gone", f"{language}: and deleted")


# Without one

class Server:
    """A made-up engine: its Unix socket, and an address that answers each request with what handle gives (status, answer)."""

    def __init__(self, folder, handle, key="key"):
        self.requests, self.key, self.handle, outer = [], key, handle, self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def body(self):
                if self.headers.get("Transfer-Encoding") != "chunked":
                    return self.rfile.read(int(self.headers.get("Content-Length") or 0))
                parts = []
                while size := int(self.rfile.readline() or b"0", 16):
                    parts.append(self.rfile.read(size))
                    self.rfile.readline()
                self.rfile.readline()
                return b"".join(parts)

            def answer(self):
                outer.requests.append(f"{self.command} {self.path.split('?')[0]}")
                if self.headers.get("Authorization") != f"Bearer {outer.key}":
                    self.body()
                    return self.reply(401, {"message": "key"})
                given = outer.handle(self, f"{self.command} {self.path.split('?')[0].removeprefix('/v1')}")
                if given:
                    self.reply(*given)

            def reply(self, status, answer):
                data = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
                self.send_response(status)
                if data.startswith(b"\x89PNG"):
                    self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = answer

        class Engine(Handler):
            def do_POST(self):
                outer.requests.append("discovery")
                self.reply(*outer.asked())

        class Quiet:
            daemon_threads = True

            def handle_error(self, *_):
                pass

        # Not http.server's own, which looks up this computer's name: on a Mac that can take 35 s, and ask for the local network.
        self.web = type("Web", (Quiet, socketserver.ThreadingTCPServer), {"request_queue_size": 64})(("127.0.0.1", 0), Handler)
        self.path = str(folder / "engine.sock")
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)
        self.engine = type("Unix", (Quiet, socketserver.ThreadingMixIn, socketserver.UnixStreamServer), {"get_request": lambda self: (self.socket.accept()[0], ("", 0))})(
            self.path, Engine)
        for server in (self.web, self.engine):
            threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()

    def asked(self):
        return 200, {"url": f"http://127.0.0.1:{self.web.server_address[1]}/v1", "key": self.key, "api": 1}

    def stop(self):
        for server in (self.web, self.engine):
            server.shutdown()
            server.server_close()


READY = {"id": "box", "state": "ready", "image": "x"}


def hold_open(request):
    request.send_response(200)
    request.end_headers()
    time.sleep(30)


def dropped_connections(language):
    seen = []

    def handle(request, call):
        body = request.body()
        if call == "POST /sandboxes":
            return 201, READY
        if call == "GET /sandboxes/box/hold":
            return hold_open(request)
        if call == "POST /sandboxes/box/exec":
            seen.append(json.loads(body))
            if len(seen) == 1:
                request.close_connection = True  # Taken, and never answered
                return None
            return 201, {"jobId": "job", "state": "succeeded", "exitCode": 0, "stdout": "once\n", "stdoutOffset": 5}
        if call == "PUT /sandboxes/box/archive":
            return 409, {"message": "The disk is full."}
        if call == "GET /sandboxes/box/archive":
            request.send_response(200)
            request.send_header("Transfer-Encoding", "chunked")
            request.end_headers()
            packed = io.BytesIO()
            with tarfile.open(fileobj=packed, mode="w") as archive:
                entry = tarfile.TarInfo("file")
                entry.size = 5
                archive.addfile(entry, io.BytesIO(b"whole"))
            request.wfile.write(b"%x\r\n%b\r\n" % (len(packed.getvalue()), packed.getvalue()))
            request.close_connection = True  # Whole to look at, without the last chunk
            return None
        return 200, {}

    with scratch() as folder:
        server = Server(folder, handle)
        with Program(language, VMPAL_SANDBOX_SOCKET=server.path) as program:
            box = program("create", image="x")
            ended = program("exec", box=box, command="echo once")
            check(ended["stdout"] == "once\n" and len(seen) == 2, f"{language}: a lost answer is asked for again", (ended, len(seen)))
            check(seen[0] == seen[1] and seen[0]["idempotencyKey"], f"{language}: as the same command, so it never runs twice", seen)
            make_tree(folder / "source")
            failed = program.fails("upload", box=box, **{"from": str(folder / "source")})
            check(failed and failed.status == 409 and str(failed) == "The disk is full.", f"{language}: why an upload was refused", failed)
            failed = program.fails("download", box=box, **{"from": "x", "to": str(folder / "to")})
            check(failed and failed.kind == "SandboxError" and "dropped" in str(failed) and not (folder / "to").exists(),
                  f"{language}: a cut download leaves nothing", failed)
        server.stop()


def refused_early(language):
    """An answer that comes before the upload was sent."""
    def handle(request, call):
        if call == "PUT /sandboxes/box/file":
            request.reply(409, {"message": "It's a folder."})
            request.body()
            return None
        request.body()
        return hold_open(request) if call.endswith("/hold") else (201, READY)

    with scratch() as folder:
        server = Server(folder, handle)
        with Program(language, VMPAL_SANDBOX_SOCKET=server.path) as program:
            box = program("create", image="x")
            failed = program.fails("write", box=box, path="x", data=base64.b64encode(os.urandom(20_000_000)).decode())
            check(failed and str(failed) == "It's a folder.", f"{language}: an answer before the end of an upload", failed)
        server.stop()


def another_start(language):
    """The engine's address and key are new each time it starts."""
    def handle(request, call):
        request.body()
        return 200, [{"id": request.headers["Authorization"], "state": "ready"}]

    with scratch() as folder:
        first = Server(folder, handle, "one")
        with Program(language, VMPAL_SANDBOX_SOCKET=first.path) as program:
            check(program("list")[0]["id"] == "Bearer one", f"{language}: asks the engine for the address and key")
            first.key = "two"
            check(program("list")[0]["id"] == "Bearer two", f"{language}: and again for a new key")
            first.stop()
            failed = program.fails("list")
            check(failed and failed.kind == "VMPalNotRunning" and "Containers" in str(failed), f"{language}: says when the engine is off", failed)
            second = Server(folder, handle, "three")
            check(program("list")[0]["id"] == "Bearer three", f"{language}: and finds it when it's back")
            second.asked = lambda: (404, {"message": "page not found"})
            second.key = "four"
            failed = program.fails("list")
            check(failed and failed.status == 404 and "update VMPal" in str(failed), f"{language}: a VMPal without the API", failed)
        address = f"http://127.0.0.1:{second.web.server_address[1]}/v1"
        previous = second.requests.copy()
        for retired in ({"VMPAL_SANDBOX_URL": address, "VMPAL_SANDBOX_KEY": "four"},
                        {"VMPAL_SANDBOX_URL": address}, {"VMPAL_SANDBOX_KEY": "four"}):
            with Program(language, VMPAL_SANDBOX_SOCKET=second.path, **retired) as program:
                failed = program.fails("list")
                check(failed and "VMPAL_V1_API_URL" in str(failed) and second.requests == previous,
                      f"{language}: retired VMPal variables fail before discovery", failed)
        with Program(language, VMPAL_SANDBOX_SOCKET=second.path, DAYTONA_V2_API_URL=address,
                     DAYTONA_API_KEY="unrelated") as program:
            failed = program.fails("list")
            check(failed and failed.status == 404 and second.requests == previous + ["discovery"],
                  f"{language}: Daytona settings do not change the local target", failed)
        second.stop()


def invalid_endpoints(language):
    """Invalid configuration must fail before discovering a fallback or transmitting credentials."""
    requests = []

    def handle(request, call):
        requests.append(call)
        return 200, []

    with scratch() as folder:
        server = Server(folder, handle)
        try:
            _, found = server.asked()
            url, key = found["url"], found["key"]

            def discovered():
                requests.append("discovery")
                return 200, found

            server.asked = discovered
            for name, invalid in (("missing URL", ""), ("scheme", url.replace("http:", "ftp:")),
                                  ("missing host", "http:///v1"), ("port", "http://127.0.0.1:bad/v1"),
                                  ("credentials", url.replace("://", "://user:password@")), ("bad escape", url + "%zz"),
                                  ("query", url + "?token=private"), ("fragment", url + "#private")):
                with Program(language, VMPAL_SANDBOX_SOCKET=server.path, VMPAL_V1_API_URL=invalid, VMPAL_API_KEY=key) as program:
                    failed = program.fails("list")
                    check(failed and failed.kind == "SandboxError" and "VMPAL_V1_API_URL" in str(failed) and not requests,
                          f"{language}: rejects invalid endpoint ({name}) before connecting", failed)
            for field, value in (("url", url + "/unexpected"), ("api", 2), ("key", "")):
                server.asked = lambda: (200, {**found, field: value})
                with Program(language, VMPAL_SANDBOX_SOCKET=server.path) as program:
                    failed = program.fails("list")
                    check(failed and failed.kind == "SandboxError" and "invalid local sandbox endpoint" in str(failed) and not requests,
                          f"{language}: refuses invalid engine {field}", failed)
        finally:
            server.stop()


def client_sandbox(language, local=False):
    """Exercise both Settings' root URL and Fleet's prefixed sandbox and toolbox routes."""
    prefix = "" if local else "/v1/sandbox"
    running = {"id": "box", "status": "running", "image": {"name": IMAGE}}
    processes = "/toolbox/box/processes"
    terminal = {"id": "job", "state": "terminal", "reason": "exited", "exitCode": 0}
    data = b"\x00\xff\nbinary"
    created = []
    deletion_waits = {}

    def handle(request, call):
        query = parse_qs(urlsplit(request.path).query)
        body = request.body()
        if not local:
            call = call.replace(" /sandbox/", " /", 1)
        if call == "POST /sandboxes":
            created.append(json.loads(body))
            return 202, {"id": "box" if created[-1]["image"] == IMAGE else "bad", "status": "booting"}
        if call == "GET /sandboxes":
            return 200, {"sandboxes": [running], "next_cursor": None}
        if call in ("DELETE /sandboxes/box", "DELETE /sandboxes/bad"):
            box = call.rsplit("/", 1)[1]
            deletion_waits[box] = 0
            return 202, {"id": box, "status": "deleting"}
        if call in ("GET /sandboxes/box", "GET /sandboxes/bad") and query.get("wait") == ["deleted"]:
            box = call.rsplit("/", 1)[1]
            if box not in deletion_waits or not 0 < int(query.get("timeout_ms", ["0"])[0]) <= 60000:
                return 400, {"message": "Expected a bounded wait after deletion"}
            deletion_waits[box] += 1
            if deletion_waits[box] == 1:
                return 200, {"id": box, "status": "deleting"}
            return 200, {"id": box, "status": "deleted"}
        if call == "GET /sandboxes/box":
            return 200, running
        if call == "GET /sandboxes/bad" and query.get("wait") == ["running"] and "timeout_ms" in query:
            return 200, {"id": "bad", "status": "failed", "error": "No such image"}
        if (call == f"POST {processes}" and query.get("logs") == ["text"] and "waitMs" in query
                and json.loads(body).get("argv") == ["sh", "-c", "echo hi"]):
            return 201, {**terminal, "logs": {"frames": [{"channel": "stdout", "data": "hi\n"}],
                                            "firstAvailableCursor": "0", "nextCursor": "1", "eof": False}}
        if call == f"GET {processes}/job/logs" and query.get("cursor") == ["1"]:
            return 200, {"frames": [{"channel": "stderr", "data": "warning"}],
                         "firstAvailableCursor": "0", "nextCursor": "2", "eof": True}
        if call == f"GET {processes}/job":
            return 200, terminal
        if query.get("path") == ["/workspace/a + b"]:
            if (call == "POST /toolbox/box/files/upload" and request.headers.get_content_type() == "multipart/form-data"
                    and b'name="file"' in body and data in body):
                return 200, b""
            if call == "GET /toolbox/box/files/download" and f"POST {prefix}/toolbox/box/files/upload" in server.requests:
                return 200, data
        return 400, {"message": f"Unexpected request: {call}"}

    with scratch() as folder:
        server = Server(folder, handle)
        try:
            url = server.asked()[1]["url"].removesuffix("/v1") + prefix
            client = {"VMPAL_V1_API_URL": url + "/", "VMPAL_API_KEY": server.key}
            unrelated = {"DAYTONA_V2_API_URL": "https://wrong.invalid", "DAYTONA_API_KEY": "unused"}
            retired = {"VMPAL_SANDBOX_URL": "https://wrong.invalid", "VMPAL_SANDBOX_KEY": "unused"}
            for invalid in ({"VMPAL_V1_API_URL": url}, {"VMPAL_API_KEY": server.key}, {**client, "VMPAL_API_KEY": " "},
                            {"VMPAL_V1_API_URL": url, "DAYTONA_API_KEY": server.key},
                            {"VMPAL_API_KEY": server.key, "VMPAL_SANDBOX_URL": url},
                            {**client, "VMPAL_V1_API_URL": url + "?private"}, retired, {**unrelated, **retired}):
                with Program(language, VMPAL_SANDBOX_SOCKET=server.path, **invalid) as program:
                    failed = program.fails("list")
                    check(failed and failed.kind == "SandboxError" and "VMPAL" in str(failed)
                          and "private" not in str(failed) and not server.requests,
                          f"{language}: rejects {list(invalid)} before connecting", failed)
            for mode, pair in (("VMPal", client), ("independent Daytona", {**client, **unrelated}),
                               ("retired variables ignored", {**client, **retired})):
                label = f"{language} {prefix or 'local'} with {mode}"
                server.requests.clear()
                with Program(language, VMPAL_SANDBOX_SOCKET=server.path, **pair) as program:
                    box = program("create", image=IMAGE)
                    options = created[-1]
                    check(box == "box" and options.get("network_policy", {}).get("block_all") is True
                          and "hold" not in options and options.get("idempotency_key"), f"{label}: isolated by default", options)
                    check(program("list")[0]["id"] == box and program("info", box=box)["state"] == "ready", f"{label}: list and info")
                    for _ in range(2):
                        program("create", image=IMAGE, options={"idempotencyKey": "ci-job-862"})
                    check([r["idempotency_key"] for r in created[-2:]] == ["ci-job-862"] * 2,
                          f"{label}: caller key survives repeated creates")
                    previous = server.requests.copy()
                    for op in ("screenshot", "find", "mouseDown"):
                        check(program.fails(op, box=box) and server.requests == previous, f"{label}: no image desktop ({op})")
                    domains = ["api.example.org"]
                    for invalid in ({"idempotencyKey": "a b"}, {"idempotencyKey": "a" * 513},
                                    {"secrets": ["TEST_TOKEN"]}, {"network": "internet", "allowDomains": domains},
                                    {"secrets": ["TEST_TOKEN=example"], "allowDomains": domains}):
                        check(program.fails("create", image=IMAGE, options=invalid) and server.requests == previous,
                              f"{label}: refuse conflicting or incomplete access settings")
                    program("create", image=IMAGE, options={"allowDomains": domains, "secrets": ["TEST_TOKEN"]})
                    check(created[-1].get("network_policy") == {"block_all": True, "allow_domains": domains}
                          and created[-1].get("secrets") == ["TEST_TOKEN"], f"{label}: image gateway policy", created[-1])
                    result = program("exec", box=box, command="echo hi")
                    check(result["ok"] and result["stdout"] == "hi\n" and result["stderr"] == "warning",
                          f"{label}: reads paged process logs", result)
                    encoded = base64.b64encode(data).decode()
                    program("write", box=box, path="a + b", data=encoded)
                    check(program("read", box=box, path="a + b") == encoded, f"{label}: binary file transfers")
                    program("delete", box=box)
                    check(deletion_waits.get(box) == 2, f"{label}: waits for volume release before returning")
                    failed = program.fails("create", image="missing")
                    check(failed and "No such image" in str(failed) and deletion_waits.get("bad") == 2,
                          f"{label}: deletes a sandbox that failed to boot", failed)
                    check(f"DELETE {prefix}/sandboxes/box" in server.requests
                          and all(f" {prefix}/" in path and not path.endswith("/hold") for path in server.requests),
                          f"{label}: only client routes, no local hold", server.requests)
        finally:
            server.stop()


def desktop(program, box, label, tree, png, actions, sessions):
    """One handle owns its refs and held inputs, even across multiple HTTP requests."""
    expected = [{"action": "position"}]  # One request before reconnecting.

    def read(op, **fields):
        expected.append({"action": "tree" if op in ("display", "windows", "find") else op})
        return program(op, box=box, **fields)

    check(read("screenshot") == png, f"{label}: binary PNG after reconnect")
    check(read("tree") == tree, f"{label}: accessibility tree")
    check(read("position") == {"x": 0, "y": 37}, f"{label}: cursor position")
    check(read("display") == tree["screen"], f"{label}: screen size")
    check(read("windows") == tree["windows"], f"{label}: windows in guest order")
    found = read("find", name="SAVE", role="button")
    check([item["ref"] for item in found] == ["e1", "e5", "e6"], f"{label}: exact name and role in prompt, windows and shell", found)
    check([item["ref"] for item in read("find", role="textbox")] == ["el_field"], f"{label}: role only")
    check(read("find", name="missing") == [], f"{label}: no matching elements")
    check(len(read("find")) == 6, f"{label}: all accessible elements")
    drag = {"fromX": 0, "fromY": 2, "toX": 11, "toY": 13}
    events = [{"action": "click", "x": 0, "y": 0}, {"action": "move", "x": 31, "y": 7},
              {"action": "scroll", "x": 2, "y": 0, "deltaX": 0, "deltaY": -2},
              {"action": "type", "text": "hello!"}, {"action": "press", "key": "Ctrl+C"},
              {"action": "drag", **drag}, {"action": "drag", **drag, "durationMs": 50},
              {"action": "holdKey", "key": "a", "durationMs": 30000},
              {"action": "keyDown", "key": "Shift"}, {"action": "mouseDown"},
              {"action": "move", "x": 2, "y": 5}, {"action": "mouseUp"},
              {"action": "keyUp", "key": "Shift"}, {"action": "releaseInput"},
              {"action": "clickElement", "ref": found[0]["ref"]}, {"action": "clickText", "name": "Save as"},
              {"action": "focus", "ref": "el_field"}, {"action": "setValue", "ref": "el_field", "value": "café"},
              {"action": "setValue", "ref": "el_field", "value": ""}]
    for event in events:
        op = event["action"]
        program(op, box=box, **{k: v for k, v in event.items() if k != "action"})
        if op == "clickText":
            event = {**event, "action": "clickElement"}
        elif op == "drag" and "durationMs" not in event:
            event = {**event, "durationMs": 500}
        expected.append(event)
    check(actions == expected, f"{label}: desktop action payloads", actions)
    check(len(set(sessions[1:])) == 1 and sessions[0] != sessions[1] and
          all(uuid.UUID(s).version == 4 for s in sessions), f"{label}: a fresh, stable desktop session per handle")
    for op, fields in (("drag", {**drag, "durationMs": 49}), ("holdKey", {"key": "a", "durationMs": 30001}),
                       ("keyDown", {"key": ""}), ("focus", {"ref": " "}), ("clickText", {"name": ""})):
        check(program.fails(op, box=box, **fields) and actions == expected, f"{label}: invalid {op} rejected before HTTP")
    failed = program.fails("clickText", box=box, name="Save")
    check(failed and failed.status == 409, f"{label}: reject an ambiguous element name", failed)
    for op, fields in (("type", {"text": "once"}), ("setValue", {"ref": "el_field", "value": "once"})):
        before = len(actions)
        check(program.fails(op, box=box, **fields) and len(actions) == before + 1,
              f"{label}: never retry {op} after response loss")
    check(program.fails("press", box=box, key="Broken"), f"{label}: check input acknowledgement")


def vm_clones(language):
    """VM clones use native lifecycle, command and file routes on all three endpoints."""
    for mode, prefix in (("discovery", "/v1"), ("local key", ""), ("Fleet", "/v1/sandbox")):
        label = f"{language} {mode}"
        created, deleted, data, actions, sessions = [], [], {}, [], []
        png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aFQAAAABJRU5ErkJggg=="
        button = {"role": "Button", "x": 10, "y": 4, "width": 20, "height": 8, "name": "Save"}
        tree = {"screen": {"width": 1280, "height": 800},
                "prompt": {"elements": [{**button, "ref": "e1"}]},
                "windows": [{"id": "a", "app": "Editor", "title": "Note", "flags": ["focused"], "box": [0, 0, 800, 600],
                             "elements": [{**button, "ref": "el_field", "role": "textbox", "states": ["editable", "focused"]},
                                          {**button, "ref": "e3", "name": "Save as"},
                                          {"role": "button", "x": 8, "y": 5, "width": 8, "height": 4, "ref": "e4", "text": "Save"}]},
                            {"id": "b", "app": "Editor", "title": "Copy", "elements": [{**button, "ref": "e5"}]}],
                "shell": [{**button, "ref": "e6", "name": "save"}]}
        ready = {"id": "vm_box", "state": "ready", "class": "vm", "image": "Dev Mac", "network": "shared"}
        if mode != "discovery":
            ready["status"] = "running"

        def handle(request, call):
            query = parse_qs(urlsplit(request.path).query)
            body = request.body()
            if mode == "Fleet":
                call = call.replace(" /sandbox/", " /", 1)
            if call == "POST /sandboxes/from-vm":
                created.append(json.loads(body))
                if len(created) == 1:  # The clone was accepted but the response was lost.
                    request.close_connection = True
                    return None
                if created[-1]["vm"] == "/Volumes/Dev/Bad.vmpal":
                    return 202, {"id": "vm_bad", "state": "failed", "error": "VM startup failed"}
                return 202, {"id": "vm_box", "state": "creating", "class": "vm"}
            if call == "GET /sandboxes/vm_box" and (not query or query == {"wait": ["25"]}):
                return 200, ready
            if call == "POST /sandboxes/vm_box/computer" and not query:
                action = json.loads(body)
                sessions.append(action.pop("session", None))
                actions.append(action)
                if action == {"action": "position"}:
                    return 200, {"x": 0, "y": 37}
                if action == {"action": "screenshot"}:
                    if data.get("deny"):
                        return 403, {"message": "Access revoked"}
                    return 200, base64.b64decode(png)
                if action == {"action": "tree"}:
                    return 200, tree
                if action.get("key") == "Broken":
                    return 200, {"ok": False}
                if action == {"action": "clickElement", "name": "Save"}:
                    return 409, {"message": "Several controls match"}
                if action.get("text") == "once" or action.get("value") == "once":
                    request.close_connection = True
                    return None
                return 200, {"ok": True}
            if call == "POST /sandboxes/vm_box/exec":
                words = json.loads(body)["command"]
                if words == ["cmd.exe", "/c", "echo hi"]:
                    return 201, {"jobId": "job", "state": "running"}
            if call == "GET /sandboxes/vm_box/exec/job" and query.get("wait") == ["25"]:
                if data.get("cancel"):
                    return 200, {"jobId": "job", "state": "cancelled"}
                return 200, {"jobId": "job", "state": "succeeded", "exitCode": 0, "stdout": "hi"}
            if call == "POST /sandboxes/vm_box/exec/job/cancel":
                data["cancel"] = True
                return 200, {}
            for resource in ("file", "archive"):
                if call == "PUT /sandboxes/vm_box/" + resource:
                    data[resource] = body
                    return 200, {}
                if call == "GET /sandboxes/vm_box/" + resource:
                    return 200, data[resource]
            if call.startswith("DELETE /sandboxes/"):
                deleted.append(call.split("/")[-1])
                return 200, {}
            return 400, {"message": f"Unexpected request: {call}"}

        with scratch() as folder:
            server = Server(folder, handle)
            try:
                url = server.asked()[1]["url"].removesuffix("/v1") + prefix
                env = {"VMPAL_SANDBOX_SOCKET": server.path}
                if mode != "discovery":
                    env.update(VMPAL_V1_API_URL=url + "/", VMPAL_API_KEY=server.key)
                options = {"sourceLocation": "/Volumes/Source VMs", "location": "/Volumes/Fast"}
                if mode == "Fleet":
                    options["computer"] = "m2"
                with Program(language, **env) as program:
                    check(program.fails("clone", vm=" ") and not server.requests, f"{label}: rejects a blank VM")
                    restricted = {"allowDomains": ["api.example.org"], "secrets": ["TEST_TOKEN"]}
                    check(program.fails("clone", vm="Dev Mac", options={"secrets": ["TEST_TOKEN"]}) and not server.requests,
                          f"{label}: reject secrets without a domain")
                    expected = dict(options)
                    if mode == "discovery":
                        check(program.fails("clone", vm="Dev Mac", options=restricted) and not server.requests,
                              f"{label}: clone gateway needs a client key")
                        check(program.fails("create", image=IMAGE, options=restricted) and not server.requests,
                              f"{label}: image gateway needs a client key")
                    else:
                        options.update(restricted)
                        expected.update(network_policy={"block_all": True, "allow_domains": restricted["allowDomains"]},
                                        secrets=restricted["secrets"])
                    request_id = str(uuid.uuid4())
                    options["idempotencyKey"] = request_id
                    box = program("clone", vm="Dev Mac", options=options)
                    key = created[0].get("idempotency_key")
                    check(box == "vm_box" and created == [{"vm": "Dev Mac", **expected, "idempotency_key": key}] * 2
                          and key == request_id, f"{label}: repeat the clone with the caller UUID", created)
                    check(program("info", box=box)["network"] == "shared", f"{label}: native info")
                    argv = ["cmd.exe", "/c", "echo hi"]
                    check(program("exec", box=box, command=argv)["stdout"] == "hi", f"{label}: native command and poll")
                    job = program("start", box=box, command=argv)
                    check(program("cancel", id=job)["state"] == "cancelled", f"{label}: native cancellation")
                    program("write", box=box, path="test", data="YQ==")
                    check(program("read", box=box, path="test") == "YQ==", f"{label}: native file")
                    source = folder / "source"
                    source.write_bytes(b"hello")
                    program("upload", box=box, **{"from": str(source), "to": "/workspace/source"})
                    program("download", box=box, **{"from": "/workspace/source", "to": str(folder / "result")})
                    check((folder / "result").read_bytes() == b"hello", f"{label}: native archive")
                    program("position", box=box)
                    found = program("connect", name=box)
                    check(program("read", box=found, path="test") == "YQ==", f"{label}: reconnect VM by ID")
                    desktop(program, found, label, tree, png, actions, sessions)
                    data["deny"] = True
                    failed = program.fails("screenshot", box=found)
                    check(failed and failed.status == 403 and "Access revoked" in str(failed),
                          f"{label}: screenshot preserves API errors", failed)
                    program("delete", box=box)
                    failed = program.fails("clone", vm="/Volumes/Dev/Bad.vmpal")
                    check(failed and "VM startup failed" in str(failed) and deleted == ["vm_box", "vm_bad"],
                          f"{label}: delete successful and failed clones", (failed, deleted))
                    check(set(created[-1]) == {"vm", "idempotency_key"} and created[-1]["idempotency_key"] != key,
                          f"{label}: omit default options and use a fresh key")
                    check(server.requests.count("discovery") == int(mode == "discovery") and
                          all(call == "discovery" or call.split(" ")[1].startswith(prefix + "/sandboxes/")
                              and "/hold" not in call for call in server.requests), f"{label}: no hold or fallback", server.requests)
                if mode == "Fleet":
                    previous = server.requests.copy()
                    for invalid in ({"VMPAL_API_KEY": ""}, {"VMPAL_V1_API_URL": "ftp://invalid"}):
                        with Program(language, **{**env, **invalid}) as program:
                            check(program.fails("clone", vm="dev") and previous == server.requests,
                                  f"{label}: bad client configuration never falls back to discovery")
                    with Program(language, **{**env, "VMPAL_API_KEY": "wrong"}) as program:
                        failed = program.fails("clone", vm="dev")
                        check(failed and failed.status == 401 and server.requests == previous + ["POST /v1/sandbox/sandboxes/from-vm"],
                              f"{label}: no fallback on rejected key", failed)
            finally:
                server.stop()


def failed_making(language):
    calls = []

    def handle(request, call):
        body = request.body()
        calls.append(call)
        if call == "POST /sandboxes":
            calls.append(json.loads(body))
            return 201, {**READY, "state": "creating"}
        if call.endswith("/hold"):
            return hold_open(request)
        if call == "GET /sandboxes/box":
            time.sleep(0.2)
            return 200, {**READY, "state": "failed", "error": "No such image: x"} if "fail" in calls[1]["name"] else {**READY, "state": "creating"}
        return 200, {}

    for name, options, message in (("fail", {}, "No such image: x"), ("slow", {"timeout": 1}, "wasn't ready after 1 second")):
        with scratch() as folder:
            calls.clear()
            server = Server(folder, handle)
            with Program(language, VMPAL_SANDBOX_SOCKET=server.path) as program:
                failed = program.fails("create", image="x", options={"name": name, "memoryMB": 512, "diskGB": 4, "idleSeconds": 60, **options})
                check(failed and message in str(failed), f"{language}: why one couldn't be made ({name})", failed)
                check("DELETE /sandboxes/box" in calls, f"{language}: and it's deleted", calls)
                check(calls[1] == {"image": "x", "network": "off", "name": name, "memoryMB": 512, "diskGB": 4, "idleSeconds": 60, "hold": True},
                      f"{language}: the options as the API names them", calls[1])
            server.stop()


def hostile_archives(language):
    def entry(name, kind=tarfile.REGTYPE, link="", data=b"evil"):
        made = tarfile.TarInfo(name)
        made.type, made.linkname = kind, link
        made.size = len(data) if kind == tarfile.REGTYPE else 0
        return made, io.BytesIO(data)

    link, hard, folder_ = tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.DIRTYPE
    archives = {
        "an absolute name": [entry("/{outside}/evil")],
        "..": [entry("a/../../outside/evil")],
        ".. alone": [entry("..", folder_)],
        "a file through a link": [entry("way", link, "../outside"), entry("way/evil")],
        "a folder through a link": [entry("way", link, "../outside"), entry("way/new/evil")],
        "a file over a link": [entry("victim", link, "../outside/victim"), entry("victim")],
        "a folder over a link": [entry("way", link, "../outside"), entry("way", folder_), entry("way/evil")],
        "a hard link outside": [entry("victim", hard, "../outside/victim")],
        "a hard link to a link": [entry("way", link, "../outside/victim"), entry("got", hard, "way")],
        "a hard link through a link": [entry("way", link, "../outside"), entry("got", hard, "way/victim")],
        "a file twice": [entry("same"), entry("same")],
    }
    with scratch() as folder, Program(language, VMPAL_SANDBOX_SOCKET="/none") as program:
        outside = folder / "outside"
        outside.mkdir()
        (outside / "victim").write_text("untouched")
        for number, (name, entries) in enumerate(archives.items()):
            for form in (tarfile.GNU_FORMAT, tarfile.PAX_FORMAT, tarfile.USTAR_FORMAT):
                path, to = folder / "hostile.tar", folder / f"to-{number}-{form}"
                with tarfile.open(path, "w", format=form) as archive:
                    for made, data in entries:
                        made.name = made.name.replace("/{outside}", str(outside))
                        data.seek(0)
                        archive.addfile(made, data)
                to.mkdir()
                failed = program.fails("unpack", archive=str(path), to=str(to))
                check(failed and failed.kind == "SandboxError", f"{language}: refused: {name}", failed)
                check(tree(outside).keys() == {"victim"} and (outside / "victim").read_text() == "untouched", f"{language}: nothing outside: {name}", tree(outside))
        whole = folder / "whole.tar"
        with tarfile.open(whole, "w", format=tarfile.GNU_FORMAT) as archive:
            archive.addfile(*entry("file", data=b"x" * 2000))
        for size in (0, 100, 512, 1000, 2048):
            (folder / "cut.tar").write_bytes(whole.read_bytes()[:size])
            (folder / f"cut-{size}").mkdir()
            failed = program.fails("unpack", archive=str(folder / "cut.tar"), to=str(folder / f"cut-{size}"))
            check(failed and "damaged" in str(failed), f"{language}: an archive cut at {size} bytes", failed)
        wrong = bytearray(whole.read_bytes())
        wrong[0] ^= 1
        (folder / "cut.tar").write_bytes(wrong)
        (folder / "wrong").mkdir()
        failed = program.fails("unpack", archive=str(folder / "cut.tar"), to=str(folder / "wrong"))
        check(failed and "damaged" in str(failed), f"{language}: an archive with a wrong checksum", failed)


def same_archives(languages):
    """Archives must round-trip between all the selected clients and the system tar."""
    with scratch() as folder, contextlib.ExitStack() as stack:
        source = make_tree(folder / "source")
        expected = tree(source)
        programs = {name: stack.enter_context(Program(name, VMPAL_SANDBOX_SOCKET="/none")) for name in languages}
        for packer, program in programs.items():
            archive = folder / f"{packer}.tar"
            program("pack", name="", archive=str(archive), **{"from": str(source)})
            for unpacker, other in programs.items():
                to = folder / f"{packer}-{unpacker}"
                to.mkdir()
                other("unpack", archive=str(archive), to=str(to))
                check(tree(to) == expected, f"{packer}'s archive, unpacked by {unpacker}", differences(expected, tree(to)))
            to = folder / f"{packer}-tar"
            to.mkdir()
            subprocess.run(["tar", "-xpf", str(archive), "-C", str(to)], check=True, env={**os.environ, "LC_ALL": "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"})
            check(tree(to) == expected, f"{packer}'s archive, unpacked by tar", differences(expected, tree(to)))
        for form in (tarfile.PAX_FORMAT, tarfile.GNU_FORMAT):
            archive = folder / "other.tar"
            with tarfile.open(archive, "w", format=form) as made:
                for item in sorted(source.iterdir()):
                    made.add(item, arcname=item.name)
            for name, program in programs.items():
                to = folder / f"other-{form}-{name}"
                to.mkdir()
                failed = program.fails("unpack", archive=str(archive), to=str(to))
                check(failed is None and tree(to) == expected, f"an archive in format {form}, unpacked by {name}", failed or differences(expected, tree(to)))


if __name__ == "__main__":
    offline = "--offline" in sys.argv
    if not offline:
        from api import require_disposable_engine
        require_disposable_engine()
    languages = [name for name in sys.argv[1:] if name in COMMANDS] or list(COMMANDS)
    each = [vm_clones, dropped_connections, refused_early, another_start, invalid_endpoints, failed_making, hostile_archives] + ([] if offline else [commands, files, life])
    groups = {f"{language}: {group.__name__.replace('_', ' ')}": (lambda group=group, language=language: group(language))
              for language in languages for group in each}
    for language in languages:
        groups[f"{language}: Fleet sandbox"] = lambda language=language: client_sandbox(language)
        groups[f"{language}: local client"] = lambda language=language: client_sandbox(language, local=True)
    groups["same archives"] = lambda: same_archives(languages)
    with scratch() as build:
        if "go" in languages:
            driver = str(build / "driver")
            subprocess.run(["go", "build", "-o", driver, str(HERE / "driver.go")], cwd=HERE.parent / "Go", check=True)
            COMMANDS["go"] = [driver]
        run(groups)
