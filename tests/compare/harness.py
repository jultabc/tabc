"""Run one case against two builds of tabc and report every place they differ.

A build is only ever used through its executables. Input: a prepared state directory, a
case (a list of steps) and the builds serving and calling. Output: an Observation, and from
two of them a list of differences. A case that could not be run raises Unmeasured; it is
never reported as equal.

Every ledger, key and port belongs to the run: directories are created by the caller and
ports come from server_harness, which refuses the ports the bus uses.
"""

import calendar
import contextlib
import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server_harness  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CLOCK_SHIM = os.path.join(HERE, "clock")
START_EPOCH = 1_800_000_000
STEP_SECONDS = 10
DAY_SECONDS = 86_400
COMMAND_TIMEOUT_SEC = 60
START_TIMEOUT_SEC = 15
PORTS_TRIED = 5
PORT_IN_USE = 2  # EXIT_REFUSED of consts.rs
SEARCH_WORDS = ("hello", "안녕", "subject")
SHARED = "<shared>/"  # stands for the shared directory in a step's arguments
# Kinds that PRAGMA table_list gives a table; rows of a "shadow" table are not compared.
TABLE_KINDS = ("table", "virtual", "shadow")

UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
INSTANCE = re.compile(r"[^:]+:pid\d+")
BOOT = re.compile(r"\d+-(\d+)")
PUBLIC_KEY = re.compile(r"[1-9A-HJ-NP-Za-km-z]{43,44}")
LOCAL_STAMP = "%Y-%m-%dT%H:%M:%S"
STAMP = re.compile(r"\b\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00")
BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
# Pairs of columns of one row whose first value is never later than the second.
IN_ORDER = (("created_at", "updated_at"), ("created_at", "expires_at"), ("created_at", "closed_at"))


class Unmeasured(RuntimeError):
    """The case did not run to its end, so nothing can be said about it."""


@dataclass(frozen=True)
class Build:
    """One version of tabc: how its server and its client are started."""

    name: str
    tabd: tuple
    tabc: tuple
    pythonpath: str = ""


def kill_after(took, number, steps=20):
    """Seconds after which kill `number` comes: spread evenly from none to one and a half times
    what an uncut request took on this machine."""
    return took * 1.5 * (number % steps) / (steps - 1)


