"""Shared operations for a time-limited local Bitwarden CLI session."""

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import pwd
import re
import select
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import NamedTuple
from urllib.parse import urlsplit

HOME_DIR = Path(pwd.getpwuid(os.getuid()).pw_dir)
RUNTIME_DIR = Path("/run/user") / str(os.getuid()) / "bw-window"
WINDOW_SECONDS = 12 * 3600
MAX_WINDOW_SECONDS = 84 * 3600
# Keep the broker protocol in minutes, including the original short extensions.
HOUR_ALIASES = {f"{hours}h": str(hours * 60) for hours in (12, 24, 72)}
EXTENSION_SECONDS = {m.encode(): int(m) * 60 for m in ("15", "30", "60", *HOUR_ALIASES.values())}
US_SERVER = "https://vault.bitwarden.com"
# Bitwarden accepts about 3.6 KiB of plaintext in one encrypted password field.
SECRET_LIMIT = 3072
# UTF-8 byte limits of one `save` request. JSON escaping at most doubles them.
LOGIN_LIMITS = {"name": 256, "secret": SECRET_LIMIT, "username": 256, "uri": 2048, "notes": 4096}
REQUEST_LIMIT = 32768
CLI_TIMEOUT = 180
CLI_COMMANDS = frozenset("status sync list get create edit delete archive restore move share confirm "
                         "import export send receive".split())
CLI_FLAGS = {"--pretty", "--raw", "--response", "--cleanexit", "--quiet", "--nointeraction"}
LOOKUP_LIMIT = 32768
ITEM_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
# Keyring entries are generic passwords of this service, one account per configured item name.
KEYRING_SERVICE = "bitwarden-window"
# Two hex digits per byte must stay well within one `security -i` input line.
KEYRING_SECRET_LIMIT = 1024
KEYRING_STATUS = ("synced", "missing", "duplicate", "unsupported", "keyring", "vault")
MESSAGES = {
    "closed": "Bitwarden window closed or session unavailable.",
    "expired": "The authentication window expired.",
    "busy": "A Bitwarden window is already active or starting.",
    "duration": "Choose 12h, 24h or 72h, or enter 15, 30, 60, 720, 1440 or 4320 minutes.",
    "limit": "This extension would exceed 84 hours since unlock.",
    "cancelled": "Window extension cancelled.",
    "extension": "Could not confirm the window extension on this desktop.",
    "reconcile": "Recovery-note state is ambiguous. Reconcile the local escrow record and vault manually.",
    "relock": "A previous relock is unconfirmed. Run bw-window lock before unlocking again.",
    "fresh": "A fresh authentication timestamp is required.",
    "auth": "The authenticated Bitwarden account or server could not be verified.",
    "config": "Check the local Bitwarden window configuration.",
    "key": "The configured age identity could not be validated.",
    "https": "This operation requires an HTTPS Bitwarden server.",
    "conflict": "An existing vault item conflicts with the requested personal item.",
    "different": "The stored identity differs from the local identity.",
    "duplicate": "Multiple vault items match the requested name.",
    "vault": "Bitwarden could not complete the operation.",
    "verify": "The vault item could not be verified after sync.",
    "input": f"Pipe one non-empty line of printable text, at most {SECRET_LIMIT} bytes, on standard input.",
    "item": "Use a printable item name and metadata within the documented limits.",
    "usage": "Usage: bw-window save NAME [--username USER] [--uri URL] [--notes-file FILE] < SECRET",
    "path": "Use a Linux installation path containing only ASCII letters, digits, spaces, or /._+@-.",
    "service": "The local Bitwarden window service could not complete the request.",
    "unlisted": "This name is not listed in keyring_items of the local configuration.",
    "keyring": "No synced value for this name is available in the system keyring.",
    "lookup_usage": "Usage: bw-window lookup [--name] NAME | lookup --id UUID | lookup --ids NAME",
    "lookup_pipe": "Pipe the password directly to the consuming command.",
    "lookup_disabled": "Vault lookup was not enabled when this window opened.",
    "lookup_failed": "Could not sync or read the vault. Check the window and retry.",
    "lookup_auth": "The unlocked account, server or window configuration changed.",
    "missing": "No matching active login was found.",
    "restricted": "This login has no available password or requires additional approval.",
    "lookup_size": "The lookup result exceeds the response limit.",
    "cli_disabled": "Full CLI access was not enabled when this window opened.",
    "cli_request": "Invalid or unsupported Bitwarden CLI request.",
    "cli_timeout": "Bitwarden CLI timed out. Check the outcome before retrying.",
}


class Failure(Exception):
    """A fixed public error code, safe to send to the client."""


