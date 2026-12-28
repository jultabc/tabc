"""tests/compare/all.py: what counts as a result, the exit code for all, the two lists, and that
nothing a comparison started is left. Small scripts stand in for the comparisons, so neither
Rust nor a server is needed.
"""

import ast
import contextlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
COMPARE = os.path.join(TESTS, "compare")
sys.path.insert(0, COMPARE)

import all as compare_all  # noqa: E402

LIMIT = 30  # for scripts that end by themselves
SHORT = 2
# What starts a session or group of its own, and so would not be ended with its comparison.
OWN_GROUP_CALLS = {"setsid", "setpgid", "setpgrp"}
OWN_GROUP_ARGUMENTS = {"start_new_session", "process_group", "preexec_fn"}


PROGRAM, *OTHERS = compare_all.PROGRAMS  # their names


def artifact(executable, name=PROGRAM):
    """A line cargo writes for a program it has built."""
    target = {"name": name, "kind": ["bin"]}
    message = {"reason": "compiler-artifact", "target": target, "executable": executable}
    return json.dumps(message)


def builds(*said):
    """A command that stands in for cargo and writes these lines."""
    return (sys.executable, "-c", f"print({chr(10).join(said)!r})")


LIBRARY = artifact(None, "tabc_core")
BESIDE = [artifact(sys.executable, name) for name in OTHERS]
FINISHED = json.dumps({"reason": "build-finished", "success": True})
BUILT = builds(LIBRARY, artifact(sys.executable), *BESIDE, FINISHED)

HOLDS = "print('RESULT: 0 wrong')"
DIFFERS = "print('RESULT: 1 wrong'); raise SystemExit(1)"
NOT_MEASURED = {
    "0 without a result": "print('fine')",
    "0 and silent": "",
    "1 without a result": "print('x'); raise SystemExit(1)",
    "an error nobody caught": "import no_such_module",
    "the result is not last": "print('RESULT: 0 wrong'); print('more')",
    "the result is in stderr": "import sys; print('RESULT: 0 wrong', file=sys.stderr)",
    "2 with a result": "print('RESULT: x'); raise SystemExit(2)",
    "another code": "print('RESULT: x'); raise SystemExit(3)",
    "ended by a signal": "import os; print('RESULT: x', flush=True); os.kill(os.getpid(), 9)",
}
# Leaves a temporary directory and a process that would run for a minute, whose number it writes
# to a file beside itself.
LEAVES_ONE = """
import pathlib, subprocess, sys, tempfile, time
tempfile.mkdtemp()
left = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
pathlib.Path(__file__ + ".left").write_text(str(left.pid))
"""


