"""Install the shell helpers, the bww shortcut and a PATH line for ~/.local/bin."""
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import sys
import tempfile

home = Path.home()
lib = home / ".local/lib/bw-window"
bin_dir = home / ".local/bin"
shortcut = bin_dir / "bww"
shim = lib / "bin/bw"
SHORTCUT = "#!/bin/sh\nexec " + shlex.quote(str(bin_dir / "bw-window")) + ' "$@"\n'
SHIM = "#!/bin/sh\nexec " + shlex.quote(str(bin_dir / "bw-window")) + ' cli "$@"\n'
PATH_LINE = 'case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) export PATH="$HOME/.local/bin:$PATH" ;; esac  # Bitwarden Window\n'


def startup_file():
    shell = Path(os.environ.get("SHELL", "")).name
    if shell == "zsh":
        return home / ".zshrc"
    if shell == "bash":
        return home / (".bash_profile" if sys.platform == "darwin" else ".bashrc")
    return None


def owned_launcher(path, script):
    return not path.is_symlink() and path.is_file() and path.read_bytes() == script.encode()


def check_shim():
    if not os.path.lexists(shim.parent):
        return
    meta = shim.parent.lstat()
    if (not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077
            or any(entry != shim or not owned_launcher(entry, SHIM) for entry in shim.parent.iterdir())):
        raise SystemExit(f"Unexpected directory permissions or files at {shim.parent}. Nothing overwritten.")


def native_bw():
    # A sourced shell puts our launcher first. Skip aliases of it too.
    for directory in os.get_exec_path():
        candidate = Path(directory) / "bw"
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            continue
        if shim.exists() and candidate.samefile(shim):
            continue
        if sys.platform == "darwin" and not candidate.is_absolute():
            break
        return candidate.absolute()
    raise SystemExit("Put the native Bitwarden CLI (bw) on PATH.")


def uninstall():
    if owned_launcher(shortcut, SHORTCUT):
        shortcut.unlink()
    if not shim.parent.is_symlink() and owned_launcher(shim, SHIM):
        shim.unlink()
        if not any(shim.parent.iterdir()):
            shim.parent.rmdir()
    rc = startup_file()
    if rc and rc.is_file() and PATH_LINE in (text := rc.read_text()):
        rc.write_text(text.replace(PATH_LINE, ""))


if sys.argv[1:] == ["uninstall"]:
    uninstall()
    raise SystemExit
check_shim()
if sys.argv[1:] == ["native-bw"]:
    print(native_bw())
    raise SystemExit
settings = json.loads((lib / "paths.json").read_text())
if (lib / ".bitwarden-window-public").read_text().strip() != "bitwarden-window/v1":
    raise SystemExit("The public broker is not installed.")
source = Path(__file__).parent
with tempfile.TemporaryDirectory(dir=lib) as tmp:
    stage = Path(tmp)
    shim.parent.mkdir(mode=0o700, exist_ok=True)
    (stage / "bw").write_text(SHIM)
    (stage / "bw").chmod(0o700)
    os.replace(stage / "bw", shim)
    for name in ("auth.py", "shell.sh", "upgrade.py"):
        shutil.copyfile(source / name, stage / name)
        os.chmod(stage / name, 0o600)
        os.replace(stage / name, lib / name)
    (stage / "native-bw").symlink_to(settings["bw"])
    os.replace(stage / "native-bw", lib / "native-bw")
with tempfile.NamedTemporaryFile(mode="w", dir=bin_dir, delete=False) as launcher:
    launcher.write("#!/bin/sh\nexec " + shlex.quote(settings["python"]) + " -I " +
                   shlex.quote(str(lib / "auth.py")) + ' "$@"\n')
    os.fchmod(launcher.fileno(), 0o700)
os.replace(launcher.name, bin_dir / "bw-unlock")

if os.path.lexists(shortcut) and not owned_launcher(shortcut, SHORTCUT):
    print(f"Kept the existing {shortcut}; use bw-window instead of bww.")
else:
    with tempfile.NamedTemporaryFile(mode="w", dir=bin_dir, delete=False) as launcher:
        launcher.write(SHORTCUT)
        os.fchmod(launcher.fileno(), 0o700)
    os.replace(launcher.name, shortcut)
if str(bin_dir) not in os.environ.get("PATH", "").split(":"):
    rc = startup_file()
    if rc is None:
        print(f"Add {bin_dir} to PATH in your shell to run bw-window and bww by name.")
    elif PATH_LINE not in (rc.read_text() if rc.is_file() else ""):
        with open(rc, "a") as profile:
            profile.write(PATH_LINE)
        print(f"Added {bin_dir} to PATH in {rc}. Open a new terminal to run bw-window and bww by name.")