def read_file(path, limit, *, private=False):
    """Open each path component without following links, including parent directories."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    parent = os.open("/", flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as handle:
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                    or st.st_mode & (0o077 if private else 0o022) or st.st_nlink != 1):
                raise ValueError
            data = handle.read(limit + 1)
            if len(data) > limit:
                raise ValueError
            return data
    finally:
        os.close(parent)


def executable(value):
    if not isinstance(value, str) or not value.startswith("/") or ".." in Path(value).parts:
        raise ValueError
    st = os.stat(value)
    if (not stat.S_ISREG(st.st_mode) or st.st_uid not in (0, os.getuid())
            or st.st_mode & 0o022 or not os.access(value, os.X_OK)):
        raise ValueError
    return value


def configured_binaries():
    try:
        paths = json.loads(read_file(HOME_DIR / ".local/lib/bw-window/paths.json", 16384))
        bw = executable(paths["bw"])
        try:
            age = executable(paths["age_keygen"]) if paths.get("age_keygen") is not None else None
        except (ValueError, OSError):
            age = None  # A removed optional helper must never interfere with relocking.
        return bw, age, paths.get("cli_env", {})
    except (KeyError, OSError, ValueError, TypeError, RecursionError):
        raise Failure("config") from None


# The platform wrappers use these installer-selected executables unchanged.
# Defer reporting a broken installation until a native operation is requested,
# so the timer, socket client and explicit lock command remain available.
try:
    BW, AGE_KEYGEN, CLI_ENV = configured_binaries()
except Failure:
    BW = AGE_KEYGEN = None
    CLI_ENV = {}


def now():
    clock = time.CLOCK_MONOTONIC_RAW if sys.platform == "darwin" else time.CLOCK_BOOTTIME
    return time.clock_gettime(clock)


def fresh(value):
    if not value.isascii() or not value.isdecimal() or len(value) > 12:
        raise Failure("fresh")
    stamp = int(value)
    if not 0 <= now() - stamp <= 30:
        raise Failure("fresh")
    return stamp


class Window:
    def __init__(self, stamp):
        self.stamp = stamp
        self.deadline = stamp + WINDOW_SECONDS
        self.lock = threading.Lock()

    def watch(self, wait_until, retire):
        # A previous alarm can wake after an extension. Never disarm it while asking.
        try:
            while True:
                with self.lock:
                    deadline = self.deadline
                    if now() >= deadline:
                        return
                wait_until(deadline)
        finally:
            retire()

    def extend(self, token, user, minutes, confirm, notify=None):
        if minutes not in EXTENSION_SECONDS:
            raise Failure("duration")
        previous = self.deadline
        deadline = previous + EXTENSION_SECONDS[minutes]
        requested = now()
        if requested >= previous:
            raise Failure("expired")
        if deadline > self.stamp + MAX_WINDOW_SECONDS:
            raise Failure("limit")
        confirm(int(minutes))
        confirmed = now()
        if confirmed >= previous:
            raise Failure("expired")
        if confirmed - requested >= 60:
            raise Failure("cancelled")
        account(token, user)
        with self.lock:
            if now() >= previous:
                raise Failure("expired")
            if self.deadline != previous:
                raise Failure("busy")
            if notify:
                notify(deadline)
            if now() >= previous:
                raise Failure("expired")
            self.deadline = deadline
        return f"extended {deadline}"


def extend_client(args, request):
    if len(args) != 1:
        raise Failure("duration")
    minutes = HOUR_ALIASES.get(args[0], args[0]).encode()
    if minutes not in EXTENSION_SECONDS:
        raise Failure("duration")
    reply = request(b"extend " + minutes)
    prefix, _, value = reply.partition(" ")
    if prefix != "extended" or not value.isascii() or not value.isdecimal():
        raise Failure("extension")
    remaining = int(value) - now()
    if remaining <= 0:
        raise Failure("expired")
    print(f"Bitwarden window extended; {int(remaining)} seconds remaining.")


def check_shell_window(stamp, request):
    if not stamp.isascii() or not stamp.isdecimal() or len(stamp) > 12:
        raise Failure("closed")
    response = request(f"active {stamp}".encode())
    if not response.isascii() or not response.isdecimal() or now() >= int(response):
        raise Failure("closed")


def confirm_extension(command, env):
    try:
        result = subprocess.run(command, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise Failure("cancelled") from None
    except OSError:
        raise Failure("extension") from None
    if sys.platform == "darwin":
        if result.returncode == 0 and result.stdout == b"extend\n":
            return
        if result.returncode == 0 and result.stdout == b"cancel\n":
            raise Failure("cancelled")
    elif result.returncode == 0:
        return
    elif result.returncode == 1:
        raise Failure("cancelled")
    raise Failure("extension")


class Settings(NamedTuple):
    server: str | None
    identity: Path | None
    title: str | None
    keyring: tuple = ()
    allow_lookup: bool = False
    allow_full_cli: bool = False


def server_url(value):
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError
    parts = urlsplit(value)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.password is not None or "?" in value or "#" in value or "\\" in value):
        raise ValueError
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    port = parts.port
    if port is not None and port != (443 if parts.scheme == "https" else 80):
        host += f":{port}"
    return f"{parts.scheme}://{host}" + parts.path.rstrip("/")


def keyring_names(value):
    # Names also appear inside a quoted `security -i` argument and as secret-tool attributes.
    if not isinstance(value, list) or len(value) > 32:
        raise ValueError
    names = []
    for name in value:
        if (not isinstance(name, str) or not 0 < len(name) <= 128 or not name.isprintable()
                or name.strip() != name or name.startswith("-") or '"' in name or "\\" in name
                or name in names):
            raise ValueError
        names.append(name)
    return tuple(names)


def settings():
    def unique_keys(pairs):
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError
        return values

    path = HOME_DIR / ".config/bw-window/config.json"
    try:
        try:
            values = json.loads(read_file(path, 16384), object_pairs_hook=unique_keys)
        except FileNotFoundError:
            values = {}
        if not isinstance(values, dict) or values.keys() - {"server_url", "identity_file", "note_title",
                                                             "keyring_items", "allow_lookup", "allow_full_cli"}:
            raise ValueError
        allow_lookup = values.get("allow_lookup", False)
        allow_full_cli = values.get("allow_full_cli", False)
        if not isinstance(allow_lookup, bool) or not isinstance(allow_full_cli, bool):
            raise ValueError
        server = server_url(values["server_url"]) if "server_url" in values else None
        if server is not None and not server.startswith("https://"):
            raise ValueError
        identity = values.get("identity_file")
        if identity is not None:
            identity = HOME_DIR / identity[2:] if identity.startswith("~/") else Path(identity)
            if not identity.is_absolute() or ".." in identity.parts:
                raise ValueError
        title = values.get("note_title")
        if title is not None and (not isinstance(title, str) or not title or len(title) > 256
                                  or not title.isprintable() or title.strip() != title or title.startswith("-")):
            raise ValueError
        return Settings(server, identity, title, keyring_names(values.get("keyring_items", [])),
                        allow_lookup, allow_full_cli)
    except (AttributeError, TypeError, ValueError, OSError, RecursionError):
        raise Failure("config") from None


def bw_env(token=None):
    path = os.pathsep.join([str(Path(BW).parent), "/usr/bin", "/bin"]) if BW else "/usr/bin:/bin"
    env = {**CLI_ENV, "HOME": str(HOME_DIR), "PATH": path, "LANG": "C.UTF-8"}
    if token is not None:
        env["BW_SESSION"] = token
    return env


def native(token, *args, data=b"", as_json=False):
    if BW is None:
        raise Failure("config")
    try:
        result = subprocess.run([BW, "--nointeraction", *args], input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=bw_env(token), timeout=45)
        if result.returncode and args == ("lock",) and token is None:
            # On a fresh installation bw rejects lock with "unauthenticated".
            # Only this state proves there is no CLI account to relock.
            state = native(None, "status", as_json=True)
            if isinstance(state, dict) and state.get("status") == "unauthenticated":
                return None
        result.check_returncode()
        return json.loads(result.stdout) if as_json else None
    except (ValueError, OSError, RecursionError, subprocess.SubprocessError):
        raise Failure("vault") from None


class Account(str):
    """Preserve the user ID interface and bind escrow consent to this window's configuration."""

    def __new__(cls, value, server, configuration):
        result = super().__new__(cls, value)
        result.server = server
        result.configuration = configuration
        return result


