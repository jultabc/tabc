"""scripts/release_tabd.py looks at the program that its own build made. cargo and rustc are fakes."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "release_tabd.py")
CLEAN, OLD = "a program", "a program of an earlier build"
CARGO = """#!{python}
import json, os, sys
if sys.argv[1] == "metadata":
    print(json.dumps({{"target_directory": os.environ["FAKE_TARGET"]}}))
else:
    print(json.dumps({{"reason": "compiler-artifact", "target": {{"name": "tabc_core"}}, "executable": None}}))
    for path in json.loads(os.environ["FAKE_MADE"]):
        print(json.dumps({{"reason": "compiler-artifact", "target": {{"name": "tabd"}}, "executable": path}}))
    sys.exit(int(os.environ["FAKE_EXIT"]))
"""


class Release(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.target = os.path.join(self.dir.name, "target")
        self.usual = self.program("release", OLD)
        self.write("cargo", CARGO.format(python=sys.executable))
        self.write("rustc", "#!/bin/sh\necho /a/compiler\n")

    def write(self, name, text):
        path = os.path.join(self.dir.name, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(path, 0o755)

    def program(self, below, content):
        path = os.path.join(self.target, below, "tabd")
        os.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return path

    def run_script(self, made, code=0):
        env = {**os.environ, "PATH": self.dir.name + os.pathsep + os.environ["PATH"], "FAKE_TARGET": self.target, "FAKE_MADE": json.dumps(made), "FAKE_EXIT": str(code)}
        done = subprocess.run([sys.executable, SCRIPT], env=env, capture_output=True, text=True)
        return done.returncode, done.stdout.strip(), done.stderr

    def test_the_program_of_another_platform_is_named_not_an_old_one(self):
        made = self.program("a-platform/release", CLEAN)
        self.assertEqual(self.run_script([made])[:2], (0, made))

    def test_a_path_in_the_program_of_this_build_fails_when_an_old_one_is_clean(self):
        for path in ("/a/compiler", self.target, os.path.expanduser("~"), os.path.join(ROOT, "rust")):
            with self.subTest(path):
                made = self.program(f"a-platform-{len(path)}-{abs(hash(path))}/release", f"{CLEAN} {path}/lib.rs")
                code, said, why = self.run_script([made])
                self.assertEqual((code, said), (1, ""))
                self.assertIn(made, why)

    def test_a_build_that_fails_or_names_not_one_program_fails(self):
        made = self.program("a-platform/release", CLEAN)
        for programs, code in (([made], 101), ([], 0), ([made, self.usual], 0)):
            with self.subTest(programs=len(programs), code=code):
                self.assertEqual(self.run_script(programs, code)[:2], (1, ""))


if __name__ == "__main__":
    unittest.main()
