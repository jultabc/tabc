"""Check that the plugin names in the docs match the plugin the repository ships.

Reads the marketplace name from .claude-plugin/marketplace.json, the plugin name
from clients/claude-code/.claude-plugin/plugin.json, the GitHub repository from
the Source URL in pyproject.toml, and the slash command and tool names (COMMAND,
TOOL) from clients/claude-code/hooks/register.ts. Then checks that each
`/plugin install`, `claude plugin disable` and `/plugin marketplace add` argument
in README.md, GUIDE.md, PYPI.md, docs/faq.md, docs/reference.md and
clients/claude-code/README.md equals what
those files give, and that each file in NAMING_DOCS names the install command at least once;
and that every slash command and tool name the setup docs give for setting the
node equals COMMAND and TOOL. Exits 1 on any failure.
"""

import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = ("README.md", "GUIDE.md", "PYPI.md", "docs/faq.md", "docs/reference.md", "clients/claude-code/README.md")
NAMING_DOCS = ("GUIDE.md", "PYPI.md", "docs/faq.md", "docs/reference.md", "clients/claude-code/README.md")
NODE_DOCS = ("docs/faq.md", "docs/reference.md", "clients/claude-code/README.md")
REGISTER = "clients/claude-code/hooks/register.ts"
SLASH_REF = re.compile(r"`/([a-z][a-z-]*) [<\w]")
TOOL_REF = re.compile(r"plugin's `?([^\s`]+?)`? tool|tool name `([^`]+)`|`mcp__([\w-]+?)__([^`]+)`")
PLUGIN_REF = re.compile(r"plugin (?:install|disable) ([^\s`]+)(`?)")
MARKET_REF = re.compile(r"plugin marketplace add ([^\s`]+)(`?)")
PROSE_END = ".,;:)"
FENCE = re.compile(r"(^[ \t]*```.*?^[ \t]*```)", re.M | re.S)
failures = []


def check(name, condition):
    """Print PASS or FAIL for one named condition and remember failures."""
    print(("  PASS  " if condition else "  FAIL  ") + name)
    if not condition:
        failures.append(name)


def read(path):
    """Return the text of a file under the repository root."""
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return f.read()


def arguments(pattern, text):
    """Return each command argument whole; only in prose outside code drop trailing punctuation."""
    found = []
    for part in FENCE.split(text):
        fenced = part.lstrip().startswith("```")
        for arg, quoted in pattern.findall(part):
            found.append(arg if fenced or quoted else arg.rstrip(PROSE_END))
    return found


def self_test():
    """Check the argument reader on fixed text: inline code keeps a suffix, prose loses a full stop."""
    check("reader keeps .old inside inline code", arguments(PLUGIN_REF, "`/plugin install a@b.old`.") == ["a@b.old"])
    check("reader drops a full stop after a prose argument", arguments(PLUGIN_REF, "run /plugin install a@b.") == ["a@b"])
    check("reader keeps a full stop inside a code block", arguments(PLUGIN_REF, "```text\n/plugin install a@b.\n```") == ["a@b."])
    check("reader keeps a full stop inside an indented code block", arguments(PLUGIN_REF, "1. x\n   ```\n   claude plugin disable a@b.\n   ```") == ["a@b."])
    check("reader keeps the whole tool name", tool_names("the plugin's `set_node.old` tool", "p") == ["set_node.old"])
    check("reader keeps the whole marketplace argument", arguments(MARKET_REF, "`/plugin marketplace add o/r.x`") == ["o/r.x"])


def expected():
    """Return (plugin@marketplace, owner/repo) from the plugin manifests and pyproject.toml."""
    market = json.loads(read(".claude-plugin/marketplace.json"))["name"]
    plugin = json.loads(read("clients/claude-code/.claude-plugin/plugin.json"))["name"]
    source = re.search(r'^Source = "https://github\.com/([^"]+)"$', read("pyproject.toml"), re.M)
    return f"{plugin}@{market}", source.group(1)


def register_names():
    """Return (COMMAND, TOOL) string constants from the plugin's register.ts."""
    text = read(REGISTER)
    names = dict(re.findall(r'^const (COMMAND|TOOL) = "([^"]+)";$', text, re.M))
    return names["COMMAND"], names["TOOL"]


def tool_names(text, plugin):
    """Return every tool name a doc gives, checking the mcp__<plugin>__ prefix where present."""
    found = []
    for said, named, server, tool in TOOL_REF.findall(text):
        found.append(said or named or (tool if server == plugin else f"{server}__{tool}"))
    return found


def main():
    """Check each doc's plugin commands against the manifests."""
    self_test()
    ref, repo = expected()
    for doc in DOCS:
        text = read(doc)
        plugins = arguments(PLUGIN_REF, text)
        markets = arguments(MARKET_REF, text)
        if doc in NAMING_DOCS:
            check(f"{doc}: names the plugin install command", ref in arguments(PLUGIN_REF, text.replace("plugin disable", "")))
        check(f"{doc}: every plugin reference is {ref} ({len(plugins)})", all(p == ref for p in plugins))
        check(f"{doc}: every marketplace add is {repo} ({len(markets)})", all(m == repo for m in markets))
    command, tool = register_names()
    plugin = ref.split("@")[0]
    for doc in NODE_DOCS:
        text = read(doc)
        slashes = [c for c in SLASH_REF.findall(text) if c != "plugin"]
        tools = tool_names(text, plugin)
        check(f"{doc}: names /{command}", command in slashes)
        check(f"{doc}: every node slash command is /{command} ({len(slashes)})", all(c == command for c in slashes))
        check(f"{doc}: names the {tool} tool", len(tools) > 0)
        check(f"{doc}: every tool name is {tool} ({len(tools)})", all(t == tool for t in tools))
    if failures:
        print(f"FAIL {len(failures)}")
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    main()