def account(token, expected=None):
    configuration = settings()
    state = native(token, "status", as_json=True)
    if not isinstance(state, dict) or "serverUrl" not in state:
        raise Failure("auth")
    try:
        server = US_SERVER if state["serverUrl"] is None else server_url(state["serverUrl"])
    except ValueError:
        raise Failure("auth") from None
    user = state.get("userId")
    if (state.get("status") != "unlocked"
            or (configuration.server is not None and server != configuration.server)
            or not isinstance(user, str) or not user
            or (expected is not None and user != expected)
            or (isinstance(expected, Account) and (configuration != expected.configuration
                                                   or server != expected.server))):
        raise Failure("auth")
    return Account(user, server, configuration)


def cli_command(args):
    return next((arg for arg in args if arg not in CLI_FLAGS), None)


def explicit_session(args):
    if "BW_SESSION" in os.environ or any(arg.partition("=")[0] == "--session" for arg in args):
        return True
    for key in ("BITWARDENCLI_APPDATA_DIR", "XDG_CONFIG_HOME"):
        default = str(HOME_DIR / ".config") if key == "XDG_CONFIG_HOME" else None
        if key in os.environ and os.environ[key] != CLI_ENV.get(key, default):
            return True
    return False


def broker_command(args):
    # Never let the client select a session or read the native child's environment.
    return (cli_command(args) in CLI_COMMANDS
            and not any(arg.partition("=")[0] in ("--session", "--passwordenv") for arg in args))


def cli_reply(conn):
    # The handshake ends with a newline. Existing platform errors end at EOF.
    reply = bytearray()
    while len(reply) < 64 and not reply.endswith(b"\n"):
        chunk = conn.recv(64 - len(reply))
        if not chunk:
            break
        reply.extend(chunk)
    return reply.decode("ascii").removesuffix("\n")


