"""Synthetic CLI, socket, and descriptor tests. No installed profile is read."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import unittest
from unittest.mock import patch

fixtures = runpy.run_path(str(Path(__file__).with_name("test_core.py")))
TOKEN = fixtures["TOKEN"].decode()

CLIENT = """
import os, socket, sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, str(Path.cwd() / ".local/lib/bw-window"))
with patch("pwd.getpwuid", return_value=SimpleNamespace(pw_dir=os.getcwd())):
    import core
try:
    sys.exit(core.cli_client(sys.argv[2:], "control", int(sys.argv[1]), lambda conn: None))
except core.Failure as exc:
    sys.exit(str(exc))
"""

FAKE = """#!/usr/bin/python3 -I
import json, os, sys, time
from pathlib import Path
if "BW_SESSION" not in os.environ:
    sys.exit("local")
assert os.environ["BW_SESSION"] == "fixture-session"
assert all("fixture-session" not in arg for arg in sys.argv)
assert "NODE_OPTIONS" not in os.environ and "BW_PASSWORD" not in os.environ
assert sys.argv[1] == "--nointeraction"
if sys.argv[2:] == ["status"]:
    print(json.dumps(dict(status="unlocked", serverUrl=None, userId="fixture-id")))
    sys.exit()
assert Path.cwd() == Path(os.environ["HOME"])
Path("executed").touch()
if sys.argv[2:] == ["--raw", "create", "item"]:
    sys.stdout.buffer.write(sys.stdin.buffer.read())
    print("diagnostic", file=sys.stderr)
    sys.exit(17)
