#!/usr/bin/env python3
"""`tabc file get`: copying one letter attachment after checking it (tabus.letter_file).

Everything happens in temporary folders made by this test. The daemon is replaced by a
function that answers like it; no state folder, ledger or network of a real installation
is used. Covers: no allowed folder, forbidden and linked folders, paths outside the
allowed folders, links in the path, a file swapped for a link before it is opened, hard
links, unreadable and non-regular files, wrong size or hash, the size limit, an existing
output name, a name that appears just before publishing, and a file system that cannot
link.
"""

import contextlib
import errno
import hashlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = os.path.realpath(tempfile.mkdtemp(prefix="letter_file_"))
os.environ["TABC_HOME"] = os.path.join(TMP, "state")
os.environ["TABC_DB"] = os.path.join(TMP, "ledger", "t.db")
os.environ.pop("TABC_NODE", None)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import letter_testenv  # noqa: E402
from tabus import cli, letter, letter_file, paths  # noqa: E402

LETTER_ID = "22222222-2222-4222-8222-222222222222"
STATE = os.path.join(TMP, "state")
LEDGER_DIR = os.path.join(TMP, "ledger")
FORBIDDEN = [STATE, LEDGER_DIR]
DATA = b"attachment bytes \x00\x01\x02 end\n"
IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


def setUpModule():
    global saved_state
    saved_state = letter_testenv.use(STATE, os.path.join(LEDGER_DIR, "t.db"))


def tearDownModule():
    letter_testenv.restore(saved_state)
    shutil.rmtree(TMP, ignore_errors=True)


def attachment(path, data=DATA, **changes):
    att = {
        "type": "file",
        "mime": "application/octet-stream",
        "name": os.path.basename(path),
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "path": path,
    }
    att.update(changes)
    return att


class Folders(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="case_", dir=TMP))
        self.allowed = os.path.join(self.root, "allowed")
        self.out = os.path.join(self.root, "out")
        for d in (STATE, LEDGER_DIR):
            shutil.rmtree(d, ignore_errors=True)
        for d in (self.allowed, self.out, STATE, LEDGER_DIR):
            os.makedirs(d, exist_ok=True)
        self.path = os.path.join(self.allowed, "picture.bin")
        self.write(self.path)

    def tearDown(self):
        for dirpath, dirs, files in os.walk(self.root):
            for name in dirs + files:
                full = os.path.join(dirpath, name)
                if not os.path.islink(full):
                    os.chmod(full, 0o700)
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, path, data=DATA):
        with open(path, "wb") as f:
            f.write(data)

    def fetch(self, att=None, allowed=None, out=None, **kwargs):
        kwargs.setdefault("forbidden", FORBIDDEN)
        return letter_file.fetch(
            att or attachment(self.path),
            [self.allowed] if allowed is None else allowed,
            out or self.out,
            **kwargs,
        )

    def assertRefused(self, why=None, **kwargs):
        with self.assertRaises(letter_file.FetchRefused) as caught:
            self.fetch(**kwargs)
        if why:
            self.assertIn(why, str(caught.exception))
        self.assertEqual(self.left_in_out(), [])

    def assertSetup(self, **kwargs):
        with self.assertRaises(letter_file.FetchSetup):
            self.fetch(**kwargs)
        self.assertEqual(self.left_in_out(), [])

    def left_in_out(self):
        return sorted(os.listdir(self.out))