def cli_client(args, socket_path, socket_type, same_user):
    """Run native-only commands locally. Never retry a submitted vault command."""
    def local():
        if not BW:
            raise Failure("config")
        os.execv(BW, [BW, *args])

    try:
        if explicit_session(args) or not broker_command(args) or not settings().allow_full_cli:
            return local()
        with socket.socket(socket.AF_UNIX, socket_type) as client:
            client.settimeout(240)
            try:
                client.connect(str(socket_path))
            except (FileNotFoundError, ConnectionRefusedError):
                return local()
            same_user(client)
            client.sendall(b"cli\n")
            reply = cli_reply(client)
            if reply in ("closed", "cli_disabled"):
                return local()
            if reply != "ready":
                raise Failure(reply if reply in MESSAGES else "service")
            # A closed standard descriptor could have been reused for this socket.
            if client.fileno() <= 2:
                raise Failure("cli_request")
            data = json.dumps([args, os.getcwd()]).encode() + b"\n"
            if len(data) > REQUEST_LIMIT:
                raise Failure("cli_request")
            sent = socket.send_fds(client, [data], [0, 1, 2])
            if sent != len(data):
                if not sent or socket_type != socket.SOCK_STREAM:
                    raise Failure("service")
                client.sendall(data[sent:])
            reply = cli_reply(client)
            if not re.fullmatch(r"exit [0-9]{1,3}", reply) or int(reply[5:]) > 255:
                raise Failure(reply if reply in MESSAGES else "service")
            return int(reply[5:])
    except (OSError, ValueError):
        raise Failure("service") from None


def cli_request(conn, data):
    # A stream may split the record after SCM_RIGHTS. JSON escapes embedded newlines.
    deadline = now() + 5
    while not data.endswith(b"\n"):
        remaining = deadline - now()
        if remaining <= 0 or len(data) >= REQUEST_LIMIT or conn.type != socket.SOCK_STREAM:
            raise Failure("cli_request")
        conn.settimeout(remaining)
        chunk = conn.recv(REQUEST_LIMIT - len(data))
        if not chunk:
            raise Failure("cli_request")
        data += chunk
    record = json.loads(data.decode("ascii"))
    if not isinstance(record, list) or len(record) != 2:
        raise Failure("cli_request")
    args, cwd = record
    if (not isinstance(args, list) or not isinstance(cwd, str) or not os.path.isabs(cwd)
            or any(not isinstance(arg, str) or "\0" in arg for arg in [cwd, *args])
            or not broker_command(args)):
        raise Failure("cli_request")
    return args, cwd


def run_cli(conn, token, window, args, cwd, fds):
    deadline = now() + CLI_TIMEOUT
    if now() >= window.deadline:
        raise Failure("expired")
    with subprocess.Popen([BW, "--nointeraction", *args], env=bw_env(token), cwd=cwd,
                          stdin=fds[0], stdout=fds[1], stderr=fds[2]) as child:
        try:
            while child.poll() is None:
                remaining = min(deadline, window.deadline) - now()
                if remaining <= 0:
                    raise Failure("expired" if now() >= window.deadline else "cli_timeout")
                # The client sends nothing after its request. Stop even a blocked
                # stdin reader if the caller exits or cancels the command.
                if select.select([conn], [], [], min(0.1, remaining))[0]:
                    raise Failure("cli_request")
            if now() >= window.deadline:
                raise Failure("expired")
            return child.returncode if child.returncode >= 0 else 128 - child.returncode
        finally:
            if child.poll() is None:
                child.kill()


cli_slots = threading.BoundedSemaphore(8)


def start_cli(conn, token, user, window, retire):
    """Keep the broker responsive when a pipeline waits for another CLI client."""
    if not cli_slots.acquire(blocking=False):
        raise Failure("busy")

    def handle(client):
        try:
            with client:
                try:
                    serve_cli(client, token, user, window)
                except Failure as exc:
                    try:
                        client.sendall(str(exc).encode())
                    except OSError:
                        pass
                    if str(exc) in ("auth", "expired", "vault"):
                        retire(1)
        finally:
            cli_slots.release()

    try:
        client = conn.dup()
        try:
            threading.Thread(target=handle, args=(client,), daemon=True).start()
        except RuntimeError:
            client.close()
            raise
    except (OSError, RuntimeError):
        cli_slots.release()
        raise Failure("busy") from None


def serve_cli(conn, token, user, window):
    if not isinstance(user, Account) or not user.configuration.allow_full_cli:
        raise Failure("cli_disabled")
    if not user.server.startswith("https://"):
        raise Failure("https")
    if now() >= window.deadline:
        raise Failure("expired")
    fds = []
    try:
        conn.settimeout(5)
        conn.sendall(b"ready\n")
        data, fds, flags, _ = socket.recv_fds(conn, REQUEST_LIMIT, 3)
        if len(fds) != 3 or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
            raise Failure("cli_request")
        args, cwd = cli_request(conn, data)
        if now() >= window.deadline:
            raise Failure("expired")
        account(token, user)
        if select.select([conn], [], [], 0)[0]:
            raise Failure("cli_request")
        code = run_cli(conn, token, window, args, cwd, fds)
        conn.sendall(f"exit {code}\n".encode())
    except (OSError, ValueError, RecursionError):
        raise Failure("cli_request") from None
    finally:
        for fd in fds:
            os.close(fd)


def read_identity(identity):
    if AGE_KEYGEN is None:
        raise Failure("key")
    try:
        data = read_file(identity, 8192, private=True)
        lines = [line for line in data.splitlines() if line and not line.startswith(b"#")]
        if len(lines) != 1 or not re.fullmatch(rb"AGE-SECRET-KEY-1[A-Z0-9]+", lines[0]):
            raise Failure("key")
        secret = lines[0] + b"\n"
        result = subprocess.run([AGE_KEYGEN, "-y"], input=secret, capture_output=True,
                                timeout=5, check=True, env=bw_env())
        if not re.fullmatch(rb"age1[a-z0-9]+\n?", result.stdout):
            raise Failure("key")
        return secret.decode("ascii")
    except (OSError, ValueError, subprocess.SubprocessError):
        raise Failure("key") from None