time.sleep(30)
"""


class TestCLI(fixtures["Fixture"]):
    def setUp(self):
        super().setUp()
        self.bw.write_text(FAKE)
        self.configure(allow_full_cli=True)
        self.user = self.principal()
        self.window = self.core.Window(self.core.now())

    def test_strict_opt_in(self):
        self.configure()
        self.assertFalse(self.core.settings().allow_full_cli)
        for value in (1, "true", None, [], {}):
            self.configure(allow_full_cli=value)
            with self.assertRaisesRegex(self.core.Failure, "^config$"):
                self.core.settings()
        self.config.write_text('{"allow_full_cli":false,"allow_full_cli":true}')
        with self.assertRaisesRegex(self.core.Failure, "^config$"):
            self.core.settings()

    def test_grant_must_exist_at_unlock_and_request(self):
        self.configure()
        disabled = self.principal()
        with self.assertRaisesRegex(self.core.Failure, "^auth$"):
            self.core.account(TOKEN, self.user)
        self.configure(allow_full_cli=True)
        with self.assertRaisesRegex(self.core.Failure, "^cli_disabled$"):
            self.core.serve_cli(None, TOKEN, disabled, self.window)
        self.window.deadline = 0
        with self.assertRaisesRegex(self.core.Failure, "^expired$"):
            self.core.serve_cli(None, TOKEN, self.user, self.window)

    def test_untrusted_requests_rejected_by_broker(self):
        for args in (["--raw", "login"], ["unlock"], ["logout"], ["lock"], ["serve"], ["config"],
                     ["get", "--session", "override"], ["--session=override", "get"],
                     ["import", "--passwordenv=BW_SESSION"], ["send", "receive", "--passwordenv"],
                     ["get", "bad\0arg"], ["sync", 1], [], "sync", ["/bin/sh"]):
            with self.subTest(args=args), self.assertRaisesRegex(self.core.Failure, "^cli_request$"):
                self.core.cli_request(None, json.dumps([args, "/"]).encode() + b"\n")
        for cmd in "status sync list get create edit delete archive restore move share confirm import export send receive".split():
            self.assertTrue(self.core.broker_command(["--response", "--pretty", cmd]))

    def test_local_execution_never_uses_broker_for_explicit_sessions_or_native_commands(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(os, "execv", side_effect=SystemExit) as execute:
            for args in (["login"], ["serve"], ["unlock"], ["get", "--session=other"], ["status"]):
                if args == ["status"]:
                    os.environ["BW_SESSION"] = "explicit"
                with self.assertRaises(SystemExit):
                    self.core.cli_client(args, None, None, None)
                execute.assert_called_with(str(self.bw), [str(self.bw), *args])
            del os.environ["BW_SESSION"]
            for name in ("BITWARDENCLI_APPDATA_DIR", "XDG_CONFIG_HOME"):
                with patch.dict(os.environ, {name: "/another-profile"}), self.assertRaises(SystemExit):
                    self.core.cli_client(["edit", "item"], None, None, None)
                execute.assert_called_with(str(self.bw), [str(self.bw), "edit", "item"])
            self.configure()
            with self.assertRaises(SystemExit):
                self.core.cli_client(["list"], None, None, None)

    def test_incomplete_fd_set_rejected_before_account_check(self):
        client, server = socket.socketpair()
        with client, server, open(os.devnull, "rb") as source, patch.object(self.core, "account") as account:
            socket.send_fds(client, [b'[["sync"],"/"]\n'], [source.fileno()])
            with self.assertRaisesRegex(self.core.Failure, "^cli_request$"):
                self.core.serve_cli(server, TOKEN, self.user, self.window)
            account.assert_not_called()

    def test_disconnect_before_execution_does_not_start_command(self):
        client, server = socket.socketpair()
        with client, server, open(os.devnull, "rb+") as source:
            socket.send_fds(client, [b'[["sync"],"/"]\n'], [source.fileno()] * 3)
            with patch.object(self.core, "account", side_effect=lambda *args: client.close()), \
                    patch.object(self.core, "run_cli") as run:
                with self.assertRaisesRegex(self.core.Failure, "^cli_request$"):
                    self.core.serve_cli(server, TOKEN, self.user, self.window)
                run.assert_not_called()

    def invoke(self, args, data=b"", kind=socket.SOCK_STREAM, preflight=None):
        def serve():
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(5)
                self.assertEqual(conn.recv(4), b"cli\n")
                if preflight is not None:
                    conn.sendall(preflight)
                    return
                try:
                    self.core.serve_cli(conn, TOKEN, self.user, self.window)
                except self.core.Failure as exc:
                    conn.sendall(str(exc).encode())

        with socket.socket(socket.AF_UNIX, kind) as listener, ThreadPoolExecutor(1) as pool:
            path = self.home / "control"
            path.unlink(missing_ok=True)
            listener.bind(str(path))
            listener.settimeout(5)
            listener.listen()
            job = pool.submit(serve)
            result = subprocess.run([sys.executable, "-I", "-c", CLIENT, str(int(kind)), *args],
                                    input=data, capture_output=True, timeout=10, cwd=self.home,
                                    env={"NODE_OPTIONS": "untrusted", "BW_PASSWORD": "untrusted"})
            job.result()
            return result

    def test_pipes_cwd_environment_and_nonzero_exit(self):
        kinds = [socket.SOCK_STREAM]
        if sys.platform == "linux":
            kinds.append(socket.SOCK_SEQPACKET)
        for kind in kinds:
            data = b"\x00synthetic\xff\n" * 16384
            result = self.invoke(["--raw", "create", "item"], data, kind)
            self.assertEqual(result.stderr, b"diagnostic\n")
            self.assertEqual(result.stdout, data)
            self.assertEqual(result.returncode, 17)

    def test_no_retry_after_ready_or_ambiguous_response(self):
        for response, error in ((b"closed", b"local"), (b"cli_disabled", b"local"),
                                (b"busy", b"busy"), (b"ready\n", b"service")):
            result = self.invoke(["delete", "item"], preflight=response)
            self.assertEqual(result.stderr.strip(), error)

    def test_expiry_during_account_check_never_launches_command(self):
        def expire(*args):
            self.window.deadline = 0

        with patch.object(self.core, "account", side_effect=expire):
            result = self.invoke(["sync"])
        self.assertEqual(result.stderr, b"expired\n")
        self.assertFalse((self.home / "executed").exists())

    def test_timeout_stops_blocked_command(self):
        with patch.object(self.core, "CLI_TIMEOUT", 1):
            result = self.invoke(["sync"])
        self.assertTrue((self.home / "executed").exists())
        self.assertEqual(result.stderr, b"cli_timeout\n")

    def test_running_command_follows_confirmed_extension(self):
        deadline = self.window.deadline
        clock = deadline - 1

        def extend(*args):
            nonlocal clock
            if clock < deadline:
                self.window.extend(TOKEN, self.user, b"720", lambda _: None)
                clock = deadline + 1
            return ([], [], [])

        with patch.object(self.core, "now", side_effect=lambda: clock), \
                patch.object(self.core, "account", return_value=self.user), \
                patch.object(self.core.select, "select", side_effect=extend), \
                patch.object(self.core.subprocess, "Popen") as launch:
            child = launch.return_value.__enter__.return_value
            child.poll.side_effect = [None, None, 0, 0]
            child.returncode = 0
            self.assertEqual(self.core.run_cli(None, TOKEN, self.window, ["sync"], "/", (0, 1, 2)), 0)
            child.kill.assert_not_called()


if __name__ == "__main__":
    unittest.main()
