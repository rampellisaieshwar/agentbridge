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


PLAIN = {"✓": "OK", "✗": "X", "•": "-", "…": "...", "–": "-"}


def say(text=""):
    try:
        print(text, flush=True)
    except UnicodeEncodeError:  # older Windows consoles (cp1252 etc.) can't show these symbols
        for symbol, plain in PLAIN.items():
            text = text.replace(symbol, plain)
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(text.encode(enc, "replace").decode(enc), flush=True)


def ask(question, default=True):
    hint = "[Y/n]" if default else "[y/N]"
    prompt = f"  {question} {hint} "
    while True:
        answer = input(prompt).strip().lower()
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        prompt = f"  Please enter yes or no {hint} "


def secret(prompt):
    from . import masked
    return masked.ask(f"  {prompt}").strip()


# ---- 1. this Mac ------------------------------------------------------------------------

LINUX_TMUX = "Ubuntu/Debian: sudo apt install tmux · Fedora: sudo dnf install tmux · Arch: sudo pacman -S tmux"

def check_machine():
    if sys.platform == "win32":
        from .drivers import winhost
        binary = winhost._binary()
        found = os.path.isfile(binary) or shutil.which(binary)
        say("1/6  Checking this Windows PC")
        say(f"     {'✓' if found else '✗'} abhost" + ("" if found else "  (install abhost.exe or set ABHOST_BIN)"))
        if not found:
            return None
        agents = [a for a in ("claude", "codex", "agy") if shutil.which(a)]
        say("     Agents found: " + (", ".join(agents) if agents else "none"))
        return agents or None
    say("1/6  Checking this " + config.MACHINE_LONG)
    tmux = shutil.which("tmux")
    say(f"     {'✓' if tmux else '✗'} tmux" + ("" if tmux else "  (needed: it keeps agent sessions reachable)"))
    if not tmux:
        brew = shutil.which("brew")
        if brew and ask("Install tmux with Homebrew now?"):
            subprocess.run([brew, "install", "tmux"])
            tmux = shutil.which("tmux")
        if not tmux:
            how = "brew install tmux" if sys.platform == "darwin" else LINUX_TMUX
            say(f"     Install tmux ({how}) and run `agentbridge setup` again.")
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
        token = secret("Paste the token (shown as *): ")
        bot, where = cli.save_token(token)
        if bot:
            say(f"     ✓ @{bot}, token saved in the {config.token_store() if where == 'keychain' else 'config file'}")
            return bot
        say("     ✗ Telegram did not accept that token. Check it was copied whole.")
    return None


# ---- 3. service --------------------------------------------------------------------------

def setup_service(cli):
    say("\n3/6  Background service")
    if sys.platform == "win32":
        while True:
            mode = input("  Keep awake (charger/always/never) [charger]: ").strip().lower() or "charger"
            if mode in ("charger", "always", "never"):
                break
            say("     Choose charger, always, or never.")
        config.write_config({"AWAKE": mode})
    try:
        cli.install_service()
    except RuntimeError as exc:  # Linux without a systemd user session (WSL, containers)
        say(f"     ✗ {exc}")
        return False
    state, _ = cli.service_state()
    if state != "running":
        say("     ✗ The bridge did not start. Its log: " + cli.LOG)
        return False
    if sys.platform == "win32":
        say("     ✓ Running at login. Change sleep behavior with agb awake always|charger|never.")
        return True
    m = config.MACHINE
    say(f"     ✓ Running. It starts at login. While charging it keeps the {m} awake so the phone can reach it;\n"
        f"       on battery the {m} sleeps normally (change with: agb awake always|charger|never).")
    if sys.platform.startswith("linux"):
        say("       Logging out stops it; to keep it running without being logged in: sudo loginctl enable-linger $USER")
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
            say("     ✓ Paired. Only that chat can control this device.")
            return True
        try:  # the bridge restarted with a new code (or `agb pair` made one): show it
            with open(code_file) as f:
                latest = f.read().strip()
        except OSError:
            latest = code
        if latest and latest != code:
            code = latest
            say(f"\n     The code changed. Send this instead:\n\n         /pair {code}\n")
        time.sleep(1)
    say("     Not paired yet. Run `agentbridge setup` again when you are ready.")
    return False


# ---- 5. options --------------------------------------------------------------------------

def rc_file():
    if sys.platform == "win32":
        try:
            result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", "$PROFILE.CurrentUserCurrentHost"],
                                    capture_output=True, text=True, timeout=10)
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
        return os.path.join(os.path.expanduser("~"), "Documents", "WindowsPowerShell", "Microsoft.PowerShell_profile.ps1")
    shell = os.path.basename(os.environ.get("SHELL", "zsh"))
    return os.path.expanduser("~/.bashrc" if shell == "bash" else "~/.zshrc")


