"""Codex desktop host registration and the libproc process row."""

import ctypes
import os
import platform
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from tabus import codex_queue, route_capture, terminal_frontend as tf  # noqa: E402
from tabus.codex_queue import capture_current_thread  # noqa: E402

THREAD = "01a05d8c-de07-7981-aa59-d6ab3eb76787"
SERVER = codex_queue.DESKTOP_CODEX
HELPER = ("/Applications/ChatGPT.app/Contents/Frameworks/Codex Framework.framework/Versions/"
          "158.0.8127.89/Helpers/Codex (Aperitif).app/Contents/MacOS/Codex (Aperitif)")
APP = codex_queue.DESKTOP_APP
SERVER_ARGS = [SERVER, "-c", "features.code_mode_host=true", "app-server",
               "--analytics-default-enabled", "-c", "plugins.x.enabled=true"]


def ps_row(pid):
    out = subprocess.run(["ps", "-p", str(pid), "-o", "uid=,ppid=,pgid=,tpgid=,tty="],
                         capture_output=True, text=True).stdout.split()
    return (int(out[0]), int(out[1]), int(out[2]), int(out[3]), out[4]) if len(out) == 5 else None


@unittest.skipUnless(sys.platform == "darwin", "libproc")
class LiveRowTests(unittest.TestCase):
    def test_struct_size(self):
        size = ctypes.sizeof(tf._BsdInfo)
        if platform.machine() == "arm64":
            self.assertEqual(size, 136)
        self.assertEqual(size % 8, 0)

    def test_rows_match_ps(self):
        pids = [os.getpid(), os.getppid(), 1]
        ttys = subprocess.run(["ps", "-axo", "pid=,tty="], capture_output=True, text=True).stdout
        pids += [int(p) for p, t in (line.split() for line in ttys.splitlines() if line.strip())
                 if t != "??"][:3]
        checked = 0
        for pid in pids:
            want = ps_row(pid)
            if want is None:
                continue
            self.assertEqual(tf.process_row(pid), want, pid)
            checked += 1
        self.assertGreaterEqual(checked, 3)

    def test_missing_pid(self):
        self.assertIsNone(tf.process_row(2 ** 22 + 12345))

    def test_ps_blocked_and_libproc_unproved(self):
        with patch("tabus.terminal_frontend._darwin_row", return_value=tf.UNREADABLE), \
             patch("subprocess.run", side_effect=PermissionError("ps")):
            self.assertIsNone(tf.process_row(os.getpid()))

    def test_libproc_used_without_ps(self):
        want = ps_row(os.getpid())
        with patch("subprocess.run", side_effect=PermissionError("ps")):
            self.assertEqual(tf.process_row(os.getpid()), want)


class FakeLibprocTests(unittest.TestCase):
    def row(self, returned=None, pid=40, tdev=tf.NODEV, name=b"ttys004", tpgid=0):
        def proc_pidinfo(p, flavor, arg, ref, size):
            info = ctypes.cast(ref, ctypes.POINTER(tf._BsdInfo)).contents
            info.pbi_pid, info.pbi_ppid, info.pbi_uid = pid, 30, 501
            info.pbi_pgid, info.e_tdev, info.e_tpgid = 40, tdev, tpgid
            return size if returned is None else returned
        return tf._darwin_row(40, proc_pidinfo=proc_pidinfo, devname=lambda dev, mode: name)

    def test_values(self):
        self.assertEqual(self.row(), (501, 30, 40, 0, "??"))
        self.assertEqual(self.row(tdev=268435460), (501, 30, 40, 0, "ttys004"))
        self.assertEqual(self.row(tpgid=0xFFFFFFFF)[3], -1)

    def test_unproved_is_none(self):
        self.assertIs(self.row(returned=0), tf.UNREADABLE)
        self.assertIs(self.row(returned=-1), tf.UNREADABLE)
        self.assertIsNone(self.row(returned=ctypes.sizeof(tf._BsdInfo) - 8))
        self.assertIsNone(self.row(pid=41))
        self.assertIsNone(self.row(tdev=268435460, name=None))


class FallbackTests(unittest.TestCase):
    def through_process_row(self, returned=None, pid=40, tdev=tf.NODEV, name=b"ttys004"):
        real = tf._darwin_row
        calls = []

        def proc_pidinfo(p, flavor, arg, ref, size):
            info = ctypes.cast(ref, ctypes.POINTER(tf._BsdInfo)).contents
            info.pbi_pid, info.pbi_ppid, info.pbi_uid = pid, 30, 501
            info.pbi_pgid, info.e_tdev, info.e_tpgid = 40, tdev, 0
            return size if returned is None else returned

        def ps(p):
            calls.append(p)
            return (501, 30, 40, 0, "??")

        with patch("sys.platform", "darwin"), \
             patch("tabus.terminal_frontend._ps_row", side_effect=ps), \
             patch("tabus.terminal_frontend._darwin_row",
                   side_effect=lambda p: real(p, proc_pidinfo=proc_pidinfo,
                                              devname=lambda dev, mode: name)):
            result = tf.process_row(40)
        return result, calls

    def test_wrong_values_do_not_fall_back(self):
        for fake in ({"returned": ctypes.sizeof(tf._BsdInfo) - 8}, {"pid": 41},
                     {"tdev": 268435460, "name": None}):
            result, calls = self.through_process_row(**fake)
            self.assertIsNone(result, fake)
            self.assertEqual(calls, [], fake)

    def test_only_nothing_returned_falls_back(self):
        for fake in ({"returned": 0}, {"returned": -1}):
            result, calls = self.through_process_row(**fake)
            self.assertEqual(result, (501, 30, 40, 0, "??"), fake)
            self.assertEqual(calls, [40], fake)


class RouteRowTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "libproc")
    def test_route_row_does_not_need_argv(self):
        with patch("tabus.terminal_frontend.native_arguments", return_value=None):
            row = route_capture._process_row(os.getpid())
            self.assertIsNone(tf.process_info(os.getpid()))
        self.assertEqual(row, (os.getppid(), ps_row(os.getpid())[4]))

    def test_route_row_unproved(self):
        with patch("sys.platform", "darwin"), \
             patch("tabus.terminal_frontend.process_row", return_value=None):
            self.assertIsNone(route_capture._process_row(1))


class DesktopCaptureTests(unittest.TestCase):
    def probe(self, rows=None, exes=None, change=None, server_args=None):
        base_rows = {
            30: (501, 20, 30, 0, "??", ["python"]),
            20: (501, 15, 10, 0, "??", SERVER_ARGS if server_args is None else server_args),
            15: (501, 10, 10, 0, "??", [HELPER, "--type=utility"]),
            10: (501, 1, 10, 0, "??", [APP]),
        }
        base_rows.update(rows or {})
        base_exes = {20: SERVER, 15: HELPER, 10: APP}
        base_exes.update(exes or {})
        reads = {"info": [], "exe": []}

        def inspect(pid):
            reads["info"].append(pid)
            row = base_rows.get(pid)
            if change and change[0] == "info" and pid == change[1] and reads["info"].count(pid) > 1:
                return row[:4] + ("ttys001",) + row[5:]
            return row

        def executable(pid):
            reads["exe"].append(pid)
            if change and change[0] == "exe" and pid == change[1] and reads["exe"].count(pid) > 1:
                return "/tmp/other"
            return base_exes.get(pid)

        with patch.dict(os.environ, {"CODEX_THREAD_ID": THREAD}), \
             patch("os.getpid", return_value=30), patch("os.getuid", return_value=501), \
             patch("os.getsid", side_effect=lambda p: 30 if p in (0, 30) else 1), \
             patch("pwd.getpwuid", return_value=SimpleNamespace(pw_dir="/users/test")), \
             patch("tabus.terminal_frontend.process_info", side_effect=inspect), \
             patch("tabus.terminal_frontend.native_executable", side_effect=executable):
            return capture_current_thread()

    def test_desktop_accepted(self):
        self.assertEqual(self.probe(), THREAD)
        self.assertEqual(self.probe(server_args=[SERVER, "app-server"]), THREAD)

    def test_helper_path_rejected(self):
        root = "/Applications/ChatGPT.app/Contents/Frameworks/"
        for helper in (
            HELPER.replace("Codex (Aperitif).app/Contents/MacOS/Codex (Aperitif)",
                           "Codex (Aperitif Renderer).app/Contents/MacOS/Codex (Aperitif Renderer)"),
            HELPER.replace("Helpers/Codex (Aperitif).app/Contents/MacOS/Codex (Aperitif)",
                           "Helpers/browser_crashpad_handler"),
            HELPER.replace("Codex Framework.framework", "Codex Framework.framework2"),
            HELPER.replace("158.0.8127.89", "158 0"),
            HELPER.replace("158.0.8127.89", "v158"),
            HELPER.replace("158.0.8127.89", "158/extra"),
            HELPER.replace("158.0.8127.89", "Current"),
            root + "Other.app/Contents/MacOS/Codex (Aperitif)",
            "/opt/Applications/ChatGPT.app/Contents/Frameworks/Codex Framework.framework/"
            "Versions/158.0.8127.89/Helpers/Codex (Aperitif).app/Contents/MacOS/Codex (Aperitif)",
            None,
        ):
            self.assertIsNone(self.probe(exes={15: helper}), helper)

    def test_app_and_links_rejected(self):
        self.assertIsNone(self.probe(exes={10: "/Applications/Other.app/Contents/MacOS/ChatGPT"}))
        self.assertIsNone(self.probe(rows={10: (501, 99, 10, 0, "??", [APP])}))
        self.assertIsNone(self.probe(rows={15: (501, 12, 10, 0, "??", ["x"])}))
        self.assertIsNone(self.probe(rows={15: None}))
        self.assertIsNone(self.probe(rows={15: (502, 10, 10, 0, "??", ["x"])}))
        self.assertIsNone(self.probe(rows={10: (501, 1, 10, 0, "ttys001", [APP])}))

    def test_server_rejected(self):
        self.assertIsNone(self.probe(exes={20: "/opt/Applications/ChatGPT.app/Contents/"
                                       "Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"}))
        for args in ([SERVER, "exec"], [SERVER, "-c"], [SERVER, "-c", "", "app-server"],
                     [SERVER, "--x", "app-server"], ["/tmp/notcodex", "app-server"], []):
            self.assertIsNone(self.probe(server_args=args), args)

    def test_second_read_changes_rejected(self):
        for kind in ("info", "exe"):
            for pid in (20, 15, 10):
                self.assertIsNone(self.probe(change=(kind, pid)), (kind, pid))


if __name__ == "__main__":
    unittest.main()