def find_note(call, title):
    def matches(*flags):
        items = call("list", "items", "--search", title, *flags, as_json=True)
        if not isinstance(items, list) or any(not isinstance(item, dict) or
                                              not isinstance(item.get("name"), str) for item in items):
            raise Failure("vault")
        return [item for item in items if item["name"].casefold() == title.casefold()]

    active = matches()
    if len(active) > 1:
        raise Failure("duplicate")
    # Without archive entitlement bw can return the active record for --archived.
    for item in matches("--archived"):
        if (not active or not item.get("id") or item["id"] != active[0].get("id")
                or item.get("archivedDate") or item.get("deletedDate")):
            raise Failure("conflict")
    if matches("--trash"):
        raise Failure("conflict")
    return active[0] if active else None


def verify_item(item, title, secret):
    if (not isinstance(item, dict) or item.get("name") != title or item.get("type") != 2
            or item.get("organizationId") is not None or item.get("deletedDate")
            or item.get("archivedDate") or not isinstance(item.get("id"), str) or not item["id"]
            or item["id"].startswith("-") or not isinstance(item.get("notes"), str)):
        raise Failure("conflict")
    stored = [line.strip() for line in item["notes"].splitlines()
              if line.strip() and not line.lstrip().startswith("#")]
    if len(stored) != 1 or not hmac.compare_digest(stored[0].encode(), secret.strip().encode()):
        raise Failure("different")
    return item["id"]


def runtime():
    RUNTIME_DIR.mkdir(mode=0o700, exist_ok=True)
    st = RUNTIME_DIR.lstat()
    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid()
            or stat.S_IMODE(st.st_mode) != 0o700):
        raise Failure("service")


def record_verification():
    runtime()
    with tempfile.NamedTemporaryFile(mode="w", dir=RUNTIME_DIR, delete=False) as receipt:
        receipt.write(str(int(time.time())) + "\n")
    os.replace(receipt.name, RUNTIME_DIR / "obsidian-verified")


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def state_directory():
    directory = HOME_DIR
    for name in (".local", "state", "bw-window"):
        parent = directory
        directory = parent / name
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            sync_directory(parent)
        st = directory.lstat()
        forbidden = 0o077 if name == "bw-window" else 0o022
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & forbidden:
            raise Failure("service")
    return directory