class Copying(Folders):
    def test_a_file_in_an_allowed_folder_is_copied_byte_for_byte(self):
        copy, left = self.fetch()
        self.assertEqual(copy, os.path.join(self.out, "picture.bin"))
        self.assertIsNone(left)
        with open(copy, "rb") as f:
            self.assertEqual(f.read(), DATA)
        self.assertEqual(self.left_in_out(), ["picture.bin"])
        self.assertEqual(stat.S_IMODE(os.stat(copy).st_mode), letter_file.TEMP_FILE_MODE)

    def test_a_file_in_a_sub_folder_is_copied(self):
        os.makedirs(os.path.join(self.allowed, "sub", "deeper"))
        deep = os.path.join(self.allowed, "sub", "deeper", "d.bin")
        self.write(deep)
        self.fetch(attachment(deep))
        self.assertEqual(self.left_in_out(), ["d.bin"])

    def test_the_longest_matching_allowed_folder_is_used(self):
        other = os.path.join(self.root, "other")
        os.makedirs(other)
        self.fetch(allowed=[other, self.allowed])
        self.assertEqual(self.left_in_out(), ["picture.bin"])

    def test_a_file_of_exactly_the_size_limit_is_copied(self):
        big = os.path.join(self.allowed, "big.bin")
        data = b"\x07" * letter.MAX_ATTACHMENT_BYTES
        self.write(big, data)
        self.fetch(attachment(big, data))
        self.assertEqual(os.path.getsize(os.path.join(self.out, "big.bin")), len(data))

    def test_an_empty_file_is_copied(self):
        empty = os.path.join(self.allowed, "empty.bin")
        self.write(empty, b"")
        self.fetch(attachment(empty, b""))
        self.assertEqual(os.path.getsize(os.path.join(self.out, "empty.bin")), 0)


class Settings(Folders):
    def test_no_allowed_folder_is_a_setup_error(self):
        self.assertSetup(allowed=[])

    def test_forbidden_folders_are_refused_as_an_allowed_folder(self):
        inside = os.path.join(STATE, "inside")
        os.makedirs(inside, exist_ok=True)
        for label, folder in {
            "the state folder": STATE,
            "inside the state folder": inside,
            "above the state folder": TMP,
            "the ledger folder": LEDGER_DIR,
        }.items():
            with self.subTest(label):
                self.assertSetup(allowed=[folder], att=attachment(os.path.join(folder, "x.bin")))

    def test_a_forbidden_folder_that_cannot_be_checked_is_refused(self):
        real_stat = os.stat
        for label, folder in {"as the allowed folder": "allowed", "as the output folder": "out"}.items():
            target = getattr(self, folder)

            def failing_stat(path, *args, **kwargs):
                if path == target:
                    raise OSError(errno.EIO, "I/O error", path)
                return real_stat(path, *args, **kwargs)

            with self.subTest(label):
                fds = sorted(os.listdir("/dev/fd"))
                os.stat = failing_stat
                try:
                    with self.assertRaises(letter_file.FetchSetup) as caught:
                        self.fetch(forbidden=[target])
                finally:
                    os.stat = real_stat
                self.assertIn("cannot check tabc state folder", str(caught.exception))
                self.assertEqual(self.left_in_out(), [])
                self.assertEqual(sorted(os.listdir("/dev/fd")), fds)

    def test_a_forbidden_folder_that_does_not_exist_does_not_block(self):
        missing = os.path.join(self.root, "no-such-folder", "state")
        a_file = os.path.join(self.root, "a-file")
        self.write(a_file)
        under_a_file = os.path.join(a_file, "state")
        self.assertTrue(self.fetch(forbidden=[missing, under_a_file]).path.endswith("picture.bin"))

    def test_an_allowed_folder_with_a_link_in_its_path_is_refused(self):
        link = os.path.join(self.root, "via-link")
        os.symlink(STATE, link)
        self.assertSetup(allowed=[os.path.join(link, "inside")], att=attachment(os.path.join(link, "inside", "x.bin")))

    def test_an_allowed_folder_that_is_itself_a_link_is_refused(self):
        link = os.path.join(self.root, "allowed-link")
        os.symlink(self.allowed, link)
        self.assertSetup(allowed=[link], att=attachment(os.path.join(link, "picture.bin")))

    def test_a_missing_allowed_folder_does_not_block_the_others(self):
        self.fetch(allowed=[os.path.join(self.root, "missing"), self.allowed])
        self.assertEqual(self.left_in_out(), ["picture.bin"])

    def test_the_output_folder_checks(self):
        inside = os.path.join(STATE, "inside")
        os.makedirs(inside, exist_ok=True)
        link = os.path.join(self.root, "out-link")
        os.symlink(STATE, link)
        for label, folder in {
            "the state folder": STATE,
            "inside the state folder": inside,
            "the ledger folder": LEDGER_DIR,
            "above the state folder": TMP,
            "a link on the way": os.path.join(link, "inside"),
            "a link itself": link,
            "missing": os.path.join(self.root, "no-such-folder"),
        }.items():
            with self.subTest(label):
                self.assertSetup(out=folder)

    def case_insensitive(self):
        probe = os.path.join(self.root, "CaseProbe")
        self.write(probe)
        return os.path.exists(os.path.join(self.root, "caseprobe"))

    def test_a_case_variant_of_the_state_folder_is_refused_by_identity(self):
        if not self.case_insensitive():
            self.skipTest("this file system is case-sensitive")
        variant = os.path.join(os.path.dirname(STATE), os.path.basename(STATE).upper())
        self.assertNotEqual(variant, STATE)
        self.assertSetup(out=variant)
        self.assertSetup(allowed=[variant], att=attachment(os.path.join(variant, "x.bin")))
        upper_ledger = os.path.join(os.path.dirname(LEDGER_DIR), os.path.basename(LEDGER_DIR).upper())
        self.assertSetup(out=upper_ledger)

    def test_an_allowed_folder_swapped_for_a_link_after_the_check_is_not_followed(self):
        elsewhere = os.path.join(self.root, "elsewhere")
        os.makedirs(elsewhere)
        self.write(os.path.join(elsewhere, "picture.bin"), b"from the link target")
        moved = self.allowed + "-moved"

        def swap():
            os.rename(self.allowed, moved)
            os.symlink(elsewhere, self.allowed)

        copy = self.fetch(after_check=swap).path
        with open(copy, "rb") as f:
            self.assertEqual(f.read(), DATA)

    def test_an_output_folder_swapped_for_a_link_after_the_check_is_not_followed(self):
        elsewhere = os.path.join(self.root, "elsewhere")
        os.makedirs(elsewhere)
        moved = self.out + "-moved"

        def swap():
            os.rename(self.out, moved)
            os.symlink(elsewhere, self.out)

        self.fetch(after_check=swap)
        self.assertEqual(os.listdir(elsewhere), [])
        self.assertEqual(os.listdir(moved), ["picture.bin"])

    def test_the_default_forbidden_folders_name_the_state_and_ledger_folders(self):
        forbidden = letter_file.forbidden_dirs()
        self.assertIn(os.path.realpath(STATE), forbidden)
        self.assertTrue(all(os.path.isabs(f) for f in forbidden))


