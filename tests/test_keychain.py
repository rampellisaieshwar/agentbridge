#!/usr/bin/env python3
"""Bot token in the macOS Keychain (a throwaway Keychain entry, never the real one).
Run: .venv/bin/python tests/test_keychain.py"""
import os, secrets, subprocess, sys, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("AGENTBRIDGE_HOME", tempfile.mkdtemp(prefix="ab-home-"))  # never the real ~/.agentbridge
os.environ["AGENTBRIDGE_KEYCHAIN_SERVICE"] = "agentbridge-test-" + secrets.token_hex(4)
os.environ.pop("TELEGRAM_BOT_TOKEN", None)
sys.path.insert(0, ROOT)
from agentbridge import config
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {detail}"), flush=True)


if sys.platform != "darwin":
    # No macOS Keychain (Linux): the token goes to config.env, readable only by the user.
    TOKEN = "1234567890:AA" + secrets.token_urlsafe(26).replace("-", "x")[:33]
    check("no Keychain here: token kept in config.env", config.set_token(TOKEN) == "config")
    check("read back", config.get_token() == TOKEN)
    check("config.env readable only by the user (600)", oct(os.stat(config.CONFIG_FILE).st_mode & 0o777) == "0o600",
          oct(os.stat(config.CONFIG_FILE).st_mode))
    check("status says config.env", config.token_location() == "config.env", config.token_location())
    config.delete_token()
    check("delete removes it", config.get_token() == "" and config.token_location() is None)
    bad = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed"); print("failed:", bad)
    sys.exit(1 if bad else 0)

TOKEN = "1234567890:AA" + secrets.token_urlsafe(26).replace("-", "x")[:33]
try:
    where = config.set_token(TOKEN)
    check("token stored in the Keychain", where == "keychain", where)
    check("read back from the Keychain", config.get_token() == TOKEN)
    check("not written to config.env", "TELEGRAM_BOT_TOKEN" not in config.read_config())
    check("status says where it is", config.token_location() == "macOS Keychain", config.token_location())
    os.environ["TELEGRAM_BOT_TOKEN"] = "from-env"
    check("environment still overrides (tests)", config.get_token() == "from-env")
    del os.environ["TELEGRAM_BOT_TOKEN"]
    bad = 'x" -w y; delete-keychain login.keychain-db "' + "a" * 20
    check("odd characters never reach the security command (file fallback)", config.set_token(bad) == "config")
    check("Keychain entry left intact by that", config.get_keychain_token() == TOKEN)
    config.write_config({"TELEGRAM_BOT_TOKEN": None})
    config.delete_token()
    check("delete removes it", config.get_token() == "" and config.token_location() is None)
finally:
    subprocess.run(["/usr/bin/security", "delete-generic-password", "-s", config.KEYCHAIN_SERVICE,
                    "-a", config.KEYCHAIN_ACCOUNT], capture_output=True)

bad = [n for n, ok in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