def reload_hint(rc):
    """A shell reads its profile only when it starts: tabs already open need a new tab or a reload."""
    if sys.platform == "win32":
        return ("open a new terminal tab (PowerShell or Command Prompt), or in an open PowerShell run:  . $PROFILE")
    return f"open a new terminal tab, or in an open one run:  source {rc.replace(os.path.expanduser('~'), '~', 1)}"


def alias_lines(cli, agents):
    if sys.platform == "win32":
        exe = cli.launcher("agentbridge").replace("'", "''")
        return [f"function global:{a} {{ & '{exe}' {a} @args }}" for a in agents]
    return [f'alias {a}="{cli.launcher("agentbridge")} {a}"' for a in agents]


def install_aliases(lines, rc):
    """Add the alias lines; an older `alias claude=…` pointing elsewhere is commented out
    (a backup of the file is kept first). Returns what changed."""
    if os.path.exists(rc):
        with open(rc, encoding="utf-8") as f:
            text = f.read()
    else:
        text = ""
    if sys.platform == "win32":
        result = _install_profile(lines, rc, text)
        if os.name == "nt":
            other_windows_shells(lines)
        return result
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


PROFILE_BEGIN = "# >>> AgentBridge aliases >>>"
PROFILE_END = "# <<< AgentBridge aliases <<<"


def _profile_parts(text):
    pattern = re.compile(r"(?ms)^" + re.escape(PROFILE_BEGIN) + r"\s*\n.*?^" + re.escape(PROFILE_END) + r"[ \t]*(?:\r?\n|$)")
    matches = list(pattern.finditer(text))
    return pattern.sub("", text), matches


def _install_profile(lines, rc, text):
    outside, blocks = _profile_parts(text)
    old = []
    for block in blocks:
        old.extend(line for line in block.group().splitlines() if line.startswith("function global:"))
    by_name = {line.split(" {", 1)[0]: line for line in old + lines}
    block = "\n".join([PROFILE_BEGIN, *by_name.values(), PROFILE_END]) + "\n"
    result = outside.rstrip("\r\n") + ("\n\n" if outside.strip() else "") + block
    if result == text:
        return "already there"
    os.makedirs(os.path.dirname(os.path.abspath(rc)), exist_ok=True)
    if os.path.exists(rc):
        shutil.copy2(rc, rc + ".agentbridge-backup")
    with open(rc, "w", encoding="utf-8", newline="\n") as f:
        f.write(result)
    return "added"


# ---- Windows: the same aliases for PowerShell 7 and Command Prompt ------------------------
# rc_file() is Windows PowerShell's profile. PowerShell 7 (pwsh) has its own profile file, and
# Command Prompt has none: there a doskey macro file, loaded by cmd's AutoRun (current user).
CMD_KEY = r"Software\Microsoft\Command Processor"
FUNCTION_RE = re.compile(r"function global:(\w+) \{ & '(.*)' \w+ @args \}$")


def pwsh_profile():
    """PowerShell 7's profile, or None when pwsh isn't installed."""
    pwsh = shutil.which("pwsh")
    if not pwsh:
        return None
    try:
        result = subprocess.run([pwsh, "-NoProfile", "-Command", "$PROFILE.CurrentUserCurrentHost"],
                                capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def cmd_macro_file():
    return os.path.join(config.HOME, "cmd-aliases.doskey")


def cmd_macros(lines):
    """doskey lines for the PowerShell function lines: claude="<path of agentbridge.exe>" claude $*"""
    out = []
    for line in lines:
        m = FUNCTION_RE.match(line)
        if m:
            out.append(f'{m[1]}="{m[2].replace(chr(39) * 2, chr(39))}" {m[1]} $*')
    return out


def autorun_with(current, ours):
    """cmd's AutoRun value with our doskey command added once, keeping what was there."""
    if ours in (current or ""):
        return current
    return f"{current} & {ours}" if (current or "").strip() else ours


def autorun_without(current, ours):
    parts = [p.strip() for p in (current or "").split(" & ") if p.strip() and p.strip() != ours]
    return " & ".join(parts)


def _autorun_command():
    return f'doskey /macrofile="{cmd_macro_file()}"'


def _set_autorun(change):
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, CMD_KEY, 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
        try:
            current, kind = winreg.QueryValueEx(key, "AutoRun")
        except FileNotFoundError:
            current, kind = "", winreg.REG_SZ
        new = change(current)
        if new == current:
            return
        if new:
            winreg.SetValueEx(key, "AutoRun", 0, kind if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) else winreg.REG_SZ, new)
        else:
            winreg.DeleteValue(key, "AutoRun")


