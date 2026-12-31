# AgentBridge

[![npm](https://img.shields.io/npm/v/agentbridge-tg?label=npm&color=cb3837)](https://www.npmjs.com/package/agentbridge-tg)
[![PyPI](https://img.shields.io/pypi/v/agentbridge-tg?label=PyPI&color=3775a9)](https://pypi.org/project/agentbridge-tg/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Website: https://rampellisaieshwar.github.io/agentbridge/

AgentBridge lets you reach Claude Code (`claude`), Codex (`codex`), and Antigravity CLI (`agy`) sessions running on your Mac, Linux computer or Windows PC (preview) from Telegram.

The bridge runs locally on your computer and long-polls the Telegram Bot API over outbound HTTPS only—no public port, webhook, or tunnel is required. The CLI is installed as both `agentbridge` and `agb`.

## Requirements

- macOS (with Homebrew) or Linux with systemd; Windows is a preview, see below
- `tmux` (on macOS `agentbridge setup` can install it with Homebrew if missing)
- Python 3.10+
- At least one agent CLI on `PATH`: `claude`, `codex`, or `agy`
- A Telegram account

## Install

Install with Homebrew:

```sh
brew tap rampellisaieshwar/agentbridge https://github.com/rampellisaieshwar/homebrew-agentbridge
brew install agentbridge
agentbridge setup
```

Or from PyPI (macOS; install tmux yourself first, e.g. `brew install tmux`):

```sh
pipx install agentbridge-tg
agentbridge setup
```

Or from npm (macOS, Linux or Windows; needs tmux on macOS and Linux). The npm package installs `agentbridge-tg` into its own Python environment on first run, using Python 3.10+ if you have it, or one fetched with uv on macOS and Linux:

```sh
npm install -g agentbridge-tg
agentbridge setup
```

Use only one install method.

## Linux

Any distribution with systemd and tmux 3.0 or newer (Ubuntu 20.04 LTS and newer, Debian, Fedora, Arch, ...). Install tmux, then run the installer:

```sh
sudo apt install tmux             # Fedora: sudo dnf install tmux · Arch: sudo pacman -S tmux
curl -LsSf https://rampellisaieshwar.github.io/agentbridge/install.sh | sh
agentbridge setup
```

The installer uses [uv](https://docs.astral.sh/uv/), which downloads its own Python 3.12, so the system's Python does not matter (Ubuntu 20.04 ships 3.8) and a distro upgrade cannot break it. It installs uv into `~/.local/bin` if needed, never uses `sudo`, and upgrades AgentBridge when run again. Where Python 3.10+ is installed, `pipx install agentbridge-tg` or `npm install -g agentbridge-tg` work too; npm also fetches Python with uv when none is found. With tmux 3.0 (Ubuntu 20.04) the bar shows ON / OFF / private but clicking them needs a newer tmux: use `agb on`, `agb off`, `agb private` instead.

The bridge runs as a systemd user service (`~/.config/systemd/user/agentbridge.service`) that starts at login and restarts if it stops. Logging out stops it; to keep it running while you are logged out, run `sudo loginctl enable-linger $USER`. Keep-awake uses `systemd-inhibit` (`agb awake charger|always|never`); like on the Mac it cannot prevent lid-closed sleep. Linux has no system keychain that works the same everywhere, so the bot token is kept in `~/.agentbridge/config.env`, readable only by you (mode 600). Without systemd user services (WSL1, containers), run `agentbridge bridge` in a terminal instead. Voice notes need `whisper-cli` and `ffmpeg` on the `PATH` (Homebrew on Linux installs both).

## Windows (preview)

On 64-bit Windows, install Python 3.10+, pipx, and at least one supported agent CLI on your PATH. Then run in PowerShell:

```powershell
pipx install agentbridge-tg
agentbridge setup
```

The Windows wheel includes `abhost.exe`; users do not need Rust. Setup stores the bot token in Windows Credential Manager when available, installs a Task Scheduler task, and guides Telegram pairing. Use `agb claude` or `agb codex` to start a session. Ctrl+] detaches; closing the terminal window also leaves the session running. The bottom bar works as on the Mac: click ON, OFF or public/private. Because the bar takes the mouse, hold Shift while dragging to use the terminal's own selection; `AGENTBRIDGE_BAR=0` hides the bar. Bridged Codex sessions may show a warning that a command-line configuration override requires embedded mode: AgentBridge passes its hooks to Codex with `-c` so that only bridged sessions get them. The warning is harmless. Windows support is a preview, tested on Windows 11; see [the hand-test checklist](windows/HANDTEST.md).

## What setup does

`agentbridge setup` is an interactive wizard (safe to re-run; completed steps are detected and confirmed):

1. **Check the Mac** — verifies `tmux` (offering `brew install tmux` if missing) and checks which of `claude`, `codex`, and `agy` are on `PATH`.
2. **Telegram bot** — guides you through creating a bot with `@BotFather`, validates the token against Telegram, and stores it in the macOS Keychain (falling back to `~/.agentbridge/config.env` only if the Keychain is unavailable).
3. **Background service** — installs and starts a `launchd` user agent (`com.agentbridge.bridge`) so the bridge starts at login; by default it keeps the Mac awake only while charging (`caffeinate -s`, see `agb awake`).
4. **Pair your phone** — prints a one-time 6-digit `/pair <code>` command generated on the Mac and waits until you send it from a private Telegram chat.
5. **Optional features** — asks before enabling each one:
   - Shell aliases in `~/.zshrc` (or `~/.bashrc` for bash, backing up the file to `*.agentbridge-backup` first) so `claude` and `codex` start bridged.
   - If `agy` is installed: installs the local `agentbridge` `agy` plugin and adds the `agy` alias.
   - Unlock PIN (`agb pin`).
   - Local voice-note transcription (`agb voice-setup`, ~500 MB).
6. **Test message** — sends a confirmation message to the paired Telegram chat.

## Daily use

With shell aliases enabled, running `claude`, `codex`, or `agy` starts the agent inside a bridged tmux session named after the current directory and attaches to it. Non-interactive invocations pass straight through to the plain CLI unbridged: subcommands, print/help/version flags, pipes, nested tmux, permission-bypass flags, a custom `--settings` (Claude), or a session opened in the bridge's own directory. Without aliases, `agb claude` (or `agb codex`, `agb agy`) starts one bridged.

**Handing tasks to agy:** in bridged Claude sessions, AgentBridge pre-approves `agy --dangerously-skip-permissions ...` so Claude Code's auto mode doesn't refuse it when Claude delegates a task to agy. Turns started from the phone are still blocked by the block list. To turn this off, add `ALLOW_DELEGATION=0` to `~/.agentbridge/config.env`.

To start a normal unbridged session at any time, bypass the alias:

```sh
command claude
```

Bridged tmux sessions show a status bar: the folder the session runs in on the left, with the agent beside it (`WINIT claude`, `codex` or `agy`) and that agent's weekly limit: how much of the week is used and when it resets (`week 96% · resets Wed 16 Dec 20:30`; amber from 75%, red from 90%). Claude reports it after each reply (AgentBridge gives bridged Claude sessions a status line for this; your own Claude status line still runs and shows), codex writes it to its session file, and for agy AgentBridge asks `agy usage` after a reply, at most every 5 minutes; in the middle the conversation's name (Claude's session name, a `/rename` name, or the title Codex or agy gave it), which appears after the first reply and follows renames; until then the session's name as the phone shows it (`▸ name`); then three clickable switches. `ON` is green while the bridge runs and `OFF` red when it is stopped; the last switch says `public` in green while the phone can see the session and `private` in red once it is hidden (click it to switch). **Working at the computer.** When you type a prompt in a terminal that shows the session, its permission prompts and questions stay in that terminal: the phone is not asked. A turn sent from the phone, or a session no terminal shows (started from the phone, or detached), asks the phone as before. **Closing the terminal does not end the session**: closing the window or tab, quitting VS Code or another editor, or a dropped ssh connection leaves the agent running, as detaching does (Ctrl+B then D; on Windows Ctrl+]). The phone says so quietly, with an **⏹ End it** button. To see the session again, run the same command in its folder (`agb claude` offers to show it) or `agb attach <name>`. On a Mac the sessions are started outside the editor, so quitting it from the Dock does not end them either; because of that macOS may ask once whether **tmux** may open files in Desktop, Documents or Downloads: choose Allow, or the agent cannot read a project there (`AB_SERVER_APART=0` in your shell goes back to the old way). A session ends when you quit the agent (`/exit`), with `agb kill <name>`, or with `/end` from the phone. Dragging over text works as in a plain terminal: while the agent uses the mouse (Claude Code does), the agent selects and copies; otherwise (codex, agy) the selection shows reversed and is copied to the clipboard when you let go (on Windows abhost does this, since the bar holds the mouse).

**macOS permissions.** The sessions belong to a small helper, `~/.agentbridge/AgentBridge.app`, not to the terminal or editor you started them from. The first time an agent needs them, macOS asks whether **AgentBridge** may find devices on your local network (a phone over `adb`, a development server on another computer) and open Desktop, Documents or Downloads: choose **Allow**. If you chose Don't Allow, agents get "No route to host" for local devices: turn AgentBridge on in System Settings → Privacy & Security → Local Network. After updating from 0.4.12 or older, end all open sessions once and start them again.

### CLI commands

| Command | Description |
| --- | --- |
| `agb on` / `agb off` | Start or stop the background bridge (`agb off` keeps it off after restart and releases keep-awake; sessions keep running). |
| `agb awake [charger\|always\|never]` | When the bridge keeps the Mac awake. Default `charger`: awake only while plugged in, so on battery the Mac sleeps normally (and the phone can't reach it then). Closing a laptop's lid still puts it to sleep on every system: keep-awake only stops idle sleep. |
| `agb status` | Show bridge state, token location, bot/pairing status, and running sessions. |
| `agb list` | List bridged sessions with state, mode, and `shared`/`private`. |
| `agb attach <name>` | Attach your terminal to a bridged session. |
| `agb kill <name>` | Kill a bridged tmux session. |
| `agb private <name>` / `agb share <name>` | Hide a session from the phone or share it again (sessions start shared). |
| `agb token [--clear]` | Set or remove the Telegram bot token. |
| `agb pin [--clear\|--reset]` | Set the 4–32 character PIN that `/new` and `/unlock` ask for (at the computer only). Changing or removing it asks for the current PIN; `--reset` replaces a forgotten one. The phone is told every time the PIN is set, changed, reset or removed. |
| `agb voice-setup [--remove] [--model small\|base]` | Install or remove local speech-to-text for voice notes (`whisper-cpp`, `ffmpeg`, and model). |
| `agb agy-setup [--remove]` | Install or remove the `agentbridge` `agy` plugin (inert outside bridged sessions). |
| `agb doctor` | Check the whole setup: bot, pairing, PIN, the background bridge (running, and the same copy and version as this command), the hook program, the agents, the bar's clicks, and each session as the phone sees it (public or private). Says what to fix; the output has no tokens or chat ids, so it can be pasted into a bug report. |
| `agb update [--check]` | Update AgentBridge the way it was installed (Homebrew, npm, pipx or uv), check the new version runs, then restart the bridge. `--check` only says whether there is a newer version. On Windows, close the sessions first (their files are locked while they run). |
| `agb autoupdate [on\|off]` | Let the bridge update itself (default `off`). When on, it waits until nothing is in progress (no turn the phone is waiting on, no approval or question pending), updates, tells the phone, and restarts. Open sessions keep running. |
| `agb files [on\|off]` | Whether the files an agent makes in a turn are sent to the phone after its reply (default `on`). See *Files the agent makes* below. |

**Updates.** About once a day the bridge checks PyPI for a newer AgentBridge. When there is one it tells the phone once (with up to three points from the release notes and an **⬆️ Update now** button that asks for your PIN), and `agb status` and `agb claude` mention it. Turn the check off with `UPDATE_CHECK=0` in `~/.agentbridge/config.env`. `agb --version` prints the installed version.

Other utility commands: `agb toggle`, `agb new <name> <dir> [--mode manual|auto]`, `agb logs`, `agb pair`, `agb unpair`, `agb bridge` (foreground), and `agb service install|uninstall|status`.

## Phone commands

Send these in the paired Telegram chat (also shown by `/help`):

| Command | Description |
| --- | --- |
| `/list` | Your shared sessions. Tap one for its controls: use, watch, log, stop, mode, end. |
| `/new` or `/new <folder> [claude\|codex\|agy] [resume]` | Start a session from the phone. `/new` alone lets you tap through folders (or make one with **➕ New folder**, inside your home folder only), then pick the agent: **🆕** starts a new conversation, **↩ Resume** lists that agent's past conversations in the folder (newest first, with their titles) so you pick the one to continue (`claude --resume <id>`, `codex resume <id>`, `agy --conversation <id>`). If one is already open in a bridged session there, you get a button to switch to it instead of opening it twice. Typed: add `resume` after the agent. Always asks for your PIN first (set it with `agb pin`); the whole home folder, drive roots and AgentBridge's own folder are refused. If the agent asks to trust the folder you get Trust / Cancel buttons. |
| `/use <name>` | Pick the active session. |
| `/end [name]` (or `/exit`) | Close a session: the agent quits and its terminal closes. Asks first with **End** / **Keep** buttons; the conversation can be resumed at the computer (`claude --resume`, `codex resume`). |
| `/watch <name>\|all` / `/unwatch <name>\|all` | Forward replies from Mac-started turns for a session (or all); `/watching` shows the list. |
| `/mac <what to do>` | macOS only, beta: [Vanilla](https://github.com/rampellisaieshwar/vanilla) does it on the Mac's screen. See [below](#the-macs-screen-with-vanilla-beta). |
| `/unlock <name> [min]` / `/lock <name>\|all` | Temporarily relax the block list for a session with your PIN (default 15 min, max 60 min). |
| `/board` | Refresh and re-pin the live sessions board. |
| `/status` | Show the active session's state, mode, and last hook event. |
| `/log [n]` | Show the last `n` terminal lines (default 30, max 200; capped at 3,000 characters; border-only lines are left out). |
| `/stop` | Send `Esc` to the active session. |
| `/mode auto\|manual` | Switch permission mode (Claude sessions only, when idle). |
| `/queue <text>` | Queue a message; it is sent when the agent finishes its current turn. |
| *(any text while busy)* | Claude: typed into Claude's own queue at once (it reads it at its next step), with a **Stop & do this now** button. Codex / agy: held, with **Queue**, **Stop & send** and **Cancel** buttons. |
| `y <id>` / `n <id>` | Allow or deny a pending approval by its 4-character id, e.g. `y a12f` (or tap the inline buttons). |
| `/help` | How it works, with a button for the full command list (`/help all`). |
| `/resume [codex\|agy]` | Past conversations from every folder, newest first (like Ctrl+A in Claude's `/resume`); tap one to continue it in its own folder. In `/new` ↩, **🌐 All folders** does the same. |
| `/send` | Send previously attached photos/files without adding text. |

Any other plain text is sent to the active session when idle, or reply to a session's message to address that session directly. Messages starting with `!`, `&`, or `#` are refused so they cannot trigger shell escapes in the agent prompt. Replies longer than four Telegram chunks are sent as the first chunk plus a `.md` attachment.

- **Working indicator**: after a phone message goes in, one quiet line shows the agent working (moving dots and elapsed time) and Telegram shows *typing…*. It says when the agent is waiting on an approval or question, and it disappears when the reply arrives. Works for Claude, Codex and agy.
- **Edited messages**: edit a message you sent to a session and the new text goes to the same session, marked as an edit, so the agent answers it. Edits to commands, answers and other messages are not re-run.
- **Photos and files**: downloaded to `~/.agentbridge/run/inbox/<session>/` (up to 20 MB each; files older than 7 days are removed when the bridge starts) and passed as file paths in the prompt. With a caption (or an album with a caption) they are sent with that text when the session is idle; without one, they wait up to 10 minutes for your next message or `/send`.
- **Files the agent makes**: when a turn's reply goes to the phone (a turn you started from the phone, or a watched session), the files the agent made in that turn follow it. Pictures, PDFs, office documents, archives, sound and video are sent by themselves (pictures as photos); anything else it wrote, such as code or text, is listed in one quiet line with a **Send** button. A file is found when an edit tool wrote it, when its path is in a command or in the reply, or when it is a new output file in the session's folder (hidden and dependency folders are not searched). Never sent: private sessions, hidden files, credential files (`.env`, keys, `.ssh/`...), AgentBridge's own files, files over 50 MB (Telegram's limit for bots). Text files go through the same secret redaction as messages, so values that look like secrets are replaced; pictures and other binary files are sent as they are. More than 10 at once, or more than 10 new files nobody named, are offered behind the button instead of sent. Turn it off with `agb files off`.
- **Voice notes (opt-in)**: after `agb voice-setup`, voice notes (up to 5 minutes) are transcribed locally with `whisper.cpp` + `ffmpeg`. The bot shows the transcript with **Send** and **Cancel** buttons so nothing reaches the agent unreviewed.
- **Approvals and questions**: tool permission prompts (via the `PermissionRequest` hook for Claude/Codex, and screen polling for `agy`) arrive with **Allow** / **Deny** buttons and expire after 10 minutes. Claude's `AskUserQuestion` prompts arrive with inline option buttons (single or multi-select) plus **Type my own**. Approving at the Mac updates the phone message (agy prompts are read from the screen).
- **Watch mode**: quiet by default. Replies to phone-started turns, approvals, and questions always arrive; `/watch` also forwards replies, notifications, and session-end notices from turns started at the Mac.
- **Codex hooks**: Codex runs AgentBridge's hooks only once you trust them (answer **Trust all** when it asks, or `/hooks` in the session). If a session never reports back after a phone message, the bot says so with that fix instead of staying silent.
- **Pinned board**: a single pinned message listing shared sessions (state, agent, watch icon, unlock status), edited in place every 10 seconds when anything changes.

## The Mac's screen, with Vanilla (beta)

[Vanilla](https://rampellisaieshwar.github.io/vanilla/) is a free voice assistant for the Mac that clicks and types for you. With version 0.2.0 or newer on the same Mac you can use it from your phone:

1. In Vanilla's menu, turn on **Take work from my phone (/mac)**. It is off until you do.
2. In Telegram, send `/mac open Brave and check my messages`. AgentBridge asks for your PIN, then `/mac` stays open for 15 minutes (`/mac lock` ends it).
3. The answer comes back to the chat, with a picture of the screen if Vanilla looked at it. Before it sends, deletes or buys anything it asks you with **Allow / Deny**. `/mac stop` stops it.

Only messages that start with `/mac`, or replies to a `mac` message, go to Vanilla; everything else goes to your sessions as before. The Mac must be unlocked. The picture shows your whole screen and is sent through Telegram. AgentBridge opens no extra port for this: Vanilla asks the bridge on this Mac for work.

## Security model

- **Single paired private chat**: pairing requires a 6-digit code shown on the Mac (locks after 5 wrong tries until the bridge restarts). Once paired, group chats and all other chats are ignored.
- **Stale messages**: phone messages older than 5 minutes (for example, sent while the Mac slept) are skipped.
- **Remote-only block list**: enforced locally in the `PreToolUse` hook (fails closed even if the bridge is down, in both manual and auto modes). It applies **only to turns started from the phone** (or turns of unknown origin); turns typed at the Mac are unaffected. Command matching is regex-based best effort, not a sandbox. Blocked actions:
  - Destructive commands: recursive deletes (`rm -r`, `find -delete`, `xargs rm`), `git push`, `git reset --hard`, `git clean -f`, `git branch -D`, `chmod 777`, `chown -R`, raw disk writes (`mkfs`, `dd of=/dev/`, `diskutil erase`).
  - Privilege/system/shell escapes: `sudo`/`doas`/`su -`, piping `curl`/`wget`/`base64` to shells or interpreters, `launchctl`, `csrutil`, `spctl`, `security find/dump/delete`, `tmux`, and permission-bypass flags.
  - Sensitive paths: reading or writing credential files (`.env`, `.ssh/`, `.aws/`, `.gnupg/`, `.netrc`, `.npmrc`, `.pypirc`, private keys, Keychains), file edits outside the project directory by the agents' edit tools and Codex patches (shell commands are matched by pattern only), and modifying AgentBridge or `.claude/settings` / `hooks.json`.
  - Sessions opened inside AgentBridge's own code or data folder are never bridged.
- **PIN unlock**: set only at the Mac (`agb pin`, stored as an `scrypt` hash in `~/.agentbridge/run/pin.json`). `/unlock` asks Telegram to delete your PIN message right away, pauses 15 minutes after 3 wrong tries, and disables unlock after 6 wrong tries until `agb pin` is run again. Changing the PIN needs the current one, and every change (including `agb pin --reset`) is announced in the chat, so a change you did not make is visible. Every normally-blocked action that runs under unlock is reported to Telegram first. The same PIN (and the same wrong-try limits) is required to start a session with `/new`. Even while unlocked, four categories **always stay blocked**:
  - Touching AgentBridge itself
  - Modifying bridge or Claude settings (`.claude/settings`, `hooks.json`)
  - Permission-bypass flags (`dangerously-skip-permissions`, `bypassPermissions`)
  - Running `tmux` from inside a bridged session
- **Token storage**: the Telegram bot token is stored in the macOS Keychain via `security -i` (stdin, avoiding process-list exposure), falling back to `0600` `~/.agentbridge/config.env` only if Keychain is unavailable.
- **Transport encryption**: Telegram bot chats are **not** end-to-end encrypted; messages pass through Telegram's servers. Outbound text runs best-effort secret redaction (API keys, JWTs, bearer tokens, env assignments, long hex/random blobs).
- **Data folder**: all mutable state lives in `~/.agentbridge` (`0700`, overridable via `AGENTBRIDGE_HOME`): `config.env`, `agentbridge.db`, `run/` (hook token, pairing code, PIN hash, turn markers, inbox, rendered hooks), `logs/bridge.log`, and optional `models/`.

## Uninstall

```sh
agb service uninstall
agb agy-setup --remove          # if agy was bridged
agb voice-setup --remove        # if voice notes were enabled (optional: brew uninstall whisper-cpp ffmpeg)
agb token --clear
brew uninstall agentbridge
rm -rf ~/.agentbridge
```

If you installed with pipx, use `pipx uninstall agentbridge-tg` instead of `brew uninstall`. Then remove the `# AgentBridge` alias lines from `~/.zshrc` (or `~/.bashrc`), and optionally run `brew untap rampellisaieshwar/agentbridge`.

## Architecture

- **Bridge** (`agentbridge/bridge.py`): a small standard-library asyncio HTTP server (`agentbridge/httpserver.py`) bound to `127.0.0.1:8788` (`/hook`, authenticated by a per-install token in `~/.agentbridge/run/hook_token`).
- **Background loops**: inside the bridge process, async loops handle Telegram Bot API long-polling, SQLite-backed outbox retries, pinned-board edits, and `agy` screen-prompt polling.
- **Hooks** (`agentbridge/hook.py`, `agentbridge/policy.py`): `agentbridge-hook` is attached per session for Claude (`--settings`), inline TOML for Codex (`-c hooks={...}`), and via a local plugin for `agy` (inert unless `AGENTBRIDGE_SESSION` is set).
- **Hook flow**: `PreToolUse` enforces the remote block list locally before any tool runs; `PermissionRequest` and lifecycle hooks (`Stop`, `PostToolUse`, `Notification`, etc.) post to `/hook`.
- **Terminal driver** (`agentbridge/drivers/tmux.py`): wraps `tmux` (`ab-<name>` sessions) to launch/attach/kill sessions, read terminal state and modes, type prompts, handle `agy` prompts, and render the clickable status bar.
- **Service driver** (`agentbridge/drivers/launchd.py`): manages the macOS `launchd` user agent (`com.agentbridge.bridge`) running under `caffeinate -s` by default (`-i` with `agb awake always`, none with `never`).
- **Service driver on Linux** (`agentbridge/drivers/systemd.py`, `linuxpower.py`): a `systemd --user` unit (`agentbridge.service`, `KillMode=process` so `agb off` leaves tmux sessions running) and a `systemd-inhibit` keep-awake lock.
- **Platform support**: macOS, Linux (systemd), and Windows (preview).

## License

MIT. See [LICENSE](LICENSE).
