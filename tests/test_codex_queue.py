"""Isolated queue transport tests. Never invoke a live Codex instance."""

import os
import contextlib
import io
import subprocess
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tabus.codex_queue import current_thread, thread_id, capture_current_thread

THREAD = "01a05ed9-0b43-7e41-a3d9-0cdd8361abff"
OTHER = "01a05ed9-0b43-7e41-a3d9-0cdd8361abfe"
SUBMISSION = "01a13a44-2229-7ed0-9539-29b1c95faddb"


class ThreadIdTests(unittest.TestCase):
    def test_uuid_only(self):
        for bad in (None, "ivy", "--last", THREAD.upper(), THREAD + "\n"):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                thread_id(bad)

    def test_current_thread_does_not_use_iterm_or_root_session(self):
        self.assertEqual(current_thread({"CODEX_THREAD_ID": THREAD,
            "CODEX_SESSION_ID": OTHER, "ITERM_SESSION_ID": "stale"}), THREAD)
        with self.assertRaises(ValueError):
            current_thread({"CODEX_SESSION_ID": THREAD})


class CaptureTests(unittest.TestCase):
    def probe(self, args=None, owner=501, executable=None, changed=False):
        binary = "/users/test/.codex/packages/standalone/releases/0.162.1/bin/codex"
        daemon = (owner, 10, 20, 0, "??", args or [binary, "app-server", "--listen",
            "unix://", "--analytics-default-enabled", "--managed-daemon"])
        rows = {30: (501, 20, 30, 0, "??", ["python"]), 20: daemon}
        reads = []
        def inspect(pid):
            reads.append(pid)
            if changed and reads.count(20) > 1:
                return None
            return rows.get(pid)
        with patch.dict(os.environ, {"CODEX_THREAD_ID": THREAD}), \
             patch("os.getpid", return_value=30), patch("os.getuid", return_value=501), \
             patch("os.getsid", side_effect=lambda p: 30 if p in (0, 30) else 20), \
             patch("pwd.getpwuid", return_value=SimpleNamespace(pw_dir="/users/test")), \
             patch("tabus.terminal_frontend.process_info", side_effect=inspect), \
             patch("tabus.terminal_frontend.native_executable", return_value=executable or binary):
            return capture_current_thread()

    def test_managed_daemon_uses_thread_not_parent_tty(self):
        self.assertEqual(self.probe(), THREAD)

    def test_other_user_binary_or_changed_process_rejected(self):
        self.assertIsNone(self.probe(owner=502))
        self.assertIsNone(self.probe(executable="/tmp/codex"))
        self.assertIsNone(self.probe(changed=True))

    def test_unknown_server_modes_rejected(self):
        for args in (["codex", "app-server"], ["codex", "exec"],
                     ["codex", "app-server", "--listen", "ws://127.0.0.1:4500",
                      "--analytics-default-enabled", "--managed-daemon"]):
            self.assertIsNone(self.probe(args=args))


class DoorbellTests(unittest.TestCase):
    def test_codex_route_is_left_to_the_reconcile_round(self):
        from tabus import doorbell
        with patch.object(doorbell, "unread_senders", return_value=[{"sender":"kai", "count":1}]), \
             patch.object(doorbell, "route_for", return_value=("codex-queue", THREAD, True)), \
             patch.object(doorbell, "send_to_iterm_session") as iterm, \
             patch.object(doorbell, "send_to_tmux_pane") as tmux:
            self.assertEqual(doorbell.deliver_doorbell("ivy", 1, "ivy:42"),
                             ("COALESCED", "codex-queue", 0))
            iterm.assert_not_called()
            tmux.assert_not_called()

    def test_queue_acceptance_suppresses_but_unknown_does_not(self):
        from tabus.doorbell_poll import SUPPRESSING
        self.assertIn("QUEUED", SUPPRESSING)
        self.assertNotIn("UNKNOWN", SUPPRESSING)