def listening(world):
    """Starts a server on the ledger of a world; returns its process once it listens on the port
    that the world then has. Another port is taken when a program came to have that one."""
    for _ in range(PORTS_TRIED):
        world.port = server_harness.free_port()
        command = [*world.server.tabd, "--port", str(world.port)]
        process = subprocess.Popen(command, env=world._env(world.server, "server", {}), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        limit = threading.Timer(START_TIMEOUT_SEC, process.kill)
        limit.start()
        said = []
        for line in process.stdout:
            said.append(line)
            if "listening" in line:
                limit.cancel()
                return process
        code = process.wait()
        limit.cancel()
        process.stdout.close()
        if code != PORT_IN_USE or not any("already in use" in line for line in said):
            break
    raise Unmeasured(f"the server ended before it listened, exit {code}: {''.join(said[-3:]).strip()}")


def python_build(name, root):
    """The Python version whose source lies in root."""
    return Build(
        name,
        (sys.executable, "-m", "tabus.daemon"),
        (sys.executable, "-m", "tabus.cli"),
        root,
    )


@dataclass(frozen=True)
class Step:
    """One client command. `skew` moves the client's clock only."""

    args: tuple
    skew: int = 0


@dataclass(frozen=True)
class Request:
    """One HTTP request signed with the key of `signer`; its body is `payload` as JSON."""

    signer: str
    path: str
    payload: dict
    skew: int = 0


@dataclass(frozen=True)
class Intended:
    """A place where the new build differs on purpose: its name in the contract, the place,
    and the value the new build must give there. `server` False: the client makes it."""

    name: str
    place: str
    value: object
    server: bool = True


@dataclass(frozen=True)
class Case:
    """`files` are written next to the state directory before the steps, by name.

    `shared_files` are written to one directory that every run of the same prepared state
    shares, so a path to them is the same in both builds; a step names it as SHARED + name.

    `running` lets the clock go on during a step, for commands that wait; its times are then
    compared as "during the case". Otherwise the clock stands still within a step.
    """

    name: str
    steps: tuple
    ids: tuple = ()  # message ids the case chose; compared as written
    server_env: dict = field(default_factory=dict)
    fresh: bool = False  # start from an empty directory, not from the prepared state
    files: dict = field(default_factory=dict)
    shared_files: dict = field(default_factory=dict)
    running: bool = False
    intended: tuple = ()  # Intended differences of a new build from the released one


@dataclass
class Observation:
    """Everything compared, as {place: value}. Values are plain data."""

    places: dict


class World:
    """One state directory with a server of one build and a client of another."""

    def __init__(self, directory, server, client, server_env=None):
        self.dir = directory
        self.server, self.client = server, client
        self.server_env = server_env or {}
        self.home = os.path.join(directory, "home")
        self.db = os.path.join(self.home, "tabus.db")
        self.spool = os.path.join(directory, "spool")
        self.epoch = START_EPOCH
        self.running = False
        self.proc = None
        self.shared = os.path.join(directory, "shared")  # set by observe to the common one

    def _clock(self, who, epoch):
        path = os.path.join(self.dir, f"clock-{who}")
        tmp = path + ".new"
        with open(tmp, "w", encoding="ascii") as fh:
            fh.write(f"running {epoch} {time.time()}" if self.running else f"frozen {epoch}")
        os.replace(tmp, path)
        return path

    def _env(self, build, who, extra):
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("TABC_", "TABUS_", "DOORBELL_", "COMPARE_", "PYTHON"))
            and k not in ("TMUX", "TMUX_PANE", "ITERM_SESSION_ID", "TERM_SESSION_ID")
        }
        env.update(
            TABC_HOME=self.home,
            TABC_DB=self.db,
            TABC_BUS_URL=f"http://127.0.0.1:{self.port}",
            TABC_DOORBELL_SPOOL=self.spool,
            COMPARE_CLOCK=os.path.join(self.dir, f"clock-{who}"),
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONPATH=os.pathsep.join(p for p in (CLOCK_SHIM, build.pythonpath) if p),
            TZ="UTC",
            LC_ALL="en_US.UTF-8",
        )
        env.update(extra)
        return env

    @contextlib.contextmanager
    def serving(self):
        os.makedirs(self.home, mode=0o700, exist_ok=True)
        self.port = server_harness.free_port()
        self._clock("server", self.epoch)
        self._clock("client", self.epoch)
        self.log = os.path.join(self.dir, "tabd.log")
        with open(self.log, "wb") as log:
            try:
                self.proc = subprocess.Popen(
                    [*self.server.tabd, "--port", str(self.port)],
                    cwd=self.dir,
                    env=self._env(self.server, "server", self.server_env),
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
            except OSError as e:
                raise Unmeasured(f"server could not be started: {e}") from e
        try:
            server_harness.wait_until_ready(
                self.proc, self.port, self.log, time.time() + START_TIMEOUT_SEC
            )
            yield self
        except server_harness.ServerStartFailed as e:
            raise Unmeasured(f"server did not start: {e}") from e
        finally:
            server_harness.stop(self.proc)

    def run(self, step):
        """One step, STEP_SECONDS after the end of the one before. Returns {what: value}."""
        self.epoch += STEP_SECONDS
        self._clock("server", self.epoch)
        self._clock("client", self.epoch + step.skew)
        began = time.monotonic()
        result = self._request(step) if isinstance(step, Request) else self._command(step)
        if self.running:
            self.epoch += int(time.monotonic() - began) + 1
        if self.proc.poll() is not None:
            raise Unmeasured(f"server exited with {self.proc.returncode} during {step}")
        return result

    def _request(self, step):
        body = json.dumps(step.payload, ensure_ascii=False)
        stamp = str(self.epoch + step.skew)
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{step.path}",
            data=body.encode("utf-8"),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "X-Node": step.signer,
                "X-Node-Ts": stamp,
                "X-Node-Sig": sign(self.home, step.signer, "POST", step.path, body, stamp),
            },
        )
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            try:
                answer = direct.open(request, timeout=COMMAND_TIMEOUT_SEC)
            except urllib.error.HTTPError as e:
                answer = e
            with answer:
                return {"status": answer.status, "answer": json.loads(answer.read())}
        except (OSError, ValueError) as e:
            raise Unmeasured(f"no readable answer from {step.path}: {e}") from e

    def _command(self, step):
        try:
            r = subprocess.run(
                [*self.client.tabc, *(a.replace(SHARED, self.shared + os.sep) for a in step.args)],
                cwd=self.dir,
                env=self._env(self.client, "client", {}),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=COMMAND_TIMEOUT_SEC,
            )
        except subprocess.TimeoutExpired as e:
            raise Unmeasured(f"no answer within {COMMAND_TIMEOUT_SEC}s: {step.args}") from e
        except OSError as e:
            raise Unmeasured(f"client could not be started: {e}") from e
        return {
            "exit": r.returncode,
            "stdout": r.stdout.decode("utf-8"),
            "stderr": r.stderr.decode("utf-8"),
        }


