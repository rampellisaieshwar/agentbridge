"""`agentbridge setup`: a guided first run in the terminal.

Every optional piece is asked about; nothing is installed or changed without a yes. Running it
again is safe: finished steps are detected and only confirmed.
"""
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time

from . import config


def say(text=""):
    print(text, flush=True)


def ask(question, default=True):
    hint = "[Y/n]" if default else "[y/N]"
    while True:
        answer = input(f"  {question} {hint} ").strip().lower()
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False


def secret(prompt):
    import getpass
    return getpass.getpass(f"  {prompt}").strip()


# ---- 1. this Mac ------------------------------------------------------------------------

def check_machine():
    say("1/6  Checking this Mac")
    tmux = shutil.which("tmux")
    say(f"     {'✓' if tmux else '✗'} tmux" + ("" if tmux else "  (needed: it keeps agent sessions reachable)"))
    if not tmux:
        brew = shutil.which("brew")
        if brew and ask("Install tmux with Homebrew now?"):
            subprocess.run([brew, "install", "tmux"])
            tmux = shutil.which("tmux")
        if not tmux:
            say("     Install tmux (brew install tmux) and run `agentbridge setup` again.")
            return None
    agents = [a for a in ("claude", "codex", "agy") if shutil.which(a)]
    say("     Agents found: " + (", ".join(agents) if agents else "none"))
    if not agents:
        say("     Install at least one of Claude Code, Codex or agy, then run setup again.")
        return None
    return agents


# ---- 2. Telegram bot ---------------------------------------------------------------------

BOTFATHER = """     In Telegram:
       1. Open @BotFather  (https://t.me/BotFather)
       2. Send /newbot, pick a name, then a username ending in "bot"
       3. BotFather replies with a token like 1234567890:AA…  Copy it."""


def setup_token(cli):
    say("\n2/6  Telegram bot")
    token = config.get_token()
    bot = cli.check_token(token) if token else None
    if bot:
        say(f"     ✓ Using @{bot} (token in the {config.token_location()})")
        if not ask("Use a different bot?", default=False):
            return bot
    say(BOTFATHER)
    for _ in range(3):
        token = secret("Paste the token (it is not shown): ")
        bot, where = cli.save_token(token)
        if bot:
            say(f"     ✓ @{bot}, token saved in the {'macOS Keychain' if where == 'keychain' else 'config file'}")
            return bot
        say("     ✗ Telegram did not accept that token. Check it was copied whole.")
    return None


# ---- 3. service --------------------------------------------------------------------------

def setup_service(cli):
    say("\n3/6  Background service")
    cli.install_service()
    state, _ = cli.service_state()
    if state != "running":
        say("     ✗ The bridge did not start. Its log: " + cli.LOG)
        return False
    say("     ✓ Running. It starts at login. While charging it keeps the Mac awake so the phone can reach it;\n"
        "       on battery the Mac sleeps normally (change with: agb awake always|charger|never).")
    return True


# ---- 4. pairing --------------------------------------------------------------------------

def paired_chat():
    try:
        row = sqlite3.connect(config.DB_PATH).execute("select v from kv where k='tg_chat'").fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def setup_pairing(bot, wait=300):
    say("\n4/6  Pair your phone")
    if paired_chat():
        say("     ✓ Already paired with your Telegram chat.")
        return True
    code_file = os.path.join(config.RUN_DIR, "pair_code")
    for _ in range(50):
        if os.path.exists(code_file):
            break
        time.sleep(0.2)
    if not os.path.exists(code_file):
        say(f"     The bridge has no pairing code yet. Send any message to @{bot}, then run setup again.")
        return False
    with open(code_file) as f:
        code = f.read().strip()
    say(f"     On your phone, open https://t.me/{bot} , press Start, then send:\n\n         /pair {code}\n")
    say("     Waiting for the phone", )
    deadline = time.time() + wait
    while time.time() < deadline:
        if paired_chat():
            say("     ✓ Paired. Only that chat can control this Mac.")
            return True
        time.sleep(1)
    say("     Not paired yet. Run `agentbridge setup` again when you are ready.")
    return False


