"""Check the GUIDE agent setup prompts against the CLI, tabd and each other.

Reads GUIDE.md and README.md, takes the two ```text blocks under "Setting it up by asking an
agent", and checks: the steps both prompts share are word for word the same,
every tabc command in them parses with the real parser, and the tabd message they
quote is the one tabd prints. Exits 1 on any failure.
"""

import contextlib
import io
import os
import re
import shlex
import sys
import tempfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tabus import cli, paths  # noqa: E402

failures = []


def check(name, condition):
    """Print PASS or FAIL for one named condition and remember failures."""
    print(("  PASS  " if condition else "  FAIL  ") + name)
    if not condition:
        failures.append(name)


def section(text, title):
    """Return the README text from a ### heading to the next heading."""
    start = text.index("### " + title)
    rest = text[start + len(title) + 4 :]
    nxt = re.search(r"^#{2,3} ", rest, re.M)
    return rest[: nxt.start()] if nxt else rest


def steps(prompt):
    """Map step number to its text (continuation lines joined) for one prompt."""
    found = {}
    current = None
    for line in prompt.splitlines():
        m = re.match(r"(\d)\. (.*)", line)
        if m:
            current = m.group(1)
            found[current] = m.group(2)
        elif current and line.startswith("   "):
            found[current] += " " + line.strip()
        else:
            current = None
    return found


def parses(command):
    """Parse one `tabc ...` command with the real parser; None when refused."""
    argv = shlex.split(command.replace("<node>", "alice").replace("<kind>", "claude"))
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            return cli.build_parser().parse_args(argv[1:])
    except SystemExit:
        return None


with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
    readme = f.read()
with open(os.path.join(ROOT, "GUIDE.md"), encoding="utf-8") as f:
    guide = f.read()
block = section(guide, "Setting it up by asking an agent")
prompts = re.findall(r"```text\n(.*?)```", block, re.S)
check("the section holds two prompts", len(prompts) == 2)
local, remote = (steps(p) for p in prompts[:2])

for n in ("1", "3", "5"):
    check(f"step {n} is the same in both prompts", local.get(n) == remote.get(n))
check(
    "both prompts end with the same rules",
    prompts[0].split("5. ")[1].split("\n", 1)[1] == prompts[1].split("5. ")[1].split("\n", 1)[1],
)

check(
    "the local prompt continues past a busy port only when tabd holds it",
    "lsof" in local.get("2", "") and "only if the listener is tabd" in local.get("2", ""),
)
check(
    "local: step 2 pins TABC_BUS_URL for every tabc command",
    "TABC_BUS_URL=" in local.get("2", "") and "for every tabc command" in local.get("2", ""),
)
REMOTE_CONFIG = '`{"bus_url": "<bus-url>"}`'
check(
    "remote: step 2 writes bus_url to config.json, which the plugin's tabc also reads",
    REMOTE_CONFIG in remote.get("2", "")
    and "`~/.tabc/config.json`" in remote.get("2", "")
    and "Claude Code plugin" in remote.get("2", ""),
)
check(
    "remote: step 2 says TABC_BUS_URL wins over the file",
    "`TABC_BUS_URL`" in remote.get("2", "") and "wins over that file" in remote.get("2", ""),
)
with tempfile.TemporaryDirectory() as home:
    with open(os.path.join(home, "config.json"), "w", encoding="utf-8") as f:
        f.write(REMOTE_CONFIG.strip("`").replace("<bus-url>", "http://192.0.2.1:8765"))
    env = {k: v for k, v in os.environ.items() if k != "TABC_BUS_URL"}
    env["TABC_HOME"] = home
    with mock.patch.dict(os.environ, env, clear=True):
        from_file = paths.bus_url()
    env["TABC_BUS_URL"] = "http://127.0.0.1:9"
    with mock.patch.dict(os.environ, env, clear=True):
        from_env = paths.bus_url()
check("remote: the step 2 config.json is read as the bus URL", from_file == "http://192.0.2.1:8765")
check("remote: TABC_BUS_URL wins over config.json", from_env == "http://127.0.0.1:9")
LOCAL_FALLBACK = "else `http://127.0.0.1:<port>` with `port` from that file (8765 when unset)"
check(
    "local: without the variable the plugin's tabc falls back to config.json, then its port",
    "may not inherit `TABC_BUS_URL`" in local.get("2", "")
    and LOCAL_FALLBACK in local.get("2", "")
    and "If that address is not the one tabd listens on, set `bus_url`" in local.get("2", ""),
)
for config, want in (("{}", "http://127.0.0.1:8765"), ('{"port": 9876}', "http://127.0.0.1:9876"),
                     ('{"port": 9876, "bus_url": "http://127.0.0.1:9877"}', "http://127.0.0.1:9877")):
    with tempfile.TemporaryDirectory() as home:
        with open(os.path.join(home, "config.json"), "w", encoding="utf-8") as f:
            f.write(config)
        env = {k: v for k, v in os.environ.items() if k not in ("TABC_BUS_URL", "TABC_PORT")}
        env["TABC_HOME"] = home
        with mock.patch.dict(os.environ, env, clear=True):
            got = paths.bus_url()
    check(f"local: config {config} without the variable resolves to {want}", got == want)
check(
    "local: the pinned bus URL is this machine's loopback",
    "TABC_BUS_URL=http://127.0.0.1:" in local.get("2", ""),
)
check(
    "a 'token' refusal is not read as a key change",
    "do not retry" in local.get("3", "") and "only if the node's key really changed" in local.get("3", ""),
)
for label, step4 in (("local", local.get("4", "")), ("remote", remote.get("4", ""))):
    check(
        f"{label}: waking is followed by reading, handling, and waiting again",
        "tabc wait --node=<node> --wake-on-existing" in step4
        and "tabc read --node=<node>" in step4
        and "start `tabc wait` again" in step4,
    )
for label, step4 in (("local", local.get("4", "")), ("remote", remote.get("4", ""))):
    check(f"{label}: the Claude Code plugin is offered", "/plugin install tabc-push@tabc" in step4)
check(
    "remote: the plugin's 10-second ask is stated",
    "asks the bus every 10 seconds" in remote.get("4", ""),
)

commands = sorted(
    set(re.findall(r"`((?:TABC_NODE=\S+ )?tabc [^`]+)`", "".join(prompts)))
    - {"tabc --version"}
)
check("the prompts name tabc commands", len(commands) >= 3)
for command in commands:
    check(f"{command!r} parses", parses(command.replace("TABC_NODE=<node> ", "")) is not None)
for command in commands:
    if "--node=" in command:
        ns = parses(command)
        check(f"{command!r} keeps the node", ns is not None and ns.node == "alice")

with open(os.path.join(ROOT, "tabus", "daemon.py"), encoding="utf-8") as f:
    daemon_src = f.read()
quoted = re.search(r'prints "([^"]+)"', prompts[0])
check(
    "the tabd message the prompt quotes is printed by tabd",
    quoted is not None and quoted.group(1) in daemon_src,
)
with open(os.path.join(ROOT, "tabus", "admin.py"), encoding="utf-8") as f:
    admin_src = f.read()
check(
    "rotate-key is a tabm command",
    "tabm rotate-key" in prompts[1] and '"rotate-key"' in admin_src,
)

install = section(readme.replace("## Install", "### Install", 1), "Install")
for piece in ("brew install pipx", "pipx ensurepath", "pipx install tabc"):
    check(f"Install also says {piece!r}", piece in install)

print("ALL PASS — 0 failing" if not failures else f"FAIL — {len(failures)} failing")
sys.exit(1 if failures else 0)