def _base58(data):
    number, text = int.from_bytes(data, "big"), ""
    while number:
        number, digit = divmod(number, 58)
        text = BASE58[digit] + text
    return "1" * (len(data) - len(data.lstrip(b"\0"))) + text


def sign(home, node, method, path, body, stamp, key_of=None):
    """The X-Node-Sig value, made with the key of `key_of` (the node itself): Ed25519 over the
    SHA-256 of node, method, path, body and time, one hexadecimal line each. Written here, so
    that it does not follow a build's own code."""
    with open(os.path.join(home, f".node_key.{key_of or node}"), "rb") as fh:
        key = Ed25519PrivateKey.from_private_bytes(fh.read())
    parts = (node, method, path, body, stamp)
    lines = "\n".join(hashlib.sha256(p.encode("utf-8")).hexdigest() for p in parts)
    return _base58(key.sign(lines.encode("ascii")))


def use_fake_tools(work, osascript):
    """Makes an empty home directory, and one with a script in the place of `osascript`; what is
    started after this uses both. Returns (the directory of the script, the home)."""
    tools, home = os.path.join(work, "fake"), os.path.join(work, "home")
    os.makedirs(tools)
    os.makedirs(home)
    script = os.path.join(tools, "osascript")
    with open(script, "w", encoding="utf-8") as fh:
        fh.write(osascript)
    os.chmod(script, 0o755)
    os.environ.update(HOME=home, PATH=tools + os.pathsep + os.environ["PATH"])
    return tools, home


def prepare(directory, build, steps):
    """A state directory made with one build's own commands. Every step must succeed."""
    world = World(directory, build, build)
    with world.serving():
        for step in steps:
            result = world.run(step)
            if result.get("exit", 0) != 0 or result.get("status", 200) != 200:
                raise Unmeasured(f"preparation failed: {step}: {result}")
    return world


