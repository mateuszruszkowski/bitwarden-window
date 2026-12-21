"""Exercise the optional shell integration without contacting a vault."""
import json
import os
from pathlib import Path
import pty
import shutil
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(__file__).absolute().parents[1] / "lib/shell.sh"


class ShellTest(unittest.TestCase):
    def test_shell_and_child_use_installed_client_without_a_stamp(self):
        with tempfile.TemporaryDirectory(prefix="shell test ") as td:
            home = Path(td)
            bindir = home / ".local/bin"
            lib = home / ".local/lib/bw-window"
            bindir.mkdir(parents=True)
            lib.mkdir(parents=True)
            native = bindir / "bw"
            native.write_text("#!/bin/sh\nexit 42\n")
            native.chmod(0o700)
            client = bindir / "bw-window"
            client.write_text('#!/bin/sh\ntest -z "${BW_SESSION+x}" || exit 3\n'
                              'printf "<%s>\\n" "$@"\ncat\necho error >&2\nexit 17\n')
            client.chmod(0o700)
            (lib / ".bitwarden-window-public").write_text("bitwarden-window/v1\n")
            (lib / "paths.json").write_text(json.dumps({"bw": str(native), "python": sys.executable}))
            env = {"HOME": td, "PATH": f"{bindir}:/usr/bin:/bin"}
            installer = [sys.executable, "-I", SOURCE.with_name("install-shell.py")]
            subprocess.run(installer, env=env, check=True)
            for shell in ("bash", "zsh"):
                exe = shutil.which(shell)
                if not exe:
                    continue
                for command in ('bw "$@"', '/bin/sh -c \'bw "$@"\' check "$@"'):
                    with self.subTest(shell=shell, command=command):
                        script = """
set -eu
. "$HOME/.local/lib/bw-window/shell.sh"
. "$HOME/.local/lib/bw-window/shell.sh"
test "$PATH" = "$HOME/.local/lib/bw-window/bin:$HOME/.local/bin:/usr/bin:/bin"
"""
                        result = subprocess.run([exe, "-c", script + command, "check", "--global", "a * b", ""],
                                                env=env, input="example", text=True, capture_output=True, timeout=5)
                        self.assertEqual(result.returncode, 17, result.stderr)
                        self.assertEqual(result.stdout, "<cli>\n<--global>\n<a * b>\n<>\nexample")
                        self.assertEqual(result.stderr, "error\n")
            shim = lib / "bin/bw"
            alias = home / "alias"
            alias.mkdir()
            (alias / "bw").symlink_to(shim)
            missing = subprocess.run([*installer, "native-bw"], capture_output=True, text=True,
                                     env={**env, "PATH": f"{shim.parent}:{alias}"})
            self.assertEqual(missing.returncode, 1)
            self.assertEqual(missing.stdout, "")
            self.assertIn("native Bitwarden CLI", missing.stderr)
            env["PATH"] = f"{shim.parent}:{alias}:{env['PATH']}"
            selected = subprocess.check_output([*installer, "native-bw"], env=env, text=True)
            self.assertEqual(selected.strip(), str(native))
            subprocess.run(installer, env=env, check=True)
            self.assertTrue((lib / "native-bw").samefile(native))
            subprocess.run([*installer, "uninstall"], env=env, check=True)
            self.assertFalse(shim.parent.exists())
            self.assertEqual(shutil.which("bw", path=env["PATH"]), str(native))
            self.assertEqual(native.read_text(), "#!/bin/sh\nexit 42\n")

    def test_foreign_launcher_and_linked_directory_are_preserved(self):
        for linked in (False, True):
            with self.subTest(linked=linked), tempfile.TemporaryDirectory() as td:
                home = Path(td)
                directory = home / ".local/lib/bw-window/bin"
                if linked:
                    directory.parent.mkdir(parents=True)
                    directory.symlink_to(home)
                else:
                    directory.mkdir(mode=0o700, parents=True)
                other = directory / "bw"
                other.write_text("unrelated")
                installer = [sys.executable, "-I", SOURCE.with_name("install-shell.py")]
                env = {"HOME": td, "PATH": "/usr/bin:/bin"}
                check = subprocess.run([*installer, "native-bw"], env=env, text=True, capture_output=True)
                self.assertEqual(check.returncode, 1)
                self.assertIn("Nothing overwritten", check.stderr)
                subprocess.run([*installer, "uninstall"], env=env, check=True)
                self.assertEqual(other.read_text(), "unrelated")

    def test_token_scope_and_expiry(self):
        for shell in ("bash", "zsh"):
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as td:
                exe = shutil.which(shell)
                if not exe:
                    continue
                home = Path(td)
                bindir = home / ".local/bin"
                lib = home / ".local/lib/bw-window"
                bindir.mkdir(parents=True)
                lib.mkdir(parents=True)
                for file, body in [
                    (bindir / "bw-unlock", "printf '100 fixture-only'"),
                    (bindir / "bw-window", 'if [ "$1" = lock ]; then touch "$HOME/locked"; exit; fi\n'
                                           'test "$1" = _active && test "$2" = "$(cat "$HOME/stamp")"'),
                    (lib / "native-bw", 'test "$BW_SESSION" = fixture-only'),
                ]:
                    file.write_text("#!/bin/sh\n" + body + "\n")
                    file.chmod(0o700)
                master, slave = pty.openpty()
                try:
                    command = """
set -e
. "$1"
bw-unlock
echo 100 > "$HOME/stamp"
bw status
if env | grep -Eq 'fixture-only|^BW_SESSION='; then exit 3; fi
echo 101 > "$HOME/stamp"
if bw status; then exit 4; fi
test -z "${__bw_window_key+x}"
bw-unlock
bw lock
test -f "$HOME/locked"
test -z "${__bw_window_key+x}"
"""
                    check = subprocess.run([exe, "-c", command, "check", SOURCE], stdin=slave,
                                           capture_output=True, timeout=10,
                                           env={"HOME": td, "PATH": "/usr/bin:/bin"})
                    self.assertEqual(check.returncode, 0, check.stderr)
                finally:
                    os.close(slave)
                    os.close(master)


if __name__ == "__main__":
    unittest.main()