class Refusals(Folders):
    def test_a_path_outside_the_allowed_folders(self):
        elsewhere = os.path.join(self.root, "elsewhere")
        os.makedirs(elsewhere)
        path = os.path.join(elsewhere, "x.bin")
        self.write(path)
        self.assertRefused("outside the allowed", att=attachment(path))

    def test_a_path_that_names_a_folder_or_ends_in_a_slash_is_refused(self):
        for label, path in {
            "the allowed folder with a slash": self.allowed + "/",
            "a file with a slash": self.path + "/",
        }.items():
            with self.subTest(label):
                self.assertRefused("does not name a file", att=dict(attachment(self.path), path=path))

    def test_a_folder_name_that_only_starts_like_an_allowed_folder(self):
        sibling = self.allowed + "-more"
        os.makedirs(sibling)
        path = os.path.join(sibling, "x.bin")
        self.write(path)
        self.assertRefused("outside the allowed", att=attachment(path))

    def test_a_link_in_the_middle_of_the_path(self):
        real = os.path.join(self.allowed, "real")
        os.makedirs(real)
        self.write(os.path.join(real, "x.bin"))
        os.symlink(real, os.path.join(self.allowed, "alias"))
        self.assertRefused(att=attachment(os.path.join(self.allowed, "alias", "x.bin")))

    def test_a_link_as_the_file(self):
        target = os.path.join(self.allowed, "target.bin")
        self.write(target)
        link = os.path.join(self.allowed, "link.bin")
        os.symlink(target, link)
        self.assertRefused(att=attachment(link))

    def test_no_such_file_on_this_machine(self):
        self.assertRefused("not found", att=attachment(os.path.join(self.allowed, "other-machine.bin")))

    def test_a_file_swapped_for_a_link_before_it_is_opened(self):
        elsewhere = os.path.join(self.root, "elsewhere.bin")
        self.write(elsewhere)

        def swap():
            os.unlink(self.path)
            os.symlink(elsewhere, self.path)

        self.assertRefused(before_open=swap)

    def test_a_hard_link(self):
        os.link(self.path, os.path.join(self.allowed, "second-name.bin"))
        self.assertRefused("hard link")

    def test_a_file_without_read_permission(self):
        if IS_ROOT:
            self.skipTest("root reads any file")
        os.chmod(self.path, 0)
        self.assertRefused("cannot read")

    def test_a_folder_a_pipe_and_a_device_are_not_regular_files(self):
        os.makedirs(os.path.join(self.allowed, "folder"))
        os.mkfifo(os.path.join(self.allowed, "pipe"))
        for name in ("folder", "pipe"):
            with self.subTest(name):
                self.assertRefused("not a regular file", att=attachment(os.path.join(self.allowed, name)))

    def test_a_size_that_differs(self):
        self.assertRefused("size", att=attachment(self.path, bytes=len(DATA) + 1))
        self.assertRefused("size", att=attachment(self.path, bytes=len(DATA) - 1))

    def test_a_file_that_grew_after_the_check_is_caught_by_the_size_read(self):
        grown = DATA + b"more"
        self.write(self.path, grown)
        self.assertRefused("size", att=attachment(self.path, grown[: len(DATA)], bytes=len(DATA)))

    def test_a_hash_that_differs(self):
        self.assertRefused("sha256", att=attachment(self.path, sha256="0" * 64))

    def test_a_declared_size_over_the_limit(self):
        self.assertRefused("larger than", att=attachment(self.path, bytes=letter.MAX_ATTACHMENT_BYTES + 1))


