"""Where AgentBridge keeps its data, and its settings.

Code is installed read-only (Homebrew Cellar, a venv). Everything that changes lives in one
data folder, ~/.agentbridge (or $AGENTBRIDGE_HOME):

  config.env        settings (KEY=value); the bot token only if the Keychain is unavailable
  agentbridge.db    pairing, outbox, approvals, watch list...
  run/              hook token, pairing code, PIN hash, turn markers, inbox, rendered hooks
  logs/bridge.log   the background service's log
  models/           optional speech model (agentbridge voice-setup)

Old variables still work (tests use them): AB_RUN_DIR, AB_DB.
"""
import os
import re
import subprocess
import sys

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))

# What messages call this computer, and where the bot token is kept when not in config.env.
MACHINE = {"win32": "PC", "darwin": "Mac"}.get(sys.platform, "computer")
MACHINE_LONG = {"win32": "Windows PC", "darwin": "Mac"}.get(sys.platform, "Linux computer")
TOKEN_STORE = {"win32": "Windows Credential Manager", "darwin": "macOS Keychain"}.get(sys.platform, "config file")


def token_store():
    """Where a saved token lives on this system (read at call time, so tests can switch platform)."""
    return {"win32": "Windows Credential Manager", "darwin": "macOS Keychain"}.get(sys.platform, "config file")


def _default_home():
    if sys.platform == "win32":
        return os.path.join(os.environ.get("LOCALAPPDATA") or
                            os.path.expanduser("~/AppData/Local"), "agentbridge")
    return os.path.expanduser("~/.agentbridge")


HOME = os.path.expanduser(os.environ.get("AGENTBRIDGE_HOME", _default_home()))
CONFIG_FILE = os.path.join(HOME, "config.env")
RUN_DIR = os.environ.get("AB_RUN_DIR") or os.path.join(HOME, "run")
DB_PATH = os.environ.get("AB_DB") or os.path.join(HOME, "agentbridge.db")
LOG_DIR = os.path.join(HOME, "logs")
LOG_FILE = os.path.join(LOG_DIR, "bridge.log")
MODELS_DIR = os.path.join(HOME, "models")

KEYCHAIN_SERVICE = os.environ.get("AGENTBRIDGE_KEYCHAIN_SERVICE", "agentbridge")  # tests use their own
KEYCHAIN_ACCOUNT = "telegram-bot-token"


def ensure_home():
    for path in (HOME, RUN_DIR, LOG_DIR):
        os.makedirs(path, mode=0o700, exist_ok=True)


def read_config():
    values = {}
    try:
        with open(CONFIG_FILE) as f:
            for line in f:
                key, sep, value = line.strip().partition("=")
                if sep and key and not key.startswith("#"):
                    values[key.strip()] = value.strip()
    except OSError:
        pass
    return values


def write_config(updates):
    """Set (or, with value None, remove) keys in config.env, keeping the rest."""
    ensure_home()
    values = read_config()
    for key, value in updates.items():
        if value is None:
            values.pop(key, None)
        else:
            values[key] = str(value)
    fd = os.open(CONFIG_FILE + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("# AgentBridge settings (agentbridge setup writes this)\n")
        for key, value in sorted(values.items()):
            f.write(f"{key}={value}\n")
    os.replace(CONFIG_FILE + ".tmp", CONFIG_FILE)


def load_env():
    """Settings from config.env become environment defaults (the environment wins)."""
    for key, value in read_config().items():
        os.environ.setdefault(key, value)


# ---- bot token: macOS Keychain, with a file fallback ----------------------------------

def _keychain_available():
    return sys.platform == "darwin" and os.path.exists("/usr/bin/security")


def get_keychain_token():
    if sys.platform == "win32":
        from agentbridge import wincred
        try:
            return wincred.read(KEYCHAIN_SERVICE)
        except (OSError, AttributeError, UnicodeError):
            return ""
    if not _keychain_available():
        return ""
    r = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
                        "-a", KEYCHAIN_ACCOUNT, "-w"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def get_token():
    """Environment first (tests, overrides), then the Keychain, then config.env."""
    return (os.environ.get("TELEGRAM_BOT_TOKEN") or get_keychain_token()
            or read_config().get("TELEGRAM_BOT_TOKEN", ""))


def token_location():
    if get_keychain_token():
        return token_store()
    return "config.env" if read_config().get("TELEGRAM_BOT_TOKEN") else None


def set_token(token):
    """Store the token in the Keychain (never in a file) when possible. Returns where it went."""
    if sys.platform == "win32":
        from agentbridge import wincred
        try:
            if wincred.write(token, KEYCHAIN_SERVICE) and wincred.read(KEYCHAIN_SERVICE) == token:
                write_config({"TELEGRAM_BOT_TOKEN": None})
                return "keychain"
        except (OSError, AttributeError, UnicodeError) as exc:
            raise RuntimeError("Windows Credential Manager could not store the token") from exc
        raise RuntimeError("Windows Credential Manager could not verify the stored token")
    if _keychain_available() and re.fullmatch(r"[A-Za-z0-9:_-]{20,100}", token):
        # `security -i` reads the command from stdin, so the token never appears in the process
        # list (`ps`), as it would as a normal argument. -U updates an existing item.
        cmd = (f'add-generic-password -U -s {KEYCHAIN_SERVICE} -a {KEYCHAIN_ACCOUNT} '
               f'-l "AgentBridge Telegram bot token" -w {token}\n')
        r = subprocess.run(["/usr/bin/security", "-i"], input=cmd, capture_output=True, text=True)
        if r.returncode == 0 and get_keychain_token() == token:
            write_config({"TELEGRAM_BOT_TOKEN": None})
            return "keychain"
    write_config({"TELEGRAM_BOT_TOKEN": token})
    return "config"


def delete_token():
    if sys.platform == "win32":
        from agentbridge import wincred
        try:
            wincred.delete(KEYCHAIN_SERVICE)
        except (OSError, AttributeError):
            pass
    if _keychain_available():
        subprocess.run(["/usr/bin/security", "delete-generic-password", "-s", KEYCHAIN_SERVICE,
                        "-a", KEYCHAIN_ACCOUNT], capture_output=True)
    write_config({"TELEGRAM_BOT_TOKEN": None})