def other_windows_shells(lines):
    """Give PowerShell 7 and Command Prompt the aliases too. Never fails setup."""
    try:
        profile = pwsh_profile()
        if profile and os.path.normcase(profile) != os.path.normcase(rc_file()):
            with open(profile, encoding="utf-8") if os.path.exists(profile) else open(os.devnull) as f:
                _install_profile(lines, profile, f.read())
    except OSError:
        pass
    try:
        path = cmd_macro_file()
        old = open(path, encoding="utf-8").read().splitlines() if os.path.exists(path) else []
        names = {line.split("=", 1)[0] for line in cmd_macros(lines)}
        keep = [line for line in old if line.split("=", 1)[0] not in names]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(keep + cmd_macros(lines)) + "\n")
        _set_autorun(lambda current: autorun_with(current, _autorun_command()))
    except (OSError, ImportError):
        pass


def remove_other_windows_shells():
    removed = False
    try:
        profile = pwsh_profile()
        if profile and os.path.normcase(profile) != os.path.normcase(rc_file()):
            removed = _remove_profile_block(profile) or removed
    except OSError:
        pass
    try:
        if os.path.exists(cmd_macro_file()):
            os.remove(cmd_macro_file())
            removed = True
        _set_autorun(lambda current: autorun_without(current, _autorun_command()))
    except (OSError, ImportError):
        pass
    return removed


def remove_aliases(rc):
    removed = remove_other_windows_shells() if os.name == "nt" else False
    return _remove_profile_block(rc) or removed


def _remove_profile_block(rc):
    if not os.path.exists(rc):
        return False
    with open(rc, encoding="utf-8") as f:
        text = f.read()
    result, blocks = _profile_parts(text)
    if not blocks:
        return False
    shutil.copy2(rc, rc + ".agentbridge-backup")
    with open(rc, "w", encoding="utf-8", newline="\n") as f:
        f.write(result)
    return True


def setup_options(cli, agents):
    say("\n5/6  Options")
    choices = {}
    lines = alias_lines(cli, [a for a in agents if a != "agy"])
    rc = rc_file()
    say(f"     Bridged by default: typing an agent's name starts it reachable from the phone.\n"
        f"     This adds to {rc}:\n" + "\n".join("         " + line for line in lines))
    if ask("Add these lines?"):
        choices["aliases"] = install_aliases(lines, rc)
        say(f"     ✓ {choices['aliases']}. {reload_hint(rc)}")
    if "agy" in agents:
        say("     agy needs a small plugin to be bridged (it does nothing in other agy sessions or the IDE).")
        if ask("Bridge agy too?", default=False):
            cli.cmd_agy_setup(type("A", (), {"remove": False})())
            choices["agy"] = install_aliases(alias_lines(cli, ["agy"]), rc)
    from . import policy
    if os.path.exists(policy.pin_path(cli.RUN_DIR)):
        say("     PIN: already set, kept. (Change it with agb pin; forgot it: agb pin --reset)")
    else:
        say("     PIN: starting a session from the phone (/new) and unlocking blocked actions need one.")
    if not os.path.exists(policy.pin_path(cli.RUN_DIR)) and ask("Set a PIN now?", default=False):
        cli.cmd_pin(type("A", (), {"clear": False})())
        choices["pin"] = True
    if sys.platform == "win32" or (sys.platform != "darwin" and not shutil.which("brew")
                                   and not (shutil.which("whisper-cli") and shutil.which("ffmpeg"))):
        return choices  # Linux: offered only with Homebrew or whisper.cpp + ffmpeg already there
    say("     Voice notes: speech-to-text on this " + config.MACHINE + " (whisper.cpp + ffmpeg, about 500 MB).")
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
    choices = setup_options(cli, agents)
    say("\n6/6  Test message")
    sent = cli.notify("✅ AgentBridge is set up on this " + config.MACHINE_LONG + ". Send /help to see what you can do.")
    say("     ✓ Sent: check your phone." if sent else "     ✗ Could not reach the phone; see agb logs.")
    bridged = [a for a in agents if a != "agy" or "agy" in choices]
    start = ("start an agent as usual (" + " / ".join(bridged) + ")" if "aliases" in choices else
             "start an agent bridged with " + " / ".join("agb " + a for a in bridged))
    reload = ("" if "aliases" not in choices else
              "    Terminals that were already open (also VS Code's) don't have it yet: " + reload_hint(rc_file()) + "\n")
    say("\nDone. Next:\n"
        f"  • Open a new terminal tab and {start}.\n" + reload +
        "  • On the phone: /list, /watch <name>, or just reply to a message.\n"
        "  • agb status   shows everything;   agb off / agb on   switches the bridge.")
    return 0