class Publishing(Folders):
    def test_an_existing_name_is_not_replaced(self):
        existing = os.path.join(self.out, "picture.bin")
        self.write(existing, b"older file")
        with self.assertRaises(letter_file.FetchRefused) as caught:
            self.fetch()
        self.assertIn("already exists", str(caught.exception))
        with open(existing, "rb") as f:
            self.assertEqual(f.read(), b"older file")
        self.assertEqual(self.left_in_out(), ["picture.bin"])

    def test_a_name_that_appears_just_before_publishing_is_not_replaced(self):
        existing = os.path.join(self.out, "picture.bin")

        def appear():
            self.write(existing, b"arrived meanwhile")

        with self.assertRaises(letter_file.FetchRefused):
            self.fetch(before_publish=appear)
        with open(existing, "rb") as f:
            self.assertEqual(f.read(), b"arrived meanwhile")
        self.assertEqual(self.left_in_out(), ["picture.bin"])

    def test_a_file_system_that_cannot_link_leaves_nothing_behind(self):
        for error in (OSError(errno.EPERM, "not permitted"), OSError(errno.ENOTSUP, "no links"), NotImplementedError("no linkat")):
            def broken_link(*args, **kwargs):
                raise error

            with self.subTest(error=repr(error)):
                self.assertRefused("cannot publish", link=broken_link)

    def test_a_link_error_that_is_not_about_links_keeps_its_own_reason(self):
        for error in (OSError(errno.EACCES, "Permission denied"), OSError(errno.ENOSPC, "No space left on device")):
            def broken_link(*args, **kwargs):
                raise error

            with self.subTest(error=repr(error)):
                with self.assertRaises(letter_file.FetchRefused) as caught:
                    self.fetch(link=broken_link)
                self.assertIn("cannot write the copy", str(caught.exception))
                self.assertNotIn("cannot publish", str(caught.exception))
                self.assertEqual(self.left_in_out(), [])

    def test_a_temporary_file_that_cannot_be_removed_keeps_the_first_reason(self):
        def taken(*args, **kwargs):
            raise FileExistsError(errno.EEXIST, "File exists")

        real_unlink = os.unlink

        def failing_unlink(path, *args, **kwargs):
            if os.path.basename(str(path)).startswith(letter_file.TEMP_PREFIX):
                raise OSError(errno.EBUSY, "Resource busy")
            return real_unlink(path, *args, **kwargs)

        os.unlink = failing_unlink
        try:
            with self.assertRaises(letter_file.FetchRefused) as caught:
                self.fetch(link=taken)
        finally:
            os.unlink = real_unlink
        message = str(caught.exception)
        self.assertIn("already exists", message)
        self.assertIn("could not remove the temporary file", message)
        for name in self.left_in_out():
            os.remove(os.path.join(self.out, name))

    def test_a_write_error_leaves_nothing_behind(self):
        real_write = os.write

        def failing_write(fd, data):
            raise OSError(errno.ENOSPC, "No space left on device")

        os.write = failing_write
        try:
            self.assertRefused("cannot write")
        finally:
            os.write = real_write