# ---- 5. options --------------------------------------------------------------------------

def rc_file():
    shell = os.path.basename(os.environ.get("SHELL", "zsh"))
    return os.path.expanduser("~/.bashrc" if shell == "bash" else "~/.zshrc")


def alias_lines(cli, agents):
    return [f'alias {a}="{cli.launcher("agentbridge")} {a}"' for a in agents]


def install_aliases(lines, rc):
    """Add the alias lines; an older `alias claude=…` pointing elsewhere is commented out
    (a backup of the file is kept first). Returns what changed."""
    text = open(rc).read() if os.path.exists(rc) else ""
    if all(line in text.splitlines() for line in lines):
        return "already there"
    if text:
        shutil.copy2(rc, rc + ".agentbridge-backup")
    names = {re.match(r"alias (\w+)=", line)[1] for line in lines}
    out = []
    for line in text.splitlines():
        m = re.match(r"\s*alias (\w+)=", line)
        if m and m[1] in names and line.strip() not in lines:
            out.append("# " + line + "   # replaced by agentbridge setup")
        elif line.strip() not in lines:
            out.append(line)
    out += ["", "# AgentBridge: these agents start bridged (plain run: command claude)"] + lines
    with open(rc, "w") as f:
        f.write("\n".join(out).lstrip("\n") + "\n")
    return "added"


def setup_options(cli, agents):
    say("\n5/6  Options")
    choices = {}
    lines = alias_lines(cli, [a for a in agents if a != "agy"])
    rc = rc_file()
    say(f"     Bridged by default: typing an agent's name starts it reachable from the phone.\n"
        f"     This adds to {rc}:\n" + "\n".join("         " + line for line in lines))
    if ask("Add these lines?"):
        choices["aliases"] = install_aliases(lines, rc)
        say(f"     ✓ {choices['aliases']}. Open a new terminal tab for it to take effect.")
    if "agy" in agents:
        say("     agy needs a small plugin to be bridged (it does nothing in other agy sessions or the IDE).")
        if ask("Bridge agy too?", default=False):
            cli.cmd_agy_setup(type("A", (), {"remove": False})())
            choices["agy"] = install_aliases(alias_lines(cli, ["agy"]), rc)
    say("     Emergency unlock: a PIN lets the phone allow blocked actions for a while.")
    if ask("Set a PIN now?", default=False):
        cli.cmd_pin(type("A", (), {"clear": False})())
        choices["pin"] = True
    say("     Voice notes: speech-to-text on this Mac (whisper.cpp + ffmpeg, about 500 MB).")
    if ask("Turn on voice notes?", default=False):
        cli.cmd_voice_setup(type("A", (), {"remove": False, "model": "small"})())
        choices["voice"] = True
    return choices


# ---- run ---------------------------------------------------------------------------------

def run(cli):
    say("AgentBridge setup\n")
    config.ensure_home()
    agents = check_machine()
    if not agents:
        return 1
    bot = setup_token(cli)
    if not bot:
        return 1
    if not setup_service(cli):
        return 1
    if not setup_pairing(bot):
        return 1
    setup_options(cli, agents)
    say("\n6/6  Test message")
    sent = cli.notify("✅ AgentBridge is set up on this Mac. Send /help to see what you can do.")
    say("     ✓ Sent: check your phone." if sent else "     ✗ Could not reach the phone; see agb logs.")
    say("\nDone. Next:\n"
        "  • Open a new terminal tab and start an agent as usual (claude / codex / agy).\n"
        "  • On the phone: /list, /watch <name>, or just reply to a message.\n"
        "  • agb status   shows everything;   agb off / agb on   switches the bridge.")
    return 0
