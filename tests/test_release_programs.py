"""scripts/release_programs.py looks at the programs that its own build made. cargo and rustc are fakes."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "release_programs.py")
CLEAN, OLD = "a program", "a program of an earlier build"
PROBE = "tabc-probe"
# Says what FAKE_MADE has for each package it is asked for, and notes the words it was called with.
CARGO = """#!{python}
import json, os, sys
words = sys.argv[1:]
if words[0] == "metadata":
    print(json.dumps({{"target_directory": os.environ["FAKE_TARGET"]}}))
else:
    asked = [after for word, after in zip(words, words[1:]) if word == "--package"]
    with open(os.environ["FAKE_CALLS"], "a") as fh:
        fh.write(json.dumps([asked, "--release" in words, os.environ["CARGO_ENCODED_RUSTFLAGS"], os.environ["CFLAGS"]]) + "\\n")
    print(json.dumps({{"reason": "compiler-artifact", "target": {{"name": "tabc_core"}}, "executable": None}}))
    for name in asked:
        for path in json.loads(os.environ["FAKE_MADE"])[name]:
            print(json.dumps({{"reason": "compiler-artifact", "target": {{"name": name}}, "executable": path}}))
    sys.exit(101 if os.environ["FAKE_FAILS"] in asked else 0)
"""


class Release(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.target = os.path.join(self.dir.name, "target")
        self.calls = os.path.join(self.dir.name, "calls")
        self.old = {name: self.program("release", name, OLD) for name in ("tabd", "tabc", PROBE)}
        self.made = {name: [self.program("a-platform/release", name, CLEAN)] for name in self.old}
        self.write("cargo", CARGO.format(python=sys.executable))
        self.write("rustc", "#!/bin/sh\necho /a/compiler\n")

    def write(self, name, text):
        path = os.path.join(self.dir.name, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(path, 0o755)

    def program(self, below, name, content):
        path = os.path.join(self.target, below, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return path

    def run_script(self, *words, fails="", **made):
        """(exit code, the lines of stdout, stderr); `made` is what cargo says instead for a program."""
        env = {**os.environ, "PATH": self.dir.name + os.pathsep + os.environ["PATH"], "FAKE_TARGET": self.target,
               "FAKE_CALLS": self.calls, "FAKE_MADE": json.dumps({**self.made, **made}), "FAKE_FAILS": fails}
        done = subprocess.run([sys.executable, SCRIPT, *words], env=env, capture_output=True, text=True)
        return done.returncode, done.stdout.splitlines(), done.stderr

    def lines(self, *names):
        return [f"{name}={self.made[name][0]}" for name in names]

    def test_the_programs_of_another_platform_are_named_not_old_ones(self):
        self.assertEqual(self.run_script()[:2], (0, self.lines("tabd", "tabc")))
        self.assertEqual(self.run_script("--with-probe")[:2], (0, self.lines("tabd", "tabc", PROBE)))

    def test_the_probe_is_built_alone_and_in_the_same_way(self):
        self.run_script("--with-probe")
        with open(self.calls, encoding="utf-8") as fh:
            (first, *how), (second, *same) = map(json.loads, fh)
        self.assertEqual((first, second), (["tabd", "tabc"], [PROBE]))
        self.assertEqual(how, same)
        self.assertTrue(how[0])
        self.assertIn("--remap-path-prefix=/a/compiler=/rust", how[1])

    def test_a_path_in_either_program_of_this_build_fails_when_an_old_one_is_clean(self):
        for number, path in enumerate(("/a/compiler", self.target, os.path.expanduser("~"), os.path.join(ROOT, "rust"))):
            for name in ("tabd", "tabc"):
                with self.subTest(path=path, name=name):
                    made = self.program(f"a-platform-{number}/release", name, f"{CLEAN} {path}/lib.rs")
                    code, said, why = self.run_script("--with-probe", **{name: [made]})
                    self.assertEqual((code, said), (1, []))
                    self.assertIn(made, why)

    def test_the_probe_is_not_looked_at(self):
        made = self.program("a-platform-probe/release", PROBE, f"{CLEAN} /a/compiler/lib.rs")
        self.assertEqual(self.run_script("--with-probe", **{PROBE: [made]})[0], 0)

    def test_a_build_that_fails_or_names_not_one_program_fails(self):
        for name in self.old:
            for about, made in (("none", []), ("two", [*self.made[name], self.old[name]])):
                with self.subTest(name=name, named=about):
                    code, said, why = self.run_script("--with-probe", **{name: made})
                    self.assertEqual((code, said), (1, []))
                    self.assertIn(f"named no single {name}", why)
            with self.subTest(name=name, build="fails"):
                self.assertEqual(self.run_script("--with-probe", fails=name)[:2], (1, []))


if __name__ == "__main__":
    unittest.main()