def reserve(path):
    """An empty durable file is the write intent. Only one caller can acquire it."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        raise Failure("reconcile") from None
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    sync_directory(path.parent)


def known_id(path):
    try:
        value = json.loads(read_file(path, 4096, private=True))
        item_id = value["id"]
        if not isinstance(item_id, str) or not item_id:
            raise ValueError
        return item_id
    except FileNotFoundError:
        return None
    except (OSError, TypeError, ValueError, KeyError):
        raise Failure("reconcile") from None


def confirm_id(path, item_id):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as record:
        json.dump({"id": item_id}, record)
        record.flush()
        os.fsync(record.fileno())
    os.replace(record.name, path)
    sync_directory(path.parent)


def escrow(token, user):
    if not isinstance(user, Account):
        raise Failure("auth")
    principal = account(token, user)
    if not principal.server.startswith("https://"):
        raise Failure("https")
    identity = principal.configuration.identity
    title = principal.configuration.title
    if identity is None or title is None:
        raise Failure("config")
    destination = json.dumps([principal.server, str(principal), title.casefold()]).encode()
    record = state_directory() / ("escrow-" + hashlib.sha256(destination).hexdigest() + ".json")
    known = known_id(record)

    def call(*args, **kwargs):
        account(token, principal)
        return native(token, *args, **kwargs)

    call("sync")
    item = find_note(call, title)
    if known is not None and (item is None or item.get("id") != known):
        raise Failure("reconcile")
    account(token, principal)
    secret = read_identity(identity)
    if item is None:
        # A timeout, lost reply, or crash could follow a successful create.
        # Persist intent first and leave it pending until independent readback.
        reserve(record)
        try:
            account(token, principal)
        except Failure:
            # No create was issued. Only this caller owns the exclusive intent.
            record.unlink()
            sync_directory(record.parent)
            raise
        payload = {"type": 2, "name": title, "notes": secret, "secureNote": {"type": 0},
                   "organizationId": None}
        item = native(token, "create", "item", data=base64.b64encode(json.dumps(payload).encode()),
                      as_json=True)
        outcome = "created"
    else:
        outcome = "verified"
    item_id = verify_item(item, title, secret)
    if outcome == "verified" and known is None:
        reserve(record)
    call("sync")
    current = find_note(call, title)
    if current is None or verify_item(current, title, secret) != item_id:
        raise Failure("verify")
    if verify_item(call("get", "item", item_id, as_json=True), title, secret) != item_id:
        raise Failure("verify")
    account(token, principal)
    if known is None:
        confirm_id(record, item_id)
    record_verification()
    return outcome


def login_fields(values):
    """Validate one save request. Errors are fixed codes that never echo its content."""
    if not isinstance(values, dict) or values.keys() != LOGIN_LIMITS.keys():
        raise Failure("item")
    for key, limit in LOGIN_LIMITS.items():
        value = values[key]
        if value is None and key in ("username", "uri", "notes"):
            continue
        if (not isinstance(value, str) or not value
                or not all(c.isprintable() or (key == "notes" and c in "\t\n") for c in value)
                or len(value.encode()) > limit):
            raise Failure("input" if key == "secret" else "item")
    name = values["name"]
    if name.strip() != name or name.startswith("-") or " " in (values["uri"] or ""):
        raise Failure("item")
    return values


def save_request(args):
    """Client side of save. The secret is read only from piped standard input."""
    options = {"--username": "username", "--uri": "uri", "--notes-file": "notes"}
    values = dict.fromkeys(LOGIN_LIMITS)
    args = list(args)
    while args:
        arg = args.pop(0)
        if arg in options and args and values[options[arg]] is None:
            values[options[arg]] = args.pop(0)
        elif arg not in options and values["name"] is None:
            values["name"] = arg
        else:
            raise Failure("usage")
    if values["name"] is None:
        raise Failure("usage")
    if values["notes"] is not None:
        try:
            with open(values["notes"], "rb") as handle:
                values["notes"] = handle.read(LOGIN_LIMITS["notes"] + 2).decode().removesuffix("\n")
        except (OSError, ValueError):
            raise Failure("item") from None
    if sys.stdin is None or sys.stdin.isatty():
        raise Failure("input")
    # A read shorter than requested is the whole input; allow one trailing line ending.
    raw = sys.stdin.buffer.read(SECRET_LIMIT + 3)
    if len(raw) > SECRET_LIMIT + 2:
        raise Failure("input")
    try:
        values["secret"] = raw.decode().removesuffix("\n").removesuffix("\r")
    except ValueError:
        raise Failure("input") from None
    return json.dumps(login_fields(values), ensure_ascii=False).encode()


def verify_login(item, values):
    """Require the requested name and secret, and every metadata field the caller supplied."""
    if (not isinstance(item, dict) or item.get("name") != values["name"] or item.get("type") != 1
            or item.get("organizationId") is not None or item.get("deletedDate")
            or item.get("archivedDate") or not isinstance(item.get("id"), str) or not item["id"]
            or item["id"].startswith("-") or not isinstance(item.get("login"), dict)):
        raise Failure("conflict")
    login = item["login"]
    uris = login.get("uris") or []
    if (not isinstance(login.get("password"), str) or not isinstance(uris, list)
            or not hmac.compare_digest(login["password"].encode(), values["secret"].encode())
            or (values["username"] is not None and login.get("username") != values["username"])
            or (values["notes"] is not None and item.get("notes") != values["notes"])
            or (values["uri"] is not None
                and [isinstance(uri, dict) and uri.get("uri") for uri in uris] != [values["uri"]])):
        raise Failure("conflict")
    return item["id"]


def save(token, user, data):
    """Create one personal login item or verify an identical one. Never edit or return it."""
    if not isinstance(user, Account):
        raise Failure("auth")
    try:
        if len(data) > REQUEST_LIMIT:
            raise ValueError
        values = login_fields(json.loads(data))
    except (ValueError, RecursionError):
        raise Failure("item") from None
    principal = account(token, user)
    if not principal.server.startswith("https://"):
        raise Failure("https")

    def call(*args, **kwargs):
        account(token, principal)
        return native(token, *args, **kwargs)

    # No durable intent record: after a lost create reply, a retry with the same
    # input finds the item and verifies it.
    call("sync")
    item = find_note(call, values["name"])
    if item is None:
        login = {"username": values["username"], "password": values["secret"],
                 "uris": [{"uri": values["uri"], "match": None}] if values["uri"] else []}
        payload = {"type": 1, "name": values["name"], "notes": values["notes"], "login": login,
                   "organizationId": None}
        item = call("create", "item", data=base64.b64encode(json.dumps(payload).encode()), as_json=True)
        outcome = "created"
    else:
        outcome = "verified"
    item_id = verify_login(item, values)
    call("sync")
    current = find_note(call, values["name"])
    if current is None or verify_login(current, values) != item_id:
        raise Failure("verify")
    if verify_login(call("get", "item", item_id, as_json=True), values) != item_id:
        raise Failure("verify")
    account(token, principal)
    return outcome


def lookup_selector(raw):
    try:
        mode, value = raw.decode().split("\n", 1)
    except ValueError:
        raise Failure("lookup_usage") from None
    if mode == "id" and ITEM_ID.fullmatch(value):
        return mode, value.lower()
    if mode in ("name", "ids") and value.strip() and value.isprintable() and len(raw) <= 1024:
        return mode, value
    raise Failure("lookup_usage")


def lookup_client(args, request):
    if len(args) == 1 and not args[0].startswith("--"):
        mode, value = "name", args[0]
    elif len(args) == 2 and args[0] in ("--name", "--id", "--ids"):
        mode, value = args[0][2:], args[1]
    else:
        raise Failure("lookup_usage")
    raw = f"{mode}\n{value}".encode()
    lookup_selector(raw)
    if mode != "ids" and not stat.S_ISFIFO(os.fstat(1).st_mode):
        raise Failure("lookup_pipe")
    reply = request(b"lookup\n" + raw)
    header, _, payload = reply.partition("\n")
    fields = header.split(" ")
    kind = "ids" if mode == "ids" else "password"
    data = payload.encode()
    if (len(fields) != 3 or fields[0] != kind or not fields[1].isascii() or not fields[1].isdecimal()
            or not data or fields[2] != str(len(data)) or len(data) > LOOKUP_LIMIT):
        raise Failure("service")
    if mode == "ids" and (not payload.endswith("\n")
                          or not all(ITEM_ID.fullmatch(i) for i in payload[:-1].split("\n"))):
        raise Failure("service")
    deadline = int(fields[1])
    try:
        while data:
            if now() >= deadline:
                raise Failure("expired")
            sent = os.write(1, data)
            if not sent:
                raise Failure("service")
            data = data[sent:]
    except OSError:
        raise Failure("service") from None


def lookup_items(token, user, mode, value):
    """A failed read must not relock other clients."""
    if not isinstance(user, Account) or not user.configuration.allow_lookup:
        raise Failure("lookup_disabled")
    if not user.server.startswith("https://"):
        raise Failure("https")
    try:
        account(token, user)
        native(token, "sync")
        account(token, user)
        if mode == "id":
            items = [native(token, "get", "item", value, as_json=True)]
        else:
            items = native(token, "list", "items", "--search=" + value, as_json=True)
        account(token, user)
    except Failure as exc:
        if str(exc) == "vault":
            raise Failure("lookup_failed") from None
        if str(exc) == "auth":
            raise Failure("lookup_auth") from None
        raise
    if not isinstance(items, list):
        raise Failure("lookup_failed")
    matches = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise Failure("lookup_failed")
        if mode != "id" and item["name"] != value:
            continue
        item_id = item.get("id")
        if (not isinstance(item_id, str) or not ITEM_ID.fullmatch(item_id)
                or (mode == "id" and item_id.lower() != value)):
            raise Failure("lookup_failed")
        if type(item.get("type")) is not int:
            raise Failure("lookup_failed")
        if item.get("deletedDate") or item.get("archivedDate") or item["type"] != 1:
            continue
        matches.append(item)
    if not matches:
        raise Failure("missing")
    return matches


def lookup(token, user, raw, deadline):
    mode, value = lookup_selector(raw)
    if now() >= deadline:
        raise Failure("expired")
    matches = lookup_items(token, user, mode, value)
    if mode == "ids":
        kind = "ids"
        payload = "".join(item["id"] + "\n" for item in matches)
    else:
        if len(matches) != 1:
            raise Failure("duplicate")
        item = matches[0]
        login = item.get("login")
        payload = login.get("password") if isinstance(login, dict) else None
        if (item.get("reprompt") != 0 or item.get("viewPassword", True) is not True
                or not isinstance(payload, str) or not payload):
            raise Failure("restricted")
        kind = "password"
    try:
        size = len(payload.encode())
    except UnicodeError:
        raise Failure("lookup_failed") from None
    if size > LOOKUP_LIMIT:
        raise Failure("lookup_size")
    if now() >= deadline:
        raise Failure("expired")
    return f"{kind} {deadline} {size}\n{payload}"


def keyring_env():
    env = {"HOME": str(HOME_DIR), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    if sys.platform != "darwin":
        runtime_dir = f"/run/user/{os.getuid()}"
        env["XDG_RUNTIME_DIR"] = runtime_dir
        env["DBUS_SESSION_BUS_ADDRESS"] = (os.environ.get("DBUS_SESSION_BUS_ADDRESS")
                                           or "unix:path=" + runtime_dir + "/bus")
    return env


def keyring_run(args, data=b"", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL):
    # A new session has no controlling terminal, so no tool can prompt on one. A locked
    # keyring that waits for a desktop prompt ends in the timeout.
    try:
        return subprocess.run(args, input=data, stdout=stdout, stderr=stderr, env=keyring_env(),
                              timeout=20, start_new_session=True)
    except (OSError, subprocess.SubprocessError):
        raise Failure("keyring") from None


class Keychain:
    """macOS login keychain through /usr/bin/security. The secret only travels on stdin."""

    tool = "/usr/bin/security"

    def store(self, name, secret):
        # `-w` as the last option reads stdin but silently truncates at 128 bytes, so the
        # interactive mode receives the whole command, with the value as hex, on stdin.
        command = (f'add-generic-password -U -s {KEYRING_SERVICE} -a "{name}" -l "{name}" '
                   f"-X {secret.encode('ascii').hex()}\n")
        if keyring_run([self.tool, "-i"], command.encode()).returncode:
            raise Failure("keyring")

    def lookup(self, name):
        result = keyring_run([self.tool, "find-generic-password", "-s", KEYRING_SERVICE, "-a", name, "-w"],
                             stdout=subprocess.PIPE)
        if result.returncode == 44:  # errSecItemNotFound
            return None
        if result.returncode or not result.stdout.endswith(b"\n"):
            raise Failure("keyring")
        return result.stdout[:-1].decode("ascii")

    def clear(self, name):
        if keyring_run([self.tool, "delete-generic-password", "-s", KEYRING_SERVICE,
                        "-a", name]).returncode not in (0, 44):
            raise Failure("keyring")


class SecretService:
    """Freedesktop Secret Service through libsecret's secret-tool, which reads the secret from stdin."""

    tool = "/usr/bin/secret-tool"

    def store(self, name, secret):
        if keyring_run([self.tool, "store", f"--label=Bitwarden Window: {name}", "service", KEYRING_SERVICE,
                        "account", name], secret.encode("ascii")).returncode:
            raise Failure("keyring")

    def lookup(self, name):
        result = keyring_run([self.tool, "lookup", "service", KEYRING_SERVICE, "account", name],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if result.returncode:
            if result.stdout or result.stderr:
                raise Failure("keyring")
            return None  # A missing entry exits 1 without output.
        return result.stdout.decode("ascii")

    def clear(self, name):
        result = keyring_run([self.tool, "clear", "service", KEYRING_SERVICE, "account", name],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        # Clearing a missing entry exits 1 without output.
        if result.returncode and (result.returncode != 1 or result.stdout or result.stderr):
            raise Failure("keyring")


def keyring():
    return Keychain() if sys.platform == "darwin" else SecretService()


def keyring_state_path():
    return state_directory() / "keyring.json"


def keyring_state():
    try:
        state = json.loads(read_file(keyring_state_path(), 65536, private=True))
        tracked, results = state["tracked"], state["results"]
        if (not isinstance(tracked, list) or not all(isinstance(name, str) for name in tracked)
                or not isinstance(results, dict) or not all(value in KEYRING_STATUS for value in results.values())):
            raise ValueError
        return tracked, results
    except FileNotFoundError:
        return [], {}
    except (KeyError, OSError, ValueError, TypeError, RecursionError):
        raise Failure("service") from None


def write_keyring_state(tracked, results):
    """Names and outcomes only. Tracked names are entries this tool may still hold."""
    directory = state_directory()
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as handle:
        json.dump({"tracked": sorted(tracked), "results": results}, handle)
    os.replace(handle.name, directory / "keyring.json")
    sync_directory(directory)


def keyring_password(token, name):
    items = native(token, "list", "items", "--search", name, as_json=True)
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise Failure("vault")
    # Exact names only, so a case variant in a shared collection cannot stand in for the item.
    matches = [item for item in items if item.get("name") == name and not item.get("deletedDate")]
    if not matches:
        return "missing", None
    if len(matches) > 1:
        return "duplicate", None
    item = matches[0]
    password = item.get("login").get("password") if isinstance(item.get("login"), dict) else None
    if (item.get("type") != 1 or not isinstance(password, str) or not password
            or len(password) > KEYRING_SECRET_LIMIT or not all(32 <= ord(c) < 127 for c in password)):
        return "unsupported", None
    return "synced", password


def sync_keyring(token, user):
    """Copy each configured login password into the system keyring after an unlock.

    Never raises: the optional copy must not fail the unlock. Outcomes are fixed codes
    and item names; no value is returned, logged or written outside the keyring.
    """
    try:
        names = user.configuration.keyring
        tracked, _ = keyring_state()
        if not names and not tracked:
            return
        backend = keyring()
        # Record intent first, so an interrupted run still removes delisted entries later.
        tracked = set(tracked) | set(names)
        results = {}
        write_keyring_state(tracked, results)
        for name in sorted(tracked - set(names)):
            try:
                backend.clear(name)
                tracked.discard(name)
            except Failure:
                pass
        try:
            account(token, user)
            if names:
                native(token, "sync")
        except Failure:
            results = dict.fromkeys(names, "vault")  # Keep the previous values.
            names = ()
        for name in names:
            try:
                outcome, password = keyring_password(token, name)
            except Failure:
                results[name] = "vault"
                continue
            try:
                if password is not None:
                    backend.store(name, password)
                    stored = backend.lookup(name)
                    if stored is None or not hmac.compare_digest(stored.encode(), password.encode()):
                        raise Failure("keyring")
                else:
                    backend.clear(name)  # Never serve a value the vault no longer confirms.
                    tracked.discard(name)
            except Failure:
                outcome = "keyring"
                try:
                    backend.clear(name)
                except Failure:
                    pass
            results[name] = outcome
        write_keyring_state(tracked, results)
    except Exception:
        pass


def keyring_summary():
    # An optional line: a bad config or state file must not change the timer's exit status.
    try:
        names = settings().keyring
        if not names:
            return None
        _, results = keyring_state()
    except Failure:
        return "Keyring: sync status unavailable."
    failed = [f"{name} ({results.get(name, 'pending')})" for name in names if results.get(name) != "synced"]
    line = f"Keyring: {len(names) - len(failed)} of {len(names)} listed items synced at the last unlock"
    return line + ("; not synced: " + ", ".join(failed) + "." if failed else ".")


def keyring_get(name):
    """Print one synced value for a configured name. Works while the vault is locked."""
    if name not in settings().keyring:
        raise Failure("unlisted")
    value = keyring().lookup(name)
    if not value:
        raise Failure("keyring")
    sys.stdout.write(value)  # No trailing newline: `$(bw-window get NAME)` and pipes get the exact value.
    sys.stdout.flush()
