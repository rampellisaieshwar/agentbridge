#!/usr/bin/env python3
"""Update checks: versions, how this copy was installed, what `agb update` runs for each install,
and the agb update / autoupdate / --version commands against a fake PyPI. Nothing is installed.
Run: .venv/bin/python tests/test_update.py"""
import http.server, json, os, subprocess, sys, tempfile, threading
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["AGENTBRIDGE_HOME"] = tempfile.mkdtemp(prefix="ab-home-")  # never the real ~/.agentbridge
sys.path.insert(0, ROOT)
from agentbridge import __version__, update
R = []


def check(name, ok, detail=""):
    R.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  -> {detail}"), flush=True)


print("--- versions")
check("0.4.10 is newer than 0.4.9 (numbers, not text)", update.newer("0.4.10", "0.4.9"))
check("same version is not newer", not update.newer("0.4.4", "0.4.4"))
check("older is not newer", not update.newer("0.4.3", "0.4.4"))
check("junk from PyPI is never newer", not update.newer("1.0.0rc1", "0.4.4") and not update.newer("", "0.4.4"))

print("--- what's new, from the release notes")
body = ("Some intro.\n\n- **One conversation, one session.** Running claude ...\n"
        "- If a conversation still ends up open twice, the bridge notices. More text.\n"
        "* `agb doctor` checks things\n- fourth point\n\nInstall / upgrade: brew upgrade")
check("bold heading of each point, else its first sentence; markup gone; at most 3",
      update.note_lines(body) == ["One conversation, one session",
                                  "If a conversation still ends up open twice, the bridge notices",
                                  "agb doctor checks things"], update.note_lines(body))
check("long points are cut to one line", all(len(x) <= 90 for x in update.note_lines("- " + "word " * 60)))
check("no points: nothing (the link alone is shown)", update.note_lines("Just a paragraph.") == [])

print("--- how this copy was installed")
for prefix, kind in (("/opt/homebrew/Cellar/agentbridge/0.4.4/libexec", "brew"),
                     ("/home/linuxbrew/.linuxbrew/Cellar/agentbridge/0.4.4/libexec", "brew"),
                     ("/Users/a/.local/share/agentbridge-npm/venv", "npm"),
                     (r"C:\Users\a\AppData\Local\agentbridge-npm\venv", "npm"),
                     ("/Users/a/.local/pipx/venvs/agentbridge-tg", "pipx"),
                     ("/home/a/.local/share/pipx/venvs/agentbridge-tg", "pipx"),
                     (r"C:\Users\a\pipx\venvs\agentbridge-tg", "pipx"),
                     ("/home/a/.local/share/uv/tools/agentbridge-tg", "uv"),
                     ("/Users/a/src/agentbridge/.venv", "other")):
    check(f"{kind:5} <- {prefix}", update.method(prefix) == kind, update.method(prefix))
check("what a person types, per install", update.how("brew").startswith("brew update && brew upgrade")
      and update.how("pipx") == "pipx upgrade agentbridge-tg" and update.how("uv") == "uv tool upgrade agentbridge-tg")

print("--- what agb update runs (fake tools on PATH)")
fake = tempfile.mkdtemp(prefix="ab-fakebin-")
for tool in ("brew", "pipx", "uv", "node"):
    open(os.path.join(fake, tool), "w").write("#!/bin/sh\nexit 0\n")
open(os.path.join(fake, "npm"), "w").write("#!/bin/sh\n[ \"$1\" = root ] && echo /fake/npm/lib/node_modules\nexit 0\n")
for tool in os.listdir(fake):
    os.chmod(os.path.join(fake, tool), 0o755)
os.environ.pop("AB_UPDATE_CMD", None)
steps = lambda kind: update.steps(kind, fake)
check("brew: brew update, then upgrade the tap's formula",
      steps("brew") == [[f"{fake}/brew", "update", "--quiet"], [f"{fake}/brew", "upgrade", update.TAP_FORMULA]], steps("brew"))
check("pipx: pipx upgrade agentbridge-tg", steps("pipx") == [[f"{fake}/pipx", "upgrade", "agentbridge-tg"]], steps("pipx"))
check("uv: refreshes PyPI's index (uv caches it), then upgrades",
      steps("uv") == [[f"{fake}/uv", "tool", "upgrade", "--refresh-package", "agentbridge-tg", "agentbridge-tg"]], steps("uv"))