class Labels:
    """Replaces what changes from run to run. The same value always gets the same label."""

    def __init__(self, world, ids, since=None):
        """`since`: with a running clock, the epoch it started at."""
        self.keep = set(ids)
        self.since, self.until = since, world.epoch
        self.seen = {}
        self.fixed = [
            (os.path.realpath(world.dir), "<dir>"),
            (world.dir, "<dir>"),
            (f"127.0.0.1:{world.port}", "<server>"),
            (f"port {world.port}", "port <port>"),
        ]

    def _uuid(self, match):
        value = match.group(0)
        if value in self.keep:
            return value
        return self.seen.setdefault(value, f"<id{len(self.seen) + 1}>")

    def _stamp(self, match):
        epoch = datetime.datetime.fromisoformat(match.group(0)).timestamp()
        return "<during the case>" if self.since <= epoch <= self.until else match.group(0)

    def __call__(self, value):
        if isinstance(value, str):
            for old, new in self.fixed:
                value = value.replace(old, new)
            if self.since is not None:
                value = STAMP.sub(self._stamp, value)
            return UUID.sub(self._uuid, value)
        if isinstance(value, dict):
            return {k: self(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self(v) for v in value]
        return value


def _within(stamp, started, ended):
    """Whether a local 'YYYY-MM-DDTHH:MM:SS' written by SQLite (TZ=UTC) lies in the real run."""
    low = time.strftime(LOCAL_STAMP, time.gmtime(started))
    high = time.strftime(LOCAL_STAMP, time.gmtime(ended + 1))
    return low <= stamp <= high


def _label_node(row, seen):
    """A nodes row with the process and key values replaced. A value of another form is kept."""
    for column, form, label in (
        ("instance_id", INSTANCE, "instance"),
        ("node_pubkey", PUBLIC_KEY, "key"),
    ):
        value = row.get(column)
        if isinstance(value, str) and form.fullmatch(value):
            row[column] = seen.setdefault((column, value), f"<{label}{len(seen) + 1}>")
    boot = BOOT.fullmatch(row.get("boot_id") or "")
    if boot:
        row["boot_id"] = f"<pid>-{boot.group(1)}"


def _label_claim(row, seen):
    """A deliveries row with the process that opened it replaced. A value of another form is kept."""
    value = row.get("claimed_by")
    if isinstance(value, str) and INSTANCE.fullmatch(value):
        row["claimed_by"] = seen.setdefault(("claimed_by", value), f"<instance{len(seen) + 1}>")


def read_ledger(path, label, started, ended):
    """Rows, structure and search answers of a ledger whose server has stopped."""
    places = {}
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as e:
        raise Unmeasured(f"ledger could not be opened: {e}") from e
    try:
        places["journal mode"] = con.execute("PRAGMA journal_mode").fetchone()[0]
        names = [
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        ]
        if not names:
            raise Unmeasured(f"ledger has no tables: {path}")
        kinds = {r[1]: r[2] for r in con.execute("PRAGMA table_list") if r[0] == "main"}
        unknown = [n for n in names if kinds.get(n) not in TABLE_KINDS]
        if unknown:
            raise Unmeasured(f"kind of table not known: {unknown}")
        virtual = [
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND sql LIKE 'CREATE VIRTUAL%'"
            )
        ]
        places["tables"] = names
        for kind in ("trigger", "view"):
            places[f"{kind}s"] = [
                list(r)
                for r in con.execute(
                    "SELECT name, tbl_name FROM sqlite_master WHERE type=? ORDER BY name", (kind,)
                )
            ]
        for name in names:
            columns = [list(r)[1:] for r in con.execute(f'PRAGMA table_info("{name}")')]
            indexes = []
            for _, index, unique, origin, partial in con.execute(f'PRAGMA index_list("{name}")'):
                over = [r[2] for r in con.execute(f'PRAGMA index_info("{index}")')]
                indexes.append([unique, origin, partial, over])
            places[f"structure {name}"] = {
                "columns": columns,
                "indexes": sorted(indexes, key=repr),
                "foreign keys": sorted(
                    [list(r)[2:] for r in con.execute(f'PRAGMA foreign_key_list("{name}")')],
                    key=repr,
                ),
            }
            if kinds[name] == "shadow":
                continue
            cursor = con.execute(f'SELECT * FROM "{name}"')
            heads = [d[0] for d in cursor.description]
            rows = [dict(zip(heads, r)) for r in cursor]
            seen = {}
            places[f"times in order {name}"] = all(
                row[first] <= row[last]
                for row in rows
                for first, last in IN_ORDER
                if row.get(first) and row.get(last)
            )
            for row in rows:
                if name == "nodes":
                    _label_node(row, seen)
                if name == "deliveries":
                    _label_claim(row, seen)
                if name == "mailbox_opens" and "opened_at" in row:
                    before = not _within(row["opened_at"], started, ended)
                    row["opened_at"] = "<before the case>" if before else "<during the case>"
            places[f"rows {name}"] = sorted((label(r) for r in rows), key=repr)
        for v in virtual:
            for word in SEARCH_WORDS:
                hits = con.execute(
                    f'SELECT m.id FROM "{v}" f JOIN messages m ON m.rowid = f.rowid '
                    f'WHERE "{v}" MATCH ? ORDER BY m.id',
                    (f'"{word}"',),
                )
                places[f"search {v} {word}"] = [label(r[0]) for r in hits]
    except sqlite3.Error as e:
        raise Unmeasured(f"ledger could not be read: {e}") from e
    finally:
        con.close()
    return places