class FakeBus:
    def __init__(self, body, code=200, error=None):
        self.body, self.code, self.error, self.requests = body, code, error, []

    def __call__(self, method, path, payload=None, node=None):
        self.requests.append((method, path))
        if self.code != 200:
            return self.code, {"error": self.error}
        if path == "/reopen":
            return 200, {"ok": True, "id": LETTER_ID, "state": "CLAIMED", "from": "alice", "body": self.body}
        return 200, {"exists": True, "messages": [{"id": LETTER_ID, "body": self.body}]}


class Command(Folders):
    def setUp(self):
        super().setUp()
        self.saved = (cli.call, letter_file.forbidden_dirs)
        letter_file.forbidden_dirs = lambda: FORBIDDEN
        self.config = os.path.join(STATE, "config.json")

    def tearDown(self):
        cli.call, letter_file.forbidden_dirs = self.saved
        super().tearDown()

    def set_dirs(self, dirs):
        with open(self.config, "w", encoding="utf-8") as f:
            json.dump({"attach_dirs": dirs}, f)

    def letter_body(self, *atts):
        return json.dumps({"format": "tabc.letter.v1", "text": "see attached", "attachments": list(atts)})

    def run_get(self, number=1, out=None, tac=None):
        args = types.SimpleNamespace(action="get", id=LETTER_ID, number=number, out=out or self.out, node="bob", tac=tac)
        stdout = io.StringIO()
        code = 0
        with contextlib.redirect_stdout(stdout):
            try:
                cli.fn_file(args)
            except SystemExit as e:
                code = e.code
        return code, stdout.getvalue()

    def test_copy_prints_the_path_and_that_the_copy_is_local(self):
        self.set_dirs([self.allowed])
        cli.call = FakeBus(self.letter_body(attachment(self.path)))
        code, out = self.run_get()
        self.assertEqual(code, 0, out)
        self.assertIn(f"fetched {os.path.join(self.out, 'picture.bin')}", out)
        self.assertIn("local copy (sender device not verified)", out)

    def test_a_copy_whose_temporary_file_stays_is_exit_0_with_a_warning_naming_it(self):
        self.set_dirs([self.allowed])
        cli.call = FakeBus(self.letter_body(attachment(self.path)))
        real_unlink = os.unlink

        def failing_unlink(path, *args, **kwargs):
            if os.path.basename(str(path)).startswith(letter_file.TEMP_PREFIX):
                raise PermissionError(errno.EACCES, "Permission denied")
            return real_unlink(path, *args, **kwargs)

        os.unlink = failing_unlink
        try:
            code, out = self.run_get()
        finally:
            os.unlink = real_unlink
        left = [n for n in self.left_in_out() if n.startswith(letter_file.TEMP_PREFIX)]
        self.assertEqual(code, 0, out)
        self.assertIn(f"fetched {os.path.join(self.out, 'picture.bin')}", out)
        self.assertEqual(len(left), 1)
        self.assertIn(f"warning: could not remove the temporary file {left[0]}", out)
        self.assertIn("picture.bin", self.left_in_out())
        for name in self.left_in_out():
            os.remove(os.path.join(self.out, name))

    def test_an_attachment_name_with_a_direction_mark_is_shown_escaped_and_saved_as_it_is(self):
        self.set_dirs([self.allowed])
        name = "gnp\u202eexe.bin"
        cli.call = FakeBus(self.letter_body(attachment(self.path, name=name)))
        code, out = self.run_get()
        self.assertEqual(code, 0, out)
        self.assertIn("gnp\\u{202E}exe.bin", out)
        self.assertNotIn("\u202e", out)
        self.assertIn(name, self.left_in_out())
        code, out = self.run_get()
        self.assertEqual(code, 1)
        self.assertIn("gnp\\u{202E}exe.bin already exists", out)
        self.assertNotIn("\u202e", out)

    def test_a_settings_path_with_a_direction_mark_or_line_break_is_shown_escaped(self):
        odd = os.path.join(TMP, "cfg\u202eX\nY")
        saved = os.environ["TABC_HOME"]
        os.environ["TABC_HOME"] = odd
        try:
            cli.call = FakeBus(self.letter_body(attachment(self.path)))
            code, out = self.run_get()
        finally:
            os.environ["TABC_HOME"] = saved
        self.assertEqual(code, 2)
        self.assertIn("cfg\\u{202E}X\\u{000A}Y", out)
        self.assertNotIn("\u202e", out)
        self.assertEqual(out.count("\n"), 1)

    def test_a_settings_error_naming_a_path_with_a_direction_mark_is_shown_escaped(self):
        odd = os.path.join(TMP, "bad\u202eX\nY")
        os.makedirs(odd, exist_ok=True)
        with open(os.path.join(odd, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"attach_dirs": "not a list"}, f)
        saved = os.environ["TABC_HOME"]
        os.environ["TABC_HOME"] = odd
        try:
            cli.call = FakeBus(self.letter_body(attachment(self.path)))
            code, out = self.run_get()
        finally:
            os.environ["TABC_HOME"] = saved
        self.assertEqual(code, 2)
        self.assertIn("config error:", out)
        self.assertIn("bad\\u{202E}X\\u{000A}Y", out)
        self.assertNotIn("\u202e", out)

    def test_no_setting_is_exit_2_and_names_the_file_to_edit(self):
        cli.call = FakeBus(self.letter_body(attachment(self.path)))
        code, out = self.run_get()
        self.assertEqual(code, 2)
        self.assertIn(self.config, out)
        self.assertEqual(cli.call.requests, [])
        self.set_dirs([])
        self.assertEqual(self.run_get()[0], 2)

    def test_a_forbidden_allowed_folder_is_exit_2(self):
        self.set_dirs([STATE])
        cli.call = FakeBus(self.letter_body(attachment(os.path.join(STATE, "x.bin"))))
        self.assertEqual(self.run_get()[0], 2)

    def test_a_forbidden_output_folder_is_exit_2(self):
        self.set_dirs([self.allowed])
        cli.call = FakeBus(self.letter_body(attachment(self.path)))
        self.assertEqual(self.run_get(out=STATE)[0], 2)

    def test_a_path_with_a_trailing_slash_is_a_format_error_exit_1(self):
        self.set_dirs([self.allowed])
        cli.call = FakeBus(self.letter_body(dict(attachment(self.path), path=self.path + "/")))
        code, out = self.run_get()
        self.assertEqual((code, out.count("\n")), (1, 1), out)
        self.assertIn("format-error", out)
        self.assertEqual(self.left_in_out(), [])

    def test_a_letter_with_a_line_break_in_an_error_is_exit_1_with_one_line(self):
        self.set_dirs([self.allowed])
        body = json.loads(self.letter_body(attachment(self.path)))
        body["ext"] = {"a\nb\u2028c\rd": 1}
        cli.call = FakeBus(json.dumps(body))
        code, out = self.run_get()
        self.assertEqual((code, out.count("\n")), (1, 1), out)
        self.assertIn("format-error", out)

    def test_a_refusal_is_exit_1_with_one_line(self):
        self.set_dirs([self.allowed])
        cli.call = FakeBus(self.letter_body(attachment(self.path, sha256="0" * 64)))
        code, out = self.run_get()
        self.assertEqual((code, out.count("\n")), (1, 1))
        self.assertIn("not fetched (sha256", out)

    def test_seventeen_attachments_make_a_format_error_that_is_not_fetched(self):
        self.set_dirs([self.allowed])
        cli.call = FakeBus(self.letter_body(*[attachment(self.path)] * 17))
        code, out = self.run_get()
        self.assertEqual(code, 1)
        self.assertIn("format-error", out)

    def test_a_letter_that_is_not_v1_is_not_fetched(self):
        self.set_dirs([self.allowed])
        for body in ("plain words", '{"format":"tabc.letter.v2","text":"a"}'):
            cli.call = FakeBus(body)
            self.assertEqual(self.run_get()[0], 1)

    def test_a_number_outside_the_list(self):
        self.set_dirs([self.allowed])
        cli.call = FakeBus(self.letter_body(attachment(self.path)))
        self.assertEqual(self.run_get(number=2)[0], 1)
        self.assertEqual(self.run_get(number=0)[0], 2)

    def test_a_letter_this_node_cannot_open_is_not_fetched(self):
        self.set_dirs([self.allowed])
        cli.call = FakeBus(None, code=404, error="no such delivery")
        code, out = self.run_get()
        self.assertEqual(code, 1)
        self.assertIn("no such delivery", out)
        self.assertEqual(self.left_in_out(), [])

    def test_a_tac_letter_is_read_through_the_tac_and_a_non_member_is_refused(self):
        self.set_dirs([self.allowed])
        cli.call = FakeBus(self.letter_body(attachment(self.path)))
        self.assertEqual(self.run_get(tac="11111111-aaaa-4aaa-8aaa-111111111111")[0], 0)
        self.assertEqual(cli.call.requests[0][0], "GET")
        self.assertIn("/tac_messages?tac=", cli.call.requests[0][1])
        cli.call = FakeBus(None, code=403, error="a node may read only a tac it belongs to")
        code, out = self.run_get(tac="11111111-aaaa-4aaa-8aaa-111111111111", out=os.path.join(self.root, "out"))
        self.assertEqual(code, 1)
        self.assertIn("only a tac it belongs to", out)

    def test_a_tac_read_that_fails_without_a_reason_is_not_called_a_missing_tac(self):
        self.set_dirs([self.allowed])
        cli.call = FakeBus(None, code=500)
        code, out = self.run_get(tac="11111111-aaaa-4aaa-8aaa-111111111111")
        self.assertEqual(code, 1)
        self.assertIn("the server answered 500", out)
        self.assertNotIn("no such tac", out)