class RegistrationTests(unittest.TestCase):
    def invoke(self, capture=THREAD, terminal=(None, None), **overrides):
        from tabus import cli
        args = dict(node="ivy", kind="codex", codex_queue=True, auto_enter="on",
                    program=None, take_route=False)
        args.update(overrides)
        with patch.object(cli, "_user_email", return_value=None), \
             patch.object(cli, "_nodekey", return_value=SimpleNamespace(public_key_b58=lambda _: "public")), \
             patch.object(cli, "_node_key_path", return_value="unused"), \
             patch.object(cli, "_capture_route", return_value=terminal), \
             patch.object(cli, "_host_id", return_value="host-a"), \
             patch("tabus.codex_queue.capture_current_thread", return_value=capture), \
             patch.object(cli, "call", return_value=(200, {"ok":True, "auto_enter":args["auto_enter"] == "on",
                  "msg":"registered ivy route=codex-queue"})) as call, \
             contextlib.redirect_stdout(io.StringIO()):
            try:
                cli.fn_register(SimpleNamespace(**args))
            except SystemExit as exc:
                return exc.code, call
            return 0, call

    def test_explicit_queue_registration_uses_thread_target(self):
        code, call = self.invoke()
        self.assertEqual(code, 0)
        payload = call.call_args.args[2]
        self.assertEqual(payload["adapter"], "codex-queue")
        self.assertEqual(payload["target"], THREAD)
        self.assertIs(payload["auto_enter"], True)
        self.assertEqual(payload["host_id"], "host-a")

    def test_invalid_combinations_never_send_registration(self):
        for overrides in ({"kind":"claude"}, {"auto_enter":"off"},
                          {"auto_enter":None}, {"program":""}, {"take_route":True}):
            code, call = self.invoke(**overrides)
            self.assertEqual(code, 2)
            call.assert_not_called()

    def test_kind_is_required_by_parser(self):
        from tabus.cli import build_parser
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            build_parser().parse_args(["register", "--node", "ivy"])
        self.assertEqual(exc.exception.code, 2)
        self.assertEqual(build_parser().parse_args(
            ["register", "--node", "ivy", "--kind", "generic"]).kind, "generic")

    def test_codex_selects_queue_automatically(self):
        code, call = self.invoke(codex_queue=False)
        self.assertEqual(code, 0)
        self.assertEqual(call.call_args.args[2]["adapter"], "codex-queue")

    def test_kind_case_does_not_change_adapter_selection(self):
        for kind in ("Codex", "CODEX", "cOdEx"):
            code, call = self.invoke(kind=kind, codex_queue=False)
            self.assertEqual(code, 0)
            self.assertEqual(call.call_args.args[2]["kind"], "codex")
            self.assertEqual(call.call_args.args[2]["adapter"], "codex-queue")
        for kind in ("OpenCode", "OPENCODE", "SomeFutureCLI"):
            code, call = self.invoke(kind=kind, codex_queue=False, terminal=("tmux", "%42"))
            self.assertEqual(code, 0)
            self.assertEqual(call.call_args.args[2]["kind"], kind.casefold())
            self.assertEqual(call.call_args.args[2]["adapter"], "tmux")

    def test_automatic_fallback_preserves_terminal_target(self):
        code, call = self.invoke(codex_queue=False, capture=None, terminal=("tmux", "%42"))
        self.assertEqual(code, 0)
        self.assertEqual(call.call_args.args[2]["adapter"], "tmux")
        self.assertEqual(call.call_args.args[2]["target"], "%42")

    def test_missing_routes_or_forced_queue_failure_send_nothing(self):
        for force in (False, True):
            code, call = self.invoke(codex_queue=force, capture=None,
                                     terminal=("tmux", "%42") if force else (None, None))
            self.assertEqual(code, 2)
            call.assert_not_called()

    def test_other_kind_and_off_do_not_select_queue(self):
        for overrides in ({"kind": "claude"}, {"auto_enter": "off"}):
            code, call = self.invoke(codex_queue=False, terminal=("tmux", "%42"), **overrides)
            self.assertEqual(code, 0)
            self.assertEqual(call.call_args.args[2]["adapter"], "tmux")

    def test_automatic_queue_refuses_terminal_takeover(self):
        code, call = self.invoke(codex_queue=False, take_route=True)
        self.assertEqual(code, 2)
        call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