def _files(world):
    """Names and modes under the home directory, without SQLite's side files."""
    found = {}
    for base, dirs, files in os.walk(world.home):
        for name in dirs + files:
            path = os.path.join(base, name)
            if not name.endswith(("-wal", "-shm")):
                found[os.path.relpath(path, world.home)] = oct(os.stat(path).st_mode & 0o777)
    found["."] = oct(os.stat(world.home).st_mode & 0o777)
    return found


def _rings(world, label, started):
    lines = []
    for name in sorted(os.listdir(world.spool)) if os.path.isdir(world.spool) else []:
        if not re.fullmatch(r"\d{8}\.jsonl", name):
            raise Unmeasured(f"unexpected doorbell file: {name}")
        if (
            not started - DAY_SECONDS
            <= calendar.timegm(time.strptime(name[:8], "%Y%m%d"))
            <= time.time()
        ):
            raise Unmeasured(f"doorbell file of another day: {name}")
        with open(os.path.join(world.spool, name), encoding="utf-8") as fh:
            lines += [label(json.loads(line)) for line in fh]
    return lines


def observe(case, prepared, directory, server, client):
    """Copy the prepared state, run the case on it, and collect every compared place."""
    if case.fresh:
        os.makedirs(directory)
    else:
        shutil.copytree(prepared.dir, directory, symlinks=True)
    world = World(directory, server, client, case.server_env)
    world.shared = prepared.dir + "-shared"
    for name, text in case.shared_files.items():
        os.makedirs(world.shared, exist_ok=True)
        path = os.path.join(world.shared, name)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                if fh.read() != text:
                    raise Unmeasured(f"shared file {name} differs between cases")
        else:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
    world.running = case.running
    if not case.fresh:
        world.epoch = prepared.epoch
    since = world.epoch
    for name, text in case.files.items():
        with open(os.path.join(directory, name), "w", encoding="utf-8") as fh:
            fh.write(text)
    started = time.time()
    places = {}
    with world.serving():
        results = [world.run(step) for step in case.steps]
    label = Labels(world, case.ids, since if case.running else None)
    for n, result in enumerate(results, 1):
        for what, value in result.items():
            places[f"step {n} {what}"] = label(value)
    places.update(read_ledger(world.db, label, started, time.time()))
    places["home files"] = _files(world)
    places["rings"] = _rings(world, label, started)
    return Observation(places)


def differences(one, two):
    """[(place, first value, second value)] for every place that is not the same."""
    missing = "<no such place>"
    return [
        (place, one.places.get(place, missing), two.places.get(place, missing))
        for place in sorted(set(one.places) | set(two.places))
        if one.places.get(place, missing) != two.places.get(place, missing)
    ]


def unexplained(case, released, seen, new_server, new_client):
    """The differences of `seen` from `released` that `case.intended` does not account for.

    An intended place must hold its value when the part that makes it is the new build. The
    released value there counts as a difference too: a promised change that is missing.
    """
    expected = dict(released.places)
    for i in case.intended:
        if new_server if i.server else new_client:
            expected[i.place] = i.value
    return differences(Observation(expected), seen)


def compare(case, prepared, directory, released, new):
    """{(server name, client name): unexplained differences} for the three mixes with `new`."""
    sides = ((released, released), (new, released), (released, new), (new, new))
    views = [
        observe(case, prepared, os.path.join(directory, f"mix{n}"), *side)
        for n, side in enumerate(sides)
    ]
    return {
        (server.name, client.name): unexplained(case, views[0], view, server is new, client is new)
        for (server, client), view in zip(sides[1:], views[1:])
    }
