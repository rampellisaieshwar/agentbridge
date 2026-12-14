"""`agentbridge migrate --from <old folder>`: move a pre-package install (everything in one folder:
.env, agentbridge.db, run/, logs/, models/) to the data folder (~/.agentbridge).

Nothing in the old folder is deleted: it stays as a backup. Sessions already running keep working:
they still call the old hook, which reads the same hook token and talks to the same port.
"""
import os
import shutil
import sqlite3
import sys


def read_env(path):
    values = {}
    try:
        with open(path) as f:
            for line in f:
                key, sep, value = line.strip().partition("=")
                if sep and not key.startswith("#"):
                    values[key.strip()] = value.strip()
    except OSError:
        pass
    return values


def run(cli, old, say=print):
    from . import config
    old = os.path.realpath(os.path.expanduser(old))
    if not os.path.exists(os.path.join(old, "agentbridge.db")):
        say(f"No agentbridge.db in {old}: nothing to migrate.")
        return 1
    if os.path.exists(config.DB_PATH) and os.path.getsize(config.DB_PATH):
        say(f"{config.DB_PATH} already exists: migration was done before. Nothing changed.")
        return 1
    config.ensure_home()
    say("1. Stopping the old bridge (a few seconds without the phone)")
    service = cli.require_service()
    service.uninstall()
    say("2. Copying data")
    src = sqlite3.connect(os.path.join(old, "agentbridge.db"))
    dst = sqlite3.connect(config.DB_PATH)
    src.backup(dst)  # consistent copy, WAL included
    src.close(); dst.close()
    os.chmod(config.DB_PATH, 0o600)
    if os.path.isdir(os.path.join(old, "run")):
        shutil.copytree(os.path.join(old, "run"), config.RUN_DIR, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("hooks.json", "agy-root", "agy-plugin", "toggle.lock"))
    if os.path.exists(os.path.join(old, "logs", "bridge.log")):
        shutil.copy2(os.path.join(old, "logs", "bridge.log"), config.LOG_FILE + ".before-package")
    if os.path.isdir(os.path.join(old, "models")):
        shutil.copytree(os.path.join(old, "models"), config.MODELS_DIR, dirs_exist_ok=True)
    voice = os.path.join(config.RUN_DIR, "voice.json")
    if os.path.exists(voice):  # the model moved with models/
        import json
        conf = json.load(open(voice))
        conf["model"] = os.path.join(config.MODELS_DIR, os.path.basename(conf.get("model", "")))
        json.dump(conf, open(voice, "w"))
    say("3. Bot token -> " + config.token_store())
    env = read_env(os.path.join(old, ".env"))
    token = env.pop("TELEGRAM_BOT_TOKEN", "")
    if token:
        where = config.set_token(token)
        say(f"   saved in the {config.token_store() if where == 'keychain' else 'config file'}")
    rest = {k: v for k, v in env.items() if k in ("TELEGRAM_CHAT_ID", "AB_TRANSPORT")}
    if rest:
        config.write_config(rest)
    say("4. Pointing agy and the aliases at the new commands")
    if cli.agy_plugin_installed():
        cli.cmd_agy_setup(type("A", (), {"remove": False})())
    from . import setup_wizard
    rc = setup_wizard.rc_file()
    rc_text = open(rc).read() if os.path.exists(rc) else ""
    # installed agents, plus any agent the old install had an alias for (re-pointed even if not on PATH)
    agents = [a for a in ("claude", "codex") if shutil.which(a) or f"alias {a}=" in rc_text]
    if sys.platform == "win32" or (os.path.exists(rc) and any(f"alias {a}=" in open(rc).read() for a in agents + ["agy"])):
        if cli.agy_plugin_installed():
            agents.append("agy")
        result = setup_wizard.install_aliases(setup_wizard.alias_lines(cli, agents), rc)
        say(f"   {rc}: {result} (backup: {rc}.agentbridge-backup)")
    say("5. Starting the new bridge")
    cli.install_service()
    state, pid = cli.service_state()
    say(f"   {state or 'not running'}" + (f", pid {pid}" if pid else ""))
    say(f"\nDone. The old folder {old} is untouched (a backup). Open sessions keep working;\n"
        "new sessions use the new commands. Check: agb status")
    return 0 if state == "running" else 1