check("npm: install @latest, then run its wrapper once (it rebuilds the Python side)",
      steps("npm") == [[f"{fake}/npm", "install", "-g", "agentbridge-tg@latest"],
                       [f"{fake}/node", "/fake/npm/lib/node_modules/agentbridge-tg/bin/agentbridge.js", "--version"]], steps("npm"))
check("pip / source checkout: not run, told the command instead", isinstance(steps("other"), str) and "pip install -U" in steps("other"))

print("--- the hint agb status and a session start show (read from the bridge's database, no network)")
import sqlite3
from agentbridge import cli, config
os.makedirs(os.path.dirname(config.DB_PATH), exist_ok=True)
with sqlite3.connect(config.DB_PATH) as conn:
    conn.execute("create table if not exists kv(k text primary key, v text)")
check("nothing seen yet: no hint", cli.known_update() is None)
with sqlite3.connect(config.DB_PATH) as conn:
    conn.execute("insert or replace into kv values('update_latest', '9.9.9')")
check("a newer version seen by the bridge: hinted", cli.known_update() == "9.9.9")
with sqlite3.connect(config.DB_PATH) as conn:
    conn.execute("insert or replace into kv values('update_latest', ?)", (__version__,))
check("after updating (seen version = this one): no hint", cli.known_update() is None)
os.environ["AB_UPDATE_CMD"] = json.dumps(["sh", "-c", "echo pip says no >&2; exit 4"])
ok, out = update.run("pipx")
check("a failing step: not ok, its own words come back", not ok and "pip says no" in out, out)
os.environ["AB_UPDATE_CMD"] = json.dumps(["sh", "-c", "echo fine"])
check("a working step: ok", update.run("pipx")[0])
os.environ.pop("AB_UPDATE_CMD")

print("--- commands against a fake PyPI")
LATEST = [__version__]


class PyPI(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers()
        if self.path.startswith("/notes/"):
            return self.wfile.write(json.dumps({"body": "- **Doctor.** x\n- **Resume button.** y"}).encode())
        self.wfile.write(json.dumps({"info": {"version": LATEST[0]}}).encode())

    def log_message(self, *a): pass


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), PyPI)
threading.Thread(target=server.serve_forever, daemon=True).start()
env = {**os.environ, "AB_PYPI_URL": f"http://127.0.0.1:{server.server_port}/pypi/agentbridge-tg/json",
       "AB_RELEASE_NOTES_URL": f"http://127.0.0.1:{server.server_port}/notes/v{{version}}"}
agb = lambda *args: subprocess.run([ROOT + "/.venv/bin/agentbridge", *args], capture_output=True, text=True, env=env, timeout=60)
r = agb("--version")
check("agb --version", r.stdout.strip() == f"agentbridge {__version__}", r.stdout + r.stderr)
r = agb("update", "--check")
check("up to date: says so", "is the latest version" in r.stdout, r.stdout + r.stderr)
LATEST[0] = "9.9.9"
r = agb("update", "--check")
check("newer: says so, with what's new and the command, installs nothing",
      "9.9.9 is available" in r.stdout and "releases/tag/v9.9.9" in r.stdout and "agb update" in r.stdout, r.stdout)
check("... with what's new as short points", "  • Doctor\n  • Resume button\nMore: " in r.stdout, r.stdout)
r = agb("update")
check("agb update from a source checkout: refuses, gives the pip command", r.returncode and "pip install -U" in r.stderr, r.stderr)
LATEST[0] = "garbage"
r = agb("update", "--check")
check("PyPI unreadable: says it could not check", r.returncode and "Could not reach PyPI" in r.stderr, r.stderr)
r = agb("autoupdate")
check("autoupdate is off unless turned on", "Automatic updates: off" in r.stdout, r.stdout)
agb("autoupdate", "on")
check("agb autoupdate on: saved", update.auto_enabled() and "Automatic updates: on" in agb("autoupdate").stdout)
agb("autoupdate", "off")
check("agb autoupdate off: saved", not update.auto_enabled())
server.shutdown()

bad = [n for n, ok in R if not ok]
print(f"\n{len(R) - len(bad)}/{len(R)} passed"); print("failed:", bad)
sys.exit(1 if bad else 0)