def is_there(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class All(unittest.TestCase):
    def setUp(self):
        made = tempfile.TemporaryDirectory(prefix="tabc-test-all-")
        self.addCleanup(made.cleanup)
        self.directory = made.name

    def write(self, **scripts):
        for name, text in scripts.items():
            with open(os.path.join(self.directory, f"{name}.py"), "w", encoding="utf-8") as fh:
                fh.write(text)

    def answer(self, limits, parts=(), build=BUILT):
        """(exit code, what was printed) for these comparisons of the directory."""
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            code = compare_all.main(self.directory, limits, parts, build)
        return code, shown.getvalue()

    def left(self, name):
        with open(os.path.join(self.directory, f"{name}.py.left"), encoding="ascii") as fh:
            return int(fh.read())

    def test_results(self):
        self.write(holds=HOLDS, differs=DIFFERS)
        self.assertEqual(self.answer({"holds.py": LIMIT}, ["differs.py"])[0], 0)
        self.assertEqual(self.answer({"differs.py": LIMIT}, ["holds.py"])[0], 1)

    def test_not_measured(self):
        for name, text in NOT_MEASURED.items():
            with self.subTest(name):
                self.write(one=text)
                code, shown = self.answer({"one.py": LIMIT})
                self.assertEqual(code, 2)
                self.assertIn("NOT MEASURED  one.py", shown)

    def test_every_comparison_runs_and_a_difference_wins(self):
        self.write(a="raise SystemExit(2)", b=DIFFERS, c=HOLDS)
        code, shown = self.answer({"a.py": LIMIT, "b.py": LIMIT, "c.py": LIMIT})
        self.assertEqual(code, 1)
        for line in ("NOT MEASURED  a.py", "DIFFERS       b.py", "holds         c.py"):
            self.assertIn(line, shown)

    def test_not_measured_wins_over_holds(self):
        self.write(a="raise SystemExit(2)", c=HOLDS)
        self.assertEqual(self.answer({"a.py": LIMIT, "c.py": LIMIT})[0], 2)

    def test_wrong_lists_run_nothing(self):
        ran = os.path.join(self.directory, "ran")
        self.write(one=f"open({ran!r}, 'w'); {HOLDS}")
        for name, limits, parts in (
            ("in neither", {}, []),
            ("in both", {"one.py": LIMIT}, ["one.py"]),
            ("no such file", {"one.py": LIMIT}, ["two.py"]),
        ):
            with self.subTest(name):
                self.assertEqual(self.answer(limits, parts)[0], 2)
                self.assertFalse(os.path.exists(ran))

    def test_an_error_of_the_command_itself_is_not_measured(self):
        self.write(one=HOLDS)
        with mock.patch.object(compare_all, "run", side_effect=OSError("disk full")):
            with contextlib.redirect_stderr(io.StringIO()) as shown:
                self.assertEqual(self.answer({"one.py": LIMIT})[0], 2)
        self.assertIn("disk full", shown.getvalue())

    def test_build_that_fails_runs_nothing(self):
        ran = os.path.join(self.directory, "ran")
        self.write(one=f"open({ran!r}, 'w'); {HOLDS}")
        failed = (*BUILT[:-1], BUILT[-1] + "; raise SystemExit(1)")
        for build, about in (
            (failed, "build: exit 1"),
            (("/no/such/program",), "build: could not be started"),
        ):
            with self.subTest(about):
                code, shown = self.answer({"one.py": LIMIT}, build=build)
                self.assertEqual(code, 2)
                self.assertIn(about, shown)
                self.assertFalse(os.path.exists(ran))

    def test_no_built_program_runs_nothing(self):
        ran = os.path.join(self.directory, "ran")
        self.write(one=f"open({ran!r}, 'w'); {HOLDS}")
        self.assertEqual(self.answer({"one.py": LIMIT}, build=builds(*BESIDE))[0], 2)
        for name, said in (
            ("nothing said", [""]),
            ("only another program", [LIBRARY, FINISHED]),
            ("no path", [artifact(None)]),
            ("a path that is no text", [artifact(1)]),
            ("no such file", [artifact(os.path.join(self.directory, "gone"))]),
            ("a relative path", [artifact(os.path.relpath(COMPARE + "/all.py"))]),
            ("two of them", [artifact(sys.executable), artifact(COMPARE + "/all.py")]),
            ("not JSON", [artifact(sys.executable), "warning"]),
        ):
            with self.subTest(name):
                self.assertEqual(self.answer({"one.py": LIMIT}, build=builds(*said, *BESIDE))[0], 2)
                self.assertFalse(os.path.exists(ran))

    def test_a_missing_module_is_not_measured(self):
        """The real comparisons, on a Python without the module that harness.py needs."""
        blocked = os.path.join(self.directory, "blocked")
        os.mkdir(blocked)
        with open(os.path.join(blocked, "cryptography.py"), "w", encoding="ascii") as fh:
            fh.write("raise ImportError('blocked')")
        start = f"import sys, all as a; sys.exit(a.main(build={BUILT!r}))"
        r = subprocess.run(
            [sys.executable, "-c", start],
            env={**os.environ, "PYTHONPATH": os.pathsep.join((blocked, COMPARE))},
            capture_output=True,
            text=True,
            timeout=LIMIT * len(compare_all.COMPARISONS),
        )
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(r.stdout.count("NOT MEASURED"), len(compare_all.COMPARISONS), r.stdout)

    def test_comparisons_run_the_program_just_built(self):
        """An older one in cargo's usual place, or one named by the caller, is not used."""
        built = {name: os.path.join(self.directory, "elsewhere-" + name) for name in compare_all.PROGRAMS}
        for path in built.values():
            with open(path, "wb"):
                pass
        self.write(
            one=f"import sys; sys.path.insert(0, {COMPARE!r}); import rust_probe\n"
            f"found = {{name: rust_probe.program(name) for name in {list(built)!r}}}\n"
            f"print('RESULT:', found); raise SystemExit(found != {built!r})"
        )
        named = compare_all.PROGRAMS.values()
        said = [artifact(path, name) for name, path in built.items()]
        for before in (None, sys.executable):
            with self.subTest(before), mock.patch.dict(os.environ):
                for variable in named:
                    os.environ.pop(variable, None)
                    if before:
                        os.environ[variable] = before
                code, shown = self.answer({"one.py": LIMIT}, build=builds(*said))
                self.assertEqual(code, 0, shown)

    def test_nothing_is_left(self):
        for name, ending, limit, want, about in (
            ("ends", HOLDS, LIMIT, 0, "RESULT: 0 wrong"),
            ("dies", "import os; os.kill(os.getpid(), 9)", LIMIT, 2, "exit -9"),
            ("too long", "time.sleep(60)", SHORT, 2, f"not finished within {SHORT}s"),
        ):
            with self.subTest(name):
                self.write(one=LEAVES_ONE + ending)
                code, shown = self.answer({"one.py": limit})
                self.assertEqual(code, want)
                self.assertIn(about, shown)
                self.assertFalse(is_there(self.left("one")))

    def test_processes_that_will_not_end_are_not_measured(self):
        self.write(one=HOLDS)

        def end(_group, ended=iter((True, False))):  # the build's, then the comparison's
            return next(ended)

        with mock.patch.object(compare_all, "end_group", end):
            code, shown = self.answer({"one.py": LIMIT})
        self.assertEqual(code, 2)
        self.assertIn("still there", shown)

    def test_nothing_is_left_when_stopped(self):
        self.write(one=LEAVES_ONE + "time.sleep(60)")
        start = (
            f"import sys; sys.path.insert(0, {COMPARE!r}); import all as a;"
            f" sys.exit(a.main({self.directory!r}, {{'one.py': 60}}, (), {BUILT!r}))"
        )
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(number):
                noted = os.path.join(self.directory, "one.py.left")
                with contextlib.suppress(FileNotFoundError):
                    os.remove(noted)
                env = {**os.environ, "TMPDIR": tempfile.mkdtemp(dir=self.directory)}
                running = subprocess.Popen(
                    [sys.executable, "-c", start], env=env, stdout=subprocess.DEVNULL
                )
                until = time.monotonic() + LIMIT
                while not (os.path.exists(noted) and os.path.getsize(noted)):
                    self.assertLess(time.monotonic(), until, "the script did not start")
                    time.sleep(0.05)
                running.send_signal(number)
                self.assertEqual(running.wait(LIMIT), 128 + number)
                self.assertFalse(is_there(self.left("one")))
                self.assertEqual(os.listdir(env["TMPDIR"]), [])

    def asked(self, *words):
        """(exit code, stderr, what main was called with, the first line) for these words of the command line."""
        shown, refused = io.StringIO(), io.StringIO()
        with mock.patch.object(compare_all, "main", return_value=0) as main:
            with contextlib.redirect_stdout(shown), contextlib.redirect_stderr(refused):
                try:
                    code = compare_all.command(words)
                except SystemExit as e:
                    code = e.code
        return code, refused.getvalue(), main.call_args and main.call_args.kwargs, shown.getvalue()

    def test_the_parts_together_are_all_of_a_build(self):
        everything = list(compare_all.COMPARISONS)
        with_rust = [name for name in everything if name not in compare_all.WITHOUT_RUST]
        for words, want in (((), everything), (("--release",), with_rust)):
            self.assertEqual(self.asked(*words)[2]["names"], want)
            for count in (1, 2, 3, len(want)):
                with self.subTest(words=words, count=count):
                    parts = [self.asked(*words, "--part", f"{n}/{count}")[2]["names"] for n in range(1, count + 1)]
                    self.assertEqual(sorted(sum(parts, [])), sorted(want))
                    self.assertTrue(all(parts))

    def test_only_a_release_run_builds_for_release(self):
        self.assertEqual(set(self.asked()[2]), {"names"})
        called = self.asked("--release")[2]
        self.assertEqual((called["build"], called["programs_of"]), (compare_all.RELEASE_BUILD, compare_all.released_programs))
        self.assertTrue(os.path.isfile(compare_all.RELEASE_BUILD[1]))
        self.assertIn("release build, part 2 of 3: ", self.asked("--release", "--part", "2/3")[3])

    def test_wrong_usage_runs_nothing(self):
        too_many = len(compare_all.COMPARISONS)
        for words in (["--part", "0/3"], ["--part", "4/3"], ["--part", "1/0"], ["--part", "1"], ["--part", "a/b"], ["--part", "1/2/3"],
                      ["--part", f"1/{too_many + 1}"], ["--release", "--part", f"1/{too_many}"], ["--part"], ["--other"], ["one.py"]):
            with self.subTest(words):
                code, refused, called, _ = self.asked(*words)
                self.assertEqual((code, called), (2, None))
                self.assertIn("usage:", refused)

    def test_only_the_named_ones_run(self):
        self.write(one=HOLDS, two=HOLDS)
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            code = compare_all.main(self.directory, {"one.py": LIMIT, "two.py": LIMIT}, (), BUILT, ["two.py"])
        self.assertEqual((code, shown.getvalue().count("holds ")), (0, 1))
        self.assertIn("two.py", shown.getvalue())

    def test_released_programs_are_one_file_for_each_name(self):
        good = [f"{name}={sys.executable}" for name in compare_all.PROGRAMS]
        self.assertEqual(compare_all.released_programs(good), dict.fromkeys(compare_all.PROGRAMS, sys.executable))
        ran = os.path.join(self.directory, "ran")
        self.write(one=f"open({ran!r}, 'w'); {HOLDS}")
        for name, said in (
            ("one is missing", good[1:]),
            ("one is said twice", [*good, good[0]]),
            ("a name nobody knows", [*good, f"other={sys.executable}"]),
            ("a relative path", [f"{PROGRAM}={os.path.relpath(sys.executable)}", *good[1:]]),
            ("a directory", [f"{PROGRAM}={self.directory}", *good[1:]]),
            ("no such file", [f"{PROGRAM}={ran}", *good[1:]]),
            ("no path", [PROGRAM, *good[1:]]),
            ("nothing said", [""]),
        ):
            with self.subTest(name), contextlib.redirect_stdout(io.StringIO()):
                code = compare_all.main(self.directory, {"one.py": LIMIT}, (), builds(*said), programs_of=compare_all.released_programs)
                self.assertEqual(code, 2)
                self.assertFalse(os.path.exists(ran))

    def test_without_rust_are_those_that_never_import_where_the_programs_are(self):
        """One that imports it for something else and calls no program is not found."""
        files = {name[:-3] for name in os.listdir(COMPARE) if name.endswith(".py")}

        def imported(name, seen):
            with open(os.path.join(COMPARE, f"{name}.py"), encoding="utf-8") as fh:
                nodes = list(ast.walk(ast.parse(fh.read())))
            named = {n.module for n in nodes if isinstance(n, ast.ImportFrom)}
            named |= {a.name for n in nodes if isinstance(n, ast.Import) for a in n.names}
            for other in named & files - seen:
                seen.add(other)
                imported(other, seen)
            return seen

        without = [name for name in compare_all.COMPARISONS if "rust_probe" not in imported(name[:-3], set())]
        self.assertEqual(without, list(compare_all.WITHOUT_RUST))

    def test_ci_runs_every_part_of_both_builds(self):
        with open(os.path.join(os.path.dirname(TESTS), ".github", "workflows", "ci.yml"), encoding="utf-8") as fh:
            text = fh.read()
        options, parts = (json.loads(re.search(rf"^ +{key}: (\[.*\])$", text, re.M).group(1)) for key in ("options", "part"))
        self.assertEqual(options, ["", "--release"])
        self.assertEqual(parts, [f"{n}/{len(parts)}" for n in range(1, len(parts) + 1)])
        run = "        run: python3 tests/compare/all.py ${{ matrix.options }} --part ${{ matrix.part }}\n"
        self.assertEqual((text.count("all.py"), text.count(run)), (1, 1))
        for word in ("exclude:", "include:", "continue-on-error:", " if:"):
            self.assertNotIn(word, text)

    def test_the_real_lists_match_the_directory(self):
        problems = compare_all.list_problems(COMPARE, compare_all.COMPARISONS, compare_all.PARTS)
        self.assertEqual(problems, [])

    def test_no_comparison_starts_a_group_of_its_own(self):
        files = [os.path.join(TESTS, "server_harness.py")]
        for top in (COMPARE, os.path.join(os.path.dirname(TESTS), "tabus")):
            for directory, _, names in os.walk(top):
                files += [os.path.join(directory, n) for n in names if n.endswith(".py")]
        files.remove(os.path.join(COMPARE, "all.py"))
        self.assertGreater(len(files), len(compare_all.COMPARISONS))
        for path in files:
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
            for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
                named = getattr(call.func, "attr", getattr(call.func, "id", ""))
                used = {k.arg for k in call.keywords} & OWN_GROUP_ARGUMENTS
                self.assertFalse(
                    used or named in OWN_GROUP_CALLS, f"{path}:{call.lineno} {named} {used}"
                )


if __name__ == "__main__":
    unittest.main()
