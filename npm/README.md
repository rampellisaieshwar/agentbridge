# agentbridge (npm)

Reach your Claude Code, Codex and agy sessions from Telegram: read replies, answer approvals and
questions, send prompts, photos and files, all from your phone.

This npm package is an installer for AgentBridge, which is written in Python
([agentbridge-tg on PyPI](https://pypi.org/project/agentbridge-tg/)). It needs **Python 3.10+**, and on macOS and Linux also tmux.

```sh
npm install -g agentbridge-tg
agentbridge setup
```

On first run it creates a private Python environment and installs the matching `agentbridge-tg`
version into it (one time, and again after `npm update -g agentbridge-tg`):

- macOS / Linux: `~/.local/share/agentbridge-npm`
- Windows: `%LOCALAPPDATA%\agentbridge-npm`

Commands: `agentbridge` and its short form `agb` (see `agb --help`).

Other ways to install: `brew install rampellisaieshwar/agentbridge/agentbridge` or
`pipx install agentbridge-tg`. Use only one.

Remove: `agb off`, `agb service uninstall`, then `npm uninstall -g agentbridge-tg` and delete the
folder above.

Settings: `AGENTBRIDGE_PYTHON` (which Python to use), `AGENTBRIDGE_NPM_HOME` (where the
environment lives).

Website and full guide: https://rampellisaieshwar.github.io/agentbridge/ · MIT licensed.