class ConfigKey(unittest.TestCase):
    def setUp(self):
        self.config = os.path.join(STATE, "config.json")
        os.makedirs(STATE, exist_ok=True)

    def tearDown(self):
        if os.path.exists(self.config):
            os.remove(self.config)

    def write(self, value):
        with open(self.config, "w", encoding="utf-8") as f:
            f.write(value if isinstance(value, str) else json.dumps(value))

    def test_no_file_and_no_key_mean_no_folder(self):
        self.assertEqual(paths.attach_dirs(), [])
        self.write({"port": 9999})
        self.assertEqual(paths.attach_dirs(), [])

    def test_a_list_of_absolute_plain_folders_is_returned(self):
        self.write({"attach_dirs": ["/a/b", "/c"]})
        self.assertEqual(paths.attach_dirs(), ["/a/b", "/c"])
        self.write({"attach_dirs": []})
        self.assertEqual(paths.attach_dirs(), [])

    def test_a_wrong_value_stops_with_the_file_and_key_named(self):
        for value in ("/a", ["a/b"], ["/a/../b"], ["/a/"], ["/a//b"], ["//a"], ["/a/./b"], [5], [None], ["/a\x00b"], ["/a\nb"], None):
            self.write({"attach_dirs": value})
            with self.subTest(value=value):
                with self.assertRaises(paths.ConfigError) as caught:
                    paths.attach_dirs()
                self.assertIn("attach_dirs", str(caught.exception))
                self.assertIn(self.config, str(caught.exception))

    def test_the_key_is_among_the_known_keys(self):
        self.assertIn("attach_dirs", paths.CONFIG_KEYS)


if __name__ == "__main__":
    unittest.main()
